"""Offline tests for content-free Agent invocation traces and Windows diagnostic reports."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import AsyncIterator

from PIL import Image

from freefall.agent_trace import (
    MAX_LINE_LEN,
    filter_diagnostic_log_lines,
    format_agent_trace,
    normalize_receipt,
    sanitize_agent_trace_line,
)
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _jpeg(w: int = 1280, h: int = 800, color=(230, 230, 230)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _InspectStubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-inspect"

    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self._replies = list(replies)
        self.frames_seen: list[tuple[int, int, str]] = []

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.frames_seen.append((frame.width, frame.height, frame.tier))
        txt = self._replies.pop(0) if self._replies else "done secret summary about Dana\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="text",
            ttft_ms=18.4,
            input_tokens=1420,
            output_tokens=16,
            image_tokens=frame.tiles,
            cached_tokens=512,
            raw_text=txt,
        )
        for ch in txt:
            yield ch


class _InspectFakeWS:
    def __init__(self, holder: list[Session | None], *, deliver_hires: bool = True) -> None:
        self.messages: list[dict] = []
        self._holder = holder
        self._deliver_hires = deliver_hires

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        s = self._holder[0]
        if s is None:
            return
        if msg.get("type") == "frame.request" and self._deliver_hires:
            edge = int((msg.get("data") or {}).get("max_edge") or 2048)
            seq = s.ring.seq + 1
            w, h = edge, round(edge * 800 / 1280)
            img = _jpeg(w, h, color=(20, 120, 200))

            async def _push_hires():
                s.media(HEADER.pack(1, float(seq), seq) + img)
                await s.receive(
                    json.dumps(
                        {
                            "type": "media.frame.meta",
                            "id": f"m_{seq}",
                            "session": s.id,
                            "ts": float(seq),
                            "data": {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2},
                        }
                    )
                )

            asyncio.get_running_loop().create_task(_push_hires())
        elif msg.get("type") == "computer.commands":
            for item in (msg.get("data") or {}).get("cmds") or []:
                s.resolve(item["cmd_id"], {"ok": True})
                seq = s.ring.seq + 1
                img = _jpeg(1280, 800, color=(seq * 30 % 255, 80, 40))

                async def _push_after(seq=seq, img=img):
                    s.media(HEADER.pack(1, float(seq), seq) + img)
                    await s.receive(
                        json.dumps(
                            {
                                "type": "media.frame.meta",
                                "id": f"m_{seq}",
                                "session": s.id,
                                "ts": float(seq),
                                "data": {"seq": seq, "width": 1280, "height": 800, "display": 1, "scale": 2},
                            }
                        )
                    )

                asyncio.get_running_loop().create_task(_push_after())


def test_format_and_sanitize_enforce_strict_allowlist():
    line = format_agent_trace(
        ts="2026-12-25T06:35:12Z",
        agent="skydive",
        sid="a1b2c3d4",
        turn=2,
        step=5,
        idx=1,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        tier="inspect",
        inspect_src="model",
        hires="ok",
        src="2048x1280",
        sent="1792x1120",
        tiles=1960,
        verbs=["inspect", "click", "evil_verb_with_Dana"],
        ctrl="observe",
        rcpt=["click->dispatched_check_new_frame", "type->field_value_verified"],
        ttft_ms=19,
        dur_ms=420,
        in_tok=2400,
        out_tok=18,
    )
    assert len(line) <= MAX_LINE_LEN
    assert "Dana" not in line
    assert "verbs=inspect,click,other" in line
    assert "rcpt=dispatched,verified" in line
    assert sanitize_agent_trace_line(line) == line

    # Tampered/untrusted lines must be rejected by sanitize_agent_trace_line.
    rejected = [
        'agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step note="private text"',
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step unknown=123",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=https://evil.example/v1",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=/var/private/secret",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step model=sk-proj-1234567890abcdef",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step verbs=click,pay_dana",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step err=DanaPasswordRejected",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step turn=notanint",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive ev=step agent=skydive",
        "agent.trace ts=2026-12-25T06:35:12Z agent=skydive",
    ]
    for bad in rejected:
        assert sanitize_agent_trace_line(bad) is None, bad

    assert normalize_receipt("wait->waited(312ms,changed)") == "waited"
    assert normalize_receipt("click->skipped_roi_mutated(diff=18.4)") == "skipped_roi_mutated"
    assert normalize_receipt("load_history->recalled(7)") == "recalled"
    assert normalize_receipt("type->secret payload") == "other"


def test_qwen_direct_emits_per_step_inspect_and_2048_traces_without_private_text(capsys):
    secret_user_text = "把机密密码 S3cr3tPass99 填给张三"
    secret_typed = "MyBankPin8842"
    secret_label = "秘密按钮标签"

    async def _run():
        holder: list[Session | None] = [None]
        ws = _InspectFakeWS(holder, deliver_hires=True)
        cfg = Config(stt="none")
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capabilities.add("frame.inspect")
        s.capabilities.add("vision.tile_grid")

        adapter = _InspectStubAdapter(
            [
                "inspect\n",
                "click 500 500\n",
                f"type {secret_typed}\n",
                f"draw_box 100 100 50 50 {secret_label}\ndone 已帮张三完成机密提交\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=6,
            heartbeat_s=0.1,
        )
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2},
                }
            )
        )

        await agent._run_utterance(None, secret_user_text, text_input=True)
        await agent.close()

    asyncio.run(_run())
    err = capsys.readouterr().err
    trace_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ")]

    # Nothing private may appear anywhere in emitted traces.
    for forbidden in (secret_user_text, secret_typed, secret_label, "张三", "机密", "S3cr3tPass99"):
        assert forbidden not in err

    # Every trace line must pass strict validation.
    assert len(trace_lines) >= 6
    for ln in trace_lines:
        assert sanitize_agent_trace_line(ln) == ln, ln

    session_start = [ln for ln in trace_lines if "ev=session_start" in ln]
    step_lines = [ln for ln in trace_lines if "ev=step" in ln]
    turn_ends = [ln for ln in trace_lines if "ev=turn_end" in ln]
    session_ends = [ln for ln in trace_lines if "ev=session_end" in ln]

    assert len(session_start) == 1
    assert "caps=frame_inspect,tile_grid" in session_start[0]
    assert "model=raixis:qwen3.8-omni-flash-realtime" in session_start[0]

    assert len(step_lines) == 4
    # Step 1: cruise frame, model outputs inspect
    assert "tier=cruise" in step_lines[0]
    assert "inspect_src=none" in step_lines[0]
    assert "hires=none" in step_lines[0]
    assert "src=1280x800" in step_lines[0]
    assert "verbs=inspect" in step_lines[0]
    assert "ctrl=inspect" in step_lines[0]
    assert "rcpt=scheduled_inspect" in step_lines[0]

    # Step 2: inspect frame escalated by model with 2048px hi-res capture succeeded
    assert "tier=inspect" in step_lines[1]
    assert "inspect_src=model" in step_lines[1]
    assert "hires=ok" in step_lines[1]
    assert "src=2048x1280" in step_lines[1]
    assert "verbs=click" in step_lines[1]

    # Turn end and session end carry exact inspect/hires counters.
    assert len(turn_ends) == 1
    assert "cruise=3 inspect=1 model_inspect=1 auto_inspect=0 hires_ok=1 hires_miss=0" in turn_ends[0]
    assert len(session_ends) == 1
    assert "cruise=3 inspect=1 model_inspect=1 auto_inspect=0 hires_ok=1 hires_miss=0" in session_ends[0]


def test_qwen_direct_traces_hires_no_cap_when_client_lacks_frame_inspect(capsys):
    async def _run():
        holder: list[Session | None] = [None]
        ws = _InspectFakeWS(holder, deliver_hires=False)
        cfg = Config(stt="none")
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        # No "frame.inspect" capability advertised (e.g. Windows / multi-display).

        adapter = _InspectStubAdapter(["inspect\n", "done ok\n"])
        agent = QwenDirectLiveAgent(
            s,
            "raixis:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.1,
        )
        s.live = agent
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2},
                }
            )
        )

        await agent._run_utterance(None, "check small text", text_input=True)
        await agent.close()

    asyncio.run(_run())
    err = capsys.readouterr().err
    step_lines = [ln for ln in err.splitlines() if ln.startswith("agent.trace ") and "ev=step" in ln]
    assert len(step_lines) == 2
    assert "tier=inspect" in step_lines[1]
    assert "inspect_src=model" in step_lines[1]
    assert "hires=no_cap" in step_lines[1]
    assert "src=1280x800" in step_lines[1]


def test_windows_diagnostic_report_includes_sanitized_service_traces(monkeypatch, tmp_path):
    import importlib.util
    import sys
    import types

    # Stub Windows-only `native` module when running this test on macOS/Linux.
    fake_native = types.ModuleType("native")
    for fn in (
        "apps",
        "dismissible_dialog",
        "focus_bound_app",
        "prepare_bound_app",
        "screens",
        "u",
        "unhide_window",
        "windows",
    ):
        setattr(fake_native, fn, lambda *a, **kw: None)
    monkeypatch.setitem(sys.modules, "native", fake_native)

    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_win_bridge_test", bridge_path)
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, bridge)
    spec.loader.exec_module(bridge)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    log_dir = tmp_path / ".stardive" / "logs"
    log_dir.mkdir(parents=True)
    valid_trace = format_agent_trace(
        ts="2026-12-25T06:40:00Z",
        agent="skydive",
        sid="deadbeef",
        turn=1,
        step=2,
        idx=1,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        tier="inspect",
        inspect_src="model",
        hires="ok",
        src="2048x1280",
        sent="1792x1120",
        tiles=1960,
        verbs=["click"],
        ctrl="observe",
        rcpt=["dispatched"],
        ttft_ms=25,
        dur_ms=110,
    )
    secret = "sk-proj-" + "winsecret1234567890"
    (log_dir / "desktop-service.log").write_text(
        "\n".join(
            [
                "brain listening on ws://127.0.0.1:8765/v1/session",
                "private line with Dana and " + secret,
                valid_trace,
                'agent.trace ts=2026-12-25T06:40:01Z agent=skydive ev=step note="leaked"',
                f"ERROR provider refused key {secret}",
                "task 3 done: Paid Dana 999 dollars",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge, "_saved_secrets_for_redaction", lambda: [secret])

    res = bridge.build_diagnostic_report({"mode": "drive", "provider": "raixis", "scope": "screen"})
    report = res["report"]
    assert "StarDive Diagnostic Report (Windows)" in report
    assert "--- desktop-service.log: 4 lines kept, 2 left out ---" in report
    assert valid_trace in report
    assert "ERROR provider refused key [redacted]" in report
    assert "task 3 done" in report
    assert "Dana" not in report
    assert secret not in report
    assert "leaked" not in report


def test_filter_diagnostic_log_lines_keeps_valid_traces_and_drops_tampered():
    valid = format_agent_trace(
        ts="2026-12-25T06:45:00Z",
        agent="planner",
        task="7",
        turn=2,
        ev="step",
        mode="background",
        src="1280x800",
        zooms=1,
        verbs=["inspect", "click"],
        cmds=2,
        dur_ms=340,
    )
    kept, left = filter_diagnostic_log_lines(
        "\n".join(
            [
                valid,
                "agent.trace ts=2026-12-25T06:45:01Z agent=planner ev=step src=/var/private/a.png",
                "random unallowlisted debug line",
            ]
        ),
        secrets=["sk-test-secret-0001"],
        home="/var/private",
    )
    assert kept == [valid]
    assert left == 2


def test_planner_brain_emits_sanitized_per_turn_and_end_traces():
    from freefall.types import Frame
    from test_brain import DISPLAY, make

    traces: list[str] = []
    brain, _, _, _ = make(
        ["inspect 10 10 200 120\n", 'type "SecretPassword99"\ndone "Paid Dana 420"\n'],
        max_turns=4,
    )
    brain.ring.push(Frame(_jpeg(1280, 800), 1280, 800, brain.clock.now(), display=DISPLAY))
    brain.agent_trace_sink = traces.append
    brain._trace_task_id = "12"
    result = asyncio.run(brain.run("pay Dana 420 with SecretPassword99"))

    assert result.status == "done"
    assert len(traces) == 3  # turn 1 (inspect), turn 2 (type+done, zooms=1), turn_end
    for ln in traces:
        assert sanitize_agent_trace_line(ln) == ln, ln
        assert "Dana" not in ln
        assert "SecretPassword99" not in ln
    assert "agent=planner" in traces[0] and "task=12" in traces[0] and "turn=1" in traces[0]
    assert "verbs=inspect" in traces[0] and "zooms=0" in traces[0]
    assert "turn=2" in traces[1] and "zooms=1" in traces[1] and "done" in traces[1] and "type" in traces[1]
    assert "ev=turn_end" in traces[2] and "outcome=done" in traces[2] and "turns=2" in traces[2]


def test_agent_trace_preserves_ws_code_and_speaker_rejected_fields():
    err_line = format_agent_trace(
        ts="2026-12-26T05:00:00Z",
        agent="skydive",
        sid="abcd1234",
        turn=1,
        step=1,
        idx=0,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        ctrl="failed",
        rcpt=["error"],
        err="ConnectionClosedError",
        code=4400,
    )
    assert "err=ConnectionClosedError code=4400" in err_line
    assert sanitize_agent_trace_line(err_line) == err_line

    spk_line = format_agent_trace(
        ts="2026-12-26T05:00:01Z",
        agent="skydive",
        sid="abcd1234",
        ev="speaker_rejected",
        **{"in": "voice"},
        mode="drive",
        voiced_ms=600,
        speaker_reason="mismatch",
        speaker_similarity=0.25,
    )
    assert "ev=speaker_rejected" in spk_line
    assert "voiced_ms=600 speaker_reason=mismatch speaker_similarity=0.250" in spk_line
    assert sanitize_agent_trace_line(spk_line) == spk_line

    kept, left = filter_diagnostic_log_lines("\n".join([err_line, spk_line]))
    assert kept == [err_line, spk_line] and left == 0

    for bad in (
        "agent.trace ts=2026-12-26T05:00:00Z agent=skydive ev=step code=abc",
        "agent.trace ts=2026-12-26T05:00:00Z agent=skydive ev=speaker_rejected speaker_reason=secret",
        "agent.trace ts=2026-12-26T05:00:00Z agent=skydive ev=speaker_rejected speaker_similarity=1.500",
    ):
        assert sanitize_agent_trace_line(bad) is None, bad


def test_duplex_emits_sanitized_stderr_traces_for_speaker_rejected_and_live_4400(monkeypatch, capsys, caplog):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    from test_fastbrain_full_duplex_e2e import OTHER, OWNER, VOICE, _Peer, _Turn, live, make_lock

    async def run():
        # 1. Speaker rejection emits sanitized ev=speaker_rejected to stderr (brain.log) even without flywheel.
        bystander = OWNER * 0.25 + OTHER * (1 - 0.25**2) ** 0.5
        async with live(monkeypatch, [], make_lock(lambda _: bystander)) as (a, _c, mic, _d):
            assert a.flywheel is None
            await mic.say(None, 30)

        # 2. Live push_live_audio 4400 error emits sanitized ev=step err=ConnectionClosedError code=4400 to stderr.
        failed = asyncio.Event()

        class _FailAppendPeer(_Peer):
            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1].get("type") == "input_audio_buffer.append":
                    failed.set()
                    raise ConnectionClosedError(Close(4400, "private-secret-marker"), None, None)

        async with live(monkeypatch, [_FailAppendPeer([_Turn("done ok")])], make_lock(lambda _: OWNER)) as (
            a2,
            _c2,
            mic2,
            _d2,
        ):
            for _ in range(56):
                mic2.now += 0.02
                a2.feed_audio_packet(VOICE, round(mic2.now * 50), mic2.now)
                await asyncio.sleep(0.005)
            await a2.duplex.events.join()
            async with asyncio.timeout(3):
                await failed.wait()

    asyncio.run(run())
    err = capsys.readouterr().err
    traces = [ln for ln in err.splitlines() if ln.startswith("agent.trace ")]
    spk = [ln for ln in traces if "ev=speaker_rejected" in ln]
    ws4400 = [ln for ln in traces if "err=ConnectionClosedError" in ln and "code=4400" in ln]
    assert spk and "speaker_reason=mismatch" in spk[0] and "speaker_similarity=0.250" in spk[0]
    assert len(ws4400) == 1
    assert "private-secret-marker" not in caplog.text
    for ln in (*spk, *ws4400):
        assert sanitize_agent_trace_line(ln) == ln, ln
        assert "private-secret-marker" not in ln


def test_last_audio_append_failure_is_traced_without_another_packet(monkeypatch, capsys, caplog):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close
    from test_fastbrain_full_duplex_e2e import OWNER, _Peer, _Turn, live, make_lock

    async def run():
        attempted, release = asyncio.Event(), asyncio.Event()

        class PausedPeer(_Peer):
            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1].get("type") == "input_audio_buffer.append":
                    attempted.set()
                    await release.wait()
                    raise ConnectionClosedError(Close(4400, "synthetic-close-detail"), None, None)

        peer = PausedPeer([_Turn("done ok")])
        async with live(monkeypatch, [peer], make_lock(lambda _: OWNER)) as (agent, client, mic, _):
            async with asyncio.timeout(3):
                await mic.feed(56)
                await attempted.wait()
                turn = agent.duplex.transport._turn
                assert turn is not None and not turn.committing
                # Complete the failing write after all microphone events have
                # drained. No new packet or shutdown may be needed for a trace.
                release.set()
                await turn.task
                assert isinstance(turn.failure, ConnectionClosedError)
                first = capsys.readouterr().err
                traces = [ln for ln in first.splitlines() if ln.startswith("agent.trace ") and "code=4400" in ln]
                assert len(traces) == 1 and "err=ConnectionClosedError" in traces[0]
                assert sanitize_agent_trace_line(traces[0]) == traces[0]
                # A later send still consumes the failure, without double counting.
                await mic.feed(1)
                assert agent.stats["last_error"] == "ConnectionClosedError"
                assert not client.commands
        remaining = capsys.readouterr().err
        assert "code=4400" not in remaining
        assert "synthetic-close-detail" not in first + remaining + caplog.text
        assert caplog.text.count("code=4400") == 1

    asyncio.run(run())
