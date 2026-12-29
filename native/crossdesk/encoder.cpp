// SPDX-License-Identifier: LGPL-3.0-only
// Copyright (c) 2024 by DI JUNKUN, All Rights Reserved.
// Adapted from CrossDesk's MiniRTC, src/media/video/encode/aom/aom_av1_encoder.cpp
// https://github.com/kunkundi/minirtc/tree/1bd859b1b92b029b4793e07f1be7a4e4f772ea0e
// Modified 2026-12-29 for Jarvis: standalone libaom, fixed dimensions,
// bounded output, no frame dropping, and one temporal unit per call.

#include "encoder.h"

#include <aom/aom_encoder.h>
#include <aom/aomcx.h>

#include <cstddef>
#include <new>
#include <stdexcept>
#include <string>
#include <thread>

namespace deskvideo {
namespace {

constexpr std::size_t kMaxUnitBytes = 4'194'295;

void check(aom_codec_err_t result, const char* operation) {
    if (result != AOM_CODEC_OK)
        throw std::runtime_error(std::string(operation) + ": " + aom_codec_err_to_string(result));
}

unsigned thread_count(int pixels) {
    const auto cores = std::thread::hardware_concurrency();
    if (pixels > 1280 * 720 && cores > 8) return 8;
    if (pixels >= 640 * 360 && cores > 4) return 4;
    if (pixels >= 320 * 180 && cores > 2) return 2;
    return 1;
}

}  // namespace

struct Encoder::State {
    aom_codec_ctx_t codec{};
    unsigned width = 0;
    unsigned height = 0;
    int key_interval = 0;
    aom_codec_pts_t sequence = 0;
    bool initialized = false;
    bool need_key = true;

    ~State() {
        if (initialized) aom_codec_destroy(&codec);
    }
};

Encoder::Encoder(int width, int height, int bitrate, int fps) try
    : state_(std::make_unique<State>()) {
    if (width < 64 || width > 2560 || height < 64 || height > 1600 ||
        ((width | height) & 1) || bitrate <= 0 || fps < 15 || fps > 30)
        throw std::runtime_error("Invalid AV1 encoder parameters");

    auto& s = *state_;
    s.width = static_cast<unsigned>(width);
    s.height = static_cast<unsigned>(height);
    s.key_interval = fps * 10;

    aom_codec_enc_cfg_t cfg{};
    auto* av1 = aom_codec_av1_cx();
    check(aom_codec_enc_config_default(av1, &cfg, AOM_USAGE_REALTIME), "AV1 defaults");
    cfg.g_w = s.width;
    cfg.g_h = s.height;
    cfg.g_threads = thread_count(width * height);
    cfg.g_input_bit_depth = 8;
    cfg.g_timebase = {1, fps};
    cfg.g_pass = AOM_RC_ONE_PASS;
    cfg.g_lag_in_frames = 0;
    cfg.kf_mode = AOM_KF_DISABLED;
    cfg.rc_end_usage = AOM_CBR;
    cfg.rc_target_bitrate = bitrate < 1000 ? 1u : static_cast<unsigned>(bitrate / 1000);
    cfg.rc_dropframe_thresh = 0;
    cfg.rc_min_quantizer = 10;
    cfg.rc_max_quantizer = 30;
    cfg.rc_undershoot_pct = 50;
    cfg.rc_overshoot_pct = 50;
    cfg.rc_buf_initial_sz = 600;
    cfg.rc_buf_optimal_sz = 600;
    cfg.rc_buf_sz = 1000;

    check(aom_codec_enc_init(&s.codec, av1, &cfg, 0), "AV1 initialization");
    s.initialized = true;

    // MiniRTC's realtime desktop profile. Keep the screen palette for text.
#define SET_CONTROL(id, value) check(AOM_CODEC_CONTROL_TYPECHECKED(&s.codec, id, value), #id)
    SET_CONTROL(AOME_SET_CPUUSED, 11);
    SET_CONTROL(AOME_SET_ENABLEAUTOALTREF, 0);
    SET_CONTROL(AV1E_SET_ROW_MT, 1);
    SET_CONTROL(AV1E_SET_ENABLE_CDEF, 0);
    SET_CONTROL(AV1E_SET_ENABLE_TPL_MODEL, 0);
    SET_CONTROL(AV1E_SET_ENABLE_OBMC, 0);
    SET_CONTROL(AV1E_SET_ENABLE_WARPED_MOTION, 0);
    SET_CONTROL(AV1E_SET_ENABLE_GLOBAL_MOTION, 0);
    SET_CONTROL(AV1E_SET_ENABLE_FILTER_INTRA, 0);
    SET_CONTROL(AV1E_SET_ENABLE_SMOOTH_INTRA, 0);
    SET_CONTROL(AV1E_SET_ENABLE_TX64, 0);
    SET_CONTROL(AV1E_SET_ENABLE_PAETH_INTRA, 0);
    SET_CONTROL(AV1E_SET_ENABLE_CFL_INTRA, 0);
    SET_CONTROL(AV1E_SET_DELTAQ_MODE, 0);
    SET_CONTROL(AV1E_SET_ENABLE_ORDER_HINT, 0);
    SET_CONTROL(AV1E_SET_AQ_MODE, 0);
    SET_CONTROL(AOME_SET_MAX_INTRA_BITRATE_PCT, 300);
    SET_CONTROL(AV1E_SET_COEFF_COST_UPD_FREQ, 2);
    SET_CONTROL(AV1E_SET_MODE_COST_UPD_FREQ, 2);
    SET_CONTROL(AV1E_SET_MV_COST_UPD_FREQ, 3);
    SET_CONTROL(AV1E_SET_TUNE_CONTENT, AOM_CONTENT_SCREEN);
    SET_CONTROL(AV1E_SET_ENABLE_PALETTE, 1);
#undef SET_CONTROL
} catch (const std::bad_alloc&) {
    throw std::runtime_error("AV1 encoder allocation failed");
}

Encoder::~Encoder() = default;

std::vector<std::uint8_t> Encoder::encode(const std::uint8_t* nv12) try {
    auto& s = *state_;
    // Both the descriptor and pixels are borrowed. libaom takes a const image
    // for encoding, but its generic image wrapping API takes mutable bytes.
    aom_image_t image{};
    if (!nv12 || !aom_img_wrap(&image, AOM_IMG_FMT_NV12, s.width, s.height, 1,
                               const_cast<std::uint8_t*>(nv12)))
        throw std::runtime_error("Invalid AV1 input image");

    // One synthetic tick per submitted picture, independent of capture jitter.
    // A failed call must never become an unseen reference for the next result.
    const auto pts = s.sequence++;
    const bool key = s.need_key || pts % s.key_interval == 0;
    s.need_key = true;
    check(aom_codec_encode(&s.codec, &image, pts, 1, key ? AOM_EFLAG_FORCE_KF : 0),
          "AV1 encoding");

    std::vector<std::uint8_t> unit;
    aom_codec_iter_t iter = nullptr;
    while (const auto* packet = aom_codec_get_cx_data(&s.codec, &iter)) {
        if (packet->kind != AOM_CODEC_CX_FRAME_PKT) continue;
        const auto& frame = packet->data.frame;
        if (!unit.empty() || !frame.buf || !frame.sz || frame.sz > kMaxUnitBytes ||
            !frame.vis_frame_size || frame.pts != pts || (key && !(frame.flags & AOM_FRAME_IS_KEY)))
            throw std::runtime_error("Invalid AV1 temporal unit");
        const auto* data = static_cast<const std::uint8_t*>(frame.buf);
        unit.assign(data, data + frame.sz);
    }
    if (unit.empty()) throw std::runtime_error("AV1 encoder produced no frame");
    s.need_key = false;
    return unit;
} catch (const std::bad_alloc&) {
    throw std::runtime_error("AV1 packet allocation failed");
}

}  // namespace deskvideo
