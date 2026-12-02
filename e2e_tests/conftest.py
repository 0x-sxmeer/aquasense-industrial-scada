"""Pytest configuration, zero-cheating target resolution, and shared E2E fixtures."""

from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
import pytest_asyncio

from cdp_client import ChromeSession, InterceptResponse

E2E_DIR = Path(__file__).resolve().parent
WORKSPACE_ROOT = E2E_DIR.parent
BACKEND_APP = WORKSPACE_ROOT / "backend" / "app.py"
FIRMWARE_INO = WORKSPACE_ROOT / "04_ESP32_Firmware" / "esp32_aquasense_firmware.ino"
VSWHERE_EXE = Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe")

USGS_MOCK_SAMPLES: dict[str, dict[str, Any]] = {
    "01646500": {"name": "Potomac River near Wash, DC", "ph": 7.75, "temp": 11.4, "tur": 2.4, "sc": 285, "do": 9.8, "flowCfs": 3850},
    "07374000": {"name": "Mississippi River at Baton Rouge, LA", "ph": 7.82, "temp": 14.8, "tur": 18.5, "sc": 410, "do": 8.6, "flowCfs": 195000},
    "09380000": {"name": "Colorado River at Lees Ferry, AZ", "ph": 8.05, "temp": 9.6, "tur": 1.8, "sc": 690, "do": 10.2, "flowCfs": 8200},
    "02336490": {"name": "Chattahoochee River, GA", "ph": 7.12, "temp": 13.9, "tur": 4.1, "sc": 145, "do": 9.4, "flowCfs": 1420},
    "14211720": {"name": "Willamette River at Portland, OR", "ph": 7.38, "temp": 10.2, "tur": 3.2, "sc": 92, "do": 10.9, "flowCfs": 16400},
    "08330000": {"name": "Rio Grande at Albuquerque, NM", "ph": 8.15, "temp": 11.8, "tur": 12.6, "sc": 520, "do": 8.9, "flowCfs": 640},
}


def build_usgs_json(site_id: str, override: dict[str, Any] | None = None) -> str:
    sample = {**USGS_MOCK_SAMPLES.get(site_id, USGS_MOCK_SAMPLES["01646500"]), **(override or {})}
    codes = [
        ("00400", str(sample["ph"])),
        ("00010", str(sample["temp"])),
        ("63680", str(sample["tur"])),
        ("00095", str(sample["sc"])),
        ("00300", str(sample["do"])),
        ("00060", str(sample["flowCfs"])),
    ]
    ts = [
        {
            "sourceInfo": {"siteName": sample["name"]},
            "variable": {"variableCode": [{"value": code}]},
            "values": [{"value": [{"value": val}]}],
        }
        for code, val in codes
    ]
    return json.dumps({"value": {"timeSeries": ts}})


def default_usgs_handler(url: str, _method: str) -> InterceptResponse | None:
    if "waterservices.usgs.gov" not in url:
        return None
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    site_id = (qs.get("sites") or ["01646500"])[0]
    return InterceptResponse(status=200, body=build_usgs_json(site_id))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--base-url", action="store", default=None, help="Existing AquaSense server base URL")
    parser.addoption("--contract-mock", action="store_true", default=False, help="Run E2E self-test against contract_mock_server.py")
    parser.addoption("--firmware-only", action="store_true", default=False, help="Run firmware-only checks")


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_health(base_url: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/api/health", timeout=2.0)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.15)
    return False


def pytest_sessionstart(session: pytest.Session) -> None:
    if session.config.option.collectonly:
        return
    base_url = session.config.getoption("--base-url") or os.environ.get("AQUASENSE_URL")
    contract_mock = session.config.getoption("--contract-mock") or os.environ.get("AQUASENSE_CONTRACT_MOCK") == "1"
    firmware_only = session.config.getoption("--firmware-only")

    if base_url:
        if not _wait_for_health(base_url.rstrip("/"), timeout=10.0):
            pytest.exit(f"TARGET_UNREACHABLE: {base_url}/api/health did not return 200 OK", returncode=2)
        return

    if contract_mock:
        print(
            "\n[E2E MODE: CONTRACT_MOCK] Self-testing E2E harness against contract fixture "
            "(NOT a production/M1/M3 pass)."
        )
        return

    if firmware_only:
        if not FIRMWARE_INO.exists():
            pytest.exit(
                f"TARGET_NOT_READY: {FIRMWARE_INO} not found. Run with --contract-mock only for E2E track self-test.",
                returncode=2,
            )
        return

    if not BACKEND_APP.exists():
        pytest.exit(
            "TARGET_NOT_READY: backend/app.py not found in c:\\Hackaton\\SDG and AQUASENSE_URL is not set. "
            "Run with --contract-mock only for E2E track infrastructure self-testing.",
            returncode=2,
        )


def _kill_proc_tree(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


@pytest.fixture(scope="session")
def target_info(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    base_url = request.config.getoption("--base-url") or os.environ.get("AQUASENSE_URL")
    contract_mock = request.config.getoption("--contract-mock") or os.environ.get("AQUASENSE_CONTRACT_MOCK") == "1"

    if base_url:
        url = base_url.rstrip("/")
        if not _wait_for_health(url, timeout=10.0):
            pytest.exit(f"TARGET_UNREACHABLE: {url}/api/health failed", returncode=2)
        yield {
            "mode": "live_url",
            "base_url": url,
            "is_mock": False,
            "workspace_root": WORKSPACE_ROOT,
            "db_path": None,
            "restart": None,
        }
        return

    db_dir = tmp_path_factory.mktemp("aquasense_db")
    db_path = str(db_dir / "aquasense_e2e.db")
    port = _get_free_port()
    url = f"http://127.0.0.1:{port}"

    if contract_mock:
        module_target = "contract_mock_server:app"
        cwd = str(E2E_DIR)
        mode_name = "contract_mock"
        is_mock = True
    else:
        if not BACKEND_APP.exists():
            pytest.exit("TARGET_NOT_READY: backend/app.py missing", returncode=2)
        module_target = "backend.app:app"
        cwd = str(WORKSPACE_ROOT)
        mode_name = "live_backend"
        is_mock = False

    holder: dict[str, Any] = {"proc": None}

    def start_server(extra_env: dict[str, str] | None = None) -> None:
        env = os.environ.copy()
        env["AQUASENSE_DB_PATH"] = db_path
        env["PYTHONPATH"] = str(WORKSPACE_ROOT) + os.pathsep + str(E2E_DIR)
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-m", "uvicorn", module_target, "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        holder["proc"] = proc
        if not _wait_for_health(url, timeout=15.0):
            out, err = proc.communicate(timeout=2) if proc.poll() is not None else (b"", b"")
            _kill_proc_tree(proc)
            raise RuntimeError(f"Server {module_target} failed to become healthy on {url}: {err.decode(errors='replace')}")

    def restart_server(extra_env: dict[str, str] | None = None) -> None:
        _kill_proc_tree(holder["proc"])
        holder["proc"] = None
        start_server(extra_env=extra_env)

    start_server()
    try:
        yield {
            "mode": mode_name,
            "base_url": url,
            "is_mock": is_mock,
            "workspace_root": WORKSPACE_ROOT,
            "db_path": db_path,
            "restart": restart_server,
        }
    finally:
        _kill_proc_tree(holder["proc"])


@pytest_asyncio.fixture
async def http_client(target_info: dict[str, Any]):
    async with httpx.AsyncClient(base_url=target_info["base_url"], timeout=10.0) as client:
        yield client


_EDGE_JITTER = {
    "ph": 0.001,
    "temp": 0.01,
    "tur": 0.002,
    "tds": 0.2,
    "do": 0.002,
    "orp": 0.2,
    "chl": 0.001,
}


class EdgeProbeController:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.payload: dict[str, Any] = {
            "ph": 7.35, "temp": 24.5, "tur": 0.85, "tds": 295.0,
            "do": 6.80, "orp": 390.0, "chl": 0.48, "flow": 84.0,
        }
        self._pinned: set[str] = set()
        self._tick: int = 0
        self.status: int = 200
        self.raw_body: str | None = None
        self.url: str = ""
        self.plc_enabled: bool = False
        self.auto_mode: bool = True
        self.valve_diverted: bool = False
        self.dosing_pct: int = 20
        self.blower_pct: int = 45
        self.wiper_deadline: float = 0.0
        self.dry_run_active: bool = False
        self.control_requests: list[dict[str, Any]] = []

    def reset(self) -> None:
        with self._lock:
            self.payload = {
                "ph": 7.35, "temp": 24.5, "tur": 0.85, "tds": 295.0,
                "do": 6.80, "orp": 390.0, "chl": 0.48, "flow": 84.0,
            }
            self._pinned = set()
            self._tick = 0
            self.status = 200
            self.raw_body = None
            self.plc_enabled = False
            self.auto_mode = True
            self.valve_diverted = False
            self.dosing_pct = 20
            self.blower_pct = 45
            self.wiper_deadline = 0.0
            self.dry_run_active = False
            self.control_requests = []

    def enable_plc(self) -> None:
        with self._lock:
            self.plc_enabled = True

    def set_values(self, **kwargs: Any) -> None:
        with self._lock:
            self.status = 200
            self.raw_body = None
            self._pinned.update(kwargs.keys())
            self.payload = {**self.payload, **kwargs}

    def _plc_snapshot(self, flow_val: float | None) -> dict[str, Any]:
        rem_sec = max(0, math.ceil(self.wiper_deadline - time.monotonic())) if self.wiper_deadline > time.monotonic() else 0
        dry_tripped = self.dry_run_active or flow_val is None or (not math.isfinite(flow_val)) or flow_val < 15.0
        return {
            "mode": "AUTO SCADA" if self.auto_mode else "MANUAL OVERRIDE",
            "autoMode": self.auto_mode,
            "valveDiverted": self.valve_diverted,
            "dosingPct": 0 if dry_tripped else self.dosing_pct,
            "blowerPct": 0 if dry_tripped else self.blower_pct,
            "wiperActive": rem_sec > 0,
            "wiperRemainingSec": rem_sec,
            "dryRunTripped": dry_tripped,
            "wdtBeat": self._tick,
        }

    def handle_control(self, raw_body: str) -> tuple[int, dict[str, Any]]:
        try:
            body = json.loads(raw_body) if raw_body else None
        except json.JSONDecodeError:
            return 400, {"status": "error", "code": 400, "message": "Invalid JSON"}
        if not isinstance(body, dict) or not body:
            return 400, {"status": "error", "code": 400, "message": "Empty or non-object JSON"}

        actor = str(body.get("actor", "")).strip().lower()
        if actor not in {"operator", "plant operator"}:
            return 403, {"status": "error", "code": 403, "message": "Forbidden: operator role required"}

        with self._lock:
            target_auto = self.auto_mode
            mode_val = body.get("mode")
            auto_val = body.get("autoMode")
            if mode_val is not None:
                if not isinstance(mode_val, str):
                    return 400, {"status": "error", "code": 400, "message": "Invalid mode type"}
                norm = mode_val.strip().upper()
                if norm in {"AUTO", "AUTO SCADA"}:
                    target_auto = True
                elif norm in {"MANUAL", "MANUAL OVERRIDE"}:
                    target_auto = False
                else:
                    return 400, {"status": "error", "code": 400, "message": "Invalid mode"}
                if auto_val is not None:
                    if not isinstance(auto_val, bool) or auto_val != target_auto:
                        return 400, {"status": "error", "code": 400, "message": "Contradictory mode/autoMode"}
            elif auto_val is not None:
                if not isinstance(auto_val, bool):
                    return 400, {"status": "error", "code": 400, "message": "Invalid autoMode"}
                target_auto = auto_val

            dosing = body.get("dosingPct")
            if dosing is not None:
                if isinstance(dosing, bool) or not isinstance(dosing, int) or not (0 <= dosing <= 100):
                    return 400, {"status": "error", "code": 400, "message": "Invalid dosingPct"}

            blower = body.get("blowerPct")
            if blower is not None:
                if isinstance(blower, bool) or not isinstance(blower, int) or not (0 <= blower <= 100):
                    return 400, {"status": "error", "code": 400, "message": "Invalid blowerPct"}

            valve = body.get("valveDiverted")
            if valve is not None and not isinstance(valve, bool):
                return 400, {"status": "error", "code": 400, "message": "Invalid valveDiverted"}

            trig_wiper = body.get("triggerWiper")
            if trig_wiper is not None and not isinstance(trig_wiper, bool):
                return 400, {"status": "error", "code": 400, "message": "Invalid triggerWiper"}

            dry_req = body.get("dryRunActive")
            if dry_req is not None and not isinstance(dry_req, bool):
                return 400, {"status": "error", "code": 400, "message": "Invalid dryRunActive"}

            returning_to_auto = (
                not self.auto_mode
                and target_auto
                and valve is False
                and dosing is None
                and blower is None
            )
            manual_req = (valve is not None) or (dosing is not None) or (blower is not None)
            if target_auto and manual_req and not returning_to_auto:
                return 409, {"status": "error", "code": 409, "message": "Manual actuator override blocked while in AUTO SCADA mode"}

            self.plc_enabled = True
            self.auto_mode = target_auto
            if returning_to_auto:
                self.valve_diverted = False
            if not self.auto_mode:
                if valve is not None:
                    self.valve_diverted = valve
                if dosing is not None:
                    self.dosing_pct = dosing
                if blower is not None:
                    self.blower_pct = blower
            if trig_wiper:
                if self.wiper_deadline <= time.monotonic():
                    self.wiper_deadline = time.monotonic() + 5.0
            if dry_req is not None:
                self.dry_run_active = dry_req
                if not dry_req and self.auto_mode:
                    tur_val = float(self.payload.get("tur", 0.85) or 0.0)
                    do_val = float(self.payload.get("do", 6.80) or 6.5)
                    self.dosing_pct = min(100, max(10, round(15.0 + tur_val * 12.0)))
                    self.blower_pct = min(100, max(25, 85 if do_val < 5.5 else 45))

            raw_flow = 8.2 if self.dry_run_active else self.payload.get("flow", 84.0)
            flow_val = float(raw_flow) if isinstance(raw_flow, (int, float)) else None
            self.control_requests.append(dict(body))
            return 200, {"status": "ok", "plc": self._plc_snapshot(flow_val)}

    def render_payload(self) -> dict[str, Any]:
        with self._lock:
            self._tick += 1
            sign = 1.0 if (self._tick & 1) else -1.0
            out = dict(self.payload)
            for k, amp in _EDGE_JITTER.items():
                if k not in self._pinned and isinstance(out.get(k), (int, float)):
                    out[k] = round(float(out[k]) + sign * amp, 6)
            if self.plc_enabled:
                if self.dry_run_active:
                    out["flow"] = 8.2
                raw_flow = out.get("flow")
                flow_val = float(raw_flow) if isinstance(raw_flow, (int, float)) else None
                if self.auto_mode:
                    tur_val = float(out.get("tur", 0.85)) if isinstance(out.get("tur"), (int, float)) else 0.0
                    do_val = float(out.get("do", 6.80)) if isinstance(out.get("do"), (int, float)) else 6.5
                    self.dosing_pct = min(100, max(10, round(15.0 + tur_val * 12.0)))
                    self.blower_pct = min(100, max(25, 85 if do_val < 5.5 else 45))
                out["plc"] = self._plc_snapshot(flow_val)
            return out

    def set_raw(self, raw_body: str, status: int = 200) -> None:
        with self._lock:
            self.raw_body = raw_body
            self.status = status


@pytest.fixture(scope="session")
def _edge_probe_session():
    ctrl = EdgeProbeController()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            body = ctrl.raw_body if ctrl.raw_body is not None else json.dumps(ctrl.render_payload())
            data = body.encode("utf-8")
            self.send_response(ctrl.status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
            if path == "/control":
                status_code, resp_obj = ctrl.handle_control(raw)
            else:
                status_code, resp_obj = 404, {"status": "error", "code": 404, "message": "Not Found"}
            data = json.dumps(resp_obj).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    ctrl.url = f"http://127.0.0.1:{port}/data"
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield ctrl
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def edge_probe(_edge_probe_session: EdgeProbeController) -> EdgeProbeController:
    _edge_probe_session.reset()
    return _edge_probe_session


@pytest.fixture(scope="session")
def chrome_browser(tmp_path_factory: pytest.TempPathFactory) -> ChromeSession:
    cdp_dir = tmp_path_factory.mktemp("chrome_cdp")
    dl_dir = tmp_path_factory.mktemp("chrome_dl")
    session = ChromeSession(user_data_dir=str(cdp_dir), download_dir=str(dl_dir))
    asyncio.run(session.start())
    try:
        yield session
    finally:
        session.close_sync()


@pytest_asyncio.fixture
async def page(chrome_browser: ChromeSession, target_info: dict[str, Any]):
    chrome_browser.clear_errors()
    await chrome_browser.set_viewport(1280, 800, dpr=1.0, mobile=False)
    await chrome_browser.set_emulated_media("")
    await chrome_browser.enable_fetch(["*waterservices.usgs.gov*"], default_usgs_handler)
    await chrome_browser.goto(target_info["base_url"])
    await chrome_browser.wait_for(
        "document.querySelectorAll('#cardsGrid .t-card').length === 8 && "
        "document.querySelector('#wqiVal')?.textContent.trim() !== '--'",
        timeout=12.0,
    )
    yield chrome_browser
    await chrome_browser.disable_fetch()
    await chrome_browser.set_emulated_media("")
    await chrome_browser.set_viewport(1280, 800, dpr=1.0, mobile=False)
    try:
        chrome_browser.assert_no_errors()
    finally:
        if not target_info["is_mock"]:
            try:
                async with httpx.AsyncClient(base_url=target_info["base_url"], timeout=5.0) as cl:
                    h_res = await cl.get("/api/health")
                    d_res = await cl.get("/data")
                    n_res = await cl.get("/api/nodes")
                    if h_res.status_code == 200 and h_res.json().get("paused"):
                        await cl.post("/api/telemetry/pause", json={"actor": "operator", "paused": False})
                    if d_res.status_code == 200:
                        d = d_res.json()
                        if d.get("tamperSeal") == "BREACHED":
                            await cl.post("/api/tamper", json={"actor": "operator", "breached": False})
                        if not d.get("link", {}).get("online", True):
                            await cl.post("/api/outage", json={"actor": "operator", "online": True})
                        plc = d.get("plc", {})
                        if (not plc.get("autoMode", True)) or plc.get("dryRunTripped", False):
                            payload: dict[str, Any] = {"actor": "operator", "dryRunActive": False}
                            if not plc.get("autoMode", True):
                                payload["mode"] = "AUTO"
                                payload["valveDiverted"] = False
                            await cl.post("/api/control", json=payload)
                        if d.get("node") != "NODE-04":
                            await cl.post("/api/nodes/NODE-04/select")
                    if n_res.status_code == 200:
                        reset_ids = {
                            node["id"]
                            for node in n_res.json().get("nodes", [])
                            if node.get("scenario") != "normal"
                        }
                        if d_res.status_code == 200:
                            plc_d = d.get("plc", {})
                            if plc_d.get("valveDiverted") or plc_d.get("dryRunTripped"):
                                reset_ids.add(d.get("node", "NODE-04"))
                        for nid in reset_ids:
                            await cl.post(
                                "/api/simulator/reset",
                                json={"actor": "operator", "nodeId": nid},
                            )
            except httpx.HTTPError:
                pass


def find_vs_install() -> Path | None:
    if VSWHERE_EXE.exists():
        out = subprocess.check_output(
            [
                str(VSWHERE_EXE),
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            text=True,
        ).strip()
        if out:
            return Path(out.splitlines()[0])
    fallback = Path(r"C:\Program Files\Microsoft Visual Studio\2022\Community")
    return fallback if fallback.exists() else None


@pytest.fixture
def msvc_runner(tmp_path: Path) -> Callable[[Path, list[Path] | None, list[str] | None], tuple[int, str, int, str]]:
    vs_path = find_vs_install()
    if vs_path is None:
        pytest.fail("MSVC Visual Studio installation not found via vswhere.exe")
    vcvars = vs_path / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
    if not vcvars.exists():
        pytest.fail(f"vcvarsall.bat not found at {vcvars}")

    def _compile_and_run(
        cpp_file: Path,
        include_dirs: list[Path] | None = None,
        extra_flags: list[str] | None = None,
    ) -> tuple[int, str, int, str]:
        exe_path = tmp_path / "fw_test.exe"
        obj_dir = tmp_path.as_posix().rstrip("/") + "/"
        sources = [cpp_file]
        ino_compile = cpp_file.parent / "test_ino_compile.cpp"
        if cpp_file.name == "test_firmware.cpp" and ino_compile.exists():
            sources.append(ino_compile)
        inc_flags = " ".join(f'/I "{d}"' for d in (include_dirs or []))
        def_flags = " ".join(extra_flags or [])
        src_flags = " ".join(f'"{s}"' for s in sources)
        cmd_script = tmp_path / "_build_fw.cmd"
        cmd_script.write_text(
            "@echo off\r\n"
            f'call "{vcvars}" x64 >nul\r\n'
            f'if errorlevel 1 exit /b %errorlevel%\r\n'
            f'cl /nologo /EHsc /std:c++17 /W4 /utf-8 {def_flags} {inc_flags} {src_flags} /Fe:"{exe_path}" /Fo:"{obj_dir}"\r\n',
            encoding="utf-8",
        )
        cproc = subprocess.run(["cmd", "/c", str(cmd_script)], capture_output=True, text=True)
        cout = (cproc.stdout or "") + (cproc.stderr or "")
        if cproc.returncode != 0:
            return cproc.returncode, cout, -1, ""
        rproc = subprocess.run([str(exe_path)], capture_output=True, text=True, timeout=15)
        rout = (rproc.stdout or "") + (rproc.stderr or "")
        return cproc.returncode, cout, rproc.returncode, rout

    return _compile_and_run
