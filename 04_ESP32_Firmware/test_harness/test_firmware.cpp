#define ARDUINO_MOCK 1
#include "arduino_mock.h"
#include "../aquasense_firmware_core.h"

#include <cmath>
#include <cstdio>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

// Symbols exported by test_ino_compile.cpp (compiling ../esp32_aquasense_firmware.ino)
extern void setup();
extern void loop();
extern void handleTamperIsr();
extern void serviceTamperDebounce(uint64_t nowMs);
extern double calibratePhFromAdcVoltage(double adcVoltage);
extern void persistQueueToStorage();
extern void loadQueueFromStorage();
extern WebServer g_server;
extern PubSubClient g_mqtt;
extern aquasense::FirmwareNode g_node;
extern uint32_t g_modbusFramesTotal;
extern uint32_t g_modbusCrcErrors;

namespace {

int g_testsRun = 0;
int g_testsFailed = 0;

void check(bool cond, const char* expr, const char* file, int line) {
  ++g_testsRun;
  if (!cond) {
    ++g_testsFailed;
    std::cerr << "[FAIL] " << file << ":" << line << " -> " << expr << "\n";
  }
}

void checkNear(double actual, double expected, double tol, const char* label, int line) {
  ++g_testsRun;
  if (!std::isfinite(actual) || std::fabs(actual - expected) > tol) {
    ++g_testsFailed;
    std::cerr << "[FAIL] line " << line << " (" << label << "): actual=" << actual
              << " expected=" << expected << " tol=" << tol << "\n";
  }
}

#define CHECK(expr) check((expr), #expr, __FILE__, __LINE__)
#define CHECK_NEAR(actual, expected, tol) checkNear((actual), (expected), (tol), #actual, __LINE__)

bool containsStr(const std::string& haystack, const char* needle) {
  return haystack.find(needle) != std::string::npos;
}

std::vector<uint8_t> makeModbusResponse(uint8_t slave, uint16_t regVal) {
  std::vector<uint8_t> frame = {
      slave,
      0x03U,
      0x02U,
      static_cast<uint8_t>((regVal >> 8U) & 0xFFU),
      static_cast<uint8_t>(regVal & 0xFFU)
  };
  uint16_t crc = aquasense::SignalConditioner::modbusCrc16(frame.data(), frame.size());
  frame.push_back(static_cast<uint8_t>(crc & 0xFFU));
  frame.push_back(static_cast<uint8_t>((crc >> 8U) & 0xFFU));
  return frame;
}

void testModbusRtuAndCrc16() {
  using namespace aquasense;
  std::array<uint8_t, 8> req{};
  size_t len = SignalConditioner::buildModbusReadHolding(1U, 0x0000U, 1U, req);
  CHECK(len == 8U);
  // Standard Modbus CRC-16 for [01 03 00 00 00 01] is 0x0A84 (LSB first: 84 0A)
  CHECK(req[0] == 0x01U && req[1] == 0x03U);
  CHECK(req[6] == 0x84U && req[7] == 0x0AU);

  // Round-trip encode/decode and frame validation for all 8 probes
  const std::array<double, PARAM_COUNT> engVals = {{
      7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0
  }};
  uint32_t crcErrs = 0U;
  for (size_t i = 0; i < PARAM_COUNT; ++i) {
    ParamId id = static_cast<ParamId>(i);
    uint8_t slave = static_cast<uint8_t>(i + 1U);
    uint16_t reg = SignalConditioner::encodeProbeRegister(id, engVals[i]);
    auto resp = makeModbusResponse(slave, reg);
    std::vector<uint16_t> outRegs;
    bool ok = SignalConditioner::parseModbusReadHoldingResponse(
        resp.data(), resp.size(), slave, 1U, outRegs, crcErrs);
    CHECK(ok);
    CHECK(crcErrs == 0U);
    CHECK(outRegs.size() == 1U);
    double decoded = SignalConditioner::decodeProbeRegister(id, outRegs[0]);
    CHECK_NEAR(decoded, engVals[i], 0.05);
  }

  // Corrupted CRC must be rejected and increment crcErrs
  auto badCrc = makeModbusResponse(1U, 735U);
  badCrc.back() ^= 0xFFU;
  std::vector<uint16_t> outRegs;
  CHECK(!SignalConditioner::parseModbusReadHoldingResponse(
      badCrc.data(), badCrc.size(), 1U, 1U, outRegs, crcErrs));
  CHECK(crcErrs == 1U);

  // Wrong slave ID, short frame, wrong function code
  auto wrongSlave = makeModbusResponse(2U, 735U);
  CHECK(!SignalConditioner::parseModbusReadHoldingResponse(
      wrongSlave.data(), wrongSlave.size(), 1U, 1U, outRegs, crcErrs));
  CHECK(crcErrs == 2U);

  std::vector<uint8_t> shortFrame = {1U, 3U, 2U, 0U};
  CHECK(!SignalConditioner::parseModbusReadHoldingResponse(
      shortFrame.data(), shortFrame.size(), 1U, 1U, outRegs, crcErrs));
  CHECK(crcErrs == 3U);
}

void testMedianFilterAndCalibration() {
  using namespace aquasense;
  // Startup < 5 samples and spike rejection
  MedianFilter5 mf;
  CHECK_NEAR(mf.push(7.30), 7.30, 1e-9);
  CHECK_NEAR(mf.push(7.40), 7.35, 1e-9);
  CHECK_NEAR(mf.push(99.9), 7.40, 1e-9);
  CHECK_NEAR(mf.push(7.34), 7.37, 1e-9);
  CHECK_NEAR(mf.push(7.36), 7.36, 1e-9); // EMI spike 99.9 rejected!
  CHECK_NEAR(mf.push(std::numeric_limits<double>::quiet_NaN()), 7.36, 1e-9);

  // Static 5-sample median helper
  CHECK_NEAR(SignalConditioner::median5({{7.35, 99.0, 7.34, 7.36, -12.0}}), 7.35, 1e-9);

  // 2-point pH buffer calibration (7.00 & 4.01)
  CHECK_NEAR(SignalConditioner::calibratePh2Point(1.650, 1.650, 7.00, 1.825, 4.01), 7.00, 1e-6);
  CHECK_NEAR(SignalConditioner::calibratePh2Point(1.825, 1.650, 7.00, 1.825, 4.01), 4.01, 1e-6);
  // Alkaline buffer (9.20)
  CHECK_NEAR(SignalConditioner::calibratePh2Point(1.520, 1.650, 7.00, 1.520, 9.20), 9.20, 1e-6);
  // Degenerate buffer guard |V2 - V7| < 1e-6
  CHECK_NEAR(SignalConditioner::calibratePh2Point(1.650, 1.650, 7.00, 1.650, 4.01, 7.0), 7.0, 1e-6);

  // 25 degC TDS temperature compensation
  CHECK_NEAR(SignalConditioner::compensateTds25C(300.0, 25.0), 300.0, 1e-6);
  CHECK_NEAR(SignalConditioner::compensateTds25C(360.0, 35.0), 300.0, 1e-6);
  // Extreme negative temp clamps denominator >= 0.1
  CHECK_NEAR(SignalConditioner::compensateTds25C(50.0, -50.0), 500.0, 1e-6);
  // Negative / NaN raw TDS clamps >= 0.0
  CHECK_NEAR(SignalConditioner::compensateTds25C(-10.0, 25.0), 0.0, 1e-6);
  CHECK_NEAR(SignalConditioner::compensateTds25C(std::numeric_limits<double>::quiet_NaN(), 25.0), 0.0, 1e-6);
}

void testBisEvalStateSubScoreAndWqi() {
  using namespace aquasense;
  // Nominal values -> all S0 -> WQI = 100
  const std::array<double, PARAM_COUNT> nominal = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
  for (size_t i = 0; i < PARAM_COUNT; ++i) {
    CHECK(ComplianceAndAiEngine::evalState(static_cast<ParamId>(i), nominal[i]) == 0);
    CHECK_NEAR(ComplianceAndAiEngine::subScore(static_cast<ParamId>(i), nominal[i]), 100.0, 1e-9);
  }
  double q = 0.0;
  int wqi = 0;
  ComplianceAndAiEngine::computeWqi(nominal, q, wqi);
  CHECK_NEAR(q, 100.0, 1e-6);
  CHECK(wqi == 100);

  // 8% safe-span S1 on pH (6.50..8.50 -> [6.50, 6.66) and (8.34, 8.50])
  CHECK(ComplianceAndAiEngine::evalState(PARAM_PH, 6.58) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_PH, 8.40) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_PH, 6.70) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_PH, 6.40) == 2);

  // 8% safe-span S1 on Free Chlorine (0.20..1.00 -> [0.20, 0.264) and (0.936, 1.00])
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 0.23) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 0.97) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 0.50) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 1.20) == 2);

  // Zero-floor parameters (tur=0, tds=0) stay S0
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TUR, 0.0) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TUR, 0.02) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TUR, 2.5) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TUR, 6.0) == 2);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TDS, 0.0) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TDS, 15.0) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TDS, 800.0) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TDS, 2200.0) == 2);

  // Remaining channels S0 / S1 / S2
  CHECK(ComplianceAndAiEngine::evalState(PARAM_DO, 4.5) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_DO, 3.5) == 2);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TEMP, 32.0) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_TEMP, 36.0) == 2);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_ORP, 220.0) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_ORP, 150.0) == 2);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_FLOW, 25.0) == 1);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_FLOW, 8.2) == 2);

  // Non-finite input -> S2 and subScore == 0
  CHECK(ComplianceAndAiEngine::evalState(PARAM_PH, std::numeric_limits<double>::quiet_NaN()) == 2);
  CHECK_NEAR(ComplianceAndAiEngine::subScore(PARAM_PH, std::numeric_limits<double>::quiet_NaN()), 0.0, 1e-9);

  // Extreme breach clamps subScore at 0 and WQI in [0, 100]
  CHECK_NEAR(ComplianceAndAiEngine::subScore(PARAM_TUR, 5000.0), 0.0, 1e-9);
  const std::array<double, PARAM_COUNT> extreme = {{1.0, 90.0, 500.0, 10000.0, 25.0, 1200.0, 5.0, 1500.0}};
  ComplianceAndAiEngine::computeWqi(extreme, q, wqi);
  CHECK(q >= 0.0 && q <= 100.0);
  CHECK(wqi == 0);
}

void testBiofoulingSfWiperAndValveInhibit() {
  using namespace aquasense;
  FirmwareNode node;
  uint64_t tSec = 1796065200ULL;
  uint64_t tMs = 1000ULL;

  // Feed 12 ticks where pH is flatlined at an S2 value (6.1000) while all other 7 channels vary normally
  for (int i = 0; i < 12; ++i) {
    double jitter = (i % 2 == 0) ? 0.04 : -0.04;
    std::array<double, PARAM_COUNT> sample = {{
        6.10,
        24.5 + jitter,
        0.85 + jitter * 0.5,
        295.0 + jitter * 50.0,
        6.80 + jitter,
        390.0 + jitter * 40.0,
        0.48 + jitter * 0.2,
        84.0 + jitter * 15.0
    }};
    node.processSample(sample, tSec + static_cast<uint64_t>(i), tMs + static_cast<uint64_t>(i) * 200ULL, false);
  }

  CHECK(node.ai().flatlineParamIdx == PARAM_PH);
  CHECK(node.ai().biofouled[PARAM_PH]);
  CHECK(containsStr(node.ai().diagnosis, "Sensor Biofouling / pH Flatline Fault"));
  CHECK(node.ai().confidence == 94);
  // Auto-triggers 5s optical wiper AND inhibits false XV-101 diversion trip
  CHECK(node.plc().wiperActive);
  CHECK(node.plc().wiperRemainingSec == 5U);
  CHECK(!node.plc().valveDiverted);

  // Wall-clock 5s wiper completes independent of telemetry ticks
  uint64_t wiperDoneMs = tMs + 11ULL * 200ULL + 5000ULL;
  CHECK(node.plcController().updateWiper(wiperDoneMs));
  CHECK(!node.plc().wiperActive);
  CHECK(node.plc().wiperRemainingSec == 0U);

  // Now inject a genuine non-biofouled critical breach on Turbidity (tur = 8.5)
  std::array<double, PARAM_COUNT> realContam = {{6.10, 24.7, 8.50, 310.0, 6.75, 395.0, 0.46, 86.0}};
  node.processSample(realContam, tSec + 20ULL, wiperDoneMs + 500ULL, false);
  CHECK(node.plc().valveDiverted);

  // Verify rolling 20-sample Z-score, Mahalanobis D_M, and Correlated Contamination Event
  FirmwareNode contamNode;
  for (int i = 0; i < 10; ++i) {
    double j = (i % 2 == 0) ? 0.02 : -0.02;
    std::array<double, PARAM_COUNT> nom = {{
        7.35 + j, 24.5 + j, 0.85 + j, 295.0 + j * 10.0,
        6.80 + j, 390.0 + j * 10.0, 0.48 + j * 0.5, 84.0 + j * 5.0
    }};
    contamNode.processSample(nom, tSec + static_cast<uint64_t>(i), tMs + static_cast<uint64_t>(i) * 200ULL, false);
  }
  CHECK_NEAR(contamNode.ai().mahalanobisDm, 0.7, 0.8);
  CHECK(contamNode.ai().diagnosis == "Nominal Process");

  std::array<double, PARAM_COUNT> surge = {{5.20, 25.0, 6.80, 2250.0, 3.10, 175.0, 0.12, 84.0}};
  contamNode.processSample(surge, tSec + 11ULL, tMs + 2200ULL, false);
  CHECK(contamNode.ai().zScores[PARAM_PH] < -2.5);
  CHECK(contamNode.ai().zScores[PARAM_TUR] > 2.5);
  CHECK(contamNode.ai().mahalanobisDm > 2.2);
  CHECK(contamNode.ai().diagnosis == "Correlated Contamination Event");
  CHECK(contamNode.ai().confidence >= 82 && contamNode.ai().confidence <= 99);
  CHECK(contamNode.plc().valveDiverted);

  // Flow flatline must NOT trigger biofouling SF
  FirmwareNode flowFlatNode;
  for (int i = 0; i < 12; ++i) {
    double j = (i % 2 == 0) ? 0.02 : -0.02;
    std::array<double, PARAM_COUNT> s = {{
        7.35 + j, 24.5 + j, 0.85 + j, 295.0 + j * 10.0,
        6.80 + j, 390.0 + j * 10.0, 0.48 + j * 0.5, 84.0
    }};
    flowFlatNode.processSample(s, tSec + static_cast<uint64_t>(i), tMs + static_cast<uint64_t>(i) * 200ULL, false);
  }
  CHECK(!flowFlatNode.ai().biofouled[PARAM_FLOW]);
  CHECK(flowFlatNode.ai().flatlineParamIdx == -1);
}

void testDryRunInterlockAndRbac() {
  using namespace aquasense;
  FirmwareNode node;
  std::array<double, PARAM_COUNT> lowFlow = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 8.2}};
  node.processSample(lowFlow, 1796065200ULL, 1000ULL, false);
  CHECK(node.plc().dryRunTripped);
  CHECK(node.plc().dosingPct == 0);
  CHECK(node.plc().blowerPct == 0);

  // RBAC enforcement on POST /control
  int status = 0;
  std::string r1 = node.handleControlJson(
      "{\"actor\":\"auditor\",\"mode\":\"MANUAL OVERRIDE\",\"dosingPct\":80}", 2000ULL, status);
  CHECK(status == 403);
  CHECK(containsStr(r1, "Forbidden"));

  std::string r2 = node.handleControlJson(
      "{\"actor\":\"regulator\",\"triggerWiper\":true}", 2000ULL, status);
  CHECK(status == 403);

  std::string rMissingActor = node.handleControlJson(
      "{\"mode\":\"MANUAL OVERRIDE\"}", 2000ULL, status);
  CHECK(status == 403);

  // Malformed / invalid JSON returns 400
  (void)node.handleControlJson("{bad json", 2000ULL, status);
  CHECK(status == 400);
  (void)node.handleControlJson("{}", 2000ULL, status);
  CHECK(status == 400);
  (void)node.handleControlJson("{\"actor\":\"operator\",\"dosingPct\":150}", 2000ULL, status);
  CHECK(status == 400);

  // Manual override by operator while flow < 15 MUST still force dosing=0, blower=0
  std::string r3 = node.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"MANUAL OVERRIDE\",\"valveDiverted\":true,"
      "\"dosingPct\":80,\"blowerPct\":90,\"triggerWiper\":true}",
      2000ULL, status);
  CHECK(status == 200);
  CHECK(!node.plc().autoMode);
  CHECK(node.plc().valveDiverted);
  CHECK(node.plc().dryRunTripped);
  CHECK(node.plc().dosingPct == 0);
  CHECK(node.plc().blowerPct == 0);
  CHECK(node.plc().wiperActive);

  // Restore flow >= 15 and reapply manual sliders -> permitted
  std::array<double, PARAM_COUNT> okFlow = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
  node.processSample(okFlow, 1796065202ULL, 3000ULL, false);
  (void)node.handleControlJson(
      "{\"actor\":\"operator\",\"dosingPct\":65,\"blowerPct\":75}", 3000ULL, status);
  CHECK(status == 200);
  CHECK(!node.plc().dryRunTripped);
  CHECK(node.plc().dosingPct == 65);
  CHECK(node.plc().blowerPct == 75);
}

void testStoreAndForwardWrapAroundAndPayloads() {
  using namespace aquasense;
  StoreForwardQueue<4> q;
  q.recordOnlineDelivery();
  q.recordOnlineDelivery();
  CHECK(q.totalGenerated() == 2ULL);
  CHECK(q.totalDelivered() == 2ULL);
  CHECK_NEAR(q.capturePct(), 100.0, 1e-6);

  // Offline: push 6 records into capacity-4 ring buffer -> oldest 2 overwritten
  for (int i = 1; i <= 6; ++i) {
    BufferedRecord rec;
    rec.epochMs = 1796065200000ULL + static_cast<uint64_t>(i) * 1500ULL;
    std::string iso = formatIso8601(1796065200ULL + static_cast<uint64_t>(i));
    std::snprintf(rec.tsIso, sizeof(rec.tsIso), "%s", iso.c_str());
    rec.values = {{7.1 + i * 0.01, 24.0, 0.8, 290.0 + i, 6.8, 390.0, 0.48, 80.0 + i}};
    rec.wqi = 90 + i;
    rec.tamperBreached = (i == 5);
    rec.valveDiverted = (i == 6);
    q.enqueueOffline(rec);
  }
  CHECK(q.size() == 4U);
  CHECK(q.droppedCount() == 2ULL);

  // Binary persistence round-trip
  std::vector<uint8_t> serialized;
  q.serializeBinary(serialized);
  StoreForwardQueue<4> qRestored;
  CHECK(qRestored.deserializeBinary(serialized.data(), serialized.size()));
  CHECK(qRestored.size() == 4U);
  CHECK(qRestored.droppedCount() == 2ULL);

  // Corrupt CRC rejected
  serialized.back() ^= 0x01U;
  StoreForwardQueue<4> qBad;
  CHECK(!qBad.deserializeBinary(serialized.data(), serialized.size()));

  // Replay chronologically: must yield records #3, #4, #5, #6 in order
  std::vector<BufferedRecord> replayed;
  size_t cnt = qRestored.replayAll(replayed);
  CHECK(cnt == 4U);
  CHECK(replayed.size() == 4U);
  CHECK(replayed[0].wqi == 93);
  CHECK(replayed[1].wqi == 94);
  CHECK(replayed[2].wqi == 95 && replayed[2].tamperBreached);
  CHECK(replayed[3].wqi == 96 && replayed[3].valveDiverted);
  CHECK_NEAR(replayed[3].values[PARAM_TDS], 296.0, 1e-6);
  CHECK_NEAR(replayed[3].values[PARAM_FLOW], 86.0, 1e-6);
  // Total generated = 2 + 6 = 8, total delivered = 2 + 4 = 6 -> 75.0%
  CHECK_NEAR(qRestored.capturePct(), 75.0, 1e-6);

  // Verify UTC ISO-8601 formatter without gmtime (1796065200 == 2026-11-30T19:00:00Z)
  CHECK(formatIso8601(1796065200ULL) == "2026-11-30T19:00:00Z");

  // Payloads & Sparkplug seq wrap (255 -> 0) & FirmwareNode offline/online replay
  FirmwareNode node;
  std::array<double, PARAM_COUNT> nominal = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
  for (int i = 0; i < 256; ++i) {
    node.processSample(nominal, 1796065200ULL + static_cast<uint64_t>(i),
                       static_cast<uint64_t>(i) * 100ULL, false);
  }
  CHECK(node.sparkplugSeq() == 0U);
  std::string spDdataWrap = node.buildSparkplugDdataJson();
  CHECK(containsStr(spDdataWrap, "\"seq\":0"));

  node.setWanOnline(false);
  node.processSample(nominal, 1796065456ULL, 25600ULL, false);
  node.processSample(nominal, 1796065457ULL, 25700ULL, false);
  CHECK(node.queue().size() == 2U);
  CHECK(node.sparkplugSeq() == 2U);
  std::vector<BufferedRecord> nodeReplayed;
  node.setWanOnline(true, &nodeReplayed);
  CHECK(nodeReplayed.size() == 2U);
  CHECK(nodeReplayed[0].epochMs < nodeReplayed[1].epochMs);
  CHECK(node.queue().size() == 0U);
  CHECK_NEAR(node.queue().capturePct(), 100.0, 1e-6);

  std::string dataJson = node.buildDataJson();
  CHECK(containsStr(dataJson, "\"stationId\":\"UP_GN_AQUASENSE_01\""));
  CHECK(containsStr(dataJson, "\"do\":6.80"));
  CHECK(containsStr(dataJson, "\"wqi\":100"));
  CHECK(containsStr(dataJson, "\"tamperSeal\":\"INTACT\""));

  std::string ocemsJson = node.buildOcemsJson();
  CHECK(containsStr(ocemsJson, "\"FreeChlorine_mgL\":0.48"));
  CHECK(containsStr(ocemsJson, "\"ORP_mV\":390"));

  std::string spDdata = node.buildSparkplugDdataJson();
  CHECK(containsStr(spDdata, "spBv1.0/AquaSense_UP/DDATA/ESP32S3_GN01/MODBUS_01"));
  CHECK(containsStr(spDdata, "\"seq\":2"));
  std::string spBirth = node.buildSparkplugBirthJson();
  CHECK(containsStr(spBirth, "spBv1.0/AquaSense_UP/NBIRTH/ESP32S3_GN01"));
  std::string spDeath = node.buildSparkplugDeathJson();
  CHECK(containsStr(spDeath, "spBv1.0/AquaSense_UP/NDEATH/ESP32S3_GN01"));
}

void testInoLifecycleAndHardwareMocks() {
  using namespace aquasense;
  mockHw().reset();
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  g_modbusFramesTotal = 0U;
  g_modbusCrcErrors = 0U;

  // Mock RS-485 slave responder for Modbus RTU 0x03 requests on slaves 1..8
  const std::array<double, PARAM_COUNT> busValues = {{
      7.35, 23.8, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0
  }};
  mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
    if (tx.size() == 8U && tx[1] == 0x03U) {
      uint16_t crc = SignalConditioner::modbusCrc16(tx.data(), 6U);
      uint16_t rxCrc = static_cast<uint16_t>(tx[6]) | (static_cast<uint16_t>(tx[7]) << 8U);
      if (crc == rxCrc && tx[0] >= 1U && tx[0] <= 8U) {
        ParamId pid = static_cast<ParamId>(tx[0] - 1U);
        uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, busValues[pid]);
        mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
        mockHw().uartRxCursor = 0U;
      }
    }
  };

  mockHw().pinStates[6U] = LOW; // Door closed / intact
  mockHw().ds18b20TempC = 24.5;

  setup();
  CHECK(mockHw().wdtInitialized);
  CHECK(mockHw().wdtTimeoutSec > 5U);
  CHECK(mockHw().pinModes[6U] == INPUT_PULLUP);
  CHECK(mockHw().isrHandlers.find(6U) != mockHw().isrHandlers.end());
  CHECK(mockHw().mqttLwtTopic == "spBv1.0/AquaSense_UP/NDEATH/ESP32S3_GN01");

  // Run first loop(): polls all 8 Modbus channels, publishes NBIRTH + DDATA, resets WDT
  mockHw().millisMs = 1500ULL;
  loop();
  CHECK(g_modbusFramesTotal == 8U);
  CHECK(g_modbusCrcErrors == 0U);
  CHECK(mockHw().wdtResetCount >= 1U);
  CHECK_NEAR(g_node.values()[PARAM_PH], 7.35, 0.02);
  CHECK_NEAR(g_node.values()[PARAM_TEMP], 24.5, 0.1);
  CHECK(mockHw().mqttPublished.size() >= 2U); // NBIRTH + DDATA

  // DS18B20 sentinel rejection (-127.0 and 85.0): falls back to Modbus temp 23.8
  // Sample #2 median of [24.5, 23.8] = 24.15; Sample #3 median of [24.5, 23.8, 23.8] = 23.8
  mockHw().ds18b20TempC = -127.0;
  mockHw().millisMs = 3100ULL;
  loop();
  CHECK_NEAR(g_node.values()[PARAM_TEMP], 24.15, 0.05);

  mockHw().ds18b20TempC = 85.0;
  mockHw().millisMs = 4700ULL;
  loop();
  CHECK_NEAR(g_node.values()[PARAM_TEMP], 23.8, 0.05);

  // Reed-switch tamper ISR + 50 ms debounce
  mockHw().pinStates[6U] = HIGH; // Door opened
  handleTamperIsr();
  mockHw().millisMs += 20ULL;
  loop(); // < 50 ms debounce: not yet latched
  CHECK(!g_node.isTamperBreached());

  mockHw().millisMs += 40ULL;
  loop(); // >= 50 ms debounce: latched BREACHED
  CHECK(g_node.isTamperBreached());

  // HTTP WebServer endpoints & CORS verification
  int st = g_server.dispatch("/data", HTTP_GET);
  CHECK(st == 200);
  CHECK(g_server.lastHeaders().at("Access-Control-Allow-Origin") == "*");
  CHECK(containsStr(g_server.lastBody(), "\"tamperSeal\":\"BREACHED\""));

  st = g_server.dispatch("/control", HTTP_OPTIONS);
  CHECK(st == 204);
  CHECK(g_server.lastHeaders().at("Access-Control-Allow-Origin") == "*");

  st = g_server.dispatch("/control", HTTP_POST, "{\"actor\":\"regulator\",\"triggerWiper\":true}");
  CHECK(st == 403);

  st = g_server.dispatch("/control", HTTP_POST, "invalid-json");
  CHECK(st == 400);

  st = g_server.dispatch("/control", HTTP_POST, "{\"actor\":\"operator\",\"triggerWiper\":true}");
  CHECK(st == 200);
  CHECK(g_node.plc().wiperActive);
  CHECK(mockHw().pinStates[13U] == HIGH);

  st = g_server.dispatch("/ocems", HTTP_GET);
  CHECK(st == 200);
  CHECK(containsStr(g_server.lastBody(), "\"Turbidity_NTU\":"));

  st = g_server.dispatch("/sparkplug", HTTP_GET);
  CHECK(st == 200);
  CHECK(containsStr(g_server.lastBody(), "spBv1.0/AquaSense_UP/DDATA/ESP32S3_GN01/MODBUS_01"));

  st = g_server.dispatch("/health", HTTP_GET);
  CHECK(st == 200);
  CHECK(containsStr(g_server.lastBody(), "\"status\":\"ok\""));

  // Offline persistence into LittleFS + reload
  g_node.setWanOnline(false);
  mockHw().millisMs += 2000ULL;
  loop();
  CHECK(g_node.queue().size() == 1U);
  CHECK(mockHw().fsFiles.find("/queue.bin") != mockHw().fsFiles.end());
  g_node.queue().reset();
  loadQueueFromStorage();
  CHECK(g_node.queue().size() == 1U);
}

void testM2RegressionsAndRollover() {
  using namespace aquasense;
  // 1. Negative Temp/ORP preserved and NaN TUR/TDS flagged S2 (startup median & raw)
  FirmwareNode negNode;
  std::array<double, PARAM_COUNT> negSample = {{
      7.35, -5.0, std::numeric_limits<double>::quiet_NaN(),
      std::numeric_limits<double>::infinity(), 6.80, -150.0, 0.48, 84.0
  }};
  negNode.processSample(negSample, 1796065200ULL, 1000ULL, false);
  CHECK_NEAR(negNode.values()[PARAM_TEMP], -5.0, 1e-6);
  CHECK_NEAR(negNode.values()[PARAM_ORP], -150.0, 1e-6);
  CHECK(negNode.states()[PARAM_TUR] == 2);
  CHECK(negNode.states()[PARAM_TDS] == 2);
  CHECK(negNode.states()[PARAM_TEMP] == 2);
  CHECK(negNode.states()[PARAM_ORP] == 2);
  std::string ocemsNeg = negNode.buildOcemsJson();
  CHECK(containsStr(ocemsNeg, "\"Temp_C\":-5.0"));
  CHECK(containsStr(ocemsNeg, "\"ORP_mV\":-150"));

  FirmwareNode startupNanNode;
  startupNanNode.processSample(negSample, 1796065200ULL, 1000ULL, true);
  CHECK(startupNanNode.states()[PARAM_TUR] == 2);
  CHECK(startupNanNode.states()[PARAM_TDS] == 2);

  // 2. Non-biofouled TDS S2 alongside biofouled pH SF still diverts XV-101
  FirmwareNode sfTdsNode;
  for (int i = 0; i < 12; ++i) {
    double j = (i % 2 == 0) ? 0.04 : -0.04;
    std::array<double, PARAM_COUNT> s = {{
        7.42, 24.5 + j, 0.85 + j * 0.4, 295.0 + j * 40.0,
        6.80 + j, 390.0 + j * 30.0, 0.48 + j * 0.1, 84.0 + j * 10.0
    }};
    sfTdsNode.processSample(s, 1796065200ULL + static_cast<uint64_t>(i),
                            1000ULL + static_cast<uint64_t>(i) * 200ULL, false);
  }
  CHECK(!sfTdsNode.plc().valveDiverted);
  std::array<double, PARAM_COUNT> tdsSpike = {{
      7.42, 24.5, 0.85, 3000.0, 6.80, 390.0, 0.48, 84.0
  }};
  sfTdsNode.processSample(tdsSpike, 1796065220ULL, 5000ULL, false);
  CHECK(sfTdsNode.states()[PARAM_TDS] == 2);
  CHECK(sfTdsNode.plc().valveDiverted);

  // 3. MiniJsonParser rejects duplicate keys (400) & safely skips nested metadata
  int status = 0;
  (void)negNode.handleControlJson(
      "{\"actor\":\"auditor\",\"actor\":\"operator\",\"dosingPct\":50}", 2000ULL, status);
  CHECK(status == 400);
  (void)negNode.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"MANUAL\",\"meta\":{\"arr\":[1,2]},\"dosingPct\":40}",
      2000ULL, status);
  CHECK(status == 200);
  CHECK(negNode.plc().dosingPct == 40);

  // 4. 32-bit millis() rollover in tamper debounce, wiper, loop(), & WiFi drop/reconnect drain
  mockHw().reset();
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
    if (tx.size() == 8U && tx[1] == 0x03U) {
      ParamId pid = static_cast<ParamId>(tx[0] - 1U);
      const std::array<double, PARAM_COUNT> vals = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
      uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, vals[pid]);
      mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
      mockHw().uartRxCursor = 0U;
    }
  };
  mockHw().pinStates[6U] = LOW;
  mockHw().millisMs = 0xFFFFFFF0ULL;
  setup();
  CHECK_NEAR(calibratePhFromAdcVoltage(1.650), 7.00, 1e-6);
  CHECK_NEAR(calibratePhFromAdcVoltage(1.825), 4.01, 1e-6);

  // Tamper edge at 0xFFFFFFF0 -> wraps to 0x100000030 (+64 ms >= 50 ms)
  mockHw().pinStates[6U] = HIGH;
  handleTamperIsr();
  serviceTamperDebounce(static_cast<uint64_t>(millis()));
  CHECK(!g_node.isTamperBreached());
  mockHw().millisMs = 0x100000030ULL;
  serviceTamperDebounce(static_cast<uint64_t>(millis()));
  CHECK(g_node.isTamperBreached());

  // Wiper starts across 32-bit wraparound
  PlcInterlockController rollPlc;
  rollPlc.startWiper(0xFFFFFF00ULL);
  CHECK(!rollPlc.updateWiper(0x100000010ULL));
  CHECK(rollPlc.updateWiper(0x100001300ULL));
  CHECK(!rollPlc.state().wiperActive);

  // WiFi disconnect engages offline buffering -> reconnect drains & persists empty /queue.bin
  mockHw().wifiStatus = 0;
  mockHw().millisMs += 2000ULL;
  loop();
  CHECK(!g_node.isWanOnline());
  CHECK(g_node.queue().size() == 1U);

  mockHw().wifiStatus = WL_CONNECTED;
  mockHw().millisMs += 500ULL; // between 1.5s cycles: reconnect drains & updates /queue.bin
  loop();
  CHECK(g_node.isWanOnline());
  CHECK(g_node.queue().size() == 0U);
  g_node.queue().reset();
  loadQueueFromStorage();
  CHECK(g_node.queue().size() == 0U);

  // 5. IEEE-754 Chlorine 8% S0/S1 parity, Flow=0 subScore=0, NaN JSON null, & chronological MQTT replay
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 0.936) == 0);
  CHECK(ComplianceAndAiEngine::evalState(PARAM_CHL, 0.937) == 1);
  CHECK_NEAR(ComplianceAndAiEngine::subScore(PARAM_FLOW, 0.0), 0.0, 1e-9);
  CHECK(containsStr(ocemsNeg, "\"Turbidity_NTU\":null"));
  CHECK(containsStr(negNode.buildDataJson(), "\"tur\":null"));

  mockHw().reset();
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
    if (tx.size() == 8U && tx[1] == 0x03U) {
      ParamId pid = static_cast<ParamId>(tx[0] - 1U);
      const std::array<double, PARAM_COUNT> vals = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
      uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, vals[pid]);
      mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
      mockHw().uartRxCursor = 0U;
    }
  };
  mockHw().millisMs = 1000ULL;
  setup();
  mockHw().wifiStatus = 0;
  mockHw().millisMs = 2000ULL;
  loop();
  mockHw().millisMs = 4000ULL;
  loop();
  CHECK(g_node.queue().size() == 2U);
  mockHw().mqttPublished.clear();
  mockHw().wifiStatus = WL_CONNECTED;
  mockHw().millisMs = 4500ULL;
  loop();
  // Should publish NBIRTH + 2 distinct chronological DDATA replay timestamps
  int ddataReplays = 0;
  std::string firstReplayTs;
  std::string secondReplayTs;
  for (const auto& pub : mockHw().mqttPublished) {
    if (containsStr(pub.first, "/DDATA/")) {
      if (ddataReplays == 0) firstReplayTs = pub.second;
      else if (ddataReplays == 1) secondReplayTs = pub.second;
      ++ddataReplays;
    }
  }
  CHECK(ddataReplays == 2);
  CHECK(!firstReplayTs.empty() && firstReplayTs != secondReplayTs);

  // 6. B3/B4 Parity: computeNonBiofouledWqi renormalization, 409 conflict in AUTO mode,
  //    and PIN_PH_ADC_FALLBACK 2-point calibration when RS-485 pH slave fails
  std::array<double, PARAM_COUNT> bioVals = {{
      5.0, 32.0, 2.5, 800.0, 4.5, 220.0, 0.25, 20.0
  }};
  std::array<bool, PARAM_COUNT> bioFlags = {{
      true, false, false, false, false, false, false, false
  }};
  // All 7 non-biofouled params are S1 (subScore=75.0), so renormalized non-biofouled WQI == 75.0
  // (substituting 100.0 for biofouled pH would erroneously give 0.25*100 + 0.75*75 = 81.25)
  CHECK_NEAR(ComplianceAndAiEngine::computeNonBiofouledWqi(bioVals, bioFlags), 75.0, 1e-6);

  FirmwareNode autoGuardNode;
  int stAuto = 0;
  std::string r409 = autoGuardNode.handleControlJson(
      "{\"actor\":\"operator\",\"valveDiverted\":true}", 2000ULL, stAuto);
  CHECK(stAuto == 409);
  CHECK(containsStr(r409, "AUTO SCADA"));
  CHECK(!autoGuardNode.plc().valveDiverted);

  (void)autoGuardNode.handleControlJson(
      "{\"actor\":\"operator\",\"dosingPct\":50}", 2000ULL, stAuto);
  CHECK(stAuto == 409);

  (void)autoGuardNode.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"MANUAL\",\"valveDiverted\":true}", 2000ULL, stAuto);
  CHECK(stAuto == 200 && !autoGuardNode.plc().autoMode && autoGuardNode.plc().valveDiverted);

  (void)autoGuardNode.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"AUTO\",\"valveDiverted\":false}", 2000ULL, stAuto);
  CHECK(stAuto == 200 && autoGuardNode.plc().autoMode && !autoGuardNode.plc().valveDiverted);

  // Test PIN_PH_ADC_FALLBACK when Modbus slave 1 fails to respond
  mockHw().reset();
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
    if (tx.size() == 8U && tx[1] == 0x03U && tx[0] >= 2U && tx[0] <= 8U) {
      ParamId pid = static_cast<ParamId>(tx[0] - 1U);
      const std::array<double, PARAM_COUNT> vals = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
      uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, vals[pid]);
      mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
      mockHw().uartRxCursor = 0U;
    }
    // Slave 1 (pH) stays silent to trigger PIN_PH_ADC_FALLBACK
  };
  mockHw().adcMilliVolts[9U] = 1825U; // pH 4.01 calibration point
  mockHw().millisMs = 1000ULL;
  setup();
  CHECK(mockHw().pinModes[9U] == INPUT);
  mockHw().millisMs = 2500ULL;
  loop();
  CHECK_NEAR(g_node.values()[PARAM_PH], 4.01, 0.02);

  // Unconnected 0 mV ADC fallback must NOT corrupt last valid pH
  mockHw().adcMilliVolts[9U] = 0U;
  mockHw().millisMs = 4500ULL;
  loop();
  CHECK_NEAR(g_node.values()[PARAM_PH], 4.01, 0.02);

  // N >= 10 consecutive flatline must detect SF immediately even after 15 varied normal samples
  FirmwareNode delayedFlatNode;
  for (int i = 0; i < 15; ++i) {
    double j = (i % 2 == 0) ? 0.04 : -0.04;
    std::array<double, PARAM_COUNT> s = {{
        7.35 + j, 24.5 + j, 0.85 + j * 0.4, 295.0 + j * 40.0,
        6.80 + j, 390.0 + j * 30.0, 0.48 + j * 0.1, 84.0 + j * 10.0
    }};
    delayedFlatNode.processSample(s, 1796065200ULL + static_cast<uint64_t>(i),
                                  1000ULL + static_cast<uint64_t>(i) * 200ULL, false);
  }
  CHECK(delayedFlatNode.ai().flatlineParamIdx == -1);
  for (int i = 0; i < 10; ++i) {
    double j = (i % 2 == 0) ? 0.04 : -0.04;
    std::array<double, PARAM_COUNT> s = {{
        7.42, 24.5 + j, 0.85 + j * 0.4, 295.0 + j * 40.0,
        6.80 + j, 390.0 + j * 30.0, 0.48 + j * 0.1, 84.0 + j * 10.0
    }};
    delayedFlatNode.processSample(s, 1796065220ULL + static_cast<uint64_t>(i),
                                  5000ULL + static_cast<uint64_t>(i) * 200ULL, false);
  }
  CHECK(delayedFlatNode.ai().flatlineParamIdx == PARAM_PH);
  CHECK(delayedFlatNode.ai().biofouled[PARAM_PH]);
  CHECK(delayedFlatNode.plc().wiperActive);
}

int extractJsonIntField(const std::string& json, const char* key) {
  std::string needle = std::string("\"") + key + "\":";
  size_t pos = json.find(needle);
  if (pos == std::string::npos) {
    return -1;
  }
  pos += needle.size();
  int val = 0;
  bool any = false;
  while (pos < json.size() && json[pos] >= '0' && json[pos] <= '9') {
    val = val * 10 + (json[pos] - '0');
    any = true;
    ++pos;
  }
  return any ? val : -1;
}

void testSpiNonOverlapBootOfflineReplayAndControlSchema() {
  using namespace aquasense;

  // 1. Dedicated SD SPI pins avoid ESP32-S3 actuator GPIO 10-13 collision + boot-offline buffering
  mockHw().reset();
  mockHw().wifiAutoConnectOnBegin = false;
  mockHw().wifiStatus = 0;
  mockHw().mqttConnectSucceeds = false;
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
    if (tx.size() == 8U && tx[1] == 0x03U) {
      ParamId pid = static_cast<ParamId>(tx[0] - 1U);
      const std::array<double, PARAM_COUNT> vals = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
      uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, vals[pid]);
      mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
      mockHw().uartRxCursor = 0U;
    }
  };
  mockHw().millisMs = 1000ULL;
  setup();

  CHECK(mockHw().spiInitialized);
  CHECK(mockHw().spiSckPin == 39);
  CHECK(mockHw().spiMisoPin == 40);
  CHECK(mockHw().spiMosiPin == 41);
  CHECK(mockHw().spiSsPin == 14);
  CHECK(mockHw().sdCsPin == 14U);
  // Ensure none of the SPI pins collide with actuators GPIO 10..13
  for (int actPin = 10; actPin <= 13; ++actPin) {
    CHECK(mockHw().spiSckPin != actPin);
    CHECK(mockHw().spiMisoPin != actPin);
    CHECK(mockHw().spiMosiPin != actPin);
    CHECK(mockHw().spiSsPin != actPin);
  }
  // Boot-offline WiFi MUST set wanOnline == false from startup
  CHECK(!g_node.isWanOnline());
  CHECK(!g_mqtt.connected());

  // 2 telemetry loops while WiFi never connected from boot -> buffers to SD/LittleFS
  mockHw().millisMs = 1500ULL;
  loop();
  mockHw().millisMs = 3500ULL;
  loop();
  CHECK(!g_node.isWanOnline());
  CHECK(g_node.queue().size() == 2U);
  CHECK(mockHw().mqttPublished.empty());
  CHECK(mockHw().fsFiles.find("/queue.bin") != mockHw().fsFiles.end());

  // 2. WiFi reconnects while MQTT broker is STILL unreachable -> queue MUST NOT be drained or lost
  mockHw().wifiStatus = WL_CONNECTED;
  mockHw().mqttConnectSucceeds = false;
  mockHw().millisMs = 4000ULL;
  loop();
  CHECK(g_node.isWanOnline());
  CHECK(!g_mqtt.connected());
  CHECK(g_node.queue().size() == 2U);

  // Sample generated while MQTT still down and queue non-empty stays queued chronologically
  mockHw().millisMs = 5500ULL;
  loop();
  CHECK(g_node.queue().size() == 3U);

  // 3. MQTT broker comes online after backoff -> NBIRTH + 3 chronological DDATA replays + 1 live sample
  mockHw().mqttConnectSucceeds = true;
  mockHw().millisMs = 10000ULL;
  loop();
  CHECK(g_mqtt.connected());
  CHECK(g_node.queue().size() == 0U);
  CHECK_NEAR(g_node.queue().capturePct(), 100.0, 1e-6);

  // Next telemetry sample publishes another live DDATA with strictly unique seq
  mockHw().millisMs = 12000ULL;
  loop();

  std::vector<int> ddataSeqs;
  int birthCount = 0;
  for (const auto& pub : mockHw().mqttPublished) {
    if (containsStr(pub.first, "/NBIRTH/")) {
      ++birthCount;
    } else if (containsStr(pub.first, "/DDATA/")) {
      ddataSeqs.push_back(extractJsonIntField(pub.second, "seq"));
    }
  }
  CHECK(birthCount == 1);
  CHECK(ddataSeqs.size() == 5U); // 3 replayed + 2 live
  CHECK(ddataSeqs[0] >= 0 && ddataSeqs[1] == ((ddataSeqs[0] + 1) & 0xFF));
  CHECK(ddataSeqs[2] == ((ddataSeqs[1] + 1) & 0xFF));
  CHECK(ddataSeqs[3] == ((ddataSeqs[2] + 1) & 0xFF));
  CHECK(ddataSeqs[4] == ((ddataSeqs[3] + 1) & 0xFF));

  // Verify persisted /queue.bin reflects drained empty queue
  g_node.queue().reset();
  loadQueueFromStorage();
  CHECK(g_node.queue().size() == 0U);

  // 4. autoMode + dryRunActive control schema + contradiction 400 + prior-window Z-score parity
  FirmwareNode ctrlNode;
  int st = 0;
  std::string okAuto = ctrlNode.handleControlJson(
      "{\"actor\":\"operator\",\"autoMode\":false,\"valveDiverted\":true}", 2000ULL, st);
  CHECK(st == 200);
  CHECK(!ctrlNode.plc().autoMode);
  CHECK(ctrlNode.plc().valveDiverted);
  CHECK(containsStr(okAuto, "\"autoMode\":false"));

  (void)ctrlNode.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"AUTO\",\"autoMode\":false}", 2000ULL, st);
  CHECK(st == 400);

  (void)ctrlNode.handleControlJson(
      "{\"actor\":\"operator\",\"mode\":\"AUTO SCADA\",\"autoMode\":true,\"valveDiverted\":false}",
      2000ULL, st);
  CHECK(st == 200 && ctrlNode.plc().autoMode);

  (void)ctrlNode.handleControlJson(
      "{\"actor\":\"operator\",\"dryRunActive\":true}", 2000ULL, st);
  CHECK(st == 200 && ctrlNode.plc().dryRunTripped);
  CHECK(ctrlNode.plc().dosingPct == 0 && ctrlNode.plc().blowerPct == 0);

  // Even after normal-flow sample tick, latched dryRunActive stays tripped until cleared
  std::array<double, PARAM_COUNT> nom = {{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}};
  ctrlNode.processSample(nom, 1796065210ULL, 3500ULL, false);
  CHECK(ctrlNode.plc().dryRunTripped);
  CHECK(ctrlNode.plc().dosingPct == 0 && ctrlNode.plc().blowerPct == 0);

  (void)ctrlNode.handleControlJson(
      "{\"actor\":\"operator\",\"dryRunActive\":false}", 4000ULL, st);
  CHECK(st == 200 && !ctrlNode.plc().dryRunTripped);
  CHECK(ctrlNode.plc().dosingPct >= 10 && ctrlNode.plc().blowerPct >= 25);

  // Prior-window Z-score parity: 20 constant 7.35 samples + 7.65 step -> z = (7.65-7.35)/0.03 = 10.0
  FirmwareNode zNode;
  for (int i = 0; i < 20; ++i) {
    zNode.processSample(nom, 1796065200ULL + static_cast<uint64_t>(i),
                        1000ULL + static_cast<uint64_t>(i) * 1500ULL, false);
  }
  std::array<double, PARAM_COUNT> step = nom;
  step[PARAM_PH] = 7.65;
  zNode.processSample(step, 1796065225ULL, 40000ULL, false);
  CHECK_NEAR(zNode.ai().zScores[PARAM_PH], 10.0, 1e-6);
}

void testRebootWithPersistedQueueAndWifiAutoConnect() {
  using namespace aquasense;

  // Boot 1: Device boots offline, buffers 2 distinct samples, persists them to /queue.bin
  mockHw().reset();
  mockHw().wifiAutoConnectOnBegin = false;
  mockHw().wifiStatus = 0;
  mockHw().mqttConnectSucceeds = false;
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  g_modbusFramesTotal = 0U;
  g_modbusCrcErrors = 0U;

  double activePh = 7.12;
  auto installModbusResponder = [&]() {
    mockHw().onUartTx = [&](const std::vector<uint8_t>& tx) {
      if (tx.size() == 8U && tx[1] == 0x03U && tx[0] >= 1U && tx[0] <= 8U) {
        ParamId pid = static_cast<ParamId>(tx[0] - 1U);
        std::array<double, PARAM_COUNT> vals = {{
            activePh, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0
        }};
        uint16_t regVal = SignalConditioner::encodeProbeRegister(pid, vals[pid]);
        mockHw().uartRxBuffer = makeModbusResponse(tx[0], regVal);
        mockHw().uartRxCursor = 0U;
      }
    };
  };
  installModbusResponder();

  mockHw().millisMs = 1000ULL;
  setup();
  CHECK(!g_node.isWanOnline());
  CHECK(g_node.queue().size() == 0U);

  activePh = 7.12;
  mockHw().millisMs = 1500ULL;
  loop();

  activePh = 7.28;
  mockHw().millisMs = 3500ULL;
  loop();

  CHECK(g_node.queue().size() == 2U);
  CHECK(mockHw().mqttPublished.empty());
  CHECK(mockHw().fsFiles.find("/queue.bin") != mockHw().fsFiles.end());

  // Simulate power-cycle reboot: RAM cleared, flash /queue.bin preserved, WiFi auto-connects on setup()
  const auto persistedFs = mockHw().fsFiles;
  mockHw().reset();
  mockHw().fsFiles = persistedFs;
  mockHw().wifiAutoConnectOnBegin = true;
  mockHw().wifiStatus = 0;
  mockHw().mqttConnectSucceeds = false; // Broker unreachable during setup()
  mockHw().millisMs = 100ULL;
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  g_modbusFramesTotal = 0U;
  g_modbusCrcErrors = 0U;
  activePh = 7.44;
  installModbusResponder();

  setup();
  CHECK(WiFi.status() == WL_CONNECTED);
  CHECK(g_node.isWanOnline());
  CHECK(!g_mqtt.connected());
  // Critical regression check: persisted packets MUST survive setup() when WiFi auto-connects
  CHECK(g_node.queue().size() == 2U);

  // First loop() while MQTT still unreachable queues Boot 2 sample behind Boot 1 records
  mockHw().millisMs = 1600ULL;
  loop();
  CHECK(g_node.queue().size() == 3U);
  CHECK(mockHw().mqttPublished.empty());

  // MQTT broker becomes reachable in loop() -> NBIRTH(0) + 3 chronological replays + 1 live + 1 live
  mockHw().mqttConnectSucceeds = true;
  mockHw().millisMs = 7000ULL;
  loop();
  CHECK(g_mqtt.connected());
  CHECK(g_node.queue().size() == 0U);
  CHECK_NEAR(g_node.queue().capturePct(), 100.0, 1e-6);

  mockHw().millisMs = 9000ULL;
  loop();

  int birthCount = 0;
  std::vector<std::string> ddataPayloads;
  std::vector<int> ddataSeqs;
  for (const auto& pub : mockHw().mqttPublished) {
    if (containsStr(pub.first, "/NBIRTH/")) {
      ++birthCount;
      CHECK(extractJsonIntField(pub.second, "seq") == 0);
    } else if (containsStr(pub.first, "/DDATA/")) {
      ddataPayloads.push_back(pub.second);
      ddataSeqs.push_back(extractJsonIntField(pub.second, "seq"));
    }
  }
  CHECK(birthCount == 1);
  CHECK(ddataPayloads.size() == 5U);
  // Boot 1 uses 5-sample median filter: [7.12] -> 7.12, [7.12, 7.28] -> 7.20; Boot 2 resets filter: [7.44] -> 7.44
  CHECK(containsStr(ddataPayloads[0], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.12"));
  CHECK(containsStr(ddataPayloads[1], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.20"));
  CHECK(containsStr(ddataPayloads[2], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.44"));
  CHECK(containsStr(ddataPayloads[3], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.44"));
  CHECK(containsStr(ddataPayloads[4], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.44"));
  CHECK(containsStr(ddataPayloads[0], "\"timestamp\":1796065201000"));
  CHECK(containsStr(ddataPayloads[1], "\"timestamp\":1796065203000"));

  CHECK(ddataSeqs.size() == 5U);
  CHECK(ddataSeqs[0] == 1);
  for (size_t i = 1U; i < ddataSeqs.size(); ++i) {
    CHECK(ddataSeqs[i] == ((ddataSeqs[i - 1U] + 1) & 0xFF));
  }

  // Verify /queue.bin on flash was updated to empty after replay
  g_node.queue().reset();
  loadQueueFromStorage();
  CHECK(g_node.queue().size() == 0U);

  // Also verify Boot 2 when both WiFi AND MQTT connect during setup(): queue still waits until loop() replay
  mockHw().reset();
  mockHw().wifiAutoConnectOnBegin = false;
  mockHw().wifiStatus = 0;
  mockHw().mqttConnectSucceeds = false;
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  activePh = 7.05;
  installModbusResponder();
  mockHw().millisMs = 1000ULL;
  setup();
  mockHw().millisMs = 1500ULL;
  loop();
  CHECK(g_node.queue().size() == 1U);

  const auto persistedFs2 = mockHw().fsFiles;
  mockHw().reset();
  mockHw().fsFiles = persistedFs2;
  mockHw().wifiAutoConnectOnBegin = true;
  mockHw().wifiStatus = 0;
  mockHw().mqttConnectSucceeds = true; // Connects right inside setup()
  mockHw().millisMs = 100ULL;
  g_node = FirmwareNode("UP_GN_AQUASENSE_01", "NODE-04", 3);
  activePh = 7.39;
  installModbusResponder();
  setup();
  CHECK(g_mqtt.connected());
  CHECK(g_node.queue().size() == 1U); // Must NOT be lost in setup()!

  mockHw().millisMs = 1600ULL;
  loop();
  CHECK(g_node.queue().size() == 0U);
  CHECK_NEAR(g_node.queue().capturePct(), 100.0, 1e-6);
  int boot2Births = 0;
  std::vector<std::string> boot2Payloads;
  std::vector<int> boot2Seqs;
  for (const auto& pub : mockHw().mqttPublished) {
    if (containsStr(pub.first, "/NBIRTH/")) {
      ++boot2Births;
      CHECK(extractJsonIntField(pub.second, "seq") == 0);
    } else if (containsStr(pub.first, "/DDATA/")) {
      boot2Payloads.push_back(pub.second);
      boot2Seqs.push_back(extractJsonIntField(pub.second, "seq"));
    }
  }
  CHECK(boot2Births == 1);
  CHECK(boot2Payloads.size() == 2U); // 1 persisted replay + 1 live
  CHECK(containsStr(boot2Payloads[0], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.05"));
  CHECK(containsStr(boot2Payloads[1], "\"name\":\"pH\",\"dataType\":\"Float\",\"value\":7.39"));
  CHECK(boot2Seqs.size() == 2U);
  CHECK(boot2Seqs[0] == 1 && boot2Seqs[1] == 2);

  g_node.queue().reset();
  loadQueueFromStorage();
  CHECK(g_node.queue().size() == 0U);
}

}  // namespace

int main() {
  testModbusRtuAndCrc16();
  testMedianFilterAndCalibration();
  testBisEvalStateSubScoreAndWqi();
  testBiofoulingSfWiperAndValveInhibit();
  testDryRunInterlockAndRbac();
  testStoreAndForwardWrapAroundAndPayloads();
  testInoLifecycleAndHardwareMocks();
  testM2RegressionsAndRollover();
  testSpiNonOverlapBootOfflineReplayAndControlSchema();
  testRebootWithPersistedQueueAndWifiAutoConnect();

  std::cout << "AquaSense Firmware C++17 Verification: "
            << (g_testsRun - g_testsFailed) << "/" << g_testsRun << " assertions passed.\n";
  if (g_testsFailed > 0) {
    std::cerr << g_testsFailed << " assertion(s) FAILED.\n";
    return 1;
  }
  return 0;
}
