"""4-node HIL Telemetry Engine, wall-clock 5s optical wiper, and PLC interlocks."""

from __future__ import annotations

import math
import random
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from backend.analytics import (
    compute_diagnostics,
    compute_wqi,
    eval_state,
    forecast_param,
)
from backend.analytics import (
    compute_window_stats as _compute_window_stats,
)
from backend.config import (
    BOOTSTRAP_TICKS,
    DEFAULT_NODE_ID,
    DRY_RUN_FLOW_THRESHOLD,
    MAX_HISTORY_LEN,
    NODE_MAP,
    PARAM_ORDER,
    PARAMS,
    PLANT_NODES,
    SIM_SCENARIOS,
    STATION_ID,
    WIPER_DURATION_SEC,
)
from backend.protocols import format_cpcb_ocems, format_sparkplug_b
from backend.storage import Storage, utc_now_iso


@dataclass
class NodeRuntime:
    id: str
    index: int
    name: str
    stage: str
    offset: dict[str, float]
    buffer: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_HISTORY_LEN)
    )
    scenario: str = "normal"
    sim_t: float = 0.0
    sim_f: float = 0.0
    last_states: dict[str, int] = field(default_factory=dict)
    dry_run_active: bool = False
    last_flow_simulated: bool = False


class TelemetryEngine:
    """Thread-safe 4-node telemetry simulator & closed-loop PLC state machine."""

    def __init__(
        self,
        storage: Storage,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._storage = storage
        self._clock = clock or time.monotonic
        self._rng = rng or random.Random()
        self._lock = threading.RLock()

        self.active_node_id: str = (
            self._storage.get_counter("activeNode", DEFAULT_NODE_ID) or DEFAULT_NODE_ID
        )
        if self.active_node_id not in NODE_MAP:
            self.active_node_id = DEFAULT_NODE_ID

        self.paused: bool = False
        self.auto_mode: bool = (
            self._storage.get_counter("autoMode", "1") != "0"
        )
        self.valve_diverted: bool = (
            self._storage.get_counter("valveDiverted", "0") == "1"
        )
        self.dosing_pct: int = int(
            self._storage.get_counter("dosingPct", "25") or "25"
        )
        self.blower_pct: int = int(
            self._storage.get_counter("blowerPct", "45") or "45"
        )
        self.dry_run_tripped: bool = False

        self.wiper_end_monotonic: float | None = None
        self.wiper_auto_triggered: bool = False
        self._last_sf_alert_active: bool = False

        self.wdt_beat: int = int(self._storage.get_counter("wdtBeat", "0") or "0")
        self.wan_outage: bool = self._storage.get_counter("wanOutage", "0") == "1"
        self.door_tampered: bool = (
            self._storage.get_counter("doorTampered", "0") == "1"
        )
        self.total_generated: int = int(
            self._storage.get_counter("totalGenerated", "0") or "0"
        )
        self.total_delivered: int = int(
            self._storage.get_counter("totalDelivered", "0") or "0"
        )
        self.bd_seq: int = int(self._storage.get_counter("bdSeq", "1") or "1")

        self._nodes: dict[str, NodeRuntime] = {}
        for spec in PLANT_NODES:
            rt = NodeRuntime(
                id=spec.id,
                index=spec.index,
                name=spec.name,
                stage=spec.stage,
                offset=dict(spec.offset),
            )
            existing = self._storage.get_telemetry_history(spec.id, MAX_HISTORY_LEN)
            for item in existing:
                rt.buffer.append(item)
            if existing:
                rt.last_states = dict(existing[-1]["states"])
            self._nodes[spec.id] = rt

        self._bootstrap_missing_nodes()

    def _bootstrap_missing_nodes(self) -> None:
        with self._lock:
            for spec in PLANT_NODES:
                rt = self._nodes[spec.id]
                if len(rt.buffer) == 0:
                    for _ in range(BOOTSTRAP_TICKS):
                        self.tick(node_id=spec.id, silent=True)

    def _persist_counters(self) -> None:
        self._storage.set_counters(
            {
                "activeNode": self.active_node_id,
                "autoMode": "1" if self.auto_mode else "0",
                "valveDiverted": "1" if self.valve_diverted else "0",
                "dosingPct": str(self.dosing_pct),
                "blowerPct": str(self.blower_pct),
                "wdtBeat": str(self.wdt_beat),
                "wanOutage": "1" if self.wan_outage else "0",
                "doorTampered": "1" if self.door_tampered else "0",
                "totalGenerated": str(self.total_generated),
                "totalDelivered": str(self.total_delivered),
                "bdSeq": str(self.bd_seq),
            }
        )

    def refresh_wiper(self) -> tuple[bool, int]:
        """Evaluate wall-clock 5s optical wiper independent of telemetry pause."""
        with self._lock:
            if self.wiper_end_monotonic is None:
                return False, 0
            rem = self.wiper_end_monotonic - self._clock()
            if rem <= 0.0:
                self.wiper_end_monotonic = None
                self.wiper_auto_triggered = False
                self._last_sf_alert_active = False
                for rt in self._nodes.values():
                    if rt.scenario == "biofouling":
                        rt.scenario = "normal"
                        rt.sim_t = 0.0
                        rt.sim_f = 0.0
                self._storage.append_ledger(
                    actor="PLC-AUTO",
                    action="ACTUATOR_CLEAN",
                    details="5s optical probe wiper cycle completed; biofouling cleared",
                )
                return False, 0
            return True, max(1, math.ceil(rem))

    def start_wiper(self, actor: str = "operator", reason: str = "manual") -> tuple[bool, int]:
        """Start wall-clock 5s optical wiper cycle if not already running."""
        with self._lock:
            active, rem = self.refresh_wiper()
            if active:
                return False, rem
            self.wiper_end_monotonic = self._clock() + WIPER_DURATION_SEC
            if reason == "auto":
                self.wiper_auto_triggered = True
            self._storage.append_ledger(
                actor=actor,
                action="ACTUATOR_CLEAN_START",
                details=f"5s optical probe wiper initiated ({reason})",
            )
            return True, math.ceil(WIPER_DURATION_SEC)

    def _plc_snapshot(self) -> dict[str, Any]:
        wiper_active, wiper_rem = self.refresh_wiper()
        return {
            "mode": "AUTO SCADA" if self.auto_mode else "MANUAL OVERRIDE",
            "autoMode": self.auto_mode,
            "valveDiverted": self.valve_diverted,
            "dosingPct": self.dosing_pct,
            "blowerPct": self.blower_pct,
            "wiperActive": wiper_active,
            "wiperRemainingSec": wiper_rem,
            "dryRunTripped": self.dry_run_tripped,
            "wdtBeat": self.wdt_beat,
        }

    def _link_snapshot(self) -> dict[str, Any]:
        sd_len = self._storage.get_sd_queue_len()
        capture_pct = (
            round((self.total_delivered / self.total_generated) * 100.0, 2)
            if self.total_generated > 0
            else 100.0
        )
        return {
            "online": not self.wan_outage,
            "sdQueueLen": sd_len,
            "capturePct": capture_pct,
            "totalGenerated": self.total_generated,
            "totalDelivered": self.total_delivered,
        }

    def _build_frame(
        self,
        node_id: str,
        vals: Mapping[str, float],
        q: float,
        states: Mapping[str, int],
        ai_dict: dict[str, Any],
        ts: str,
    ) -> dict[str, Any]:
        node = self._nodes[node_id]
        plc = self._plc_snapshot()
        link = self._link_snapshot()
        tamper_seal = "BREACHED" if self.door_tampered else "INTACT"

        def _json_val(k: str) -> float | int | None:
            f = float(vals[k])
            if not math.isfinite(f):
                return None
            return round(f, PARAMS[k].decimals)

        frame: dict[str, Any] = {
            "stationId": STATION_ID,
            "node": node.id,
            "nodeIndex": node.index,
            "ts": ts,
            "ph": _json_val("ph"),
            "temp": _json_val("temp"),
            "tur": _json_val("tur"),
            "tds": _json_val("tds"),
            "do": _json_val("do"),
            "orp": _json_val("orp"),
            "chl": _json_val("chl"),
            "flow": _json_val("flow"),
            "q": round(float(q), 3),
            "wqi": round(float(q)),
            "states": {k: int(states[k]) for k in PARAM_ORDER},
            "zScores": ai_dict["zScores"],
            "variances": ai_dict["variances"],
            "forecasts": ai_dict["forecasts"],
            "ai": ai_dict,
            "plc": plc,
            "link": link,
            "tamperSeal": tamper_seal,
        }
        frame["protocol"] = {
            "cpcb": format_cpcb_ocems(frame),
            "sparkplug": format_sparkplug_b(frame, msg_type="DDATA", bd_seq=self.bd_seq),
        }
        return frame

    def tick_with_events(
        self,
        node_id: str | None = None,
        custom_values: Mapping[str, float | None] | None = None,
        silent: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Advance telemetry for target node, apply AI + Fig. 4 interlocks, and persist."""
        target_id = node_id or self.active_node_id
        if target_id not in self._nodes:
            raise KeyError(f"Unknown node: {target_id}")

        webhook_events: list[dict[str, Any]] = []
        with self._lock:
            self.refresh_wiper()
            rt = self._nodes[target_id]
            self.wdt_beat += 1

            delta = max(-1.0 / 14.0, min(1.0 / 14.0, rt.sim_t - rt.sim_f))
            rt.sim_f += delta

            scen = SIM_SCENARIOS.get(rt.scenario, SIM_SCENARIOS["normal"])
            effects: dict[str, float] = scen["effects"]  # type: ignore[assignment]
            flatline_key: str | None = scen["flatline"]  # type: ignore[assignment]
            flatline_val: float | None = scen["flatline_value"]  # type: ignore[assignment]

            flow_is_simulated = False
            vals: dict[str, float] = {}
            for k in PARAM_ORDER:
                p = PARAMS[k]
                if custom_values is not None and k in custom_values:
                    raw_cv = custom_values[k]
                    v = float("nan") if raw_cv is None else float(raw_cv)
                elif flatline_key == k and flatline_val is not None and len(rt.buffer) > 2:
                    v = float(flatline_val)
                else:
                    tri_noise = (self._rng.random() + self._rng.random() - 1.0) * p.noise * 1.8
                    v = (
                        p.base
                        + rt.offset.get(k, 0.0)
                        + effects.get(k, 0.0) * rt.sim_f
                        + tri_noise
                    )

                if k == "flow" and rt.dry_run_active and (
                    custom_values is None or "flow" not in custom_values
                ):
                    v = 8.2
                    flow_is_simulated = True

                if math.isfinite(v) and k not in {"temp", "orp"}:
                    vals[k] = max(0.0, v)
                else:
                    vals[k] = v

            ts = utc_now_iso()
            history_seq = list(rt.buffer)
            z_scores, variances = _compute_window_stats(history_seq, vals)
            states = {k: eval_state(k, vals[k]) for k in PARAM_ORDER}
            raw_q = compute_wqi(vals)

            diag = compute_diagnostics(
                history_len=len(rt.buffer) + 1,
                z_scores=z_scores,
                variances=variances,
                states=states,
            )

            # Critical Fig. 4 Biofouling (SF) Interlock
            biofouled_set = set(diag.biofouled_keys)
            if diag.ai_state == "SF" and biofouled_set:
                if self.wiper_end_monotonic is None and not self.wiper_auto_triggered:
                    self.start_wiper(actor="PLC-AUTO", reason="auto")
                    if not silent:
                        alert_id = f"sf-{uuid.uuid4().hex[:10]}"
                        msg = (
                            f"AI BIOFOULING (SF): {diag.flatline_param} flatline detected — "
                            f"5s optical wiper auto-started & false XV-101 diversion inhibited [{rt.id}]"
                        )
                        self._storage.insert_alert(alert_id, ts, rt.id, "s1", msg)
                        webhook_events.append(
                            {
                                "alertId": alert_id,
                                "eventType": "BIOFOULING_SF",
                                "severity": "s1",
                                "node": rt.id,
                                "message": msg,
                                "ts": ts,
                                "payload": {"flatlineKey": diag.flatline_key, "wqi": round(raw_q)},
                            }
                        )
                        self._last_sf_alert_active = True

                # Exclude biofouled channel(s) from XV-101 diversion decision
                effective_q = compute_wqi(vals, exclude_keys=biofouled_set)
                non_biofouled_s2 = any(
                    states[k] == 2 for k in PARAM_ORDER if k not in biofouled_set
                )
            else:
                if self.wiper_end_monotonic is None:
                    self.wiper_auto_triggered = False
                    self._last_sf_alert_active = False
                effective_q = raw_q
                non_biofouled_s2 = any(states[k] == 2 for k in PARAM_ORDER)

            # State transition alerts
            if not silent:
                for k in PARAM_ORDER:
                    p = PARAMS[k]
                    s = states[k]
                    prev = rt.last_states.get(k, 0)
                    if s > prev:
                        level = "s2" if s == 2 else "s1"
                        label = "CRITICAL BREACH" if s == 2 else "Permissible Band Warning"
                        unit_str = f" {p.unit}" if p.unit else ""
                        val_disp = (
                            f"{vals[k]:.{p.decimals}f}{unit_str}"
                            if math.isfinite(vals[k])
                            else "FAULT (NaN)"
                        )
                        msg = f"{p.name} {label} at {val_disp} [{rt.id}]"
                        alert_id = f"al-{uuid.uuid4().hex[:10]}"
                        self._storage.insert_alert(alert_id, ts, rt.id, level, msg)
                        if s == 2 and k not in biofouled_set:
                            webhook_events.append(
                                {
                                    "alertId": alert_id,
                                    "eventType": "BIS_LIMIT_BREACH",
                                    "severity": "s2",
                                    "node": rt.id,
                                    "message": msg,
                                    "ts": ts,
                                    "payload": {
                                        "param": k,
                                        "value": (
                                            round(vals[k], p.decimals)
                                            if math.isfinite(vals[k])
                                            else None
                                        ),
                                        "wqi": round(raw_q),
                                    },
                                }
                            )
                    elif s == 0 and prev > 0:
                        unit_str = f" {p.unit}" if p.unit else ""
                        msg = f"{p.name} recovered to BIS Acceptable range ({vals[k]:.{p.decimals}f}{unit_str}) [{rt.id}]"
                        alert_id = f"rec-{uuid.uuid4().hex[:10]}"
                        self._storage.insert_alert(alert_id, ts, rt.id, "s0", msg)
                    rt.last_states[k] = s
            else:
                for k in PARAM_ORDER:
                    rt.last_states[k] = states[k]

            # Dry-Run Interlock (applies in BOTH AUTO SCADA and MANUAL OVERRIDE)
            prev_dry_run = self.dry_run_tripped
            flow_low = (not math.isfinite(vals["flow"])) or (
                vals["flow"] < DRY_RUN_FLOW_THRESHOLD
            )
            self.dry_run_tripped = flow_low or rt.dry_run_active

            if self.auto_mode:
                self.valve_diverted = (effective_q < 60.0) or non_biofouled_s2
                tur_safe = vals["tur"] if math.isfinite(vals["tur"]) else 0.0
                do_safe = vals["do"] if math.isfinite(vals["do"]) else 6.5
                self.dosing_pct = (
                    0
                    if self.dry_run_tripped
                    else min(100, max(10, round(15 + tur_safe * 12)))
                )
                self.blower_pct = (
                    0
                    if self.dry_run_tripped
                    else min(100, max(25, 85 if do_safe < 5.5 else 45))
                )
            elif self.dry_run_tripped:
                self.dosing_pct = 0
                self.blower_pct = 0

            if self.dry_run_tripped and not prev_dry_run and not silent:
                alert_id = f"dry-{uuid.uuid4().hex[:10]}"
                flow_str = f"{vals['flow']:.1f}" if math.isfinite(vals["flow"]) else "NaN"
                msg = (
                    f"DRY-RUN HARDWARE INTERLOCK: Flow {flow_str} m³/h < 15.0 m³/h "
                    f"— P-201 & B-301 forced to 0% [{rt.id}]"
                )
                self._storage.insert_alert(alert_id, ts, rt.id, "s2", msg)
                self._storage.append_ledger(
                    actor="PLC-INTERLOCK",
                    action="INTERLOCK_TRIP",
                    details=msg,
                    ts=ts,
                )
                webhook_events.append(
                    {
                        "alertId": alert_id,
                        "eventType": "DRY_RUN_INTERLOCK",
                        "severity": "s2",
                        "node": rt.id,
                        "message": msg,
                        "ts": ts,
                        "payload": {
                            "flow": round(vals["flow"], 1)
                            if math.isfinite(vals["flow"])
                            else None
                        },
                    }
                )

            # Holt DES Forecasts over node's isolated buffer + current reading
            forecasts: dict[str, Any] = {}
            for k in PARAM_ORDER:
                series = [
                    float(item[k]) for item in history_seq[-24:] if item.get(k) is not None
                ]
                if math.isfinite(vals[k]):
                    series.append(vals[k])
                forecasts[k] = forecast_param(k, series)

            ai_dict = diag.to_api_dict(z_scores, variances, forecasts)

            # Accounting & Store-and-Forward
            self.total_generated += 1
            if not self.wan_outage:
                self.total_delivered += 1
            frame = self._build_frame(rt.id, vals, raw_q, states, ai_dict, ts)
            if self.wan_outage:
                frame["link"]["sdQueueLen"] += 1
                frame["protocol"] = {
                    "cpcb": format_cpcb_ocems(frame),
                    "sparkplug": format_sparkplug_b(frame, msg_type="DDATA", bd_seq=self.bd_seq),
                }
                self._storage.enqueue_sd_packet(frame)
            frame["link"] = self._link_snapshot()
            frame["protocol"] = {
                "cpcb": format_cpcb_ocems(frame),
                "sparkplug": format_sparkplug_b(frame, msg_type="DDATA", bd_seq=self.bd_seq),
            }

            # Store in isolated node buffer & SQLite (<= 120 rows per node)
            rt.last_flow_simulated = flow_is_simulated
            rt.buffer.append(
                {
                    "node": rt.id,
                    "ts": ts,
                    **{k: frame[k] for k in PARAM_ORDER},
                    "q": frame["q"],
                    "wqi": frame["wqi"],
                    "states": frame["states"],
                    "zScores": frame["zScores"],
                    "variances": frame["variances"],
                    "ai": frame["ai"],
                    "plc": frame["plc"],
                }
            )
            self._storage.insert_telemetry(rt.id, frame, MAX_HISTORY_LEN)
            self._persist_counters()

        return frame, webhook_events

    def tick(
        self,
        node_id: str | None = None,
        custom_values: Mapping[str, float | None] | None = None,
        silent: bool = False,
    ) -> dict[str, Any]:
        """Advance telemetry for target node and return frame."""
        frame, _ = self.tick_with_events(
            node_id=node_id,
            custom_values=custom_values,
            silent=silent,
        )
        return frame

    def get_latest_frame(self, node_id: str | None = None) -> dict[str, Any]:
        """Return latest frame for target node with live wiper/link/tamper state."""
        target_id = node_id or self.active_node_id
        if target_id not in self._nodes:
            raise KeyError(f"Unknown node: {target_id}")

        with self._lock:
            self.refresh_wiper()
            rt = self._nodes[target_id]
            if not rt.buffer:
                return self.tick(node_id=target_id, silent=True)
            last = rt.buffer[-1]
            vals = {
                k: (float(last[k]) if last[k] is not None else float("nan"))
                for k in PARAM_ORDER
            }
            return self._build_frame(
                target_id,
                vals,
                float(last["q"]),
                last["states"],
                last["ai"],
                str(last["ts"]),
            )

    def get_history(self, node_id: str | None = None, limit: int = 60) -> list[dict[str, Any]]:
        """Return isolated chronological history for target node."""
        target_id = node_id or self.active_node_id
        if target_id not in self._nodes:
            raise KeyError(f"Unknown node: {target_id}")
        with self._lock:
            self.refresh_wiper()
            rt = self._nodes[target_id]
            items = list(rt.buffer)
            return items[-limit:]

    def get_nodes_summary(self) -> dict[str, Any]:
        """Return all 4 nodes with isolated latest readings and live LWT status."""
        with self._lock:
            self.refresh_wiper()
            lwt_status = "OFFLINE" if self.wan_outage else "ONLINE"
            nodes_out: list[dict[str, Any]] = []
            for spec in PLANT_NODES:
                rt = self._nodes[spec.id]
                latest = self.get_latest_frame(spec.id)
                nodes_out.append(
                    {
                        "id": rt.id,
                        "index": rt.index,
                        "name": rt.name,
                        "stage": rt.stage,
                        "offset": dict(rt.offset),
                        "lwtStatus": lwt_status,
                        "scenario": rt.scenario,
                        "historyLen": len(rt.buffer),
                        "latest": latest,
                    }
                )
            active_rt = self._nodes[self.active_node_id]
            return {
                "activeNode": active_rt.id,
                "activeNodeIndex": active_rt.index,
                "nodes": nodes_out,
            }

    def select_node(self, node_id: str) -> dict[str, Any]:
        """Switch active node without cross-contaminating histories."""
        if node_id not in self._nodes:
            raise KeyError(f"Unknown node: {node_id}")
        with self._lock:
            self.refresh_wiper()
            self.active_node_id = node_id
            self._persist_counters()
            rt = self._nodes[node_id]
            return {
                "activeNode": rt.id,
                "activeNodeIndex": rt.index,
                "nodeIndex": rt.index,
                "history": list(rt.buffer),
                "latest": self.get_latest_frame(rt.id),
            }

    def set_scenario(self, scenario: str, node_id: str | None = None) -> dict[str, Any]:
        """Set HIL simulator scenario on target node."""
        if scenario not in SIM_SCENARIOS:
            raise ValueError(f"Unknown scenario: {scenario}")
        target_id = node_id or self.active_node_id
        if target_id not in self._nodes:
            raise KeyError(f"Unknown node: {target_id}")
        with self._lock:
            rt = self._nodes[target_id]
            rt.scenario = scenario
            rt.sim_t = 0.0 if scenario == "normal" else 1.0
            if scenario != "biofouling":
                self.wiper_auto_triggered = False
            return {
                "status": "ok",
                "nodeId": rt.id,
                "scenario": rt.scenario,
                "simT": rt.sim_t,
            }

    def reset_node(self, node_id: str | None = None) -> dict[str, Any]:
        """Clear target node history/alerts, reset scenario, and reseed 20 nominal ticks."""
        target_id = node_id or self.active_node_id
        if target_id not in self._nodes:
            raise KeyError(f"Unknown node: {target_id}")
        with self._lock:
            rt = self._nodes[target_id]
            rt.buffer.clear()
            rt.scenario = "normal"
            rt.sim_t = 0.0
            rt.sim_f = 0.0
            rt.dry_run_active = False
            rt.last_flow_simulated = False
            rt.last_states.clear()
            self.dry_run_tripped = False
            self.wiper_end_monotonic = None
            self.wiper_auto_triggered = False
            self._last_sf_alert_active = False
            self._storage.clear_node_telemetry(target_id)
            self._storage.clear_node_alerts(target_id)
            for _ in range(BOOTSTRAP_TICKS):
                self.tick(node_id=target_id, silent=True)
            return {
                "status": "ok",
                "nodeId": rt.id,
                "historyLen": len(rt.buffer),
            }

    def set_control_with_events(
        self,
        actor: str,
        mode: str | None = None,
        auto_mode: bool | None = None,
        valve_diverted: bool | None = None,
        dosing_pct: int | None = None,
        blower_pct: int | None = None,
        trigger_wiper: bool | None = None,
        dry_run_active: bool | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Apply PLC control commands with AUTO SCADA conflict guard & Dry-Run interlock."""
        events: list[dict[str, Any]] = []
        with self._lock:
            self.refresh_wiper()
            rt = self._nodes[self.active_node_id]

            target_auto = self.auto_mode
            if mode is not None:
                norm_mode = mode.strip().upper()
                if norm_mode in {"AUTO", "AUTO SCADA"}:
                    target_auto = True
                elif norm_mode in {"MANUAL", "MANUAL OVERRIDE"}:
                    target_auto = False
                else:
                    raise ValueError(f"Invalid mode: {mode}")
                if auto_mode is not None and auto_mode != target_auto:
                    raise ValueError("Contradictory 'mode' and 'autoMode' values")
            elif auto_mode is not None:
                target_auto = auto_mode

            if dosing_pct is not None and not (0 <= int(dosing_pct) <= 100):
                raise ValueError("dosingPct must be between 0 and 100")
            if blower_pct is not None and not (0 <= int(blower_pct) <= 100):
                raise ValueError("blowerPct must be between 0 and 100")

            returning_to_auto_normal = (
                not self.auto_mode
                and target_auto
                and valve_diverted is False
                and dosing_pct is None
                and blower_pct is None
            )
            manual_override_requested = (
                valve_diverted is not None
                or dosing_pct is not None
                or blower_pct is not None
            )
            if target_auto and manual_override_requested and not returning_to_auto_normal:
                raise PermissionError(
                    "Manual actuator override blocked while in AUTO SCADA mode"
                )

            if target_auto != self.auto_mode:
                self.auto_mode = target_auto
                if returning_to_auto_normal:
                    self.valve_diverted = False
                new_label = "AUTO SCADA" if self.auto_mode else "MANUAL OVERRIDE"
                self._storage.append_ledger(
                    actor=actor,
                    action="MODE_CHANGE",
                    details=f"PLC mode switched to {new_label}",
                )

            cleared_sim_dry_run = False
            if dry_run_active is not None:
                was_sim_dry = rt.dry_run_active
                prev_dry_active = rt.dry_run_active or self.dry_run_tripped
                rt.dry_run_active = bool(dry_run_active)
                if rt.dry_run_active:
                    self.dry_run_tripped = True
                    self.dosing_pct = 0
                    self.blower_pct = 0
                    ts = utc_now_iso()
                    self._storage.append_ledger(
                        actor=actor,
                        action="INTERLOCK_TRIP",
                        details="Dry-Run fault simulated (<15 m³/h); P-201 & B-301 locked at 0%",
                        ts=ts,
                    )
                    if not prev_dry_active:
                        alert_id = f"dry-{uuid.uuid4().hex[:10]}"
                        msg = (
                            f"DRY-RUN INTERLOCK TRIPPED: Flow < 15 m³/h "
                            f"— P-201 & B-301 forced OFF [{rt.id}]"
                        )
                        self._storage.insert_alert(alert_id, ts, rt.id, "s2", msg)
                        events.append(
                            {
                                "alertId": alert_id,
                                "eventType": "DRY_RUN_INTERLOCK",
                                "severity": "s2",
                                "node": rt.id,
                                "message": msg,
                                "ts": ts,
                                "payload": {"dryRunActive": True},
                            }
                        )
                elif was_sim_dry:
                    cleared_sim_dry_run = True
                    if rt.last_flow_simulated and rt.buffer:
                        restored_flow = round(
                            PARAMS["flow"].base + rt.offset.get("flow", 0.0),
                            PARAMS["flow"].decimals,
                        )
                        rt.buffer[-1]["flow"] = restored_flow
                        if "states" in rt.buffer[-1]:
                            rt.buffer[-1]["states"]["flow"] = eval_state("flow", restored_flow)
                        restored_vals = {
                            k: (
                                float(rt.buffer[-1][k])
                                if rt.buffer[-1].get(k) is not None
                                else float("nan")
                            )
                            for k in PARAM_ORDER
                        }
                        restored_q = compute_wqi(restored_vals)
                        rt.buffer[-1]["q"] = round(restored_q, 3)
                        rt.buffer[-1]["wqi"] = round(restored_q)
                        rt.last_flow_simulated = False

            latest_flow = (
                float(rt.buffer[-1]["flow"])
                if (rt.buffer and rt.buffer[-1].get("flow") is not None)
                else PARAMS["flow"].base
            )
            self.dry_run_tripped = (
                rt.dry_run_active
                or (not math.isfinite(latest_flow))
                or (latest_flow < DRY_RUN_FLOW_THRESHOLD)
            )

            if not self.auto_mode:
                if valve_diverted is not None and valve_diverted != self.valve_diverted:
                    self.valve_diverted = bool(valve_diverted)
                    state_str = "DIVERTED" if self.valve_diverted else "DISCHARGING"
                    self._storage.append_ledger(
                        actor=actor,
                        action="VALVE_ACTUATION",
                        details=f"XV-101 manually set to {state_str}",
                    )
                if dosing_pct is not None:
                    self.dosing_pct = 0 if self.dry_run_tripped else int(dosing_pct)
                if blower_pct is not None:
                    self.blower_pct = 0 if self.dry_run_tripped else int(blower_pct)
            elif cleared_sim_dry_run and not self.dry_run_tripped:
                tur_safe = (
                    float(rt.buffer[-1]["tur"])
                    if (rt.buffer and rt.buffer[-1].get("tur") is not None)
                    else 0.0
                )
                do_safe = (
                    float(rt.buffer[-1]["do"])
                    if (rt.buffer and rt.buffer[-1].get("do") is not None)
                    else 6.5
                )
                self.dosing_pct = min(100, max(10, round(15 + tur_safe * 12)))
                self.blower_pct = min(100, max(25, 85 if do_safe < 5.5 else 45))
                if rt.buffer:
                    last_vals = {
                        k: (
                            float(rt.buffer[-1][k])
                            if rt.buffer[-1].get(k) is not None
                            else float("nan")
                        )
                        for k in PARAM_ORDER
                    }
                    last_states = {k: eval_state(k, last_vals[k]) for k in PARAM_ORDER}
                    last_bio = set(rt.buffer[-1].get("ai", {}).get("biofouledKeys", []))
                    eff_q = (
                        compute_wqi(last_vals, exclude_keys=last_bio)
                        if last_bio
                        else compute_wqi(last_vals)
                    )
                    non_bio_s2 = any(
                        last_states[k] == 2 for k in PARAM_ORDER if k not in last_bio
                    )
                    self.valve_diverted = (eff_q < 60.0) or non_bio_s2

            if self.dry_run_tripped:
                self.dosing_pct = 0
                self.blower_pct = 0

            if trigger_wiper:
                self.start_wiper(actor=actor, reason="manual")

            self._persist_counters()
            return self._plc_snapshot(), events

    def set_control(
        self,
        actor: str,
        mode: str | None = None,
        auto_mode: bool | None = None,
        valve_diverted: bool | None = None,
        dosing_pct: int | None = None,
        blower_pct: int | None = None,
        trigger_wiper: bool | None = None,
        dry_run_active: bool | None = None,
    ) -> dict[str, Any]:
        """Apply PLC control commands and return updated PLC snapshot."""
        plc, _ = self.set_control_with_events(
            actor=actor,
            mode=mode,
            auto_mode=auto_mode,
            valve_diverted=valve_diverted,
            dosing_pct=dosing_pct,
            blower_pct=blower_pct,
            trigger_wiper=trigger_wiper,
            dry_run_active=dry_run_active,
        )
        return plc

    def set_outage(self, actor: str, online: bool) -> dict[str, Any]:
        """Toggle WAN outage and replay buffered 8-parameter SD queue chronologically."""
        with self._lock:
            self.refresh_wiper()
            replayed = 0
            if not online:
                if not self.wan_outage:
                    self.wan_outage = True
                    self._storage.append_ledger(
                        actor=actor,
                        action="WAN_OUTAGE_START",
                        details="4G/LTE WAN link dropped; store-and-forward SD queue active",
                    )
            else:
                self.wan_outage = False
                queued = self._storage.flush_sd_queue()
                replayed = len(queued)
                if replayed > 0:
                    self.total_delivered += replayed
                    self._storage.append_ledger(
                        actor=actor,
                        action="STORE_FORWARD_FLUSH",
                        details=f"Replayed {replayed} buffered packets to CPCB cloud",
                    )
                self.bd_seq += 1

            self._persist_counters()
            link = self._link_snapshot()
            return {
                "online": link["online"],
                "replayed": replayed,
                "sdQueueLen": link["sdQueueLen"],
                "totalGenerated": link["totalGenerated"],
                "totalDelivered": link["totalDelivered"],
                "capturePct": link["capturePct"],
            }

    def set_tamper(
        self,
        actor: str,
        breached: bool,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Trigger or clear enclosure magnetic reed-switch tamper seal."""
        events: list[dict[str, Any]] = []
        with self._lock:
            self.refresh_wiper()
            self.door_tampered = bool(breached)
            ts = utc_now_iso()
            if self.door_tampered:
                alert_id = f"tamper-{uuid.uuid4().hex[:10]}"
                msg = "HARDWARE TAMPER ALARM: Enclosure magnetic reed switch opened!"
                self._storage.insert_alert(
                    alert_id, ts, self.active_node_id, "s2", msg
                )
                block = self._storage.append_ledger(
                    actor=actor,
                    action="TAMPER_ALARM",
                    details="Enclosure door magnetic reed switch triggered",
                    ts=ts,
                )
                events.append(
                    {
                        "alertId": alert_id,
                        "eventType": "TAMPER_ALARM",
                        "severity": "s2",
                        "node": self.active_node_id,
                        "message": msg,
                        "ts": ts,
                        "payload": {"tamperSeal": "BREACHED"},
                    }
                )
            else:
                block = self._storage.append_ledger(
                    actor=actor,
                    action="TAMPER_CLEAR",
                    details="Enclosure door closed and sealed",
                    ts=ts,
                )
            self._persist_counters()
            return (
                {
                    "tamperSeal": "BREACHED" if self.door_tampered else "INTACT",
                    "ledgerBlock": block["block"],
                },
                events,
            )
