#pragma once
#include <ArduinoJson.h>
// Persistent raw-LoRa summaries with authenticated acknowledgements; no LoRaWAN.
// Disabled by default. Explicit diagnostics share the radio and airtime budget.
void loraBegin();
void fillLoraStatus(JsonObject out, bool compact = true);
void loraStatusCommand();
void loraConfigCommand(JsonObjectConst request);
void loraSendCommand();
void loraSetKey(JsonObjectConst request);
void loraProbe();   // SPI only, no TCXO or RF configuration.
void loraRxProbe(); // Bounded receive/oscillator/PLL/IRQ check; no transmission.
void loraTestTx();  // After RX checks, three 0 dBm test packets; no LoRaWAN.
