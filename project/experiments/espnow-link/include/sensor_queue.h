#pragma once
#include "wire.h"

namespace bench {
// Acquisition and transmission both run on loopTask. Radio callbacks never
// access this ring. A queued block owns its samples and quality metadata.
struct SensorBlock {
  int16_t samples[wire::SENSOR_SAMPLES][3];
  uint32_t firstSample, fifoOverruns;
  uint16_t flags;
  uint64_t readyUs;
};
template <size_t N> class SensorQueue {
  static_assert(N > 0, "sensor queue must not be empty");
  SensorBlock blocks[N];
  size_t tail = 0, count = 0;
public:
  static constexpr size_t capacity() { return N; }
  size_t size() const { return count; }
  void clear() { tail = count = 0; }
  bool push(const SensorBlock &block) {
    if (count == N) return false;
    blocks[(tail + count) % N] = block;
    ++count; return true;
  }
  const SensorBlock *front() const { return count ? &blocks[tail] : nullptr; }
  bool pop() {
    if (!count) return false;
    tail = (tail + 1) % N; --count; return true;
  }
};
} // namespace bench
