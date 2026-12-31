// SPDX-License-Identifier: GPL-3.0-only
#include "pipes.h"
#include "inbox.h"
#include "lease.h"
#include <libyuv/convert_argb.h>
#include <stream_names.h>
#include <algorithm>
#include <limits>
#include <thread>
#ifdef __APPLE__
#include <CoreFoundation/CoreFoundation.h>
#endif

namespace desk {
namespace {

bool ipv4(const std::string &address) {
    in_addr ip{};
    return address.find('\0') == std::string::npos &&
           inet_pton(AF_INET, address.c_str(), &ip) == 1;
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
    require(start.size() == 5 && start.at("type") == "start" && start.at("lease").is_number_unsigned());
    const auto &d = start.at("direct");
    require(d.is_object() && d.size() == 8);
    auto id = [&](const char *name) {
        auto s = d.at(name).get<std::string>();
        require(s.size() == 32 && s.find_first_not_of("0123456789abcdef") == std::string::npos);
        return s;
    };
    Options o;
    o.local_id = id("local_id");
    o.remote_id = id("remote_id");
    o.session_id = id("session_id");
    o.local_address = d.at("local_address").get<std::string>();
    o.remote_address = d.at("remote_address").get<std::string>();
    o.relay_only = d.at("relay_only").get<bool>();
    o.data_only = d.at("data_only").get<bool>();
    o.viewer = start.at("viewer").get<bool>();
    o.control = start.at("control").get<bool>();
    o.lease = start.at("lease").get<std::uint64_t>();
    require(o.local_id != o.remote_id && o.local_id != o.session_id && o.remote_id != o.session_id);
    require(!o.data_only || !o.control, "denied");
    // The two peers can share an Internet address. MiniRTC validates the
    // selected interface, address scope, server credentials and candidates.
    const auto &ice = d.at("ice");
    require(ice.is_object() && ice.size() == 7 &&
            ice.at("version").is_number_unsigned() && ice.at("version") == 1 &&
            ice.at("id") == o.session_id && ice.at("expires_at").is_number_unsigned() &&
            ice.at("servers").is_array() && ice.at("servers").size() == 2 &&
            ice.at("allow_lan").is_boolean());
    require(ipv4(o.local_address) && ipv4(o.remote_address) &&
            ipv4(ice.at("relay_address").get_ref<const std::string &>()) &&
            ipv4(ice.at("local_public_address").get_ref<const std::string &>()), "denied");
    o.managed_ice_json = ice.dump();
    return o;
}

bool input(const std::string &type) {
    return type == "move" || type == "button" || type == "wheel" || type == "text" ||
           type == "key" || type == "release";
}

// Only the dedicated link uses MiniRTC's bulk channel. Keep the blocked
// message at the head, servicing signaling, lease checks and incoming data
// between attempts. A stalled receiver cannot grow the queue indefinitely.
class LinkOutbox {
    std::deque<std::string> messages_;
    std::size_t bytes_ = 0;
    Clock::time_point retry_{}, deadline_{};

public:
    void enqueue(std::string bytes) {
        require(messages_.size() < kQueueItems && bytes_ + bytes.size() <= kQueueBytes, "network");
        bytes_ += bytes.size();
        messages_.push_back(std::move(bytes));
    }

    void flush(Peer &peer, const Lease &lease) {
        if (messages_.empty() || Clock::now() < retry_) return;
        for (int i = 0; i < 32 && !messages_.empty(); ++i) {
            lease.check();
            const auto now = Clock::now();
            require(deadline_ == Clock::time_point{} || now < deadline_, "timeout");
            const auto result = peer.send(crossdesk::kFileStream, messages_.front());
            if (result == SendResult::WouldBlock) {
                if (deadline_ == Clock::time_point{}) deadline_ = now + 20s;
                retry_ = now + 5ms;
                return;
            }
            require(result == SendResult::Sent, "network");
            deadline_ = {};
            bytes_ -= messages_.front().size();
            messages_.pop_front();
        }
    }
};

class Session {
    Pipes &pipes_;
    const Options options_;
    Lease lease_;
    Inbox inbox_;
    LinkOutbox outbox_;
    std::unique_ptr<Wire> wire_;
    std::unique_ptr<Peer> peer_;
    std::unique_ptr<Desktop> desktop_;
    bool connected_ = false, painted_ = false, capture_ = false;
    bool visible_ = true;
    std::deque<bool> subscriptions_;
    std::size_t retired_ = 0;
    std::uint32_t sent_ = 0, ack_ = 0, epoch_ = 0;
    std::uint32_t pulse_ = 0;
    std::deque<std::pair<std::uint32_t, Clock::time_point>> outstanding_;
    Clock::time_point next_pulse_{}, input_until_{};
    VideoSettings video_;
    Json displays_;
    std::string selected_, selecting_;
    std::deque<std::pair<Json, Clock::time_point>> pending_;
    std::vector<std::uint8_t> pixels_;
    Point cursor_{-2, -2};
    Clock::time_point deadline_ = Clock::now() + 30s, refresh_{}, next_capture_{};
    Clock::time_point next_subscription_{}, last_paint_{};

    bool streaming() const { return visible_ && subscriptions_.empty() && selecting_.empty(); }

    const Json &display(const std::string &id) const {
        for (const auto &item : displays_) if (item.at("id") == id) return item;
        throw std::runtime_error("protocol");
    }

    Json inventory() const {
        return {{"type", "displays"}, {"items", displays_}, {"selected", selected_}};
    }

    void open_screen() {
        lease_.check();
        desktop_ = open_desktop(options_.control);
        auto items = desktop_->displays();
        auto primary = primary_display(items);
        if (selected_.empty()) {
            displays_ = std::move(items);
            selected_ = primary;
        } else {
            // A resume must never silently share a different display.
            require(displays_ == items, "screen");
            if (selected_ != primary)
                require(desktop_->select_display(selected_), "screen");
        }
        const auto &item = display(selected_);
        video_.portrait = item.at("width") < item.at("height");
        cursor_ = {-2, -2};
        pipes_.event(inventory());
    }

    void advance_epoch() {
        require(epoch_ < std::numeric_limits<std::uint32_t>::max());
        ++epoch_;
    }

    void request_display(const Json &j) {
        require(video_.extended && streaming() && painted_);
        selecting_ = j.at("id").get<std::string>();
        display(selecting_);
        require(selecting_ != selected_);
        painted_ = false;
        ack_ = sent_;
        next_subscription_ = Clock::now() + 15s;
        send(j);
    }

    void switch_display(const Json &j) {
        require(video_.extended);
        const auto &id = j.at("id").get_ref<const std::string &>();
        const auto &item = display(id);
        require(id != selected_);
        advance_epoch();
        if (options_.viewer) {
            require(id == selecting_);
            selecting_.clear();
            selected_ = id;
            inbox_.picture();
            pipes_.event({{"type", "display"}, {"id", id}, {"seq", sent_}});
        } else {
            require(visible_ && painted_ && desktop_);
            // Retire local authorizations for the old coordinates. No input
            // resumes until a fresh keyframe of the new epoch was painted.
            capture_ = painted_ = false;
            retired_ = pending_.size();
            desktop_->release();
            lease_.check();
            require(desktop_->select_display(id), "screen");
            selected_ = id;
            cursor_ = {-2, -2};
            video_.portrait = item.at("width") < item.at("height");
            require(peer_->settings(video_), "network");
            pipes_.event(j); // host checks the sharing bar against this display
            send(j);
        }
        if (streaming()) peer_->refresh();
        deadline_ = Clock::now() + 20s;
        refresh_ = Clock::now() + 1s;
    }

    // A viewer must echo each host pulse on the same ordered stream as
    // input. A delayed action cannot ride on a later echo. The host uses
    // its own send time (no clock synchronization) and a bounded queue.
    void heartbeat(Clock::time_point now) {
        if (!connected_ || options_.viewer || !options_.control) return;
        require(outstanding_.empty() || now < outstanding_.front().second, "timeout");
        if (now < next_pulse_) return;
        require(pulse_ < 0x7fffffff && outstanding_.size() < 10, "timeout");
        outstanding_.emplace_back(++pulse_, now + 2500ms);
        next_pulse_ = now + 400ms;
        send({{"type", "pulse"}, {"seq", pulse_}});
    }

    void pulse(const Json &j) {
        require(options_.control);
        if (options_.viewer) {
            require(j.at("seq") == ++pulse_);
            send(j);
        } else {
            require(!outstanding_.empty() && j.at("seq") == outstanding_.front().first);
            input_until_ = outstanding_.front().second;
            outstanding_.pop_front();
            require(Clock::now() < input_until_, "timeout");
        }
    }

    void subscribe(const Json &j) {
        const bool show = j.at("value").get<bool>();
        require(show != visible_ && subscriptions_.size() < 32);
        if (subscriptions_.empty()) next_subscription_ = Clock::now() + 15s;
        subscriptions_.push_back(show);
        visible_ = show;
        painted_ = false;
        ack_ = sent_;
        send(j);
    }

    void subscription(const Json &j) {
        const bool show = j.at("value").get<bool>();
        const auto now = Clock::now();
        if (show) advance_epoch();
        if (options_.viewer) {
            require(!subscriptions_.empty() && subscriptions_.front() == show);
            subscriptions_.pop_front();
            next_subscription_ = now + 15s;
            // Flush cached decoder output before granting fresh credits. The
            // first new frame must reach the canvas before input is restored.
            inbox_.picture();
            pipes_.event({{"type", "visible"}, {"value", show}, {"seq", sent_}});
            if (streaming()) peer_->refresh();
        } else {
            require(show != visible_);
            visible_ = show;
            painted_ = false;
            capture_ = false;
            if (desktop_) {
                desktop_->release();
                desktop_.reset();
            }
            retired_ = pending_.size();
            if (show) {
                open_screen();
                peer_->refresh();
            }
            send(j);
        }
        deadline_ = now + 20s;
        refresh_ = now + 1s;
    }

    void send(const Json &j) {
        for (const auto &payload : wire_->encode(j)) {
            lease_.check();
            require(peer_->send(payload.stream, payload.bytes) == SendResult::Sent, "network");
        }
    }

    void command(const std::string &packet) {
        if (packet[0] == 'S') {
            require(peer_->signal(packet.substr(1)), "invalid_signal");
            return;
        }
        if (packet[0] == 'D') {
            require(options_.data_only && connected_, "denied");
            outbox_.enqueue(packet.substr(1));
            return;
        }
        auto j = parse(packet);
        const auto kind = j.at("type").get<std::string>();
        if (kind == "stop") throw std::runtime_error("ended");
        if (kind == "ping") {
            pipes_.event({{"type", "pong"}});
            return;
        }
        require(!options_.data_only && connected_);
        if (options_.viewer) {
            if (kind == "visible") {
                subscribe(j);
            } else if (kind == "display") {
                request_display(j);
            } else if (kind == "ack") {
                require(streaming());
                const auto &seq = j.at("seq");
                require(j.size() == 2 && seq.is_number_unsigned() && seq > ack_ && seq <= sent_);
                ack_ = seq.get<std::uint32_t>();
                last_paint_ = Clock::now();
                deadline_ = last_paint_ + 20s;
                if (!painted_) {
                    send({{"type", "painted"}});
                    painted_ = true;
                }
            } else {
                if (kind == "quality" || kind == "video") {
                    send(j);
                    return;
                }
                require(options_.control && input(kind));
                // A release during a minimize race is already covered by
                // the ordered pause message and destruction of the desktop.
                if (!painted_ || !streaming()) return;
                if (kind != "release" && Clock::now() - last_paint_ > 2500ms) {
                    // Never replay an outdated position. A physical up must
                    // still cancel the corresponding drag or held modifier.
                    if ((kind == "key" || kind == "button") && j.at("down") == false)
                        send({{"type", "release"}});
                    return;
                }
                send(j);
            }
        } else if (kind == "capture") {
            require(j.size() == 1);
            capture_ = visible_;  // one grant at most, never accumulate capture work
        } else {
            require(kind == "apply" && j.size() == 2 && options_.control &&
                    !pending_.empty() && pending_.front().first == j.at("event"), "denied");
            require(Clock::now() < pending_.front().second, "timeout");
            if (retired_) {
                --retired_;
            } else {
                require(visible_ && painted_ && desktop_, "denied");
                lease_.check();
                desktop_->apply(pending_.front().first);
            }
            pending_.pop_front();
        }
    }

    void action(const Json &j, Clock::time_point received) {
        const auto kind = j.at("type").get<std::string>();
        if (kind == "pulse") {
            pulse(j);
        } else if (kind == "visible") {
            subscription(j);
        } else if (kind == "display") {
            switch_display(j);
        } else if (options_.viewer) {
            if (kind == "displays") {
                require(!video_.extended);
                displays_ = j.at("items");
                selected_ = j.at("selected").get<std::string>();
                video_.extended = true;
                pipes_.event(j);
            } else {
                require(kind == "cursor" || kind == "cursorhidden");
                if (streaming()) {
                    if (kind == "cursor") pipes_.event(j);
                    else pipes_.event({{"type", "cursor"}, {"x", -1}, {"y", -1}});
                }
            }
        } else if (kind == "features") {
            require(!video_.extended);
            video_.extended = true;
            require(peer_->settings(video_), "network");
            send(inventory());
            cursor_ = {-2, -2};
        } else if (kind == "painted") {
            require(!painted_ && visible_);
            painted_ = true;
        } else if (kind == "quality") {
            video_.quality = j.at("value").get<std::string>();
            require(peer_->settings(video_), "network");
        } else if (kind == "video") {
            require(video_.extended);
            video_.resolution = j.at("resolution").get<std::string>();
            video_.fps = j.at("fps").get<int>();
            require(peer_->settings(video_), "network");
        } else {
            // A peer cannot issue a local grant. The host application checks
            // that sharing is still visible and that its stop controls are
            // protected before echoing this exact action on the private pipe.
            require(visible_ && painted_ && options_.control && input(kind), "denied");
            require(pending_.size() < 192 && Clock::now() < received + 2s, "timeout");
            const auto expires = kind == "release" ? received + 2s
                                                    : std::min(input_until_, received + 2s);
            require(Clock::now() < expires, "timeout");
            pending_.emplace_back(j, expires);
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
            pipes_.event({{"type", "connected"}});
            if (!options_.data_only) {
                if (options_.viewer) send({{"type", "features"}});
                else open_screen();
            }
            deadline_ = Clock::now() + 20s;
            refresh_ = Clock::now() + 1s;
            break;
        case Item::Status:
            pipes_.packet('J', item.bytes);
            break;
        case Item::Data:
            require(connected_);
            if (options_.data_only) {
                require(item.stream == crossdesk::kFileStream, "data_stream");
                lease_.check();
                pipes_.packet('D', item.bytes);
                break;
            }
            for (const auto &event : wire_->decode(item.stream, item.bytes))
                action(event, item.created);
            break;
        }
    }

    void render() {
        auto image = inbox_.picture();
        // Video and ordered control are independent. A pre-pause decoder
        // callback can arrive after the resume reply, even after a cache flush.
        if (image.bytes.empty() || image.epoch != epoch_) return;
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
        const auto now = Clock::now();
        const auto interval = 1'000'000us / video_.ceiling();
        next_capture_ += interval;
        if (next_capture_ <= now) next_capture_ = now + interval;
        const auto [width, height] = video_.limits();
        auto image = desktop_->grab(width, height);
        if (image.bytes.empty()) return;
        image.epoch = epoch_;
        lease_.check();
        require(peer_->video(image), "video_send");
        const auto pos = desktop_->cursor();
        if (pos.x != cursor_.x || pos.y != cursor_.y) {
            if (pos.x == -1 && pos.y == -1) {
                if (video_.extended) send({{"type", "cursorhidden"}});
            } else send({{"type", "cursor"}, {"x", pos.x}, {"y", pos.y}});
            cursor_ = pos;
        }
    }

public:
    explicit Session(Pipes &pipes)
        : pipes_(pipes), options_(negotiate(pipes)), lease_(options_.lease),
          wire_(options_.data_only ? nullptr : open_wire()),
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
            if (!options_.data_only) CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.001, false);
#endif
            lease_.check();
            for (int i = 0; i < 32 && pipes_.pop(packet); ++i) command(packet);
            for (int i = 0; i < 32 && inbox_.pop(item); ++i) consume(item);
            const auto now = Clock::now();
            if (options_.data_only) {
                require(connected_ || now < deadline_, "timeout");
                outbox_.flush(*peer_, lease_);
                inbox_.wait(false);
                continue;
            }
            require((subscriptions_.empty() && selecting_.empty()) || now < next_subscription_, "timeout");
            // A minimized viewer may remain connected indefinitely. A visible
            // viewer must keep presenting fresh frames even if ICE stays up.
            if (!connected_ || (streaming() && (options_.viewer || !painted_)))
                require(now < deadline_, "timeout");
            require(pending_.empty() || now < pending_.front().second, "timeout");
            heartbeat(now);
            const bool can_paint = connected_ && options_.viewer && streaming() &&
                                   (!options_.control || pulse_) && sent_ - ack_ < 2;
            if (can_paint) {
                render();
                if (now >= refresh_) {
                    peer_->refresh();
                    refresh_ = now + 2s;
                }
            }
            if (capture_ && now >= next_capture_) {
                lease_.check();
                share();
            }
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
