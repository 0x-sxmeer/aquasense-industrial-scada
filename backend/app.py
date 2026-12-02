"""FastAPI + WebSocket application for AquaSense Industrial SCADA v4.0."""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from backend import __version__
from backend.analytics import evaluate_calibration
from backend.config import (
    CALIBRATION_SPECS,
    FALLBACK_HTML_PATH,
    NODE_MAP,
    PRIMARY_HTML_PATH,
    ROLE_DISPLAY_NAMES,
    SIM_SCENARIOS,
    get_db_path,
    get_tick_interval,
    get_webhook_url,
    is_bg_loop_disabled,
    normalize_role,
)
from backend.protocols import format_cpcb_ocems, format_sparkplug_b
from backend.simulator import TelemetryEngine
from backend.storage import Storage, utc_now_iso

MINIMAL_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>AquaSense Industrial SCADA v4.0</title></head>
<body>
  <h1>AquaSense Industrial SCADA v4.0 Backend Online</h1>
  <p>Telemetry backend is running. Institutional Web SCADA HTML was not found on disk.</p>
  <ul>
    <li><a href="/api/health">Health Status (/api/health)</a></li>
    <li><a href="/data">Live Telemetry Frame (/data)</a></li>
    <li><a href="/docs">OpenAPI Documentation (/docs)</a></li>
  </ul>
</body>
</html>
"""


# ---------------- Pydantic Request Schemas ----------------
class ScenarioRequest(BaseModel):
    actor: str = "operator"
    scenario: str
    nodeId: str | None = None


class ResetRequest(BaseModel):
    actor: str = "operator"
    nodeId: str | None = None


class TickRequest(BaseModel):
    nodeId: str | None = None
    customValues: dict[str, float | None] | None = None
    silent: bool = False
    count: int = Field(default=1, ge=1, le=50)


class PauseRequest(BaseModel):
    actor: str = "operator"
    paused: bool


class ControlRequest(BaseModel):
    actor: str = ""
    mode: str | None = None
    autoMode: bool | None = None
    valveDiverted: bool | None = None
    dosingPct: int | None = Field(default=None, ge=0, le=100)
    blowerPct: int | None = Field(default=None, ge=0, le=100)
    triggerWiper: bool | None = None
    dryRunActive: bool | None = None
    dryRunTest: bool | None = None


class OutageRequest(BaseModel):
    actor: str = ""
    online: bool


class TamperRequest(BaseModel):
    actor: str = ""
    breached: bool


class CalibrationRequest(BaseModel):
    actor: str = ""
    param: str
    tech: str
    ref: float
    meas: float
    certId: str = ""


class AlertAckRequest(BaseModel):
    actor: str = ""
    alertId: str
    note: str = ""


class AlertCreateRequest(BaseModel):
    actor: str = ""
    id: str | None = None
    ts: str | None = None
    nodeId: str | None = None
    level: str
    msg: str


class LedgerAppendRequest(BaseModel):
    actor: str = ""
    action: str
    details: str


class WebhookDispatcher:
    """Dispatches webhook events to local ASGI sink or external HTTP endpoint."""

    def __init__(self, app: FastAPI, storage: Storage, target_url: str) -> None:
        self._app = app
        self._storage = storage
        self.target_url = target_url

    async def dispatch(self, event: dict[str, Any]) -> None:
        if self.target_url.startswith("/"):
            transport = httpx.ASGITransport(app=self._app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                await client.post(self.target_url, json=event)
            return

        status_code = 0
        resp_body = ""
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(1.5, connect=0.6)
            ) as client:
                resp = await asyncio.wait_for(
                    client.post(self.target_url, json=event), timeout=1.5
                )
                status_code = resp.status_code
                resp_body = resp.text[:500]
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            resp_body = str(exc)[:500]

        self._storage.record_webhook_delivery(
            alert_id=str(event.get("alertId", "")),
            target_url=self.target_url,
            event_type=str(event.get("eventType", "ALERT")),
            severity=str(event.get("severity", "s2")),
            node_id=str(event.get("node", "NODE-04")),
            payload=dict(event.get("payload", {})),
            status_code=status_code,
            response_body=resp_body,
            ts=str(event.get("ts") or utc_now_iso()),
        )

    async def dispatch_many(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            await self.dispatch(ev)


@dataclass
class AppRuntime:
    storage: Storage
    engine: TelemetryEngine
    dispatcher: WebhookDispatcher
    start_monotonic: float
    tick_interval: float
    bg_task: asyncio.Task[None] | None = None


def _require_role(actor: str | None, allowed: set[str]) -> str:
    role = normalize_role(actor)
    if role not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Role '{actor}' is not authorized for this operation",
        )
    return role


def _actor_label(role: str) -> str:
    return ROLE_DISPLAY_NAMES.get(role, role)


def _validate_node_or_404(node_id: str) -> str:
    if node_id not in NODE_MAP:
        raise HTTPException(status_code=404, detail=f"Unknown plant node '{node_id}'")
    return node_id


def create_app() -> FastAPI:
    """Create and configure the AquaSense Industrial SCADA FastAPI application."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        storage = Storage(get_db_path())
        engine = TelemetryEngine(storage=storage)
        dispatcher = WebhookDispatcher(
            app=application,
            storage=storage,
            target_url=get_webhook_url(),
        )
        total_blocks, _ = storage.get_ledger(limit=1)
        if total_blocks == 0:
            storage.append_ledger(
                actor="SYSTEM",
                action="SYSTEM_BOOT",
                details="AquaSense Industrial SCADA v4.0 backend initialized",
            )

        tick_interval = get_tick_interval()
        runtime = AppRuntime(
            storage=storage,
            engine=engine,
            dispatcher=dispatcher,
            start_monotonic=time.monotonic(),
            tick_interval=tick_interval,
        )
        application.state.runtime = runtime

        async def _bg_loop() -> None:
            while True:
                await asyncio.sleep(tick_interval)
                if engine.paused:
                    engine.refresh_wiper()
                else:
                    _, events = engine.tick_with_events()
                    if events:
                        await dispatcher.dispatch_many(events)

        if not is_bg_loop_disabled():
            runtime.bg_task = asyncio.create_task(_bg_loop())

        try:
            yield
        finally:
            if runtime.bg_task is not None:
                runtime.bg_task.cancel()
                with suppress(asyncio.CancelledError):
                    await runtime.bg_task
            storage.close()

    application = FastAPI(
        title="AquaSense Industrial SCADA v4.0",
        version=__version__,
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _rt() -> AppRuntime:
        rt: AppRuntime | None = getattr(application.state, "runtime", None)
        if rt is None:
            raise HTTPException(status_code=503, detail="Backend runtime not initialized")
        return rt

    # ---------------- Static Web SCADA Hosting ----------------
    @application.get("/", response_class=HTMLResponse)
    async def serve_root() -> HTMLResponse:
        if PRIMARY_HTML_PATH.is_file():
            content = PRIMARY_HTML_PATH.read_text(encoding="utf-8")
            return HTMLResponse(
                content=content,
                status_code=200,
                headers={"X-AquaSense-HTML-Source": "institutional"},
            )
        if FALLBACK_HTML_PATH.is_file():
            content = FALLBACK_HTML_PATH.read_text(encoding="utf-8")
            return HTMLResponse(
                content=content,
                status_code=200,
                headers={"X-AquaSense-HTML-Source": "prototype-fallback"},
            )
        return HTMLResponse(
            content=MINIMAL_FALLBACK_HTML,
            status_code=200,
            headers={"X-AquaSense-HTML-Source": "minimal-fallback"},
        )

    # ---------------- Health & Telemetry ----------------
    @application.get("/api/health")
    async def health() -> dict[str, Any]:
        rt = _rt()
        db_ready = rt.storage.is_ready()
        if not db_ready:
            raise HTTPException(status_code=503, detail="Database unavailable")
        frame = rt.engine.get_latest_frame()
        link = frame["link"]
        return {
            "status": "ok",
            "version": "4.0",
            "uptimeSec": round(time.monotonic() - rt.start_monotonic, 2),
            "dbReady": db_ready,
            "activeNode": rt.engine.active_node_id,
            "paused": rt.engine.paused,
            "bgLoopEnabled": not is_bg_loop_disabled(),
            "totalGenerated": link["totalGenerated"],
            "totalDelivered": link["totalDelivered"],
            "capturePct": link["capturePct"],
        }

    @application.get("/data")
    async def get_data(node: str | None = None) -> JSONResponse:
        rt = _rt()
        target = _validate_node_or_404(node) if node is not None else None
        frame = rt.engine.get_latest_frame(target)
        return JSONResponse(
            content=frame,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @application.get("/api/nodes")
    async def list_nodes() -> dict[str, Any]:
        rt = _rt()
        return rt.engine.get_nodes_summary()

    @application.post("/api/nodes/{node_id}/select")
    async def select_node(node_id: str) -> dict[str, Any]:
        rt = _rt()
        _validate_node_or_404(node_id)
        return rt.engine.select_node(node_id)

    @application.get("/api/telemetry/history")
    async def telemetry_history(
        node: str | None = None,
        limit: int = Query(default=60, ge=1, le=120),
    ) -> dict[str, Any]:
        rt = _rt()
        target = _validate_node_or_404(node) if node is not None else rt.engine.active_node_id
        history = rt.engine.get_history(target, limit=limit)
        return {
            "node": target,
            "count": len(history),
            "history": history,
        }

    @application.post("/api/telemetry/tick")
    async def manual_tick(body: TickRequest | None = None) -> dict[str, Any]:
        rt = _rt()
        req = body or TickRequest()
        if req.nodeId is not None:
            _validate_node_or_404(req.nodeId)
        latest: dict[str, Any] = {}
        all_events: list[dict[str, Any]] = []
        for _ in range(req.count):
            latest, events = rt.engine.tick_with_events(
                node_id=req.nodeId,
                custom_values=req.customValues,
                silent=req.silent,
            )
            all_events.extend(events)
        if all_events:
            await rt.dispatcher.dispatch_many(all_events)
        return {"count": req.count, "latest": latest}

    @application.post("/api/telemetry/pause")
    async def pause_telemetry(body: PauseRequest) -> dict[str, Any]:
        _require_role(body.actor, {"operator"})
        rt = _rt()
        rt.engine.paused = body.paused
        return {"paused": rt.engine.paused}

    # ---------------- Simulator ----------------
    @application.post("/api/simulator/scenario")
    async def set_simulator_scenario(body: ScenarioRequest) -> dict[str, Any]:
        _require_role(body.actor, {"operator"})
        rt = _rt()
        if body.scenario not in SIM_SCENARIOS:
            raise HTTPException(
                status_code=422, detail=f"Invalid scenario '{body.scenario}'"
            )
        if body.nodeId is not None:
            _validate_node_or_404(body.nodeId)
        return rt.engine.set_scenario(body.scenario, node_id=body.nodeId)

    @application.post("/api/simulator/reset")
    async def reset_simulator(body: ResetRequest | None = None) -> dict[str, Any]:
        req = body or ResetRequest()
        _require_role(req.actor, {"operator"})
        rt = _rt()
        if req.nodeId is not None:
            _validate_node_or_404(req.nodeId)
        return rt.engine.reset_node(node_id=req.nodeId)

    # ---------------- PLC Control, Outage & Tamper ----------------
    @application.post("/api/control")
    async def control_plc(body: ControlRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator"})
        rt = _rt()
        dry_run_arg = body.dryRunActive
        if body.dryRunTest is not None:
            if dry_run_arg is not None and dry_run_arg != body.dryRunTest:
                raise HTTPException(
                    status_code=422,
                    detail="Contradictory 'dryRunActive' and 'dryRunTest' values",
                )
            dry_run_arg = body.dryRunTest
        try:
            plc, events = rt.engine.set_control_with_events(
                actor=_actor_label(role),
                mode=body.mode,
                auto_mode=body.autoMode,
                valve_diverted=body.valveDiverted,
                dosing_pct=body.dosingPct,
                blower_pct=body.blowerPct,
                trigger_wiper=body.triggerWiper,
                dry_run_active=dry_run_arg,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if events:
            await rt.dispatcher.dispatch_many(events)
        return {"plc": plc}

    @application.post("/api/outage")
    async def toggle_outage(body: OutageRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator"})
        rt = _rt()
        return rt.engine.set_outage(actor=_actor_label(role), online=body.online)

    @application.post("/api/tamper")
    async def toggle_tamper(body: TamperRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator"})
        rt = _rt()
        result, events = rt.engine.set_tamper(
            actor=_actor_label(role), breached=body.breached
        )
        if events:
            await rt.dispatcher.dispatch_many(events)
        return result

    # ---------------- Calibration ----------------
    @application.get("/api/calibration")
    async def get_calibration() -> dict[str, Any]:
        rt = _rt()
        return {"records": rt.storage.get_calibrations()}

    @application.post("/api/calibration")
    async def post_calibration(body: CalibrationRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator", "auditor"})
        rt = _rt()

        if body.param not in CALIBRATION_SPECS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown calibration parameter '{body.param}'",
            )
        tech = body.tech.strip()
        if not tech:
            raise HTTPException(status_code=422, detail="Technician name is required")
        if not (math.isfinite(body.ref) and math.isfinite(body.meas)):
            raise HTTPException(
                status_code=422,
                detail="Reference and measured values must be finite numbers",
            )

        existing = rt.storage.get_calibration(body.param)
        prev_fails = int(existing["fails"]) if existing else 0
        out_of_tol, new_fails, status = evaluate_calibration(
            body.param, body.ref, body.meas, prev_fails
        )

        today = utc_now_iso()[:10]
        record = rt.storage.update_calibration(
            key=body.param,
            last_check=today,
            fails=new_fails,
            status=status,
            tech=tech,
            ref=body.ref,
            meas=body.meas,
            cert_id=body.certId.strip(),
        )
        block = rt.storage.append_ledger(
            actor=_actor_label(role),
            action="CALIBRATION_CHECK",
            details=f"{record['name']} by {tech}: Ref={body.ref}, Meas={body.meas} → {status}",
        )

        if new_fails >= 2:
            ts = utc_now_iso()
            alert_id = f"cal-{uuid.uuid4().hex[:10]}"
            msg = (
                f"CPCB JULY 2025: {record['name']} failed {new_fails} consecutive "
                "checks — MANDATORY RECALIBRATION REQUIRED"
            )
            rt.storage.insert_alert(
                alert_id, ts, rt.engine.active_node_id, "s2", msg
            )
            await rt.dispatcher.dispatch(
                {
                    "alertId": alert_id,
                    "eventType": "CALIBRATION_FAILURE",
                    "severity": "s2",
                    "node": rt.engine.active_node_id,
                    "message": msg,
                    "ts": ts,
                    "payload": {
                        "param": body.param,
                        "fails": new_fails,
                        "status": status,
                    },
                }
            )

        return {
            "record": record,
            "status": status,
            "fails": new_fails,
            "outOfTolerance": out_of_tol,
            "ledgerBlock": block["block"],
        }

    # ---------------- Alerts ----------------
    @application.get("/api/alerts")
    async def list_alerts(
        limit: int = Query(default=30, ge=1, le=200),
    ) -> dict[str, Any]:
        rt = _rt()
        return {"alerts": rt.storage.get_alerts(limit=limit)}

    @application.post("/api/alerts", status_code=201)
    async def create_alert(body: AlertCreateRequest) -> dict[str, Any]:
        _require_role(body.actor, {"operator"})
        rt = _rt()
        level = body.level.strip().lower()
        if level not in {"s0", "s1", "s2"}:
            raise HTTPException(
                status_code=422, detail=f"Invalid alert level '{body.level}'"
            )
        msg = body.msg.strip()
        if not msg:
            raise HTTPException(status_code=422, detail="Alert message must not be empty")
        node_id = (
            _validate_node_or_404(body.nodeId)
            if body.nodeId is not None
            else rt.engine.active_node_id
        )
        alert_id = (body.id or "").strip() or f"ui-{uuid.uuid4().hex[:10]}"
        ts = (body.ts or "").strip() or utc_now_iso()
        alert = rt.storage.insert_alert(alert_id, ts, node_id, level, msg)
        return {"alert": alert}

    @application.post("/api/alerts/ack")
    async def ack_alert(body: AlertAckRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator"})
        rt = _rt()
        actor_name = _actor_label(role)
        note_text = body.note.strip() or "Verified on SCADA"
        updated = rt.storage.ack_alert(
            alert_id=body.alertId,
            ack_by=actor_name,
            note=note_text,
        )
        if updated is None:
            raise HTTPException(
                status_code=404, detail=f"Alert '{body.alertId}' not found"
            )
        block = rt.storage.append_ledger(
            actor=actor_name,
            action="ALERT_ACK",
            details=f"Acknowledged alert {body.alertId}: {note_text}",
        )
        return {"alert": updated, "ledgerBlock": block["block"]}

    # ---------------- Webhooks & Sink ----------------
    @application.get("/api/webhooks")
    async def list_webhooks(
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        rt = _rt()
        deliveries = rt.storage.get_webhook_deliveries(limit=limit)
        return {
            "targetUrl": rt.dispatcher.target_url,
            "count": len(deliveries),
            "deliveries": deliveries,
        }

    @application.post("/api/webhooks/sink")
    async def webhook_sink(request: Request) -> dict[str, Any]:
        rt = _rt()
        try:
            raw_body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Invalid JSON webhook payload") from exc
        if not isinstance(raw_body, dict):
            raise HTTPException(status_code=422, detail="Webhook payload must be a JSON object")

        event_type = str(
            raw_body.get("eventType") or raw_body.get("event") or "ALERT"
        )
        severity = str(raw_body.get("severity") or raw_body.get("level") or "s2")
        node_id = str(raw_body.get("node") or rt.engine.active_node_id)
        message = str(raw_body.get("message") or raw_body.get("msg") or event_type)
        ts = str(raw_body.get("ts") or utc_now_iso())
        alert_id = str(raw_body.get("alertId") or "")
        inner_payload = raw_body.get("payload")
        if not isinstance(inner_payload, dict):
            inner_payload = dict(raw_body)
        stored_payload = {
            "eventType": event_type,
            "severity": severity,
            "node": node_id,
            "message": message,
            "ts": ts,
            "payload": inner_payload,
            **{
                k: v
                for k, v in raw_body.items()
                if k not in {"eventType", "severity", "node", "message", "ts", "payload", "alertId"}
            },
        }
        delivery_id = rt.storage.record_webhook_delivery(
            alert_id=alert_id,
            target_url=rt.dispatcher.target_url,
            event_type=event_type,
            severity=severity,
            node_id=node_id,
            payload=stored_payload,
            status_code=200,
            response_body='{"status":"received"}',
            ts=ts,
        )
        return {"status": "received", "statusCode": 200, "id": delivery_id}

    # ---------------- Un-Truncated SHA-256 Audit Ledger ----------------
    @application.get("/api/ledger")
    async def get_ledger(
        order: str = Query(default="desc"),
        limit: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        rt = _rt()
        total, blocks = rt.storage.get_ledger(order=order, limit=limit)
        return {"totalBlocks": total, "blocks": blocks}

    @application.get("/api/ledger/verify")
    async def verify_ledger() -> dict[str, Any]:
        rt = _rt()
        return rt.storage.verify_chain()

    @application.post("/api/ledger", status_code=201)
    async def post_ledger(body: LedgerAppendRequest) -> dict[str, Any]:
        role = _require_role(body.actor, {"operator", "auditor"})
        rt = _rt()
        action = body.action.strip()
        details = body.details.strip()
        if not action or not details:
            raise HTTPException(
                status_code=422, detail="'action' and 'details' must not be empty"
            )
        return rt.storage.append_ledger(
            actor=_actor_label(role),
            action=action,
            details=details,
        )

    # ---------------- Industrial Protocols ----------------
    @application.get("/api/protocols/cpcb")
    async def get_cpcb_protocol(node: str | None = None) -> dict[str, Any]:
        rt = _rt()
        target = _validate_node_or_404(node) if node is not None else None
        frame = rt.engine.get_latest_frame(target)
        return format_cpcb_ocems(frame)

    @application.get("/api/protocols/sparkplug")
    async def get_sparkplug_protocol(
        node: str | None = None,
        msg_type: str = Query(default="DDATA"),
    ) -> dict[str, Any]:
        rt = _rt()
        target = _validate_node_or_404(node) if node is not None else None
        frame = rt.engine.get_latest_frame(target)
        return format_sparkplug_b(
            frame, msg_type=msg_type, bd_seq=rt.engine.bd_seq
        )

    # ---------------- WebSocket Telemetry Stream ----------------
    @application.websocket("/ws/telemetry")
    async def ws_telemetry(websocket: WebSocket, node: str | None = None) -> None:
        rt = _rt()
        stream_node = node or rt.engine.active_node_id
        if stream_node not in NODE_MAP:
            await websocket.close(code=1008, reason=f"Unknown node '{stream_node}'")
            return

        await websocket.accept()
        try:
            await websocket.send_json(rt.engine.get_latest_frame(stream_node))
            while True:
                try:
                    raw_msg = await asyncio.wait_for(
                        websocket.receive_text(), timeout=rt.tick_interval
                    )
                except asyncio.TimeoutError:
                    await websocket.send_json(rt.engine.get_latest_frame(stream_node))
                    continue

                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    await websocket.send_json(
                        {"type": "error", "code": 400, "detail": "Invalid JSON message"}
                    )
                    continue

                msg_type = msg.get("type")
                if msg_type == "ping":
                    await websocket.send_json({"type": "pong", "ts": utc_now_iso()})
                elif msg_type == "select_node":
                    candidate = str(msg.get("nodeId", ""))
                    if candidate not in NODE_MAP:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "code": 404,
                                "detail": f"Unknown node '{candidate}'",
                            }
                        )
                    else:
                        stream_node = candidate
                        rt.engine.select_node(candidate)
                        await websocket.send_json(rt.engine.get_latest_frame(stream_node))
                elif msg_type == "tick":
                    frame, events = rt.engine.tick_with_events(node_id=stream_node)
                    if events:
                        await rt.dispatcher.dispatch_many(events)
                    await websocket.send_json(frame)
                elif msg_type == "control":
                    actor = msg.get("actor", "")
                    role = normalize_role(str(actor))
                    if role != "operator":
                        await websocket.send_json(
                            {
                                "type": "error",
                                "code": 403,
                                "detail": f"Role '{actor}' is not authorized for control",
                            }
                        )
                        continue
                    try:
                        req_ctrl = ControlRequest.model_validate(
                            {k: v for k, v in msg.items() if k != "type"}
                        )
                        dry_run_arg = req_ctrl.dryRunActive
                        if req_ctrl.dryRunTest is not None:
                            if dry_run_arg is not None and dry_run_arg != req_ctrl.dryRunTest:
                                raise ValueError("Contradictory 'dryRunActive' and 'dryRunTest' values")
                            dry_run_arg = req_ctrl.dryRunTest
                        plc, events = rt.engine.set_control_with_events(
                            actor=_actor_label(role),
                            mode=req_ctrl.mode,
                            auto_mode=req_ctrl.autoMode,
                            valve_diverted=req_ctrl.valveDiverted,
                            dosing_pct=req_ctrl.dosingPct,
                            blower_pct=req_ctrl.blowerPct,
                            trigger_wiper=req_ctrl.triggerWiper,
                            dry_run_active=dry_run_arg,
                        )
                        if events:
                            await rt.dispatcher.dispatch_many(events)
                        await websocket.send_json({"type": "control_ack", "plc": plc})
                    except PermissionError as exc:
                        await websocket.send_json(
                            {"type": "error", "code": 409, "detail": str(exc)}
                        )
                    except ValueError as exc:
                        await websocket.send_json(
                            {"type": "error", "code": 422, "detail": str(exc)}
                        )
                else:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "code": 422,
                            "detail": f"Unsupported message type '{msg_type}'",
                        }
                    )
        except WebSocketDisconnect:
            return

    return application


app = create_app()
