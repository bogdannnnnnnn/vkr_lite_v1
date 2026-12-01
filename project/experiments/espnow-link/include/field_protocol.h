#pragma once
#include "wire.h"

namespace field {
constexpr uint8_t TELEMETRY = 4;
struct __attribute__((packed)) Telemetry {
  uint64_t uptime_ms;
  uint32_t generated, send_enqueued, send_callback_ok, send_callback_fail;
  uint32_t samples_acquired, samples_sent, fifo_overruns, sensor_invalid;
  uint32_t sensor_local_drops, sensor_queue_overflows, sensor_pending_blocks;
};
static_assert(sizeof(wire::Header) + sizeof(Telemetry) + 4 <= wire::MAX_BYTES,
              "field telemetry exceeds ESP-NOW frame");
// One peer, one session: bounded memory without the benchmark's 60k-frame cap.
// Results below the retained window are deliberately not counted as unique.
enum class Seen { Fresh, Duplicate, TooOld };
class SequenceWindow {
  uint32_t highest_ = 0;
  uint64_t bits_ = 0;
  bool initialized_ = false;
public:
  void clear() { highest_ = 0; bits_ = 0; initialized_ = false; }
  Seen observe(uint32_t sequence) {
    if (!initialized_) { initialized_ = true; highest_ = sequence; bits_ = 1; return Seen::Fresh; }
    if (sequence > highest_) {
      uint32_t shift = sequence - highest_;
      bits_ = shift >= 64 ? 1 : (bits_ << shift) | 1;
      highest_ = sequence;
      return Seen::Fresh;
    }
    uint32_t behind = highest_ - sequence;
    if (behind >= 64) return Seen::TooOld;
    uint64_t mask = uint64_t(1) << behind;
    if (bits_ & mask) return Seen::Duplicate;
    bits_ |= mask; return Seen::Fresh;
  }
};
} // namespace field
