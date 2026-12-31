// SPDX-License-Identifier: GPL-3.0-only
// Jarvis adapter for CrossDesk's authenticated MiniRTC sessions.
// Signal translation follows DI JUNKUN's CrossDesk lan_session_manager.cpp
// (1c43b24c94ebd95339ab70a307167004d7efbe14), adapted 2026-12-30.
#include "desktop.h"

#include <display_stream_id.h>
#include <minirtc.h>
#include <stream_names.h>

#include <atomic>
#include <charconv>
#include <chrono>
#include <cmath>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <utility>

namespace desk {
namespace {

constexpr std::size_t kSignalLimit = 256 * 1024;
constexpr std::size_t kControlLimit = 8192;  // Matches the Wire action limit.
constexpr int kStartupFps = 30;  // MiniRTC's lowest supported startup ceiling.
constexpr auto kPreference = MiniRtcVideoDegradationPreferenceMaintainFrameRate;
const std::string kDisplay = crossdesk::MakeDisplayStreamId(0);

const char* data_stream(bool link) {
    return link ? crossdesk::kFileStream : crossdesk::kControlStream;
}

bool valid_data(bool link, std::string_view stream, std::size_t size) {
    return size && size <= (link ? kLinkLimit : kControlLimit) && stream == data_stream(link);
}

bool matches(const char* data, std::size_t size, std::string_view expected) {
    return data && size == expected.size() && std::string_view(data, size) == expected;
}

bool valid_picture(unsigned w, unsigned h, std::size_t size) {
    return w >= 2 && h >= 2 && w <= 2560 && h <= 1600 && !((w | h) & 1) &&
           size == std::size_t(w) * h * 3 / 2;
}

// MiniRTC retains codec negotiation even in data-only SDP. Require the
// expected mode and one ordered data channel on both offer and answer.
// The SDK separately checks ICE, DTLS and SRTP before reporting Connected.
bool secure_description(const std::string& sdp, bool link) {
    if (sdp.empty() || sdp.size() > 128 * 1024 || sdp.find('\0') != std::string::npos)
        return false;
    std::istringstream lines(sdp);
    std::string line;
    bool video = false, data = false, fingerprint = false, srtp = false, layout = false;
    bool required = false, reliable = false;
    std::string ssrc;
    while (std::getline(lines, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.starts_with("m=")) {
            if (data) return false; // MiniRTC always places data last.
            if (line.starts_with("m=audio ")) continue;
            std::istringstream fields(line);
            std::string tag, port, transport, codec;
            if (!(fields >> tag >> port >> transport >> codec) || transport != "UDP/TLS/RTP/SAVPF")
                return false;
            if (tag == "m=video" && !video && codec == "99") video = true;
            else if (tag == "m=data" && video && codec == "120") data = true;
            else return false;
        } else if (line.starts_with("a=x-minirtc-data-only:")) {
            if (!link || required || line != "a=x-minirtc-data-only:required") return false;
            required = true;
        } else if (line.starts_with("a=ssrc:") && data) {
            const auto split = line.find(' ', 7);
            if (!ssrc.empty() || split == std::string::npos ||
                line.substr(split) != std::string(" name:") + data_stream(link)) return false;
            ssrc = line.substr(7, split - 7);
            std::uint32_t id = 0;
            auto [end, error] = std::from_chars(ssrc.data(), ssrc.data() + ssrc.size(), id);
            if (error != std::errc{} || end != ssrc.data() + ssrc.size() || !id) return false;
        } else if (line.starts_with("a=x-reliable-data:")) {
            if (reliable || ssrc.empty() || line != "a=x-reliable-data:" + ssrc + " 1") return false;
            reliable = true;
        } else if (link && (line.starts_with("a=ssrc:") || line.starts_with("a=ssrc-group:"))) {
            return false; // No media senders on a link.
        }
        if (line.starts_with("a=fingerprint:sha-256 ")) fingerprint = true;
        if (line == "a=x-minirtc-audio-data-srtp:1") srtp = true;
        if (line == "a=x-minirtc-srtp-key-layout:rfc5764") layout = true;
    }
    return video && data && reliable && required == link && fingerprint && srtp && layout;
}

Json parse_signal(const char* bytes, std::size_t size) {
    if (!bytes || !size || size > kSignalLimit) return nullptr;
    return Json::parse(bytes, bytes + size, [](int depth, Json::parse_event_t, Json&) {
        if (depth > 8) throw std::runtime_error("signal_depth");
        return true;
    }, false);
}

// Hooks only enqueue work for the owning loop. Never call a blocking MiniRTC
// operation from an SDK callback. Closing the gate drains active hooks before
// shutdown, and the callback context outlives MiniRtcDestroyPeer.
struct Callbacks {
    const Options options;
    const Hooks hooks;
    std::mutex gate;
    std::atomic<bool> stopped{false};
    std::atomic<bool> connected{false};
    std::uint64_t sent = 0;
    std::chrono::steady_clock::time_point sample_start{};
    std::uint64_t decoded_count = 0;

    Callbacks(const Options& settings, Hooks output)
        : options(settings), hooks(std::move(output)) {}

    void fail(const char* reason) noexcept {
        if (stopped.exchange(true)) return;
        connected = false;
        try { if (hooks.failed) hooks.failed(reason); } catch (...) {}
    }

    template<class F>
    static bool dispatch(void* context, F run) noexcept {
        auto& c = *static_cast<Callbacks*>(context);
        std::lock_guard<std::mutex> lock(c.gate);
        if (c.stopped) return false;
        try { run(c); } catch (...) { c.fail("callback"); }
        return !c.stopped;
    }

    static int outgoing(const char* bytes, std::size_t size, void* context) noexcept {
        return dispatch(context, [&](Callbacks& c) {
            const auto& o = c.options;
            const auto j = parse_signal(bytes, size);
            if (!j.is_object() || j.at("transmission_id") != o.session_id ||
                j.at("user_id") != o.local_id || j.at("remote_user_id") != o.remote_id)
                return c.fail("signal_peer");
            Json out{{"version", 2}, {"session_id", o.session_id}, {"seq", c.sent + 1}};
            const auto& type = j.at("type");
            const auto& sdp = j.at("sdp").get_ref<const std::string&>();
            if (type == (o.viewer ? "offer" : "answer")) {
                if (!secure_description(sdp, o.data_only)) return c.fail("local_sdp");
                out["type"] = type;
                out["sdp"] = sdp;
            } else if (type == "new_candidate") {
                out["type"] = "candidate";
                out["ufrag"] = j.at("ufrag");
                if (sdp == "a=end-of-candidates\r\n") out["end_of_candidates"] = true;
                else out["candidate"] = sdp;
            } else {
                return c.fail("signal_type");
            }
            const auto wire = out.dump();
            if (wire.size() > kSignalLimit || !c.hooks.signal(wire)) return c.fail("signal_send");
            ++c.sent;
        }) ? 0 : -1;
    }

    static void error(MiniRtcDirectError code, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            switch (code) {
                case MiniRtcDirectInvalidSignal: return c.fail("invalid_signal");
                case MiniRtcDirectSignalSendFailed: return c.fail("signal_send");
                case MiniRtcDirectNetworkPolicyFailed: return c.fail("ice_policy");
                case MiniRtcDirectFingerprintMissing:
                case MiniRtcDirectFingerprintMismatch: return c.fail("fingerprint");
                case MiniRtcDirectDtlsHandshakeFailed: return c.fail("dtls");
                default: return c.fail("srtp");
            }
        });
    }

    static void status(MiniRtcConnectionStatus state, const char* peer, std::size_t size,
                       void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!matches(peer, size, c.options.remote_id)) return c.fail("peer_id");
            if (state == MiniRtcConnectionConnected) {
                if (!c.connected.exchange(true)) {
                    c.sample_start = std::chrono::steady_clock::now();
                    c.hooks.connected();
                }
            } else if (state != MiniRtcConnectionConnecting && state != MiniRtcConnectionGathering) {
                c.fail(state == MiniRtcConnectionFailed ? "ice_failed" : "disconnected");
            }
        });
    }

    static void receive(const char* data, std::size_t size, const char* peer, std::size_t peer_size,
                        const char* label, std::size_t label_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!c.connected || !matches(peer, peer_size, c.options.remote_id) ||
                !label || label_size > 32 || !data) return c.fail("data");
            const std::string stream(label, label_size);
            if (!valid_data(c.options.data_only, stream, size)) return c.fail("data_stream");
            c.hooks.data(stream, std::string(data, size));
        });
    }

    static void decoded(const MiniRtcVideoFrame* f, const char* peer, std::size_t peer_size,
                        const char* label, std::size_t label_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!c.connected) return;
            if (c.options.data_only || !c.options.viewer || !matches(peer, peer_size, c.options.remote_id) ||
                !matches(label, label_size, kDisplay) || !f || !f->data || f->native_frame ||
                !valid_picture(f->width, f->height, f->size)) return c.fail("video");
            const auto* pixels = reinterpret_cast<const std::uint8_t*>(f->data);
            c.hooks.picture({static_cast<int>(f->width), static_cast<int>(f->height),
                             std::vector<std::uint8_t>(pixels, pixels + f->size), f->epoch});
            ++c.decoded_count;
        });
    }

    static void report(const char* local, std::size_t local_size, MiniRtcTraversalMode path,
                       const MiniRtcNetTrafficStats* stats, const char* peer,
                       std::size_t peer_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!stats || !matches(local, local_size, c.options.local_id) ||
                !matches(peer, peer_size, c.options.remote_id)) return c.fail("stats_peer");
            if (path != MiniRtcTraversalP2P && path != MiniRtcTraversalRelay) return;
            const bool relay = path == MiniRtcTraversalRelay;
            if (c.options.relay_only && !relay) return c.fail("ice_path");
            // A candidate-pair callback can precede DTLS. Wait for the
            // authenticated report; never guess a path from the TURN policy.
            if (!c.connected || !stats->srtp_active) return;
            Json info{{"type", "stats"}, {"path", relay ? "relay" : "direct"}, {"srtp", true}};
            if (!c.options.data_only) {
                info["codec"] = "av1";
                const auto& backend = c.options.viewer ? stats->video_decoder : stats->video_encoder;
                if (backend[0]) {
                    constexpr char expected[] = "LibAOM (AV1)";
                    if (std::string_view(backend, sizeof(expected)) !=
                        std::string_view(expected, sizeof(expected))) return c.fail("codec");
                    info["backend"] = "libaom";
                }
                if (c.options.viewer && stats->video_inbound_stats.rtp_packet_count) {
                    // The SDK measures inbound video RTP bits per second. Raw
                    // NV12 bytes and configured bitrate ceilings are unrelated.
                    info["rx_bps"] = stats->video_inbound_stats.bitrate;
                    const auto now = std::chrono::steady_clock::now();
                    const double seconds = std::chrono::duration<double>(now - c.sample_start).count();
                    if (seconds >= 0.5) {
                        info["fps"] = std::round(c.decoded_count * 10.0 / seconds) / 10.0;
                        c.sample_start = now;
                        c.decoded_count = 0;
                    }
                }
            }
            if (std::isfinite(stats->rtt_ms) && stats->rtt_ms >= 0)
                info["rtt_ms"] = stats->rtt_ms;
            if (c.hooks.stats) c.hooks.stats(info);
        });
    }
};

class DirectPeer final : public Peer {
    Callbacks callbacks_;
    MiniRtcPeerPtr* peer_ = nullptr;
    std::uint64_t received_ = 0;
    std::mutex video_gate_;
    VideoSettings settings_;
    bool pending_ = true;
    int width_ = 0, height_ = 0;

    bool apply_settings() {
        if (!pending_) return true;
        const auto& id = callbacks_.options.remote_id;
        const auto [w, h] = settings_.limits();
        const int fps = settings_.ceiling();
        // MiniRTC profiles impose pixel limits of their own. A manual
        // resolution overrides the preset's source size, keeping its
        // motion/detail preference independent of that limit.
        const MiniRtcVideoQuality profile = w * h > 1920 * 1080 ? MiniRtcVideoQualityHigh :
            w * h > 1280 * 720 ? MiniRtcVideoQualityMedium : MiniRtcVideoQualityLow;
        MiniRtcVideoDegradationPreference preference = kPreference;
        int budget = profile == MiniRtcVideoQualityLow ? 2'000'000 :
                     profile == MiniRtcVideoQualityHigh ? 8'000'000 : 4'000'000;
        if (settings_.extended) {
            // Use the SDK's live bandwidth estimate, encoder queue delay and
            // frame health to adapt resolution and admitted frame rate.
            if (settings_.quality == "sharp")
                preference = MiniRtcVideoDegradationPreferenceMaintainResolution;
            else if (settings_.quality == "auto")
                preference = MiniRtcVideoDegradationPreferenceBalanced;
            budget = MiniRtcEstimateVideoBitrate(
                MiniRtcVideoContentTypeScreenContent, profile, w, h, fps).maximum_bps;
            if (budget <= 0) return false;
        }
        if (MiniRtcUpdateVideoSettings(peer_, id.data(), id.size(), profile, fps, preference) ||
            MiniRtcUpdateVideoBitrateLimit(peer_, id.data(), id.size(), budget)) return false;
        pending_ = false;
        if (width_) MiniRtcRequestVideoKeyFrame(peer_, kDisplay.c_str());
        return true;
    }

public:
    DirectPeer(const Options& options, Hooks hooks) : callbacks_(options, std::move(hooks)) {}

    ~DirectPeer() override {
        {
            std::lock_guard<std::mutex> lock(callbacks_.gate);
            callbacks_.stopped = true;
            callbacks_.connected = false;
        }
        if (peer_) {
            MiniRtcCloseDirectSession(peer_);
            MiniRtcDestroyPeer(&peer_);
        }
    }

    void start() {
        const auto& o = callbacks_.options;
        for (const auto* id : {&o.local_id, &o.remote_id, &o.session_id}) {
            if (id->empty() || id->size() > 128 || id->find('\0') != std::string::npos)
                throw std::runtime_error("identity");
        }
        if (o.local_id == o.remote_id || o.managed_ice_json.empty() || (o.data_only && o.control))
            throw std::runtime_error("endpoint");
        if (MiniRtcConfigureLogging(MiniRtcLogOff, nullptr, nullptr))
            throw std::runtime_error("logging");
        MiniRtcParams p{};
        p.user_data = &callbacks_;
        p.on_connection_status = Callbacks::status;
        p.on_receive_data_buffer = Callbacks::receive;
        p.on_receive_video_frame = !o.data_only && o.viewer ? Callbacks::decoded : nullptr;
        p.on_net_status_report = Callbacks::report;
        p.turn_mode = o.relay_only ? MiniRtcTurnForceUdpTcp : MiniRtcTurnAutoUdpTcp;
        p.enable_srtp = true;
        p.av1_encoding = true;
        p.hardware_acceleration = false;
        p.native_video_output = false;
        p.video_content_type = MiniRtcVideoContentTypeScreenContent;
        p.desktop_encoding_mode = MiniRtcDesktopEncodingModeLowLoad;
        p.video_quality = MiniRtcVideoQualityMedium;
        p.video_frame_rate = kStartupFps;
        p.video_degradation_preference = kPreference;
        p.direct_start_bitrate_bps = 4'000'000;
        peer_ = MiniRtcCreatePeerWithVideoCodec(&p, nullptr, MiniRtcVideoCodecAV1);
        if (!peer_) throw std::runtime_error("peer");
        if (o.data_only && MiniRtcSetDataOnlyMode(peer_, MiniRtcDataOnlyRequired))
            throw std::runtime_error("data_stream");
        if (!o.data_only && !o.viewer && MiniRtcAddVideoStream(peer_, kDisplay.c_str()))
            throw std::runtime_error("display");
        // MiniRTC's file stream is ordered, message-oriented and supports
        // backpressure. It never shares a peer with desktop control.
        if (MiniRtcAddDataStream(peer_, data_stream(o.data_only), true))
            throw std::runtime_error("data_stream");
        MiniRtcDirectOptions direct{};
        direct.struct_size = sizeof(direct);
        direct.version = 2;
        direct.local_id = o.local_id.c_str();
        direct.remote_id = o.remote_id.c_str();
        direct.session_id = o.session_id.c_str();
        direct.local_address = o.local_address.c_str();
        direct.remote_address = o.remote_address.c_str();
        direct.managed_ice_json = o.managed_ice_json.c_str();
        direct.offerer = o.viewer;
        direct.send_signal = Callbacks::outgoing;
        direct.on_error = Callbacks::error;
        direct.context = &callbacks_;
        if (MiniRtcInitDirectPeer(peer_, &direct)) throw std::runtime_error("direct_init");
        if (MiniRtcStartDirectSession(peer_, o.viewer)) throw std::runtime_error("direct_start");
    }

    bool signal(const std::string& message) override {
        if (callbacks_.stopped) return false;
        const auto& o = callbacks_.options;
        try {
            const auto j = parse_signal(message.data(), message.size());
            if (!j.is_object() || j.at("version") != 2 || j.at("session_id") != o.session_id ||
                !j.at("seq").is_number_unsigned() || j.at("seq") != received_ + 1 ||
                j.contains("request_id") || j.contains("transmission_id") ||
                j.contains("user_id") || j.contains("remote_user_id")) return false;
            if (j.at("type") == (o.viewer ? "answer" : "offer")) {
                if (j.size() != 5 ||
                    !secure_description(j.at("sdp").get_ref<const std::string&>(), o.data_only))
                    return false;
            } else if (j.at("type") != "candidate" || j.size() != 6 ||
                       !j.contains("ufrag") ||
                       (j.contains("candidate") == j.contains("end_of_candidates"))) {
                return false;
            }
            if (MiniRtcReceiveDirectSignal(peer_, message.data(), message.size())) return false;
            ++received_;
            return !callbacks_.stopped;
        } catch (...) { return false; }
    }

    SendResult send(const std::string& stream, const std::string& bytes) override {
        const auto& o = callbacks_.options;
        if (!callbacks_.connected || callbacks_.stopped ||
            !valid_data(o.data_only, stream, bytes.size())) return SendResult::Failed;
        const int result = MiniRtcSendReliableDataFrameToPeer(
            peer_, bytes.data(), bytes.size(), stream.c_str(), o.remote_id.data(), o.remote_id.size());
        if (!result) return SendResult::Sent;
        if (o.data_only && result == MiniRtcSendWouldBlock) return SendResult::WouldBlock;
        return SendResult::Failed;
    }

    bool video(const Picture& image) override {
        const auto& o = callbacks_.options;
        std::lock_guard<std::mutex> lock(video_gate_);
        if (o.data_only || o.viewer || !callbacks_.connected || callbacks_.stopped ||
            !valid_picture(image.width, image.height, image.bytes.size()) || !apply_settings())
            return false;
        // The SDK drops queued frames at the old dimensions and requests a
        // keyframe on the next admitted picture, including the initial frame.
        if (width_ != image.width || height_ != image.height) {
            if (MiniRtcUpdateVideoResolution(peer_, o.remote_id.data(), o.remote_id.size(),
                                             image.width, image.height)) return false;
            width_ = image.width;
            height_ = image.height;
        }
        MiniRtcVideoFrame frame{};
        frame.data = reinterpret_cast<const char*>(image.bytes.data());
        frame.size = image.bytes.size();
        frame.width = image.width;
        frame.height = image.height;
        frame.epoch = image.epoch;
        const auto now = MiniRtcGetSystemTimeMicros(peer_);
        if (now > 0) frame.captured_timestamp = now;
        return MiniRtcSendVideoFrameToPeer(peer_, &frame, kDisplay.c_str(),
                                           o.remote_id.data(), o.remote_id.size()) == 0;
    }

    bool settings(const VideoSettings& settings) override {
        std::lock_guard<std::mutex> lock(video_gate_);
        if (callbacks_.options.data_only || callbacks_.options.viewer || callbacks_.stopped)
            return false;
        // Coalesce changes until the next locally granted capture. No codec
        // work while minimized, or from the MiniRTC callback thread.
        pending_ = pending_ || settings_ != settings;
        settings_ = settings;
        return true;
    }

    void refresh() override {
        if (callbacks_.options.data_only || callbacks_.stopped || !callbacks_.connected) return;
        const auto& o = callbacks_.options;
        if (o.viewer)
            MiniRtcRequestRemoteVideoKeyFrame(peer_, o.remote_id.data(), o.remote_id.size(),
                                              kDisplay.c_str());
        else
            MiniRtcRequestVideoKeyFrame(peer_, kDisplay.c_str());
    }
};

}  // namespace

std::unique_ptr<Peer> open_peer(const Options& options, Hooks hooks) {
    auto peer = std::make_unique<DirectPeer>(options, std::move(hooks));
    peer->start();
    return peer;
}

}  // namespace desk
