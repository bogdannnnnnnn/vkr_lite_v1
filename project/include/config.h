#pragma once
#include <Arduino.h>
namespace cfg {
// ADXL345 wiring revised 2026-10-23; raw-LoRa link requires explicit configuration.
constexpr int CS = 4, MOSI = 7, SCLK = 15, MISO = 6, INT1 = 5,
              SETUP_BUTTON = 0;
constexpr uint32_t SPI_HZ = 2000000, BAUD = 115200;
constexpr uint16_t ODR = 800;
constexpr float G_PER_LSB = .0039f;
constexpr uint8_t DATA_FORMAT = 0x09, WATERMARK = 8;
constexpr const char *FIRMWARE = "3.0.7";
constexpr const char *BLE_SERVICE = "8a100001-16a0-4abc-8000-098765432100";
constexpr const char *BLE_DATA = "8a100002-16a0-4abc-8000-098765432100";
constexpr const char *BLE_COMMAND = "8a100003-16a0-4abc-8000-098765432100";
} // namespace cfg
