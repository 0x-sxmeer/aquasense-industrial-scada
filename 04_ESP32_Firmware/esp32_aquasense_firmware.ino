// AquaSense Industrial SCADA v4.0 -- ESP32-S3 Edge Telemetry & PLC Firmware
// Target Hardware: ESP32-S3-WROOM-1 (IP66 Solar Field Enclosure)
// Target Arduino Core: arduino-esp32 v2.x (ESP-IDF 4.4) and v3.x (ESP-IDF 5.x)
//                      via ESP_ARDUINO_VERSION_MAJOR >= 3 preprocessor guards
// Bus / Protocols: RS-485 Modbus RTU (9600 8N1, ADM2483 2.5 kVrms), OneWire DS18B20,
//                  Dedicated SPI SD Card (SCK=39, MISO=40, MOSI=41, CS=14),
//                  HTTP REST + CORS, CPCB OCEMS Direct JSON, Eclipse Sparkplug B MQTT

#ifndef ARDUINO_MOCK
#include <Arduino.h>
#include <SPI.h>
#include <WiFi.h>
#include <WebServer.h>
#include <PubSubClient.h>
#include <LittleFS.h>
#include <SD.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <esp_task_wdt.h>
#endif

#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>

#include "aquasense_firmware_core.h"

// ============================================================================
// SAFE ESP32-S3 PIN DEFINITIONS (ZERO OVERLAP)
// Reserved GPIOs avoided: 19-20 (USB D-/D+) and 26-37 (Flash / Octal PSRAM)
// Dedicated SPI pins (39-41 + CS 14) avoid default SPI GPIO 10-13 actuator clash
// ============================================================================
constexpr uint8_t PIN_RS485_DE_RE     = 4U;
constexpr uint8_t PIN_DS18B20         = 5U;
constexpr uint8_t PIN_TAMPER_REED     = 6U;
constexpr uint8_t PIN_EXT_WDT         = 7U;
constexpr uint8_t PIN_ACT_VALVE_XV101 = 10U;
constexpr uint8_t PIN_ACT_DOSING_PWM  = 11U;
constexpr uint8_t PIN_ACT_BLOWER_PWM  = 12U;
constexpr uint8_t PIN_ACT_WIPER_RELAY = 13U;
constexpr uint8_t PIN_SD_CS           = 14U;
constexpr uint8_t PIN_SD_SCK          = 39U;
constexpr uint8_t PIN_SD_MISO         = 40U;
constexpr uint8_t PIN_SD_MOSI         = 41U;
constexpr uint8_t PIN_STATUS_LED      = 15U;
constexpr uint8_t PIN_PH_ADC_FALLBACK = 9U;
constexpr int8_t  PIN_RS485_TX        = 17;
constexpr int8_t  PIN_RS485_RX        = 18;

// PWM channels for P-201 coagulant dosing pump and B-301 aeration blower
constexpr uint8_t LEDC_CH_DOSING = 0U;
constexpr uint8_t LEDC_CH_BLOWER = 1U;
constexpr double  LEDC_FREQ_HZ   = 5000.0;
constexpr uint8_t LEDC_RES_BITS  = 8U;

// Watchdog, Tamper, and Telemetry Timing
constexpr uint32_t WDT_TIMEOUT_SEC        = 8U;      // > 5s required by spec
constexpr uint64_t TAMPER_DEBOUNCE_MS     = 50ULL;   // 50 ms reed-switch debounce
constexpr uint64_t TELEMETRY_INTERVAL_MS     = 1500ULL; // 1.5 s SCADA cycle
constexpr uint64_t MODBUS_RX_TIMEOUT_MS      = 120ULL;
constexpr uint32_t MQTT_RECONNECT_INTERVAL_MS = 5000U;
constexpr uint64_t BASE_EPOCH_SEC            = 1796065200ULL;

// Modbus RTU Slave & Register Map (Function Code 0x03 Read Holding Registers)
struct ModbusChannelMap {
  aquasense::ParamId param;
  uint8_t slaveAddr;
  uint16_t regAddr;
};

inline const std::array<ModbusChannelMap, aquasense::PARAM_COUNT>& getModbusMap() {
  static const std::array<ModbusChannelMap, aquasense::PARAM_COUNT> kMap = {{
      {aquasense::PARAM_PH,   1U, 0x0000U},
      {aquasense::PARAM_TEMP, 2U, 0x0000U},
      {aquasense::PARAM_TUR,  3U, 0x0000U},
      {aquasense::PARAM_TDS,  4U, 0x0000U},
      {aquasense::PARAM_DO,   5U, 0x0000U},
      {aquasense::PARAM_ORP,  6U, 0x0000U},
      {aquasense::PARAM_CHL,  7U, 0x0000U},
      {aquasense::PARAM_FLOW, 8U, 0x0000U}
  }};
  return kMap;
}

// Network & MQTT Configuration (Eclipse Sparkplug B v1.0 namespace: spBv1.0)
constexpr const char* WIFI_SSID            = "AquaSense_Industrial_LAN";
constexpr const char* WIFI_PASS            = "AquaSense_SCADA_v4";
constexpr const char* MQTT_BROKER_HOST     = "mqtt.aquasense.local";
constexpr uint16_t    MQTT_BROKER_PORT     = 1883U;
constexpr const char* SPARKPLUG_NAMESPACE  = "spBv1.0";
constexpr const char* QUEUE_STORAGE_PATH   = "/queue.bin";

// ============================================================================
// EXPLICIT FORWARD DECLARATIONS (Required for standard C++17 & arduino-builder)
// ============================================================================
void IRAM_ATTR handleTamperIsr();
bool pollModbusChannel(aquasense::ParamId id,
                       uint8_t slaveAddr,
                       uint16_t regAddr,
                       double& outVal);
bool readDs18b20Temperature(double& outTempC);
double calibratePhFromAdcVoltage(double adcVoltage);
void readAllSensors(std::array<double, aquasense::PARAM_COUNT>& outSensors);
void applyHardwareActuators(const aquasense::PlcState& plc);
void persistQueueToStorage();
void loadQueueFromStorage();
void sendCorsHeaders();
void handleHttpData();
void handleHttpControl();
void handleHttpControlOptions();
void handleHttpOcems();
void handleHttpSparkplug();
void handleHttpHealth();
void ensureMqttConnected(uint64_t nowMs);
void publishTelemetryMqtt();
void serviceWatchdog();
void serviceTamperDebounce(uint64_t nowMs);
uint64_t syncMonotonicMs64();
void setup();
void loop();

// ============================================================================
// GLOBAL FIRMWARE INSTANCES & STATE
// ============================================================================
HardwareSerial rs485Serial(1);
OneWire oneWireBus(PIN_DS18B20);
DallasTemperature ds18b20(&oneWireBus);
WiFiClient wifiClient;
PubSubClient g_mqtt(wifiClient);
WebServer g_server(80);

aquasense::FirmwareNode g_node("UP_GN_AQUASENSE_01", "NODE-04", 3);
std::array<double, aquasense::PARAM_COUNT> g_lastValidRaw{{
    7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0
}};

// 2-Point pH calibration constants (buffers pH 7.00 and pH 4.01)
double g_phCalV7  = 1.650;
double g_phCalV2  = 1.825;
double g_phCalPh2 = 4.01;

// ISR & Debounce state
volatile bool g_tamperEdgeFlag = false;
volatile uint32_t g_tamperIsrMs = 0U;
bool g_tamperPending = false;
uint32_t g_tamperDebounceStartMs32 = 0U;

// Watchdog, WiFi Transition & Scheduling state (32-bit millis rollover safe)
bool g_extWdtLevel = false;
bool g_firstLoopDone = false;
bool g_prevWifiConnected = true;
bool g_mqttRetryBackoff = false;
uint32_t g_lastMqttAttemptMs32 = 0U;
uint32_t g_prevMillis32 = 0U;
uint64_t g_monotonicMs64 = 0ULL;
uint32_t g_lastTelemetryMs32 = 0U;
uint32_t g_modbusFramesTotal = 0U;
uint32_t g_modbusCrcErrors = 0U;
bool g_littleFsReady = false;
bool g_sdReady = false;

// ============================================================================
// INTERRUPT SERVICE ROUTINE (Reed-Switch Tamper)
// ============================================================================
void IRAM_ATTR handleTamperIsr() {
  g_tamperEdgeFlag = true;
  g_tamperIsrMs = static_cast<uint32_t>(millis());
}

// ============================================================================
// HARDWARE BUS ACQUISITION (RS-485 MODBUS RTU + DS18B20)
// ============================================================================
bool pollModbusChannel(aquasense::ParamId id,
                       uint8_t slaveAddr,
                       uint16_t regAddr,
                       double& outVal) {
  std::array<uint8_t, 8> req{};
  aquasense::SignalConditioner::buildModbusReadHolding(slaveAddr, regAddr, 1U, req);

  // Flush stale RX bytes before transmitting request
  while (rs485Serial.available() > 0) {
    (void)rs485Serial.read();
  }

  // Half-duplex RS-485 DE/RE TX enable -> transmit -> wait flush -> RX mode
  digitalWrite(PIN_RS485_DE_RE, HIGH);
  delayMicroseconds(50U);
  rs485Serial.write(req.data(), req.size());
  rs485Serial.flush();
  delayMicroseconds(50U);
  digitalWrite(PIN_RS485_DE_RE, LOW);

  std::vector<uint8_t> rxFrame;
  rxFrame.reserve(16U);
  uint32_t waitStart32 = static_cast<uint32_t>(millis());
  while ((static_cast<uint32_t>(millis()) - waitStart32) <
         static_cast<uint32_t>(MODBUS_RX_TIMEOUT_MS)) {
    while (rs485Serial.available() > 0) {
      int b = rs485Serial.read();
      if (b >= 0) {
        rxFrame.push_back(static_cast<uint8_t>(b));
      }
    }
    if (rxFrame.size() >= 7U) {
      break;
    }
    delay(1U);
  }

  ++g_modbusFramesTotal;
  if (rxFrame.empty()) {
    ++g_modbusCrcErrors;
    return false;
  }

  std::vector<uint16_t> regs;
  if (!aquasense::SignalConditioner::parseModbusReadHoldingResponse(
          rxFrame.data(), rxFrame.size(), slaveAddr, 1U, regs, g_modbusCrcErrors)) {
    return false;
  }
  if (regs.empty()) {
    return false;
  }

  outVal = aquasense::SignalConditioner::decodeProbeRegister(id, regs[0]);
  return true;
}

bool readDs18b20Temperature(double& outTempC) {
  ds18b20.requestTemperatures();
  double t = ds18b20.getTempCByIndex(0U);
  // Reject DS18B20 sentinel values: -127.0 (disconnected) and 85.0 (power-on reset)
  if (!std::isfinite(t) || std::fabs(t - (-127.0)) < 0.01 ||
      std::fabs(t - 85.0) < 0.01 || t < -55.0 || t > 125.0) {
    return false;
  }
  outTempC = t;
  return true;
}

double calibratePhFromAdcVoltage(double adcVoltage) {
  return aquasense::SignalConditioner::calibratePh2Point(
      adcVoltage,
      g_phCalV7,
      7.00,
      g_phCalV2,
      g_phCalPh2,
      g_lastValidRaw[aquasense::PARAM_PH]);
}

void readAllSensors(std::array<double, aquasense::PARAM_COUNT>& outSensors) {
  // RS-485 smart probes supply calibrated engineering values; if pH RS-485 drops, fall back to 2-pt ADC probe
  const auto& busMap = getModbusMap();
  bool phModbusOk = false;
  for (size_t i = 0; i < aquasense::PARAM_COUNT; ++i) {
    double val = g_lastValidRaw[i];
    bool ok = pollModbusChannel(busMap[i].param, busMap[i].slaveAddr, busMap[i].regAddr, val);
    if (ok) {
      g_lastValidRaw[i] = val;
      if (busMap[i].param == aquasense::PARAM_PH) {
        phModbusOk = true;
      }
    }
    outSensors[i] = g_lastValidRaw[i];
  }

  if (!phModbusOk) {
    uint32_t mv = analogReadMilliVolts(PIN_PH_ADC_FALLBACK);
    if (mv >= 500U && mv <= 3100U) {
      double adcPh = calibratePhFromAdcVoltage(static_cast<double>(mv) / 1000.0);
      if (std::isfinite(adcPh) && adcPh >= 0.0 && adcPh <= 14.0) {
        g_lastValidRaw[aquasense::PARAM_PH] = adcPh;
        outSensors[aquasense::PARAM_PH] = adcPh;
      }
    }
  }

  // Prefer DS18B20 OneWire temperature when valid (rejecting -127 / 85 sentinels)
  double dsTemp = 0.0;
  if (readDs18b20Temperature(dsTemp)) {
    g_lastValidRaw[aquasense::PARAM_TEMP] = dsTemp;
    outSensors[aquasense::PARAM_TEMP] = dsTemp;
  }

  // Apply 25 degC temperature compensation to TDS channel
  outSensors[aquasense::PARAM_TDS] = aquasense::SignalConditioner::compensateTds25C(
      outSensors[aquasense::PARAM_TDS], outSensors[aquasense::PARAM_TEMP]);

  g_node.setCrcStats(g_modbusFramesTotal, g_modbusCrcErrors);
}

// ============================================================================
// ACTUATOR OUTPUTS & NON-VOLATILE PERSISTENCE
// ============================================================================
void applyHardwareActuators(const aquasense::PlcState& plc) {
  digitalWrite(PIN_ACT_VALVE_XV101, plc.valveDiverted ? HIGH : LOW);
  digitalWrite(PIN_ACT_WIPER_RELAY, plc.wiperActive ? HIGH : LOW);

  int safeDose = plc.dryRunTripped ? 0 : plc.dosingPct;
  int safeBlow = plc.dryRunTripped ? 0 : plc.blowerPct;
  uint32_t doseDuty = static_cast<uint32_t>((safeDose * 255) / 100);
  uint32_t blowDuty = static_cast<uint32_t>((safeBlow * 255) / 100);
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)ledcWrite(PIN_ACT_DOSING_PWM, doseDuty);
  (void)ledcWrite(PIN_ACT_BLOWER_PWM, blowDuty);
#else
  ledcWrite(LEDC_CH_DOSING, doseDuty);
  ledcWrite(LEDC_CH_BLOWER, blowDuty);
#endif
}

void persistQueueToStorage() {
  std::vector<uint8_t> bytes;
  g_node.queue().serializeBinary(bytes);

  if (g_littleFsReady) {
    auto f = LittleFS.open(QUEUE_STORAGE_PATH, FILE_WRITE);
    if (f) {
      f.write(bytes.data(), bytes.size());
      f.close();
    }
  }
  if (g_sdReady) {
    auto f = SD.open(QUEUE_STORAGE_PATH, FILE_WRITE);
    if (f) {
      f.write(bytes.data(), bytes.size());
      f.close();
    }
  }
}

void loadQueueFromStorage() {
  constexpr size_t kMaxQueueFileBytes = 65536U;
  std::vector<uint8_t> bytes;
  if (g_littleFsReady && LittleFS.exists(QUEUE_STORAGE_PATH)) {
    auto f = LittleFS.open(QUEUE_STORAGE_PATH, FILE_READ);
    if (f) {
      size_t sz = f.size();
      size_t n = 0U;
      if (sz > 0U && sz <= kMaxQueueFileBytes) {
        bytes.resize(sz);
        n = f.read(bytes.data(), bytes.size());
      }
      f.close();
      if (n > 0U && n == bytes.size()) {
        if (g_node.queue().deserializeBinary(bytes.data(), bytes.size())) {
          return;
        }
      }
    }
  }
  if (g_sdReady && SD.exists(QUEUE_STORAGE_PATH)) {
    auto f = SD.open(QUEUE_STORAGE_PATH, FILE_READ);
    if (f) {
      size_t sz = f.size();
      size_t n = 0U;
      if (sz > 0U && sz <= kMaxQueueFileBytes) {
        bytes.resize(sz);
        n = f.read(bytes.data(), bytes.size());
      }
      f.close();
      if (n > 0U && n == bytes.size()) {
        (void)g_node.queue().deserializeBinary(bytes.data(), bytes.size());
      }
    }
  }
}

// ============================================================================
// HTTP REST SERVER HANDLERS (CORS * ENABLED)
// ============================================================================
void sendCorsHeaders() {
  g_server.sendHeader("Access-Control-Allow-Origin", "*");
  g_server.sendHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  g_server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
}

void handleHttpData() {
  sendCorsHeaders();
  std::string json = g_node.buildDataJson();
  g_server.send(200, "application/json", String(json.c_str()));
}

void handleHttpControl() {
  sendCorsHeaders();
  String plainArg = g_server.hasArg("plain") ? g_server.arg("plain") : String("");
  std::string body(plainArg.c_str());
  int statusCode = 400;
  std::string resp = g_node.handleControlJson(body, syncMonotonicMs64(), statusCode);
  if (statusCode == 200) {
    applyHardwareActuators(g_node.plc());
  }
  g_server.send(statusCode, "application/json", String(resp.c_str()));
}

void handleHttpControlOptions() {
  sendCorsHeaders();
  g_server.send(204, "text/plain", "");
}

void handleHttpOcems() {
  sendCorsHeaders();
  std::string json = g_node.buildOcemsJson();
  g_server.send(200, "application/json", String(json.c_str()));
}

void handleHttpSparkplug() {
  sendCorsHeaders();
  std::string json = g_node.buildSparkplugDdataJson();
  g_server.send(200, "application/json", String(json.c_str()));
}

void handleHttpHealth() {
  sendCorsHeaders();
  char buf[256];
  std::snprintf(
      buf, sizeof(buf),
      "{\"status\":\"ok\",\"version\":\"4.0\",\"wdtBeat\":%u,"
      "\"modbusFrames\":%u,\"crcErrors\":%u,\"sdQueueLen\":%u,\"capturePct\":%.2f}",
      static_cast<unsigned int>(g_node.plc().wdtBeat),
      static_cast<unsigned int>(g_modbusFramesTotal),
      static_cast<unsigned int>(g_modbusCrcErrors),
      static_cast<unsigned int>(g_node.queue().size()),
      g_node.queue().capturePct());
  g_server.send(200, "application/json", String(buf));
}

// ============================================================================
// ECLIPSE SPARKPLUG B MQTT (NDEATH LWT + NBIRTH + DDATA)
// ============================================================================
void ensureMqttConnected(uint64_t nowMs) {
  if (WiFi.status() != WL_CONNECTED || !g_node.isWanOnline()) {
    return;
  }
  if (g_mqtt.connected()) {
    g_mqttRetryBackoff = false;
    return;
  }
  uint32_t now32 = static_cast<uint32_t>(nowMs);
  if (g_mqttRetryBackoff && (now32 - g_lastMqttAttemptMs32) < MQTT_RECONNECT_INTERVAL_MS) {
    return;
  }
  g_lastMqttAttemptMs32 = now32;

  std::string lwtPayload = g_node.buildSparkplugDeathJson();
  (void)SPARKPLUG_NAMESPACE;
  bool ok = g_mqtt.connect(
      "ESP32S3_GN01",
      aquasense::FirmwareNode::sparkplugDeathTopic(),
      1U,
      true,
      lwtPayload.c_str());

  if (ok) {
    g_mqttRetryBackoff = false;
    std::string birthPayload = g_node.buildSparkplugBirthJson();
    if (g_mqtt.publish(aquasense::FirmwareNode::sparkplugBirthTopic(),
                       birthPayload.c_str(), false)) {
      g_node.resetSparkplugSeq(1U);
    }
  } else {
    g_mqttRetryBackoff = true;
  }
}

void publishTelemetryMqtt() {
  if (WiFi.status() != WL_CONNECTED || !g_node.isWanOnline() ||
      !g_mqtt.connected() || g_node.queue().size() > 0U) {
    return;
  }
  std::string ddata = g_node.buildSparkplugDdataJson();
  if (g_mqtt.publish(aquasense::FirmwareNode::sparkplugDdataTopic(),
                     ddata.c_str(), false)) {
    g_node.advanceSparkplugSeq();
  }
}

// ============================================================================
// WATCHDOG & TAMPER DEBOUNCE SERVICES
// ============================================================================
void serviceWatchdog() {
  g_extWdtLevel = !g_extWdtLevel;
  digitalWrite(PIN_EXT_WDT, g_extWdtLevel ? HIGH : LOW);
  (void)esp_task_wdt_reset();
}

void serviceTamperDebounce(uint64_t nowMs) {
  if (g_tamperEdgeFlag) {
    g_tamperEdgeFlag = false;
    g_tamperPending = true;
    g_tamperDebounceStartMs32 = g_tamperIsrMs;
  }
  uint32_t now32 = static_cast<uint32_t>(nowMs);
  if (g_tamperPending &&
      (now32 - g_tamperDebounceStartMs32) >= static_cast<uint32_t>(TAMPER_DEBOUNCE_MS)) {
    g_tamperPending = false;
    bool doorOpen = (digitalRead(PIN_TAMPER_REED) == HIGH);
    g_node.setTamperBreached(doorOpen);
  }
}

// ============================================================================
// ARDUINO SETUP & MAIN CONTROL LOOP
// ============================================================================
void setup() {
  Serial.begin(115200UL);

  pinMode(PIN_RS485_DE_RE, OUTPUT);
  digitalWrite(PIN_RS485_DE_RE, LOW);

  pinMode(PIN_TAMPER_REED, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_TAMPER_REED), handleTamperIsr, CHANGE);

  pinMode(PIN_EXT_WDT, OUTPUT);
  digitalWrite(PIN_EXT_WDT, LOW);

  pinMode(PIN_ACT_VALVE_XV101, OUTPUT);
  digitalWrite(PIN_ACT_VALVE_XV101, LOW);

  pinMode(PIN_ACT_WIPER_RELAY, OUTPUT);
  digitalWrite(PIN_ACT_WIPER_RELAY, LOW);

  pinMode(PIN_STATUS_LED, OUTPUT);
  digitalWrite(PIN_STATUS_LED, HIGH);

  pinMode(PIN_PH_ADC_FALLBACK, INPUT);

#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)ledcAttach(PIN_ACT_DOSING_PWM, static_cast<uint32_t>(LEDC_FREQ_HZ), LEDC_RES_BITS);
  (void)ledcWrite(PIN_ACT_DOSING_PWM, 0U);

  (void)ledcAttach(PIN_ACT_BLOWER_PWM, static_cast<uint32_t>(LEDC_FREQ_HZ), LEDC_RES_BITS);
  (void)ledcWrite(PIN_ACT_BLOWER_PWM, 0U);
#else
  ledcSetup(LEDC_CH_DOSING, LEDC_FREQ_HZ, LEDC_RES_BITS);
  ledcAttachPin(PIN_ACT_DOSING_PWM, LEDC_CH_DOSING);
  ledcWrite(LEDC_CH_DOSING, 0U);

  ledcSetup(LEDC_CH_BLOWER, LEDC_FREQ_HZ, LEDC_RES_BITS);
  ledcAttachPin(PIN_ACT_BLOWER_PWM, LEDC_CH_BLOWER);
  ledcWrite(LEDC_CH_BLOWER, 0U);
#endif

  rs485Serial.begin(9600UL, SERIAL_8N1, PIN_RS485_RX, PIN_RS485_TX);
  ds18b20.begin();
  ds18b20.setResolution(12U);

  SPI.begin(PIN_SD_SCK, PIN_SD_MISO, PIN_SD_MOSI, PIN_SD_CS);
  g_littleFsReady = LittleFS.begin(true);
  g_sdReady = SD.begin(PIN_SD_CS, SPI);
  loadQueueFromStorage();

  // Initialize hardware & task watchdogs (>5s timeout)
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  esp_task_wdt_config_t twdtConfig{};
  twdtConfig.timeout_ms = WDT_TIMEOUT_SEC * 1000U;
  twdtConfig.idle_core_mask = 0U;
  twdtConfig.trigger_panic = true;
  if (esp_task_wdt_init(&twdtConfig) == ESP_ERR_INVALID_STATE) {
    (void)esp_task_wdt_reconfigure(&twdtConfig);
  }
  (void)esp_task_wdt_add(nullptr);
#else
  (void)esp_task_wdt_init(WDT_TIMEOUT_SEC, true);
  (void)esp_task_wdt_add(nullptr);
#endif

  // Sync initial tamper switch state
  g_node.setTamperBreached(digitalRead(PIN_TAMPER_REED) == HIGH);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  bool initialWifiConnected = (WiFi.status() == WL_CONNECTED);
  g_prevWifiConnected = initialWifiConnected;
  g_node.setWanOnlineState(initialWifiConnected);

  g_prevMillis32 = static_cast<uint32_t>(millis());
  g_monotonicMs64 = static_cast<uint64_t>(g_prevMillis32);
  g_mqttRetryBackoff = false;
  g_lastMqttAttemptMs32 = 0U;

  g_mqtt.setServer(MQTT_BROKER_HOST, MQTT_BROKER_PORT);
  g_mqtt.setBufferSize(2048U);
  ensureMqttConnected(g_monotonicMs64);

  g_server.on("/data", HTTP_GET, handleHttpData);
  g_server.on("/control", HTTP_POST, handleHttpControl);
  g_server.on("/control", HTTP_OPTIONS, handleHttpControlOptions);
  g_server.on("/ocems", HTTP_GET, handleHttpOcems);
  g_server.on("/sparkplug", HTTP_GET, handleHttpSparkplug);
  g_server.on("/health", HTTP_GET, handleHttpHealth);
  g_server.begin();

  g_firstLoopDone = false;
  g_lastTelemetryMs32 = 0U;
}

uint64_t syncMonotonicMs64() {
  uint32_t now32 = static_cast<uint32_t>(millis());
  uint32_t elapsedStep32 = now32 - g_prevMillis32;
  g_prevMillis32 = now32;
  g_monotonicMs64 += static_cast<uint64_t>(elapsedStep32);
  return g_monotonicMs64;
}

void loop() {
  uint64_t nowMs = syncMonotonicMs64();
  uint32_t now32 = static_cast<uint32_t>(nowMs);

  serviceWatchdog();
  serviceTamperDebounce(nowMs);

  // Wall-clock 5s optical wiper update runs independently of telemetry cycle
  if (g_node.plcController().updateWiper(nowMs)) {
    applyHardwareActuators(g_node.plc());
  }

  g_server.handleClient();

  // Track WiFi.status() transitions to engage/drain LittleFS & SD Store-and-Forward
  bool wifiConnected = (WiFi.status() == WL_CONNECTED);
  bool queueNeedsPersist = false;
  if (g_prevWifiConnected && !wifiConnected) {
    g_node.setWanOnlineState(false);
    g_mqtt.disconnect();
    g_mqttRetryBackoff = false;
    queueNeedsPersist = true;
  } else if (!g_prevWifiConnected && wifiConnected) {
    g_node.setWanOnlineState(true);
    g_mqttRetryBackoff = false;
  }
  g_prevWifiConnected = wifiConnected;

  if (wifiConnected && g_node.isWanOnline()) {
    ensureMqttConnected(nowMs);
    if (g_mqtt.connected() && g_node.queue().size() > 0U) {
      aquasense::BufferedRecord rec;
      while (g_mqtt.connected() && g_node.queue().peekOldest(rec)) {
        std::string replayPayload =
            g_node.buildSparkplugDdataFromRecord(rec, g_node.sparkplugSeq());
        if (!g_mqtt.publish(aquasense::FirmwareNode::sparkplugDdataTopic(),
                            replayPayload.c_str(), false)) {
          break;
        }
        (void)g_node.queue().commitOldestDelivered();
        g_node.advanceSparkplugSeq();
        queueNeedsPersist = true;
      }
    }
  }
  (void)g_mqtt.loop();

  if (!g_firstLoopDone ||
      (now32 - g_lastTelemetryMs32) >= static_cast<uint32_t>(TELEMETRY_INTERVAL_MS)) {
    g_firstLoopDone = true;
    g_lastTelemetryMs32 = now32;

    std::array<double, aquasense::PARAM_COUNT> sensors{};
    readAllSensors(sensors);

    uint64_t epochSec = BASE_EPOCH_SEC + (nowMs / 1000ULL);
    size_t queueBeforeSample = g_node.queue().size();
    g_node.processSample(sensors, epochSec, nowMs, true, false);
    applyHardwareActuators(g_node.plc());

    if (!g_node.isWanOnline() || g_node.queue().size() > 0U ||
        (queueBeforeSample > 0U && g_node.queue().size() == 0U) || queueNeedsPersist) {
      persistQueueToStorage();
      queueNeedsPersist = false;
    }

    publishTelemetryMqtt();
  } else if (queueNeedsPersist) {
    persistQueueToStorage();
  }
}
