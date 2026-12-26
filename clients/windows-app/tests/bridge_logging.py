"""Offline tests for Windows bridge logging, rotation, redaction, cleanup, and background focus guard."""

import io
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(ROOT))

if sys.platform != "win32" and "native" not in sys.modules:
    _stub = types.ModuleType("native")
    _stub.apps = lambda: []
    _stub.dismissible_dialog = None
    _stub.focus_bound_app = lambda *_a, **_k: "target_ready"
    _stub.prepare_bound_app = lambda *_a, **_k: "target_ready"
    _stub.screens = lambda: []
    _stub.u = mock.MagicMock()
    sys.modules["native"] = _stub

import bridge  # noqa: E402
from freefall.agent_trace import filter_diagnostic_log_lines  # noqa: E402
from freefall.raixis_auth import RaixisSession  # noqa: E402


def test_client_log_rotation_and_symlink_refusal():
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)):
        log_dir = Path(tmp) / ".stardive" / "logs"

        # Write enough bytes to trigger rotation across 2 backups.
        for label in (b"A" * 80, b"B" * 80, b"C" * 80):
            fh = bridge._open_client_log(max_bytes=50, backups=2)
            assert fh is not None
            try:
                fh.write(label + b"\n")
            finally:
                fh.close()

        assert (log_dir / "desktop-client.log").read_bytes().startswith(b"C")
        assert (log_dir / "desktop-client.1.log").read_bytes().startswith(b"B")
        assert (log_dir / "desktop-client.2.log").read_bytes().startswith(b"A")

        # Symlink target must be refused cleanly.
        real = Path(tmp) / "other.log"
        real.write_text("keep", encoding="utf-8")
        (log_dir / "desktop-client.log").unlink()
        (log_dir / "desktop-client.log").symlink_to(real)
        assert bridge._open_client_log(max_bytes=50, backups=2) is None
        assert real.read_text(encoding="utf-8") == "keep"


def test_diagnostic_report_includes_bridge_and_client_logs_and_redacts_raixis_tokens():
    access_tok = "rx_access_super_secret_token_987654"
    refresh_tok = "rx_refresh_super_secret_token_123456"
    api_key = "sk-synthetic-secret-key-abcdef123456"
    fake_session = RaixisSession(
        access_token=access_tok,
        refresh_token=refresh_tok,
        expires_at=9_999_999_999.0,
    )
    fake_store = mock.MagicMock()
    fake_store.load.return_value = fake_session

    with (
        tempfile.TemporaryDirectory() as tmp,
        mock.patch.object(Path, "home", return_value=Path(tmp)),
        mock.patch.object(bridge, "saved_key", side_effect=lambda p: api_key if p == "openai" else None),
        mock.patch("freefall.raixis_auth.default_store", return_value=fake_store),
    ):
        secrets_list = bridge._saved_secrets_for_redaction()
        assert api_key in secrets_list
        assert access_tok in secrets_list
        assert refresh_tok in secrets_list

        log_dir = Path(tmp) / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "desktop-service.log").write_text(
            f"WARNING service leaked {access_tok}\n",
            encoding="utf-8",
        )
        (log_dir / "desktop-bridge.log").write_text(
            f"ERROR stardive bridge_spawn op=task os_err=2 token={refresh_tok}\n",
            encoding="utf-8",
        )
        (log_dir / "desktop-client.log").write_text(
            f"ERROR stardive native_client key={api_key} path={tmp}/secret\n",
            encoding="utf-8",
        )

        names = [name for name, _ in bridge._service_logs_for_report()]
        assert "desktop-service.log" in names
        assert "desktop-bridge.log" in names
        assert "desktop-client.log" in names

        report = bridge.build_diagnostic_report({"mode": "drive", "provider": "raixis"})["report"]
        assert "--- desktop-service.log:" in report
        assert "--- desktop-bridge.log:" in report
        assert "--- desktop-client.log:" in report
        assert "bridge_spawn" in report
        assert "native_client" in report
        assert access_tok not in report
        assert refresh_tok not in report
        assert api_key not in report
        assert tmp not in report
        assert "[redacted]" in report


def test_top_level_exception_traceback_is_logged_redacted_and_passes_filter():
    access_tok = "rx_tb_access_token_xyz987654"
    refresh_tok = "rx_tb_refresh_token_uvw123456"
    fake_session = RaixisSession(
        access_token=access_tok,
        refresh_token=refresh_tok,
        expires_at=9_999_999_999.0,
    )
    fake_store = mock.MagicMock()
    fake_store.load.return_value = fake_session

    with (
        tempfile.TemporaryDirectory() as tmp,
        mock.patch.object(Path, "home", return_value=Path(tmp)),
        mock.patch.object(bridge, "saved_key", return_value=None),
        mock.patch("freefall.raixis_auth.default_store", return_value=fake_store),
    ):
        buf = io.StringIO()
        try:
            raise RuntimeError(f"boom home={tmp} tok={access_tok} ref={refresh_tok}")
        except Exception as exc:
            bridge._log_redacted_exception(exc, op="task", stream=buf)

        logged = buf.getvalue()
        assert "ERROR stardive bridge_unhandled op=task exc=RuntimeError" in logged
        assert "Traceback (most recent call last):" in logged
        assert access_tok not in logged
        assert refresh_tok not in logged
        assert tmp not in logged
        assert "[redacted]" in logged

        kept, _ = filter_diagnostic_log_lines(logged, secrets=[access_tok, refresh_tok], home=tmp)
        assert any("bridge_unhandled" in line for line in kept)
        assert any("Traceback (most recent call last)" in line for line in kept)
        assert any("RuntimeError" in line for line in kept)


def test_commands_finally_still_kills_service_and_client_after_broken_pipe():
    task = bridge.Task()
    task.record = mock.MagicMock()

    client = mock.MagicMock()
    client.stdin.close.side_effect = BrokenPipeError("broken pipe")
    client.poll.return_value = None
    client.wait.side_effect = [bridge.sp.TimeoutExpired("client", 3), 0]

    service = mock.MagicMock()
    service.poll.return_value = None

    task.client = client
    task.service = service

    with (
        mock.patch.object(bridge, "lines", return_value=[b'{"stop": true}\n']),
        mock.patch.object(os, "_exit", side_effect=SystemExit(2)),
    ):
        try:
            task.commands()
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("expected SystemExit(2)")

    client.stdin.close.assert_called_once()
    service.kill.assert_called_once()
    service.wait.assert_called_once()
    client.kill.assert_called_once()


def test_native_wake_tray_bound_never_steals_focus_in_background_mode():
    """Verify native._wake_tray_bound source & behavior refuses ActivateApplication/spawn in background."""
    src = (ROOT / "native.py").read_text(encoding="utf-8")
    # Compile and execute _wake_tray_bound with mocked Win32 dependencies so this runs on any OS.
    ns = {
        "time": __import__("time"),
        "sp": mock.MagicMock(),
        "Path": Path,
        "c": types.SimpleNamespace(WINFUNCTYPE=lambda *_a: lambda fn: fn),
        "w": types.SimpleNamespace(BOOL=int, HWND=lambda x: x, LPARAM=int),
        "u": mock.MagicMock(),
        "_SW_SHOWNOACTIVATE": 4,
        "_SW_SHOW": 5,
        "_identity_with_path": lambda pid: ("DemoApp", f"{pid},100", r"C:\Apps\DemoApp.exe"),
        "_is_hidden_main": lambda _h: False,
        "_window_identity": lambda _h: None,
        "_is_visible": lambda _h: False,
        "_is_iconic": lambda _h: False,
        "_package_app_id": mock.MagicMock(return_value="Demo.App!App"),
        "apps_folder_catalog": mock.MagicMock(
            return_value=[{"aumid": "Demo.App!App", "exe_path": r"C:\Apps\DemoApp.exe"}]
        ),
        "_same_app_image": lambda a, b: a == b,
        "_activate_aumid": mock.MagicMock(return_value=True),
        "_app_windows": lambda: {},
    }
    start = src.index("def _wake_tray_bound(")
    end = src.index("\ndef _lookup_app_window(")
    exec(compile(src[start:end], str(ROOT / "native.py"), "exec"), ns)

    res = ns["_wake_tray_bound"]("DemoApp", "42,100", mode="background")
    assert res is None
    ns["_activate_aumid"].assert_not_called()
    ns["sp"].Popen.assert_not_called()
    ns["apps_folder_catalog"].assert_not_called()


def test_log_rotation_permission_error_falls_back_to_append():
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)):
        with mock.patch.object(bridge, "_rotate_log_file", side_effect=PermissionError("in use")):
            cfh = bridge._open_client_log()
            sfh = bridge._open_service_log()
            assert cfh is not None
            assert sfh is not None
            try:
                cfh.write(b"client-fallback\n")
                sfh.write(b"service-fallback\n")
            finally:
                cfh.close()
                sfh.close()
        log_dir = Path(tmp) / ".stardive" / "logs"
        assert b"client-fallback" in (log_dir / "desktop-client.log").read_bytes()
        assert b"service-fallback" in (log_dir / "desktop-service.log").read_bytes()


def test_redact_traceback_longest_first_and_min_length_eight():
    short_secret = "abc1234"  # length 7: ignored to avoid corrupting tracebacks
    prefix_secret = "tok_shared_12345"
    full_secret = "tok_shared_12345_suffix_9999"
    with mock.patch.object(
        bridge,
        "_saved_secrets_for_redaction",
        return_value=[short_secret, prefix_secret, full_secret],
    ):
        text = f"Traceback: keep={short_secret} full={full_secret} short={prefix_secret}"
        redacted = bridge._redact_traceback_text(text)
        assert f"keep={short_secret}" in redacted
        assert "full=[redacted]" in redacted
        assert "short=[redacted]" in redacted
        assert "_suffix_9999" not in redacted
        assert prefix_secret not in redacted


def test_service_logs_for_report_reads_tail_only():
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)):
        log_dir = Path(tmp) / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        payload = b"HEAD_START_MARKER\n" + (b"X" * 2000) + b"\nERROR stardive tail_marker_ok\n"
        (log_dir / "desktop-client.log").write_bytes(payload)

        logs = dict(bridge._service_logs_for_report(max_bytes=64))
        assert "desktop-client.log" in logs
        tail = logs["desktop-client.log"]
        assert "ERROR stardive tail_marker_ok" in tail
        assert "HEAD_START_MARKER" not in tail
        assert len(tail.encode("utf-8")) <= 64


def test_breakaway_spawn_and_fallback_in_bridge_and_native():
    create_no_window = 0x08000000
    breakaway = 0x01000000
    assert bridge.CREATE_BREAKAWAY_FROM_JOB == breakaway

    # 1. bridge._spawn_breakaway sets CREATE_BREAKAWAY_FROM_JOB by default.
    seen_flags = []

    def ok_popen(args, **kwargs):
        seen_flags.append(kwargs["creationflags"])
        return mock.MagicMock()

    with (
        mock.patch.object(bridge.sp, "CREATE_NO_WINDOW", create_no_window, create=True),
        mock.patch.object(bridge.sp, "Popen", side_effect=ok_popen),
    ):
        bridge._spawn_breakaway(["demo.exe"])
    assert seen_flags == [create_no_window | breakaway]

    # 2. WinError 5 (ERROR_ACCESS_DENIED) retries without CREATE_BREAKAWAY_FROM_JOB.
    seen_flags.clear()

    def denied_then_ok(args, **kwargs):
        flags = kwargs["creationflags"]
        seen_flags.append(flags)
        if flags & breakaway:
            err = PermissionError("access denied")
            err.winerror = 5
            raise err
        return mock.MagicMock()

    with (
        mock.patch.object(bridge.sp, "CREATE_NO_WINDOW", create_no_window, create=True),
        mock.patch.object(bridge.sp, "Popen", side_effect=denied_then_ok),
    ):
        bridge._spawn_breakaway(["demo.exe"])
    assert seen_flags == [create_no_window | breakaway, create_no_window]

    # 3. Other OSErrors do not retry.
    seen_flags.clear()

    def not_found(args, **kwargs):
        seen_flags.append(kwargs["creationflags"])
        err = FileNotFoundError("missing")
        err.winerror = 2
        raise err

    with (
        mock.patch.object(bridge.sp, "CREATE_NO_WINDOW", create_no_window, create=True),
        mock.patch.object(bridge.sp, "Popen", side_effect=not_found),
    ):
        try:
            bridge._spawn_breakaway(["missing.exe"])
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("expected FileNotFoundError")
    assert seen_flags == [create_no_window | breakaway]

    # 4. bridge._open_external_url uses rundll32 + breakaway on Windows.
    captured = []
    with (
        mock.patch.object(bridge.sys, "platform", "win32"),
        mock.patch.object(bridge.sp, "CREATE_NO_WINDOW", create_no_window, create=True),
        mock.patch.object(
            bridge.sp, "Popen", side_effect=lambda args, **kw: captured.append((args, kw["creationflags"]))
        ),
    ):
        assert bridge._open_external_url("https://www.raixis.com/recharge?tab=credits") is True
    assert len(captured) == 1
    assert captured[0][0][0].lower().endswith("rundll32.exe")
    assert captured[0][0][1:] == ["url.dll,FileProtocolHandler", "https://www.raixis.com/recharge?tab=credits"]
    assert captured[0][1] == (create_no_window | breakaway)

    # 5. native.spawn_breakaway + native._wake_tray_bound in drive mode use breakaway & retry on WinError 5.
    src = (ROOT / "native.py").read_text(encoding="utf-8")
    native_seen = []

    def native_popen(args, **kwargs):
        flags = kwargs["creationflags"]
        native_seen.append((args, flags))
        if flags & breakaway:
            err = PermissionError("access denied")
            err.winerror = 5
            raise err
        return mock.MagicMock()

    ns = {
        "time": __import__("time"),
        "sp": types.SimpleNamespace(CREATE_NO_WINDOW=create_no_window, DEVNULL=-3, Popen=native_popen),
        "Path": mock.MagicMock(),
        "c": types.SimpleNamespace(WINFUNCTYPE=lambda *_a: lambda fn: fn),
        "w": types.SimpleNamespace(BOOL=int, HWND=lambda x: x, LPARAM=int),
        "u": mock.MagicMock(),
        "_SW_SHOWNOACTIVATE": 4,
        "_SW_SHOW": 5,
        "_identity_with_path": lambda pid: ("DemoApp", f"{pid},100", r"C:\Apps\DemoApp.exe"),
        "_is_hidden_main": lambda _h: False,
        "_window_identity": lambda _h: ("DemoApp", "42,100"),
        "_is_visible": lambda _h: False,
        "_is_iconic": lambda _h: False,
        "_package_app_id": lambda _pid: None,
        "apps_folder_catalog": lambda: [{"aumid": None, "exe_path": r"C:\Apps\DemoApp.exe"}],
        "_same_app_image": lambda a, b: a == b,
        "_activate_aumid": mock.MagicMock(return_value=False),
        "_app_windows": lambda: {"DemoApp": ("42,100", 777)},
    }
    ns["Path"].return_value.is_file.return_value = True
    ns["Path"].return_value.parent = r"C:\Apps"

    sb_start = src.index("CREATE_BREAKAWAY_FROM_JOB = ")
    sb_end = src.index("\n_EXCLUDED_STEMS = ")
    exec(compile(src[sb_start:sb_end], str(ROOT / "native.py"), "exec"), ns)
    wt_start = src.index("def _wake_tray_bound(")
    wt_end = src.index("\ndef _lookup_app_window(")
    exec(compile(src[wt_start:wt_end], str(ROOT / "native.py"), "exec"), ns)

    woken = ns["_wake_tray_bound"]("DemoApp", "42,100", mode="drive")
    assert woken == 777
    assert native_seen == [
        ([r"C:\Apps\DemoApp.exe"], create_no_window | breakaway),
        ([r"C:\Apps\DemoApp.exe"], create_no_window),
    ]


def test_diagnostic_report_includes_and_redacts_resident_brain_logs():
    access_tok = "".join(("rx_brain_", "access_secret_987654"))
    refresh_tok = "".join(("rx_brain_", "refresh_secret_123456"))
    api_key = "".join(("sk", "-brain-synthetic-key-abcdef123456"))
    fake_session = RaixisSession(
        access_token=access_tok,
        refresh_token=refresh_tok,
        expires_at=9_999_999_999.0,
    )
    fake_store = mock.MagicMock()
    fake_store.load.return_value = fake_session

    with (
        tempfile.TemporaryDirectory() as tmp,
        mock.patch.object(Path, "home", return_value=Path(tmp)),
        mock.patch.object(bridge, "saved_key", side_effect=lambda p: api_key if p == "openai" else None),
        mock.patch("freefall.raixis_auth.default_store", return_value=fake_store),
    ):
        log_dir = Path(tmp) / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "stardive-brain.log").write_text(
            f"ERROR stardive brain_ws_failure token={access_tok} path={tmp}/cache\n",
            encoding="utf-8",
        )
        (log_dir / "stardive-brain.1.log").write_text(
            f"WARNING stardive brain_restart refresh={refresh_tok} key={api_key}\n",
            encoding="utf-8",
        )

        names = [name for name, _ in bridge._service_logs_for_report()]
        assert "stardive-brain.log" in names
        assert "stardive-brain.1.log" in names

        report = bridge.build_diagnostic_report({"mode": "drive", "provider": "raixis"})["report"]
        assert "--- stardive-brain.log:" in report
        assert "--- stardive-brain.1.log:" in report
        assert "brain_ws_failure" in report
        assert "brain_restart" in report
        assert access_tok not in report
        assert refresh_tok not in report
        assert api_key not in report
        assert tmp not in report
        assert "[redacted]" in report


def load_tests(loader, tests, pattern):
    import unittest

    suite = unittest.TestSuite()
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            suite.addTest(unittest.FunctionTestCase(fn))
    return suite


if __name__ == "__main__":
    test_client_log_rotation_and_symlink_refusal()
    test_diagnostic_report_includes_bridge_and_client_logs_and_redacts_raixis_tokens()
    test_diagnostic_report_includes_and_redacts_resident_brain_logs()
    test_top_level_exception_traceback_is_logged_redacted_and_passes_filter()
    test_commands_finally_still_kills_service_and_client_after_broken_pipe()
    test_native_wake_tray_bound_never_steals_focus_in_background_mode()
    test_log_rotation_permission_error_falls_back_to_append()
    test_redact_traceback_longest_first_and_min_length_eight()
    test_service_logs_for_report_reads_tail_only()
    test_breakaway_spawn_and_fallback_in_bridge_and_native()
    print(
        "PASS bridge_logging: rotation fallback, Raixis redaction, tail seek, breakaway spawn, finally cleanup, and background wake guard"
    )
