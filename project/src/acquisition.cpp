#include "node.h"
#include <SPI.h>
#include <esp_heap_caps.h>
Sample *ringData = nullptr;
uint32_t ringCapacity = 0, headSeq = 0, tailSeq = 0;
SemaphoreHandle_t ringMutex;
bool sensorOk = false, psramOk = false;
volatile uint32_t overruns = 0, irqCount = 0, readDrops = 0, networkErrors = 0,
                  bufferDrops = 0;
static TaskHandle_t task;
static uint8_t readReg(uint8_t reg) {
  SPI.beginTransaction(SPISettings(cfg::SPI_HZ, MSBFIRST, SPI_MODE3));
  digitalWrite(cfg::CS, LOW);
  SPI.transfer(reg | 0x80);
  uint8_t v = SPI.transfer(0);
  digitalWrite(cfg::CS, HIGH);
  SPI.endTransaction();
  return v;
}
static void writeReg(uint8_t reg, uint8_t value) {
  SPI.beginTransaction(SPISettings(cfg::SPI_HZ, MSBFIRST, SPI_MODE3));
  digitalWrite(cfg::CS, LOW);
  SPI.transfer(reg);
  SPI.transfer(value);
  digitalWrite(cfg::CS, HIGH);
  SPI.endTransaction();
}
static Sample readXYZ(uint32_t seq) {
  uint8_t b[6];
  SPI.beginTransaction(SPISettings(cfg::SPI_HZ, MSBFIRST, SPI_MODE3));
  digitalWrite(cfg::CS, LOW);
  SPI.transfer(0xF2);
  for (auto &v : b)
    v = SPI.transfer(0);
  digitalWrite(cfg::CS, HIGH);
  SPI.endTransaction();
  delayMicroseconds(5);
  return {seq,
          uint32_t(uptimeMs()),
          int16_t(b[0] | b[1] << 8),
          int16_t(b[2] | b[3] << 8),
          int16_t(b[4] | b[5] << 8),
          overruns};
}
static void IRAM_ATTR interrupt() {
  BaseType_t w = pdFALSE;
  ++irqCount;
  if (task)
    vTaskNotifyGiveFromISR(task, &w);
  if (w)
    portYIELD_FROM_ISR();
}
void driverBegin() {
  pinMode(cfg::CS, OUTPUT);
  digitalWrite(cfg::CS, HIGH);
  SPI.begin(cfg::SCLK, cfg::MISO, cfg::MOSI, cfg::CS);
  delay(20);
  if (readReg(0) != 0xe5)
    return;
  writeReg(0x2d, 0);
  writeReg(0x2e, 0);
  writeReg(0x31, cfg::DATA_FORMAT);
  writeReg(0x2c, odr == 800 ? 0x0d : 0x0a);
  writeReg(0x38, 0);
  readXYZ(0);
  readReg(0x30);
  sensorOk = readReg(0x31) == cfg::DATA_FORMAT &&
             readReg(0x2c) == (odr == 800 ? 0x0d : 0x0a);
  ringMutex = xSemaphoreCreateMutex();
  ringCapacity = odr * 360;
  ringData = (Sample *)heap_caps_malloc(ringCapacity * sizeof(Sample),
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  psramOk = ringData;
  if (!ringData) {
    ringCapacity = odr == 800 ? 4096 : 512;
    ringData = (Sample *)malloc(ringCapacity * sizeof(Sample));
  }
  if (!ringData || !ringMutex)
    sensorOk = false;
}
static void acquire(void *) {
  uint32_t seq = 0;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(10));
    uint8_t source = readReg(0x30);
    if (source & 1)
      ++overruns;
    uint8_t count = readReg(0x39) & 0x3f;
    if (count > 32)
      count = 32;
    while (count--) {
      Sample s = readXYZ(seq++);
      if (xSemaphoreTake(ringMutex, portMAX_DELAY)) {
        ringData[s.seq % ringCapacity] = s;
        headSeq = s.seq + 1;
        if (headSeq - tailSeq > ringCapacity) {
          tailSeq = headSeq - ringCapacity;
          ++bufferDrops;
        }
        while (tailSeq < headSeq &&
               uint32_t(s.ms - ringData[tailSeq % ringCapacity].ms) > 300000)
          ++tailSeq;
        xSemaphoreGive(ringMutex);
      } else
        ++readDrops;
    }
  }
}
void acquisitionStart() {
  if (!sensorOk)
    return;
  writeReg(0x38, 0x80 | cfg::WATERMARK);
  writeReg(0x2f, 0);
  writeReg(0x2d, 8);
  writeReg(0x2e, 3);
  if (xTaskCreatePinnedToCore(acquire, "acquisition", 4096, nullptr, 5, &task,
                              0) != pdPASS) {
    sensorOk = false;
    return;
  }
  pinMode(cfg::INT1, INPUT);
  attachInterrupt(digitalPinToInterrupt(cfg::INT1), interrupt, RISING);
}
bool ringRead(uint32_t start, Sample *out, uint32_t n) {
  if (!ringData)
    return false;
  // Bound each critical section: the FFT reader must not starve FIFO
  // acquisition.
  for (uint32_t offset = 0; offset < n; offset += 32) {
    if (!xSemaphoreTake(ringMutex, pdMS_TO_TICKS(10)))
      return false;
    uint32_t count = std::min(uint32_t(32), n - offset);
    bool ok = start + offset >= tailSeq &&
              uint64_t(start) + offset + count <= headSeq;
    if (ok)
      for (uint32_t i = 0; i < count; i++) {
        out[offset + i] = ringData[(start + offset + i) % ringCapacity];
        if (out[offset + i].seq != start + offset + i)
          ok = false;
      }
    xSemaphoreGive(ringMutex);
    if (!ok)
      return false;
  }
  return true;
}
uint32_t latestSeq() { return headSeq; }
float bufferedSeconds() {
  if (!ringData || !ringMutex || !xSemaphoreTake(ringMutex, pdMS_TO_TICKS(5)))
    return 0;
  float result = headSeq > tailSeq
                     ? uint32_t(ringData[(headSeq - 1) % ringCapacity].ms -
                                ringData[tailSeq % ringCapacity].ms) /
                           1000.f
                     : 0;
  xSemaphoreGive(ringMutex);
  return result;
}
