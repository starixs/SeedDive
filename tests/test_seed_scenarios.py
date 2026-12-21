"""Synthetic Seed-Realtime conversations. Run with pytest -s for the command/tool trace."""

import asyncio
import base64
import socket
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from test_seed_control import SEED_REALTIME, Peer, control, desktop, seed, until


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    original_connect = socket.socket.connect
    blocked = Mock(side_effect=AssertionError("Unexpected network connection"))

    def connect(sock, address):
        # Windows asyncio connects the two ends of its wakeup socket over loopback.
        if sys.platform == "win32" and isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return original_connect(sock, address)
        return blocked(address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
    request = AsyncMock(side_effect=AssertionError("Unexpected Jev request"))
    monkeypatch.setattr("freefall.decide.jev.JevDecider._request", request)
    yield
    blocked.assert_not_called()
    request.assert_not_awaited()


async def receipt(d, cid):
    result = await d.result(cid)
    print(cid, [c["line"] for c in d.commands], result)
    return result


def test_interruption_requires_new_picture_even_after_three_retries(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            await d.picture(2, "blue")
            d.call("before", "cua_run_code", view=2, code='cua.press("tab");')
            assert (await receipt(d, "before"))["ok"]
            d.peer.push(seed._ASR + "started")
            d.peer.push("response.canceled", response_id="old")
            d.peer.push(seed._ASR + "completed", transcript="找到了，继续")
            d.peer.push("response.created", response_id="next")
            click = "cua.click(100,200);"
            for cid in ("first", "second", "third"):
                d.call(cid, "cua_run_code", rid="next", view=2, code=click)
                result = await receipt(d, cid)
                assert not result["ok"] and result["error"] == "stale_view"
                assert [c["line"] for c in d.commands] == ["press tab"]
            flow = d.s.live.diagnostics()["flow"]
            assert any(e["event"] == "interrupted" for e in flow)
            assert [e["latest"] for e in flow if e["event"] == "stale"] == [None] * 3
            await d.picture(3, "yellow")
            d.call("fresh", "cua_run_code", rid="next", view=3, code=click)
            assert (await receipt(d, "fresh"))["ok"]
            assert [c["line"].split()[0] for c in d.commands] == ["press", "click"]

    asyncio.run(run())


def captions(d, role="agent"):
    return [v["text"] for k, v in d.messages if k == "live.transcript" and v["role"] == role]


@pytest.fixture
def rejected_batch(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.s.live.speak = True
            audio = AsyncMock(wraps=d.s.emit_media)
            monkeypatch.setattr(d.s, "emit_media", audio)
            d.ack = False
            d.call("send", "cua_run_code", view=1, code='cua.type("合成样本"); cua.press("enter");')
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "synthetic_input_error"})
            result = await receipt(d, "send")
            d.peer.push("response.created", response_id="after")
            d.peer.push("response.output_text.delta", response_id="after", delta="已发送")
            pcm = base64.b64encode(bytes(960)).decode()
            d.peer.push("response.output_audio.delta", response_id="after", delta=pcm)
            d.peer.push("response.done", response_id="after")
            await until(lambda: any(e["event"] == "turn_complete" for e in d.s.live.diagnostics()["flow"]))
            # The synthetic PCM marks this reply only; its bytes carry no speech.
            sizes = [len(c.args[1]) for c in audio.await_args_list if c.args[0] == 3]
            return result, d.commands, captions(d), sizes

    return asyncio.run(run())


def test_client_rejection_stops_enter_and_reaches_model(rejected_batch):
    result, commands, _, _ = rejected_batch
    assert not result["ok"] and "synthetic_input_error" in result["error"]
    assert [c["line"].split()[0] for c in commands] == ["type"]


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Failed send still relays model success output")
@pytest.mark.parametrize("channel", ["caption", "audio"])
def test_failed_send_does_not_announce_success(rejected_batch, channel):
    _, _, text, audio_sizes = rejected_batch
    if channel == "caption":
        assert not any("已发送" in caption for caption in text)
    else:
        assert not audio_sizes


@pytest.mark.parametrize(
    "titles, outcome",
    [
        (["林小明", "林小满"], "click"),
        (["林小满 · 设计部"], "miss"),
        (["林小满", "陈小满"], "clarify"),
    ],
)
def test_contact_never_falls_back_to_first_visual_hit(monkeypatch, titles, outcome):
    async def run():
        caps = {"seed.direct", "seed.jev", "ax.query"}
        async with desktop(monkeypatch, "drive", capabilities=caps) as d:
            rows = [dict(role="AXRow", title=t, x=10, y=30 + 20 * i, w=40, h=10) for i, t in enumerate(titles)]
            resolver = d.s.live.resolver
            resolver.ax_query = AsyncMock(return_value=rows)
            resolver.grounder.locate = AsyncMock(return_value=(30, 35))
            d.call("contact", "cua_run_code", view=1, code='cua.click("联系人:小满");')
            result = await receipt(d, "contact")
            assert result["ok"] == (outcome == "click")
            assert bool(result.get("clarify")) == (outcome == "clarify")
            assert [c["line"] for c in d.commands] == (["click 30 55"] if outcome == "click" else [])
            resolver.grounder.locate.assert_not_awaited()
            choices = [e for e in d.s.live.diagnostics()["flow"] if e["event"] == "lookup"]
            assert len(choices) == 1 and choices[0]["rows"] == len(titles)
            assert choices[0]["decision"] == {"click": "ax", "miss": "contact_miss", "clarify": "ambiguous"}[outcome]

    asyncio.run(run())


@pytest.mark.parametrize("started_before", [True, False])
def test_only_speech_started_after_takeover_can_resume(monkeypatch, started_before):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            await until(lambda: d.s.live.backend.response_id == "old")
            if started_before:
                d.peer.push(seed._ASR + "started")
                d.peer.push(seed._ASR + "delta", delta="好")
                await until(lambda: "好" in captions(d, "user"))
            await d.s.live.takeover()
            if not started_before:
                d.peer.push(seed._ASR + "started")
            d.peer.push(seed._ASR + "completed", transcript="好了")
            d.peer.push("response.created", response_id="second")
            d.peer.push("response.output_text.delta", response_id="second", delta="继续测试")
            d.peer.push(seed._ASR + "delta", delta="下一句")
            await until(lambda: "下一句" in captions(d, "user"))
            assert ("继续测试" in captions(d)) == (not started_before)
            flow = d.s.live.diagnostics()["flow"]
            assert [e["waiting"] for e in flow if e["event"] == "speech_completed"] == [False, started_before]
            assert len(d.sent("session.create")) == 1

    asyncio.run(run())


def test_reopening_voice_does_not_replay_previous_conversation(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.peer.push("response.output_text.delta", response_id="old", delta="合成联系人甲")
            d.peer.push("response.done", response_id="old")
            await until(
                lambda: any(
                    k == "live.transcript" and v["final"] and v["text"] == "合成联系人甲" for k, v in d.messages
                )
            )
            handshake = d.sent("session.create")
            d.peer.push("session.closed")
            await d.s.live_stop()
            assert d.peer.closed
            d.peer = Peer()
            monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
            d.peer.push("session.created")
            await d.s.receive(control("live.start", provider=SEED_REALTIME))
            assert len(handshake) == 1 and d.sent("session.create") == handshake
            assert not d.sent("conversation.item.create")
            assert "合成联系人甲" not in str(d.peer.sent)

    asyncio.run(run())
