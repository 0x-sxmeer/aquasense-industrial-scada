# AquaSense Industrial SCADA v4.0 — Deep-Dive Gap Analysis & Implementation Plan (R1)

**Project:** AquaSense Industrial SCADA v4.0 (`AquaSense_Institutional_Platform.html`)  
**Institution:** Bennett University, Greater Noida — Technology & Sustainability Mini Project (Milestone 2 Showcase)  
**Team:** AquaSense Innovators — Harpreet Kaur (`S26CSEU3447`), Moh Sameer Pasha (`S26CSEU3466`), Nivaan Singh (`S26CSEU3459`), Mouli Nandan (`S26CSEU3463`), Shatakshi Raj (`S26CSEU3468`)  
**Authoritative Baseline Inspected:**
1. `AquaSense Innovators — Technical Report (v4.0 Industrial SCADA) (2).pdf` (8 pages, 5 architecture/DFD/state-machine/UI figures)
2. `milestone_2_form_answers_folder_guide_reel_script_v4_0.md` (132 lines, deliverable structure & 120s demo workflow)
3. `aquasense_industrial_scada_v4_0 (1).html` (1,623 lines, initial single-file Web SCADA prototype)

---

## 1. Executive Summary & Architectural Gap Analysis

While the original browser prototype (`aquasense_industrial_scada_v4_0 (1).html`) demonstrated a 4-tab layout and baseline client-side charts, deep inspection against the Technical Report v4.0 and Milestone 2 Guide revealed critical architectural missing pieces and 12 concrete functional/mathematical defects:

### 1.1 Major Component Gaps (Baseline → Delivered Architecture)
| Component | Baseline Gap | Implemented Resolution |
|---|---|---|
| **ESP32-S3 Edge Firmware** | `04_ESP32_Firmware/esp32_aquasense_firmware.ino` was referenced in Report §2/§6 & Guide Q11/Q12 but did not exist in the workspace. | Implemented `04_ESP32_Firmware/esp32_aquasense_firmware.ino` + pure C++17 `aquasense_firmware_core.h` + MSVC `/W4 /WX` host verification harness (`366/366` assertions across both `arduino-esp32` v2.x & v3.x builds) with non-overlapping SD SPI pins (`39–41, 14`), boot-offline WiFi sync + MQTT-gated replay, standard Arduino `String` compatibility, and `PIN_PH_ADC_FALLBACK` 2-point pH fallback. |
| **Telemetry Backend & HIL Simulator** | No server, persistent storage, WebSocket telemetry bridge, CPCB/Sparkplug endpoints, or webhook receiver existed. | Implemented `backend/` (FastAPI + Uvicorn + WebSockets + SQLite WAL persistence + 4-node HIL simulator + real ASGI/HTTP webhook dispatcher + `37/37` unit/integration tests). |
| **Upgraded Web SCADA Platform** | Only prototype `aquasense_industrial_scada_v4_0 (1).html` existed with 12 documented bugs and broken backend/ledger integration. | Implemented `03_Prototype_SCADA_Platform/AquaSense_Institutional_Platform.html` supporting both live backend hosting (`http://localhost:8000/`) with full reload hydration + alert/ack SQLite persistence, direct external ESP32 `POST /control` dispatch (`http://` and `file://`), and standalone `file://` operation with real FIPS 180-4 SHA-256 fallback. |
| **Milestone 2 Folder Package & Verification** | `README.md`, `02_Design_Diagrams_v4/`, `05_Documentation/`, and automated UI/E2E verification were absent. | Extracted the 5 authoritative PDF figures into `02_Design_Diagrams_v4/`, staged `05_Documentation/`, created `README.md`, and integrated a 233-test 4-tier E2E suite (`e2e_tests/`) using Headless Chrome CDP + live backend + MSVC firmware verification. |

---

## 2. Prototype Defect Register (`aquasense_industrial_scada_v4_0 (1).html` → `AquaSense_Institutional_Platform.html`)

| # | Defect Location (Prototype) | Root Cause | Institutional Resolution |
|---|---|---|---|
| 1 | **SHA-256 Ledger Truncation & Weak Fallback** (`:704-722, :1591`) | `appendLedger` truncated `ledger.length = 50`, evicting genesis block `#1` (`"0"*64`) and breaking `verifyChainBtn` after 50 events; `file://` fell back to a non-cryptographic 32-bit mixing hash. | Removed 50-block truncation everywhere (SQLite + UI render `#1..#N`); implemented genuine pure-JS FIPS 180-4 SHA-256 fallback alongside `crypto.subtle` and backend `/api/ledger/verify`. |
| 2 | **Disconnected `SF` Biofouling Interlock** (`:860-900` vs Report Fig. 4) | Biofouling flatline did not auto-start the 5s optical wiper or block false `XV-101` diversion valve trips during `runTelemetryTick`. | Added immediate `N>=10` variance-collapse check (`< 1e-7`, `flow` excluded), auto-started 5s wiper once per fault, and inhibited false `XV-101` trips caused by the faulted probe while preserving genuine non-biofouled `S2` or `effective_WQI < 60` diversions across Backend, Firmware, and Web SCADA. |
| 3 | **Unreachable `S1` & Missing 8% Span** (`:727-732` vs Report Fig. 4) | `pH` (`6.5–8.5`) and `Free Chlorine` (`0.20–1.00`) have `acc == perm`, making `S1` mathematically unreachable. | Implemented Fig. 4's `0.08 * (accHi - accLo)` inner warning band on tight non-zero limits (`ph`, `chl`, `temp`, `flow`, `do` upper), keeping `tur=0` and `tds=0` as `S0 Acceptable`. |
| 4 | **One-Shot ESP32 Polling** (`:943-966, :1614-1619`) | `esp32` mode only polled once on switch/click; the 1.5s timer fell back to the local simulator. | Added continuous serialized 1.5s HTTP polling in `esp32` mode, parsing full `/data` (including `plc.autoMode`/`mode`, `tamperSeal`, partial JSON, and `null` -> `--` safely) with automatic Sparkplug B simulated fallback if unreachable. |
| 5 | **Shared Node History Contamination & Static LWT** (`:1019, :1457-1463`) | Clicking `NODE-01..04` reused one global `history` array, injecting step-spikes into Z-score/Mahalanobis/DES; topology badges hardcoded `LWT ONLINE`. | Isolated 4 per-node history buffers (`<= 120` points each) and state maps; topology badges dynamically show `LWT ONLINE` / `LWT OFFLINE` matching `wanOutage`. |
| 6 | **Stubbed Store-and-Forward & Webhooks** (`:399, :662-663, :854, :1091`) | `sdQueue` buffered only 4/8 parameters; capture counters (`180/179`) were static; webhook badges were static text. | Buffered all 8 parameters + `wqi` + `tamperSeal` in SQLite `sd_queue` and UI; computed live `capturePct` (`>= 85%` green, `< 85%` red); wired real HTTP `POST /api/webhooks/sink` dispatch on critical alerts. |
| 7 | **Paused Wiper Countdown Stall** (`:773-785, :1615`) | `wiperTimer` decremented inside `runTelemetryTick()`, freezing whenever `paused === true`. | Replaced tick counter with wall-clock `Date.now()` (`time.monotonic()` in backend; 32-bit rollover-safe `uint32_t` arithmetic in firmware) checked on independent timers so 5s wiper always completes even while paused. |
| 8 | **Chart Y-Axis Squash** (`:1223-1224`) | Including `fc.f30` in Y-axis bounds compressed historical telemetry during steep forecast slopes. | Computed Y-axis bounds strictly from `accLo`/`permLo` and historical readings, clamping the `+30m` forecast marker inside chart bounds. |
| 9 | **Incomplete Calibration Form** (`:534-556`) | Only 3 sensors (`ph`, `temp`, `tur`) were selectable; `Annual NABL` could not be logged. | Expanded `#calParam` to all 8 parameters + `nabl` (`Annual NABL Lab ISO 17025`) plus `#calCertId`, enforcing CPCB July 2025 tolerances and 2-consecutive-fail `MANDATORY RECALIBRATION`. |
| 10 | **RBAC Enforcement Gaps** (`:505, :564, :1435`) | `regulator` could still click `outageBtn`, `tamperBtn`, and `simScenario`, and `auditor` was not locked out of plant operational controls. | Enforced strict RBAC across UI controls (`regulator` read-only across all tabs; `auditor` calibration/ledger only, locked out of `#simScenario`, `#simResetBtn`, `#outageBtn`, `#tamperBtn`, `#pauseBtn`, Tab 3 PLC, and `[data-ack]`) and HTTP `403` / WS `403` enforcement in backend and firmware. |
| 11 | **PDF Export From Tabs 2–4 & Tab 4 Grid** (`:502, :534, :1328`) | Hidden `#mainChart` (`clientWidth === 0`) produced stale/blank PDF snapshots from Tabs 2–4; Tab 4 inline `grid-column: span 6` ignored `@media (max-width: 1024px)`. | Added offscreen canvas rendering in `openPdfReport()` (always fresh chart PNG from any tab, plus calibration table, capture %, tamper status, and full 64-hex hash) and replaced inline styles with `.col-6` responsive CSS rules. |
| 12 | **USGS Flow Scaling Label & XSS Hardening** (`:240, :1096, :1195`) | UI label stated `(x101.94)` while code divided by `1000` for plant intake scaling; alert notes/ledger details were interpolated unescaped into HTML. | Clarified UI label as `cfs→m³/h (plant intake scaled)` and applied strict HTML escaping (`esc(...)`) across all dynamic DOM/PDF tables. |

---

## 3. Shared Mathematical & State-Machine Specification

1. **BIS IS 10500:2012 Limits & Weights:**
   - `ph` (`6.5–8.5`, `w=0.25`), `tur` (`<=1.0` acc / `<=5.0` perm NTU, `w=0.20`), `tds` (`<=500` / `<=2000` mg/L, `w=0.15`), `do` (`>=5.0` / `>=4.0` mg/L, `w=0.12`), `temp` (`10–30` / `10–35` °C, `w=0.10`), `chl` (`0.20–1.00` mg/L, `w=0.07`), `orp` (`250–650` / `200–750` mV, `w=0.06`), `flow` (`15–500` / `15–800` m³/h, `w=0.05`).
   - Non-finite inputs (`NaN`, `±Inf`) evaluate to `S2` (`subScore = 0.0`) in backend analytics and edge firmware; UI safely renders `--` without runtime exceptions.
   - Note on `S1` Sub-Score & Interlock 3-Layer Parity: Backend (`backend/analytics.py`), ESP32-S3 firmware (`aquasense_firmware_core.h`), and Web SCADA (`AquaSense_Institutional_Platform.html`) all assign `subScore = 75.0` for `S1` (matching Technical Report §3.1 band tests `86 -> 81` and `100 -> 94`), renormalize non-biofouled WQI excluding `SF` biofouled channels (`computeNonBiofouledWqi` / `compute_wqi(..., exclude_keys=...)`), and return HTTP `409` when manual actuator fields are sent in `AUTO SCADA` mode.
2. **Predictive AI & Forecasting:**
   - 20-sample Z-score (`N >= 8`, noise floor `p.noise`), Mahalanobis Index $D_M = \sqrt{\frac{1}{8}\sum z_k^2}$ (contamination alert if `breachedCount >= 2 || D_M > 2.2`), `N >= 10` flatline biofouling `SF` (`variance < 1e-7`, `flow` excluded).
   - Holt's Double Exponential Smoothing ($\alpha = 0.35, \beta = 0.15$, `slopePerMin = trend * 0.6`, clamped `>= 0`).
   - Plume ETA: `round((dist_km * 1000) / (vel_ms * 60))` with zero/negative safety defaults.
3. **Closed-Loop Interlocks & Firmware Signal Conditioning:**
   - Dry-Run Interlock: `flow < 15.0 m³/h` forces `P-201 = 0%` and `B-301 = 0%` even in `MANUAL OVERRIDE`.
   - Edge Signal Conditioning (`aquasense_firmware_core.h`): 5-sample median filter, 2-point pH buffer calibration (`7.00` & `4.01`/`9.20`), 25°C TDS temperature compensation ($\text{TDS}_{25} = \text{TDS}_{\text{raw}} / (1 + 0.02(T - 25))$), Modbus RTU `0x03` CRC-16 (`0xA001`), DS18B20 `-127`/`85` sentinel rejection, 32-bit `millis()` rollover-safe debounce/WDT/wiper, and LittleFS/SD `/queue.bin` binary CRC-protected ring buffer.
4. **SHA-256 Audit Ledger:**
   - Canonical block input: `block + "|" + ts + "|" + actor + "|" + action + "|" + details + "|" + prevHash` (`genesis prevHash = "0"*64`).

---

## 4. Verification Blueprint

1. **Backend Static & Unit/Integration Verification:** `python -m ruff check backend` & `python -m pytest backend/tests/test_backend.py -v` (`37` tests).
2. **Firmware Static & Host C++17 Verification:** `powershell -ExecutionPolicy Bypass -File "04_ESP32_Firmware/test_harness/run_firmware_checks.ps1"` (`366` C++17 assertions compiled with MSVC `/W4 /WX /std:c++17` under both `arduino-esp32` v2.x & v3.x).
3. **End-to-End 4-Tier Verification:** `python e2e_tests/run_e2e.py` (and `--contract-mock`) executing `233` automated tests across Headless Chrome CDP UI workflows, FastAPI HTTP/WebSocket APIs, SQLite persistence, and MSVC C++17 firmware checks.
