#pragma once

#include <stdint.h>

namespace lbt {
// Bench parameters, not a national or ETSI compliance profile.
constexpr int16_t kThreshold = -180; // half dBm
constexpr uint32_t kListenUs = 5000, kMaxSampleGapUs = 250, kMaxClearAgeUs = 200;
constexpr uint32_t kBudgetUs = 75000, kBackoffUs = 10000;
constexpr uint8_t kMaxChecks = 4;
constexpr int64_t kNormalBusyLimitUs = 2000, kTcxoStartupUs = 20000;
// The configured delay is internal to the SX1262. Allow 5 ms beyond it for
// the radio mode transition and host observation, not for ordinary SPI BUSY.
constexpr int64_t kXoscStartupLimitUs = kTcxoStartupUs + 5000;
constexpr uint32_t kTcxoStartupTicks = kTcxoStartupUs * 64 / 1000; // 15.625 us/tick

constexpr int64_t boundedDeadline(int64_t start, int64_t limit, int64_t outer) {
  return start + limit < outer ? start + limit : outer;
}

struct XoscBusyResult {
  int64_t observed_us;
  bool busy_seen, ready;
};

// Called only after the SetStandby(XOSC) post-NSS guard delay. Timestamp
// after sampling BUSY so a late LOW cannot pass a stale deadline check.
template <typename Clock, typename Busy, typename Pause>
XoscBusyResult waitXoscBusy(int64_t released, int64_t outer,
                            Clock now, Busy busy, Pause pause) {
  const int64_t limit = boundedDeadline(released, kXoscStartupLimitUs, outer);
  bool busySeen = false;
  for (;;) {
    const bool high = busy();
    const int64_t observed = now();
    busySeen |= high;
    if (observed >= limit || !high) return {observed - released, busySeen, observed < limit};
    pause();
  }
}

constexpr bool allowedRun(bool tx, bool ack, bool light, uint32_t rate,
                          uint32_t payload, uint32_t factor) {
  return tx && !ack && !light && rate == 50000 && payload == 192 &&
         (factor == 9 || factor == 110);
}

enum class Decision : uint8_t { error, busy, clear };
struct Assessment {
  int64_t t_us = 0;
  uint32_t listen_us = 0;
  uint16_t samples = 0;
  int16_t peak_dbm_x2 = 0; // unused if samples == 0
  Decision decision = Decision::error;
};

inline bool isClearWindow(const Assessment &a) {
  return a.decision == Decision::clear && a.samples >= 2 && a.listen_us >= kListenUs &&
         a.peak_dbm_x2 < kThreshold;
}

struct Window {
  explicit Window(Assessment &result) : out(result) {}
  Assessment &out;
  int64_t first = 0;
  bool failed = false;

  // Semtech DS.SX1261-2.W.APP rev 2.2 (Dec 2024), tables 13-76, 13-81.
  // The command subfield is not a GetRssiInst validity flag: 2 means a
  // received packet is available, not an instantaneous RSSI sample.
  static bool validReading(uint8_t status, uint8_t raw) {
    // At either data rail there is no trustworthy energy measurement.
    return ((status >> 4) & 7) == 5 && ((status >> 1) & 7) <= 2 &&
           raw != 0 && raw != 0xff;
  }

  bool sample(int64_t at, int64_t complete, uint8_t status, uint8_t raw) {
    if (failed || !validReading(status, raw) ||
        complete < at || complete - at > kMaxSampleGapUs ||
        (out.samples && (at <= out.t_us || complete - out.t_us > kMaxSampleGapUs))) {
      failed = true;
      out.decision = Decision::error;
      return false;
    }
    if (!out.samples) first = complete;
    const int16_t dbm = -int16_t(raw);
    if (!out.samples || dbm > out.peak_dbm_x2) out.peak_dbm_x2 = dbm;
    ++out.samples;
    // The true latch falls inside each transaction. This is the measured
    // minimum span from the end of the first to the start of the last.
    out.listen_us = at > first ? uint32_t(at - first) : 0;
    out.t_us = at;
    out.decision = out.peak_dbm_x2 >= kThreshold ? Decision::busy :
                   out.samples >= 2 && out.listen_us >= kListenUs ? Decision::clear :
                   Decision::error;
    return true;
  }
};

inline bool permitsTx(const Assessment &a, int64_t now, int64_t deadline,
                      bool cancelled, bool radioReady) {
  return !cancelled && radioReady && isClearWindow(a) && now >= a.t_us &&
         now - a.t_us <= kMaxClearAgeUs && now < deadline;
}

inline bool mayRecheck(uint8_t check, int64_t now, int64_t deadline) {
  return check < kMaxChecks && deadline - now > kBackoffUs + kListenUs;
}
}  // namespace lbt
