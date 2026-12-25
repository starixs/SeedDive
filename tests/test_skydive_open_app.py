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
        "guide",
        "dry-run",
        "private",
        "no_consent",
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
        "revoked",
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
        if case in ("background", "guide", "dry-run"):
            s.mode = case
            s.modes.add(case)
        if case == "private":
            s.capture_mode, s.target_app = "app", "org.test.Other"
        if case == "no_consent":
            s.consent = False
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
            if case == "revoked":
                assert "- open " in agent.context.system_prompt
            frame(1)
            if case == "revoked":
                s.consent = False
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
                if case == "correct":
                    expected.append('open "Other"')
                assert commands == expected
                assert sum(m["type"] == "response.create" for m in peer.sent) == (3 if case == "correct" else 2)
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "drive_ok",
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
        s.desktop = None if case == "non_desktop_denied" else windows_ui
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
        original = app.send

        def frame(seq):
            s.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 30, 0, 0)))

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query":
                state = "background" if case == "wrong_front" else "foreground"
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
            await s.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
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
            if not allowed:
                assert commands == []
            elif case == "drive_ok":
                assert commands == ['open "Quartz Finch"', "click 320 200"]
            elif case == "not_found_fallback":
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


def test_windows_invalid_open_recovers_and_marks_acting_transcript(monkeypatch):
    import brain_host
    from freefall.server import windows_click, windows_ui

    async def run():
        s, app, peer = setup(monkeypatch)
        brain_host.as_brain_host(monkeypatch, "windows")
        s.platform = "windows"
        s.desktop = windows_ui
        s.capabilities.add("ax.query")
        sent_ui = []
        monkeypatch.setattr(windows_ui, "send", lambda event, **data: sent_ui.append((event, data)))
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 4242, 0, 0, 640, 400))
        peer.answers = iter(["open https://example.org\nclick 900 900", "open 浏览器", "done 已打开浏览器"])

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
                observed={"via": "windows-app", "open": "app", "opened_app": "浏览器"},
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
            # Invalid URL open never dispatched trailing click, then recovered to `open "浏览器"`.
            assert commands == ['open "浏览器"']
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
        s.capabilities.add("ax.query")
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
            sent_texts = [
                part.get("text", "")
                for ev in peer.sent
                if ev.get("type") == "conversation.item.create"
                for part in ev.get("item", {}).get("content", [])
                if part.get("type") == "input_text"
            ]
            assert any("任务栏或托盘" in t for t in sent_texts)
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已切到任务栏图标打开。"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_roi_mutation_reobserves_and_resets_counter_after_success(monkeypatch):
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
            assert agent._stale_observe_count == 0
            replies = [
                m["data"]["text"]
                for m in app.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert replies == ["已点击目标。"]
        finally:
            await agent.close()

    asyncio.run(run())
