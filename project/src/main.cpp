#include "node.h"
#include "lora_probe.h"
#include <WiFi.h>
void setup() {
  Serial.setTxBufferSize(2048);
  Serial.begin(cfg::BAUD);
  Serial.setTxTimeoutMs(0);
  pinMode(cfg::SETUP_BUTTON, INPUT_PULLUP);
  loadSettings();
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(true);
  if (ssid.length())
    WiFi.begin(ssid.c_str(), passphrase.c_str());
  driverBegin();
  processingStart();
  loraBegin(); // publish link state before Wi-Fi/BLE tasks can read status
  transportsStart(); // initialise radio stacks before starting acquisition
  acquisitionStart();
  if (ssid.isEmpty() || token.isEmpty())
    setupPortalBegin();
}
void loop() {
  settingsLoop();
  setupPortalLoop();
  static uint32_t last = 0;
  if (millis() - last > 1000) {
    last = millis();
    static StaticJsonDocument<2048> d;
    d.clear();
    fillStatus(d.to<JsonObject>());
    d["type"] = "status";
    d["protocol"] = odr == 100 ? 1 : 3;
    static char line[1800];
    size_t n = serializeJson(d, line, sizeof(line) - 2);
    line[n++] = '\n';
    if (Serial && Serial.availableForWrite() >= int(n))
      Serial.write((uint8_t *)line, n);
  }
  static uint32_t usbCursor = 0;
  if (odr == 100 && Serial) {
    if (usbCursor < tailSeq)
      usbCursor = tailSeq;
    Sample s;
    for (int i = 0; i < 16 && usbCursor < headSeq; i++, usbCursor++) {
      if (ringRead(usbCursor, &s, 1)) {
        char line[150];
        int n = snprintf(line, sizeof(line),
                         "{\"type\":\"sample\",\"seq\":%u,\"read_us\":%u,"
                         "\"raw\":[%d,%d,%d]}\n",
                         s.seq, s.ms * 1000, s.x, s.y, s.z);
        if (Serial.availableForWrite() >= n)
          Serial.write((uint8_t *)line, n);
      }
    }
  }
  delay(2);
}
