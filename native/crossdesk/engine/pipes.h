// SPDX-License-Identifier: GPL-3.0-only
#pragma once
#include "desktop.h"
#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <string_view>
#include <utility>
#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#else
#include <arpa/inet.h>
#include <csignal>
#include <fcntl.h>
#include <unistd.h>
#endif

namespace desk {
inline void require(bool condition, const char *code = "protocol") {
    if (!condition) throw std::runtime_error(code);
}

// Only inherited local pipes carry raw pixels and capture/input authorizations.
// The authenticated signaling connection has its own, much narrower grammar.
class Pipes {
    std::array<unsigned char, 4> prefix_{};
    std::size_t used_ = 0;
    std::string body_;
#ifdef _WIN32
    HANDLE input_ = INVALID_HANDLE_VALUE;
    int out_ = -1;
#else
    int out_ = -1;
#endif

    static void number(unsigned char *p, std::uint32_t value, int count) {
        while (count) {
            p[--count] = static_cast<unsigned char>(value);
            value >>= 8;
        }
    }

    static bool valid(char kind, std::size_t size) {
        return size && ((kind == 'S' && size <= 256 * 1024) ||
                        (kind == 'J' && size <= 8191) ||
                        (kind == 'D' && size <= kLinkLimit));
    }

    std::size_t read_some(void *dst, std::size_t length) {
#ifdef _WIN32
        DWORD avail = 0;
        require(PeekNamedPipe(input_, nullptr, 0, nullptr, &avail, nullptr) != 0, "ended");
        if (!avail) return 0;
        int got = _read(0, dst, std::min<unsigned>(avail, static_cast<unsigned>(length)));
#else
        auto got = ::read(0, dst, length);
        if (got < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return 0;
#endif
        require(got > 0, "ended");
        return static_cast<std::size_t>(got);
    }

    void write_all(const void *source, std::size_t size) {
        auto *p = static_cast<const unsigned char *>(source);
        while (size) {
#ifdef _WIN32
            int sent = _write(out_, p, static_cast<unsigned>(size));
#else
            auto sent = ::write(out_, p, size);
            if (sent < 0 && errno == EINTR) continue;
#endif
            require(sent > 0, "ended");
            p += sent;
            size -= sent;
        }
    }
public:
    Pipes() {
        // Keep third-party C, C++ and GIO console output off the protocol.
#ifdef _WIN32
        input_ = reinterpret_cast<HANDLE>(_get_osfhandle(0));
        require(GetFileType(input_) == FILE_TYPE_PIPE &&
                GetFileType(reinterpret_cast<HANDLE>(_get_osfhandle(1))) == FILE_TYPE_PIPE);
        require(_setmode(0, _O_BINARY) >= 0 && _setmode(1, _O_BINARY) >= 0);
        out_ = _dup(1);
        require(out_ >= 0 && std::freopen("NUL", "wb", stdout));
#else
        std::signal(SIGPIPE, SIG_IGN);
        int flags = fcntl(0, F_GETFL);
        require(flags >= 0 && fcntl(0, F_SETFL, flags | O_NONBLOCK) == 0);
        out_ = dup(1);
        require(out_ >= 0 && fcntl(out_, F_SETFD, FD_CLOEXEC) == 0 &&
                std::freopen("/dev/null", "wb", stdout));
#endif
    }
    Pipes(const Pipes &) = delete;
    Pipes &operator=(const Pipes &) = delete;
    ~Pipes() {
#ifdef _WIN32
        _close(out_);
#else
        ::close(out_);
#endif
    }

    bool pop(std::string &result) {
        if (used_ < 4) {
            used_ += read_some(prefix_.data() + used_, 4 - used_);
            if (used_ < 4) return false;
            std::uint32_t size = 0;
            for (auto octet : prefix_) size = (size << 8) | octet;
            require(size >= 2 && size <= 256 * 1024 + 1);
            body_.resize(size);
        }
        used_ += read_some(body_.data() + (used_ - 4), body_.size() - (used_ - 4));
        if (used_ != body_.size() + 4) return false;
        result = std::move(body_);
        used_ = 0;
        require(valid(result[0], result.size() - 1));
        return true;
    }

    void packet(char kind, std::string_view data) {
        require(valid(kind, data.size()));
        unsigned char header[5] = {0, 0, 0, 0, static_cast<unsigned char>(kind)};
        number(header, static_cast<std::uint32_t>(data.size() + 1), 4);
        write_all(header, sizeof(header));
        write_all(data.data(), data.size());
    }
    void event(const Json &obj) { packet('J', obj.dump()); }

    void frame(std::uint32_t seq, int w, int h, const std::vector<std::uint8_t> &pixels) {
        unsigned char header[13]{};
        number(header, static_cast<std::uint32_t>(pixels.size() + 9), 4);
        header[4] = 'F';
        number(header + 5, seq, 4);
        number(header + 9, w, 2);
        number(header + 11, h, 2);
        write_all(header, sizeof(header));
        write_all(pixels.data(), pixels.size());
    }
};
}  // namespace desk
