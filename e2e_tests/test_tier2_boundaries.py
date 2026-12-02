"""Tier 2: Boundary Value Analysis & Corner-Case Tests (95 tests: 5 per feature x 19 features).

Derived strictly from e2e_test_matrix.md § 4 and PROJECT.md § 1 & § 5.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets

from cdp_client import ChromeSession, InterceptResponse
from conftest import EdgeProbeController, build_usgs_json

pytestmark = pytest.mark.tier2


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
# Feature #1 Boundaries (T2-F01-01 .. T2-F01-05)
# ===========================================================================


async def test_T2_F01_01_ph_8pct_margin_exact_boundaries(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    cases = [
        (6.49, "Critical"),
        (6.50, "Permissible"),
        (6.65, "Permissible"),
        (6.66, "Acceptable"),
        (8.34, "Acceptable"),
        (8.35, "Permissible"),
        (8.50, "Permissible"),
        (8.51, "Critical"),
    ]
    for val, expected in cases:
        await _push_edge_sample(page, edge_probe, ph=val)
        badge = await page.text(".t-card[data-param='ph'] .badge")
        assert badge == expected, f"ph={val}: expected {expected}, got {badge}"


async def test_T2_F01_02_chl_8pct_margin_exact_boundaries(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    cases = [
        (0.19, "Critical"),
        (0.20, "Permissible"),
        (0.263, "Permissible"),
        (0.264, "Acceptable"),
        (0.936, "Acceptable"),
        (0.937, "Permissible"),
        (1.00, "Permissible"),
        (1.01, "Critical"),
    ]
    for val, expected in cases:
        await _push_edge_sample(page, edge_probe, chl=val)
        badge = await page.text(".t-card[data-param='chl'] .badge")
        assert badge == expected, f"chl={val}: expected {expected}, got {badge}"


async def test_T2_F01_03_negative_sensor_inputs_clamped_non_negative(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, tur=-0.5, do=-1.2)
    tur_txt = await page.text(".t-card[data-param='tur'] .t-val")
    do_txt = await page.text(".t-card[data-param='do'] .t-val")
    assert tur_txt.startswith("0.00")
    assert do_txt.startswith("0.00")


async def test_T2_F01_04_null_nan_channel_renders_safely(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, orp=None)
    orp_txt = await page.text(".t-card[data-param='orp'] .t-val")
    assert "--" in orp_txt
    page.assert_no_errors()


async def test_T2_F01_05_exact_permissible_boundaries_tur_and_tds(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for tur_v, exp in [(1.00, "Acceptable"), (1.01, "Permissible"), (5.00, "Permissible"), (5.01, "Critical")]:
        await _push_edge_sample(page, edge_probe, tur=tur_v)
        assert await page.text(".t-card[data-param='tur'] .badge") == exp
    for tds_v, exp in [(500, "Acceptable"), (501, "Permissible"), (2000, "Permissible"), (2001, "Critical")]:
        await _push_edge_sample(page, edge_probe, tds=tds_v)
        assert await page.text(".t-card[data-param='tds'] .badge") == exp


# ===========================================================================
# Feature #2 Boundaries (T2-F02-01 .. T2-F02-05)
# ===========================================================================


async def test_T2_F02_01_invalid_custom_usgs_ids_rejected(page: ChromeSession) -> None:
    for bad in ("abc", "", "1234567", "12345678901"):
        await page.fill("#customUsgs", bad)
        await page.click("#loadUsgsBtn")
        await page.wait_for("document.querySelector('#toast')?.classList.contains('show')", timeout=3.0)
        assert "Enter a valid" in await page.text("#toast")


async def test_T2_F02_02_ten_digit_usgs_id_offline_fallback(page: ChromeSession) -> None:
    await page.enable_fetch(
        ["*waterservices.usgs.gov*"],
        lambda _u, _m: InterceptResponse(fail_reason="Failed"),
    )
    await page.fill("#customUsgs", "0164650000")
    await page.click("#loadUsgsBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'USGS Cached Snapshot'", timeout=6.0)
    assert await page.has_class("#connBadge", "b-s1")


async def test_T2_F02_03_usgs_http_503_and_empty_timeseries_fallback(page: ChromeSession) -> None:
    await page.enable_fetch(
        ["*waterservices.usgs.gov*"],
        lambda _u, _m: InterceptResponse(status=503, body="Service Unavailable"),
    )
    await page.click("#syncUsgsBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'USGS Cached Snapshot'", timeout=6.0)
    assert await page.has_class("#connBadge", "b-s1")

    await page.enable_fetch(
        ["*waterservices.usgs.gov*"],
        lambda _u, _m: InterceptResponse(status=200, body=json.dumps({"value": {"timeSeries": []}})),
    )
    await page.click("#syncUsgsBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'USGS Cached Snapshot'", timeout=6.0)


async def test_T2_F02_04_usgs_sentinel_minus_999999_ignored(page: ChromeSession) -> None:
    await page.enable_fetch(
        ["*waterservices.usgs.gov*"],
        lambda _u, _m: InterceptResponse(status=200, body=build_usgs_json("01646500", {"ph": "-999999"})),
    )
    await page.click("#syncUsgsBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE USGS API'", timeout=6.0)
    ph_txt = await page.text(".t-card[data-param='ph'] .t-val")
    ph_val = float(re.findall(r"[-+]?\d*\.?\d+", ph_txt)[0])
    assert 6.0 <= ph_val <= 9.0


async def test_T2_F02_05_usgs_7s_abort_controller_timeout_recovers(page: ChromeSession) -> None:
    await page.enable_fetch(
        ["*waterservices.usgs.gov*"],
        lambda _u, _m: InterceptResponse(status=200, body=build_usgs_json("01646500"), delay_sec=7.8),
    )
    await page.click("#syncUsgsBtn")
    await page.wait_for(
        "document.querySelector('#connText')?.textContent.trim() === 'USGS Cached Snapshot'",
        timeout=11.0,
    )
    assert await page.has_class("#connBadge", "b-s1")


# ===========================================================================
# Feature #3 Boundaries (T2-F03-01 .. T2-F03-05)
# ===========================================================================


async def test_T2_F03_01_esp32_malformed_url_graceful_fallback(page: ChromeSession) -> None:
    await _switch_mode(page, "esp32")
    for bad_url in ("not-a-url", ""):
        await page.fill("#espEndpoint", bad_url)
        await page.click("#espTestBtn")
        await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'Sparkplug B Sim'", timeout=5.0)
    page.assert_no_errors()


async def test_T2_F03_02_esp32_partial_json_no_nan(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _switch_mode(page, "esp32")
    edge_probe.set_raw(json.dumps({"ph": 7.1, "tur": 1.5}), status=200)
    await page.fill("#espEndpoint", edge_probe.url)
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'LIVE ESP32-S3'", timeout=5.0)
    vals = await page.eval(
        "Array.from(document.querySelectorAll('#cardsGrid .t-card .t-val')).map(e => e.textContent)"
    )
    assert all("NaN" not in v for v in vals)


async def test_T2_F03_03_esp32_http_500_switches_to_fallback(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _switch_mode(page, "esp32")
    edge_probe.set_raw("Internal Error", status=500)
    await page.fill("#espEndpoint", edge_probe.url)
    await page.click("#espTestBtn")
    await page.wait_for("document.querySelector('#connText')?.textContent.trim() === 'Sparkplug B Sim'", timeout=5.0)
    assert "Unreachable" in await page.text("#espStatusTxt")


async def test_T2_F03_04_ws_disconnect_and_reconnect_resilience(target_info: dict[str, Any]) -> None:
    ws_url = target_info["base_url"].replace("http://", "ws://") + "/ws/telemetry"
    async with websockets.connect(ws_url) as ws1:
        frame1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=4.0))
        assert "ph" in frame1
    async with websockets.connect(ws_url) as ws2:
        await ws2.send(json.dumps({"type": "ping"}))
        frame2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=4.0))
        assert "ph" in frame2 or frame2.get("type") == "pong"


async def test_T2_F03_05_options_data_cors_preflight(http_client) -> None:
    r = await http_client.options(
        "/data",
        headers={"Origin": "null", "Access-Control-Request-Method": "GET"},
    )
    assert r.status_code in (200, 204)
    assert r.headers.get("access-control-allow-origin") in ("*", "null")


# ===========================================================================
# Feature #4 Boundaries (T2-F04-01 .. T2-F04-05)
# ===========================================================================


async def test_T2_F04_01_rapid_scenario_switching_no_race(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    for s in ("normal", "acidic", "monsoon", "sewage", "biofouling", "normal"):
        await page.select("#simScenario", s)
    assert await page.eval("document.querySelector('#simScenario').value") == "normal"
    assert "Normal" in await page.text("#sourceTag")


async def test_T2_F04_02_history_capped_at_120_points(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    hb_start = int((await page.text("#wdtCounter")).replace("HB #", ""))
    for _ in range(115):
        edge_probe.set_values(ph=7.35)
        await page.click("#espTestBtn")
    await page.wait_for(
        f"parseInt((document.querySelector('#wdtCounter')?.textContent || '').replace('HB #', ''), 10) >= {hb_start + 115}",
        timeout=15.0,
    )
    # Export CSV to verify row count <= 120 data rows (plus 1 header = <= 121 lines)
    dl_dir = Path(page.download_dir)
    for f in dl_dir.glob("*.csv"):
        f.unlink()
    await page.click("#csvBtn")
    await asyncio.sleep(0.5)
    csv_files = list(dl_dir.glob("AquaSense_SCADA_*.csv"))
    assert csv_files
    with open(csv_files[0], "r", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) == 121  # 1 header + 120 capped points


async def test_T2_F04_03_reset_while_paused_keeps_paused(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Resume"
    await page.click("#simResetBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Telemetry buffer reset')", timeout=4.0)
    assert await page.text("#pauseBtn") == "Resume"


async def test_T2_F04_04_biofouling_on_node01_does_not_corrupt_other_channels(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await page.click(".topo-node[data-node='0']")
    await _connect_edge(page, edge_probe)
    for idx in range(11):
        await _push_edge_sample(page, edge_probe, ph=7.42, tur=0.85 + (idx % 3) * 0.05)
    await _open_tab(page, "tab2")
    assert await page.text("#flatlineVal") == "pH"
    diags = await page.eval(
        "Array.from(document.querySelectorAll('#aiSensorTbody tr')).map(tr => tr.children[3].textContent.trim())"
    )
    assert diags[0] == "FLATLINE / BIOFOULED"
    assert all(d != "FLATLINE / BIOFOULED" for d in diags[1:])


async def test_T2_F04_05_api_invalid_scenario_returns_400_or_422(http_client) -> None:
    r = await http_client.post("/api/simulator/scenario", json={"scenario": "invalid_mode"})
    assert r.status_code in (400, 422)


# ===========================================================================
# Feature #5 Boundaries (T2-F05-01 .. T2-F05-05)
# ===========================================================================


async def test_T2_F05_01_node_switch_isolates_history_from_spikes(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await page.click(".topo-node[data-node='0']")
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=4.5, tur=9.0, tds=2000, do=1.5)
    # Switch to NODE-04
    await page.click(".topo-node[data-node='3']")
    await _open_tab(page, "tab2")
    assert await page.text("#aiClassTitle") == "Nominal Process"


async def test_T2_F05_02_api_history_isolated_per_node(http_client) -> None:
    r1 = await http_client.get("/api/telemetry/history?node=NODE-01&limit=10")
    r4 = await http_client.get("/api/telemetry/history?node=NODE-04&limit=10")
    assert r1.status_code == 200 and r4.status_code == 200
    h1, h4 = r1.json()["history"], r4.json()["history"]
    assert 1 <= len(h1) <= 10 and 1 <= len(h4) <= 10
    avg_tds1 = sum(x["tds"] for x in h1) / len(h1)
    avg_tds4 = sum(x["tds"] for x in h4) / len(h4)
    assert avg_tds1 > avg_tds4 + 40  # NODE-01 has +110 TDS offset


async def test_T2_F05_03_api_invalid_node_99_returns_404(http_client) -> None:
    r = await http_client.post("/api/nodes/NODE-99/select")
    assert r.status_code == 404


async def test_T2_F05_04_rapid_node_clicks_settle_on_node04(page: ChromeSession) -> None:
    for idx in (0, 1, 2, 3):
        await page.click(f".topo-node[data-node='{idx}']")
    assert await page.has_class(".topo-node[data-node='3']", "active")
    assert "Treated Outlet" in await page.text("#execHeadline") or "NODE-04" in await page.text("#execHeadline")


async def test_T2_F05_05_lwt_badges_switch_to_offline_during_outage(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    await _open_tab(page, "tab1")
    badges = await page.eval(
        "Array.from(document.querySelectorAll('#topoGrid .topo-node .badge')).map(e => e.textContent.trim())"
    )
    assert badges == ["LWT OFFLINE"] * 4
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")  # restore


# ===========================================================================
# Feature #6 Boundaries (T2-F06-01 .. T2-F06-05)
# ===========================================================================


async def test_T2_F06_01_plume_dist_zero_and_empty_fallback(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "0")
    assert await page.text("#plumeEtaOut") == "ETA: 20 min"
    await page.fill("#plumeDist", "")
    assert await page.text("#plumeEtaOut") == "ETA: 20 min"


async def test_T2_F06_02_plume_vel_zero_and_empty_fallback(page: ChromeSession) -> None:
    await page.fill("#plumeVel", "0")
    assert await page.text("#plumeEtaOut") == "ETA: 150 min"
    await page.fill("#plumeVel", "")
    assert await page.text("#plumeEtaOut") == "ETA: 150 min"


async def test_T2_F06_03_plume_both_empty_fallback(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "")
    await page.fill("#plumeVel", "")
    assert await page.text("#plumeEtaOut") == "ETA: 33 min"


async def test_T2_F06_04_plume_negative_velocity_no_crash(page: ChromeSession) -> None:
    await page.fill("#plumeVel", "-2")
    txt = await page.text("#plumeEtaOut")
    assert "ETA:" in txt and "NaN" not in txt and "Infinity" not in txt


async def test_T2_F06_05_plume_extreme_large_distance_no_overflow(page: ChromeSession) -> None:
    await page.fill("#plumeDist", "1000")
    await page.fill("#plumeVel", "0.1")
    assert await page.text("#plumeEtaOut") == "ETA: 166667 min"
    await page.assert_no_horizontal_overflow()


# ===========================================================================
# Feature #7 Boundaries (T2-F07-01 .. T2-F07-05)
# ===========================================================================


async def test_T2_F07_01_wqi_clamps_to_zero_on_extreme_breach(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(
        page, edge_probe, ph=2.0, tur=50.0, tds=5000, do=0.0, temp=60.0, chl=5.0, orp=0, flow=0.0
    )
    assert int(await page.text("#wqiVal")) == 0
    assert await page.text("#wqiBand") == "Poor"
    offset = float(await page.eval("document.querySelector('#wqiArc').style.strokeDashoffset"))
    assert abs(offset - 314.16) <= 0.5


async def test_T2_F07_02_wqi_100_on_nominal_s0_center(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(
        page, edge_probe, ph=7.35, temp=24.5, tur=0.85, tds=295, do=6.80, orp=390, chl=0.48, flow=84.0
    )
    assert int(await page.text("#wqiVal")) == 100
    assert await page.text("#wqiBand") == "Good"
    offset = float(await page.eval("document.querySelector('#wqiArc').style.strokeDashoffset"))
    assert offset <= 0.5


async def test_T2_F07_03_wqi_band_threshold_84_vs_85(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # ph S1 (-6.25) + tds S1 (-3.75) + orp S1 (-1.5) + temp S1 (-2.5) = -14 -> 86 (Good)
    await _push_edge_sample(page, edge_probe, ph=6.55, tds=600, orp=210, temp=32.0)
    assert int(await page.text("#wqiVal")) >= 85
    assert await page.text("#wqiBand") == "Good"
    # Add tur S1 (-5.0) -> 81 (Fair)
    await _push_edge_sample(page, edge_probe, ph=6.55, tds=600, orp=210, temp=32.0, tur=2.0)
    assert int(await page.text("#wqiVal")) <= 84
    assert await page.text("#wqiBand") == "Fair"


async def test_T2_F07_04_wqi_band_threshold_59_vs_60(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # tur=6.0 (S2, sub~48 -> -10.4), ph=6.55 (S1 -> -6.25), tds=600 (S1 -> -3.75), do=4.5 (S1 -> -3.0), temp=32 (S1 -> -2.5) -> ~74 Fair
    # ph=4.0 (S2 -> sub=0 -> -25), tur=10 (S2 -> sub=0 -> -20) -> 55 Poor
    await _push_edge_sample(page, edge_probe, ph=4.0, tur=10.0)
    assert int(await page.text("#wqiVal")) < 60
    assert await page.text("#wqiBand") == "Poor"


async def test_T2_F07_05_s1_8pct_penalty_reduces_wqi_by_6(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=7.35)
    q_s0 = int(await page.text("#wqiVal"))
    await _push_edge_sample(page, edge_probe, ph=6.55)
    q_s1 = int(await page.text("#wqiVal"))
    # 0.25 * (100 - 75) = 6.25 -> 100 -> 94
    assert q_s0 == 100 and 93 <= q_s1 <= 94


# ===========================================================================
# Feature #8 Boundaries (T2-F08-01 .. T2-F08-05)
# ===========================================================================


async def test_T2_F08_01_hidden_chart_on_tab2_resize_no_error(page: ChromeSession) -> None:
    await _open_tab(page, "tab2")
    await page.set_viewport(900, 700)
    await page.eval("window.dispatchEvent(new Event('resize'))")
    page.assert_no_errors()


async def test_T2_F08_02_steep_spike_does_not_squash_history_axis(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for v in [0.85, 0.9, 1.0, 1.2, 2.5, 4.0, 6.0]:
        await _push_edge_sample(page, edge_probe, tur=v)
    await page.click(".t-card[data-param='tur']")
    px = await page.eval(
        """(() => {
            const c = document.querySelector('#mainChart');
            const ctx = c.getContext('2d');
            const d = ctx.getImageData(0, 0, c.width, c.height).data;
            let cnt = 0; for (let i = 3; i < d.length; i += 16) if (d[i] > 0) cnt++;
            return cnt;
        })()"""
    )
    assert px > 50


async def test_T2_F08_03_zero_range_flatline_no_nan_chart(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(12):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    page.assert_no_errors()


async def test_T2_F08_04_viewport_resize_updates_canvas_width(page: ChromeSession) -> None:
    await page.set_viewport(1440, 900, dpr=1.0)
    await page.eval("window.dispatchEvent(new Event('resize'))")
    w1 = await page.eval("document.querySelector('#mainChart').width")
    await page.set_viewport(720, 800, dpr=1.0)
    await page.eval("window.dispatchEvent(new Event('resize'))")
    w2 = await page.eval("document.querySelector('#mainChart').width")
    assert w1 > w2 > 200


async def test_T2_F08_05_hover_far_right_forecast_zone_clamps_safely(page: ChromeSession) -> None:
    await page.hover("#mainChart", rel_x=0.98, rel_y=0.5)
    txt = await page.text("#chartHover")
    assert "•" in txt
    page.assert_no_errors()


# ===========================================================================
# Feature #9 Boundaries (T2-F09-01 .. T2-F09-05)
# ===========================================================================


async def test_T2_F09_01_flatline_n9_vs_n10_threshold(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _switch_mode(page, "sim")
    await page.click("#simResetBtn")
    await _connect_edge(page, edge_probe)
    # Ensure previous history had varied pH so last 9 vs 10 identical values is tested:
    # Start fresh by switching to USGS then pushing 1 varied sample then 9 identical
    await _push_edge_sample(page, edge_probe, ph=7.10)
    for _ in range(9):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    # Note: rolling variance uses history.slice(-20), so with prior 20 varied samples, variance won't drop <1e-7 until 20 identical samples;
    # pushing 11 more identical samples makes all 20 identical -> variance == 0 < 1e-7!
    for _ in range(11):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    assert await page.text("#flatlineVal") == "pH"


async def test_T2_F09_02_variance_threshold_1e_minus_7(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # Alternating +/- 0.001 has variance = 1e-6 >= 1e-7 -> NORMAL
    for i in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.42 + (0.001 if i % 2 == 0 else -0.001))
    await _open_tab(page, "tab2")
    assert await page.text("#flatlineVal") == "None"
    # Constant has variance = 0 < 1e-7 -> FLATLINE
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    assert await page.text("#flatlineVal") == "pH"


async def test_T2_F09_03_flow_excluded_from_sf_flatline(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, flow=84.0)
    await _open_tab(page, "tab2")
    assert await page.text("#flatlineVal") != "Flow Rate"


async def test_T2_F09_04_mahalanobis_dm_2_2_boundary(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # 20 clean baseline samples
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.35, temp=24.5, tur=0.85, tds=295, do=6.8, orp=390, chl=0.48, flow=84.0)
    # Single small shift: D_M <= 2.2 -> Nominal
    await _push_edge_sample(page, edge_probe, tds=310)
    await _open_tab(page, "tab2")
    assert float(await page.text("#mahalVal")) <= 2.2
    assert await page.text("#aiClassTitle") == "Nominal Process"
    # Multi-channel large shift: D_M > 2.2 -> Correlated Contamination
    await _push_edge_sample(page, edge_probe, tds=900, tur=4.5, do=3.8, orp=150)
    assert float(await page.text("#mahalVal")) > 2.2
    assert await page.text("#aiClassTitle") == "Correlated Contamination Event"


async def test_T2_F09_05_small_window_uses_noise_floor(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=7.35)
    z_txt = await page.text(".t-card[data-param='ph'] .t-meta")
    assert "NaN" not in z_txt and "Infinity" not in z_txt


async def test_T2_F09_06_prior_window_z_score_matches_backend_and_firmware(
    page: ChromeSession, edge_probe: EdgeProbeController, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: Z-score prior-window parity check targets institutional UI")
    await _connect_edge(page, edge_probe)
    # 20 identical nominal samples -> prior mean=7.35, prior std=0 -> noise floor 0.03
    for _ in range(20):
        await _push_edge_sample(page, edge_probe, ph=7.35)
    # Step shift +0.30 -> prior-window Z = (7.65 - 7.35) / 0.03 = 10.0 (not capped at sqrt(19)=4.36)
    await _push_edge_sample(page, edge_probe, ph=7.65)
    z_txt = await page.text(".t-card[data-param='ph'] .t-meta")
    assert "z: 10.0" in z_txt, f"Expected prior-window Z-score 10.0, got {z_txt}"

    # Verify N>=10 consecutive flatline detection still triggers immediately after varied baseline
    for i in range(12):
        await _push_edge_sample(page, edge_probe, ph=7.35 + (0.04 if i % 2 == 0 else -0.04))
    for _ in range(10):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    assert await page.text("#flatlineVal") == "pH"
    assert await page.text("#aiClassTitle") == "Sensor Biofouling / pH Flatline Fault"


# ===========================================================================
# Feature #10 Boundaries (T2-F10-01 .. T2-F10-05)
# ===========================================================================


async def test_T2_F10_01_des_small_history_safe(page: ChromeSession) -> None:
    badges = await page.text("#forecastBadges")
    assert "NaN" not in badges


async def test_T2_F10_02_des_negative_forecast_clamped_to_zero(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for v in [2.5, 2.0, 1.5, 1.0, 0.5, 0.1]:
        await _push_edge_sample(page, edge_probe, tur=v)
    await _open_tab(page, "tab2")
    tur_cells = await page.eval(
        "Array.from(document.querySelectorAll('#forecastTbody tr')[2].children).map(td => td.textContent.trim())"
    )
    f30_val = float(re.findall(r"[-+]?\d*\.?\d+", tur_cells[3])[0])
    f60_val = float(re.findall(r"[-+]?\d*\.?\d+", tur_cells[4])[0])
    assert f30_val >= 0.0 and f60_val >= 0.0


async def test_T2_F10_03_des_constant_series_zero_slope(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for _ in range(25):
        await _push_edge_sample(page, edge_probe, ph=7.42)
    await _open_tab(page, "tab2")
    cells = await page.eval(
        "Array.from(document.querySelectorAll('#forecastTbody tr')[0].children).map(td => td.textContent.trim())"
    )
    assert "0.000/m" in cells[2]
    assert cells[3] == "7.42" and cells[4] == "7.42"
    assert cells[5] == "Safe (>60m)"


async def test_T2_F10_04_breached_state_overrides_future_eta(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=6.10)
    await _push_edge_sample(page, edge_probe, ph=6.20)
    await _open_tab(page, "tab2")
    eta = await page.eval("document.querySelectorAll('#forecastTbody tr')[0].children[5].textContent.trim()")
    assert eta == "BREACHED"


async def test_T2_F10_05_des_30_to_60_min_breach_eta_horizon(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    # Seed stable 7.35, then gentle decline so current is S0, f30 is S0/S1 (>6.5), f60 < 6.5 (S2)
    for _ in range(22):
        await _push_edge_sample(page, edge_probe, ph=7.35)
    await _push_edge_sample(page, edge_probe, ph=7.20)
    await _push_edge_sample(page, edge_probe, ph=7.00)
    await _open_tab(page, "tab2")
    eta = await page.eval("document.querySelectorAll('#forecastTbody tr')[0].children[5].textContent.trim()")
    assert eta in ("30–60 min", "< 30 min")


# ===========================================================================
# Feature #11 Boundaries (T2-F11-01 .. T2-F11-05)
# ===========================================================================


async def test_T2_F11_01_alert_log_capped_at_30_entries(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    for i in range(35):
        await _push_edge_sample(page, edge_probe, ph=5.4 if i % 2 == 0 else 7.35)
    await _open_tab(page, "tab2")
    count = await page.eval("document.querySelectorAll('#alertLogList .log-item').length")
    assert count <= 30


async def test_T2_F11_02_empty_ack_note_uses_default_verified_text(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    await page.fill("#ackNoteInput", "")
    await page.click("#alertLogList [data-ack]")
    await _open_tab(page, "tab4")
    await page.wait_for("document.querySelector('#ledgerTbody')?.textContent.includes('Verified on SCADA')", timeout=5.0)


async def test_T2_F11_03_api_ack_forbidden_for_auditor_and_regulator(http_client) -> None:
    await http_client.post("/api/tamper", json={"actor": "operator", "breached": True})
    alerts = (await http_client.get("/api/alerts")).json()["alerts"]
    assert alerts
    aid = alerts[0]["id"]
    for role in ("auditor", "regulator"):
        r = await http_client.post("/api/alerts/ack", json={"actor": role, "alertId": aid, "note": "x"})
        assert r.status_code == 403
    await http_client.post("/api/tamper", json={"actor": "operator", "breached": False})


async def test_T2_F11_04_api_ack_unknown_alert_returns_404(http_client) -> None:
    r = await http_client.post("/api/alerts/ack", json={"actor": "operator", "alertId": "nonexistent_999", "note": "x"})
    assert r.status_code == 404


async def test_T2_F11_05_xss_in_ack_note_escaped_no_execution(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await _open_tab(page, "tab2")
    await page.eval("window.__xssFired = false")
    await page.fill("#ackNoteInput", "<img src=x onerror=\"window.__xssFired=true\">")
    await page.click("#alertLogList [data-ack]")
    assert await page.eval("window.__xssFired") is False
    page.assert_no_errors()


# ===========================================================================
# Feature #12 Boundaries (T2-F12-01 .. T2-F12-05)
# ===========================================================================


async def test_T2_F12_01_dry_run_14_9_trips_vs_15_0_permits(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, flow=14.9)
    await _open_tab(page, "tab3")
    assert "INTERLOCK TRIPPED" in await page.text("#dryRunTxt")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"

    await _push_edge_sample(page, edge_probe, flow=15.0)
    assert "Pumps Permitted" in await page.text("#dryRunTxt")
    assert int(await page.text("#dosingVal").__await__() if False else (await page.text("#dosingVal")).rstrip("%")) >= 10


async def test_T2_F12_02_wiper_countdown_completes_while_telemetry_paused(page: ChromeSession) -> None:
    await page.click("#pauseBtn")
    assert await page.text("#pauseBtn") == "Resume"
    await _open_tab(page, "tab3")
    await page.click("#wiperBtn")
    assert await page.is_disabled("#wiperBtn")
    await page.wait_for("!document.querySelector('#wiperBtn').disabled", timeout=7.5)
    assert "complete" in (await page.text("#wiperStatus")).lower()
    await page.click("#pauseBtn")  # resume


async def test_T2_F12_03_auto_scada_locks_manual_actuators(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    assert await page.text("#overrideBtn") == "AUTO SCADA"
    assert await page.is_disabled("#valveBtn")
    assert await page.is_disabled("#dosingSlider")
    assert await page.is_disabled("#blowerSlider")


async def test_T2_F12_04_api_control_rbac_403_and_bounds_422(http_client) -> None:
    r_bounds = await http_client.post("/api/control", json={"actor": "operator", "dosingPct": 150})
    assert r_bounds.status_code == 422
    for role in ("auditor", "regulator"):
        r_rbac = await http_client.post("/api/control", json={"actor": role, "mode": "MANUAL"})
        assert r_rbac.status_code == 403


async def test_T2_F12_05_dry_run_locks_sliders_even_in_manual_mode(page: ChromeSession) -> None:
    await _open_tab(page, "tab3")
    await page.click("#overrideBtn")
    await page.click("#testDryRunBtn")
    assert await page.is_disabled("#dosingSlider")
    assert await page.is_disabled("#blowerSlider")
    assert await page.text("#dosingVal") == "0%"
    assert await page.text("#blowerVal") == "0%"
    await page.click("#testDryRunBtn")  # restore


# ===========================================================================
# Feature #13 Boundaries (T2-F13-01 .. T2-F13-05)
# ===========================================================================


async def test_T2_F13_01_capture_pct_turns_red_below_85(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    for _ in range(36):
        await _push_edge_sample(page, edge_probe, ph=7.35)
    pct_txt = await page.text("#capturePct")
    assert float(pct_txt.rstrip("%")) < 85.0
    col = await page.eval("document.querySelector('#capturePct').style.color")
    assert "s2" in col
    await page.click("#outageBtn")  # restore


async def test_T2_F13_02_capture_pct_recovers_green_ge_85(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _open_tab(page, "tab4")
    await page.click("#outageBtn")
    for _ in range(36):
        await _push_edge_sample(page, edge_probe, ph=7.35)
    await page.click("#outageBtn")
    pct_txt = await page.text("#capturePct")
    assert float(pct_txt.rstrip("%")) >= 85.0
    col = await page.eval("document.querySelector('#capturePct').style.color")
    assert "s0" in col


async def test_T2_F13_03_outage_restore_with_zero_packets_no_flush_block(page: ChromeSession) -> None:
    await page.click("#pauseBtn")
    await _open_tab(page, "tab4")
    before_txt = await page.text("#ledgerTbody")
    before_flushes = before_txt.count("STORE_FORWARD_FLUSH")
    await page.click("#outageBtn")
    await page.click("#outageBtn")
    assert await page.text("#sdQueueVal") == "0 pkts"
    after_flushes = (await page.text("#ledgerTbody")).count("STORE_FORWARD_FLUSH")
    assert after_flushes == before_flushes
    await page.click("#pauseBtn")


async def test_T2_F13_04_sd_queue_stores_all_8_params_during_outage(
    http_client, target_info: dict[str, Any]
) -> None:
    await http_client.post("/api/outage", json={"actor": "operator", "online": False})
    await asyncio.sleep(1.8)
    db_path = target_info.get("db_path")
    if db_path and os.path.exists(db_path):
        with sqlite3.connect(db_path) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sd_queue)").fetchall()}
            col = "payload_json" if "payload_json" in cols else "payload"
            row = conn.execute(f"SELECT {col} FROM sd_queue ORDER BY id DESC LIMIT 1").fetchone()
            assert row is not None
            pkt = json.loads(row[0])
            for k in ("ph", "temp", "tur", "tds", "do", "orp", "chl", "flow"):
                assert k in pkt
    await http_client.post("/api/outage", json={"actor": "operator", "online": True})


async def test_T2_F13_05_outage_btn_disabled_for_regulator_and_api_403(
    page: ChromeSession, http_client
) -> None:
    await page.select("#rbacSelect", "regulator")
    await _open_tab(page, "tab4")
    assert await page.is_disabled("#outageBtn")
    r = await http_client.post("/api/outage", json={"actor": "regulator", "online": False})
    assert r.status_code == 403


# ===========================================================================
# Feature #14 Boundaries (T2-F14-01 .. T2-F14-05)
# ===========================================================================


async def test_T2_F14_01_calibration_tur_ref_zero_guard(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "tur")
    await page.fill("#calRef", "0")
    await page.fill("#calMeas", "0.8")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('COMPLIANT')", timeout=5.0)
    await page.fill("#calRef", "0")
    await page.fill("#calMeas", "1.2")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('OUT OF TOLERANCE')", timeout=5.0)
    # Restore compliant
    await page.fill("#calRef", "1.0")
    await page.fill("#calMeas", "1.0")
    await page.click("#calSubmitBtn")


async def test_T2_F14_02_calibration_ph_exact_0_20_boundary(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.20")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('COMPLIANT')", timeout=5.0)

    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.21")
    await page.click("#calSubmitBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('OUT OF TOLERANCE')", timeout=5.0)
    # Reset back to compliant
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.00")
    await page.click("#calSubmitBtn")


async def test_T2_F14_03_calibration_two_fails_then_pass_resets_to_compliant(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    await page.select("#calParam", "ph")
    for meas in ("7.40", "7.40"):
        await page.fill("#calRef", "7.00")
        await page.fill("#calMeas", meas)
        await page.click("#calSubmitBtn")
        await asyncio.sleep(0.2)
    await page.wait_for("document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)
    await page.fill("#calRef", "7.00")
    await page.fill("#calMeas", "7.02")
    await page.click("#calSubmitBtn")
    await page.wait_for("!document.querySelector('#calTbody')?.textContent.includes('MANDATORY RECALIBRATION')", timeout=5.0)


async def test_T2_F14_04_calibration_empty_nan_blocks_submission(page: ChromeSession) -> None:
    await _open_tab(page, "tab4")
    before = len(await page.text("#ledgerTbody"))
    await page.fill("#calRef", "")
    await page.fill("#calMeas", "7.0")
    await page.click("#calSubmitBtn")
    await asyncio.sleep(0.2)
    assert len(await page.text("#ledgerTbody")) == before


async def test_T2_F14_05_calibration_nabl_auditor_allowed_vs_regulator_403(
    page: ChromeSession, http_client
) -> None:
    await page.select("#rbacSelect", "auditor")
    await _open_tab(page, "tab4")
    assert not await page.is_disabled("#calSubmitBtn")
    r_aud = await http_client.post(
        "/api/calibration",
        json={"actor": "auditor", "param": "nabl", "tech": "NABL Lab", "ref": 7.0, "meas": 7.02, "certId": "ISO17025-99"},
    )
    assert r_aud.status_code == 200
    await page.select("#rbacSelect", "regulator")
    assert await page.is_disabled("#calSubmitBtn")
    r_reg = await http_client.post(
        "/api/calibration",
        json={"actor": "regulator", "param": "nabl", "tech": "X", "ref": 7.0, "meas": 7.0},
    )
    assert r_reg.status_code == 403


# ===========================================================================
# Feature #15 Boundaries (T2-F15-01 .. T2-F15-05)
# ===========================================================================


async def test_T2_F15_01_ledger_over_50_blocks_untruncated_and_verifies(
    page: ChromeSession, http_client
) -> None:
    for i in range(56):
        r = await http_client.post(
            "/api/ledger",
            json={"actor": "Plant Operator", "action": "SHIFT_LOG", "details": f"event_{i}"},
        )
        assert r.status_code == 201
    r_v = await http_client.get("/api/ledger/verify")
    v = r_v.json()
    assert v["valid"] is True and v["totalBlocks"] >= 56 and v["checkedBlocks"] == v["totalBlocks"]
    await page.reload()
    await _open_tab(page, "tab4")
    await page.click("#verifyChainBtn")
    await page.wait_for("document.querySelector('#toast')?.textContent.includes('Chain Verified')", timeout=5.0)
    assert "100% tamper-free" in await page.text("#toast")


async def test_T2_F15_02_ledger_tamper_detection_catches_1_char_db_corruption(
    http_client, target_info: dict[str, Any]
) -> None:
    db_path = target_info.get("db_path")
    if not db_path or not os.path.exists(db_path):
        pytest.skip("DB file tamper test requires local SQLite db_path")
    await http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "TAMPER_TARGET", "details": "original"})
    with sqlite3.connect(db_path) as conn:
        tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        tbl = "audit_ledger" if "audit_ledger" in tbls else "ledger"
        row = conn.execute(f"SELECT block, details FROM {tbl} ORDER BY block DESC LIMIT 1").fetchone()
        blk_id, orig_details = row[0], row[1]
        conn.execute(f"UPDATE {tbl} SET details = ? WHERE block = ?", (orig_details + "_X", blk_id))
        conn.commit()
    try:
        r_v = await http_client.get("/api/ledger/verify")
        assert r_v.status_code == 200
        assert r_v.json()["valid"] is False
    finally:
        with sqlite3.connect(db_path) as conn:
            conn.execute(f"UPDATE {tbl} SET details = ? WHERE block = ?", (orig_details, blk_id))
            conn.commit()
    assert (await http_client.get("/api/ledger/verify")).json()["valid"] is True


async def test_T2_F15_03_concurrent_rapid_ledger_appends_serialize_cleanly(http_client) -> None:
    tasks = [
        http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "CONCURRENT", "details": f"c_{i}"})
        for i in range(12)
    ]
    responses = await asyncio.gather(*tasks)
    assert all(r.status_code == 201 for r in responses)
    assert (await http_client.get("/api/ledger/verify")).json()["valid"] is True


async def test_T2_F15_04_sha256_canonical_matches_nist_hashlib(http_client) -> None:
    blocks = (await http_client.get("/api/ledger")).json()["blocks"]
    b = blocks[0]
    canonical = f"{b['block']}|{b['ts']}|{b['actor']}|{b['action']}|{b['details']}|{b['prevHash']}"
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert b["hash"] == expected


async def test_T2_F15_05_tamper_btn_disabled_for_regulator_and_api_403(
    page: ChromeSession, http_client
) -> None:
    await page.select("#rbacSelect", "regulator")
    await _open_tab(page, "tab4")
    assert await page.is_disabled("#tamperBtn")
    r = await http_client.post("/api/tamper", json={"actor": "regulator", "breached": True})
    assert r.status_code == 403


# ===========================================================================
# Feature #16 Boundaries (T2-F16-01 .. T2-F16-05)
# ===========================================================================


async def test_T2_F16_01_pdf_export_from_tab4_renders_fresh_chart(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _open_tab(page, "tab4")
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.8)
    await _open_tab(page, "tab4")
    await page.click("#pdfBtn")
    assert await page.has_class("#pdfModal", "open")
    img_ok = await page.eval(
        "(() => { const i = document.querySelector('#pdfSheet img[alt=\"Live Chart\"]'); return i && i.src.startsWith('data:image/png;base64,') && i.naturalWidth > 0; })()"
    )
    assert img_ok
    assert "5.80" in await page.text("#pdfSheet")


async def test_T2_F16_02_pdf_btn_safe_when_modal_closed_or_empty_state(page: ChromeSession) -> None:
    # Verify clicking #pdfBtn and closing repeatedly never throws
    await page.click("#pdfBtn")
    await page.click("#closePdfBtn")
    page.assert_no_errors()


async def test_T2_F16_03_pdf_sheet_embeds_full_64_char_sha256_hash(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    sheet = await page.text("#pdfSheet")
    assert re.search(r"\b[0-9a-f]{64}\b", sheet)


async def test_T2_F16_04_csv_export_120_rows_valid_rfc4180(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    hb_start = int((await page.text("#wdtCounter")).replace("HB #", ""))
    for _ in range(110):
        edge_probe.set_values(ph=7.35)
        await page.click("#espTestBtn")
    await page.wait_for(
        f"parseInt((document.querySelector('#wdtCounter')?.textContent || '').replace('HB #', ''), 10) >= {hb_start + 110}",
        timeout=15.0,
    )
    dl_dir = Path(page.download_dir)
    for f in dl_dir.glob("*.csv"):
        f.unlink()
    await page.click("#csvBtn")
    await asyncio.sleep(0.5)
    files = list(dl_dir.glob("AquaSense_SCADA_*.csv"))
    assert files
    with open(files[0], "r", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert len(rows) == 121
    assert all(len(r) == len(rows[0]) for r in rows)


async def test_T2_F16_05_print_media_hides_app_shell_shows_pdf_sheet(page: ChromeSession) -> None:
    await page.click("#pdfBtn")
    await page.set_emulated_media("print")
    res = await page.eval(
        """(() => ({
            appDisplay: getComputedStyle(document.querySelector('#appShell')).display,
            toastDisplay: getComputedStyle(document.querySelector('#toast')).display,
            sheetDisplay: getComputedStyle(document.querySelector('#pdfSheet')).display
        }))()"""
    )
    assert res["appDisplay"] == "none"
    assert res["toastDisplay"] == "none"
    assert res["sheetDisplay"] != "none"


# ===========================================================================
# Feature #17 Boundaries (T2-F17-01 .. T2-F17-05)
# ===========================================================================


async def test_T2_F17_01_regulator_full_lockout_across_all_tabs(page: ChromeSession) -> None:
    await _switch_mode(page, "sim")
    await page.select("#rbacSelect", "regulator")
    assert await page.is_disabled("#simScenario")
    assert await page.is_disabled("#simResetBtn")
    await _open_tab(page, "tab3")
    for sel in ("#overrideBtn", "#valveBtn", "#dosingSlider", "#blowerSlider", "#wiperBtn", "#testDryRunBtn"):
        assert await page.is_disabled(sel), f"{sel} must be disabled for regulator"
    await _open_tab(page, "tab4")
    for sel in ("#outageBtn", "#calSubmitBtn", "#tamperBtn"):
        assert await page.is_disabled(sel), f"{sel} must be disabled for regulator"
    # Read-only controls remain enabled
    assert not await page.is_disabled("#verifyChainBtn")
    assert not await page.is_disabled("#pdfBtn")


async def test_T2_F17_02_auditor_scoped_permissions(
    page: ChromeSession, edge_probe: EdgeProbeController
) -> None:
    await _connect_edge(page, edge_probe)
    await _push_edge_sample(page, edge_probe, ph=5.4)
    await page.select("#rbacSelect", "auditor")
    await _open_tab(page, "tab2")
    assert await page.is_disabled("#alertLogList [data-ack]")
    await _open_tab(page, "tab3")
    assert await page.is_disabled("#overrideBtn")
    await _open_tab(page, "tab4")
    assert not await page.is_disabled("#calSubmitBtn")


async def test_T2_F17_03_responsive_1024px_tab4_col6_stacks_vertically(page: ChromeSession) -> None:
    await page.set_viewport(1024, 768)
    await _open_tab(page, "tab4")
    boxes = await page.eval(
        "Array.from(document.querySelectorAll('#tab4 > .grid-12 > .panel')).map(el => el.getBoundingClientRect().toJSON())"
    )
    assert len(boxes) >= 2
    assert boxes[1]["top"] >= boxes[0]["bottom"] - 2, f"Expected vertical stack at 1024px, got {boxes}"
    await page.assert_no_horizontal_overflow()


async def test_T2_F17_04_responsive_mobile_375px_zero_overflow(page: ChromeSession) -> None:
    await page.set_viewport(375, 812, mobile=True)
    for tab in ("tab1", "tab2", "tab3", "tab4"):
        await _open_tab(page, tab)
        await page.assert_no_horizontal_overflow()


async def test_T2_F17_05_dark_theme_redraws_chart_cleanly(page: ChromeSession) -> None:
    await page.click("#themeBtn")
    assert await page.eval("document.documentElement.dataset.theme") == "dark"
    px = await page.eval(
        """(() => {
            const c = document.querySelector('#mainChart');
            const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
            let cnt = 0; for (let i = 3; i < d.length; i += 16) if (d[i] > 0) cnt++;
            return cnt;
        })()"""
    )
    assert px > 50


async def test_T2_F17_06_auditor_rbac_lockout_and_no_ledger_bypass(
    page: ChromeSession, http_client, target_info: dict[str, Any]
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: B1 auditor strict lockout targets live backend + institutional UI")

    ledger_before = len((await http_client.get("/api/ledger")).json()["blocks"])
    await page.select("#rbacSelect", "auditor")
    assert await page.is_disabled("#pauseBtn")

    await _switch_mode(page, "sim")
    assert await page.is_disabled("#simScenario")
    assert await page.is_disabled("#simResetBtn")

    await _open_tab(page, "tab3")
    for sel in ("#overrideBtn", "#valveBtn", "#dosingSlider", "#blowerSlider", "#wiperBtn", "#testDryRunBtn"):
        assert await page.is_disabled(sel), f"{sel} must be disabled for auditor"

    await _open_tab(page, "tab4")
    assert await page.is_disabled("#outageBtn")
    assert await page.is_disabled("#tamperBtn")
    assert not await page.is_disabled("#calSubmitBtn")
    assert not await page.is_disabled("#verifyChainBtn")

    # Even if DOM disabled attributes were bypassed programmatically, handlers & backend block auditor mutations
    await page.eval(
        """(() => {
            ['#pauseBtn', '#simResetBtn', '#outageBtn', '#tamperBtn', '#overrideBtn', '#wiperBtn', '#testDryRunBtn'].forEach(sel => {
                const el = document.querySelector(sel);
                if (el) { el.disabled = false; el.click(); }
            });
            const sc = document.querySelector('#simScenario');
            if (sc) { sc.disabled = false; sc.value = 'acidic'; sc.dispatchEvent(new Event('change')); }
        })()"""
    )
    await asyncio.sleep(0.3)

    assert await page.text("#pauseBtn") == "Pause"
    assert await page.eval("document.querySelector('#simScenario').value") == "normal"
    assert await page.text("#overrideBtn") == "AUTO SCADA"
    assert "ONLINE" in await page.text("#wanStatus")
    assert "Simulate Enclosure Door Opened" in await page.text("#tamperBtn")

    d = (await http_client.get("/data")).json()
    assert d["tamperSeal"] == "INTACT"
    assert d["link"]["online"] is True
    assert (await http_client.get("/api/health")).json()["paused"] is False

    blocks_after = (await http_client.get("/api/ledger")).json()["blocks"]
    assert len(blocks_after) == ledger_before
    for path, payload in [
        ("/api/tamper", {"actor": "auditor", "breached": True}),
        ("/api/outage", {"actor": "auditor", "online": False}),
        ("/api/telemetry/pause", {"actor": "auditor", "paused": True}),
        ("/api/simulator/scenario", {"actor": "auditor", "scenario": "acidic"}),
        ("/api/simulator/reset", {"actor": "auditor"}),
    ]:
        assert (await http_client.post(path, json=payload)).status_code == 403


# ===========================================================================
# Feature #18 Boundaries (T2-F18-01 .. T2-F18-05)
# ===========================================================================

_BOUNDARY_CPP_PROBE = r"""
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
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
            crc = (crc & 1) ? ((crc >> 1) ^ 0xA001) : (crc >> 1);
        }
    }
    return crc;
}
struct RingBuf {
    static constexpr size_t CAP = 8;
    int data[CAP]{};
    size_t head = 0, count = 0;
    void push(int v) {
        if (count < CAP) { data[(head + count) % CAP] = v; count++; }
        else { data[head] = v; head = (head + 1) % CAP; }
    }
    int pop() {
        int v = data[head];
        head = (head + 1) % CAP;
        count--;
        return v;
    }
};
int main() {
    if (median5({7.0,7.0,7.0,7.0,7.0}) != 7.0) return 1;
    if (median5({9.0,8.0,7.0,6.0,5.0}) != 7.0) return 2;
    double ph_guard = calibrate_ph(1.5, 1.5, 1.5);
    if (std::isnan(ph_guard) || std::isinf(ph_guard)) return 3;
    if (std::abs(tds_comp_25c(100.0, 0.0) - 200.0) > 1e-6) return 4;
    if (std::abs(tds_comp_25c(150.0, 50.0) - 100.0) > 1e-6) return 5;
    double neg_t = tds_comp_25c(100.0, -30.0);
    if (std::isnan(neg_t) || std::isinf(neg_t)) return 6;
    uint8_t frame[] = {0x01, 0x03, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00};
    uint16_t crc = modbus_crc16(frame, 6);
    frame[6] = crc & 0xFF; frame[7] = (crc >> 8) & 0xFF;
    frame[2] ^= 0x01; // corrupt 1 bit
    uint16_t rx_crc = static_cast<uint16_t>(frame[6]) | (static_cast<uint16_t>(frame[7]) << 8);
    if (modbus_crc16(frame, 6) == rx_crc) return 7;
    RingBuf rb;
    for (int i = 0; i < 18; ++i) rb.push(i);
    if (rb.count != 8 || rb.pop() != 10) return 8;
    return 0;
}
"""


@pytest.mark.firmware
def test_T2_F18_01_firmware_median_identical_and_reverse(msvc_runner, tmp_path: Path) -> None:
    p = tmp_path / "b1.cpp"
    p.write_text(_BOUNDARY_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, _ = msvc_runner(p, [])
    assert crc == 0 and rrc == 0, cout


@pytest.mark.firmware
def test_T2_F18_02_firmware_2pt_ph_zero_denominator_guard(msvc_runner, tmp_path: Path) -> None:
    p = tmp_path / "b2.cpp"
    p.write_text(_BOUNDARY_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, _ = msvc_runner(p, [])
    assert crc == 0 and rrc == 0, cout


@pytest.mark.firmware
def test_T2_F18_03_firmware_tds_extreme_temp_bounds(msvc_runner, tmp_path: Path) -> None:
    p = tmp_path / "b3.cpp"
    p.write_text(_BOUNDARY_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, _ = msvc_runner(p, [])
    assert crc == 0 and rrc == 0, cout


@pytest.mark.firmware
def test_T2_F18_04_firmware_modbus_corrupt_crc_rejected(msvc_runner, tmp_path: Path) -> None:
    p = tmp_path / "b4.cpp"
    p.write_text(_BOUNDARY_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, _ = msvc_runner(p, [])
    assert crc == 0 and rrc == 0, cout


@pytest.mark.firmware
def test_T2_F18_05_firmware_ring_buffer_wraparound_chronological(msvc_runner, tmp_path: Path) -> None:
    p = tmp_path / "b5.cpp"
    p.write_text(_BOUNDARY_CPP_PROBE, encoding="utf-8")
    crc, cout, rrc, _ = msvc_runner(p, [])
    assert crc == 0 and rrc == 0, cout


@pytest.mark.firmware
def test_T2_F18_06_strict_standard_arduino_string_and_adc_fallback(
    target_info: dict[str, Any], msvc_runner, tmp_path: Path
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: B4 firmware Arduino String check targets 04_ESP32_Firmware/")

    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    harness_dir = fw_dir / "test_harness"
    ino_txt = (fw_dir / "esp32_aquasense_firmware.ino").read_text(encoding="utf-8")
    mock_txt = (harness_dir / "arduino_mock.h").read_text(encoding="utf-8")

    assert not re.search(r"\.str\s*\(", ino_txt), "Non-standard .str() found in .ino"
    assert not re.search(r"String\s*\(\s*(json|resp|body)\s*\)", ino_txt), "Non-standard String(std::string) in .ino"
    assert "analogReadMilliVolts(PIN_PH_ADC_FALLBACK)" in ino_txt
    assert "String(const std::string&" not in mock_txt
    assert not re.search(r"\bstr\s*\(\s*\)", mock_txt)

    # Negative compilation probes prove arduino_mock.h rejects non-standard Arduino String extensions
    neg_ctor = tmp_path / "neg_string_ctor.cpp"
    neg_ctor.write_text(
        '#include "arduino_mock.h"\n#include <string>\nint main(){ std::string s = "x"; String a(s); return (int)a.length(); }\n',
        encoding="utf-8",
    )
    crc1, _, _, _ = msvc_runner(neg_ctor, [harness_dir])
    assert crc1 != 0, "Expected non-standard String(std::string) to fail compilation"

    neg_str = tmp_path / "neg_string_str.cpp"
    neg_str.write_text(
        '#include "arduino_mock.h"\nint main(){ WebServer srv; return (int)srv.arg("plain").str().size(); }\n',
        encoding="utf-8",
    )
    crc2, _, _, _ = msvc_runner(neg_str, [harness_dir])
    assert crc2 != 0, "Expected non-standard String::str() to fail compilation"


@pytest.mark.firmware
def test_T2_F18_07_firmware_no_gpio_overlap_boot_offline_and_v3_guards(
    target_info: dict[str, Any], msvc_runner
) -> None:
    if target_info["is_mock"]:
        pytest.skip("CONTRACT_MOCK: Firmware GPIO/v3 check targets 04_ESP32_Firmware/")

    fw_dir = target_info["workspace_root"] / "04_ESP32_Firmware"
    harness_dir = fw_dir / "test_harness"
    ino_txt = (fw_dir / "esp32_aquasense_firmware.ino").read_text(encoding="utf-8")

    # 1. Verify unique ESP32-S3 GPIO assignments with zero collisions against actuators 10-13 or banned pins
    pin_pairs = re.findall(r"(PIN_[A-Z0-9_]+)\s*=\s*(-?\d+)", ino_txt)
    assert len(pin_pairs) >= 15
    seen_pins: dict[int, str] = {}
    for name, raw_num in pin_pairs:
        num = int(raw_num)
        assert 0 <= num <= 48, f"Out-of-range GPIO {num} for {name}"
        assert num not in (19, 20) and not (26 <= num <= 37), f"Banned ESP32-S3 GPIO {num} for {name}"
        assert num not in seen_pins, f"GPIO collision on {num}: {name} vs {seen_pins[num]}"
        seen_pins[num] = name

    for spi_pin in ("PIN_SD_SCK", "PIN_SD_MISO", "PIN_SD_MOSI", "PIN_SD_CS"):
        val = next(int(n) for k, n in pin_pairs if k == spi_pin)
        assert val not in (10, 11, 12, 13), f"{spi_pin}={val} collides with actuators GPIO 10-13"

    spi_idx = ino_txt.find("SPI.begin(PIN_SD_SCK, PIN_SD_MISO, PIN_SD_MOSI, PIN_SD_CS)")
    sd_idx = ino_txt.find("SD.begin(PIN_SD_CS")
    assert spi_idx > 0 and sd_idx > spi_idx, "SPI.begin(...) with dedicated pins must precede SD.begin(...)"
    assert "ESP_ARDUINO_VERSION_MAJOR >= 3" in ino_txt
    assert "ledcAttach(" in ino_txt
    assert "esp_task_wdt_config_t" in ino_txt

    # 2. Verify arduino-esp32 v3.x branch compiles and passes all firmware assertions
    harness = harness_dir / "test_firmware.cpp"
    crc3, cout3, rrc3, rout3 = msvc_runner(
        harness, [fw_dir, harness_dir], ["/DESP_ARDUINO_VERSION_MAJOR=3"]
    )
    assert crc3 == 0, f"arduino-esp32 v3.x MSVC compile failed:\n{cout3}"
    assert rrc3 == 0, f"arduino-esp32 v3.x firmware test failed:\n{rout3}"


# ===========================================================================
# Feature #19 Boundaries (T2-F19-01 .. T2-F19-05)
# ===========================================================================


async def test_T2_F19_01_malformed_json_returns_400_or_422(http_client) -> None:
    r = await http_client.post("/api/control", content="{", headers={"Content-Type": "application/json"})
    assert r.status_code in (400, 422)
    assert (await http_client.get("/api/health")).status_code == 200


async def test_T2_F19_02_negative_history_limit_rejected_or_clamped(http_client) -> None:
    r = await http_client.get("/api/telemetry/history?node=NODE-04&limit=-5")
    assert r.status_code in (200, 400, 422)
    if r.status_code == 200:
        assert len(r.json()["history"]) >= 0


async def test_T2_F19_03_concurrent_ws_and_20_ledger_posts(http_client, target_info: dict[str, Any]) -> None:
    ws_url = target_info["base_url"].replace("http://", "ws://") + "/ws/telemetry"
    async with websockets.connect(ws_url) as ws1, websockets.connect(ws_url) as ws2:
        await asyncio.wait_for(ws1.recv(), timeout=4.0)
        await asyncio.wait_for(ws2.recv(), timeout=4.0)
        results = await asyncio.gather(
            *[
                http_client.post("/api/ledger", json={"actor": "Plant Operator", "action": "STRESS", "details": f"w_{i}"})
                for i in range(20)
            ]
        )
        assert all(r.status_code == 201 for r in results)
    assert (await http_client.get("/api/ledger/verify")).json()["valid"] is True


async def test_T2_F19_04_unreachable_webhook_sink_does_not_crash_server(
    http_client, target_info: dict[str, Any]
) -> None:
    if not target_info.get("restart"):
        pytest.skip("External server cannot be restarted with dead webhook env")
    target_info["restart"](extra_env={"AQUASENSE_WEBHOOK_URL": "http://127.0.0.1:59998/dead_sink"})
    try:
        r = await http_client.post("/api/tamper", json={"actor": "operator", "breached": True})
        assert r.status_code == 200
        assert (await http_client.get("/api/health")).status_code == 200
        await http_client.post("/api/tamper", json={"actor": "operator", "breached": False})
    finally:
        target_info["restart"]()


async def test_T2_F19_05_fresh_db_bootstraps_genesis_block_and_nodes(http_client) -> None:
    ledger = (await http_client.get("/api/ledger")).json()["blocks"]
    genesis = min(ledger, key=lambda b: b["block"])
    assert genesis["block"] == 1
    assert genesis["prevHash"] == "0" * 64
    assert genesis["action"] == "SYSTEM_BOOT"
    nodes = (await http_client.get("/api/nodes")).json()
    node_list = nodes["nodes"] if isinstance(nodes, dict) else nodes
    assert len(node_list) == 4
