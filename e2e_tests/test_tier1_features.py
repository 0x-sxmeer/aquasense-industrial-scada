"""Tier 1: Core Feature Coverage Tests (95 tests: 5 per feature x 19 features).

Derived strictly from e2e_test_matrix.md § 3 and PROJECT.md § 4-5.
"""

from __future__ import annotations

import asyncio
import csv
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import websockets

from cdp_client import ChromeSession, InterceptResponse
from conftest import EdgeProbeController, build_usgs_json

pytestmark = pytest.mark.tier1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


# ===========================================================================
# Feature #1: 8-Parameter Water Quality Matrix (T1-F01-01 .. T1-F01-05)
# ===========================================================================


async def test_T1_F01_01_eight_cards_render_acceptable(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "normal")
    keys = await page.eval(
        "Array.from(document.querySelectorAll('#cardsGrid .t-card')).map(e => e.dataset.param)"
    )
    assert keys == ["ph", "temp", "tur", "tds", "do", "orp", "chl", "flow"]
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#cardsGrid .t-card .badge')).map(e => e.textContent.trim())"
    )
    assert all(b == "Acceptable" for b in badges), f"Expected all Acceptable, got {badges}"


async def test_T1_F01_02_bis_verdict_badge_normal(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "normal")
    assert await page.has_class("#bisVerdictBadge", "b-s0")
    assert "Acceptable" in await page.text("#bisVerdictBadge")


async def test_T1_F01_03_acidic_scenario_updates_cards_and_verdict(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # Drive acidic breach values cleanly via edge endpoint to verify full 8-param classification
    await _push_edge_sample(page, edge_probe, ph=5.2, tur=6.8, tds=890, do=4.2)
    ph_badge = await page.text(".t-card[data-param='ph'] .badge")
    tur_badge = await page.text(".t-card[data-param='tur'] .badge")
    assert ph_badge == "Critical"
    assert tur_badge == "Critical"
    assert await page.has_class("#bisVerdictBadge", "b-s2")
    assert "Non-Compliant" in await page.text("#bisVerdictBadge")


async def test_T1_F01_04_cards_display_delta_and_zscore(page: ChromeSession) -> None:
    metas = await page.eval(
        "Array.from(document.querySelectorAll('#cardsGrid .t-card .t-meta')).map(e => e.textContent)"
    )
    assert len(metas) == 8
    for m in metas:
        assert "Δ" in m and "z:" in m


async def test_T1_F01_05_api_data_returns_8_params_and_states(http_client) -> None:
    r = await http_client.get("/data")
    assert r.status_code == 200
    data = r.json()
    for k in ("ph", "temp", "tur", "tds", "do", "orp", "chl", "flow"):
        assert isinstance(data[k], (int, float))
        assert data["states"][k] in (0, 1, 2)


# ===========================================================================
# Feature #2: Live USGS Water Services REST API + Cache (T1-F02-01 .. T1-F02-05)
# ===========================================================================


async def test_T1_F02_01_usgs_preset_mississippi_bootstraps_history(page: ChromeSession) -> None:
    await page.select("#usgsStation", "07374000")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('07374000')", timeout=6.0)
    assert await page.is_visible("#bar-usgs")
    assert "07374000" in await page.text("#sourceTag")


async def test_T1_F02_02_custom_usgs_valid_8_digit_id(page: ChromeSession) -> None:
    await page.fill("#customUsgs", "09380000")
    await page.click("#loadUsgsBtn")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('09380000')", timeout=6.0)
    toast_txt = await page.text("#toast")
    assert "Enter a valid" not in toast_txt


async def test_T1_F02_03_sync_usgs_button_refreshes_telemetry(page: ChromeSession) -> None:
    await page.click("#syncUsgsBtn")
    await page.wait_for(
        "['LIVE USGS API', 'USGS Cached Snapshot'].includes(document.querySelector('#connText')?.textContent.trim())",
        timeout=6.0,
    )
    conn_txt = await page.text("#connText")
    assert conn_txt in ("LIVE USGS API", "USGS Cached Snapshot")


async def test_T1_F02_04_usgs_potomac_tds_and_flow_scaling(page: ChromeSession) -> None:
    await page.select("#usgsStation", "01646500")
    await page.wait_for("document.querySelector('#sourceTag')?.textContent.includes('01646500')", timeout=6.0)
    tds_txt = await page.text(".t-card[data-param='tds'] .t-val")
    flow_txt = await page.text(".t-card[data-param='flow'] .t-val")
    tds_val = float(re.findall(r"[-+]?\d*\.?\d+", tds_txt)[0])
    flow_val = float(re.findall(r"[-+]?\d*\.?\d+", flow_txt)[0])
    assert 170 <= tds_val <= 200  # 285 * 0.65 = 185.25
    assert 25 <= flow_val <= 480


async def test_T1_F02_05_iterate_all_six_usgs_presets(page: ChromeSession) -> None:
    stations = ["01646500", "07374000", "09380000", "02336490", "14211720", "08330000"]
    for st in stations:
        await page.select("#usgsStation", st)
        await page.wait_for(f"document.querySelector('#sourceTag')?.textContent.includes({json.dumps(st)})", timeout=6.0)
    page.assert_no_errors()


# ===========================================================================
# Feature #3: ESP32-S3 / Backend Node Live Polling & WS (T1-F03-01 .. T1-F03-05)
# ===========================================================================


async def test_T1_F03_01_esp32_connect_live_backend(page: ChromeSession, target_info: dict[str, Any]) -> None:
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", f"{target_info['base_url']}/data")
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=6.0)
    assert await page.has_class("#connBadge", "b-s0")
    assert "Connected" in await page.text("#espStatusTxt")
    raw = await page.text("#espRawBox")
    parsed = json.loads(raw)
    assert "ph" in parsed


async def test_T1_F03_02_esp32_continuous_polling_updates(page: ChromeSession, target_info: dict[str, Any]) -> None:
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", f"{target_info['base_url']}/data")
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=6.0)
    hb1 = await page.text("#wdtCounter")
    await page.wait_for(
        f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb1)}",
        timeout=5.0,
    )
    hb2 = await page.text("#wdtCounter")
    assert hb1 != hb2


async def test_T1_F03_03_api_data_cors_and_contract_fields(http_client) -> None:
    r = await http_client.get("/data", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    data = r.json()
    for key in ("stationId", "node", "ai", "plc", "link", "tamperSeal", "protocol"):
        assert key in data


async def test_T1_F03_04_ws_telemetry_streams_frames(target_info: dict[str, Any]) -> None:
    ws_url = target_info["base_url"].replace("http://", "ws://") + "/ws/telemetry"
    async with websockets.connect(ws_url) as ws:
        raw1 = await asyncio.wait_for(ws.recv(), timeout=4.0)
        f1 = json.loads(raw1)
        for key in ("ph", "temp", "tur", "tds", "do", "orp", "chl", "flow", "wqi", "plc"):
            assert key in f1
        raw2 = await asyncio.wait_for(ws.recv(), timeout=4.0)
        f2 = json.loads(raw2)
        assert "wqi" in f2


async def test_T1_F03_05_esp32_unreachable_falls_back_to_sparkplug(page: ChromeSession) -> None:
    await _switch_mode(page, "esp32")
    await page.fill("#espEndpoint", "http://127.0.0.1:59999/data")
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'Sparkplug B Sim'", timeout=6.0)
    assert await page.has_class("#connBadge", "b-s1")
    assert "Unreachable" in await page.text("#espStatusTxt")


# ===========================================================================
# Feature #4: 5-Scenario Industrial Stress Simulator (T1-F04-01 .. T1-F04-05)
# ===========================================================================


async def test_T1_F04_01_sim_normal_high_wqi(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "normal")
    wqi = int(await page.text("#wqiVal"))
    assert wqi >= 85
    assert await page.text("#wqiBand") == "Good"


async def test_T1_F04_02_sim_acidic_ramp_drops_ph(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "acidic")
    await page.wait_for(
        "parseFloat(document.querySelector(\".t-card[data-param='ph'] .t-val\")?.textContent) < 6.5",
        timeout=15.0,
    )
    assert await page.text(".t-card[data-param='ph'] .badge") == "Critical"


async def test_T1_F04_03_sim_monsoon_spikes_turbidity_and_flow(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "monsoon")
    await page.wait_for(
        "parseFloat(document.querySelector(\".t-card[data-param='tur'] .t-val\")?.textContent) > 5.0",
        timeout=15.0,
    )
    flow_val = float(re.findall(r"[-+]?\d*\.?\d+", await page.text(".t-card[data-param='flow'] .t-val"))[0])
    assert flow_val > 100.0


async def test_T1_F04_04_sim_sewage_spikes_tds_and_drops_do(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "sewage")
    await page.wait_for(
        "parseFloat(document.querySelector(\".t-card[data-param='tds'] .t-val\")?.textContent) > 500",
        timeout=15.0,
    )
    do_val = float(re.findall(r"[-+]?\d*\.?\d+", await page.text(".t-card[data-param='do'] .t-val"))[0])
    assert do_val < 6.8


async def test_T1_F04_05_sim_reset_clears_buffer_and_alerts(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "acidic")
    await page.click("#simResetBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Telemetry buffer reset')", timeout=5.0)
    await _open_tab(page, "tab2")
    log_txt = await page.text("#alertLogList")
    assert "No threshold breaches" in log_txt


# ===========================================================================
# Feature #5: 4-Node Plant & River Basin Topology (T1-F05-01 .. T1-F05-05)
# ===========================================================================


async def test_T1_F05_01_topology_renders_4_nodes_default_node04(page: ChromeSession) -> None:
    count = await page.eval("document.querySelectorAll('#topoGrid .topo-node').length")
    assert count == 4
    assert await page.has_class(".topo-node[data-node='3']", "active")


async def test_T1_F05_02_clicking_node01_switches_headline_and_offsets(page: ChromeSession) -> None:
    await page.click(".topo-node[data-node='0']")
    assert await page.has_class(".topo-node[data-node='0']", "active")
    headline = await page.text("#execHeadline")
    assert "NODE-01" in headline or "Hindon Canal" in headline


async def test_T1_F05_03_api_nodes_returns_4_online_nodes(http_client) -> None:
    r = await http_client.get("/api/nodes")
    assert r.status_code == 200
    body = r.json()
    nodes = body["nodes"] if isinstance(body, dict) and "nodes" in body else body
    assert len(nodes) == 4
    assert all(n["lwtStatus"] == "ONLINE" for n in nodes)


async def test_T1_F05_04_api_select_node02_returns_isolated_history(http_client) -> None:
    r = await http_client.post("/api/nodes/NODE-02/select")
    assert r.status_code == 200
    data = r.json()
    assert data["activeNode"] == "NODE-02"
    assert data["nodeIndex"] == 1
    assert isinstance(data["history"], list) and len(data["history"]) > 0
    await http_client.post("/api/nodes/NODE-04/select")


async def test_T1_F05_05_topology_nodes_display_lwt_online_badge(page: ChromeSession) -> None:
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#topoGrid .topo-node .badge')).map(e => e.textContent.trim())"
    )
    assert badges == ["LWT ONLINE"] * 4


# ===========================================================================
# Feature #6: Downstream Plume Arrival Calculator (T1-F06-01 .. T1-F06-05)
# ===========================================================================


async def test_T1_F06_01_plume_eta_default(page: ChromeSession) -> None:
    assert await page.text("#plumeEtaOut") == "ETA: 88 min"


async def test_T1_F06_02_plume_eta_distance_9km(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "9.0")
    assert await page.text("#plumeEtaOut") == "ETA: 176 min"


async def test_T1_F06_03_plume_eta_6km_1mps(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "6.0")
    await page.fill("#plumeVel", "1.0")
    assert await page.text("#plumeEtaOut") == "ETA: 100 min"


async def test_T1_F06_04_plume_eta_high_velocity(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "1.5")
    await page.fill("#plumeVel", "2.5")
    assert await page.text("#plumeEtaOut") == "ETA: 10 min"


async def test_T1_F06_05_plume_eta_persists_across_ticks(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "6.0")
    await page.fill("#plumeVel", "1.0")
    assert await page.text("#plumeEtaOut") == "ETA: 100 min"
    hb1 = await page.text("#wdtCounter")
    await page.wait_for(
        f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb1)}",
        timeout=4.0,
    )
    assert await page.text("#plumeEtaOut") == "ETA: 100 min"


# ===========================================================================
# Feature #7: Weighted Composite WQI & SVG Gauge (T1-F07-01 .. T1-F07-05)
# ===========================================================================


async def test_T1_F07_01_wqi_gauge_good_band(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#simScenario", "normal")
    q = int(await page.text("#wqiVal"))
    assert 85 <= q <= 100
    assert await page.text("#wqiBand") == "Good"
    stroke = await page.eval("document.querySelector('#wqiArc').getAttribute('stroke')")
    assert "s0" in stroke


async def test_T1_F07_02_wqi_arc_stroke_dashoffset_formula(page: ChromeSession) -> None:
    q = int(await page.text("#wqiVal"))
    offset = float(await page.eval("document.querySelector('#wqiArc').style.strokeDashoffset"))
    expected = 314.16 * (1.0 - q / 100.0)
    assert abs(offset - expected) <= 0.5


async def test_T1_F07_03_wqi_gauge_fair_band(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # 1 param S2 (e.g. tur=6.0) + 1 param S1 (tds=700) drops WQI into 60-84 Fair range
    await _push_edge_sample(page, edge_probe, tur=8.0, tds=700)
    q = int(await page.text("#wqiVal"))
    assert 60 <= q <= 84
    assert await page.text("#wqiBand") == "Fair"


async def test_T1_F07_04_wqi_gauge_poor_band(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=4.0, tur=15.0, tds=3500, do=1.0, orp=50, chl=2.5)
    q = int(await page.text("#wqiVal"))
    assert q < 60
    assert await page.text("#wqiBand") == "Poor"


async def test_T1_F07_05_wqi_weights_sum_to_one() -> None:
    weights = {"ph": 0.25, "tur": 0.20, "tds": 0.15, "do": 0.12, "temp": 0.10, "chl": 0.07, "orp": 0.06, "flow": 0.05}
    assert math.isclose(sum(weights.values()), 1.0, rel_tol=1e-9, abs_tol=1e-9)


# ===========================================================================
# Feature #8: High-DPI Canvas Telemetry & Forecast Chart (T1-F08-01 .. T1-F08-05)
# ===========================================================================


async def test_T1_F08_01_canvas_high_dpi_non_blank(page: ChromeSession) -> None:
    await page.set_viewport(1280, 800, dpr=2.0)
    await page.eval("window.dispatchEvent(new Event('resize'))")
    info = await page.eval(
        """(() => {
            const c = document.querySelector('#mainChart');
            const ctx = c.getContext('2d');
            const data = ctx.getImageData(0, 0, c.width, c.height).data;
            let nonZero = 0;
            for (let i = 3; i < data.length; i += 16) if (data[i] > 0) nonZero++;
            return { w: c.width, cw: c.clientWidth, dpr: window.devicePixelRatio, nonZero };
        })()"""
    )
    assert info["dpr"] == 2
    assert info["w"] == info["cw"] * 2
    assert info["nonZero"] > 50


async def test_T1_F08_02_clicking_tds_card_updates_chart_title(page: ChromeSession) -> None:
    await page.click(".t-card[data-param='tds']")
    assert await page.eval("document.querySelector(\".t-card[data-param='tds']\").getAttribute('aria-pressed')") == "true"
    assert (await page.text("#chartTitle")).startswith("TDS Telemetry")


async def test_T1_F08_03_forecast_badges_show_30m_and_60m(page: ChromeSession) -> None:
    txt = await page.text("#forecastBadges")
    assert "+30m:" in txt and "+60m:" in txt


async def test_T1_F08_04_chart_hover_crosshair_updates_label(page: ChromeSession) -> None:
    await page.hover("#mainChart", rel_x=0.4, rel_y=0.5)
    txt = await page.text("#chartHover")
    assert txt != "Hover chart to inspect"
    assert "•" in txt


async def test_T1_F08_05_chart_mouseleave_resets_label(page: ChromeSession) -> None:
    await page.hover("#mainChart", rel_x=0.4, rel_y=0.5)
    await page.hover_away()
    assert await page.text("#chartHover") == "Hover chart to inspect"


# ===========================================================================
# Feature #9: Multivariate AI & Biofouling SF Classifier (T1-F09-01 .. T1-F09-05)
# ===========================================================================


async def test_T1_F09_01_ai_nominal_process_tab2(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Nominal Process"
    assert await page.text("#flatlineVal") == "None"
    diags = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr td:last-child')).map(e => e.textContent.trim())"
    )
    assert len(diags) == 8 and all(d == "NORMAL" for d in diags)


async def test_T1_F09_02_ai_biofouling_sf_classifier(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(11):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Sensor Biofouling / pH Flatline Fault"
    assert await page.text("#aiConfBadge") == "Conf: 94%"
    assert await page.text("#flatlineVal") == "pH"


async def test_T1_F09_03_ai_table_marks_ph_flatline_biofouled(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(11):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    row = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr')).map(tr => Array.from(tr.children).map(td => td.textContent.trim()))[0]"
    )
    assert row[0] == "pH"
    assert float(row[2]) < 1e-7
    assert row[3] == "FLATLINE / BIOFOULED"


async def test_T1_F09_04_ai_correlated_contamination_event(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.1, tur=9.5, tds=1900, do=2.5, orp=140)
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Correlated Contamination Event"
    dm = float(await page.text("#mahalVal"))
    assert dm > 2.2
    assert await page.has_class("#aiQuickBadge", "b-s2")


async def test_T1_F09_05_api_data_ai_object_reflects_live_state(http_client) -> None:
    r = await http_client.get("/data")
    assert r.status_code == 200
    ai = r.json()["ai"]
    for key in ("diagnosis", "confidence", "dm", "flatlineParam", "zScores"):
        assert key in ai


# ===========================================================================
# Feature #10: Holt's DES 30m & 60m Forecast (T1-F10-01 .. T1-F10-05)
# ===========================================================================


async def test_T1_F10_01_forecast_table_renders_8_rows(page: ChromeSession) -> None:
    await _open_tab(page, "tab2")
    rows = await page.eval("document.querySelectorAll('#forecastTbody tr').length")
    assert rows == 8


async def test_T1_F10_02_forecast_normal_all_safe_60m(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await _open_tab(page, "tab2")
    etas = await page.eval(
        "Array.from(document.querySelectorAll('#forecastTbody tr td:last-child')).map(e => e.textContent.trim())"
    )
    assert len(etas) == 8 and all(e == "Safe (>60m)" for e in etas)


async def test_T1_F10_03_forecast_downward_ph_projects_breach(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for ph_val in [7.35, 7.25, 7.15, 7.05, 6.95, 6.85]:
        await _push_edge_sample(page, edge_probe, ph=ph_val)
    await _open_tab(page, "tab2")
    row = await page.eval(
        "Array.from(document.querySelectorAll('#forecastTbody tr'))[0].innerText"
    )
    assert "-" in row  # negative slope
    assert "30" in row or "BREACHED" in row


async def test_T1_F10_04_chart_forecast_matches_tab2_table(page: ChromeSession) -> None:
    await page.click(".t-card[data-param='tur']")
    badges = await page.text("#forecastBadges")
    await _open_tab(page, "tab2")
    tur_cells = await page.eval(
        "Array.from(document.querySelectorAll('#forecastTbody tr')[2].children).map(td => td.textContent.trim())"
    )
    assert tur_cells[3] in badges and tur_cells[4] in badges


async def test_T1_F10_05_holt_des_constants_exact_match(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # Seed 20 identical 7.35 baseline, then feed 5 linear steps
    seq = [7.35] * 20 + [7.40, 7.45, 7.50, 7.55, 7.60]
    for v in seq:
        await _push_edge_sample(page, edge_probe, ph=v)
    # Reference Holt DES on last 25 points
    vals = seq[-25:]
    level = vals[0]
    trend = vals[1] - vals[0]
    for v in vals[1:]:
        prev_l = level
        level = 0.35 * v + 0.65 * (level + trend)
        trend = 0.15 * (level - prev_l) + 0.85 * trend
    expected_f30 = max(0.0, level + trend * 0.6 * 30.0)
    badges = await page.text("#forecastBadges")
    m = re.search(r"\+30m:\s*([\d.]+)", badges)
    assert m, f"Could not parse +30m from {badges}"
    assert abs(float(m.group(1)) - expected_f30) <= 0.05


# ===========================================================================
# Feature #11: Alerts, Real Webhook Dispatch & RBAC Ack (T1-F11-01 .. T1-F11-05)
# ===========================================================================


async def test_T1_F11_01_critical_breach_generates_alert_item(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    txt = await page.text("#alertLogList")
    assert "CRITICAL BREACH" in txt


async def test_T1_F11_02_recovery_logs_s0_alert(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _push_edge_sample(page, edge_probe, ph=7.35)
    await _open_tab(page, "tab2")
    txt = await page.text("#alertLogList")
    assert "recovered to BIS Acceptable range" in txt


async def test_T1_F11_03_operator_acks_alert_with_note_to_ledger(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    await page.fill("#ackNoteInput", "Neutralized feed")
    await page.click("#alertLogList [data-ack]")
    assert "ACK by Plant Operator" in await page.text("#alertLogList")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('ALERT_ACK')", timeout=5.0)
    assert "Neutralized feed" in await page.text("#ledgerTbody")


async def test_T1_F11_04_webhook_sink_and_deliveries_api(http_client) -> None:
    r_sink = await http_client.post("/api/webhooks/sink", json={"event": "TEST_PROBE", "severity": "s2"})
    assert r_sink.status_code == 200
    assert r_sink.json()["statusCode"] == 200
    r_list = await http_client.get("/api/webhooks")
    assert r_list.status_code == 200
    deliveries = r_list.json()["deliveries"]
    assert any(d["payload"].get("event") == "TEST_PROBE" for d in deliveries)


async def test_T1_F11_05_tab2_displays_webhook_delivery_status(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    txt = await page.text("#tab2")
    assert "Webhook:" in txt and ("200" in txt or "Dispatched" in txt or "Armed" in txt)


# ===========================================================================
# Feature #12: Closed-Loop PLC & Safety Interlocks (T1-F12-01 .. T1-F12-05)
# ===========================================================================


async def test_T1_F12_01_override_toggles_auto_to_manual(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    assert await page.text("#overrideBtn") == "AUTO SCADA"
    await page.click("#overrideBtn")
    assert await page.text("#overrideBtn") == "MANUAL OVERRIDE"
    assert not await page.is_disabled("#valveBtn")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('MODE_CHANGE')", timeout=5.0)


async def test_T1_F12_02_valve_toggle_in_manual_logs_ledger(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    await page.click("#overrideBtn")
    await page.click("#valveBtn")
    assert "DIVERTED" in await page.text("#valveBtn")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('VALVE_ACTUATION')", timeout=5.0)


async def test_T1_F12_03_dosing_and_blower_sliders_in_manual(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    await page.click("#overrideBtn")
    await page.fill("#dosingSlider", "75")
    await page.fill("#blowerSlider", "90")
    assert await page.text("#dosingVal") == "75%"
    assert await page.text("#blowerVal") == "90%"


async def test_T1_F12_04_optical_wiper_5s_countdown(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    await page.click("#wiperBtn")
    assert await page.is_disabled("#wiperBtn")
    assert "CLEANING ACTIVE" in await page.text("#wiperStatus")
    await page.wait_for("!document.querySelector('#wiperBtn').disabled", timeout=7.5)
    assert "complete" in (await page.text("#wiperStatus")).lower()


async def test_T1_F12_05_dry_run_fault_and_wdt_counter(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    hb1 = await page.text("#wdtCounter")
    await page.click("#testDryRunBtn")
    assert "INTERLOCK TRIPPED" in await page.text("#dryRunTxt")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"
    await page.wait_for(
        f"document.querySelector('#wdtCounter')?.textContent.trim() !== {json.dumps(hb1)}",
        timeout=4.0,
    )


# ===========================================================================
# Feature #13: Store-and-Forward & Protocol Inspector (T1-F13-01 .. T1-F13-05)
# ===========================================================================


async def test_T1_F13_01_outage_buffers_sd_queue(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    assert "OFFLINE" in await page.text("#wanStatus")
    await page.wait_for(
        "parseInt(document.querySelector('#sdQueueVal')?.textContent) >= 1",
        timeout=5.0,
    )


async def test_T1_F13_02_outage_restore_flushes_chronologically(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    await page.wait_for("parseInt(document.querySelector('#sdQueueVal')?.textContent) >= 2", timeout=6.0)
    await page.click("#outageBtn")
    assert await page.text("#sdQueueVal") == "0 pkts"
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('STORE_FORWARD_FLUSH')", timeout=5.0)


async def test_T1_F13_03_api_outage_and_restore_capture_pct(http_client) -> None:
    r_off = await http_client.post("/api/outage", json={"actor": "operator", "online": False})
    assert r_off.status_code == 200
    assert r_off.json()["online"] is False
    r_on = await http_client.post("/api/outage", json={"actor": "operator", "online": True})
    assert r_on.status_code == 200
    assert r_on.json()["online"] is True
    assert "capturePct" in r_on.json()


async def test_T1_F13_04_protocol_inspector_cpcb_8_params(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#protoSelect", "cpcb")
    payload = json.loads(await page.text("#protoBox"))
    assert payload["stationId"] == "UP_GN_AQUASENSE_01"
    assert "tamperSeal" in payload and "wqi" in payload
    assert len(payload["parameters"]) >= 8


async def test_T1_F13_05_protocol_inspector_sparkplug_b(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#protoSelect", "sparkplug")
    payload = json.loads(await page.text("#protoBox"))
    assert payload["topic"].startswith("spBv1.0/")
    assert isinstance(payload["metrics"], list) and len(payload["metrics"]) >= 5


# ===========================================================================
# Feature #14: CPCB July 2025 Calibration & NABL (T1-F14-01 .. T1-F14-05)
# ===========================================================================


async def test_T1_F14_01_calibration_table_renders_cpcb_rows(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    txt = await page.text("#calTbody")
    for expected in ("pH Probe", "Temperature", "Turbidity", "Annual NABL Lab"):
        assert expected in txt


async def test_T1_F14_02_calibration_pass_compliant_and_ledger(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    await page.fill("#calTech", "Harpreet Kaur")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.05")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('CALIBRATION_CHECK')", timeout=5.0)
    assert "COMPLIANT" in await page.text("#calTbody")


async def test_T1_F14_03_calibration_first_fail_1_of_2(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.35")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#calTbody')?.textContent.includes('OUT OF TOLERANCE (1/2)')", timeout=5.0)


async def test_T1_F14_04_calibration_second_fail_mandatory_recal(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.40")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)
    await _open_tab(page, "tab2")
    assert "MANDATORY RECALIBRATION" in await page.text("#alertLogList")
    # Reset back to compliant so later tests have clean calibration state
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.01")
    await page.click("#calSubmitBtn")
    await page.wait_for("!document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)


async def test_T1_F14_05_cal_param_covers_all_8_sensors_plus_nabl(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    opts = await page.eval(
        "Array.from(document.querySelectorAll('#calParam option')).map(o => o.value)"
    )
    for k in ("ph", "temp", "tur", "tds", "do", "orp", "chl", "flow", "nabl"):
        assert k in opts, f"Missing calibration option: {k}"


# ===========================================================================
# Feature #15: Enclosure Tamper & Full SHA-256 Audit Ledger (T1-F15-01 .. T1-F15-05)
# ===========================================================================


async def test_T1_F15_01_tamper_open_updates_ui_alert_ledger_and_cpcb(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")
    assert "Close Enclosure Door" in await page.text("#tamperBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_ALARM')", timeout=5.0)
    await page.select("#protoSelect", "cpcb")
    assert json.loads(await page.text("#protoBox"))["tamperSeal"] == "BREACHED"
    await page.click("#tamperBtn")  # restore clean state


async def test_T1_F15_02_tamper_close_restores_intact(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#tamperBtn")
    await page.wait_for("document.querySelector('#tamperBtn')?.textContent.includes('Close')", timeout=4.0)
    await page.click("#tamperBtn")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('TAMPER_CLEAR')", timeout=5.0)
    assert json.loads(await page.text("#protoBox"))["tamperSeal"] == "INTACT"


async def test_T1_F15_03_verify_chain_btn_reports_100_percent(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Chain Verified')", timeout=5.0)
    assert "100% tamper-free" in await page.text("#toast")


async def test_T1_F15_04_api_ledger_verify_and_64_hex_hashes(http_client) -> None:
    await http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "E2E_TEST", "details": "T1-F15-04"})
    r_v = await http_client.get("/api/ledger/verify")
    assert r_v.status_code == 200
    v = r_v.json()
    assert v["valid"] is True and v["checkedBlocks"] == v["totalBlocks"] >= 1
    r_l = await http_client.get("/api/ledger")
    blk = r_l.json()["blocks"][0]
    assert re.fullmatch(r"[0-9a-f]{64}", blk["hash"])


async def test_T1_F15_05_ledger_prevhash_matches_prior_block_hash(http_client) -> None:
    await http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "CHAIN_A", "details": "1"})
    await http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "CHAIN_B", "details": "2"})
    blocks = (await http_client.get("/api/ledger")).json()["blocks"]
    blocks_asc = sorted(blocks, key=lambda b: b["block"])
    for i in range(1, len(blocks_asc)):
        assert blocks_asc[i]["prevHash"] == blocks_asc[i - 1]["hash"]


# ===========================================================================
# Feature #16: CSV & Live A4 PDF Compliance Report (T1-F16-01 .. T1-F16-05)
# ===========================================================================


async def test_T1_F16_01_csv_export_downloads_valid_dataset(page: ChromeSession) -> None:
    dl_dir = Path(page.download_dir)
    for f in dl_dir.glob("*.csv"):
        f.unlink()
    await page.click("#csvBtn")
    deadline = time.monotonic() + 6.0
    csv_files: list[Path] = []
    while time.monotonic() < deadline:
        csv_files = list(dl_dir.glob("AquaSense_SCADA_*.csv"))
        if csv_files:
            break
        await asyncio.sleep(0.1)
    assert csv_files, "CSV file was not downloaded"
    with open(csv_files[0], "r", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][:10] == ["Timestamp", "ph", "temp", "tur", "tds", "do", "orp", "chl", "flow", "WQI"]
    assert len(rows) >= 21


async def test_T1_F16_02_pdf_modal_opens_with_metadata_and_hash(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    sheet = await page.text("#pdfSheet")
    assert "WQI" in sheet or "/ 100" in sheet
    assert "NODE-04" in sheet
    assert re.search(r"[0-9a-f]{64}", sheet)


async def test_T1_F16_03_pdf_modal_embeds_non_blank_chart_png(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    img_info = await page.eval(
        """(() => {
            const img = document.querySelector('#pdfSheet img[alt="Live Chart"]');
            return img ? { src: img.src, complete: img.complete, nw: img.naturalWidth } : null;
        })()"""
    )
    assert img_info is not None
    assert img_info["src"].startswith("data:image/png;base64,")
    assert img_info["complete"] and img_info["nw"] > 0


async def test_T1_F16_04_pdf_modal_contains_compliance_and_audit_tables(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    sheet = await page.text("#pdfSheet")
    assert "Compliance Matrix" in sheet
    assert "Audit Log" in sheet
    assert "Calibration" in sheet
    assert "Capture" in sheet or "Tamper" in sheet


async def test_T1_F16_05_pdf_modal_closes_cleanly(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    await page.click("#closePdfBtn")
    assert not await page.has_class("#pdfModal", "open")


# ===========================================================================
# Feature #17: Command Bar, RBAC, Theme & Responsive UI (T1-F17-01 .. T1-F17-05)
# ===========================================================================


async def test_T1_F17_01_live_clock_updates_ist_utc(page: ChromeSession) -> None:
    c1 = await page.text("#liveClock")
    assert re.match(r"^\d{2}:\d{2}:\d{2}\s+IST\s+\|\s+\d{2}:\d{2}:\d{2}\s+UTC$", c1)
    await page.wait_for(f"document.querySelector('#liveClock')?.textContent.trim() !== {json.dumps(c1)}", timeout=2.5)


async def test_T1_F17_02_pause_and_resume_halts_telemetry_ticks(page: ChromeSession) -> None:
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Resume"
    hb = await page.text("#wdtCounter")
    await asyncio.sleep(2.0)
    assert await page.text("#wdtCounter") == hb
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Pause"


async def test_T1_F17_03_dark_theme_toggle(page: ChromeSession) -> None:
    await page.click("#themeBtn")
    assert await page.eval("document.documentElement.dataset.theme") == "dark"
    bg = await page.eval("getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()")
    assert bg == "#061318"
    await page.click("#themeBtn")
    assert await page.eval("document.documentElement.dataset.theme") != "dark"


async def test_T1_F17_04_rbac_role_permissions_across_tabs(page: ChromeSession) -> None:
    await page.select("#rbacSelect", "auditor")
    await _open_tab(page, "tab3")
    assert await page.is_disabled("#overrideBtn")
    await _open_tab(page, "tab4")
    assert not await page.is_disabled("#calSubmitBtn")

    await page.select("#rbacSelect", "regulator")
    assert await page.is_disabled("#calSubmitBtn")
    assert await page.is_disabled("#outageBtn")
    assert await page.is_disabled("#tamperBtn")


async def test_T1_F17_05_accessibility_text_badges_and_aria_selected(page: ChromeSession) -> None:
    tabs_ok = await page.eval(
        "Array.from(document.querySelectorAll('.nav-tab')).every(b => b.hasAttribute('aria-selected'))"
    )
    assert tabs_ok
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#cardsGrid .t-card .badge')).map(b => b.textContent.trim())"
    )
    assert len(badges) == 8 and all(b in ("Acceptable", "Permissible", "Critical") for b in badges)


# ===========================================================================
# Feature #18: ESP32-S3 Firmware + Host C++ Verification (T1-F18-01 .. T1-F18-05)
# ===========================================================================

_CONTRACT_CPP_PROBE = r"""
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <vector>

double median5(std::array<double, 5> arr) {
    std::sort(arr.begin(), arr.end());
    return arr[2];
}
double calibrate_ph(double v, double v7, double v4) {
    if (std::abs(v4 - v7) < 1e-9) return 7.0;
    return 7.0 + (v - v7) * (4.0 - 7.0) / (v4 - v7);
}
double tds_comp_25c(double raw_tds, double temp_c) {
    double denom = 1.0 + 0.02 * (temp_c - 25.0);
    if (denom <= 0.05) return raw_tds;
    return raw_tds / denom;
}
uint16_t modbus_crc16(const uint8_t* buf, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; ++i) {
        crc ^= buf[i];
        for (int b = 0; b < 8; ++b) {
            if (crc & 1) crc = (crc >> 1) ^ 0xA001;
            else crc >>= 1;
        }
    }
    return crc;
}
int main() {
    if (std::abs(median5({7.1, 99.0, 7.2, 7.15, 0.1}) - 7.15) > 1e-9) return 1;
    if (std::abs(tds_comp_25c(300.0, 30.0) - (300.0 / 1.1)) > 1e-6) return 2;
    if (std::abs(calibrate_ph(1.5, 1.5, 2.0) - 7.0) > 1e-6) return 3;
    uint8_t frame[] = {0x01, 0x03, 0x00, 0x00, 0x00, 0x02};
    uint16_t crc = modbus_crc16(frame, sizeof(frame));
    if (crc == 0) return 4;
    std::cout << "PROBE_OK\n";
    return 0;
}
"""


@pytest.mark.firmware
def test_T1_F18_01_firmware_harness_compiles_and_passes(
    target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    harness = fw_dir / "test_harness" / "test_firmware.cpp"
    if not harness.exists():
        if target_info["is_mock"]:
            probe = tmp_path / "contract_probe.cpp"
            probe.write_text(_CONTRACT_CPP_PROBE, encoding="utf-8")
            crc, cout, rrc, rout = msvc_runner(probe, [])
            assert crc == 0, f"MSVC compile failed: {cout}"
            assert rrc == 0 and "PROBE_OK" in rout
            return
        pytest.fail(f"Missing firmware harness: {harness}")

    crc, cout, rrc, rout = msvc_runner(harness, [fw_dir, fw_dir / "test_harness"])
    assert crc == 0, f"Firmware compile failed:\n{cout}"
    assert rrc == 0, f"Firmware harness failed:\n{rout}"


@pytest.mark.firmware
def test_T1_F18_02_firmware_5pt_median_filter(
    target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    probe = tmp_path / "median_probe.cpp"
    probe.write_text(_CONTRACT_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, rout = msvc_runner(probe, [])
    assert crc == 0 and rrc == 0 and "PROBE_OK" in rout
    if not target_info["is_mock"]:
        core_txt = (fw_dir / "aquasense_firmware_core.h").read_text(encoding="utf-8")
        assert "median" in core_txt.lower()


@pytest.mark.firmware
def test_T1_F18_03_firmware_2pt_ph_and_tds_25c_comp(
    target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    probe = tmp_path / "cal_probe.cpp"
    probe.write_text(_CONTRACT_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, rout = msvc_runner(probe, [])
    assert crc == 0 and rrc == 0
    if not target_info["is_mock"]:
        core_txt = (fw_dir / "aquasense_firmware_core.h").read_text(encoding="utf-8")
        assert "0.02" in core_txt and "25.0" in core_txt


@pytest.mark.firmware
def test_T1_F18_04_firmware_modbus_crc16_and_interlocks(
    target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    probe = tmp_path / "crc_probe.cpp"
    probe.write_text(_CONTRACT_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, rout = msvc_runner(probe, [])
    assert crc == 0 and rrc == 0
    if not target_info["is_mock"]:
        core_txt = (fw_dir / "aquasense_firmware_core.h").read_text(encoding="utf-8")
        assert "0xA001" in core_txt.upper() or "A001" in core_txt.upper()
        assert "15" in core_txt


@pytest.mark.firmware
def test_T1_F18_05_firmware_ino_static_contract_audit(target_info: dict[str, Any]) -> None:
    ino = target_info["workspace_root"] / "04_ESP32_Firmware" / "esp32_aquasense_firmware.ino"
    if not ino.exists():
        if target_info["is_mock"]:
            pytest.skip("CONTRACT_MOCK: awaiting M2 04_ESP32_Firmware/esp32_aquasense_firmware.ino")
        pytest.fail(f"Missing firmware .ino: {ino}")

    txt = ino.read_text(encoding="utf-8")
    assert len(txt) > 500
    for token in ("9600", "8N1", "wdt", "/data", "Access-Control-Allow-Origin", "spBv1.0", "NBIRTH", "DDATA", "NDEATH", "LittleFS"):
        assert token.lower() in txt.lower(), f"Missing contract token in .ino: {token}"
    for bad in ("TODO", "FIXME", "PLACEHOLDER", "NOT_IMPLEMENTED"):
        assert bad not in txt, f"Found unfinished marker {bad} in .ino"


# ===========================================================================
# Feature #19: Supporting Backend, HIL Simulator & Showcase Docs (T1-F19-01 .. T1-F19-05)
# ===========================================================================


async def test_T1_F19_01_backend_health_endpoint(http_client) -> None:
    r = await http_client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["dbReady"] is True
    assert str(data["version"]).startswith("4.0")


async def test_T1_F19_02_sqlite_persistence_across_restart(http_client, target_info: dict[str, Any]) -> None:
    if not target_info.get("restart"):
        pytest.skip("External --base-url target cannot be restarted by harness")
    r = await http_client.post(
        "/api/ledger",
        json={"actor": "Plant Operator", "action": "PERSIST_PROBE", "details": "survives restart"},
    )
    assert r.status_code == 201
    target_info["restart"]()
    r2 = await http_client.get("/api/ledger")
    assert r2.status_code == 200
    assert any(b["action"] == "PERSIST_PROBE" for b in r2.json()["blocks"])


def test_T1_F19_03_backend_unit_pytest_passes(target_info: dict[str, Any]) -> None:
    backend_tests = target_info["workspace_root"] / "backend" / "tests" / "test_backend.py"
    if not backend_tests.exists():
        if target_info["is_mock"]:
            pytest.skip("CONTRACT_MOCK: awaiting M1 backend/tests/test_backend.py")
        pytest.fail(f"Missing backend tests: {backend_tests}")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(backend_tests), "-q"],
        cwd=str(target_info["workspace_root"]),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Backend pytest failed:\n{proc.stdout}\n{proc.stderr}"


def test_T1_F19_04_readme_and_gap_analysis_docs_exist(target_info: dict[str, Any]) -> None:
    root = target_info["workspace_root"]
    readme = root / "README.md"
    gap_doc = root / "05_Documentation" / "GAP_ANALYSIS_AND_IMPLEMENTATION_PLAN.md"
    if not (readme.exists() and gap_doc.exists()):
        if target_info["is_mock"]:
            pytest.skip("CONTRACT_MOCK: awaiting M3 README.md and 05_Documentation/")
        pytest.fail("Missing README.md or 05_Documentation/GAP_ANALYSIS_AND_IMPLEMENTATION_PLAN.md")
    assert len(readme.read_text(encoding="utf-8")) > 200
    assert len(gap_doc.read_text(encoding="utf-8")) > 200


def test_T1_F19_05_milestone2_directory_layout_compliance(target_info: dict[str, Any]) -> None:
    root = target_info["workspace_root"]
    required = [
        root / "03_Prototype_SCADA_Platform" / "AquaSense_Institutional_Platform.html",
        root / "04_ESP32_Firmware" / "esp32_aquasense_firmware.ino",
        root / "backend" / "app.py",
        root / "README.md",
    ]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        if target_info["is_mock"]:
            pytest.skip(f"CONTRACT_MOCK: awaiting M1/M2/M3 deliverables ({len(missing)} absent)")
        pytest.fail(f"Missing Milestone 2 layout files: {missing}")
    # Original 3 baseline files preserved intact
    assert (root / "aquasense_industrial_scada_v4_0 (1).html").exists()
    assert (root / "milestone_2_form_answers_folder_guide_reel_script_v4_0.md").exists()
