"""Observe the CLI and the server together, with in-memory listeners."""

import asyncio
import errno
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from freefall import cli, raixis_auth, server
from freefall.config import Config


@pytest.fixture
def start(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(decider="local", stt="off"))
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.setattr(server, "take_owner_token", lambda: None)
    monkeypatch.setattr(server, "socket_path", lambda port: tmp_path / f"{port}.sock")
    monkeypatch.setattr(server, "_socket_stat", lambda path: None)

    def run(host, requested, addresses, failure=None):
        calls = []

        @asynccontextmanager
        async def listen(handler, bind_host, port, **kwargs):
            assert (bind_host, port) == (host, requested)
            assert "brain listening" not in capsys.readouterr().out
            yield SimpleNamespace(sockets=[SimpleNamespace(getsockname=lambda a=a: a) for a in addresses])

        @asynccontextmanager
        async def control():
            calls.append("enter")
            try:
                yield
            finally:
                calls.append("exit")

        serving = server._serving_control

        @asynccontextmanager
        async def stop_after_publication(hub, listener, port):
            # Entering the listener now precedes asynchronous publication.
            # A successful startup must reach on_ready before being cancelled.
            async with serving(hub, listener, port):
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                yield

        async def start_control(handler, path):
            assert path.parent == tmp_path
            calls.append(("control", int(path.stem)))
            if failure == "control":
                raise OSError(errno.EADDRINUSE, "busy")
            return control()

        def publish(port, **kwargs):
            assert "brain listening" not in capsys.readouterr().out
            calls.append(("publish", port))
            if failure == "publish":
                raise RuntimeError("publish")
            # The optional active record may be unavailable even on a usable server.
            return None

        async def cancel_control(hub):
            calls.append("cancel")

        monkeypatch.setattr(server, "listen", listen)
        monkeypatch.setattr(server, "_serving_control", stop_after_publication)
        monkeypatch.setattr(server, "_start_windows_control", start_control)
        monkeypatch.setattr(asyncio, "start_unix_server", start_control, raising=False)
        monkeypatch.setattr(server, "_write_active_control", publish)
        monkeypatch.setattr(server, "_remove_active_control", lambda meta, port: calls.append(("remove", port)))
        monkeypatch.setattr(server.Hub, "cancel_control", cancel_control)
        argv = ["serve", "--host", host, "--port", str(requested)]
        if failure == "publish":
            with pytest.raises(RuntimeError, match="publish"):
                cli.main(argv)
        elif failure:
            assert cli.main(argv) == 2
        else:
            with pytest.raises(asyncio.CancelledError):
                cli.main(argv)
        return capsys.readouterr().out, calls

    return run


@pytest.mark.parametrize(
    ("host", "requested", "addresses", "expected"),
    [
        ("127.0.0.1", 8799, [("127.0.0.1", 8799)], "127.0.0.1"),
        ("::1", 0, [("::1", 48137, 0, 0)], "::1"),
        ("0:0:0:0:0:0:0:1", 0, [("::1", 48137, 0, 0)], "0:0:0:0:0:0:0:1"),
        ("localhost", 0, [("::1", 48137, 0, 0), ("127.0.0.1", 48137)], "localhost"),
        ("localhost", 0, [("::1", 48137, 0, 0), ("127.0.0.1", 48138)], "::1"),
        ("localhost", 0, [("127.0.0.1", 48137), ("::1", 48138, 0, 0)], "127.0.0.1"),
    ],
)
def test_only_announce_a_bound_pair_after_control_is_ready(start, host, requested, addresses, expected):
    out, calls = start(host, requested, addresses)
    port = addresses[0][1]
    assert out.count("brain listening on ") == 1
    url = urlsplit(out.split("brain listening on ")[1].split()[0])
    assert (url.scheme, url.hostname, url.port, url.path) == ("ws", expected, port, "/v1/session")
    assert calls == [("control", port), "enter", ("publish", port), "cancel", "exit", ("remove", port)]


@pytest.mark.parametrize("failure", ["empty", "control", "publish"])
def test_failed_startup_never_announces_readiness(start, failure):
    out, calls = start("127.0.0.1", 0, [] if failure == "empty" else [("127.0.0.1", 48137)], failure)
    assert "brain listening" not in out
    if failure == "empty":
        assert not calls
    elif failure == "publish":
        # An unsuccessful publisher owns no metadata to retire.
        assert calls == [("control", 48137), "enter", ("publish", 48137), "cancel", "exit"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows stdin pipe + GetFileType lock")
def test_windows_exit_with_app_does_not_deadlock_stdin_getfiletype_and_exits_on_eof():
    """Blocking synchronous reads on a Windows stdin pipe hold the kernel
    synchronous file-object lock and deadlock DLL initializers (e.g.
    NumPy/OpenBLAS calling GetFileType(stdin)). exit_with_app must keep
    GetFileType(stdin) non-blocking and still terminate on pipe EOF."""
    script = (
        "import ctypes, msvcrt, time\n"
        "from ctypes import wintypes\n"
        "from freefall import cli\n"
        "cli.exit_with_app()\n"
        "time.sleep(0.15)\n"
        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "k32.GetFileType.argtypes = [wintypes.HANDLE]\n"
        "k32.GetFileType.restype = wintypes.DWORD\n"
        "ft = k32.GetFileType(wintypes.HANDLE(msvcrt.get_osfhandle(0)))\n"
        "assert ft == 3, f'expected FILE_TYPE_PIPE (3), got {ft}'\n"
        "try:\n"
        "    import numpy\n"
        "except ImportError:\n"
        "    pass\n"
        "print('READY', flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        # Drain some bytes into stdin to also cover the PeekNamedPipe + ReadFile path.
        proc.stdin.write("ping\n")
        proc.stdin.flush()
        ready = proc.stdout.readline().strip()
        assert ready == "READY", f"child failed before READY: {proc.stderr.read() if proc.stderr else ''}"
        proc.stdin.close()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 15, f"expected SIGTERM exit (15), got rc={proc.returncode} out={out!r} err={err!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
