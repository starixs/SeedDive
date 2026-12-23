"""Narrow redirected output must not change what the account-only CLI accepts."""

import io
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall import cli, datadir, raixis_auth
from freefall.capture import backends, displays, gate
from freefall.config import Config


@pytest.fixture(autouse=True)
def offline(official_build, monkeypatch):
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(decider="local", stt="off"))
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)


def run(args, encoding, *, stderr=False):
    buf = io.BytesIO()
    with io.TextIOWrapper(buf, encoding=encoding, write_through=True) as stream:
        with (redirect_stderr if stderr else redirect_stdout)(stream):
            code = cli.main(args)
        assert stream.encoding == encoding and stream.errors == "strict"
        return code, buf.getvalue().decode(encoding)


@pytest.mark.parametrize("encoding, text", [("cp1252", r"café-\u6a21\u578b"), ("utf-8", "café-模型")])
def test_bench_finishes_all_authorized_pings(monkeypatch, encoding, text):
    fake = SimpleNamespace(name="fixture", grab=lambda *_: SimpleNamespace(width=8, height=8))
    monkeypatch.setattr(displays, "pick_display", lambda *_: None)
    monkeypatch.setattr(backends, "make_backend", lambda *_: fake)
    monkeypatch.setattr(gate, "encode_jpeg", lambda *_: b"fixture")
    ping = AsyncMock(return_value=(True, "ok café-模型"))
    monkeypatch.setattr(cli, "_ping", ping)
    args = ["bench", "capture", "-n", "1", "--provider", "raixis:café-模型", "--provider-n", "2"]
    code, out = run(args, encoding)
    assert code == 0 and out.count(f"raixis:{text}: ok {text}") == 2
    assert [call.args[0] for call in ping.await_args_list] == ["raixis:café-模型"] * 2


def test_doctor_keeps_the_refusal_and_continues_to_the_approved_ping(monkeypatch):
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli.app_status, "check", lambda: ([], [], False))
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(datadir, "report", lambda _: ["模型"])
    for key in ("pointer_check", "voice_check"):
        monkeypatch.setattr(cli, key, lambda cfg: ("ok", None))
    ping = AsyncMock(return_value=(True, "ok 模型"))
    monkeypatch.setattr(cli, "_ping", ping)
    code, out = run(["doctor", "--ping", "--ping-spec", "other:sample", "--ping-spec", "raixis:模型"], "cp1252")
    assert code == 0 and "FAIL" in out and "To fix" in out
    assert r"ok \u6a21\u578b" in out
    assert [call.args[0] for call in ping.await_args_list] == ["raixis:模型"]


def test_unsupported_and_signed_out_commands_keep_their_exit_codes(monkeypatch):
    monkeypatch.setattr(displays, "pick_display", lambda *_: pytest.fail("capture before provider validation"))
    ping = AsyncMock()
    monkeypatch.setattr(cli, "_ping", ping)
    for args in (["models", "--json"], ["bench", "--provider", "other:sample"]):
        code, err = run(args, "cp1252", stderr=True)
        assert code == 2 and "raixis:*" in err
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    code, err = run(["bench", "--provider", "raixis:sample"], "cp1252", stderr=True)
    assert code == 3 and "stardive login" in err
    ping.assert_not_awaited()
