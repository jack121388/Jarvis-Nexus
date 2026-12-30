// SPDX-License-Identifier: LGPL-3.0-only
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>

namespace minirtc::frame_epoch {

// Private AV1 temporal-unit trailer, inside the existing SRTP payload. A
// complete OBU_PADDING with size field, 9 payload bytes and AV1 trailing bits.
// MiniRTC packetizes this OBU under the picture's own RTP timestamp. It
// reassembles only complete, consecutive fragments of that same timestamp.
inline constexpr std::uint8_t kHeader[] = {0x7a, 9, 'J', 'V', 'S', 1};
inline constexpr std::size_t kSize = sizeof(kHeader) + 4 + 1;

inline void Write(std::uint8_t* tail, std::uint32_t epoch) {
  std::memcpy(tail, kHeader, sizeof(kHeader));
  for (int i = 0; i < 4; ++i)
    tail[sizeof(kHeader) + i] = static_cast<std::uint8_t>(epoch >> (24 - i * 8));
  tail[kSize - 1] = 0x80;
}

inline bool Read(const std::uint8_t* data, std::size_t size, std::uint32_t& epoch) {
  if (!data || size <= kSize) return false;
  const auto* tail = data + (size - kSize);
  if (std::memcmp(tail, kHeader, sizeof(kHeader)) || tail[kSize - 1] != 0x80)
    return false;
  epoch = 0;
  for (int i = 0; i < 4; ++i)
    epoch = (epoch << 8) | tail[sizeof(kHeader) + i];
  return true;
}

}  // namespace minirtc::frame_epoch
