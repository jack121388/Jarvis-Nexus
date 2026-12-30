// SPDX-License-Identifier: GPL-3.0-only
#pragma once
#include <climits>
#include <cstdint>
#include <stdexcept>
#ifdef _WIN32
#include <winsock2.h>
#include <windows.h>
#else
#include <cerrno>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace desk {
// Jarvis alone holds the write end, and never writes to it. Revocation is
// independent of queued stdin commands and also works on parent exit.
class Lease {
#ifdef _WIN32
    HANDLE pipe_ = nullptr;

    bool live() const noexcept {
        DWORD available = 0;
        return PeekNamedPipe(pipe_, nullptr, 0, nullptr, &available, nullptr) && !available;
    }

    void close() noexcept { CloseHandle(pipe_); }
#else
    int pipe_ = -1;

    bool live() const noexcept {
        char byte;
        ssize_t n;
        do {
            n = ::read(pipe_, &byte, 1);
        } while (n < 0 && errno == EINTR);
        // EOF, unexpected data and all other errors terminate the lease.
        return n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK);
    }

    void close() noexcept { ::close(pipe_); }
#endif

public:
    explicit Lease(std::uint64_t id) {
#ifdef _WIN32
        if (!id || id > UINTPTR_MAX) throw std::runtime_error("ended");
        pipe_ = reinterpret_cast<HANDLE>(static_cast<std::uintptr_t>(id));
        if (pipe_ == INVALID_HANDLE_VALUE || pipe_ == GetStdHandle(STD_INPUT_HANDLE) ||
            pipe_ == GetStdHandle(STD_OUTPUT_HANDLE) || pipe_ == GetStdHandle(STD_ERROR_HANDLE) ||
            GetFileType(pipe_) != FILE_TYPE_PIPE)
            throw std::runtime_error("ended");
        const bool ready = SetHandleInformation(pipe_, HANDLE_FLAG_INHERIT, 0) != 0;
#else
        if (id <= 2 || id > INT_MAX) throw std::runtime_error("ended");
        pipe_ = static_cast<int>(id);
        struct stat info{};
        const int flags = fcntl(pipe_, F_GETFL);
        if (flags < 0 || (flags & O_ACCMODE) != O_RDONLY ||
            fstat(pipe_, &info) != 0 || !S_ISFIFO(info.st_mode))
            throw std::runtime_error("ended");
        const bool ready = fcntl(pipe_, F_SETFD, FD_CLOEXEC) == 0 &&
                           fcntl(pipe_, F_SETFL, flags | O_NONBLOCK) == 0;
#endif
        if (!ready || !live()) {
            close();
            throw std::runtime_error("ended");
        }
    }
    Lease(const Lease &) = delete;
    Lease &operator=(const Lease &) = delete;
    ~Lease() { close(); }

    void check() const {
        if (!live()) throw std::runtime_error("ended");
    }
};
}  // namespace desk
