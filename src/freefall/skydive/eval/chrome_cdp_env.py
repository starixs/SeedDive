"""Headless Chrome CDP environment for trusted local simulator HTML.

Uses a temporary profile and dispatches only browser events.
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

import httpx
from websockets.asyncio.client import ClientConnection, connect as ws_connect

from ..dsl import ActionCommand, StreamActionEvent
from ..runtime import DesktopEnvironment, ExecReceipt
from ..vision import CRUISE_TOKEN_BUDGET, INSPECT_TOKEN_BUDGET, ScaledFrame, scale_frame

CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ChromeCDPEnv(DesktopEnvironment):
    """Drives a real headless Chrome tab via raw CDP over loopback WebSocket."""

    def __init__(
        self,
        html_path: str | Path,
        *,
        width: int = 1280,
        height: int = 800,
        chrome_bin: str = CHROME_BIN,
    ) -> None:
        self.html_path = Path(html_path).resolve()
        self.width = width
        self.height = height
        self.chrome_bin = chrome_bin
        self._port = _free_port()
        self._user_data_dir = tempfile.mkdtemp(prefix="skydive_chrome_")
        self._proc: subprocess.Popen[bytes] | None = None
        self._ws: ClientConnection | None = None
        self._cdp_lock = asyncio.Lock()
        self._msg_id = 0
        self.seq = 0
        self.cursor: tuple[int, int] = (500, 500)
        self.stream_events: list[StreamActionEvent] = []
        self._cached_boxes: list[tuple[int, int, int, int]] = []

    async def start(self) -> None:
        try:
            await self._launch()
        except BaseException:
            await self.close()
            raise

    async def _launch(self) -> None:
        url = self.html_path.as_uri()
        cmd = [
            self.chrome_bin,
            "--headless=new",
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={self._user_data_dir}",
            f"--window-size={self.width},{self.height}",
            "--force-device-scale-factor=1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            url,
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        ws_url = None
        deadline = time.monotonic() + 12.0
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as c:
            while time.monotonic() < deadline:
                try:
                    r = await c.get(f"http://127.0.0.1:{self._port}/json/list")
                    if r.status_code == 200:
                        for tab in r.json():
                            if tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"):
                                ws_url = tab["webSocketDebuggerUrl"]
                                break
                        if ws_url:
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.15)
        if not ws_url:
            raise RuntimeError("Failed to connect to headless Chrome CDP")

        self._ws = await ws_connect(ws_url, max_size=32 * 1024 * 1024)
        await self._cdp("Page.enable")
        await self._cdp("Runtime.enable")
        await self._cdp(
            "Emulation.setDeviceMetricsOverride",
            {"width": self.width, "height": self.height, "deviceScaleFactor": 1, "mobile": False},
        )
        await asyncio.sleep(0.25)
        await self.refresh_control_boxes()

    async def close(self) -> None:
        try:
            if self._ws is not None:
                await self._ws.close()
        except Exception:
            pass
        finally:
            self._ws = None
            if self._proc is not None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()
                self._proc = None
            shutil.rmtree(self._user_data_dir, ignore_errors=True)

    async def _cdp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._cdp_lock:
            assert self._ws is not None
            self._msg_id += 1
            mid = self._msg_id
            await self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            async with asyncio.timeout(10):
                while True:
                    raw = await self._ws.recv()
                    ev = json.loads(raw)
                    if ev.get("id") == mid:
                        if "error" in ev:
                            raise RuntimeError(f"CDP {method} error: {ev['error']}")
                        return ev.get("result") or {}

    async def eval_js(self, expr: str) -> Any:
        res = await self._cdp("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        if "exceptionDetails" in res:
            raise RuntimeError("CDP Runtime.evaluate failed in simulator")
        return (res.get("result") or {}).get("value")

    async def reload(self) -> None:
        await self._cdp("Page.reload", {"ignoreCache": True})
        await asyncio.sleep(0.25)
        await self.refresh_control_boxes()

    async def refresh_control_boxes(self) -> list[tuple[int, int, int, int]]:
        js = """
        (() => {
          const out = [];
          const w = window.innerWidth || 1280, h = window.innerHeight || 800;
          for (const el of document.querySelectorAll('button, select, textarea, input')) {
            const r = el.getBoundingClientRect();
            if (r.width > 2 && r.height > 2) {
              out.push([
                Math.round(r.left * 1000 / w),
                Math.round(r.top * 1000 / h),
                Math.round(r.right * 1000 / w),
                Math.round(r.bottom * 1000 / h),
              ]);
            }
          }
          return out;
        })()
        """
        boxes = await self.eval_js(js) or []
        self._cached_boxes = [(int(x1), int(y1), int(x2), int(y2)) for x1, y1, x2, y2 in boxes]
        return self._cached_boxes

    async def read_dom_state(self) -> dict[str, Any]:
        js = """
        (() => {
          const to = document.getElementById('to');
          const msg = document.getElementById('msg');
          const log = document.getElementById('log');
          const count = document.getElementById('count');
          return {
            recipient: to ? to.value : null,
            draft: msg ? msg.value : '',
            log: log ? log.textContent : '',
            count: count ? count.textContent : '',
          };
        })()
        """
        return await self.eval_js(js) or {}

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
        self.seq += 1
        res = await self._cdp("Page.captureScreenshot", {"format": "jpeg", "quality": 85})
        raw = base64.b64decode(res["data"])
        budget = INSPECT_TOKEN_BUDGET if tier == "inspect" else CRUISE_TOKEN_BUDGET
        return scale_frame(raw, frame_ts=time.monotonic(), seq=self.seq, tier=tier, budget_tokens=budget)

    def current_cursor_norm(self) -> tuple[int, int] | None:
        return self.cursor

    def visible_control_boxes_norm(self) -> Sequence[tuple[int, int, int, int]]:
        return self._cached_boxes

    async def execute(self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None) -> ExecReceipt:
        if cmd.verb in ("click", "double_click", "right_click", "move") and x_norm is not None and y_norm is not None:
            self.cursor = (x_norm, y_norm)
            px = round(x_norm * self.width / 1000.0)
            py = round(y_norm * self.height / 1000.0)
            await self._cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
            if cmd.verb != "move":
                btn = "right" if cmd.verb == "right_click" else "left"
                clicks = 2 if cmd.verb == "double_click" else 1
                for c in range(1, clicks + 1):
                    await self._cdp(
                        "Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": px, "y": py, "button": btn, "clickCount": c},
                    )
                    await self._cdp(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": px, "y": py, "button": btn, "clickCount": c},
                    )
                await asyncio.sleep(0.08)
                await self.refresh_control_boxes()
            return ExecReceipt(ok=True, status="ok", detail=f"cdp_{cmd.verb}({px},{py})")

        if cmd.verb == "type":
            txt = cmd.args.get("text", "")
            await self._cdp("Input.insertText", {"text": txt})
            await asyncio.sleep(0.05)
            return ExecReceipt(ok=True, status="ok", detail=f"cdp_typed:{txt}")

        if cmd.verb == "key":
            combo = str(cmd.args.get("combo", "")).strip()
            parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
            mods = 0
            key_token = parts[-1] if parts else ""
            for p in parts[:-1]:
                if p in ("alt", "option"):
                    mods |= 1
                elif p in ("ctrl", "control"):
                    mods |= 2
                elif p in ("cmd", "command", "meta", "super"):
                    mods |= 4
                elif p == "shift":
                    mods |= 8

            special_map: dict[str, tuple[str, str, int, list[str]]] = {
                "enter": ("Enter", "Enter", 13, ["insertNewline"]),
                "return": ("Enter", "Enter", 13, ["insertNewline"]),
                "escape": ("Escape", "Escape", 27, []),
                "esc": ("Escape", "Escape", 27, []),
                "tab": ("Tab", "Tab", 9, []),
                "backspace": ("Backspace", "Backspace", 8, ["deleteBackward"]),
                "delete": ("Delete", "Delete", 46, ["deleteForward"]),
                "down": ("ArrowDown", "ArrowDown", 40, []),
                "arrowdown": ("ArrowDown", "ArrowDown", 40, []),
                "up": ("ArrowUp", "ArrowUp", 38, []),
                "arrowup": ("ArrowUp", "ArrowUp", 38, []),
                "left": ("ArrowLeft", "ArrowLeft", 37, []),
                "arrowleft": ("ArrowLeft", "ArrowLeft", 37, []),
                "right": ("ArrowRight", "ArrowRight", 39, []),
                "arrowright": ("ArrowRight", "ArrowRight", 39, []),
            }
            if key_token in special_map:
                k, code, vk, cmds = special_map[key_token]
            elif len(key_token) == 1 and key_token.isalpha():
                k = key_token
                code = f"Key{key_token.upper()}"
                vk = ord(key_token.upper())
                cmds = ["selectAll"] if (key_token == "a" and (mods & (2 | 4))) else []
            else:
                k = key_token or combo
                code = k
                vk = 0
                cmds = []

            down_params: dict[str, Any] = {"type": "keyDown", "key": k, "code": code, "modifiers": mods}
            if vk:
                down_params["windowsVirtualKeyCode"] = vk
                down_params["nativeVirtualKeyCode"] = vk
            if cmds:
                down_params["commands"] = cmds
            await self._cdp("Input.dispatchKeyEvent", down_params)
            up_params: dict[str, Any] = {"type": "keyUp", "key": k, "code": code, "modifiers": mods}
            if vk:
                up_params["windowsVirtualKeyCode"] = vk
                up_params["nativeVirtualKeyCode"] = vk
            await self._cdp("Input.dispatchKeyEvent", up_params)
            await asyncio.sleep(0.05)
            return ExecReceipt(ok=True, status="ok", detail=f"cdp_key:{combo}")

        if cmd.verb == "draw_box":
            x, y = int(cmd.args["x"]), int(cmd.args["y"])
            w, h = int(cmd.args["w"]), int(cmd.args["h"])
            lbl = str(cmd.args.get("label", ""))
            js = f"""
            (() => {{
              let root = document.getElementById('__skydive_overlay');
              if (!root) {{
                root = document.createElement('div');
                root.id = '__skydive_overlay';
                root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:999999;';
                document.body.appendChild(root);
              }}
              const box = document.createElement('div');
              box.className = 'sd-box';
              box.dataset.norm = '{x},{y},{w},{h}';
              box.dataset.label = {json.dumps(lbl)};
              box.style.cssText = 'position:fixed;left:{x / 10:.2f}vw;top:{y / 10:.2f}vh;width:{w / 10:.2f}vw;height:{h / 10:.2f}vh;border:3px solid #ef4444;border-radius:8px;background:rgba(239,68,68,0.10);box-sizing:border-box;';
              if ({json.dumps(lbl)}) {{
                const tag = document.createElement('span');
                tag.textContent = {json.dumps(lbl)};
                tag.style.cssText = 'position:absolute;top:-24px;left:0;background:#ef4444;color:#fff;font:600 13px system-ui;padding:2px 8px;border-radius:4px;white-space:nowrap;';
                box.appendChild(tag);
              }}
              root.appendChild(box);
              return root.children.length;
            }})()
            """
            cnt = await self.eval_js(js)
            return ExecReceipt(ok=True, status="ok", detail=f"cdp_draw_box({x},{y},{w},{h}) count={cnt}")

        if cmd.verb == "draw_label":
            x, y = int(cmd.args["x"]), int(cmd.args["y"])
            txt = str(cmd.args.get("text", ""))
            js = f"""
            (() => {{
              let root = document.getElementById('__skydive_overlay');
              if (!root) {{
                root = document.createElement('div');
                root.id = '__skydive_overlay';
                root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:999999;';
                document.body.appendChild(root);
              }}
              const el = document.createElement('div');
              el.className = 'sd-label';
              el.dataset.norm = '{x},{y}';
              el.textContent = {json.dumps(txt)};
              el.style.cssText = 'position:fixed;left:{x / 10:.2f}vw;top:{y / 10:.2f}vh;background:#2563eb;color:#fff;font:600 14px system-ui;padding:4px 10px;border-radius:6px;box-shadow:0 2px 6px rgba(0,0,0,0.2);';
              root.appendChild(el);
              return root.children.length;
            }})()
            """
            cnt = await self.eval_js(js)
            return ExecReceipt(ok=True, status="ok", detail=f"cdp_draw_label({x},{y}) count={cnt}")

        if cmd.verb == "clear":
            await self.eval_js(
                "(() => { const r = document.getElementById('__skydive_overlay'); if (r) r.innerHTML = ''; })()"
            )
            return ExecReceipt(ok=True, status="ok", detail="cdp_overlay_cleared")

        return ExecReceipt(ok=True, status="ok")

    async def read_overlays(self) -> list[dict[str, Any]]:
        js = """
        (() => {
          const root = document.getElementById('__skydive_overlay');
          if (!root) return [];
          return Array.from(root.children).map(el => ({
            kind: el.className,
            norm: el.dataset.norm || '',
            label: el.dataset.label || el.textContent || '',
          }));
        })()
        """
        return await self.eval_js(js) or []

    async def save_screenshot(self, out_path: str | Path) -> Path:
        res = await self._cdp("Page.captureScreenshot", {"format": "png"})
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(res["data"]))
        return p

    def on_stream_event(self, event: StreamActionEvent) -> None:
        self.stream_events.append(event)
