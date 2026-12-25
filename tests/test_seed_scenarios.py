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


def voice(d, monkeypatch):
    d.s.live.speak = True
    audio = AsyncMock(wraps=d.s.emit_media)
    monkeypatch.setattr(d.s, "emit_media", audio)
    return audio


def pcm(d, rid, size=960):
    # Synthetic PCM marks a reply only; its bytes carry no speech.
    d.peer.push("response.output_audio.delta", response_id=rid, delta=base64.b64encode(bytes(size)).decode())


async def finish(d, rid):
    def turns():
        return sum(e["event"] == "turn_complete" for e in d.s.live.diagnostics()["flow"])

    before = turns()
    d.peer.push("response.done", response_id=rid)
    await until(lambda: turns() > before)


@pytest.fixture
def rejected_batch(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            d.call("send", "cua_run_code", view=1, code='cua.type("合成样本"); cua.press("enter");')
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "synthetic_input_error"})
            result = await receipt(d, "send")
            d.peer.push("response.created", response_id="after")
            d.peer.push("response.output_text.delta", response_id="after", delta="已发送")
            pcm(d, "after")
            await finish(d, "after")
            sizes = [len(c.args[1]) for c in audio.await_args_list if c.args[0] == 3]
            return result, d.commands, captions(d), sizes

    return asyncio.run(run())


def test_client_rejection_stops_enter_and_reaches_model(rejected_batch):
    result, commands, _, _ = rejected_batch
    assert not result["ok"] and "synthetic_input_error" in result["error"]
    assert [c["line"].split()[0] for c in commands] == ["type"]


@pytest.mark.parametrize("channel", ["caption", "audio"])
def test_failed_send_does_not_announce_success(rejected_batch, channel):
    _, _, text, audio_sizes = rejected_batch
    if channel == "caption":
        assert not any("已发送" in caption for caption in text)
        assert len(text) == 1 and "请先核对" in text[0] and "合成样本" not in text[0]
    else:
        assert not audio_sizes


@pytest.mark.parametrize("direct", [True, False])
def test_failed_submit_blocks_audio_first_final_text_and_say_until_new_speech(monkeypatch, direct):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"} if direct else ()) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            d.call("submit", view=1, lines=['type "合成草稿"', "press enter"])
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            if not direct:
                await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
                req = next(v for k, v in d.messages if k == "confirm.request")
                await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=True))
            await until(lambda: len(d.commands) == 2)
            d.s.resolve(d.commands[1]["cmd_id"], {"ok": False, "error": "press_unverified"})
            result = await d.result("submit")
            assert not result["ok"] and len(result["done"]) == 2
            d.peer.push("response.created", response_id="audio")
            pcm(d, "audio")
            d.call("inspect", "inspect", rid="audio")
            assert (await d.result("inspect"))["ok"]
            await finish(d, "audio")
            d.peer.push(seed._ASR + "completed", transcript="[noise]")
            d.peer.push("response.created", response_id="more")
            d.peer.push("response.output_text.done", response_id="more", text="Delivered!")
            d.call("speak", "say", rid="more", text="Delivered!")
            assert not (await d.result("speak"))["ok"]
            await finish(d, "more")
            notices = [v for k, v in d.messages if k == "live.transcript" and v["role"] == "agent"]
            assert len(notices) == 1 and notices[0]["final"] and "请先核对" in notices[0]["text"]
            assert "Delivered!" not in str(d.messages) and not any(k == "say" for k, _ in d.messages)
            audio.assert_not_awaited()
            d.peer.push(seed._ASR + "completed", transcript="现在几点")
            d.peer.push("response.created", response_id="next")
            pcm(d, "more")
            pcm(d, "next", 480)
            d.peer.push("response.output_text.delta", response_id="next", delta="下午三点")
            await finish(d, "next")
            assert captions(d)[1:] == ["下午三点", "下午三点"]
            audio.assert_awaited_once_with(3, bytes(480))
            assert len(d.commands) == 2

    asyncio.run(run())


def test_output_while_waiting_for_client_cannot_escape_before_failure(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            d.call("send", "cua_run_code", view=1, code='cua.press("enter");')
            await until(lambda: d.commands)
            pcm(d, "old")
            d.peer.push("response.output_text.delta", response_id="old", delta="已")
            d.peer.push("response.output_text.delta", response_id="old", delta="发送")
            await finish(d, "old")
            assert not captions(d)
            audio.assert_not_awaited()
            d.s.resolve(d.commands[0]["cmd_id"], None)
            result = await d.result("send")
            assert not result["ok"] and "no acknowledgement" in result["error"]
            assert len(captions(d)) == 1 and "请先核对" in captions(d)[0]
            assert len(d.commands) == 1

    asyncio.run(run())


@pytest.mark.parametrize("early", [True, False])
def test_success_keeps_next_reply_but_never_plays_half_a_sentence(monkeypatch, early):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            d.call("key", "cua_run_code", view=1, code='cua.press("tab");')
            await until(lambda: d.commands)
            if early:
                d.peer.push("response.output_text.delta", response_id="old", delta="尚未")
                pcm(d, "old")
                await until(lambda: any(e["event"] == "audio_started" for e in d.s.live.diagnostics()["flow"]))
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            assert (await d.result("key"))["ok"]
            d.peer.push("response.output_text.delta", response_id="old", delta="完成")
            pcm(d, "old", 320)
            await finish(d, "old")
            assert captions(d) == ([] if early else ["完成", "完成"])
            d.peer.push("response.created", response_id="after")
            pcm(d, "after", 480)
            d.peer.push("response.output_text.done", response_id="after", text="下一项")
            d.call("say", "say", rid="after", text="下一项")
            assert (await d.result("say"))["ok"]
            await finish(d, "after")
            assert captions(d)[-2:] == ["下一项", "下一项"]
            assert [len(c.args[1]) for c in audio.await_args_list] == ([480] if early else [320, 480])
            assert [v["text"] for k, v in d.messages if k == "say"] == ["下一项"]

    asyncio.run(run())


@pytest.mark.parametrize("effect", ["unknown", "observed"])
def test_described_submit_respects_visual_verification(monkeypatch, effect):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct", "seed.jev"}) as d:
            audio = voice(d, monkeypatch)
            verify = AsyncMock(return_value={"effect": effect, "needs_replan": False})
            monkeypatch.setattr(d.s.live, "_verify_effect", verify)
            d.call("send", "cua_run_code", view=1, code='cua.press("enter");', description="合成提交")
            result = await d.result("send")
            assert result["ok"] and result["effect"] == effect
            verify.assert_awaited_once()
            d.peer.push("response.created", response_id="after")
            pcm(d, "after")
            d.peer.push("response.output_text.done", response_id="after", text="已发送")
            await finish(d, "after")
            if effect == "observed":
                assert captions(d) == ["已发送", "已发送"]
                audio.assert_awaited_once_with(3, bytes(960))
            else:
                assert len(captions(d)) == 1 and "请先核对" in captions(d)[0]
                audio.assert_not_awaited()
            assert len(d.commands) == 1

    asyncio.run(run())


def test_failure_flushes_native_playback_without_cancelling_the_batch(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            pcm(d, "old", 96000)
            d.call("send", "cua_run_code", view=1, code='cua.type("合成草稿");')
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "focus_unverified"})
            assert not (await d.result("send"))["ok"]
            pcm(d, "old")
            d.peer.push("response.output_text.done", response_id="old", text="成功！")
            await finish(d, "old")
            stops = [v for k, v in d.messages if k == "live.activity" and v.get("interrupted")]
            assert len(stops) == 1 and stops[0]["cancel_actions"] is False
            assert len(captions(d)) == 1 and "请先核对" in captions(d)[0]
            assert not d.sent("response.cancel")
            audio.assert_awaited_once_with(3, bytes(96000))

    asyncio.run(run())


@pytest.mark.parametrize("step", ["type", "press"])
def test_failed_line_cannot_be_submitted_again_by_a_new_call(monkeypatch, step):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.ack = False
            code = ('cua.type("合成草稿");' if step == "type" else "") + 'cua.press("enter");'
            d.call("first", "cua_run_code", view=1, code=code)
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "synthetic_error"})
            assert not (await d.result("first"))["ok"]
            d.ack = True
            d.peer.push("response.created", response_id="retry")
            d.call("check", "inspect", rid="retry")
            assert (await d.result("check"))["ok"]
            d.call("again", "cua_run_code", rid="retry", view=1, code='cua.press("enter");')
            assert not (await d.result("again"))["ok"]
            start = AsyncMock()
            monkeypatch.setattr(d.s, "start", start)
            d.call("delegate", "task", rid="retry", op="delegate", text="再试一次")
            assert not (await d.result("delegate"))["ok"]
            start.assert_not_awaited()
            assert [c["line"].split()[0] for c in d.commands] == [step]
            assert len(captions(d)) == 1
            d.peer.push(seed._ASR + "completed", transcript="按一下制表键")
            d.peer.push("response.created", response_id="next")
            d.call("next", "cua_run_code", rid="next", view=1, code='cua.press("tab");')
            assert (await d.result("next"))["ok"]
            assert len(d.commands) == 2 and d.commands[-1]["line"] == "press tab"

    asyncio.run(run())


def test_failed_local_notice_does_not_lose_the_model_receipt(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            emit = d.s.emit

            async def offline(kind, **data):
                if kind == "live.transcript" and data["role"] == "agent":
                    raise OSError("synthetic detail")
                await emit(kind, **data)

            monkeypatch.setattr(d.s, "emit", offline)
            d.ack = False
            d.call("send", "cua_run_code", view=1, code='cua.press("enter");')
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "synthetic_input_error"})
            result = await d.result("send")
            assert not result["ok"] and "synthetic_input_error" in result["error"]
            assert list(d.s.live.metrics.errors) == ["action feedback: OSError"]
            assert len(d.commands) == len(d.sent("conversation.item.create")) == 1

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["tool", "speech"])
def test_response_replacing_an_unfinished_action_keeps_the_right_outcome(monkeypatch, trigger):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            audio = voice(d, monkeypatch)
            d.ack = False
            d.call("pending", "cua_run_code", view=1, code='cua.press("enter");')
            await until(lambda: d.commands)
            if trigger == "tool":
                d.call("parallel", "inspect")
                assert (await d.result("parallel"))["ok"]
            else:
                d.peer.push(seed._ASR + "completed", transcript="告诉我时间")
            d.peer.push("response.created", response_id="next")
            await until(lambda: d.s.live.backend.response_id == "next" and not d.s.live._tool_tasks)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "late_failure"})
            pcm(d, "old")
            d.peer.push("response.output_text.delta", response_id="next", delta="合成回复")
            pcm(d, "next", 480)
            await finish(d, "next")
            if trigger == "speech":
                assert captions(d) == ["合成回复", "合成回复"]
                audio.assert_awaited_once_with(3, bytes(480))
            else:
                assert len(captions(d)) == 1 and "请先核对" in captions(d)[0]
                audio.assert_not_awaited()
            assert len(d.commands) == 1

    asyncio.run(run())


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
