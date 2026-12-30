// SPDX-License-Identifier: GPL-3.0-only
// Adapted from CrossDesk, copyright (c) 2024-2026 DI JUNKUN,
// revision 1c43b24c94ebd95339ab70a307167004d7efbe14.
// apps/desktop/src/platform/linux/{screen_capturer/screen_capturer_x11.cpp,
// input/keyboard/keyboard_capturer.cpp, input/keyboard/keyboard_text.cpp,
// input/mouse/mouse_controller.cpp}. Restricted to one supervised Xvfb.
#include "../desktop.h"

#include <keyboard_converter.h>
#include <keyboard_mapper.h>
#include <linux_evdev_keycode.h>
#include <libyuv.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdlib>
#include <iconv.h>
#include <map>
#include <mutex>
#include <stdexcept>
#include <string_view>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/XKBlib.h>
#include <X11/extensions/XTest.h>
#include <X11/keysym.h>
#include <x11_error_trap.h>
#ifndef DESK_NO_XSHM
#include <X11/extensions/XShm.h>
#include <sys/shm.h>
#endif

namespace desk {
namespace {

// The supervisor starts exactly one 24-bit Xvfb, polls its lifetime, and
// tears down the whole process group on stop or revocation.
constexpr int kWidth = 1920, kHeight = 1200;

void require(bool ok, const char* reason = "screen") {
    if (!ok) throw std::runtime_error(reason);
}

std::string environment(const char* name) {
    const char* value = std::getenv(name);
    require(value && *value, "permission");
    return value;
}

using Connection = std::unique_ptr<Display, decltype(&XCloseDisplay)>;

Connection private_display(pid_t supervisor) {
    const auto uid = geteuid();
    require(uid && uid == getuid() && getgid() == getegid() && supervisor > 1 &&
            getsid(0) == supervisor && getpgrp() == supervisor &&
            environment("JARVIS_X11_OWNER_PID") == std::to_string(supervisor), "permission");
    const auto name = environment("DISPLAY");
    const auto folder = environment("XDG_RUNTIME_DIR");
    const auto auth = environment("XAUTHORITY");
    constexpr std::string_view prefix = "/tmp/jarvis-desktop-";
    require(name.size() >= 2 && name.size() <= 8 && name.front() == ':' &&
            name.find_first_not_of("0123456789", 1) == std::string::npos &&
            folder.starts_with(prefix) && folder.size() > prefix.size() &&
            folder.find_first_not_of("abcdefghijklmnopqrstuvwxyz0123456789_", prefix.size()) ==
                std::string::npos && auth == folder + "/client.auth", "permission");
    struct stat dir{}, file{};
    require(lstat(folder.c_str(), &dir) == 0 && S_ISDIR(dir.st_mode) &&
            dir.st_uid == uid && (dir.st_mode & 0777) == 0700 &&
            lstat(auth.c_str(), &file) == 0 && S_ISREG(file.st_mode) &&
            file.st_uid == uid && file.st_nlink == 1 && (file.st_mode & 0777) == 0600,
            "permission");

    // No desktop discovery or implicit transport fallback. Recheck the
    // peer of this exact connection before reading any pixels or input.
    require(XInitThreads() != 0);
    Connection display(XOpenDisplay(("unix/" + name).c_str()), XCloseDisplay);
    require(display != nullptr);
    ucred peer{};
    socklen_t size = sizeof(peer);
    require(getsockopt(ConnectionNumber(display.get()), SOL_SOCKET, SO_PEERCRED,
                       &peer, &size) == 0 && size == sizeof(peer) && peer.uid == uid &&
            peer.pid > 1 && environment("JARVIS_XVFB_PID") == std::to_string(peer.pid) &&
            getppid() == supervisor, "permission");
    const std::string exe = "/proc/" + std::to_string(peer.pid) + "/exe";
    struct stat actual{}, expected{};
    require(stat(exe.c_str(), &actual) == 0 && stat("/usr/bin/Xvfb", &expected) == 0 &&
            actual.st_dev == expected.st_dev && actual.st_ino == expected.st_ino, "permission");
    return display;
}

struct DestroyImage {
    void operator()(XImage* image) const { XDestroyImage(image); }
};
using Image = std::unique_ptr<XImage, DestroyImage>;

#ifndef DESK_NO_XSHM
// Reuse an IPC_PRIVATE buffer on local X servers that support MIT-SHM.
// Attach failure leaves the ordinary XGetImage path available.
class SharedImage {
    Display* display_;
    XShmSegmentInfo segment_{};
    Image image_;
    bool attached_ = false;
public:
    explicit SharedImage(Display* display) : display_(display) {
        if (!XShmQueryExtension(display)) return;
        image_.reset(XShmCreateImage(display, DefaultVisual(display, 0), 24, ZPixmap,
                                     nullptr, &segment_, kWidth, kHeight));
        if (!image_ || image_->bytes_per_line != kWidth * 4) return;
        segment_.shmid = shmget(IPC_PRIVATE, kWidth * kHeight * 4, IPC_CREAT | 0600);
        if (segment_.shmid < 0) return;
        void* address = shmat(segment_.shmid, nullptr, 0);
        // Linux allows attaching a segment already marked for deletion.
        // The kernel frees it even if the worker is forcibly stopped.
        shmctl(segment_.shmid, IPC_RMID, nullptr);
        if (address == reinterpret_cast<void*>(-1)) return;
        image_->data = segment_.shmaddr = static_cast<char*>(address);
        crossdesk::ScopedX11ErrorTrap trap(display);
        attached_ = XShmAttach(display, &segment_) && !trap.SyncAndGetError();
    }
    ~SharedImage() {
        if (attached_) XShmDetach(display_, &segment_);
        if (image_) image_->data = nullptr;
        if (segment_.shmaddr) shmdt(segment_.shmaddr);
    }
    XImage* read(Window root) const {
        if (!attached_) return nullptr;
        crossdesk::ScopedX11ErrorTrap trap(display_);
        const bool ok = XShmGetImage(display_, root, image_.get(), 0, 0, AllPlanes);
        return ok && !trap.FinishAfterReply() ? image_.get() : nullptr;
    }
};
#endif

std::vector<KeySym> symbols(const std::string& utf8) {
    require(!utf8.empty() && utf8.size() <= 256, "protocol");
    std::array<wchar_t, 64> chars{};
    char* src = const_cast<char*>(utf8.data());
    char* dst = reinterpret_cast<char*>(chars.data());
    size_t remaining = utf8.size(), capacity = sizeof(chars);
    const auto cv = iconv_open("WCHAR_T", "UTF-8");
    require(cv != (iconv_t)-1, "unready");
    const auto result = iconv(cv, &src, &remaining, &dst, &capacity);
    iconv_close(cv);
    require(result == 0 && !remaining, "protocol");
    std::vector<KeySym> output;
    for (size_t i = 0; i < chars.size() - capacity / sizeof(wchar_t); ++i) {
        const auto ch = static_cast<uint32_t>(chars[i]);
        require(ch >= 0x20 && (ch < 0x7f || ch >= 0xa0) && (ch < 0xd800 || ch > 0xdfff) &&
                ch <= 0x10ffff, "protocol");
        output.push_back(ch <= 0xff || ch == XK_EuroSign ? ch : (0x01000000u | ch));
    }
    return output;
}

struct Key { int vk; KeyCode code; };

bool allowed_vk(int vk) {
    return (vk >= 'A' && vk <= 'Z') || (vk >= '0' && vk <= '9') ||
           (vk >= 0x70 && vk <= 0x7b) || (vk >= 0x20 && vk <= 0x28) ||
           (vk >= 0x10 && vk <= 0x12) || (vk >= 0xba && vk <= 0xc0) ||
           (vk >= 0xdb && vk <= 0xde) || vk == 0x5b || vk == 8 || vk == 9 ||
           vk == 13 || vk == 27 || vk == 45 || vk == 46;
}

// Match CrossDesk's VK -> X11 symbol -> physical evdev fallback order.
KeyCode keycode(Display* display, int vk, int low, int high) {
    if (vk >= 0x10 && vk <= 0x12) vk = 0xa0 + 2 * (vk - 0x10);
    const auto& table = crossdesk::vkCodeToX11KeySym;
    const auto found = table.find(vk);
    if (found != table.end()) {
        const auto code = XKeysymToKeycode(display, found->second);
        if (code) return code;
    }
    const int physical = crossdesk::ResolveLinuxEvdevKeycodeFromWindowsKey(vk, 0, false);
    return physical >= 0 && physical + 8 >= low && physical + 8 <= high
             ? static_cast<KeyCode>(physical + 8) : 0;
}

int coordinate(const Json& value, int count) {
    require(value.is_number(), "protocol");
    const double normalized = value.get<double>();
    require(normalized >= 0 && normalized <= 1, "protocol");
    return static_cast<int>(std::lround(normalized * (count - 1)));
}

class LinuxDesktop final : public Desktop {
    const pid_t supervisor_ = getppid();
    Connection connection_ = private_display(supervisor_);
    Display* const display_ = connection_.get();
    const Window root_ = DefaultRootWindow(display_);
    const bool control_;
    std::mutex mutex_;
    std::vector<uint8_t> scaled_;
#ifndef DESK_NO_XSHM
    SharedImage shared_{display_};
#endif
    std::map<std::string, Key> keys_;
    std::vector<Key> held_;
    std::array<bool, 8> buttons_{};
    int horizontal_ = 0, vertical_ = 0;
    std::vector<KeyCode> slots_;
    size_t next_ = 0;
    int key_width_ = 0;
    std::unique_ptr<KeySym, decltype(&XFree)> original_{nullptr, XFree};
    std::array<bool, 256> mapped_{};

    void prepare_input() {
        int event, error, major, minor;
        require(XTestQueryExtension(display_, &event, &error, &major, &minor), "permission");
        int low, high;
        XDisplayKeycodes(display_, &low, &high);
        require(low > 0 && low <= 128 && high >= 128 && high <= 255, "unready");
        std::array<bool, 256> reserved{};
        for (const auto& [vk, label] : crossdesk::KeyChord::Keys()) {
            if (!allowed_vk(vk)) continue;
            const auto code = keycode(display_, vk, low, high);
            if (!code) continue;
            std::string name = label;
            if (name == "Win") name = "Meta";
            if (name == "Enter") name = "Return";
            if (name == "Quote") name = "Apostrophe";
            if (name == "Backtick") name = "Grave";
            keys_.emplace(name, Key{vk, code});
            reserved[code] = true;
        }
        held_.reserve(keys_.size() + 1);
        std::unique_ptr<XModifierKeymap, decltype(&XFreeModifiermap)> modifiers(
            XGetModifierMapping(display_), XFreeModifiermap);
        require(modifiers != nullptr, "unready");
        for (int i = 0; i < 8 * modifiers->max_keypermod; ++i)
            reserved[modifiers->modifiermap[i]] = true;
        // These keycodes belong exclusively to the disposable virtual display.
        // Preserve its original rows for a handoff back to the X11 worker.
        original_.reset(XGetKeyboardMapping(display_, 128, high - 127, &key_width_));
        require(original_ && key_width_ > 0, "unready");
        for (int code = high; code >= 128; --code)
            if (!reserved[code]) slots_.push_back(static_cast<KeyCode>(code));
    }

    void key(Key key, bool down) {
        auto pressed = std::find_if(held_.begin(), held_.end(),
                                    [key](Key k) { return k.code == key.code; });
        if (down == (pressed != held_.end())) return;
        if (down) {
            // Suppress X server termination and virtual-terminal chords,
            // including when one of the modifiers is pressed last.
            const auto includes = [&](int vk) {
                return key.vk == vk || std::any_of(held_.begin(), held_.end(),
                                                   [vk](Key k) { return k.vk == vk; });
            };
            const auto special = [](Key k) {
                return k.vk == 8 || k.vk == 46 || (k.vk >= 0x70 && k.vk <= 0x7b);
            };
            if (includes(0x11) && includes(0x12) &&
                (special(key) || std::any_of(held_.begin(), held_.end(), special))) return;
        }
        require(XTestFakeKeyEvent(display_, key.code, down, CurrentTime), "permission");
        if (down) held_.push_back(key);
        else held_.erase(pressed);
    }

    void text(const std::string& value) {
        const auto chars = symbols(value);
        XkbStateRec state{};
        require(chars.size() <= slots_.size() &&
                XkbGetState(display_, XkbUseCoreKbd, &state) == Success &&
                !(state.mods & (ControlMask | Mod1Mask | Mod4Mask)), "protocol");
        std::vector<KeyCode> codes;
        for (KeySym sym : chars) {
            const KeyCode code = slots_[next_];
            next_ = (next_ + 1) % slots_.size();
            KeySym pair[] = {sym, sym};
            XChangeKeyboardMapping(display_, code, 2, pair, 1);
            mapped_[code] = true;
            codes.push_back(code);
        }
        // Commit the whole mapping before any client sees a key in this burst.
        XSync(display_, True);
        for (KeyCode code : codes) {
            key({0, code}, true);
            key({0, code}, false);
        }
    }

    void button(unsigned index, bool down) {
        if (buttons_[index] == down) return;
        require(XTestFakeButtonEvent(display_, index, down, CurrentTime), "permission");
        buttons_[index] = down;
    }

    void wheel(const Json& value, int& remainder, unsigned positive, unsigned negative) {
        require(value.is_number_integer() && value >= -2400 && value <= 2400, "protocol");
        remainder += value.get<int>();
        int steps = remainder / 120;
        remainder %= 120;
        const unsigned code = steps > 0 ? positive : negative;
        for (int i = 0; i < std::abs(steps); ++i) {
            button(code, true);
            button(code, false);
        }
    }

    void release_held() noexcept {
        for (unsigned i = 1; i < buttons_.size(); ++i)
            if (buttons_[i]) XTestFakeButtonEvent(display_, i, False, CurrentTime);
        for (auto it = held_.rbegin(); it != held_.rend(); ++it)
            XTestFakeKeyEvent(display_, it->code, False, CurrentTime);
        held_.clear();
        buttons_.fill(false);
        horizontal_ = vertical_ = 0;
        XFlush(display_);
    }

public:
    explicit LinuxDesktop(bool control) : control_(control) {
        XWindowAttributes attr{};
        require(ScreenCount(display_) == 1 && XGetWindowAttributes(display_, root_, &attr) &&
                attr.width == kWidth && attr.height == kHeight && attr.depth == 24 &&
                attr.visual && attr.visual->c_class == TrueColor);
        if (control_) prepare_input();
    }

    ~LinuxDesktop() override {
        release_held();
        for (const auto code : slots_) {
            if (mapped_[code])
                XChangeKeyboardMapping(display_, code, key_width_,
                                       original_.get() + (code - 128) * key_width_, 1);
        }
        XSync(display_, True);
    }

    Picture grab(int max_width, int max_height) override {
        std::lock_guard lock(mutex_);
        require(getppid() == supervisor_ && max_width >= 64 && max_height >= 64);
        // The fixed 16:10 display keeps its true aspect at every even scale.
        const int units = std::min({kWidth / 16, max_width / 16, max_height / 10});
        const int width = units * 16, height = units * 10;
        require(width >= 64 && height >= 64);
        Image owned;
        XImage* image = nullptr;
#ifndef DESK_NO_XSHM
        image = shared_.read(root_);
#endif
        if (!image) {
            crossdesk::ScopedX11ErrorTrap trap(display_);
            owned.reset(XGetImage(display_, root_, 0, 0, kWidth, kHeight, AllPlanes, ZPixmap));
            require(!trap.FinishAfterReply());
            image = owned.get();
        }
        require(image && image->data && image->width == kWidth && image->height == kHeight &&
                image->bits_per_pixel == 32 && image->byte_order == LSBFirst &&
                image->bytes_per_line == kWidth * 4 && image->green_mask == 0x00ff00);
        const bool abgr = image->red_mask == 0x0000ff && image->blue_mask == 0xff0000;
        require(abgr || (image->red_mask == 0xff0000 && image->blue_mask == 0x0000ff));
        const auto* pixels = reinterpret_cast<const uint8_t*>(image->data);
        int stride = image->bytes_per_line;
        if (width != kWidth) {
            scaled_.resize(size_t(width) * height * 4);
            require(libyuv::ARGBScale(pixels, stride, kWidth, kHeight, scaled_.data(), width * 4,
                                      width, height, libyuv::kFilterBox) == 0);
            pixels = scaled_.data();
            stride = width * 4;
        }
        Picture frame{width, height, {}};
        const size_t count = size_t(width) * height;
        frame.bytes.resize(count + count / 2);
        auto* y = frame.bytes.data();
        const auto convert = abgr ? libyuv::ABGRToNV12 : libyuv::ARGBToNV12;
        require(convert(pixels, stride, y, width, y + count, width, width, height) == 0);
        return frame;
    }

    Point cursor() override {
        std::lock_guard lock(mutex_);
        Window root, child;
        int x, y, local_x, local_y;
        unsigned mask;
        require(getppid() == supervisor_ &&
                XQueryPointer(display_, root_, &root, &child, &x, &y, &local_x, &local_y, &mask) &&
                root == root_);
        return {std::clamp(x, 0, kWidth - 1) / double(kWidth - 1),
                std::clamp(y, 0, kHeight - 1) / double(kHeight - 1)};
    }

    void apply(const Json& event) override {
        std::lock_guard lock(mutex_);
        require(getppid() == supervisor_ && control_, "permission");
        const auto kind = event.at("type").get<std::string>();
        if (kind == "release") {
            release_held();
            return;
        }
        if (kind == "key") {
            const auto entry = keys_.find(event.at("key").get<std::string>());
            require(entry != keys_.end(), "protocol");
            key(entry->second, event.at("down").get<bool>());
        } else if (kind == "text") {
            text(event.at("text").get_ref<const std::string&>());
        } else {
            require(kind == "move" || kind == "wheel" || kind == "button", "protocol");
            const int x = coordinate(event.at("x"), kWidth);
            const int y = coordinate(event.at("y"), kHeight);
            require(XTestFakeMotionEvent(display_, 0, x, y, CurrentTime), "permission");
            if (kind == "button") {
                const auto& which = event.at("button");
                const unsigned code = which == "left" ? 1 : which == "middle" ? 2 : which == "right" ? 3 : 0;
                require(code != 0, "protocol");
                button(code, event.at("down").get<bool>());
            } else if (kind == "wheel") {
                wheel(event.at("dy"), vertical_, 4, 5);
                wheel(event.at("dx"), horizontal_, 7, 6);
            }
        }
        XFlush(display_);
    }

    void release() noexcept override {
        std::lock_guard lock(mutex_);
        release_held();
    }
};
}  // namespace

std::unique_ptr<Desktop> open_desktop(bool control) {
    return std::make_unique<LinuxDesktop>(control);
}
}  // namespace desk
