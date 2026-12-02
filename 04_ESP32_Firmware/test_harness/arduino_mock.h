#ifndef AQUASENSE_ARDUINO_MOCK_H
#define AQUASENSE_ARDUINO_MOCK_H

#ifndef ARDUINO_MOCK
#define ARDUINO_MOCK 1
#endif

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <functional>
#include <map>
#include <string>
#include <utility>
#include <vector>

#ifndef IRAM_ATTR
#define IRAM_ATTR
#endif
#ifndef PROGMEM
#define PROGMEM
#endif

constexpr uint8_t INPUT = 0x01U;
constexpr uint8_t OUTPUT = 0x02U;
constexpr uint8_t INPUT_PULLUP = 0x05U;
constexpr uint8_t LOW = 0x00U;
constexpr uint8_t HIGH = 0x01U;

constexpr int CHANGE = 0x03;
constexpr int RISING = 0x01;
constexpr int FALLING = 0x02;

constexpr uint32_t SERIAL_8N1 = 0x800001CU;
constexpr int WIFI_STA = 1;
constexpr int WL_CONNECTED = 3;

constexpr int HTTP_GET = 1;
constexpr int HTTP_POST = 2;
constexpr int HTTP_OPTIONS = 3;

constexpr const char* FILE_READ = "r";
constexpr const char* FILE_WRITE = "w";

inline uint8_t digitalPinToInterrupt(uint8_t pin) {
  return pin;
}

class String {
 public:
  String() : s_() {}
  String(const char* p) : s_(p != nullptr ? p : "") {}

  const char* c_str() const { return s_.c_str(); }
  size_t length() const { return s_.size(); }
  bool isEmpty() const { return s_.empty(); }

  bool equals(const String& other) const { return s_ == other.s_; }
  bool equals(const char* other) const { return other != nullptr && s_ == other; }

  int indexOf(char ch) const {
    size_t pos = s_.find(ch);
    return pos == std::string::npos ? -1 : static_cast<int>(pos);
  }

  void trim() {
    size_t start = 0;
    while (start < s_.size() &&
           (s_[start] == ' ' || s_[start] == '\t' || s_[start] == '\r' || s_[start] == '\n')) {
      ++start;
    }
    size_t end = s_.size();
    while (end > start &&
           (s_[end - 1U] == ' ' || s_[end - 1U] == '\t' || s_[end - 1U] == '\r' || s_[end - 1U] == '\n')) {
      --end;
    }
    s_ = s_.substr(start, end - start);
  }

  friend bool operator==(const String& a, const String& b) { return a.s_ == b.s_; }
  friend bool operator==(const String& a, const char* b) { return b != nullptr && a.s_ == b; }
  friend bool operator!=(const String& a, const String& b) { return !(a == b); }
  friend String operator+(const String& a, const String& b) { return String((a.s_ + b.s_).c_str()); }
  friend String operator+(const String& a, const char* b) {
    return String((a.s_ + (b != nullptr ? b : "")).c_str());
  }

 private:
  std::string s_;
};

struct MockHardwareState {
  uint64_t millisMs = 1000ULL;
  uint64_t microsUs = 1000000ULL;

  std::map<uint8_t, uint8_t> pinModes;
  std::map<uint8_t, uint8_t> pinStates;
  std::map<uint8_t, uint32_t> adcMilliVolts;
  std::map<uint8_t, uint32_t> ledcDuty;
  std::map<uint8_t, uint8_t> ledcChannelPin;
  std::map<uint8_t, void (*)()> isrHandlers;

  std::vector<uint8_t> uartRxBuffer;
  size_t uartRxCursor = 0U;
  std::vector<std::vector<uint8_t>> uartTxFrames;
  std::vector<uint8_t> currentTxFrame;
  std::function<void(const std::vector<uint8_t>&)> onUartTx;

  double ds18b20TempC = 24.5;
  bool littleFsMounted = true;
  bool sdMounted = true;
  std::map<std::string, std::vector<uint8_t>> fsFiles;

  bool wdtInitialized = false;
  uint32_t wdtTimeoutSec = 0U;
  bool wdtPanic = false;
  uint32_t wdtResetCount = 0U;

  int wifiStatus = WL_CONNECTED;
  bool wifiAutoConnectOnBegin = true;
  bool mqttConnected = false;
  bool mqttConnectSucceeds = true;
  bool spiInitialized = false;
  int8_t spiSckPin = -1;
  int8_t spiMisoPin = -1;
  int8_t spiMosiPin = -1;
  int8_t spiSsPin = -1;
  uint8_t sdCsPin = 0U;
  std::string mqttLwtTopic;
  std::string mqttLwtPayload;
  uint8_t mqttLwtQos = 0U;
  bool mqttLwtRetain = false;
  std::vector<std::pair<std::string, std::string>> mqttPublished;
  std::string serialLog;

  void reset() { *this = MockHardwareState{}; }
};

inline MockHardwareState& mockHw() {
  static MockHardwareState g_hw;
  return g_hw;
}

inline void pinMode(uint8_t pin, uint8_t mode) {
  mockHw().pinModes[pin] = mode;
}

inline void digitalWrite(uint8_t pin, uint8_t val) {
  mockHw().pinStates[pin] = val;
}

inline int digitalRead(uint8_t pin) {
  auto it = mockHw().pinStates.find(pin);
  if (it == mockHw().pinStates.end()) {
    return LOW;
  }
  return static_cast<int>(it->second);
}

inline uint32_t analogReadMilliVolts(uint8_t pin) {
  auto it = mockHw().adcMilliVolts.find(pin);
  if (it == mockHw().adcMilliVolts.end()) {
    return 0U;
  }
  return it->second;
}

inline void attachInterrupt(uint8_t interruptNum, void (*userFunc)(), int mode) {
  (void)mode;
  mockHw().isrHandlers[interruptNum] = userFunc;
}

inline unsigned long millis() {
  return static_cast<unsigned long>(mockHw().millisMs);
}

inline unsigned long micros() {
  return static_cast<unsigned long>(mockHw().microsUs);
}

inline void delay(uint32_t ms) {
  mockHw().millisMs += ms;
  mockHw().microsUs += static_cast<uint64_t>(ms) * 1000ULL;
}

inline void delayMicroseconds(uint32_t us) {
  mockHw().microsUs += us;
}

#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
constexpr int ESP_ERR_INVALID_STATE = 0x103;

struct esp_task_wdt_config_t {
  uint32_t timeout_ms;
  uint32_t idle_core_mask;
  bool trigger_panic;
};

inline bool ledcAttach(uint8_t pin, uint32_t freq, uint8_t resolutionBits) {
  (void)freq;
  (void)resolutionBits;
  mockHw().ledcChannelPin[pin] = pin;
  return true;
}

inline bool ledcWrite(uint8_t pin, uint32_t duty) {
  mockHw().ledcDuty[pin] = duty;
  return true;
}

inline int esp_task_wdt_init(const esp_task_wdt_config_t* config) {
  if (config == nullptr) {
    return ESP_ERR_INVALID_STATE;
  }
  if (mockHw().wdtInitialized) {
    return ESP_ERR_INVALID_STATE;
  }
  mockHw().wdtInitialized = true;
  mockHw().wdtTimeoutSec = config->timeout_ms / 1000U;
  mockHw().wdtPanic = config->trigger_panic;
  return 0;
}

inline int esp_task_wdt_reconfigure(const esp_task_wdt_config_t* config) {
  if (config == nullptr) {
    return ESP_ERR_INVALID_STATE;
  }
  mockHw().wdtInitialized = true;
  mockHw().wdtTimeoutSec = config->timeout_ms / 1000U;
  mockHw().wdtPanic = config->trigger_panic;
  return 0;
}
#else
inline void ledcSetup(uint8_t channel, double freq, uint8_t resolutionBits) {
  (void)channel;
  (void)freq;
  (void)resolutionBits;
}

inline void ledcAttachPin(uint8_t pin, uint8_t channel) {
  mockHw().ledcChannelPin[channel] = pin;
}

inline void ledcWrite(uint8_t channel, uint32_t duty) {
  mockHw().ledcDuty[channel] = duty;
}

inline int esp_task_wdt_init(uint32_t timeoutSec, bool panic) {
  mockHw().wdtInitialized = true;
  mockHw().wdtTimeoutSec = timeoutSec;
  mockHw().wdtPanic = panic;
  return 0;
}
#endif

inline int esp_task_wdt_add(void* handle) {
  (void)handle;
  return 0;
}

inline int esp_task_wdt_reset() {
  ++mockHw().wdtResetCount;
  return 0;
}

class HardwareSerial {
 public:
  explicit HardwareSerial(int uartNum) : uartNum_(uartNum) {}

  void begin(unsigned long baud, uint32_t config = SERIAL_8N1, int8_t rxPin = -1, int8_t txPin = -1) {
    (void)uartNum_;
    (void)baud;
    (void)config;
    (void)rxPin;
    (void)txPin;
  }

  int available() const {
    auto& hw = mockHw();
    if (hw.uartRxCursor >= hw.uartRxBuffer.size()) {
      return 0;
    }
    return static_cast<int>(hw.uartRxBuffer.size() - hw.uartRxCursor);
  }

  int read() {
    auto& hw = mockHw();
    if (hw.uartRxCursor >= hw.uartRxBuffer.size()) {
      return -1;
    }
    return static_cast<int>(hw.uartRxBuffer[hw.uartRxCursor++]);
  }

  size_t write(const uint8_t* buffer, size_t size) {
    if (buffer == nullptr || size == 0U) {
      return 0U;
    }
    auto& hw = mockHw();
    hw.currentTxFrame.insert(hw.currentTxFrame.end(), buffer, buffer + size);
    return size;
  }

  size_t write(uint8_t b) {
    mockHw().currentTxFrame.push_back(b);
    return 1U;
  }

  void flush() {
    auto& hw = mockHw();
    if (!hw.currentTxFrame.empty()) {
      hw.uartTxFrames.push_back(hw.currentTxFrame);
      if (hw.onUartTx) {
        hw.onUartTx(hw.currentTxFrame);
      }
      hw.currentTxFrame.clear();
    }
  }

 private:
  int uartNum_;
};

class SerialMock {
 public:
  void begin(unsigned long baud) { (void)baud; }
  void print(const char* s) {
    if (s != nullptr) {
      mockHw().serialLog += s;
    }
  }
  void print(const String& s) { mockHw().serialLog += s.c_str(); }
  void println(const char* s = "") {
    print(s);
    mockHw().serialLog += "\n";
  }
  void println(const String& s) {
    print(s);
    mockHw().serialLog += "\n";
  }
};

inline SerialMock Serial;

class WiFiClass {
 public:
  void mode(int m) { (void)m; }
  void begin(const char* ssid, const char* pass) {
    (void)ssid;
    (void)pass;
    if (mockHw().wifiAutoConnectOnBegin) {
      mockHw().wifiStatus = WL_CONNECTED;
    }
  }
  int status() const { return mockHw().wifiStatus; }
  String localIP() const { return String("192.168.1.50"); }
};

inline WiFiClass WiFi;

class WiFiClient {};

class WebServer {
 public:
  explicit WebServer(int port = 80) : port_(port), lastStatus_(0) {}

  void on(const char* uri, int method, std::function<void()> handler) {
    routes_[RouteKey{std::string(uri), method}] = std::move(handler);
  }

  void on(const char* uri, std::function<void()> handler) {
    on(uri, HTTP_GET, std::move(handler));
  }

  void begin() { (void)port_; }
  void handleClient() {}

  void sendHeader(const char* name, const char* value) {
    if (name != nullptr && value != nullptr) {
      lastHeaders_[std::string(name)] = std::string(value);
    }
  }

  void send(int code, const char* contentType, const String& content) {
    lastStatus_ = code;
    lastContentType_ = (contentType != nullptr) ? contentType : "";
    lastBody_ = content.c_str();
  }

  void send(int code, const char* contentType = nullptr, const char* content = "") {
    lastStatus_ = code;
    lastContentType_ = (contentType != nullptr) ? contentType : "";
    lastBody_ = (content != nullptr) ? content : "";
  }

  bool hasArg(const char* name) const {
    return name != nullptr && std::string(name) == "plain" && !currentBody_.empty();
  }

  String arg(const char* name) const {
    if (name != nullptr && std::string(name) == "plain") {
      return String(currentBody_.c_str());
    }
    return String("");
  }

  int dispatch(const std::string& uri, int method, const std::string& body = "") {
    lastStatus_ = 404;
    lastContentType_.clear();
    lastBody_.clear();
    lastHeaders_.clear();
    currentBody_ = body;
    auto it = routes_.find(RouteKey{uri, method});
    if (it != routes_.end() && it->second) {
      it->second();
    } else {
      send(404, "text/plain", "Not Found");
    }
    return lastStatus_;
  }

  int lastStatus() const { return lastStatus_; }
  const std::string& lastContentType() const { return lastContentType_; }
  const std::string& lastBody() const { return lastBody_; }
  const std::map<std::string, std::string>& lastHeaders() const { return lastHeaders_; }

 private:
  struct RouteKey {
    std::string uri;
    int method;
    bool operator<(const RouteKey& o) const {
      if (uri != o.uri) {
        return uri < o.uri;
      }
      return method < o.method;
    }
  };

  int port_;
  std::map<RouteKey, std::function<void()>> routes_;
  std::string currentBody_;
  int lastStatus_;
  std::string lastContentType_;
  std::string lastBody_;
  std::map<std::string, std::string> lastHeaders_;
};

class PubSubClient {
 public:
  explicit PubSubClient(WiFiClient& client) : client_(client) {}

  void setServer(const char* domain, uint16_t port) {
    (void)client_;
    (void)domain;
    (void)port;
  }
  void setBufferSize(uint16_t size) { (void)size; }
  bool connected() const { return mockHw().mqttConnected; }
  bool loop() { return mockHw().mqttConnected; }
  void disconnect() { mockHw().mqttConnected = false; }

  bool connect(const char* id,
               const char* willTopic,
               uint8_t willQos,
               bool willRetain,
               const char* willMessage) {
    (void)id;
    auto& hw = mockHw();
    if (!hw.mqttConnectSucceeds) {
      hw.mqttConnected = false;
      return false;
    }
    hw.mqttConnected = true;
    hw.mqttLwtTopic = (willTopic != nullptr) ? willTopic : "";
    hw.mqttLwtQos = willQos;
    hw.mqttLwtRetain = willRetain;
    hw.mqttLwtPayload = (willMessage != nullptr) ? willMessage : "";
    return true;
  }

  bool publish(const char* topic, const char* payload, bool retained = false) {
    (void)retained;
    if (!mockHw().mqttConnected || topic == nullptr || payload == nullptr) {
      return false;
    }
    mockHw().mqttPublished.emplace_back(std::string(topic), std::string(payload));
    return true;
  }

 private:
  WiFiClient& client_;
};

class MockFile {
 public:
  MockFile() : valid_(false), readPos_(0U), isWrite_(false) {}
  MockFile(std::string path, bool isWrite)
      : valid_(true), path_(std::move(path)), readPos_(0U), isWrite_(isWrite) {
    if (isWrite_) {
      mockHw().fsFiles[path_].clear();
    }
  }

  explicit operator bool() const { return valid_; }

  size_t size() const {
    if (!valid_) {
      return 0U;
    }
    auto it = mockHw().fsFiles.find(path_);
    return (it == mockHw().fsFiles.end()) ? 0U : it->second.size();
  }

  size_t write(const uint8_t* buf, size_t len) {
    if (!valid_ || !isWrite_ || buf == nullptr) {
      return 0U;
    }
    auto& vec = mockHw().fsFiles[path_];
    vec.insert(vec.end(), buf, buf + len);
    return len;
  }

  size_t read(uint8_t* buf, size_t len) {
    if (!valid_ || buf == nullptr) {
      return 0U;
    }
    auto it = mockHw().fsFiles.find(path_);
    if (it == mockHw().fsFiles.end() || readPos_ >= it->second.size()) {
      return 0U;
    }
    size_t avail = it->second.size() - readPos_;
    size_t n = (std::min)(len, avail);
    std::memcpy(buf, it->second.data() + readPos_, n);
    readPos_ += n;
    return n;
  }

  void close() { valid_ = false; }

 private:
  bool valid_;
  std::string path_;
  size_t readPos_;
  bool isWrite_;
};

class LittleFSClass {
 public:
  bool begin(bool formatOnFail = false) {
    (void)formatOnFail;
    return mockHw().littleFsMounted;
  }
  bool exists(const char* path) const {
    return path != nullptr && mockHw().fsFiles.find(path) != mockHw().fsFiles.end();
  }
  MockFile open(const char* path, const char* mode = FILE_READ) {
    if (!mockHw().littleFsMounted || path == nullptr || mode == nullptr) {
      return MockFile();
    }
    bool isWrite = (mode[0] == 'w');
    if (!isWrite && !exists(path)) {
      return MockFile();
    }
    return MockFile(std::string(path), isWrite);
  }
  bool remove(const char* path) {
    if (path == nullptr) {
      return false;
    }
    return mockHw().fsFiles.erase(std::string(path)) > 0U;
  }
};

inline LittleFSClass LittleFS;

class SPIClass {
 public:
  void begin(int8_t sck = -1, int8_t miso = -1, int8_t mosi = -1, int8_t ss = -1) {
    auto& hw = mockHw();
    hw.spiInitialized = true;
    hw.spiSckPin = sck;
    hw.spiMisoPin = miso;
    hw.spiMosiPin = mosi;
    hw.spiSsPin = ss;
  }
};

inline SPIClass SPI;

class SDClass {
 public:
  bool begin(uint8_t csPin = 0U) {
    mockHw().sdCsPin = csPin;
    return mockHw().sdMounted;
  }
  bool begin(uint8_t csPin, SPIClass& spi) {
    (void)spi;
    mockHw().sdCsPin = csPin;
    return mockHw().sdMounted;
  }
  bool exists(const char* path) const {
    return path != nullptr && mockHw().fsFiles.find(path) != mockHw().fsFiles.end();
  }
  MockFile open(const char* path, const char* mode = FILE_READ) {
    if (!mockHw().sdMounted || path == nullptr || mode == nullptr) {
      return MockFile();
    }
    bool isWrite = (mode[0] == 'w');
    if (!isWrite && !exists(path)) {
      return MockFile();
    }
    return MockFile(std::string(path), isWrite);
  }
};

inline SDClass SD;

class OneWire {
 public:
  explicit OneWire(uint8_t pin) : pin_(pin) {}
  uint8_t pin() const { return pin_; }

 private:
  uint8_t pin_;
};

class DallasTemperature {
 public:
  explicit DallasTemperature(OneWire* bus) : bus_(bus) {}
  void begin() { (void)bus_; }
  void setResolution(uint8_t bits) { (void)bits; }
  void requestTemperatures() {}
  double getTempCByIndex(uint8_t index) const {
    (void)index;
    return mockHw().ds18b20TempC;
  }

 private:
  OneWire* bus_;
};

#endif  // AQUASENSE_ARDUINO_MOCK_H
