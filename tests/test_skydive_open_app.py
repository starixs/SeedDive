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
        "open",
        "open ~/Library",
        "open /tmp",
        "open https://example.org",
        "open example.org",
        "open file:foo",
        "open Downloads",
        'open "Downloads "',
        "open home folder",
        "open foo.sh",
        "open $(id)",
        'open "X"; echo Y',
        "open ..",
    ):
        assert parse_dsl_line(bad) is None
    assert parse_dsl_line('open "Quartz Finch"') is not None
    assert parse_dsl_line("open Quartz Finch").args == {"text": "Quartz Finch"}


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
                "revoked",
                "invalid",
                "late",
                "lost",
                "repeat",
            )
            assert ("- open " in instructions) == allowed
            if allowed:
                assert "单独输出" in instructions and "不要重试" in instructions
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
            assert any(m["type"] == "input_audio_buffer.append" for m in peer.sent)
            expected = ['open "Quartz Finch"'] if allowed and case not in ("revoked", "invalid") else []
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
            instructions = peer.sent[0]["session"]["instructions"]
            allowed = case not in ("background_denied", "private_denied", "non_desktop_denied")
            assert ("- open " in instructions) == allowed
            frame(1)
            async with asyncio.timeout(3):
                agent._queue.put_nowait(("utterance", (_pcm24k_tone(), False)))
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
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
