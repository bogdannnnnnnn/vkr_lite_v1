#include "bench_hw.h"

#include <Arduino.h>
#include <SPI.h>
#include <driver/gpio.h>
#include <esp_sleep.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <initializer_list>

#ifdef FSK_LINK_LBT10
#include "wire.h"
#if !defined(FSK_LINK_DUTY10) || !defined(FSK_LINK_TXDIAG)
#error "FSK_LINK_LBT10 requires DUTY10 and TXDIAG"
#endif
#endif

namespace hw {
namespace {

// Wiring matches docs/circuit/sensor-connections-gost.pdf and lora_probe.cpp.
constexpr int kBusy = 8, kMiso = 9, kMosi = 10, kSck = 11, kNss = 12, kReset = 13;
// Copy the ADXL pins/parameters from project/include/config.h so the bench is standalone.
constexpr int kAdxlCs = 4, kAdxlMiso = 6, kAdxlMosi = 7, kAdxlSck = 15;
constexpr gpio_num_t kDio1 = GPIO_NUM_14, kAdxlInt = GPIO_NUM_5;
constexpr uint32_t kAdxlSpiHz = 2000000;
constexpr uint8_t kAdxlFormat = 0x09, kAdxlRate800Hz = 0x0d, kFifoWatermark = 8;
constexpr uint32_t kRfHz = 868900000, kXtalHz = 32000000;
constexpr int8_t kTxDbm = -9;
constexpr uint8_t kTxParams[] = {0x8e, uint8_t(kTxDbm), 0x04}; // 200 us ramp
static_assert(kTxParams[1] == 0xf7, "Wrong SX1262 signed TX power byte");
constexpr unsigned kPreambleBits = 40, kSyncBits = 24, kMaxPayload = 255;
constexpr unsigned kSamples = 1600, kSampleBytes = 6, kFifoDepth = 32;
constexpr int64_t kFifoTimeoutUs = 40000, kCaptureTimeoutUs = 2500000;
constexpr uint16_t kTxDone = 1u << 0, kRxDone = 1u << 1, kCrcErr = 1u << 6,
                   kTimeout = 1u << 9;
constexpr uint16_t kTxIrqs = kTxDone | kTimeout, kRxIrqs = kRxDone | kCrcErr | kTimeout;
constexpr uint8_t kAdxlPower = 0x2d, kAdxlIntEnable = 0x2e, kAdxlIntMap = 0x2f,
                  kAdxlIntSource = 0x30, kAdxlFifoCtl = 0x38, kAdxlFifoStatus = 0x39;
constexpr uint8_t kWatermark = 0x02, kOverrun = 0x01;

struct Profile {
  uint32_t bitrate;
  int bwHz, deviationHz;
  uint8_t bwCode;
};
// SX1261/2 datasheet §6.2.1: DSB BW >= BR + 2*Fdev + oscillator error.
// The 50k baseline uses +/-25 kHz; other profiles use modulation index 0.5.
// Even 300k has ~17 kHz of headroom. These are SX1262, not gateway filters.
constexpr Profile kProfiles[] = {
    {25000, 58600, 6250, 0x0c},      {50000, 117300, 25000, 0x0b},
    {100000, 187200, 25000, 0x12},   {150000, 312000, 37500, 0x19},
    {200000, 373600, 50000, 0x11},   {250000, 467000, 62500, 0x09},
    {300000, 467000, 75000, 0x09},
    // Optional between-step rates for refining the measured boundary.
    {37500, 78200, 9375, 0x1b},      {75000, 156200, 18750, 0x1a},
    {125000, 234300, 31250, 0x0a},   {175000, 312000, 43750, 0x19},
    {225000, 373600, 56250, 0x11},   {275000, 467000, 68750, 0x09},
};
constexpr uint32_t pllWord(uint32_t hz) {
  return uint32_t(((uint64_t(hz) << 25) + kXtalHz / 2) / kXtalHz);
}
constexpr uint32_t brWord(uint32_t rate) { return (32 * kXtalHz + rate - 1) / rate; }

struct ModParams {
  uint8_t bytes[9];
};
constexpr ModParams modParams(const Profile &p) {
  return {{0x8b, uint8_t(brWord(p.bitrate) >> 16), uint8_t(brWord(p.bitrate) >> 8),
           uint8_t(brWord(p.bitrate)), 0x09, p.bwCode, uint8_t(pllWord(p.deviationHz) >> 16),
           uint8_t(pllWord(p.deviationHz) >> 8), uint8_t(pllWord(p.deviationHz))}};
}
static_assert(kProfiles[1].bitrate == 50000 && kProfiles[1].bwHz == 117300 &&
                  kProfiles[1].deviationHz == 25000 && modParams(kProfiles[1]).bytes[5] == 0x0b &&
                  modParams(kProfiles[1]).bytes[6] == 0x00 &&
                  modParams(kProfiles[1]).bytes[7] == 0x66 && modParams(kProfiles[1]).bytes[8] == 0x66,
              "Wrong 50k profile or deviation bytes");

const Profile *findProfile(uint32_t rate) {
  for (const auto &p : kProfiles)
    if (p.bitrate == rate) return &p;
  return nullptr;
}

SPIClass radio(HSPI); // ESP32-S3: global SPI is FSPI, reserved here for the ADXL345.
const Profile *profile = nullptr;
enum class RadioState { unknown, standby, sleep, rx
#ifdef FSK_LINK_LBT10
                        , standbyRc
#endif
};
RadioState radioState = RadioState::unknown;
int64_t nssWakeAt = 0;
bool busesReady = false, sensorReady = false;
StaticSemaphore_t dioStorage, adxlStorage;
SemaphoreHandle_t dioEvent = nullptr, adxlEvent = nullptr;
volatile uint32_t adxlEdgeUs = 0;
#ifdef FSK_LINK_LBT10
// Rev. 2.2 §13.3.1: SyncWordValid (GFSK), RxDone, CRC error, and Timeout
// inhibit TX if RX is decoding. RX writes start above the prepared TX frame;
// a sync IRQ latches before a received packet can wrap into the TX region.
constexpr uint16_t kCcaInhibitIrqs = kRxDone | (1u << 3) | kCrcErr | kTimeout;
constexpr uint8_t kCcaRxBase = 208;
static_assert(wire::MAX_FRAME < kCcaRxBase, "TX frame overlaps RX base");
constexpr int64_t kCcaSettleUs = 250;
portMUX_TYPE lbtCommitMux = portMUX_INITIALIZER_UNLOCKED;
int64_t lbtIoDeadline = 0;
bool lbtFault = false;
struct ScopedIoDeadline {
  explicit ScopedIoDeadline(int64_t deadline) : previous(lbtIoDeadline) {
    lbtIoDeadline = deadline;
  }
  ~ScopedIoDeadline() { lbtIoDeadline = previous; }
  const int64_t previous;
};
#endif

#ifdef FSK_LINK_TXDIAG
TxFailure retainedTxFailure;
TxFailure *activeTxDiag = nullptr;

void txStage(const char *stage) {
  if (activeTxDiag) activeTxDiag->stage = stage;
}

void txFailurePins(int busy = -1, int dio1 = -1) {
  if (!activeTxDiag || !busesReady || activeTxDiag->busy >= 0) return;
  activeTxDiag->busy = busy >= 0 ? busy : digitalRead(kBusy);
  activeTxDiag->dio1 = dio1 >= 0 ? dio1 : gpio_get_level(kDio1);
}

void txStatusByte(uint8_t opcode, uint8_t raw) {
  if (activeTxDiag) {
    activeTxDiag->status_opcode = opcode;
    activeTxDiag->status_raw = raw;
  }
}

bool txDio1Low() {
  const bool low = !gpio_get_level(kDio1);
  if (!low) txFailurePins(-1, 1);
  return low;
}

#define FSK_TX_STEP(name, expression) (txStage(name), (expression))
#else
#define FSK_TX_STEP(name, expression) (expression)
#endif

void IRAM_ATTR giveIrq(SemaphoreHandle_t event) {
  BaseType_t yield = pdFALSE;
  xSemaphoreGiveFromISR(event, &yield);
  if (yield) portYIELD_FROM_ISR();
}

void IRAM_ATTR onRadioIrq() { giveIrq(dioEvent); }

void IRAM_ATTR onAdxlIrq() {
  adxlEdgeUs = uint32_t(esp_timer_get_time());
  giveIrq(adxlEvent);
}

// Round up and cap each task wait; callers recheck their monotonic deadline.
TickType_t blockTicks(int64_t us) {
  if (us > 1000000) us = 1000000;
  return TickType_t((us * configTICK_RATE_HZ + 999999) / 1000000);
}

// ESP-IDF 4.4 GPIO light wake is level-sensitive. It shares the GPIO
// interrupt type register, so disable the awake ISR until RISING is restored.
// A level asserted during either transition is caught by the caller's check.
bool lightSleep(int64_t us, const gpio_num_t *pin, Stats &stats) {
  if (us < 1000) return false;
  if (us > 1000000) us = 1000000;
  if (pin) gpio_intr_disable(*pin);
  const bool gpioOk = !pin || (gpio_wakeup_enable(*pin, GPIO_INTR_HIGH_LEVEL) == ESP_OK &&
                               esp_sleep_enable_gpio_wakeup() == ESP_OK);
  const bool timerOk = gpioOk && esp_sleep_enable_timer_wakeup(uint64_t(us)) == ESP_OK;
  bool slept = false;
  if (timerOk && (!pin || !gpio_get_level(*pin))) {
    const int64_t start = esp_timer_get_time();
    slept = esp_light_sleep_start() == ESP_OK;
    if (slept) {
      // Wall time spent in the sleep call, including entry/exit overhead.
      stats.sleep_us += uint64_t(esp_timer_get_time() - start);
      switch (esp_sleep_get_wakeup_cause()) {
        case ESP_SLEEP_WAKEUP_GPIO:  ++stats.gpio_wakes; break;
        case ESP_SLEEP_WAKEUP_TIMER: ++stats.timer_wakes; break;
        default: break;
      }
    }
  }
  if (timerOk) esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_TIMER);
  if (pin) {
    gpio_wakeup_disable(*pin);
    esp_sleep_disable_wakeup_source(ESP_SLEEP_WAKEUP_GPIO);
    gpio_set_intr_type(*pin, GPIO_INTR_POSEDGE);
    gpio_intr_enable(*pin);
  }
  return slept;
}

bool waitHigh(gpio_num_t pin, SemaphoreHandle_t event, int64_t deadline,
              bool light, Stats &stats) {
  for (;;) {
    if (gpio_get_level(pin)) return true;
    int64_t left = deadline - esp_timer_get_time();
    if (left <= 0) return false;
    if (light && lightSleep(left, &pin, stats)) continue;
    if (gpio_get_level(pin)) return true;
    left = deadline - esp_timer_get_time();
    if (left <= 0) return false;
    xSemaphoreTake(event, blockTicks(left));
  }
}

bool radioReady() {
#ifdef FSK_LINK_LBT10
  if (lbtIoDeadline) {
    const int64_t limit = lbt::boundedDeadline(esp_timer_get_time(), lbt::kNormalBusyLimitUs,
                                               lbtIoDeadline);
    while (esp_timer_get_time() < limit) {
      if (!digitalRead(kBusy) && esp_timer_get_time() < limit) return true;
    }
    txFailurePins(1);
    return false;
  }
#endif
  const int64_t deadline = esp_timer_get_time() + 120000;
  while (digitalRead(kBusy)) {
    if (esp_timer_get_time() >= deadline) {
#ifdef FSK_LINK_TXDIAG
      txFailurePins(1); // BUSY was observed HIGH in this readiness check.
#endif
      return false;
    }
    vTaskDelay(1);
  }
  return true;
}

bool transfer(const uint8_t *cmd, size_t n, uint8_t *reply = nullptr,
              size_t count = 0, bool sleepCommand = false
#ifdef FSK_LINK_LBT10
              , int64_t *xoscReleasedAt = nullptr
#endif
              ) {
#ifdef FSK_LINK_LBT10
  if (lbtIoDeadline && esp_timer_get_time() >= lbtIoDeadline) return false;
#endif
  if (!radioReady()) return false;
  radio.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
#ifdef FSK_LINK_LBT10
  if (lbtIoDeadline && (esp_timer_get_time() >= lbtIoDeadline || digitalRead(kBusy))) {
    radio.endTransaction();
    return false;
  }
#endif
  digitalWrite(kNss, LOW);
  for (size_t i = 0; i < n; ++i) {
#ifdef FSK_LINK_TXDIAG
    const uint8_t raw = radio.transfer(cmd[i]);
    // GetIrqStatus/GetDeviceErrors already clock a status byte with the NOP.
    if (i == 1 && (cmd[0] == 0x12 || cmd[0] == 0x17)) txStatusByte(cmd[0], raw);
#else
    radio.transfer(cmd[i]);
#endif
  }
  for (size_t i = 0; i < count; ++i) {
    reply[i] = radio.transfer(0);
#ifdef FSK_LINK_TXDIAG
    if (i == 0 && cmd[0] == 0xc0) txStatusByte(cmd[0], reply[i]);
#endif
  }
  digitalWrite(kNss, HIGH);
#ifdef FSK_LINK_LBT10
  if (xoscReleasedAt) *xoscReleasedAt = esp_timer_get_time();
#endif
  radio.endTransaction();
  // BUSY can assert up to 600 ns after NSS rises, and stays high asleep.
  delayMicroseconds(5);
#ifdef FSK_LINK_LBT10
  if (xoscReleasedAt) return true; // Caller owns this specific post-command wait.
#endif
  return sleepCommand || radioReady();
}

template <size_t N> bool command(const uint8_t (&cmd)[N]) {
  return transfer(cmd, N);
}

bool command(std::initializer_list<uint8_t> cmd) {
  return transfer(cmd.begin(), cmd.size());
}

bool readCommand(uint8_t op, uint8_t *value, size_t n) {
  const uint8_t cmd[] = {op, 0};
  return transfer(cmd, sizeof(cmd), value, n);
}

bool readWord(uint8_t op, uint16_t &word) {
#ifdef FSK_LINK_TXDIAG
  if (activeTxDiag && op == 0x17) activeTxDiag->device_errors = -1;
#endif
  uint8_t b[2];
  if (!readCommand(op, b, sizeof(b))) return false;
  word = (uint16_t(b[0]) << 8) | b[1];
#ifdef FSK_LINK_TXDIAG
  if (activeTxDiag && op == 0x12) activeTxDiag->irq = word;
  if (activeTxDiag && op == 0x17) activeTxDiag->device_errors = word;
#endif
  return true;
}

bool readStatus(uint8_t &status) {
  const uint8_t cmd[] = {0xc0};
  return transfer(cmd, sizeof(cmd), &status, 1);
}

bool statusIs(uint8_t status, uint8_t mode, bool checkCommand) {
  if (((status >> 4) & 7) != mode) return false;
  const unsigned response = (status >> 1) & 7;
  return !checkCommand || response < 3 || response > 5;
}

bool modeIs(uint8_t mode, bool checkCommand = false) {
  uint8_t status;
  return readStatus(status) && statusIs(status, mode, checkCommand);
}

bool noDeviceErrors() {
  uint16_t errors;
  return readWord(0x17, errors) && errors == 0;
}

bool readReg(uint16_t addr, uint8_t *value, size_t n) {
  const uint8_t cmd[] = {0x1d, uint8_t(addr >> 8), uint8_t(addr), 0};
  return transfer(cmd, sizeof(cmd), value, n);
}

bool writeReg(uint16_t addr, std::initializer_list<uint8_t> data) {
  uint8_t cmd[7] = {0x0d, uint8_t(addr >> 8), uint8_t(addr)}, actual[4];
  if (!data.size() || data.size() > sizeof(actual)) return false;
  for (size_t i = 0; i < data.size(); ++i) cmd[i + 3] = data.begin()[i];
  if (!transfer(cmd, 3 + data.size()) || !readReg(addr, actual, data.size())) return false;
  for (size_t i = 0; i < data.size(); ++i)
    if (actual[i] != data.begin()[i]) return false;
  return true;
}

bool setRegBits(uint16_t addr, uint8_t mask) {
  uint8_t value[1];
  if (!readReg(addr, value, 1)) return false;
  value[0] |= mask;
  return writeReg(addr, {value[0]});
}

bool clearIrq(uint16_t flags = 0xffff) {
  return command({0x02, uint8_t(flags >> 8), uint8_t(flags)});
}

bool mapIrq(uint16_t flags) {
  const uint8_t hi = uint8_t(flags >> 8), lo = uint8_t(flags);
  return command({0x08, hi, lo, hi, lo, 0, 0, 0, 0}); // DIO1 only
}

bool packetParams(uint8_t bytes) {
  // 16-bit preamble detection (<24-bit sync), no address filtering,
  // variable-length header, two-byte INVERTED CRC, whitening enabled.
  return command({0x8c, 0, kPreambleBits, 0x05, kSyncBits, 0, 1, bytes, 0x06, 1});
}

bool setPacketRegisters() {
  // SX1302 HAL / Semtech AN1200.18: CCITT initial 1D0F, polynomial 1021,
  // and a PN9 seed of 01FF (not the SX1262 reset default of 0100).
  return writeReg(0x06c0, {0xc1, 0x94, 0xc1}) &&
         writeReg(0x06bc, {0x1d, 0x0f, 0x10, 0x21}) &&
         setRegBits(0x06b8, 1) && writeReg(0x06b9, {0xff});
}

void resetRadio() {
  radioState = RadioState::unknown;
  digitalWrite(kReset, LOW);
  vTaskDelay(blockTicks(3000) + 1);
  digitalWrite(kReset, HIGH);
  vTaskDelay(blockTicks(10000) + 1);
}

#ifdef FSK_LINK_LBT10
bool startColdXosc(bool (*cancelled)() = nullptr, XoscTransition *diag = nullptr) {
  // Use the ordinary 2 ms limit before issuing SetStandby. Give only the
  // post-command BUSY wait its own TCXO budget, clamped to the caller's
  // original deadline. Readback returns to the ordinary command limit.
  const int64_t start = esp_timer_get_time();
  const ScopedIoDeadline budget(lbtIoDeadline ? lbtIoDeadline :
      start + lbt::kXoscStartupLimitUs + 6 * lbt::kNormalBusyLimitUs);
  if (cancelled && cancelled()) { txStage("standby_xosc_cancelled"); return false; }
  const uint8_t cmd[] = {0x80, 1};
  int64_t releasedAt;
  if (!FSK_TX_STEP("standby_xosc_command", transfer(cmd, sizeof(cmd), nullptr, 0,
                                                  false, &releasedAt))) return false;
  // Once issued, finish the bounded readiness check even if STOP arrives.
  // The caller rechecks STOP before SetRx and at the separate SetTx gate.
  const auto busy = lbt::waitXoscBusy(releasedAt, lbtIoDeadline, esp_timer_get_time,
                                     [] { return digitalRead(kBusy) != 0; },
                                     [] { delayMicroseconds(25); });
  if (diag) {
    diag->elapsed_us = int32_t(busy.observed_us);
    diag->busy_seen = busy.busy_seen;
  }
  if (!busy.ready) {
    txStage("standby_xosc_timeout");
    txFailurePins();
    return false;
  }
  uint8_t status;
  if (!FSK_TX_STEP("standby_xosc_status", readStatus(status))) return false;
  if (diag) {
    diag->status = status;
    diag->mode = (status >> 4) & 7;
  }
  if (!statusIs(status, 3, true)) return false;
  uint16_t errors;
  if (!FSK_TX_STEP("standby_xosc_device_errors", readWord(0x17, errors))) return false;
  if (diag) diag->device_errors = errors;
  return errors == 0;
}
#endif

bool configureRadio(
#ifdef FSK_LINK_LBT10
    XoscTransition *initXosc = nullptr
#endif
    ) {
  if (!profile) return false;
  resetRadio();
  uint8_t type = 0xff;
  const uint32_t f = pllWord(kRfHz);
  if (!(command({0x80, 0}) && modeIs(2) &&
        command({0x8a, 0}) && readCommand(0x11, &type, 1) && type == 0 &&
        // Same NiceRF module settings as lora_probe: 1.8 V only, 20 ms TCXO,
        // full calibration, 863–870 MHz image, DIO2-controlled RF switch.
#ifdef FSK_LINK_LBT10
        command({0x97, 2, uint8_t(lbt::kTcxoStartupTicks >> 16),
                 uint8_t(lbt::kTcxoStartupTicks >> 8), uint8_t(lbt::kTcxoStartupTicks)}) &&
#else
        command({0x97, 2, 0, 5, 0}) &&
#endif
        command({0x07, 0, 0}) &&
        command({0x89, 0x7f}) && command({0x98, 0xd7, 0xdb}) &&
        command({0x9d, 1}) &&
        command({0x86, uint8_t(f >> 24), uint8_t(f >> 16), uint8_t(f >> 8), uint8_t(f)}) &&
        command(modParams(*profile).bytes) &&
        packetParams(kMaxPayload) && setPacketRegisters() &&
        command({0x8f, 0, 0}) && command({0x93, 0x30}) && // TxDone -> XOSC
#ifdef FSK_LINK_LBT10
        startColdXosc(nullptr, initXosc) &&
#else
        command({0x80, 1}) && modeIs(3) &&
#endif
        command({0xc1}) && modeIs(4) && noDeviceErrors() && command({0x80, 0}) &&
#ifdef FSK_LINK_LBT10
        modeIs(2, true) &&
#endif
        clearIrq())) return false;
#ifdef FSK_LINK_LBT10
  radioState = RadioState::standbyRc;
#else
  radioState = RadioState::standby;
#endif
  return true;
}

bool wakeRadio() {
#ifdef FSK_LINK_TXDIAG
  if (activeTxDiag && radioState == RadioState::unknown) {
    txStage("radio_unconfigured");
    return false;
  }
#endif
  if (radioState == RadioState::unknown) return configureRadio();
  if (radioState != RadioState::sleep) return true;
  // BUSY is HIGH asleep. NSS must fall first; do not clock SPI for at least
  // 100 us (datasheet §8.2.2), and wait until BUSY falls before any command.
  const int64_t saveTime = nssWakeAt - esp_timer_get_time();
  if (saveTime > 0) delayMicroseconds(uint32_t(saveTime));
  digitalWrite(kNss, LOW);
  delayMicroseconds(150);
  const bool awake = FSK_TX_STEP("wake_busy", radioReady());
  digitalWrite(kNss, HIGH);
  delayMicroseconds(5);
  if (awake && FSK_TX_STEP("wake_status", modeIs(2)) &&
      FSK_TX_STEP("wake_packet_registers", setPacketRegisters())) {
#ifdef FSK_LINK_LBT10
    radioState = RadioState::standbyRc;
#else
    radioState = RadioState::standby;
#endif
    return true;
  }
#ifdef FSK_LINK_TXDIAG
  // Retain the first failed wake's evidence before any reset/reconfiguration.
  if (activeTxDiag) return false;
#endif
  return configureRadio();
}

bool standbyXosc(
#ifdef FSK_LINK_LBT10
    bool (*cancelled)() = nullptr, XoscTransition *diag = nullptr
#endif
    ) {
#ifdef FSK_LINK_LBT10
  if (!wakeRadio()) return false;
  if (radioState == RadioState::standbyRc) {
    radioState = RadioState::unknown;
    if (!startColdXosc(cancelled, diag)) return false;
  } else if (!FSK_TX_STEP("standby_xosc", command({0x80, 1})) ||
             !FSK_TX_STEP("standby_status", modeIs(3, true))) return false;
#else
  if (!wakeRadio() || !FSK_TX_STEP("standby_xosc", command({0x80, 1})) ||
      !FSK_TX_STEP("standby_status", modeIs(3))) return false;
#endif
  radioState = RadioState::standby;
  return true;
}

bool startRx() {
  if (!(standbyXosc() && packetParams(kMaxPayload) && mapIrq(kRxIrqs) &&
        clearIrq() && !gpio_get_level(kDio1))) return false;
  xSemaphoreTake(dioEvent, 0);
  if (!(command({0x82, 0xff, 0xff, 0xff}) && modeIs(5))) return false;
  radioState = RadioState::rx;
  return true;
}

#ifdef FSK_LINK_LBT10
void assess(LbtMeasurement &result, int64_t deadline, bool (*cancelled)(),
            uint32_t rxTimeoutTicks = 0xffffff) {
  auto &out = result.cca;
  // Semtech DS.SX1261-2.W.APP rev 2.2 (Dec 2024), §13.1.5: 0xffffff
  // holds continuous RX in the TX path. §13.5.4 tab. 13-82: at 117.3 kHz GFSK the first
  // RSSI is ready 102 us after BUSY falls; the averaging window is 8 us.
  if (cancelled()) { txStage("cca_cancelled"); return; }
  radioState = RadioState::unknown;
  if (!FSK_TX_STEP("cca_set_rx", command({0x82, uint8_t(rxTimeoutTicks >> 16),
                                        uint8_t(rxTimeoutTicks >> 8), uint8_t(rxTimeoutTicks)}))) return;
  radioState = RadioState::rx;
  delayMicroseconds(kCcaSettleUs);
  txStage("cca_rssi");
  lbt::Window window{out};
  while (esp_timer_get_time() < deadline && !cancelled()) {
    // Table 13-81: clock opcode, status, RSSI. No packet RSSI or CAD.
    const uint8_t request[] = {0x15, 0, 0};
    uint8_t reply[sizeof(request)];
    radio.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
    const int64_t start = esp_timer_get_time();
    const bool busy = digitalRead(kBusy);
    if (start >= deadline || busy) {
      radio.endTransaction();
      txStage(busy ? "cca_rssi_busy" : "cca_timeout");
      return;
    }
    digitalWrite(kNss, LOW);
    radio.transferBytes(request, reply, sizeof(request));
    digitalWrite(kNss, HIGH);
    const int64_t finished = esp_timer_get_time();
    radio.endTransaction();
    result.raw_status = reply[1];
    result.raw_rssi = reply[2];
    txStatusByte(0x15, reply[1]);
    // BUSY can assert up to 600 ns after NSS rises; don't accept a late
    // measurement, or an unexpected BUSY even if it would soon clear.
    delayMicroseconds(5);
    if (digitalRead(kBusy)) { txStage("cca_rssi_busy"); return; }
    if (finished >= deadline) { txStage("cca_timeout"); return; }
    if (finished - start > lbt::kMaxSampleGapUs) { txStage("cca_rssi_stale"); return; }
    // Measure freshness from opcode launch, before the value can be latched.
    if (!window.sample(start, finished, reply[1], reply[2])) {
      txStage(lbt::Window::validReading(reply[1], reply[2]) ? "cca_rssi_gap" : "cca_rssi_invalid");
      return;
    }
    if (out.decision != lbt::Decision::error) return;
  }
  txStage(cancelled() ? "cca_cancelled" : "cca_timeout");
}

bool commitLbtTx(const uint8_t (&request)[4], int64_t deadline, bool (*cancelled)(),
                 LbtTx &out) {
  // Rev. 2.2 Table 8-2 lists RX -> TX directly. FIFO, PA and DIO masks
  // were prepared before RX. No SPI setup commands or logging between
  // the last measurement and this single transaction.
  radio.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  portENTER_CRITICAL(&lbtCommitMux);
  const bool busy = digitalRead(kBusy), dio1 = gpio_get_level(kDio1);
  const bool ready = !busy && !dio1 && radioState == RadioState::rx;
  const bool stopped = cancelled();
  const int64_t now = esp_timer_get_time();
  if (lbt::permitsTx(out.cca, now, deadline, stopped, ready)) {
    out.set_tx_us = now; // NSS assertion/opcode commit, not BUSY release or TXDone
    digitalWrite(kNss, LOW);
    radio.writeBytes(request, sizeof(request));
    digitalWrite(kNss, HIGH);
  }
  portEXIT_CRITICAL(&lbtCommitMux);
  radio.endTransaction();
  if (!out.set_tx_us)
    txStage(stopped ? "cca_cancelled" : busy ? "cca_commit_busy" :
            dio1 ? "cca_commit_rx_irq" : !ready ? "cca_commit_mode" : "cca_commit_stale");
  return out.set_tx_us != 0;
}
#endif

uint8_t adxlRead(uint8_t reg) {
  SPI.beginTransaction(SPISettings(kAdxlSpiHz, MSBFIRST, SPI_MODE3));
  digitalWrite(kAdxlCs, LOW);
  SPI.transfer(reg | 0x80);
  const uint8_t value = SPI.transfer(0);
  digitalWrite(kAdxlCs, HIGH);
  SPI.endTransaction();
  return value;
}

void adxlWrite(uint8_t reg, uint8_t value) {
  SPI.beginTransaction(SPISettings(kAdxlSpiHz, MSBFIRST, SPI_MODE3));
  digitalWrite(kAdxlCs, LOW);
  SPI.transfer(reg);
  SPI.transfer(value);
  digitalWrite(kAdxlCs, HIGH);
  SPI.endTransaction();
}

void adxlPop(uint8_t *out) {
  SPI.beginTransaction(SPISettings(kAdxlSpiHz, MSBFIRST, SPI_MODE3));
  digitalWrite(kAdxlCs, LOW);
  SPI.transfer(0xf2); // read + multibyte + DATAX0; LSB first on each signed axis
  for (unsigned i = 0; i < kSampleBytes; ++i) out[i] = SPI.transfer(0);
  digitalWrite(kAdxlCs, HIGH);
  SPI.endTransaction();
  // ADXL345 rev. G / AN-1025: >=5 us from DATAZ1 to next FIFO read/status.
  delayMicroseconds(5);
}

bool probeSensor() {
  if (adxlRead(0x00) != 0xe5) return false;
  adxlWrite(kAdxlPower, 0);
  adxlWrite(kAdxlIntEnable, 0);
  adxlWrite(0x31, kAdxlFormat); // full resolution, +/-4 g, 4-wire, active high
  adxlWrite(0x2c, kAdxlRate800Hz);
  adxlWrite(kAdxlFifoCtl, 0);
  adxlWrite(kAdxlIntMap, 0);
  return adxlRead(0x31) == kAdxlFormat && adxlRead(0x2c) == kAdxlRate800Hz;
}

} // namespace

bool init(uint32_t rate, uint32_t hz
#ifdef FSK_LINK_LBT10
          , XoscTransition *initXosc
#endif
          ) {
  const Profile *requested = findProfile(rate);
  if (!requested || hz != kRfHz) return false;
#ifdef FSK_LINK_LBT10
  if (rate != 50000 || lbtFault) return false;
#endif
  if (!busesReady) {
    dioEvent = xSemaphoreCreateBinaryStatic(&dioStorage);
    adxlEvent = xSemaphoreCreateBinaryStatic(&adxlStorage);
    pinMode(kNss, OUTPUT);
    digitalWrite(kNss, HIGH);
    pinMode(kReset, OUTPUT);
    digitalWrite(kReset, HIGH);
    pinMode(kBusy, INPUT);
    pinMode(kDio1, INPUT);
    radio.begin(kSck, kMiso, kMosi, kNss);
    pinMode(kAdxlCs, OUTPUT);
    digitalWrite(kAdxlCs, HIGH);
    SPI.begin(kAdxlSck, kAdxlMiso, kAdxlMosi, kAdxlCs);
    pinMode(kAdxlInt, INPUT);
    attachInterrupt(kDio1, onRadioIrq, RISING);
    attachInterrupt(kAdxlInt, onAdxlIrq, RISING);
    busesReady = true;
  }
  sensorReady = probeSensor();
#ifdef FSK_LINK_LBT10
  if (profile == requested &&
      (radioState == RadioState::standby || radioState == RadioState::standbyRc)) return true;
  profile = requested;
  if (configureRadio(initXosc)) return true;
  lbtFault = true;
  return false;
#else
#ifndef FSK_LINK_TXDIAG
  if (profile == requested && radioState != RadioState::unknown) {
    if (wakeRadio() && command({0x80, 0}) && clearIrq()) {
      radioState = RadioState::standby;
      return true;
    }
  }
#endif
  // In txdiag every accepted RUN goes through configureRadio's chip reset.
  profile = requested;
  return configureRadio();
#endif
}

int bandwidth(uint32_t rate) {
  const auto *p = findProfile(rate);
  return p ? p->bwHz : 0;
}

int deviation(uint32_t rate) {
  const auto *p = findProfile(rate);
  return p ? p->deviationHz : 0;
}

uint32_t airtime(uint32_t rate, size_t bytes, bool guarded) {
  if (!findProfile(rate) || bytes > kMaxPayload) return 0;
  // Includes preamble, sync, variable-length byte, payload and CRC. Use the
  // programmed divider (not nominal rate), +100 ppm and both 200 us PA ramps.
  const uint64_t bits = kPreambleBits + kSyncBits + 8 * (1 + bytes + 2);
  const uint64_t denom = 32 * kXtalHz;
  const uint64_t scale = guarded ? 1000100ULL : 1000000ULL;
  return uint32_t((bits * brWord(rate) * scale + denom - 1) / denom) + (guarded ? 400 : 0);
}

#ifdef FSK_LINK_LBT10
void probeLbt(bool (*cancelled)(), LbtProbe &out) {
  out = {};
  out.stage = "probe_precondition";
  if (!cancelled || cancelled() || lbtFault) return;
  TxFailure probeDiag{};
  activeTxDiag = &probeDiag;
  txStage("probe_init");
  if (init(50000, kRfHz, &out.xosc)) {
    out.xosc = {};
    const ScopedIoDeadline budget(esp_timer_get_time() + lbt::kBudgetUs);
    // Force and verify STDBY_RC even if the previous RUN left XOSC warm.
    // Nothing here writes a TX FIFO, sets up PA, or calls the TX commit path.
    if (FSK_TX_STEP("probe_rc", command({0x80, 0}) && modeIs(2, true))) {
      radioState = RadioState::standbyRc;
      if (standbyXosc(cancelled, &out.xosc) &&
          FSK_TX_STEP("probe_packet_params", packetParams(wire::MAX_FRAME)) &&
          FSK_TX_STEP("probe_rx_buffer", command({0x8f, 0, kCcaRxBase})) &&
          FSK_TX_STEP("probe_map_irq", mapIrq(kCcaInhibitIrqs)) &&
          FSK_TX_STEP("probe_clear_irq", clearIrq())) {
        // A finite 75 ms RX also returns to standby if USB/host-side cleanup
        // fails; share the same settling and RSSI decision code as TX.
        constexpr uint32_t rxTicks = lbt::kBudgetUs * 64 / 1000;
        assess(out, lbtIoDeadline, cancelled, rxTicks);
      }
    } else {
      radioState = RadioState::unknown;
    }

    const bool measured = out.cca.decision != lbt::Decision::error;
    const char *failureStage = measured ? nullptr : probeDiag.stage;
    const ScopedIoDeadline cleanup(esp_timer_get_time() + 6 * lbt::kNormalBusyLimitUs + 1000);
    const bool restored = FSK_TX_STEP("probe_restore_rc", command({0x80, 0}) &&
                                      modeIs(2, true) && clearIrq());
    radioState = restored ? RadioState::standbyRc : RadioState::unknown;
    out.ok = measured && restored && !cancelled();
    out.stage = out.ok ? "probe_complete" : failureStage ? failureStage :
                !restored ? probeDiag.stage : "probe_cancelled";
    if (!restored) lbtFault = true;
  } else {
    out.stage = probeDiag.stage;
  }
  activeTxDiag = nullptr;
}

void txLbt(const uint8_t *data, size_t bytes, int64_t ccaDeadline, bool (*cancelled)(),
           Stats &stats, LbtTx &out) {
  constexpr bool light = false;
  out = {};
  retainedTxFailure = {};
  activeTxDiag = &retainedTxFailure;
  lbtIoDeadline = ccaDeadline;
  if (lbtFault || (radioState != RadioState::standby && radioState != RadioState::standbyRc) ||
      !profile || profile->bitrate != 50000 ||
      !data || bytes != wire::MAX_FRAME || !cancelled || cancelled() ||
      esp_timer_get_time() >= ccaDeadline) {
    txStage("cca_precondition");
    txFailurePins();
    out.cca.t_us = esp_timer_get_time();
    activeTxDiag = nullptr;
    lbtIoDeadline = 0;
    return;
  }
#else
bool tx(const uint8_t *data, size_t bytes, bool light, Stats &stats) {
#ifdef FSK_LINK_TXDIAG
  retainedTxFailure = {};
  activeTxDiag = &retainedTxFailure;
  if (!profile || !data || !bytes || bytes > kMaxPayload) {
    txStage("invalid_tx_input");
    txFailurePins();
    activeTxDiag = nullptr;
    return false;
  }
#else
  if (!profile || !data || !bytes || bytes > kMaxPayload) return false;
#endif
  const bool restoreRx = radioState == RadioState::rx;
#endif
  uint8_t frame[kMaxPayload + 2] = {0x0e, 0};
  for (size_t i = 0; i < bytes; ++i) frame[2 + i] = data[i];
  const uint32_t timeoutUs = airtime(profile->bitrate, bytes) + 32000;
  const uint32_t ticks = (timeoutUs * 64 + 999) / 1000; // 15.625 us per tick
  bool done = false;
  // PA setup and errata workarounds are repeated after sleep as needed.
#ifdef FSK_LINK_LBT10
  if (standbyXosc(cancelled) &&
#else
  if (standbyXosc() &&
#endif
      FSK_TX_STEP("check_device_errors_before_pa", noDeviceErrors()) &&
      FSK_TX_STEP("set_pa_config", command({0x95, 4, 7, 0, 1})) &&
      FSK_TX_STEP("pa_config_status", modeIs(3, true)) &&
      FSK_TX_STEP("set_tx_params", command(kTxParams)) &&
      FSK_TX_STEP("tx_params_status", modeIs(3, true)) &&
      FSK_TX_STEP("pa_clamp", setRegBits(0x08d8, 0x1e)) &&
      FSK_TX_STEP("tx_modulation", setRegBits(0x0889, 0x04)) &&
      FSK_TX_STEP("packet_params", packetParams(uint8_t(bytes))) &&
      FSK_TX_STEP("write_buffer", transfer(frame, bytes + 2)) &&
#ifdef FSK_LINK_LBT10
      FSK_TX_STEP("cca_rx_buffer", command({0x8f, 0, kCcaRxBase})) &&
      FSK_TX_STEP("map_irq", mapIrq(kTxIrqs | kCcaInhibitIrqs)) &&
#else
      FSK_TX_STEP("map_irq", mapIrq(kTxIrqs)) &&
#endif
      FSK_TX_STEP("clear_irq_before_tx", clearIrq()) &&
      FSK_TX_STEP("tx_preflight_status", modeIs(3, true)) &&
#ifdef FSK_LINK_TXDIAG
      FSK_TX_STEP("dio1_preflight_high", txDio1Low()) &&
#else
      !gpio_get_level(kDio1) &&
#endif
      FSK_TX_STEP("check_device_errors_before_tx", noDeviceErrors())) {
    xSemaphoreTake(dioEvent, 0);
#ifdef FSK_LINK_LBT10
    assess(out, ccaDeadline, cancelled);
    if (out.cca.decision == lbt::Decision::busy) {
      if (!FSK_TX_STEP("cca_busy_standby", standbyXosc())) out.cca.decision = lbt::Decision::error;
    } else if (out.cca.decision == lbt::Decision::clear &&
               (txStage("cca_commit"),
                commitLbtTx({0x83, uint8_t(ticks >> 16), uint8_t(ticks >> 8), uint8_t(ticks)},
                            ccaDeadline, cancelled, out))) {
      const int64_t deadline = out.set_tx_us + timeoutUs + 20000;
      lbtIoDeadline = deadline + lbt::kNormalBusyLimitUs;
      delayMicroseconds(5); // observe the command BUSY edge before waiting for IRQ
      txStage("set_tx_busy");
      const bool readyAfterTx = radioReady();
#else
    const int64_t deadline = esp_timer_get_time() + timeoutUs + 20000;
    if (FSK_TX_STEP("set_tx", command({0x83, uint8_t(ticks >> 16), uint8_t(ticks >> 8), uint8_t(ticks)}))) {
#endif
      // Read IRQ status even on a host timeout; only hardware TxDone counts.
#ifdef FSK_LINK_TXDIAG
      activeTxDiag->wait_high = waitHigh(kDio1, dioEvent, deadline, light, stats);
#else
      waitHigh(kDio1, dioEvent, deadline, light, stats);
#endif
      uint16_t flags;
#ifdef FSK_LINK_LBT10
      const int64_t irqAt = esp_timer_get_time();
      const bool seenIrq = FSK_TX_STEP("read_tx_irq", readWord(0x12, flags));
      const bool goodIrq = seenIrq && FSK_TX_STEP("clear_irq_after_tx", clearIrq()) &&
                           FSK_TX_STEP("check_device_errors_after_tx", noDeviceErrors()) &&
                           FSK_TX_STEP("tx_fallback_status", modeIs(3, true)) &&
                           FSK_TX_STEP("tx_irq_result", (flags & kTxDone) &&
                                                       !(flags & kCcaInhibitIrqs));
      done = readyAfterTx && activeTxDiag->wait_high == 1 && irqAt < deadline && goodIrq;
      if (done) {
        radioState = RadioState::standby;
        out.tx_done_us = irqAt;
      } else if (goodIrq) {
        txStage(readyAfterTx ? "tx_host_timeout" : "set_tx_busy");
      }
#else
      done = FSK_TX_STEP("read_tx_irq", readWord(0x12, flags)) &&
             FSK_TX_STEP("clear_irq_after_tx", clearIrq()) &&
             FSK_TX_STEP("check_device_errors_after_tx", noDeviceErrors()) &&
              FSK_TX_STEP("tx_irq_result", (flags & kTxDone) && !(flags & kTimeout));
#endif
    }
  }
#ifdef FSK_LINK_LBT10
  if (!out.set_tx_us && out.cca.decision == lbt::Decision::clear)
    out.cca.decision = lbt::Decision::error; // no fresh clear authorization at commit
  if (!out.cca.samples) out.cca.t_us = esp_timer_get_time();
  if ((!done && out.set_tx_us) || (out.cca.decision == lbt::Decision::error && !cancelled()))
    lbtFault = true; // no retry, reset or reconfiguration on hardware fault
  lbtIoDeadline = 0;
#endif
#ifdef FSK_LINK_TXDIAG
  if (done) retainedTxFailure = {};
  else txFailurePins(); // Last opportunity; recovery below can destroy all evidence.
  activeTxDiag = nullptr;
#endif
#ifndef FSK_LINK_LBT10
  if (!done) resetRadio(); // finite SetTx timeout plus hard abort on host-side failure
  if (restoreRx) listen();
  return done;
#endif
}

#ifdef FSK_LINK_TXDIAG
TxFailure lastTxFailure() { return retainedTxFailure; }
#endif
#undef FSK_TX_STEP

bool listen() {
  if (!profile) return false;
  if (radioState == RadioState::rx) return true;
  if (startRx()) return true;
  resetRadio();
  return false;
}

int receive(uint8_t *out, size_t cap, int16_t &rssi, bool light, Stats &stats,
            uint32_t wait_ms) {
  if (!out || !cap || !listen()) return -1;
  const int64_t deadline = esp_timer_get_time() + int64_t(wait_ms) * 1000;
  if (!waitHigh(kDio1, dioEvent, deadline, light, stats)) return 0;
  uint16_t flags;
  if (!readWord(0x12, flags) || !standbyXosc()) {
    resetRadio();
    listen();
    return -1;
  }
  // Freeze the shared radio data buffer while reading it; then return to
  // continuous RX on every IRQ result, including bad and oversized packets.
  int result = -1;
  int16_t packetRssi = 0;
  if (flags & kCrcErr) {
    result = -2;
  } else if (flags & kRxDone) {
    uint8_t info[2], metrics[3];
    if (readCommand(0x13, info, sizeof(info)) && info[0] && info[0] <= cap &&
        readCommand(0x14, metrics, sizeof(metrics)) && !(metrics[0] & 0x3c)) {
      const uint8_t rd[] = {0x1e, info[1], 0};
      if (transfer(rd, sizeof(rd), out, info[0])) {
        result = info[0];
        packetRssi = -int16_t((unsigned(metrics[2]) + 1) / 2); // GFSK RssiAvg
      }
    }
  } else if (flags & kTimeout) {
    result = 0;
  }
  if (!listen()) return -1;
  if (result > 0) rssi = packetRssi;
  return result;
}

bool capture(uint8_t *xyz9600, bool light, Stats &stats) {
  if (!sensorReady || !xyz9600) return false;
  adxlWrite(kAdxlPower, 0);
  adxlWrite(kAdxlIntEnable, 0);
  adxlWrite(kAdxlFifoCtl, 0); // BYPASS resets the FIFO before every capture
  uint8_t stale[kSampleBytes];
  adxlPop(stale); // clear unread data/overrun left by the former capture
  adxlWrite(kAdxlFifoCtl, 0x80 | kFifoWatermark);
  adxlRead(kAdxlIntSource);
  adxlEdgeUs = 0;
  xSemaphoreTake(adxlEvent, 0);
  adxlWrite(kAdxlIntEnable, kWatermark | kOverrun);
  int64_t below = esp_timer_get_time();
  adxlWrite(kAdxlPower, 8);
  const int64_t deadline = below + kCaptureTimeoutUs;
  unsigned captured = 0;
  bool ok = true;
  while (captured < kSamples) {
    const int64_t now = esp_timer_get_time();
    if (now >= deadline) { ok = false; break; }
    if (!gpio_get_level(kAdxlInt)) below = now;
    const int64_t fifoDeadline = now + kFifoTimeoutUs;
    const bool signalled = waitHigh(kAdxlInt, adxlEvent,
                                    fifoDeadline < deadline ? fifoDeadline : deadline,
                                    light, stats);
    const int64_t service = esp_timer_get_time();
    const uint32_t edge = adxlEdgeUs;
    const uint8_t source = adxlRead(kAdxlIntSource);
    const unsigned pending = adxlRead(kAdxlFifoStatus) & 0x3f;
    if (signalled) {
      // During manual light sleep the GPIO ISR can run only after wake (and
      // is temporarily disabled), so bound the latency by the last LOW poll.
      const uint32_t bound = uint32_t(service - below);
      const uint32_t fromEdge = uint32_t(service) - edge;
      const uint32_t latency = !light && edge && fromEdge <= bound ? fromEdge : bound;
      if (latency > stats.max_service_us) stats.max_service_us = latency;
    }
    if ((source & kOverrun) || pending >= kFifoDepth) {
      ++stats.fifo_overruns;
      ok = false;
      break;
    }
    if (!signalled || service >= deadline || pending < kFifoWatermark) {
      ok = false;
      break;
    }
    const unsigned take = pending < kSamples - captured ? pending : kSamples - captured;
    for (unsigned i = 0; i < take; ++i) {
      // An overrun is cleared by popping, so check before each pop as well.
      if (adxlRead(kAdxlIntSource) & kOverrun) {
        ++stats.fifo_overruns;
        ok = false;
        break;
      }
      adxlPop(xyz9600 + kSampleBytes * captured++);
      const int64_t checked = esp_timer_get_time();
      if (!gpio_get_level(kAdxlInt)) below = checked;
    }
    if (!ok) break;
  }
  adxlWrite(kAdxlPower, 0);
  adxlWrite(kAdxlIntEnable, 0);
  adxlWrite(kAdxlFifoCtl, 0);
  return ok && captured == kSamples;
}

void idle() {
#ifdef FSK_LINK_LBT10
  // Never recover by resetting a possibly faulted radio. SX1262's finite
  // SetTx timeout remains the safety net if BUSY prevents SetStandby.
  if (!profile || radioState == RadioState::standby || radioState == RadioState::standbyRc) return;
  lbtIoDeadline = esp_timer_get_time() + 3000;
  if (command({0x80, 1}) && modeIs(3, true)) radioState = RadioState::standby;
  else lbtFault = true;
  lbtIoDeadline = 0;
#else
  if (!profile || radioState == RadioState::sleep) return;
  const uint8_t sleep[] = {0x84, 0x04}; // warm start, no radio RTC wake
  if (wakeRadio() && command({0x80, 0}) && clearIrq() &&
      transfer(sleep, sizeof(sleep), nullptr, 0, true)) {
    // Let SetSleep save the active modem's registers before a possible wake.
    nssWakeAt = esp_timer_get_time() + 600;
    radioState = RadioState::sleep;
  } else {
    resetRadio();
  }
#endif
}

void pause(uint32_t ms, bool light, Stats &stats) {
  const int64_t deadline = esp_timer_get_time() + int64_t(ms) * 1000;
  for (;;) {
    const int64_t left = deadline - esp_timer_get_time();
    if (left <= 0) return;
    if (!light || !lightSleep(left, nullptr, stats)) vTaskDelay(blockTicks(left));
  }
}

} // namespace hw
