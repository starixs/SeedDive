"""StarDive MCP tools. The app is the only live input backend."""

import asyncio
import functools
import hmac
import itertools
import json
import math
import os
import sys

# Bind to_thread directly so callers/tests that stub `mcp.asyncio` with a fake clock still work.
from asyncio import to_thread as _to_thread
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent
from starlette.responses import Response
from pydantic import BaseModel, BeforeValidator, Field

from freefall import raixis_auth
from freefall.config import load_config
from freefall.server import Session, _task_id_start, active_control_path, socket_path

Mode = Literal["drive", "background"]
QUERY_TIMEOUT_S = 10.0

# freefall_wait_task: how often it asks the brain, and the longest one call waits.
WAIT_POLL_S = 0.5
WAIT_MAX_S = 120.0
# Concurrent SDK calls share the bridge, but not their wait budgets.
_WAIT_UNTIL: ContextVar[float | None] = ContextVar("mcp_wait_until", default=None)


async def _check_raixis_login(provider: str | None = None, decider: str | None = None) -> None:
    if raixis_auth.is_official_build():
        await _to_thread(raixis_auth.require_official_operation, provider, decider)


class LocalHTTP(FastMCP):
    def streamable_http_app(self):
        token = os.environ.get("FREEFALL_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set FREEFALL_MCP_TOKEN to a random token (32+ printable ASCII characters, no spaces)")
        expected = ("Bearer " + token).encode()
        app = super().streamable_http_app()

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] == "http":
                    values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                    if len(values) != 1 or not hmac.compare_digest(values[0], expected):
                        return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                            scope, receive, send
                        )
                await next_app(scope, receive, send)

            return handle

        app.add_middleware(authenticate)
        return app


class Decision(BaseModel):
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = Field(None, ge=2, le=10)


def _win32_pid_alive(pid: int) -> bool:
    if pid > 0xFFFFFFFF:
        return False
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_uint32()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        return _win32_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def discover_active_control() -> tuple[int, bool] | None:
    """Return `(port, owner_only)` from ~/.stardive/active-control.json when a live brain wrote it."""
    try:
        meta = active_control_path()
        if not meta.exists():
            return None
        if sys.platform != "win32":
            info = meta.lstat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
        data = json.loads(meta.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        pid, port = data.get("pid"), data.get("port")
        owner_only = bool(data.get("owner_only", False))
        if type(pid) is not int or type(port) is not int or not (1 <= port <= 65535):
            return None
        if not _pid_alive(pid):
            return None
        return port, owner_only
    except (OSError, ValueError, TypeError):
        return None


class Bridge:
    def __init__(self):
        self.local = None
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._waiters: Counter[Session] = Counter()
        # Task ids for every local session of this bridge. An idle local
        # session can be dropped when the app answers. Each would start at 1
        # and an old id could answer for a newer task. One counter, in this
        # process's own block of ids (as the Hub's, public #1039 and #1159),
        # also keeps ids apart across MCP server restarts.
        self.task_ids = functools.partial(next, itertools.count(_task_id_start()))

    @asynccontextmanager
    async def waiting_for(self, key):
        # An app read can finish after the local planner exits but before
        # this caller's next poll. Let other waiters finish independently.
        local = self.local
        if local is None or local.job is None or local._lookup_task(key) is None:
            yield
            return
        self._waiters[local] += 1
        try:
            yield
        finally:
            self._waiters[local] -= 1
            if not self._waiters[local]:
                del self._waiters[local]

    def _in_use(self, local):
        # Includes startup, while run_task is still preparing the planner.
        return local in self._waiters or local._capture_active()

    def _local_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def close(self):
        async with self._local_lock():
            local, self.local = self.local, None
        if local:
            await local.close()

    @staticmethod
    async def _open_windows(path):
        """(reader, writer, token) for the brain's loopback control port, or
        None when no brain is running (missing, stale or malformed endpoint)."""
        try:
            text = await _to_thread(Path(path).read_text, encoding="utf-8")
            endpoint = json.loads(text)
            port, token = int(endpoint["port"]), endpoint["token"]
            if not isinstance(token, str):
                return None
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=16 << 20)
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            return None
        return reader, writer, token

    async def call(self, op, **args):
        return (await self.call_from(op, **args))[1]

    async def _open_port(self, port: int):
        path = socket_path(port)
        if sys.platform == "win32":
            return await self._open_windows(path)
        try:
            reader, writer = await asyncio.open_unix_connection(path, limit=16 << 20)
            return reader, writer, None
        except (FileNotFoundError, ConnectionRefusedError):
            return None

    async def call_from(self, op, **args):
        """Pair the answer with the responding session. Older hubs omit the
        identifier. A wait must never continue through a change of session."""
        # Keep the local task's session identity for wait_task, including
        # the poll just after the planner finishes.
        local = self.local
        job = local.job if local is not None else None
        read = op in ("tasks", "task_status", "status")
        in_use = read and local is not None and self._in_use(local)
        if job is not None and (
            (op == "tasks" and not job.done()) or (op == "task_status" and local._lookup_task(args["id"]) is not None)
        ):
            return local, await local.call(op, **args)

        explicit_port = os.getenv("FREEFALL_PORT")
        active = discover_active_control() if explicit_port is None else None
        ports: list[int] = [int(explicit_port)] if explicit_port is not None else [8765]
        if active is not None and active[0] not in ports:
            ports.append(active[0])

        conn = None
        connected_port = None
        for port in ports:
            conn = await self._open_port(port)
            if conn is not None:
                connected_port = port
                break

        app_brain_active = active is not None and active[1]
        if conn is not None:
            reader, writer, token = conn
            request = dict(op=op, **args)
            if token is not None:
                request["token"] = token
            # Queries share one budget for sending and receiving. Actions may
            # wait for confirmation or run a whole batch of commands.
            budget = QUERY_TIMEOUT_S if op in ("observe", "tasks", "task_status", "status") else None
            if op == "task_status" and (until := _WAIT_UNTIL.get()) is not None:
                budget = min(QUERY_TIMEOUT_S, until - asyncio.get_running_loop().time())
            deadline = asyncio.timeout(budget)
            try:
                async with deadline:
                    writer.write(json.dumps(request).encode() + b"\n")
                    await writer.drain()
                    raw = await reader.readline()
            except TimeoutError:
                if not deadline.expired():
                    raise
                raise ValueError("Brain control query timed out") from None
            finally:
                writer.close()
            if not raw:
                raise ValueError("brain closed control connection without a response")
            try:
                response = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid response from brain: {type(exc).__name__}") from None
            if not isinstance(response, dict):
                raise ValueError("invalid response from brain: expected a JSON object")
            if token is not None and response.get("error") == "unauthorized":
                response = {"offline": True}  # stale endpoint, hub rejected it before dispatch
            if "error" in response:
                raise ValueError(response["error"])
            if "value" in response:
                # A successful read can retire only the same idle session and
                # job it started with. A newer dry run may already be done.
                if not read or (
                    not in_use
                    and local is not None
                    and self.local is local
                    and local.job is job
                    and not self._in_use(local)
                ):
                    await self.close()
                return ("app", response.get("session")), response["value"]
            if response.get("offline") is not True:
                raise ValueError("invalid response from brain: missing result")
            if app_brain_active and active is not None and connected_port == active[0]:
                raise ValueError(
                    "StarDive.app is running without an active session; refusing to fall back to local full-screen capture"
                )
        elif app_brain_active:
            raise ValueError(
                "StarDive.app is running but its control socket could not be reached; refusing to fall back to local full-screen capture"
            )
        async with self._local_lock():
            if not self.local:
                cfg = load_config()
                if raixis_auth.is_official_build():
                    cfg = raixis_auth.enforce_raixis_config(cfg)
                self.local = Session(cfg, task_ids=self.task_ids)
            local = self.local
        return local, await local.call(op, **args)


def _task_id(value: object) -> int:
    # Validate before FastMCP turns True, 1.0 or "+1" into task 1.
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        if 0 < len(digits) <= 19:
            value = int(digits)
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("expected a positive task id returned by freefall_run_task")
    return value


_TaskID = Annotated[int, BeforeValidator(_task_id)]


def build(bridge=None, host="127.0.0.1", port=8766, *, http=False):
    bridge = bridge or Bridge()

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            await bridge.close()

    # Resolve the SDK lifespan forward reference before settings validation.
    Settings.model_rebuild()
    server = LocalHTTP if http else FastMCP
    m = server(
        "StarDive",
        host=host,
        port=port,
        stateless_http=http,
        lifespan=None if http else lifespan,
    )

    @m.tool()
    async def freefall_observe():
        """Return the latest JPEG, frame sequence, mode, label, task states and the
        accessibility element table (`#N role "name" @x,y` — the ids freefall_act's
        element commands take in modes that need them). Official builds require `stardive login`."""
        await _check_raixis_login()
        data = await bridge.call("observe")
        jpeg = data.pop("jpeg")
        return [
            TextContent(type="text", text=json.dumps(data)),
            ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
        ]

    @m.tool()
    async def freefall_run_task(
        text: str,
        mode: Mode | None = None,
        provider: str | None = None,
        decider: str | None = None,
    ) -> dict:
        """Start a task in `mode` (`drive` or `background`), or in the app's current mode
        (drive by default). Use an allowed model from freefall_status. Official builds use
        Raixis credits. Poll freefall_task_status with task_id."""
        await _check_raixis_login(provider, decider)
        return await bridge.call("run_task", text=text, mode=mode, provider=provider, decider=decider)

    @m.tool()
    async def freefall_task_status(id: _TaskID) -> dict:
        """Look up one task by the numeric task_id freefall_run_task returned, as `id`: its state,
        notes and outcome ("needs_input" when it ended on a question for the user,
        "completed", "stopped", or null while running). Treat the id as an opaque number. After a reconnect, a brain restart
        or an upgrade an earlier id may be unknown; then its outcome is unavailable, so check
        what actually happened before submitting the task again. An unknown id never answers
        for another task."""
        await _check_raixis_login()
        return await bridge.call("task_status", id=id)

    @m.tool()
    async def freefall_wait_task(id: _TaskID, timeout_s: float = 30.0) -> dict:
        """Wait until the task `id` from freefall_run_task ends, then return its status, as
        freefall_task_status does, plus `timed_out`. It checks about every half second for
        `timeout_s` seconds (1 to 120, default 30). If the task ends by the last check, which can
        come up to half a second after `timeout_s`, you get its result with `timed_out: false`;
        otherwise its current status with `timed_out: true`, and you can call it again on the
        same id to keep waiting. If the session that ran the task closes while waiting, the
        result is an unknown task error, never another task's result: check what happened
        before submitting it again."""
        await _check_raixis_login()
        if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s):
            raise ValueError("timeout_s must be a number of seconds, 1 to 120")
        if isinstance(bridge, Bridge):
            async with bridge.waiting_for(id):
                return await poll_task(id, timeout_s)
        return await poll_task(id, timeout_s)

    async def poll_task(id: int, timeout_s: float) -> dict:
        deadline = asyncio.get_running_loop().time() + min(max(float(timeout_s), 1.0), WAIT_MAX_S)
        call_from = getattr(bridge, "call_from", None)
        pinned = None
        while True:
            if call_from is None:  # a Session handed in directly: one backend
                status = await bridge.call("task_status", id=id)
            else:
                # Keep the last poll, but do not give its I/O a fresh query timeout.
                token = _WAIT_UNTIL.set(deadline + WAIT_POLL_S)
                try:
                    backend, status = await call_from("task_status", id=id)
                finally:
                    _WAIT_UNTIL.reset(token)
                if pinned is None:
                    pinned = backend
                elif backend != pinned:
                    # The app or a new local session answered: its task with this
                    # id is not the one this call started waiting on (#1159).
                    raise ValueError("unknown task: the session that ran it closed while waiting")
            if status.get("outcome") is not None:
                return {**status, "timed_out": False}
            if "outcome" not in status and status.get("state") in ("done", "stopped"):
                return {**status, "timed_out": False}  # an older brain: no outcome field
            if asyncio.get_running_loop().time() >= deadline:
                return {**status, "timed_out": True}
            await asyncio.sleep(WAIT_POLL_S)

    @m.tool()
    async def freefall_status() -> dict:
        """Return the mode, the menu bar label, whether a task is running, whether the app is
        holding the screen back, whether Raixis is signed in (`raixis_logged_in`), and the model
        specs in use, plus the `providers` and `deciders` freefall_run_task accepts. No screenshot
        is taken or sent: use it before acting, and freefall_observe when you need the screen.
        With the app connected, the app's brain answers, so it must be new enough to have this
        tool too (v0.3.0 is not); an older one gives an error that says to update it."""
        try:
            status = await bridge.call("status")
        except ValueError as exc:
            if str(exc) != "unknown operation":
                raise
            # An older brain with the app connected (public #1941): its answer is
            # the only true one, so no local fallback, which would describe
            # another session. The other tools still work with it.
            raise ValueError(
                "the running StarDive brain is older than this MCP server and has no status: "
                "update the app or the brain to the same version, or use freefall_observe"
            ) from None
        if not isinstance(status, dict):
            raise ValueError("invalid response from brain: expected a JSON object")
        logged_in = bool(await _to_thread(raixis_auth.is_logged_in))
        return {**status, "raixis_logged_in": logged_in}

    @m.tool()
    async def freefall_tasks() -> list[dict]:
        """List this session's active, queued, done and stopped tasks. Each has `outcome`:
        "needs_input" (done on a question for the user: bring it back to them), "completed",
        "stopped", or null while active or queued."""
        await _check_raixis_login()
        return await bridge.call("tasks")

    @m.tool()
    async def freefall_act(lines: list[str]) -> list[str]:
        """Run validated command lines in order through safety in the current mode. Coordinates are JPEG pixels."""
        await _check_raixis_login()
        return await bridge.call("act", lines=lines)

    @m.tool()
    async def freefall_point(instruction: str) -> list[str]:
        """Hand one short mouse step, e.g. 'Click the "Apply" button', to the pointer lane (Dexter).
        Its clicks, moves and scrolls run through safety in the current mode. Needs FREEFALL_POINTER
        and a client capturing one target app."""
        await _check_raixis_login()
        instruction = instruction.strip()
        if not instruction:
            # Otherwise the empty line reaches the command parser and comes back
            # as "invalid command batch", which names neither the tool nor the argument.
            raise ValueError("point needs an instruction, e.g. 'Click the \"Apply\" button'")
        quoted = instruction.replace("\\", "\\\\").replace('"', '\\"')
        return await bridge.call("act", lines=[f'point "{quoted}"'])

    @m.tool()
    async def freefall_decide(questions: list[Decision]) -> list[dict]:
        """Ask predicate, choice (options) or score (levels) questions about the screen without acting."""
        await _check_raixis_login()
        return await bridge.call("decide", questions=[q.model_dump() for q in questions])

    @m.tool()
    async def freefall_stop() -> dict:
        """Cancel the current task and pending commands. A fresh frame is required to resume."""
        await _check_raixis_login()
        return await bridge.call("stop")

    @m.tool()
    async def freefall_set_mode(mode: Mode) -> dict:
        """Select a supported input mode (`drive` or `background`) while idle."""
        await _check_raixis_login()
        return await bridge.call("set_mode", mode=mode)

    return m


def run(http):
    if not http:
        return build().run()
    host, port = http.rsplit(":", 1)
    if host != "127.0.0.1":
        raise ValueError("MCP HTTP requires 127.0.0.1")

    async def serve_http():
        # A shared local brain must survive individual stateless HTTP requests.
        bridge = Bridge()
        try:
            await build(bridge, host, int(port), http=True).run_streamable_http_async()
        finally:
            await bridge.close()

    asyncio.run(serve_http())
