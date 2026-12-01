#pragma once
#include "config.h"
#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <esp_heap_caps.h>
struct JsonAllocator {
  void *allocate(size_t n) {
    void *p = heap_caps_malloc(n, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    return p ? p : malloc(n);
  }
  void deallocate(void *p) { free(p); }
  void *reallocate(void *p, size_t n) {
    return heap_caps_realloc(
        p, n,
        psramFound() ? (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) : MALLOC_CAP_8BIT);
  }
};
using NetworkJsonDocument = BasicJsonDocument<JsonAllocator>;
struct Sample {
  uint32_t seq, ms;
  int16_t x, y, z;
  uint32_t overrun;
};
struct Features {
  uint32_t endSeq, ms;
  bool valid;
  float mean[3], rms[3], peak[3], p2p[3], crest[3], kurt[3], dominant[3],
      energy[3][6], vector[33];
  uint8_t bands, count;
};
struct Model {
  float center[33], scale[33], warning = 6, alarm = 10;
  uint8_t count = 0;
  String id, mode = "default";
};
extern String nodeId, bootId, ssid, passphrase, serverUrl, token, setupPassword,
    mode;
extern uint16_t odr;
extern bool sensorOk, psramOk, bleFallback;
extern volatile uint32_t overruns, irqCount, readDrops, networkErrors,
    bufferDrops;
extern SemaphoreHandle_t ringMutex, featureMutex, modelMutex;
extern Sample *ringData;
extern uint32_t ringCapacity, headSeq, tailSeq;
extern Features latestFeatures;
extern Model model;
uint64_t uptimeMs();
void driverBegin();
void acquisitionStart();
bool ringRead(uint32_t start, Sample *out, uint32_t n);
uint32_t latestSeq();
float bufferedSeconds();
void processingStart();
void fillFeatures(JsonObject out, const Features &f);
void fillStatus(JsonObject out);
void fillHeader(JsonDocument &doc, const char *type, uint32_t id,
                uint32_t captured);
void loadSettings();
void saveNetwork(const String &s, const String &p, const String &u,
                 const String &t);
void transportsStart();
void setupPortalBegin();
void setupPortalLoop();
bool portalActive();
void settingsLoop();
