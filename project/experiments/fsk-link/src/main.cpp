#include <Arduino.h>
#include <esp_attr.h>
#include <esp_err.h>
#include <esp_mac.h>
#include <esp_sleep.h>
#include <esp_timer.h>
#include <atomic>
#include <inttypes.h>
#include <string.h>

#include "bench_hw.h"
#include "wire.h"

#ifdef FSK_LINK_LBT10
#define FSK_LINK_LBT10_ID "fsk-link-lbt10-2"
#endif

// This image has no NVS consumers. In the pinned Arduino core initArduino()
// initializes NVS before setup() and may erase the production partition on
// format/version errors. Skip only that initialization; leave the core intact.
extern "C" esp_err_t __wrap_nvs_flash_init(void) { return ESP_OK; }

namespace {
constexpr uint32_t HZ = 868900000;
constexpr int POWER_DBM = -9;
constexpr uint32_t RATES[] = {
    25000, 37500, 50000, 75000, 100000, 125000, 150000,
    175000, 200000, 225000, 250000, 275000, 300000,
};
constexpr uint32_t MAX_FACTOR = 1000;
#ifdef FSK_LINK_DUTY10
#ifndef FSK_LINK_TXDIAG
#error "FSK_LINK_DUTY10 requires the TX diagnostic safeguards"
#endif
#define FSK_LINK_DUTY10_ID "fsk-link-duty10-1"
constexpr uint32_t DUTY10_FACTOR = 9;
static_assert(HZ == 868900000 && POWER_DBM == -9, "fast pacing requires the fixed RF profile");

constexpr bool allowedDutyFactor(uint32_t factor, uint32_t rate, bool tx, bool ack) {
  // Only one-way TX on the E106 benchmark grid can use factor 9.
  return (factor >= 110 && factor <= MAX_FACTOR) ||
         (factor == DUTY10_FACTOR && tx && !ack &&
          rate >= 25000 && rate <= 250000 && rate % 25000 == 0);
}
#endif
constexpr uint32_t RX_SLICE_MS = 15;
constexpr uint32_t ACK_TURN_US = 20000;
constexpr uint32_t ACK_TOLERANCE_US = 25000;
constexpr uint32_t ACK_WINDOW_US = 80000;
constexpr uint32_t RTC_MAGIC = 0x46534B31;
constexpr unsigned LOG_SIZE = 48, LOG_RESERVE = 7, CMD_SIZE = 12;

struct Config {
  uint32_t run = 0, rate = 0;
  uint16_t count = 0, factor = 0;
  uint8_t payload = 0;
  bool tx = false, xyz = false, light = false, ack = false;
  int bw = 0, dev = 0;
  uint32_t dataAir = 0, ackAir = 0;
};

struct Counts {
  uint32_t txDone = 0, rxOk = 0, rxUnique = 0, ackSent = 0, ackOk = 0;
  uint32_t rxInvalid = 0, ackTimeouts = 0, ackDutySkips = 0, txFailed = 0;
  uint32_t logDrops = 0, rxErrors = 0, rxCrc = 0, deadlineMisses = 0;
  uint64_t maxLateUs = 0, acquireUs = 0;
  hw::Stats hw{};
};

enum class Kind : uint8_t { Info, Ready, Start, Tx, Rx, Ack, Source, Crc, End, Stats, Error, Stopped, Deep
#ifdef FSK_LINK_LBT10
                           , Cca, LbtProbe
#endif
};
struct Event {
  Kind kind{};
  Config cfg{};
  Counts ct{};
  uint64_t at = 0, gate = 0, deadline = 0;
  uint32_t run = 0, air = 0, seconds = 0;
  uint16_t seq = 0;
  uint8_t attempt = 0, n = 0;
  int16_t rssi = 0;
  const char *reason = nullptr;
  const char *state = nullptr;
#ifdef FSK_LINK_TXDIAG
  hw::TxFailure txDiag{};
#endif
#ifdef FSK_LINK_LBT10
  hw::LbtTx lbtTx{};
  hw::LbtProbe probe{};
  uint32_t nonce = 0;
  uint8_t check = 0;
#endif
  uint8_t bytes[wire::MAX_PAYLOAD];
};
struct Command {
  char text[128];
  bool overflow;
#ifdef FSK_LINK_LBT10
  bool stop;
#endif
};

enum class Phase : uint8_t { Stopped, TxGate, TxSend, TxWaitAck, RxWait, RxSendAck, Finishing, Deep };
Phase phase = Phase::Stopped;
Config cfg{};
Counts ct{};
QueueHandle_t logs, commands;
std::atomic<bool> endWritten{false}, deepWritten{false};
std::atomic<uint32_t> inputDrops{0};
#ifdef FSK_LINK_LBT10
std::atomic<uint32_t> pendingStop{0};
std::atomic<bool> droppedStop{false};
int64_t ccaDeadline = 0, ccaRetryAt = 0;
uint8_t ccaCheck = 0;
bool lbtProbeClear = false;  // Volatile to this boot, never persisted across resets.

bool stopPending() { return pendingStop.load() || droppedStop.load(); }

bool isStop(const char *text) {
  while (*text == ' ' || *text == '\t') ++text;
  if (strncmp(text, "STOP", 4)) return false;
  text += 4;
  while (*text == ' ' || *text == '\t') ++text;
  return !*text;
}
#endif
char node[24];
RTC_DATA_ATTR uint32_t rtcMagic, rtcRun;
uint32_t wokeRun = 0, deepSeconds = 0;
esp_sleep_wakeup_cause_t wakeCause;
uint64_t bootHold = 0, txAllowed = 0, replyAt = 0, replyDeadline = 0;
uint64_t ackDeadline = 0, finishedAt = 0;
const char *finishReason = nullptr;
uint16_t seq = 0;
uint8_t attempt = 1;
wire::Header pendingAck{};
bool needListen = true, endQueued = false;
// Accept the PHY's full length range so foreign CRC-valid packets can be
// rejected in wire::decode, not mistaken for SPI/transport failures.
uint8_t frame[255], source[wire::XYZ_BYTES], rxSource[wire::XYZ_BYTES];
bool seen[wire::MAX_COUNT];

uint64_t nowUs() { return uint64_t(esp_timer_get_time()); }
const char *phaseName() {
  switch (phase) {
    case Phase::Stopped: return "stopped";
    case Phase::TxGate: return "tx_gate";
    case Phase::TxSend: return "tx_send";
    case Phase::TxWaitAck: return "tx_wait_ack";
    case Phase::RxWait: return "rx_wait";
    case Phase::RxSendAck: return "rx_send_ack";
    case Phase::Finishing: return "finishing";
    case Phase::Deep: return "deep";
  }
  return "unknown";
}

bool post(const Event &e, bool essential = false) {
  // Single producer: leave space for ready/source/start/errors/end even if USB stalls.
  if ((!essential && uxQueueSpacesAvailable(logs) <= LOG_RESERVE) ||
      xQueueSend(logs, &e, 0) != pdTRUE) {
    ++ct.logDrops;
    return false;
  }
  return true;
}

Event event(Kind kind, uint64_t at = nowUs()) {
  Event e{};
  e.kind = kind;
  e.run = cfg.run;
  e.at = at;
  return e;
}

void error(const char *reason, bool essential = false, uint32_t run = 0,
           uint16_t s = 0, uint8_t a = 0
#ifdef FSK_LINK_TXDIAG
           , const hw::TxFailure *txDiag = nullptr
#endif
           ) {
  auto e = event(Kind::Error);
  e.run = run;
  e.reason = reason;
  e.seq = s;
  e.attempt = a;
#ifdef FSK_LINK_TXDIAG
  if (txDiag) e.txDiag = *txDiag;
#endif
  post(e, essential);
}

void stats(Kind kind, bool essential = false) {
  auto e = event(kind);
  e.cfg = cfg;
  e.ct = ct;
  e.gate = txAllowed;
  e.state = phaseName();
  e.deadline = phase == Phase::TxWaitAck ? ackDeadline :
               phase == Phase::RxSendAck ? replyDeadline : 0;
  post(e, essential);
}

void packetEvent(Kind kind, uint16_t s, uint8_t a, uint64_t at,
                 const uint8_t *data, uint8_t n, int16_t rssi = 0) {
  auto e = event(kind, at);
  e.seq = s;
  e.attempt = a;
  e.n = n;
  e.air = cfg.dataAir;
  e.rssi = rssi;
  memcpy(e.bytes, data, n);
  post(e);
}

void hexOf(char *out, const uint8_t *in, size_t n) {
  constexpr char digits[] = "0123456789abcdef";
  for (size_t i = 0; i < n; ++i) {
    *out++ = digits[in[i] >> 4];
    *out++ = digits[in[i] & 15];
  }
  *out = '\0';
}

#ifdef FSK_LINK_TXDIAG
const char *diagValue(int32_t value, char (&text)[12]) {
  if (value < 0) return "null";
  snprintf(text, sizeof(text), "%" PRId32, value);
  return text;
}
#endif

// Only the USB task formats and writes JSON. A Source queue item expands to
// the whole original capture, even if a later RF error or STOP prevents TX.
void formatEvent(char *line, size_t cap, const Event &e, uint16_t srcSeq) {
  char hex[2 * wire::MAX_PAYLOAD + 1];
  switch (e.kind) {
    case Kind::Info:
      snprintf(line, cap,
               "{\"event\":\"info\",\"node\":\"%s\",\"version\":\"fsk-link-1\","
               "\"state\":\"%s\",\"hz\":%" PRIu32 ",\"power_dbm\":%d,\"run_id\":%" PRIu32
               ",\"t_us\":%" PRIu64 ",\"next_tx_us\":%" PRIu64 ",\"boot_hold_us\":%" PRIu64
                ",\"wake_cause\":%d,\"deep_run_id\":%" PRIu32
#if defined(FSK_LINK_LBT10)
                 ",\"implementation\":\"" FSK_LINK_LBT10_ID "\""
#elif defined(FSK_LINK_DUTY10)
                 ",\"implementation\":\"" FSK_LINK_DUTY10_ID "\""
#elif defined(FSK_LINK_TXDIAG)
                 ",\"implementation\":\"fsk-link-txdiag-1\""
#endif
                "}\n",
               node, e.state, HZ, POWER_DBM, e.run, e.at, e.gate, bootHold, int(wakeCause), wokeRun);
      break;
    case Kind::Ready:
      snprintf(line, cap,
               "{\"event\":\"ready\",\"node\":\"%s\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64
               ",\"role\":\"%s\",\"rate\":%" PRIu32 ",\"payload\":%u,\"count\":%u,\"mode\":\"%s\","
               "\"sleep\":\"%s\",\"ack\":%u,\"factor\":%u,\"hz\":%" PRIu32 ",\"power_dbm\":%d,"
               "\"bw_hz\":%d,\"dev_hz\":%d,\"air_us\":%" PRIu32 ",\"ack_air_us\":%" PRIu32
               ",\"next_tx_us\":%" PRIu64 ",\"boot_hold_us\":%" PRIu64
#if defined(FSK_LINK_LBT10)
                ",\"implementation\":\"" FSK_LINK_LBT10_ID "\""
#elif defined(FSK_LINK_DUTY10)
               "%s"
#endif
               "}\n",
               node, e.run, e.at, e.cfg.tx ? "TX" : "RX", e.cfg.rate, unsigned(e.cfg.payload),
               unsigned(e.cfg.count), e.cfg.xyz ? "xyz" : "syn", e.cfg.light ? "light" : "awake",
               unsigned(e.cfg.ack), unsigned(e.cfg.factor), HZ, POWER_DBM, e.cfg.bw, e.cfg.dev,
               e.cfg.dataAir, e.cfg.ackAir, e.gate, bootHold
#if defined(FSK_LINK_DUTY10) && !defined(FSK_LINK_LBT10)
               , e.cfg.factor == DUTY10_FACTOR ? ",\"implementation\":\"" FSK_LINK_DUTY10_ID "\"" : ""
#endif
               );
      break;
    case Kind::Tx:
    case Kind::Rx:
      hexOf(hex, e.bytes, e.n);
      if (e.kind == Kind::Tx) {
        snprintf(line, cap, "{\"event\":\"tx\",\"run_id\":%" PRIu32 ",\"seq\":%u,\"attempt\":%u,"
                 "\"t_us\":%" PRIu64 ",\"n\":%u,\"hex\":\"%s\",\"air_us\":%" PRIu32
#ifdef FSK_LINK_LBT10
                 ",\"cca_check\":%u,\"set_tx_us\":%" PRId64
#endif
                 "}\n",
                 e.run, unsigned(e.seq), unsigned(e.attempt), e.at, unsigned(e.n), hex, e.air
#ifdef FSK_LINK_LBT10
                 , unsigned(e.check), e.lbtTx.set_tx_us
#endif
                 );
      } else {
        snprintf(line, cap, "{\"event\":\"rx\",\"run_id\":%" PRIu32 ",\"seq\":%u,\"attempt\":%u,"
                 "\"t_us\":%" PRIu64 ",\"n\":%u,\"hex\":\"%s\",\"air_us\":%" PRIu32 ",\"rssi\":%d}\n",
                 e.run, unsigned(e.seq), unsigned(e.attempt), e.at, unsigned(e.n), hex, e.air, int(e.rssi));
      }
      break;
#ifdef FSK_LINK_LBT10
    case Kind::LbtProbe: {
      const auto &p = e.probe;
      const auto &a = p.cca;
      const auto &x = p.xosc;
      const char *decision = a.decision == lbt::Decision::clear ? "clear" :
                             a.decision == lbt::Decision::busy ? "busy" : "error";
      char peak[8], values[7][12];
      if (a.samples) snprintf(peak, sizeof(peak), "%d", int(a.peak_dbm_x2));
      snprintf(line, cap,
               "{\"event\":\"lbt_probe\",\"nonce\":%" PRIu32 ",\"node\":\"%s\","
               "\"implementation\":\"" FSK_LINK_LBT10_ID "\",\"t_us\":%" PRIu64
               ",\"xosc_us\":%s,\"xosc_busy\":%s,\"xosc_status\":%s,\"xosc_mode\":%s,"
               "\"xosc_device_errors\":%s,\"decision\":\"%s\",\"samples\":%u,"
               "\"peak_dbm_x2\":%s,\"listen_us\":%" PRIu32 ",\"threshold_dbm_x2\":%d,"
               "\"raw_status\":%s,\"raw_rssi\":%s,\"stage\":\"%s\",\"no_tx\":true,\"ok\":%s}\n",
               e.nonce, node, e.at, diagValue(x.elapsed_us, values[0]),
               diagValue(x.busy_seen, values[1]), diagValue(x.status, values[2]),
               diagValue(x.mode, values[3]), diagValue(x.device_errors, values[4]), decision,
               unsigned(a.samples), a.samples ? peak : "null", a.listen_us, int(lbt::kThreshold),
               diagValue(p.raw_status, values[5]), diagValue(p.raw_rssi, values[6]), p.stage,
               p.ok ? "true" : "false");
      break;
    }
    case Kind::Cca: {
      const auto &a = e.lbtTx.cca;
      const char *decision = a.decision == lbt::Decision::clear ? "clear" :
                             a.decision == lbt::Decision::busy ? "busy" : "error";
      char peak[8], rawStatus[12], rawRssi[12];
      if (a.samples) snprintf(peak, sizeof(peak), "%d", int(a.peak_dbm_x2));
      snprintf(line, cap, "{\"event\":\"cca\",\"run_id\":%" PRIu32 ",\"seq\":%u,"
               "\"check\":%u,\"decision\":\"%s\",\"samples\":%u,"
               "\"peak_dbm_x2\":%s,\"threshold_dbm_x2\":%d,\"listen_us\":%" PRIu32
               ",\"t_us\":%" PRIu64 ",\"raw_status\":%s,\"raw_rssi\":%s,\"stage\":%s%s%s}\n",
               e.run, unsigned(e.seq), unsigned(e.check), decision, unsigned(a.samples),
               a.samples ? peak : "null", int(lbt::kThreshold), a.listen_us, e.at,
               diagValue(e.lbtTx.raw_status, rawStatus), diagValue(e.lbtTx.raw_rssi, rawRssi),
               e.reason ? "\"" : "", e.reason ? e.reason : "null", e.reason ? "\"" : "");
      break;
    }
#endif
    case Kind::Source:
      hexOf(hex, source + size_t(srcSeq) * e.cfg.payload, e.cfg.payload);
      snprintf(line, cap, "{\"event\":\"source\",\"run_id\":%" PRIu32 ",\"seq\":%u,"
               "\"t_us\":%" PRIu64 ",\"n\":%u,\"hex\":\"%s\",\"count\":%u,\"source_bytes\":%u}\n",
               e.run, unsigned(srcSeq), e.at, unsigned(e.cfg.payload), hex, unsigned(e.cfg.count),
               unsigned(wire::XYZ_BYTES));
      break;
    case Kind::Ack:
      snprintf(line, cap, "{\"event\":\"ack\",\"run_id\":%" PRIu32 ",\"seq\":%u,\"attempt\":%u,"
               "\"t_us\":%" PRIu64 "}\n", e.run, unsigned(e.seq), unsigned(e.attempt), e.at);
      break;
    case Kind::Crc:
      snprintf(line, cap, "{\"event\":\"crc\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64 "}\n",
               e.run, e.at);
      break;
    case Kind::Stats:
    case Kind::End:
      snprintf(line, cap,
               "{\"event\":\"%s\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64
               ",\"state\":\"%s\",\"reason\":\"%s\",\"tx_done\":%" PRIu32 ",\"rx_ok\":%" PRIu32
               ",\"log_drops\":%" PRIu32 ",\"sleep_us\":%" PRIu64 ",\"gpio_wakes\":%" PRIu32
               ",\"timer_wakes\":%" PRIu32 ",\"fifo_overruns\":%" PRIu32 ",\"max_service_us\":%" PRIu32
               ",\"rx_unique\":%" PRIu32 ",\"rx_invalid\":%" PRIu32 ",\"rx_errors\":%" PRIu32
               ",\"rx_crc\":%" PRIu32
               ",\"acks_sent\":%" PRIu32 ",\"acks_received\":%" PRIu32 ",\"ack_timeouts\":%" PRIu32
               ",\"ack_duty_skips\":%" PRIu32 ",\"tx_failed\":%" PRIu32 ",\"deadline_misses\":%" PRIu32
               ",\"max_late_us\":%" PRIu64 ",\"deadline_us\":%" PRIu64 ",\"next_tx_us\":%" PRIu64
               ",\"acquire_us\":%" PRIu64 ",\"input_drops\":%" PRIu32 "}\n",
               e.kind == Kind::End ? "end" : "stats", e.run, e.at, e.state, e.reason ? e.reason : "",
               e.ct.txDone, e.ct.rxOk, e.ct.logDrops, e.ct.hw.sleep_us, e.ct.hw.gpio_wakes,
               e.ct.hw.timer_wakes, e.ct.hw.fifo_overruns, e.ct.hw.max_service_us, e.ct.rxUnique,
               e.ct.rxInvalid, e.ct.rxErrors, e.ct.rxCrc, e.ct.ackSent, e.ct.ackOk, e.ct.ackTimeouts,
               e.ct.ackDutySkips, e.ct.txFailed, e.ct.deadlineMisses, e.ct.maxLateUs,
               e.deadline, e.gate, e.ct.acquireUs, inputDrops.load());
      break;
    case Kind::Error:
#ifdef FSK_LINK_TXDIAG
      if (e.txDiag.stage) {
        char values[7][12];
        snprintf(line, cap, "{\"event\":\"error\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64
                 ",\"reason\":\"%s\",\"seq\":%u,\"attempt\":%u,"
                 "\"tx_diag\":{\"stage\":\"%s\",\"busy\":%s,\"dio1\":%s,\"wait_high\":%s,"
                 "\"status_raw\":%s,\"status_opcode\":%s,\"irq\":%s,\"device_errors\":%s}}\n",
                 e.run, e.at, e.reason, unsigned(e.seq), unsigned(e.attempt), e.txDiag.stage,
                 diagValue(e.txDiag.busy, values[0]), diagValue(e.txDiag.dio1, values[1]),
                 diagValue(e.txDiag.wait_high, values[2]), diagValue(e.txDiag.status_raw, values[3]),
                 diagValue(e.txDiag.status_opcode, values[4]), diagValue(e.txDiag.irq, values[5]),
                 diagValue(e.txDiag.device_errors, values[6]));
        break;
      }
#endif
      snprintf(line, cap, "{\"event\":\"error\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64
               ",\"reason\":\"%s\",\"seq\":%u,\"attempt\":%u}\n",
               e.run, e.at, e.reason, unsigned(e.seq), unsigned(e.attempt));
      break;
    case Kind::Deep:
      snprintf(line, cap, "{\"event\":\"deep\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64
               ",\"seconds\":%" PRIu32 "}\n", e.run, e.at, e.seconds);
      break;
    case Kind::Start:
    case Kind::Stopped:
      snprintf(line, cap, "{\"event\":\"%s\",\"run_id\":%" PRIu32 ",\"t_us\":%" PRIu64 "}\n",
               e.kind == Kind::Start ? "start" : "stopped", e.run, e.at);
      break;
  }
}

void usbTask(void *) {
  Command cmd{};
  size_t used = 0, offset = 0, length = 0;
  uint16_t sourceSeq = 0;
  bool current = false, boundary = false;
  Event e{};
  char line[1024];
  for (;;) {
    for (unsigned budget = 0; budget < 192 && Serial.available() > 0; ++budget) {
      const int c = Serial.read();
      if (c < 0) break;
      if (c == '\n') {
        if (used || cmd.overflow) {
          cmd.text[used] = '\0';
#ifdef FSK_LINK_LBT10
          cmd.stop = !cmd.overflow && isStop(cmd.text);
          if (cmd.stop) ++pendingStop;
          if (xQueueSend(commands, &cmd, 0) != pdTRUE) {
            ++inputDrops;
            if (cmd.stop) {
              droppedStop.store(true);
              --pendingStop;
            }
          }
#else
          if (xQueueSend(commands, &cmd, 0) != pdTRUE) ++inputDrops;
#endif
        }
        used = 0;
        cmd.overflow = false;
      } else if (c != '\r') {
        if (used < sizeof(cmd.text) - 1 && (c == '\t' || (c >= ' ' && c <= '~'))) {
          cmd.text[used++] = char(c);
        } else {
          cmd.overflow = true;
        }
      }
    }

    if (!Serial) {
      // Retain the current record; on reconnect replay it after a delimiter
      // instead of joining JSON across USB connection boundaries.
      if (offset) { offset = 0; boundary = true; }
    } else {
      // Block for outgoing evidence while idle; the timeout services USB input.
      if (!current && xQueueReceive(logs, &e, pdMS_TO_TICKS(RX_SLICE_MS)) == pdTRUE) {
        current = true;
        sourceSeq = 0;
        length = 0;
      }
      if (current && !length) {
        formatEvent(line, sizeof(line), e, sourceSeq);
        offset = 0;
        length = strlen(line);
      }
      const int avail = Serial.availableForWrite();
      if (avail > 16 && boundary) {
        if (Serial.write(uint8_t('\n')) == 1) boundary = false;
      } else if (avail > 16 && current) {
        size_t chunk = length - offset;
        if (chunk > 64) chunk = 64;
        if (chunk > size_t(avail - 16)) chunk = size_t(avail - 16);
        offset += Serial.write(reinterpret_cast<const uint8_t *>(line) + offset, chunk);
        if (offset == length) {
          offset = length = 0;
          if (e.kind != Kind::Source || ++sourceSeq == e.cfg.count) {
            current = false;
            if (e.kind == Kind::End) endWritten.store(true);
            if (e.kind == Kind::Deep) deepWritten.store(true);
          }
        }
      }
    }
    vTaskDelay(Serial ? 1 : pdMS_TO_TICKS(RX_SLICE_MS));
  }
}

bool number(const char *text, uint32_t &out) {
  if (!text || !*text) return false;
  out = 0;
  for (; *text; ++text) {
    if (*text < '0' || *text > '9') return false;
    const unsigned digit = *text - '0';
    if (out > (UINT32_MAX - digit) / 10) return false;
    out = out * 10 + digit;
  }
  return true;
}

bool allowedRate(uint32_t rate) {
  for (const auto allowed : RATES) if (rate == allowed) return true;
  return false;
}

void finish(const char *reason) {
  hw::idle();
  finishReason = reason;
  finishedAt = nowUs();
  endWritten.store(false);
  endQueued = false;
  phase = Phase::Finishing;
}

#ifdef FSK_LINK_TXDIAG
void finishTxFailure(const char *reason, uint16_t s, uint8_t a, bool attempted) {
  auto diag = attempted ? hw::lastTxFailure() : hw::TxFailure{};
  if (!attempted) diag.stage = "duty_guard";
  error(reason, false, cfg.run, s, a, &diag);
  finish(reason);  // Preserve the first failure; never retry the failed send.
}
#endif

void ready(const Config &next) {
  cfg = next;
  ct = {};
  seq = 0;
  attempt = 1;
#ifdef FSK_LINK_LBT10
  ccaCheck = 0;
  ccaRetryAt = ccaDeadline = 0;
#endif
  memset(seen, 0, sizeof(seen));
  if (!hw::init(cfg.rate, HZ)) {
    error("hardware_init_failed", true, cfg.run);
    finish("hardware_init_failed");
    return;
  }
  if (!cfg.tx && !hw::listen()) {
    error("rx_arm_failed", true, cfg.run);
    finish("rx_arm_failed");
    return;
  }
  if (cfg.tx && cfg.light) hw::idle();
  needListen = false;
  phase = cfg.tx ? Phase::TxGate : Phase::RxWait;
  stats(Kind::Ready, true);
}

void control(Command &cmd) {
#ifdef FSK_LINK_LBT10
  if (cmd.stop) --pendingStop;
#endif
  char *save = nullptr;
  char *arg[11];
  unsigned n = 0;
  for (auto *token = strtok_r(cmd.text, " \t", &save); token && n < 11;
       token = strtok_r(nullptr, " \t", &save)) arg[n++] = token;
#ifdef FSK_LINK_LBT10
  // Even a malformed or overflowing replacement must not leave the old
  // proof behind. Commands rejected while active do not execute a probe.
  if (phase == Phase::Stopped && n && !strcmp(arg[0], "LBT_PROBE")) lbtProbeClear = false;
#endif
  if (cmd.overflow) { error("invalid_command"); return; }
  if (!n) return;
  if (!strcmp(arg[0], "INFO") && n == 1) {
    stats(Kind::Info);
  } else if (!strcmp(arg[0], "STATS") && n == 1) {
    stats(Kind::Stats);
  } else if (!strcmp(arg[0], "STOP") && n == 1) {
    if (phase == Phase::Stopped) post(event(Kind::Stopped));
    else if (phase != Phase::Finishing && phase != Phase::Deep) finish("stop");
#ifdef FSK_LINK_LBT10
  } else if (!strcmp(arg[0], "LBT_PROBE")) {
    if (phase != Phase::Stopped) { error("not_stopped"); return; }
    uint32_t nonce;
    if (n != 2 || !number(arg[1], nonce)) { error("invalid_lbt_probe"); return; }
    auto evidence = event(Kind::LbtProbe);
    evidence.nonce = nonce;
    hw::probeLbt(stopPending, evidence.probe);
    evidence.at = nowUs();
    lbtProbeClear = post(evidence, true) && evidence.probe.ok &&
                    lbt::isClearWindow(evidence.probe.cca) && !stopPending();
#else
  } else if (!strcmp(arg[0], "DEEP") && n == 2) {
    uint32_t seconds;
    if (!number(arg[1], seconds) || !seconds) { error("invalid_deep_seconds", false, cfg.run); return; }
    // The operator's explicit DEEP is confirmation that host evidence is saved.
    if (phase != Phase::Stopped || !cfg.run || !endWritten.load()) {
      error("deep_requires_stopped_saved_run", false, cfg.run);
      return;
    }
    if (esp_sleep_enable_timer_wakeup(uint64_t(seconds) * 1000000ULL) != ESP_OK) {
      error("deep_timer_failed", false, cfg.run);
      return;
    }
    deepWritten.store(false);
    auto e = event(Kind::Deep);
    e.seconds = seconds;
    if (post(e)) { deepSeconds = seconds; phase = Phase::Deep; }
#endif
  } else if (!strcmp(arg[0], "RUN")) {
    uint32_t run = 0, rate, payload, count, ack, factor;
    if (n > 1) number(arg[1], run);
    if (n != 10 || !number(arg[1], run) || !run ||
        (strcmp(arg[2], "TX") && strcmp(arg[2], "RX")) ||
        !number(arg[3], rate) || !allowedRate(rate) ||
        !number(arg[4], payload) || !wire::payloadSize(payload) ||
        !number(arg[5], count) || !count || count > wire::MAX_COUNT ||
        (strcmp(arg[6], "syn") && strcmp(arg[6], "xyz")) ||
        (strcmp(arg[7], "awake") && strcmp(arg[7], "light")) ||
        (strcmp(arg[8], "0") && strcmp(arg[8], "1")) || !number(arg[8], ack) ||
        !number(arg[9], factor) ||
#if defined(FSK_LINK_LBT10)
        !lbt::allowedRun(!strcmp(arg[2], "TX"), ack != 0, !strcmp(arg[7], "light"),
                         rate, payload, factor)
#elif defined(FSK_LINK_DUTY10)
        !allowedDutyFactor(factor, rate, !strcmp(arg[2], "TX"), ack != 0)
#else
        factor < 110 || factor > MAX_FACTOR
#endif
        ) {
      error("invalid_run", false, run);
      return;
    }
    if (phase != Phase::Stopped) { error("not_stopped", false, run); return; }
#ifdef FSK_LINK_LBT10
    if (!lbtProbeClear) { error("lbt_probe_required", true, run); return; }
#endif
    Config next;
    next.run = run; next.rate = rate; next.payload = uint8_t(payload);
    next.count = uint16_t(count); next.factor = uint16_t(factor);
    next.tx = !strcmp(arg[2], "TX"); next.xyz = !strcmp(arg[6], "xyz");
    next.light = !strcmp(arg[7], "light"); next.ack = ack != 0;
    if (next.xyz && count != wire::XYZ_BYTES / payload) {
      error("invalid_xyz_count", false, run);
      return;
    }
    next.bw = hw::bandwidth(rate);
    next.dev = hw::deviation(rate);
    next.dataAir = hw::airtime(rate, wire::HEADER + payload, false);
    next.ackAir = hw::airtime(rate, wire::HEADER, false);
    if (next.bw <= 0 || next.dev <= 0 || !next.dataAir || !next.ackAir) {
      error("unsupported_profile", false, run);
      return;
    }
    ready(next);
  } else {
    error("invalid_command");
  }
}

void serviceControls() {
  Command cmd{};
  for (unsigned i = 0; i < CMD_SIZE && xQueueReceive(commands, &cmd, 0) == pdTRUE; ++i) control(cmd);
#ifdef FSK_LINK_LBT10
  if (droppedStop.exchange(false) && phase != Phase::Stopped && phase != Phase::Finishing)
    finish("stop");
#endif
}

void waitUntil(uint64_t when) {
  const uint64_t now = nowUs();
  if (now >= when) return;
  const uint64_t ms = (when - now) / 1000;
  if (!ms) vTaskDelay(1);
  else hw::pause(ms > RX_SLICE_MS ? RX_SLICE_MS : uint32_t(ms), cfg.light, ct.hw);
}

// Every RF TX path, even hardware failure and ACK retries, traverses this duty
// gate. Charge the predicted airtime after completion/abort, not before.
#ifndef FSK_LINK_LBT10
bool sendFrame(size_t n, uint64_t &doneAt) {
  const uint32_t air = hw::airtime(cfg.rate, n); // guarded, not the report value
#ifdef FSK_LINK_TXDIAG
  doneAt = 0; // A guard rejection never calls tx() or reports stale radio data.
#endif
  if (!bootHold || nowUs() < txAllowed) return false;
#ifdef FSK_LINK_DUTY10
  if (!air || !allowedDutyFactor(cfg.factor, cfg.rate, cfg.tx, cfg.ack) ||
      (cfg.factor == DUTY10_FACTOR &&
       (phase != Phase::TxSend || n != wire::HEADER + cfg.payload ||
        frame[2] != wire::DATA || frame[3] != 1))) return false;
#endif
  const bool done = hw::tx(frame, n, cfg.light, ct.hw);
  doneAt = nowUs();
  if (!done) { hw::idle(); ++ct.txFailed; }
  // For factor 9 this is nine guarded airtimes after TX ends or aborts,
  // yielding nominal duty below 10%; this is pacing, not listen-before-talk.
  txAllowed = nowUs() + uint64_t(air) * cfg.factor;
  return done;
}
#endif

void nextPacket(bool delivered) {
  if (cfg.ack && !delivered && attempt < wire::MAX_ATTEMPTS) {
    ++attempt;
    phase = Phase::TxSend;
  } else if (++seq == cfg.count) {
    finish("complete");
  } else {
    attempt = 1;
    phase = Phase::TxSend;
  }
}

void txGate() {
  if (nowUs() < txAllowed) { waitUntil(txAllowed); return; }
  if (cfg.xyz) {
    const uint64_t before = nowUs();
    const bool captured = hw::capture(source, cfg.light, ct.hw);
    ct.acquireUs = nowUs() - before;
    if (!captured) {
      error("xyz_capture_invalid", true, cfg.run);
      finish("xyz_capture_invalid");
      return;
    }
    auto e = event(Kind::Source);
    e.cfg = cfg;
    post(e, true);
  }
  // Return to command dispatch before permitting any RF send, in particular
  // when STOP arrived during synchronous accelerometer capture.
  post(event(Kind::Start), true);
  phase = Phase::TxSend;
}

void txSend() {
  if (nowUs() < txAllowed) { waitUntil(txAllowed); return; }
#ifdef FSK_LINK_LBT10
  if (stopPending()) { finish("stop"); return; }
  if (int64_t(nowUs()) < ccaRetryAt) { waitUntil(ccaRetryAt); return; }
#endif
  wire::encode(frame, {wire::DATA, attempt, cfg.run, seq, cfg.payload});
  uint8_t *payload = frame + wire::HEADER;
  if (cfg.xyz) memcpy(payload, source + size_t(seq) * cfg.payload, cfg.payload);
  else for (unsigned i = 0; i < cfg.payload; ++i) payload[i] = wire::synthetic(cfg.run, seq, i);
#ifdef FSK_LINK_LBT10
  // Only this path can call SetTx. Keep an evidence slot reserved for CCA
  // and a second one for confirmed TX (this task is the sole producer).
  const uint32_t air = hw::airtime(cfg.rate, wire::MAX_FRAME);
  if (!lbtProbeClear || !bootHold || nowUs() < txAllowed || !air || attempt != 1 ||
      !lbt::allowedRun(cfg.tx, cfg.ack, cfg.light, cfg.rate, cfg.payload, cfg.factor) ||
      uxQueueSpacesAvailable(logs) <= LOG_RESERVE + 1) {
    finishTxFailure("lbt_cca_error", seq, attempt, false);
    return;
  }
  if (!ccaCheck) ccaDeadline = int64_t(nowUs()) + lbt::kBudgetUs;
  ++ccaCheck;
  hw::LbtTx result;
  hw::txLbt(frame, wire::MAX_FRAME, ccaDeadline, stopPending, ct.hw, result);
  if (result.set_tx_us) {
    // On uncertain completion, charge through the radio's finite TX timeout
    // (plus command margin) instead of assuming TX stopped when the host did.
    const uint64_t checkedAt = nowUs();
    const uint64_t latestPossible = uint64_t(result.set_tx_us) + air + 32000 + 100;
    const uint64_t dutyFrom = result.tx_done_us || checkedAt >= latestPossible ? checkedAt : latestPossible;
    txAllowed = dutyFrom + uint64_t(air) * cfg.factor;
  }
  auto assessment = event(Kind::Cca, result.cca.t_us);
  assessment.seq = seq;
  assessment.check = ccaCheck;
  assessment.lbtTx = result;
  if (result.cca.decision == lbt::Decision::error) assessment.reason = hw::lastTxFailure().stage;
  post(assessment, true);
  if (!result.set_tx_us) {
    if (stopPending()) { finish("stop"); return; }
    if (result.cca.decision == lbt::Decision::busy) {
      const int64_t now = int64_t(nowUs());
      if (lbt::mayRecheck(ccaCheck, now, ccaDeadline)) {
        ccaRetryAt = now + lbt::kBackoffUs;
        return;
      }
      if (ccaCheck == lbt::kMaxChecks) { finish("lbt_busy_exhausted"); return; }
    }
    finishTxFailure("lbt_cca_error", seq, attempt, true);
    return;
  }
  if (!result.tx_done_us) {
    ++ct.txFailed;
    finishTxFailure("data_tx_failed", seq, attempt, true);
    return;
  }
  ++ct.txDone;
  auto sent = event(Kind::Tx, result.tx_done_us);
  sent.seq = seq;
  sent.attempt = attempt;
  sent.n = cfg.payload;
  sent.air = cfg.dataAir;
  sent.check = ccaCheck;
  sent.lbtTx = result;
  memcpy(sent.bytes, payload, cfg.payload);
  post(sent);
  ccaCheck = 0;
  ccaRetryAt = ccaDeadline = 0;
  if (stopPending()) finish("stop");
  else nextPacket(true);
#else
  uint64_t doneAt;
  if (!sendFrame(wire::HEADER + cfg.payload, doneAt)) {
#ifdef FSK_LINK_TXDIAG
    finishTxFailure("data_tx_failed", seq, attempt, doneAt != 0);
#else
    error("data_tx_failed", false, cfg.run, seq, attempt);
    nextPacket(false);
#endif
    return;
  }
  ++ct.txDone;
  packetEvent(Kind::Tx, seq, attempt, doneAt, payload, cfg.payload);
  if (!cfg.ack) {
    if (cfg.light) hw::idle();
    nextPacket(true);
    return;
  }
  if (!hw::listen()) {
    error("ack_rx_arm_failed", false, cfg.run, seq, attempt);
    nextPacket(false);
    return;
  }
  ackDeadline = doneAt + ACK_WINDOW_US + cfg.ackAir;
  needListen = false;
  phase = Phase::TxWaitAck;
#endif
}

void txWaitAck() {
  const uint64_t now = nowUs();
  if (now >= ackDeadline) {
    hw::idle();
    ++ct.ackTimeouts;
    nextPacket(false);
    return;
  }
  const uint32_t msLeft = uint32_t((ackDeadline - now) / 1000);
  if (!msLeft) { vTaskDelay(1); return; }
  int16_t rssi = 0;
  const int n = hw::receive(frame, sizeof(frame), rssi, cfg.light, ct.hw,
                            msLeft < RX_SLICE_MS ? msLeft : RX_SLICE_MS);
  const uint64_t at = nowUs();
  if (n <= 0) {
    if (n == -2) { ++ct.rxCrc; post(event(Kind::Crc, at)); }
    else if (n < 0) {
      ++ct.rxErrors;
      error("ack_rx_transport_failed", true, cfg.run, seq, attempt);
      finish("ack_rx_transport_failed");
    }
    return;
  }
  wire::Header h{};
  if (at > ackDeadline || !wire::decode(frame, size_t(n), h) || h.type != wire::ACK ||
      h.run != cfg.run || h.seq != seq || h.attempt != attempt) { ++ct.rxInvalid; return; }
  hw::idle();
  ++ct.ackOk;
  auto e = event(Kind::Ack, at);
  e.seq = seq;
  e.attempt = attempt;
  post(e);
  nextPacket(true);
}

bool dataValid(const wire::Header &h, const uint8_t *payload) {
  if (h.type != wire::DATA || h.run != cfg.run || h.seq >= cfg.count ||
      h.length != cfg.payload || (!cfg.ack && h.attempt != 1)) return false;
  if (cfg.xyz) {
    uint8_t *previous = rxSource + size_t(h.seq) * cfg.payload;
    if (seen[h.seq]) return memcmp(previous, payload, cfg.payload) == 0;
    memcpy(previous, payload, cfg.payload);
  } else {
    for (unsigned i = 0; i < h.length; ++i)
      if (payload[i] != wire::synthetic(cfg.run, h.seq, i)) return false;
  }
  return true;
}

void rxWait() {
  if (needListen) {
    if (!hw::listen()) {
      error("rx_rearm_failed", true, cfg.run);
      finish("rx_rearm_failed");
      return;
    }
    needListen = false;
  }
  int16_t rssi = 0;
  const int n = hw::receive(frame, sizeof(frame), rssi, cfg.light, ct.hw, RX_SLICE_MS);
  const uint64_t at = nowUs();
  if (n <= 0) {
    if (n == -2) { ++ct.rxCrc; post(event(Kind::Crc, at)); }
    else if (n < 0) {
      ++ct.rxErrors;
      error("data_rx_transport_failed", true, cfg.run);
      finish("data_rx_transport_failed");
    }
    return;
  }
  wire::Header h{};
  if (!wire::decode(frame, size_t(n), h) || !dataValid(h, frame + wire::HEADER)) {
    ++ct.rxInvalid;
    return;
  }
  ++ct.rxOk;
  if (!seen[h.seq]) { seen[h.seq] = true; ++ct.rxUnique; }
  packetEvent(Kind::Rx, h.seq, h.attempt, at, frame + wire::HEADER, h.length, rssi);
  if (!cfg.ack) return;
  replyAt = at + ACK_TURN_US;
  replyDeadline = replyAt + ACK_TOLERANCE_US;
  if (txAllowed > replyDeadline) { ++ct.ackDutySkips; return; }
  if (replyAt < txAllowed) replyAt = txAllowed;
  pendingAck = {wire::ACK, h.attempt, h.run, h.seq, 0};
  hw::idle();
  phase = Phase::RxSendAck;
}

void rxSendAck() {
#ifdef FSK_LINK_LBT10
  finish("lbt_cca_error");  // No ACK TX path in this build.
#else
  const uint64_t now = nowUs();
  if (now < replyAt) { waitUntil(replyAt); return; }
  if (now > replyDeadline) {
    ++ct.deadlineMisses;
    const uint64_t late = now - replyDeadline;
    if (late > ct.maxLateUs) ct.maxLateUs = late;
  } else {
    wire::encode(frame, pendingAck);
    uint64_t doneAt;
    if (sendFrame(wire::HEADER, doneAt)) ++ct.ackSent;
#ifdef FSK_LINK_TXDIAG
    else {
      finishTxFailure("ack_tx_failed", pendingAck.seq, pendingAck.attempt, doneAt != 0);
      return;
    }
#else
    else error("ack_tx_failed", false, cfg.run, pendingAck.seq, pendingAck.attempt);
#endif
  }
  needListen = true;
  phase = Phase::RxWait;
#endif
}

void finishOutput() {
  if (!endQueued && uxQueueSpacesAvailable(logs)) {
    auto e = event(Kind::End, finishedAt);
    e.ct = ct;
    e.gate = txAllowed;
    e.state = "stopped";
    e.reason = finishReason;
    endQueued = post(e, true);
  }
  if (endQueued && endWritten.load()) phase = Phase::Stopped;
  else vTaskDelay(1);
}
}  // namespace

void setup() {
  Serial.begin(921600);
  Serial.setTxTimeoutMs(2);
  uint8_t mac[6];
  if (esp_efuse_mac_get_default(mac) != ESP_OK) return;  // no stable node ID, no RF
  snprintf(node, sizeof(node), "fsk-%02x%02x%02x%02x%02x%02x", unsigned(mac[0]), unsigned(mac[1]),
           unsigned(mac[2]), unsigned(mac[3]), unsigned(mac[4]), unsigned(mac[5]));
  wakeCause = esp_sleep_get_wakeup_cause();
  if (wakeCause != ESP_SLEEP_WAKEUP_UNDEFINED && rtcMagic == RTC_MAGIC) wokeRun = rtcRun;
  rtcMagic = rtcRun = 0;

  // No NVS writes. After any reset/wake, account for a full packet possibly
  // still on air followed by the longest allowed quiet interval at any profile.
  uint32_t maxAir = 0;
  for (const auto rate : RATES) {
    const uint32_t air = hw::airtime(rate, wire::MAX_FRAME);
    if (air > maxAir) maxAir = air;
  }
  bootHold = uint64_t(maxAir) * (MAX_FACTOR + 1ULL);
  txAllowed = nowUs() + bootHold;
  commands = xQueueCreate(CMD_SIZE, sizeof(Command));
  logs = xQueueCreate(LOG_SIZE, sizeof(Event));
  if (commands && logs && xTaskCreate(usbTask, "fsk-usb", 6144, nullptr, 1, nullptr) == pdPASS) {
    vTaskPrioritySet(nullptr, 2);
  } else {
    // Fail closed on allocation failure; never arm RF.
    commands = nullptr;
  }
}

void loop() {
  if (!commands) { vTaskDelay(1); return; }
  // Once end has been written, allow an immediately following command to see
  // stopped even if it arrived before this iteration of the RF task.
  if (phase == Phase::Finishing && endQueued && endWritten.load()) phase = Phase::Stopped;
  serviceControls();
  switch (phase) {
    case Phase::TxGate: txGate(); break;
    case Phase::TxSend: txSend(); break;
    case Phase::TxWaitAck: txWaitAck(); break;
    case Phase::RxWait: rxWait(); break;
    case Phase::RxSendAck: rxSendAck(); break;
    case Phase::Finishing: finishOutput(); break;
    case Phase::Deep:
      if (deepWritten.load()) {
        vTaskDelay(pdMS_TO_TICKS(40));
        if (esp_sleep_enable_timer_wakeup(uint64_t(deepSeconds) * 1000000ULL) == ESP_OK) {
          rtcRun = cfg.run;
          rtcMagic = RTC_MAGIC;
          esp_deep_sleep_start();
        }
        phase = Phase::Stopped;
        error("deep_timer_failed", false, cfg.run);
      } else vTaskDelay(1);
      break;
    case Phase::Stopped: {
      Command next{};
      if (xQueueReceive(commands, &next, portMAX_DELAY) == pdTRUE) control(next);
      break;
    }
  }
}
