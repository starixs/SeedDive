"""WebSocket sessions and an owner-only local control channel.

POSIX uses a unix socket in ~/.stardive (0700). Windows has no asyncio unix
server, so there the control channel is a loopback TCP port; its port and a
random per-run token go to ~/.stardive/control-<port>.json, protected by the
user profile's ACLs, and every request must carry that token.
"""

import asyncio
import contextlib
import errno
import functools
import hashlib
import hmac
import itertools
import json
import logging
import os
import secrets
import socket
import stat
import struct
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from websockets.asyncio.server import serve as listen
from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidUpgrade

from freefall.redact import error_text, redact_provider_text
from freefall.server.dispatch import MissingKey
from freefall.server.session import Session

_log = logging.getLogger("freefall.server")


def _safe_ws_op(msg: object) -> str:
    if isinstance(msg, (bytes, bytearray, memoryview)):
        return "binary"
    if not isinstance(msg, str):
        return type(msg).__name__
    try:
        parsed = json.loads(msg)
    except ValueError:
        return "invalid_json"
    if isinstance(parsed, dict):
        kind = parsed.get("type")
        if isinstance(kind, str) and len(kind) <= 64 and kind.isascii() and kind.isprintable():
            return kind
    return "unknown"


def _safe_err(exc: BaseException, *, extra: tuple[str, ...] = ()) -> str:
    if isinstance(exc, json.JSONDecodeError):
        raw = f"JSONDecodeError: {exc.msg}"
    else:
        raw = error_text(exc, limit=256)
    return redact_provider_text(raw, extra=extra)[:200]


def socket_path(port):
    directory = Path.home() / ".stardive"
    if sys.platform == "win32":
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"control-{port}.json"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid == os.getuid() and info.st_mode & 0o077 and not info.st_mode & 0o022:
        # Made earlier under the default umask: others could read it but never
        # write to it, so nothing can have been planted and tightening is safe.
        directory.chmod(0o700)
        info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("~/.stardive must be private (0700)")
    path = directory / f"control-{port}.sock"
    # sockaddr_un.sun_path is measured in bytes. A deep or multibyte home
    # can exceed Darwin's 103 usable bytes even for a free loopback port.
    if len(os.fsencode(path)) <= 103:
        return path
    return _short_socket(directory, port)


def _short_socket(home_dir: Path, port: int) -> Path:
    """Both local endpoints derive the same private, short pathname."""
    prefix = hashlib.sha256(os.fsencode(home_dir.resolve())).hexdigest()[:20]
    root = Path("/tmp")
    parent = root.stat()
    if parent.st_uid != 0 or not parent.st_mode & stat.S_ISVTX:
        raise PermissionError("The system temporary folder must be root-owned and sticky")
    private = root / f"stardive-{os.getuid()}-{prefix}"
    private.mkdir(mode=0o700, exist_ok=True)
    info = private.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("The short control socket folder must be private (0700)")
    return private / f"control-{int(port)}.sock"


def active_control_path() -> Path:
    """Private metadata file naming the running brain's port and ownership."""
    directory = Path.home() / ".stardive"
    if sys.platform == "win32":
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "active-control.json"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid == os.getuid() and info.st_mode & 0o077 and not info.st_mode & 0o022:
        directory.chmod(0o700)
        info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("~/.stardive must be private (0700)")
    return directory / "active-control.json"


def _write_active_control(port: int, *, owner_only: bool) -> Path | None:
    try:
        target = active_control_path()
        fd, name = tempfile.mkstemp(dir=str(target.parent), prefix="active-control.", suffix=".tmp")
        tmp = Path(name)
        try:
            if sys.platform != "win32":
                os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "port": int(port), "owner_only": bool(owner_only)}, fh)
            os.replace(tmp, target)
            return target
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except OSError:
        return None


def _remove_active_control(path: Path | None, *, port: int) -> None:
    if path is None:
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("pid") == os.getpid() and data.get("port") == int(port):
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


# The app that starts this brain puts a fresh random token here (public
# #958). Read once and removed from the environment, so programs the brain
# starts never inherit it; never logged, never written anywhere.
OWNER_TOKEN_ENV = "FREEFALL_OWNER_TOKEN"

# The token itself never crosses the socket. The app sends a fresh nonce and
# HMAC(token, APP_ROLE + nonce); the brain answers HMAC(token, BRAIN_ROLE +
# nonce) in session.created. Each side proves it holds the token, and the
# two labels keep one side's proof from being replayed as the other's.
OWNER_APP_ROLE = b"freefall owner app\n"
OWNER_BRAIN_ROLE = b"freefall owner brain\n"


def take_owner_token() -> str | None:
    token = os.environ.pop(OWNER_TOKEN_ENV, None)
    return token if token and len(token) >= 32 else None


def owner_proof(token: str, role: bytes, nonce: str) -> str:
    return hmac.new(token.encode(), role + nonce.encode(), hashlib.sha256).hexdigest()


def _valid_nonce(nonce) -> bool:
    return isinstance(nonce, str) and 32 <= len(nonce) <= 128 and nonce.isascii() and nonce.isalnum()


# Task ids stay numeric and fit a JSON safe integer, but each brain process
# starts in its own block: a random 35-bit prefix times the block size. A
# reconnect keeps counting from the same Hub, while an id from before a brain
# restart never names a newer task (public #1159). Hubs in one process get
# successive blocks so their ids cannot collide either.
_TASK_ID_BLOCK = 100_000
_TASK_ID_PREFIX_BITS = 35  # max id ~3.4e15, below 2**53
_PROCESS_TASK_BASE = secrets.randbelow(1 << _TASK_ID_PREFIX_BITS) * _TASK_ID_BLOCK
_HUB_TASK_BLOCKS = itertools.count()


def _task_id_start() -> int:
    # +1: never 0, even when the random prefix is 0 (code reads a task id 0 as no task).
    return _PROCESS_TASK_BASE + next(_HUB_TASK_BLOCKS) * _TASK_ID_BLOCK + 1


class Hub:
    def __init__(self, cfg, owner_token=None):
        self.cfg = cfg
        self.sessions = set()
        # A session that proves this token in session.create is the app that
        # started the brain: it may set the user's settings (Drive,
        # confirmations, the Live provider). A brain started with a token
        # serves that app only; a brain started by hand (no token) serves any
        # local client, and those can only make settings stricter.
        self._owner_token = owner_token
        # Task ids for every session of this brain: a reconnect starts a new
        # session but never reuses an id, so an MCP client polling an id from
        # before it gets "unknown task", not a newer task (public #1039). The
        # starting block is per process, so a task id from before a brain
        # restart cannot name a task of the new process either (public #1159).
        self.task_ids = functools.partial(next, itertools.count(_task_id_start()))
        self._nonces = set()  # owner nonces already used: a proof is good once
        self._control_tasks: set[asyncio.Task] = set()  # control requests in flight

    @property
    def owner_only(self) -> bool:
        return self._owner_token is not None

    def owner_proof(self, data) -> str | None:
        """The brain's answer when `data` proves the owner token, else None.
        Pops the owner fields so nothing after this sees them."""
        nonce = data.pop("owner_nonce", None)
        presented = data.pop("owner_proof", None)
        data.pop("owner_token", None)  # the old form: the raw token is no longer accepted
        token = self._owner_token
        if token is None or not _valid_nonce(nonce) or not isinstance(presented, str) or nonce in self._nonces:
            return None
        if not hmac.compare_digest(presented.encode(), owner_proof(token, OWNER_APP_ROLE, nonce).encode()):
            return None
        self._nonces.add(nonce)
        return owner_proof(token, OWNER_BRAIN_ROLE, nonce)

    def is_owner(self, data) -> bool:
        return self.owner_proof(data) is not None

    async def websocket(self, ws):
        if ws.request.path != "/v1/session":
            await ws.close(1008, "expected /v1/session")
            return
        s = Session(self.cfg, ws, task_ids=self.task_ids)
        try:
            async with asyncio.timeout(10):
                raw = await ws.recv()
            if not isinstance(raw, str):
                raise ValueError
            first = json.loads(raw)
            if not isinstance(first["data"], dict):
                raise ValueError
            if first["type"] != "session.create":
                raise ValueError
            proof = self.owner_proof(first["data"])  # pops the owner fields before anything sees the data
            if proof is None and self.owner_only:
                # The app's brain: another local process or user gets no
                # session, so no planning on the user's keys and no notes.
                await ws.close(1008, "this brain serves only the app that started it")
                return
            s.owner = proof is not None
            s.owner_proof = proof
            await s.create(first["data"])
            self.sessions.add(s)
            async for msg in ws:
                try:
                    await s.receive(msg)
                except MissingKey as exc:
                    _log.warning(
                        "ws_receive_missing_key session_id=%s op=%s exc_type=%s err=%s",
                        getattr(s, "id", None),
                        _safe_ws_op(msg),
                        type(exc).__name__,
                        _safe_err(exc),
                    )
                    await s.emit("error", code="missing_key", message=str(exc))
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    RecursionError,
                    OverflowError,
                    SyntaxError,
                    struct.error,
                    OSError,
                ) as exc:
                    _log.warning(
                        "ws_receive_error session_id=%s op=%s exc_type=%s err=%s",
                        getattr(s, "id", None),
                        _safe_ws_op(msg),
                        type(exc).__name__,
                        _safe_err(exc),
                    )
                    await s.emit(
                        "error",
                        code="bad_event",
                        message="Invalid event or busy session",
                    )
        except (ValueError, TypeError, KeyError, IndexError, RecursionError, TimeoutError) as exc:
            _log.warning(
                "ws_handshake_error session_id=%s exc_type=%s err=%s",
                getattr(s, "id", None),
                type(exc).__name__,
                _safe_err(exc),
            )
            await ws.close(1008, "invalid session.create")
        except ConnectionClosed:
            pass
        finally:
            self.sessions.discard(s)
            await s.close()

    async def control(self, reader, writer, *, token=None):
        # Tracked so a brain shutdown can cancel it (cancel_control).
        task = asyncio.current_task()
        self._control_tasks.add(task)
        op = None
        session_id = None
        scrub_extra = (token,) if isinstance(token, str) and token else ()
        try:
            try:
                async with asyncio.timeout(5):
                    line = await reader.readline()
                req = json.loads(line)
                if isinstance(req, dict):
                    raw_op = req.get("op")
                    if isinstance(raw_op, str) and len(raw_op) <= 64 and raw_op.isascii() and raw_op.isprintable():
                        op = raw_op
                if token is not None:  # Windows loopback port: anyone local can connect
                    presented = req.pop("token", None) if isinstance(req, dict) else None
                    if not isinstance(presented, str) or not hmac.compare_digest(presented, token):
                        raise ValueError("unauthorized")
                if not self.sessions:
                    result = {"offline": True}
                elif len(self.sessions) > 1:
                    raise ValueError("connect only one app for MCP control")
                else:
                    with Session.called_by(reader):
                        session = next(iter(self.sessions))
                        session_id = getattr(session, "id", None)
                        result = {"value": await session.call(**req)}
                        if req.get("op") == "task_status" and isinstance(getattr(session, "id", None), str):
                            result["session"] = session.id
            except ValueError as exc:
                _log.warning(
                    "control_value_error session_id=%s op=%s exc_type=%s err=%s",
                    session_id,
                    op,
                    type(exc).__name__,
                    _safe_err(exc, extra=scrub_extra),
                )
                result = {"error": str(exc)}
            except Exception as exc:
                _log.warning(
                    "control_error session_id=%s op=%s exc_type=%s err=%s",
                    session_id,
                    op,
                    type(exc).__name__,
                    _safe_err(exc, extra=scrub_extra),
                )
                result = {"error": "control request failed"}
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            # Also on cancellation, which propagates: nothing is answered then.
            self._control_tasks.discard(task)
            writer.close()

    async def cancel_control(self) -> None:
        """Brain shutdown: cancel the control requests still running and wait
        for them to end. Without this, closing the control server waits for
        each one (Python 3.12 waits for open connections), so a request that
        waits on the app (observe before the first frame) held the shutdown
        for seconds before the app sessions closed (public #974)."""
        tasks = [t for t in self._control_tasks if t is not asyncio.current_task() and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _remove_windows_control(path: Path, ours: os.stat_result | None) -> None:
    # A replacement listener can publish its own file while this one shuts down.
    if ours is not None:
        try:
            current = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(current.st_mode) or not ours.st_ino or not os.path.samestat(ours, current):
            return
    path.unlink(missing_ok=True)


async def _retire_control(writer, remove) -> None:
    # Cancellation cannot stop a running os.replace. Retire only a successful
    # publication, even if shutdown is requested again while it finishes.
    if writer is not None:
        while not writer.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([writer])
        if writer.cancelled() or writer.exception() is not None:
            return
    published = writer.result() if writer is not None else None
    removal = asyncio.get_running_loop().run_in_executor(None, remove, published)
    try:
        await asyncio.shield(removal)
    except asyncio.CancelledError:
        # A cancelled caller cannot receive a late disk error.
        removal.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        raise


@contextlib.contextmanager
def _preserve_shutdown(error):
    """Report cleanup failures normally, but keep the cancellation that began shutdown."""
    try:
        yield
    except (asyncio.CancelledError, OSError, RuntimeError):
        if not isinstance(error, asyncio.CancelledError):
            raise


async def _close_windows_control(listener, path, writer, error):
    with _preserve_shutdown(error):
        listener.close()
        try:
            if path is not None:
                await _retire_control(writer, functools.partial(_remove_windows_control, path))
        finally:
            await listener.wait_closed()


class _WindowsControl:
    """Loopback control server plus its endpoint file, removed on exit."""

    def __init__(self, server, path, writer=None):
        self.server = server
        self.path = path
        self.writer = writer

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await _close_windows_control(self.server, self.path, self.writer, exc)
        return False


def _write_windows_control(path: Path, payload: str) -> os.stat_result:
    tmp = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        tmp = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        ours = tmp.lstat()
        os.replace(tmp, path)
        return ours
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


async def _start_windows_control(hub, path):
    token = secrets.token_hex(32)
    path = Path(path)
    server = await asyncio.start_server(lambda r, w: hub.control(r, w, token=token), "127.0.0.1", 0, limit=256 << 10)
    writer = None
    try:
        payload = json.dumps({"port": server.sockets[0].getsockname()[1], "token": token})
        writer = asyncio.get_running_loop().run_in_executor(None, _write_windows_control, path, payload)
        await asyncio.shield(writer)
    except BaseException as error:
        await _close_windows_control(server, path if writer is not None else None, writer, error)
        raise
    return _WindowsControl(server, path, writer)


@contextlib.asynccontextmanager
async def _serving_control(hub, control, port):
    """Finish the optional record attempt before announcing readiness."""
    writer = None
    try:
        async with control:
            try:
                publish = functools.partial(_write_active_control, port, owner_only=hub.owner_only)
                writer = asyncio.get_running_loop().run_in_executor(None, publish)
                await asyncio.shield(writer)
            except BaseException as error:
                # A failed start never enters the serving block that drains requests.
                with _preserve_shutdown(error):
                    await hub.cancel_control()
                raise
            yield
    finally:
        # The listener is closed even if an interrupted write is still in flight.
        if writer is not None:
            with _preserve_shutdown(sys.exception()):
                await _retire_control(writer, functools.partial(_remove_active_control, port=port))


class _ProbeFilter(logging.Filter):
    """Drop websockets' "opening handshake failed" traceback when the peer was
    only checking the port: the macOS app connects and closes to see whether a
    brain is listening, and plain HTTP clients send `Connection: close`. Any
    other handshake failure keeps its traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() != "opening handshake failed" or not record.exc_info:
            return True
        exc = record.exc_info[1]
        probe = isinstance(exc, InvalidUpgrade) or (
            isinstance(exc, InvalidMessage) and isinstance(exc.__cause__, EOFError)
        )
        return not probe


def ws_logger() -> logging.Logger:
    log = logging.getLogger("freefall.server.ws")
    if not any(isinstance(f, _ProbeFilter) for f in log.filters):
        log.addFilter(_ProbeFilter())
    return log


def _socket_stat(path: Path) -> os.stat_result | None:
    """The unix socket now at `path`, or None when there is none."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info if stat.S_ISSOCK(info.st_mode) else None


def _remove_if_ours(path: Path, ours: os.stat_result) -> None:
    """Remove the unix control socket this brain made. Closing the server does
    not remove the file before Python 3.13, so every stopped brain left
    control-<port>.sock behind (public #1931; also #808). A file that is no
    longer the one we made (same device and inode) is left alone."""
    try:
        now = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(now.st_mode) and (now.st_dev, now.st_ino) == (ours.st_dev, ours.st_ino):
        path.unlink(missing_ok=True)


def _cleanup_stale_unix_socket(path: Path) -> None:
    """Remove a leftover dead Unix socket before binding; never overwrite a live listener or symlink."""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(path))
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise PermissionError(f"refusing symlink at control socket path: {path}")
    if not stat.S_ISSOCK(info.st_mode):
        raise OSError(errno.EADDRINUSE, f"control socket path exists and is not a socket: {path}")
    if info.st_uid != os.getuid():
        raise PermissionError(f"control socket is not owned by current user: {path}")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.setblocking(False)
        probe.connect(os.fspath(path))
    except ConnectionRefusedError:
        try:
            now = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(now.st_mode) and (now.st_dev, now.st_ino) == (info.st_dev, info.st_ino):
            path.unlink(missing_ok=True)
        return
    except FileNotFoundError:
        return
    except BlockingIOError:
        raise OSError(errno.EADDRINUSE, f"control socket already in use: {path}") from None
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINPROGRESS):
            raise OSError(errno.EADDRINUSE, f"control socket already in use: {path}") from None
        raise
    else:
        raise OSError(errno.EADDRINUSE, f"control socket already in use: {path}")
    finally:
        probe.close()


async def serve(host, port, cfg, *, on_ready: Callable[[str, int], None] | None = None):
    hub = Hub(cfg, owner_token=take_owner_token())
    path = socket_path(port) if port else None
    async with listen(
        hub.websocket, host, port, max_size=8 << 20, compression=None, origins=[None], logger=ws_logger()
    ) as listener:
        if not listener.sockets:
            raise OSError(errno.EADDRNOTAVAIL, "no listening socket")
        if path is None:
            # A name can bind IPv4 and IPv6 on different ephemeral ports.
            # Keep the advertised address and control record on one bound pair.
            addresses = [sock.getsockname()[:2] for sock in listener.sockets]
            address, port = addresses[0]
            if any(other != port for _, other in addresses):
                host = address
            path = socket_path(port)
        ours = None
        try:
            if sys.platform == "win32":
                control = await _start_windows_control(hub, path)
            else:
                _cleanup_stale_unix_socket(path)
                try:
                    control = await asyncio.start_unix_server(hub.control, path)
                except asyncio.CancelledError:
                    # A stop that lands after the bind, before the server is
                    # returned: the file is ours and exists by then.
                    ours = _socket_stat(path)
                    raise
                ours = _socket_stat(path)
            async with _serving_control(hub, control, port):
                try:
                    if on_ready is not None:
                        on_ready(host, port)
                    await asyncio.Future()
                finally:
                    # Before the control server closes: it would wait for them.
                    with _preserve_shutdown(sys.exception()):
                        await hub.cancel_control()
        finally:
            if ours is not None:
                with _preserve_shutdown(sys.exception()):
                    _remove_if_ours(path, ours)
