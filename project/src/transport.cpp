#include "node.h"
#include "lora_probe.h"
#include <HTTPClient.h>
#include <NimBLEDevice.h>
#include <WiFi.h>
#include <mbedtls/md.h>
bool bleFallback = false;
static int lastHttp = 0;
static uint32_t failedPosts = 0;
static uint32_t reassociations = 0;
static uint32_t bleRetries = 0, bleFrameMs = 0;
static int bleLastError = 0;
static NimBLECharacteristic *dataChar;
static NimBLEServer *bleServer;
static volatile bool bleRequest = false;
static uint32_t messageId = 0;
static portMUX_TYPE idMux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t nextId() {
  portENTER_CRITICAL(&idMux);
  uint32_t id = messageId++;
  portEXIT_CRITICAL(&idMux);
  return id;
}
static String mac(const String &body) {
  unsigned char out[32];
  mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
                  (const unsigned char *)token.c_str(), token.length(),
                  (const unsigned char *)body.c_str(), body.length(), out);
  char b[65];
  for (int i = 0; i < 32; i++)
    sprintf(b + 2 * i, "%02x", out[i]);
  return b;
}
void fillStatus(JsonObject s) {
  s["free_heap"] = ESP.getFreeHeap();
  s["largest_heap_block"] =
      heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
  s["last_http_code"] = lastHttp;
  s["ok"] = sensorOk;
  s["devid"] = sensorOk ? 229 : 0;
  s["odr"] = odr;
  s["range_g"] = 4;
  s["g_per_lsb"] = .0039f;
  s["firmware"] = cfg::FIRMWARE;
  s["psram_bytes"] = ESP.getPsramSize();
  s["flash_bytes"] = ESP.getFlashChipSize();
  s["overrun_events"] = overruns;
  s["queue_drops"] = readDrops;
  s["tx_drops"] = 0;
  s["uptime_ms"] = millis();
  s["irq_count"] = irqCount;
  s["net_errors"] = networkErrors;
  s["wifi_reassociations"] = reassociations;
  s["ble_tx_retries"] = bleRetries;
  s["ble_last_error"] = bleLastError;
  s["ble_frame_ms"] = bleFrameMs;
  s["rssi"] = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : -127;
  s["buffer_seconds"] = bufferedSeconds();
  s["buffer_drops"] = bufferDrops;
  s["psram_ok"] = psramOk;
  s["channel"] = bleFallback ? "ble" : "wifi";
  fillLoraStatus(s.createNestedObject("lora"));
}
void fillHeader(JsonDocument &doc, const char *type, uint32_t id,
                uint32_t captured) {
  doc["protocol"] = 3;
  doc["device_id"] = nodeId;
  doc["boot_id"] = bootId;
  doc["message_id"] = id;
  doc["type"] = type;
  doc["odr"] = odr;
  doc["profile"] = String(odr) + "-4g-v1";
  doc["algorithm"] = "v1";
  xSemaphoreTake(modelMutex, portMAX_DELAY);
  doc["mode"] = mode;
  xSemaphoreGive(modelMutex);
  uint64_t now = uptimeMs();
  doc["uptime_ms"] = now;
  doc["captured_ms"] = now - uint32_t(uint32_t(now) - captured);
  fillStatus(doc.createNestedObject("status"));
  auto q = doc.createNestedArray("quality");
  if (!sensorOk)
    q.add("sensor_invalid");
}
static Features copyFeatures() {
  Features f{};
  xSemaphoreTake(featureMutex, portMAX_DELAY);
  f = latestFeatures;
  xSemaphoreGive(featureMutex);
  return f;
}
static String featurePacket() {
  Features f = copyFeatures();
  NetworkJsonDocument d(8192);
  fillHeader(d, "features", nextId(), f.ms);
  d["first_seq"] = f.endSeq >= (odr == 800 ? 2047u : 255u)
                       ? f.endSeq - (odr == 800 ? 2047 : 255)
                       : 0;
  if (!f.valid)
    d["quality"].as<JsonArray>().add("invalid_window");
  fillFeatures(d.createNestedObject("features"), f);
  // The same versioned robust score runs on-device when a signed-in owner
  // approved a model.
  static float score = 0;
  static uint8_t level = 0, hi = 0, critical = 0, normal = 0;
  static uint32_t scored = 0;
  static String scoredModel;
  xSemaphoreTake(modelMutex, portMAX_DELAY);
  if (scoredModel != model.id || !f.valid) {
    score = 0;
    level = hi = critical = normal = 0;
    scoredModel = model.id;
  }
  if (f.valid && model.count == f.count && f.endSeq != scored) {
    scored = f.endSeq;
    score = 0;
    for (int i = 0; i < f.count; i++) {
      int k = i % (5 + f.bands);
      float z = (f.vector[i] - model.center[i]) / fmaxf(model.scale[i], 1e-8);
      if (k != 2)
        score = fmaxf(score, k >= 5 ? fabsf(z) : z);
    }
    hi = score >= model.warning ? std::min(255, int(hi) + 1) : 0;
    critical = score >= model.alarm ? std::min(255, int(critical) + 1) : 0;
    normal = score < model.warning ? std::min(255, int(normal) + 1) : 0;
    if (critical >= 3)
      level = 2;
    else if (hi >= 3 && level != 2)
      level = 1;
    else if (normal >= 10)
      level = 0;
  }
  d["status"]["edge_score"] = score;
  d["status"]["edge_level"] = level;
  d["status"]["baseline_id"] = model.id;
  xSemaphoreGive(modelMutex);
  String out;
  serializeJson(d, out);
  return out;
}
class Commands : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *c) override {
    std::string v = c->getValue();
    if (v == "get")
      bleRequest = true;
  }
};
class Connections : public NimBLEServerCallbacks {
  void onDisconnect(NimBLEServer *) override {
    NimBLEDevice::startAdvertising();
  }
};
static void bleTask(void *) {
  String cached, payloadCache;
  uint32_t cacheAt = 0;
  for (;;) {
    if (sensorOk && latestFeatures.count && millis() - cacheAt > 1000) {
      payloadCache = featurePacket();
      cacheAt = millis();
      cached = "";
    }
    if (bleRequest) {
      bleRequest = false;
      if (token.length() && sensorOk && latestFeatures.count) {
        if (cached.isEmpty()) {
          String payload =
              payloadCache.length() ? payloadCache : featurePacket();
          NetworkJsonDocument envelope(10000);
          envelope["payload"] = payload;
          envelope["mac"] = mac(payload);
          cached = "";
          serializeJson(envelope, cached);
          cached += '\n';
          cacheAt = millis();
        }
        auto peers = bleServer->getPeerDevices();
        if (peers.empty())
          continue;
        size_t chunk =
            std::min(size_t(180), size_t(bleServer->getPeerMTU(peers[0]) - 3));
        uint32_t started = millis();
        for (size_t pos = 0; pos < cached.length() &&
                             bleServer->getConnectedCount() &&
                             millis() - started < 6500;) {
          size_t bytes = std::min(chunk, cached.length() - pos);
          auto buffer = ble_hs_mbuf_from_flat(cached.c_str() + pos, bytes);
          // NimBLE 1.4's convenience notify() discards the return code. Keep
          // this fragment pending until the shared radio has queue capacity.
          int rc = buffer ? ble_gatts_notify_custom(
                                peers[0], dataChar->getHandle(), buffer)
                          : BLE_HS_ENOMEM;
          bleLastError = rc;
          if (!rc)
            pos += bytes;
          else if (rc == BLE_HS_ENOMEM || rc == BLE_HS_EBUSY)
            ++bleRetries;
          else
            break;
          vTaskDelay(pdMS_TO_TICKS(8));
        }
        bleFrameMs = millis() - started;
      }
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}
static bool post(const String &payload) {
  static WiFiClient socket;
  static HTTPClient http;
  if (WiFi.status() != WL_CONNECTED) {
    socket.stop();
    return false;
  }
  http.setReuse(true);
  http.setConnectTimeout(1500);
  http.setTimeout(3000);
  bool ok = false;
  if (http.begin(socket, serverUrl + "/api/v3/ingest")) {
    socket.setNoDelay(true);
    http.addHeader("Content-Type", "application/json");
    http.addHeader("Authorization", "Bearer " + token);
    lastHttp = http.POST(payload);
    if (lastHttp > 0) {
      String body = http.getString();
      StaticJsonDocument<256> ack;
      ok = lastHttp == 200 && !deserializeJson(ack, body) && ack["ok"] == true;
    }
    http.end();
  }
  if (ok)
    failedPosts = 0;
  else {
    ++networkErrors;
    ++failedPosts;
    socket.stop();
  }
  return ok;
}
static void syncConfig() {
  HTTPClient h;
  h.setConnectTimeout(700);
  h.setTimeout(1000);
  if (!h.begin(serverUrl + "/api/v3/device/" + nodeId + "/config"))
    return;
  h.addHeader("Authorization", "Bearer " + token);
  if (h.GET() == 200) {
    NetworkJsonDocument d(8192);
    if (!deserializeJson(d, h.getString())) {
      xSemaphoreTake(modelMutex, portMAX_DELAY);
      mode = d["mode"] | "default";
      JsonObject b = d["baseline"];
      model.count = 0;
      model.id = d["baseline_id"] | "";
      if (!b.isNull() && b["center"].size() <= 33 &&
          b["center"].size() == b["scale"].size()) {
        model.count = b["center"].size();
        for (int i = 0; i < model.count; i++) {
          model.center[i] = b["center"][i];
          model.scale[i] = b["scale"][i];
        }
        model.warning = b["warning"] | 6.;
        model.alarm = b["alarm"] | 10.;
      }
      xSemaphoreGive(modelMutex);
      d.remove("server_time");
      String saved;
      serializeJson(d, saved);
      Preferences prefs;
      prefs.begin("vibration", false);
      if (prefs.getString("model_json", "") != saved)
        prefs.putString("model_json", saved);
      prefs.end();
    }
  }
  h.end();
}
static void network(void *) {
  uint32_t cursor = 0, replay = 0, replayEnd = 0, lastFeature = 0,
           lastConfig = 0, lastProbe = 0, changed = 0, reconnect = 0,
           lastRaw = 0, lastReplay = 0;
  int failures = 0, successes = 0;
  Sample frame[400];
  for (;;) {
    uint32_t now = millis();
    if (WiFi.status() != WL_CONNECTED) {
      successes = 0;
      if (now - reconnect > 5000) {
        WiFi.reconnect();
        reconnect = now;
      }
      if (++failures >= 3) {
        bleFallback = true;
        changed = changed ? changed : now;
      }
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    if (bleFallback) {
      // An association can remain WL_CONNECTED while TCP and downlink traffic
      // are stuck after an AP restart. Recover the station, not acquisition.
      // Server rejections (401/503 etc.) must not trigger radio reconnection.
      if (failedPosts >= 6 && lastHttp < 0 && now - reconnect >= 30000) {
        ++reassociations;
        reconnect = now;
        successes = 0;
        WiFi.reconnect();
        vTaskDelay(pdMS_TO_TICKS(100));
        continue;
      }
      if (now - lastProbe < 3000) {
        vTaskDelay(pdMS_TO_TICKS(100));
        continue;
      }
      lastProbe = now;
      String p = featurePacket();
      if (post(p))
        ++successes;
      else
        successes = 0;
      if (successes >= 3 && now - changed > 10000) {
        bleFallback = false;
        failures = 0;
        // Preserve an unfinished replay across a second outage. Already sent
        // samples between gaps may be resent; the Pi deduplicates by sequence.
        if (replay < replayEnd && replay < tailSeq)
          bufferDrops += std::min(replayEnd, tailSeq) - replay;
        replay = std::max(replay, tailSeq);
        bool pendingReplay = replay < replayEnd;
        if (cursor < tailSeq)
          bufferDrops += tailSeq - cursor;
        replay = pendingReplay ? replay : std::max(cursor, tailSeq);
        replayEnd = headSeq;
        cursor = headSeq;
        changed = now;
      }
      continue;
    }
    bool sent = true;
    if (now - lastFeature >= 1000 && latestFeatures.count) {
      lastFeature = now;
      sent = post(featurePacket());
    }
    if (!sensorOk) {
      NetworkJsonDocument d(2048);
      fillHeader(d, "status", nextId(), now);
      String p;
      serializeJson(d, p);
      sent = post(p);
      vTaskDelay(pdMS_TO_TICKS(1000));
    }
    uint32_t head = latestSeq();
    if (cursor < tailSeq) {
      bufferDrops += tailSeq - cursor;
      cursor = tailSeq;
    }
    if (sent && head > cursor &&
        (head - cursor >= 400 || now - lastRaw >= 400)) {
      lastRaw = now;
      uint32_t n = std::min(uint32_t(400), head - cursor);
      if (ringRead(cursor, frame, n)) {
        NetworkJsonDocument d(32768);
        fillHeader(d, "samples", nextId(), frame[n - 1].ms);
        d["first_seq"] = cursor;
        d["status"]["overrun_events"] = frame[n - 1].overrun;
        if (frame[0].overrun != frame[n - 1].overrun)
          d["quality"].as<JsonArray>().add("fifo_overrun");
        auto data = d.createNestedArray("samples");
        for (uint32_t i = 0; i < n; i++) {
          auto row = data.createNestedArray();
          row.add(frame[i].x);
          row.add(frame[i].y);
          row.add(frame[i].z);
        }
        String payload;
        serializeJson(d, payload);
        for (int i = 0; i < 3; i++) {
          sent = post(payload);
          if (sent)
            break;
          vTaskDelay(pdMS_TO_TICKS(100));
        }
        if (sent)
          cursor += n;
      }
    }
    if (sent && replay < replayEnd && latestSeq() - cursor < odr / 2 &&
        now - lastReplay >= 200) {
      lastReplay = now;
      if (replay < tailSeq)
        bufferDrops += std::min(replayEnd, tailSeq) - replay;
      replay = std::min(replayEnd, std::max(replay, tailSeq));
      uint32_t n = std::min(uint32_t(400), replayEnd - replay);
      if (n && ringRead(replay, frame, n)) {
        NetworkJsonDocument d(32768);
        fillHeader(d, "samples", nextId(), frame[n - 1].ms);
        d["first_seq"] = replay;
        d["status"]["overrun_events"] = frame[n - 1].overrun;
        if (frame[0].overrun != frame[n - 1].overrun)
          d["quality"].as<JsonArray>().add("fifo_overrun");
        d["backlog"] = true;
        auto data = d.createNestedArray("samples");
        for (uint32_t i = 0; i < n; i++) {
          auto row = data.createNestedArray();
          row.add(frame[i].x);
          row.add(frame[i].y);
          row.add(frame[i].z);
        }
        String payload;
        serializeJson(d, payload);
        if (post(payload))
          replay += n;
      }
    }
    if (sent) {
      failures = 0;
      if (now - lastConfig > 5000 && replay >= replayEnd) {
        lastConfig = now;
        syncConfig();
      }
    } else if (failedPosts >= 3) {
      bleFallback = true;
      changed = now;
      successes = 0;
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}
void transportsStart() {
  NimBLEDevice::init(("Vib-" + nodeId.substring(nodeId.length() - 4)).c_str());
  NimBLEDevice::setMTU(247);
  bleServer = NimBLEDevice::createServer();
  bleServer->setCallbacks(new Connections());
  auto service = bleServer->createService(cfg::BLE_SERVICE);
  dataChar =
      service->createCharacteristic(cfg::BLE_DATA, NIMBLE_PROPERTY::NOTIFY);
  auto cmd =
      service->createCharacteristic(cfg::BLE_COMMAND, NIMBLE_PROPERTY::WRITE);
  cmd->setCallbacks(new Commands());
  service->start();
  auto ad = NimBLEDevice::getAdvertising();
  ad->addServiceUUID(cfg::BLE_SERVICE);
  ad->start();
  xTaskCreatePinnedToCore(bleTask, "ble-send", 12000, nullptr, 1, nullptr, 1);
  if (ssid.length() && token.length())
    xTaskCreatePinnedToCore(network, "wifi-send", 16000, nullptr, 1, nullptr,
                            1);
}
