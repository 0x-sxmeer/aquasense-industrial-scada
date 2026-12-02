#ifndef AQUASENSE_FIRMWARE_CORE_H
#define AQUASENSE_FIRMWARE_CORE_H

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <limits>
#include <string>
#include <vector>

namespace aquasense {

enum ParamId : uint8_t {
  PARAM_PH = 0,
  PARAM_TEMP = 1,
  PARAM_TUR = 2,
  PARAM_TDS = 3,
  PARAM_DO = 4,
  PARAM_ORP = 5,
  PARAM_CHL = 6,
  PARAM_FLOW = 7,
  PARAM_COUNT = 8
};

struct ParamSpec {
  const char* key;
  const char* name;
  const char* unit;
  double accLo;
  double accHi;
  double permLo;
  double permHi;
  double weight;
  double noise;
  int decimals;
  bool hasLowerLimit;
  bool hasUpperLimit;
};

inline const std::array<ParamSpec, PARAM_COUNT>& getParamSpecs() {
  static const std::array<ParamSpec, PARAM_COUNT> kSpecs = {{
      {"ph",   "pH",            "",     6.5,   8.5,   6.5,   8.5,    0.25, 0.03, 2, true,  true},
      {"temp", "Temperature",   "degC", 10.0,  30.0,  10.0,  35.0,   0.10, 0.12, 1, true,  true},
      {"tur",  "Turbidity",     "NTU",  0.0,   1.0,   0.0,   5.0,    0.20, 0.06, 2, false, true},
      {"tds",  "TDS",           "mg/L", 0.0,   500.0, 0.0,   2000.0, 0.15, 4.0,  0, false, true},
      {"do",   "Dissolved O2",  "mg/L", 5.0,   14.0,  4.0,   14.0,   0.12, 0.08, 2, true,  true},
      {"orp",  "ORP",           "mV",   250.0, 650.0, 200.0, 750.0,  0.06, 4.0,  0, true,  true},
      {"chl",  "Free Chlorine", "mg/L", 0.20,  1.00,  0.20,  1.00,   0.07, 0.02, 2, true,  true},
      {"flow", "Flow Rate",     "m3/h", 15.0,  500.0, 15.0,  800.0,  0.05, 1.2,  1, true,  true}
  }};
  return kSpecs;
}

inline std::string formatIso8601(uint64_t epochSec) {
  uint64_t days = epochSec / 86400ULL;
  uint64_t rem = epochSec % 86400ULL;
  uint32_t hour = static_cast<uint32_t>(rem / 3600ULL);
  rem %= 3600ULL;
  uint32_t minute = static_cast<uint32_t>(rem / 60ULL);
  uint32_t second = static_cast<uint32_t>(rem % 60ULL);

  // Civil-from-days algorithm (UTC proleptic Gregorian calendar, zero gmtime dependency)
  int64_t z = static_cast<int64_t>(days) + 719468LL;
  int64_t era = (z >= 0 ? z : z - 146096LL) / 146097LL;
  uint64_t doe = static_cast<uint64_t>(z - era * 146097LL);
  uint64_t yoe = (doe - doe / 1460ULL + doe / 36524ULL - doe / 146096ULL) / 365ULL;
  int64_t y = static_cast<int64_t>(yoe) + era * 400LL;
  uint64_t doy = doe - (365ULL * yoe + yoe / 4ULL - yoe / 100ULL);
  uint64_t mp = (5ULL * doy + 2ULL) / 153ULL;
  uint32_t day = static_cast<uint32_t>(doy - (153ULL * mp + 2ULL) / 5ULL + 1ULL);
  uint32_t month = static_cast<uint32_t>(mp < 10ULL ? mp + 3ULL : mp - 9ULL);
  int64_t year = y + (month <= 2U ? 1LL : 0LL);

  char buf[32];
  std::snprintf(buf, sizeof(buf), "%04lld-%02u-%02uT%02u:%02u:%02uZ",
                static_cast<long long>(year), month, day, hour, minute, second);
  return std::string(buf);
}

inline std::string escapeJsonString(const std::string& input) {
  std::string out;
  out.reserve(input.size() + 8);
  for (char c : input) {
    switch (c) {
      case '"':  out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\b': out += "\\b"; break;
      case '\f': out += "\\f"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      default:
        if (static_cast<unsigned char>(c) < 0x20U) {
          char hexBuf[8];
          std::snprintf(hexBuf, sizeof(hexBuf), "\\u%04x", static_cast<unsigned int>(static_cast<unsigned char>(c)));
          out += hexBuf;
        } else {
          out.push_back(c);
        }
        break;
    }
  }
  return out;
}

inline std::string formatFixed(double val, int decimals) {
  if (!std::isfinite(val)) {
    return "0";
  }
  char fmtBuf[16];
  std::snprintf(fmtBuf, sizeof(fmtBuf), "%%.%df", (std::max)(0, (std::min)(6, decimals)));
  char outBuf[64];
  std::snprintf(outBuf, sizeof(outBuf), fmtBuf, val);
  return std::string(outBuf);
}

inline std::string formatRoundedInt(double val) {
  if (!std::isfinite(val)) {
    return "0";
  }
  return std::to_string(static_cast<long long>(std::round(val)));
}

inline std::string formatSensorFixed(double val, int decimals) {
  if (!std::isfinite(val)) {
    return "null";
  }
  return formatFixed(val, decimals);
}

inline std::string formatSensorRoundedInt(double val) {
  if (!std::isfinite(val)) {
    return "null";
  }
  return formatRoundedInt(val);
}

class MedianFilter5 {
 public:
  MedianFilter5() : ring_(), writeIdx_(0), count_(0) {}

  void reset() {
    writeIdx_ = 0;
    count_ = 0;
    ring_.fill(0.0);
  }

  double push(double sample) {
    if (std::isfinite(sample)) {
      ring_[writeIdx_] = sample;
      writeIdx_ = (writeIdx_ + 1U) % 5U;
      if (count_ < 5U) {
        ++count_;
      }
    }
    return current();
  }

  double current() const {
    if (count_ == 0U) {
      return std::numeric_limits<double>::quiet_NaN();
    }
    std::array<double, 5> sorted{};
    for (size_t i = 0; i < count_; ++i) {
      sorted[i] = ring_[i];
    }
    std::sort(sorted.begin(), sorted.begin() + static_cast<std::ptrdiff_t>(count_));
    if ((count_ % 2U) == 1U) {
      return sorted[count_ / 2U];
    }
    return 0.5 * (sorted[count_ / 2U - 1U] + sorted[count_ / 2U]);
  }

  size_t count() const { return count_; }

 private:
  std::array<double, 5> ring_;
  size_t writeIdx_;
  size_t count_;
};

class SignalConditioner {
 public:
  static double median5(const std::array<double, 5>& samples) {
    std::array<double, 5> valid{};
    size_t n = 0;
    for (double v : samples) {
      if (std::isfinite(v)) {
        valid[n++] = v;
      }
    }
    if (n == 0U) {
      return 0.0;
    }
    std::sort(valid.begin(), valid.begin() + static_cast<std::ptrdiff_t>(n));
    if ((n % 2U) == 1U) {
      return valid[n / 2U];
    }
    return 0.5 * (valid[n / 2U - 1U] + valid[n / 2U]);
  }

  static double calibratePh2Point(double voltage,
                                  double v7,
                                  double ph7,
                                  double v2,
                                  double ph2,
                                  double fallbackPh = 7.0) {
    if (!std::isfinite(voltage) || !std::isfinite(v7) || !std::isfinite(ph7) ||
        !std::isfinite(v2) || !std::isfinite(ph2)) {
      return fallbackPh;
    }
    double dv = v2 - v7;
    if (std::fabs(dv) < 1e-6) {
      return fallbackPh;
    }
    double result = ph7 + ((voltage - v7) * (ph2 - ph7)) / dv;
    return (std::max)(0.0, result);
  }

  static double compensateTds25C(double rawTds, double tempC) {
    if (!std::isfinite(rawTds)) {
      return 0.0;
    }
    double effectiveTemp = std::isfinite(tempC) ? tempC : 25.0;
    double denom = 1.0 + 0.02 * (effectiveTemp - 25.0);
    if (denom < 0.1) {
      denom = 0.1;
    }
    double result = rawTds / denom;
    return (std::max)(0.0, result);
  }

  static uint16_t modbusCrc16(const uint8_t* data, size_t len) {
    if (data == nullptr || len == 0U) {
      return 0xFFFFU;
    }
    uint16_t crc = 0xFFFFU;
    for (size_t i = 0; i < len; ++i) {
      crc ^= static_cast<uint16_t>(data[i]);
      for (int bit = 0; bit < 8; ++bit) {
        if ((crc & 0x0001U) != 0U) {
          crc = static_cast<uint16_t>((crc >> 1U) ^ 0xA001U);
        } else {
          crc = static_cast<uint16_t>(crc >> 1U);
        }
      }
    }
    return crc;
  }

  static size_t buildModbusReadHolding(uint8_t slaveAddr,
                                       uint16_t startReg,
                                       uint16_t regCount,
                                       std::array<uint8_t, 8>& outFrame) {
    outFrame[0] = slaveAddr;
    outFrame[1] = 0x03U;
    outFrame[2] = static_cast<uint8_t>((startReg >> 8U) & 0xFFU);
    outFrame[3] = static_cast<uint8_t>(startReg & 0xFFU);
    outFrame[4] = static_cast<uint8_t>((regCount >> 8U) & 0xFFU);
    outFrame[5] = static_cast<uint8_t>(regCount & 0xFFU);
    uint16_t crc = modbusCrc16(outFrame.data(), 6U);
    outFrame[6] = static_cast<uint8_t>(crc & 0xFFU);
    outFrame[7] = static_cast<uint8_t>((crc >> 8U) & 0xFFU);
    return 8U;
  }

  static bool parseModbusReadHoldingResponse(const uint8_t* frame,
                                             size_t len,
                                             uint8_t expectedSlave,
                                             uint16_t expectedRegCount,
                                             std::vector<uint16_t>& outRegs,
                                             uint32_t& crcErrorCount) {
    if (frame == nullptr || len < 7U || expectedRegCount == 0U || expectedRegCount > 125U) {
      ++crcErrorCount;
      return false;
    }
    if (frame[0] != expectedSlave || frame[1] != 0x03U) {
      ++crcErrorCount;
      return false;
    }
    uint8_t byteCount = frame[2];
    if (byteCount != static_cast<uint8_t>(expectedRegCount * 2U) ||
        len != static_cast<size_t>(5U + byteCount)) {
      ++crcErrorCount;
      return false;
    }
    uint16_t expectedCrc = modbusCrc16(frame, len - 2U);
    uint16_t actualCrc = static_cast<uint16_t>(frame[len - 2U]) |
                         static_cast<uint16_t>(static_cast<uint16_t>(frame[len - 1U]) << 8U);
    if (expectedCrc != actualCrc) {
      ++crcErrorCount;
      return false;
    }
    outRegs.clear();
    outRegs.reserve(expectedRegCount);
    for (uint16_t i = 0; i < expectedRegCount; ++i) {
      size_t offset = 3U + static_cast<size_t>(i) * 2U;
      uint16_t reg = static_cast<uint16_t>((static_cast<uint16_t>(frame[offset]) << 8U) |
                                           static_cast<uint16_t>(frame[offset + 1U]));
      outRegs.push_back(reg);
    }
    return true;
  }

  static uint16_t encodeProbeRegister(ParamId id, double engVal) {
    if (!std::isfinite(engVal)) {
      return 0U;
    }
    switch (id) {
      case PARAM_PH:   return static_cast<uint16_t>(std::round((std::max)(0.0, engVal) * 100.0));
      case PARAM_TEMP: {
        int16_t s = static_cast<int16_t>(std::round(engVal * 10.0));
        return static_cast<uint16_t>(s);
      }
      case PARAM_TUR:  return static_cast<uint16_t>(std::round((std::max)(0.0, engVal) * 100.0));
      case PARAM_TDS:  return static_cast<uint16_t>(std::round((std::max)(0.0, engVal)));
      case PARAM_DO:   return static_cast<uint16_t>(std::round((std::max)(0.0, engVal) * 100.0));
      case PARAM_ORP: {
        int16_t s = static_cast<int16_t>(std::round(engVal));
        return static_cast<uint16_t>(s);
      }
      case PARAM_CHL:  return static_cast<uint16_t>(std::round((std::max)(0.0, engVal) * 100.0));
      case PARAM_FLOW: return static_cast<uint16_t>(std::round((std::max)(0.0, engVal) * 10.0));
      default:         return 0U;
    }
  }

  static double decodeProbeRegister(ParamId id, uint16_t rawReg) {
    switch (id) {
      case PARAM_PH:   return static_cast<double>(rawReg) / 100.0;
      case PARAM_TEMP: return static_cast<double>(static_cast<int16_t>(rawReg)) / 10.0;
      case PARAM_TUR:  return static_cast<double>(rawReg) / 100.0;
      case PARAM_TDS:  return static_cast<double>(rawReg);
      case PARAM_DO:   return static_cast<double>(rawReg) / 100.0;
      case PARAM_ORP:  return static_cast<double>(static_cast<int16_t>(rawReg));
      case PARAM_CHL:  return static_cast<double>(rawReg) / 100.0;
      case PARAM_FLOW: return static_cast<double>(rawReg) / 10.0;
      default:         return 0.0;
    }
  }
};

struct AiDiagnostics {
  std::array<double, PARAM_COUNT> zScores{};
  std::array<double, PARAM_COUNT> variances{};
  std::array<bool, PARAM_COUNT> biofouled{};
  double mahalanobisDm = 0.0;
  int flatlineParamIdx = -1;
  std::string flatlineParamName;
  std::string diagnosis = "Nominal Process";
  int confidence = 96;
  int breachedCount = 0;
};

class ComplianceAndAiEngine {
 public:
  ComplianceAndAiEngine() : window_(), counts_(), heads_() { reset(); }

  void reset() {
    for (size_t c = 0; c < PARAM_COUNT; ++c) {
      window_[c].fill(0.0);
      counts_[c] = 0U;
      heads_[c] = 0U;
    }
  }

  static int evalState(ParamId id, double v) {
    if (!std::isfinite(v)) {
      return 2;
    }
    const auto& spec = getParamSpecs()[id];
    if (v < spec.permLo || v > spec.permHi) {
      return 2;
    }
    if (v < spec.accLo || v > spec.accHi) {
      return 1;
    }
    double margin = 0.08 * (spec.accHi - spec.accLo);
    constexpr double kEps = 1e-9;
    if (spec.hasLowerLimit && spec.accLo == spec.permLo && v < (spec.accLo + margin - kEps)) {
      return 1;
    }
    if (spec.hasUpperLimit && spec.accHi == spec.permHi && v > (spec.accHi - margin + kEps)) {
      return 1;
    }
    return 0;
  }

  static double subScore(ParamId id, double v) {
    if (!std::isfinite(v)) {
      return 0.0;
    }
    int s = evalState(id, v);
    if (s == 0) {
      return 100.0;
    }
    if (s == 1) {
      return 75.0;
    }
    const auto& spec = getParamSpecs()[id];
    double span = (std::max)(1.0, spec.permHi - spec.permLo);
    double dev = (v > spec.permHi) ? (v - spec.permHi) : (spec.permLo - v);
    double halfScale = 0.5 * span;
    if (v < spec.permLo && spec.permLo > 0.0) {
      halfScale = (std::min)(halfScale, (std::max)(0.05, 0.5 * spec.permLo));
    }
    double ratio = (std::min)(1.0, dev / halfScale);
    return (std::max)(0.0, 60.0 * (1.0 - ratio));
  }

  static void computeWqi(const std::array<double, PARAM_COUNT>& vals,
                         double& outFloatQ,
                         int& outRoundedWqi) {
    const auto& specs = getParamSpecs();
    double q = 0.0;
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      ParamId id = static_cast<ParamId>(i);
      q += specs[i].weight * subScore(id, vals[i]);
    }
    q = (std::max)(0.0, (std::min)(100.0, q));
    outFloatQ = q;
    outRoundedWqi = static_cast<int>(std::round(q));
  }

  static double computeNonBiofouledWqi(const std::array<double, PARAM_COUNT>& vals,
                                       const std::array<bool, PARAM_COUNT>& biofouled) {
    const auto& specs = getParamSpecs();
    double weightedSum = 0.0;
    double totalWeight = 0.0;
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      if (biofouled[i]) {
        continue;
      }
      ParamId id = static_cast<ParamId>(i);
      weightedSum += specs[i].weight * subScore(id, vals[i]);
      totalWeight += specs[i].weight;
    }
    if (totalWeight <= 0.0) {
      return 100.0;
    }
    double q = weightedSum / totalWeight;
    return (std::max)(0.0, (std::min)(100.0, q));
  }

  void analyzeAndPush(const std::array<double, PARAM_COUNT>& vals,
                      std::array<int, PARAM_COUNT>& outStates,
                      AiDiagnostics& outAi) {
    const auto& specs = getParamSpecs();
    outAi = AiDiagnostics{};
    double sumSq = 0.0;

    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      ParamId id = static_cast<ParamId>(i);
      double v = vals[i];
      outStates[i] = evalState(id, v);

      // Compute Z-score against prior window when N >= 8
      double z = 0.0;
      if (counts_[i] >= 8U && std::isfinite(v)) {
        double mean = 0.0;
        for (size_t k = 0; k < counts_[i]; ++k) {
          mean += window_[i][k];
        }
        mean /= static_cast<double>(counts_[i]);
        double varPrior = 0.0;
        for (size_t k = 0; k < counts_[i]; ++k) {
          double d = window_[i][k] - mean;
          varPrior += d * d;
        }
        varPrior /= static_cast<double>(counts_[i]);
        double denom = (std::max)(std::sqrt(varPrior), specs[i].noise);
        z = (v - mean) / denom;
      }
      outAi.zScores[i] = z;
      sumSq += z * z;

      // Push finite sample into 20-sample rolling window
      if (std::isfinite(v)) {
        window_[i][heads_[i]] = v;
        heads_[i] = (heads_[i] + 1U) % 20U;
        if (counts_[i] < 20U) {
          ++counts_[i];
        }
      }

      // Compute updated variance for biofouling flatline check (N >= 10 consecutive & 20-sample)
      double varNow = specs[i].noise * specs[i].noise;
      if (counts_[i] >= 8U) {
        double meanNow = 0.0;
        for (size_t k = 0; k < counts_[i]; ++k) {
          meanNow += window_[i][k];
        }
        meanNow /= static_cast<double>(counts_[i]);
        double s2 = 0.0;
        for (size_t k = 0; k < counts_[i]; ++k) {
          double d = window_[i][k] - meanNow;
          s2 += d * d;
        }
        varNow = s2 / static_cast<double>(counts_[i]);
      }
      if (counts_[i] >= 10U && id != PARAM_FLOW) {
        double mean10 = 0.0;
        for (size_t k = 0U; k < 10U; ++k) {
          size_t idx10 = (heads_[i] + 20U - 1U - k) % 20U;
          mean10 += window_[i][idx10];
        }
        mean10 /= 10.0;
        double s2_10 = 0.0;
        for (size_t k = 0U; k < 10U; ++k) {
          size_t idx10 = (heads_[i] + 20U - 1U - k) % 20U;
          double d = window_[i][idx10] - mean10;
          s2_10 += d * d;
        }
        double var10 = s2_10 / 10.0;
        if (var10 < 1e-7) {
          varNow = var10;
        }
      }
      outAi.variances[i] = varNow;

      bool isFlat = (counts_[i] >= 10U) && (varNow < 1e-7) && (id != PARAM_FLOW);
      outAi.biofouled[i] = isFlat;
      if (isFlat && outAi.flatlineParamIdx < 0) {
        outAi.flatlineParamIdx = static_cast<int>(i);
        outAi.flatlineParamName = specs[i].name;
      }

      if (std::fabs(z) > 2.5 || outStates[i] == 2) {
        ++outAi.breachedCount;
      }
    }

    outAi.mahalanobisDm = std::sqrt(sumSq / static_cast<double>(PARAM_COUNT));

    // Count biofouled channels and non-biofouled breached channels
    int biofouledCount = 0;
    int nonBiofouledBreaches = 0;
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      if (outAi.biofouled[i]) {
        ++biofouledCount;
      } else if (std::fabs(outAi.zScores[i]) > 2.5 || outStates[i] == 2) {
        ++nonBiofouledBreaches;
      }
    }

    if (outAi.flatlineParamIdx >= 0 &&
        (nonBiofouledBreaches == 0 || (biofouledCount == 1 && nonBiofouledBreaches <= 1))) {
      outAi.diagnosis = std::string("Sensor Biofouling / ") + outAi.flatlineParamName + " Flatline Fault";
      outAi.confidence = 94;
    } else if (outAi.breachedCount >= 2 || outAi.mahalanobisDm > 2.2) {
      outAi.diagnosis = "Correlated Contamination Event";
      outAi.confidence = (std::min)(99, static_cast<int>(std::round(82.0 + 5.0 * outAi.mahalanobisDm)));
    } else {
      outAi.diagnosis = "Nominal Process";
      outAi.confidence = 96;
    }
  }

 private:
  std::array<std::array<double, 20>, PARAM_COUNT> window_;
  std::array<size_t, PARAM_COUNT> counts_;
  std::array<size_t, PARAM_COUNT> heads_;
};

struct PlcState {
  bool autoMode = true;
  bool valveDiverted = false;
  int dosingPct = 20;
  int blowerPct = 45;
  bool wiperActive = false;
  uint32_t wiperRemainingSec = 0;
  bool dryRunTripped = false;
  uint32_t wdtBeat = 0;
};

struct ControlCommand {
  std::string actor;
  bool hasActor = false;
  bool hasMode = false;
  bool autoMode = true;
  bool hasValveDiverted = false;
  bool valveDiverted = false;
  bool hasDosingPct = false;
  int dosingPct = 0;
  bool hasBlowerPct = false;
  int blowerPct = 0;
  bool hasTriggerWiper = false;
  bool triggerWiper = false;
  bool hasDryRunActive = false;
  bool dryRunActive = false;
};

class PlcInterlockController {
 public:
  PlcInterlockController() : state_(), wiperStartMs_(0), sfLatched_(false), simDryRunActive_(false) {}

  void startWiper(uint64_t nowMs) {
    if (!state_.wiperActive) {
      state_.wiperActive = true;
      state_.wiperRemainingSec = 5U;
      wiperStartMs_ = nowMs;
    }
  }

  bool updateWiper(uint64_t nowMs) {
    if (!state_.wiperActive) {
      state_.wiperRemainingSec = 0U;
      return false;
    }
    uint32_t elapsed = static_cast<uint32_t>(nowMs) - static_cast<uint32_t>(wiperStartMs_);
    if (elapsed >= 5000U) {
      state_.wiperActive = false;
      state_.wiperRemainingSec = 0U;
      return true;
    }
    uint32_t remMs = 5000U - elapsed;
    state_.wiperRemainingSec = (remMs + 999U) / 1000U;
    return false;
  }

  void step(const std::array<double, PARAM_COUNT>& vals,
            const std::array<int, PARAM_COUNT>& states,
            const AiDiagnostics& ai,
            uint64_t nowMs) {
    ++state_.wdtBeat;
    updateWiper(nowMs);

    bool sfDetected = (ai.flatlineParamIdx >= 0);
    if (sfDetected) {
      if (!state_.wiperActive && !sfLatched_) {
        startWiper(nowMs);
        sfLatched_ = true;
      }
    } else {
      sfLatched_ = false;
    }

    double flow = vals[PARAM_FLOW];
    state_.dryRunTripped = simDryRunActive_ || (!std::isfinite(flow) || flow < 15.0);

    if (state_.autoMode) {
      double nonBiofouledWqi = ComplianceAndAiEngine::computeNonBiofouledWqi(vals, ai.biofouled);
      bool anyNonBioCrit = false;
      for (size_t i = 0; i < PARAM_COUNT; ++i) {
        if ((states[i] == 2) && !ai.biofouled[i]) {
          anyNonBioCrit = true;
          break;
        }
      }
      state_.valveDiverted = (nonBiofouledWqi < 60.0) || anyNonBioCrit;

      if (state_.dryRunTripped) {
        state_.dosingPct = 0;
        state_.blowerPct = 0;
      } else {
        double turVal = std::isfinite(vals[PARAM_TUR]) ? vals[PARAM_TUR] : 0.0;
        double doVal = std::isfinite(vals[PARAM_DO]) ? vals[PARAM_DO] : 6.5;
        int rawDose = static_cast<int>(std::round(15.0 + turVal * 12.0));
        int rawBlow = static_cast<int>(std::round(doVal < 5.5 ? 85.0 : 45.0));
        state_.dosingPct = (std::min)(100, (std::max)(10, rawDose));
        state_.blowerPct = (std::min)(100, (std::max)(25, rawBlow));
      }
    } else {
      if (state_.dryRunTripped) {
        state_.dosingPct = 0;
        state_.blowerPct = 0;
      }
    }
  }

  bool applyControlCommand(const ControlCommand& cmd,
                           double currentFlow,
                           uint64_t nowMs,
                           std::string* outError = nullptr,
                           double currentTur = 0.0,
                           double currentDo = 6.5) {
    bool targetAuto = cmd.hasMode ? cmd.autoMode : state_.autoMode;
    bool returningToAutoNormal = (!state_.autoMode) && targetAuto &&
                                 cmd.hasValveDiverted && (!cmd.valveDiverted) &&
                                 (!cmd.hasDosingPct) && (!cmd.hasBlowerPct);
    bool manualOverrideRequested =
        cmd.hasValveDiverted || cmd.hasDosingPct || cmd.hasBlowerPct;
    if (targetAuto && manualOverrideRequested && !returningToAutoNormal) {
      if (outError != nullptr) {
        *outError = "Manual actuator override blocked while in AUTO SCADA mode";
      }
      return false;
    }

    if (cmd.hasMode) {
      state_.autoMode = cmd.autoMode;
      if (returningToAutoNormal) {
        state_.valveDiverted = false;
      }
    }
    if (cmd.hasDryRunActive) {
      simDryRunActive_ = cmd.dryRunActive;
    }
    if (!state_.autoMode) {
      if (cmd.hasValveDiverted) {
        state_.valveDiverted = cmd.valveDiverted;
      }
      if (cmd.hasDosingPct) {
        state_.dosingPct = (std::min)(100, (std::max)(0, cmd.dosingPct));
      }
      if (cmd.hasBlowerPct) {
        state_.blowerPct = (std::min)(100, (std::max)(0, cmd.blowerPct));
      }
    }
    if (cmd.hasTriggerWiper && cmd.triggerWiper) {
      startWiper(nowMs);
    }
    state_.dryRunTripped = simDryRunActive_ || (!std::isfinite(currentFlow) || currentFlow < 15.0);
    if (state_.dryRunTripped) {
      state_.dosingPct = 0;
      state_.blowerPct = 0;
    } else if (state_.autoMode && cmd.hasDryRunActive && !cmd.dryRunActive) {
      double turVal = std::isfinite(currentTur) ? currentTur : 0.0;
      double doVal = std::isfinite(currentDo) ? currentDo : 6.5;
      int rawDose = static_cast<int>(std::round(15.0 + turVal * 12.0));
      int rawBlow = static_cast<int>(std::round(doVal < 5.5 ? 85.0 : 45.0));
      state_.dosingPct = (std::min)(100, (std::max)(10, rawDose));
      state_.blowerPct = (std::min)(100, (std::max)(25, rawBlow));
    }
    return true;
  }

  const PlcState& state() const { return state_; }
  PlcState& mutableState() { return state_; }

 private:
  PlcState state_;
  uint64_t wiperStartMs_;
  bool sfLatched_;
  bool simDryRunActive_;
};

struct BufferedRecord {
  uint64_t epochMs = 0;
  char tsIso[32]{};
  std::array<double, PARAM_COUNT> values{};
  int wqi = 100;
  bool tamperBreached = false;
  bool valveDiverted = false;
};

template <size_t Capacity = 128>
class StoreForwardQueue {
 public:
  StoreForwardQueue()
      : ring_(),
        head_(0),
        tail_(0),
        count_(0),
        droppedCount_(0),
        totalGenerated_(0),
        totalDelivered_(0) {}

  void reset() {
    head_ = 0;
    tail_ = 0;
    count_ = 0;
    droppedCount_ = 0;
    totalGenerated_ = 0;
    totalDelivered_ = 0;
  }

  void recordOnlineDelivery() {
    ++totalGenerated_;
    ++totalDelivered_;
  }

  void enqueueOffline(const BufferedRecord& rec) {
    ++totalGenerated_;
    if (count_ == Capacity) {
      ring_[head_] = rec;
      head_ = (head_ + 1U) % Capacity;
      tail_ = (tail_ + 1U) % Capacity;
      ++droppedCount_;
    } else {
      ring_[tail_] = rec;
      tail_ = (tail_ + 1U) % Capacity;
      ++count_;
    }
  }

  bool popOldest(BufferedRecord& outRec) {
    if (count_ == 0U) {
      return false;
    }
    outRec = ring_[head_];
    head_ = (head_ + 1U) % Capacity;
    --count_;
    return true;
  }

  bool peekOldest(BufferedRecord& outRec) const {
    return peekAt(0U, outRec);
  }

  bool commitOldestDelivered() {
    BufferedRecord rec;
    if (!popOldest(rec)) {
      return false;
    }
    ++totalDelivered_;
    return true;
  }

  size_t replayBatch(size_t maxBatch, std::vector<BufferedRecord>& outReplayed) {
    outReplayed.clear();
    size_t n = 0;
    while (n < maxBatch && count_ > 0U) {
      BufferedRecord rec;
      if (popOldest(rec)) {
        outReplayed.push_back(rec);
        ++totalDelivered_;
        ++n;
      }
    }
    return n;
  }

  size_t replayAll(std::vector<BufferedRecord>& outReplayed) {
    return replayBatch(count_, outReplayed);
  }

  bool peekAt(size_t chronologicalIndex, BufferedRecord& outRec) const {
    if (chronologicalIndex >= count_) {
      return false;
    }
    size_t idx = (head_ + chronologicalIndex) % Capacity;
    outRec = ring_[idx];
    return true;
  }

  size_t size() const { return count_; }
  constexpr size_t capacity() const { return Capacity; }
  uint64_t droppedCount() const { return droppedCount_; }
  uint64_t totalGenerated() const { return totalGenerated_; }
  uint64_t totalDelivered() const { return totalDelivered_; }

  double capturePct() const {
    if (totalGenerated_ == 0ULL) {
      return 100.0;
    }
    return (static_cast<double>(totalDelivered_) / static_cast<double>(totalGenerated_)) * 100.0;
  }

  void serializeBinary(std::vector<uint8_t>& outBytes) const {
    outBytes.clear();
    // Header: magic(4) + ver(4) + count(4) + totalGen(8) + totalDel(8) + dropped(8) = 36 bytes
    const uint32_t magic = 0x41515346U;
    const uint32_t version = 1U;
    const uint32_t cnt = static_cast<uint32_t>(count_);
    appendU32(outBytes, magic);
    appendU32(outBytes, version);
    appendU32(outBytes, cnt);
    appendU64(outBytes, totalGenerated_);
    appendU64(outBytes, totalDelivered_);
    appendU64(outBytes, droppedCount_);
    for (size_t i = 0; i < count_; ++i) {
      BufferedRecord rec;
      peekAt(i, rec);
      const uint8_t* raw = reinterpret_cast<const uint8_t*>(&rec);
      outBytes.insert(outBytes.end(), raw, raw + sizeof(BufferedRecord));
    }
    uint16_t crc = SignalConditioner::modbusCrc16(outBytes.data(), outBytes.size());
    outBytes.push_back(static_cast<uint8_t>(crc & 0xFFU));
    outBytes.push_back(static_cast<uint8_t>((crc >> 8U) & 0xFFU));
  }

  bool deserializeBinary(const uint8_t* data, size_t len) {
    if (data == nullptr || len < 38U) {
      return false;
    }
    uint16_t expectedCrc = SignalConditioner::modbusCrc16(data, len - 2U);
    uint16_t actualCrc = static_cast<uint16_t>(data[len - 2U]) |
                         static_cast<uint16_t>(static_cast<uint16_t>(data[len - 1U]) << 8U);
    if (expectedCrc != actualCrc) {
      return false;
    }
    uint32_t magic = readU32(data + 0U);
    uint32_t version = readU32(data + 4U);
    uint32_t cnt = readU32(data + 8U);
    if (magic != 0x41515346U || version != 1U || cnt > Capacity) {
      return false;
    }
    size_t expectedLen = 36U + static_cast<size_t>(cnt) * sizeof(BufferedRecord) + 2U;
    if (len != expectedLen) {
      return false;
    }
    reset();
    totalGenerated_ = readU64(data + 12U);
    totalDelivered_ = readU64(data + 20U);
    droppedCount_ = readU64(data + 28U);
    for (uint32_t i = 0; i < cnt; ++i) {
      BufferedRecord rec;
      std::memcpy(&rec, data + 36U + static_cast<size_t>(i) * sizeof(BufferedRecord), sizeof(BufferedRecord));
      ring_[i] = rec;
    }
    head_ = 0U;
    tail_ = cnt % Capacity;
    count_ = cnt;
    return true;
  }

 private:
  static void appendU32(std::vector<uint8_t>& buf, uint32_t v) {
    for (int i = 0; i < 4; ++i) {
      buf.push_back(static_cast<uint8_t>((v >> (i * 8)) & 0xFFU));
    }
  }
  static void appendU64(std::vector<uint8_t>& buf, uint64_t v) {
    for (int i = 0; i < 8; ++i) {
      buf.push_back(static_cast<uint8_t>((v >> (i * 8)) & 0xFFU));
    }
  }
  static uint32_t readU32(const uint8_t* p) {
    uint32_t v = 0;
    for (int i = 0; i < 4; ++i) {
      v |= (static_cast<uint32_t>(p[i]) << (i * 8));
    }
    return v;
  }
  static uint64_t readU64(const uint8_t* p) {
    uint64_t v = 0;
    for (int i = 0; i < 8; ++i) {
      v |= (static_cast<uint64_t>(p[i]) << (i * 8));
    }
    return v;
  }

  std::array<BufferedRecord, Capacity> ring_;
  size_t head_;
  size_t tail_;
  size_t count_;
  uint64_t droppedCount_;
  uint64_t totalGenerated_;
  uint64_t totalDelivered_;
};

namespace detail {

class MiniJsonParser {
 public:
  explicit MiniJsonParser(const std::string& src) : s_(src), pos_(0) {}

  bool parseControl(ControlCommand& outCmd) {
    outCmd = ControlCommand{};
    skipWs();
    if (!consume('{')) {
      return false;
    }
    skipWs();
    if (peek() == '}') {
      return false; // Empty control payload is invalid
    }
    bool first = true;
    bool hasModeStr = false;
    bool modeAuto = true;
    bool hasAutoBool = false;
    bool autoBool = true;
    std::vector<std::string> seenUnknownKeys;
    while (true) {
      if (!first) {
        skipWs();
        if (consume('}')) {
          break;
        }
        if (!consume(',')) {
          return false;
        }
      }
      first = false;
      skipWs();
      std::string key;
      if (!parseString(key)) {
        return false;
      }
      skipWs();
      if (!consume(':')) {
        return false;
      }
      skipWs();
      if (key == "actor") {
        if (outCmd.hasActor) {
          return false;
        }
        std::string val;
        if (!parseString(val)) {
          return false;
        }
        outCmd.hasActor = true;
        outCmd.actor = val;
      } else if (key == "mode") {
        if (hasModeStr) {
          return false;
        }
        std::string val;
        if (!parseString(val)) {
          return false;
        }
        if (val == "AUTO SCADA" || val == "AUTO") {
          hasModeStr = true;
          modeAuto = true;
        } else if (val == "MANUAL OVERRIDE" || val == "MANUAL") {
          hasModeStr = true;
          modeAuto = false;
        } else {
          return false;
        }
      } else if (key == "autoMode") {
        if (hasAutoBool) {
          return false;
        }
        bool b = false;
        if (!parseBool(b)) {
          return false;
        }
        hasAutoBool = true;
        autoBool = b;
      } else if (key == "valveDiverted") {
        if (outCmd.hasValveDiverted) {
          return false;
        }
        bool b = false;
        if (!parseBool(b)) {
          return false;
        }
        outCmd.hasValveDiverted = true;
        outCmd.valveDiverted = b;
      } else if (key == "dosingPct") {
        if (outCmd.hasDosingPct) {
          return false;
        }
        int n = 0;
        if (!parseInt(n) || n < 0 || n > 100) {
          return false;
        }
        outCmd.hasDosingPct = true;
        outCmd.dosingPct = n;
      } else if (key == "blowerPct") {
        if (outCmd.hasBlowerPct) {
          return false;
        }
        int n = 0;
        if (!parseInt(n) || n < 0 || n > 100) {
          return false;
        }
        outCmd.hasBlowerPct = true;
        outCmd.blowerPct = n;
      } else if (key == "triggerWiper") {
        if (outCmd.hasTriggerWiper) {
          return false;
        }
        bool b = false;
        if (!parseBool(b)) {
          return false;
        }
        outCmd.hasTriggerWiper = true;
        outCmd.triggerWiper = b;
      } else if (key == "dryRunActive") {
        if (outCmd.hasDryRunActive) {
          return false;
        }
        bool b = false;
        if (!parseBool(b)) {
          return false;
        }
        outCmd.hasDryRunActive = true;
        outCmd.dryRunActive = b;
      } else {
        if (std::find(seenUnknownKeys.begin(), seenUnknownKeys.end(), key) != seenUnknownKeys.end()) {
          return false;
        }
        seenUnknownKeys.push_back(key);
        if (!skipValue(0)) {
          return false;
        }
      }
    }
    skipWs();
    if (pos_ != s_.size()) {
      return false;
    }
    if (hasModeStr && hasAutoBool && modeAuto != autoBool) {
      return false;
    }
    if (hasModeStr || hasAutoBool) {
      outCmd.hasMode = true;
      outCmd.autoMode = hasModeStr ? modeAuto : autoBool;
    }
    return true;
  }

 private:
  void skipWs() {
    while (pos_ < s_.size() &&
           (s_[pos_] == ' ' || s_[pos_] == '\t' || s_[pos_] == '\r' || s_[pos_] == '\n')) {
      ++pos_;
    }
  }
  char peek() const { return pos_ < s_.size() ? s_[pos_] : '\0'; }
  bool consume(char ch) {
    if (pos_ < s_.size() && s_[pos_] == ch) {
      ++pos_;
      return true;
    }
    return false;
  }
  bool parseString(std::string& out) {
    if (!consume('"')) {
      return false;
    }
    out.clear();
    while (pos_ < s_.size()) {
      char c = s_[pos_++];
      if (c == '"') {
        return true;
      }
      if (c == '\\') {
        if (pos_ >= s_.size()) {
          return false;
        }
        char esc = s_[pos_++];
        switch (esc) {
          case '"':  out.push_back('"'); break;
          case '\\': out.push_back('\\'); break;
          case '/':  out.push_back('/'); break;
          case 'b':  out.push_back('\b'); break;
          case 'f':  out.push_back('\f'); break;
          case 'n':  out.push_back('\n'); break;
          case 'r':  out.push_back('\r'); break;
          case 't':  out.push_back('\t'); break;
          default:   return false;
        }
      } else if (static_cast<unsigned char>(c) < 0x20U) {
        return false;
      } else {
        out.push_back(c);
      }
    }
    return false;
  }
  bool parseBool(bool& out) {
    if (s_.compare(pos_, 4U, "true") == 0) {
      pos_ += 4U;
      out = true;
      return true;
    }
    if (s_.compare(pos_, 5U, "false") == 0) {
      pos_ += 5U;
      out = false;
      return true;
    }
    return false;
  }
  bool parseInt(int& out) {
    size_t start = pos_;
    if (pos_ < s_.size() && s_[pos_] == '-') {
      ++pos_;
    }
    if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') {
      return false;
    }
    int64_t val = 0;
    bool neg = (s_[start] == '-');
    size_t digitsStart = neg ? start + 1U : start;
    for (size_t i = digitsStart; i < s_.size() && s_[i] >= '0' && s_[i] <= '9'; ++i) {
      val = val * 10 + (s_[i] - '0');
      if (val > 1000000LL) {
        return false;
      }
      pos_ = i + 1U;
    }
    if (pos_ < s_.size() && (s_[pos_] == '.' || s_[pos_] == 'e' || s_[pos_] == 'E')) {
      return false;
    }
    out = static_cast<int>(neg ? -val : val);
    return true;
  }
  bool skipValue(int depth = 0) {
    if (depth > 8) {
      return false;
    }
    skipWs();
    char c = peek();
    if (c == '"') {
      std::string dummy;
      return parseString(dummy);
    }
    if (c == 't' || c == 'f') {
      bool b = false;
      return parseBool(b);
    }
    if (s_.compare(pos_, 4U, "null") == 0) {
      pos_ += 4U;
      return true;
    }
    if (c == '{') {
      ++pos_;
      skipWs();
      if (consume('}')) {
        return true;
      }
      while (true) {
        skipWs();
        std::string k;
        if (!parseString(k)) return false;
        skipWs();
        if (!consume(':')) return false;
        if (!skipValue(depth + 1)) return false;
        skipWs();
        if (consume('}')) return true;
        if (!consume(',')) return false;
      }
    }
    if (c == '[') {
      ++pos_;
      skipWs();
      if (consume(']')) {
        return true;
      }
      while (true) {
        if (!skipValue(depth + 1)) return false;
        skipWs();
        if (consume(']')) return true;
        if (!consume(',')) return false;
      }
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
      if (c == '-') ++pos_;
      if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') return false;
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') ++pos_;
      if (pos_ < s_.size() && s_[pos_] == '.') {
        ++pos_;
        if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') return false;
        while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') ++pos_;
      }
      if (pos_ < s_.size() && (s_[pos_] == 'e' || s_[pos_] == 'E')) {
        ++pos_;
        if (pos_ < s_.size() && (s_[pos_] == '+' || s_[pos_] == '-')) ++pos_;
        if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') return false;
        while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') ++pos_;
      }
      return true;
    }
    return false;
  }

  const std::string& s_;
  size_t pos_;
};

}  // namespace detail

class FirmwareNode {
 public:
  FirmwareNode(const std::string& stationId = "UP_GN_AQUASENSE_01",
               const std::string& nodeId = "NODE-04",
               int nodeIndex = 3)
      : stationId_(stationId),
        nodeId_(nodeId),
        nodeIndex_(nodeIndex),
        values_{{7.35, 24.5, 0.85, 295.0, 6.80, 390.0, 0.48, 84.0}},
        states_{{0, 0, 0, 0, 0, 0, 0, 0}},
        q_(100.0),
        wqi_(100),
        ai_(),
        plc_(),
        queue_(),
        medianFilters_(),
        compliance_(),
        wanOnline_(true),
        tamperBreached_(false),
        epochSec_(1796065200ULL),
        nowMs_(0ULL),
        sparkplugSeq_(0U),
        bdSeq_(1ULL),
        crcErrorCount_(0U),
        totalModbusFrames_(0U) {}

  void processSample(const std::array<double, PARAM_COUNT>& rawSamples,
                     uint64_t epochSec,
                     uint64_t nowMs,
                     bool useMedianFilter = true,
                     bool advanceSeq = true) {
    epochSec_ = epochSec;
    nowMs_ = nowMs;
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      double v = rawSamples[i];
      if (useMedianFilter) {
        v = medianFilters_[i].push(v);
      }
      ParamId id = static_cast<ParamId>(i);
      if (std::isfinite(v) && id != PARAM_TEMP && id != PARAM_ORP) {
        values_[i] = (std::max)(0.0, v);
      } else {
        values_[i] = v;
      }
    }

    compliance_.analyzeAndPush(values_, states_, ai_);
    ComplianceAndAiEngine::computeWqi(values_, q_, wqi_);
    plc_.step(values_, states_, ai_, nowMs);

    if (wanOnline_ && queue_.size() == 0U) {
      queue_.recordOnlineDelivery();
    } else {
      queue_.enqueueOffline(makeBufferedRecord());
    }
    if (advanceSeq) {
      sparkplugSeq_ = (sparkplugSeq_ + 1U) & 0xFFU;
    }
  }

  void setWanOnlineState(bool online) {
    wanOnline_ = online;
  }

  void resetSparkplugSeq(uint32_t seq = 0U) {
    sparkplugSeq_ = seq & 0xFFU;
  }

  void advanceSparkplugSeq() {
    sparkplugSeq_ = (sparkplugSeq_ + 1U) & 0xFFU;
  }

  void setWanOnline(bool online, std::vector<BufferedRecord>* outReplayed = nullptr) {
    wanOnline_ = online;
    if (online && queue_.size() > 0U) {
      std::vector<BufferedRecord> localReplayed;
      queue_.replayAll(localReplayed);
      if (outReplayed != nullptr) {
        *outReplayed = localReplayed;
      }
    }
  }

  void setTamperBreached(bool breached) { tamperBreached_ = breached; }
  bool isTamperBreached() const { return tamperBreached_; }
  bool isWanOnline() const { return wanOnline_; }

  void setCrcStats(uint32_t totalFrames, uint32_t crcErrors) {
    totalModbusFrames_ = totalFrames;
    crcErrorCount_ = crcErrors;
  }
  uint32_t crcErrorCount() const { return crcErrorCount_; }
  uint32_t totalModbusFrames() const { return totalModbusFrames_; }

  const std::array<double, PARAM_COUNT>& values() const { return values_; }
  const std::array<int, PARAM_COUNT>& states() const { return states_; }
  double q() const { return q_; }
  int wqi() const { return wqi_; }
  const AiDiagnostics& ai() const { return ai_; }
  const PlcState& plc() const { return plc_.state(); }
  PlcInterlockController& plcController() { return plc_; }
  StoreForwardQueue<128>& queue() { return queue_; }
  const StoreForwardQueue<128>& queue() const { return queue_; }
  uint32_t sparkplugSeq() const { return sparkplugSeq_; }
  uint64_t bdSeq() const { return bdSeq_; }

  std::string handleControlJson(const std::string& body, uint64_t nowMs, int& outHttpStatus) {
    nowMs_ = nowMs;
    ControlCommand cmd;
    detail::MiniJsonParser parser(body);
    if (!parser.parseControl(cmd)) {
      outHttpStatus = 400;
      return "{\"status\":\"error\",\"code\":400,\"message\":\"Invalid or malformed control JSON\"}";
    }
    if (!cmd.hasActor || (cmd.actor != "operator" && cmd.actor != "Plant Operator")) {
      outHttpStatus = 403;
      return "{\"status\":\"error\",\"code\":403,\"message\":\"Forbidden: operator role required\"}";
    }
    std::string errMsg;
    if (!plc_.applyControlCommand(
            cmd, values_[PARAM_FLOW], nowMs, &errMsg, values_[PARAM_TUR], values_[PARAM_DO])) {
      outHttpStatus = 409;
      return std::string("{\"status\":\"error\",\"code\":409,\"message\":\"") +
             escapeJsonString(errMsg) + "\"}";
    }
    outHttpStatus = 200;
    return std::string("{\"status\":\"ok\",\"plc\":") + buildPlcJson() + "}";
  }

  std::string buildPlcJson() const {
    const PlcState& p = plc_.state();
    char buf[320];
    std::snprintf(
        buf, sizeof(buf),
        "{\"mode\":\"%s\",\"autoMode\":%s,\"valveDiverted\":%s,\"dosingPct\":%d,\"blowerPct\":%d,"
        "\"wiperActive\":%s,\"wiperRemainingSec\":%u,\"dryRunTripped\":%s,\"wdtBeat\":%u}",
        p.autoMode ? "AUTO SCADA" : "MANUAL OVERRIDE",
        p.autoMode ? "true" : "false",
        p.valveDiverted ? "true" : "false",
        p.dosingPct,
        p.blowerPct,
        p.wiperActive ? "true" : "false",
        static_cast<unsigned int>(p.wiperRemainingSec),
        p.dryRunTripped ? "true" : "false",
        static_cast<unsigned int>(p.wdtBeat));
    return std::string(buf);
  }

  std::string buildOcemsJson() const {
    std::string ts = formatIso8601(epochSec_);
    std::string out;
    out.reserve(512);
    out += "{";
    out += "\"stationId\":\"" + escapeJsonString(stationId_) + "\",";
    out += "\"node\":\"" + escapeJsonString(nodeId_) + "\",";
    out += "\"timestamp\":\"" + ts + "\",";
    out += "\"parameters\":{";
    out += "\"pH\":" + formatSensorFixed(values_[PARAM_PH], 2) + ",";
    out += "\"Temp_C\":" + formatSensorFixed(values_[PARAM_TEMP], 1) + ",";
    out += "\"Turbidity_NTU\":" + formatSensorFixed(values_[PARAM_TUR], 2) + ",";
    out += "\"TDS_mgL\":" + formatSensorRoundedInt(values_[PARAM_TDS]) + ",";
    out += "\"DO_mgL\":" + formatSensorFixed(values_[PARAM_DO], 2) + ",";
    out += "\"ORP_mV\":" + formatSensorRoundedInt(values_[PARAM_ORP]) + ",";
    out += "\"FreeChlorine_mgL\":" + formatSensorFixed(values_[PARAM_CHL], 2) + ",";
    out += "\"Flow_m3h\":" + formatSensorFixed(values_[PARAM_FLOW], 1);
    out += "},";
    out += "\"tamperSeal\":\"" + std::string(tamperBreached_ ? "BREACHED" : "INTACT") + "\",";
    out += "\"wqi\":" + std::to_string(wqi_);
    out += "}";
    return out;
  }

  static const char* sparkplugDdataTopic() {
    return "spBv1.0/AquaSense_UP/DDATA/ESP32S3_GN01/MODBUS_01";
  }
  static const char* sparkplugBirthTopic() {
    return "spBv1.0/AquaSense_UP/NBIRTH/ESP32S3_GN01";
  }
  static const char* sparkplugDeathTopic() {
    return "spBv1.0/AquaSense_UP/NDEATH/ESP32S3_GN01";
  }

  std::string buildSparkplugDdataFromRecord(const BufferedRecord& rec, uint32_t seq) const {
    std::string out;
    out.reserve(1024);
    out += "{";
    out += "\"topic\":\"" + std::string(sparkplugDdataTopic()) + "\",";
    out += "\"timestamp\":" + std::to_string(rec.epochMs) + ",";
    out += "\"seq\":" + std::to_string(seq & 0xFFU) + ",";
    out += "\"metrics\":[";
    out += "{\"name\":\"pH\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_PH], 2) + "},";
    out += "{\"name\":\"Temp_C\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_TEMP], 1) + "},";
    out += "{\"name\":\"Turbidity_NTU\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_TUR], 2) + "},";
    out += "{\"name\":\"TDS_mgL\",\"dataType\":\"Int32\",\"value\":" +
           formatSensorRoundedInt(rec.values[PARAM_TDS]) + "},";
    out += "{\"name\":\"DO_mgL\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_DO], 2) + "},";
    out += "{\"name\":\"ORP_mV\",\"dataType\":\"Int32\",\"value\":" +
           formatSensorRoundedInt(rec.values[PARAM_ORP]) + "},";
    out += "{\"name\":\"FreeChlorine_mgL\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_CHL], 2) + "},";
    out += "{\"name\":\"Flow_m3h\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(rec.values[PARAM_FLOW], 1) + "},";
    out += "{\"name\":\"WQI\",\"dataType\":\"Int32\",\"value\":" + std::to_string(rec.wqi) + "},";
    out += "{\"name\":\"Valve_Diverted\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(rec.valveDiverted ? "true" : "false") + "},";
    out += "{\"name\":\"Dry_Run_Tripped\",\"dataType\":\"Boolean\",\"value\":" +
           std::string((!std::isfinite(rec.values[PARAM_FLOW]) || rec.values[PARAM_FLOW] < 15.0) ? "true" : "false") + "},";
    out += "{\"name\":\"Tamper_Breached\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(rec.tamperBreached ? "true" : "false") + "},";
    out += "{\"name\":\"Wiper_Active\",\"dataType\":\"Boolean\",\"value\":false}";
    out += "]}";
    return out;
  }

  std::string buildSparkplugDdataJson() const {
    uint64_t tsMs = epochSec_ * 1000ULL;
    const PlcState& p = plc_.state();
    std::string out;
    out.reserve(1024);
    out += "{";
    out += "\"topic\":\"" + std::string(sparkplugDdataTopic()) + "\",";
    out += "\"timestamp\":" + std::to_string(tsMs) + ",";
    out += "\"seq\":" + std::to_string(sparkplugSeq_ & 0xFFU) + ",";
    out += "\"metrics\":[";
    out += "{\"name\":\"pH\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_PH], 2) + "},";
    out += "{\"name\":\"Temp_C\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_TEMP], 1) + "},";
    out += "{\"name\":\"Turbidity_NTU\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_TUR], 2) + "},";
    out += "{\"name\":\"TDS_mgL\",\"dataType\":\"Int32\",\"value\":" +
           formatSensorRoundedInt(values_[PARAM_TDS]) + "},";
    out += "{\"name\":\"DO_mgL\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_DO], 2) + "},";
    out += "{\"name\":\"ORP_mV\",\"dataType\":\"Int32\",\"value\":" +
           formatSensorRoundedInt(values_[PARAM_ORP]) + "},";
    out += "{\"name\":\"FreeChlorine_mgL\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_CHL], 2) + "},";
    out += "{\"name\":\"Flow_m3h\",\"dataType\":\"Float\",\"value\":" + formatSensorFixed(values_[PARAM_FLOW], 1) + "},";
    out += "{\"name\":\"WQI\",\"dataType\":\"Int32\",\"value\":" + std::to_string(wqi_) + "},";
    out += "{\"name\":\"Valve_Diverted\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(p.valveDiverted ? "true" : "false") + "},";
    out += "{\"name\":\"Dry_Run_Tripped\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(p.dryRunTripped ? "true" : "false") + "},";
    out += "{\"name\":\"Tamper_Breached\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(tamperBreached_ ? "true" : "false") + "},";
    out += "{\"name\":\"Wiper_Active\",\"dataType\":\"Boolean\",\"value\":" +
           std::string(p.wiperActive ? "true" : "false") + "}";
    out += "]}";
    return out;
  }

  std::string buildSparkplugBirthJson() const {
    uint64_t tsMs = epochSec_ * 1000ULL;
    std::string out;
    out.reserve(512);
    out += "{";
    out += "\"topic\":\"" + std::string(sparkplugBirthTopic()) + "\",";
    out += "\"timestamp\":" + std::to_string(tsMs) + ",";
    out += "\"seq\":0,";
    out += "\"metrics\":[";
    out += "{\"name\":\"bdSeq\",\"dataType\":\"Int64\",\"value\":" + std::to_string(bdSeq_) + "},";
    out += "{\"name\":\"Node Control/Rebirth\",\"dataType\":\"Boolean\",\"value\":false},";
    out += "{\"name\":\"Station_ID\",\"dataType\":\"String\",\"value\":\"" + escapeJsonString(stationId_) + "\"},";
    out += "{\"name\":\"Firmware_Version\",\"dataType\":\"String\",\"value\":\"4.0.0\"}";
    out += "]}";
    return out;
  }

  std::string buildSparkplugDeathJson() const {
    uint64_t tsMs = epochSec_ * 1000ULL;
    std::string out;
    out.reserve(256);
    out += "{";
    out += "\"topic\":\"" + std::string(sparkplugDeathTopic()) + "\",";
    out += "\"timestamp\":" + std::to_string(tsMs) + ",";
    out += "\"metrics\":[";
    out += "{\"name\":\"bdSeq\",\"dataType\":\"Int64\",\"value\":" + std::to_string(bdSeq_) + "}";
    out += "]}";
    return out;
  }

  std::string buildDataJson() const {
    const auto& specs = getParamSpecs();
    std::string ts = formatIso8601(epochSec_);
    std::string out;
    out.reserve(2048);
    out += "{";
    out += "\"stationId\":\"" + escapeJsonString(stationId_) + "\",";
    out += "\"node\":\"" + escapeJsonString(nodeId_) + "\",";
    out += "\"nodeIndex\":" + std::to_string(nodeIndex_) + ",";
    out += "\"ts\":\"" + ts + "\",";
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      if (i == PARAM_TDS || i == PARAM_ORP) {
        out += "\"" + std::string(specs[i].key) + "\":" + formatSensorRoundedInt(values_[i]) + ",";
      } else {
        out += "\"" + std::string(specs[i].key) + "\":" + formatSensorFixed(values_[i], specs[i].decimals) + ",";
      }
    }
    out += "\"q\":" + formatFixed(q_, 2) + ",";
    out += "\"wqi\":" + std::to_string(wqi_) + ",";

    out += "\"states\":{";
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      if (i > 0U) out += ",";
      out += "\"" + std::string(specs[i].key) + "\":" + std::to_string(states_[i]);
    }
    out += "},";

    out += "\"ai\":{";
    out += "\"diagnosis\":\"" + escapeJsonString(ai_.diagnosis) + "\",";
    out += "\"confidence\":" + std::to_string(ai_.confidence) + ",";
    out += "\"dm\":" + formatFixed(ai_.mahalanobisDm, 3) + ",";
    if (ai_.flatlineParamIdx >= 0) {
      out += "\"flatlineParam\":\"" + escapeJsonString(ai_.flatlineParamName) + "\",";
    } else {
      out += "\"flatlineParam\":null,";
    }
    out += "\"zScores\":{";
    for (size_t i = 0; i < PARAM_COUNT; ++i) {
      if (i > 0U) out += ",";
      out += "\"" + std::string(specs[i].key) + "\":" + formatFixed(ai_.zScores[i], 3);
    }
    out += "}},";

    out += "\"plc\":" + buildPlcJson() + ",";

    out += "\"link\":{";
    out += "\"online\":" + std::string(wanOnline_ ? "true" : "false") + ",";
    out += "\"sdQueueLen\":" + std::to_string(queue_.size()) + ",";
    out += "\"capturePct\":" + formatFixed(queue_.capturePct(), 2) + ",";
    out += "\"totalGenerated\":" + std::to_string(queue_.totalGenerated()) + ",";
    out += "\"totalDelivered\":" + std::to_string(queue_.totalDelivered());
    out += "},";

    out += "\"tamperSeal\":\"" + std::string(tamperBreached_ ? "BREACHED" : "INTACT") + "\",";
    out += "\"protocol\":{";
    out += "\"cpcb\":" + buildOcemsJson() + ",";
    out += "\"sparkplug\":" + buildSparkplugDdataJson();
    out += "}";
    out += "}";
    return out;
  }

 private:
  BufferedRecord makeBufferedRecord() const {
    BufferedRecord rec;
    rec.epochMs = epochSec_ * 1000ULL;
    std::string iso = formatIso8601(epochSec_);
    std::snprintf(rec.tsIso, sizeof(rec.tsIso), "%s", iso.c_str());
    rec.values = values_;
    rec.wqi = wqi_;
    rec.tamperBreached = tamperBreached_;
    rec.valveDiverted = plc_.state().valveDiverted;
    return rec;
  }

  std::string stationId_;
  std::string nodeId_;
  int nodeIndex_;
  std::array<double, PARAM_COUNT> values_;
  std::array<int, PARAM_COUNT> states_;
  double q_;
  int wqi_;
  AiDiagnostics ai_;
  PlcInterlockController plc_;
  StoreForwardQueue<128> queue_;
  std::array<MedianFilter5, PARAM_COUNT> medianFilters_;
  ComplianceAndAiEngine compliance_;
  bool wanOnline_;
  bool tamperBreached_;
  uint64_t epochSec_;
  uint64_t nowMs_;
  uint32_t sparkplugSeq_;
  uint64_t bdSeq_;
  uint32_t crcErrorCount_;
  uint32_t totalModbusFrames_;
};

}  // namespace aquasense

#endif  // AQUASENSE_FIRMWARE_CORE_H
