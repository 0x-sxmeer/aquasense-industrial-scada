"""Isolated contract-aligned FastAPI + WebSocket + Web SCADA HTML server.

Strictly used ONLY when `--contract-mock` (or `AQUASENSE_CONTRACT_MOCK=1`) is explicitly
specified to self-test the `e2e_tests/` harness prior to M1/M3 delivery.
Implements `PROJECT.md § 5.1–5.2` and `e2e_test_matrix.md § 1–2`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# § 5.1 Shared Mathematical & State-Machine Contract
# ---------------------------------------------------------------------------

PARAMS: dict[str, dict[str, Any]] = {
    "ph":   {"n": "pH",            "u": "",     "accLo": 6.5, "accHi": 8.5, "permLo": 6.5, "permHi": 8.5, "d": 2, "w": 0.25, "base": 7.35, "noise": 0.03, "dual": "Acc: 6.5–8.5 | No relax"},
    "temp": {"n": "Temperature",   "u": "°C",   "accLo": 10.0,"accHi": 30.0,"permLo": 10.0,"permHi": 35.0,"d": 1, "w": 0.10, "base": 24.5, "noise": 0.12, "dual": "Safe: 10–30 | CPCB ±1°C"},
    "tur":  {"n": "Turbidity",     "u": "NTU",  "accLo": 0.0, "accHi": 1.0, "permLo": 0.0, "permHi": 5.0, "d": 2, "w": 0.20, "base": 0.85, "noise": 0.06, "dual": "Acc: ≤1 | Perm: ≤5"},
    "tds":  {"n": "TDS",           "u": "mg/L", "accLo": 0.0, "accHi": 500.0,"permLo": 0.0, "permHi": 2000.0,"d": 0,"w": 0.15, "base": 295.0,"noise": 4.0,  "dual": "Acc: ≤500 | Perm: ≤2000"},
    "do":   {"n": "Dissolved O₂",  "u": "mg/L", "accLo": 5.0, "accHi": 14.0,"permLo": 4.0, "permHi": 14.0,"d": 2, "w": 0.12, "base": 6.80, "noise": 0.08, "dual": "Safe: ≥5.0 | Min: 4.0"},
    "orp":  {"n": "ORP",           "u": "mV",   "accLo": 250.0,"accHi": 650.0,"permLo": 200.0,"permHi": 750.0,"d": 0,"w": 0.06, "base": 390.0,"noise": 4.0,  "dual": "Safe: 250–650 mV"},
    "chl":  {"n": "Free Chlorine", "u": "mg/L", "accLo": 0.2, "accHi": 1.0, "permLo": 0.2, "permHi": 1.0, "d": 2, "w": 0.07, "base": 0.48, "noise": 0.02, "dual": "BIS: 0.2–1.0 mg/L"},
    "flow": {"n": "Flow Rate",     "u": "m³/h", "accLo": 15.0,"accHi": 500.0,"permLo": 15.0,"permHi": 800.0,"d": 1, "w": 0.05, "base": 84.0, "noise": 1.2,  "dual": "Dry-Run Min: 15 m³/h"},
}

PLANT_NODES: list[dict[str, Any]] = [
    {"id": "NODE-01", "name": "Raw Intake [Hindon Canal]", "stage": "Inlet Screen",  "offset": {"ph": -0.25, "tur": 2.1, "tds": 110, "do": -1.2, "chl": -0.40, "orp": -85, "flow": 6}},
    {"id": "NODE-02", "name": "Aeration Basin",            "stage": "Biological",    "offset": {"ph": -0.10, "tur": 1.2, "tds": 65,  "do": 0.9,  "chl": -0.35, "orp": -20, "flow": 2}},
    {"id": "NODE-03", "name": "Clarifier Tank",            "stage": "Sedimentation", "offset": {"ph": -0.04, "tur": 0.3, "tds": 20,  "do": 0.2,  "chl": -0.15, "orp": 15,  "flow": 0}},
    {"id": "NODE-04", "name": "Treated Outlet / OCEMS",    "stage": "Final Outfall", "offset": {"ph": 0.0,   "tur": 0.0, "tds": 0.0, "do": 0.0,  "chl": 0.0,   "orp": 0.0, "flow": 0}},
]

SIM_SCENARIOS: dict[str, dict[str, Any]] = {
    "normal":     {"name": "Normal Plant Operation",               "e": {}},
    "acidic":     {"name": "Acidic Industrial Effluent Discharge", "e": {"ph": -2.1, "tur": 5.8, "tds": 640, "do": -2.4, "orp": -190, "chl": -0.35}},
    "monsoon":    {"name": "Monsoon Heavy Runoff",                 "e": {"ph": -0.45, "tur": 11.5, "tds": -60, "do": -0.8, "flow": 140}},
    "sewage":     {"name": "High-TDS Sewage Surge",                "e": {"ph": -0.7, "tur": 7.2, "tds": 1850, "do": -3.2, "orp": -210, "chl": -0.42}},
    "biofouling": {"name": "Probe Biofouling / pH Flatline Fault", "e": {"_flatline": "ph"}},
}

DEFAULT_CALIBRATION: list[tuple[str, str, str, str, str, int, str, str]] = [
    ("ph",   "pH Probe",        "Fortnightly", "±0.20",    "2026-11-24", 0, "COMPLIANT", ""),
    ("temp", "Temperature",     "Fortnightly", "±1.0°C",   "2026-11-24", 0, "COMPLIANT", ""),
    ("tur",  "Turbidity / TSS", "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("tds",  "TDS / Cond.",     "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("do",   "Dissolved O₂",    "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("orp",  "ORP Probe",       "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("chl",  "Free Chlorine",   "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("flow", "Flow Meter",      "Monthly",     "±20%",     "2026-11-12", 0, "COMPLIANT", ""),
    ("nabl", "Annual NABL Lab", "Annual",      "ISO 17025","2026-04-18", 0, "CERTIFIED", "NABL-ISO17025-2026-01"),
]


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def eval_state(k: str, v: float) -> int:
    p = PARAMS[k]
    if v < p["permLo"] or v > p["permHi"]:
        return 2
    if v < p["accLo"] or v > p["accHi"]:
        return 1
    margin = round(0.08 * (p["accHi"] - p["accLo"]), 6)
    rv = round(v, 6)
    if p["accLo"] == p["permLo"] and p["accLo"] > 0 and rv < round(p["accLo"] + margin, 6):
        return 1
    if p["accHi"] == p["permHi"] and rv > round(p["accHi"] - margin, 6):
        return 1
    return 0


def sub_score(k: str, v: float) -> float:
    p = PARAMS[k]
    s = eval_state(k, v)
    if s == 0:
        return 100.0
    if s == 1:
        return 75.0
    span = max(1.0, p["permHi"] - p["permLo"])
    dev = (v - p["permHi"]) if v > p["permHi"] else (p["permLo"] - v)
    return max(0.0, 60.0 * (1.0 - min(1.0, dev / (span * 0.5))))


def compute_wqi(vals: dict[str, float]) -> float:
    total = sum(PARAMS[k]["w"] * sub_score(k, vals[k]) for k in PARAMS)
    return max(0.0, min(100.0, total))


def holt_des(vals: list[float]) -> dict[str, float]:
    if len(vals) < 4:
        last = vals[-1] if vals else 0.0
        return {"slopePerMin": 0.0, "f30": max(0.0, last), "f60": max(0.0, last)}
    level = vals[0]
    trend = vals[1] - vals[0]
    alpha, beta = 0.35, 0.15
    for v in vals[1:]:
        prev_l = level
        level = alpha * v + (1.0 - alpha) * (level + trend)
        trend = beta * (level - prev_l) + (1.0 - beta) * trend
    slope_per_min = trend * 0.6
    return {
        "slopePerMin": slope_per_min,
        "f30": max(0.0, level + slope_per_min * 30.0),
        "f60": max(0.0, level + slope_per_min * 60.0),
    }


def sha256_block(block: int, ts: str, actor: str, action: str, details: str, prev_hash: str) -> str:
    payload = f"{block}|{ts}|{actor}|{action}|{details}|{prev_hash}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Stateful Contract Engine + SQLite Persistence
# ---------------------------------------------------------------------------


class ContractState:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.start_time = time.monotonic()
        self.active_node_idx = 3  # NODE-04
        self.mode = "AUTO"  # AUTO | MANUAL
        self.valve_diverted = False
        self.dosing_pct = 20
        self.blower_pct = 45
        self.dry_run_tripped = False
        self.wiper_deadline = 0.0
        self.wdt_beat = 1
        self.wan_online = True
        self.total_generated = 180
        self.total_delivered = 180
        self.tamper_breached = False

        self.node_states: list[dict[str, Any]] = [
            {
                "id": n["id"],
                "name": n["name"],
                "stage": n["stage"],
                "offset": n["offset"],
                "scenario": "normal",
                "sim_f": 0.0,
                "sim_t": 0.0,
                "history": [],
                "last_states": {},
            }
            for n in PLANT_NODES
        ]
        self.ws_clients: set[WebSocket] = set()
        self.self_port: int | None = None
        self._init_db()
        for idx in range(4):
            self._seed_node_history(idx, 20)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger (
                    block INTEGER PRIMARY KEY,
                    ts TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    hash TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calibration (
                    key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    sched TEXT NOT NULL,
                    max_dev TEXT NOT NULL,
                    last_check TEXT NOT NULL,
                    fails INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    cert_id TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    msg TEXT NOT NULL,
                    ack INTEGER NOT NULL,
                    ack_by TEXT NOT NULL,
                    note TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS webhooks (
                    id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    target TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sd_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            cnt = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            if cnt == 0:
                ts = utc_iso()
                prev = "0" * 64
                h = sha256_block(1, ts, "Plant Operator", "SYSTEM_BOOT", "AquaSense Industrial SCADA v4.0 initialized", prev)
                conn.execute(
                    "INSERT INTO ledger (block, ts, actor, action, details, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (1, ts, "Plant Operator", "SYSTEM_BOOT", "AquaSense Industrial SCADA v4.0 initialized", prev, h),
                )
            cal_cnt = conn.execute("SELECT COUNT(*) FROM calibration").fetchone()[0]
            if cal_cnt == 0:
                conn.executemany(
                    "INSERT INTO calibration (key, name, sched, max_dev, last_check, fails, status, cert_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    DEFAULT_CALIBRATION,
                )
            conn.commit()

    def append_ledger(self, actor: str, action: str, details: str) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT block, hash FROM ledger ORDER BY block DESC LIMIT 1").fetchone()
            if row:
                block = int(row["block"]) + 1
                prev_hash = str(row["hash"])
            else:
                block = 1
                prev_hash = "0" * 64
            ts = utc_iso()
            h = sha256_block(block, ts, actor, action, details, prev_hash)
            conn.execute(
                "INSERT INTO ledger (block, ts, actor, action, details, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (block, ts, actor, action, details, prev_hash, h),
            )
            conn.commit()
            return {"block": block, "ts": ts, "actor": actor, "action": action, "details": details, "prevHash": prev_hash, "hash": h}

    def get_ledger(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT block, ts, actor, action, details, prev_hash, hash FROM ledger ORDER BY block DESC").fetchall()
            return [
                {
                    "block": r["block"],
                    "ts": r["ts"],
                    "actor": r["actor"],
                    "action": r["action"],
                    "details": r["details"],
                    "prevHash": r["prev_hash"],
                    "hash": r["hash"],
                }
                for r in rows
            ]

    def verify_ledger(self) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT block, ts, actor, action, details, prev_hash, hash FROM ledger ORDER BY block ASC").fetchall()
            expected_prev = "0" * 64
            for idx, r in enumerate(rows):
                expected_block = idx + 1
                if r["block"] != expected_block or r["prev_hash"] != expected_prev:
                    return {"valid": False, "checkedBlocks": idx, "totalBlocks": len(rows), "failedBlock": r["block"]}
                calc = sha256_block(r["block"], r["ts"], r["actor"], r["action"], r["details"], expected_prev)
                if calc != r["hash"]:
                    return {"valid": False, "checkedBlocks": idx, "totalBlocks": len(rows), "failedBlock": r["block"]}
                expected_prev = r["hash"]
            return {"valid": True, "checkedBlocks": len(rows), "totalBlocks": len(rows)}

    def create_alert(self, level: str, msg: str) -> dict[str, Any]:
        aid = str(uuid.uuid4())[:12]
        ts = utc_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO alerts (id, ts, level, msg, ack, ack_by, note) VALUES (?, ?, ?, ?, 0, '', '')",
                (aid, ts, level, msg),
            )
            conn.commit()
        return {"id": aid, "ts": ts, "level": level, "msg": msg, "ack": False, "ackBy": "", "note": ""}

    def record_webhook(self, status_code: int, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        wid = str(uuid.uuid4())[:12]
        ts = utc_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO webhooks (id, received_at, status_code, target, payload) VALUES (?, ?, ?, ?, ?)",
                (wid, ts, status_code, target, json.dumps(payload)),
            )
            conn.commit()
        return {"id": wid, "receivedAt": ts, "statusCode": status_code, "target": target, "payload": payload}

    def _seed_node_history(self, node_idx: int, count: int) -> None:
        ns = self.node_states[node_idx]
        ns["history"] = []
        ns["last_states"] = {}
        ns["sim_f"] = 0.0
        for _ in range(count):
            self.tick_node(node_idx, silent=True)

    def wiper_remaining(self) -> int:
        rem = self.wiper_deadline - time.monotonic()
        return max(0, int(math.ceil(rem))) if rem > 0 else 0

    def tick_node(self, node_idx: int, silent: bool = False) -> dict[str, Any]:
        ns = self.node_states[node_idx]
        scen = SIM_SCENARIOS[ns["scenario"]]
        eff = scen["e"]
        ns["sim_f"] += max(-1 / 14, min(1 / 14, ns["sim_t"] - ns["sim_f"]))

        vals: dict[str, float] = {}
        z_scores: dict[str, float] = {}
        variances: dict[str, float] = {}
        states: dict[str, int] = {}

        hist = ns["history"]
        for k, p in PARAMS.items():
            if eff.get("_flatline") == k and len(hist) > 2:
                v = 7.4200
            else:
                v = p["base"] + ns["offset"].get(k, 0.0) + eff.get(k, 0.0) * ns["sim_f"] + (random.random() + random.random() - 1.0) * p["noise"] * 1.6
            if k == "flow" and self.dry_run_tripped:
                v = 8.2
            v = max(0.0, v)
            vals[k] = round(v, p["d"] + 2)

            win = [r[k] for r in hist[-20:]]
            var = p["noise"] ** 2
            z = 0.0
            if len(win) >= 8:
                mean = sum(win) / len(win)
                var = sum((x - mean) ** 2 for x in win) / len(win)
                z = (v - mean) / max(math.sqrt(var), p["noise"])
            z_scores[k] = round(z, 3)
            variances[k] = var
            s = eval_state(k, v)
            states[k] = s
            prev = ns["last_states"].get(k, 0)
            if not silent:
                if s > prev:
                    self.create_alert("s2" if s == 2 else "s1", f"{p['n']} {'CRITICAL BREACH' if s == 2 else 'Permissible Band Warning'} at {v:.{p['d']}f} [{ns['id']}]")
                elif s == 0 and prev > 0:
                    self.create_alert("s0", f"{p['n']} recovered to BIS Acceptable range")
            ns["last_states"][k] = s

        wqi = compute_wqi(vals)
        flatline_param = None
        sum_sq = 0.0
        breached_non_flat = 0
        for k in PARAMS:
            sum_sq += z_scores[k] ** 2
            is_flat = len(hist) >= 9 and variances[k] < 1e-7 and k != "flow"
            if is_flat:
                flatline_param = PARAMS[k]["n"]
            elif abs(z_scores[k]) > 2.5 or states[k] == 2:
                breached_non_flat += 1
        dm = round(math.sqrt(sum_sq / 8.0), 3)

        if flatline_param and breached_non_flat == 0:
            diag = f"Sensor Biofouling / {flatline_param} Flatline Fault"
            conf = 94
            if self.wiper_remaining() == 0:
                self.wiper_deadline = time.monotonic() + 5.0
        elif breached_non_flat >= 2 or dm > 2.2:
            diag = "Correlated Contamination Event"
            conf = min(99, round(82 + dm * 5))
        else:
            diag = "Nominal Process"
            conf = 96

        ts = utc_iso()
        entry = {
            "ts": ts,
            **vals,
            "q": round(wqi, 2),
            "wqi": round(wqi),
            "states": states,
            "zScores": z_scores,
            "variances": variances,
        }
        hist.append(entry)
        if len(hist) > 120:
            hist.pop(0)

        if node_idx == self.active_node_idx:
            self.wdt_beat += 1
            if not silent:
                self.total_generated += 1
                if not self.wan_online:
                    with self._lock, self._conn() as conn:
                        conn.execute(
                            "INSERT INTO sd_queue (node_id, ts, payload) VALUES (?, ?, ?)",
                            (ns["id"], ts, json.dumps({k: vals[k] for k in PARAMS} | {"ts": ts})),
                        )
                        conn.commit()
                else:
                    self.total_delivered += 1

            if self.mode == "AUTO":
                flow_low = vals["flow"] < 15.0
                if flow_low:
                    self.dry_run_tripped = True
                # SF biofouling inhibits false valve diversion unless non-biofouled S2 breach occurs
                non_flat_s2 = any(states[k] == 2 and PARAMS[k]["n"] != flatline_param for k in PARAMS)
                self.valve_diverted = bool(non_flat_s2 or (wqi < 60 and not flatline_param))
                self.dosing_pct = 0 if flow_low else min(100, max(10, round(15 + vals["tur"] * 12)))
                self.blower_pct = 0 if flow_low else min(100, max(25, round(85 if vals["do"] < 5.5 else 45)))
        return entry

    def sd_queue_len(self) -> int:
        with self._lock, self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM sd_queue").fetchone()[0])

    def capture_pct(self) -> float:
        return round((self.total_delivered / max(1, self.total_generated)) * 100.0, 1)

    def build_protocols(self, node_idx: int, latest: dict[str, Any]) -> dict[str, Any]:
        ns = self.node_states[node_idx]
        cpcb = {
            "stationId": "UP_GN_AQUASENSE_01",
            "node": ns["id"],
            "timestamp": latest["ts"],
            "parameters": {
                "pH": round(latest["ph"], 2),
                "Temp_C": round(latest["temp"], 1),
                "Turbidity_NTU": round(latest["tur"], 2),
                "TDS_mgL": round(latest["tds"]),
                "DO_mgL": round(latest["do"], 2),
                "ORP_mV": round(latest["orp"]),
                "FreeChlorine_mgL": round(latest["chl"], 2),
                "Flow_m3h": round(latest["flow"], 1),
            },
            "tamperSeal": "BREACHED" if self.tamper_breached else "INTACT",
            "wqi": round(latest["q"]),
        }
        sparkplug = {
            "topic": f"spBv1.0/AquaSense_UP/{'NDEATH' if not self.wan_online else 'DDATA'}/ESP32S3_GN01/MODBUS_01",
            "timestamp": int(time.time() * 1000),
            "seq": self.wdt_beat % 256,
            "lwtStatus": "ONLINE" if self.wan_online else "OFFLINE",
            "metrics": [
                {"name": "pH", "dataType": "Float", "value": round(latest["ph"], 2)},
                {"name": "Temp_C", "dataType": "Float", "value": round(latest["temp"], 1)},
                {"name": "Turbidity_NTU", "dataType": "Float", "value": round(latest["tur"], 2)},
                {"name": "TDS_mgL", "dataType": "Int32", "value": round(latest["tds"])},
                {"name": "DO_mgL", "dataType": "Float", "value": round(latest["do"], 2)},
                {"name": "ORP_mV", "dataType": "Int32", "value": round(latest["orp"])},
                {"name": "FreeChlorine_mgL", "dataType": "Float", "value": round(latest["chl"], 2)},
                {"name": "Flow_m3h", "dataType": "Float", "value": round(latest["flow"], 1)},
                {"name": "Valve_Diverted", "dataType": "Boolean", "value": self.valve_diverted},
            ],
        }
        return {"cpcb": cpcb, "sparkplug": sparkplug}

    def build_data_payload(self, node_idx: int | None = None) -> dict[str, Any]:
        idx = self.active_node_idx if node_idx is None else node_idx
        ns = self.node_states[idx]
        latest = ns["history"][-1]
        flatline_param = None
        sum_sq = 0.0
        breached = 0
        for k in PARAMS:
            z = latest["zScores"][k]
            sum_sq += z * z
            if len(ns["history"]) >= 10 and latest["variances"][k] < 1e-7 and k != "flow":
                flatline_param = PARAMS[k]["n"]
            elif abs(z) > 2.5 or latest["states"][k] == 2:
                breached += 1
        dm = round(math.sqrt(sum_sq / 8.0), 3)
        if flatline_param and breached == 0:
            diag, conf = f"Sensor Biofouling / {flatline_param} Flatline Fault", 94
        elif breached >= 2 or dm > 2.2:
            diag, conf = "Correlated Contamination Event", min(99, round(82 + dm * 5))
        else:
            diag, conf = "Nominal Process", 96

        rem = self.wiper_remaining()
        return {
            "stationId": "UP_GN_AQUASENSE_01",
            "node": ns["id"],
            "nodeIndex": idx,
            "ts": latest["ts"],
            **{k: latest[k] for k in PARAMS},
            "q": latest["q"],
            "wqi": latest["wqi"],
            "states": latest["states"],
            "ai": {
                "diagnosis": diag,
                "confidence": conf,
                "dm": dm,
                "flatlineParam": flatline_param,
                "zScores": latest["zScores"],
            },
            "plc": {
                "mode": self.mode,
                "valveDiverted": self.valve_diverted,
                "dosingPct": self.dosing_pct,
                "blowerPct": self.blower_pct,
                "wiperActive": rem > 0,
                "wiperRemainingSec": rem,
                "dryRunTripped": self.dry_run_tripped,
                "wdtBeat": self.wdt_beat,
            },
            "link": {
                "online": self.wan_online,
                "sdQueueLen": self.sd_queue_len(),
                "capturePct": self.capture_pct(),
                "totalGenerated": self.total_generated,
                "totalDelivered": self.total_delivered,
            },
            "tamperSeal": "BREACHED" if self.tamper_breached else "INTACT",
            "protocol": self.build_protocols(idx, latest),
        }


# ---------------------------------------------------------------------------
# FastAPI App & Routes
# ---------------------------------------------------------------------------


class ScenarioReq(BaseModel):
    scenario: str
    nodeId: str | None = None
    actor: str = "operator"


class ResetReq(BaseModel):
    nodeId: str | None = None
    actor: str = "operator"


class ControlReq(BaseModel):
    actor: str = "operator"
    mode: str | None = None
    valveDiverted: bool | None = None
    dosingPct: int | None = Field(default=None, ge=0, le=100)
    blowerPct: int | None = Field(default=None, ge=0, le=100)
    triggerWiper: bool | None = None
    dryRunTest: bool | None = None


class OutageReq(BaseModel):
    actor: str = "operator"
    online: bool


class TamperReq(BaseModel):
    actor: str = "operator"
    breached: bool


class CalibrationReq(BaseModel):
    actor: str = "operator"
    param: str
    tech: str
    ref: float
    meas: float
    certId: str = ""


class AckReq(BaseModel):
    actor: str = "operator"
    alertId: str
    note: str = "Verified on SCADA"


class LedgerReq(BaseModel):
    actor: str
    action: str
    details: str


def create_app(db_path: str | None = None) -> FastAPI:
    resolved_db = db_path or os.environ.get("AQUASENSE_DB_PATH") or os.path.join(tempfile.gettempdir(), "aquasense_contract_mock.db")
    state = ContractState(resolved_db)

    async def dispatch_webhook(payload: dict[str, Any]) -> None:
        target = os.environ.get("AQUASENSE_WEBHOOK_URL")
        if not target:
            port = state.self_port
            if port:
                target = f"http://127.0.0.1:{port}/api/webhooks/sink"
            else:
                state.record_webhook(200, "local://sink", payload)
                return
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.post(target, json=payload)
                state.record_webhook(r.status_code, target, payload)
        except Exception as exc:
            state.record_webhook(0, target, {"error": str(exc), "payload": payload})

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = asyncio.Event()

        async def loop_task() -> None:
            while not stop.is_set():
                await asyncio.sleep(1.5)
                state.tick_node(state.active_node_idx, silent=False)
                payload = state.build_data_payload()
                dead: list[WebSocket] = []
                for ws in list(state.ws_clients):
                    try:
                        await ws.send_json(payload)
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    state.ws_clients.discard(ws)

        task = asyncio.create_task(loop_task())
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="AquaSense Contract Mock Server", version="4.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.contract = state

    @app.middleware("http")
    async def _capture_port(request: Request, call_next):
        if state.self_port is None and request.url.port:
            state.self_port = request.url.port
        return await call_next(request)

    def _norm_actor(actor: str) -> str:
        return actor.strip().lower()

    def _actor_label(actor: str) -> str:
        a = _norm_actor(actor)
        if a == "auditor":
            return "NABL Lab Auditor"
        if a == "regulator":
            return "CPCB Regulator"
        return "Plant Operator"

    def _find_node_idx(node_id: str) -> int:
        for i, n in enumerate(PLANT_NODES):
            if n["id"] == node_id:
                return i
        raise HTTPException(status_code=404, detail=f"Unknown nodeId: {node_id}")

    @app.get("/", response_class=HTMLResponse)
    async def serve_ui() -> HTMLResponse:
        return HTMLResponse(content=CONTRACT_SCADA_HTML)

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "4.0",
            "uptimeSec": round(time.monotonic() - state.start_time, 2),
            "dbReady": os.path.exists(state.db_path),
            "activeNode": PLANT_NODES[state.active_node_idx]["id"],
            "totalGenerated": state.total_generated,
            "totalDelivered": state.total_delivered,
            "capturePct": state.capture_pct(),
        }

    @app.get("/data")
    async def get_data(node: str | None = None) -> dict[str, Any]:
        idx = _find_node_idx(node) if node else state.active_node_idx
        return state.build_data_payload(idx)

    @app.get("/api/nodes")
    async def get_nodes() -> dict[str, Any]:
        lwt = "ONLINE" if state.wan_online else "OFFLINE"
        return {
            "activeNode": PLANT_NODES[state.active_node_idx]["id"],
            "nodes": [
                {
                    "id": ns["id"],
                    "name": ns["name"],
                    "stage": ns["stage"],
                    "lwtStatus": lwt,
                    "historyLen": len(ns["history"]),
                }
                for ns in state.node_states
            ],
        }

    @app.post("/api/nodes/{node_id}/select")
    async def select_node(node_id: str) -> dict[str, Any]:
        idx = _find_node_idx(node_id)
        state.active_node_idx = idx
        return {
            "activeNode": node_id,
            "nodeIndex": idx,
            "history": state.node_states[idx]["history"][-120:],
        }

    @app.get("/api/telemetry/history")
    async def telemetry_history(node: str = "NODE-04", limit: int = Query(default=60, ge=1, le=120)) -> dict[str, Any]:
        idx = _find_node_idx(node)
        hist = state.node_states[idx]["history"][-limit:]
        return {"node": node, "count": len(hist), "history": hist}

    @app.post("/api/simulator/scenario")
    async def set_scenario(req: ScenarioReq) -> dict[str, Any]:
        if _norm_actor(req.actor) == "regulator":
            raise HTTPException(status_code=403, detail="Regulator role is read-only")
        if req.scenario not in SIM_SCENARIOS:
            raise HTTPException(status_code=422, detail=f"Invalid scenario: {req.scenario}")
        idx = _find_node_idx(req.nodeId) if req.nodeId else state.active_node_idx
        ns = state.node_states[idx]
        ns["scenario"] = req.scenario
        ns["sim_t"] = 0.0 if req.scenario == "normal" else 1.0
        return {"status": "ok", "scenario": req.scenario, "activeNode": ns["id"]}

    @app.post("/api/simulator/reset")
    async def reset_sim(req: ResetReq) -> dict[str, Any]:
        if _norm_actor(req.actor) == "regulator":
            raise HTTPException(status_code=403, detail="Regulator role is read-only")
        idx = _find_node_idx(req.nodeId) if req.nodeId else state.active_node_idx
        state._seed_node_history(idx, 20)
        return {"status": "reset", "nodeId": state.node_states[idx]["id"], "historyLen": 20}

    @app.post("/api/control")
    async def post_control(req: ControlReq) -> dict[str, Any]:
        if _norm_actor(req.actor) in ("auditor", "regulator"):
            raise HTTPException(status_code=403, detail="Operator role required for PLC actuation")
        actor_lbl = _actor_label(req.actor)
        if req.mode is not None:
            m = req.mode.upper()
            if m not in ("AUTO", "MANUAL"):
                raise HTTPException(status_code=422, detail="mode must be AUTO or MANUAL")
            state.mode = m
            state.append_ledger(actor_lbl, "MODE_CHANGE", f"PLC switched to {'AUTO SCADA' if m == 'AUTO' else 'MANUAL OVERRIDE'}")
        if req.valveDiverted is not None:
            state.valve_diverted = req.valveDiverted
            state.append_ledger(actor_lbl, "VALVE_ACTUATION", f"XV-101 set to {'Equalization Tank' if req.valveDiverted else 'Normal Outfall'}")
        if req.dryRunTest is not None:
            state.dry_run_tripped = req.dryRunTest
            if req.dryRunTest:
                state.dosing_pct = 0
                state.blower_pct = 0
                alert = state.create_alert("s2", "DRY-RUN INTERLOCK TRIPPED: Flow < 15 m³/h — Dosing & Blower forced OFF")
                state.append_ledger(actor_lbl, "INTERLOCK_TRIP", "Dry-Run protection activated (Flow < 15 m³/h)")
                await dispatch_webhook({"event": "DRY_RUN_TRIP", "alert": alert})
            else:
                state.dosing_pct = 20
                state.blower_pct = 45
        if req.dosingPct is not None and not state.dry_run_tripped:
            state.dosing_pct = req.dosingPct
        if req.blowerPct is not None and not state.dry_run_tripped:
            state.blower_pct = req.blowerPct
        if req.triggerWiper:
            state.wiper_deadline = time.monotonic() + 5.0
            state.append_ledger(actor_lbl, "ACTUATOR_CLEAN", "5s optical probe wiper cycle initiated")
        rem = state.wiper_remaining()
        return {
            "mode": state.mode,
            "valveDiverted": state.valve_diverted,
            "dosingPct": state.dosing_pct,
            "blowerPct": state.blower_pct,
            "wiperActive": rem > 0,
            "wiperRemainingSec": rem,
            "dryRunTripped": state.dry_run_tripped,
            "wdtBeat": state.wdt_beat,
        }

    @app.post("/api/outage")
    async def post_outage(req: OutageReq) -> dict[str, Any]:
        if _norm_actor(req.actor) == "regulator":
            raise HTTPException(status_code=403, detail="Regulator role is read-only")
        actor_lbl = _actor_label(req.actor)
        replayed = 0
        if req.online and not state.wan_online:
            with state._lock, state._conn() as conn:
                replayed = int(conn.execute("SELECT COUNT(*) FROM sd_queue").fetchone()[0])
                conn.execute("DELETE FROM sd_queue")
                conn.commit()
            if replayed > 0:
                state.total_delivered += replayed
                state.append_ledger(actor_lbl, "STORE_FORWARD_FLUSH", f"Replayed {replayed} buffered packets to CPCB cloud")
        state.wan_online = req.online
        return {
            "online": state.wan_online,
            "sdQueueLen": state.sd_queue_len(),
            "replayedCount": replayed,
            "capturePct": state.capture_pct(),
            "totalGenerated": state.total_generated,
            "totalDelivered": state.total_delivered,
        }

    @app.post("/api/tamper")
    async def post_tamper(req: TamperReq) -> dict[str, Any]:
        if _norm_actor(req.actor) == "regulator":
            raise HTTPException(status_code=403, detail="Regulator role is read-only")
        actor_lbl = _actor_label(req.actor)
        state.tamper_breached = req.breached
        alert = None
        if req.breached:
            alert = state.create_alert("s2", "HARDWARE TAMPER ALARM: Enclosure magnetic reed switch opened!")
            block = state.append_ledger(actor_lbl, "TAMPER_ALARM", "Enclosure door magnetic reed switch triggered")
            await dispatch_webhook({"event": "TAMPER_ALARM", "alert": alert})
        else:
            block = state.append_ledger(actor_lbl, "TAMPER_CLEAR", "Enclosure door closed and sealed")
        return {
            "tamperSeal": "BREACHED" if state.tamper_breached else "INTACT",
            "alertCreated": alert,
            "ledgerBlock": block,
        }

    @app.get("/api/calibration")
    async def get_calibration() -> dict[str, Any]:
        with state._lock, state._conn() as conn:
            rows = conn.execute("SELECT key, name, sched, max_dev, last_check, fails, status, cert_id FROM calibration").fetchall()
            return {
                "records": [
                    {
                        "key": r["key"],
                        "name": r["name"],
                        "sched": r["sched"],
                        "maxDev": r["max_dev"],
                        "last": r["last_check"],
                        "fails": r["fails"],
                        "status": r["status"],
                        "certId": r["cert_id"],
                    }
                    for r in rows
                ]
            }

    @app.post("/api/calibration")
    async def post_calibration(req: CalibrationReq) -> dict[str, Any]:
        if _norm_actor(req.actor) == "regulator":
            raise HTTPException(status_code=403, detail="Regulator role is read-only")
        if math.isnan(req.ref) or math.isnan(req.meas):
            raise HTTPException(status_code=422, detail="Numeric ref and meas required")
        with state._lock, state._conn() as conn:
            row = conn.execute("SELECT * FROM calibration WHERE key = ?", (req.param,)).fetchone()
            if not row:
                raise HTTPException(status_code=422, detail=f"Unknown calibration parameter: {req.param}")
            abs_dev = abs(req.meas - req.ref)
            if req.param == "ph":
                out_of_tol = abs_dev > 0.20 + 1e-9
            elif req.param == "temp":
                out_of_tol = abs_dev > 1.0 + 1e-9
            elif req.param == "nabl":
                out_of_tol = abs_dev > 0.20 * max(1.0, abs(req.ref))
            else:
                out_of_tol = (abs_dev / req.ref * 100.0 > 20.0) if req.ref > 0 else (abs_dev > 1.0)
            fails = int(row["fails"]) + 1 if out_of_tol else 0
            if fails >= 2:
                status = "MANDATORY RECALIBRATION"
            elif out_of_tol:
                status = "OUT OF TOLERANCE (1/2)"
            elif req.param == "nabl":
                status = "CERTIFIED"
            else:
                status = "COMPLIANT"
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            cert_id = req.certId or row["cert_id"]
            conn.execute(
                "UPDATE calibration SET last_check = ?, fails = ?, status = ?, cert_id = ? WHERE key = ?",
                (today, fails, status, cert_id, req.param),
            )
            conn.commit()
        actor_lbl = _actor_label(req.actor)
        block = state.append_ledger(
            actor_lbl,
            "CALIBRATION_CHECK",
            f"{row['name']} by {req.tech}: Ref={req.ref}, Meas={req.meas} -> {status}",
        )
        if fails >= 2:
            alert = state.create_alert("s2", f"CPCB JULY 2025: {row['name']} failed 2 consecutive checks — MANDATORY RECALIBRATION REQUIRED")
            await dispatch_webhook({"event": "MANDATORY_RECALIBRATION", "alert": alert})
        return {
            "record": {
                "key": req.param,
                "name": row["name"],
                "sched": row["sched"],
                "maxDev": row["max_dev"],
                "last": today,
                "fails": fails,
                "status": status,
                "certId": cert_id,
            },
            "status": status,
            "fails": fails,
            "ledgerBlock": block,
        }

    @app.get("/api/alerts")
    async def get_alerts() -> dict[str, Any]:
        with state._lock, state._conn() as conn:
            rows = conn.execute("SELECT id, ts, level, msg, ack, ack_by, note FROM alerts ORDER BY rowid DESC LIMIT 30").fetchall()
            return {
                "alerts": [
                    {
                        "id": r["id"],
                        "ts": r["ts"],
                        "level": r["level"],
                        "msg": r["msg"],
                        "ack": bool(r["ack"]),
                        "ackBy": r["ack_by"],
                        "note": r["note"],
                    }
                    for r in rows
                ]
            }

    @app.post("/api/alerts/ack")
    async def ack_alert(req: AckReq) -> dict[str, Any]:
        if _norm_actor(req.actor) != "operator":
            raise HTTPException(status_code=403, detail="Only Plant Operator can acknowledge alerts")
        with state._lock, state._conn() as conn:
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (req.alertId,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Alert not found: {req.alertId}")
            note = req.note.strip() or "Verified on SCADA"
            conn.execute(
                "UPDATE alerts SET ack = 1, ack_by = 'Plant Operator', note = ? WHERE id = ?",
                (note, req.alertId),
            )
            conn.commit()
        block = state.append_ledger("Plant Operator", "ALERT_ACK", f"{row['msg']} | Note: {note}")
        return {
            "status": "acknowledged",
            "alert": {"id": req.alertId, "ack": True, "ackBy": "Plant Operator", "note": note},
            "ledgerBlock": block,
        }

    @app.get("/api/webhooks")
    async def get_webhooks() -> dict[str, Any]:
        with state._lock, state._conn() as conn:
            rows = conn.execute("SELECT id, received_at, status_code, target, payload FROM webhooks ORDER BY rowid DESC LIMIT 50").fetchall()
            return {
                "deliveries": [
                    {
                        "id": r["id"],
                        "receivedAt": r["received_at"],
                        "statusCode": r["status_code"],
                        "target": r["target"],
                        "payload": json.loads(r["payload"]),
                    }
                    for r in rows
                ]
            }

    @app.post("/api/webhooks/sink")
    async def webhook_sink(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=422, detail="Invalid JSON webhook payload")
        rec = state.record_webhook(200, "/api/webhooks/sink", body if isinstance(body, dict) else {"data": body})
        return {"status": "received", "statusCode": 200, "receivedAt": rec["receivedAt"], "id": rec["id"]}

    @app.get("/api/ledger")
    async def get_ledger() -> dict[str, Any]:
        blocks = state.get_ledger()
        return {"count": len(blocks), "blocks": blocks}

    @app.get("/api/ledger/verify")
    async def verify_ledger() -> dict[str, Any]:
        return state.verify_ledger()

    @app.post("/api/ledger", status_code=201)
    async def post_ledger(req: LedgerReq) -> dict[str, Any]:
        return state.append_ledger(req.actor, req.action, req.details)

    @app.get("/api/protocols/cpcb")
    async def get_cpcb(node: str | None = None) -> dict[str, Any]:
        idx = _find_node_idx(node) if node else state.active_node_idx
        latest = state.node_states[idx]["history"][-1]
        return state.build_protocols(idx, latest)["cpcb"]

    @app.get("/api/protocols/sparkplug")
    async def get_sparkplug(node: str | None = None) -> dict[str, Any]:
        idx = _find_node_idx(node) if node else state.active_node_idx
        latest = state.node_states[idx]["history"][-1]
        return state.build_protocols(idx, latest)["sparkplug"]

    @app.websocket("/ws/telemetry")
    async def ws_telemetry(ws: WebSocket) -> None:
        await ws.accept()
        state.ws_clients.add(ws)
        try:
            await ws.send_json(state.build_data_payload())
            while True:
                msg = await ws.receive_text()
                try:
                    data = json.loads(msg)
                    if isinstance(data, dict) and data.get("type") == "ping":
                        await ws.send_json({"type": "pong", "ts": utc_iso()})
                except Exception:
                    pass
        except WebSocketDisconnect:
            pass
        finally:
            state.ws_clients.discard(ws)

    return app


# ---------------------------------------------------------------------------
# Contract-Aligned Web SCADA HTML UI (Implements § 1 Selectors & § 5.1 Math)
# ---------------------------------------------------------------------------

CONTRACT_SCADA_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>AquaSense Industrial SCADA v4.0 — Real-Time Water Quality, Predictive AI &amp; CPCB OCEMS Compliance Platform</title>
<style>
  :root {
    --bg: #eef4f5; --surface: #ffffff; --surface-2: #e4eff1; --surface-3: #f7fafb;
    --ink: #0a1f26; --muted: #4a656e; --border: #c5d9de; --accent: #0b7a75;
    --accent-soft: rgba(11, 122, 117, 0.12);
    --s0: #059669; --s0-bg: rgba(5, 150, 105, 0.12);
    --s1: #d97706; --s1-bg: rgba(217, 119, 6, 0.14);
    --s2: #dc2626; --s2-bg: rgba(220, 38, 38, 0.13);
    --ai: #0284c7; --ai-bg: rgba(2, 132, 199, 0.13);
    --band: rgba(5, 150, 105, 0.10); --grid: rgba(10, 31, 38, 0.08);
    --shadow: 0 1px 2px rgba(10, 31, 38, 0.06), 0 4px 12px rgba(10, 31, 38, 0.04);
  }
  :root[data-theme="dark"] {
    --bg: #061318; --surface: #0b1e25; --surface-2: #112a33; --surface-3: #0e242c;
    --ink: #e4f2f4; --muted: #88acb4; --border: #1d3c47; --accent: #2dd4bf;
    --accent-soft: rgba(45, 212, 191, 0.14);
    --s0: #34d399; --s0-bg: rgba(52, 211, 153, 0.15);
    --s1: #fbbf24; --s1-bg: rgba(251, 191, 36, 0.16);
    --s2: #f87171; --s2-bg: rgba(248, 113, 113, 0.17);
    --ai: #38bdf8; --ai-bg: rgba(56, 189, 248, 0.16);
    --band: rgba(52, 211, 153, 0.11); --grid: rgba(228, 242, 244, 0.08);
    --shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--ink); font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; font-size: 14px; line-height: 1.45; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-variant-numeric: tabular-nums; }
  .hidden { display: none !important; }
  .container { max-width: 1380px; margin: 0 auto; padding: 0 16px; }
  .cmd-bar { position: sticky; top: 0; z-index: 40; background: var(--surface); border-bottom: 1px solid var(--border); box-shadow: var(--shadow); }
  .cmd-inner { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 0; }
  .brand-row { display: flex; align-items: center; gap: 10px; }
  .brand-title { font-weight: 800; font-size: 15px; display: flex; align-items: center; gap: 6px; }
  .brand-sub { font-size: 11px; color: var(--muted); }
  .badge { display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; white-space: nowrap; }
  .b-accent { background: var(--accent-soft); color: var(--accent); }
  .b-s0 { background: var(--s0-bg); color: var(--s0); }
  .b-s1 { background: var(--s1-bg); color: var(--s1); }
  .b-s2 { background: var(--s2-bg); color: var(--s2); }
  .b-ai { background: var(--ai-bg); color: var(--ai); }
  .pulse-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--s0); display: inline-block; }
  .pulse-dot.amber { background: var(--s1); }
  .pulse-dot.red { background: var(--s2); }
  .ctrl-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 6px 11px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); color: var(--ink); font-size: 12.5px; font-weight: 600; cursor: pointer; }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-danger { background: var(--s2); border-color: var(--s2); color: #fff; }
  .btn-ai { background: var(--ai); border-color: var(--ai); color: #fff; }
  .input, select { padding: 6px 9px; border-radius: 8px; border: 1px solid var(--border); background: var(--surface); color: var(--ink); font-size: 12.5px; font-family: inherit; max-width: 100%; }
  .nav-tabs { display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 0 6px; border-bottom: 1px solid var(--border); }
  .nav-tab { padding: 8px 14px; border-radius: 9px; border: 1px solid transparent; background: transparent; color: var(--muted); font-size: 13px; font-weight: 700; cursor: pointer; }
  .nav-tab.active { background: var(--surface); color: var(--accent); border-color: var(--border); box-shadow: var(--shadow); }
  .panel { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px; box-shadow: var(--shadow); }
  .panel-title { font-size: 14px; font-weight: 800; margin: 0 0 4px; display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .panel-sub { font-size: 12px; color: var(--muted); margin: 0 0 12px; }
  .stack { display: flex; flex-direction: column; gap: 14px; padding: 14px 0 32px; }
  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
  .grid-3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; }
  .grid-4 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .grid-12 { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 14px; }
  .col-8 { grid-column: span 8; } .col-7 { grid-column: span 7; } .col-6 { grid-column: span 6; } .col-5 { grid-column: span 5; } .col-4 { grid-column: span 4; }
  @media (max-width: 1024px) {
    .grid-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .col-8, .col-7, .col-6, .col-5, .col-4 { grid-column: span 12; }
    .grid-3 { grid-template-columns: 1fr; }
  }
  @media (max-width: 640px) { .grid-2, .grid-4 { grid-template-columns: 1fr; } }
  .t-card { text-align: left; background: var(--surface); border: 1px solid var(--border); border-radius: 11px; padding: 12px 14px; cursor: pointer; display: flex; flex-direction: column; gap: 4px; }
  .t-card[aria-pressed="true"] { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
  .t-val { font-size: 22px; font-weight: 800; line-height: 1.15; }
  .t-unit { font-size: 11px; color: var(--muted); margin-left: 3px; }
  .t-meta { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); padding-top: 6px; margin-top: 4px; border-top: 1px solid var(--border); }
  .topo-wrap { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  @media (max-width: 900px) { .topo-wrap { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 520px) { .topo-wrap { grid-template-columns: 1fr; } }
  .topo-node { background: var(--surface-3); border: 2px solid var(--border); border-radius: 11px; padding: 11px 12px; cursor: pointer; text-align: left; }
  .topo-node.active { border-color: var(--accent); background: var(--accent-soft); }
  .tbl-wrap { overflow-x: auto; }
  table.scada-tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
  table.scada-tbl th { text-align: left; padding: 8px 9px; border-bottom: 2px solid var(--border); color: var(--muted); font-size: 11px; text-transform: uppercase; white-space: nowrap; }
  table.scada-tbl td { padding: 8px 9px; border-bottom: 1px solid var(--border); }
  .switch-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 12px; border-radius: 10px; background: var(--surface-3); border: 1px solid var(--border); }
  input[type="range"] { width: 100%; accent-color: var(--accent); }
  .code-box { background: var(--surface-2); border: 1px solid var(--border); border-radius: 9px; padding: 10px 12px; font-size: 11.5px; overflow-x: auto; white-space: pre; max-height: 220px; overflow-y: auto; }
  .chart-box { position: relative; width: 100%; height: 290px; }
  canvas#mainChart { width: 100%; height: 100%; display: block; border-radius: 8px; }
  .log-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; max-height: 310px; overflow-y: auto; }
  .log-item { padding: 9px 11px; border-radius: 9px; background: var(--surface-3); border: 1px solid var(--border); border-left: 4px solid var(--s0); font-size: 12px; display: flex; flex-direction: column; gap: 5px; }
  .log-item.s1 { border-left-color: var(--s1); } .log-item.s2 { border-left-color: var(--s2); }
  #toast { position: fixed; bottom: 18px; right: 18px; z-index: 90; background: var(--ink); color: var(--bg); padding: 10px 15px; border-radius: 10px; font-size: 12.5px; font-weight: 700; opacity: 0; pointer-events: none; transition: 0.2s ease; }
  #toast.show { opacity: 1; }
  #pdfModal { position: fixed; inset: 0; z-index: 80; background: rgba(6, 19, 24, 0.78); display: none; overflow-y: auto; padding: 20px 14px; }
  #pdfModal.open { display: block; }
  .a4-sheet { max-width: 840px; margin: 0 auto; background: #ffffff; color: #0f172a; padding: 32px 36px; border-radius: 8px; }
  .a4-sheet table { width: 100%; border-collapse: collapse; font-size: 11px; margin-bottom: 14px; }
  .a4-sheet th { background: #0a2530; color: #fff; text-align: left; padding: 6px 8px; border: 1px solid #0a2530; }
  .a4-sheet td { padding: 5px 8px; border: 1px solid #cbd5e1; color: #1e293b; }
  @media print {
    @page { size: A4 portrait; margin: 10mm; }
    #appShell, #toast, .no-print { display: none !important; }
    #pdfModal { position: static !important; display: block !important; background: #fff !important; padding: 0 !important; }
    .a4-sheet { max-width: 100% !important; padding: 0 !important; box-shadow: none !important; }
  }
</style>
</head>
<body>
<div id="appShell">
  <header class="cmd-bar">
    <div class="container cmd-inner">
      <div class="brand-row">
        <div>
          <div class="brand-title">
            AquaSense SCADA v4.0
            <span id="connBadge" class="badge b-s0"><span id="connPulse" class="pulse-dot"></span><span id="connText">Connecting…</span></span>
          </div>
          <div class="brand-sub">AquaSense Innovators • Bennett University, Greater Noida • <span id="liveClock" class="mono">--:--:-- IST | --:--:-- UTC</span></div>
        </div>
      </div>
      <div class="ctrl-group">
        <label class="brand-sub" for="rbacSelect">RBAC:</label>
        <select id="rbacSelect" aria-label="Role-Based Access Control">
          <option value="operator">Plant Operator (Full Control)</option>
          <option value="auditor">NABL Lab Auditor (Calibration Only)</option>
          <option value="regulator">CPCB Regulator (Read-Only Audit)</option>
        </select>
        <select id="modeSelect" aria-label="Data Source Mode">
          <option value="usgs">Live USGS Telemetry</option>
          <option value="esp32">ESP32-S3 / Backend Node</option>
          <option value="sim">Industrial Stress Simulator</option>
        </select>
        <button id="pauseBtn" class="btn" type="button">Pause</button>
        <button id="csvBtn" class="btn" type="button">Export CSV</button>
        <button id="pdfBtn" class="btn btn-primary" type="button">Export Live A4 PDF Report</button>
        <button id="themeBtn" class="btn" type="button">Theme</button>
      </div>
    </div>
  </header>

  <div class="container">
    <div class="panel" style="margin-top: 12px; padding: 11px 14px;">
      <div id="bar-usgs" class="ctrl-group" style="justify-content: space-between;">
        <div class="ctrl-group">
          <strong style="font-size: 12px;">USGS Real-Time Station:</strong>
          <select id="usgsStation">
            <option value="01646500">01646500 — Potomac River near Wash, DC</option>
            <option value="07374000">07374000 — Mississippi River at Baton Rouge, LA</option>
            <option value="09380000">09380000 — Colorado River at Lees Ferry, AZ</option>
            <option value="02336490">02336490 — Chattahoochee River, GA</option>
            <option value="14211720">14211720 — Willamette River at Portland, OR</option>
            <option value="08330000">08330000 — Rio Grande at Albuquerque, NM</option>
          </select>
          <input id="customUsgs" class="input mono" style="width: 135px;" maxlength="10" placeholder="8-digit Site ID">
          <button id="loadUsgsBtn" class="btn" type="button">Load ID</button>
        </div>
        <div class="ctrl-group">
          <span class="mono" style="font-size: 11.5px; color: var(--muted);">SC→TDS (×0.65) • cfs→m³/h scaled</span>
          <button id="syncUsgsBtn" class="btn btn-primary" type="button">Sync Live USGS</button>
        </div>
      </div>

      <div id="bar-esp32" class="hidden" style="display: flex; flex-direction: column; gap: 8px;">
        <div class="ctrl-group" style="justify-content: space-between;">
          <div class="ctrl-group">
            <strong style="font-size: 12px;">Edge / API Endpoint:</strong>
            <input id="espEndpoint" class="input mono" style="width: 260px;" value="/data">
            <button id="espTestBtn" class="btn btn-primary" type="button">Connect / Test Node</button>
          </div>
          <span id="espStatusTxt" class="mono" style="font-size: 11.5px; color: var(--muted);">Mode: Ready</span>
        </div>
        <div class="code-box mono" id="espRawBox" style="max-height: 68px; padding: 6px 10px;">Waiting for ESP32-S3 / Sparkplug B packet…</div>
      </div>

      <div id="bar-sim" class="hidden ctrl-group" style="justify-content: space-between;">
        <div class="ctrl-group">
          <strong style="font-size: 12px;">Industrial Stress Scenario:</strong>
          <select id="simScenario">
            <option value="normal">Normal Plant Operation</option>
            <option value="acidic">Acidic Industrial Effluent Discharge</option>
            <option value="monsoon">Monsoon Heavy Runoff</option>
            <option value="sewage">High-TDS Sewage Surge</option>
            <option value="biofouling">Probe Biofouling / pH Flatline Fault</option>
          </select>
        </div>
        <div class="ctrl-group">
          <button id="simResetBtn" class="btn" type="button">Reset Buffer</button>
        </div>
      </div>
    </div>

    <nav class="nav-tabs" role="tablist">
      <button class="nav-tab active" data-tab="tab1" role="tab" aria-selected="true" type="button">1. Fleet &amp; Plant SCADA Overview</button>
      <button class="nav-tab" data-tab="tab2" role="tab" aria-selected="false" type="button">2. Predictive AI &amp; Fault Diagnostics</button>
      <button class="nav-tab" data-tab="tab3" role="tab" aria-selected="false" type="button">3. Closed-Loop Automation &amp; Interlocks</button>
      <button class="nav-tab" data-tab="tab4" role="tab" aria-selected="false" type="button">4. CPCB OCEMS, Calibration &amp; Tamper Audit</button>
    </nav>

    <section id="tab1" class="stack">
      <div class="panel grid-12" style="align-items: center;">
        <div class="col-8">
          <div class="ctrl-group" style="margin-bottom: 8px;">
            <span id="bisVerdictBadge" class="badge b-s0">BIS IS 10500:2012 — Acceptable</span>
            <span id="aiQuickBadge" class="badge b-ai">AI: Nominal Process</span>
            <span id="sourceTag" class="badge b-accent mono">Source: USGS Live</span>
          </div>
          <h1 id="execHeadline" style="margin: 0 0 6px; font-size: 21px; font-weight: 800;">Initializing SCADA telemetry stream…</h1>
          <p id="execSub" style="margin: 0; font-size: 12.5px; color: var(--muted);">Monitoring 8 industrial water-quality parameters against BIS IS 10500:2012 &amp; CPCB OCEMS limits.</p>
        </div>
        <div class="col-4" style="display: flex; align-items: center; justify-content: flex-end; gap: 14px;">
          <div style="position: relative; width: 92px; height: 92px;">
            <svg viewBox="0 0 120 120" style="width: 100%; height: 100%; transform: rotate(-90deg);">
              <circle cx="60" cy="60" r="50" fill="none" stroke="var(--surface-2)" stroke-width="11"/>
              <circle id="wqiArc" cx="60" cy="60" r="50" fill="none" stroke="var(--s0)" stroke-width="11" stroke-linecap="round" stroke-dasharray="314.16" stroke-dashoffset="0"/>
            </svg>
            <div style="position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center;">
              <span id="wqiVal" class="mono" style="font-size: 22px; font-weight: 800;">--</span>
              <span style="font-size: 9.5px; font-weight: 700; color: var(--muted);">WQI / 100</span>
            </div>
          </div>
          <div>
            <div style="font-size: 11px; color: var(--muted); font-weight: 700;">QUALITY BAND</div>
            <div id="wqiBand" style="font-size: 19px; font-weight: 800;">--</div>
          </div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-title">
          <span>Interactive Multi-Node Plant &amp; River Basin Topology (Sparkplug B)</span>
          <div class="ctrl-group" style="font-size: 11.5px;">
            <span>Plume ETA Calc:</span>
            <label>Dist (km) <input id="plumeDist" type="number" class="input mono" style="width: 62px; padding: 3px 6px;" value="4.5" step="0.5" min="0.5"></label>
            <label>Vel (m/s) <input id="plumeVel" type="number" class="input mono" style="width: 62px; padding: 3px 6px;" value="0.85" step="0.05" min="0.1"></label>
            <span id="plumeEtaOut" class="badge b-ai mono">ETA: 88 min</span>
          </div>
        </div>
        <div class="topo-wrap" id="topoGrid"></div>
      </div>

      <div class="grid-4" id="cardsGrid"></div>

      <div class="panel">
        <div class="panel-title">
          <span id="chartTitle">pH Telemetry &amp; 30-Min Predictive Forecast</span>
          <div class="ctrl-group">
            <span id="forecastBadges" class="badge b-ai mono">+30m: -- | +60m: --</span>
            <span id="chartHover" class="badge b-accent mono">Hover chart to inspect</span>
          </div>
        </div>
        <div class="chart-box"><canvas id="mainChart"></canvas></div>
      </div>
    </section>

    <section id="tab2" class="stack hidden">
      <div class="grid-12">
        <div class="panel col-5">
          <div class="panel-title"><span>Multivariate Anomaly &amp; Sensor-Fault Classifier</span><span id="aiConfBadge" class="badge b-ai mono">Conf: --%</span></div>
          <div id="aiClassBox" style="padding: 14px; border-radius: 10px; background: var(--surface-3); border: 1px solid var(--border); margin-bottom: 12px;">
            <div id="aiClassTitle" style="font-size: 18px; font-weight: 800;">Nominal Process</div>
            <div id="aiClassRec" style="font-size: 12px; color: var(--muted);">All cross-correlated channels operating within expected variance.</div>
          </div>
          <div class="grid-2" style="gap: 8px; margin-bottom: 12px;">
            <div style="padding: 9px; border-radius: 8px; background: var(--surface-3); border: 1px solid var(--border);">
              <div style="font-size: 10.5px; color: var(--muted); font-weight: 700;">MAHALANOBIS INDEX</div>
              <div id="mahalVal" class="mono" style="font-size: 18px; font-weight: 800;">0.00</div>
            </div>
            <div style="padding: 9px; border-radius: 8px; background: var(--surface-3); border: 1px solid var(--border);">
              <div style="font-size: 10.5px; color: var(--muted); font-weight: 700;">FLATLINE / DRIFT PROBE</div>
              <div id="flatlineVal" class="mono" style="font-size: 14px; font-weight: 800;">None</div>
            </div>
          </div>
          <div class="tbl-wrap"><table class="scada-tbl"><thead><tr><th>Sensor</th><th>Z-Score</th><th>Variance</th><th>Diagnosis</th></tr></thead><tbody id="aiSensorTbody"></tbody></table></div>
        </div>
        <div class="panel col-7">
          <div class="panel-title"><span>30-Minute &amp; 60-Minute Predictive Forecast Horizon</span><span class="badge b-ai">Double Exp. Smoothing</span></div>
          <div class="tbl-wrap"><table class="scada-tbl"><thead><tr><th>Parameter</th><th>Current</th><th>Trend (/min)</th><th>+30m Forecast</th><th>+60m Forecast</th><th>Breach ETA</th></tr></thead><tbody id="forecastTbody"></tbody></table></div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-title">
          <span>Active Escalation, Webhook Dispatch &amp; Operator Acknowledgment Log</span>
          <div class="ctrl-group">
            <span id="webhookStatusBadge" class="badge b-s0">Webhook: 200 OK (Sink Armed)</span>
            <input id="ackNoteInput" class="input" style="width: 240px;" placeholder="Optional root-cause note for Ack…">
          </div>
        </div>
        <ul id="alertLogList" class="log-list"></ul>
      </div>
    </section>

    <section id="tab3" class="stack hidden">
      <div class="grid-12">
        <div class="panel col-7">
          <div class="panel-title"><span>PLC / Edge Actuator Control Panel</span><span id="rbacLockBadge" class="badge b-s0">Unlocked (Plant Operator)</span></div>
          <div style="display: flex; flex-direction: column; gap: 10px;">
            <div class="switch-row"><strong>1. Hardwired Mode Selector</strong><button id="overrideBtn" class="btn btn-primary" type="button">AUTO SCADA</button></div>
            <div class="switch-row"><strong>2. Effluent Diversion Valve (XV-101)</strong><button id="valveBtn" class="btn btn-primary" type="button">Normal Outfall</button></div>
            <div class="switch-row" style="flex-direction: column; align-items: stretch;">
              <div style="display: flex; justify-content: space-between;"><strong>3. Coagulant Pump (P-201)</strong><span id="dosingVal" class="mono">20%</span></div>
              <input id="dosingSlider" type="range" min="0" max="100" value="20">
            </div>
            <div class="switch-row" style="flex-direction: column; align-items: stretch;">
              <div style="display: flex; justify-content: space-between;"><strong>4. Aeration Blower (B-301)</strong><span id="blowerVal" class="mono">45%</span></div>
              <input id="blowerSlider" type="range" min="0" max="100" value="45">
            </div>
            <div class="switch-row">
              <div><strong>5. Optical Probe Wiper</strong><div id="wiperStatus" style="font-size: 11.5px; color: var(--muted);">Idle — Triggers 5-second cleaning cycle</div></div>
              <button id="wiperBtn" class="btn btn-ai" type="button">Run 5s Cleaning Cycle</button>
            </div>
          </div>
        </div>
        <div class="panel col-5">
          <div class="panel-title"><span>Safety Interlocks &amp; RS-485 Bus Health</span><span class="badge b-s0">SIL-1 Ready</span></div>
          <div style="display: flex; flex-direction: column; gap: 10px;">
            <div class="switch-row">
              <div><strong>Dry-Run Protection Interlock</strong><div id="dryRunTxt" style="font-size: 11.5px; color: var(--muted);">Flow ≥ 15 m³/h — Pumps Permitted</div></div>
              <button id="testDryRunBtn" class="btn" type="button">Test Low-Flow Fault</button>
            </div>
            <div class="switch-row"><strong>External Hardware Watchdog (WDT)</strong><span id="wdtCounter" class="badge b-s0 mono">HB #1</span></div>
          </div>
        </div>
      </div>
    </section>

    <section id="tab4" class="stack hidden">
      <div class="grid-12">
        <div class="panel col-6">
          <div class="panel-title"><span>Edge Store-and-Forward Resilience</span><button id="outageBtn" class="btn" type="button">Simulate 4G/WAN Outage</button></div>
          <div class="grid-3" style="gap: 8px; margin-bottom: 12px;">
            <div style="padding: 9px; border-radius: 8px; background: var(--surface-3); border: 1px solid var(--border);"><div style="font-size: 10px;">LINK STATUS</div><div id="wanStatus" class="mono" style="font-weight: 800; color: var(--s0);">ONLINE (4G LTE)</div></div>
            <div style="padding: 9px; border-radius: 8px; background: var(--surface-3); border: 1px solid var(--border);"><div style="font-size: 10px;">SD QUEUE BUFFER</div><div id="sdQueueVal" class="mono" style="font-weight: 800;">0 pkts</div></div>
            <div style="padding: 9px; border-radius: 8px; background: var(--surface-3); border: 1px solid var(--border);"><div style="font-size: 10px;">CPCB CAPTURE %</div><div id="capturePct" class="mono" style="font-weight: 800; color: var(--s0);">100.0%</div></div>
          </div>
          <div class="panel-title"><span>Live Protocol Inspector</span><select id="protoSelect"><option value="cpcb">CPCB OCEMS Direct JSON</option><option value="sparkplug">Eclipse Sparkplug B MQTT</option></select></div>
          <div id="protoBox" class="code-box mono"></div>
        </div>

        <div class="panel col-6">
          <div class="panel-title"><span>CPCB Revised Calibration Protocol (July 2025)</span><span class="badge b-accent">NABL Traceable</span></div>
          <div class="tbl-wrap" style="margin-bottom: 12px;">
            <table class="scada-tbl"><thead><tr><th>Parameter</th><th>Schedule</th><th>Max Dev</th><th>Last Check</th><th>Fails</th><th>Status</th></tr></thead><tbody id="calTbody"></tbody></table>
          </div>
          <form id="calForm" style="display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px;">
            <select id="calParam">
              <option value="ph">pH (Tolerance ±0.20)</option>
              <option value="temp">Temperature (Tolerance ±1.0°C)</option>
              <option value="tur">Turbidity / TSS (Tolerance ±20%)</option>
              <option value="tds">TDS / Cond. (Tolerance ±20%)</option>
              <option value="do">Dissolved O₂ (Tolerance ±20%)</option>
              <option value="orp">ORP (Tolerance ±20%)</option>
              <option value="chl">Free Chlorine (Tolerance ±20%)</option>
              <option value="flow">Flow Rate (Tolerance ±20%)</option>
              <option value="nabl">Annual NABL Lab (ISO 17025)</option>
            </select>
            <input id="calTech" class="input" placeholder="Technician / Auditor Name" value="Harpreet Kaur" required>
            <input id="calRef" class="input mono" type="number" step="0.01" placeholder="Reference" required>
            <input id="calMeas" class="input mono" type="number" step="0.01" placeholder="Measured" required>
            <input id="calCertId" class="input mono" style="grid-column: span 2;" placeholder="Optional NABL ISO 17025 Cert ID">
            <button id="calSubmitBtn" class="btn btn-primary" style="grid-column: span 2;" type="submit">Log In-House Calibration Check</button>
          </form>
        </div>
      </div>

      <div class="panel">
        <div class="panel-title">
          <span>Hardware Security &amp; Immutable SHA-256 Audit Ledger</span>
          <div class="ctrl-group">
            <button id="tamperBtn" class="btn" type="button">Simulate Enclosure Door Opened</button>
            <button id="verifyChainBtn" class="btn btn-primary" type="button">Verify Chain Integrity</button>
          </div>
        </div>
        <div class="tbl-wrap"><table class="scada-tbl"><thead><tr><th>Block</th><th>Timestamp</th><th>Actor</th><th>Action &amp; Details</th><th>Prev Hash</th><th>Block SHA-256</th></tr></thead><tbody id="ledgerTbody" class="mono" style="font-size: 11px;"></tbody></table></div>
      </div>
    </section>
  </div>
</div>

<div id="pdfModal" role="dialog" aria-modal="true" aria-labelledby="pdfTitle">
  <div style="max-width: 840px; margin: 0 auto 12px; display: flex; justify-content: space-between; align-items: center;" class="no-print">
    <strong id="pdfTitle" style="color: #fff;">Live A4 Institutional Compliance Report Preview</strong>
    <div class="ctrl-group">
      <button id="printNowBtn" class="btn btn-primary" type="button">Print / Save as PDF</button>
      <button id="closePdfBtn" class="btn" type="button">Close</button>
    </div>
  </div>
  <article id="pdfSheet" class="a4-sheet"></article>
</div>

<div id="toast" role="status" aria-live="polite"></div>

<script>
(() => {
  "use strict";
  window.__aquasenseReady = false;
  const $ = s => document.querySelector(s);
  const $$ = s => Array.from(document.querySelectorAll(s));
  const esc = s => String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");

  const PARAMS = {
    ph:   { n: "pH",            u: "",     accLo: 6.5, accHi: 8.5, permLo: 6.5, permHi: 8.5, d: 2, w: 0.25, base: 7.35, noise: 0.03, dual: "Acc: 6.5–8.5 | No relax" },
    temp: { n: "Temperature",   u: "°C",   accLo: 10,  accHi: 30,  permLo: 10,  permHi: 35,  d: 1, w: 0.10, base: 24.5, noise: 0.12, dual: "Safe: 10–30 | CPCB ±1°C" },
    tur:  { n: "Turbidity",     u: "NTU",  accLo: 0,   accHi: 1.0, permLo: 0,   permHi: 5.0, d: 2, w: 0.20, base: 0.85, noise: 0.06, dual: "Acc: ≤1 | Perm: ≤5" },
    tds:  { n: "TDS",           u: "mg/L", accLo: 0,   accHi: 500, permLo: 0,   permHi: 2000,d: 0, w: 0.15, base: 295,  noise: 4.0,  dual: "Acc: ≤500 | Perm: ≤2000" },
    do:   { n: "Dissolved O₂",  u: "mg/L", accLo: 5.0, accHi: 14,  permLo: 4.0, permHi: 14,  d: 2, w: 0.12, base: 6.80, noise: 0.08, dual: "Safe: ≥5.0 | Min: 4.0" },
    orp:  { n: "ORP",           u: "mV",   accLo: 250, accHi: 650, permLo: 200, permHi: 750, d: 0, w: 0.06, base: 390,  noise: 4.0,  dual: "Safe: 250–650 mV" },
    chl:  { n: "Free Chlorine", u: "mg/L", accLo: 0.2, accHi: 1.0, permLo: 0.2, permHi: 1.0, d: 2, w: 0.07, base: 0.48, noise: 0.02, dual: "BIS: 0.2–1.0 mg/L" },
    flow: { n: "Flow Rate",     u: "m³/h", accLo: 15,  accHi: 500, permLo: 15,  permHi: 800, d: 1, w: 0.05, base: 84.0, noise: 1.2,  dual: "Dry-Run Min: 15 m³/h" }
  };

  const PLANT_NODES = [
    { id: "NODE-01", name: "Raw Intake [Hindon Canal]", stage: "Inlet Screen", offset: { ph: -0.25, tur: 2.1, tds: 110, do: -1.2, chl: -0.40, orp: -85, flow: 6 } },
    { id: "NODE-02", name: "Aeration Basin",            stage: "Biological",   offset: { ph: -0.10, tur: 1.2, tds: 65,  do: 0.9,  chl: -0.35, orp: -20, flow: 2 } },
    { id: "NODE-03", name: "Clarifier Tank",            stage: "Sedimentation",offset: { ph: -0.04, tur: 0.3, tds: 20,  do: 0.2,  chl: -0.15, orp: 15,  flow: 0 } },
    { id: "NODE-04", name: "Treated Outlet / OCEMS",    stage: "Final Outfall",offset: { ph: 0,     tur: 0,   tds: 0,   do: 0,    chl: 0,     orp: 0,   flow: 0 } }
  ];

  const USGS_CACHE = {
    "01646500": { name: "Potomac River near Wash, DC",      ph: 7.75, temp: 11.4, tur: 2.4,  sc: 285, do: 9.8,  flowCfs: 3850 },
    "07374000": { name: "Mississippi River at Baton Rouge", ph: 7.82, temp: 14.8, tur: 18.5, sc: 410, do: 8.6,  flowCfs: 195000 },
    "09380000": { name: "Colorado River at Lees Ferry, AZ", ph: 8.05, temp: 9.6,  tur: 1.8,  sc: 690, do: 10.2, flowCfs: 8200 },
    "02336490": { name: "Chattahoochee River, GA",          ph: 7.12, temp: 13.9, tur: 4.1,  sc: 145, do: 9.4,  flowCfs: 1420 },
    "14211720": { name: "Willamette River at Portland, OR", ph: 7.38, temp: 10.2, tur: 3.2,  sc: 92,  do: 10.9, flowCfs: 16400 },
    "08330000": { name: "Rio Grande at Albuquerque, NM",    ph: 8.15, temp: 11.8, tur: 12.6, sc: 520, do: 8.9,  flowCfs: 640 }
  };

  const SIM_SCENARIOS = {
    normal:     { name: "Normal Plant Operation",               e: {} },
    acidic:     { name: "Acidic Industrial Effluent Discharge", e: { ph: -2.1, tur: 5.8, tds: 640, do: -2.4, orp: -190, chl: -0.35 } },
    monsoon:    { name: "Monsoon Heavy Runoff",                 e: { ph: -0.45, tur: 11.5, tds: -60, do: -0.8, flow: 140 } },
    sewage:     { name: "High-TDS Sewage Surge",                e: { ph: -0.7, tur: 7.2, tds: 1850, do: -3.2, orp: -210, chl: -0.42 } },
    biofouling: { name: "Probe Biofouling / pH Flatline Fault", e: { _flatline: "ph" } }
  };

  let mode = "usgs";
  let rbac = "operator";
  let activeNodeIdx = 3;
  let selectedParam = "ph";
  let paused = false;
  const nodeHistories = [[], [], [], []];
  const nodeLastStates = [{}, {}, {}, {}];
  let history = nodeHistories[3];
  let alerts = [];
  let simScenario = "normal";
  let simF = 0, simT = 0;
  let usgsLiveBase = { ...USGS_CACHE["01646500"], id: "01646500", isFallback: false };
  let sourceLabel = "USGS Live API";

  let autoMode = true, valveDiverted = false, dosingPct = 20, blowerPct = 45;
  let dryRunActive = false, wiperEndMs = 0, wdtBeat = 1, wiperAutoFired = false;
  let wanOutage = false, sdQueue = [], totalGenerated = 180, totalDelivered = 180, doorTampered = false;
  let ledger = [], calRecords = [];
  let chartPts = [], hoverIdx = -1;
  let ledgerQueue = Promise.resolve();
  let espQueue = Promise.resolve();
  let espEpoch = 0, espPendingCount = 0, espActiveAbort = null, espLastPollOk = false, pollTimerId = null;

  function toast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove("show"), 3000);
  }

  function fmt(k, v) {
    if (v == null || Number.isNaN(v)) return "--";
    return Number(v).toFixed(PARAMS[k].d) + (PARAMS[k].u ? " " + PARAMS[k].u : "");
  }
  function fmtTime(d) { return d.toLocaleTimeString([], { hour12: false }); }

  async function apiFetch(url, opts = {}) {
    try {
      const r = await fetch(url, opts);
      return r;
    } catch (_) {
      return null;
    }
  }

  async function syncLedgerFromApi() {
    const r = await apiFetch("/api/ledger");
    if (r && r.ok) {
      const j = await r.json();
      ledger = j.blocks || [];
      renderLedger();
    }
  }

  async function syncCalibrationFromApi() {
    const r = await apiFetch("/api/calibration");
    if (r && r.ok) {
      const j = await r.json();
      calRecords = j.records || [];
      renderCalibration();
    }
  }

  function appendLedger(action, details) {
    ledgerQueue = ledgerQueue.then(async () => {
      const actorText = $("#rbacSelect").options[$("#rbacSelect").selectedIndex].text.split(" (")[0];
      const r = await apiFetch("/api/ledger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ actor: actorText, action, details })
      });
      if (r && r.ok) {
        const blk = await r.json();
        ledger.unshift(blk);
        renderLedger();
      }
    });
    return ledgerQueue;
  }

  function evalState(k, v) {
    const p = PARAMS[k];
    if (v < p.permLo || v > p.permHi) return 2;
    if (v < p.accLo || v > p.accHi) return 1;
    const margin = Math.round(0.08 * (p.accHi - p.accLo) * 1e6) / 1e6;
    const rv = Math.round(v * 1e6) / 1e6;
    if (p.accLo === p.permLo && p.accLo > 0 && rv < Math.round((p.accLo + margin) * 1e6) / 1e6) return 1;
    if (p.accHi === p.permHi && rv > Math.round((p.accHi - margin) * 1e6) / 1e6) return 1;
    return 0;
  }

  function subScore(k, v) {
    const p = PARAMS[k];
    const s = evalState(k, v);
    if (s === 0) return 100;
    if (s === 1) return 75;
    const span = Math.max(1, p.permHi - p.permLo);
    const dev = v > p.permHi ? v - p.permHi : p.permLo - v;
    let halfScale = span * 0.5;
    if (v < p.permLo && p.permLo > 0) {
      halfScale = Math.min(halfScale, Math.max(0.05, p.permLo * 0.5));
    }
    return Math.max(0, 60 * (1 - Math.min(1, dev / halfScale)));
  }

  function forecastParam(k) {
    const vals = history.slice(-25).map(r => r[k]);
    if (vals.length < 4) return { slopePerMin: 0, f30: Math.max(0, vals[vals.length - 1] || 0), f60: Math.max(0, vals[vals.length - 1] || 0) };
    let level = vals[0], trend = vals[1] - vals[0];
    const alpha = 0.35, beta = 0.15;
    for (let i = 1; i < vals.length; i++) {
      const prevL = level;
      level = alpha * vals[i] + (1 - alpha) * (level + trend);
      trend = beta * (level - prevL) + (1 - beta) * trend;
    }
    const slopePerMin = trend * 0.6;
    return { slopePerMin, f30: Math.max(0, level + slopePerMin * 30), f60: Math.max(0, level + slopePerMin * 60) };
  }

  function pushAlert(level, msg) {
    alerts.unshift({ id: String(Date.now() + Math.random()), t: new Date(), level, msg, ack: false, ackBy: "" });
    if (alerts.length > 30) alerts.length = 30;
    if (level === "s2") {
      apiFetch("/api/webhooks/sink", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ level, msg, node: PLANT_NODES[activeNodeIdx].id })
      });
    }
  }

  function computeDiagnostics(latest) {
    let sumSq = 0, breachedCount = 0, flatCount = 0, flatlineParam = null, flatKey = null;
    const perSensor = [];
    for (const k of Object.keys(PARAMS)) {
      const z = latest.zScores[k] || 0;
      const v = latest.variances[k];
      sumSq += z * z;
      const isFlat = latest.flatlineFlags ? Boolean(latest.flatlineFlags[k]) : (history.length >= 10 && v < 1e-7 && k !== "flow");
      if (isFlat) {
        flatCount++;
        if (!flatlineParam) { flatlineParam = PARAMS[k].n; flatKey = k; }
      } else if (Math.abs(z) > 2.5 || latest.states[k] === 2) breachedCount++;
      perSensor.push({
        key: k,
        name: PARAMS[k].n,
        z,
        v,
        diag: isFlat ? "FLATLINE / BIOFOULED" : (Math.abs(z) > 3 ? "ANOMALY SPIKE" : (latest.states[k] === 2 ? "LIMIT BREACH" : "NORMAL"))
      });
    }
    const mahal = Math.sqrt(sumSq / 8);
    let title = "Nominal Process", badgeClass = "b-s0", conf = 96, rec = "All cross-correlated channels operating within expected variance.";
    if (flatlineParam && (breachedCount === 0 || (flatCount === 1 && breachedCount <= 1))) {
      title = `Sensor Biofouling / ${flatlineParam} Flatline Fault`;
      badgeClass = "b-s1";
      conf = 94;
      rec = `Isolated variance collapse detected on ${flatlineParam}. Auto-wiper initiated; false XV-101 trip inhibited.`;
    } else if (breachedCount >= 2 || mahal > 2.2) {
      title = "Correlated Contamination Event";
      badgeClass = "b-s2";
      conf = Math.min(99, Math.round(82 + mahal * 5));
      rec = "Multiple correlated parameters shifting together. Auto-diversion recommended.";
    }
    return { mahal, flatlineParam, flatKey, title, badgeClass, conf, rec, perSensor };
  }

  function runTelemetryTick(customValues = null, silent = false) {
    wdtBeat++;
    const node = PLANT_NODES[activeNodeIdx];
    const lastSt = nodeLastStates[activeNodeIdx];
    const row = { t: new Date(), states: {}, zScores: {}, variances: {}, flatlineFlags: {} };

    if (mode === "sim") {
      simF += Math.max(-1 / 14, Math.min(1 / 14, simT - simF));
    }
    const eff = mode === "sim" ? (SIM_SCENARIOS[simScenario].e || {}) : {};
    let wqi = 0;

    for (const k of Object.keys(PARAMS)) {
      const p = PARAMS[k];
      let v;
      if (customValues && customValues[k] !== undefined) {
        v = customValues[k] === null ? NaN : Number(customValues[k]);
      } else if (mode === "usgs") {
        const baseMap = {
          ph: usgsLiveBase.ph, temp: usgsLiveBase.temp, tur: usgsLiveBase.tur,
          tds: Math.round((usgsLiveBase.sc || 250) * 0.65),
          do: usgsLiveBase.do, orp: 380, chl: 0.45,
          flow: Math.min(480, Math.max(25, (usgsLiveBase.flowCfs || 1200) * 101.94 / 1000))
        };
        v = baseMap[k] + (node.offset[k] || 0) + (Math.random() - 0.5) * p.noise * 1.2;
      } else {
        if (eff._flatline === k && history.length > 2) {
          v = 7.4200;
        } else {
          v = p.base + (node.offset[k] || 0) + (eff[k] || 0) * simF + (Math.random() + Math.random() - 1) * p.noise * 1.6;
        }
      }
      if (k === "flow" && dryRunActive && !(customValues && customValues.flow !== undefined)) v = 8.2;
      if (!Number.isNaN(v)) v = Math.max(0, v);
      row[k] = v;

      const win20 = history.slice(-19).map(r => r[k]).filter(x => !Number.isNaN(x));
      if (!Number.isNaN(v)) win20.push(v);
      let z = 0, variance = p.noise * p.noise;
      if (win20.length >= 8 && !Number.isNaN(v)) {
        const mean = win20.reduce((a, b) => a + b, 0) / win20.length;
        variance = win20.reduce((a, b) => a + (b - mean) ** 2, 0) / win20.length;
        z = (v - mean) / Math.max(Math.sqrt(variance), p.noise);
      }
      const win10 = history.slice(-9).map(r => r[k]).filter(x => !Number.isNaN(x));
      if (!Number.isNaN(v)) win10.push(v);
      let flat = false;
      if (win10.length >= 10 && k !== "flow") {
        const m10 = win10.reduce((a, b) => a + b, 0) / win10.length;
        const v10 = win10.reduce((a, b) => a + (b - m10) ** 2, 0) / win10.length;
        if (v10 < 1e-7) {
          variance = v10;
          flat = true;
        }
      }
      row.zScores[k] = z;
      row.variances[k] = variance;
      row.flatlineFlags[k] = flat;

      const s = Number.isNaN(v) ? 0 : evalState(k, v);
      row.states[k] = s;
      const prev = lastSt[k] || 0;
      if (!silent && !Number.isNaN(v)) {
        if (s > prev) pushAlert(s === 2 ? "s2" : "s1", `${p.n} ${s === 2 ? "CRITICAL BREACH" : "Permissible Band Warning"} at ${fmt(k, v)} [${node.id}]`);
        else if (s === 0 && prev > 0) pushAlert("s0", `${p.n} recovered to BIS Acceptable range (${fmt(k, v)})`);
      }
      lastSt[k] = s;
      wqi += p.w * (Number.isNaN(v) ? 100 : subScore(k, v));
    }

    row.q = Math.max(0, Math.min(100, wqi));
    history.push(row);
    if (history.length > 120) history.shift();

    if (!silent) {
      totalGenerated++;
      if (wanOutage) {
        sdQueue.push({ ts: row.t.toISOString(), ph: row.ph, temp: row.temp, tur: row.tur, tds: row.tds, do: row.do, orp: row.orp, chl: row.chl, flow: row.flow });
      } else {
        totalDelivered++;
      }
    }

    const diag = computeDiagnostics(row);
    if (diag.flatlineParam && !wiperAutoFired && wiperEndMs <= Date.now()) {
      wiperAutoFired = true;
      startWiper(5);
    } else if (!diag.flatlineParam) {
      wiperAutoFired = false;
    }

    if (autoMode) {
      const flowLow = !Number.isNaN(row.flow) && row.flow < 15;
      const nonFlatS2 = Object.keys(PARAMS).some(k => row.states[k] === 2 && k !== diag.flatKey);
      valveDiverted = nonFlatS2 || (row.q < 60 && !diag.flatlineParam);
      dosingPct = flowLow ? 0 : Math.min(100, Math.max(10, Math.round(15 + (Number.isNaN(row.tur) ? 0 : row.tur) * 12)));
      blowerPct = flowLow ? 0 : Math.min(100, Math.max(25, Math.round(!Number.isNaN(row.do) && row.do < 5.5 ? 85 : 45)));
    }
  }

  function startWiper(sec = 5) {
    wiperEndMs = Date.now() + sec * 1000;
    updateWiperUI();
  }

  function updateWiperUI() {
    const remMs = wiperEndMs - Date.now();
    if (remMs > 0) {
      const rem = Math.ceil(remMs / 1000);
      $("#wiperStatus").textContent = `CLEANING ACTIVE (${rem}s remaining) — Mechanical wiper & air-blast running…`;
      $("#wiperBtn").disabled = true;
    } else if (wiperEndMs > 0) {
      wiperEndMs = 0;
      $("#wiperStatus").textContent = "Cleaning cycle complete. Biofouling cleared.";
      if (simScenario === "biofouling") {
        simScenario = "normal";
        $("#simScenario").value = "normal";
        simT = 0;
        toast("Wiper cycle cleared pH biofouling fault!");
      }
      appendLedger("ACTUATOR_CLEAN", "5s optical probe wiper cycle completed; biofouling cleared");
      if (history.length) renderAutomation(history[history.length - 1]);
    }
  }
  setInterval(updateWiperUI, 250);

  async function fetchUsgs(siteId) {
    setConn("amber", "Syncing USGS…");
    const url = `https://waterservices.usgs.gov/nwis/iv/?format=json&sites=${encodeURIComponent(siteId)}&parameterCd=00400,00010,63680,00095,00300,00060&siteStatus=all`;
    try {
      const ctrl = new AbortController();
      const t = setTimeout(() => ctrl.abort(), 7000);
      const res = await fetch(url, { signal: ctrl.signal });
      clearTimeout(t);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const json = await res.json();
      const tsList = json?.value?.timeSeries || [];
      if (!tsList.length) throw new Error("No telemetry");
      const fallback = USGS_CACHE[siteId] || USGS_CACHE["01646500"];
      const parsed = { ...fallback, id: siteId, name: tsList[0].sourceInfo?.siteName || fallback.name, isFallback: false };
      const map = { "00400": "ph", "00010": "temp", "63680": "tur", "00095": "sc", "00300": "do", "00060": "flowCfs" };
      for (const ts of tsList) {
        const key = map[ts.variable?.variableCode?.[0]?.value];
        const vals = ts.values?.[0]?.value || [];
        const last = vals[vals.length - 1];
        if (key && last && !isNaN(parseFloat(last.value)) && parseFloat(last.value) > -9999) {
          parsed[key] = parseFloat(last.value);
        }
      }
      usgsLiveBase = parsed;
      sourceLabel = `USGS Live (${siteId})`;
      setConn("green", "LIVE USGS API");
    } catch (_) {
      const fb = USGS_CACHE[siteId] || USGS_CACHE["01646500"];
      usgsLiveBase = { ...fb, id: siteId, isFallback: true };
      sourceLabel = `USGS Cached Snapshot (${siteId})`;
      setConn("amber", "USGS Cached Snapshot");
      toast("USGS offline/CORS fallback — loaded verified real-world snapshot.");
    }
    history.length = 0;
    for (let i = 0; i < 20; i++) runTelemetryTick(null, true);
    renderAll();
  }

  async function runEsp32PollOnce(url, myEpoch, manual) {
    if (myEpoch !== espEpoch || mode !== "esp32") return;
    if (!url || (!url.startsWith("/") && !/^https?:\/\//i.test(url))) {
      espLastPollOk = false;
      $("#espStatusTxt").textContent = "Unreachable (Invalid URL) — Streaming Sparkplug B simulated fallback";
      sourceLabel = "ESP32-S3 Sparkplug B Fallback";
      setConn("amber", "Sparkplug B Sim");
      return;
    }
    const ctrl = new AbortController();
    espActiveAbort = ctrl;
    const t = setTimeout(() => ctrl.abort(), 3500);
    try {
      const res = await fetch(url, { signal: ctrl.signal });
      clearTimeout(t);
      if (myEpoch !== espEpoch || mode !== "esp32") return;
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (myEpoch !== espEpoch || mode !== "esp32") return;
      $("#espStatusTxt").textContent = `Connected to ${url} (${fmtTime(new Date())})`;
      $("#espRawBox").textContent = JSON.stringify(data);
      sourceLabel = `ESP32-S3 Live (${url})`;
      if (data.plc) {
        autoMode = data.plc.mode === "AUTO";
        valveDiverted = Boolean(data.plc.valveDiverted);
        dosingPct = data.plc.dosingPct ?? dosingPct;
        blowerPct = data.plc.blowerPct ?? blowerPct;
      }
      runTelemetryTick(data, false);
      renderAll();
      espLastPollOk = true;
      if (!manual || espPendingCount <= 1) setConn("green", "LIVE ESP32-S3");
    } catch (err) {
      clearTimeout(t);
      if ((err && err.name === "AbortError") && myEpoch !== espEpoch) return;
      if (myEpoch !== espEpoch || mode !== "esp32") return;
      espLastPollOk = false;
      $("#espStatusTxt").textContent = `Unreachable (${err.message}) — Streaming Sparkplug B simulated fallback`;
      sourceLabel = "ESP32-S3 Sparkplug B Fallback";
      setConn("amber", "Sparkplug B Sim");
    } finally {
      if (espActiveAbort === ctrl) espActiveAbort = null;
    }
  }

  function testEsp32(manual = true) {
    const url = $("#espEndpoint").value.trim();
    const myEpoch = espEpoch;
    if (manual) {
      espLastPollOk = false;
      setConn("amber", "Polling Node…");
    }
    espPendingCount++;
    resetPollTimer();
    espQueue = espQueue.then(async () => {
      try {
        await runEsp32PollOnce(url, myEpoch, manual);
      } finally {
        espPendingCount = Math.max(0, espPendingCount - 1);
        if (myEpoch === espEpoch && mode === "esp32" && espPendingCount === 0 && espLastPollOk) {
          setConn("green", "LIVE ESP32-S3");
        }
      }
    });
    return espQueue;
  }

  function resetPollTimer() {
    if (pollTimerId !== null) clearInterval(pollTimerId);
    pollTimerId = setInterval(() => {
      if (paused) return;
      if (mode === "esp32") {
        void testEsp32(false);
      } else {
        runTelemetryTick(null, false);
        renderAll();
      }
    }, 1500);
  }

  function setConn(color, text) {
    $("#connPulse").className = "pulse-dot" + (color === "amber" ? " amber" : color === "red" ? " red" : "");
    $("#connText").textContent = text;
    $("#connBadge").className = "badge " + (color === "amber" ? "b-s1" : color === "red" ? "b-s2" : "b-s0");
  }

  function renderAll() {
    const latest = history[history.length - 1];
    if (!latest) return;
    const diag = computeDiagnostics(latest);

    const bad = [], warn = [];
    for (const k of Object.keys(PARAMS)) {
      if (latest.states[k] === 2) bad.push(PARAMS[k].n);
      else if (latest.states[k] === 1) warn.push(PARAMS[k].n);
    }
    const vb = $("#bisVerdictBadge");
    if (bad.length) {
      vb.className = "badge b-s2"; vb.textContent = "BIS IS 10500:2012 — Non-Compliant";
      $("#execHeadline").textContent = `Critical Breach: ${bad.join(", ")} exceeded BIS Permissible limits at ${PLANT_NODES[activeNodeIdx].id}.`;
    } else if (warn.length) {
      vb.className = "badge b-s1"; vb.textContent = "BIS IS 10500:2012 — Permissible Only";
      $("#execHeadline").textContent = `Warning: ${warn.join(", ")} in Permissible band at ${PLANT_NODES[activeNodeIdx].id} (${PLANT_NODES[activeNodeIdx].name}).`;
    } else {
      vb.className = "badge b-s0"; vb.textContent = "BIS IS 10500:2012 — Acceptable";
      $("#execHeadline").textContent = `All 8 industrial parameters are BIS Acceptable at ${PLANT_NODES[activeNodeIdx].name}.`;
    }
    $("#aiQuickBadge").textContent = `AI: ${diag.title}`;
    $("#aiQuickBadge").className = `badge ${diag.badgeClass}`;
    $("#sourceTag").textContent = sourceLabel;

    const q = Math.round(latest.q);
    const band = q >= 85 ? "Good" : q >= 60 ? "Fair" : "Poor";
    const col = q >= 85 ? "var(--s0)" : q >= 60 ? "var(--s1)" : "var(--s2)";
    $("#wqiVal").textContent = q;
    $("#wqiBand").textContent = band;
    $("#wqiBand").style.color = col;
    $("#wqiArc").style.stroke = col;
    $("#wqiArc").style.strokeDashoffset = (314.16 * (1 - q / 100)).toFixed(1);

    const lwtTxt = wanOutage ? "LWT OFFLINE" : "LWT ONLINE";
    const lwtCls = wanOutage ? "b-s2" : "b-s0";
    $("#topoGrid").innerHTML = PLANT_NODES.map((n, idx) => `
      <button type="button" class="topo-node ${idx === activeNodeIdx ? "active" : ""}" data-node="${idx}">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
          <strong class="mono" style="font-size:11.5px;">${n.id}</strong>
          <span class="badge ${lwtCls}" style="font-size:9.5px;">${lwtTxt}</span>
        </div>
        <div style="font-weight:700; font-size:12.5px;">${n.name}</div>
        <div style="font-size:11px; color:var(--muted); margin-top:2px;">Stage: ${n.stage}</div>
      </button>`).join("");

    const prev = history[history.length - 2] || latest;
    $("#cardsGrid").innerHTML = Object.keys(PARAMS).map(k => {
      const p = PARAMS[k], v = latest[k], s = latest.states[k];
      const valStr = Number.isNaN(v) ? "--" : v.toFixed(p.d);
      const delta = (Number.isNaN(v) || Number.isNaN(prev[k])) ? 0 : (v - prev[k]);
      const stTxt = s === 0 ? "Acceptable" : s === 1 ? "Permissible" : "Critical";
      return `
        <button type="button" class="t-card" data-param="${k}" aria-pressed="${selectedParam === k}">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <span style="font-size:11.5px; font-weight:700; color:var(--muted); text-transform:uppercase;">${p.n}</span>
            <span class="badge b-s${s}">${stTxt}</span>
          </div>
          <div class="t-val mono">${valStr}<span class="t-unit">${p.u}</span></div>
          <div style="font-size:10.5px; color:var(--muted);">${p.dual}</div>
          <div class="t-meta mono"><span>Δ ${delta >= 0 ? "+" : ""}${delta.toFixed(p.d)}</span><span>z: ${latest.zScores[k].toFixed(1)}</span></div>
        </button>`;
    }).join("");

    $("#aiConfBadge").textContent = `Conf: ${diag.conf}%`;
    $("#aiClassTitle").textContent = diag.title;
    $("#aiClassRec").textContent = diag.rec;
    $("#mahalVal").textContent = diag.mahal.toFixed(2);
    $("#flatlineVal").textContent = diag.flatlineParam || "None";
    $("#aiSensorTbody").innerHTML = diag.perSensor.map(r => `
      <tr>
        <td><strong>${r.name}</strong></td>
        <td class="mono">${r.z >= 0 ? "+" : ""}${r.z.toFixed(2)}</td>
        <td class="mono">${r.v.toExponential(1)}</td>
        <td><span class="badge ${r.diag === "NORMAL" ? "b-s0" : r.diag.includes("FLATLINE") ? "b-s1" : "b-s2"}">${r.diag}</span></td>
      </tr>`).join("");

    $("#forecastTbody").innerHTML = Object.keys(PARAMS).map(k => {
      const p = PARAMS[k], fc = forecastParam(k);
      const breach30 = evalState(k, fc.f30) === 2, breach60 = evalState(k, fc.f60) === 2;
      const eta = latest.states[k] === 2 ? "BREACHED" : breach30 ? "< 30 min" : breach60 ? "30–60 min" : "Safe (>60m)";
      return `
        <tr>
          <td><strong>${p.n}</strong></td>
          <td class="mono">${fmt(k, latest[k])}</td>
          <td class="mono">${fc.slopePerMin >= 0 ? "+" : ""}${fc.slopePerMin.toFixed(p.d + 1)}/m</td>
          <td class="mono" style="color: var(--ai); font-weight:700;">${fmt(k, fc.f30)}</td>
          <td class="mono" style="color: var(--ai);">${fmt(k, fc.f60)}</td>
          <td><span class="badge ${eta.includes("Safe") ? "b-s0" : "b-s2"}">${eta}</span></td>
        </tr>`;
    }).join("");

    const regLocked = rbac === "regulator";
    $("#simScenario").disabled = regLocked;
    $("#simResetBtn").disabled = regLocked;
    $("#outageBtn").disabled = regLocked;
    $("#tamperBtn").disabled = regLocked;

    renderAlerts();
    renderAutomation(latest);
    renderProtocols(latest);
    drawChart();
  }

  function renderAlerts() {
    const canAck = rbac === "operator";
    $("#alertLogList").innerHTML = alerts.length ? alerts.map(a => `
      <li class="log-item ${a.level}">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
          <span class="mono" style="color:var(--muted);">${fmtTime(a.t)} • Webhook: 200 OK</span>
          ${a.ack
            ? `<span class="badge b-s0">ACK by ${esc(a.ackBy)}</span>`
            : `<button class="btn" style="padding:3px 8px; font-size:11px;" data-ack="${esc(a.id)}" ${canAck ? "" : "disabled"}>Acknowledge</button>`}
        </div>
        <div><strong>${esc(a.msg)}</strong></div>
      </li>`).join("")
      : `<li class="log-item">No threshold breaches or anomalies recorded yet.</li>`;
  }

  function renderAutomation(latest) {
    const locked = rbac !== "operator";
    $("#rbacLockBadge").textContent = locked ? `Locked (${rbac.toUpperCase()})` : "Unlocked (Plant Operator)";
    $("#rbacLockBadge").className = "badge " + (locked ? "b-s1" : "b-s0");

    $("#overrideBtn").textContent = autoMode ? "AUTO SCADA" : "MANUAL OVERRIDE";
    $("#overrideBtn").className = "btn " + (autoMode ? "btn-primary" : "btn-danger");
    $("#overrideBtn").disabled = locked;

    $("#valveBtn").textContent = valveDiverted ? "DIVERTED → Equalization Tank" : "Normal Outfall";
    $("#valveBtn").className = "btn " + (valveDiverted ? "btn-danger" : "btn-primary");
    $("#valveBtn").disabled = locked || autoMode;

    const flowLow = !Number.isNaN(latest.flow) && latest.flow < 15;
    $("#dosingSlider").value = dosingPct;
    $("#dosingSlider").disabled = locked || autoMode || dryRunActive || flowLow;
    $("#dosingVal").textContent = `${dosingPct}%`;

    $("#blowerSlider").value = blowerPct;
    $("#blowerSlider").disabled = locked || autoMode || dryRunActive || flowLow;
    $("#blowerVal").textContent = `${blowerPct}%`;

    $("#wiperBtn").disabled = locked || wiperEndMs > Date.now();
    $("#testDryRunBtn").disabled = locked;
    $("#dryRunTxt").textContent = flowLow
      ? `INTERLOCK TRIPPED (Flow ${latest.flow.toFixed(1)} < 15 m³/h) — Pumps Forced OFF`
      : `Flow ${Number.isNaN(latest.flow) ? "--" : latest.flow.toFixed(1)} m³/h ≥ 15 m³/h — Pumps Permitted`;
    $("#wdtCounter").textContent = `HB #${wdtBeat}`;
  }

  function renderProtocols(latest) {
    $("#wanStatus").textContent = wanOutage ? "OFFLINE (SD BUFFER)" : "ONLINE (4G LTE)";
    $("#wanStatus").style.color = wanOutage ? "var(--s2)" : "var(--s0)";
    $("#sdQueueVal").textContent = `${sdQueue.length} pkts`;
    const pct = ((totalDelivered / Math.max(1, totalGenerated)) * 100).toFixed(1);
    $("#capturePct").textContent = `${pct}%`;
    $("#capturePct").style.color = parseFloat(pct) >= 85 ? "var(--s0)" : "var(--s2)";

    const fmtSel = $("#protoSelect").value;
    let payload;
    if (fmtSel === "cpcb") {
      payload = {
        stationId: "UP_GN_AQUASENSE_01",
        node: PLANT_NODES[activeNodeIdx].id,
        timestamp: latest.t.toISOString(),
        parameters: {
          pH: +latest.ph.toFixed(2), Temp_C: +latest.temp.toFixed(1),
          Turbidity_NTU: +latest.tur.toFixed(2), TDS_mgL: Math.round(latest.tds),
          DO_mgL: +latest.do.toFixed(2), ORP_mV: Math.round(latest.orp),
          FreeChlorine_mgL: +latest.chl.toFixed(2), Flow_m3h: +latest.flow.toFixed(1)
        },
        tamperSeal: doorTampered ? "BREACHED" : "INTACT",
        wqi: Math.round(latest.q)
      };
    } else {
      payload = {
        topic: "spBv1.0/AquaSense_UP/DDATA/ESP32S3_GN01/MODBUS_01",
        timestamp: latest.t.getTime(),
        seq: wdtBeat % 256,
        lwtStatus: wanOutage ? "OFFLINE" : "ONLINE",
        metrics: [
          { name: "pH", dataType: "Float", value: +latest.ph.toFixed(2) },
          { name: "Turbidity_NTU", dataType: "Float", value: +latest.tur.toFixed(2) },
          { name: "TDS_mgL", dataType: "Int32", value: Math.round(latest.tds) },
          { name: "DO_mgL", dataType: "Float", value: +latest.do.toFixed(2) },
          { name: "Valve_Diverted", dataType: "Boolean", value: valveDiverted }
        ]
      };
    }
    $("#protoBox").textContent = JSON.stringify(payload, null, 2);
  }

  function renderCalibration() {
    const canCal = rbac === "operator" || rbac === "auditor";
    $("#calSubmitBtn").disabled = !canCal;
    $("#calTbody").innerHTML = calRecords.map(r => `
      <tr>
        <td><strong>${esc(r.name)}</strong></td><td>${esc(r.sched)}</td>
        <td class="mono">${esc(r.maxDev)}</td><td class="mono">${esc(r.last)}</td>
        <td class="mono">${r.fails}</td>
        <td><span class="badge ${r.status.includes("MANDATORY") ? "b-s2" : "b-s0"}">${esc(r.status)}</span></td>
      </tr>`).join("");
  }

  function renderLedger() {
    $("#ledgerTbody").innerHTML = ledger.map(b => `
      <tr>
        <td>#${b.block}</td><td>${esc(b.ts.slice(11, 19))}Z</td><td>${esc(b.actor)}</td>
        <td style="font-family:system-ui;"><strong>${esc(b.action)}</strong> — ${esc(b.details)}</td>
        <td>${esc(b.prevHash.slice(0, 10))}…</td>
        <td style="color:var(--accent); font-weight:700;">${esc(b.hash.slice(0, 14))}…</td>
      </tr>`).join("");
  }

  function drawChart(forceCanvas = null) {
    const canvas = forceCanvas || $("#mainChart");
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || (forceCanvas ? 760 : 0);
    const h = canvas.clientHeight || (forceCanvas ? 260 : 0);
    if (w === 0 || h === 0) return;
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const p = PARAMS[selectedParam];
    const slice = history.slice(-60);
    if (slice.length < 2) return;
    const fc = forecastParam(selectedParam);
    if (!forceCanvas) {
      $("#chartTitle").textContent = `${p.n} Telemetry (${slice.length} pts) & 30-Min Predictive Forecast`;
      $("#forecastBadges").textContent = `+30m: ${fmt(selectedParam, fc.f30)} | +60m: ${fmt(selectedParam, fc.f60)}`;
    }

    const cs = getComputedStyle(document.documentElement);
    const gv = name => cs.getPropertyValue(name).trim() || "#0b7a75";

    const vals = slice.map(r => r[selectedParam]).filter(x => !Number.isNaN(x));
    let lo = Math.min(p.accLo, p.permLo, ...vals);
    let hi = Math.max(p.accHi, p.permHi, ...vals);
    if (hi - lo < 1e-6) { lo -= 1; hi += 1; }
    const pad = (hi - lo) * 0.14;
    lo -= pad; hi += pad;

    const L = 46, R = 16, T = 16, B = 24;
    const pW = w - L - R, pH = h - T - B, histW = pW * 0.80;
    const xOf = i => L + (i / (slice.length - 1)) * histW;
    const yOf = v => T + pH - ((v - lo) / (hi - lo)) * pH;

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = gv("--band");
    const yAccHi = Math.max(T, Math.min(T + pH, yOf(p.accHi)));
    const yAccLo = Math.max(T, Math.min(T + pH, yOf(p.accLo)));
    ctx.fillRect(L, yAccHi, pW, yAccLo - yAccHi);

    ctx.strokeStyle = gv("--grid"); ctx.fillStyle = gv("--muted"); ctx.font = "10.5px monospace";
    for (let i = 0; i <= 4; i++) {
      const v = lo + (i / 4) * (hi - lo), y = yOf(v);
      ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(w - R, y); ctx.stroke();
      ctx.fillText(v.toFixed(p.d > 1 ? 1 : 0), 4, y + 3);
    }

    ctx.strokeStyle = gv("--accent"); ctx.lineWidth = 2.4; ctx.beginPath();
    const pts = [];
    slice.forEach((r, i) => {
      const val = Number.isNaN(r[selectedParam]) ? p.base : r[selectedParam];
      const x = xOf(i), y = yOf(val);
      pts.push({ x, y, r });
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    });
    ctx.stroke();
    if (!forceCanvas) chartPts = pts;

    const lastPt = pts[pts.length - 1];
    const fcX = w - R, fcY = Math.max(T, Math.min(T + pH, yOf(fc.f30)));
    ctx.setLineDash([6, 4]); ctx.strokeStyle = gv("--ai"); ctx.lineWidth = 2.2;
    ctx.beginPath(); ctx.moveTo(lastPt.x, lastPt.y); ctx.lineTo(fcX, fcY); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = gv("--ai"); ctx.beginPath(); ctx.arc(fcX - 3, fcY, 4, 0, Math.PI * 2); ctx.fill();

    if (!forceCanvas && hoverIdx >= 0 && hoverIdx < chartPts.length) {
      const hp = chartPts[hoverIdx];
      ctx.strokeStyle = gv("--muted"); ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(hp.x, T); ctx.lineTo(hp.x, T + pH); ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  function exportCsv() {
    if (!history.length) return;
    const hdr = ["Timestamp", ...Object.keys(PARAMS), "WQI"];
    const rows = history.map(r => [r.t.toISOString(), ...Object.keys(PARAMS).map(k => (Number.isNaN(r[k]) ? "" : r[k].toFixed(PARAMS[k].d))), Math.round(r.q)].join(","));
    const blob = new Blob([[hdr.join(","), ...rows].join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `AquaSense_SCADA_${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    toast("Exported live SCADA CSV dataset.");
  }

  function openPdfReport() {
    const latest = history[history.length - 1];
    if (!latest) return;
    const diag = computeDiagnostics(latest);
    const offscreen = document.createElement("canvas");
    drawChart(offscreen);
    const chartImg = offscreen.toDataURL("image/png");
    const q = Math.round(latest.q);
    const latestHash = ledger.length ? ledger[0].hash : "0".repeat(64);
    const pct = ((totalDelivered / Math.max(1, totalGenerated)) * 100).toFixed(1);

    const paramRows = Object.keys(PARAMS).map(k => {
      const p = PARAMS[k], s = latest.states[k];
      return `<tr><td><strong>${p.n}</strong></td><td class="mono">${fmt(k, latest[k])}</td><td class="mono">${p.dual}</td><td class="mono">${latest.zScores[k].toFixed(2)}</td><td>${s === 0 ? "Acceptable" : s === 1 ? "Permissible" : "NON-COMPLIANT"}</td></tr>`;
    }).join("");

    const alertRows = alerts.slice(0, 6).map(a =>
      `<tr><td class="mono">${fmtTime(a.t)}</td><td>${a.level.toUpperCase()}</td><td>${esc(a.msg)}</td><td>${a.ack ? esc(a.ackBy) : "Pending"}</td></tr>`
    ).join("") || `<tr><td colspan="4">No active breaches recorded.</td></tr>`;

    const calRows = calRecords.map(r =>
      `<tr><td>${esc(r.name)}</td><td>${esc(r.last)}</td><td>${r.fails}</td><td>${esc(r.status)}</td></tr>`
    ).join("");

    $("#pdfSheet").innerHTML = `
      <div style="border-bottom: 3px solid #0b7a75; padding-bottom: 10px; margin-bottom: 14px; display:flex; justify-content:space-between;">
        <div>
          <h1 style="font-size:20px; margin:0;">AquaSense Industrial SCADA v4.0 — Live Compliance Report</h1>
          <div style="font-size:11px; color:#475569;">BIS IS 10500:2012 &amp; CPCB OCEMS</div>
        </div>
        <div style="font-size:22px; font-weight:800;">${q} / 100</div>
      </div>
      <table><tbody>
        <tr><td><strong>Data Source</strong></td><td>${esc(sourceLabel)}</td><td><strong>Capture %</strong></td><td>${pct}%</td></tr>
        <tr><td><strong>Active Plant Node</strong></td><td>${PLANT_NODES[activeNodeIdx].id} — ${PLANT_NODES[activeNodeIdx].name}</td><td><strong>AI Diagnostics</strong></td><td>${esc(diag.title)} (${diag.conf}% conf)</td></tr>
        <tr><td><strong>Tamper Seal</strong></td><td>${doorTampered ? "BREACHED" : "INTACT"}</td><td><strong>Latest SHA-256 Ledger: </strong></td><td class="mono" style="font-size:10px;"> ${esc(latestHash)} </td></tr>
      </tbody></table>
      <h2 style="font-size:13px;">1. Live 8-Parameter BIS IS 10500:2012 Compliance Matrix</h2>
      <table><thead><tr><th>Parameter</th><th>Live Reading</th><th>Thresholds</th><th>Z-Score</th><th>Status</th></tr></thead><tbody>${paramRows}</tbody></table>
      <h2 style="font-size:13px;">2. Live Telemetry &amp; 30-Minute Predictive Forecast</h2>
      <div style="border:1px solid #cbd5e1; padding:6px; margin-bottom:14px;"><img src="${chartImg}" style="width:100%; height:auto; display:block;" alt="Live Chart"></div>
      <h2 style="font-size:13px;">3. Recent Escalation &amp; Acknowledgment Audit Log</h2>
      <table><thead><tr><th>Time</th><th>Level</th><th>Event</th><th>Ack</th></tr></thead><tbody>${alertRows}</tbody></table>
      <h2 style="font-size:13px;">4. CPCB July 2025 Calibration Summary</h2>
      <table><thead><tr><th>Sensor</th><th>Last Check</th><th>Fails</th><th>Status</th></tr></thead><tbody>${calRows}</tbody></table>
    `;
    $("#pdfModal").classList.add("open");
  }

  // Event Bindings
  $$(".nav-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      $$(".nav-tab").forEach(b => { b.classList.remove("active"); b.setAttribute("aria-selected", "false"); });
      btn.classList.add("active"); btn.setAttribute("aria-selected", "true");
      ["tab1", "tab2", "tab3", "tab4"].forEach(id => $(`#${id}`).classList.toggle("hidden", id !== btn.dataset.tab));
      if (btn.dataset.tab === "tab1") drawChart();
    });
  });

  $("#themeBtn").addEventListener("click", () => {
    document.documentElement.dataset.theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    drawChart();
  });

  $("#rbacSelect").addEventListener("change", e => {
    rbac = e.target.value;
    renderCalibration();
    renderAll();
    toast(`RBAC Role switched to ${e.target.options[e.target.selectedIndex].text}`);
  });

  $("#modeSelect").addEventListener("change", e => {
    mode = e.target.value;
    espEpoch++;
    if (espActiveAbort) { try { espActiveAbort.abort(); } catch (_) {} espActiveAbort = null; }
    $("#bar-usgs").classList.toggle("hidden", mode !== "usgs");
    $("#bar-esp32").classList.toggle("hidden", mode !== "esp32");
    $("#bar-sim").classList.toggle("hidden", mode !== "sim");
    resetPollTimer();
    if (mode === "usgs") fetchUsgs($("#usgsStation").value);
    else if (mode === "esp32") {
      $("#espStatusTxt").textContent = "Mode: ESP32-S3 Ready — click Connect / Test Node";
      setConn("amber", "ESP32-S3 Ready");
    } else {
      sourceLabel = `Simulator: ${SIM_SCENARIOS[simScenario].name}`;
      setConn("green", "SIMULATOR 1Hz");
      history.length = 0;
      for (let i = 0; i < 20; i++) runTelemetryTick(null, true);
      renderAll();
    }
  });

  $("#usgsStation").addEventListener("change", e => fetchUsgs(e.target.value));
  $("#syncUsgsBtn").addEventListener("click", () => fetchUsgs(usgsLiveBase.id));
  $("#loadUsgsBtn").addEventListener("click", () => {
    const id = $("#customUsgs").value.trim();
    if (!/^\d{8,10}$/.test(id)) return toast("Enter a valid 8-digit USGS Station ID.");
    fetchUsgs(id);
  });

  $("#espEndpoint").addEventListener("input", () => {
    espEpoch++;
    if (espActiveAbort) { try { espActiveAbort.abort(); } catch (_) {} espActiveAbort = null; }
  });
  $("#espTestBtn").addEventListener("click", () => testEsp32(true));
  $("#simScenario").addEventListener("change", e => {
    if (rbac === "regulator") return;
    simScenario = e.target.value;
    simT = simScenario === "normal" ? 0 : 1;
    sourceLabel = `Simulator: ${SIM_SCENARIOS[simScenario].name}`;
    pushAlert("s0", `Scenario switched to ${SIM_SCENARIOS[simScenario].name}`);
    apiFetch("/api/simulator/scenario", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scenario: simScenario, nodeId: PLANT_NODES[activeNodeIdx].id, actor: rbac })
    });
    renderAll();
  });
  $("#simResetBtn").addEventListener("click", () => {
    if (rbac === "regulator") return;
    history.length = 0; alerts = []; simF = 0;
    for (let i = 0; i < 20; i++) runTelemetryTick(null, true);
    renderAll();
    toast("Telemetry buffer reset.");
  });

  $("#pauseBtn").addEventListener("click", e => { paused = !paused; e.target.textContent = paused ? "Resume" : "Pause"; });
  $("#csvBtn").addEventListener("click", exportCsv);
  $("#pdfBtn").addEventListener("click", openPdfReport);
  $("#closePdfBtn").addEventListener("click", () => $("#pdfModal").classList.remove("open"));
  $("#printNowBtn").addEventListener("click", () => window.print());

  $("#topoGrid").addEventListener("click", e => {
    const btn = e.target.closest("[data-node]");
    if (!btn) return;
    activeNodeIdx = parseInt(btn.dataset.node, 10);
    history = nodeHistories[activeNodeIdx];
    if (history.length < 20) {
      for (let i = history.length; i < 20; i++) runTelemetryTick(null, true);
    }
    apiFetch(`/api/nodes/${PLANT_NODES[activeNodeIdx].id}/select`, { method: "POST" });
    renderAll();
  });

  function updatePlumeEta() {
    const d = parseFloat($("#plumeDist").value) || 1;
    let v = parseFloat($("#plumeVel").value);
    if (!v || v <= 0) v = 0.5;
    $("#plumeEtaOut").textContent = `ETA: ${Math.round((d * 1000) / (v * 60))} min`;
  }
  $("#plumeDist").addEventListener("input", updatePlumeEta);
  $("#plumeVel").addEventListener("input", updatePlumeEta);

  $("#cardsGrid").addEventListener("click", e => {
    const c = e.target.closest("[data-param]");
    if (!c) return;
    selectedParam = c.dataset.param;
    resetPollTimer();
    renderAll();
  });
  $("#mainChart").addEventListener("mousemove", e => {
    if (!chartPts.length) return;
    const rect = e.target.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    let best = 0, dist = Infinity;
    chartPts.forEach((pt, i) => { const d = Math.abs(pt.x - mx); if (d < dist) { dist = d; best = i; } });
    hoverIdx = best;
    const pt = chartPts[best];
    $("#chartHover").textContent = `${fmtTime(pt.r.t)} • ${fmt(selectedParam, pt.r[selectedParam])}`;
    drawChart();
  });
  $("#mainChart").addEventListener("mouseleave", () => { hoverIdx = -1; $("#chartHover").textContent = "Hover chart to inspect"; drawChart(); });

  $("#alertLogList").addEventListener("click", e => {
    const btn = e.target.closest("[data-ack]");
    if (!btn || rbac !== "operator") return;
    const item = alerts.find(a => String(a.id) === btn.dataset.ack);
    if (!item) return;
    item.ack = true; item.ackBy = "Plant Operator";
    const note = $("#ackNoteInput").value.trim() || "Verified on SCADA";
    $("#ackNoteInput").value = "";
    appendLedger("ALERT_ACK", `${item.msg} | Note: ${note}`);
    renderAlerts();
    toast("Alert acknowledged & chained to SHA-256 ledger.");
  });

  $("#overrideBtn").addEventListener("click", () => {
    if (rbac !== "operator") return;
    autoMode = !autoMode;
    appendLedger("MODE_CHANGE", `PLC switched to ${autoMode ? "AUTO SCADA" : "MANUAL OVERRIDE"}`);
    apiFetch("/api/control", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, mode: autoMode ? "AUTO" : "MANUAL" })
    });
    renderAll();
  });
  $("#valveBtn").addEventListener("click", () => {
    if (rbac !== "operator" || autoMode) return;
    valveDiverted = !valveDiverted;
    appendLedger("VALVE_ACTUATION", `XV-101 set to ${valveDiverted ? "Equalization Tank" : "Normal Outfall"}`);
    apiFetch("/api/control", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, valveDiverted })
    });
    renderAll();
  });
  $("#dosingSlider").addEventListener("input", e => { dosingPct = parseInt(e.target.value, 10); $("#dosingVal").textContent = `${dosingPct}%`; });
  $("#blowerSlider").addEventListener("input", e => { blowerPct = parseInt(e.target.value, 10); $("#blowerVal").textContent = `${blowerPct}%`; });
  $("#wiperBtn").addEventListener("click", () => {
    if (rbac !== "operator") return;
    startWiper(5);
    toast("5-second optical probe wiper & air-blast cycle initiated.");
  });
  $("#testDryRunBtn").addEventListener("click", e => {
    if (rbac !== "operator") return;
    dryRunActive = !dryRunActive;
    e.target.textContent = dryRunActive ? "Restore Normal Flow" : "Test Low-Flow Fault";
    if (dryRunActive) {
      dosingPct = 0; blowerPct = 0;
      pushAlert("s2", "DRY-RUN INTERLOCK TRIPPED: Flow < 15 m³/h — Dosing & Blower forced OFF");
      appendLedger("INTERLOCK_TRIP", "Dry-Run protection activated (Flow < 15 m³/h)");
    }
    apiFetch("/api/control", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, dryRunTest: dryRunActive })
    });
    if (history.length) {
      history[history.length - 1].flow = dryRunActive ? 8.2 : 84.0;
      history[history.length - 1].states.flow = evalState("flow", history[history.length - 1].flow);
    }
    renderAll();
  });

  $("#outageBtn").addEventListener("click", async e => {
    if (rbac === "regulator") return;
    wanOutage = !wanOutage;
    e.target.textContent = wanOutage ? "Restore 4G/WAN Link" : "Simulate 4G/WAN Outage";
    const flushedCount = (!wanOutage && sdQueue.length) ? sdQueue.length : 0;
    if (flushedCount > 0) {
      totalDelivered += flushedCount;
      sdQueue = [];
      toast(`4G Restored — Replayed ${flushedCount} buffered SD packets chronologically!`);
    }
    renderAll();
    if (flushedCount > 0) {
      await appendLedger("STORE_FORWARD_FLUSH", `Replayed ${flushedCount} buffered packets to CPCB cloud`);
    }
    await apiFetch("/api/outage", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, online: !wanOutage })
    });
    renderAll();
  });
  $("#protoSelect").addEventListener("change", () => { if (history.length) renderProtocols(history[history.length - 1]); });

  $("#calForm").addEventListener("submit", async e => {
    e.preventDefault();
    if (rbac === "regulator") return;
    const key = $("#calParam").value, tech = $("#calTech").value.trim();
    const ref = parseFloat($("#calRef").value), meas = parseFloat($("#calMeas").value);
    const certId = $("#calCertId").value.trim();
    if (isNaN(ref) || isNaN(meas)) return;
    $("#calRef").value = ""; $("#calMeas").value = "";
    const r = await apiFetch("/api/calibration", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, param: key, tech, ref, meas, certId })
    });
    if (r && r.ok) {
      const data = await r.json();
      if (data.fails >= 2) pushAlert("s2", `CPCB JULY 2025: ${data.record.name} failed 2 consecutive checks — MANDATORY RECALIBRATION REQUIRED`);
      await syncCalibrationFromApi();
      await syncLedgerFromApi();
      renderAll();
      toast(`Calibration logged: ${data.status}`);
    }
  });

  $("#tamperBtn").addEventListener("click", async e => {
    if (rbac === "regulator") return;
    doorTampered = !doorTampered;
    e.target.textContent = doorTampered ? "Close Enclosure Door" : "Simulate Enclosure Door Opened";
    e.target.className = "btn " + (doorTampered ? "btn-danger" : "");
    if (doorTampered) {
      pushAlert("s2", "HARDWARE TAMPER ALARM: Enclosure magnetic reed switch opened!");
      toast("TAMPER ALARM: Enclosure opened & logged to SHA-256 ledger!");
    }
    renderAll();
    await apiFetch("/api/tamper", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor: rbac, breached: doorTampered })
    });
    await syncLedgerFromApi();
    renderAll();
  });

  $("#verifyChainBtn").addEventListener("click", async () => {
    const r = await apiFetch("/api/ledger/verify");
    if (r && r.ok) {
      const res = await r.json();
      toast(res.valid ? `Chain Verified: ${res.checkedBlocks}/${res.totalBlocks} SHA-256 blocks 100% tamper-free!` : "INTEGRITY FAILURE DETECTED!");
    }
  });

  window.addEventListener("resize", () => drawChart());

  function updateClock() {
    const now = new Date();
    const ist = now.toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false });
    const utc = now.toISOString().slice(11, 19);
    $("#liveClock").textContent = `${ist} IST | ${utc} UTC`;
  }
  setInterval(updateClock, 1000);
  updateClock();
  updatePlumeEta();
  for (let i = 0; i < 4; i++) {
    const saved = activeNodeIdx;
    activeNodeIdx = i; history = nodeHistories[i];
    for (let j = 0; j < 20; j++) runTelemetryTick(null, true);
    activeNodeIdx = saved; history = nodeHistories[saved];
  }
  (async () => {
    try {
      await Promise.allSettled([
        syncCalibrationFromApi(),
        syncLedgerFromApi()
      ]);
      await fetchUsgs("01646500");
    } finally {
      window.__aquasenseReady = true;
      resetPollTimer();
    }
  })();
})();
</script>
</body>
</html>
"""

app = create_app()
