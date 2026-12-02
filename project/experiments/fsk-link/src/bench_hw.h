#pragma once

#include <stddef.h>
#include <stdint.h>
#ifdef FSK_LINK_LBT10
#include "lbt_policy.h"
#endif

namespace hw {

#ifdef FSK_LINK_LBT10
struct XoscTransition;
#endif
struct Stats {
  uint64_t sleep_us;
  uint32_t gpio_wakes, timer_wakes, fifo_overruns;
  // Longest observed IRQ-to-FIFO-service latency (conservative upper bound
  // when the IRQ arrived while the ESP32 was sleeping).
  uint32_t max_service_us;
};

// Single caller. Rates are in bit/s, frequencies in Hz, RSSI in whole dBm.
// The radio is required; a missing ADXL345 disables only capture().
bool init(uint32_t rate, uint32_t hz
#ifdef FSK_LINK_LBT10
          , XoscTransition *initXosc = nullptr
#endif
          );
int bandwidth(uint32_t rate);
int deviation(uint32_t rate);
// Guarded estimate for the duty limiter; unguarded frame duration for reports.
uint32_t airtime(uint32_t rate, size_t bytes, bool guarded = true);
#ifdef FSK_LINK_LBT10
struct LbtMeasurement {
  lbt::Assessment cca;
  int16_t raw_status = -1, raw_rssi = -1;
};
struct LbtTx : LbtMeasurement {
  int64_t set_tx_us = 0, tx_done_us = 0;
};
struct XoscTransition {
  int32_t elapsed_us = -1, busy_seen = -1, status = -1, mode = -1, device_errors = -1;
};
struct LbtProbe : LbtMeasurement {
  XoscTransition xosc;
  const char *stage = nullptr;
  bool ok = false;
};
// One CCA and, only if clear and fresh at commit, one TX. No internal retry.
void txLbt(const uint8_t *data, size_t bytes, int64_t deadline, bool (*cancelled)(),
           Stats &stats, LbtTx &out);
// Stopped-only, cold RC -> XOSC -> RX -> RC; has no TX authorization or path.
void probeLbt(bool (*cancelled)(), LbtProbe &out);
#else
bool tx(const uint8_t *data, size_t bytes, bool light, Stats &stats);
#endif
#ifdef FSK_LINK_TXDIAG
struct TxFailure {
  const char *stage = nullptr;
  // -1 means unavailable. The raw status byte is not decoded or assumed valid.
  int32_t busy = -1, dio1 = -1, wait_high = -1;
  int32_t status_raw = -1, status_opcode = -1, irq = -1, device_errors = -1;
};
// Snapshot of the last failed tx(), not touched by reset/configuration/recovery.
TxFailure lastTxFailure();
#endif
bool listen();
int receive(uint8_t *out, size_t cap, int16_t &rssi, bool light, Stats &stats,
            uint32_t wait_ms);
bool capture(uint8_t *xyz9600, bool light, Stats &stats);
void idle();
void pause(uint32_t ms, bool light, Stats &stats);

} // namespace hw
