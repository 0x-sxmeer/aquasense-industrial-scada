"""Async Headless Google Chrome CDP driver for AquaSense E2E verification."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
import websockets

DEFAULT_CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


@dataclass
class InterceptResponse:
    status: int = 200
    headers: dict[str, str] | None = None
    body: str = ""
    delay_sec: float = 0.0
    fail_reason: str | None = None  # e.g. "Failed", "TimedOut", "ConnectionRefused"


RouteHandler = Callable[[str, str], InterceptResponse | Awaitable[InterceptResponse] | None]


class ChromeSession:
    """Manages a Headless Chrome instance over CDP using a dedicated I/O loop thread.

    Using an internal dedicated event-loop thread makes a single session-scoped
    ChromeSession safely callable from any function-scoped pytest-asyncio test loop.
    """

    def __init__(
        self,
        chrome_exe: str | None = None,
        user_data_dir: str | None = None,
        download_dir: str | None = None,
        stub_print: bool = True,
    ) -> None:
        self.chrome_exe = chrome_exe or os.environ.get("AQUASENSE_CHROME_EXE", DEFAULT_CHROME_EXE)
        self._owns_tmp = user_data_dir is None
        self.user_data_dir = user_data_dir or tempfile.mkdtemp(prefix="aquasense_cdp_")
        self.download_dir = download_dir or os.path.join(self.user_data_dir, "downloads")
        os.makedirs(self.download_dir, exist_ok=True)
        self.stub_print = stub_print

        self.proc: subprocess.Popen[bytes] | None = None
        self.port: int | None = None
        self.ws: Any = None
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._fetch_tasks: set[asyncio.Task[None]] = set()
        self._route_handler: RouteHandler | None = None

        self.console_errors: list[str] = []
        self.page_errors: list[str] = []

        self._io_loop: asyncio.AbstractEventLoop | None = None
        self._io_thread: threading.Thread | None = None
        self._started = threading.Event()

    def _ensure_io_thread(self) -> asyncio.AbstractEventLoop:
        if self._io_loop is not None and self._io_thread is not None and self._io_thread.is_alive():
            return self._io_loop
        self._started.clear()

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._io_loop = loop
            self._started.set()
            loop.run_forever()
            loop.close()

        self._io_thread = threading.Thread(target=_runner, name="cdp-io-loop", daemon=True)
        self._io_thread.start()
        self._started.wait(timeout=5.0)
        assert self._io_loop is not None
        return self._io_loop

    async def _run_on_io(self, coro: Awaitable[Any]) -> Any:
        loop = self._ensure_io_thread()
        cfut = asyncio.run_coroutine_threadsafe(coro, loop)
        return await asyncio.wrap_future(cfut)

    async def start(self) -> "ChromeSession":
        return await self._run_on_io(self._start_impl())

    async def _start_impl(self) -> "ChromeSession":
        if not os.path.exists(self.chrome_exe):
            raise FileNotFoundError(f"Chrome executable not found at {self.chrome_exe}")

        args = [
            self.chrome_exe,
            "--headless",
            "--remote-debugging-port=0",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--mute-audio",
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        port_file = os.path.join(self.user_data_dir, "DevToolsActivePort")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"Chrome exited prematurely with code {self.proc.returncode}")
            if os.path.exists(port_file):
                try:
                    with open(port_file, "r", encoding="utf-8") as fh:
                        lines = fh.read().strip().splitlines()
                    if lines and lines[0].isdigit():
                        self.port = int(lines[0])
                        break
                except OSError:
                    pass
            await asyncio.sleep(0.05)

        if self.port is None:
            await self._close_impl()
            raise TimeoutError("Timed out waiting for Chrome DevToolsActivePort")

        ws_url: str | None = None
        async with httpx.AsyncClient(timeout=5.0) as client:
            for _ in range(40):
                try:
                    resp = await client.get(f"http://127.0.0.1:{self.port}/json/list")
                    if resp.status_code == 200:
                        targets = resp.json()
                        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                        if pages:
                            ws_url = pages[0]["webSocketDebuggerUrl"]
                            break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)

        if not ws_url:
            await self._close_impl()
            raise RuntimeError("Could not resolve CDP page WebSocket target")

        self.ws = await websockets.connect(ws_url, max_size=16 * 1024 * 1024)
        self._reader_task = asyncio.create_task(self._reader_loop())

        await self._send_impl("Page.enable")
        await self._send_impl("Runtime.enable")
        await self._send_impl("DOM.enable")
        await self._send_impl(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": self.download_dir, "eventsEnabled": False},
        )
        if self.stub_print:
            await self._send_impl(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "window.__printCalls = 0;"
                        "window.print = function() { window.__printCalls += 1; };"
                    )
                },
            )
        await self._set_viewport_impl(1280, 800, dpr=1.0, mobile=False)
        return self

    async def _reader_loop(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                else:
                    self._handle_event(msg)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:
            self.page_errors.append(f"CDP reader error: {exc}")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("CDP WebSocket closed"))
            self._pending.clear()

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args", [])
                text = " ".join(str(a.get("value", a.get("description", ""))) for a in args)
                self.console_errors.append(text)
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails", {})
            exc = details.get("exception", {})
            text = exc.get("description") or details.get("text") or "Uncaught JS exception"
            self.page_errors.append(text)
        elif method == "Fetch.requestPaused":
            task = asyncio.create_task(self._on_fetch_paused(params))
            self._fetch_tasks.add(task)
            task.add_done_callback(self._fetch_tasks.discard)

    async def _on_fetch_paused(self, params: dict[str, Any]) -> None:
        request_id = params["requestId"]
        req = params.get("request", {})
        url = req.get("url", "")
        method = req.get("method", "GET")
        try:
            if self._route_handler is None:
                await self._send_impl("Fetch.continueRequest", {"requestId": request_id})
                return
            res = self._route_handler(url, method)
            if asyncio.iscoroutine(res):
                res = await res
            if res is None:
                await self._send_impl("Fetch.continueRequest", {"requestId": request_id})
                return
            if res.delay_sec > 0:
                await asyncio.sleep(res.delay_sec)
            if res.fail_reason:
                await self._send_impl(
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": res.fail_reason},
                )
                return
            hdrs = res.headers or {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}
            header_list = [{"name": k, "value": v} for k, v in hdrs.items()]
            body_b64 = base64.b64encode(res.body.encode("utf-8")).decode("ascii")
            await self._send_impl(
                "Fetch.fulfillRequest",
                {
                    "requestId": request_id,
                    "responseCode": res.status,
                    "responseHeaders": header_list,
                    "body": body_b64,
                },
            )
        except Exception:
            try:
                await self._send_impl("Fetch.continueRequest", {"requestId": request_id})
            except Exception:
                pass

    async def _send_impl(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        if self.ws is None:
            raise RuntimeError("CDP WebSocket is not connected")
        self._msg_id += 1
        mid = self._msg_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[mid] = fut
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        res = await asyncio.wait_for(fut, timeout=timeout)
        if "error" in res:
            raise RuntimeError(f"CDP {method} failed: {res['error']}")
        return res.get("result", {})

    async def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        return await self._run_on_io(self._send_impl(method, params, timeout))

    async def _set_viewport_impl(self, width: int, height: int, dpr: float = 1.0, mobile: bool = False) -> None:
        await self._send_impl(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": dpr,
                "mobile": mobile,
            },
        )

    async def enable_fetch(self, url_patterns: list[str], handler: RouteHandler) -> None:
        async def _op() -> None:
            self._route_handler = handler
            patterns = [{"urlPattern": p, "requestStage": "Request"} for p in url_patterns]
            await self._send_impl("Fetch.enable", {"patterns": patterns})

        await self._run_on_io(_op())

    async def disable_fetch(self) -> None:
        async def _op() -> None:
            self._route_handler = None
            try:
                await self._send_impl("Fetch.disable")
            except Exception:
                pass

        await self._run_on_io(_op())

    async def set_viewport(self, width: int, height: int, dpr: float = 1.0, mobile: bool = False) -> None:
        await self._run_on_io(self._set_viewport_impl(width, height, dpr, mobile))

    async def set_emulated_media(self, media: str = "") -> None:
        await self.send("Emulation.setEmulatedMedia", {"media": media})

    async def goto(self, url: str, timeout: float = 15.0) -> None:
        await self.send("Page.navigate", {"url": url})
        await self.wait_for("document.readyState === 'complete'", timeout=timeout)

    async def reload(self, timeout: float = 15.0) -> None:
        await self.send("Page.reload", {"ignoreCache": True})
        await self.wait_for("document.readyState === 'complete' && window.__aquasenseReady !== false", timeout=timeout)

    async def eval(self, js: str, await_promise: bool = True) -> Any:
        res = await self.send(
            "Runtime.evaluate",
            {
                "expression": js,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc = details.get("exception", {})
            msg = exc.get("description") or details.get("text") or "JS evaluation error"
            raise RuntimeError(f"Runtime.evaluate exception: {msg}")
        return res.get("result", {}).get("value")

    async def wait_for(self, predicate_js: str, timeout: float = 10.0, poll: float = 0.08) -> Any:
        deadline = time.monotonic() + timeout
        last_val = None
        while time.monotonic() < deadline:
            try:
                last_val = await self.eval(f"Boolean({predicate_js})", await_promise=True)
                if last_val:
                    return last_val
            except Exception:
                pass
            await asyncio.sleep(poll)
        raise TimeoutError(f"Timed out after {timeout}s waiting for: {predicate_js} (last={last_val})")

    async def _scroll_and_bbox(self, selector: str) -> dict[str, float]:
        box = await self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) return null;
                el.scrollIntoView({{block: 'center', inline: 'center'}});
                const r = el.getBoundingClientRect();
                return {{
                    left: r.left, top: r.top, right: r.right, bottom: r.bottom,
                    width: r.width, height: r.height,
                    cx: r.left + r.width / 2, cy: r.top + r.height / 2,
                    disabled: Boolean(el.disabled)
                }};
            }})()"""
        )
        if not box:
            raise AssertionError(f"Element not found for selector: {selector}")
        if box["width"] <= 0 or box["height"] <= 0:
            raise AssertionError(f"Element is not visible (0-size bbox): {selector}")
        return box

    async def click(self, selector: str) -> None:
        box = await self._scroll_and_bbox(selector)
        if box["disabled"]:
            raise AssertionError(f"Cannot click disabled element: {selector}")
        cx, cy = box["cx"], box["cy"]
        try:
            doc = await self.send("DOM.getDocument", {"depth": 1})
            node = await self.send(
                "DOM.querySelector",
                {"nodeId": doc["root"]["nodeId"], "selector": selector},
            )
            if node.get("nodeId"):
                bm = await self.send("DOM.getBoxModel", {"nodeId": node["nodeId"]})
                quad = bm["model"]["content"]
                cx = (quad[0] + quad[2] + quad[4] + quad[6]) / 4.0
                cy = (quad[1] + quad[3] + quad[5] + quad[7]) / 4.0
        except Exception:
            pass

        for etype, btn in [("mouseMoved", "none"), ("mousePressed", "left"), ("mouseReleased", "left")]:
            params: dict[str, Any] = {"type": etype, "x": cx, "y": cy, "button": btn}
            if etype != "mouseMoved":
                params["clickCount"] = 1
            await self.send("Input.dispatchMouseEvent", params)

    async def hover(self, selector: str, rel_x: float = 0.5, rel_y: float = 0.5) -> None:
        box = await self._scroll_and_bbox(selector)
        x = box["left"] + box["width"] * rel_x
        y = box["top"] + box["height"] * rel_y
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})

    async def hover_away(self) -> None:
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1, "button": "none"})

    async def fill(self, selector: str, value: str) -> None:
        await self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('Element not found: ' + {json.dumps(selector)});
                el.focus();
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }})()"""
        )

    async def select(self, selector: str, value: str) -> None:
        await self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                if (!el) throw new Error('Select not found: ' + {json.dumps(selector)});
                el.value = {json.dumps(value)};
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }})()"""
        )

    async def text(self, selector: str) -> str:
        val = await self.eval(
            f"""(() => {{
                const el = document.querySelector({json.dumps(selector)});
                return el ? el.textContent.trim() : null;
            }})()"""
        )
        if val is None:
            raise AssertionError(f"Element not found: {selector}")
        return str(val)

    async def is_disabled(self, selector: str) -> bool:
        return bool(
            await self.eval(
                f"Boolean(document.querySelector({json.dumps(selector)})?.disabled)"
            )
        )

    async def is_visible(self, selector: str) -> bool:
        return bool(
            await self.eval(
                f"""(() => {{
                    const el = document.querySelector({json.dumps(selector)});
                    if (!el) return false;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                }})()"""
            )
        )

    async def has_class(self, selector: str, cls: str) -> bool:
        return bool(
            await self.eval(
                f"Boolean(document.querySelector({json.dumps(selector)})?.classList.contains({json.dumps(cls)}))"
            )
        )

    async def bbox(self, selector: str) -> dict[str, float]:
        return await self._scroll_and_bbox(selector)

    async def assert_no_horizontal_overflow(self, tolerance: int = 1) -> None:
        res = await self.eval("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        assert res["sw"] <= res["iw"] + tolerance, (
            f"Horizontal overflow detected: scrollWidth={res['sw']} > innerWidth={res['iw']} + {tolerance}"
        )

    def clear_errors(self) -> None:
        self.console_errors.clear()
        self.page_errors.clear()

    def assert_no_errors(self) -> None:
        assert not self.console_errors, f"Console errors observed: {self.console_errors}"
        assert not self.page_errors, f"Uncaught page errors observed: {self.page_errors}"

    async def close(self) -> None:
        if self._io_loop is not None and self._io_thread is not None and self._io_thread.is_alive():
            await self._run_on_io(self._close_impl())
            self._io_loop.call_soon_threadsafe(self._io_loop.stop)
            self._io_thread.join(timeout=5.0)
            self._io_loop = None
            self._io_thread = None

    def close_sync(self) -> None:
        if self._io_loop is not None and self._io_thread is not None and self._io_thread.is_alive():
            cfut = asyncio.run_coroutine_threadsafe(self._close_impl(), self._io_loop)
            try:
                cfut.result(timeout=10.0)
            except Exception:
                pass
            self._io_loop.call_soon_threadsafe(self._io_loop.stop)
            self._io_thread.join(timeout=5.0)
            self._io_loop = None
            self._io_thread = None

    async def _close_impl(self) -> None:
        for t in list(self._fetch_tasks):
            t.cancel()
        if self.ws is not None:
            try:
                await asyncio.wait_for(self._send_impl("Browser.close"), timeout=2.0)
            except Exception:
                pass
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except BaseException:
                pass
            self._reader_task = None

        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    subprocess.run(
                        ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                    )
                    try:
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
            self.proc = None

        if self._owns_tmp and os.path.exists(self.user_data_dir):
            for _ in range(15):
                try:
                    shutil.rmtree(self.user_data_dir)
                    break
                except OSError:
                    await asyncio.sleep(0.2)
