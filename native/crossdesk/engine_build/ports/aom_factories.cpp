// SPDX-License-Identifier: LGPL-3.0-only
// Software AV1 selection for the direct-only MiniRTC build.
#include "video_decoder_factory.h"
#include "video_encoder_factory.h"

#include <exception>
#include <utility>

#include "aom_av1_decoder.h"
#include "aom_av1_encoder.h"

namespace minirtc {
VideoEncoderFactory::VideoEncoderFactory() = default;
VideoEncoderFactory::~VideoEncoderFactory() = default;
VideoDecoderFactory::VideoDecoderFactory() = default;
VideoDecoderFactory::~VideoDecoderFactory() = default;

bool VideoEncoderFactory::CheckIsHardwareAccelerationSupported(VideoCodecType) {
  return false;
}
bool VideoDecoderFactory::CheckIsHardwareAccelerationSupported(VideoCodecType) {
  return false;
}

std::unique_ptr<MediaCodec> VideoEncoderFactory::CreateVideoEncoder(
    std::shared_ptr<SystemClock> clock, bool, VideoCodecType codec_type) {
  if (codec_type != VideoCodecType::AV1 || !clock) return nullptr;
  return std::make_unique<AomAv1Encoder>(std::move(clock));
}

std::unique_ptr<MediaCodec> VideoDecoderFactory::CreateVideoDecoder(
    std::shared_ptr<SystemClock> clock, bool, VideoCodecType codec_type, bool) {
  if (codec_type != VideoCodecType::AV1 || !clock) return nullptr;
  return std::make_unique<AomAv1Decoder>(std::move(clock));
}

std::unique_ptr<MediaCodec> VideoEncoderFactory::CreateInitializedVideoEncoder(
    std::shared_ptr<SystemClock> clock, const MediaCodecConfig& config,
    bool hardware_acceleration, VideoCodecType codec_type) try {
  auto codec = CreateVideoEncoder(std::move(clock), hardware_acceleration, codec_type);
  if (codec && codec->Init(config) == 0) return codec;
  return nullptr;
} catch (const std::exception& error) {
  LOG_ERROR("AV1 encoder initialization failed: {}", error.what());
  return nullptr;
}

std::unique_ptr<MediaCodec> VideoDecoderFactory::CreateInitializedVideoDecoder(
    std::shared_ptr<SystemClock> clock, bool hardware_acceleration,
    VideoCodecType codec_type, bool native_video_output) try {
  auto codec = CreateVideoDecoder(std::move(clock), hardware_acceleration,
                                  codec_type, native_video_output);
  if (codec && codec->Init() == 0) return codec;
  return nullptr;
} catch (const std::exception& error) {
  LOG_ERROR("AV1 decoder initialization failed: {}", error.what());
  return nullptr;
}
}  // namespace minirtc
