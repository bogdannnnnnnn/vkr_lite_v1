#include "node.h"
#include "lora_probe.h"
#include <HTTPClient.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_timer.h>
#include <soc/rtc_cntl_reg.h>
String nodeId, bootId, ssid, passphrase, serverUrl, token, setupPassword,
    mode = "default";
uint16_t odr = cfg::ODR;
static WebServer portal(80);
static bool portalOn = false;
static uint32_t pressAt = 0;
static String serialCommand;
uint64_t uptimeMs() { return uint64_t(esp_timer_get_time()) / 1000; }
static String randomKey() {
  char b[33];
  snprintf(b, sizeof(b), "%08x%08x%08x%08x", esp_random(), esp_random(),
           esp_random(), esp_random());
  return b;
}
void loadSettings() {
  Preferences p;
  p.begin("vibration", false);
  ssid = p.getString("ssid", "");
  passphrase = p.getString("password", "");
  serverUrl = p.getString("url", "");
  token = p.getString("token", "");
  odr = p.getUShort("odr", cfg::ODR);
  if (odr != 100 && odr != 800)
    odr = 800;
  String saved = p.getString("model_json", "");
  if (saved.length()) {
    NetworkJsonDocument d(8192);
    if (!deserializeJson(d, saved)) {
      mode = d["mode"] | "default";
      model.id = d["baseline_id"] | "";
      JsonObject b = d["baseline"];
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
    }
  }
  setupPassword = p.getString("setup_pw", "");
  if (setupPassword.isEmpty()) {
    setupPassword = randomKey().substring(0, 16);
    p.putString("setup_pw", setupPassword);
  }
  p.end();
  char id[24];
  uint64_t mac = ESP.getEfuseMac();
  snprintf(id, sizeof(id), "esp-%04x%08x", unsigned(mac >> 32), unsigned(mac));
  nodeId = id;
  bootId = randomKey().substring(0, 16);
}
void saveNetwork(const String &s, const String &p, const String &u,
                 const String &t) {
  Preferences n;
  n.begin("vibration", false);
  n.putString("ssid", s);
  n.putString("password", p);
  n.putString("url", u);
  n.putString("token", t);
  n.end();
}
bool portalActive() { return portalOn; }
void setupPortalBegin() {
  if (portalOn)
    return;
  portalOn = true;
  WiFi.mode(WIFI_AP_STA);
  String name = "VibrationSetup-" + nodeId.substring(nodeId.length() - 4);
  WiFi.softAP(name.c_str(), setupPassword.c_str());
  portal.on("/", HTTP_GET, [] {
    portal.send(
        200, "text/html; charset=utf-8",
        R"HTML(<!doctype html><html lang="ru"><meta name="viewport" content="width=device-width"><title>Настройка датчика</title><style>body{font:16px system-ui;background:#eff3e9;color:#294639;margin:40px auto;max-width:440px;padding:20px}input,button{display:block;padding:12px;box-sizing:border-box;width:100%;margin:9px 0 20px;border:1px solid #becdb4;border-radius:8px}button{background:#27523e;color:white}</style><h1>Vibration Lab</h1><p>Подключение датчика к Raspberry Pi</p><form method="post" action="/save">Сеть Wi-Fi<input name="ssid" maxlength="32" required value="VibrationLab-Pi4">Пароль сети<input name="password" type="password" minlength="8" maxlength="63" required>Адрес сервера<input name="url" value="http://10.42.0.1:8765" required>Одноразовый код с сайта Pi<input name="code" required maxlength="64"><button>Подключить датчик</button></form></html>)HTML");
  });
  portal.on("/save", HTTP_POST, [] {
    String s = portal.arg("ssid"), p = portal.arg("password"),
           url = portal.arg("url"), code = portal.arg("code");
    if (!s.length() || s.length() > 32 || p.length() < 8 || p.length() > 63 ||
        !url.startsWith("http://") || url.length() > 120) {
      portal.send(400, "text/plain; charset=utf-8", "Проверьте параметры");
      return;
    }
    WiFi.begin(s.c_str(), p.c_str());
    uint32_t end = millis() + 12000;
    while (WiFi.status() != WL_CONNECTED && int32_t(end - millis()) > 0)
      delay(20);
    if (WiFi.status() != WL_CONNECTED) {
      portal.send(400, "text/plain; charset=utf-8",
                  "Не удалось подключиться к Wi-Fi. Настройки не изменены.");
      return;
    }
    HTTPClient http;
    http.setTimeout(5000);
    http.begin(url + "/api/v3/enroll");
    http.addHeader("Content-Type", "application/json");
    StaticJsonDocument<256> d;
    d["device_id"] = nodeId;
    d["code"] = code;
    String body;
    serializeJson(d, body);
    int result = http.POST(body);
    String reply = http.getString();
    http.end();
    StaticJsonDocument<512> r;
    if (result != 200 || deserializeJson(r, reply) ||
        !r["token"].is<const char *>()) {
      portal.send(400, "text/plain; charset=utf-8",
                  "Регистрация отклонена. Проверьте код на сайте Pi; настройки "
                  "не изменены.");
      return;
    }
    saveNetwork(s, p, url, r["token"].as<String>());
    portal.send(200, "text/plain; charset=utf-8",
                "Датчик зарегистрирован. Вернитесь на сайт Pi; устройство "
                "перезапускается.");
    delay(500);
    ESP.restart();
  });
  portal.begin();
}
void setupPortalLoop() {
  if (portalOn)
    portal.handleClient();
}
void settingsLoop() {
  if (digitalRead(cfg::SETUP_BUTTON) == LOW) {
    if (!pressAt)
      pressAt = millis();
    if (millis() - pressAt > 5000)
      setupPortalBegin();
  } else
    pressAt = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      StaticJsonDocument<1024> d;
      if (!deserializeJson(d, serialCommand)) {
        if (d["command"] == "lora_probe") loraProbe();
        if (d["command"] == "lora_rx_probe") loraRxProbe();
        if (d["command"] == "lora_test_tx") loraTestTx();
        if (d["command"] == "lora_config") loraConfigCommand(d.as<JsonObjectConst>());
        if (d["command"] == "lora_status") loraStatusCommand();
        if (d["command"] == "lora_send") loraSendCommand();
        if (d["command"] == "lora_key") loraSetKey(d.as<JsonObjectConst>());
        if (d["command"] == "set_network") {
          String s = d["ssid"] | "", p = d["password"] | "", u = d["url"] | "",
                 t = d["token"] | "";
          if (s.length() && p.length() >= 8 && u.startsWith("http://") &&
              t.length() >= 32) {
            saveNetwork(s, p, u, t);
            Serial.println("{\"type\":\"network_config\",\"ok\":true}");
            delay(100);
            ESP.restart();
          }
        }
        if (d["command"] == "bootloader") {
          Serial.println("{\"ok\":true}");
          delay(100);
          REG_SET_BIT(RTC_CNTL_OPTION1_REG, RTC_CNTL_FORCE_DOWNLOAD_BOOT);
          ESP.restart();
        }
        if (d["command"] == "setup_info") {
          StaticJsonDocument<256> r;
          r["ssid"] = "VibrationSetup-" + nodeId.substring(nodeId.length() - 4);
          r["password"] = setupPassword;
          r["device_id"] = nodeId;
          serializeJson(r, Serial);
          Serial.println();
        }
        if (d["command"] == "set_rate" &&
            (d["odr"] == 100 || d["odr"] == 800)) {
          Preferences p;
          p.begin("vibration", false);
          p.putUShort("odr", d["odr"]);
          p.end();
          Serial.println("{\"ok\":true}");
          delay(100);
          ESP.restart();
        }
      }
      serialCommand = "";
    } else if (serialCommand.length() < 1000)
      serialCommand += c;
    else
      serialCommand = "";
  }
}
