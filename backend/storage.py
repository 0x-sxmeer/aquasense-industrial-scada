"""Thread-safe SQLite persistence layer for AquaSense Industrial SCADA v4.0."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import CALIBRATION_SPECS, MAX_HISTORY_LEN

GENESIS_HASH = "0" * 64


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Storage:
    """Thread-safe SQLite storage with WAL mode and un-truncated SHA-256 audit ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()

        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()
            self._seed_calibrations()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def is_ready(self) -> bool:
        with self._lock:
            try:
                row = self._conn.execute("SELECT 1").fetchone()
                return row is not None
            except sqlite3.Error:
                return False

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS telemetry_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                ph REAL,
                temp REAL,
                tur REAL,
                tds REAL,
                do REAL,
                orp REAL,
                chl REAL,
                flow REAL,
                q REAL NOT NULL,
                wqi INTEGER NOT NULL,
                states_json TEXT NOT NULL,
                z_json TEXT NOT NULL,
                var_json TEXT NOT NULL,
                ai_json TEXT NOT NULL,
                plc_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_telemetry_node_id
                ON telemetry_history(node_id, id DESC);

            CREATE TABLE IF NOT EXISTS audit_ledger (
                block INTEGER PRIMARY KEY,
                ts TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                hash TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS calibrations (
                key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                sched TEXT NOT NULL,
                max_dev TEXT NOT NULL,
                last_check TEXT NOT NULL,
                fails INTEGER NOT NULL,
                status TEXT NOT NULL,
                last_tech TEXT NOT NULL,
                cert_id TEXT NOT NULL,
                last_ref REAL,
                last_meas REAL
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                node_id TEXT NOT NULL,
                level TEXT NOT NULL,
                msg TEXT NOT NULL,
                ack INTEGER NOT NULL DEFAULT 0,
                ack_by TEXT NOT NULL DEFAULT '',
                ack_note TEXT NOT NULL DEFAULT '',
                ack_ts TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS sd_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                ph REAL,
                temp REAL,
                tur REAL,
                tds REAL,
                do REAL,
                orp REAL,
                chl REAL,
                flow REAL,
                wqi INTEGER NOT NULL,
                tamper_seal TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webhook_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                alert_id TEXT NOT NULL,
                target_url TEXT NOT NULL,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                node_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response_body TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS system_counters (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def _seed_calibrations(self) -> None:
        for spec in CALIBRATION_SPECS.values():
            self._conn.execute(
                """
                INSERT OR IGNORE INTO calibrations (
                    key, name, sched, max_dev, last_check, fails, status,
                    last_tech, cert_id, last_ref, last_meas
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.key,
                    spec.name,
                    spec.sched,
                    spec.max_dev,
                    spec.default_last,
                    0,
                    spec.default_status,
                    "System Seed",
                    "ISO-17025-2026" if spec.key == "nabl" else "",
                    None,
                    None,
                ),
            )
        self._conn.commit()

    # ---------------- System Counters ----------------
    def get_counter(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT v FROM system_counters WHERE k = ?", (key,)
            ).fetchone()
            return str(row["v"]) if row is not None else default

    def set_counter(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO system_counters (k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, str(value)),
            )
            self._conn.commit()

    def set_counters(self, items: dict[str, Any]) -> None:
        with self._lock:
            for key, value in items.items():
                self._conn.execute(
                    "INSERT INTO system_counters (k, v) VALUES (?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (key, str(value)),
                )
            self._conn.commit()

    @staticmethod
    def _finite_or_none(val: Any) -> float | None:
        if val is None:
            return None
        f = float(val)
        return f if math.isfinite(f) else None

    # ---------------- Telemetry History (Node-Isolated, <= 120) ----------------
    def insert_telemetry(
        self,
        node_id: str,
        frame: dict[str, Any],
        max_rows: int = MAX_HISTORY_LEN,
    ) -> None:
        ai = frame["ai"]
        plc = frame["plc"]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO telemetry_history (
                    node_id, ts, ph, temp, tur, tds, do, orp, chl, flow,
                    q, wqi, states_json, z_json, var_json, ai_json, plc_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    frame["ts"],
                    self._finite_or_none(frame["ph"]),
                    self._finite_or_none(frame["temp"]),
                    self._finite_or_none(frame["tur"]),
                    self._finite_or_none(frame["tds"]),
                    self._finite_or_none(frame["do"]),
                    self._finite_or_none(frame["orp"]),
                    self._finite_or_none(frame["chl"]),
                    self._finite_or_none(frame["flow"]),
                    float(frame["q"]),
                    int(frame["wqi"]),
                    json.dumps(frame["states"]),
                    json.dumps(ai["zScores"]),
                    json.dumps(ai["variances"]),
                    json.dumps(ai),
                    json.dumps(plc),
                ),
            )
            self._conn.execute(
                """
                DELETE FROM telemetry_history
                WHERE node_id = ?
                  AND id NOT IN (
                      SELECT id FROM telemetry_history
                      WHERE node_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (node_id, node_id, max_rows),
            )
            self._conn.commit()

    def get_telemetry_history(
        self,
        node_id: str,
        limit: int = MAX_HISTORY_LEN,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM telemetry_history
                    WHERE node_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) sub
                ORDER BY id ASC
                """,
                (node_id, limit),
            ).fetchall()

        result: list[dict[str, Any]] = []
        for row in rows:
            result.append(
                {
                    "node": row["node_id"],
                    "ts": row["ts"],
                    "ph": row["ph"],
                    "temp": row["temp"],
                    "tur": row["tur"],
                    "tds": row["tds"],
                    "do": row["do"],
                    "orp": row["orp"],
                    "chl": row["chl"],
                    "flow": row["flow"],
                    "q": row["q"],
                    "wqi": row["wqi"],
                    "states": json.loads(row["states_json"]),
                    "zScores": json.loads(row["z_json"]),
                    "variances": json.loads(row["var_json"]),
                    "ai": json.loads(row["ai_json"]),
                    "plc": json.loads(row["plc_json"]),
                }
            )
        return result

    def clear_node_telemetry(self, node_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM telemetry_history WHERE node_id = ?",
                (node_id,),
            )
            self._conn.commit()

    # ---------------- Un-Truncated SHA-256 Audit Ledger ----------------
    @staticmethod
    def compute_block_hash(
        block: int,
        ts: str,
        actor: str,
        action: str,
        details: str,
        prev_hash: str,
    ) -> str:
        payload = f"{block}|{ts}|{actor}|{action}|{details}|{prev_hash}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def append_ledger(
        self,
        actor: str,
        action: str,
        details: str,
        ts: str | None = None,
    ) -> dict[str, Any]:
        timestamp = ts or utc_now_iso()
        with self._lock:
            last = self._conn.execute(
                "SELECT block, hash FROM audit_ledger ORDER BY block DESC LIMIT 1"
            ).fetchone()
            if last is None:
                block = 1
                prev_hash = GENESIS_HASH
            else:
                block = int(last["block"]) + 1
                prev_hash = str(last["hash"])

            block_hash = self.compute_block_hash(
                block, timestamp, actor, action, details, prev_hash
            )
            self._conn.execute(
                """
                INSERT INTO audit_ledger (block, ts, actor, action, details, prev_hash, hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (block, timestamp, actor, action, details, prev_hash, block_hash),
            )
            self._conn.commit()

        return {
            "block": block,
            "ts": timestamp,
            "actor": actor,
            "action": action,
            "details": details,
            "prevHash": prev_hash,
            "hash": block_hash,
        }

    def get_ledger(
        self,
        order: str = "desc",
        limit: int | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        dir_sql = "ASC" if order.lower() == "asc" else "DESC"
        with self._lock:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM audit_ledger"
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            if limit is not None:
                rows = self._conn.execute(
                    f"SELECT * FROM audit_ledger ORDER BY block {dir_sql} LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM audit_ledger ORDER BY block {dir_sql}"
                ).fetchall()

        blocks = [
            {
                "block": int(r["block"]),
                "ts": r["ts"],
                "actor": r["actor"],
                "action": r["action"],
                "details": r["details"],
                "prevHash": r["prev_hash"],
                "hash": r["hash"],
            }
            for r in rows
        ]
        return total, blocks

    def verify_chain(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_ledger ORDER BY block ASC"
            ).fetchall()

        total = len(rows)
        if total == 0:
            return {
                "valid": True,
                "totalBlocks": 0,
                "verifiedBlocks": 0,
                "checkedBlocks": 0,
                "brokenAtBlock": None,
                "reason": None,
            }

        verified = 0
        for idx, row in enumerate(rows):
            block_num = int(row["block"])
            expected_block = idx + 1
            if block_num != expected_block:
                return {
                    "valid": False,
                    "totalBlocks": total,
                    "verifiedBlocks": verified,
                    "checkedBlocks": verified,
                    "brokenAtBlock": block_num,
                    "reason": f"Non-contiguous block number: expected {expected_block}, got {block_num}",
                }

            expected_prev = GENESIS_HASH if idx == 0 else str(rows[idx - 1]["hash"])
            if str(row["prev_hash"]) != expected_prev:
                return {
                    "valid": False,
                    "totalBlocks": total,
                    "verifiedBlocks": verified,
                    "checkedBlocks": verified,
                    "brokenAtBlock": block_num,
                    "reason": "prevHash mismatch against preceding block",
                }

            calc_hash = self.compute_block_hash(
                block_num,
                str(row["ts"]),
                str(row["actor"]),
                str(row["action"]),
                str(row["details"]),
                str(row["prev_hash"]),
            )
            if calc_hash != str(row["hash"]):
                return {
                    "valid": False,
                    "totalBlocks": total,
                    "verifiedBlocks": verified,
                    "checkedBlocks": verified,
                    "brokenAtBlock": block_num,
                    "reason": "SHA-256 hash mismatch (tampered block content)",
                }
            verified += 1

        return {
            "valid": True,
            "totalBlocks": total,
            "verifiedBlocks": verified,
            "checkedBlocks": verified,
            "brokenAtBlock": None,
            "reason": None,
        }

    # ---------------- Calibrations ----------------
    def get_calibrations(self) -> list[dict[str, Any]]:
        order_keys = list(CALIBRATION_SPECS.keys())
        with self._lock:
            rows = self._conn.execute("SELECT * FROM calibrations").fetchall()
        row_map = {str(r["key"]): r for r in rows}
        records: list[dict[str, Any]] = []
        for k in order_keys:
            r = row_map.get(k)
            if r is None:
                continue
            spec = CALIBRATION_SPECS[k]
            records.append(
                {
                    "key": str(r["key"]),
                    "name": str(r["name"]),
                    "sched": str(r["sched"]),
                    "maxDev": str(r["max_dev"]),
                    "mode": spec.mode,
                    "tolerance": spec.tolerance,
                    "last": str(r["last_check"]),
                    "fails": int(r["fails"]),
                    "status": str(r["status"]),
                    "lastTech": str(r["last_tech"]),
                    "certId": str(r["cert_id"]),
                    "lastRef": r["last_ref"],
                    "lastMeas": r["last_meas"],
                }
            )
        return records

    def get_calibration(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM calibrations WHERE key = ?", (key,)
            ).fetchone()
        if r is None:
            return None
        spec = CALIBRATION_SPECS[key]
        return {
            "key": str(r["key"]),
            "name": str(r["name"]),
            "sched": str(r["sched"]),
            "maxDev": str(r["max_dev"]),
            "mode": spec.mode,
            "tolerance": spec.tolerance,
            "last": str(r["last_check"]),
            "fails": int(r["fails"]),
            "status": str(r["status"]),
            "lastTech": str(r["last_tech"]),
            "certId": str(r["cert_id"]),
            "lastRef": r["last_ref"],
            "lastMeas": r["last_meas"],
        }

    def update_calibration(
        self,
        key: str,
        last_check: str,
        fails: int,
        status: str,
        tech: str,
        ref: float,
        meas: float,
        cert_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                UPDATE calibrations
                SET last_check = ?, fails = ?, status = ?, last_tech = ?,
                    cert_id = CASE WHEN ? != '' THEN ? ELSE cert_id END,
                    last_ref = ?, last_meas = ?
                WHERE key = ?
                """,
                (last_check, fails, status, tech, cert_id, cert_id, ref, meas, key),
            )
            self._conn.commit()
        updated = self.get_calibration(key)
        assert updated is not None
        return updated

    # ---------------- Alerts ----------------
    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
        if r is None:
            return None
        return {
            "id": str(r["id"]),
            "ts": str(r["ts"]),
            "nodeId": str(r["node_id"]),
            "level": str(r["level"]),
            "msg": str(r["msg"]),
            "ack": bool(r["ack"]),
            "ackBy": str(r["ack_by"]),
            "ackNote": str(r["ack_note"]),
            "ackTs": str(r["ack_ts"]),
        }

    def insert_alert(
        self,
        alert_id: str,
        ts: str,
        node_id: str,
        level: str,
        msg: str,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO alerts (id, ts, node_id, level, msg, ack, ack_by, ack_note, ack_ts)
                VALUES (?, ?, ?, ?, ?, 0, '', '', '')
                """,
                (alert_id, ts, node_id, level, msg),
            )
            self._conn.commit()
            existing = self.get_alert(alert_id)
        if existing is not None:
            return existing
        return {
            "id": alert_id,
            "ts": ts,
            "nodeId": node_id,
            "level": level,
            "msg": msg,
            "ack": False,
            "ackBy": "",
            "ackNote": "",
            "ackTs": "",
        }

    def get_alerts(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alerts ORDER BY rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "ts": str(r["ts"]),
                "nodeId": str(r["node_id"]),
                "level": str(r["level"]),
                "msg": str(r["msg"]),
                "ack": bool(r["ack"]),
                "ackBy": str(r["ack_by"]),
                "ackNote": str(r["ack_note"]),
                "ackTs": str(r["ack_ts"]),
            }
            for r in rows
        ]

    def ack_alert(
        self,
        alert_id: str,
        ack_by: str,
        note: str = "",
        ack_ts: str | None = None,
    ) -> dict[str, Any] | None:
        timestamp = ack_ts or utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                """
                UPDATE alerts
                SET ack = 1, ack_by = ?, ack_note = ?, ack_ts = ?
                WHERE id = ?
                """,
                (ack_by, note, timestamp, alert_id),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
        assert updated is not None
        return {
            "id": str(updated["id"]),
            "ts": str(updated["ts"]),
            "nodeId": str(updated["node_id"]),
            "level": str(updated["level"]),
            "msg": str(updated["msg"]),
            "ack": bool(updated["ack"]),
            "ackBy": str(updated["ack_by"]),
            "ackNote": str(updated["ack_note"]),
            "ackTs": str(updated["ack_ts"]),
        }

    def clear_node_alerts(self, node_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM alerts WHERE node_id = ?", (node_id,))
            self._conn.commit()

    # ---------------- Store-and-Forward SD Queue (All 8 Params) ----------------
    def enqueue_sd_packet(self, frame: dict[str, Any]) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO sd_queue (
                    node_id, ts, ph, temp, tur, tds, do, orp, chl, flow,
                    wqi, tamper_seal, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame["node"],
                    frame["ts"],
                    self._finite_or_none(frame["ph"]),
                    self._finite_or_none(frame["temp"]),
                    self._finite_or_none(frame["tur"]),
                    self._finite_or_none(frame["tds"]),
                    self._finite_or_none(frame["do"]),
                    self._finite_or_none(frame["orp"]),
                    self._finite_or_none(frame["chl"]),
                    self._finite_or_none(frame["flow"]),
                    int(frame["wqi"]),
                    frame["tamperSeal"],
                    json.dumps(frame),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def get_sd_queue(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sd_queue ORDER BY id ASC"
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "node": str(r["node_id"]),
                "ts": str(r["ts"]),
                "ph": float(r["ph"]) if r["ph"] is not None else None,
                "temp": float(r["temp"]) if r["temp"] is not None else None,
                "tur": float(r["tur"]) if r["tur"] is not None else None,
                "tds": float(r["tds"]) if r["tds"] is not None else None,
                "do": float(r["do"]) if r["do"] is not None else None,
                "orp": float(r["orp"]) if r["orp"] is not None else None,
                "chl": float(r["chl"]) if r["chl"] is not None else None,
                "flow": float(r["flow"]) if r["flow"] is not None else None,
                "wqi": int(r["wqi"]),
                "tamperSeal": str(r["tamper_seal"]),
            }
            for r in rows
        ]

    def get_sd_queue_len(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM sd_queue").fetchone()
            return int(row["cnt"]) if row else 0

    def flush_sd_queue(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sd_queue ORDER BY id ASC"
            ).fetchall()
            self._conn.execute("DELETE FROM sd_queue")
            self._conn.commit()
        return [
            {
                "id": int(r["id"]),
                "node": str(r["node_id"]),
                "ts": str(r["ts"]),
                "ph": float(r["ph"]) if r["ph"] is not None else None,
                "temp": float(r["temp"]) if r["temp"] is not None else None,
                "tur": float(r["tur"]) if r["tur"] is not None else None,
                "tds": float(r["tds"]) if r["tds"] is not None else None,
                "do": float(r["do"]) if r["do"] is not None else None,
                "orp": float(r["orp"]) if r["orp"] is not None else None,
                "chl": float(r["chl"]) if r["chl"] is not None else None,
                "flow": float(r["flow"]) if r["flow"] is not None else None,
                "wqi": int(r["wqi"]),
                "tamperSeal": str(r["tamper_seal"]),
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    # ---------------- Webhook Deliveries ----------------
    def record_webhook_delivery(
        self,
        alert_id: str,
        target_url: str,
        event_type: str,
        severity: str,
        node_id: str,
        payload: dict[str, Any],
        status_code: int,
        response_body: str,
        ts: str | None = None,
    ) -> int:
        timestamp = ts or utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    ts, alert_id, target_url, event_type, severity,
                    node_id, payload_json, status_code, response_body
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    alert_id,
                    target_url,
                    event_type,
                    severity,
                    node_id,
                    json.dumps(payload),
                    status_code,
                    response_body,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def get_webhook_deliveries(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM webhook_deliveries ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "ts": str(r["ts"]),
                "alertId": str(r["alert_id"]),
                "targetUrl": str(r["target_url"]),
                "eventType": str(r["event_type"]),
                "severity": str(r["severity"]),
                "node": str(r["node_id"]),
                "payload": json.loads(r["payload_json"]),
                "statusCode": int(r["status_code"]),
                "responseBody": str(r["response_body"]),
            }
            for r in rows
        ]
