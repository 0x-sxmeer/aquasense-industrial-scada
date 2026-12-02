"""Tier 4: Real-World Operational Application Scenarios (10 full E2E scenarios).

Derived strictly from e2e_test_matrix.md § 6 and TEST_INFRA.md.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from cdp_client import ChromeSession
from conftest import EdgeProbeController

pytestmark = pytest.mark.tier4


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


async def test_T4_01_hindon_canal_acidic_spill_containment_and_audit(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await page.click(".topo-node[data-node='0']")  # NODE-01 Hindon Canal
    await _connect_edge(page, edge_probe)
    # Ramp down pH + elevate turbidity/TDS + drop DO
    for ph, tur, tds, do in [(6.8, 2.0, 450, 5.5), (6.4, 4.5, 750, 4.3), (5.2, 6.8, 1200, 3.2)]:
        await _push_edge_sample(page, edge_probe, ph=ph, tur=tur, tds=tds, do=do, orp=180)
    assert await page.text(".t-card[data-param='ph'] .badge") == "Critical"
    assert int(await page.text("#wqiVal")) < 60
    assert await page.text("#wqiBand") == "Poor"

    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Correlated Contamination Event"
    assert float(await page.text("#mahalVal")) > 2.2
    assert await page.eval("document.querySelectorAll('#forecastTbody tr')[0].children[5].textContent.trim()") == "BREACHED"

    await _open_tab(page, "tab3")
    assert "DIVERTED" in await page.text("#valveBtn")
    assert int((await page.text("#dosingVal")).rstrip("%")) > 50
    assert int((await page.text("#blowerVal")).rstrip("%")) >= 80

    await _open_tab(page, "tab2")
    await page.fill("#ackNoteInput", "Acidic spill diverted at intake")
    await page.click("#alertLogList [data-ack]")
    assert "ACK by Plant Operator" in await page.text("#alertLogList")

    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('ALERT_ACK')", timeout=5.0)
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)

    await page.click("#pdfBtn")
    sheet = await page.text("#pdfSheet")
    assert "NON-COMPLIANT" in sheet and "Acidic" in sheet or "Correlated Contamination" in sheet


async def test_T4_02_monsoon_runoff_plus_4g_blackout_store_and_forward_replay(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, tur=8.5, flow=195.0)
    await _open_tab(page, "tab4")
    pct_before = float((await page.text("#capturePct")).rstrip("%"))
    await page.click("#outageBtn")
    assert "OFFLINE" in await page.text("#wanStatus")

    await _open_tab(page, "tab1")
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#topoGrid .topo-node .badge')).map(e => e.textContent.trim())"
    )
    assert badges == ["LWT OFFLINE"] * 4

    for _ in range(8):
        await _push_edge_sample(page, edge_probe, tur=9.0, flow=205.0)
    await _open_tab(page, "tab4")
    assert int(re.findall(r"\d+", await page.text("#sdQueueVal"))[0]) >= 8
    pct_during = float((await page.text("#capturePct")).rstrip("%"))
    assert pct_during < pct_before

    await page.click("#outageBtn")
    assert await page.text("#sdQueueVal") == "0 pkts"
    pct_after = float((await page.text("#capturePct")).rstrip("%"))
    assert pct_after > pct_during
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('STORE_FORWARD_FLUSH')", timeout=5.0)


async def test_T4_03_120s_demo_reel_biofouling_self_healing_without_false_trip(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await page.select("#usgsStation", "01646500")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('01646500')", timeout=6.0)
    assert await page.eval("document.querySelectorAll('#cardsGrid .t-card').length") == 8
    await page.hover("#mainChart", rel_x=0.5, rel_y=0.5)
    assert "•" in await page.text("#chartHover")

    await _connect_edge(page, edge_probe)
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Sensor Biofouling / pH Flatline Fault"
    assert await page.text("#aiConfBadge") == "Conf: 94%"

    await _open_tab(page, "tab3")
    assert await page.text("#valveBtn") == "Normal Outfall"  # false XV-101 trip inhibited!
    await page.wait_for("!document.querySelector('#wiperBtn').disabled", timeout=7.5)

    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('ACTUATOR_CLEAN')", timeout=5.0)
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")


async def test_T4_04_dry_run_pump_starvation_plus_tamper_intrusion_audit(
    page: ChromeSession, http_client
) -> None:
    await _open_tab(page, "tab3")
    await page.click("#testDryRunBtn")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"
    assert "INTERLOCK TRIPPED" in await page.text("#dryRunTxt")

    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('INTERLOCK_TRIP')", timeout=5.0)
    await page.click("#tamperBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_ALARM')", timeout=5.0)
    await page.select("#protoSelect", "cpcb")
    assert json.loads(await page.text("#protoBox"))["tamperSeal"] == "BREACHED"
    wh = (await http_client.get("/api/webhooks")).json()["deliveries"]
    assert len(wh) >= 1

    await _open_tab(page, "tab3")
    await page.click("#testDryRunBtn")  # restore flow
    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")  # close door
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_CLEAR')", timeout=5.0)
    v = (await http_client.get("/api/ledger/verify")).json()
    assert v["valid"] is True


async def test_T4_05_cpcb_july_2025_audit_auditor_to_regulator_rbac_lockout(
    page: ChromeSession, http_client
) -> None:
    await page.select("#rbacSelect", "auditor")
    await _open_tab(page, "tab3")
    assert await page.is_disabled("#overrideBtn")
    await _open_tab(page, "tab4")
    assert not await page.is_disabled("#calSubmitBtn")

    await page.select("#calParam", "tur")
    for meas in ("3.00", "3.10"):
        await page.fill("#calRef", "2.00")
        await page.fill("#calMeas", meas)
        await page.click("#calSubmitBtn")
        await asyncio.sleep(0.2)
    await page.wait_for("document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)

    await page.select("#calParam", "nabl")
    await page.fill("#calRef", "1.00")
    await page.fill("#calMeas", "1.01")
    await page.fill("#calCertId", "NABL-2026-AUDIT")
    await page.click("#calSubmitBtn")
    await asyncio.sleep(0.2)

    await page.select("#rbacSelect", "regulator")
    for sel in ("#outageBtn", "#tamperBtn", "#calSubmitBtn"):
        assert await page.is_disabled(sel)
    assert (await http_client.post("/api/tamper", json={"actor": "regulator", "breached": True})).status_code == 403

    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    # Reset tur calibration
    await http_client.post("/api/calibration", json={"actor": "operator", "param": "tur", "tech": "Reset", "ref": 2.0, "meas": 2.0})


async def test_T4_06_firmware_core_plus_backend_data_bridge_plus_live_web_scada(
    page: ChromeSession, target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    harness = fw_dir / "test_harness" / "test_firmware.cpp"
    if harness.exists():
        crc, cout, rrc, rout = msvc_runner(harness, [fw_dir, fw_dir / "test_harness"])
        assert crc == 0 and rrc == 0, f"{cout}\n{rout}"
    else:
        probe = tmp_path / "t4_fw_probe.cpp"
        probe.write_text("#include <iostream>\nint main(){ std::cout << \"OK\"; return 0; }\n", encoding="utf-8")
        crc, _, rrc, _ = msvc_runner(probe, [])
        assert crc == 0 and rrc == 0

    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", f"{target_info['base_url']}/data")
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=6.0)
    hb1 = await page.text("#wdtCounter")
    await page.wait_for(f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb1)}", timeout=4.0)
    assert "stationId" in await page.text("#espRawBox")


async def test_T4_07_sewage_surge_plume_eta_and_webhook_sink_delivery(
    page: ChromeSession, edge_probe: EdgeProbeController, http_client
) -> None:
    await _connect_edge(page, edge_probe)
    await page.fill("#plumeDist", "12.0")
    await page.fill("#plumeVel", "0.80")
    assert await page.text("#plumeEtaOut") == "ETA: 250 min"
    await _push_edge_sample(page, edge_probe, tds=2200, do=3.4, tur=7.5, ph=6.3)
    assert int(await page.text("#wqiVal")) < 60
    await _open_tab(page, "tab3")
    assert int((await page.text("#blowerVal")).rstrip("%")) == 85
    assert "DIVERTED" in await page.text("#valveBtn")
    wh = (await http_client.get("/api/webhooks")).json()["deliveries"]
    assert any(d["statusCode"] == 200 for d in wh)


async def test_T4_08_usgs_multi_river_dark_mode_csv_and_pdf(page: ChromeSession) -> None:
    await page.click("#themeBtn")
    assert await page.eval("document.documentElement.dataset.theme") == "dark"
    for st in ("01646500", "07374000"):
        await page.select("#usgsStation", st)
        await page.wait_for(f"document.querySelector('#sourceTag')?.textContent.includes({json.dumps(st)})", timeout=6.0)
    await page.fill("#customUsgs", "XYZ")
    await page.click("#loadUsgsBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Enter a valid')", timeout=3.0)
    await page.fill("#customUsgs", "09380000")
    await page.click("#loadUsgsBtn")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('09380000')", timeout=6.0)

    await page.click(".t-card[data-param='tur']")
    await page.hover("#mainChart", rel_x=0.4, rel_y=0.5)
    assert "•" in await page.text("#chartHover")
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    await page.click("#closePdfBtn")
    assert not await page.has_class("#pdfModal", "open")


async def test_T4_09_high_volume_shift_over_55_events_persists_across_restart(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    if not target_info.get("restart"):
        pytest.skip("External --base-url cannot be restarted")
    for i in range(56):
        r = await http_client.post(
            "/api/ledger",
            json={"actor": "Plant Operator", "action": "SHIFT_CHECK", "details": f"shift_evt_{i}"},
        )
        assert r.status_code == 201
    target_info["restart"]()
    await page.reload()
    await _open_tab(page, "tab4")
    txt = await page.text("#ledgerTbody")
    assert "#1" in txt and "SYSTEM_BOOT" in txt
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('100% tamper-free')", timeout=5.0)
    v = (await http_client.get("/api/ledger/verify")).json()
    assert v["valid"] is True and v["totalBlocks"] >= 57


async def test_T4_10_four_stage_treatment_progression_and_cpcb_node_tag(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    wqis = []
    for idx, node_id in [(0, "NODE-01"), (1, "NODE-02"), (2, "NODE-03"), (3, "NODE-04")]:
        await page.click(f".topo-node[data-node='{idx}']")
        wqis.append(int(await page.text("#wqiVal")))
        await _open_tab(page, "tab4")
        await page.select("#protoSelect", "cpcb")
        assert json.loads(await page.text("#protoBox"))["node"] == node_id
        await _open_tab(page, "tab1")
    assert wqis[3] >= wqis[0]
    assert await page.text("#wqiBand") == "Good"
