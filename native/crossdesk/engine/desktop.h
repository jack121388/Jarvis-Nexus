// SPDX-License-Identifier: GPL-3.0-only
#pragma once
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <utility>
#include <vector>
#include <nlohmann/json.hpp>

namespace desk {
using Json = nlohmann::json;
inline constexpr std::size_t kLinkLimit = 12 * 1024;
struct Options {
    std::string local_id, remote_id, session_id, local_address, remote_address;
    std::string managed_ice_json;
    bool relay_only = false;
    bool data_only = false;
    bool viewer = false;
    bool control = false;
    std::uint64_t lease = 0;
};
struct Picture {
    int width = 0;
    int height = 0;
    std::vector<std::uint8_t> bytes; // contiguous 8-bit NV12, even dimensions
    std::uint32_t epoch = 0; // original capture generation, carried through decoding
};
struct Point { double x = 0, y = 0; }; // normalized [0, 1] or {-1, -1} if outside
// One selected display per foreground sharing session. Capture and
// injection run only on explicit grants from the local application.
class Desktop {
public:
    virtual ~Desktop() = default;
    // Ordered session-local IDs and source dimensions, initially on the primary.
    virtual Json displays() = 0;
    virtual bool select_display(const std::string &id) = 0;
    virtual Picture grab(int max_width, int max_height) = 0; // empty bytes until first frame
    virtual Point cursor() = 0;
    virtual void apply(const Json &input) = 0; // validated move/button/wheel/text/key/release
    virtual void release() noexcept = 0; // release this session's own held inputs
};
std::unique_ptr<Desktop> open_desktop(bool control);
std::string primary_display(const Json &items); // validates the complete display list

struct Hooks {
    // The engine copies callback data before returning. Call from any SDK thread.
    std::function<bool(const std::string &)> signal; // normalized MiniRtcReceiveDirectSignal JSON
    std::function<void()> connected;
    std::function<void(const std::string &)> failed; // fixed reason/code, no secrets
    std::function<void(const std::string &, const std::string &)> data; // stream name, bytes
    std::function<void(Picture)> picture;
    std::function<void(const Json &)> stats;
};
enum class SendResult { Sent, WouldBlock, Failed };
struct VideoSettings {
    std::string quality = "auto", resolution = "auto";
    int fps = 0;  // 0 selects automatic cadence.
    bool extended = false;
    bool portrait = false;

    // Use original 1.1.1 bounds until the other endpoint confirms support.
    std::pair<int, int> limits() const {
        if (!extended) {
            if (quality == "smooth") return {960, 600};
            if (quality == "sharp") return {1920, 1200};
            return {1280, 800};
        }
        // libaom is built with a hard 2560 x 1600 decoder limit. The OS
        // capture adapter fits the actual source without stretching/upscaling.
        if (resolution == "720p" || (resolution == "auto" && quality == "smooth"))
            return portrait ? std::pair{720, 1280} : std::pair{1280, 720};
        if (resolution == "1080p" || (resolution == "auto" && quality == "auto"))
            return portrait ? std::pair{1080, 1600} : std::pair{1920, 1080};
        if (resolution == "1440p")
            return portrait ? std::pair{1440, 1600} : std::pair{2560, 1440};
        return {2560, 1600}; // native, or detail-priority automatic resolution
    }
    int ceiling() const { return extended ? (fps ? fps : 60) : 30; }
    bool operator==(const VideoSettings &) const = default;
};
class Peer {
public:
    virtual ~Peer() = default; // stop, unregister callbacks, close and destroy
    virtual bool signal(const std::string &message) = 0;
    virtual SendResult send(const std::string &stream, const std::string &bytes) = 0;
    virtual bool video(const Picture &image) = 0;
    virtual bool settings(const VideoSettings &settings) = 0;
    virtual void refresh() = 0;
};
std::unique_ptr<Peer> open_peer(const Options &, Hooks);
struct Payload { std::string stream, bytes; };
class Wire {
public:
    virtual ~Wire() = default;
    virtual std::vector<Payload> encode(const Json &event) = 0;
    virtual std::vector<Json> decode(const std::string &stream, const std::string &bytes) = 0;
};
std::unique_ptr<Wire> open_wire();
}  // namespace desk
