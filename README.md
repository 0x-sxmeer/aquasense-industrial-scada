# AquaSense Industrial SCADA v4.0

**Real-Time Water Quality Supervision, Predictive AI Diagnostics, Closed-Loop PLC Interlocks & CPCB OCEMS Compliance Platform**

> **Team:** AquaSense Innovators — Bennett University, Greater Noida  
> **Lead:** Harpreet Kaur (`S26CSEU3447`) | **Members:** Moh Sameer Pasha (`S26CSEU3466`), Nivaan Singh (`S26CSEU3459`), Mouli Nandan (`S26CSEU3463`), Shatakshi Raj (`S26CSEU3468`)  
> **SDGs:** Primary **SDG 6** (Clean Water & Sanitation) • Related **SDG 9, SDG 11, SDG 12**  
> **Standards:** **BIS IS 10500:2012** • **CPCB OCEMS & July 2025 Calibration Protocol** • **ISO 17025 / NABL** • **Eclipse Sparkplug B v1.0**

---

## Architecture Overview

AquaSense Industrial SCADA v4.0 implements an end-to-end 5-layer industrial monitoring and compliance architecture:

1. **Industrial Sensing Layer (8 Parameters):** pH, Temperature (`DS18B20`), Turbidity (`NTU`), TDS (`mg/L`), Dissolved Oxygen (`DO`), ORP (`mV`), Free Chlorine (`mg/L`), and Flow Rate (`m³/h`) over galvanically isolated RS-485 Modbus RTU (`9600 8N1`, `2.5 kVrms ADM2483`).
2. **ESP32-S3 Edge Gateway (`04_ESP32_Firmware/`):** Targets `ESP32-S3-WROOM-1` across both **`arduino-esp32` v2.x (ESP-IDF 4.4)** and **v3.x (ESP-IDF 5.x)** via `ESP_ARDUINO_VERSION_MAJOR >= 3` preprocessor guards (`ledcAttach`/`ledcWrite` & `esp_task_wdt_config_t`). Uses dedicated non-overlapping SD SPI pins (`SCK=39, MISO=40, MOSI=41, CS=14`) avoiding actuators (`GPIO 10–13`), USB (`19–20`), and Flash/PSRAM (`26–37`). Includes 5-sample median spike rejection, 2-point pH buffer calibration & 25°C TDS temperature compensation, hardware/task watchdog (`> 5s`), magnetic reed-switch enclosure tamper ISR (`50 ms` rollover-safe debounce), boot-offline LittleFS/SD binary CRC-16 store-and-forward ring buffer (`128` packets) with MQTT-gated chronological replay, dry-run & biofouling interlocks, HTTP CORS server (`/data`, `/control`, `/ocems`, `/sparkplug`, `/health`), and Sparkplug B MQTT (`NBIRTH`, `DDATA`, `NDEATH` LWT).
3. **Telemetry Backend & HIL Simulator (`backend/`):** FastAPI + Uvicorn + WebSockets (`/ws/telemetry`) + SQLite WAL persistence, 4-node isolated plant simulation (`NODE-01`..`NODE-04`), BIS IS 10500 + Fig. 4 8% safe-span state machine, biofouling `SF` auto-wiper & selective `XV-101` interlock, Holt DES forecasting, CPCB July 2025 calibration lifecycle, real HTTP webhook dispatcher/sink, and un-truncated SHA-256 audit ledger.
4. **Institutional Web SCADA Platform (`03_Prototype_SCADA_Platform/AquaSense_Institutional_Platform.html`):** Zero-dependency 4-tab HTML5/CSS3/JS interface with Light/Dark Control Room themes, strict RBAC (`Plant Operator`, `NABL Lab Auditor`, `CPCB Regulator`), live USGS Water Services REST integration (with verified offline cache), continuous ESP32-S3/Backend polling + direct external ESP32 `POST /control` actuation (both `http://` hosted and `file://` standalone), 5-scenario stress simulator, high-DPI Canvas chart + `+30m/+60m` DES trajectory, CSV export, and Live A4 PDF Compliance Report generation.
5. **Automated 4-Tier Verification (`e2e_tests/`):** 233 requirement-driven tests exercising the live backend, Headless Google Chrome over CDP (including `file://` standalone), SQLite persistence, and MSVC C++17 firmware compilation (`arduino-esp32` v2.x & v3.x).

---

## Repository Layout

```text
c:\Hackaton\SDG\
├── README.md
├── AquaSense Innovators — Technical Report (v4.0 Industrial SCADA) (2).pdf   # Authoritative Report
├── aquasense_industrial_scada_v4_0 (1).html                                   # Original Prototype Baseline
├── milestone_2_form_answers_folder_guide_reel_script_v4_0.md                  # Milestone 2 Submission Guide
├── 02_Design_Diagrams_v4/
│   ├── 0_field_deployment_concept.jpg
│   ├── 1_system_architecture_v4.jpg
│   ├── 2_dataflow_diagram_v4.jpg
│   ├── 3_alert_ai_interlock_state_machine_v4.jpg
│   └── 4_scada_ui_wireframe_v4.jpg
├── 03_Prototype_SCADA_Platform/
│   └── AquaSense_Institutional_Platform.html   # Institutional Web SCADA v4.0 (Backend + Standalone)
├── 04_ESP32_Firmware/
│   ├── aquasense_firmware_core.h               # Portable C++17 edge DSP, AI, PLC, Modbus & queue core
│   ├── esp32_aquasense_firmware.ino            # Complete ESP32-S3 Arduino sketch
│   └── test_harness/                           # MSVC host hardware-mock verification suite
├── 05_Documentation/
│   ├── GAP_ANALYSIS_AND_IMPLEMENTATION_PLAN.md # Deep-dive R1 gap analysis & implementation plan
│   ├── AquaSenseInnovators_TechnicalReport.pdf
│   └── Milestone2_Form_Answers_and_Reel_Script.md
├── backend/
│   ├── app.py, config.py, analytics.py, storage.py, protocols.py, simulator.py
│   ├── requirements.txt
│   └── tests/test_backend.py
└── e2e_tests/
    ├── run_e2e.py, conftest.py, cdp_client.py, contract_mock_server.py
    └── test_tier1_features.py .. test_tier4_scenarios.py
```

*(Note: Physical IP66 solar enclosure hardware assembly, Milestone 1 proposal PDF `01_Milestone1_Proposal/`, and external demo video reel `06_Demo_Video/` correspond to external hardware/submission deliverables per Technical Report §6 and Milestone 2 Guide.)*

---

## Quickstart

### 1. Run the Telemetry Backend & Institutional Web SCADA
```powershell
pip install -r backend/requirements.txt
python -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```
Open **`http://127.0.0.1:8000/`** in any modern browser.
- Switch **Data Source Mode** → **ESP32-S3 / Backend Node** (endpoint defaults to `/data`) to stream live backend telemetry.
- Or open `03_Prototype_SCADA_Platform/AquaSense_Institutional_Platform.html` directly via `file://` for zero-dependency standalone operation (uses pure-JS FIPS 180-4 SHA-256 fallback).

### 2. Key Backend API & WebSocket Endpoints
- `GET /` — Serves `AquaSense_Institutional_Platform.html`
- `GET /api/health` — Backend status, SQLite readiness, uptime, and CPCB data capture %
- `GET /data` — CORS-enabled ESP32-S3 compatible telemetry JSON (`?node=NODE-01..04`)
- `GET /api/nodes` & `POST /api/nodes/{nodeId}/select` — 4-stage topology & isolated node selection
- `POST /api/control`, `POST /api/outage`, `POST /api/tamper` — RBAC-enforced PLC, store-and-forward, and tamper endpoints
- `GET/POST /api/calibration`, `GET/POST /api/alerts`, `GET /api/webhooks, POST /api/webhooks/sink`, `GET/POST /api/ledger`, `GET /api/ledger/verify`
- `GET /api/protocols/cpcb` & `GET /api/protocols/sparkplug` — Full 8-parameter OCEMS & Sparkplug B payloads
- `WS /ws/telemetry` — Live `1.5s` WebSocket telemetry stream & RBAC-validated control channel

---

## Verification Commands

### Backend Lint & Unit/Integration Tests
```powershell
python -m ruff check backend
python -m pytest backend/tests/test_backend.py -v
```

### ESP32-S3 Firmware Target Compatibility, Pinout & Verification
- **Target Core:** `ESP32-S3-WROOM-1` on **`arduino-esp32` v2.x (ESP-IDF 4.4)** and **`arduino-esp32` v3.x (ESP-IDF 5.x)** (`ESP_ARDUINO_VERSION_MAJOR >= 3` guards for `ledcAttach`/`ledcWrite` and `esp_task_wdt_config_t`).
- **Non-Overlapping Pinout:** Actuators/PWM (`GPIO 10–13`), RS-485 Modbus (`DE/RE=4, TX=17, RX=18`), DS18B20 (`5`), Tamper Reed (`6`), Ext WDT (`7`), pH ADC Fallback (`9`), Status LED (`15`), Dedicated SD SPI (`SCK=39, MISO=40, MOSI=41, CS=14`) — zero collisions, avoiding USB (`19–20`) and Flash/PSRAM (`26–37`).
```powershell
powershell -ExecutionPolicy Bypass -File "04_ESP32_Firmware/test_harness/run_firmware_checks.ps1"
```

### Full 4-Tier End-to-End Browser, API & Firmware Suite (233 Tests)
```powershell
python e2e_tests/run_e2e.py
```
*(To self-test the E2E harness against its isolated contract fixture only: `python e2e_tests/run_e2e.py --contract-mock`)*
