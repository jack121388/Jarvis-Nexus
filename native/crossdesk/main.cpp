// SPDX-License-Identifier: GPL-3.0-only
// An offline video filter. No desktop, network or session access is required.
#include "encoder.h"
#include "secure_desktop_nv12_cache.h"

#include <aom/aom_decoder.h>
#include <aom/aomdx.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <vector>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

namespace {
using Byte = std::uint8_t;
using Buffer = std::vector<Byte>;

void require(bool condition) {
    if (!condition) throw std::runtime_error("Invalid video stream");
}

int number(std::string_view s) {
    int value = 0;
    const auto result = std::from_chars(s.data(), s.data() + s.size(), value);
    require(result.ec == std::errc{} && result.ptr == s.data() + s.size());
    return value;
}

void dimensions(int w, int h) {
    require(w >= 64 && h >= 64 && w <= 2560 && h <= 1600 && !((w | h) & 1));
}

void put(Byte* p, std::uint64_t n, unsigned size) {
    for (unsigned i = 0; i < size; ++i) {
        p[i] = static_cast<Byte>(n);
        n >>= 8;
    }
}

unsigned get(const Byte* p, unsigned size) {
    unsigned v = 0;
    while (size) v = (v << 8) | p[--size];
    return v;
}

// A clean EOF is only valid between frames.
bool read_frame(Byte* p, std::size_t n) {
    const auto count = std::fread(p, 1, n, stdin);
    if (!count && std::feof(stdin) && !std::ferror(stdin)) return false;
    require(count == n);
    return true;
}

void emit(const Byte* p, std::size_t n) {
    require(std::fwrite(p, 1, n, stdout) == n);
}

void encode(int width, int height, int bitrate, int fps) {
    dimensions(width, height);
    require(bitrate >= 100'000 && bitrate <= 20'000'000 && fps >= 15 && fps <= 30);
    deskvideo::Encoder encoder(width, height, bitrate, fps);
    crossdesk::SecureDesktopNv12Cache pixels;
    Buffer bgra(std::size_t(width) * height * 4);
    std::array<Byte, 32> header{};
    std::memcpy(header.data(), "DKIF\0\0\x20\0AV01", 12);
    put(header.data() + 12, width, 2);
    put(header.data() + 14, height, 2);
    put(header.data() + 16, fps, 4);
    put(header.data() + 20, 1, 4);
    emit(header.data(), header.size());
    require(std::fflush(stdout) == 0);
    std::uint64_t pts = 0;
    while (read_frame(bgra.data(), bgra.size())) {
        require(pixels.Convert(bgra.data(), width * 4, width, height, true));
        auto unit = encoder.encode(pixels.pixels().data());
        std::array<Byte, 12> packet{};
        put(packet.data(), unit.size(), 4);
        put(packet.data() + 4, pts++, 8);
        emit(packet.data(), packet.size());
        emit(unit.data(), unit.size());
        require(std::fflush(stdout) == 0);
    }
}

struct Decoder {
    aom_codec_ctx_t context{};

    Decoder(unsigned width, unsigned height) {
        aom_codec_dec_cfg_t cfg{};
        cfg.w = width;
        cfg.h = height;
        cfg.threads = std::clamp(std::thread::hardware_concurrency(), 1u, 4u);
        cfg.allow_lowbitdepth = 1;
        require(aom_codec_dec_init(&context, aom_codec_av1_dx(), &cfg, 0) == AOM_CODEC_OK);
    }
    ~Decoder() { aom_codec_destroy(&context); }
    Decoder(const Decoder&) = delete;
    Decoder& operator=(const Decoder&) = delete;
};

void decode() {
    std::array<Byte, 32> header{};
    require(read_frame(header.data(), header.size()));
    require(!std::memcmp(header.data(), "DKIF\0\0\x20\0AV01", 12));
    const auto width = get(header.data() + 12, 2);
    const auto height = get(header.data() + 14, 2);
    dimensions(width, height);
    Decoder decoder(width, height);
    auto* codec = &decoder.context;
    Buffer bgra(std::size_t(width) * height * 4);
    Buffer unit;
    std::array<Byte, 12> packet{};
    while (read_frame(packet.data(), packet.size())) {
        const auto size = get(packet.data(), 4);
        require(size && size <= 4'194'295);
        unit.resize(size);
        require(read_frame(unit.data(), size));
        require(aom_codec_decode(codec, unit.data(), size, nullptr) == AOM_CODEC_OK);
        aom_codec_iter_t cursor = nullptr;
        const auto* f = aom_codec_get_frame(codec, &cursor);
        int corrupt = 0;
        require(f && f->d_w == width && f->d_h == height && f->fmt == AOM_IMG_FMT_I420 &&
                f->bit_depth == 8 && !f->monochrome && f->x_chroma_shift == 1 &&
                f->y_chroma_shift == 1 && f->planes[0] && f->planes[1] && f->planes[2]);
        require(aom_codec_control(codec, AOMD_GET_FRAME_CORRUPTED, &corrupt) == AOM_CODEC_OK &&
                !corrupt);
        // libaom supplies separate planes with independent padded strides.
        require(!libyuv::I420ToARGB(f->planes[0], f->stride[0], f->planes[1], f->stride[1],
                                    f->planes[2], f->stride[2], bgra.data(), width * 4,
                                    width, height));
        require(!aom_codec_get_frame(codec, &cursor));
        emit(bgra.data(), bgra.size());
        require(std::fflush(stdout) == 0);
    }
}
}  // namespace

int main(int argc, char** argv) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0)
        return 1;
#endif
    try {
        if (argc == 6 && std::string_view(argv[1]) == "encode")
            encode(number(argv[2]), number(argv[3]), number(argv[4]), number(argv[5]));
        else if (argc == 2 && std::string_view(argv[1]) == "decode")
            decode();
        else if (argc == 2 && std::string_view(argv[1]) == "--version")
            std::printf("crossdesk-video 1.0 (MiniRTC, libaom %s, libyuv) GPL-3.0-only\n",
                        aom_codec_version_str());
        else {
            std::fputs("crossdesk-video encode WIDTH HEIGHT BITS_PER_SECOND FPS < BGRA > IVF\n"
                       "crossdesk-video decode < IVF > BGRA\n", stderr);
            return 2;
        }
    } catch (const std::exception& e) {
        std::fprintf(stderr, "crossdesk-video: %s\n", e.what());
        return 1;
    }
    return 0;
}
