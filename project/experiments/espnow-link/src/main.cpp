// Standalone ESP-NOW benchmark with an explicitly provisioned autonomous field
// mode. Only its own NVS namespace is written; no AP association, BLE or LoRa TX.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <WiFi.h>
#include <SPI.h>
#include <Preferences.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <esp_timer.h>
#include "wire.h"
#include "sensor_queue.h"
#include "field_protocol.h"

namespace {
constexpr const char *VERSION = "espnow-field-1.1.2";
constexpr uint32_t MAX_PACKETS = 60000;
constexpr uint8_t RX_QUEUE_SIZE = 24;
struct Config {
  bool tx = false, encrypted = false, stream = false;
  uint8_t peer[6] = {}, key[16] = {}, channel = 6, ackEvery = 10;
  String rate = "1M";
} config;
struct Counters {
  uint32_t generated = 0, send_enqueued = 0, send_api_fail = 0;
  uint32_t send_callback_ok = 0, send_callback_fail = 0, schedule_skips = 0;
  uint32_t rx_unique = 0, rx_duplicates = 0, rx_out_of_order = 0;
  uint32_t rx_bad_crc = 0, rx_bad_format = 0, rx_foreign = 0, rx_queue_drops = 0;
  uint32_t rx_highest_seq = 0, rx_payload_bytes = 0, rx_sensor_payload_bytes = 0;
  uint32_t samples_acquired = 0, samples_sent = 0, rx_samples = 0;
  uint32_t fifo_overruns = 0, sensor_invalid = 0, sensor_local_drops = 0;
  uint32_t sensor_poll_max_gap_us = 0, sensor_fifo_high_water = 0, sensor_poll_late = 0;
  uint32_t sensor_queue_enqueued = 0, sensor_queue_high_water = 0, sensor_queue_overflows = 0;
  uint32_t sensor_queue_delay_max_us = 0, sensor_drain_sent_blocks = 0;
  uint32_t rx_first_sample = 0, rx_last_sample = 0;
  uint64_t first_rx_us = 0, last_rx_us = 0;
} counts;
struct AckStats {
  uint32_t sent = 0, enqueued = 0, api_fail = 0, callback_ok = 0, callback_fail = 0;
  uint32_t received = 0, receiver_unique = 0, receiver_gaps = 0;
  uint64_t rtt_sum = 0;
  uint32_t rtt_min = 0, rtt_max = 0;
} acknowledgements;
struct Received {
  uint64_t at;
  uint16_t length;
  uint8_t bytes[wire::MAX_BYTES];
};
QueueHandle_t rxQueue;
portMUX_TYPE stateMux = portMUX_INITIALIZER_UNLOCKED;
volatile bool running = false, sendBusy = false;
volatile uint8_t pendingSendType = 0;
bool wifiReady = false, radioReady = false, nowInitialized = false, sensorMode = false;
bool draining = false;
uint32_t session = 0, packetSequence = 0, pps = 25, duration = 30;
uint16_t payloadBytes = 220;
uint64_t startedUs = 0, stoppedUs = 0, nextSendUs = 0;
uint64_t finishedUs = 0, lastDataEnqueuedUs = 0, nextSensorAttemptUs = 0;
bench::SensorQueue<16> sensorQueue;
uint8_t seen[(MAX_PACKETS + 7) / 8] = {};
uint8_t sensorCount = 0;
int16_t sensorSamples[wire::SENSOR_SAMPLES][3];
uint32_t sampleSequence = 0, batchFirst = 0, batchOverruns = 0;
bool batchValid = true, batchHadOverrun = false, sensorReady = false;
bool sensorStartupStaleOverrun = false;
uint64_t lastSensorPollUs = 0;
String serialLine;
bool serialOverflow = false;
// Main-loop-only USB staging: bounded memory, no radio retransmission/ACK change.
constexpr unsigned USB_LINES = 8, USB_LINE_MAX = 8192;
String usbLines[USB_LINES];
unsigned usbHead = 0, usbCount = 0;
size_t usbOffset = 0;
uint32_t usbQueued = 0, usbCompleted = 0, usbDropped = 0, usbShortWrites = 0;
uint32_t usbHighWater = 0;
bool usbNeedsBoundary = false;

void usbStats(JsonObject out) {
  out["queued_lines"] = usbQueued; out["completed_lines"] = usbCompleted;
  out["dropped_lines"] = usbDropped; out["short_writes"] = usbShortWrites;
  out["pending_lines"] = usbCount; out["high_water_lines"] = usbHighWater;
}
bool fieldMode = false, fieldEnabled = false, fieldSenderValid = false;
bool fieldRotatePending = false;
uint32_t fieldFirstSequence = 0, fieldSessionChanges = 0;
uint32_t telemetryEnqueued = 0, telemetryFailed = 0;
uint64_t nextFieldStatsUs = 0, nextTelemetryUs = 0, fieldTelemetryAt = 0;
uint32_t retiredSessions[8] = {};
unsigned retiredSessionNext = 0;
field::SequenceWindow fieldDataSeen, fieldAckSeen;
field::Telemetry fieldSender{};
struct __attribute__((packed)) FieldStored {
  uint32_t magic;
  uint8_t version, enabled, tx, channel, ackEvery, rate;
  uint8_t peer[6], key[16];
  uint32_t crc;
};
constexpr uint32_t FIELD_MAGIC = 0x31444c46;
constexpr uint64_t FIELD_SESSION_US = 6ULL * 60 * 60 * 1000000;

uint64_t nowUs() { return uint64_t(esp_timer_get_time()); }
String hexSession() {
  char value[9]; snprintf(value, sizeof(value), "%08lx", (unsigned long)session);
  return value;
}
String macString(const uint8_t *mac) {
  char value[18];
  snprintf(value, sizeof(value), "%02X:%02X:%02X:%02X:%02X:%02X",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  return value;
}
int nibble(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}
bool parseHex(const char *value, uint8_t *out, size_t n) {
  if (!value || strlen(value) != n * 2) return false;
  for (size_t i = 0; i < n; ++i) {
    int a = nibble(value[i * 2]), b = nibble(value[i * 2 + 1]);
    if (a < 0 || b < 0) return false;
    out[i] = uint8_t(a * 16 + b);
  }
  return true;
}
bool parseMac(const char *value, uint8_t *out) {
  if (!value || strlen(value) != 17) return false;
  for (unsigned i = 0; i < 6; ++i) {
    int a = nibble(value[i * 3]), b = nibble(value[i * 3 + 1]);
    if (a < 0 || b < 0 || (i < 5 && value[i * 3 + 2] != ':')) return false;
    out[i] = uint8_t(a * 16 + b);
  }
  const uint8_t zero[6] = {};
  return !(out[0] & 1) && memcmp(out, zero, 6);
}
uint32_t gaps(const Counters &c) {
  return c.rx_unique ? c.rx_highest_seq + 1 - (fieldMode ? fieldFirstSequence : 0) - c.rx_unique : 0;
}
uint32_t sampleGaps(const Counters &c) {
  if (!c.rx_samples) return 0;
  uint32_t span = c.rx_last_sample - c.rx_first_sample + 1;
  return span > c.rx_samples ? span - c.rx_samples : 0;
}
void snapshot(JsonObject out) {
  Counters c;
  AckStats a;
  portENTER_CRITICAL(&stateMux);
  c = counts; a = acknowledgements;
  bool busy = sendBusy;
  portEXIT_CRITICAL(&stateMux);
  uint8_t own[6] = {}; esp_wifi_get_mac(WIFI_IF_STA, own);
  out["version"] = VERSION; out["mac"] = macString(own);
  out["field_mode"] = fieldMode; out["field_enabled"] = fieldEnabled;
  out["role"] = config.tx ? "tx" : "rx"; out["peer"] = macString(config.peer);
  out["channel"] = config.channel; out["rate"] = config.rate;
  int8_t power = 0; uint8_t primary = 0, protocol = 0; wifi_second_chan_t secondary;
  if (esp_wifi_get_max_tx_power(&power) == ESP_OK) out["configured_max_tx_power_quarter_dbm"] = power;
  if (esp_wifi_get_channel(&primary, &secondary) == ESP_OK) out["actual_channel"] = primary;
  if (esp_wifi_get_protocol(WIFI_IF_STA, &protocol) == ESP_OK) out["protocol_mask"] = protocol;
  out["encrypted"] = config.encrypted; out["stream"] = config.stream;
  out["wifi_ready"] = wifiReady; out["rate_set_success"] = radioReady;
  out["radio_ready"] = radioReady; out["running"] = bool(running);
  esp_now_peer_info_t peer{};
  if (radioReady && esp_now_get_peer(config.peer, &peer) == ESP_OK) {
    out["peer_channel"] = peer.channel; out["peer_encrypted"] = peer.encrypt;
    out["peer_interface"] = int(peer.ifidx);
  }
  memset(peer.lmk, 0, sizeof(peer.lmk));
  out["send_busy"] = busy; out["session"] = hexSession();
  out["workload"] = sensorMode ? "sensor" : "test";
  out["duration_s"] = duration; out["pps"] = sensorMode ? 25 : pps;
  out["payload_bytes"] = sensorMode ? wire::SENSOR_BYTES : payloadBytes;
  out["ack_every"] = config.ackEvery;
  uint64_t until = running ? (fieldMode ? nowUs() : std::min(nowUs(), startedUs + uint64_t(duration) * 1000000)) : stoppedUs;
  out["elapsed_ms"] = startedUs ? (until - startedUs) / 1000 : 0;
  out["draining"] = draining;
  out["drain_limit_ms"] = 300;
  uint64_t deadline = startedUs + uint64_t(duration) * 1000000;
  uint64_t finished = running ? nowUs() : finishedUs;
  out["drain_elapsed_ms"] = !fieldMode && startedUs && finished > deadline ? (finished - deadline) / 1000 : 0;
  out["last_data_send_elapsed_ms"] = lastDataEnqueuedUs ? (lastDataEnqueuedUs - startedUs) / 1000 : 0;
  out["rtt_excludes_sensor_queue_wait"] = true;
  out["odr"] = sensorMode ? 800 : 0; out["sensor_ready"] = sensorReady;
  out["sensor_startup_stale_overrun_cleared"] = sensorStartupStaleOverrun;
  out["rssi_available"] = false; // IDF 4.4 ESP-NOW callback has no RX metadata.
  auto values = out.createNestedObject("counters");
#define FIELD(name) values[#name] = c.name
  FIELD(generated); FIELD(send_enqueued); FIELD(send_api_fail);
  FIELD(send_callback_ok); FIELD(send_callback_fail); FIELD(schedule_skips);
  FIELD(rx_unique); FIELD(rx_duplicates); FIELD(rx_out_of_order);
  FIELD(rx_bad_crc); FIELD(rx_bad_format); FIELD(rx_foreign); FIELD(rx_queue_drops);
  FIELD(rx_highest_seq); FIELD(rx_payload_bytes); FIELD(rx_sensor_payload_bytes);
  FIELD(samples_acquired); FIELD(samples_sent); FIELD(rx_samples);
  FIELD(fifo_overruns); FIELD(sensor_invalid); FIELD(sensor_local_drops);
  FIELD(sensor_poll_max_gap_us); FIELD(sensor_fifo_high_water); FIELD(sensor_poll_late);
  FIELD(sensor_queue_enqueued); FIELD(sensor_queue_high_water); FIELD(sensor_queue_overflows);
  FIELD(sensor_queue_delay_max_us); FIELD(sensor_drain_sent_blocks);
  FIELD(rx_first_sample); FIELD(rx_last_sample); FIELD(first_rx_us); FIELD(last_rx_us);
#undef FIELD
  values["rx_gaps"] = gaps(c); values["rx_sample_gaps"] = sampleGaps(c);
  values["sensor_partial_samples"] = sensorCount;
  values["sensor_queue_capacity"] = sensorQueue.capacity();
  values["sensor_pending_blocks"] = sensorQueue.size();
  values["sensor_pending_samples"] = sensorQueue.size() * wire::SENSOR_SAMPLES;
  const bench::SensorBlock *oldest = sensorQueue.front();
  values["sensor_pending_oldest_age_us"] = oldest ? nowUs() - oldest->readyUs : 0;
  auto ack = out.createNestedObject("ack");
  ack["sent"] = a.sent; ack["enqueued"] = a.enqueued; ack["api_fail"] = a.api_fail;
  ack["callback_ok"] = a.callback_ok; ack["callback_fail"] = a.callback_fail;
  ack["received"] = a.received; ack["receiver_unique"] = a.receiver_unique;
  ack["receiver_gaps"] = a.receiver_gaps;
  ack["rtt_us_min"] = a.received ? a.rtt_min : 0;
  ack["rtt_us_max"] = a.rtt_max;
  ack["rtt_us_mean"] = a.received ? double(a.rtt_sum) / a.received : 0;
}
void output(JsonDocument &document) {
  // A power-bank-powered transmitter has no USB host. Never wait for one or
  // feed a disconnected USB endpoint; field acquisition is fully autonomous.
  if (!Serial) { ++usbDropped; return; }
  const size_t needed = measureJson(document) + 1;
  if (document.overflowed() || needed > USB_LINE_MAX || usbCount == USB_LINES) {
    ++usbDropped; return;
  }
  String rendered;
  if (!rendered.reserve(needed)) { ++usbDropped; return; }
  serializeJson(document, rendered); rendered += '\n';
  if (rendered.length() != needed) { ++usbDropped; return; }
  usbLines[(usbHead + usbCount) % USB_LINES] = std::move(rendered);
  ++usbCount; ++usbQueued;
  if (usbCount > usbHighWater) usbHighWater = usbCount;
}
void serviceUsbOutput() {
  if (!Serial) {
    // Drop whole staged lines on disconnect. A partial line needs a delimiter
    // before any subsequent JSON; never silently join two JSON documents.
    if (usbOffset) usbNeedsBoundary = true;
    while (usbCount) {
      usbLines[usbHead] = ""; usbHead = (usbHead + 1) % USB_LINES;
      --usbCount; ++usbDropped;
    }
    usbOffset = 0;
    return;
  }
  // Never give HWCDC a whole kilobyte line: its 10ms timeout can truncate it.
  // Leave ring-buffer bookkeeping headroom and bound work per loop.
  for (unsigned budget = 0; budget < 16 && (usbCount || usbNeedsBoundary); ++budget) {
    const int available = Serial.availableForWrite();
    if (available <= 16) return;
    if (usbNeedsBoundary) {
      if (Serial.write(uint8_t('\n')) != 1) { ++usbShortWrites; return; }
      usbNeedsBoundary = false;
      continue;
    }
    String &line = usbLines[usbHead];
    size_t chunk = line.length() - usbOffset;
    if (chunk > 64) chunk = 64;
    if (chunk > size_t(available - 16)) chunk = size_t(available - 16);
    const size_t written = Serial.write(
        reinterpret_cast<const uint8_t *>(line.c_str()) + usbOffset, chunk);
    usbOffset += written;
    if (written != chunk) { ++usbShortWrites; return; }
    if (usbOffset == line.length()) {
      line = ""; usbOffset = 0; usbHead = (usbHead + 1) % USB_LINES;
      --usbCount; ++usbCompleted;
    }
  }
}
void event(const char *name) {
  DynamicJsonDocument d(4096);
  d["type"] = "event"; d["event"] = name;
  snapshot(d.createNestedObject("status")); output(d);
}
void sentCallback(const uint8_t *, esp_now_send_status_t result) {
  portENTER_CRITICAL(&stateMux);
  if (pendingSendType == wire::ACK) {
    if (result == ESP_NOW_SEND_SUCCESS) ++acknowledgements.callback_ok;
    else ++acknowledgements.callback_fail;
  } else if (pendingSendType == field::TELEMETRY) {
    if (result != ESP_NOW_SEND_SUCCESS) ++telemetryFailed;
  } else if (pendingSendType) {
    if (result == ESP_NOW_SEND_SUCCESS) ++counts.send_callback_ok;
    else ++counts.send_callback_fail;
  }
  pendingSendType = 0; sendBusy = false;
  portEXIT_CRITICAL(&stateMux);
}
void receivedCallback(const uint8_t *mac, const uint8_t *data, int length) {
  if (!running) return;
  if (!mac || memcmp(mac, config.peer, 6)) {
    portENTER_CRITICAL(&stateMux); ++counts.rx_foreign; portEXIT_CRITICAL(&stateMux);
    return;
  }
  if (length < int(sizeof(wire::Header) + 4) || length > int(wire::MAX_BYTES)) {
    portENTER_CRITICAL(&stateMux); ++counts.rx_bad_format; portEXIT_CRITICAL(&stateMux);
    return;
  }
  Received r; r.at = nowUs(); r.length = uint16_t(length); memcpy(r.bytes, data, length);
  if (xQueueSend(rxQueue, &r, 0) != pdTRUE) {
    portENTER_CRITICAL(&stateMux); ++counts.rx_queue_drops; portEXIT_CRITICAL(&stateMux);
  }
}
bool enqueue(const uint8_t *frame, size_t size, uint8_t type) {
  portENTER_CRITICAL(&stateMux);
  bool busy = sendBusy;
  if (!busy) { sendBusy = true; pendingSendType = type; }
  portEXIT_CRITICAL(&stateMux);
  if (busy) return false;
  esp_err_t result = esp_now_send(config.peer, frame, size);
  portENTER_CRITICAL(&stateMux);
  if (result != ESP_OK) { pendingSendType = 0; sendBusy = false; }
  if (type == wire::ACK) {
    if (result == ESP_OK) ++acknowledgements.enqueued;
    else ++acknowledgements.api_fail;
  } else if (type == field::TELEMETRY) {
    if (result == ESP_OK) ++telemetryEnqueued;
    else ++telemetryFailed;
  } else {
    if (result == ESP_OK) ++counts.send_enqueued;
    else ++counts.send_api_fail;
  }
  portEXIT_CRITICAL(&stateMux);
  return result == ESP_OK;
}
bool applyRadio(const Config &next, String &error) {
  radioReady = false;
  if (!wifiReady || !rxQueue) { error = "wifi_or_queue_not_ready"; return false; }
  if (nowInitialized) { esp_now_deinit(); nowInitialized = false; }
  uint8_t protocol = WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N;
  if (next.rate.startsWith("LR")) protocol |= WIFI_PROTOCOL_LR;
  wifi_phy_rate_t rate = WIFI_PHY_RATE_1M_L;
  if (next.rate == "6M") rate = WIFI_PHY_RATE_6M;
  if (next.rate == "LR250K") rate = WIFI_PHY_RATE_LORA_250K;
  if (next.rate == "LR500K") rate = WIFI_PHY_RATE_LORA_500K;
  esp_err_t result = esp_wifi_set_protocol(WIFI_IF_STA, protocol);
  if (result == ESP_OK) result = esp_wifi_set_channel(next.channel, WIFI_SECOND_CHAN_NONE);
  if (result == ESP_OK) result = esp_wifi_config_espnow_rate(WIFI_IF_STA, rate);
  if (result == ESP_OK) result = esp_now_init();
  if (result != ESP_OK) { error = String("radio_configuration:") + esp_err_to_name(result); return false; }
  nowInitialized = true;
  if (next.encrypted) result = esp_now_set_pmk(next.key);
  if (result == ESP_OK) result = esp_now_register_send_cb(sentCallback);
  if (result == ESP_OK) result = esp_now_register_recv_cb(receivedCallback);
  esp_now_peer_info_t peer{};
  memcpy(peer.peer_addr, next.peer, 6); peer.channel = next.channel;
  peer.ifidx = WIFI_IF_STA; peer.encrypt = next.encrypted;
  if (next.encrypted) memcpy(peer.lmk, next.key, 16);
  if (result == ESP_OK) result = esp_now_add_peer(&peer);
  memset(peer.lmk, 0, sizeof(peer.lmk));
  if (result != ESP_OK) { error = String("peer_configuration:") + esp_err_to_name(result); return false; }
  config = next; radioReady = true;
  return true;
}

void sendAck(const wire::Header &received) {
  ++acknowledgements.sent;
  if (sendBusy) return;
  uint8_t frame[sizeof(wire::Header) + sizeof(wire::Ack) + 4] = {};
  wire::Header h = received;
  h.type = wire::ACK; h.bytes = sizeof(frame); h.sample_count = 0;
  wire::Ack a{counts.rx_unique, gaps(counts), counts.rx_duplicates,
              counts.rx_bad_crc, counts.rx_payload_bytes, counts.rx_samples,
              sampleGaps(counts)};
  memcpy(frame, &h, sizeof(h)); memcpy(frame + sizeof(h), &a, sizeof(a));
  wire::seal(frame, sizeof(frame)); enqueue(frame, sizeof(frame), wire::ACK);
}
void streamPacket(const Received &received, const wire::Header &h) {
  StaticJsonDocument<4096> d;
  d["type"] = "packet"; d["session"] = hexSession(); d["seq"] = h.sequence;
  d["sender"] = macString(config.peer);
  d["first_sample"] = h.first_sample; d["sample_count"] = h.sample_count;
  d["flags"] = h.flags; d["fifo_overruns"] = h.fifo_overruns;
  d["sent_us"] = h.sent_us; d["received_us"] = received.at;
  char hex[wire::MAX_BYTES * 2 + 1];
  const char digits[] = "0123456789abcdef";
  for (size_t i = 0; i < received.length; ++i) {
    hex[i * 2] = digits[received.bytes[i] >> 4];
    hex[i * 2 + 1] = digits[received.bytes[i] & 15];
  }
  hex[received.length * 2] = 0; d["frame_hex"] = hex;
  if (h.type == wire::SENSOR) {
    auto rows = d.createNestedArray("samples");
    for (unsigned i = 0; i < h.sample_count; ++i) {
      int16_t xyz[3]; memcpy(xyz, received.bytes + sizeof(h) + i * 6, 6);
      auto row = rows.createNestedArray();
      for (int value : xyz) row.add(value);
    }
  }
  output(d);
}
void adoptFieldSession(uint32_t nextSession) {
  if (session) retiredSessions[retiredSessionNext++ % 8] = session;
  session = nextSession;
  portENTER_CRITICAL(&stateMux);
  counts = Counters{}; acknowledgements = AckStats{};
  portEXIT_CRITICAL(&stateMux);
  fieldDataSeen.clear(); fieldAckSeen.clear(); fieldFirstSequence = 0;
  fieldSenderValid = false; fieldTelemetryAt = 0;
  startedUs = nowUs(); stoppedUs = finishedUs = 0;
  ++fieldSessionChanges;
}
bool retiredFieldSession(uint32_t value) {
  for (uint32_t previous : retiredSessions) if (previous && previous == value) return true;
  return false;
}
void fieldStats() {
  if (!Serial || config.tx) return;
  DynamicJsonDocument d(2048);
  uint64_t now = nowUs();
  d["type"] = "field_stats"; d["version"] = VERSION;
  usbStats(d.createNestedObject("usb_output"));
  d["session"] = hexSession(); d["running"] = bool(running);
  d["role"] = config.tx ? "tx" : "rx";
  d["rate"] = config.rate; d["channel"] = config.channel;
  d["encrypted"] = config.encrypted; d["uptime_ms"] = now / 1000;
  d["session_elapsed_ms"] = startedUs ? (now - startedUs) / 1000 : 0;
  if (counts.last_rx_us) d["last_rx_age_ms"] = (now - counts.last_rx_us) / 1000;
  else d["last_rx_age_ms"] = nullptr;
  d["rx_unique"] = counts.rx_unique; d["rx_samples"] = counts.rx_samples;
  d["rx_gaps"] = gaps(counts); d["rx_sample_gaps"] = sampleGaps(counts);
  d["rx_first_sequence"] = fieldFirstSequence;
  d["rx_highest_seq"] = counts.rx_highest_seq;
  d["rx_bad_crc"] = counts.rx_bad_crc; d["rx_bad_format"] = counts.rx_bad_format;
  d["rx_queue_drops"] = counts.rx_queue_drops; d["rx_duplicates"] = counts.rx_duplicates;
  d["sensor_invalid"] = counts.sensor_invalid; d["fifo_overruns"] = counts.fifo_overruns;
  d["session_changes"] = fieldSessionChanges; d["rssi_available"] = false;
  if (fieldSenderValid) {
    auto s = d.createNestedObject("sender");
    s["uptime_ms"] = fieldSender.uptime_ms;
    s["age_ms"] = (now - fieldTelemetryAt) / 1000;
    s["generated"] = fieldSender.generated; s["send_enqueued"] = fieldSender.send_enqueued;
    s["send_callback_ok"] = fieldSender.send_callback_ok;
    s["send_callback_fail"] = fieldSender.send_callback_fail;
    s["samples_acquired"] = fieldSender.samples_acquired; s["samples_sent"] = fieldSender.samples_sent;
    s["fifo_overruns"] = fieldSender.fifo_overruns; s["sensor_invalid"] = fieldSender.sensor_invalid;
    s["sensor_local_drops"] = fieldSender.sensor_local_drops;
    s["sensor_queue_overflows"] = fieldSender.sensor_queue_overflows;
    s["sensor_pending_blocks"] = fieldSender.sensor_pending_blocks;
  } else d["sender"] = nullptr;
  output(d);
}
void sendFieldTelemetry() {
  if (!fieldMode || !config.tx || !running || sendBusy || sensorQueue.size() || nowUs() < nextTelemetryUs) return;
  uint8_t frame[sizeof(wire::Header) + sizeof(field::Telemetry) + 4] = {};
  wire::Header h{};
  h.magic = wire::MAGIC; h.version = wire::VERSION; h.type = field::TELEMETRY;
  h.bytes = sizeof(frame); h.session = session; h.sequence = packetSequence; h.sent_us = nowUs();
  field::Telemetry t{};
  portENTER_CRITICAL(&stateMux);
  t.uptime_ms = h.sent_us / 1000; t.generated = counts.generated;
  t.send_enqueued = counts.send_enqueued; t.send_callback_ok = counts.send_callback_ok;
  t.send_callback_fail = counts.send_callback_fail; t.samples_acquired = counts.samples_acquired;
  t.samples_sent = counts.samples_sent; t.fifo_overruns = counts.fifo_overruns;
  t.sensor_invalid = counts.sensor_invalid; t.sensor_local_drops = counts.sensor_local_drops;
  t.sensor_queue_overflows = counts.sensor_queue_overflows;
  portEXIT_CRITICAL(&stateMux);
  t.sensor_pending_blocks = sensorQueue.size();
  memcpy(frame, &h, sizeof(h)); memcpy(frame + sizeof(h), &t, sizeof(t));
  wire::seal(frame, sizeof(frame));
  if (enqueue(frame, sizeof(frame), field::TELEMETRY)) nextTelemetryUs = nowUs() + 1000000;
  else nextTelemetryUs = nowUs() + 100000;
}
void handleReceived(const Received &received) {
  wire::Header h; memcpy(&h, received.bytes, sizeof(h));
  if (h.magic != wire::MAGIC || h.version != wire::VERSION || h.bytes != received.length) {
    ++counts.rx_bad_format; return;
  }
  if (!wire::crcOk(received.bytes, received.length)) { ++counts.rx_bad_crc; return; }
  if (fieldMode && !config.tx && h.session != session) {
    if (!h.session || h.type != wire::SENSOR || h.sample_count != wire::SENSOR_SAMPLES ||
        received.length != wire::SENSOR_BYTES || retiredFieldSession(h.session)) {
      ++counts.rx_foreign; return;
    }
    // Callback already requires the configured peer MAC; encrypted pairing is
    // mandatory in field mode. Telemetry alone cannot make a new session live.
    adoptFieldSession(h.session);
  }
  if (h.session != session) { ++counts.rx_foreign; return; }
  if (!fieldMode && h.sequence >= MAX_PACKETS) { ++counts.rx_bad_format; return; }
  if (fieldMode && !config.tx && h.type == field::TELEMETRY) {
    if (received.length != sizeof(h) + sizeof(field::Telemetry) + 4 || h.sample_count) {
      ++counts.rx_bad_format; return;
    }
    memcpy(&fieldSender, received.bytes + sizeof(h), sizeof(fieldSender));
    fieldSenderValid = true; fieldTelemetryAt = received.at;
    return;
  }
  if (config.tx) {
    if (h.type != wire::ACK || received.length != sizeof(h) + sizeof(wire::Ack) + 4 ||
        h.sent_us < startedUs || h.sent_us > received.at || h.sequence >= packetSequence) {
      ++counts.rx_bad_format; return;
    }
    if (fieldMode) {
      if (fieldAckSeen.observe(h.sequence) != field::Seen::Fresh) return;
    } else {
      uint8_t mask = 1U << (h.sequence & 7);
      if (seen[h.sequence / 8] & mask) return;
      seen[h.sequence / 8] |= mask;
    }
    wire::Ack a; memcpy(&a, received.bytes + sizeof(h), sizeof(a));
    uint32_t rtt = uint32_t(received.at - h.sent_us);
    ++acknowledgements.received; acknowledgements.rtt_sum += rtt;
    if (acknowledgements.received == 1 || rtt < acknowledgements.rtt_min)
      acknowledgements.rtt_min = rtt;
    acknowledgements.rtt_max = std::max(acknowledgements.rtt_max, rtt);
    if (a.unique >= acknowledgements.receiver_unique) {
      acknowledgements.receiver_unique = a.unique;
      acknowledgements.receiver_gaps = a.gaps;
    }
    return;
  }
  if ((sensorMode && (h.type != wire::SENSOR || h.sample_count != wire::SENSOR_SAMPLES ||
                      received.length != wire::SENSOR_BYTES || (!fieldMode && h.first_sample > MAX_PACKETS * 32U))) ||
      (!sensorMode && (h.type != wire::TEST || h.sample_count || received.length != payloadBytes))) {
    ++counts.rx_bad_format; return;
  }
  if (h.type == wire::TEST) {
    for (size_t i = sizeof(h); i < received.length - 4; ++i)
      if (received.bytes[i] != wire::pattern(h.session, h.sequence, i - sizeof(h))) {
        ++counts.rx_bad_format; return;
      }
  }
  uint8_t mask = 1U << (h.sequence & 7);
  field::Seen fieldSeen = fieldMode ? fieldDataSeen.observe(h.sequence) : field::Seen::Fresh;
  bool duplicate = fieldMode ? fieldSeen != field::Seen::Fresh : bool(seen[h.sequence / 8] & mask);
  if (duplicate) ++counts.rx_duplicates;
  else {
    if (counts.rx_unique && h.sequence < counts.rx_highest_seq) ++counts.rx_out_of_order;
    if (fieldMode) {
      if (!counts.rx_unique) fieldFirstSequence = h.sequence;
      else fieldFirstSequence = std::min(fieldFirstSequence, h.sequence);
    } else seen[h.sequence / 8] |= mask;
    counts.rx_highest_seq = std::max(counts.rx_highest_seq, h.sequence);
    if (!counts.rx_unique) counts.first_rx_us = received.at;
    counts.last_rx_us = received.at;
    ++counts.rx_unique; counts.rx_payload_bytes += received.length;
    if (h.type == wire::SENSOR) {
      if (!counts.rx_samples) counts.rx_first_sample = h.first_sample;
      counts.rx_first_sample = std::min(counts.rx_first_sample, h.first_sample);
      counts.rx_last_sample = std::max(counts.rx_last_sample, h.first_sample + h.sample_count - 1);
      counts.rx_samples += h.sample_count; counts.rx_sensor_payload_bytes += h.sample_count * 6;
      counts.fifo_overruns = std::max(counts.fifo_overruns, h.fifo_overruns);
      if (!(h.flags & wire::SENSOR_VALID)) ++counts.sensor_invalid;
    }
  }
  // The signed or encrypted MAC callback alone is not application delivery.
  // Return independent receiver counters periodically, including seq0.
  if (h.sequence % config.ackEvery == 0) sendAck(h);
  if (config.stream && !duplicate) streamPacket(received, h);
}
void drainReceived() {
  Received r;
  for (unsigned i = 0; i < RX_QUEUE_SIZE && xQueueReceive(rxQueue, &r, 0) == pdTRUE; ++i)
    handleReceived(r);
}

#if CONFIG_IDF_TARGET_ESP32S3
constexpr int ADXL_CS = 4, ADXL_MOSI = 7, ADXL_SCK = 15, ADXL_MISO = 6;
uint8_t sensorRead(uint8_t reg) {
  SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); SPI.transfer(reg | 0x80);
  uint8_t value = SPI.transfer(0); digitalWrite(ADXL_CS, HIGH); SPI.endTransaction();
  return value;
}
void sensorWrite(uint8_t reg, uint8_t value) {
  SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); SPI.transfer(reg); SPI.transfer(value);
  digitalWrite(ADXL_CS, HIGH); SPI.endTransaction();
}
void sensorReadXYZ(int16_t *out);
bool sensorBegin() {
  pinMode(ADXL_CS, OUTPUT); digitalWrite(ADXL_CS, HIGH);
  SPI.begin(ADXL_SCK, ADXL_MISO, ADXL_MOSI, ADXL_CS);
  if (sensorRead(0) != 0xe5) return false;
  // Only this verified CS4 sensor mapping identifies the current transmitter
  // board. Other S3 receivers may use GPIO13 as ADXL MISO: never drive it in setup.
  pinMode(12, OUTPUT); digitalWrite(12, HIGH);
  pinMode(13, OUTPUT); digitalWrite(13, LOW);
  sensorWrite(0x2d, 0); sensorWrite(0x2e, 0); sensorWrite(0x38, 0);
  sensorWrite(0x31, 0x09); sensorWrite(0x2c, 0x0d); sensorWrite(0x2f, 0);
  if (sensorRead(0x31) != 0x09 || sensorRead(0x2c) != 0x0d) return false;
  // ADXL345 Rev. G pp.20/27: data-related IRQs, including overrun, are
  // cleared by an XYZ read, not by reading INT_SOURCE. Clear the old firmware's
  // latched state in standby/bypass, before the new measured interval starts.
  sensorStartupStaleOverrun = bool(sensorRead(0x30) & 1);
  int16_t discarded[3]; sensorReadXYZ(discarded);
  if (sensorRead(0x30) & 1) return false;
  sensorWrite(0x38, 0x88);
  sensorWrite(0x2e, 0x03);
  // FIFO is polled every loop; INT1 is input only, no ISR latency assumption.
  pinMode(5, INPUT);
  return sensorRead(0x2d) == 0;
}
void sensorActivate() {
  if (sensorReady) { lastSensorPollUs = nowUs(); sensorWrite(0x2d, 8); }
}
void sensorStop() { if (sensorReady) sensorWrite(0x2d, 0); sensorReady = false; }
void sensorReadXYZ(int16_t *out) {
  uint8_t bytes[6];
  SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); SPI.transfer(0xf2);
  for (uint8_t &b : bytes) b = SPI.transfer(0);
  digitalWrite(ADXL_CS, HIGH); SPI.endTransaction(); delayMicroseconds(5);
  for (unsigned a = 0; a < 3; ++a) out[a] = int16_t(bytes[2*a] | (bytes[2*a+1] << 8));
}
#else
bool sensorBegin() { return false; }
void sensorActivate() {}
void sensorStop() { sensorReady = false; }
#endif

void sendTestData() {
  ++counts.generated;
  if (sendBusy || packetSequence >= MAX_PACKETS) {
    ++counts.schedule_skips;
    return;
  }
  uint8_t frame[wire::MAX_BYTES] = {};
  wire::Header h{};
  h.magic = wire::MAGIC; h.version = wire::VERSION; h.type = wire::TEST;
  h.bytes = payloadBytes;
  h.session = session; h.sequence = packetSequence; h.sent_us = nowUs();
  for (size_t i = sizeof(h); i < h.bytes - 4; ++i)
    frame[i] = wire::pattern(session, packetSequence, i - sizeof(h));
  memcpy(frame, &h, sizeof(h)); wire::seal(frame, h.bytes);
  if (enqueue(frame, h.bytes, h.type)) {
    ++packetSequence; lastDataEnqueuedUs = h.sent_us;
  }
}
void queueSensorBlock() {
  ++counts.generated; // Exactly once for every completed acquisition block.
  bench::SensorBlock block{};
  memcpy(block.samples, sensorSamples, sizeof(sensorSamples));
  block.firstSample = batchFirst; block.fifoOverruns = counts.fifo_overruns;
  block.flags = batchValid ? wire::SENSOR_VALID : 0;
  if (batchHadOverrun || counts.fifo_overruns != batchOverruns) block.flags |= wire::FIFO_OVERRUN;
  block.readyUs = nowUs();
  if (!batchValid) ++counts.sensor_invalid;
  if (sensorQueue.push(block)) {
    ++counts.sensor_queue_enqueued;
    counts.sensor_queue_high_water = std::max(counts.sensor_queue_high_water, uint32_t(sensorQueue.size()));
  } else {
    ++counts.sensor_queue_overflows;
    counts.sensor_local_drops += wire::SENSOR_SAMPLES;
  }
}
void sendQueuedSensor() {
  uint64_t now = nowUs(), deadline = startedUs + uint64_t(duration) * 1000000;
  if (!running || !config.tx || !sensorMode || sendBusy ||
      now < nextSensorAttemptUs || (!fieldMode && (now >= deadline + 300000 || packetSequence >= MAX_PACKETS))) return;
  const bench::SensorBlock *block = sensorQueue.front();
  if (!block) return;
  uint8_t frame[wire::SENSOR_BYTES] = {};
  wire::Header h{};
  h.magic = wire::MAGIC; h.version = wire::VERSION; h.type = wire::SENSOR;
  h.bytes = sizeof(frame); h.session = session; h.sequence = packetSequence;
  // Preserve measurement sequence/quality from acquisition; timestamp remains
  // actual SDK-send time for RTT. Queueing latency is reported independently.
  h.sent_us = now; h.first_sample = block->firstSample;
  h.sample_count = wire::SENSOR_SAMPLES; h.flags = block->flags;
  h.fifo_overruns = block->fifoOverruns;
  memcpy(frame, &h, sizeof(h)); memcpy(frame + sizeof(h), block->samples, sizeof(block->samples));
  wire::seal(frame, sizeof(frame));
  if (enqueue(frame, sizeof(frame), h.type)) {
    counts.sensor_queue_delay_max_us = std::max(counts.sensor_queue_delay_max_us, uint32_t(now - block->readyUs));
    if (!fieldMode && now >= deadline) ++counts.sensor_drain_sent_blocks;
    ++packetSequence; counts.samples_sent += wire::SENSOR_SAMPLES;
    lastDataEnqueuedUs = now; sensorQueue.pop();
    nextSensorAttemptUs = 0;
  } else {
    // Only an SDK refusal (not an over-air callback failure) retains the block.
    // Retries are rate limited and cannot extend the fixed drain deadline.
    nextSensorAttemptUs = now + 5000;
  }
}
void collectSensor() {
#if CONFIG_IDF_TARGET_ESP32S3
  if (!sensorReady) return;
  uint64_t now = nowUs();
  uint32_t gap = uint32_t(now - lastSensorPollUs); lastSensorPollUs = now;
  counts.sensor_poll_max_gap_us = std::max(counts.sensor_poll_max_gap_us, gap);
  if (gap >= 40000) ++counts.sensor_poll_late; // 32 samples at nominal 800 Hz
  uint8_t source = sensorRead(0x30);
  if (source & 1) { ++counts.fifo_overruns; batchValid = false; batchHadOverrun = true; }
  unsigned available = std::min(unsigned(sensorRead(0x39) & 0x3f), 32U);
  counts.sensor_fifo_high_water = std::max(counts.sensor_fifo_high_water, uint32_t(available));
  while (available--) {
    if (!sensorCount) {
      batchFirst = sampleSequence; batchOverruns = counts.fifo_overruns;
      batchValid = !(source & 1); batchHadOverrun = bool(source & 1);
    }
    sensorReadXYZ(sensorSamples[sensorCount]);
    for (int value : sensorSamples[sensorCount]) if (abs(value) >= 1020) batchValid = false;
    ++sensorCount; ++sampleSequence; ++counts.samples_acquired;
    if (sensorCount == wire::SENSOR_SAMPLES) {
      queueSensorBlock(); sensorCount = 0;
      if (fieldMode && fieldRotatePending) break;
    }
  }
#endif
}

void stopRun(const char *reason) {
  if (!running) return;
  drainReceived();
  running = false; draining = false;
  stoppedUs = fieldMode ? nowUs() : std::min(nowUs(), startedUs + uint64_t(duration) * 1000000);
  finishedUs = nowUs();
  sensorStop();
  event(reason);
}
bool getUnsigned(JsonVariantConst value, uint32_t lo, uint32_t hi, uint32_t &target) {
  if (!value.is<uint32_t>()) return false;
  uint32_t n = value.as<uint32_t>();
  if (n < lo || n > hi) return false;
  target = n; return true;
}
bool configure(JsonObjectConst request, String &error) {
  if (running || sendBusy) { error = "run_or_send_in_progress"; return false; }
  Config next = config;
  bool valid = true;
  if (request.containsKey("role")) {
    const char *role = request["role"];
    if (!role || (strcmp(role, "tx") && strcmp(role, "rx"))) valid = false;
    else next.tx = !strcmp(role, "tx");
  }
  if (request.containsKey("peer")) valid &= parseMac(request["peer"], next.peer);
  uint8_t own[6] = {}, zero[6] = {}; esp_wifi_get_mac(WIFI_IF_STA, own);
  valid &= memcmp(next.peer, zero, 6) && memcmp(next.peer, own, 6) && !(next.peer[0] & 1);
  uint32_t value = 0;
  if (request.containsKey("channel")) {
    if (!getUnsigned(request["channel"], 1, 11, value)) valid = false;
    else next.channel = uint8_t(value);
  }
  if (request.containsKey("rate")) {
    String rate = request["rate"].is<const char *>() ? request["rate"].as<String>() : "";
    if (rate != "1M" && rate != "6M" && rate != "LR250K" && rate != "LR500K") valid = false;
    else next.rate = rate;
  }
  for (const char *key : {"encrypted", "stream"}) {
    if (request.containsKey(key)) {
      if (!request[key].is<bool>()) valid = false;
      else if (!strcmp(key, "encrypted")) next.encrypted = request[key].as<bool>();
      else next.stream = request[key].as<bool>();
    }
  }
  if (request.containsKey("ack_every")) {
    if (!getUnsigned(request["ack_every"], 1, 100, value)) valid = false;
    else next.ackEvery = uint8_t(value);
  }
  if (request.containsKey("key_hex")) {
    valid &= next.encrypted && parseHex(request["key_hex"], next.key, 16);
  } else if (next.encrypted && !config.encrypted) valid = false;
  if (!next.encrypted) memset(next.key, 0, sizeof(next.key));
  if (!valid) { error = "invalid_configuration"; memset(next.key, 0, sizeof(next.key)); return false; }
  bool ok = applyRadio(next, error);
  memset(next.key, 0, sizeof(next.key)); return ok;
}
bool startRun(JsonObjectConst request, String &error) {
  if (running || sendBusy) { error = "run_or_send_in_progress"; return false; }
  if (!radioReady) { error = "configure_peer_first"; return false; }
  uint8_t sessionBytes[4];
  if (!parseHex(request["session"], sessionBytes, 4)) { error = "session_requires_8_hex_digits"; return false; }
  uint32_t nextSession = 0;
  for (uint8_t b : sessionBytes) nextSession = (nextSession << 8) | b;
  if (!nextSession) { error = "zero_session_not_allowed"; return false; }
  String workload = request["workload"] | "test";
  if (workload != "test" && workload != "sensor") { error = "invalid_workload"; return false; }
  uint32_t nextPps = 25, nextDuration = 30, nextBytes = 220, ackEvery = config.ackEvery;
  if ((request.containsKey("duration_s") && !getUnsigned(request["duration_s"], 1, 120, nextDuration)) ||
      (request.containsKey("pps") && !getUnsigned(request["pps"], 25, 400, nextPps)) ||
      (request.containsKey("payload_bytes") && !getUnsigned(request["payload_bytes"], 64, 250, nextBytes)) ||
      (request.containsKey("ack_every") && !getUnsigned(request["ack_every"], 1, 100, ackEvery)) ||
      (nextPps != 25 && nextPps != 50 && nextPps != 100 && nextPps != 200 && nextPps != 400)) {
    error = "invalid_run_parameters"; return false;
  }
  if (config.tx && workload == "sensor") {
    sensorReady = sensorBegin();
    if (!sensorReady) { error = "adxl345_unavailable_or_unsupported_board"; return false; }
  }
  xQueueReset(rxQueue); memset(seen, 0, sizeof(seen));
  portENTER_CRITICAL(&stateMux);
  counts = Counters{}; acknowledgements = AckStats{};
  portEXIT_CRITICAL(&stateMux);
  session = nextSession; pps = nextPps; duration = nextDuration;
  payloadBytes = uint16_t(nextBytes); config.ackEvery = uint8_t(ackEvery);
  sensorMode = workload == "sensor"; packetSequence = sampleSequence = 0;
  sensorCount = 0; batchFirst = batchOverruns = 0; batchValid = true;
  // A new explicit start owns a new session. Any previous run's unsent pending
  // blocks were visible in its final status and are discarded here, never replayed.
  sensorQueue.clear(); nextSensorAttemptUs = lastDataEnqueuedUs = finishedUs = 0;
  stoppedUs = 0; startedUs = nowUs(); nextSendUs = startedUs;
  draining = false; fieldMode = false; running = true;
  return true;
}
const char *const FIELD_RATES[] = {"LR500K", "1M", "LR250K", "6M"};
bool saveFieldConfiguration(bool enabled, String &error) {
  FieldStored stored{}; stored.magic = FIELD_MAGIC; stored.version = 1;
  stored.enabled = enabled; stored.tx = config.tx; stored.channel = config.channel;
  stored.ackEvery = config.ackEvery;
  bool found = false;
  for (unsigned i = 0; i < 4; ++i) if (config.rate == FIELD_RATES[i]) { stored.rate = i; found = true; }
  if (!found || !config.encrypted) { error = "field_requires_encrypted_configuration"; return false; }
  memcpy(stored.peer, config.peer, 6); memcpy(stored.key, config.key, 16);
  stored.crc = wire::crc32(reinterpret_cast<const uint8_t *>(&stored), offsetof(FieldStored, crc));
  Preferences prefs;
  bool saved = prefs.begin("espnowfield", false);
  if (saved) { saved = prefs.putBytes("config", &stored, sizeof(stored)) == sizeof(stored); prefs.end(); }
  memset(&stored, 0, sizeof(stored));
  if (!saved) { error = "field_nvs_write_failed"; return false; }
  fieldEnabled = enabled; return true;
}
bool loadFieldConfiguration(String &error) {
  Preferences prefs; FieldStored stored{};
  if (!prefs.begin("espnowfield", true)) return false;
  bool valid = prefs.getBytesLength("config") == sizeof(stored) &&
               prefs.getBytes("config", &stored, sizeof(stored)) == sizeof(stored);
  prefs.end();
  valid &= stored.magic == FIELD_MAGIC && stored.version == 1 && stored.enabled == 1 &&
           stored.tx <= 1 && stored.channel >= 1 && stored.channel <= 11 &&
           stored.ackEvery >= 1 && stored.ackEvery <= 100 && stored.rate < 4 &&
           stored.crc == wire::crc32(reinterpret_cast<const uint8_t *>(&stored), offsetof(FieldStored, crc));
  uint8_t own[6] = {}, zero[16] = {}; esp_wifi_get_mac(WIFI_IF_STA, own);
  valid &= !(stored.peer[0] & 1) && memcmp(stored.peer, zero, 6) &&
           memcmp(stored.peer, own, 6) && memcmp(stored.key, zero, 16);
  if (!valid) { memset(&stored, 0, sizeof(stored)); return false; }
  Config next; next.tx = stored.tx; next.encrypted = true; next.stream = false;
  next.channel = stored.channel; next.ackEvery = stored.ackEvery; next.rate = FIELD_RATES[stored.rate];
  memcpy(next.peer, stored.peer, 6); memcpy(next.key, stored.key, 16);
  bool applied = applyRadio(next, error);
  memset(next.key, 0, sizeof(next.key)); memset(&stored, 0, sizeof(stored));
  fieldEnabled = applied; return applied;
}
bool startField(String &error) {
  if (!fieldEnabled || !radioReady || !config.encrypted) { error = "field_configure_and_enable_first"; return false; }
  StaticJsonDocument<256> request;
  uint32_t randomSession = 0; while (!randomSession) randomSession = esp_random();
  char value[9]; snprintf(value, sizeof(value), "%08lx", (unsigned long)randomSession);
  request["session"] = value; request["workload"] = "sensor";
  request["duration_s"] = 120; request["pps"] = 25;
  if (!startRun(request.as<JsonObjectConst>(), error)) return false;
  fieldMode = true; duration = 0; config.stream = false;
  fieldRotatePending = false;
  if (!config.tx) session = 0; // Adopt only a real SENSOR frame from the configured peer.
  memset(retiredSessions, 0, sizeof(retiredSessions)); retiredSessionNext = 0;
  fieldDataSeen.clear(); fieldAckSeen.clear(); fieldFirstSequence = 0;
  fieldSenderValid = false; fieldTelemetryAt = 0; fieldSessionChanges = 0;
  nextFieldStatsUs = nowUs() + 1000000; nextTelemetryUs = nowUs() + 1000000;
  telemetryEnqueued = telemetryFailed = 0;
  return true;
}
bool configureField(JsonObjectConst request, String &error) {
  if (!request["encrypted"].is<bool>() || !request["encrypted"].as<bool>() ||
      (request.containsKey("enabled") && !request["enabled"].is<bool>())) {
    error = "field_encryption_required"; return false;
  }
  if (!configure(request, error)) return false;
  config.stream = false;
  return saveFieldConfiguration(request["enabled"] | true, error);
}
void command(const String &line) {
  StaticJsonDocument<1536> request;
  DeserializationError parsed = deserializeJson(request, line);
  DynamicJsonDocument response(4096);
  response["type"] = "response";
  String name = parsed ? "" : (request["command"] | "");
  response["command"] = name;
  if (request.containsKey("request_id")) response["request_id"] = request["request_id"];
  if (request.containsKey("id")) response["id"] = request["id"];
  bool ok = false; String error;
  if (parsed || !request.is<JsonObject>()) error = "invalid_json";
  else if (name == "status" || name == "field_status") ok = true;
  else if (name == "field_config") ok = configureField(request.as<JsonObjectConst>(), error);
  else if (name == "field_start") ok = startField(error);
  else if (name == "field_stream") {
    if (!fieldMode || !running || config.tx) error = "running_field_receiver_required";
    else if (!request["enabled"].is<bool>()) error = "enabled_boolean_required";
    else { config.stream = request["enabled"].as<bool>(); ok = true; }
  }
  else if (name == "field_stop") { stopRun("field_stopped"); ok = true; }
  else if (name == "field_disable") {
    stopRun("field_disabled"); ok = saveFieldConfiguration(false, error);
  }
  else if (name == "config") ok = configure(request.as<JsonObjectConst>(), error);
  else if (name == "start") ok = startRun(request.as<JsonObjectConst>(), error);
  else if (name == "stop") { stopRun("stopped"); ok = true; }
  else error = "unknown_command";
  response["ok"] = ok;
  if (!ok) response["error"] = error;
  auto status = response.createNestedObject("status");
  snapshot(status); usbStats(status.createNestedObject("usb_output")); output(response);
  if (ok && (name == "start" || name == "field_start")) {
    event(name == "start" ? "started" : "field_started");
    // Serial control responses are outside the measured transmit interval and
    // must not fill the ADXL FIFO before acquisition has begun.
    startedUs = nowUs(); nextSendUs = startedUs;
    if (config.tx && sensorMode) sensorActivate();
  }
  // Explicit key material remains only in the configured peer/RAM copy.
  const char *inputKey = request["key_hex"] | static_cast<const char *>(nullptr);
  if (inputKey) memset(const_cast<char *>(inputKey), 0, strlen(inputKey));
  request.clear();
}
void readCommands() {
  for (unsigned budget = 0; budget < 2048 && Serial.available(); ++budget) {
    char c = char(Serial.read());
    if (c == '\n') {
      if (serialOverflow) {
        Serial.println("{\"type\":\"response\",\"ok\":false,\"error\":\"command_too_long\"}");
      } else if (serialLine.length()) command(serialLine);
      if (serialLine.length()) memset(serialLine.begin(), 0, serialLine.length());
      serialLine = ""; serialOverflow = false;
    } else if (c != '\r' && !serialOverflow) {
      if (serialLine.length() < 1024) serialLine += c;
      else serialOverflow = true;
    }
  }
}
} // namespace

void setup() {
  Serial.begin(921600);
#if ARDUINO_USB_CDC_ON_BOOT
  Serial.setTxTimeoutMs(10);
#endif
  serialLine.reserve(1025);
  rxQueue = xQueueCreate(RX_QUEUE_SIZE, sizeof(Received));
  // No external GPIO changes until an explicit sensor-mode start verifies its
  // ADXL mapping. The receiver's existing wiring can differ from the transmitter.
  WiFi.persistent(false); WiFi.setAutoReconnect(false);
  wifiReady = WiFi.mode(WIFI_STA);
  if (wifiReady) wifiReady = esp_wifi_set_storage(WIFI_STORAGE_RAM) == ESP_OK;
  if (wifiReady) {
    esp_wifi_disconnect();
    wifi_config_t empty{};
    wifiReady = esp_wifi_set_config(WIFI_IF_STA, &empty) == ESP_OK;
  }
  if (wifiReady) wifiReady = esp_wifi_set_ps(WIFI_PS_NONE) == ESP_OK;
  // No peer, no association and no ESP-NOW transmit until explicit config/start.
  if (!rxQueue) Serial.println("{\"type\":\"fatal\",\"error\":\"rx_queue_allocation_failed\"}");
  String fieldError;
  if (loadFieldConfiguration(fieldError)) {
    if (startField(fieldError)) {
      // Boot from a power bank follows exactly this path, without any USB wait.
      startedUs = nowUs();
      if (config.tx) sensorActivate();
    } else event("field_start_failed");
  }
}
void loop() {
  serviceUsbOutput();
  readCommands();
  if (!rxQueue) { delay(10); return; }
  if (running) {
    drainReceived();
    uint64_t now = nowUs(), deadline = startedUs + uint64_t(duration) * 1000000;
    if (fieldMode) {
      if (config.tx) {
        if (now - startedUs >= FIELD_SESSION_US) fieldRotatePending = true;
        if (!fieldRotatePending || sensorCount) collectSensor();
        // Finish the current complete block, pause acquisition, and drain it.
        // The resulting short acquisition pause is an explicit new session.
        if (fieldRotatePending && !sensorCount && sensorReady) sensorStop();
        sendQueuedSensor();
        if (!fieldRotatePending) sendFieldTelemetry();
        if (fieldRotatePending && !sensorReady && !sendBusy && !sensorQueue.size()) {
          stopRun("field_session_rollover");
          String error;
          if (startField(error)) { startedUs = nowUs(); sensorActivate(); }
        }
      }
    } else if (now >= deadline) {
      if (!draining) { draining = true; sensorStop(); }
      // Stop acquisition at the measurement boundary. Already completed sensor
      // blocks get at most 300 ms more to enter the SDK; application ACKs are
      // accepted during the same interval. Unsent blocks remain visible as pending.
      if (now >= deadline + 300000) stopRun("completed");
      else if (config.tx && sensorMode) sendQueuedSensor();
    } else if (config.tx) {
      if (sensorMode) { collectSensor(); sendQueuedSensor(); }
      else if (now >= nextSendUs) {
        uint64_t interval = 1000000ULL / pps;
        uint32_t missed = uint32_t((now - nextSendUs) / interval);
        counts.generated += missed; counts.schedule_skips += missed;
        nextSendUs += uint64_t(missed + 1) * interval;
        sendTestData();
      }
    }
  }
  if (fieldMode && nowUs() >= nextFieldStatsUs) {
    nextFieldStatsUs = nowUs() + 1000000;
    fieldStats();
  }
  delay(1);
}
