# AquaSense Innovators — Milestone 2 Complete Submission Guide (v4.0 Industrial SCADA)

Every answer below has been updated to reflect **AquaSense Industrial SCADA v4.0** (`AquaSense_Institutional_Platform.html`), your updated v4.0 engineering diagrams, and your field-deployment visual.

---

## Form Answers (Copy-Paste Ready)

### Project Type (Deliverable) — *Select at most 2 options*
- [x] **App with code**
- [x] **Engineering Product/Utility**

---

### Q9. Project Design Description and Diagrams (1 Mark)
*Limit: 500 characters. (Current count: 496 characters)*

> AquaSense v4.0 uses a 5-layer industrial SCADA architecture: RS-485 Sensing (8 parameters: pH, Temp, Turbidity, TDS, DO, ORP, Chlorine, Flow), IP66 ESP32-S3 Gateway (median filter, calibration, watchdog, tamper switch, SD store-and-forward), Resilient Transport (Live USGS API, Sparkplug B, CPCB OCEMS JSON), and a 4-tab Web SCADA UI. A 6-stage DFD and S0/S1/S2/SF state machine drive BIS IS 10500 limits, Mahalanobis/biofouling AI, 30m DES forecasts, PLC interlocks, SHA-256 ledger & A4 PDF export.

---

### Q10. Upload the Project Design Diagrams (1 Mark)
*Limit: Up to 3 files (Word, PPT, PDF, Image), max 10 MB each.*

Upload your 3 primary updated v4.0 diagrams:
1. **System Architecture (v4.0)** — Five-layer industrial architecture (`watermarked_img_14704035613056099015.jpg`)
2. **Data-Flow Diagram Level 1 (v4.0)** — 6-stage telemetry, AI & PLC pipeline (`watermarked_img_9786740882350769488.jpg`)
3. **Alert, Predictive AI & PLC Interlock State Machine** — S0/S1/S2/SF logic (`watermarked_img_13706989337911333387.jpg`)
*(Note: The updated SCADA v4.0 UI Wireframe and IP66 Field Deployment Concept photo are also embedded in your Technical Report PDF.)*

---

### Q11. Running / Partial Build / Implementation / Demo (2 Marks)

> We built **AquaSense Industrial SCADA v4.0**, a zero-dependency web SCADA and compliance platform (HTML5, CSS3, vanilla JavaScript, Canvas API, WebCrypto SHA-256), updating our Milestone 1 technology stack to **IoT, Sensors, Data Analytics, and Web Platform** to match this build.
>
> **Implemented & Working Modules:**
> - **Live Telemetry & Stress Simulator (Tab 1):** Streams real-time river data from the **USGS Water Services REST API** (6 verified stations + custom 8-digit lookup with automatic offline snapshot fallback), supports local **ESP32-S3 / Backend JSON polling**, and provides a **5-scenario industrial stress simulator** (*Normal*, *Acidic Discharge*, *Monsoon Runoff*, *High-TDS Sewage Surge*, *Probe Biofouling Fault*). Displays a 4-stage Plant Topology, Plume ETA calculator, 8 BIS IS 10500 parameter cards, weighted 0–100 WQI gauge, and a high-DPI live chart with +30m/+60m DES forecasting.
> - **Predictive AI & Fault Diagnostics (Tab 2):** Computes rolling 20-sample z-scores, multivariate Mahalanobis deviation, and variance-collapse biofouling detection (SF state), plus RBAC-enforced operator alert acknowledgment.
> - **Closed-Loop Automation & Interlocks (Tab 3):** AUTO SCADA vs. Manual Override, automatic diversion valve (`XV-101`), coagulant dosing, aeration blower, 5-second optical probe wiper, Dry-Run flow interlock (< 15 m³/h), and watchdog heartbeat.
> - **CPCB OCEMS, Calibration & Tamper Audit (Tab 4):** 4G outage SD store-and-forward simulator, CPCB OCEMS / Sparkplug B payload inspector, CPCB July 2025 calibration lifecycle manager, enclosure reed-switch tamper alarm, verifiable SHA-256 audit ledger, CSV export, and **Live A4 PDF Compliance Report** generator.
>
> **Under Development:**
> - Physical IP66 solar-powered ESP32-S3 + RS-485 Modbus RTU probe enclosure assembly and bench calibration (industrial firmware `esp32_aquasense_firmware.ino` is written and included in the project folder).

---

### Q12. Upload the Complete Project Folder Link (1.5 Marks)
> `[Insert GitHub Repository or Google Drive Link — set to "Anyone with the link can view"]`

**Recommended Project Folder Structure:**
```text
AquaSense_Innovators_Milestone2/
├── README.md
├── 01_Milestone1_Proposal/
│   └── Milestone1_Problem_Identification_Proposal.pdf
├── 02_Design_Diagrams_v4/
│   ├── 0_field_deployment_concept.jpg
│   ├── 1_system_architecture_v4.jpg
│   ├── 2_dataflow_diagram_v4.jpg
│   ├── 3_alert_ai_interlock_state_machine_v4.jpg
│   └── 4_scada_ui_wireframe_v4.jpg
├── 03_Prototype_SCADA_Platform/
│   └── AquaSense_Institutional_Platform.html   (Open directly in any browser)
├── 04_ESP32_Firmware/
│   └── esp32_aquasense_firmware.ino
├── 05_Documentation/
│   ├── AquaSenseInnovators_TechnicalReport.pdf
│   └── Milestone2_Form_Answers_and_Reel_Script.md
└── 06_Demo_Video/
    └── AquaSense_SCADA_Demo_Reel.mp4
```

---

### Q13. Short Video and Reel Link (90–150 seconds) (2 Marks)
> `[Insert Google Drive or Unlisted YouTube Link — set to "Anyone with the link can view"]`

---

### Q14. Supporting Document Type (0.5 Mark)
- [x] **Technical Report**

---

### Q15. Upload the Supporting Document (1 Mark)
- Export the updated Technical Report as PDF and name it:
  **`AquaSenseInnovators_TechnicalReport.pdf`**

---

### Q16. Option That Best Describes Your Prototype Right Now — *Select 2 options*
- [x] **Some modules working**
- [x] **more than 60% completed**

---

### Q17. Upload the Milestone One Submitted PDF (1 Mark)
- Upload **`Milestone 1 — Problem Identification & Project Proposal (8 Marks).pdf`**.

---

### Q18. Main Task of Each Team Member (1 Mark)
```text
S26CSEU3447 - Harpreet Kaur - System architecture, BIS IS 10500 & CPCB OCEMS compliance mapping, project coordination & Milestone 2 submission
S26CSEU3466 - Moh Sameer Pasha - SCADA v4.0 web platform, live USGS API integration, high-DPI canvas charting & live A4 PDF report generator
S26CSEU3459 - Nivaan Singh - Predictive AI engine (Mahalanobis, biofouling classifier, Holt's forecast), PLC interlocks & scenario verification
S26CSEU3463 - Mouli Nandan - Industrial ESP32-S3 firmware (RS-485/OCEMS/Sparkplug B, tamper & store-and-forward) & v4.0 design diagrams
S26CSEU3468 - Shatakshi Raj - Technical report documentation, SHA-256 audit & calibration workflow verification, folder compilation & demo reel
```

---

### Q19. Anything the Evaluator Should Know? Or Project Challenges (1 Mark)
*Limit: 200–300 characters. (Current count: 284 characters)*

> AquaSense v4.0 streams live USGS river data (with offline snapshot fallback) plus a 5-scenario industrial simulator, since ESP32-S3 hardware is not yet assembled (firmware included). Updated M1 tech stack to IoT, Sensors, Data Analytics & Web Platform. Try Live A4 PDF export!

---

## 120-Second Demo Reel Script (v4.0 SCADA)

**Target Duration:** 120 seconds (within the 90–150s requirement).

| Time | On-Screen Visual | Narration / Voiceover |
| :--- | :--- | :--- |
| **0:00 – 0:15** | Briefly show the **IP66 Field Deployment Concept photo** & **v4.0 Architecture Diagram**, then open `AquaSense_Institutional_Platform.html` in **Live USGS Telemetry** mode (Tab 1). | "Hi, we are **AquaSense Innovators** from Bennett University. Manual water testing is too slow to prevent contamination events. Meet **AquaSense Industrial SCADA v4.0**—our real-time water quality, predictive AI, and CPCB OCEMS compliance platform." |
| **0:15 – 0:35** | Show the **8 BIS IS 10500 parameter cards**, click between **Plant Topology nodes**, and hover over the **live chart + 30-min cyan forecast**. | "Right now, AquaSense is streaming live river telemetry from the **USGS Water Services API**, mapping 8 industrial parameters against BIS IS 10500 limits into a weighted 0-to-100 WQI gauge, with a 30-minute Double Exponential Smoothing forecast plotted right on the chart." |
| **0:35 – 1:00** | Switch mode to **Industrial Stress Simulator** → select **Probe Biofouling / pH Flatline Fault**, then open **Tab 2 (Predictive AI)**. | "To test fault diagnostics, we switch to our stress simulator and trigger a **pH Biofouling Flatline**. In Tab 2, our multivariate AI isolates this single-probe variance collapse into the SF Sensor Fault state—preventing false valve trips." |
| **1:00 – 1:25** | Open **Tab 3 (Closed-Loop Automation)** → click **Run 5s Cleaning Cycle** (clears biofouling), then show **Dry-Run Interlock** and **Diversion Valve XV-101**. | "In Tab 3, operators can trigger a 5-second optical probe wiper to clear biofouling, while AUTO SCADA automatically diverts effluent valve XV-101 during critical breaches and enforces dry-run pump interlocks." |
| **1:25 – 1:45** | Open **Tab 4 (CPCB OCEMS & Audit)** → click **Simulate Enclosure Door Opened** and **Verify Chain Integrity**. | "Tab 4 implements CPCB's July 2025 calibration protocol, 4G outage SD store-and-forward buffering, and a **SHA-256 tamper-evident audit ledger** that logs every door-open alarm and operator action." |
| **1:45 – 2:00** | Click **Export Live A4 PDF Report** in the top bar to show the live generated A4 compliance report. | "Finally, one click generates a print-ready **Live A4 Compliance Report** with real readings, embedded chart, and SHA-256 verification. Thank you for watching!" |