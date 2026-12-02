"""Comprehensive unit and integration tests for AquaSense Industrial SCADA v4.0 backend."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend.analytics import (
    compute_diagnostics,
    compute_plume_eta,
    compute_window_stats,
    compute_wqi,
    effective_warn_bounds,
    eval_state,
    evaluate_calibration,
    forecast_param,
    sub_score,
)
from backend.config import CALIBRATION_SPECS, PARAM_ORDER, PARAMS
from backend.simulator import TelemetryEngine
from backend.storage import Storage


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_file = tmp_path / "test_aquasense.db"
    monkeypatch.setenv("AQUASENSE_DB_PATH", str(db_file))
    monkeypatch.setenv("AQUASENSE_DISABLE_BG_LOOP", "1")
    monkeypatch.setenv("AQUASENSE_TICK_INTERVAL", "0.05")
    monkeypatch.setenv("AQUASENSE_WEBHOOK_URL", "/api/webhooks/sink")

    test_app = app_module.create_app()
    with TestClient(test_app) as c:
        yield c


# ----------------------------------------------------------------------
# 1. Analytics: 8% S1 Safe-Span, C^0 SubScore Continuity, WQI, DES, ETA
# ----------------------------------------------------------------------


class TestAnalyticsMath:
    def test_effective_warn_bounds_and_eval_state_8_pct(self) -> None:
        # ph: 6.5..8.5, margin = 0.08 * 2.0 = 0.16 -> S0 is [6.66, 8.34]
        assert effective_warn_bounds("ph") == (6.66, 8.34)
        assert eval_state("ph", 6.49) == 2
        assert eval_state("ph", 6.50) == 1
        assert eval_state("ph", 6.659) == 1
        assert eval_state("ph", 6.66) == 0
        assert eval_state("ph", 7.35) == 0
        assert eval_state("ph", 8.34) == 0
        assert eval_state("ph", 8.341) == 1
        assert eval_state("ph", 8.50) == 1
        assert eval_state("ph", 8.51) == 2

        # chl: 0.2..1.0, margin = 0.064 -> S0 is [0.264, 0.936]
        assert eval_state("chl", 0.19) == 2
        assert eval_state("chl", 0.20) == 1
        assert eval_state("chl", 0.263) == 1
        assert eval_state("chl", 0.264) == 0
        assert eval_state("chl", 0.936) == 0
        assert eval_state("chl", 0.937) == 1
        assert eval_state("chl", 1.00) == 1
        assert eval_state("chl", 1.01) == 2

        # Zero-floor bounds (tur, tds) must keep 0.0 as S0
        assert eval_state("tur", 0.0) == 0
        assert eval_state("tur", 1.0) == 0
        assert eval_state("tur", 1.01) == 1
        assert eval_state("tur", 5.0) == 1
        assert eval_state("tur", 5.01) == 2

        assert eval_state("tds", 0.0) == 0
        assert eval_state("tds", 500.0) == 0
        assert eval_state("tds", 501.0) == 1
        assert eval_state("tds", 2001.0) == 2

        # temp and flow lower 8% bands
        assert eval_state("temp", 10.0) == 1
        assert eval_state("temp", 11.6) == 0
        assert eval_state("flow", 15.0) == 1
        assert eval_state("flow", 53.8) == 0
        assert eval_state("flow", 14.9) == 2

    def test_sub_score_s1_75_parity_and_s2_monotonicity(self) -> None:
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        for k, p in PARAMS.items():
            warn_lo, warn_hi = effective_warn_bounds(k)
            if warn_lo > p.perm_lo:
                assert sub_score(k, warn_lo) == 100.0
                assert sub_score(k, warn_lo - 1e-4) == 75.0
            if p.perm_lo > 0.0:
                assert sub_score(k, p.perm_lo) == 75.0
                assert 0.0 <= sub_score(k, p.perm_lo - 1e-4) <= 60.0
                assert sub_score(k, 0.0) == 0.0
            if warn_hi < p.perm_hi:
                assert sub_score(k, warn_hi) == 100.0
                assert sub_score(k, warn_hi + 1e-4) == 75.0
            assert sub_score(k, p.perm_hi) == 75.0
            assert 0.0 <= sub_score(k, p.perm_hi + 1e-4) <= 60.0
            assert sub_score(k, p.perm_hi + max(1.0, p.perm_hi - p.perm_lo)) == 0.0

        # Exact Report §3.1 & test_tier2_boundaries.py parity checks:
        assert sub_score("ph", 6.66) == 100.0
        assert sub_score("ph", 6.65) == 75.0
        assert round(compute_wqi({**nominal, "ph": 6.65})) == 94
        assert round(compute_wqi({**nominal, "ph": 6.55, "tds": 600.0, "orp": 210.0, "temp": 32.0})) == 86
        assert round(compute_wqi({**nominal, "ph": 6.55, "tds": 600.0, "orp": 210.0, "temp": 32.0, "tur": 2.0})) == 81

    def test_nominal_wqi_and_exclusion(self) -> None:
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        assert compute_wqi(nominal) == 100.0
        faulty_ph = {**nominal, "ph": 5.0}
        assert compute_wqi(faulty_ph) < 100.0
        assert compute_wqi(faulty_ph, exclude_keys={"ph"}) == 100.0

    def test_holt_des_and_plume_eta(self) -> None:
        short = forecast_param("ph", [7.35, 7.36])
        assert short["slopePerMin"] == 0.0
        assert short["f30"] == 7.36

        # Rising turbidity trend
        rising = [0.5 + 0.05 * i for i in range(20)]
        fc = forecast_param("tur", rising)
        assert fc["slopePerMin"] > 0.0
        assert fc["f60"] > fc["f30"] > rising[-1]

        # Falling trend clamps >= 0
        falling = [5.0 - 0.4 * i for i in range(12)]
        fc_low = forecast_param("tur", falling)
        assert fc_low["f30"] >= 0.0
        assert fc_low["f60"] >= 0.0

        assert compute_plume_eta(3.0, 0.5) == 100
        assert compute_plume_eta(0.0, 0.0) == compute_plume_eta(1.0, 0.5)

    def test_diagnostics_biofouling_vs_contamination(self) -> None:
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        hist = [{**nominal, "ph": 7.42} for _ in range(12)]
        z_scores, variances = compute_window_stats(hist, {**nominal, "ph": 7.42})
        states = {k: 0 for k in PARAM_ORDER}
        diag = compute_diagnostics(len(hist) + 1, z_scores, variances, states)
        assert diag.ai_state == "SF"
        assert diag.flatline_key == "ph"
        assert diag.confidence == 94

        # Flow flatline must NOT trigger SF when other channels have normal variance
        hist_flow = [
            {k: PARAMS[k].base + (0.0 if k == "flow" else (i % 3 - 1) * PARAMS[k].noise) for k in PARAM_ORDER}
            for i in range(12)
        ]
        cur_flow = {k: PARAMS[k].base + (0.0 if k == "flow" else 0.5 * PARAMS[k].noise) for k in PARAM_ORDER}
        zf, vf = compute_window_stats(hist_flow, cur_flow)
        diag_flow = compute_diagnostics(len(hist_flow) + 1, zf, vf, states)
        assert diag_flow.ai_state == "S0"

    def test_prior_window_z_score_step_shift_and_delayed_flatline(self) -> None:
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        # 20 identical nominal samples followed by +0.30 pH step -> Z = (7.65 - 7.35) / 0.03 = 10.0
        hist_const = [dict(nominal) for _ in range(20)]
        z_scores, _ = compute_window_stats(hist_const, {**nominal, "ph": 7.65})
        assert z_scores["ph"] == pytest.approx(10.0, abs=1e-6)

        # 15 varied normal samples + 10 constant 7.42 pH samples -> N>=10 immediate SF flatline
        hist_varied = [
            {
                k: PARAMS[k].base + ((0.04 if i % 2 == 0 else -0.04) if k == "ph" else (i % 3 - 1) * PARAMS[k].noise)
                for k in PARAM_ORDER
            }
            for i in range(15)
        ]
        hist_flat = hist_varied + [
            {
                k: (7.42 if k == "ph" else PARAMS[k].base + (i % 3 - 1) * PARAMS[k].noise)
                for k in PARAM_ORDER
            }
            for i in range(9)
        ]
        zf, vf = compute_window_stats(hist_flat, {**nominal, "ph": 7.42})
        diag = compute_diagnostics(len(hist_flat) + 1, zf, vf, {k: 0 for k in PARAM_ORDER})
        assert vf["ph"] < 1e-7
        assert diag.ai_state == "SF"
        assert diag.flatline_key == "ph"


# ----------------------------------------------------------------------
# 2. Simulator & Fig. 4 Interlocks (SF Wiper, XV-101 Inhibit, Pause, Dry-Run)
# ----------------------------------------------------------------------


class TestSimulatorAndInterlocks:
    def test_sf_auto_wiper_and_xv101_inhibit_plus_genuine_trip(self) -> None:
        storage = Storage(":memory:")
        now = [100.0]
        engine = TelemetryEngine(storage=storage, clock=lambda: now[0])

        # (a) Flatline pH at an S2-critical value (6.20) for 10 ticks while others nominal with noise
        frame = {}
        for _ in range(10):
            frame = engine.tick(custom_values={"ph": 6.20})

        assert frame["ai"]["aiState"] == "SF"
        assert frame["ai"]["flatlineKey"] == "ph"
        assert frame["plc"]["wiperActive"] is True
        assert frame["plc"]["wiperRemainingSec"] == 5
        # Critical Fig. 4 Interlock: biofouled channel must NOT falsely trip XV-101!
        assert frame["plc"]["valveDiverted"] is False

        # (b) Advance clock to finish wiper, then keep ph flatlined at 7.42 while tur surges (genuine S2)
        now[0] += 5.1
        engine.refresh_wiper()
        for i in range(10):
            frame = engine.tick(custom_values={"ph": 7.42, "tur": 8.0 + 0.08 * (i % 3)})

        assert frame["ai"]["aiState"] == "SF"
        assert frame["ai"]["flatlineKey"] == "ph"
        assert frame["plc"]["wiperActive"] is True
        assert frame["plc"]["valveDiverted"] is True  # genuine tur S2 still trips XV-101!
        storage.close()

    def test_pause_independent_5s_wall_clock_wiper(self) -> None:
        storage = Storage(":memory:")
        now = [500.0]
        engine = TelemetryEngine(storage=storage, clock=lambda: now[0])
        engine.set_scenario("biofouling")
        engine.paused = True

        engine.start_wiper(actor="Plant Operator", reason="manual")
        f1 = engine.get_latest_frame()
        assert f1["plc"]["wiperActive"] is True
        assert f1["plc"]["wiperRemainingSec"] == 5

        now[0] += 2.2
        f2 = engine.get_latest_frame()
        assert f2["plc"]["wiperActive"] is True
        assert f2["plc"]["wiperRemainingSec"] == 3

        now[0] += 3.0
        f3 = engine.get_latest_frame()
        assert f3["plc"]["wiperActive"] is False
        assert f3["plc"]["wiperRemainingSec"] == 0
        assert engine._nodes[engine.active_node_id].scenario == "normal"

        _, blocks = storage.get_ledger(order="desc")
        assert any(b["action"] == "ACTUATOR_CLEAN" for b in blocks)
        storage.close()

    def test_dry_run_interlock_in_manual_override(self, client: TestClient) -> None:
        # Put flow < 15.0 m3/h
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        res = client.post(
            "/api/telemetry/tick",
            json={"customValues": {**nominal, "flow": 8.2}},
        )
        assert res.status_code == 200
        frame = res.json()["latest"]
        assert frame["plc"]["dryRunTripped"] is True
        assert frame["plc"]["dosingPct"] == 0
        assert frame["plc"]["blowerPct"] == 0

        # Switch to MANUAL OVERRIDE and try to force P-201=80, B-301=90
        ctrl = client.post(
            "/api/control",
            json={
                "actor": "operator",
                "mode": "MANUAL OVERRIDE",
                "dosingPct": 80,
                "blowerPct": 90,
            },
        )
        assert ctrl.status_code == 200
        plc = ctrl.json()["plc"]
        assert plc["mode"] == "MANUAL OVERRIDE"
        assert plc["dryRunTripped"] is True
        assert plc["dosingPct"] == 0
        assert plc["blowerPct"] == 0

    def test_manual_override_blocked_in_auto_scada_returns_409(
        self, client: TestClient
    ) -> None:
        res = client.post(
            "/api/control",
            json={"actor": "operator", "valveDiverted": True},
        )
        assert res.status_code == 409

    def test_node_isolated_history_and_120_cap(self, client: TestClient) -> None:
        nominal = {k: PARAMS[k].base for k in PARAM_ORDER}
        # Push 130 ticks on NODE-01 with massive turbidity spike
        for _ in range(3):
            res = client.post(
                "/api/telemetry/tick",
                json={
                    "nodeId": "NODE-01",
                    "count": 45,
                    "customValues": {**nominal, "tur": 12.5},
                },
            )
            assert res.status_code == 200

        h1 = client.get("/api/telemetry/history?node=NODE-01&limit=120")
        assert h1.status_code == 200
        assert h1.json()["count"] == 120

        # Switching to NODE-04 must NOT contain NODE-01 spikes
        sel = client.post("/api/nodes/NODE-04/select")
        assert sel.status_code == 200
        data4 = sel.json()
        assert data4["activeNode"] == "NODE-04"
        assert len(data4["history"]) == 20
        assert all(pt["tur"] < 2.0 for pt in data4["history"])
        assert data4["latest"]["ai"]["aiState"] == "S0"


# ----------------------------------------------------------------------
# 3. Persistence: Ledger (>60 blocks + tamper), Store-and-Forward, Calibration
# ----------------------------------------------------------------------


class TestLedgerOutageCalibration:
    def test_ledger_exceeds_50_blocks_and_detects_tamper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "ledger_test.db"
        monkeypatch.setenv("AQUASENSE_DB_PATH", str(db_file))
        monkeypatch.setenv("AQUASENSE_DISABLE_BG_LOOP", "1")
        test_app = app_module.create_app()

        with TestClient(test_app) as c:
            for i in range(65):
                r = c.post(
                    "/api/ledger",
                    json={
                        "actor": "auditor",
                        "action": "AUDIT_LOG",
                        "details": f"Compliance inspection checkpoint #{i + 1}",
                    },
                )
                assert r.status_code == 201

            ledger_res = c.get("/api/ledger")
            assert ledger_res.status_code == 200
            body = ledger_res.json()
            assert body["totalBlocks"] >= 66  # 1 boot + 65 appended
            assert len(body["blocks"]) == body["totalBlocks"]

            verify_ok = c.get("/api/ledger/verify")
            assert verify_ok.status_code == 200
            vjson = verify_ok.json()
            assert vjson["valid"] is True
            assert vjson["verifiedBlocks"] == vjson["totalBlocks"]

            # Directly tamper block #10 in SQLite
            conn = sqlite3.connect(str(db_file))
            conn.execute(
                "UPDATE audit_ledger SET details = 'TAMPERED_ENTRY' WHERE block = 10"
            )
            conn.commit()
            conn.close()

            verify_fail = c.get("/api/ledger/verify")
            assert verify_fail.status_code == 200
            fjson = verify_fail.json()
            assert fjson["valid"] is False
            assert fjson["brokenAtBlock"] == 10

    def test_store_and_forward_8_params_chronological_replay(
        self, client: TestClient
    ) -> None:
        # Drop WAN link
        out_off = client.post("/api/outage", json={"actor": "operator", "online": False})
        assert out_off.status_code == 200
        assert out_off.json()["online"] is False

        # Verify LWT OFFLINE across nodes & Sparkplug
        nodes = client.get("/api/nodes").json()["nodes"]
        assert all(n["lwtStatus"] == "OFFLINE" for n in nodes)
        sp = client.get("/api/protocols/sparkplug").json()
        assert sp["lwtStatus"] == "OFFLINE"

        # Generate 5 ticks while offline
        client.post("/api/telemetry/tick", json={"count": 5})

        # Inspect SQLite sd_queue via runtime storage to verify all 8 params stored
        rt = client.app.state.runtime  # type: ignore[attr-defined]
        queued = rt.storage.get_sd_queue()
        assert len(queued) == 5
        for pkt in queued:
            for k in PARAM_ORDER:
                assert k in pkt
            assert "wqi" in pkt
            assert "tamperSeal" in pkt

        # Restore WAN link
        out_on = client.post("/api/outage", json={"actor": "operator", "online": True})
        assert out_on.status_code == 200
        res = out_on.json()
        assert res["online"] is True
        assert res["replayed"] == 5
        assert res["sdQueueLen"] == 0
        assert res["capturePct"] == 100.0

        blocks = client.get("/api/ledger").json()["blocks"]
        assert any(b["action"] == "STORE_FORWARD_FLUSH" for b in blocks)

    @pytest.mark.parametrize("param", list(CALIBRATION_SPECS.keys()))
    def test_calibration_all_9_specs_and_2_fail_rule(
        self, client: TestClient, param: str
    ) -> None:
        # Confirm seeded
        records = client.get("/api/calibration").json()["records"]
        assert len(records) == 9
        assert any(r["key"] == param for r in records)

        # Force 2 consecutive failures + 1 passing check
        ref = 0.0 if param == "tur" else 10.0
        bad_meas = 500.0
        r1 = client.post(
            "/api/calibration",
            json={"actor": "auditor", "param": param, "tech": "A. Sharma", "ref": ref, "meas": bad_meas},
        )
        assert r1.status_code == 200
        assert r1.json()["outOfTolerance"] is True
        assert r1.json()["record"]["fails"] == 1
        assert r1.json()["record"]["status"] == "OUT OF TOLERANCE (1/2)"

        r2 = client.post(
            "/api/calibration",
            json={"actor": "auditor", "param": param, "tech": "A. Sharma", "ref": ref, "meas": bad_meas},
        )
        assert r2.status_code == 200
        assert r2.json()["record"]["fails"] == 2
        assert r2.json()["record"]["status"] == "MANDATORY RECALIBRATION"

        r3 = client.post(
            "/api/calibration",
            json={"actor": "operator", "param": param, "tech": "A. Sharma", "ref": ref, "meas": ref},
        )
        assert r3.status_code == 200
        assert r3.json()["outOfTolerance"] is False
        assert r3.json()["record"]["fails"] == 0
        expected_ok = "CERTIFIED" if param == "nabl" else "COMPLIANT"
        assert r3.json()["record"]["status"] == expected_ok

        # Direct function validation for NaN
        with pytest.raises(ValueError):
            evaluate_calibration(param, float("nan"), 1.0, 0)


# ----------------------------------------------------------------------
# 4. RBAC, Protocols, Webhooks, HTML Serving, Alerts, WebSocket
# ----------------------------------------------------------------------


class TestApiRbacProtocolsAndWs:
    def test_rbac_matrix_strict_403(self, client: TestClient) -> None:
        # Regulator blocked on ALL mutating POST routes
        regulator_calls = [
            ("/api/control", {"actor": "regulator", "triggerWiper": True}),
            ("/api/outage", {"actor": "regulator", "online": False}),
            ("/api/tamper", {"actor": "regulator", "breached": True}),
            ("/api/calibration", {"actor": "regulator", "param": "ph", "tech": "X", "ref": 7.0, "meas": 7.0}),
            ("/api/alerts", {"actor": "regulator", "level": "s2", "msg": "x"}),
            ("/api/alerts/ack", {"actor": "regulator", "alertId": "missing", "note": "x"}),
            ("/api/simulator/scenario", {"actor": "regulator", "scenario": "acidic"}),
            ("/api/simulator/reset", {"actor": "regulator"}),
            ("/api/ledger", {"actor": "regulator", "action": "TEST", "details": "x"}),
            ("/api/telemetry/pause", {"actor": "regulator", "paused": True}),
        ]
        for path, payload in regulator_calls:
            res = client.post(path, json=payload)
            assert res.status_code == 403, f"Expected 403 for regulator on {path}, got {res.status_code}"

        # Auditor allowed ONLY on calibration & ledger, 403 on all others
        for path, payload in [
            ("/api/control", {"actor": "auditor", "triggerWiper": True}),
            ("/api/outage", {"actor": "auditor", "online": False}),
            ("/api/tamper", {"actor": "auditor", "breached": True}),
            ("/api/alerts", {"actor": "auditor", "level": "s2", "msg": "x"}),
            ("/api/alerts/ack", {"actor": "auditor", "alertId": "missing", "note": "x"}),
            ("/api/simulator/scenario", {"actor": "auditor", "scenario": "acidic"}),
            ("/api/simulator/reset", {"actor": "auditor"}),
            ("/api/telemetry/pause", {"actor": "auditor", "paused": True}),
        ]:
            res = client.post(path, json=payload)
            assert res.status_code == 403, f"Expected 403 for auditor on {path}, got {res.status_code}"

        assert client.post(
            "/api/calibration",
            json={"actor": "auditor", "param": "ph", "tech": "NABL Lead", "ref": 7.0, "meas": 7.0},
        ).status_code == 200
        assert client.post(
            "/api/ledger",
            json={"actor": "auditor", "action": "AUDIT_NOTE", "details": "Verified"},
        ).status_code == 201

    def test_protocols_and_cors_data_endpoint(self, client: TestClient) -> None:
        data_res = client.get("/data")
        assert data_res.status_code == 200
        assert data_res.headers.get("access-control-allow-origin") == "*"
        frame = data_res.json()
        for k in PARAM_ORDER:
            assert k in frame
        assert "protocol" in frame

        cpcb = client.get("/api/protocols/cpcb").json()
        assert len(cpcb["parameters"]) == 8
        for expected_key in (
            "pH",
            "Temp_C",
            "Turbidity_NTU",
            "TDS_mgL",
            "DO_mgL",
            "ORP_mV",
            "FreeChlorine_mgL",
            "Flow_m3h",
        ):
            assert expected_key in cpcb["parameters"]

        sp = client.get("/api/protocols/sparkplug").json()
        metric_names = {m["name"] for m in sp["ddata"]["metrics"]}
        assert {
            "pH",
            "Temp_C",
            "Turbidity_NTU",
            "TDS_mgL",
            "DO_mgL",
            "ORP_mV",
            "FreeChlorine_mgL",
            "Flow_m3h",
        }.issubset(metric_names)
        assert sp["nbirth"]["topic"].endswith("/NBIRTH/ESP32S3_GN01")
        assert sp["ndeath"]["lwt"] is True

    def test_webhook_real_dispatch_and_alert_ack(self, client: TestClient) -> None:
        # Trigger tamper alarm -> creates alert & dispatches real HTTP POST to /api/webhooks/sink
        t_res = client.post("/api/tamper", json={"actor": "operator", "breached": True})
        assert t_res.status_code == 200
        assert t_res.json()["tamperSeal"] == "BREACHED"

        wh = client.get("/api/webhooks").json()
        assert wh["count"] >= 1
        assert wh["deliveries"][0]["eventType"] == "TAMPER_ALARM"
        assert wh["deliveries"][0]["statusCode"] == 200

        alerts = client.get("/api/alerts").json()["alerts"]
        assert len(alerts) >= 1
        alert_id = alerts[0]["id"]

        ack = client.post(
            "/api/alerts/ack",
            json={"actor": "operator", "alertId": alert_id, "note": "Door inspected & secured"},
        )
        assert ack.status_code == 200
        assert ack.json()["alert"]["ack"] is True
        assert ack.json()["alert"]["ackNote"] == "Door inspected & secured"

    def test_get_root_primary_and_fallbacks(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Prototype fallback (current workspace state while M3 is pending)
        r_default = client.get("/")
        assert r_default.status_code == 200
        assert "text/html" in r_default.headers["content-type"]
        assert r_default.headers.get("x-aquasense-html-source") in {
            "institutional",
            "prototype-fallback",
        }

        # Explicit institutional HTML override
        inst_html = tmp_path / "AquaSense_Institutional_Platform.html"
        inst_html.write_text("<html><body>Institutional Platform OK</body></html>", encoding="utf-8")
        monkeypatch.setattr(app_module, "PRIMARY_HTML_PATH", inst_html)
        r_inst = client.get("/")
        assert r_inst.status_code == 200
        assert r_inst.headers.get("x-aquasense-html-source") == "institutional"
        assert "Institutional Platform OK" in r_inst.text

        # Missing both -> minimal fallback HTML (never 500)
        monkeypatch.setattr(app_module, "PRIMARY_HTML_PATH", tmp_path / "missing1.html")
        monkeypatch.setattr(app_module, "FALLBACK_HTML_PATH", tmp_path / "missing2.html")
        r_min = client.get("/")
        assert r_min.status_code == 200
        assert r_min.headers.get("x-aquasense-html-source") == "minimal-fallback"
        assert "Backend Online" in r_min.text

    def test_websocket_streaming_and_commands(self, client: TestClient) -> None:
        with client.websocket_connect("/ws/telemetry?node=NODE-04") as ws:
            initial = ws.receive_json()
            assert initial["node"] == "NODE-04"
            assert "ph" in initial and "protocol" in initial

            # Ping/Pong
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

            # Periodic frame pushed after AQUASENSE_TICK_INTERVAL (0.05s)
            streamed = ws.receive_json()
            assert streamed["node"] == "NODE-04"

            # Non-operator control rejected with 403 error frame
            ws.send_json({"type": "control", "actor": "regulator", "triggerWiper": True})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == 403

            # Node switch via WS
            ws.send_json({"type": "select_node", "nodeId": "NODE-02"})
            switched = ws.receive_json()
            assert switched["node"] == "NODE-02"

    def test_scenarios_reset_memory_db_and_bg_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AQUASENSE_DB_PATH", ":memory:")
        monkeypatch.setenv("AQUASENSE_DISABLE_BG_LOOP", "0")
        monkeypatch.setenv("AQUASENSE_TICK_INTERVAL", "0.05")
        monkeypatch.setenv("AQUASENSE_WEBHOOK_URL", "/api/webhooks/sink")

        test_app = app_module.create_app()
        with TestClient(test_app) as c:
            h0 = c.get("/api/health").json()
            assert h0["dbReady"] is True
            assert h0["bgLoopEnabled"] is True
            gen0 = h0["totalGenerated"]

            # Wait briefly so background loop ticks at least once
            time.sleep(0.18)
            h1 = c.get("/api/health").json()
            assert h1["totalGenerated"] > gen0

            # Switch scenario to acidic and ramp
            sc = c.post(
                "/api/simulator/scenario",
                json={"actor": "operator", "scenario": "acidic", "nodeId": "NODE-04"},
            )
            assert sc.status_code == 200
            assert sc.json()["simT"] == 1.0

            ticked = c.post(
                "/api/telemetry/tick",
                json={"nodeId": "NODE-04", "count": 15},
            )
            assert ticked.status_code == 200
            assert ticked.json()["latest"]["ph"] < 6.5

            # Reset NODE-04 back to 20 nominal ticks
            rst = c.post(
                "/api/simulator/reset",
                json={"actor": "operator", "nodeId": "NODE-04"},
            )
            assert rst.status_code == 200
            assert rst.json()["historyLen"] == 20
            latest = c.get("/data?node=NODE-04").json()
            assert latest["states"]["ph"] == 0
            assert latest["wqi"] == 100


class TestM1RegressionHardening:
    def test_nan_inf_eval_state_is_s2_and_sub_score_zero(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf")):
            for k in PARAM_ORDER:
                assert eval_state(k, bad) == 2
                assert sub_score(k, bad) == 0.0

    def test_sf_biofouling_with_non_ph_tur_genuine_s2_diverts_xv101(self) -> None:
        for param, bad_val in [("tds", 2500.0), ("chl", 0.05), ("do", 2.0), ("orp", 100.0)]:
            storage = Storage(":memory:")
            now = [200.0]
            engine = TelemetryEngine(storage=storage, clock=lambda clk=now: clk[0])
            for _ in range(10):
                engine.tick(custom_values={"ph": 5.50})
            frame = engine.tick(custom_values={"ph": 5.50, param: bad_val})
            assert frame["ai"]["aiState"] == "SF"
            assert frame["states"][param] == 2
            assert frame["plc"]["valveDiverted"] is True
            storage.close()

    def test_negative_temp_and_orp_preserved_in_tick(self) -> None:
        storage = Storage(":memory:")
        engine = TelemetryEngine(storage=storage)
        frame = engine.tick(custom_values={"temp": -5.0, "orp": -150.0})
        assert frame["temp"] == -5.0
        assert frame["orp"] == -150.0
        assert frame["states"]["temp"] == 2
        assert frame["states"]["orp"] == 2
        storage.close()

    def test_ws_control_rejects_out_of_range_dosing_with_422(self, client: TestClient) -> None:
        with client.websocket_connect("/ws/telemetry?node=NODE-04") as ws:
            _ = ws.receive_json()
            ws.send_json({"type": "control", "actor": "operator", "mode": "MANUAL", "dosingPct": 150})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == 422

    def test_paused_wiper_bg_loop_logs_actuator_clean_without_polling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AQUASENSE_DB_PATH", ":memory:")
        monkeypatch.setenv("AQUASENSE_DISABLE_BG_LOOP", "0")
        monkeypatch.setenv("AQUASENSE_TICK_INTERVAL", "0.05")
        monkeypatch.setenv("AQUASENSE_WEBHOOK_URL", "/api/webhooks/sink")
        monkeypatch.setattr("backend.simulator.WIPER_DURATION_SEC", 0.15)

        test_app = app_module.create_app()
        with TestClient(test_app) as c:
            assert c.post("/api/telemetry/pause", json={"actor": "operator", "paused": True}).status_code == 200
            assert c.post("/api/control", json={"actor": "operator", "triggerWiper": True}).status_code == 200
            time.sleep(0.35)
            blocks = c.get("/api/ledger").json()["blocks"]
            assert any(b["action"] == "ACTUATOR_CLEAN" for b in blocks)

    def test_sd_queue_payload_json_snapshot_and_api_aliases(self, client: TestClient) -> None:
        # Mode aliases + transition MANUAL -> AUTO with valveDiverted=False
        r1 = client.post("/api/control", json={"actor": "operator", "mode": "MANUAL", "valveDiverted": True})
        assert r1.status_code == 200 and r1.json()["plc"]["mode"] == "MANUAL OVERRIDE"
        r2 = client.post("/api/control", json={"actor": "operator", "mode": "AUTO", "valveDiverted": False})
        assert r2.status_code == 200 and r2.json()["plc"]["mode"] == "AUTO SCADA"
        assert r2.json()["plc"]["valveDiverted"] is False

        # Outage sd_queue payload_json reflects queued count >= 1
        client.post("/api/outage", json={"actor": "operator", "online": False})
        client.post("/api/telemetry/tick", json={"count": 1})
        rt = client.app.state.runtime  # type: ignore[attr-defined]
        flushed = rt.storage.flush_sd_queue()
        assert len(flushed) == 1
        assert flushed[0]["payload"]["link"]["sdQueueLen"] >= 1
        client.post("/api/outage", json={"actor": "operator", "online": True})

        # Verify checkedBlocks, nodeIndex, health bgLoopEnabled, and flexible webhook sink
        assert client.get("/api/health").json()["bgLoopEnabled"] is False
        v = client.get("/api/ledger/verify").json()
        assert v["checkedBlocks"] == v["verifiedBlocks"] == v["totalBlocks"]
        sel = client.post("/api/nodes/NODE-02/select").json()
        assert sel["nodeIndex"] == 1
        wsink = client.post("/api/webhooks/sink", json={"event": "TEST_PROBE", "severity": "s2"})
        assert wsink.status_code == 200 and wsink.json()["statusCode"] == 200

        # Exact IEEE-754 calibration boundary: |7.20 - 7.00| == 0.20000000000000018 must stay COMPLIANT
        out_ok, fails_ok, st_ok = evaluate_calibration("ph", 7.00, 7.20, 0)
        assert out_ok is False and fails_ok == 0 and st_ok == "COMPLIANT"
        out_bad, fails_bad, st_bad = evaluate_calibration("ph", 7.00, 7.21, 0)
        assert out_bad is True and fails_bad == 1 and st_bad == "OUT OF TOLERANCE (1/2)"

    def test_nan_inf_none_tick_persists_safely_and_returns_valid_json(self, client: TestClient) -> None:
        # Direct TelemetryEngine NaN/Inf tick while WAN offline -> no IntegrityError
        storage = Storage(":memory:")
        engine = TelemetryEngine(storage=storage)
        engine.set_outage("Plant Operator", online=False)
        frame = engine.tick(custom_values={"ph": float("nan"), "orp": float("inf")})
        assert frame["ph"] is None
        assert frame["orp"] is None
        assert frame["states"]["ph"] == 2
        assert frame["states"]["orp"] == 2
        assert frame["protocol"]["cpcb"]["parameters"]["pH"] is None
        assert engine.get_latest_frame()["ph"] is None
        flushed = storage.flush_sd_queue()
        assert len(flushed) == 1 and flushed[0]["ph"] is None
        storage.close()

        # API /api/telemetry/tick with JSON null channel
        r = client.post(
            "/api/telemetry/tick",
            json={"customValues": {"orp": None}},
        )
        assert r.status_code == 200
        body = r.json()["latest"]
        assert body["orp"] is None
        assert body["states"]["orp"] == 2
        assert client.get("/data").status_code == 200
        assert client.get("/api/telemetry/history?limit=5").status_code == 200
        assert client.get("/api/protocols/cpcb").status_code == 200
        assert client.get("/api/protocols/sparkplug").status_code == 200

    def test_alert_create_idempotent_ack_and_dry_run_control_event(self, client: TestClient) -> None:
        # POST /api/alerts validation & idempotent creation
        bad_lvl = client.post(
            "/api/alerts",
            json={"actor": "operator", "level": "s9", "msg": "bad"},
        )
        assert bad_lvl.status_code == 422

        c1 = client.post(
            "/api/alerts",
            json={"actor": "operator", "id": "ui-test-1", "nodeId": "NODE-04", "level": "s2", "msg": "pH breach"},
        )
        assert c1.status_code == 201
        assert c1.json()["alert"]["id"] == "ui-test-1"

        # Duplicate ID is idempotent rather than 500
        c2 = client.post(
            "/api/alerts",
            json={"actor": "operator", "id": "ui-test-1", "nodeId": "NODE-04", "level": "s2", "msg": "pH breach"},
        )
        assert c2.status_code == 201

        ack = client.post(
            "/api/alerts/ack",
            json={"actor": "operator", "alertId": "ui-test-1", "note": ""},
        )
        assert ack.status_code == 200
        assert ack.json()["alert"]["ack"] is True
        assert ack.json()["alert"]["ackNote"] == "Verified on SCADA"

        # Dry-run control transition creates alert + webhook + ledger
        ctrl = client.post(
            "/api/control",
            json={"actor": "operator", "dryRunActive": True},
        )
        assert ctrl.status_code == 200
        assert ctrl.json()["plc"]["dryRunTripped"] is True
        alerts = client.get("/api/alerts").json()["alerts"]
        assert any("DRY-RUN" in a["msg"] for a in alerts)
        wh = client.get("/api/webhooks").json()["deliveries"]
        assert any(d["eventType"] == "DRY_RUN_INTERLOCK" for d in wh)

        # Clearing simulated dryRunActive=False after a tick must immediately clear dryRunTripped even while paused
        assert client.post("/api/telemetry/pause", json={"actor": "operator", "paused": True}).status_code == 200
        assert client.post("/api/telemetry/tick", json={"nodeId": "NODE-04", "count": 1}).status_code == 200
        clr = client.post("/api/control", json={"actor": "operator", "dryRunActive": False})
        assert clr.status_code == 200
        clr_plc = clr.json()["plc"]
        assert clr_plc["dryRunTripped"] is False
        assert clr_plc["dosingPct"] >= 10
        assert clr_plc["blowerPct"] >= 25
        assert clr_plc["valveDiverted"] is False

    def test_sf_recovers_immediately_after_25_flatline_ticks(self) -> None:
        storage = Storage(":memory:")
        now = [300.0]
        engine = TelemetryEngine(storage=storage, clock=lambda: now[0])
        for _ in range(25):
            f_flat = engine.tick(custom_values={"ph": 7.42})
        assert f_flat["ai"]["aiState"] == "SF"
        assert f_flat["plc"]["wiperActive"] is True
        now[0] += 5.5
        engine.refresh_wiper()
        f_rec = engine.tick(custom_values={"ph": 7.35})
        assert f_rec["ai"]["aiState"] == "S0"
        assert f_rec["plc"]["wiperActive"] is False
        assert f_rec["variances"]["ph"] > 1e-7
        storage.close()


