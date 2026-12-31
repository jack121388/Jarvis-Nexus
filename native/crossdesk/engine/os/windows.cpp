// SPDX-License-Identifier: GPL-3.0-only
// Ordinary desktop capture and input adapted from CrossDesk, copyright
// (c) 2026 DI JUNKUN, revision 1c43b24c94ebd95339ab70a307167004d7efbe14.
// See screen_capturer_gdi.cpp and the Windows mouse and keyboard backends.
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0A00
#endif

#include "../desktop.h"

#include <windows.h>
#include <libyuv.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <functional>
#include <mutex>
#include <stdexcept>
#include <string_view>
#include <utility>

#include "absolute_mouse_coordinates.h"
#include "capture_dib.h"
#include "windows_input_marker.h"
#include "windows_keyboard_input.h"

namespace desk {
namespace {

// All screen measurements, including the cursor, refer to physical pixels.
// Restore the caller's DPI context even when a request fails.
struct PhysicalPixels {
    DPI_AWARENESS_CONTEXT previous =
        SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    PhysicalPixels() {
        if (!previous)
            previous = SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE);
    }
    ~PhysicalPixels() {
        if (previous) SetThreadDpiAwarenessContext(previous);
    }
};

bool ordinary_token() noexcept {
    HANDLE token = nullptr;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return false;
    TOKEN_ELEVATION elevation{};
    DWORD ui_access = 0, size = 0;
    const bool allowed =
        GetTokenInformation(token, TokenElevation, &elevation, sizeof(elevation), &size) &&
        !elevation.TokenIsElevated &&
        GetTokenInformation(token, TokenUIAccess, &ui_access, sizeof(ui_access), &size) &&
        !ui_access;
    CloseHandle(token);
    return allowed;
}

bool interactive(DWORD session) noexcept {
    if (!session || session == 0xffffffff || WTSGetActiveConsoleSessionId() != session)
        return false;
    // Query only this thread's own desktop. Never open or switch desktops.
    HDESK desktop = GetThreadDesktop(GetCurrentThreadId());
    WCHAR name[32]{};
    BOOL active = FALSE;
    return desktop &&
        GetUserObjectInformationW(desktop, UOI_NAME, name, sizeof(name), nullptr) &&
        lstrcmpiW(name, L"Default") == 0 &&
        GetUserObjectInformationW(desktop, UOI_IO, &active, sizeof(active), nullptr) &&
        active;
}

struct Display {
    HMONITOR handle = nullptr;
    MONITORINFOEXW info{};
    std::string id;
    int width() const { return info.rcMonitor.right - info.rcMonitor.left; }
    int height() const { return info.rcMonitor.bottom - info.rcMonitor.top; }
    bool primary() const { return (info.dwFlags & MONITORINFOF_PRIMARY) != 0; }

    bool current() const noexcept {
        MONITORINFOEXW now{};
        now.cbSize = sizeof(now);
        return GetMonitorInfoW(handle, &now) && info.dwFlags == now.dwFlags &&
            EqualRect(&info.rcMonitor, &now.rcMonitor) && lstrcmpiW(info.szDevice, now.szDevice) == 0;
    }
};

// Freeze the physical layout for this grant. A change anywhere can also
// change the meaning of an absolute mouse coordinate on an untouched screen.
struct Topology {
    std::vector<Display> outputs;
    int x = 0, y = 0, width = 0, height = 0;

    static BOOL CALLBACK collect(HMONITOR handle, HDC, LPRECT, LPARAM data) noexcept {
        auto &list = reinterpret_cast<Topology *>(data)->outputs;
        if (list.size() == list.capacity()) return FALSE;
        auto &display = list.emplace_back();
        display.handle = handle;
        display.info.cbSize = sizeof(display.info);
        return GetMonitorInfoW(handle, &display.info);
    }

    bool read() {
        const int count = GetSystemMetrics(SM_CMONITORS);
        if (count < 1 || count > 32) return false;
        outputs.reserve(count); // no allocations across the Win32 callback
        if (!EnumDisplayMonitors(nullptr, nullptr, collect, reinterpret_cast<LPARAM>(this)) ||
            outputs.size() != std::size_t(count)) return false;
        std::sort(outputs.begin(), outputs.end(), [](const Display &a, const Display &b) {
            if (a.primary() != b.primary()) return a.primary();
            const RECT &p = a.info.rcMonitor, &q = b.info.rcMonitor;
            return p.left != q.left ? p.left < q.left : p.top < q.top;
        });
        RECT bounds{};
        for (std::size_t i = 0; i < outputs.size(); ++i) {
            auto &display = outputs[i];
            const auto &rect = display.info.rcMonitor;
            const auto w = std::int64_t(rect.right) - rect.left;
            const auto h = std::int64_t(rect.bottom) - rect.top;
            if (w < 64 || h < 64 || w > 16384 || h > 16384 || w * h > 64 * 1024 * 1024 ||
                !display.info.szDevice[0] || display.primary() != (i == 0))
                return false;
            // A device key survives re-enumeration on resume. Keep system
            // device names, handles and the desktop layout off the wire.
            display.id = "win-" + std::to_string(std::hash<std::wstring_view>{}(display.info.szDevice));
            for (std::size_t j = 0; j < i; ++j) {
                const auto &prior = outputs[j];
                RECT overlap{};
                if (prior.id == display.id || IntersectRect(&overlap, &prior.info.rcMonitor, &rect))
                    return false;
            }
            UnionRect(&bounds, &bounds, &rect);
        }
        x = bounds.left;
        y = bounds.top;
        const auto w = std::int64_t(bounds.right) - x, h = std::int64_t(bounds.bottom) - y;
        // SendInput has exactly 65536 positions on each virtual axis.
        if (w > 65536 || h > 65536) return false;
        width = static_cast<int>(w);
        height = static_cast<int>(h);
        return outputs.front().info.rcMonitor.left == 0 && outputs.front().info.rcMonitor.top == 0 &&
            current();
    }

    bool current() const noexcept {
        return GetSystemMetrics(SM_CMONITORS) == static_cast<int>(outputs.size()) &&
            GetSystemMetrics(SM_XVIRTUALSCREEN) == x && GetSystemMetrics(SM_YVIRTUALSCREEN) == y &&
            GetSystemMetrics(SM_CXVIRTUALSCREEN) == width && GetSystemMetrics(SM_CYVIRTUALSCREEN) == height &&
            GetSystemMetrics(SM_CXSCREEN) == outputs.front().width() &&
            GetSystemMetrics(SM_CYSCREEN) == outputs.front().height() &&
            std::all_of(outputs.begin(), outputs.end(), [](const Display &d) { return d.current(); });
    }
};

void require(bool ok) {
    if (!ok) throw std::runtime_error("protocol");
}

std::string_view field(const Json &j, const char *name) {
    return j.at(name).get_ref<const std::string &>();
}

float coordinate(const Json &n) {
    require(n.is_number());
    const auto x = n.get<double>();
    require(std::isfinite(x) && x >= 0 && x <= 1);
    return static_cast<float>(x);
}

int wheel_delta(const Json &n) {
    require(n.is_number_integer() && std::abs(n.get<double>()) <= 2400);
    return n.get<int>();
}

int keycode(std::string_view key) {
    if (key.size() == 1 && ((key[0] >= 'A' && key[0] <= 'Z') ||
                            (key[0] >= '0' && key[0] <= '9'))) return key[0];
    if (key.size() == 2 && key[0] == 'F' && key[1] >= '1' && key[1] <= '9')
        return VK_F1 + key[1] - '1';
    static constexpr std::pair<std::string_view, int> names[] = {
        {"F10", VK_F10}, {"F11", VK_F11}, {"F12", VK_F12},
        {"Shift", VK_LSHIFT}, {"Ctrl", VK_LCONTROL}, {"Alt", VK_LMENU}, {"Meta", VK_LWIN},
        {"Space", VK_SPACE}, {"Backspace", VK_BACK}, {"Tab", VK_TAB}, {"Return", VK_RETURN},
        {"Esc", VK_ESCAPE}, {"Delete", VK_DELETE}, {"Home", VK_HOME}, {"End", VK_END},
        {"PageUp", VK_PRIOR}, {"PageDown", VK_NEXT}, {"Left", VK_LEFT}, {"Right", VK_RIGHT},
        {"Up", VK_UP}, {"Down", VK_DOWN}, {"Insert", VK_INSERT}, {"Minus", VK_OEM_MINUS},
        {"Equal", VK_OEM_PLUS}, {"BracketLeft", VK_OEM_4}, {"BracketRight", VK_OEM_6},
        {"Backslash", VK_OEM_5}, {"Semicolon", VK_OEM_1}, {"Apostrophe", VK_OEM_7},
        {"Comma", VK_OEM_COMMA}, {"Period", VK_OEM_PERIOD}, {"Slash", VK_OEM_2},
        {"Grave", VK_OEM_3}
    };
    for (auto [name, vk] : names) if (name == key) return vk;
    throw std::runtime_error("protocol");
}

INPUT mouse(DWORD flags, int delta = 0) {
    INPUT item{};
    item.type = INPUT_MOUSE;
    item.mi.dwFlags = flags;
    item.mi.mouseData = static_cast<DWORD>(delta);
    item.mi.dwExtraInfo = crossdesk::kInjectedMouseInputMarker;
    return item;
}

class WindowsDesktop final : public Desktop {
    struct Held { int vk; INPUT up; };
    struct Caption {
        // A non-null window with part zero consumes an uncertain press
        // and its release without activating a button.
        HWND window = nullptr;
        int part = 0;
        bool operator==(const Caption &) const = default;
    };
    const bool control_;
    DWORD session_ = 0;
    ULONG host_pid_ = 0;
    Caption pending_caption_;
    Topology topology_;
    const Display *display_ = nullptr;
    std::mutex mutex_;
    bool stopped_ = false;
    std::vector<Held> held_;
    crossdesk::CaptureDib dib_;
    std::vector<std::uint8_t> scaled_;

    void check_access() {
        if (stopped_) throw std::runtime_error("denied");
        const char *reason = nullptr;
        if (!interactive(session_)) reason = "locked";
        else if (!ordinary_token()) reason = "permission";
        if (reason) {
            // An unlock or desktop change must never replay an earlier key-up.
            stopped_ = true;
            pending_caption_ = {};
            held_.clear();
            throw std::runtime_error(reason);
        }
    }

    void check() {
        check_access();
        if (!topology_.current()) {
            clear_held();
            stopped_ = true;
            throw std::runtime_error("screen");
        }
    }

    void send(INPUT *items, UINT count) {
        check();
        const UINT sent = SendInput(count, items, sizeof(INPUT));
        if (sent == count) return;
        // A short Unicode commit can end between a down/up pair.
        if (sent < count && sent % 2 && items[sent].type == INPUT_KEYBOARD &&
            (items[sent].ki.dwFlags & KEYEVENTF_UNICODE))
            held_.push_back({VK_PACKET, items[sent]});
        // A caption click is batched as move, down, up. Clean up only a
        // press that was actually inserted before a short write.
        if (sent == 2 && count == 3 && items[1].type == INPUT_MOUSE &&
            items[1].mi.dwFlags == MOUSEEVENTF_LEFTDOWN)
            held_.push_back({VK_LBUTTON, items[2]});
        throw std::runtime_error("permission");
    }

    auto owned(int vk) {
        return std::find_if(held_.begin(), held_.end(), [vk](const Held &h) { return h.vk == vk; });
    }

    void change(int vk, bool down, INPUT press, INPUT lift, const INPUT *move = nullptr) {
        auto held = owned(vk);
        if (held == held_.end() && (!down || GetAsyncKeyState(vk) < 0)) return;
        // Allow keyboard repeat without acquiring a second ownership record.
        // Duplicate button-downs carry position, but must not add a click.
        INPUT items[2]{};
        UINT count = 0;
        if (move) items[count++] = *move;
        if (!move || !down || held == held_.end())
            items[count++] = down ? press : held->up;
        send(items, count);
        if (!down) held_.erase(held);
        else if (held == held_.end()) held_.push_back({vk, lift});
    }

    void key(int vk, bool down) {
        // Reject a secure-attention chord even if a local modifier is held.
        if (down && (vk == VK_LCONTROL || vk == VK_LMENU || vk == VK_DELETE)) {
            auto pressed = [&](int code, int physical) {
                return vk == code || owned(code) != held_.end() || GetAsyncKeyState(physical) < 0;
            };
            if (pressed(VK_LCONTROL, VK_CONTROL) && pressed(VK_LMENU, VK_MENU) &&
                pressed(VK_DELETE, VK_DELETE)) throw std::runtime_error("denied");
        }
        change(vk, down, crossdesk::BuildWindowsKeyboardInput(vk, true, 0, false),
               crossdesk::BuildWindowsKeyboardInput(vk, false, 0, false));
    }

    void text(std::string_view value) {
        require(!value.empty() && value.size() <= 256);
        WCHAR units[128];
        const int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, value.data(),
                                               static_cast<int>(value.size()), units, 128);
        require(length > 0);
        std::array<INPUT, 256> items{};
        int characters = 0;
        for (int i = 0; i < length; ++i) {
            const auto u = units[i];
            require(u >= 0x20 && !(u >= 0x7f && u <= 0x9f));
            if (u < 0xdc00 || u > 0xdfff) require(++characters <= 64);
            items[2 * i] = crossdesk::BuildWindowsKeyboardInput(VK_PACKET, true, u, false);
            items[2 * i + 1] = crossdesk::BuildWindowsKeyboardInput(VK_PACKET, false, u, false);
        }
        send(items.data(), static_cast<UINT>(2 * length));
    }

    Caption caption_at(POINT pt) const {
        if (!host_pid_) return {};
        HWND window = WindowFromPoint(pt);
        DWORD pid = 0;
        if (!window || !GetWindowThreadProcessId(window, &pid) || pid != host_pid_ ||
            !IsWindowEnabled(window)) return {};
        POINT local = pt;
        RECT client{};
        if (!GetClientRect(window, &client) || !ScreenToClient(window, &local))
            return {window, 0};
        if (PtInRect(&client, local)) return {};
        // DWM can report HTCAPTION for every button on an external hit
        // test. Ask for the individual screen rectangles, including the
        // actual DPI, layout direction and current maximized state.
        TITLEBARINFOEX title{};
        title.cbSize = sizeof(title);
        DWORD_PTR result = 0;
        // Never fall back to a separate button-down when the host is
        // busy, closed or covered while we were waiting for its layout.
        if (!SendMessageTimeoutW(window, WM_GETTITLEBARINFOEX, 0, reinterpret_cast<LPARAM>(&title),
                                 SMTO_ABORTIFHUNG | SMTO_BLOCK | SMTO_ERRORONEXIT, 40, &result) ||
            WindowFromPoint(pt) != window || !IsWindowEnabled(window))
            return {window, 0};
        // Indices 2 through 5 are minimize, maximize/restore, help and close.
        for (int i = 2; i <= CCHILDREN_TITLEBAR; ++i)
            if (!(title.rgstate[i] & (STATE_SYSTEM_INVISIBLE | STATE_SYSTEM_UNAVAILABLE)) &&
                PtInRect(&title.rgrect[i], pt)) return {window, i};
        return {};
    }

    void left_button(bool down, POINT pt, INPUT move) {
        // Win32 tracks a caption button in a mouse-only loop. Starting
        // that loop in our own host can prevent Qt from authorizing the
        // corresponding up. Keep both grants in order, then insert the
        // pair together only if the release is over the original button.
        if (pending_caption_.window) {
            if (down) return;
            const auto original = std::exchange(pending_caption_, Caption{});
            if (original.part && caption_at(pt) == original && GetAsyncKeyState(VK_LBUTTON) >= 0) {
                INPUT click[]{move, mouse(MOUSEEVENTF_LEFTDOWN), mouse(MOUSEEVENTF_LEFTUP)};
                send(click, 3);
            }
            return;
        }
        if (down && owned(VK_LBUTTON) == held_.end() && GetAsyncKeyState(VK_LBUTTON) >= 0) {
            pending_caption_ = caption_at(pt);
            if (pending_caption_.window) {
                send(&move, 1);
                return;
            }
        }
        change(VK_LBUTTON, down, mouse(MOUSEEVENTF_LEFTDOWN), mouse(MOUSEEVENTF_LEFTUP), &move);
    }

    void pointer(const Json &j, std::string_view kind) {
        // Hit testing takes physical screen coordinates. Only SendInput
        // needs the final conversion into the entire virtual desktop.
        const RECT &r = display_->info.rcMonitor;
        const POINT pt{crossdesk::MouseDisplayCoordinate(coordinate(j.at("x")), r.left, display_->width()),
                       crossdesk::MouseDisplayCoordinate(coordinate(j.at("y")), r.top, display_->height())};
        INPUT items[3]{mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)};
        items[0].mi.dx = crossdesk::NormalizeAbsoluteMouseCoordinate(pt.x, topology_.x, topology_.width);
        items[0].mi.dy = crossdesk::NormalizeAbsoluteMouseCoordinate(pt.y, topology_.y, topology_.height);
        if (kind == "button") {
            require(j.size() == 5);
            const bool down = j.at("down").get<bool>();
            const auto button = field(j, "button");
            if (button == "left")
                left_button(down, pt, items[0]);
            else if (button == "right")
                change(VK_RBUTTON, down, mouse(MOUSEEVENTF_RIGHTDOWN), mouse(MOUSEEVENTF_RIGHTUP), items);
            else if (button == "middle")
                change(VK_MBUTTON, down, mouse(MOUSEEVENTF_MIDDLEDOWN), mouse(MOUSEEVENTF_MIDDLEUP), items);
            else throw std::runtime_error("protocol");
            return;
        }
        UINT count = 1;
        if (kind == "wheel") {
            require(j.size() == 5);
            if (int dy = wheel_delta(j.at("dy"))) items[count++] = mouse(MOUSEEVENTF_WHEEL, dy);
            if (int dx = wheel_delta(j.at("dx"))) items[count++] = mouse(MOUSEEVENTF_HWHEEL, dx);
        } else require(kind == "move" && j.size() == 3);
        send(items, count);
    }

    void release_owned() {
        pending_caption_ = {};
        while (!held_.empty()) {
            // An unplug invalidates positions, but a held key or button
            // still needs its position-free up on the same active desktop.
            check_access();
            if (SendInput(1, &held_.back().up, sizeof(INPUT)) != 1) {
                // release() is noexcept. Do not let a subsequent monitor
                // switch continue a drag or modifier whose up was refused.
                stopped_ = true;
                held_.clear();
                throw std::runtime_error("permission");
            }
            held_.pop_back();
        }
    }

    void clear_held() noexcept {
        try {
            release_owned();
        } catch (...) {
            // Never retry failed releases after the active desktop changes.
            held_.clear();
        }
    }

public:
    explicit WindowsDesktop(bool control) : control_(control) {
        PhysicalPixels dpi;
        if (!ProcessIdToSessionId(GetCurrentProcessId(), &session_) || !interactive(session_))
            throw std::runtime_error("locked");
        if (!ordinary_token()) throw std::runtime_error("permission");
        if (!dpi.previous || !topology_.read()) throw std::runtime_error("screen");
        display_ = &topology_.outputs.front();
        // The writer of the private command pipe is the sharing app.
        // Other applications keep their ordinary press and drag behavior.
        if (!GetNamedPipeClientProcessId(GetStdHandle(STD_INPUT_HANDLE), &host_pid_))
            host_pid_ = 0;
        held_.reserve(256);
    }

    ~WindowsDesktop() override { release(); }

    Json displays() override {
        std::lock_guard guard(mutex_);
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        auto list = Json::array();
        for (const auto &d : topology_.outputs)
            list.push_back({{"id", d.id}, {"primary", d.primary()},
                            {"width", d.width()}, {"height", d.height()}});
        return list;
    }

    bool select_display(const std::string &id) override {
        std::lock_guard guard(mutex_);
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        for (const auto &d : topology_.outputs) {
            if (d.id != id) continue;
            if (display_ != &d) {
                release_owned();
                check();
                dib_.Reset();
                display_ = &d;
            }
            return true;
        }
        return false;
    }

    Picture grab(int max_width, int max_height) override {
        std::lock_guard guard(mutex_);
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        const int sw = display_->width(), sh = display_->height();
        max_width = std::min(max_width, 2560);
        max_height = std::min(max_height, 1600);
        require(max_width >= 64 && max_height >= 64);
        const double scale = std::min({1.0, double(max_width) / sw, double(max_height) / sh});
        const int width = static_cast<int>(std::lround(sw * scale)) & ~1;
        const int height = static_cast<int>(std::lround(sh * scale)) & ~1;
        if (width < 64 || height < 64) throw std::runtime_error("screen");

        HDC screen = GetDC(nullptr);
        if (!screen) throw std::runtime_error("screen");
        const RECT &r = display_->info.rcMonitor;
        const bool copied = dib_.EnsureSize(sw, sh, screen) &&
            BitBlt(dib_.dc(), 0, 0, sw, sh, screen, r.left, r.top, SRCCOPY) && GdiFlush();
        ReleaseDC(nullptr, screen);
        check();
        if (!copied) throw std::runtime_error("screen");

        // CrossDesk's top-down 32-bit DIB has libyuv ARGB byte order on Windows.
        const std::uint8_t *pixels = dib_.bits();
        if (width != sw || height != sh) {
            scaled_.resize(std::size_t(width) * height * 4);
            if (libyuv::ARGBScale(pixels, sw * 4, sw, sh, scaled_.data(), width * 4,
                                  width, height, libyuv::kFilterBilinear))
                throw std::runtime_error("screen");
            pixels = scaled_.data();
        }
        Picture frame{width, height, {}};
        const auto plane = std::size_t(width) * height;
        frame.bytes.resize(plane + plane / 2);
        auto *y = frame.bytes.data();
        if (libyuv::ARGBToNV12(pixels, width * 4, y, width, y + plane, width, width, height))
            throw std::runtime_error("screen");
        check();
        return frame;
    }

    Point cursor() override {
        std::lock_guard guard(mutex_);
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        POINT p;
        if (!GetCursorPos(&p)) throw std::runtime_error("screen");
        check();
        const RECT &r = display_->info.rcMonitor;
        if (!PtInRect(&r, p)) return {-1, -1};
        return {double(p.x - r.left) / (display_->width() - 1),
                double(p.y - r.top) / (display_->height() - 1)};
    }

    void apply(const Json &input) override {
        std::lock_guard guard(mutex_);
        if (!control_) throw std::runtime_error("denied");
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        try {
            const auto kind = field(input, "type");
            if (kind == "release") {
                require(input.size() == 1);
                release_owned();
            } else if (kind == "key") {
                require(input.size() == 3);
                key(keycode(field(input, "key")), input.at("down").get<bool>());
            } else if (kind == "text") {
                require(input.size() == 2);
                text(field(input, "text"));
            } else pointer(input, kind);
        } catch (const Json::exception &) {
            clear_held();
            stopped_ = true;
            throw std::runtime_error("protocol");
        } catch (...) {
            clear_held();
            stopped_ = true;
            throw;
        }
    }

    void release() noexcept override {
        std::lock_guard guard(mutex_);
        pending_caption_ = {};
        if (held_.empty()) return;
        PhysicalPixels dpi;
        if (dpi.previous) {
            clear_held();
        } else {
            stopped_ = true;
            held_.clear();
        }
    }
};

}  // namespace

std::unique_ptr<Desktop> open_desktop(bool control) {
    return std::make_unique<WindowsDesktop>(control);
}

}  // namespace desk
