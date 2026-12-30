// SPDX-License-Identifier: GPL-3.0-only
#include "pipes.h"
#include "inbox.h"
#include <libyuv/convert_argb.h>
#include <limits>
#include <thread>
#ifdef __APPLE__
#include <CoreFoundation/CoreFoundation.h>
#endif

namespace desk {
namespace {

bool tailnet(const std::string &address) {
    std::array<unsigned char, 16> ip{};
    if (address.find('\0') != std::string::npos) return false;
    if (inet_pton(AF_INET, address.c_str(), ip.data()) == 1)
        return ip[0] == 100 && (ip[1] & 0xc0) == 0x40;
    constexpr unsigned char prefix[]{0xfd, 0x7a, 0x11, 0x5c, 0xa1, 0xe0};
    return inet_pton(AF_INET6, address.c_str(), ip.data()) == 1 &&
           std::memcmp(ip.data(), prefix, sizeof(prefix)) == 0;
}

Json parse(const std::string &p) {
    require(p[0] == 'J' && p.size() <= 8192);
    auto j = Json::parse(p.begin() + 1, p.end(), [](int depth, Json::parse_event_t, Json &) {
        require(depth <= 6);
        return true;
    });
    require(j.is_object() && j.at("type").is_string());
    return j;
}

Options negotiate(Pipes &pipes) {
    std::string packet;
    auto deadline = Clock::now() + 8s;
    while (!pipes.pop(packet)) {
        require(Clock::now() < deadline, "timeout");
        std::this_thread::sleep_for(3ms);
    }
    auto start = parse(packet);
    require(start.size() == 4 && start.at("type") == "start");
    const auto &d = start.at("direct");
    require(d.is_object() && d.size() == 5);
    auto id = [&](const char *name) {
        auto s = d.at(name).get<std::string>();
        require(s.size() == 32 && s.find_first_not_of("0123456789abcdef") == std::string::npos);
        return s;
    };
    Options o{id("local_id"), id("remote_id"), id("session_id"),
              d.at("local_address"), d.at("remote_address"),
              start.at("viewer").get<bool>(), start.at("control").get<bool>()};
    require(o.local_id != o.remote_id && o.local_id != o.session_id && o.remote_id != o.session_id);
    require(tailnet(o.local_address) && tailnet(o.remote_address) && o.local_address != o.remote_address,
            "denied");
    return o;
}

bool input(const std::string &type) {
    return type == "move" || type == "button" || type == "wheel" || type == "text" ||
           type == "key" || type == "release";
}

class Session {
    Pipes &pipes_;
    const Options options_;
    Inbox inbox_;
    std::unique_ptr<Wire> wire_;
    std::unique_ptr<Peer> peer_;
    std::unique_ptr<Desktop> desktop_;
    bool connected_ = false, painted_ = false, capture_ = false;
    std::uint32_t sent_ = 0, ack_ = 0;
    std::string quality_ = "auto";
    std::deque<std::pair<Json, Clock::time_point>> pending_;
    std::vector<std::uint8_t> pixels_;
    Point cursor_{-1, -1};
    Clock::time_point deadline_ = Clock::now() + 30s, refresh_{}, last_capture_{};

    void send(const Json &j) {
        for (const auto &payload : wire_->encode(j))
            require(peer_->send(payload.stream, payload.bytes), "network");
    }

    void command(const std::string &packet) {
        if (packet[0] == 'S') {
            require(peer_->signal(packet.substr(1)), "invalid_signal");
            return;
        }
        auto j = parse(packet);
        const auto kind = j.at("type").get<std::string>();
        if (kind == "stop") throw std::runtime_error("ended");
        if (kind == "ping") {
            pipes_.event({{"type", "pong"}});
            return;
        }
        require(connected_);
        if (options_.viewer) {
            if (kind == "ack") {
                const auto &seq = j.at("seq");
                require(j.size() == 2 && seq.is_number_unsigned() && seq > ack_ && seq <= sent_);
                ack_ = seq.get<std::uint32_t>();
                if (!painted_) {
                    send({{"type", "painted"}});
                    painted_ = true;
                }
            } else {
                require(kind == "quality" || (options_.control && painted_ && input(kind)));
                send(j);
            }
        } else if (kind == "capture") {
            require(j.size() == 1);
            capture_ = true;  // coalesce repeated UI ticks without accumulating work
        } else {
            require(kind == "apply" && j.size() == 2 && options_.control && painted_ &&
                    !pending_.empty() && pending_.front().first == j.at("event"), "denied");
            require(Clock::now() < pending_.front().second, "timeout");
            desktop_->apply(pending_.front().first);
            pending_.pop_front();
        }
    }

    void action(const Json &j, Clock::time_point received) {
        const auto kind = j.at("type").get<std::string>();
        if (options_.viewer) {
            require(kind == "cursor");
            pipes_.event(j);
        } else if (kind == "painted") {
            require(!painted_);
            painted_ = true;
        } else if (kind == "quality") {
            quality_ = j.at("value").get<std::string>();
            require(peer_->quality(quality_), "network");
        } else {
            // A peer cannot issue a local grant. The host application checks
            // that sharing is still visible and that its stop controls are
            // protected before echoing this exact action on the private pipe.
            require(painted_ && options_.control && input(kind), "denied");
            require(pending_.size() < 192 && Clock::now() < received + 2s, "timeout");
            pending_.emplace_back(j, received + 2s);
            pipes_.event(j);
        }
    }

    void consume(const Item &item) {
        switch (item.kind) {
        case Item::Signal:
            pipes_.packet('S', item.bytes);
            break;
        case Item::Connected:
            require(!connected_);
            connected_ = true;
            if (!options_.viewer) desktop_ = open_desktop(options_.control);
            pipes_.event({{"type", "connected"}});
            deadline_ = Clock::now() + 20s;
            refresh_ = Clock::now() + 1s;
            break;
        case Item::Status:
            pipes_.packet('J', item.bytes);
            break;
        case Item::Data:
            require(connected_);
            for (const auto &event : wire_->decode(item.stream, item.bytes))
                action(event, item.created);
            break;
        }
    }

    void render() {
        auto image = inbox_.picture();
        if (image.bytes.empty()) return;
        int w = image.width, h = image.height;
        require(w >= 64 && h >= 64 && w <= 2560 && h <= 1600 && !((w|h)&1) &&
                image.bytes.size() == std::size_t(w) * h * 3 / 2);
        pixels_.resize(std::size_t(w) * h * 4);
        auto y = image.bytes.data();
        require(!libyuv::NV12ToARGB(y, w, y + w * h, w, pixels_.data(), w * 4, w, h), "screen");
        require(sent_ < std::numeric_limits<std::uint32_t>::max());
        pipes_.frame(++sent_, w, h, pixels_);
        refresh_ = Clock::now() + 2s;
    }

    void share() {
        capture_ = false;
        last_capture_ = Clock::now();
        const bool sharp = quality_ == "sharp", smooth = quality_ == "smooth";
        auto image = desktop_->grab(sharp ? 1920 : smooth ? 960 : 1280,
                                    sharp ? 1200 : smooth ? 600 : 800);
        if (image.bytes.empty()) return;
        require(peer_->video(image), "video_send");
        const auto pos = desktop_->cursor();
        if (pos.x != cursor_.x || pos.y != cursor_.y) {
            send({{"type", "cursor"}, {"x", pos.x}, {"y", pos.y}});
            cursor_ = pos;
        }
    }

public:
    explicit Session(Pipes &pipes)
        : pipes_(pipes), options_(negotiate(pipes)), wire_(open_wire()),
          peer_(open_peer(options_, inbox_.hooks())) {}

    ~Session() {
        if (desktop_) desktop_->release();
    }

    void run() {
        std::string packet;
        Item item{};
        for (;;) {
#ifdef __APPLE__
            // NSWorkspace, loss of the foreground session, and protected
            // app transitions have priority over the next capture or input.
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.001, false);
#endif
            for (int i = 0; i < 32 && pipes_.pop(packet); ++i) command(packet);
            for (int i = 0; i < 32 && inbox_.pop(item); ++i) consume(item);
            const auto now = Clock::now();
            require(painted_ || now < deadline_, "timeout");
            require(pending_.empty() || now < pending_.front().second, "timeout");
            const bool can_paint = connected_ && options_.viewer && sent_ - ack_ < 2;
            if (can_paint) {
                render();
                if (now >= refresh_) {
                    peer_->refresh();
                    refresh_ = now + 2s;
                }
            }
            if (capture_ && now - last_capture_ >= 28ms) share();
            inbox_.wait(can_paint);
        }
    }
};

void finish(Pipes &pipes, std::string_view reason) {
    // No user strings, addresses, ICE credentials or SDP can cross this path.
    std::string code = "failed", detail = "engine";
    for (const auto *k : {"ended", "locked", "denied", "permission", "screen", "unsupported",
                          "timeout", "protocol", "network", "unready", "unavailable"})
        if (reason == k) code = detail = k;
    for (const auto *k : {"endpoint", "direct_init", "direct_start", "signal_peer", "signal_send",
                          "local_sdp", "invalid_signal", "fingerprint", "srtp", "ice_policy",
                          "ice_failed", "ice_path", "dtls", "disconnected", "peer_id", "video",
                          "codec", "stats_peer", "data", "data_stream", "video_send", "callback"})
        if (reason == k) {
            code = "network";
            detail = k;
        }
    pipes.event({{"type", "end"}, {"code", code}, {"detail", detail}});
}

}  // namespace
}  // namespace desk

int main() try {
    desk::Pipes pipes;
    try {
        desk::Session session(pipes);
        session.run();
    } catch (const desk::Json::exception &) {
        desk::finish(pipes, "protocol");
    } catch (const std::exception &e) {
        if (std::string_view(e.what()) == "ended") return 0;
        desk::finish(pipes, e.what());
    }
    return 1;
} catch (...) {
    return 1;
}
