// SPDX-License-Identifier: GPL-3.0-only
// Jarvis adapter for CrossDesk's MiniRTC authenticated LAN sessions.
// Signal translation follows DI JUNKUN's CrossDesk lan_session_manager.cpp
// (1c43b24c94ebd95339ab70a307167004d7efbe14), adapted 2026-12-30.
#include "desktop.h"

#include <display_stream_id.h>
#include <minirtc.h>
#include <stream_names.h>

#include <atomic>
#include <cmath>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <utility>

namespace desk {
namespace {

constexpr std::size_t kSignalLimit = 256 * 1024;
constexpr std::size_t kDataLimit = 8192;  // Matches the Wire action limit.
constexpr int kFps = 30;  // MiniRTC's lowest supported startup ceiling.
constexpr auto kPreference = MiniRtcVideoDegradationPreferenceMaintainFrameRate;
const std::string kDisplay = crossdesk::MakeDisplayStreamId(0);

bool matches(const char* data, std::size_t size, std::string_view expected) {
    return data && size == expected.size() && std::string_view(data, size) == expected;
}

bool input_stream(std::string_view stream) {
    return stream == crossdesk::kMouseStream || stream == crossdesk::kKeyboardStream;
}

bool valid_picture(unsigned w, unsigned h, std::size_t size) {
    return w >= 2 && h >= 2 && w <= 2560 && h <= 1600 && !((w | h) & 1) &&
           size == std::size_t(w) * h * 3 / 2;
}

// MiniRTC presents AV1 as PT 99 and can also advertise a legacy secondary
// codec. Require AV1 as the first payload on both the offer and the answer.
// DirectPeer independently pins host ICE candidates, checks the DTLS
// fingerprint and refuses to report Connected until SRTP is installed.
bool secure_av1(const std::string& sdp) {
    if (sdp.empty() || sdp.size() > 128 * 1024 || sdp.find('\0') != std::string::npos)
        return false;
    std::istringstream lines(sdp);
    std::string line;
    bool video = false, fingerprint = false, data = false, layout = false;
    while (std::getline(lines, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.compare(0, 8, "m=video ") == 0) {
            std::istringstream fields(line);
            std::string tag, port, transport, codec;
            fields >> tag >> port >> transport >> codec;
            if (video || transport != "UDP/TLS/RTP/SAVPF" || codec != "99") return false;
            video = true;
        }
        if (line.find("a=fingerprint:sha-256 ") == 0) fingerprint = true;
        if (line == "a=x-minirtc-audio-data-srtp:1") data = true;
        if (line == "a=x-minirtc-srtp-key-layout:rfc5764") layout = true;
    }
    return video && fingerprint && data && layout;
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
                if (!secure_av1(sdp)) return c.fail("local_sdp");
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
                if (!c.connected.exchange(true)) c.hooks.connected();
            } else if (state != MiniRtcConnectionConnecting && state != MiniRtcConnectionGathering) {
                c.fail(state == MiniRtcConnectionFailed ? "ice_failed" : "disconnected");
            }
        });
    }

    static void receive(const char* data, std::size_t size, const char* peer, std::size_t peer_size,
                        const char* label, std::size_t label_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!c.connected) return;
            if (!matches(peer, peer_size, c.options.remote_id) || !label || label_size > 32 ||
                !data || !size || size > kDataLimit) return c.fail("data");
            const std::string stream(label, label_size);
            if (stream != crossdesk::kControlStream &&
                (!input_stream(stream) || c.options.viewer || !c.options.control))
                return c.fail("data_stream");
            c.hooks.data(stream, std::string(data, size));
        });
    }

    static void decoded(const MiniRtcVideoFrame* f, const char* peer, std::size_t peer_size,
                        const char* label, std::size_t label_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!c.connected) return;
            if (!c.options.viewer || !matches(peer, peer_size, c.options.remote_id) ||
                !matches(label, label_size, kDisplay) || !f || !f->data || f->native_frame ||
                !valid_picture(f->width, f->height, f->size)) return c.fail("video");
            const auto* pixels = reinterpret_cast<const std::uint8_t*>(f->data);
            c.hooks.picture({static_cast<int>(f->width), static_cast<int>(f->height),
                             std::vector<std::uint8_t>(pixels, pixels + f->size)});
        });
    }

    static void report(const char* local, std::size_t local_size, MiniRtcTraversalMode path,
                       const MiniRtcNetTrafficStats* stats, const char* peer,
                       std::size_t peer_size, void* context) noexcept {
        dispatch(context, [&](Callbacks& c) {
            if (!stats || !matches(local, local_size, c.options.local_id) ||
                !matches(peer, peer_size, c.options.remote_id)) return c.fail("stats_peer");
            if (path == MiniRtcTraversalRelay) return c.fail("ice_path");
            // The selected ICE pair is reported once before DTLS completes.
            if (!c.connected || path != MiniRtcTraversalP2P || !stats->srtp_active) return;
            Json info{{"type", "stats"}, {"path", "p2p"}, {"srtp", true}, {"codec", "av1"}};
            const auto& backend = c.options.viewer ? stats->video_decoder : stats->video_encoder;
            if (backend[0]) {
                constexpr char expected[] = "LibAOM (AV1)";
                if (std::string_view(backend, sizeof(expected)) !=
                    std::string_view(expected, sizeof(expected))) return c.fail("codec");
                info["backend"] = "libaom";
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
    MiniRtcVideoQuality profile_ = MiniRtcVideoQualityMedium;
    bool pending_ = true;
    int width_ = 0, height_ = 0;

    bool apply_quality() {
        if (!pending_) return true;
        const auto& id = callbacks_.options.remote_id;
        const int budget = profile_ == MiniRtcVideoQualityLow ? 2'000'000 :
                           profile_ == MiniRtcVideoQualityHigh ? 8'000'000 : 4'000'000;
        if (MiniRtcUpdateVideoSettings(peer_, id.data(), id.size(), profile_, kFps, kPreference) ||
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
        if (o.local_id == o.remote_id ||
            !MiniRtcIsDirectAddressPair(o.local_address.data(), o.local_address.size(),
                                        o.remote_address.data(), o.remote_address.size()))
            throw std::runtime_error("endpoint");
        if (MiniRtcConfigureLogging(MiniRtcLogOff, nullptr, nullptr))
            throw std::runtime_error("logging");
        MiniRtcParams p{};
        p.user_data = &callbacks_;
        p.on_connection_status = Callbacks::status;
        p.on_receive_data_buffer = Callbacks::receive;
        p.on_receive_video_frame = o.viewer ? Callbacks::decoded : nullptr;
        p.on_net_status_report = Callbacks::report;
        p.turn_mode = MiniRtcTurnDisabled;
        p.enable_srtp = true;
        p.av1_encoding = true;
        p.hardware_acceleration = false;
        p.native_video_output = false;
        p.video_content_type = MiniRtcVideoContentTypeScreenContent;
        p.desktop_encoding_mode = MiniRtcDesktopEncodingModeLowLoad;
        p.video_quality = profile_;
        p.video_frame_rate = kFps;
        p.video_degradation_preference = kPreference;
        p.direct_start_bitrate_bps = 4'000'000;
        peer_ = MiniRtcCreatePeerWithVideoCodec(&p, nullptr, MiniRtcVideoCodecAV1);
        if (!peer_) throw std::runtime_error("peer");
        if (!o.viewer && MiniRtcAddVideoStream(peer_, kDisplay.c_str()))
            throw std::runtime_error("display");
        for (const auto* stream : {crossdesk::kMouseStream, crossdesk::kKeyboardStream,
                                   crossdesk::kControlStream}) {
            if (MiniRtcAddDataStream(peer_, stream, true)) throw std::runtime_error("stream");
        }
        MiniRtcDirectOptions direct{};
        direct.struct_size = sizeof(direct);
        direct.version = 1;
        direct.local_id = o.local_id.c_str();
        direct.remote_id = o.remote_id.c_str();
        direct.session_id = o.session_id.c_str();
        direct.local_address = o.local_address.c_str();
        direct.remote_address = o.remote_address.c_str();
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
                if (j.size() != 5 || !secure_av1(j.at("sdp").get_ref<const std::string&>()))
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

    bool send(const std::string& stream, const std::string& bytes) override {
        const auto& o = callbacks_.options;
        if (!callbacks_.connected || callbacks_.stopped || bytes.empty() || bytes.size() > kDataLimit ||
            (stream != crossdesk::kControlStream &&
             (!input_stream(stream) || !o.viewer || !o.control))) return false;
        return MiniRtcSendReliableDataFrameToPeer(peer_, bytes.data(), bytes.size(), stream.c_str(),
                                                  o.remote_id.data(), o.remote_id.size()) == 0;
    }

    bool video(const Picture& image) override {
        const auto& o = callbacks_.options;
        std::lock_guard<std::mutex> lock(video_gate_);
        if (o.viewer || !callbacks_.connected || callbacks_.stopped ||
            !valid_picture(image.width, image.height, image.bytes.size()) || !apply_quality())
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
        const auto now = MiniRtcGetSystemTimeMicros(peer_);
        if (now > 0) frame.captured_timestamp = now;
        return MiniRtcSendVideoFrameToPeer(peer_, &frame, kDisplay.c_str(),
                                           o.remote_id.data(), o.remote_id.size()) == 0;
    }

    bool quality(const std::string& name) override {
        std::lock_guard<std::mutex> lock(video_gate_);
        if (callbacks_.stopped) return false;
        const auto previous = profile_;
        if (name == "smooth") profile_ = MiniRtcVideoQualityLow;
        else if (name == "auto") profile_ = MiniRtcVideoQualityMedium;
        else if (name == "sharp") profile_ = MiniRtcVideoQualityHigh;
        else return false;
        pending_ = pending_ || previous != profile_;
        return callbacks_.options.viewer || !callbacks_.connected || apply_quality();
    }

    void refresh() override {
        if (callbacks_.stopped || !callbacks_.connected) return;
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
