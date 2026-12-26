"""Windows resident WS. Exercise the real session request/resolve and command sink."""

import asyncio
import json

import pytest

from freefall.config import Config
from freefall.server.session import HEADER, Session
from test_protocol_spec import DEFS, FakeWS, client_says, errors, jpeg


@pytest.mark.parametrize("decision", ["approve", "cancel", "timeout", "scope", "invalid", "empty", "paused", "refresh"])
def test_windows_local_review_waits_for_one_card(decision, monkeypatch):
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "windows")

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake"), ws)
        s.owner = True
        s.owner_proof = "1" * 64
        create = DEFS["SessionCreate"]["examples"][0] | {
            "platform": "windows",
            "capabilities": ["input.local_confirm", "draw"],
            "capture": "screen",
            "mode": "drive",
            "modes": ["drive"],
        }
        create.pop("target_app", None)
        sent = []
        await s.create(create)
        assert s.desktop is None and not s.direct_live_client
        s.media(HEADER.pack(1, 0.5, 17) + jpeg())
        await client_says(
            s, "media.frame.meta", sent, seq=17, width=128, height=96, display=1, scale=2.0, changed_rect=[]
        )
        token = "a" * 64
        summary = "高风险操作，请确认"
        commands = []
        cards = []

        async def dispatch():
            return await s.call("act", lines=["click 12 10"])

        work = asyncio.create_task(dispatch())
        try:
            async with asyncio.timeout(6):
                while not work.done():
                    get = asyncio.create_task(ws.queue.get())
                    await asyncio.wait((get, work), return_when=asyncio.FIRST_COMPLETED)
                    if not get.done():
                        get.cancel()
                        break
                    ev = get.result()
                    data = ev["data"]
                    if ev["type"] == "computer.commands":
                        assert not errors(ev)
                        (item,) = data["cmds"]
                        commands.append(item)
                        result = dict(cmd_id=item["cmd_id"], at=0.51, ok=True, observed={"via": "hid-events"})
                        if len(commands) == 1:
                            assert item["confirm_handoff"] and "confirm_token" not in item
                            obs = {"via": "none", "posted": "0", "confirm_token": token, "confirm_summary": summary}
                            if decision == "invalid":
                                obs["posted"] = "1"
                            if decision == "empty":
                                obs["confirm_summary"] = "   "
                            result.update(ok=False, error="local_ax_guard_confirm", observed=obs)
                        else:
                            assert len(commands) == 2 and decision in ("approve", "refresh")
                            assert item["confirm_token"] == token and "confirm_handoff" not in item
                            assert item["line"] == commands[0]["line"]
                            if decision == "refresh":
                                assert item["frame_seq"] == 18
                        await client_says(s, "computer.command.results", sent, results=[result])
                    elif ev["type"] == "confirm.request":
                        assert not errors(ev)
                        cards.append(data)
                        assert s.status == "Waiting for you" and not work.done()
                        assert token not in json.dumps(data) and data["summary"] == summary
                        key = data["confirm_id"]
                        assert key == "local-" + commands[0]["cmd_id"]
                        await client_says(s, "confirm.reply", sent, confirm_id="unrelated", approved=True)
                        assert not s.pending[key].done()
                        if decision == "scope":
                            s.target_app = "changed"
                        if decision in ("paused", "refresh"):
                            if decision == "paused":
                                s.note_frames_held("synthetic pause")
                                s.note_frames_held(None)
                            # Same pixels and geometry can be shared again after a pause.
                            s.media(HEADER.pack(1, 0.6, 18) + jpeg())
                            await client_says(
                                s,
                                "media.frame.meta",
                                sent,
                                seq=18,
                                width=128,
                                height=96,
                                display=1,
                                scale=2.0,
                                changed_rect=[],
                            )
                            assert s.frame_hold(s.ring.newest()) is None
                        if decision == "timeout":
                            s.resolve(key, None)
                        else:
                            await client_says(s, "confirm.reply", sent, confirm_id=key, approved=decision != "cancel")
                        await client_says(s, "confirm.reply", sent, confirm_id=key, approved=True)
                await work
            assert len(cards) == int(decision not in ("invalid", "empty"))
            assert len(commands) == (2 if decision in ("approve", "refresh") else 1)
        finally:
            work.cancel()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("phrase", ["确认", "取消", "不确认"])
def test_local_voice_never_approves_on_server(phrase):
    from freefall.skydive.adapters import qwen_realtime
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_direct_session import _pcm24k_tone
    from test_qwen_live_control import Client, speech_gate

    async def run():
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=qwen_realtime.QwenRealtimeAdapter("offline"), stream_audio_live=True
        )
        agent.duplex.gate = speech_gate()

        async def transcribe(pcm, **kwargs):
            assert pcm
            return phrase

        agent.duplex.transcribe = transcribe
        key = "local-c1"
        s.pending[key] = asyncio.get_running_loop().create_future()
        await agent.start()
        try:
            client.frame(1)
            agent.feed_audio(_pcm24k_tone(600), seq=60)
            await agent.duplex.events.join()
            agent.flush_audio()
            await agent.duplex.events.join()
            assert not s.pending[key].done()
            assert client.answers == ([] if phrase == "不确认" else [phrase])
            assert not client.commands
        finally:
            s.pending.pop(key, None)
            await agent.close()

    asyncio.run(run())
