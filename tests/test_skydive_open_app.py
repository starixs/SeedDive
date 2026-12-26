"""Synthetic voice and both wire boundaries, with no desktop or model connection."""

import asyncio
import json

import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER
from freefall.skydive.dsl import parse_dsl_line
from test_qwen_direct_session import _jpeg, _pcm24k_tone
from test_skydive_private_replay import isolate_replays as isolate_replays
from test_skydive_private_replay import setup


def test_application_name_only():
    for bad in (
        "打开 Quartz Finch",
        "please open Quartz Finch",
        "Open the window",
        "open",
        "open ~/Library",
        "open /tmp",
        "open https://example.org",
        "open example.org",
        "open file:foo",
        "open Downloads",
        'open "Downloads "',
        "open Desktop.exe",
        "open home folder",
        "open foo.sh",
        "open foo.bar.exe",
        "open .exe",
        r"open C:\Windows\cmd.exe",
        r"open \\attacker\share\evil.exe",
        "open $(id)",
        'open "X"; echo Y',
        "open ..",
    ):
        assert parse_dsl_line(bad) is None
    assert parse_dsl_line('open "Quartz Finch"') is not None
    assert parse_dsl_line("open Quartz Finch").args == {"text": "Quartz Finch"}
    assert parse_dsl_line("open chrome.exe").args == {"text": "chrome"}
    assert parse_dsl_line('open "msedge.exe"').args == {"text": "msedge"}
    assert parse_dsl_line("1. open Quartz Finch").args == {"text": "Quartz Finch"}
    assert parse_dsl_line("`open Quartz Finch`").args == {"text": "Quartz Finch"}
    assert parse_dsl_line('Open "Quartz Finch"').args == {"text": "Quartz Finch"}


@pytest.mark.parametrize(
    "case",
    [
        "drive",
        "background",
        "private",
        "local",
        "windows",
        "linux",
        "unknown",
        "bypass",
        "wrong_front",
        "correct",
        "retry",
        "missing",
        "folder",
        "frozen",
        "takeover",
        "invalid",
        "late",
        "lost",
        "repeat",
    ],
)
def test_open_wire(case, monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        s.platform = case if case in ("windows", "linux") else "macos"
        if case == "drive":
            s.platform, s.live_mac_client = None, True
        if case == "unknown":
            s.platform = None
        if case == "background":
            s.mode = case
            s.modes.add(case)
        if case == "private":
            s.capture_mode, s.target_app = "app", "org.test.Other"
        if case == "local":
            s.local = True
        peer.answers = iter(["open Quartz Finch\nclick 900 900\ndone stale", "click 500 500", "done checked"])
        if case == "invalid":
            peer.answers = iter(["open ~/Library\nclick 900 900"])
        if case == "repeat":
            peer.answers = iter(["open Quartz Finch", "open QUARTZ FINCH"])
        if case == "lost":
            deliver = peer.send

            async def switch_focus(raw):
                if commands and json.loads(raw)["type"] == "response.create":
                    await s.receive(
                        json.dumps({"type": "client.state", "data": {"frontmost_bundle": "org.test.Other"}})
                    )
                await deliver(raw)

            monkeypatch.setattr(peer, "send", switch_focus)
        commands = []
        sent = asyncio.Event()
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            assert item["frame_seq"] == len(commands) + 1
            commands.append(item["line"])
            sent.set()
            if case == "takeover":
                return
            observed = {"open": "app"} if len(commands) == 1 else {}
            if observed and case != "background":
                observed.update(opened_bundle="org.test.Finch", opened_app="Quartz Finch")
            if case == "correct" and len(commands) == 2:
                observed.update(open="app", opened_bundle="org.test.Other", opened_app="Other")
            if case == "folder":
                observed["open"] = "folder"
            if case == "missing":
                observed.clear()
            result = dict(cmd_id=item["cmd_id"], ok=True, observed=observed)
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            bundle = "org.test.Other" if case in ("wrong_front", "background", "correct", "retry") else "org.test.Finch"
            if case == "late" and len(commands) == 1:

                async def later():
                    frame(2)
                    await asyncio.sleep(0)
                    await s.receive(json.dumps({"type": "client.state", "data": {"frontmost_bundle": bundle}}))

                asyncio.create_task(later())
                return
            await s.receive(
                json.dumps(
                    {"type": "client.state", "data": {"frontmost_bundle": bundle, "frontmost_app": "Quartz Finch"}}
                )
            )
            if case != "frozen":
                asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.1, bypass_gate=case == "bypass")
        await agent.start()
        try:
            # The first request, not start(), sends session.update.
            assert not peer.sent
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                if case == "takeover":
                    await sent.wait()
                    await s.receive(
                        json.dumps(
                            {"type": "computer.input.nack", "data": {"scope": "user-input", "cmd_ids": [s.cmd_id]}}
                        )
                    )
                await asyncio.gather(agent.turn, return_exceptions=case == "takeover")
            instructions = peer.sent[0]["session"]["instructions"]
            allowed = case in (
                "drive",
                "background",
                "wrong_front",
                "correct",
                "retry",
                "missing",
                "folder",
                "frozen",
                "takeover",
                "invalid",
                "late",
                "lost",
                "repeat",
            )
            assert ("- open " in instructions) == allowed
            if allowed:
                assert "单独输出" in instructions and "不要重试" in instructions
            assert any(m["type"] == "input_audio_buffer.append" for m in peer.sent)
            expected = ['open "Quartz Finch"'] if allowed and case != "invalid" else []
            if case in ("drive", "background", "late"):
                expected.append("click 320 200")
            assert commands == expected
            assert not s.pending and not s.acting
            if case in ("wrong_front", "missing", "folder", "frozen", "correct", "retry"):
                assert agent.stats["last_error"] == "effect_unknown"
                assert sum(m["type"] == "response.create" for m in peer.sent) == 1
            if case in ("correct", "retry"):
                peer.answers = iter(["open Other" if case == "correct" else "open QUARTZ FINCH", "done checked"])
                await agent._run_utterance(_pcm24k_tone(), interrupted=True)
                expected.append('open "Other"' if case == "correct" else 'open "QUARTZ FINCH"')
                if case == "retry":
                    assert agent.stats["last_error"] == "effect_unknown"
                assert commands == expected
                assert sum(m["type"] == "response.create" for m in peer.sent) == (3 if case == "correct" else 2)
        finally:
            await agent.close()

    asyncio.run(run())


def _input_hints(peer):
    return [
        part.get("text", "")
        for ev in peer.sent
        if ev.get("type") == "conversation.item.create"
        for part in ev.get("item", {}).get("content", [])
        if part.get("type") == "input_text"
    ]


@pytest.mark.parametrize(
    "case",
    [
        "drive_ok",
        "phase2",
        "quiet",
        "quiet_background",
        "quiet_lost_proof",
        "quiet_too_early",
        "quiet_reverted",
        "quiet_held",
        "quiet_no_clock",
        "lost",
        "wrong_front",
        "frozen",
        "not_found_fallback",
        "background_denied",
        "private_denied",
        "non_desktop_denied",
    ],
)
def test_windows_desktop_open_wire(case, monkeypatch):
    from unittest.mock import Mock

    import brain_host
    from freefall.server import windows_click, windows_ui

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        quiet = case.startswith("quiet")
        s.desktop = None if quiet or case in ("non_desktop_denied", "phase2") else windows_ui
        if case != "non_desktop_denied":
            s.capabilities.add("input.open_app")
        s.capabilities.add("ax.query")
        monkeypatch.setattr(windows_ui, "send", Mock())
        fg_state = [(100, 4242, 0, 0, 640, 400)]
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: fg_state[0])
        if case == "background_denied":
            s.mode = "background"
            s.modes.add("background")
        if case == "private_denied":
            s.capture_mode, s.target_app = "app", "Other.exe"

        if case == "not_found_fallback":
            peer.answers = iter(["open Douyin", "click 500 500", "done fallback"])
        else:
            peer.answers = iter(["open Quartz Finch\nclick 900 900\ndone stale", "click 500 500", "done checked"])

        if case == "lost":
            deliver = peer.send

            async def switch_focus(raw):
                if commands and json.loads(raw)["type"] == "response.create":
                    fg_state[0] = (200, 9999, 0, 0, 640, 400)
                await deliver(raw)

            monkeypatch.setattr(peer, "send", switch_focus)

        commands = []
        receipts, probes = [], []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query":
                probes.append(msg["data"]["open_cmd_id"])
                if case == "quiet_lost_proof":
                    # The window query is outstanding while a newer JPEG still lacks capture metadata.
                    frame(3)
                state = "background" if case in ("wrong_front", "quiet_background") else "foreground"
                await s.receive(
                    json.dumps(
                        {
                            "type": "ax.result",
                            "data": {"query_id": msg["data"]["query_id"], "open_state": state},
                        }
                    )
                )
                return
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            if case == "not_found_fallback" and len(commands) == 1:
                result = dict(cmd_id=item["cmd_id"], ok=False, error="open_not_found")
                await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
                return
            observed = (
                {"via": "windows-app", "open": "app", "opened_app": "Quartz Finch"}
                if item["line"].startswith("open ")
                else {"via": "hid-events"}
            )
            result = dict(cmd_id=item["cmd_id"], ok=True, observed=observed)
            if quiet and len(commands) == 1:
                receipts.append(item["cmd_id"])
                result["at"] = 1.5
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            if quiet and len(commands) == 1:
                # The requested window can already be in front. The heartbeat has new timing but identical pixels.
                s.media(HEADER.pack(1, 2.0, 2) + _jpeg(640, 400, (30, 0, 0)))
                meta = dict(seq=2, width=640, height=400, display=1, scale=1)
                if case != "quiet_no_clock":
                    meta["captured"] = 1.5 if case == "quiet_too_early" else 1.8
                await s.receive(json.dumps({"type": "media.frame.meta", "ts": 2.0, "data": meta}))
                if case == "quiet_held":
                    s.note_frames_held("screen_paused")
                if case == "quiet_reverted":
                    for i, color in [(3, 90), (4, 30)]:
                        s.media(HEADER.pack(1, float(i), i) + _jpeg(640, 400, (color, 0, 0)))
                        s.ring.newest().meta.update(meta_received=True, captured=float(i))
                return
            if case != "frozen":
                asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            # The first request, not start(), sends session.update.
            assert not peer.sent
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            instructions = peer.sent[0]["session"]["instructions"]
            allowed = case not in ("background_denied", "private_denied", "non_desktop_denied")
            assert ("- open " in instructions) == allowed
            if quiet:
                assert len(receipts) == 1
                if case in ("quiet", "quiet_background", "quiet_lost_proof"):
                    assert probes and set(probes) == set(receipts)
                else:
                    assert probes == []
            if not allowed:
                assert commands == []
            elif case in ("drive_ok", "phase2", "quiet"):
                assert commands == ['open "Quartz Finch"', "click 320 200"]
            elif case == "not_found_fallback":
                assert any("准确显示名称" in hint for hint in _input_hints(peer))
                assert commands == ['open "Douyin"', "click 320 200"]
                assert agent.stats["last_error"] == ""
            elif case == "lost":
                assert commands == ['open "Quartz Finch"']
            else:
                assert commands == ['open "Quartz Finch"']
                assert agent.stats["last_error"] == "effect_unknown"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome",
    ["foreground", "lost", "background", "frozen", "older", "no_capture", "no_query", "interrupted", "readonly"],
)
@pytest.mark.parametrize("text_input", [False, True])
def test_windows_fast_lane_open_needs_fresh_foreground(monkeypatch, outcome, text_input):
    from unittest.mock import AsyncMock, Mock

    from freefall.server import windows_click

    async def run():
        s, _, peer = setup(monkeypatch)
        s.platform = "windows"
        s.capabilities.update({"input.open_app", "ax.query"})
        if outcome == "no_query":
            s.capabilities.remove("ax.query")
        assert s.desktop is None
        foreground = [(100, 4242, 0, 0, 640, 400)]
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: foreground[0])
        agent = QwenDirectLiveAgent(s, heartbeat_s=0.25)
        recorded, reads, query_labels = [], [], []
        feedback_labels = []
        reply = agent._emit_reply

        async def send_reply(*args, **kwargs):
            feedback_labels.append(s.status)
            await reply(*args, **kwargs)

        monkeypatch.setattr(agent, "_emit_reply", send_reply)
        retire = AsyncMock()
        remember = Mock()
        monkeypatch.setattr(agent, "_retire_prestreamed_audio", retire)
        monkeypatch.setattr(agent.context, "remember_action", remember)

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (20, 40, 60)))
            s.ring.newest().meta.update(meta_received=True, captured=float(seq))

        async def execute(lines, *, step):
            recorded.extend(lines)
            step.sent = True
            observed = {"open": "app", "via": "windows-app", "opened_app": "飞书"}
            step.record_command(None, {"cmd_id": "c1", "ok": True, "observed": observed})
            step.acknowledged_at, step.client_at, step.error = s.clock.now(), 2.0, ""
            if outcome != "frozen":
                frame(2 if outcome == "older" else 3)
                if outcome == "no_capture":
                    s.ring.newest().meta.pop("captured")
            return ["ok"]

        async def read(key, kind, timeout, **data):
            query_labels.append(s.status)
            reads.append((kind, data.get("open_cmd_id")))
            if outcome == "interrupted":
                agent._cancel_event.set()
            return {"open_state": {"lost": "unknown", "background": "background"}.get(outcome, "foreground")}

        monkeypatch.setattr(s, "live_act", execute)
        monkeypatch.setattr(s, "request", read)
        try:
            frame(1)
            readonly = outcome == "readonly"
            handled = await agent._try_local_fast_lane(
                "请打开飞书。", prestreamed_audio=not text_input, readonly=readonly, text_input=text_input
            )
            assert handled is not readonly
            assert recorded == ([] if readonly else ['open "飞书"'])
            assert retire.await_count == int(not readonly and not text_input)
            assert not peer.sent
            unverified = ("readonly", "frozen", "older", "no_query", "no_capture")
            queries = 0 if outcome in unverified else 2 if outcome == "background" else 1
            assert reads == [("ax.query", "c1")] * queries
            if text_input and not readonly:
                assert query_labels == ["Working"] * queries
                if outcome not in ("foreground", "interrupted"):
                    assert feedback_labels == ["Working"]
                assert s.status == "Listening"
            if outcome == "foreground":
                remember.assert_called_once_with('open "飞书"', "ok")
                assert agent._target_valid()
                foreground[0] = (200, 999, 0, 0, 640, 400)
                assert not agent._target_valid()
            else:
                remember.assert_not_called()
                assert not agent.stats["local_fast_lane_hits"]
                if not readonly:
                    assert 'open "飞书"' in agent._unknown_lines
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_invalid_open_recovers_and_marks_acting_transcript(monkeypatch):
    import brain_host
    from freefall.server import windows_click, windows_ui

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = windows_ui
        s.capabilities.update({"ax.query", "input.open_app"})
        sent_ui = []
        monkeypatch.setattr(windows_ui, "send", lambda event, **data: sent_ui.append((event, data)))
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 4242, 0, 0, 640, 400))
        peer.answers = iter(["open https://example.org\nclick 900 900", "open Microsoft Edge", "done 已打开浏览器"])

        commands = []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query":
                await s.receive(
                    json.dumps(
                        {
                            "type": "ax.result",
                            "data": {"query_id": msg["data"]["query_id"], "open_state": "foreground"},
                        }
                    )
                )
                return
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(
                cmd_id=item["cmd_id"],
                ok=True,
                observed={"via": "windows-app", "open": "app", "opened_app": "Microsoft Edge"},
            )
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            asyncio.get_running_loop().call_soon(frame, len(commands) + 1)

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            # Invalid URL and trailing click never ran. Recover with an installed display name.
            assert commands == ['open "Microsoft Edge"']
            instructions = peer.sent[0]["session"]["instructions"]
            assert "open 浏览器" not in instructions and "准确显示名称" in instructions
            assert any("准确显示名称" in hint for hint in _input_hints(peer))
            transcripts = [
                m["data"] for m in app.messages if m.get("type") == "live.transcript" and m["data"]["role"] == "user"
            ]
            assert transcripts == []
            assert any(
                m.get("type") == "live.activity" and m["data"] == {"who": "user", "active": False} for m in app.messages
            )
            assert ("status", {"label": "Listening"}) in sent_ui
        finally:
            await agent.close()

    asyncio.run(run())


def test_spectral_vad_caps_continuous_speech():
    import struct
    from freefall.skydive.audio import CHUNK_BYTES, SpectralSileroVAD

    vad = SpectralSileroVAD(max_speech_ms=200)
    # 500 Hz tone chunk: passes spectral speech band & ZCR checks with high RMS.
    import math

    samples = [int(4000 * math.sin(2 * math.pi * 500 * i / 16000)) for i in range(CHUNK_BYTES // 2)]
    chunk = struct.pack(f"<{len(samples)}h", *samples)
    utt = None
    for _ in range(25):
        utt = vad.feed(chunk)
        if utt is not None:
            break
    assert utt is not None
    assert utt.duration_ms >= 200


def test_windows_open_needs_location_preserved_and_recovers(monkeypatch):
    import brain_host
    from freefall.live.seed_trace import error_code
    from freefall.server import windows_click, windows_ui

    assert error_code("open_needs_location") == "open_needs_location"
    assert error_code("ambiguous_app") == "ambiguous_app"
    assert error_code("unsupported_app") == "unsupported_app"

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = windows_ui
        s.capabilities.update({"ax.query", "input.open_app"})
        monkeypatch.setattr(windows_ui, "send", lambda event, **data: None)
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 4242, 0, 0, 640, 400))
        peer.answers = iter(["open Microsoft Edge", "done 已切到任务栏图标打开。"])
        commands: list[str] = []
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw: str):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(cmd_id=item["cmd_id"], ok=False, error="open_needs_location")
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))

        monkeypatch.setattr(app, "send", send)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            assert commands == ['open "Microsoft Edge"']
            assert agent.stats["last_error"] == ""
            assert any("任务栏或托盘" in t for t in _input_hints(peer))
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已切到任务栏图标打开。"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_roi_mutation_reobserves_then_dispatches_once(monkeypatch):
    import brain_host
    from freefall.server import windows_click, windows_ui

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = windows_ui
        s.capabilities.add("ax.query")
        monkeypatch.setattr(windows_ui, "send", lambda event, **data: None)
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 4242, 0, 0, 640, 400))
        peer.answers = iter(["click 500 500", "click 500 500", "done 已点击目标。"])
        commands: list[str] = []
        original = app.send

        def frame(seq, color):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, color))

        step_calls = 0
        orig_stream = QwenDirectLiveAgent._dispatch_dsl

        async def send(raw: str):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            (item,) = msg["data"]["cmds"]
            commands.append(item["line"])
            result = dict(cmd_id=item["cmd_id"], ok=True, observed={"via": "hid-events"})
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            asyncio.get_running_loop().call_soon(frame, 3, (10, 200, 10))

        # Push a mutated newer frame right before the first click dispatch to trigger ROI guard.
        async def wrapped_dispatch(self, cmd, raw_frame, frame_ts, **kw):
            nonlocal step_calls
            if cmd.verb == "click":
                step_calls += 1
                if step_calls == 1:
                    frame(2, (240, 240, 240))
            return await orig_stream(self, cmd, raw_frame, frame_ts, **kw)

        monkeypatch.setattr(app, "send", send)
        monkeypatch.setattr(QwenDirectLiveAgent, "_dispatch_dsl", wrapped_dispatch)
        agent = s.live = QwenDirectLiveAgent(s, heartbeat_s=0.15)
        await agent.start()
        try:
            frame(1, (20, 20, 20))
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            assert agent.stats["roi_blocks"] == 1
            assert commands == ["click 320 200"]
            assert step_calls == 2
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已点击目标。"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("clear", ["memory", "permission", "neither"])
def test_windows_fast_lane_finishes_under_the_original_turn(monkeypatch, clear):
    from unittest.mock import Mock

    async def run():
        s, _, peer = setup(monkeypatch)
        s.platform = "windows"
        s.capabilities.update({"input.open_app", "ax.query"})
        s.media(HEADER.pack(1, 1.0, 1) + _jpeg(640, 400, (20, 40, 60)))
        s.ring.newest().meta.update(meta_received=True, captured=1.0)
        agent = QwenDirectLiveAgent(s)
        remember = Mock()
        monkeypatch.setattr(agent.context, "remember_action", remember)
        sent = []

        async def dispatch(lines, *, step):
            sent.extend(lines)
            step.sent = True
            if clear == "memory":
                step.acknowledged_at, step.client_at, step.error = s.clock.now(), 1.0, ""
                agent.context.revoke_all(writer_active=True)
                return ["ok"]
            step.error = "local_ax_guard_confirm"
            step.confirm_pending = ("one", "确认这一步")
            if clear == "permission":
                s._frame_generation += 1
            return ["denied"]

        monkeypatch.setattr(s, "live_act", dispatch)
        try:
            assert await agent._try_local_fast_lane("往下滑", text_input=True)
            assert len(sent) == 1 and not peer.sent
            assert (agent._pending_confirm is not None) == (clear == "neither")
            remember.assert_not_called()
            assert s.status == "Listening"
        finally:
            await agent.close()

    asyncio.run(run())
