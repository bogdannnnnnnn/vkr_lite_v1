#include "lora_probe.h"
#include "node.h"
#include <Arduino.h>
#include <ArduinoJson.h>
#include <SPI.h>
#include <esp_system.h>
#include <mbedtls/md.h>
#include <math.h>

// Command framing: https://github.com/Lora-net/sx126x_driver
// NiceRF's reference selects 1.8 V; module variants also exist at 2.8 V.
// https://www.nicerf.com/news/sx1262-wireless-module.html
// Try only 1.8 V. Never raise TCXO voltage automatically after a failed test.
namespace {
constexpr int BUSY_PIN = 8, MISO_PIN = 9, MOSI_PIN = 10, SCK_PIN = 11;
constexpr int NSS_PIN = 12, RESET_PIN = 13, DIO1_PIN = 14;
constexpr uint32_t RF_HZ = 868900000;
constexpr uint16_t IRQ_TX_DONE = 0x0001, IRQ_RX_DONE = 0x0002;
constexpr uint16_t IRQ_HEADER_ERROR = 0x0020, IRQ_CRC_ERROR = 0x0040;
constexpr uint16_t IRQ_TIMEOUT = 0x0200;
SPIClass radio(HSPI); // ADXL345 uses separate global SPI (FSPI).
bool initialized = false;
SemaphoreHandle_t radioMutex = nullptr, stateMutex = nullptr;
struct LinkConfig {
  bool enable = false;
  uint32_t frequency = RF_HZ, interval = 60;
  uint32_t bandwidth = 125000;
  uint8_t sf = 7, maxAttempts = 3;
  int8_t power = 0;
  bool rawSamples = false;
};
LinkConfig linkConfig;
constexpr uint8_t RAW_SAMPLE_COUNT = 33;
constexpr uint8_t RAW_FRAME_BYTES = 22 + 16 + RAW_SAMPLE_COUNT * 6 + 16;
struct PendingFrame {
  bool active = false;
  uint8_t bytes[RAW_FRAME_BYTES] = {}, length = 0, attempts = 0;
  uint32_t sequence = 0;
  uint64_t due = 0;
  LinkConfig config;
};
PendingFrame pending;
uint32_t nextSequence = 1, lastSequence = 0, lastAckedSequence = 0;
uint32_t queuedCount = 0, txAttempts = 0, txDoneCount = 0, ackedCount = 0;
uint32_t exhaustedCount = 0, rejectedAckCount = 0, cancelledCount = 0;
bool sequenceExhausted = false, workerStarted = false;
uint64_t nextAllowedTx = 0, nextSnapshot = 0, lastAckAt = 0;
float lastAckRssi = 0, lastAckSnr = 0;
const char *lastError = "disabled";

uint32_t airtimeMs(uint8_t sf, uint8_t length, uint32_t bandwidth = 125000) {
  // Explicit header, CRC, CR4/5, LDRO off; SF5/6 require preamble12.
  const uint8_t preamble = sf <= 6 ? 12 : 8;
  double symbols = 8 + fmax(0., ceil((8. * length - 4. * sf + 44.) /
                                      (4. * sf))) * 5.;
  return uint32_t(ceil((preamble + 4.25 + symbols) * (1UL << sf) * 1000. / bandwidth));
}
void reserveDuty(uint8_t sf, uint8_t length, uint32_t bandwidth, uint64_t started) {
  xSemaphoreTake(stateMutex, portMAX_DELAY);
  nextAllowedTx = started + uint64_t(airtimeMs(sf, length, bandwidth)) * 110;
  xSemaphoreGive(stateMutex);
}
uint64_t dutyWait() {
  xSemaphoreTake(stateMutex, portMAX_DELAY);
  uint64_t now = uptimeMs(), wait = nextAllowedTx > now ? nextAllowedTx - now : 0;
  xSemaphoreGive(stateMutex);
  return wait;
}


bool ready() {
  uint32_t start = millis();
  while (digitalRead(BUSY_PIN)) {
    if (millis() - start > 1000) return false;
    delay(1);
  }
  return true;
}
bool exchange(const uint8_t *cmd, size_t n, uint8_t *reply = nullptr,
              size_t count = 0) {
  if (!ready()) return false;
  radio.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  digitalWrite(NSS_PIN, LOW);
  for (size_t i = 0; i < n; ++i) radio.transfer(cmd[i]);
  for (size_t i = 0; i < count; ++i) reply[i] = radio.transfer(0);
  digitalWrite(NSS_PIN, HIGH);
  radio.endTransaction();
  delayMicroseconds(5);
  return ready();
}
template <size_t N> bool write(const uint8_t (&cmd)[N]) {
  return exchange(cmd, N);
}
void resetRadio() {
  digitalWrite(RESET_PIN, LOW); delay(2);
  digitalWrite(RESET_PIN, HIGH); delay(10);
}
void initialize() {
  if (!initialized) {
    digitalWrite(NSS_PIN, HIGH); pinMode(NSS_PIN, OUTPUT);
    digitalWrite(RESET_PIN, HIGH); pinMode(RESET_PIN, OUTPUT);
    pinMode(BUSY_PIN, INPUT); pinMode(DIO1_PIN, INPUT);
    radio.begin(SCK_PIN, MISO_PIN, MOSI_PIN, NSS_PIN);
    initialized = true;
  }
  resetRadio();
}
uint8_t status() {
  uint8_t v = 0xff, cmd[] = {0xc0};
  if (!exchange(cmd, sizeof(cmd), &v, 1)) return 0xff;
  return v;
}
bool fail(JsonObject d, const char *error) {
  d["error"] = error;
  return false;
}
bool packetType(uint8_t expected) {
  uint8_t set[] = {0x8a, expected}, get[] = {0x11, 0};
  uint8_t got = 0xff;
  return write(set) && exchange(get, sizeof(get), &got, 1) && got == expected;
}
bool spiProbe(JsonObject d) {
  if (!ready()) return fail(d, "busy_stuck_high_after_reset");
  uint8_t standby[] = {0x80, 0};
  if (!write(standby)) return fail(d, "standby_timeout");
  uint8_t s = status(); d["status_rc"] = s;
  if (((s >> 4) & 7) != 2) return fail(d, "invalid_spi_status");
  bool types = packetType(1) && packetType(0) && packetType(1);
  d["packet_type_roundtrip"] = types;
  if (!types) return fail(d, "packet_type_readback_failed");
  uint8_t put[] = {0x0e, 0, 0x5a, 0xa5, 0, 0xff, 0x12, 0x34};
  uint8_t get[] = {0x1e, 0, 0}, got[6] = {};
  bool buffer = write(put) && exchange(get, sizeof(get), got, sizeof(got));
  for (unsigned i = 0; i < sizeof(got); ++i) buffer &= got[i] == put[i + 2];
  d["buffer_roundtrip"] = buffer;
  if (!buffer) return fail(d, "buffer_readback_failed");
  d["spi_ok"] = true;
  return true;
}
bool readWord(uint8_t opcode, uint16_t &value) {
  uint8_t cmd[] = {opcode, 0}, bytes[2] = {};
  if (!exchange(cmd, sizeof(cmd), bytes, 2)) return false;
  value = (uint16_t(bytes[0]) << 8) | bytes[1];
  return true;
}
bool readRegister(uint16_t address, uint8_t &value) {
  uint8_t cmd[] = {0x1d, uint8_t(address >> 8), uint8_t(address), 0};
  return exchange(cmd, sizeof(cmd), &value, 1);
}
bool writeRegister(uint16_t address, uint8_t value) {
  uint8_t cmd[] = {0x0d, uint8_t(address >> 8), uint8_t(address), value};
  uint8_t got = 0;
  return write(cmd) && readRegister(address, got) && got == value;
}
bool stopRtc() {
  // Semtech sx126x_stop_rtc: stop RTC, then clear its timeout event.
  // Event-clear registers must not use the persistent-value readback helper.
  uint8_t stop[] = {0x0d, 0x09, 0x02, 0};
  uint8_t event = 0;
  if (!(write(stop) && readRegister(0x0944, event))) return false;
  uint8_t clear[] = {0x0d, 0x09, 0x44, uint8_t(event | 0x02)};
  return write(clear);
}
bool txStandbyCheck(JsonObject d) {
  uint8_t s = status();
  uint16_t errors = 0xffff;
  d["status_tx_standby"] = s;
  if (!readWord(0x17, errors)) return fail(d, "tx_preflight_errors_read_failed");
  d["device_errors_tx_standby"] = errors;
  unsigned commandStatus = (s >> 1) & 7;
  if (((s >> 4) & 7) != 3 ||
      (commandStatus >= 3 && commandStatus <= 5) || errors)
    return fail(d, "tx_preflight_xosc_or_device_error");
  return true;
}
bool clearIrq() {
  uint8_t cmd[] = {0x02, 0xff, 0xff};
  return write(cmd);
}
bool mapIrq(uint16_t mask) {
  uint8_t cmd[] = {0x08, uint8_t(mask >> 8), uint8_t(mask),
                 uint8_t(mask >> 8), uint8_t(mask), 0, 0, 0, 0};
  return write(cmd);
}
bool packetParams(uint8_t payloadLength, uint8_t sf = 7) {
  uint8_t cmd[] = {0x8c, 0, uint8_t(sf <= 6 ? 12 : 8), 0, payloadLength, 1, 0};
  return write(cmd); // explicit, CRC enabled, normal IQ
}
bool configureRf(JsonObject d, uint32_t rfHz = RF_HZ, uint8_t sf = 7,
                  uint32_t bandwidth = 125000) {
  d["frequency_hz"] = rfHz; d["sf"] = sf; d["bandwidth_hz"] = bandwidth;
  // The SX1302 HAL uses the private sync word for SF5/6 even when
  // lorawan_public is enabled; SF7..12 use the configured public word.
  const bool privateSync = sf <= 6;
  d["coding_rate"] = "4/5"; d["sync_word"] = privateSync ? "0x1424" : "0x3444";
  d["tcxo_mv"] = 1800; d["tcxo_variant_confirmed"] = false;
  d["tcxo_startup_ms"] = 20;
  uint8_t tcxo[] = {0x97, 2, 0, 5, 0}; // 1.8 V, 1280 ticks = 20 ms
  uint8_t clearErrors[] = {0x07, 0, 0}, calibrate[] = {0x89, 0x7f};
  uint8_t image[] = {0x98, 0xd7, 0xdb}, rfSwitch[] = {0x9d, 1};
  uint8_t xosc[] = {0x80, 1};
  if (!(write(tcxo) && write(clearErrors) && write(calibrate) &&
        write(image) && write(rfSwitch) && write(xosc)))
    return fail(d, "tcxo_1v8_or_calibration_timeout");
  uint8_t s = status(); d["status_xosc"] = s;
  if (((s >> 4) & 7) != 3) return fail(d, "xosc_not_ready_at_1v8");
  uint32_t freq = (uint64_t(rfHz) << 25) / 32000000;
  uint8_t frequency[] = {0x86, uint8_t(freq >> 24), uint8_t(freq >> 16),
                        uint8_t(freq >> 8), uint8_t(freq)};
  uint8_t modulation[] = {0x8b, sf, uint8_t(bandwidth == 250000 ? 5 : 4), 1, 0};
  uint8_t bases[] = {0x8f, 0, 0};
  uint8_t iq = 0, txMod = 0;
  if (!(write(frequency) && write(modulation) && packetParams(255, sf) &&
        write(bases) && writeRegister(0x0740, privateSync ? 0x14 : 0x34) &&
        writeRegister(0x0741, privateSync ? 0x24 : 0x44) &&
        readRegister(0x0736, iq) && writeRegister(0x0736, iq | 0x04) &&
        readRegister(0x0889, txMod) && writeRegister(0x0889, txMod | 0x04)))
    return fail(d, "rf_configuration_failed");
  uint8_t fs[] = {0xc1};
  if (!write(fs)) return fail(d, "pll_start_timeout");
  s = status(); d["status_fs"] = s;
  if (((s >> 4) & 7) != 4) return fail(d, "pll_fs_mode_failed");
  uint16_t errors = 0xffff;
  if (!readWord(0x17, errors)) return fail(d, "device_errors_read_failed");
  d["device_errors"] = errors;
  return errors == 0 || fail(d, "device_errors_after_rf_init");
}
bool rxProbe(JsonObject d) {
  const uint16_t mask = IRQ_TIMEOUT | IRQ_RX_DONE | IRQ_HEADER_ERROR | IRQ_CRC_ERROR;
  JsonArray events = d.createNestedArray("rx_events");
  for (unsigned attempt = 0; attempt < 3; ++attempt) {
    uint8_t standby[] = {0x80, 1}, rx[] = {0x82, 0, 0x7d, 0}; // 500 ms
    if (!(write(standby) && mapIrq(mask) && clearIrq()))
      return fail(d, "rx_configuration_timeout");
    JsonObject event = events.createNestedObject();
    event["dio1_before"] = digitalRead(DIO1_PIN);
    if (event["dio1_before"].as<int>() != 0) return fail(d, "dio1_not_low_before_rx");
    if (!write(rx)) return fail(d, "rx_start_timeout");
    uint8_t s = status(); event["status_rx"] = s;
    if (((s >> 4) & 7) != 5) return fail(d, "rx_mode_failed");
    d["rx_mode_ok"] = true;
    uint32_t started = millis();
    while (!digitalRead(DIO1_PIN) && millis() - started < 1100) delay(1);
    event["elapsed_ms"] = millis() - started;
    event["dio1_after"] = digitalRead(DIO1_PIN);
    uint16_t flags = 0, errors = 0xffff;
    if (!(readWord(0x12, flags) && readWord(0x17, errors)))
      return fail(d, "rx_irq_read_failed");
    event["irq_flags"] = flags; event["device_errors"] = errors;
    // Observe the RX result before applying the required finite-RX cleanup.
    bool rtcStopped = stopRtc();
    event["rtc_cleanup_ok"] = rtcStopped;
    if (!rtcStopped) return fail(d, "rx_rtc_cleanup_failed");
    if (!clearIrq()) return fail(d, "rx_irq_clear_failed");
    event["dio1_cleared"] = digitalRead(DIO1_PIN);
    if (errors || event["dio1_after"].as<int>() != 1 || event["dio1_cleared"].as<int>() != 0)
      return fail(d, "rx_device_error_or_dio1_failed");
    if (flags & (IRQ_TIMEOUT | IRQ_RX_DONE)) {
      event["result"] = (flags & IRQ_RX_DONE) ? "rx_done" : "rx_timeout";
      d["dio1_irq_ok"] = true;
      return true;
    }
    // A foreign malformed frame is not a wiring failure; retry boundedly.
    if (!(flags & (IRQ_HEADER_ERROR | IRQ_CRC_ERROR))) return fail(d, "unexpected_rx_irq");
    event["result"] = "foreign_frame_error_retry";
  }
  return fail(d, "rx_inconclusive_repeated_foreign_frame_errors");
}
bool transmitThree(JsonObject d) {
  d["tx_power_dbm"] = 0; d["tx_timeout_ms"] = 1000;
  d["tx_done_count"] = 0;
  uint8_t standby[] = {0x80, 1};
  uint8_t pa[] = {0x95, 4, 7, 0, 1}; // SX1262 high-power PA, chip setting only
  uint8_t power[] = {0x8e, 0, 4}; // 0 dBm, 200 us ramp
  uint8_t clamp = 0;
  if (!write(standby)) return fail(d, "tx_standby_timeout");
  if (!txStandbyCheck(d)) return false;
  if (!(write(pa) && write(power) &&
        readRegister(0x08d8, clamp) && writeRegister(0x08d8, clamp | 0x1e)))
    return fail(d, "tx_configuration_failed");
  uint32_t nonce = esp_random();
  char nonceText[9]; snprintf(nonceText, sizeof(nonceText), "%08lx", (unsigned long)nonce);
  d["nonce"] = nonceText;
  JsonArray packets = d.createNestedArray("packets");
  for (unsigned seq = 0; seq < 3; ++seq) {
    if (seq) while (dutyWait()) delay(10);
    JsonObject row = packets.createNestedObject();
    char payload[40];
    size_t len = snprintf(payload, sizeof(payload), "VKR-LORA-%08lx-%u", (unsigned long)nonce, seq);
    row["seq"] = seq; row["payload"] = payload; row["length"] = len;
    uint8_t buffer[42] = {0x0e, 0};
    memcpy(buffer + 2, payload, len);
    if (!(write(standby) && packetParams(uint8_t(len)) &&
          exchange(buffer, len + 2) && mapIrq(IRQ_TX_DONE | IRQ_TIMEOUT) && clearIrq()))
      return fail(d, "tx_packet_setup_failed");
    if (!txStandbyCheck(row)) return fail(d, "tx_packet_preflight_failed");
    row["dio1_before"] = digitalRead(DIO1_PIN);
    if (row["dio1_before"].as<int>() != 0) return fail(d, "dio1_not_low_before_tx");
    uint8_t tx[] = {0x83, 0, 0xfa, 0}; // 64000 ticks = 1 s, never continuous TX
    uint32_t previousStart = millis(); row["started_ms"] = previousStart;
    reserveDuty(7, uint8_t(len), 125000, uptimeMs());
    d["rf_transmitted"] = true; // TX attempted; only tx_done_count proves completion
    row["tx_attempted"] = true;
    if (!write(tx)) return fail(d, "tx_start_timeout");
    row["status_after_set_tx"] = status();
    while (!digitalRead(DIO1_PIN) && millis() - previousStart < 1100) delay(1);
    row["elapsed_ms"] = millis() - previousStart;
    row["dio1_after"] = digitalRead(DIO1_PIN);
    uint16_t flags = 0, errors = 0xffff;
    if (!(readWord(0x12, flags) && readWord(0x17, errors)))
      return fail(d, "tx_irq_read_failed");
    row["irq_flags"] = flags; row["device_errors"] = errors;
    if (!clearIrq()) return fail(d, "tx_irq_clear_failed");
    row["dio1_cleared"] = digitalRead(DIO1_PIN);
    bool done = (flags & IRQ_TX_DONE) && !(flags & IRQ_TIMEOUT) && !errors &&
                row["dio1_after"].as<int>() == 1 && row["dio1_cleared"].as<int>() == 0;
    row["tx_done"] = done;
    if (!done) {
      xSemaphoreTake(stateMutex, portMAX_DELAY);
      nextAllowedTx = std::max(nextAllowedTx, uptimeMs() + uint64_t(110000));
      xSemaphoreGive(stateMutex);
      return fail(d, "tx_not_completed_or_dio1_failed");
    }
    d["tx_done_count"] = seq + 1;
  }
  return true;
}
bool validConfig(const LinkConfig &c) {
  return (c.frequency == 868900000 || c.frequency == 869100000) &&
          (c.bandwidth == 125000 ||
           (c.bandwidth == 250000 && c.frequency == 868900000)) &&
          c.sf >= 5 && c.sf <= (c.rawSamples ? 7 : 9) &&
          c.power >= -9 && c.power <= 10 &&
          c.interval >= (c.rawSamples ? 8U : 60U) &&
          c.maxAttempts >= 1 && c.maxAttempts <= 3;
}
void configJson(JsonObject d, const LinkConfig &c) {
  d["enable"] = c.enable; d["frequency_hz"] = c.frequency;
  d["sf"] = c.sf; d["bandwidth_hz"] = c.bandwidth; d["coding_rate"] = "4/5";
  d["sync_word"] = c.sf <= 6 ? "0x1424" : "0x3444";
  d["power_dbm"] = c.power; d["interval_s"] = c.interval;
  d["max_attempts"] = c.maxAttempts; d["mode"] = c.rawSamples ? "samples" : "summary";
}
bool parseConfig(JsonObjectConst d, LinkConfig &c) {
  if (d.containsKey("enable")) {
    if (!d["enable"].is<bool>()) return false;
    c.enable = d["enable"].as<bool>();
  }
  if (d.containsKey("frequency_hz")) {
    if (!d["frequency_hz"].is<uint32_t>()) return false;
    c.frequency = d["frequency_hz"].as<uint32_t>();
  }
  if (d.containsKey("sf")) {
    if (!d["sf"].is<int>() || d["sf"].as<int>() < 5 || d["sf"].as<int>() > 9)
      return false;
    c.sf = d["sf"].as<uint8_t>();
  }
  if (d.containsKey("bandwidth_hz")) {
    if (!d["bandwidth_hz"].is<uint32_t>()) return false;
    c.bandwidth = d["bandwidth_hz"].as<uint32_t>();
  }
  if (d.containsKey("mode")) {
    if (!d["mode"].is<const char *>()) return false;
    const char *mode = d["mode"].as<const char *>();
    if (strcmp(mode, "samples") && strcmp(mode, "summary")) return false;
    c.rawSamples = !strcmp(mode, "samples");
  }
  if (d.containsKey("power_dbm")) {
    if (!d["power_dbm"].is<int>() || d["power_dbm"].as<int>() < -9 ||
        d["power_dbm"].as<int>() > 10) return false;
    c.power = d["power_dbm"].as<int8_t>();
  }
  if (d.containsKey("interval_s")) {
    if (!d["interval_s"].is<uint32_t>()) return false;
    c.interval = d["interval_s"].as<uint32_t>();
  }
  if (d.containsKey("max_attempts")) {
    if (!d["max_attempts"].is<int>() || d["max_attempts"].as<int>() < 1 ||
        d["max_attempts"].as<int>() > 3) return false;
    c.maxAttempts = d["max_attempts"].as<uint8_t>();
  }
  return validConfig(c);
}
bool decodeHex(const String &s, uint8_t *out, size_t n) {
  if (s.length() != n * 2) return false;
  for (size_t i = 0; i < n; ++i) {
    unsigned value = 0;
    for (unsigned j = 0; j < 2; ++j) {
      char ch = s[i * 2 + j];
      unsigned digit = ch >= '0' && ch <= '9' ? ch - '0' :
                       ch >= 'a' && ch <= 'f' ? ch - 'a' + 10 :
                       ch >= 'A' && ch <= 'F' ? ch - 'A' + 10 : 16;
      if (digit > 15) return false;
      value = value * 16 + digit;
    }
    out[i] = value;
  }
  return true;
}
void put32(uint8_t *p, uint32_t v) {
  for (unsigned i = 0; i < 4; ++i) p[i] = uint8_t(v >> (24 - i * 8));
}
void put16(uint8_t *p, uint16_t v) { p[0] = v >> 8; p[1] = v; }
bool authenticate(const uint8_t *data, size_t n, uint8_t *out) {
  if (token.length() < 32) return false;
  uint8_t digest[32];
  if (mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
                     reinterpret_cast<const uint8_t *>(token.c_str()), token.length(),
                     data, n, digest) != 0) return false;
  memcpy(out, digest, 16);
  memset(digest, 0, sizeof(digest));
  return true;
}
// stateMutex must be held. The frame is made once; retries reuse these bytes.
bool queueSnapshot() {
  if (!workerStarted) { lastError = "worker_unavailable"; return false; }
  if (!linkConfig.enable) { lastError = "disabled"; return false; }
  if (pending.active) { lastError = "frame_already_pending"; return false; }
  if (token.length() < 32) { lastError = "missing_auth_key"; return false; }
  if (sequenceExhausted) { lastError = "sequence_exhausted_reboot_required"; return false; }
  if (!sensorOk || (!linkConfig.rawSamples && !featureMutex)) {
    lastError = "sensor_not_ready"; return false;
  }
  uint8_t frame[RAW_FRAME_BYTES] = {'V', 'L', 1, uint8_t(linkConfig.rawSamples ? 3 : 1)};
  if (nodeId.length() < 12 ||
      !decodeHex(nodeId.substring(nodeId.length() - 12), frame + 4, 6) ||
      !decodeHex(bootId, frame + 10, 8)) {
    lastError = "invalid_device_or_session_id"; return false;
  }
  put32(frame + 18, nextSequence);
  uint8_t length = 60;
  if (linkConfig.rawSamples) {
    uint32_t head = latestSeq();
    if (head < RAW_SAMPLE_COUNT) { lastError = "samples_not_ready"; return false; }
    Sample samples[RAW_SAMPLE_COUNT];
    if (!ringRead(head - RAW_SAMPLE_COUNT, samples, RAW_SAMPLE_COUNT)) {
      lastError = "sample_snapshot_busy"; return false;
    }
    put32(frame + 22, samples[0].seq);
    put32(frame + 26, samples[0].ms);
    put16(frame + 30, odr);
    frame[32] = RAW_SAMPLE_COUNT;
    frame[33] = sensorOk ? 1 : 0;
    put32(frame + 34, samples[RAW_SAMPLE_COUNT - 1].overrun);
    for (unsigned i = 0; i < RAW_SAMPLE_COUNT; ++i) {
      put16(frame + 38 + i * 6, uint16_t(samples[i].x));
      put16(frame + 40 + i * 6, uint16_t(samples[i].y));
      put16(frame + 42 + i * 6, uint16_t(samples[i].z));
    }
    length = RAW_FRAME_BYTES;
    if (!authenticate(frame, length - 16, frame + length - 16)) {
      lastError = "auth_failed"; return false;
    }
  } else {
  Features f{};
  if (xSemaphoreTake(featureMutex, pdMS_TO_TICKS(100)) != pdTRUE) {
    lastError = "feature_snapshot_busy"; return false;
  }
  f = latestFeatures;
  xSemaphoreGive(featureMutex);
  if (!f.count) { lastError = "features_not_ready"; return false; }
  bool valid = f.valid && uint32_t(millis() - f.ms) <= 5000;
  put32(frame + 22, f.ms);
  put32(frame + 26, f.endSeq); put16(frame + 30, odr);
  frame[32] = (sensorOk ? 1 : 0) | (valid ? 2 : 0);
  for (unsigned a = 0; a < 3; ++a) {
    float value = f.rms[a];
    if (!isfinite(value) || value < 0 || value > 65.535f) {
      frame[32] &= ~uint8_t(2); value = 0;
    }
    put16(frame + 34 + a * 2, uint16_t(lroundf(value * 1000.f)));
  }
  put32(frame + 40, overruns);
  if (!authenticate(frame, 44, frame + 44)) { lastError = "auth_failed"; return false; }
  }
  memcpy(pending.bytes, frame, length); pending.length = length;
  pending.sequence = nextSequence; lastSequence = nextSequence;
  if (nextSequence == UINT32_MAX) sequenceExhausted = true;
  else ++nextSequence;
  pending.config = linkConfig; pending.attempts = 0;
  pending.due = uptimeMs(); pending.active = true;
  ++queuedCount; lastError = "awaiting_transmission";
  return true;
}
bool transmitFrame(const PendingFrame &frame, JsonObject d) {
  uint8_t standby[] = {0x80, 1}, pa[] = {0x95, 4, 7, 0, 1};
  uint8_t power[] = {0x8e, uint8_t(frame.config.power), 4};
  uint8_t clamp = 0;
  if (!write(standby) || !txStandbyCheck(d)) return fail(d, "tx_preflight_failed");
  if (!(write(pa) && write(power) && readRegister(0x08d8, clamp) &&
        writeRegister(0x08d8, clamp | 0x1e))) return fail(d, "tx_configuration_failed");
  uint8_t buffer[RAW_FRAME_BYTES + 2] = {0x0e, 0};
  memcpy(buffer + 2, frame.bytes, frame.length);
  if (!(packetParams(frame.length, frame.config.sf) &&
        exchange(buffer, frame.length + 2) &&
        mapIrq(IRQ_TX_DONE | IRQ_TIMEOUT) && clearIrq() && txStandbyCheck(d)))
    return fail(d, "tx_packet_setup_failed");
  if (digitalRead(DIO1_PIN)) return fail(d, "dio1_not_low_before_tx");
  uint64_t started = uptimeMs();
  reserveDuty(frame.config.sf, frame.length, frame.config.bandwidth, started);
  xSemaphoreTake(stateMutex, portMAX_DELAY); ++txAttempts; xSemaphoreGive(stateMutex);
  uint8_t tx[] = {0x83, 0, 0xfa, 0}; // finite 1 second TX timeout
  bool sent = write(tx);
  while (sent && !digitalRead(DIO1_PIN) && uptimeMs() - started < 1100) delay(1);
  uint16_t flags = 0, errors = 0xffff;
  bool got = sent && readWord(0x12, flags) && readWord(0x17, errors);
  bool signalled = digitalRead(DIO1_PIN);
  bool cleared = clearIrq() && !digitalRead(DIO1_PIN);
  bool done = got && signalled && cleared && !errors &&
              (flags & IRQ_TX_DONE) && !(flags & IRQ_TIMEOUT);
  if (!done) {
    // A command failure leaves the actual airtime uncertain; reserve the full
    // configured TX timeout conservatively, including on the next frequency.
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    nextAllowedTx = std::max(nextAllowedTx, started + uint64_t(110000));
    xSemaphoreGive(stateMutex);
    d["device_errors"] = errors; d["irq_flags"] = flags;
    return fail(d, "tx_not_completed");
  }
  xSemaphoreTake(stateMutex, portMAX_DELAY); ++txDoneCount; xSemaphoreGive(stateMutex);
  return true;
}
bool receiveAck(const PendingFrame &frame, JsonObject d, float &rssi, float &snr) {
  uint64_t deadline = uptimeMs() + 1500;
  const uint16_t mask = IRQ_RX_DONE | IRQ_TIMEOUT | IRQ_HEADER_ERROR | IRQ_CRC_ERROR;
  while (uptimeMs() < deadline) {
    uint64_t now = uptimeMs();
    if (now >= deadline) break;
    uint32_t remaining = uint32_t(deadline - now);
    uint32_t ticks = remaining * 64;
    uint8_t standby[] = {0x80, 1};
    uint8_t rx[] = {0x82, uint8_t(ticks >> 16), uint8_t(ticks >> 8), uint8_t(ticks)};
    if (!(write(standby) && packetParams(255, frame.config.sf) &&
          mapIrq(mask) && clearIrq() && write(rx)))
      return fail(d, "ack_rx_start_failed");
    while (!digitalRead(DIO1_PIN) && uptimeMs() < deadline) delay(1);
    uint16_t flags = 0, errors = 0xffff;
    if (!(readWord(0x12, flags) && readWord(0x17, errors)))
      return fail(d, "ack_irq_read_failed");
    bool accepted = false;
    if (!errors && (flags & IRQ_RX_DONE) && !(flags & (IRQ_CRC_ERROR | IRQ_HEADER_ERROR))) {
      uint8_t get[] = {0x13, 0}, info[2] = {};
      if (!exchange(get, sizeof(get), info, sizeof(info))) return fail(d, "ack_buffer_status_failed");
      if (info[0] == 38) {
        uint8_t ack[38], read[] = {0x1e, info[1], 0}, digest[16];
        if (!exchange(read, sizeof(read), ack, sizeof(ack))) return fail(d, "ack_buffer_read_failed");
        bool matching = ack[0] == 'V' && ack[1] == 'L' && ack[2] == 1 && ack[3] == 2 &&
                        memcmp(ack + 4, frame.bytes + 4, 18) == 0;
        bool macOk = matching && authenticate(ack, 22, digest);
        uint8_t diff = 0;
        if (macOk) for (unsigned i = 0; i < 16; ++i) diff |= digest[i] ^ ack[22 + i];
        accepted = macOk && diff == 0;
        if (matching && !accepted) {
          xSemaphoreTake(stateMutex, portMAX_DELAY); ++rejectedAckCount; xSemaphoreGive(stateMutex);
        }
        if (accepted) {
          uint8_t packetStatus[] = {0x14, 0}, metrics[3] = {};
          if (!exchange(packetStatus, sizeof(packetStatus), metrics, 3))
            return fail(d, "ack_packet_status_failed");
          rssi = -float(metrics[0]) / 2.f; snr = float(int8_t(metrics[1])) / 4.f;
        }
      }
    }
    // Every finite receive needs RTC/event cleanup, also after foreign frames.
    bool cleaned = stopRtc() && write(standby) && clearIrq() && !digitalRead(DIO1_PIN);
    if (!cleaned) return fail(d, "ack_rx_cleanup_failed");
    if (errors) return fail(d, "ack_rx_device_error");
    if (accepted) return true;
    if (flags & IRQ_TIMEOUT) break;
  }
  return fail(d, "ack_timeout");
}
void linkWorker(void *) {
  for (;;) {
    delay(50);
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    uint64_t now = uptimeMs();
    if (linkConfig.enable && !pending.active && now >= nextSnapshot) {
      queueSnapshot(); nextSnapshot = now + uint64_t(linkConfig.interval) * 1000;
    }
    bool due = linkConfig.enable && pending.active && now >= pending.due && now >= nextAllowedTx;
    xSemaphoreGive(stateMutex);
    if (!due || xSemaphoreTake(radioMutex, pdMS_TO_TICKS(20)) != pdTRUE) continue;
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    now = uptimeMs();
    due = linkConfig.enable && pending.active && now >= pending.due && now >= nextAllowedTx;
    PendingFrame frame = pending;
    if (due) ++pending.attempts;
    xSemaphoreGive(stateMutex);
    if (!due) { xSemaphoreGive(radioMutex); continue; }
    StaticJsonDocument<1536> doc;
    JsonObject d = doc.to<JsonObject>();
    initialize();
    bool ok = spiProbe(d) && configureRf(d, frame.config.frequency, frame.config.sf,
                                        frame.config.bandwidth) && transmitFrame(frame, d);
    float rssi = 0, snr = 0;
    bool ack = ok && receiveAck(frame, d, rssi, snr);
    resetRadio();
    bool cleaned = ((status() >> 4) & 7) == 2;
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    if (ack) {
      ++ackedCount; lastAckedSequence = frame.sequence; lastAckAt = uptimeMs();
      lastAckRssi = rssi; lastAckSnr = snr;
      pending.active = false; lastError = cleaned ? "none" : "reset_standby_not_confirmed";
    } else {
      lastError = d["error"].as<const char *>() ? d["error"].as<const char *>() : "radio_error";
      // All errors stored in d are static string literals; no document-owned
      // string or temporary buffer escapes this iteration.
      if (!cleaned) lastError = "reset_standby_not_confirmed";
      if (pending.attempts >= frame.config.maxAttempts) {
        pending.active = false; ++exhaustedCount;
      } else {
        uint64_t retry = uptimeMs() + 500 + esp_random() % 1001;
        pending.due = std::max(retry, nextAllowedTx + (esp_random() % 1001));
      }
    }
    xSemaphoreGive(stateMutex);
    xSemaphoreGive(radioMutex);
  }
}
void runProbe(bool rf, bool transmit) {
  DynamicJsonDocument doc(6144);
  JsonObject d = doc.to<JsonObject>();
  d["type"] = transmit ? "lora_test_tx" : (rf ? "lora_rx_probe" : "lora_probe");
  d["diagnostic_revision"] = "rtc-cleanup-tcxo20-2";
  d["rf_transmitted"] = false; d["ok"] = false; d["spi_hz"] = 1000000;
  d["rx_requested"] = rf; d["tx_requested"] = transmit;
  if (!radioMutex || !stateMutex || xSemaphoreTake(radioMutex, pdMS_TO_TICKS(2500)) != pdTRUE) {
    fail(d, "radio_busy"); serializeJson(doc, Serial); Serial.println(); return;
  }
  if (transmit && dutyWait()) {
    d["duty_wait_ms"] = dutyWait(); fail(d, "duty_cooldown");
    xSemaphoreGive(radioMutex);
    serializeJson(doc, Serial); Serial.println(); return;
  }
  initialize();
  bool ok = spiProbe(d);
  if (ok && rf) ok = configureRf(d) && rxProbe(d);
  if (ok && transmit) ok = transmitThree(d);
  d["ok"] = ok;
  // No change to ADXL ODR or NVS. Always leave reset-default radio standby.
  resetRadio();
  d["status_after_reset"] = status();
  if (((d["status_after_reset"].as<unsigned>() >> 4) & 7) != 2) {
    d["ok"] = false; d["cleanup_error"] = "reset_standby_not_confirmed";
  }
  xSemaphoreGive(radioMutex);
  serializeJson(doc, Serial); Serial.println();
}
}
void loraProbe() { runProbe(false, false); }
void loraRxProbe() { runProbe(true, false); }
void loraTestTx() { runProbe(true, true); }

void loraBegin() {
  radioMutex = xSemaphoreCreateMutex(); stateMutex = xSemaphoreCreateMutex();
  if (!radioMutex || !stateMutex) { lastError = "mutex_allocation_failed"; return; }
  Preferences prefs;
  if (prefs.begin("vkr_lora", true)) {
    String saved = prefs.getString("config", ""); prefs.end();
    if (saved.length()) {
      StaticJsonDocument<512> doc;
      LinkConfig candidate;
      if (!deserializeJson(doc, saved) && parseConfig(doc.as<JsonObjectConst>(), candidate))
        linkConfig = candidate;
      else lastError = "stored_config_invalid_disabled";
    }
  }
  uint64_t now = uptimeMs();
  // Quiet after reboot prevents resetting/reconfiguring the chip from bypassing
  // the conservative shared 868.9/869.1 MHz sub-band airtime budget.
  nextAllowedTx = now + 60000;
  nextSnapshot = now + uint64_t(linkConfig.interval) * 1000;
  workerStarted = true;
  if (xTaskCreatePinnedToCore(linkWorker, "lora-link", 10000, nullptr, 1, nullptr, 1) != pdPASS) {
    workerStarted = false; lastError = "worker_allocation_failed";
  } else if (linkConfig.enable) lastError = token.length() < 32 ? "missing_auth_key" : "awaiting_snapshot";
}
void fillLoraStatus(JsonObject out, bool compact) {
  if (!stateMutex) { out["enable"] = false; out["last_error"] = "not_initialized"; return; }
  xSemaphoreTake(stateMutex, portMAX_DELAY);
  out["enable"] = linkConfig.enable;
  out["tx_attempts"] = txAttempts; out["acked"] = ackedCount;
  out["exhausted"] = exhaustedCount; out["pending"] = pending.active;
  out["last_error"] = lastError;
  if (!compact) {
    configJson(out.createNestedObject("config"), linkConfig);
    out["worker_ready"] = workerStarted; out["key_present"] = token.length() >= 32;
    out["device_id"] = nodeId; out["session"] = bootId;
    out["queued"] = queuedCount; out["tx_done"] = txDoneCount;
    out["cancelled"] = cancelledCount; out["rejected_acks"] = rejectedAckCount;
    out["last_sequence"] = lastSequence; out["last_acked_sequence"] = lastAckedSequence;
    out["pending_sequence"] = pending.active ? pending.sequence : 0;
    out["pending_attempts"] = pending.active ? pending.attempts : 0;
    out["pending_retries"] = pending.active && pending.attempts ? pending.attempts - 1 : 0;
    out["pending_attempts_remaining"] = pending.active ? pending.config.maxAttempts - pending.attempts : 0;
    uint64_t now = uptimeMs();
    out["duty_wait_ms"] = nextAllowedTx > now ? nextAllowedTx - now : 0;
    out["retry_wait_ms"] = pending.active && pending.due > now ? pending.due - now : 0;
    out["data_airtime_ms"] = airtimeMs(linkConfig.sf,
                                      linkConfig.rawSamples ? RAW_FRAME_BYTES : 60,
                                      linkConfig.bandwidth);
    out["last_ack_age_ms"] = lastAckAt ? int64_t(now - lastAckAt) : int64_t(-1);
    if (lastAckAt) { out["last_ack_rssi_dbm"] = lastAckRssi; out["last_ack_snr_db"] = lastAckSnr; }
    else { out["last_ack_rssi_dbm"] = nullptr; out["last_ack_snr_db"] = nullptr; }
    out["transport"] = linkConfig.rawSamples ? "raw_lora_xyz_hmac_ack_v1" :
                                             "raw_lora_hmac_ack_v1";
    out["lorawan"] = false;
  }
  xSemaphoreGive(stateMutex);
}
void loraStatusCommand() {
  StaticJsonDocument<2048> doc;
  fillLoraStatus(doc.to<JsonObject>(), false);
  doc["type"] = "lora_status"; doc["ok"] = true;
  serializeJson(doc, Serial); Serial.println();
}
void loraConfigCommand(JsonObjectConst request) {
  StaticJsonDocument<2048> reply;
  reply["type"] = "lora_config"; reply["ok"] = false;
  const char *error = nullptr;
  if (!radioMutex || !stateMutex) error = "not_initialized";
  else if (xSemaphoreTake(radioMutex, pdMS_TO_TICKS(2500)) != pdTRUE) error = "radio_busy";
  else {
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    LinkConfig candidate = linkConfig;
    if (!parseConfig(request, candidate)) error = "invalid_config";
    else {
      StaticJsonDocument<512> saved; configJson(saved.to<JsonObject>(), candidate);
      String encoded; serializeJson(saved, encoded);
      Preferences prefs;
      bool opened = prefs.begin("vkr_lora", false);
      bool stored = opened && prefs.putString("config", encoded) == encoded.length();
      if (opened) prefs.end();
      if (!stored) error = "config_save_failed";
      else {
        if (pending.active) { ++cancelledCount; pending.active = false; }
        linkConfig = candidate;
        nextSnapshot = uptimeMs() + uint64_t(linkConfig.interval) * 1000;
        lastError = candidate.enable ? "awaiting_snapshot" : "disabled";
        reply["ok"] = true; reply["saved"] = true;
      }
    }
    xSemaphoreGive(stateMutex); xSemaphoreGive(radioMutex);
  }
  if (error) reply["error"] = error;
  fillLoraStatus(reply.as<JsonObject>(), false);
  serializeJson(reply, Serial); Serial.println();
}
void loraSendCommand() {
  StaticJsonDocument<2048> reply;
  reply["type"] = "lora_send"; reply["ok"] = false; reply["queued"] = false;
  const char *error = "not_initialized";
  if (stateMutex) {
    xSemaphoreTake(stateMutex, portMAX_DELAY);
    bool queued = queueSnapshot();
    reply["ok"] = queued; reply["queued"] = queued;
    if (queued) {
      reply["sequence"] = pending.sequence;
      nextSnapshot = uptimeMs() + uint64_t(linkConfig.interval) * 1000;
    }
    error = queued ? nullptr : lastError;
    xSemaphoreGive(stateMutex);
  }
  if (error) reply["error"] = error;
  fillLoraStatus(reply.createNestedObject("status"), false);
  serializeJson(reply, Serial); Serial.println();
}
void loraSetKey(JsonObjectConst request) {
  StaticJsonDocument<256> reply;
  reply["type"] = "lora_key"; reply["ok"] = false;
  bool stored = false;
  const char *error = nullptr;
  if (!request["token"].is<const char *>()) error = "invalid_key";
  else {
    const char *key = request["token"];
    size_t length = strlen(key);
    if (length < 32 || length > 128) error = "invalid_key_length";
    else if (!stateMutex) error = "not_initialized";
    else {
      xSemaphoreTake(stateMutex, portMAX_DELAY);
      if (linkConfig.enable || pending.active) error = "disable_lora_before_key_update";
      else {
        Preferences prefs;
        bool opened = prefs.begin("vibration", false);
        stored = opened && prefs.putString("token", key) == length;
        if (opened) prefs.end();
        if (!stored) error = "key_save_failed";
      }
      xSemaphoreGive(stateMutex);
    }
  }
  if (error) reply["error"] = error;
  else { reply["ok"] = true; reply["rebooting"] = true; }
  serializeJson(reply, Serial); Serial.println();
  // Reload the shared String on reboot; mutating it while existing Wi-Fi/BLE
  // tasks calculate HMAC would otherwise race their unguarded reads.
  if (stored) { delay(100); ESP.restart(); }
}
