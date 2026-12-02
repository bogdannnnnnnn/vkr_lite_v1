#pragma once

#include <stddef.h>
#include <stdint.h>

namespace wire {
constexpr uint8_t MAGIC = 0xF5;
constexpr uint8_t VERSION = 1;
constexpr uint8_t DATA = 1;
constexpr uint8_t ACK = 2;
constexpr uint8_t MAX_ATTEMPTS = 3;
constexpr size_t HEADER = 12;
constexpr size_t MAX_PAYLOAD = 192;
constexpr size_t MAX_FRAME = HEADER + MAX_PAYLOAD;
constexpr size_t XYZ_BYTES = 9600;
constexpr uint16_t MAX_COUNT = 300;

struct Header {
  uint8_t type, attempt;
  uint32_t run;
  uint16_t seq;
  uint8_t length;
};

inline bool payloadSize(uint32_t n) { return n == 48 || n == 96 || n == 192; }

inline void encode(uint8_t *p, const Header &h) {
  p[0] = MAGIC;
  p[1] = VERSION;
  p[2] = h.type;
  p[3] = h.attempt;
  for (unsigned i = 0; i < 4; ++i) p[4 + i] = uint8_t(h.run >> (8 * i));
  p[8] = uint8_t(h.seq);
  p[9] = uint8_t(h.seq >> 8);
  p[10] = h.length;
  p[11] = 0;
}

// Called only after hardware CRC acceptance.
inline bool decode(const uint8_t *p, size_t n, Header &h) {
  if (n < HEADER || p[0] != MAGIC || p[1] != VERSION || p[11] ||
      p[3] < 1 || p[3] > MAX_ATTEMPTS || n != HEADER + p[10]) return false;
  if ((p[2] != DATA || !payloadSize(p[10])) && (p[2] != ACK || p[10])) return false;
  h = {p[2], p[3], 0, uint16_t(uint16_t(p[8]) | uint16_t(p[9]) << 8), p[10]};
  for (unsigned i = 0; i < 4; ++i) h.run |= uint32_t(p[4 + i]) << (8 * i);
  return h.run != 0 && h.seq < MAX_COUNT;
}

inline uint8_t synthetic(uint32_t run, uint16_t seq, size_t index) {
  return uint8_t(run + uint32_t(seq) * 31 + uint32_t(index) * 17);
}
}  // namespace wire
