"""CPCB OCEMS and Eclipse Sparkplug B v1.0 protocol payload formatters."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from backend.config import SPARKPLUG_DEVICE, SPARKPLUG_GROUP, SPARKPLUG_NODE


def _safe_round(val: Any, decimals: int) -> float | int | None:
    if val is None:
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return round(f) if decimals == 0 else round(f, decimals)


def _iso_to_epoch_ms(ts_iso: str) -> int:
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return int(datetime.now(timezone.utc).timestamp() * 1000)


def format_cpcb_ocems(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Format full 8-parameter CPCB OCEMS compliance payload."""
    link = frame.get("link", {})
    return {
        "stationId": frame["stationId"],
        "node": frame["node"],
        "timestamp": frame["ts"],
        "parameters": {
            "pH": _safe_round(frame["ph"], 2),
            "Temp_C": _safe_round(frame["temp"], 1),
            "Turbidity_NTU": _safe_round(frame["tur"], 2),
            "TDS_mgL": _safe_round(frame["tds"], 0),
            "DO_mgL": _safe_round(frame["do"], 2),
            "ORP_mV": _safe_round(frame["orp"], 0),
            "FreeChlorine_mgL": _safe_round(frame["chl"], 2),
            "Flow_m3h": _safe_round(frame["flow"], 1),
        },
        "tamperSeal": frame["tamperSeal"],
        "wqi": int(frame["wqi"]),
        "capturePct": float(link.get("capturePct", 100.0)),
    }


def format_sparkplug_b(
    frame: Mapping[str, Any],
    msg_type: str = "DDATA",
    bd_seq: int = 1,
) -> dict[str, Any]:
    """Format Eclipse Sparkplug B v1.0 NBIRTH, DDATA, and NDEATH (LWT) payloads."""
    normalized_type = msg_type.upper()
    if normalized_type not in {"NBIRTH", "DDATA", "NDEATH"}:
        normalized_type = "DDATA"

    plc = frame.get("plc", {})
    ai = frame.get("ai", {})
    link = frame.get("link", {})
    online = bool(link.get("online", True))
    lwt_status = "ONLINE" if online else "OFFLINE"
    ts_ms = _iso_to_epoch_ms(str(frame["ts"]))
    seq = int(plc.get("wdtBeat", 1)) % 256

    sensor_metrics: list[dict[str, Any]] = [
        {"name": "pH", "dataType": "Float", "value": _safe_round(frame["ph"], 2)},
        {"name": "Temp_C", "dataType": "Float", "value": _safe_round(frame["temp"], 1)},
        {"name": "Turbidity_NTU", "dataType": "Float", "value": _safe_round(frame["tur"], 2)},
        {"name": "TDS_mgL", "dataType": "Int32", "value": _safe_round(frame["tds"], 0)},
        {"name": "DO_mgL", "dataType": "Float", "value": _safe_round(frame["do"], 2)},
        {"name": "ORP_mV", "dataType": "Int32", "value": _safe_round(frame["orp"], 0)},
        {"name": "FreeChlorine_mgL", "dataType": "Float", "value": _safe_round(frame["chl"], 2)},
        {"name": "Flow_m3h", "dataType": "Float", "value": _safe_round(frame["flow"], 1)},
        {"name": "WQI", "dataType": "Int32", "value": int(frame["wqi"])},
        {"name": "Valve_Diverted", "dataType": "Boolean", "value": bool(plc.get("valveDiverted", False))},
        {"name": "Dry_Run_Tripped", "dataType": "Boolean", "value": bool(plc.get("dryRunTripped", False))},
        {"name": "Tamper_Breached", "dataType": "Boolean", "value": frame["tamperSeal"] == "BREACHED"},
        {"name": "Biofouling_SF", "dataType": "Boolean", "value": ai.get("aiState") == "SF"},
    ]

    nbirth = {
        "topic": f"spBv1.0/{SPARKPLUG_GROUP}/NBIRTH/{SPARKPLUG_NODE}",
        "timestamp": ts_ms,
        "seq": 0,
        "bdSeq": bd_seq,
        "metrics": [
            {"name": "bdSeq", "dataType": "Int64", "value": bd_seq},
            {"name": "Node Control/Rebirth", "dataType": "Boolean", "value": False},
            {"name": "Station_ID", "dataType": "String", "value": frame["stationId"]},
            *sensor_metrics,
        ],
    }

    ddata = {
        "topic": f"spBv1.0/{SPARKPLUG_GROUP}/DDATA/{SPARKPLUG_NODE}/{SPARKPLUG_DEVICE}",
        "timestamp": ts_ms,
        "seq": seq,
        "metrics": sensor_metrics,
    }

    ndeath = {
        "topic": f"spBv1.0/{SPARKPLUG_GROUP}/NDEATH/{SPARKPLUG_NODE}",
        "timestamp": ts_ms,
        "lwt": True,
        "metrics": [
            {"name": "bdSeq", "dataType": "Int64", "value": bd_seq},
            {"name": "Node_Online", "dataType": "Boolean", "value": online},
        ],
    }

    selected = {"NBIRTH": nbirth, "DDATA": ddata, "NDEATH": ndeath}[normalized_type]
    return {
        "topic": selected["topic"],
        "timestamp": ts_ms,
        "seq": selected.get("seq", seq),
        "msgType": normalized_type,
        "lwtStatus": lwt_status,
        "metrics": selected["metrics"],
        "nbirth": nbirth,
        "ddata": ddata,
        "ndeath": ndeath,
    }
