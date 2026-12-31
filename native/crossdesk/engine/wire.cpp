// SPDX-License-Identifier: GPL-3.0-only
#include "desktop.h"

#include <preview_subscription.h>
#include <remote_action.h>
#include <stream_names.h>

#include <cmath>
#include <set>
#include <stdexcept>
#include <string_view>
#include <utility>

namespace desk {
namespace {
namespace cd = crossdesk;

// Keep input, release and the first presentation barrier on one ordered
// MiniRTC stream. Delivery on separate reliable streams is not ordered.
constexpr char painted[] = R"({"type":"painted"})";
constexpr std::size_t max_message = 8192;
// 1.1.1 accepts and ignores the opaque request ID of a normal automatic
// quality request. Only a viewer sends this marker. A new host responds on
// this authenticated ordered stream, never in SDP or on a data-only peer.
constexpr std::uint32_t video_v1 = 0x4a565301; // JVS, version 1

[[noreturn]] void invalid() { throw std::runtime_error("protocol"); }
void check(bool condition) {
    if (!condition) invalid();
}

int integer(const Json &value, int low, int high) {
    check(value.is_number_integer());
    if (value.is_number_unsigned()) check(value.get<std::uint64_t>() <= std::uint64_t(high));
    const auto n = value.get<std::int64_t>();
    check(n >= low && n <= high);
    return static_cast<int>(n);
}

float coordinate(const Json &value) {
    check(value.is_number());
    const double n = value.get<double>();
    check(std::isfinite(n) && n >= 0 && n <= 1);
    return static_cast<float>(n);
}

// CrossDesk transmits virtual keys on all platforms. Jarvis already applies
// the target-specific Ctrl/Command mapping in the viewer.
struct Key { std::string_view name; std::size_t vk; };
constexpr Key keys[] = {
    {"Backspace", 8}, {"Tab", 9}, {"Return", 13}, {"Shift", 16}, {"Ctrl", 17},
    {"Alt", 18}, {"Esc", 27}, {"Space", 32}, {"PageUp", 33}, {"PageDown", 34},
    {"End", 35}, {"Home", 36}, {"Left", 37}, {"Up", 38}, {"Right", 39}, {"Down", 40},
    {"Insert", 45}, {"Delete", 46}, {"Meta", 91},
    {"F1", 112}, {"F2", 113}, {"F3", 114}, {"F4", 115}, {"F5", 116}, {"F6", 117},
    {"F7", 118}, {"F8", 119}, {"F9", 120}, {"F10", 121}, {"F11", 122}, {"F12", 123},
    {"Semicolon", 186}, {"Equal", 187}, {"Comma", 188}, {"Minus", 189},
    {"Period", 190}, {"Slash", 191}, {"Grave", 192}, {"BracketLeft", 219},
    {"Backslash", 220}, {"BracketRight", 221}, {"Apostrophe", 222},
};

bool literal(std::size_t vk) {
    return ('A' <= vk && vk <= 'Z') || ('0' <= vk && vk <= '9');
}

std::size_t virtual_key(std::string_view name) {
    if (name.size() == 1 && literal(name.front())) return name.front();
    for (const auto &key : keys) if (key.name == name) return key.vk;
    invalid();
}

std::string key_name(std::size_t vk) {
    if (literal(vk)) return std::string(1, static_cast<char>(vk));
    for (const auto &key : keys) if (key.vk == vk) return std::string(key.name);
    invalid();
}

void check_text(std::string_view text) {
    // nlohmann validates UTF-8 on parse/dump. Count scalar values and
    // exclude C0/C1 controls just as the native desktop input path does.
    check(!text.empty() && text.size() <= 64 * 4);
    unsigned count = 0;
    unsigned char previous = 0;
    for (unsigned char c : text) {
        check(c >= 0x20 && c != 0x7f && !(previous == 0xc2 && c < 0xa0));
        if ((c & 0xc0) != 0x80) check(++count <= 64);
        previous = c;
    }
}

const std::string &display_id(const Json &value) {
    const auto &id = value.get_ref<const std::string &>();
    check(!id.empty() && id.size() <= 96);
    for (unsigned char c : id) check(c >= 0x21 && c <= 0x7e);
    return id;
}

void extension(const Json &event) {
    const auto &type = event.at("type");
    if (type == "displays") {
        check(event.size() == 3 && event.at("selected") == primary_display(event.at("items")));
    } else if (type == "display") {
        check(event.size() == 2);
        display_id(event.at("id"));
    } else if (type == "video") {
        const auto &mode = event.at("resolution");
        const int fps = integer(event.at("fps"), 0, 60);
        check(event.size() == 3 && (mode == "auto" || mode == "native" ||
              mode == "720p" || mode == "1080p" || mode == "1440p") &&
              (fps == 0 || fps == 15 || fps == 30 || fps == 60));
    } else {
        check(type == "cursorhidden" && event.size() == 1);
    }
}

Payload packet(const cd::RemoteAction &action) {
    auto bytes = action.to_json();
    check(!bytes.empty() && bytes.size() <= max_message);
    return {cd::kControlStream, std::move(bytes)};
}

std::vector<Payload> mouse(const Json &event, const std::string &kind) {
    cd::RemoteAction action{};
    action.type = cd::mouse;
    action.m = {};
    action.m.x = coordinate(event.at("x"));
    action.m.y = coordinate(event.at("y"));
    if (kind == "move") {
        check(event.size() == 3);
        action.m.flag = cd::move;
    } else if (kind == "button") {
        check(event.size() == 5 && event.at("down").is_boolean());
        const bool down = event.at("down").get<bool>();
        const auto &button = event.at("button");
        if (button == "left") action.m.flag = down ? cd::left_down : cd::left_up;
        else if (button == "right") action.m.flag = down ? cd::right_down : cd::right_up;
        else if (button == "middle") action.m.flag = down ? cd::middle_down : cd::middle_up;
        else invalid();
    } else {
        check(kind == "wheel" && event.size() == 5);
        // wheel_delta is in Qt's 1/120-notch units. CrossDesk's legacy s
        // field counts whole notches and would amplify high-resolution input.
        std::vector<Payload> result;
        const int dx = integer(event.at("dx"), -2400, 2400);
        const int dy = integer(event.at("dy"), -2400, 2400);
        if (dy) {
            action.m.flag = cd::wheel_vertical;
            action.m.wheel_delta = dy;
            result.push_back(packet(action));
        }
        if (dx) {
            action.m.flag = cd::wheel_horizontal;
            action.m.wheel_delta = dx;
            result.push_back(packet(action));
        }
        return result;
    }
    return {packet(action)};
}

Json mouse_event(const cd::RemoteAction &action) {
    const auto &m = action.m;
    check(!m.relative && action.mouse_display == -1 && !action.mouse_click_compatibility &&
          !action.focus_request && !m.s && m.x >= 0 && m.x <= 1 && m.y >= 0 && m.y <= 1);
    Json event{{"x", m.x}, {"y", m.y}};
    if (m.flag == cd::move) {
        event["type"] = "move";
    } else if (m.flag >= cd::left_down && m.flag <= cd::middle_up) {
        constexpr const char *buttons[] = {"left", "right", "middle"};
        event["type"] = "button";
        event["button"] = buttons[cd::MouseButtonIndex(m.flag)];
        event["down"] = !cd::IsMouseButtonUp(m.flag);
    } else {
        check(m.flag == cd::wheel_horizontal || m.flag == cd::wheel_vertical);
        check(m.wheel_delta && m.wheel_delta >= -2400 && m.wheel_delta <= 2400);
        event["type"] = "wheel";
        event["dx"] = m.flag == cd::wheel_horizontal ? m.wheel_delta : 0;
        event["dy"] = m.flag == cd::wheel_vertical ? m.wheel_delta : 0;
    }
    return event;
}

class SessionWire final : public Wire {
    enum class Features { Legacy, Offered, Requested, Active };
    Features features_ = Features::Legacy;
    bool sent_paint_ = false, received_paint_ = false;
    std::uint32_t cursor_seq_ = 0, release_seq_ = 0, quality_seq_ = 0;
    std::uint32_t preview_seq_ = 0;
    int quality_ = 1;

public:
    std::vector<Payload> encode(const Json &event) override try {
        const auto kind = event.at("type").get<std::string>();
        if (kind == "pulse") {
            check(event.size() == 2);
            integer(event.at("seq"), 1, 0x7fffffff);
            return {{cd::kControlStream, event.dump()}};
        }
        if (kind == "painted") {
            check(!sent_paint_ && event.size() == 1);
            sent_paint_ = true;
            return {{cd::kControlStream, painted}};
        }
        if (kind == "visible") {
            // A window can be minimized before its first paint. Keep this
            // subscription ordered after any release, independent of input.
            check(event.size() == 2 && event.at("value").is_boolean());
            sent_paint_ = false;
            auto request = cd::PreviewSubscription::Interactive(quality_, 30, 0);
            request.request_id = ++preview_seq_;
            if (!event.at("value").get<bool>()) request.fps = 0;
            return {{cd::kControlStream, request.ToJson().dump()}};
        }
        cd::RemoteAction action{};
        if (kind == "features") {
            check(event.size() == 1 && features_ == Features::Legacy && !quality_seq_);
            features_ = Features::Offered;
            action.type = cd::video_settings;
            action.vs = {1, 30, 0, video_v1, false};
        } else if (kind == "displays" || kind == "display" || kind == "video" ||
                   kind == "cursorhidden") {
            extension(event);
            if (kind == "displays") {
                check(features_ == Features::Requested);
                features_ = Features::Active;
            } else check(features_ == Features::Active);
            if (kind == "display") sent_paint_ = false;
            auto bytes = event.dump();
            check(bytes.size() < max_message);
            return {{cd::kControlStream, std::move(bytes)}};
        } else if (kind == "cursor") {
            check(event.size() == 3);
            action.type = cd::cursor_state;
            action.cs = {};
            action.cs.seq = ++cursor_seq_;
            action.cs.visible = action.cs.position_valid = action.cs.position_update = true;
            action.cs.render_mode = cd::CursorRenderMode::separate;
            action.cs.x = coordinate(event.at("x"));
            action.cs.y = coordinate(event.at("y"));
        } else if (kind == "quality") {
            check(event.size() == 2);
            const auto &value = event.at("value");
            check(value == "auto" || value == "sharp" || value == "smooth");
            quality_ = value == "smooth" ? 0 : value == "sharp" ? 2 : 1;
            action.type = cd::video_settings;
            action.vs = {quality_, 30, 0, ++quality_seq_, false};
        } else if (kind == "release") {
            // An empty key snapshot releases all held keys and mouse buttons
            // for this session. Never synthesize a second batch of key ups.
            check(event.size() == 1);
            action.type = cd::keyboard_state;
            action.ks = {};
            action.ks.seq = ++release_seq_;
        } else {
            check(sent_paint_);
            if (kind == "move" || kind == "button" || kind == "wheel") return mouse(event, kind);
            if (kind == "key") {
                check(event.size() == 3 && event.at("down").is_boolean());
                action.type = cd::keyboard;
                action.k = {virtual_key(event.at("key").get<std::string>()), 0, false,
                            event.at("down").get<bool>() ? cd::key_down : cd::key_up};
            } else if (kind == "text") {
                check(event.size() == 2);
                action.type = cd::text_input;
                action.text = event.at("text").get<std::string>();
                check_text(action.text);
            } else invalid();
        }
        return {packet(action)};
    } catch (const Json::exception &) {
        invalid();
    }

    std::vector<Json> decode(const std::string &stream, const std::string &bytes) override try {
        check(stream == cd::kControlStream && !bytes.empty() && bytes.size() <= max_message);
        if (bytes == painted) {
            check(!received_paint_);
            received_paint_ = true;
            return {Json{{"type", "painted"}}};
        }
        // Only selection of an existing display is allowed. Never dispatch
        // desktop service, privacy, clipboard, file or OS display changes.
        const auto envelope = Json::parse(bytes, [](int depth, Json::parse_event_t, Json &value) {
            check(depth <= 3);
            if (value.is_number_float()) coordinate(value);
            return true;
        });
        if (envelope.at("type") == "pulse") {
            check(envelope.size() == 2 && envelope.dump() == bytes);
            integer(envelope.at("seq"), 1, 0x7fffffff);
            return {envelope};
        }
        const auto &kind = envelope.at("type");
        if (kind == "displays" || kind == "display" || kind == "video" || kind == "cursorhidden") {
            check(bytes.size() < max_message && envelope.dump() == bytes);
            extension(envelope);
            if (kind == "displays") {
                check(features_ == Features::Offered);
                features_ = Features::Active;
            } else check(features_ == Features::Active);
            if (kind == "display") received_paint_ = false;
            return {envelope};
        }
        if (envelope.at("type") == "deskhub_preview") {
            const auto request = cd::PreviewSubscription::Parse(envelope);
            // Only pause and interactive resume are part of this channel.
            // The upstream 60 sentinel selects interactive mode at 30 fps.
            check(request && (request->fps == 0 || request->fps == 60) &&
                  request->version == 1 && request->frame_rate == 30 &&
                  !request->preference && !request->audio && !request->max_bitrate_bps &&
                  request->ToJson().dump() == bytes);
            received_paint_ = false;
            return {Json{{"type", "visible"}, {"value", request->fps != 0}}};
        }
        check(envelope.size() == 2);
        const int type = integer(envelope.at("type"), 0, cd::text_input);
        if (type == cd::keyboard) {
            const auto &key = envelope.at("keyboard");
            integer(key.at("flag"), cd::key_down, cd::key_up);
            integer(key.at("key_value"), 0, 255);
        } else if (type == cd::keyboard_state) {
            const auto &held = envelope.at("keyboard_state").at("pressed_keys");
            check(held.is_array() && held.empty());
        } else {
            check(type == cd::mouse || type == cd::cursor_state ||
                  type == cd::video_settings || type == cd::text_input);
        }
        cd::RemoteAction action{};
        // Both ends use the same serializer. Require its exact representation
        // to reject duplicate keys, ignored fields and lossy numeric casts.
        check(action.from_json(bytes) && action.to_json() == bytes);
        switch (action.type) {
        case cd::cursor_state:
            check(action.cs.visible && action.cs.position_valid && action.cs.position_update &&
                  action.cs.display_id == 0 && !action.cs.image_id);
            return {Json{{"type", "cursor"}, {"x", action.cs.x}, {"y", action.cs.y}}};
        case cd::video_settings: {
            check(action.vs.frame_rate == 30 && !action.vs.preference && !action.vs.accepted);
            if (action.vs.request_id == video_v1) {
                check(features_ == Features::Legacy && action.vs.quality == 1);
                features_ = Features::Requested;
                return {Json{{"type", "features"}}};
            }
            constexpr const char *profiles[] = {"smooth", "auto", "sharp"};
            return {Json{{"type", "quality"}, {"value", profiles[action.vs.quality]}}};
        }
        case cd::keyboard_state:
            check(!action.ks.pressed_count && action.keyboard_locks.Empty());
            return {Json{{"type", "release"}}};
        case cd::mouse:
            check(received_paint_);
            return {mouse_event(action)};
        case cd::keyboard:
            check(received_paint_ && !action.k.scan_code && !action.k.extended);
            return {Json{{"type", "key"}, {"key", key_name(action.k.key_value)},
                         {"down", action.k.flag == cd::key_down}}};
        case cd::text_input:
            check(received_paint_);
            check_text(action.text);
            return {Json{{"type", "text"}, {"text", action.text}}};
        default:
            invalid();
        }
    } catch (const Json::exception &) {
        invalid();
    }
};
}  // namespace

std::string primary_display(const Json &items) {
    check(items.is_array() && !items.empty() && items.size() <= 32);
    std::set<std::string> ids;
    std::string primary;
    for (const auto &item : items) {
        check(item.is_object() && item.size() == (item.contains("name") ? 5 : 4));
        const auto &id = display_id(item.at("id"));
        check(ids.insert(id).second);
        integer(item.at("width"), 64, 32768);
        integer(item.at("height"), 64, 32768);
        if (item.at("primary").get<bool>()) {
            check(primary.empty());
            primary = id;
        }
        if (item.contains("name")) {
            const auto &name = item.at("name").get_ref<const std::string &>();
            check(!name.empty() && name.size() <= 96);
            unsigned char previous = 0;
            for (unsigned char c : name) {
                check(c >= 0x20 && c != 0x7f && !(previous == 0xc2 && c < 0xa0));
                previous = c;
            }
        }
    }
    check(!primary.empty());
    return primary;
}

std::unique_ptr<Wire> open_wire() { return std::make_unique<SessionWire>(); }
}  // namespace desk
