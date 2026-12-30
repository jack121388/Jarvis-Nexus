// SPDX-License-Identifier: LGPL-3.0-only
// Based on MiniRTC src/media/video/decode/aom/aom_av1_decoder.cpp.
// Copyright (c) 2024 by DI JUNKUN. Modified 2026-12-30 for the direct port.
#include "aom_av1_decoder.h"

#include <algorithm>
#include <new>
#include <thread>
#include <utility>

#include <libyuv.h>

#include "native_video_frame.h"
#include "frame_epoch.h"
#include "sdr_color.h"

namespace minirtc {

AomAv1Decoder::AomAv1Decoder(std::shared_ptr<SystemClock> clock)
    : clock_(std::move(clock)) {}

AomAv1Decoder::~AomAv1Decoder() {
  if (initialized_) aom_codec_destroy(&codec_);
}

int AomAv1Decoder::Init() {
  if (initialized_) return -1;
  aom_codec_dec_cfg_t config{};
  config.threads = std::clamp(std::thread::hardware_concurrency(), 1u, 8u);
  config.allow_lowbitdepth = 1;
  initialized_ = aom_codec_dec_init(&codec_, aom_codec_av1_dx(), &config, 0) == AOM_CODEC_OK;
  return initialized_ ? 0 : -1;
}

int AomAv1Decoder::Decode(
    std::unique_ptr<ReceivedFrame> input,
    std::function<void(const DecodedFrame*)> on_frame) {
  if (!initialized_ || !input || !input->Buffer() || !input->Size() || !on_frame)
    return -1;
  // Never infer the epoch from the arrival time or the latest control event.
  // A delayed old picture must not overwrite the newer AV1 reference chain.
  uint32_t epoch = 0;
  if (!frame_epoch::Read(input->Buffer(), input->Size(), epoch)) return -1;
  if (epoch < decoded_epoch_) return 0;
  const bool changed = epoch != decoded_epoch_;
  if (changed && !input->IsKeyFrame()) return -1;
  if (aom_codec_decode(&codec_, input->Buffer(), input->Size() - frame_epoch::kSize,
                       nullptr) != AOM_CODEC_OK)
    return -1;

  // Native MiniRTC's realtime encoder submits one visible picture per RTP
  // timestamp. Reject unexpected extra pictures before delivering callbacks.
  aom_codec_iter_t iter = nullptr;
  const auto* image = aom_codec_get_frame(&codec_, &iter);
  if (!image || aom_codec_get_frame(&codec_, &iter)) return -1;
  if (changed) {
    int flags = 0;
    if (aom_codec_control(&codec_, AOMD_GET_FRAME_FLAGS, &flags) != AOM_CODEC_OK ||
        !(flags & AOM_FRAME_IS_KEY)) return -1;
  }
  int corrupted = 0;
  if (aom_codec_control(&codec_, AOMD_GET_FRAME_CORRUPTED, &corrupted) != AOM_CODEC_OK ||
      corrupted || image->fmt != AOM_IMG_FMT_I420 || image->bit_depth != 8 ||
      image->monochrome || image->x_chroma_shift != 1 || image->y_chroma_shift != 1 ||
      image->d_w > MINIRTC_MAX_WIDTH || image->d_h > MINIRTC_MAX_HEIGHT)
    return -1;

  size_t bytes = 0;
  if (!GetNv12FrameSize(image->d_w, image->d_h, &bytes)) return -1;
  const int width = static_cast<int>(image->d_w);
  const int height = static_cast<int>(image->d_h);
  if (!image->planes[0] || !image->planes[1] || !image->planes[2] ||
      image->stride[0] < width || image->stride[1] < width / 2 || image->stride[2] < width / 2)
    return -1;

  // Reuse a tightly packed NV12 frame. libaom's I420 planes may all have
  // padding, including for widths that are not multiples of 64 pixels.
  try {
    if (frame_.Size() != bytes)
      frame_ = DecodedFrame(bytes, image->d_w, image->d_h);
  } catch (const std::bad_alloc&) {
    return -1;
  }
  auto* y = frame_.MutableBuffer();
  if (!y || libyuv::I420ToNV12(image->planes[0], image->stride[0],
                               image->planes[1], image->stride[1],
                               image->planes[2], image->stride[2],
                               y, width, y + size_t(width) * height, width,
                               width, height) != 0)
    return -1;
  SdrColor{image->range == AOM_CR_FULL_RANGE, image->mc == AOM_CICP_MC_BT_709}
      .Normalize(y, width, height);

  decoded_epoch_ = frame_.epoch = epoch;
  frame_.SetWidth(input->Width());
  frame_.SetHeight(input->Height());
  frame_.SetDecodedWidth(image->d_w);
  frame_.SetDecodedHeight(image->d_h);
  frame_.SetCapturedTimestamp(input->CapturedTimestamp());
  frame_.SetReceivedTimestamp(input->ReceivedTimestamp());
  frame_.SetDecodedTimestamp(clock_->CurrentTime());
  on_frame(&frame_);
  return 0;
}
}  // namespace minirtc
