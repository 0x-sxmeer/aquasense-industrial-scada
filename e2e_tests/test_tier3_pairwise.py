"""Tier 3: Cross-Feature Pairwise Combinatorial Tests (22 tests >= 19 required).

Derived strictly from e2e_test_matrix.md § 5.
"""

from __future__ import annotations

import asyncio
import csv
import json
import re
from pathlib import Path
from typing import Any

import pytest

from cdp_client import ChromeSession
from conftest import EdgeProbeController

pytestmark = pytest.mark.tier3


async def _switch_mode(page: ChromeSession, mode: str) -> None:
    await page.select("#modeSelect", mode)
    await page.wait_for(f"!document.querySelector('#bar-{mode}').classList.contains('hidden')", timeout=8.0)


async def _open_tab(page: ChromeSession, tab_id: str) -> None:
    await page.click(f".nav-tab[data-tab='{tab_id}']")
    await page.wait_for(f"!document.querySelector('#{tab_id}').classList.contains('hidden')", timeout=5.0)


async def _push_edge_sample(page: ChromeSession, edge_probe: EdgeProbeController, **vals: Any) -> None:
    edge_probe.set_values(**vals)
    prev_hb = await page.text("#wdtCounter")
    await page.click("#espTestBtn")
    await page.wait_for(
        f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(prev_hb)}",
        timeout=5.0,
    )


async def _connect_edge(page: ChromeSession, edge_probe: EdgeProbeController) -> None:
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", edge_probe.url)
    await _push_edge_sample(page, edge_probe)


async def test_T3_01_sf_biofouling_auto_wiper_and_inhibits_false_valve_trip(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Sensor Biofouling / pH Flatline Fault"
    await _open_tab(page, "tab3")
    assert await page.text("#valveBtn") == "Normal Outfall"
    assert await page.is_disabled("#wiperBtn") or "CLEANING" in await page.text("#wiperStatus") or "complete" in (await page.text("#wiperStatus")).lower()


async def test_T3_02_sf_biofouling_does_not_mask_real_turbidity_s2_override(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _push_edge_sample(page, edge_probe, ph=7.42, tur=6.5)
    await _open_tab(page, "tab3")
    assert "DIVERTED" in await page.text("#valveBtn")


async def test_T3_03_wan_outage_lwt_offline_buffer_flush_and_ledger_verify(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    assert "OFFLINE" in await page.text("#wanStatus")
    await _open_tab(page, "tab1")
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#topoGrid .topo-node .badge')).map(e => e.textContent.trim())"
    )
    assert badges == ["LWT OFFLINE"] * 4
    for _ in range(5):
        await _push_edge_sample(page, edge_probe, ph=7.35)
    await _open_tab(page, "tab4")
    assert int(re.findall(r"\d+", await page.text("#sdQueueVal"))[0]) >= 5
    await page.click("#outageBtn")
    assert await page.text("#sdQueueVal") == "0 pkts"
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('STORE_FORWARD_FLUSH')", timeout=5.0)
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)


async def test_T3_04_two_fail_cal_triggers_mandatory_recal_alert_webhook_ledger(
    page: ChromeSession, http_client
) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    for meas in ("7.40", "7.42"):
        await page.fill("#calRef", "7.00")
        await page.fill("#calMeas", meas)
        await page.click("#calSubmitBtn")
        await asyncio.sleep(0.2)
    await page.wait_for("document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)
    await _open_tab(page, "tab2")
    assert "MANDATORY RECALIBRATION" in await page.text("#alertLogList")
    wh = (await http_client.get("/api/webhooks")).json()["deliveries"]
    assert any(d["statusCode"] == 200 for d in wh)
    # Reset calibration back to compliant
    await _open_tab(page, "tab4")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.00")
    await page.click("#calSubmitBtn")


async def test_T3_05_node_switch_isolates_history_and_clean_des_z(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await page.click(".topo-node[data-node='0']")
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=4.8, tur=8.0, tds=1800, do=2.2)
    await page.click(".topo-node[data-node='3']")
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Nominal Process"


async def test_T3_06_pdf_export_from_tab4_reflects_latest_chart_data(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _open_tab(page, "tab4")
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.75)
    await _open_tab(page, "tab4")
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    sheet = await page.text("#pdfSheet")
    assert "5.75" in sheet
    img_src = await page.eval("document.querySelector('#pdfSheet img[alt=\"Live Chart\"]')?.src || ''")
    assert img_src.startswith("data:image/png;base64,")


async def test_T3_07_paused_telemetry_still_completes_5s_wiper_and_logs(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "biofouling")
    await page.click("#pauseBtn")
    await _open_tab(page, "tab3")
    await page.click("#wiperBtn")
    await page.wait_for("!document.querySelector('#wiperBtn').disabled", timeout=7.5)
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('ACTUATOR_CLEAN')", timeout=5.0)
    await page.click("#pauseBtn")


async def test_T3_08_esp32_mode_reflects_remote_control_and_ledger(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", f"{target_info['base_url']}/data")
    r = await http_client.post("/api/control", json={"actor": "operator", "mode": "MANUAL", "valveDiverted": True})
    assert r.status_code == 200
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=5.0)
    await _open_tab(page, "tab3")
    assert await page.text("#overrideBtn") == "MANUAL OVERRIDE"
    assert "DIVERTED" in await page.text("#valveBtn")
    await http_client.post("/api/control", json={"actor": "operator", "mode": "AUTO", "valveDiverted": False})


async def test_T3_09_dry_run_low_flow_forces_pumps_off_and_logs_alert_ledger(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    await page.click("#testDryRunBtn")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"
    await _open_tab(page, "tab1")
    assert await page.text(".t-card[data-param='flow'] .badge") == "Critical"
    await _open_tab(page, "tab2")
    assert "DRY-RUN INTERLOCK TRIPPED" in await page.text("#alertLogList")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('INTERLOCK_TRIP')", timeout=5.0)


async def test_T3_10_tamper_alarm_updates_cpcb_and_sparkplug_protocols(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_ALARM')", timeout=5.0)
    await page.select("#protoSelect", "cpcb")
    assert json.loads(await page.text("#protoBox"))["tamperSeal"] == "BREACHED"
    await page.click("#tamperBtn")  # restore


async def test_T3_11_rbac_auditor_calibrates_then_operator_acks_alert(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.3)
    await page.select("#rbacSelect", "auditor")
    await _open_tab(page, "tab2")
    assert await page.is_disabled("#alertLogList [data-ack]")
    await _open_tab(page, "tab4")
    await page.select("#calParam", "tds")
    await page.fill("#calRef", "300")
    await page.fill("#calMeas", "305")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('NABL Lab Auditor')", timeout=5.0)

    await page.select("#rbacSelect", "operator")
    await _open_tab(page, "tab2")
    await page.click("#alertLogList [data-ack]")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('Plant Operator')", timeout=5.0)


async def test_T3_12_rbac_regulator_readonly_allows_verify_and_pdf(
    page: ChromeSession, http_client
) -> None:
    await page.select("#rbacSelect", "regulator")
    await _open_tab(page, "tab4")
    assert await page.is_disabled("#outageBtn")
    assert await page.is_disabled("#tamperBtn")
    assert await page.is_disabled("#calSubmitBtn")
    assert (await http_client.post("/api/outage", json={"actor": "regulator", "online": False})).status_code == 403
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")


async def test_T3_13_acidic_ramp_projects_des_breach_on_chart_and_tab2(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for ph in [7.35, 7.20, 7.05, 6.90, 6.75, 6.60]:
        await _push_edge_sample(page, edge_probe, ph=ph)
    badges = await page.text("#forecastBadges")
    m = re.search(r"\+30m:\s*([\d.]+)", badges)
    assert m and float(m.group(1)) < 6.5
    await _open_tab(page, "tab2")
    eta = await page.eval("document.querySelectorAll('#forecastTbody tr')[0].children[5].textContent.trim()")
    assert eta == "< 30 min"


async def test_T3_14_usgs_mississippi_wqi_and_independent_plume_eta(page: ChromeSession) -> None:
    await page.select("#usgsStation", "07374000")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('07374000')", timeout=6.0)
    assert await page.text("#wqiBand") in ("Fair", "Poor")
    await page.fill("#plumeDist", "5.0")
    await page.fill("#plumeVel", "1.2")
    assert await page.text("#plumeEtaOut") == "ETA: 69 min"


async def test_T3_15_alert_ack_note_hash_appears_in_pdf_report(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.3)
    await _open_tab(page, "tab2")
    await page.fill("#ackNoteInput", "Valve checked")
    await page.click("#alertLogList [data-ack]")
    await asyncio.sleep(0.2)
    await page.click("#pdfBtn")
    sheet = await page.text("#pdfSheet")
    assert "Plant Operator" in sheet
    assert re.search(r"[0-9a-f]{64}", sheet)


async def test_T3_16_dark_theme_redraws_chart_and_hover_works(page: ChromeSession) -> None:
    await page.click("#themeBtn")
    assert await page.eval("document.documentElement.dataset.theme") == "dark"
    await page.hover("#mainChart", rel_x=0.5, rel_y=0.5)
    assert "•" in await page.text("#chartHover")


async def test_T3_17_over_50_events_survive_backend_restart_and_verify(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    if not target_info.get("restart"):
        pytest.skip("External --base-url cannot be restarted")
    for i in range(55):
        r = await http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "SHIFT_OP", "details": f"row_{i}"})
        assert r.status_code == 201
    target_info["restart"]()
    await page.reload()
    await _open_tab(page, "tab4")
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    v = (await http_client.get("/api/ledger/verify")).json()
    assert v["valid"] is True and v["totalBlocks"] >= 55


async def test_T3_18_firmware_json_schema_ingested_cleanly_by_esp32_mode(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _switch_mode(page, "esp32")
    edge_probe.set_raw(
        json.dumps(
            {
                "stationId": "ESP32S3_GN01",
                "ph": 7.41, "temp": 25.2, "tur": 0.72, "tds": 310,
                "do": 7.1, "orp": 405, "chl": 0.52, "flow": 92.5,
                "tamperSeal": "INTACT", "wdtBeat": 42,
            }
        )
    )
    await page.fill("#espEndpoint", edge_probe.url)
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=5.0)
    assert "7.41" in await page.text(".t-card[data-param='ph'] .t-val")


async def test_T3_19_auto_scada_dosing_and_blower_respond_to_tur_and_do(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, tur=5.0, do=4.2)
    await _open_tab(page, "tab3")
    dosing = int((await page.text("#dosingVal")).rstrip("%"))
    blower = int((await page.text("#blowerVal")).rstrip("%"))
    assert dosing >= 70  # 15 + 12*5 = 75%
    assert blower == 85


async def test_T3_20_viewport_1024px_tab4_outage_and_calibration_clickable(page: ChromeSession) -> None:
    await page.set_viewport(1024, 768)
    await _open_tab(page, "tab4")
    await page.assert_no_horizontal_overflow()
    await page.click("#outageBtn")
    assert "OFFLINE" in await page.text("#wanStatus")
    await page.click("#outageBtn")
    await page.select("#calParam", "do")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.10")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('COMPLIANT')", timeout=5.0)


async def test_T3_21_buffer_reset_cleans_csv_export_to_20_rows(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "acidic")
    await page.click("#simResetBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Telemetry buffer reset')", timeout=4.0)
    dl_dir = Path(page.download_dir)
    for f in dl_dir.glob("*.csv"):
        f.unlink()
    await page.click("#csvBtn")
    await asyncio.sleep(0.5)
    files = list(dl_dir.glob("AquaSense_SCADA_*.csv"))
    assert files
    with open(files[0], "r", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert 21 <= len(rows) <= 23


async def test_T3_22_calibration_lifecycle_reflected_in_live_a4_pdf(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "tds")
    await page.fill("#calRef", "300")
    await page.fill("#calMeas", "302")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('COMPLIANT')", timeout=5.0)
    await page.click("#pdfBtn")
    sheet = await page.text("#pdfSheet")
    assert "TDS" in sheet
    assert "Annual NABL" in sheet


async def test_T3_23_alerts_and_ack_persist_across_reload(
    page: ChromeSession, edge_probe: EdgeProbeController, http_client, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: B2 persistent alert ack requires real backend + institutional UI")

    # 1. Backend-originated tamper alert + ack survives reload
    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_ALARM')", timeout=5.0)
    await _open_tab(page, "tab2")
    await page.wait_for("document.querySelector('#alertLogList')?.textContent.includes('HARDWARE TAMPER ALARM')", timeout=5.0)
    await page.fill("#ackNoteInput", "Reed switch inspected")
    await page.click("#alertLogList [data-ack]")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('Reed switch inspected')", timeout=5.0)

    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        al_list = (await http_client.get("/api/alerts")).json()["alerts"]
        if any(a["ack"] and a["ackNote"] == "Reed switch inspected" for a in al_list):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("Tamper alert ack did not persist to /api/alerts")

    # 2. External edge_probe alert + ack persists via POST /api/alerts & POST /api/alerts/ack across reload
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    await page.wait_for("document.querySelector('#alertLogList')?.textContent.includes('pH CRITICAL BREACH')", timeout=5.0)
    await page.fill("#ackNoteInput", "Acid feed isolated")
    await page.click("#alertLogList [data-ack]")

    deadline2 = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline2:
        al_list = (await http_client.get("/api/alerts")).json()["alerts"]
        if any(a["ack"] and a["ackNote"] == "Acid feed isolated" for a in al_list):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("Edge alert ack did not persist to /api/alerts")

    await page.reload()
    await page.wait_for("window.__aquasenseReady === true", timeout=12.0)
    await _open_tab(page, "tab2")
    log_txt = await page.text("#alertLogList")
    assert "pH CRITICAL BREACH" in log_txt
    assert "HARDWARE TAMPER ALARM" in log_txt
    assert "ACK by Plant Operator" in log_txt

    # 3. Alert triggered by external edge_probe while viewing as auditor can still be acked by operator & survives reload
    edge_probe.reset()
    await page.select("#rbacSelect", "auditor")
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.1)
    await page.select("#rbacSelect", "operator")
    await _open_tab(page, "tab2")
    await page.wait_for("document.querySelector('#alertLogList')?.textContent.includes('5.10')", timeout=5.0)
    await page.fill("#ackNoteInput", "Cross-role ack persisted")
    await page.click("#alertLogList [data-ack]")

    deadline3 = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline3:
        al_list = (await http_client.get("/api/alerts")).json()["alerts"]
        if any(a["ack"] and a["ackNote"] == "Cross-role ack persisted" for a in al_list):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("Cross-role edge alert ack did not persist to /api/alerts")

    await page.reload()
    await page.wait_for("window.__aquasenseReady === true", timeout=12.0)
    await _open_tab(page, "tab2")
    assert "5.10" in await page.text("#alertLogList")

    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")  # restore INTACT


async def test_T3_24_esp32_backend_mode_full_sync_no_dup_webhooks_and_reload_hydration(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: B3 full backend sync & reload hydration requires real backend")

    # 1. Reload hydration of activeNode, paused, plc, tamperSeal, wanOutage, and alerts
    await http_client.post("/api/nodes/NODE-02/select")
    await http_client.post("/api/telemetry/pause", json={"actor": "operator", "paused": True})
    await http_client.post("/api/control", json={"actor": "operator", "mode": "MANUAL", "valveDiverted": True})
    await http_client.post("/api/tamper", json={"actor": "operator", "breached": True})
    await http_client.post("/api/outage", json={"actor": "operator", "online": False})

    await page.reload()
    await page.wait_for("window.__aquasenseReady === true", timeout=12.0)

    assert await page.text("#pauseBtn") == "Resume"
    assert await page.has_class(".topo-node[data-node='1']", "active")
    badges = await page.eval("Array.from(document.querySelectorAll('#topoGrid .topo-node .badge')).map(e => e.textContent.trim())")
    assert badges == ["LWT OFFLINE"] * 4

    await _open_tab(page, "tab2")
    assert "HARDWARE TAMPER ALARM" in await page.text("#alertLogList")

    await _open_tab(page, "tab3")
    assert await page.text("#overrideBtn") == "MANUAL OVERRIDE"
    assert "DIVERTED" in await page.text("#valveBtn")

    await _open_tab(page, "tab4")
    assert "Close Enclosure Door" in await page.text("#tamperBtn")
    assert "OFFLINE" in await page.text("#wanStatus")

    # Restore clean state before testing esp32 polling sync
    await http_client.post("/api/telemetry/pause", json={"actor": "operator", "paused": False})
    await http_client.post("/api/outage", json={"actor": "operator", "online": True})
    await http_client.post("/api/tamper", json={"actor": "operator", "breached": False})
    await http_client.post("/api/control", json={"actor": "operator", "mode": "AUTO", "valveDiverted": False})
    await http_client.post("/api/nodes/NODE-04/select")

    # 2. Switch to esp32 mode targeting backend /data -> verify clean history hydration, WQI parity, link sync, wiper sync & no dup webhooks
    await http_client.post("/api/telemetry/pause", json={"actor": "operator", "paused": True})
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", f"{target_info['base_url']}/data")

    # S1 boundary parity: ph=6.65 -> backend wqi=94 and UI #wqiVal=94
    await http_client.post(
        "/api/telemetry/tick",
        json={
            "nodeId": "NODE-04",
            "customValues": {
                "ph": 6.65, "temp": 24.5, "tur": 0.85, "tds": 295.0,
                "do": 6.80, "orp": 390.0, "chl": 0.48, "flow": 84.0,
            },
        },
    )
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=6.0)
    backend_wqi = (await http_client.get("/data")).json()["wqi"]
    assert backend_wqi == 94
    assert await page.text("#wqiVal") == "94"

    # Switching USGS -> same-origin /data hydrates backend history without USGS temperature jump
    await _open_tab(page, "tab2")
    temp_slope = await page.eval("document.querySelectorAll('#forecastTbody tr')[1].children[2].textContent.trim()")
    assert abs(float(temp_slope.replace("/m", ""))) < 0.2, f"Unexpected USGS jump in temp slope: {temp_slope}"

    # Clicking NODE-01 in same-origin esp32 mode selects and stays on NODE-01
    await _open_tab(page, "tab1")
    await page.click(".topo-node[data-node='0']")
    await page.wait_for("document.querySelector('.topo-node[data-node=\"0\"]')?.classList.contains('active')", timeout=5.0)
    assert (await http_client.get("/data")).json()["node"] == "NODE-01"
    await page.click(".topo-node[data-node='3']")
    await page.wait_for("document.querySelector('.topo-node[data-node=\"3\"]')?.classList.contains('active')", timeout=5.0)

    # Link sync during outage & after restore
    await http_client.post("/api/outage", json={"actor": "operator", "online": False})
    await http_client.post("/api/telemetry/tick", json={"nodeId": "NODE-04", "count": 2})
    backend_link = (await http_client.get("/data")).json()["link"]
    await page.click("#espTestBtn")
    await page.wait_for(
        f"document.querySelector('#sdQueueVal')?.textContent.trim() === '{backend_link['sdQueueLen']} pkts'",
        timeout=5.0,
    )
    assert "OFFLINE" in await page.text("#wanStatus")
    await http_client.post("/api/outage", json={"actor": "operator", "online": True})
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#sdQueueVal')?.textContent.trim() === '0 pkts'", timeout=5.0)
    assert "ONLINE" in await page.text("#wanStatus")

    # Wiper sync
    await http_client.post("/api/control", json={"actor": "operator", "triggerWiper": True})
    await page.click("#espTestBtn")
    await _open_tab(page, "tab3")
    await page.wait_for("document.querySelector('#wiperBtn')?.disabled === true", timeout=5.0)
    assert "CLEANING ACTIVE" in await page.text("#wiperStatus")

    # No duplicate webhooks: 1 backend S2 tick -> exactly 1 webhook delivery even across multiple UI polls
    wh_before = len((await http_client.get("/api/webhooks?limit=200")).json()["deliveries"])
    await http_client.post(
        "/api/telemetry/tick",
        json={
            "nodeId": "NODE-04",
            "customValues": {
                "ph": 5.0, "temp": 24.5, "tur": 0.85, "tds": 295.0,
                "do": 6.80, "orp": 390.0, "chl": 0.48, "flow": 84.0,
            },
        },
    )
    await page.click("#espTestBtn")
    await asyncio.sleep(0.25)
    await page.click("#espTestBtn")
    await asyncio.sleep(0.25)
    wh_after = len((await http_client.get("/api/webhooks?limit=200")).json()["deliveries"])
    assert wh_after == wh_before + 1, f"Duplicate webhook detected: before={wh_before}, after={wh_after}"

    await http_client.post("/api/telemetry/pause", json={"actor": "operator", "paused": False})
    await http_client.post("/api/simulator/reset", json={"actor": "operator", "nodeId": "NODE-04"})


async def test_T3_25_external_esp32_post_control_persists_across_polls(
    page: ChromeSession, edge_probe: EdgeProbeController, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: External ESP32 POST /control dispatch targets institutional UI")

    edge_probe.enable_plc()
    await _connect_edge(page, edge_probe)
    await _open_tab(page, "tab3")

    # 1. Switch AUTO -> MANUAL OVERRIDE, divert XV-101, set sliders, trigger 5s wiper
    await page.click("#overrideBtn")
    await page.click("#valveBtn")
    await page.fill("#dosingSlider", "75")
    await page.fill("#blowerSlider", "85")
    await page.click("#wiperBtn")

    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        if len(edge_probe.control_requests) >= 5:
            break
        await asyncio.sleep(0.08)
    assert len(edge_probe.control_requests) >= 5, f"Expected 5 POST /control calls, got {edge_probe.control_requests}"
    assert edge_probe.auto_mode is False
    assert edge_probe.valve_diverted is True
    assert edge_probe.dosing_pct == 75
    assert edge_probe.blower_pct == 85

    # 2. Verify state persists across subsequent 1.5s / manual ESP32 polls (does NOT revert!)
    hb_before = await page.text("#wdtCounter")
    await page.click("#espTestBtn")
    await page.wait_for(
        f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb_before)}",
        timeout=5.0,
    )
    await asyncio.sleep(1.7)
    assert await page.text("#overrideBtn") == "MANUAL OVERRIDE"
    assert "DIVERTED" in await page.text("#valveBtn")
    assert await page.text("#dosingVal") == "75%"
    assert await page.text("#blowerVal") == "85%"

    # 3. Trigger Dry-Run fault -> persists across poll, then clear Dry-Run
    await page.click("#testDryRunBtn")
    deadline2 = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline2:
        if edge_probe.dry_run_active:
            break
        await asyncio.sleep(0.08)
    assert edge_probe.dry_run_active is True
    await page.click("#espTestBtn")
    await asyncio.sleep(0.25)
    assert "INTERLOCK TRIPPED" in await page.text("#dryRunTxt")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"

    await page.click("#testDryRunBtn")
    deadline3 = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline3:
        if not edge_probe.dry_run_active:
            break
        await asyncio.sleep(0.08)
    assert edge_probe.dry_run_active is False

    # 4. Return to AUTO SCADA and check ledger recorded MODE_CHANGE & VALVE_ACTUATION
    await page.click("#overrideBtn")
    deadline4 = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline4:
        if edge_probe.auto_mode:
            break
        await asyncio.sleep(0.08)
    assert edge_probe.auto_mode is True
    await _open_tab(page, "tab4")
    ledger_txt = await page.text("#ledgerTbody")
    assert "MODE_CHANGE" in ledger_txt and "VALVE_ACTUATION" in ledger_txt


async def test_T3_26_file_standalone_external_esp32_control_and_prior_z_parity(
    page: ChromeSession, edge_probe: EdgeProbeController, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: file:// standalone test targets AquaSense_Institutional_Platform.html")

    html_file = target_info["workspace_root"] / "03_Prototype_SCADA_Platform" / "AquaSense_Institutional_Platform.html"
    assert html_file.exists()

    edge_probe.enable_plc()
    await page.goto(html_file.as_uri())
    await page.wait_for("window.__aquasenseReady === true", timeout=12.0)

    try:
        # 1. Pure-JS FIPS 180-4 SHA-256 ledger initializes cleanly on file://
        await _open_tab(page, "tab4")
        await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('SYSTEM_BOOT')", timeout=5.0)

        # 2. Connect to external ESP32 endpoint from file:// origin (Origin: null)
        await _open_tab(page, "tab1")
        await _connect_edge(page, edge_probe)

        # Prior-window Z-score parity on file:// standalone
        for _ in range(20):
            await _push_edge_sample(page, edge_probe, ph=7.35)
        await _push_edge_sample(page, edge_probe, ph=7.65)
        assert "z: 10.0" in await page.text(".t-card[data-param='ph'] .t-meta")

        # 3. External POST /control from file:// persists across subsequent poll
        await _open_tab(page, "tab3")
        await page.click("#overrideBtn")
        await page.click("#valveBtn")
        await page.fill("#dosingSlider", "65")

        deadline = asyncio.get_event_loop().time() + 5.0
        while asyncio.get_event_loop().time() < deadline:
            if len(edge_probe.control_requests) >= 3:
                break
            await asyncio.sleep(0.08)
        assert len(edge_probe.control_requests) >= 3
        assert edge_probe.auto_mode is False
        assert edge_probe.valve_diverted is True
        assert edge_probe.dosing_pct == 65

        hb_before = await page.text("#wdtCounter")
        await page.click("#espTestBtn")
        await page.wait_for(
            f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb_before)}",
            timeout=5.0,
        )
        assert await page.text("#overrideBtn") == "MANUAL OVERRIDE"
        assert "DIVERTED" in await page.text("#valveBtn")
        assert await page.text("#dosingVal") == "65%"

        # 4. Verify pure-JS SHA-256 ledger integrity on file://
        await _open_tab(page, "tab4")
        await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('VALVE_ACTUATION')", timeout=5.0)
        await page.click("#verifyChainBtn")
        await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    finally:
        await page.goto(target_info["base_url"])
        await page.wait_for("window.__aquasenseReady === true", timeout=12.0)


async def test_T3_27_firmware_ai_zscores_sync_and_external_esp32_history_isolation(
    page: ChromeSession, edge_probe: EdgeProbeController, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: Firmware ai.zScores sync & external history isolation targets institutional UI")

    # 1. Start in USGS Mississippi River (tur=18.5 Critical, temp=14.8, tds~267) so history/lastStates hold USGS state
    await page.select("#usgsStation", "07374000")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('07374000')", timeout=6.0)
    await page.wait_for(
        "document.querySelector(\".t-card[data-param='tur'] .badge\")?.textContent.trim() === 'Critical'",
        timeout=5.0,
    )
    alerts_before_switch = await page.eval(
        "Array.from(document.querySelectorAll('#alertLogList .log-item')).map(e => e.textContent)"
    )

    # 2. Switch to external ESP32 mode serving exact firmware buildDataJson() schema (ai.zScores without perSensor/top-level zScores)
    fw_payload = {
        "stationId": "UP_GN_AQUASENSE_01",
        "node": "NODE-04",
        "nodeIndex": 3,
        "ts": "2026-12-01T00:00:00Z",
        "ph": 7.65,
        "temp": 24.5,
        "tur": 0.85,
        "tds": 295,
        "do": 6.80,
        "orp": 390,
        "chl": 0.48,
        "flow": 84.0,
        "q": 100.0,
        "wqi": 100,
        "states": {"ph": 0, "temp": 0, "tur": 0, "tds": 0, "do": 0, "orp": 0, "chl": 0, "flow": 0},
        "ai": {
            "diagnosis": "Nominal Process",
            "confidence": 96,
            "dm": 3.541,
            "flatlineParam": None,
            "zScores": {
                "ph": 10.0,
                "temp": 0.25,
                "tur": -0.5,
                "tds": 0.0,
                "do": 0.1,
                "orp": -0.2,
                "chl": 0.0,
                "flow": 0.0,
            },
        },
        "plc": {
            "mode": "AUTO SCADA",
            "autoMode": True,
            "valveDiverted": False,
            "dosingPct": 25,
            "blowerPct": 45,
            "wiperActive": False,
            "wiperRemainingSec": 0,
            "dryRunTripped": False,
            "wdtBeat": 77,
        },
        "link": {"online": True, "sdQueueLen": 0, "capturePct": 100.0, "totalGenerated": 10, "totalDelivered": 10},
        "tamperSeal": "INTACT",
    }
    edge_probe.set_raw(json.dumps(fw_payload))
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", edge_probe.url)
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #77'", timeout=5.0)
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=5.0)

    # Verify stale USGS history/state was isolated cleanly: no bogus "Turbidity recovered" alert & no 14.8->24.5 temp jump
    alerts_after_switch = await page.eval(
        "Array.from(document.querySelectorAll('#alertLogList .log-item')).map(e => e.textContent)"
    )
    new_alerts = alerts_after_switch[: max(0, len(alerts_after_switch) - len(alerts_before_switch))]
    assert not any("Turbidity recovered" in a for a in new_alerts), f"Stale USGS alert leaked: {new_alerts}"

    # Verify Tab 1 cards match firmware ai.zScores (ph = 10.0, tur = -0.5)
    ph_meta = await page.text(".t-card[data-param='ph'] .t-meta")
    tur_meta = await page.text(".t-card[data-param='tur'] .t-meta")
    assert "z: 10.0" in ph_meta, f"Expected Tab 1 pH card z: 10.0, got {ph_meta}"
    assert "z: -0.5" in tur_meta, f"Expected Tab 1 Turbidity card z: -0.5, got {tur_meta}"

    # Verify Tab 2 AI table AND DES Temperature slope (no USGS 14.8 -> 24.5 jump)
    await _open_tab(page, "tab2")
    ai_rows = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    assert ai_rows[0][0] == "pH" and ai_rows[0][1] == "+10.00"
    assert ai_rows[2][0] == "Turbidity" and ai_rows[2][1] == "-0.50"

    temp_slope = await page.eval("document.querySelectorAll('#forecastTbody tr')[1].children[2].textContent.trim()")
    assert abs(float(temp_slope.replace("/m", ""))) < 0.2, f"USGS temp jump leaked into DES forecast: {temp_slope}"

    # Verify Live A4 PDF matches Tab 1 & Tab 2 zScores (10.00 and -0.50)
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    pdf_rows = await page.eval(
        "Array.from(document.querySelectorAll('#pdfSheet table:nth-of-type(2) tbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    assert pdf_rows[0][0] == "pH" and pdf_rows[0][3] == "10.00"
    assert pdf_rows[2][0] == "Turbidity" and pdf_rows[2][3] == "-0.50"
    await page.click("#closePdfBtn")

    # 3. Verify optional ai.variances sync alongside ai.zScores across all 3 surfaces
    fw_payload["ai"] = {
        "diagnosis": "Sensor Biofouling / pH Flatline Fault",
        "confidence": 94,
        "dm": 0.15,
        "flatlineParam": "pH",
        "zScores": {"ph": 0.0, "temp": 0.1, "tur": -0.1, "tds": 0.0, "do": 0.0, "orp": 0.0, "chl": 0.0, "flow": 0.0},
        "variances": {"ph": 0.0, "temp": 0.014, "tur": 0.0036, "tds": 16.0, "do": 0.0064, "orp": 16.0, "chl": 0.0004, "flow": 1.44},
    }
    fw_payload["plc"]["wdtBeat"] = 78
    edge_probe.set_raw(json.dumps(fw_payload))
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #78'", timeout=5.0)
    assert "z: 0.0" in await page.text(".t-card[data-param='ph'] .t-meta")
    ai_rows2 = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    assert ai_rows2[0][1] == "+0.00" and float(ai_rows2[0][2]) < 1e-7 and ai_rows2[0][3] == "FLATLINE / BIOFOULED"
    await page.click("#pdfBtn")
    pdf_rows2 = await page.eval(
        "Array.from(document.querySelectorAll('#pdfSheet table:nth-of-type(2) tbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    assert pdf_rows2[0][3] == "0.00"
    await page.click("#closePdfBtn")

    # 4. Verify malformed/partial ai.zScores & ai.dm cannot cause Tab 1 / Tab 2 / PDF mismatch or NaN
    fw_payload["ai"] = {
        "diagnosis": "Nominal Process",
        "confidence": 0,
        "dm": "bad",
        "flatlineParam": None,
        "zScores": {"ph": 9.25, "temp": 0.5, "tur": "bad", "tds": "", "do": False},
    }
    fw_payload["plc"]["wdtBeat"] = 79
    edge_probe.set_raw(json.dumps(fw_payload))
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #79'", timeout=5.0)
    assert await page.text("#mahalVal") == "0.00"
    assert await page.text("#aiConfBadge") == "Conf: 0%"
    ai_rows3 = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    assert ai_rows3[0][1] == "+9.25"
    assert "z: 9.3" in await page.text(".t-card[data-param='ph'] .t-meta")
    await page.click("#pdfBtn")
    pdf_rows3 = await page.eval(
        "Array.from(document.querySelectorAll('#pdfSheet table:nth-of-type(2) tbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))"
    )
    # Tab 1, Tab 2, and PDF MUST all agree on every parameter (even malformed tur/tds/do)
    for idx, param_key in enumerate(["ph", "temp", "tur", "tds", "do", "orp", "chl", "flow"]):
        tab2_z = float(ai_rows3[idx][1])
        pdf_z = float(pdf_rows3[idx][3])
        card_z_txt = await page.text(f".t-card[data-param='{param_key}'] .t-meta")
        card_z = float(card_z_txt.split("z:")[-1].strip())
        assert abs(tab2_z - pdf_z) < 0.02, f"Tab 2 ({tab2_z}) != PDF ({pdf_z}) on {param_key}"
        assert abs(round(tab2_z, 1) - card_z) < 0.11, f"Tab 2 ({tab2_z}) != Tab 1 ({card_z}) on {param_key}"
    await page.click("#closePdfBtn")


async def test_T3_28_hosted_sim_biofouling_no_dup_sqlite_alerts_and_paused_wiper_clean_sync(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: Hosted sim biofouling deduplication & paused wiper sync targets live backend + institutional UI")

    # 1. Paused wiper ledger sync guard: must wait for ACTUATOR_CLEAN (not break early on ACTUATOR_CLEAN_START)
    max_block_before = max((b["block"] for b in (await http_client.get("/api/ledger")).json()["blocks"]), default=0)
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Resume"
    await _open_tab(page, "tab3")
    await page.click("#wiperBtn")
    await page.wait_for("!document.querySelector('#wiperBtn').disabled", timeout=8.0)
    await _open_tab(page, "tab4")
    await page.wait_for(
        "Array.from(document.querySelectorAll('#ledgerTbody tr')).some(tr => tr.children[3]?.querySelector('strong')?.textContent.trim() === 'ACTUATOR_CLEAN')",
        timeout=5.0,
    )
    new_blocks = [b for b in (await http_client.get("/api/ledger")).json()["blocks"] if b["block"] > max_block_before]
    clean_blocks = [b for b in new_blocks if b["action"] == "ACTUATOR_CLEAN"]
    assert len(clean_blocks) == 1, f"Expected exactly 1 ACTUATOR_CLEAN block, got {clean_blocks}"
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Pause"

    # 2. Hosted sim biofouling alert deduplication & auto-wiper ledger deduplication
    await http_client.post("/api/simulator/reset", json={"actor": "operator", "nodeId": "NODE-04"})
    bio_block_before = max((b["block"] for b in (await http_client.get("/api/ledger")).json()["blocks"]), default=0)
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "biofouling")

    deadline = asyncio.get_event_loop().time() + 24.0
    sf_alerts = []
    while asyncio.get_event_loop().time() < deadline:
        al = (await http_client.get("/api/alerts?limit=50")).json()["alerts"]
        sf_alerts = [a for a in al if "AI BIOFOULING (SF)" in a["msg"]]
        if sf_alerts:
            break
        await asyncio.sleep(0.5)
    assert len(sf_alerts) >= 1, "Backend _bg_loop did not emit AI BIOFOULING (SF) alert within timeout"

    # Wait for 5s auto-wiper cycle to complete on both UI and backend, then verify 1 SF alert and 1 ACTUATOR_CLEAN
    await asyncio.sleep(6.5)
    al_after = (await http_client.get("/api/alerts?limit=50")).json()["alerts"]
    sf_alerts_after = [a for a in al_after if "AI BIOFOULING (SF)" in a["msg"]]
    assert len(sf_alerts_after) == 1, f"Duplicate AI BIOFOULING (SF) alerts in SQLite: {sf_alerts_after}"

    bio_blocks = [b for b in (await http_client.get("/api/ledger")).json()["blocks"] if b["block"] > bio_block_before]
    bio_clean_blocks = [b for b in bio_blocks if b["action"] == "ACTUATOR_CLEAN"]
    assert len(bio_clean_blocks) == 1, f"Expected 1 ACTUATOR_CLEAN block from biofouling auto-wiper, got {bio_clean_blocks}"

    await page.select("#simScenario", "normal")
    await http_client.post("/api/simulator/reset", json={"actor": "operator", "nodeId": "NODE-04"})


async def test_T3_29_file_standalone_endpoint_switch_and_sim_dry_run_isolation(
    page: ChromeSession, edge_probe: EdgeProbeController, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: file:// endpoint isolation test targets AquaSense_Institutional_Platform.html")

    # 1. Trigger dry-run in sim mode -> switch to external esp32 partial payload (no flow/plc) -> flow must NOT stay 8.2
    await _switch_mode(page, "sim")
    await _open_tab(page, "tab3")
    await page.click("#testDryRunBtn")
    assert "INTERLOCK TRIPPED" in await page.text("#dryRunTxt")

    await _switch_mode(page, "esp32")
    edge_probe.set_raw(json.dumps({"ph": 7.35, "temp": 24.5, "tur": 0.85, "tds": 295, "do": 6.80, "orp": 390, "chl": 0.48, "wdtBeat": 11}))
    await page.fill("#espEndpoint", edge_probe.url)
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #11'", timeout=5.0)
    assert "Pumps Permitted" in await page.text("#dryRunTxt")
    await _open_tab(page, "tab1")
    flow_val = float(re.findall(r"[-+]?\d*\.?\d+", await page.text(".t-card[data-param='flow'] .t-val"))[0])
    assert flow_val >= 75.0, f"sim dryRunActive poisoned external esp32 partial JSON flow: {flow_val}"

    # 2. On file:// origin: verify firmware ai.zScores sync AND direct Endpoint A -> Endpoint B isolation across nodes
    html_file = target_info["workspace_root"] / "03_Prototype_SCADA_Platform" / "AquaSense_Institutional_Platform.html"
    await page.goto(html_file.as_uri())
    await page.wait_for("window.__aquasenseReady === true", timeout=12.0)
    try:
        # Endpoint A on NODE-01 with critical spike + firmware ai.zScores
        await _switch_mode(page, "esp32")
        await page.fill("#espEndpoint", edge_probe.url)
        fw_a = {
            "stationId": "UP_GN_AQUASENSE_01",
            "node": "NODE-01",
            "ph": 5.10, "temp": 24.5, "tur": 8.50, "tds": 295, "do": 6.80, "orp": 390, "chl": 0.48, "flow": 84.0,
            "ai": {
                "diagnosis": "Correlated Contamination Event",
                "confidence": 99,
                "dm": 3.54,
                "flatlineParam": None,
                "zScores": {"ph": 10.0, "temp": 0.0, "tur": 8.0, "tds": 0.0, "do": 0.0, "orp": 0.0, "chl": 0.0, "flow": 0.0},
            },
            "wdtBeat": 201,
        }
        edge_probe.set_raw(json.dumps(fw_a))
        await page.click("#espTestBtn")
        await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #201'", timeout=5.0)
        assert "z: 10.0" in await page.text(".t-card[data-param='ph'] .t-meta")
        await _open_tab(page, "tab2")
        assert await page.eval("document.querySelector('#aiSensorTbody tr td:nth-child(2)').textContent.trim()") == "+10.00"
        await page.click("#pdfBtn")
        assert await page.eval("document.querySelector('#pdfSheet table:nth-of-type(2) tbody tr td:nth-child(4)').textContent.trim()") == "10.00"
        await page.click("#closePdfBtn")

        alerts_before = await page.eval("Array.from(document.querySelectorAll('#alertLogList .log-item')).map(e => e.textContent)")

        # Switch directly to Endpoint B (/alt/data) on NODE-04 WITHOUT changing #modeSelect
        alt_url = edge_probe.url.rsplit("/data", 1)[0] + "/alt/data"
        await page.fill("#espEndpoint", alt_url)
        edge_probe.set_raw(json.dumps({
            "node": "NODE-04",
            "ph": 7.35, "temp": 24.5, "tur": 0.85, "tds": 295, "do": 6.80, "orp": 390, "chl": 0.48, "flow": 84.0,
            "wdtBeat": 202,
        }))
        await page.click("#espTestBtn")
        await page.wait_for("document.querySelector('#wdtCounter')?.textContent.trim() === 'HB #202'", timeout=5.0)

        alerts_after = await page.eval("Array.from(document.querySelectorAll('#alertLogList .log-item')).map(e => e.textContent)")
        new_alerts = alerts_after[: max(0, len(alerts_after) - len(alerts_before))]
        assert not any("recovered" in a for a in new_alerts), f"Endpoint A state leaked into Endpoint B alerts: {new_alerts}"

        # Verify NODE-01 on Endpoint B no longer holds Endpoint A's 5.10 spike
        await _open_tab(page, "tab1")
        await page.click(".topo-node[data-node='0']")
        assert "5.10" not in await page.text(".t-card[data-param='ph'] .t-val")
    finally:
        await page.goto(target_info["base_url"])
        await page.wait_for("window.__aquasenseReady === true", timeout=12.0)
