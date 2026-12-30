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
    int outputs = 0;
    int width() const { return info.rcMonitor.right; }
    int height() const { return info.rcMonitor.bottom; }

    bool primary() noexcept {
        handle = MonitorFromPoint({0, 0}, MONITOR_DEFAULTTONULL);
        info.cbSize = sizeof(info);
        outputs = GetSystemMetrics(SM_CMONITORS);
        return handle && outputs > 0 && GetMonitorInfoW(handle, &info) &&
            (info.dwFlags & MONITORINFOF_PRIMARY) &&
            info.rcMonitor.left == 0 && info.rcMonitor.top == 0 &&
            width() == GetSystemMetrics(SM_CXSCREEN) && height() == GetSystemMetrics(SM_CYSCREEN) &&
            width() >= 64 && height() >= 64 && width() <= 16384 && height() <= 16384 &&
            std::int64_t(width()) * height() <= 64 * 1024 * 1024;
    }

    bool current() const noexcept {
        Display now;
        return now.primary() && handle == now.handle && outputs == now.outputs &&
            EqualRect(&info.rcMonitor, &now.info.rcMonitor) &&
            lstrcmpiW(info.szDevice, now.info.szDevice) == 0;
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
    const bool control_;
    DWORD session_ = 0;
    Display display_;
    std::mutex mutex_;
    bool stopped_ = false;
    std::vector<Held> held_;
    crossdesk::CaptureDib dib_;
    std::vector<std::uint8_t> scaled_;
    Point last_cursor_{};

    void check() {
        if (stopped_) throw std::runtime_error("denied");
        const char *reason = nullptr;
        if (!interactive(session_)) reason = "locked";
        else if (!ordinary_token()) reason = "permission";
        else if (!display_.current()) reason = "screen";
        if (reason) {
            // An unlock or desktop change must never replay an earlier key-up.
            stopped_ = true;
            held_.clear();
            throw std::runtime_error(reason);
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

    void pointer(const Json &j, std::string_view kind) {
        // Without MOUSEEVENTF_VIRTUALDESK, absolute coordinates select only
        // the primary monitor. Position and action form one ordered batch.
        auto axis = [](const Json &v, int size) {
            const auto p = crossdesk::MouseDisplayCoordinate(coordinate(v), 0, size);
            return crossdesk::NormalizeAbsoluteMouseCoordinate(p, 0, size);
        };
        INPUT items[3]{mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)};
        items[0].mi.dx = axis(j.at("x"), display_.width());
        items[0].mi.dy = axis(j.at("y"), display_.height());
        if (kind == "button") {
            require(j.size() == 5);
            const bool down = j.at("down").get<bool>();
            const auto button = field(j, "button");
            if (button == "left")
                change(VK_LBUTTON, down, mouse(MOUSEEVENTF_LEFTDOWN), mouse(MOUSEEVENTF_LEFTUP), items);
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
        while (!held_.empty()) {
            send(&held_.back().up, 1);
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
        if (!dpi.previous || !display_.primary()) throw std::runtime_error("screen");
        held_.reserve(256);
    }

    ~WindowsDesktop() override { release(); }

    Picture grab(int max_width, int max_height) override {
        std::lock_guard guard(mutex_);
        PhysicalPixels dpi;
        if (!dpi.previous) throw std::runtime_error("screen");
        check();
        const int sw = display_.width(), sh = display_.height();
        max_width = std::min(max_width, 2560);
        max_height = std::min(max_height, 1600);
        require(max_width >= 64 && max_height >= 64);
        const double scale = std::min({1.0, double(max_width) / sw, double(max_height) / sh});
        const int width = static_cast<int>(std::lround(sw * scale)) & ~1;
        const int height = static_cast<int>(std::lround(sh * scale)) & ~1;
        if (width < 64 || height < 64) throw std::runtime_error("screen");

        HDC screen = GetDC(nullptr);
        if (!screen) throw std::runtime_error("screen");
        const bool copied = dib_.EnsureSize(sw, sh, screen) &&
            BitBlt(dib_.dc(), 0, 0, sw, sh, screen, 0, 0, SRCCOPY) && GdiFlush();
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
        if (PtInRect(&display_.info.rcMonitor, p))
            last_cursor_ = {double(p.x) / (display_.width() - 1), double(p.y) / (display_.height() - 1)};
        return last_cursor_;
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
        if (held_.empty()) return;
        PhysicalPixels dpi;
        if (dpi.previous) clear_held();
        else held_.clear();
    }
};

}  // namespace

std::unique_ptr<Desktop> open_desktop(bool control) {
    return std::make_unique<WindowsDesktop>(control);
}

}  // namespace desk
