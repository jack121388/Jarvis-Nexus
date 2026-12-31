// SPDX-License-Identifier: GPL-3.0-only
// Adapted from CrossDesk, apps/desktop/src/platform/macos/
//   screen_capturer/screen_capturer_sck_impl.mm,
//   screen_lock.cpp (Copyright (c) 2026 by DI JUNKUN, All Rights Reserved.),
//   input/mouse/mouse_controller.cpp, input/keyboard/keyboard_capturer.cpp
// and deps/submodules/minirtc/src/media/resolution_adapter/nv12_scaler.cpp.
// Preserve the upstream capture implementation's WebRTC notice:
/*
 *  Copyright (c) 2024 The WebRTC project authors. All Rights Reserved.
 *
 *  Use of this source code is governed by a BSD-style license
 *  that can be found in the LICENSE file in the root of the source
 *  tree. An additional intellectual property rights grant can be found
 *  in the file PATENTS.  All contributing project authors may
 *  be found in the AUTHORS file in the root of the source tree.
 */
#include "../desktop.h"

#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <Carbon/Carbon.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>

#include <libyuv/planar_functions.h>
#include <libyuv/scale.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string_view>
#include <type_traits>

namespace {
bool protectedApp(NSRunningApplication *app) {
    static NSSet<NSString *> *const protectedIDs = [NSSet setWithArray:@[
        @"com.apple.systempreferences", @"com.apple.systemsettings", @"com.apple.securityagent",
        @"com.apple.coreauthui", @"com.apple.coreservicesuiagent", @"com.apple.usernotificationcenter",
        @"com.apple.authorizationhost", @"com.apple.authenticationservicesagent",
        @"com.apple.loginwindow", @"com.apple.screensaver.engine", @"com.apple.screensaver",
        @"com.apple.passwords"
    ]];
    NSString *bundle = app.bundleIdentifier.lowercaseString;
    return !bundle.length || [protectedIDs containsObject:bundle];
}
}  // namespace

// Async callbacks only own this mailbox. They never access the C++ Desktop,
// initiate a stream, post events, or try to recover a stopped session.
@interface JNDisplayOutput : NSObject <SCStreamDelegate, SCStreamOutput> {
    CVPixelBufferRef _latest;
}
@property(atomic, strong) SCDisplay *target;
@property(atomic) BOOL started;
@property(atomic) BOOL failed;
@property(atomic) BOOL locked;
@property(atomic) BOOL closed;
- (CVPixelBufferRef)copyFrame CF_RETURNS_RETAINED;
- (void)close;
@end

@implementation JNDisplayOutput
- (instancetype)init {
    if ((self = [super init])) {
        NSNotificationCenter *center = NSWorkspace.sharedWorkspace.notificationCenter;
        for (NSString *name in @[NSWorkspaceWillSleepNotification, NSWorkspaceScreensDidSleepNotification,
                                 NSWorkspaceSessionDidResignActiveNotification, NSWorkspaceDidActivateApplicationNotification]) {
            [center addObserver:self selector:@selector(workspaceChanged:) name:name object:nil];
        }
    }
    return self;
}
- (void)workspaceChanged:(NSNotification *)note {
    if (![note.name isEqualToString:NSWorkspaceDidActivateApplicationNotification] ||
        protectedApp(note.userInfo[NSWorkspaceApplicationKey])) self.locked = YES;
}
- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    self.failed = YES;
}
- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sample
        ofType:(SCStreamOutputType)type {
    if (type != SCStreamOutputTypeScreen || self.closed || self.failed || self.locked) return;
    if (!sample || !CMSampleBufferIsValid(sample)) { self.failed = YES; return; }
    NSArray *items = (__bridge NSArray *)CMSampleBufferGetSampleAttachmentsArray(sample, false);
    NSDictionary *info = items.firstObject;
    NSNumber *status = info[SCStreamFrameInfoStatus];
    if (!status) { self.failed = YES; return; }
    switch (status.integerValue) {
        case SCFrameStatusIdle:
        case SCFrameStatusStarted: return;
        case SCFrameStatusComplete: break;
        case SCFrameStatusSuspended:
        case SCFrameStatusBlank: self.locked = YES; return;
        default: self.failed = YES; return;
    }
    CVPixelBufferRef frame = CMSampleBufferGetImageBuffer(sample);
    if (!frame || !CMSampleBufferDataIsReady(sample)) { self.failed = YES; return; }
    @synchronized (self) {
        if (self.closed) return;
        if (_latest) CVPixelBufferRelease(_latest);
        _latest = CVPixelBufferRetain(frame);
    }
}
- (CVPixelBufferRef)copyFrame {
    @synchronized (self) {
        return _latest ? CVPixelBufferRetain(_latest) : nullptr;
    }
}
- (void)close {
    [NSWorkspace.sharedWorkspace.notificationCenter removeObserver:self];
    @synchronized (self) {
        self.closed = YES;
        if (_latest) CVPixelBufferRelease(_latest);
        _latest = nullptr;
    }
}
- (void)dealloc {
    if (_latest) CVPixelBufferRelease(_latest);
}
@end

namespace desk {
namespace {
using Clock = std::chrono::steady_clock;
struct CFReleaseObject {
    void operator()(CFTypeRef value) const noexcept { CFRelease(value); }
};
template<class T> using CFHandle = std::unique_ptr<std::remove_pointer_t<T>, CFReleaseObject>;

void ensureValid(bool ok, const char *reason = "protocol") {
    if (!ok) throw std::runtime_error(reason);
}

// The foreground Qt parent verifies its window, grant and authenticated route.
// This helper has no window or NSApp. Check the console and permissions again
// here for the process that actually captures or posts an event.
bool activeConsole() {
    if (geteuid() == 0 || geteuid() != getuid() || IsSecureEventInputEnabled()) return false;
    CFHandle<CFDictionaryRef> session(CGSessionCopyCurrentDictionary());
    if (!session || CFDictionaryGetValue(session.get(), kCGSessionOnConsoleKey) != kCFBooleanTrue ||
        CFDictionaryGetValue(session.get(), kCGSessionLoginDoneKey) != kCFBooleanTrue ||
        CFDictionaryGetValue(session.get(), CFSTR("CGSSessionScreenIsLocked")) == kCFBooleanTrue) return false;
    auto uid = static_cast<CFNumberRef>(CFDictionaryGetValue(session.get(), kCGSessionUserIDKey));
    std::int64_t value = -1;
    return uid && CFGetTypeID(uid) == CFNumberGetTypeID() &&
           CFNumberGetValue(uid, kCFNumberSInt64Type, &value) && value == getuid() &&
           !protectedApp(NSWorkspace.sharedWorkspace.frontmostApplication);
}

// A callback can arrive during teardown. Its context never points to session
// storage. Remember even a transient change that restored the same geometry.
class DisplayWatch {
    inline static std::atomic<std::uint64_t> generation_{0};
    const std::uint64_t initial_ = generation_.load();
    static void changed(CGDirectDisplayID, CGDisplayChangeSummaryFlags, void *) {
        ++generation_;
    }
public:
    DisplayWatch() {
        ensureValid(CGDisplayRegisterReconfigurationCallback(changed, nullptr) == kCGErrorSuccess, "screen");
    }
    ~DisplayWatch() { CGDisplayRemoveReconfigurationCallback(changed, nullptr); }
    bool changedSinceOpen() const { return generation_.load() != initial_; }
};

struct Size { int width, height; };
Size fit(int width, int height, int maxWidth, int maxHeight) {
    ensureValid(width >= 2 && height >= 2 && maxWidth >= 2 && maxHeight >= 2, "screen");
    const double ratio = std::min({1.0, double(maxWidth) / width, double(maxHeight) / height});
    const int w = static_cast<int>(std::round(width * ratio)) & ~1;
    const int h = static_cast<int>(std::round(height * ratio)) & ~1;
    ensureValid(w >= 2 && h >= 2, "screen");
    return {w, h};
}

Size backingSize(CGDirectDisplayID display, CGRect bounds) {
    CFHandle<CGDisplayModeRef> mode(CGDisplayCopyDisplayMode(display));
    ensureValid(mode && CGDisplayModeGetWidth(mode.get()), "screen");
    // Use display points for event locations, backing pixels for Retina video.
    const double scale = double(CGDisplayModeGetPixelWidth(mode.get())) / CGDisplayModeGetWidth(mode.get());
    const double width = bounds.size.width * scale, height = bounds.size.height * scale;
    ensureValid(width >= 64 && width <= 32768 && height >= 64 && height <= 32768, "screen");
    return {int(std::round(width)), int(std::round(height))};
}

struct Display {
    CGDirectDisplayID id;
    CGRect bounds;
    Size pixels;

    std::string token() const { return "mac-" + std::to_string(id); }
    bool current() const {
        return CGDisplayIsActive(id) && !CGDisplayIsAsleep(id) &&
               CGDisplayMirrorsDisplay(id) == kCGNullDirectDisplay &&
               CGRectEqualToRect(bounds, CGDisplayBounds(id));
    }
    Size captureSize() const {
        return fit(pixels.width, pixels.height, 2560, 1600);
    }
    CGPoint location(double x, double y) const {
        return CGPointMake(bounds.origin.x + std::round(x * (bounds.size.width - 1)),
                           bounds.origin.y + std::round(y * (bounds.size.height - 1)));
    }
    Point cursor(CGPoint global) const {
        const double x = global.x - bounds.origin.x, y = global.y - bounds.origin.y;
        if (x < 0 || y < 0 || x >= bounds.size.width || y >= bounds.size.height) return {-1, -1};
        return {std::min(x / (bounds.size.width - 1), 1.0),
                std::min(y / (bounds.size.height - 1), 1.0)};
    }
};

// Snapshot the independent Quartz desktops once, under DisplayWatch. Reject a
// truncated list or ambiguous coordinates instead of targeting another screen.
std::vector<Display> activeDisplays() {
    constexpr std::uint32_t limit = 32;
    std::array<CGDirectDisplayID, limit + 1> ids{};
    std::uint32_t count = 0;
    const auto primary = CGMainDisplayID();
    ensureValid(primary && CGGetActiveDisplayList(limit + 1, ids.data(), &count) == kCGErrorSuccess &&
                count > 0 && count <= limit, "screen");
    std::sort(ids.begin(), ids.begin() + count);
    std::vector<Display> result;
    for (std::uint32_t i = 0; i < count; ++i) {
        const auto id = ids[i];
        ensureValid(id && (!i || id != ids[i - 1]), "screen");
        if (CGDisplayMirrorsDisplay(id) != kCGNullDirectDisplay || CGDisplayIsAsleep(id)) continue;
        const CGRect bounds = CGDisplayBounds(id);
        ensureValid(CGDisplayIsActive(id) && std::isfinite(bounds.origin.x) && std::isfinite(bounds.origin.y) &&
                    bounds.size.width >= 2 && bounds.size.height >= 2, "screen");
        for (const auto &other : result)
            ensureValid(!CGRectIntersectsRect(other.bounds, bounds), "screen");
        result.push_back({id, bounds, backingSize(id, bounds)});
    }
    const auto main = std::find_if(result.begin(), result.end(), [primary](const Display &d) {
        return d.id == primary;
    });
    ensureValid(main != result.end() && main->bounds.origin.x == 0 && main->bounds.origin.y == 0, "screen");
    std::rotate(result.begin(), main, main + 1);
    return result;
}

Picture convert(CVPixelBufferRef frame, Size src, int maxWidth, int maxHeight,
                std::vector<std::uint8_t> &scratch) {
    const auto [w, h] = fit(src.width, src.height, maxWidth, maxHeight);
    ensureValid(CVPixelBufferGetPixelFormatType(frame) == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange &&
            CVPixelBufferGetWidth(frame) == size_t(src.width) && CVPixelBufferGetHeight(frame) == size_t(src.height) &&
            CVPixelBufferGetPlaneCount(frame) == 2, "screen");
    for (int i = 0; i < 2; ++i) {
        ensureValid(CVPixelBufferGetWidthOfPlane(frame, i) == size_t(src.width >> i) &&
                CVPixelBufferGetHeightOfPlane(frame, i) == size_t(src.height >> i), "screen");
    }
    const size_t pixels = size_t(w) * h;
    Picture result{w, h, std::vector<std::uint8_t>(pixels * 3 / 2)};
    ensureValid(CVPixelBufferLockBaseAddress(frame, kCVPixelBufferLock_ReadOnly) == kCVReturnSuccess, "screen");
    struct Unlock {
        CVPixelBufferRef frame;
        ~Unlock() { CVPixelBufferUnlockBaseAddress(frame, kCVPixelBufferLock_ReadOnly); }
    } unlock{frame};
    const auto *y = static_cast<const std::uint8_t *>(CVPixelBufferGetBaseAddressOfPlane(frame, 0));
    const auto *uv = static_cast<const std::uint8_t *>(CVPixelBufferGetBaseAddressOfPlane(frame, 1));
    const size_t ys = CVPixelBufferGetBytesPerRowOfPlane(frame, 0);
    const size_t uvs = CVPixelBufferGetBytesPerRowOfPlane(frame, 1);
    ensureValid(y && uv && ys >= size_t(src.width) && uvs >= size_t(src.width) &&
            ys <= std::numeric_limits<int>::max() && uvs <= std::numeric_limits<int>::max(), "screen");
    auto *out = result.bytes.data();
    if (w == src.width && h == src.height) {
        libyuv::CopyPlane(y, int(ys), out, w, w, h);
        libyuv::CopyPlane(uv, int(uvs), out + pixels, w, w, h / 2);
    } else {
        // As in MiniRTC, separate U and V during filtering to preserve neutral greys.
        const int sw = src.width / 2, sh = src.height / 2;
        const size_t plane = size_t(sw) * sh;
        scratch.resize(2 * plane + pixels / 2);
        auto *u = scratch.data(), *v = u + plane, *du = v + plane, *dv = du + pixels / 4;
        libyuv::SplitUVPlane(uv, int(uvs), u, sw, v, sw, sw, sh);
        ensureValid(libyuv::I420Scale(y, int(ys), u, sw, v, sw, src.width, src.height,
                                  out, w, du, w / 2, dv, w / 2, w, h, libyuv::kFilterBilinear) == 0, "screen");
        libyuv::MergeUVPlane(du, w / 2, dv, w / 2, out + pixels, w, w / 2, h / 2);
    }
    return result;
}

// Jarvis validate_input uses physical key names only for key events. Printable
// text has its own UTF-8 path, independent of the host keyboard layout.
CGKeyCode keyCode(std::string_view name) {
    static constexpr CGKeyCode letters[] = {
        0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6};
    static constexpr CGKeyCode digits[] = {29, 18, 19, 20, 21, 23, 22, 26, 28, 25};
    if (name.size() == 1) {
        if ('A' <= name[0] && name[0] <= 'Z') return letters[name[0] - 'A'];
        if ('0' <= name[0] && name[0] <= '9') return digits[name[0] - '0'];
    }
    static constexpr struct { std::string_view name; CGKeyCode code; } named[] = {
        {"F1", 122}, {"F2", 120}, {"F3", 99}, {"F4", 118}, {"F5", 96}, {"F6", 97},
        {"F7", 98}, {"F8", 100}, {"F9", 101}, {"F10", 109}, {"F11", 103}, {"F12", 111},
        {"Shift", 56}, {"Ctrl", 59}, {"Alt", 58}, {"Meta", 55}, {"Space", 49}, {"Backspace", 51},
        {"Tab", 48}, {"Return", 36}, {"Esc", 53}, {"Delete", 117}, {"Home", 115}, {"End", 119},
        {"PageUp", 116}, {"PageDown", 121}, {"Left", 123}, {"Right", 124}, {"Up", 126}, {"Down", 125},
        {"Insert", 114}, {"Minus", 27}, {"Equal", 24}, {"BracketLeft", 33}, {"BracketRight", 30},
        {"Backslash", 42}, {"Semicolon", 41}, {"Apostrophe", 39}, {"Comma", 43}, {"Period", 47},
        {"Slash", 44}, {"Grave", 50}
    };
    for (auto key : named) if (key.name == name) return key.code;
    throw std::runtime_error("protocol");
}

CGEventFlags modifier(CGKeyCode key) {
    switch (key) {
        case kVK_Shift: return kCGEventFlagMaskShift;
        case kVK_Control: return kCGEventFlagMaskControl;
        case kVK_Option: return kCGEventFlagMaskAlternate;
        case kVK_Command: return kCGEventFlagMaskCommand;
        default: return 0;
    }
}

bool forbiddenChord(const std::vector<CGKeyCode> &keys, CGKeyCode next) {
    static constexpr CGKeyCode blocked[][3] = {
        {kVK_Control, kVK_Option, kVK_ForwardDelete}, {kVK_Control, kVK_Option, kVK_Delete},
        {kVK_Control, kVK_Command, kVK_ANSI_Q}, {kVK_Shift, kVK_Command, kVK_ANSI_Q},
        {kVK_Option, kVK_Command, kVK_Escape}, {kVK_Option, kVK_Command, kVK_F5},
        {kVK_Shift, kVK_Command, kVK_ANSI_3}, {kVK_Shift, kVK_Command, kVK_ANSI_4},
        {kVK_Shift, kVK_Command, kVK_ANSI_5}, {kVK_Shift, kVK_Command, kVK_ANSI_6}
    };
    auto held = [&](CGKeyCode k) { return next == k || std::find(keys.begin(), keys.end(), k) != keys.end(); };
    for (const auto &chord : blocked)
        if (held(chord[0]) && held(chord[1]) && held(chord[2])) return true;
    return false;
}

struct Button {
    std::string_view name;
    CGMouseButton number;
    CGEventType down, up, drag;
};
constexpr Button buttons[] = {
    {"left", kCGMouseButtonLeft, kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventLeftMouseDragged},
    {"right", kCGMouseButtonRight, kCGEventRightMouseDown, kCGEventRightMouseUp, kCGEventRightMouseDragged},
    {"middle", kCGMouseButtonCenter, kCGEventOtherMouseDown, kCGEventOtherMouseUp, kCGEventOtherMouseDragged}
};
const Button &buttonFor(std::string_view name) {
    for (const auto &button : buttons) if (button.name == name) return button;
    throw std::runtime_error("protocol");
}

double coordinate(const Json &value) {
    ensureValid(value.is_number());
    const double n = value.get<double>();
    ensureValid(std::isfinite(n) && n >= 0 && n <= 1);
    return n;
}
int wheelDelta(const Json &value) {
    ensureValid(value.is_number_integer() && std::abs(value.get<double>()) <= 2400);
    return value.get<int>();
}

class MacDesktop final : public Desktop {
    DisplayWatch watch_;
    const std::vector<Display> displays_ = activeDisplays();
    const Display *selected_ = &displays_.front();
    const bool control_;
    JNDisplayOutput *__strong output_ = [[JNDisplayOutput alloc] init];
    SCStream *__strong stream_ = nil;
    std::optional<Clock::time_point> requested_;
    Size capture_ = selected_->captureSize();
    std::vector<std::uint8_t> scratch_;
    const char *failure_ = nullptr;
    bool delivered_ = false;

    CFHandle<CGEventSourceRef> source_;
    std::vector<CGKeyCode> keys_;
    struct Press { const Button *button; int count; };
    std::vector<Press> pressed_;
    struct Click { Press press; CGPoint at; Clock::time_point when; } last_{};
    CGPoint point_{};
    int dx_ = 0, dy_ = 0;

    const char *unavailable() const {
        if (![NSThread isMainThread] || !output_ || output_.closed) return "denied";
        if (output_.locked || !activeConsole()) return "locked";
        if (watch_.changedSinceOpen() || displays_.front().id != CGMainDisplayID() ||
            !displays_.front().current() || (selected_ != &displays_.front() && !selected_->current()) ||
            output_.failed || !CGPreflightScreenCaptureAccess()) return "screen";
        if (control_ && (!AXIsProcessTrustedWithOptions(nullptr) || !CGPreflightPostEventAccess()))
            return "permission";
        return nullptr;
    }
    void preflight() {
        if (!failure_) failure_ = unavailable();
        if (failure_) throw std::runtime_error(failure_);
    }
    void stopCapture() noexcept {
        if (!output_) return;
        [output_ close];
        if (stream_) {
            [stream_ removeStreamOutput:output_ type:SCStreamOutputTypeScreen error:nullptr];
            [stream_ stopCaptureWithCompletionHandler:nil];
            stream_ = nil;
        }
        output_ = nil;
        requested_.reset();
        delivered_ = false;
    }
    void shutdown() noexcept {
        stopCapture();
        source_.reset();
        keys_.clear();
        pressed_.clear();
    }
    template<class Fn> auto guarded(Fn fn) {
        @autoreleasepool {
            try {
                preflight();
                return fn();
            } catch (const Json::exception &) {
                release();
                shutdown();
                throw std::runtime_error("protocol");
            } catch (...) {
                release();
                shutdown();
                throw;
            }
        }
    }

    void requestDisplay() {
        requested_ = Clock::now();
        const CGDirectDisplayID targetID = selected_->id;
        JNDisplayOutput *sink = output_;
        [SCShareableContent getShareableContentExcludingDesktopWindows:NO onScreenWindowsOnly:YES
            completionHandler:^(SCShareableContent *content, NSError *error) {
                if (sink.closed) return;
                if (!error) {
                    for (SCDisplay *d in content.displays) {
                        if (d.displayID == targetID) { sink.target = d; return; }
                    }
                }
                sink.failed = YES;
            }];
    }
    void start(SCDisplay *target) {
        ensureValid(target.displayID == selected_->id, "screen");
        SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:target excludingWindows:@[]];
        SCStreamConfiguration *config = [[SCStreamConfiguration alloc] init];
        ensureValid(filter && config, "screen");
        config.width = capture_.width;
        config.height = capture_.height;
        config.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
        config.colorMatrix = kCGDisplayStreamYCbCrMatrix_ITU_R_601_4;
        config.colorSpaceName = kCGColorSpaceSRGB;
        config.minimumFrameInterval = CMTimeMake(1, 60);
        config.queueDepth = 3;
        config.showsCursor = NO;  // The engine sends a separate normalized cursor.
        config.capturesAudio = NO;
        JNDisplayOutput *sink = output_;
        SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:config delegate:sink];
        auto queue = dispatch_queue_create("jarvis.desktop.screen", DISPATCH_QUEUE_SERIAL);
        ensureValid(stream && queue && [stream addStreamOutput:sink type:SCStreamOutputTypeScreen
                                       sampleHandlerQueue:queue error:nullptr], "screen");
        stream_ = stream;
        preflight();
        [stream startCaptureWithCompletionHandler:^(NSError *error) {
            if (error) sink.failed = YES;
            else if (sink.closed) [stream stopCaptureWithCompletionHandler:nil];
            else sink.started = YES;
        }];
    }

    CGEventFlags flags() const {
        CGEventFlags result = 0;
        for (auto k : keys_) result |= modifier(k);
        return result;
    }
    using Event = CFHandle<CGEventRef>;
    void post(const Event &event, CGEventFlags modifiers) {
        ensureValid(event && source_, "permission");
        CGEventSetFlags(event.get(), modifiers);
        preflight();
        CGEventPost(kCGSessionEventTap, event.get());
    }
    void key(CGKeyCode code, bool down) {
        auto it = std::find(keys_.begin(), keys_.end(), code);
        const bool held = it != keys_.end();
        if ((!down && !held) || (down && held && modifier(code))) return;
        if (down) ensureValid(!forbiddenChord(keys_, code), "denied");
        Event event(CGEventCreateKeyboardEvent(source_.get(), code, down));
        ensureValid(bool(event), "permission");
        if (down && held) CGEventSetIntegerValueField(event.get(), kCGKeyboardEventAutorepeat, 1);
        const auto mask = modifier(code);
        post(event, down ? (flags() | mask) : (flags() & ~mask));
        if (!down) keys_.erase(it);
        else if (!held) keys_.push_back(code);
    }
    void text(const std::string &utf8) {
        ensureValid(!utf8.empty() && utf8.size() <= 64 * 4);
        CFHandle<CFStringRef> string(CFStringCreateWithBytes(kCFAllocatorDefault,
            reinterpret_cast<const UInt8 *>(utf8.data()), utf8.size(), kCFStringEncodingUTF8, false));
        ensureValid(bool(string));
        std::array<UniChar, 128> units;
        const CFIndex length = CFStringGetLength(string.get());
        ensureValid(length > 0 && length <= CFIndex(units.size()));
        CFStringGetCharacters(string.get(), CFRangeMake(0, length), units.data());
        unsigned scalars = 0;
        for (CFIndex i = 0; i < length; ++i) {
            const UniChar c = units[i];
            ensureValid(++scalars <= 64 && c >= 0x20 && !(0x7f <= c && c <= 0x9f) &&
                    !CFStringIsSurrogateLowCharacter(c));
            if (CFStringIsSurrogateHighCharacter(c))
                ensureValid(++i < length && CFStringIsSurrogateLowCharacter(units[i]));
        }
        if (std::any_of(keys_.begin(), keys_.end(), [](auto k) { return k != kVK_Shift; })) return;
        // A Quartz keyboard event carries a short UTF-16 string. Validate the
        // entire input before sending, and keep surrogate pairs together.
        for (CFIndex begin = 0; begin < length;) {
            CFIndex end = std::min(length, begin + 16);
            if (CFStringIsSurrogateHighCharacter(units[end - 1])) --end;
            Event down(CGEventCreateKeyboardEvent(source_.get(), 0, true));
            Event up(CGEventCreateKeyboardEvent(source_.get(), 0, false));
            ensureValid(down && up, "permission");
            for (auto event : {down.get(), up.get()})
                CGEventKeyboardSetUnicodeString(event, end - begin, units.data() + begin);
            post(down, 0);
            post(up, 0);
            begin = end;
        }
    }
    void button(const Button &b, bool down) {
        const auto it = std::find_if(pressed_.begin(), pressed_.end(), [&](Press p){ return p.button == &b; });
        if (down == (it != pressed_.end())) return;
        const auto now = Clock::now();
        int count = down ? 1 : it->count;
        if (down && last_.press.button == &b && now - last_.when <= std::chrono::milliseconds(500) &&
            std::abs(last_.at.x - point_.x) <= 4 && std::abs(last_.at.y - point_.y) <= 4)
            count = last_.press.count % 3 + 1;
        Event event(CGEventCreateMouseEvent(source_.get(), down ? b.down : b.up, point_, b.number));
        ensureValid(bool(event), "permission");
        CGEventSetIntegerValueField(event.get(), kCGMouseEventClickState, count);
        post(event, flags());
        if (down) {
            pressed_.push_back({&b, count});
            last_ = {pressed_.back(), point_, now};
        } else pressed_.erase(it);
    }
    void wheel(int dx, int dy) {
        dx_ += dx;
        dy_ += dy;
        const int x = dx_ / 40, y = dy_ / 40;
        dx_ %= 40;
        dy_ %= 40;
        if (!x && !y) return;
        Event event(CGEventCreateScrollWheelEvent(source_.get(), kCGScrollEventUnitLine, 2, y, x));
        ensureValid(bool(event), "permission");
        CGEventSetLocation(event.get(), point_);
        post(event, flags());
    }
    void releaseHeld() {
        while (!pressed_.empty()) button(*pressed_.back().button, false);
        while (!keys_.empty()) key(keys_.back(), false);
        last_ = {};
        dx_ = dy_ = 0;
    }
public:
    explicit MacDesktop(bool control) : control_(control) {
        preflight();
        if (control_) {
            keys_.reserve(128);
            pressed_.reserve(3);
            source_.reset(CGEventSourceCreate(kCGEventSourceStatePrivate));
            ensureValid(bool(source_), "permission");
            CGEventSourceSetLocalEventsSuppressionInterval(source_.get(), 0.0);
        }
    }
    ~MacDesktop() override {
        @autoreleasepool {
            release();
            shutdown();
        }
    }
    Json displays() override {
        return guarded([&] {
            Json result = Json::array();
            for (const auto &d : displays_) {
                ensureValid(d.current(), "screen");
                result.push_back({{"id", d.token()}, {"width", d.pixels.width}, {"height", d.pixels.height},
                                  {"primary", &d == &displays_.front()}});
            }
            preflight();
            return result;
        });
    }
    bool select_display(const std::string &token) override {
        return guarded([&] {
            const auto next = std::find_if(displays_.begin(), displays_.end(), [&](const Display &d) {
                return d.token() == token;
            });
            if (next == displays_.end() || !next->current()) return false;
            if (selected_ == &*next) return true;

            releaseHeld();  // Mouse-up must still use the old display's global position.
            // Each SCStream owns a distinct mailbox. Overlap the workspace
            // observers, but never let a late callback feed the new stream.
            JNDisplayOutput *replacement = [[JNDisplayOutput alloc] init];
            ensureValid(replacement != nil, "screen");
            preflight();
            stopCapture();
            selected_ = &*next;
            capture_ = selected_->captureSize();
            output_ = replacement;
            preflight();
            // The next local capture grant starts the stream. Input remains
            // disabled until the first frame from this display is delivered.
            return true;
        });
    }
    Picture grab(int maxWidth, int maxHeight) override {
        return guarded([&]() -> Picture {
            ensureValid(maxWidth >= 2 && maxHeight >= 2, "screen");
            if (!requested_) requestDisplay();
            if (!delivered_) ensureValid(Clock::now() - *requested_ < std::chrono::seconds(5), "screen");
            if (!stream_ && output_.target) start(output_.target);
            if (!output_.started) return {};
            CFHandle<CVPixelBufferRef> frame([output_ copyFrame]);
            if (!frame) return {};
            Picture result = convert(frame.get(), capture_, maxWidth, maxHeight, scratch_);
            preflight();  // A transition during conversion must also discard this frame.
            delivered_ = true;
            return result;
        });
    }
    Point cursor() override {
        return guarded([&]() -> Point {
            Event event(CGEventCreate(nullptr));
            ensureValid(bool(event), "screen");
            const CGPoint p = CGEventGetLocation(event.get());
            ensureValid(std::isfinite(p.x) && std::isfinite(p.y), "screen");
            return selected_->cursor(p);
        });
    }
    void apply(const Json &input) override {
        guarded([&] {
            const auto &type = input.at("type").get_ref<const std::string &>();
            if (type == "release") {
                ensureValid(input.size() == 1);
                releaseHeld();
                return;
            }
            ensureValid(control_ && source_ && delivered_, "denied");
            if (type == "key") {
                ensureValid(input.size() == 3 && input.at("down").is_boolean());
                key(keyCode(input.at("key").get_ref<const std::string &>()), input.at("down").get<bool>());
            } else if (type == "text") {
                ensureValid(input.size() == 2);
                text(input.at("text").get_ref<const std::string &>());
            } else {
                ensureValid((type == "move" && input.size() == 3) ||
                        ((type == "button" || type == "wheel") && input.size() == 5));
                const CGPoint at = selected_->location(coordinate(input.at("x")), coordinate(input.at("y")));
                if (type == "button") {
                    ensureValid(input.at("down").is_boolean());
                    const auto &b = buttonFor(input.at("button").get_ref<const std::string &>());
                    point_ = at;
                    button(b, input.at("down").get<bool>());
                } else if (type == "wheel") {
                    const int dx = wheelDelta(input.at("dx")), dy = wheelDelta(input.at("dy"));
                    point_ = at;
                    wheel(dx, dy);
                } else {
                    const auto *b = pressed_.empty() ? nullptr : pressed_.front().button;
                    point_ = at;
                    Event move(CGEventCreateMouseEvent(source_.get(), b ? b->drag : kCGEventMouseMoved,
                                                       at, b ? b->number : kCGMouseButtonLeft));
                    post(move, flags());
                }
            }
        });
    }
    void release() noexcept override {
        @autoreleasepool {
            try {
                // post() checks the same grant before every release. Once a
                // check fails, never send even a key-up onto another desktop.
                releaseHeld();
            } catch (...) {
                shutdown();
            }
        }
    }
};
}  // namespace

std::unique_ptr<Desktop> open_desktop(bool control) {
    @autoreleasepool {
        ensureValid([NSThread isMainThread], "denied");
        return std::make_unique<MacDesktop>(control);
    }
}
}  // namespace desk
