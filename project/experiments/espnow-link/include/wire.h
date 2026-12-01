#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

// ESP32 wire format: packed little endian. CRC-32/ISO-HDLC covers all bytes
// except the last four-byte little-endian CRC. Maximum ESP-NOW v1 frame: 250 B.
namespace wire {
constexpr uint32_t MAGIC = 0x31424e45; // ENB1
constexpr uint8_t VERSION = 1, TEST = 1, SENSOR = 2, ACK = 3;
constexpr uint16_t SENSOR_VALID = 1, FIFO_OVERRUN = 2;
constexpr size_t MAX_BYTES = 250, SENSOR_SAMPLES = 32;
struct __attribute__((packed)) Header {
  uint32_t magic;
  uint8_t version, type;
  uint16_t bytes;
  uint32_t session, sequence;
  uint64_t sent_us;
  uint32_t first_sample;
  uint16_t sample_count, flags;
  uint32_t fifo_overruns;
};
struct __attribute__((packed)) Ack {
  uint32_t unique, gaps, duplicates, bad_crc, payload_bytes, samples, sample_gaps;
};
static_assert(sizeof(Header) == 36, "wire header changed");
constexpr size_t SENSOR_BYTES = sizeof(Header) + SENSOR_SAMPLES * 6 + 4;
static_assert(SENSOR_BYTES == 232 && SENSOR_BYTES <= MAX_BYTES, "sensor frame size");
inline uint32_t crc32(const uint8_t *data, size_t n) {
  uint32_t crc = 0xffffffffU;
  while (n--) {
    crc ^= *data++;
    for (unsigned i = 0; i < 8; ++i)
      crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1U)));
  }
  return ~crc;
}
inline void seal(uint8_t *frame, size_t n) {
  uint32_t crc = crc32(frame, n - 4);
  memcpy(frame + n - 4, &crc, 4);
}
inline bool crcOk(const uint8_t *frame, size_t n) {
  if (n < sizeof(Header) + 4) return false;
  uint32_t given;
  memcpy(&given, frame + n - 4, 4);
  return crc32(frame, n - 4) == given;
}
inline uint8_t pattern(uint32_t session, uint32_t sequence, size_t i) {
  return uint8_t(session + sequence * 17U + uint32_t(i) * 29U);
}
} // namespace wire
