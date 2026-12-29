// SPDX-License-Identifier: LGPL-3.0-only
// Copyright (c) 2024 by DI JUNKUN, All Rights Reserved.
// Adapted from CrossDesk's MiniRTC, src/media/video/encode/aom/aom_av1_encoder.h
// https://github.com/kunkundi/minirtc/tree/1bd859b1b92b029b4793e07f1be7a4e4f772ea0e
// Modified 2026-12-29 for Jarvis: fixed-size, synchronous NV12 input.

#pragma once

#include <cstdint>
#include <memory>
#include <vector>

namespace deskvideo {

class Encoder {
public:
    Encoder(int width, int height, int bitrate, int fps);
    ~Encoder();
    Encoder(const Encoder&) = delete;
    Encoder& operator=(const Encoder&) = delete;

    // Borrow width * height * 3 / 2 tightly packed bytes for this call.
    // Deliver the returned AV1 temporal units in order, without skipping any.
    std::vector<std::uint8_t> encode(const std::uint8_t* nv12);

private:
    struct State;
    std::unique_ptr<State> state_;
};

}  // namespace deskvideo
