// SPDX-License-Identifier: GPL-3.0-only
#pragma once
#include "desktop.h"
#include <chrono>
#include <condition_variable>
#include <deque>
#include <mutex>
#include <stdexcept>
#include <utility>

namespace desk {
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
inline constexpr std::size_t kQueueItems = 256, kQueueBytes = 1024 * 1024;

// SDK callbacks must not reenter MiniRTC or block on the UI. Retain the latest
// decoded frame, but never skip, reorder or replay actions and SDP.
struct Item {
    enum Kind { Signal, Connected, Data, Status } kind;
    std::string stream, bytes;
    Clock::time_point created = Clock::now();
};
class Inbox {
    std::mutex mutex_;
    std::condition_variable wake_;
    std::string error_;
    std::deque<Item> items_;
    std::size_t pending_ = 0;
    Picture last_;
    Clock::time_point next_report_{};
    std::string last_path_;

    bool add(Item entry) {
        std::lock_guard lock(mutex_);
        if (!error_.empty()) return false;
        if (items_.size() >= kQueueItems || pending_ + entry.bytes.size() > kQueueBytes) {
            error_ = "network";
            wake_.notify_one();
            return false;
        }
        pending_ += entry.bytes.size();
        items_.push_back(std::move(entry));
        wake_.notify_one();
        return true;
    }

public:
    Hooks hooks() {
        return {
            [this](const std::string &signal) { return add({Item::Signal, {}, signal}); },
            [this] { add({Item::Connected, {}, {}}); },
            [this](const std::string &reason) {
                std::lock_guard lock(mutex_);
                if (error_.empty()) error_ = reason;
                wake_.notify_one();
            },
            [this](const std::string &stream, const std::string &data) {
                add({Item::Data, stream, data});
            },
            [this](Picture frame) {
                std::lock_guard lock(mutex_);
                last_ = std::move(frame);
                wake_.notify_one();
            },
            [this](const Json &stats) {
                // The SDK serializes these callbacks. Only export local path
                // metadata to Jarvis. It never transits the control stream.
                const auto now = Clock::now();
                const auto &path = stats.at("path").get_ref<const std::string &>();
                if (path != last_path_ || now >= next_report_) {
                    last_path_ = path;
                    next_report_ = now + 1s;
                    add({Item::Status, {}, stats.dump()});
                }
            }
        };
    }

    bool pop(Item &item) {
        std::lock_guard lock(mutex_);
        if (!error_.empty()) throw std::runtime_error(error_);
        if (items_.empty()) return false;
        item = std::move(items_.front());
        items_.pop_front();
        pending_ -= item.bytes.size();
        return true;
    }
    Picture picture() {
        std::lock_guard lock(mutex_);
        return std::exchange(last_, Picture{});
    }
    void wait(bool allow_picture) {
        std::unique_lock lock(mutex_);
        wake_.wait_for(lock, 4ms, [&] {
            return !error_.empty() || !items_.empty() || (allow_picture && !last_.bytes.empty());
        });
    }
};
}  // namespace desk
