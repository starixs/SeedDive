"""No actual microphone, screen, native input or external network."""

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import patch

from freefall.windows_timing import Timeline, mark


def test_focus_hold_and_overlay_share_only_local_command_ids(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path):
        t = Timeline("live")
        for stage in (
            "native_begin c_1",
            "open_existing",
            "open_focus_denied",
            "open_timeout",
            "open_not_foreground",
            "native_refused",
        ):
            t.native(f"SD timing {t.wall // 1000} {stage}".encode())
        t.ink(dict(ink="ink_started", serial=10))
        t.ink(dict(ink="ink_bound", serial=10, cmd_id="c_2"))
        t.ink(dict(ink="ink_started", serial=10, text="private"))
        t.service(dict(stage="speech_hold_begin", cmd_id="c_2"))
        t.ink(dict(ink="ink_expired", serial=10))
        t.service(dict(stage="speech_hold_end", cmd_id="c_2"))
        t.ink(dict(ink="ink_bound", serial=11, cmd_id="c_3"))
        t.ink(dict(ink="ink_late_ack", serial=10, cmd_id="c_3"))
        t.ink(dict(ink="ink_ripple_drawn", serial=11))
        t.ink(dict(ink="private", serial=11))
        t.ink(dict(ink="ink_bound", serial=12, cmd_id="private"))
        t.ink(dict(ink="ink_started", serial=12))
        t.close()
        data = t.path.read_text()
        assert "private" not in data
        rows = json.loads(data)["events"]
        assert [r["cmd_id"] for r in rows] == ["c_1"] * 6 + ["c_2"] * 5 + ["c_3"]
        assert [r["event"] for r in rows[-6:]] == [
            "ink_started",
            "speech_hold_begin",
            "ink_expired",
            "speech_hold_end",
            "ink_late_ack",
            "ink_ripple_drawn",
        ]


def test_durations_are_correlated_and_redacted(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path):
        t = Timeline("live")
        t.start -= 1_000_000_000

        def record(ms, stage, **kw):
            t.service(dict(stage=stage, at_ns=t.start + ms * 1_000_000, **kw))

        record(10, "model_request", request=1)
        record(18, "model_request", request=2)
        record(29, "model_aborted", request=2, status=502, reason="upstream")
        record(21, "model_headers", request=1)
        record(50, "model_completed", request=1)
        record(51, "command_ready", cmd_id="c_5")
        record(55, "command_result", cmd_id="c_5", reason="off_target_window", verb="click")
        record(56, "command_clocks", cmd_id="c_5", clocks_ms=dict(line=5, private=1, feedback=True, total=float("nan")))
        record(60, "command_result", cmd_id="c_7", reason="private", status="private")
        t.close()
    data = t.path.read_text()
    assert "private" not in data
    rows = json.loads(data)["events"]
    assert [r["duration_ms"] for r in rows if "duration_ms" in r] == [11, 11, 40, 4]
    assert rows[3]["status"] == 502 and rows[3]["reason"] == "upstream"
    assert rows[6]["reason"] == "off_target_window" and rows[6]["verb"] == "click"
    assert rows[7]["clocks_ms"] == {"line": 5}
    assert "duration_ms" not in rows[-1]


def test_failure_without_private_journal(monkeypatch, capsys):
    from types import SimpleNamespace

    import pytest

    from freefall.providers.ark import ArkProvider, _UpstreamProviderError
    from freefall.providers.base import ProviderError, StreamTiming

    monkeypatch.setenv("STARDIVE_TIMELINE", "1")
    monkeypatch.delenv("STARDIVE_JOURNAL", raising=False)

    async def sse(*args, **kwargs):
        assert kwargs["journal_request"][0] == "model"
        raise ProviderError("private response", status=503)
        yield

    async def run():
        stream = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="fixture",
            sse=sse,
        )
        with pytest.raises(_UpstreamProviderError):
            await anext(stream)

    asyncio.run(run())
    output = capsys.readouterr().out
    assert "private" not in output
    start, end = [json.loads(line.removeprefix("SDUI ")) for line in output.splitlines()]
    assert start["request"] == end["request"]
    assert end["status"] == 503 and end["reason"] == "upstream" and end["stage"] == "model_aborted"


def test_gateway_stream_retry_requires_numeric_server_failure_before_output(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from freefall.providers.ark import ArkProvider
    from freefall.providers.base import ProviderError, StreamTiming, blip_delay

    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")

    async def run(kind, code, partial=False):
        async def stream(*args, **kwargs):
            if partial:
                yield {"type": "response.output_text.delta", "delta": "partial", "output_index": 0, "content_index": 0}
            if kind == "response.created":
                yield {"type": kind}
            else:
                yield {"type": kind, "response": {"error": {"code": code}}, "code": code}

        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="fixture",
            vendor="raixis",
            sse=stream,
        )
        with pytest.raises(ProviderError) as exc:
            async for _ in source:
                pass
        return blip_delay(exc.value)

    for kind in ("error", "response.failed"):
        assert asyncio.run(run(kind, 503)) is not None
        for code in (401, 402, 403, 429, "503", "unknown"):
            assert asyncio.run(run(kind, code)) is None
        assert asyncio.run(run(kind, 503, partial=True)) is None
    assert asyncio.run(run("response.refusal.done", 503)) is None
    assert asyncio.run(run("response.incomplete", None)) is None
    assert asyncio.run(run("response.created", None)) is not None
    assert asyncio.run(run("response.created", None, partial=True)) is None


def test_windows_planner_timeout_is_bounded_and_retryable_before_output(monkeypatch):
    from contextlib import asynccontextmanager
    from functools import partial
    from types import SimpleNamespace

    import httpx
    import pytest

    from freefall.providers import _http
    from freefall.providers.ark import ArkProvider
    from freefall.providers.base import ProviderError, StreamTiming, blip_delay

    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")
    seen_timeouts = []

    class FakeClient:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            raise httpx.ReadTimeout("secret-token-should-not-leak")
            yield  # pragma: no cover

    monkeypatch.setattr(_http, "client", lambda base: FakeClient())

    async def call_real_sse():
        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="Raixis",
            vendor="raixis",
            sse=partial(_http.sse_json, read_responses_tail=True),
        )
        with pytest.raises(ProviderError, match="^Raixis transport failed$") as exc:
            async for _ in source:
                pass
        return exc.value

    err = asyncio.run(call_real_sse())
    assert seen_timeouts == [_http.WINDOWS_PLANNER_TIMEOUT]
    assert "secret-token" not in str(err)
    assert "secret-token" not in repr(err.__cause__)
    assert blip_delay(err) is not None

    async def timeout_after_partial():
        async def partial_then_timeout(*args, **kwargs):
            yield {"type": "response.output_text.delta", "delta": "hi", "output_index": 0, "content_index": 0}
            raise httpx.ReadTimeout("mid-stream timeout")

        source = ArkProvider._stream_responses_once(
            SimpleNamespace(base_url="https://example.invalid"),
            headers={},
            payload={},
            buffered=None,
            timing=StreamTiming(),
            error_prefix="Raixis",
            vendor="raixis",
            sse=partial_then_timeout,
        )
        with pytest.raises(ProviderError, match="^Raixis transport failed$") as exc:
            async for _ in source:
                pass
        return exc.value

    partial_err = asyncio.run(timeout_after_partial())
    assert blip_delay(partial_err) is None


def test_gateway_upload_does_not_count_proxy_tunnel():
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import httpx

    from freefall.providers import _http

    @asynccontextmanager
    async def stream(*args, **kwargs):
        trace = kwargs["extensions"]["trace"]
        for method in (b"CONNECT", b"POST"):
            await trace("http11.send_request_body.started", {"request": SimpleNamespace(method=method)})
            await trace("http11.send_request_body.complete", {})
        yield httpx.Response(200, text='data: {"ok":true}\n\n')

    async def check():
        with (
            patch.object(_http, "client", return_value=SimpleNamespace(stream=stream)),
            patch("freefall.windows_timing.mark") as timing,
        ):
            rows = _http.sse_json("https://example.invalid/", headers={}, payload={}, journal_request=("model", 3))
            assert [row async for row in rows] == [{"ok": True}]
            assert [call.args[0] for call in timing.call_args_list] == ["model_upload_complete", "model_headers"]

    asyncio.run(check())


def test_session_orders_delayed_native_markers_and_drops_content(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path):
        t = Timeline("live")
        t.start -= 1_000_000_000
        t.service(dict(stage="speech_start", at_ns=t.start + 1_000_000, text="private"))
        t.service(dict(stage="model_request", request=3, at_ns=t.start + 5_000_000))
        t.service(dict(stage="command_ack", at_ns=t.start + 80_000_000, cmd_id="c_12", verb="click"))
        for ms, phase in [(10, "native_begin c_12"), (28, "move_seen"), (78, "button_down_seen"), (79, "native_ok")]:
            t.native(f"SD timing {t.wall // 1000 + ms * 1000} {phase}\n".encode())
        t.service(dict(stage="private", request="private"))
        t.native(b"SD timing 123 unknown private")
        t.service(dict(stage="seed_tool_act", cmd_id="private", request="private", verb="private"))
        t.close()
        data = t.path.read_text()
        assert "private" not in data
        rows = json.loads(data)["events"]
        assert [r["delta_ms"] for r in rows[:7]] == [1, 4, 5, 18, 50, 1, 1]
        assert rows[1]["request"] == 3
        assert all(r["cmd_id"] == "c_12" for r in rows[2:7])
        assert rows[6]["verb"] == "click"


def test_voice_timing_is_local_numeric_and_allowlisted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STARDIVE_TIMELINE", "1")
    mark(
        "voice_check",
        voice=dict(
            clip=2,
            ms=1100,
            score=0.52031,
            threshold=0.56,
            vad=0.7,
            reason="other",
            reference="session",
            pcm="private",
            vector=[1],
        ),
    )
    line = capsys.readouterr().out
    assert "private" not in line and "vector" not in line
    msg = json.loads(line.removeprefix("SDUI "))
    with patch.object(Path, "home", return_value=tmp_path):
        t = Timeline("live")
        t.service(msg)
        t.service(
            dict(
                stage="voice_action",
                voice=dict(
                    reason="private", ms=True, score=float("nan"), reference=["private"], raw="private", cancelled=True
                ),
            )
        )
        t.close()
        rows = json.loads(t.path.read_text())["events"]
        assert rows[0]["voice"] == dict(
            clip=2, ms=1100, score=0.5203, threshold=0.56, vad=0.7, reason="other", reference="session"
        )
        assert rows[1]["voice"] == {"cancelled": True}


def test_click_landing_is_scoped_to_the_native_command(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path):
        t = Timeline("drive")
        for phase in (
            "native_begin c_1",
            "landing_refused",
            "native_refused",
            "native_begin c_2",
            "landing_ok",
            "native_ok",
        ):
            t.native(f"SD timing {t.wall // 1000} {phase}".encode())
        t.close()
        rows = json.loads(t.path.read_text())["events"]
        assert [(r["cmd_id"], r["event"]) for r in rows if r["event"].startswith("landing_")] == [
            ("c_1", "landing_refused"),
            ("c_2", "landing_ok"),
        ]


def test_bounded_history_preserves_previous_launch_and_unrelated_files(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path):
        folder = tmp_path / ".stardive" / "timelines"
        folder.mkdir(parents=True)
        keep = folder / "other.json"
        keep.write_text("unrelated")
        for _ in range(14):
            t = Timeline("live")
            t.add("speech_start", legacy=[[0, "start"]])
            t.close()
        assert len(list(folder.glob("*.json"))) == 13
        assert keep.read_text() == "unrelated"
        assert (folder.parent / "desktop-last.json").exists()


def test_timing_opt_in_and_no_untrusted_strings(monkeypatch, capsys):
    monkeypatch.delenv("STARDIVE_TIMELINE", raising=False)
    mark("dispatch", cmd_id="c_1")
    assert not capsys.readouterr().out
    monkeypatch.setenv("STARDIVE_TIMELINE", "1")
    mark("dispatch", cmd_id="c_1", verb="secret")
    mark("secret")
    line = capsys.readouterr().out
    assert line.startswith("SDUI ") and "secret" not in line
    for code in ("stale_context", "readonly_mode", "local_ax_guard_timeout", "local_ax_guard_cancelled"):
        mark("command_result", reason=code)
        assert json.loads(capsys.readouterr().out.removeprefix("SDUI "))["reason"] == code
    mark("command_result", reason="local_ax_guard_cancelled: secret")
    assert json.loads(capsys.readouterr().out.removeprefix("SDUI "))["reason"] == "other"


def test_responses_classifies_audio_and_records_only_once_per_stage(monkeypatch, capsys):
    from freefall.providers.ark import ArkProvider
    from freefall.providers.base import StreamTiming, ProviderError

    monkeypatch.setenv("STARDIVE_TIMELINE", "1")

    async def sse(*args, **kwargs):
        for text in ("private", "private"):
            yield {"type": "response.output_text.delta", "delta": text}

    async def run():
        p = object.__new__(ArkProvider)
        p.base_url = "https://example.invalid"
        try:
            async for _ in p._stream_responses_once(
                headers={},
                payload={"input": [{"content": [{"type": "input_audio"}]}]},
                buffered=[],
                timing=StreamTiming(),
                error_prefix="stub",
                sse=sse,
            ):
                pass
        except ProviderError:
            pass

    asyncio.run(run())
    data = capsys.readouterr().out
    assert "private" not in data
    events = [json.loads(line[5:]) for line in data.splitlines()]
    assert [e["stage"] for e in events] == ["asr_request", "asr_first_event", "asr_first_text", "asr_aborted"]
    assert len({e["request"] for e in events}) == 1
    assert events[-1]["at_ns"] <= time.monotonic_ns()
