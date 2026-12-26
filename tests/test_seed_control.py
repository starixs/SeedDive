import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.commands import quote
from freefall.config import ARK_SEED, SEED_REALTIME, Config
from freefall.live import seed_realtime as seed
from freefall.live.agent import ACT_LINE_LIMIT, TOOLS
from freefall.server.session import HEADER, Session
from brain_host import as_brain_host
from test_seed_realtime import Peer
from test_seed_stream import control, until
from test_server import frame


class Desktop:
    def __init__(self):
        self.peer = Peer()
        self.commands = []
        self.messages = []
        self.ack = True
        self.change_before_send = False
        cfg = Config(provider=ARK_SEED, live_provider=ARK_SEED, decider="local", grounder="", stt="off")
        self.s = Session(cfg, ws=SimpleNamespace(send=self.receive))
        self.s.owner = True

    async def receive(self, raw):
        if isinstance(raw, bytes):
            return
        event = json.loads(raw)
        kind, data = event["type"], event["data"]
        self.messages.append((kind, data))
        if kind == "computer.commands":
            for cmd in data["cmds"]:
                self.commands.append(cmd)
                if self.ack:
                    self.s.resolve(cmd["cmd_id"], {"ok": True})
        if kind == "computer.label.updated" and data["label"] == "Working" and self.change_before_send:
            self.s.media(frame(2, "yellow"))
        if kind == "ax.query":
            self.s.resolve(
                data["query_id"],
                dict(
                    frame=[128, 96],
                    windows=[[0, 0, 128, 96]],
                    elements=[dict(role="AXButton", title="保存", value="private", x=20, y=10, w=20, h=10)],
                ),
            )

    def sent(self, kind):
        return [e for e in self.peer.sent if e["type"] == kind]

    async def picture(self, seq, color="red"):
        self.s.media(frame(seq, color))
        await self.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
        await until(lambda: any(e.get("frame_id") == f"frame_{seq}" for e in self.sent("input_image_buffer.append")))

    def call(self, cid, name="act", rid="old", **args):
        self.peer.push(
            "response.function_call_arguments.done",
            response_id=rid,
            items=[dict(name=name, call_id=cid, arguments=json.dumps(args))],
        )

    async def result(self, cid):
        def results():
            return {
                r["call_id"]: json.loads(r["content"][0]["text"])
                for e in self.sent("conversation.item.create")
                for r in e["items"]
            }

        await until(lambda: cid in results())
        return results()[cid]


@asynccontextmanager
async def desktop(monkeypatch, mode="drive", target_app=None, *, capabilities=(), spoken=True, platform=None):
    d = Desktop()
    monkeypatch.setenv("SEED_REALTIME_API_KEY", "offline")
    monkeypatch.setenv("ARK_API_KEY", "offline")
    monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
    d.s.mode = mode
    d.s.platform = platform
    d.s.target_app = target_app
    d.s.modes.add(mode)
    d.s.capabilities.add("draw")
    d.s.capabilities.update(capabilities)
    d.peer.push("session.created")
    try:
        await d.s.receive(control("live.start", provider=SEED_REALTIME))
        d.s.media(HEADER.pack(2, 0, 1) + bytes(1920))
        await d.picture(1)
        if "seed.direct" in capabilities and spoken:
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript="合成指令")
        d.peer.push("response.created", response_id="old")
        yield d
    finally:
        try:
            d.peer.push("session.closed")
            # Drain the trace before Session.close can yield to the peer's disconnect.
            await d.s.live_stop()
        finally:
            await d.s.close()


@pytest.mark.parametrize("terminal", ["response.done", "response.canceled"])
@pytest.mark.parametrize("next_turn", ["none", "accepted", "racing", "resume"])
def test_muted_seed_retires_after_the_last_response(monkeypatch, terminal, next_turn):
    async def run():
        async with desktop(monkeypatch, capabilities={"seed.direct"}) as d:
            agent = d.s.live
            await until(lambda: agent.backend.response_id == "old")
            if next_turn == "accepted":
                d.peer.push(seed._ASR + "completed", transcript="继续")
                await until(lambda: agent.user_text == "继续")
            await d.s.receive(control("live.stop", keep_task=True))
            assert agent.audio_paused and d.s.live is agent

            # Defer the idle check while the backend handles the old reply.
            async with d.s._mode_change:
                d.peer.push(terminal, response_id="old")
                await until(
                    lambda: any(
                        k == "live.activity" and v.get("who") == "agent" and not v["active"] for k, v in d.messages
                    )
                )
                if next_turn in ("racing", "resume"):
                    d.peer.push(seed._ASR + "completed", transcript="继续")
                    await until(lambda: agent.user_text == "继续")
                if next_turn == "racing":
                    d.peer.push("response.created", response_id="next")
                    await until(lambda: agent.backend.response_id == "next")

            if next_turn != "none":
                async with d.s._mode_change:
                    assert d.s.live is agent and agent.is_running_task()
                    if next_turn == "resume":
                        # Speech was accepted but its response has not started yet.
                        assert agent.resume_audio(agent.backend.name)
                        assert not agent.audio_paused and not d.sent("session.close")
                        assert agent.pause_audio()
                if next_turn in ("accepted", "resume"):
                    d.peer.push("response.created", response_id="next")
                d.peer.push("response.done", response_id="next")

            await until(lambda: d.sent("session.close"))
            d.peer.push("session.closed")
            await until(lambda: any(k == "live.state" and v.get("task_active") is False for k, v in d.messages))
            states = [v["task_active"] for k, v in d.messages if k == "live.state" and not v["on"]]
            assert states == [True, False] and d.s.live is None and d.peer.closed
            assert len(d.sent("session.close")) == 1 and not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("state", ["active", "after_done", "after_cancel", "cancel_failed"])
def test_seed_stop_from_event_pump_finishes_shutdown(monkeypatch, state):
    async def run():
        async with desktop(monkeypatch, capabilities={"seed.direct"}) as d:
            agent = d.s.live
            await until(lambda: agent.backend.response_id == "old")
            if state.startswith("after_"):
                d.peer.push(seed._ASR + "completed", transcript="继续")
                await until(lambda: agent.user_text == "继续")
                terminal = "response.done" if state == "after_done" else "response.canceled"
                d.peer.push(terminal, response_id="old")
                await until(
                    lambda: any(
                        k == "live.activity" and v.get("who") == "agent" and not v["active"] for k, v in d.messages
                    )
                )
            if state == "cancel_failed":
                monkeypatch.setattr(agent.backend, "cancel_response", AsyncMock(side_effect=ConnectionError))
            else:
                await d.s.receive(control("live.stop", keep_task=True))
                assert agent.audio_paused and d.s.live is agent

            d.peer.push(seed._ASR + "completed", transcript="停止")
            await until(lambda: d.sent("session.close"))
            d.peer.push("session.closed")
            await until(lambda: all(t.done() for t in agent.loops))
            assert d.s.live is None and not d.s.stopping and d.peer.closed
            assert next(k for k, _ in reversed(d.messages) if k.startswith("live.")) == "live.state"
            assert len(d.sent("session.close")) == 1 and not d.commands
            off = [v for k, v in d.messages if k == "live.state" and not v["on"]]
            if state == "cancel_failed":
                agent.backend.cancel_response.assert_awaited_once()
                assert len(off) == 1 and off[0].get("error")
            else:
                assert [v["task_active"] for v in off] == [True, False]
                assert len(d.sent("response.cancel")) == (1 if state == "active" else 0)

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["user-input", "spoken"])
def test_takeover_aborts_late_actions_and_can_resume(monkeypatch, trigger):
    async def run():
        async with desktop(monkeypatch) as d:
            d.ack = False
            d.call("a", line="press tab", view=1)
            await until(lambda: d.commands)
            if trigger == "user-input":
                await d.s.receive(control("computer.input.nack", scope=trigger, cmd_ids=[d.commands[0]["cmd_id"]]))
            else:
                d.peer.push("conversation.item.input_audio_transcription.completed", transcript="停止")
            await until(lambda: d.sent("response.cancel"))
            assert any(data.get("interrupted") for _, data in d.messages)
            d.ack = True
            await d.picture(2, "blue")
            d.call("late", line="press tab", view=2)
            d.peer.push("response.created", response_id="orphan")
            d.call("unsolicited", rid="orphan", view=2, line="press tab")
            d.peer.push("conversation.item.input_audio_transcription.started")
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript="现在点击")
            d.peer.push("response.created", response_id="new")
            d.call("still-late", line="press tab", view=2)
            d.call("b", rid="new", line="click 20 20", view=2)
            assert (await d.result("b"))["ok"]
            assert [c["line"].split()[:3] for c in d.commands] == [["press", "tab"], ["click", "20", "20"]]
            assert len(d.sent("conversation.item.create")) == 1
            assert len(d.sent("response.cancel")) == 1
            assert len(d.sent("session.create")) == 1
            status = await d.s.call("status")
            metrics = status["seed_realtime"]
            assert metrics["counts"]["takeover"] == 1
            assert metrics["client_seconds"]["action_ack"]["n"] == 1
            assert "现在点击" not in json.dumps(metrics, ensure_ascii=False)
        assert (await d.s.call("status"))["seed_realtime"]["counts"]["takeover"] == 1

    asyncio.run(run())


def test_exact_view_inspect_and_no_repeat_before_feedback(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            tools = d.peer.sent[0]["session"]["tools"]
            assert {"inspect", "cua_run_code", "draw"} <= {t["name"] for t in tools}
            instructions = d.peer.sent[0]["session"]["instructions"]
            assert "单独调用 inspect()" in instructions and "latest_view" in instructions and "底栏" not in instructions
            run_tool = next(t for t in tools if t["name"] == "cua_run_code")
            params = run_tool["parameters"]["properties"]
            assert "latest_view" in params["view"]["description"]
            assert "await cua.click(425, 630);" in params["code"]["description"]
            d.s.capabilities.add("ax.query")
            d.call("read", "inspect", query="保存")
            info = await d.result("read")
            assert info["latest_view"] == info["seq"] == 1
            assert info["controls"] == [dict(role="AXButton", name="保存", x=30, y=15)]
            assert "private" not in str(info)
            d.call("missing-view", "cua_run_code", code="cua.click(500,500);")
            assert not (await d.result("missing-view"))["ok"]
            for cid, args in [
                ("no-id", dict(line="click 30 15")),
                ("no-id-key", dict(line="press enter")),
                ("unknown", dict(view=3, line="click 30 15")),
                ("outside", dict(view=1, line="click 30 96")),
                ("multi", dict(view=1, line="click 30 15\npress enter")),
                ("hold", dict(view=1, line="hold cmd")),
            ]:
                d.call(cid, **args)
                assert not (await d.result(cid))["ok"]
            assert not d.commands
            d.s.media(frame(2, "red"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            d.call("click", view=1, line="click 30 15")
            assert (await d.result("click"))["ok"]
            d.call("repeat", view=1, line="click 30 15")
            assert not (await d.result("repeat"))["ok"]
            assert len(d.commands) == 1 and d.commands[0]["frame_seq"] == 2

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["changed", "hold", "display", "during-label", "reverted"])
def test_changed_view_cannot_act(monkeypatch, reason):
    async def run():
        async with desktop(monkeypatch) as d:
            if reason == "during-label":
                d.change_before_send = True
            elif reason == "hold":
                d.s.note_frames_held("private")
                d.s.note_frames_held(None)
                d.s.media(frame(2, "red"))
            elif reason == "display":
                await d.s.receive(control("media.frame.meta", seq=1, display=1, scale=1.0))
            else:
                d.s.media(frame(2, "blue"))
                if reason == "reverted":
                    d.s.media(frame(3, "red"))
                    await d.s.receive(control("media.frame.meta", seq=3, display=0, scale=1.0))
            d.call("a", view=1, line="press tab")
            assert not (await d.result("a"))["ok"]
            assert not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("line", ["click 20 20", "drag 20 20 92 60"])
@pytest.mark.parametrize("change", ["none", "other", "start", "end", "screen", "late"])
def test_canvas_without_ax_checks_the_target_not_the_whole_image(monkeypatch, line, change):
    from io import BytesIO
    from PIL import Image, ImageDraw

    async def run():
        async with desktop(monkeypatch) as d:
            assert "ax.query" not in d.s.capabilities
            if change == "late":
                d.change_before_send = True
            elif change != "none":
                buf = BytesIO()
                image = Image.new("RGB", (128, 96), "red")
                x, y = {"other": (65, 8), "start": (20, 20), "end": (92, 60), "screen": (65, 8)}[change]
                ImageDraw.Draw(image).rectangle((x - 4, y - 4, x + 4, y + 4), fill="white")
                image.save(buf, "JPEG")
                d.s.media(HEADER.pack(1, 0.6, 2) + buf.getvalue())
                await d.s.receive(control("media.frame.meta", seq=2, display=int(change == "screen"), scale=1.0))
            d.call("pixel", view=1, line=line)
            ok = change in ("none", "other") or (change == "end" and line.startswith("click"))
            assert (await d.result("pixel"))["ok"] is ok
            assert len(d.commands) == int(ok)
            if ok:
                assert d.commands[0]["line"].startswith(line)
            assert not any(kind == "ax.query" for kind, _ in d.messages)

    asyncio.run(run())


def test_drive_can_annotate_and_act(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            assert {"inspect", "cua_run_code", "draw"} <= {t["name"] for t in d.peer.sent[0]["session"]["tools"]}
            d.call("ink", "draw", view=1, line="circle 30 30 10")
            assert (await d.result("ink"))["ok"]
            d.call("click", view=1, line="click 30 30")
            assert (await d.result("click"))["ok"]
            assert [c["line"] for c in d.commands] == ["circle 30 30 10", "click 30 30 left"]

    asyncio.run(run())


def test_only_cua_run_code_dispatches_desktop_input(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", platform="macos") as d:
            session = d.peer.sent[0]["session"]
            tools = {t["name"]: t for t in session["tools"]}
            shared = {"act", "draw", "find", "say", "check", "task"}
            assert {t.name for t in TOOLS} == shared
            assert set(tools) == (shared - {"act", "task"}) | {"inspect", "cua_run_code"}
            assert "open_app" not in json.dumps(session)
            for verb in ("open", "click", "type", "drag"):
                assert verb in tools["cua_run_code"]["description"]
            d.call("old", "open_app", app="飞书")
            assert not (await d.result("old"))["ok"]
            assert not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("sound", ["", "[noise]", "嗯。", "停", "不对，换另一个"])
def test_seed_audio_cancel_is_not_always_a_task_cancel(monkeypatch, sound):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            d.ack = False
            d.call("a", "cua_run_code", view=1, code='cua.press("tab"); cua.press("down");')
            await until(lambda: d.commands)
            d.peer.push(seed._ASR + "started")
            d.peer.push("response.canceled", response_id="old")
            await until(lambda: any(v.get("interrupted") for k, v in d.messages if k == "live.activity"))
            assert any(v.get("cancel_actions") is False for k, v in d.messages if k == "live.activity")
            d.ack = True
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            d.call("late", "cua_run_code", view=1, code='cua.press("enter");')
            await until(lambda: d.peer.incoming.empty())
            assert len(d.commands) == 1
            d.peer.push(seed._ASR + "completed", transcript=sound)
            if sound in ("停", "不对，换另一个"):
                await until(
                    lambda: any(
                        v.get("interrupted") and v.get("cancel_actions") is not False
                        for k, v in d.messages
                        if k == "live.activity"
                    )
                )
                assert [c["line"] for c in d.commands] == ["press tab"]
            else:
                assert (await d.result("a"))["ok"]
                assert [c["line"] for c in d.commands] == ["press tab", "press down"]
                assert len(d.sent("conversation.item.create")) == 1

    asyncio.run(run())


@pytest.mark.parametrize("event", ["late_stop", "asr_error", "takeover", "no_asr"])
def test_seed_cancel_before_asr_cannot_drop_a_stop_or_hang(monkeypatch, event):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            d.ack = False
            d.call("a", "cua_run_code", view=1, code='cua.press("tab"); cua.press("down");')
            await until(lambda: d.commands)
            d.peer.push("response.canceled", response_id="old")
            await until(lambda: any(v.get("cancel_actions") is False for k, v in d.messages if k == "live.activity"))
            d.ack = True
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            if event == "no_asr":
                assert (await d.result("a"))["ok"]
                assert len(d.commands) == 2
                return
            if event == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[]))
            else:
                d.peer.push(seed._ASR + "started")
                if event == "late_stop":
                    d.peer.push(seed._ASR + "completed", transcript="停")
                else:
                    d.peer.push(seed._ASR + "failed")
            await until(lambda: not d.s.live._tool_tasks)
            assert len(d.commands) == 1

    asyncio.run(run())


def test_tool_receipt_cannot_let_a_noise_reply_interrupt_or_post(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            d.call("a", "cua_run_code", view=1, code='cua.press("tab");')
            assert (await d.result("a"))["ok"]
            d.peer.push(seed._ASR + "started")
            d.peer.push("response.created", response_id="noise")
            d.call("noise", "cua_run_code", rid="noise", view=1, code='cua.press("enter");')
            d.peer.push("response.canceled", response_id="old")
            d.peer.push(seed._ASR + "completed", transcript="[noise]")
            d.peer.push("response.created", response_id="followup")
            d.call("b", "cua_run_code", rid="followup", view=1, code='cua.press("down");')
            assert (await d.result("b"))["ok"]
            assert [c["line"] for c in d.commands] == ["press tab", "press down"]

    asyncio.run(run())


def test_silence_cannot_start_a_response_or_action_but_tool_results_can_continue(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}, spoken=False) as d:
            d.call("ignored", "cua_run_code", view=1, code='await cua.press("tab");')
            d.peer.push("response.output_text.delta", response_id="old", delta="synthetic")
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript="开始")
            d.peer.push("response.created", response_id="real")
            d.call("valid", "cua_run_code", rid="real", view=1, code='await cua.press("tab");')
            assert (await d.result("valid"))["ok"]
            d.peer.push("response.created", response_id="continuation")
            d.peer.push("response.done", response_id="continuation")
            d.peer.push("response.created", response_id="phantom")
            await until(lambda: sum(e["event"] == "ignored_no_input" for e in d.s.live.diagnostics()["flow"]) == 2)
            flow = d.s.live.diagnostics()["flow"]
            assert sum(e["event"] == "response_started" for e in flow) == 2
            assert [c["line"] for c in d.commands] == ["press tab"]
            assert "synthetic" not in str(d.messages)

    asyncio.run(run())


def test_early_generation_waits_for_final_speech_and_does_not_repeat_a_submit(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}, spoken=False) as d:
            d.peer.push("conversation.item.input_audio_transcription.started")
            d.peer.push("response.created", response_id="real")
            d.call("early", "cua_run_code", rid="real", view=1, code='await cua.press("enter");')
            await until(lambda: d.peer.incoming.empty())
            assert not d.commands
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript="合成指令")
            assert (await d.result("early"))["ok"]
            d.peer.push("response.created", response_id="next")
            d.call("repeat", "cua_run_code", rid="next", view=1, code='await cua.press("enter");')
            assert (await d.result("repeat"))["not_repeated"]
            assert [c["line"] for c in d.commands] == ["press enter"]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["background", "complete", "incomplete", "stop", "correction", "offline"])
def test_jev_only_classifies_uncertain_interruption_during_batch(monkeypatch, kind):
    async def run():
        monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
        reply = {
            "answers": {
                "addressed_to_agent": {"type": "noul", "noul": 0.05 if kind == "background" else 0.95},
                "intent_complete": {"type": "noul", "noul": 0.05 if kind == "incomplete" else 0.95},
            }
        }
        request = AsyncMock(return_value=reply, side_effect=TimeoutError() if kind == "offline" else None)
        monkeypatch.setattr("freefall.decide.jev.JevDecider._request", request)
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "seed.jev"}) as d:
            d.ack = False
            d.call("a", "cua_run_code", view=1, code='cua.press("tab"); cua.press("down");')
            await until(lambda: d.commands)
            request.assert_not_awaited()
            d.peer.push(seed._ASR + "started")
            d.peer.push("response.canceled", response_id="old")
            text = {"stop": "停", "correction": "不对，换一个"}.get(kind, "synthetic speech")
            d.peer.push(seed._ASR + "completed", transcript=text)
            if kind == "background":
                await until(lambda: any(e.get("decision") == "background" for e in d.s.live.diagnostics()["flow"]))
                d.ack = True
                d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
                assert (await d.result("a"))["ok"]
                assert [c["line"] for c in d.commands] == ["press tab", "press down"]
            else:
                await until(lambda: not d.s.live._tool_tasks)
                assert len(d.commands) == 1
            if kind in ("stop", "correction"):
                request.assert_not_awaited()
            else:
                request.assert_awaited_once()
                questions, evidence, images = request.call_args.args
                assert set(questions) == {"addressed_to_agent", "intent_complete"}
                assert evidence["text"] == text and not images
            assert "synthetic speech" not in json.dumps(d.s.live.diagnostics())

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["near", "far", "no_box", "timeout"])
def test_named_pixel_click_is_refined_once_or_stops(monkeypatch, kind):
    async def run():
        monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
        point = {"near": (22, 29), "far": (115, 70)}.get(kind)
        locate = AsyncMock(return_value=point, side_effect=TimeoutError() if kind == "timeout" else None)
        monkeypatch.setattr("freefall.decide.jev.JevDecider.locate", locate)
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "seed.jev"}) as d:
            d.call("a", "cua_run_code", view=1, code="cua.click(172,302);", target="blue icon")
            result = await d.result("a")
            assert result["ok"] == (kind == "near")
            assert [c["line"] for c in d.commands] == (["click 22 29 left"] if kind == "near" else [])
            locate.assert_awaited_once_with("blue icon", d.s.ring.newest(), hint=(22, 28))

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["observed", "replan", "unavailable"])
def test_jev_observes_once_per_described_batch_without_replay(monkeypatch, kind):
    async def run():
        monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
        reply = {
            "answers": {
                "step_done": {"type": "noul", "noul": 0.95},
                "needs_replan": {"type": "noul", "noul": 0.9 if kind == "replan" else 0.1},
            }
        }
        request = AsyncMock(return_value=reply, side_effect=TimeoutError() if kind == "unavailable" else None)
        monkeypatch.setattr("freefall.decide.jev.JevDecider._request", request)
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "seed.jev"}) as d:
            d.call("a", "cua_run_code", view=1, code='cua.press("tab"); cua.press("down");', description="menu opens")
            await until(lambda: len(d.commands) == 2 and d.s.live.last_act_t is not None)
            request.assert_not_awaited()
            await asyncio.sleep(0.12)
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            result = await d.result("a")
            assert result["ok"] and len(d.commands) == 2
            assert result["effect"] == ("observed" if kind == "observed" else "unknown")
            if kind != "unavailable":
                assert result["needs_replan"] == (kind == "replan")
            request.assert_awaited_once()
            questions, evidence, images = request.call_args.args
            assert set(questions) == {"step_done", "needs_replan"} and images[0].seq == 2
            assert "menu opens" in evidence["text"] and "menu opens" not in str(d.s.live.diagnostics())

    asyncio.run(run())


def test_jev_box_reaches_client_in_source_pixels_without_extra_scaling(monkeypatch):
    async def run():
        monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
        box = {"left": 0.625, "top": 0.125, "right": 0.875, "bottom": 0.375}
        request = AsyncMock(return_value={"answers": {"target": {"type": "box", "box": box, "confidence": 0.98}}})
        monkeypatch.setattr("freefall.decide.jev.JevDecider._request", request)
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "seed.jev"}) as d:
            d.call("a", "cua_run_code", view=1, code='await cua.click("搜索");')
            assert (await d.result("a"))["ok"]
            assert [c["line"] for c in d.commands] == ["click 96 24"]
            request.assert_awaited_once()
            assert request.call_args.args[0]["target"]["type"] == "box"

    asyncio.run(run())


def test_direct_cua_batch_keeps_hard_denials_and_skips_action_reviews(monkeypatch):
    as_brain_host(monkeypatch, "macos")  # The direct client and Cmd+Option+Esc are macOS-specific.

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            risk = AsyncMock(side_effect=AssertionError("unexpected review"))
            monkeypatch.setattr("freefall.server.dispatch.WireGate.risk", risk)
            d.call("a", "cua_run_code", view=1, code='await cua.type("synthetic; note"); await cua.press("enter");')
            assert (await d.result("a"))["ok"]
            assert [c["line"] for c in d.commands] == ['type "synthetic; note"', "press enter"]
            d.call("deny", "cua_run_code", view=1, code='await cua.press("cmd+option+esc");')
            assert not (await d.result("deny"))["ok"]
            assert not any(k in {"confirm.request", "computer.safety.started"} for k, _ in d.messages)
            risk.assert_not_awaited()
            assert len(d.commands) == 2
            assert "synthetic" not in json.dumps(d.s.live.diagnostics())

    asyncio.run(run())


@pytest.mark.parametrize("suffix", ["process.exit(0)", "cua.click(500,1001)", 'cua.open("Example")', "cua.type(x)"])
def test_cua_rejects_the_whole_invalid_batch(monkeypatch, suffix):
    async def run():
        async with desktop(monkeypatch) as d:
            d.call("a", "cua_run_code", view=1, code='await cua.type("example");' + suffix)
            assert not (await d.result("a"))["ok"] and not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("duplicate", [False, True])
def test_cua_contact_matches_unique_visible_given_name(monkeypatch, duplicate):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"ax.query", "seed.direct"}) as d:
            people = [
                dict(role="AXRow", title="林小满", x=10, y=30, w=40, h=10),
                dict(role="AXTextField", title="小满", x=10, y=10, w=40, h=10),
            ]
            if duplicate:
                people.append(dict(people[0], title="李小满", y=50))
            d.s.live.resolver.ax_query = AsyncMock(return_value=people)
            d.call("a", "cua_run_code", view=1, code='await cua.click("联系人:小满");')
            result = await d.result("a")
            assert result["ok"] != duplicate
            if duplicate:
                assert result["clarify"] and not d.commands
            else:
                assert [c["line"] for c in d.commands] == ["click 30 35"]

    asyncio.run(run())


def test_contact_miss_never_selects_the_query_or_an_unrelated_row():
    from freefall.live.resolve import Resolver

    async def run():
        field = dict(role="AXSearchField", title="小满", value="小满", x=10, y=10, w=40, h=10)
        other = dict(role="AXRow", title="林小明", x=10, y=30, w=40, h=10)
        chooser = AsyncMock()
        grounder = SimpleNamespace(name="test", locate=AsyncMock(return_value=(30, 15)))
        query = AsyncMock(return_value=[field, other])
        resolver = Resolver(query, grounder, lambda: frame(), chooser=chooser)
        assert await resolver.lookup("联系人:小满", wait_s=0) is None
        grounder.locate.assert_not_awaited()
        query.return_value = [field]
        assert await resolver.lookup("联系人:小满", wait_s=0) is None
        grounder.locate.assert_awaited_once()
        chooser.decide.assert_not_awaited()

    asyncio.run(run())


def test_cold_launch_checks_bundle_when_app_name_is_localized(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.ack = False
            d.call("open", "cua_run_code", view=1, code='await cua.open("示例");')
            await until(lambda: d.commands)
            d.s.resolve(
                d.commands[0]["cmd_id"], {"ok": True, "observed": {"open": "app", "opened_bundle": "example.chat"}}
            )
            assert (await d.result("open"))["ok"]
            d.ack = True
            d.s.state.update(frontmost_app="示例", frontmost_bundle="wrong")
            await d.picture(2)
            d.call("wrong", "cua_run_code", view=2, code='await cua.press("cmd+f");')
            assert not (await d.result("wrong"))["ok"]
            d.s.state.update(frontmost_app="Example", frontmost_bundle="example.chat")
            await d.picture(3)
            d.call("right", "cua_run_code", view=3, code='await cua.press("cmd+f");')
            assert (await d.result("right"))["ok"] and len(d.commands) == 2

    asyncio.run(run())


@pytest.mark.parametrize("api", ["commands", "lines"])
def test_seed_can_open_named_app_then_waits_for_its_view(monkeypatch, api):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            d.ack = False
            d.call("open", view=1, **{api: ['open "飞书"']})
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True, "observed": {"open": "app", "opened_app": "Lark"}})
            assert (await d.result("open"))["ok"]
            d.ack = True
            d.call("old", view=1, lines=['type "private"'])
            assert not (await d.result("old"))["ok"]
            d.s.state["frontmost_app"] = "Finder"
            await d.picture(2)
            d.call("late", view=2, lines=["press cmd+f"])
            assert not (await d.result("late"))["ok"]
            d.s.state["frontmost_app"] = "Lark"
            await d.picture(3, "blue")
            d.call("search", view=3, lines=["press cmd+f"])
            assert (await d.result("search"))["ok"]
            await d.picture(4, "green")
            d.call("type", view=4, lines=['type "synthetic-recipient"'])
            assert (await d.result("type"))["ok"]
            d.call("send", view=4, lines=["press enter"])
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=False))
            assert not (await d.result("send"))["ok"]
            assert [c["line"] for c in d.commands] == ['open "飞书"', "press cmd+f", 'type "synthetic-recipient"']
            assert not any(k == "ax.query" for k, _ in d.messages)
        metrics = (await d.s.call("status"))["seed_realtime"]
        assert metrics["client_seconds"]["action_ack"]["n"] == 3
        recent = metrics["recent_tools"]
        assert recent[-1]["outcome"] == "denied"
        assert recent[0] == {"tool": "act", "outcome": "ok", "requested": ["open"]}
        assert "stale_view" in {e["outcome"] for e in recent}
        assert "app_not_in_front" in {e["outcome"] for e in recent}
        for secret in ("飞书", "Lark", "synthetic-recipient", "private", "cmd+f"):
            assert secret not in json.dumps(metrics, ensure_ascii=False)

    asyncio.run(run())


def test_open_app_rejects_paths_links_injection_and_missing_client_target(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            for i, bad in enumerate(
                ("", " ", "https://example.org", "~/Documents", 'A"\npress enter', "mailto:test@example.org")
            ):
                d.call(str(i), view=1, lines=["open " + quote(bad)])
                assert not (await d.result(str(i)))["ok"]
            assert not d.commands
            d.ack = False
            d.call("missing", view=1, lines=['open "MissingName"'])
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": False, "error": "open_not_found"})
            assert not (await d.result("missing"))["ok"]
            assert d.s.live.diagnostics()["recent_tools"][-1]["outcome"] == "open_not_found"

    asyncio.run(run())


@pytest.mark.parametrize("choice", ["deny", "approve", "changed", "takeover"])
def test_manual_confirmation_is_bound_to_the_live_action(monkeypatch, choice):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            d.call("close", view=1, line="press cmd+w")
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            assert not req.get("voice") and not d.commands
            if choice == "changed":
                d.s.media(frame(2, "blue"))
                await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            if choice == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[]))
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=choice != "deny"))
            if choice == "takeover":
                assert d.sent("response.cancel")
                assert not d.s.pending
            else:
                assert (await d.result("close"))["ok"] is (choice == "approve")
            assert len(d.commands) == int(choice == "approve")

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "reverted", "screen", "focus", "denied", "gap"])
def test_live_confirmation_outlives_the_ring_only_with_continuous_target_evidence(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            d.call("send", view=1, lines=["press enter", "press tab"])
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            for seq in range(2, d.s.cfg.ring_size + 6):
                # Even a transient change, evicted by the time of the reply, matters.
                d.s.state["ax_focus"] = {"role": "AXButton"} if change == "focus" and seq == 3 else None
                d.s.media(frame(seq, "blue" if change == "reverted" and seq == 3 else "red"))
                display = int(change == "screen" and seq == 3)
                await d.s.receive(control("media.frame.meta", seq=seq, display=display, scale=1.0))
                if change != "gap":
                    await asyncio.sleep(0.01)
            assert not d.commands
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=change != "denied"))
            result = await d.result("send")
            # Approval never promotes the original VIEW for a second action.
            assert not result["ok"]
            assert [c["line"] for c in d.commands] == (["press enter"] if change == "none" else [])

    asyncio.run(run())


def test_approved_click_keeps_the_confirmation_metadata_window(monkeypatch, request):
    async def run():
        async with desktop(monkeypatch, "drive", target_app="Canvas") as d:
            s = d.s
            request.addfinalizer(s.tasks.close)
            s.displays = {0: {}, 1: {}}
            s.elements.receive(
                dict(
                    table="t1",
                    frame_seq=1,
                    frame=[128, 96],
                    elements=[dict(n=1, role="AXButton", title="发送", x=10, y=10, w=20, h=20)],
                )
            )
            d.call("send", view=1, lines=["click 20 20"])
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            label, wait = s.label, s.ring.wait_for
            pending = None
            remaining = 0.075  # Inside the confirmation's 100 ms budget, past a generic 50 ms wait.

            async def split(value):
                nonlocal pending
                await label(value)
                if value == "Working" and pending is None:
                    s.media(frame(2, "red"))
                    pending = s.ring.newest()

            async def deliver(predicate, timeout, poll=None):
                nonlocal remaining
                if pending is not None and not pending.meta.get("meta_received"):
                    remaining -= timeout
                    if remaining > 0:
                        return None
                    await s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
                return await wait(predicate, timeout, poll)

            monkeypatch.setattr(s, "label", split)
            monkeypatch.setattr(s.ring, "wait_for", deliver)
            await s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=True))
            result = await d.result("send")
            assert pending is not None and pending.meta.get("meta_received")
            assert result["ok"], result
            (click,) = d.commands
            assert click["frame_seq"] == 1 and click["target"] == {"x": 20, "y": 20, "display": 0}

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "moved", "conversation"])
def test_approved_send_click_uses_only_the_continuously_checked_surface(monkeypatch, change):
    from io import BytesIO
    from PIL import Image, ImageDraw

    async def run():
        async with desktop(monkeypatch, "drive", target_app="Canvas") as d:
            d.s.elements.receive(
                dict(
                    table="t1",
                    frame_seq=1,
                    frame=[128, 96],
                    elements=[dict(n=1, role="AXButton", title="发送", x=10, y=10, w=20, h=20)],
                )
            )
            d.call("send", view=1, lines=["click 20 20"])
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            for seq in range(2, 13):
                if change == "conversation" and seq == 2:
                    # A different thread can have an identical Send button.
                    im = Image.new("RGB", (128, 96), "red")
                    ImageDraw.Draw(im).rectangle((64, 0, 127, 95), fill="blue")
                    buf = BytesIO()
                    im.save(buf, "JPEG")
                    d.s.media(HEADER.pack(1, 0.5, seq) + buf.getvalue())
                else:
                    d.s.media(frame(seq, "blue" if change == "moved" and seq == 2 else "red"))
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
                await asyncio.sleep(0.01)
            assert not d.commands
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=True))
            assert (await d.result("send"))["ok"] is (change == "none")
            if change != "none":
                assert not d.commands
            else:
                (click,) = d.commands
                assert click["line"] == "click 20 20 left"
                assert click["frame_seq"] == 12
                assert click["target"] == {"x": 20, "y": 20, "display": 0}

    asyncio.run(run())


def test_send_in_progress_is_not_a_view_and_takeover_invalidates_it(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            sent = d.peer.send
            sending, release = asyncio.Event(), asyncio.Event()

            async def delay(raw):
                if json.loads(raw).get("frame_id") == "frame_2":
                    sending.set()
                    await release.wait()
                await sent(raw)

            d.peer.send = delay
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            await asyncio.wait_for(sending.wait(), 2)
            d.call("unsent", line="click 40 40", view=2)
            assert not (await d.result("unsent"))["ok"]
            await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[]))
            release.set()
            await until(lambda: len(d.sent("input_image_buffer.append")) == 2)
            d.peer.push("conversation.item.input_audio_transcription.started")
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript="点一下")
            d.peer.push("response.created", response_id="new")
            d.call("expired", rid="new", line="click 40 40", view=2)
            assert not (await d.result("expired"))["ok"]
            await d.picture(3, "blue")
            d.call("fresh", rid="new", line="click 40 40", view=3)
            assert (await d.result("fresh"))["ok"]
            assert [c["frame_seq"] for c in d.commands] == [3]

    asyncio.run(run())


def test_focus_change_and_keyboard_modifiers_invalidate_input(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            for cid, fields in (
                ("focus", dict(ax_focus=dict(role="AXTextField", title="private"))),
                ("held", dict(held=["cmd"])),
            ):
                await d.s.receive(control("client.state", **fields))
                d.call(cid, view=1, line="press tab")
                assert not (await d.result(cid))["ok"]
            assert not d.commands
            assert "private" not in str(await d.s.call("status"))

    asyncio.run(run())


def test_multiple_actions_in_one_batch_do_not_race(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            d.ack = False
            d.peer.push(
                "response.function_call_arguments.done",
                response_id="old",
                items=[
                    dict(name="act", call_id=cid, arguments=json.dumps(dict(view=1, line="click 42 42")))
                    for cid in ("a", "b")
                ],
            )
            await until(lambda: d.commands)
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            results = [await d.result(cid) for cid in ("a", "b")]
            assert len(d.commands) == 1
            assert len(d.sent("conversation.item.create")) == 1
            assert sum(r["ok"] for r in results) == 1

    asyncio.run(run())


def test_pixel_actions_share_a_view_without_ax_or_a_frame_barrier(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            tools = {t["name"]: t for t in d.peer.sent[0]["session"]["tools"]}
            assert set(tools["cua_run_code"]["parameters"]["required"]) == {"view", "code"}
            d.call("a", view=1, line="click 20 20")
            assert (await d.result("a"))["ok"]
            d.call("b", view=1, lines=["move 80 60", "click 80 60", "drag 40 50 90 60"])
            assert (await d.result("b"))["ok"]
            d.call("c", "draw", view=1, line="circle 30 30 10")
            assert (await d.result("c"))["ok"]
            assert [c["line"] for c in d.commands] == [
                "click 20 20 left",
                "move 80 60",
                "click 80 60 left",
                "drag 40 50 90 60",
                "circle 30 30 10",
            ]
            assert {c["frame_seq"] for c in d.commands} == {1}
            assert len(d.sent("input_image_buffer.append")) == 1
            assert not any(k == "ax.query" for k, _ in d.messages)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "takeover", "target", "display", "failure"])
def test_native_parallel_calls_wait_for_ack_and_recheck_each_target(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch) as d:
            d.ack = False
            d.peer.push(
                "response.function_call_arguments.done",
                response_id="old",
                items=[
                    dict(name="act", call_id=cid, arguments=json.dumps(dict(view=1, line=line)))
                    for cid, line in [("a", "click 20 20"), ("b", "click 80 60")]
                ],
            )
            await until(lambda: d.commands)
            assert [c["line"] for c in d.commands] == ["click 20 20 left"]
            first = d.commands[0]["cmd_id"]
            d.ack = True
            if change == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[first]))
                await until(lambda: d.sent("response.cancel"))
                assert len(d.commands) == 1
                assert not d.sent("conversation.item.create")
                return
            if change in ("display", "target"):
                d.s.media(frame(2, "blue" if change == "target" else "red"))
                await d.s.receive(control("media.frame.meta", seq=2, display=int(change == "display"), scale=1.0))
            d.s.resolve(first, {"ok": change != "failure", "error": "stale_target"})
            assert (await d.result("a"))["ok"] is (change != "failure")
            assert (await d.result("b"))["ok"] is (change == "none")
            assert len(d.commands) == (2 if change == "none" else 1)
            if change == "none":
                assert d.commands[1]["line"] == "click 80 60 left"
            assert len(d.sent("conversation.item.create")) == 1

    asyncio.run(run())


def test_inspect_does_not_pair_old_controls_with_a_new_view(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            d.s.capabilities.add("ax.query")
            query = d.s.ax_query

            async def refresh():
                elements = await query()
                await d.picture(2, "blue")
                await until(lambda: d.s.live._views[-1].view.seq == 2)
                return elements

            monkeypatch.setattr(d.s, "ax_query", refresh)
            d.call("refresh", "inspect")
            result = await d.result("refresh")
            assert result["error"] == "stale_view" and result["latest_view"] == 2
            assert "controls" not in result and not d.commands

    asyncio.run(run())


def test_inspect_ignores_animation_but_cannot_authorize_changed_pixels(monkeypatch):
    from io import BytesIO
    from PIL import Image, ImageDraw

    async def run():
        async with desktop(monkeypatch) as d:
            d.s.capabilities.add("ax.query")
            image = Image.new("RGB", (128, 96), "red")
            ImageDraw.Draw(image).rectangle((61, 4, 69, 12), fill="white")
            buf = BytesIO()
            image.save(buf, "JPEG")
            d.s.media(HEADER.pack(1, 0.6, 2) + buf.getvalue())
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            d.call("i", "inspect", query="保存")
            result = await d.result("i")
            assert result["ok"] and result["seq"] == 1
            assert result["controls"] == [dict(role="AXButton", name="保存", x=30, y=15)]
            d.call("a", view=1, line="click 30 15")
            assert (await d.result("a"))["ok"]
            d.call("b", view=1, line="click 65 8")
            assert not (await d.result("b"))["ok"]
            assert len(d.commands) == 1
            assert sum(k == "ax.query" for k, _ in d.messages) == 1

    asyncio.run(run())


def test_pixel_batch_stops_on_denial_and_checks_send_button(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive", target_app="Canvas") as d:
            d.s.elements.receive(
                dict(
                    table="t1",
                    frame_seq=1,
                    frame=[128, 96],
                    elements=[dict(n=1, role="AXButton", title="Send", x=10, y=10, w=20, h=20)],
                )
            )
            d.call("a", view=1, lines=["move 20 20", "click 20 20", "click 80 60"])
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for kind, data in d.messages if kind == "confirm.request")
            assert "click 20 20" in req["summary"] and not req.get("voice")
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=False))
            result = await d.result("a")
            assert not result["ok"] and len(result["done"]) == 2
            assert [c["line"] for c in d.commands] == ["move 20 20"]

    asyncio.run(run())


@pytest.mark.parametrize("table", ["absent", "empty", "late"])
def test_direct_click_distinguishes_a_canvas_from_outdated_safety_data(monkeypatch, table):
    async def run():
        async with desktop(monkeypatch, "drive", target_app="Canvas") as d:
            if table != "absent":
                d.s.elements.receive(dict(table="t0", frame_seq=int(table == "empty"), frame=[128, 96], elements=[]))
            d.call("click", view=1, line="click 20 20")
            await until(lambda: d.commands or any(k == "confirm.request" for k, _ in d.messages))
            requests = [data for kind, data in d.messages if kind == "confirm.request"]
            if table == "late":
                assert not d.commands and len(requests) == 1
                d.s.elements.receive(
                    dict(
                        table="t1",
                        frame_seq=1,
                        frame=[128, 96],
                        elements=[dict(n=1, role="AXButton", title="Send", x=10, y=10, w=20, h=20)],
                    )
                )
                await d.s.receive(control("confirm.reply", confirm_id=requests[0]["confirm_id"], approved=False))
                assert not (await d.result("click"))["ok"] and not d.commands
            else:
                assert (await d.result("click"))["ok"] and not requests
                assert [c["line"] for c in d.commands] == ["click 20 20 left"]
            assert not any(k == "ax.query" for k, _ in d.messages)

    asyncio.run(run())


def test_pixel_batch_refuses_malformed_or_oversized_input_before_posting(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            for index, args in enumerate(
                [
                    dict(line="click 20 20", lines=["click 80 60"]),
                    dict(lines=["click 20 20", "click 80 60\npress enter"]),
                    dict(lines=["click 20 20", 1]),
                    dict(lines=["click 20 20"] * (ACT_LINE_LIMIT + 1)),
                    dict(lines=[]),
                ]
            ):
                d.call(str(index), view=1, **args)
                assert not (await d.result(str(index)))["ok"]
            assert not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_movement_does_not_wait_for_the_app_element_table(monkeypatch, mode):
    async def run():
        async with desktop(monkeypatch, mode, target_app="Canvas") as d:
            d.s.elements.receive(dict(table="old", frame_seq=0, frame=[128, 96], elements=[]))
            d.s.elements.wait_for = AsyncMock(side_effect=AssertionError("No element table for this view"))
            lines = ["move 20 20", "move 80 60"]
            d.call("fast", view=1, lines=lines)
            assert (await d.result("fast"))["ok"]
            assert [c["line"].split()[0] for c in d.commands] == [line.split()[0] for line in lines]
            assert not any(k == "ax.query" for k, _ in d.messages)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["takeover", "changed", "display"])
def test_interrupting_a_single_tool_batch_drops_the_remaining_lines(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch) as d:
            d.ack = False
            d.call("a", view=1, lines=["click 20 20", "drag 40 40 80 60"])
            await until(lambda: d.commands)
            first = d.commands[0]["cmd_id"]
            d.ack = True
            if change == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[first]))
                await until(lambda: d.sent("response.cancel"))
                assert not d.sent("conversation.item.create")
            else:
                d.s.media(frame(2, "blue" if change == "changed" else "red"))
                await d.s.receive(control("media.frame.meta", seq=2, display=int(change == "display"), scale=1.0))
                d.s.resolve(first, {"ok": True})
                result = await d.result("a")
                assert not result["ok"] and "click 20 20" in result["done"][0]
            assert [c["line"] for c in d.commands] == ["click 20 20 left"]

    asyncio.run(run())


def test_grid_batch_and_raw_pixels_have_distinct_units_without_ax(monkeypatch):
    import base64
    from io import BytesIO

    from PIL import Image

    async def run():
        async with desktop(monkeypatch) as d:
            # Measure the sent image independently of the command translator.
            with Image.open(BytesIO(base64.b64decode(d.sent("input_image_buffer.append")[0]["image"]))) as im:
                w, h = im.size
            assert (w, h) == (128, 96)
            for i, line in enumerate(["click -1 20", "move 1001 0", "click 900 -1", "drag 10 20 100 1001"]):
                d.call(str(i), view=1, commands=["move 10 10", line])
                assert not (await d.result(str(i)))["ok"]
            d.call("mixed", view=1, commands=["move 10 10"], lines=["move 20 20"])
            assert not (await d.result("mixed"))["ok"] and not d.commands
            d.call("visual", view=1, commands=["click 100 200", "drag 100 200 200 300"])
            assert (await d.result("visual"))["ok"]
            d.call("pixels", view=1, lines=["click 100 20", "drag 100 20 90 30"])
            assert (await d.result("pixels"))["ok"]
            d.call("annotation", "draw", view=1, commands=["line 100 200 200 300"])
            assert (await d.result("annotation"))["ok"]
            coords = f"{w // 10} {h // 5} {w // 5} {3 * h // 10}"
            assert [c["line"] for c in d.commands] == [
                f"click {w // 10} {h // 5} left",
                f"drag {coords}",
                "click 100 20 left",
                "drag 100 20 90 30",
                f"line {coords}",
            ]
            assert not any(kind == "ax.query" for kind, _ in d.messages)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["same", "missing", "display"])
def test_act_waits_for_split_frame_metadata(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch) as d:
            d.s.displays = {0: {}, 1: {}}
            d.s.media(frame(2, "red"))
            d.call("a", view=1, line="click 30 40")
            await until(lambda: d.s.live._tool_tasks)
            assert not d.commands
            if change != "missing":
                await d.s.receive(control("media.frame.meta", seq=2, display=int(change == "display"), scale=1.0))
            assert (await d.result("a"))["ok"] is (change == "same")
            assert len(d.commands) == int(change == "same")

    asyncio.run(run())


def test_native_heartbeat_skips_identical_pixels_but_sends_actual_changes(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            d.s.media(frame(2, "red"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            await until(lambda: d.s.live.diagnostics()["duplicate_frames_skipped"] == 1)
            assert len(d.sent("input_image_buffer.append")) == 1
            d.call("old", "cua_run_code", view=1, code="cua.click(60,250);")
            assert (await d.result("old"))["ok"]
            await d.picture(3, "blue")
            assert [f["frame_id"] for f in d.sent("input_image_buffer.append")] == ["frame_1", "frame_3"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["stable", "animation", "changed_back", "gap", "expired"])
def test_slow_native_click_checks_the_entire_view_lifetime(monkeypatch, change):
    from io import BytesIO

    from PIL import Image, ImageDraw

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            agent = d.s.live
            # Replay 4 local captures and 2 sent VIEWs per second for 3 s.
            original = agent._views[-1]
            for seq in range(2, 14):
                if seq == 3 and change == "gap":
                    continue
                raw = frame(seq, "blue" if seq == 2 and change == "changed_back" else "red")
                if change == "animation":
                    image = Image.new("RGB", (128, 96), "red")
                    ImageDraw.Draw(image).rectangle((100, 0, 120, 10), fill="white" if seq % 2 else "black")
                    buf = BytesIO()
                    image.save(buf, "JPEG")
                    raw = raw[: HEADER.size] + buf.getvalue()
                d.s.media(raw)
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
                if seq % 2:
                    f = d.s.ring.newest()
                    view = agent._encoder.encode(f, d.s.displays, private=False)
                    agent._remember_view(type(original)(view, f, original.scope, original.focus))
            original.frame.t -= 6 if change == "expired" else 3
            d.call("slow", "cua_run_code", view=1, code="cua.click(60,250);")
            result = await d.result("slow")
            assert result["ok"] == (change in {"stable", "animation"}), result
            if result["ok"]:
                assert [c["frame_seq"] for c in d.commands] == [13]
            else:
                assert not d.commands

    asyncio.run(run())


@pytest.mark.parametrize("change", ["stable", "changed_back", "expired"])
def test_identical_frames_can_bridge_ring_eviction_but_never_a_change_or_timeout(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch) as d:
            original = d.s.ring.newest()
            for seq in range(2, 5):
                d.s.media(frame(seq, "blue" if change == "changed_back" and seq == 2 else "red"))
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
            await d.picture(5)
            await d.picture(6)
            for seq in range(7, 11):
                d.s.media(frame(seq, "red"))
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
            assert all(f is not original for f in d.s.ring.latest(d.s.cfg.ring_size))
            if change == "expired":
                original.t -= 6
            d.call("a", view=1, line="click 30 40")
            reply = await d.result("a")
            assert reply["ok"] is (change == "stable")
            if change == "stable":
                assert len(d.commands) == 1 and d.commands[0]["frame_seq"] == 10
            else:
                assert not d.commands and reply["error"] == "stale_view"
                reason = "view_expired" if change == "expired" else "frame_evicted"
                assert any(e.get("reason") == reason for e in d.s.live.diagnostics()["flow"])

    asyncio.run(run())


def test_late_delivery_of_a_pre_click_capture_does_not_unlock_type(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background") as d:
            d.ack = False
            d.call("input", view=1, lines=["click 30 40", 'type "synthetic-text"'])
            await until(lambda: d.commands)
            click = d.commands[0]["cmd_id"]
            d.s.resolve(click, {"ok": True, "at": 0.4, "observed": {"text_target": "bound"}})
            await until(lambda: d.s.live._click)
            d.ack = True
            for seq, captured in [(2, 0.3), (3, 0.5)]:
                d.s.media(frame(seq, "blue"))
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0, captured=captured))
                await until(lambda seq=seq: d.s.live._views[-1].view.seq == seq)
            assert (await d.result("input"))["ok"]
            assert [c["frame_seq"] for c in d.commands] == [1, 3]

    asyncio.run(run())


@pytest.mark.parametrize("extra_caps", [(), ("input.bound_type",), ("input.private_click", "input.bound_type")])
def test_windows_seed_action_cannot_consume_a_bound_field_receipt(monkeypatch, extra_caps):
    as_brain_host(monkeypatch, "windows")

    async def run():
        async with desktop(
            monkeypatch,
            "background",
            target_app="FixtureApp",
            platform="windows",
            capabilities=("ax.elements", *extra_caps),
        ) as d:
            d.s.capture_mode = "app"
            await d.picture(2)
            d.ack = False
            d.call("input", view=2, lines=["click 30 40", 'type "synthetic-text"'])
            await until(lambda: d.commands)
            click = d.commands[0]["cmd_id"]
            observed = {"via": "pid-events", "text_target": "bound", "text_caret": [30, 40, 1, 12]}
            d.s.resolve(click, {"ok": True, "at": 0.4, "observed": observed})
            await until(lambda: d.s.live._click)
            d.ack = True
            d.s.media(frame(3, "blue"))
            await d.s.receive(control("media.frame.meta", seq=3, display=0, scale=1.0, captured=0.5))
            assert not (await d.result("input"))["ok"]
            assert [item["line"].split()[0] for item in d.commands] == ["click"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["stable", "focus_lost", "takeover", "display", "unbound"])
def test_same_call_type_requires_a_client_bound_click_and_new_view(monkeypatch, change):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background") as d:
            d.ack = False
            d.call("input", view=1, lines=["click 30 40", 'type "synthetic-text"', "press tab"])
            await until(lambda: d.commands)
            click = d.commands[0]["cmd_id"]
            observed = {} if change == "unbound" else {"text_target": "bound"}
            d.s.resolve(click, {"ok": True, "at": 0.4, "observed": observed})
            await until(lambda: d.s.live._click)
            assert len(d.commands) == 1
            if change == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[]))
                await until(lambda: d.sent("response.cancel"))
                await d.picture(2)
                assert len(d.commands) == 1
                return
            if change == "display":
                d.s.media(frame(2, "blue"))
                await d.s.receive(control("media.frame.meta", seq=2, display=1, scale=1.0))
                await until(lambda: len(d.sent("input_image_buffer.append")) >= 2)
            elif change != "unbound":
                # The ACK and frame may arrive in one host clock tick. Use the client's capture time.
                d.s.media(frame(2, "blue"))
                await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0, captured=0.5))
                await until(lambda: len(d.commands) == 2)
                assert d.commands[1]["after_click"] == click and d.commands[1]["frame_seq"] == 2
                d.ack = True
                reply = {"ok": True} if change == "stable" else {"ok": False, "error": "focus_unverified"}
                d.s.resolve(d.commands[1]["cmd_id"], reply)
            result = await d.result("input")
            assert result["ok"] is (change == "stable")
            verbs = [cmd["line"].split()[0] for cmd in d.commands]
            if change == "stable":
                assert verbs == ["click", "type", "press"] and "after_click" not in d.commands[-1]
                flow = d.s.live.diagnostics()["flow"]
                for phase in ("dispatch", "ack"):
                    assert [e["verb"] for e in flow if e["event"] == phase] == verbs
            else:
                assert verbs == (["click", "type"] if change == "focus_lost" else ["click"])
            assert "synthetic-text" not in json.dumps(d.s.live.diagnostics())

    asyncio.run(run())


def test_cross_call_click_does_not_certify_a_text_destination(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            d.call("focus", view=1, line="click 30 40")
            assert (await d.result("focus"))["ok"]
            d.call("text", view=1, line='type "hello"')
            assert not (await d.result("text"))["ok"]
            assert len(d.commands) == 1
            await d.picture(2)
            d.call("heartbeat", view=2, line='type "hello"')
            assert not (await d.result("heartbeat"))["ok"]
            await d.picture(3, "blue")
            d.call("correct", view=3, line='type "hello"')
            assert (await d.result("correct"))["ok"]
            assert [c["line"] for c in d.commands] == ["click 30 40 left", 'type "hello"']

    asyncio.run(run())


@pytest.mark.parametrize("when", ["correct", "early_answer", "keep_listening"])
def test_correction_only_supersedes_the_reply_before_speech(monkeypatch, when):
    async def run():
        async with desktop(monkeypatch) as d:
            asr = "conversation.item.input_audio_transcription."
            d.call("start", view=1, line="move 20 20")
            assert (await d.result("start"))["ok"]
            d.peer.push(asr + "started")
            if when == "early_answer":
                d.peer.push("response.created", response_id="new")
            text = "不对，换成左边的窗口" if when != "keep_listening" else "接着改一下标题"
            d.peer.push(asr + "completed", transcript=text)
            await until(lambda: any(k == "live.transcript" and v["text"] == text for k, v in d.messages))
            if when == "correct":
                d.call("late", view=1, line="click 20 20")
                await d.picture(2, "blue")
                # No extra ASR event or user utterance needed.
                d.peer.push("response.created", response_id="new")
            d.call(
                "now",
                rid="old" if when == "keep_listening" else "new",
                view=2 if when == "correct" else 1,
                line="move 40 30",
            )
            assert (await d.result("now"))["ok"]
            assert [c["line"] for c in d.commands] == ["move 20 20", "move 40 30"]
            assert not d.sent("response.cancel")

    asyncio.run(run())


def test_repeated_keys_need_progress_not_just_a_new_view_number(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            keys = ["press down", "press up"] * 4
            d.call("normal", view=1, lines=keys)
            assert (await d.result("normal"))["ok"]
            await d.picture(2)
            d.call("loop", view=2, line="press down")
            assert not (await d.result("loop"))["ok"]
            await d.picture(3, "blue")
            d.call("moved", view=3, line="press down")
            assert (await d.result("moved"))["ok"]
            assert len(d.commands) == len(keys) + 1

    asyncio.run(run())


def test_partial_correction_cuts_an_unfinished_batch_before_asr_final(monkeypatch):
    async def run():
        async with desktop(monkeypatch) as d:
            asr = "conversation.item.input_audio_transcription."
            d.ack = False
            d.call("batch", view=1, lines=["click 20 20", "click 50 20"])
            await until(lambda: len(d.commands) == 1)
            d.peer.push(asr + "started")
            d.peer.push(asr + "delta", delta="改一")
            d.peer.push(asr + "delta", delta="下，别点")
            await until(lambda: any(k == "live.activity" and v.get("cancel_actions") for k, v in d.messages))
            assert d.s.live.backend.response_id == "old"
            assert d.s.live.diagnostics()["events"][asr + "completed"] == 0
            d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
            d.ack = True
            await d.picture(2)
            d.peer.push("response.created", response_id="next")
            d.peer.push(asr + "completed", transcript="改一下，别点右边了，往左移动")
            d.call("new", rid="next", view=2, line="move 10 40")
            assert (await d.result("new"))["ok"]
            assert [c["line"] for c in d.commands] == ["click 20 20 left", "move 10 40"]
            assert not d.sent("response.cancel")
            assert not any(v.get("interrupted") for k, v in d.messages if k == "live.activity")

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["single", "shared", "private", "different_times"])
def test_only_explicit_simultaneous_screen_groups_can_send_read_only_views(monkeypatch, mode):
    async def run():
        async with desktop(monkeypatch) as d:
            d.s.displays = {0: {}, 1: {}}
            if mode != "single":
                d.s.capabilities.add("live.shared-displays")
            if mode == "private":
                d.s.capture_mode = "app"
                d.s.target_app = "Private"
            for seq, display in ((2, 1), (3, 0)):
                stamp = 0.1 * seq if mode == "different_times" else 0.1
                d.s.media(HEADER.pack(1, stamp, seq) + frame(seq, "green")[HEADER.size :])
                await d.s.receive(control("media.frame.meta", seq=seq, display=display, scale=1.0))
            images = "input_image_buffer.append"
            await until(lambda: d.sent(images)[-1]["frame_id"] == "frame_3")
            ids = [m["frame_id"] for m in d.sent(images)][1:]
            assert ids == (["frame_2", "frame_3"] if mode == "shared" else ["frame_3"])
            d.call("metadata", "inspect")
            assert (await d.result("metadata"))["latest_view"] == 3
            d.call("other", view=2, line="move 10 10")
            assert not (await d.result("other"))["ok"] and not d.commands
            d.call("current", view=3, line="move 10 10")
            assert (await d.result("current"))["ok"]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["same", "display", "pixels", "missing"])
def test_confirmation_waits_for_split_frame_metadata(monkeypatch, change):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            d.s.displays = {0: {}, 1: {}}
            d.call("send", view=1, line="press enter")
            await until(lambda: any(k == "confirm.request" for k, _ in d.messages))
            req = next(data for k, data in d.messages if k == "confirm.request")
            # The watcher wakes for frame 2 when frame 3 has only delivered its JPEG.
            d.s.media(frame(2, "red"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            d.s.media(frame(3, "blue" if change == "pixels" else "red"))
            await asyncio.sleep(0.02)
            assert not d.commands
            if change != "missing":
                await d.s.receive(control("media.frame.meta", seq=3, display=int(change == "display"), scale=1.0))
            await d.s.receive(control("confirm.reply", confirm_id=req["confirm_id"], approved=True))
            result = await d.result("send")
            assert result["ok"] == (change == "same")
            assert [cmd["line"] for cmd in d.commands] == (["press enter"] if change == "same" else [])

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["input.text.append", "answer.insert"])
def test_manual_request_after_takeover_is_acknowledged_before_dispatch(monkeypatch, kind):
    async def run():
        async with desktop(monkeypatch) as d:
            await d.s.live.takeover()
            seen = []

            async def dispatch(text, **kwargs):
                seen.append((text, d.messages[-1]))

            monkeypatch.setattr(d.s, "start" if kind == "input.text.append" else "insert_answer", dispatch)
            await d.s.receive(control(kind, text="fixture"))
            assert seen == [("fixture", ("live.activity", {"who": "user", "active": False, "manual_input": True}))]
            assert not d.commands and d.s.live is not None

    asyncio.run(run())


def test_frames_remember_sent_view_when_newer_frame_meta_arrives_after_send(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            d.s.displays = {0: {}}
            sent = d.peer.send
            sending = asyncio.Event()
            release = asyncio.Event()

            async def delay(raw):
                if json.loads(raw).get("frame_id") == "frame_2":
                    sending.set()
                    await release.wait()
                await sent(raw)

            d.peer.send = delay
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            await asyncio.wait_for(sending.wait(), 2)
            # Frame 3 JPEG arrives while frame 2 is in flight, before frame 3 metadata.
            d.s.media(frame(3, "blue"))
            release.set()

            async def deliver_meta():
                await asyncio.sleep(0.015)
                await d.s.receive(control("media.frame.meta", seq=3, display=0, scale=1.0))

            meta_task = asyncio.create_task(deliver_meta())
            await until(lambda: any(v.view.seq == 2 for v in d.s.live._views))
            await meta_task
            d.call("click2", "cua_run_code", view=2, code="cua.click(100, 200);")
            assert (await d.result("click2"))["ok"]
            assert [c["frame_seq"] for c in d.commands] == [3]

    asyncio.run(run())


def test_named_click_tolerates_prior_hover_pixel_change_but_numeric_still_checks(monkeypatch):
    from io import BytesIO
    from PIL import Image, ImageDraw

    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "ax.query"}) as d:
            # Simulate hover highlight over the "保存" button at (30, 15) after VIEW 1.
            img = Image.new("RGB", (128, 96), "red")
            ImageDraw.Draw(img).rectangle((22, 8, 38, 22), fill="white")
            buf = BytesIO()
            img.save(buf, "JPEG")
            d.s.media(HEADER.pack(1, 0.5, 2) + buf.getvalue())
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            # Named click resolves fresh via AX on frame 2 and succeeds; numeric click on the
            # changed region in the same batch must still reject stale VIEW 1 pixels.
            d.call("batch", "cua_run_code", view=1, code='await cua.click("保存"); await cua.click(235, 157);')
            result = await d.result("batch")
            assert not result["ok"]
            assert len(d.commands) == 1
            assert d.commands[0]["line"] == "click 30 15"

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["blink", "scene_change"])
def test_jev_verify_effect_keeps_verdict_through_minor_blink_but_drops_scene_change(monkeypatch, kind):
    from io import BytesIO
    from PIL import Image, ImageDraw

    async def run():
        monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
        reply = {
            "answers": {
                "step_done": {"type": "noul", "noul": 0.95},
                "needs_replan": {"type": "noul", "noul": 0.05},
            }
        }
        in_flight = asyncio.Event()
        proceed = asyncio.Event()

        async def slow_request(self, questions, evidence, images):
            in_flight.set()
            await proceed.wait()
            return reply

        monkeypatch.setattr("freefall.decide.jev.JevDecider._request", slow_request)
        async with desktop(monkeypatch, "background", capabilities={"seed.direct", "seed.jev"}) as d:
            d.call("a", "cua_run_code", view=1, code='cua.press("tab");', description="focus moved")
            await until(lambda: len(d.commands) == 1 and d.s.live.last_act_t is not None)
            await asyncio.sleep(0.12)
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0))
            await asyncio.wait_for(in_flight.wait(), 2)
            if kind == "blink":
                img = Image.new("RGB", (128, 96), "blue")
                ImageDraw.Draw(img).rectangle((2, 2, 5, 5), fill="white")
                buf = BytesIO()
                img.save(buf, "JPEG")
                d.s.media(HEADER.pack(1, 0.7, 3) + buf.getvalue())
            else:
                d.s.media(frame(3, "green"))
            await d.s.receive(control("media.frame.meta", seq=3, display=0, scale=1.0))
            proceed.set()
            result = await d.result("a")
            assert result["ok"]
            assert result["effect"] == ("observed" if kind == "blink" else "unknown")

    asyncio.run(run())


def test_duplicate_skipped_frames_preserve_evidence_across_ring_eviction(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "background", capabilities={"seed.direct"}) as d:
            for seq in range(2, 12):
                d.s.media(frame(seq, "red"))
                await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))
                await asyncio.sleep(0.005)
            d.call("still_valid", "cua_run_code", view=1, code="cua.click(60, 250);")
            result = await d.result("still_valid")
            assert result["ok"], result
            assert [c["frame_seq"] for c in d.commands] == [11]

    asyncio.run(run())


def test_scaled_grid_goes_straight_to_capture_but_legacy_pixels_still_use_view(monkeypatch):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (3024, 1964), "black").save(buf, "JPEG")
    monkeypatch.setitem(globals(), "frame", lambda seq, color: HEADER.pack(1, 0.5, seq) + buf.getvalue())

    async def run():
        async with desktop(monkeypatch) as d:
            d.call("scaled", "cua_run_code", view=1, code="cua.click(500,908); cua.drag(120,462,808,992)")
            assert (await d.result("scaled"))["ok"]
            d.call("legacy", view=1, lines=["click 0 0"])
            assert (await d.result("legacy"))["ok"]
            assert [cmd["line"] for cmd in d.commands] == [
                "click 1512 1783 left",
                "drag 362 907 2443 1948",
                "click 1 1 left",
            ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "size,code,expected",
    [
        ((1280, 831), "await cua.click(500, 905);", "click 640 752 left"),
        ((800, 1100), "await cua.click(216, 111);", "click 172 122 left"),
    ],
)
def test_inspect_keeps_view_for_visual_click_when_ax_fails(monkeypatch, size, code, expected):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", size, "black").save(buf, "JPEG")
    monkeypatch.setitem(globals(), "frame", lambda seq, color: HEADER.pack(1, 0.5, seq) + buf.getvalue())

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct", "ax.query"}) as d:
            monkeypatch.setattr(d.s, "ax_query", AsyncMock(side_effect=TimeoutError))
            d.call("read", "inspect")
            info = await d.result("read")
            assert info["ok"] and info["latest_view"] == 1
            assert info["ax"] == "unavailable" and info["controls"] == []
            d.call("click", "cua_run_code", view=info["latest_view"], code=code)
            assert (await d.result("click"))["ok"]
            assert [cmd["line"] for cmd in d.commands] == [expected]

    asyncio.run(run())


@pytest.mark.parametrize(
    "grid_x,center,half_width,expected",
    [
        (500, (640, 755), 17, ["click 640 755 left"]),  # inside
        (500, (640, 770), 17, ["click 640 770 left"]),  # subpixel gap at edge
        (500, (640, 774), 17, []),  # well outside rounding error
        (500, (665, 809), 17, []),  # next row
        (500, (680, 752), 17, []),  # adjacent column
        (500, (674, 752), 17, []),  # touching buttons
        (508, (674, 752), 17, []),  # original point near the edge
        (500, (697, 752), 40, []),  # wider neighbor
        (500, (640, 718), 17, []),  # above
        (500, (606, 752), 17, []),  # left
    ],
)
def test_refinement_requires_the_box_at_the_hint(monkeypatch, grid_x, center, half_width, expected):
    from io import BytesIO

    from PIL import Image

    w, h = 1280, 831
    buf = BytesIO()
    Image.new("RGB", (w, h), "black").save(buf, "JPEG")
    monkeypatch.setitem(globals(), "frame", lambda seq, color: HEADER.pack(1, 0.5, seq) + buf.getvalue())
    x, y = center
    box = dict(left=(x - half_width) / w, top=(y - 17) / h, right=(x + half_width) / w, bottom=(y + 17) / h)
    answer = dict(type="box", confidence=0.99, box=box)
    request = AsyncMock(return_value={"answers": {"target": answer}})
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
    monkeypatch.setattr("freefall.decide.jev.JevDecider._request", request)

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct", "seed.jev"}) as d:
            d.call("a", "cua_run_code", view=1, code=f"await cua.click({grid_x}, 905);", target="play")
            result = await d.result("a")
            request.assert_awaited_once()
            assert [cmd["line"] for cmd in d.commands] == expected
            assert result["ok"] == bool(expected)
            if not expected:
                assert "target_unverified" in str(result)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize("change", ["stable", "gap", "focus", "reverted", "expired", "stalled", "missing_meta"])
def test_live_double_after_slow_gate_requires_continuous_proof(monkeypatch, mode, change):
    async def run():
        async with desktop(monkeypatch, mode, target_app="Canvas") as d:
            original_label = d.s.label
            source = d.s.ring.newest()

            async def slow_gate(label, *args, **kwargs):
                await original_label(label, *args, **kwargs)
                if label != "Working" or d.s.ring.newest() is not source:
                    return
                source.t -= 5.2 if change == "expired" else 2.54
                if change == "focus":
                    d.s.state["ax_focus"] = {"role": "AXButton", "title": "Other"}
                for seq in (2, 3, 4):
                    if seq == 3 and change == "gap":
                        continue
                    d.s.media(frame(seq, "blue" if change == "reverted" and seq == 3 else "red"))
                    if change != "stalled":
                        d.s.ring.newest().t -= (4 - seq) * 0.84
                    if change != "missing_meta" or seq != 3:
                        await d.s.receive(control("media.frame.meta", seq=seq, display=0, scale=1.0))

            monkeypatch.setattr(d.s, "label", slow_gate)
            d.call("late", view=1, line="double 30 15")
            result = await d.result("late")
            if change == "stable":
                assert result["ok"]
                assert [(c["frame_seq"], c["mode"]) for c in d.commands] == [(4, mode)]
                assert d.commands[0]["target"] == {"x": 30, "y": 15, "display": 0}
            else:
                assert not result["ok"]
                assert not d.commands

    asyncio.run(run())


@pytest.mark.parametrize(
    "platform, mode, target, opens",
    [
        ("macos", "drive", None, True),
        ("macos", "background", "Fixture", False),
        (None, "background", None, False),
        ("windows", "drive", None, False),
        ("linux", "background", None, False),
    ],
)
def test_seed_open_examples_match_the_session(monkeypatch, platform, mode, target, opens):
    async def run():
        monkeypatch.setenv("SEED_REALTIME_API_KEY", "offline")
        monkeypatch.setenv("ARK_API_KEY", "offline")
        d = Desktop()
        try:
            monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
            d.s.mode, d.s.platform, d.s.target_app = mode, platform, target
            d.s.modes.add(mode)
            d.s.capabilities.add("draw")
            d.peer.push("session.created")
            await d.s.receive(control("live.start", provider=SEED_REALTIME))
            session = d.peer.sent[0]["session"]
            tool = next(t for t in session["tools"] if t["name"] == "cua_run_code")
            assert ("cua.open(" in tool["description"]) == opens
            assert ("cua.open(" in session["instructions"]) == opens
            key = {"macos": "cmd+f", "windows": "ctrl+f", "linux": "ctrl+f"}.get(platform, "tab")
            assert f'cua.press("{key}")' in tool["description"]
            assert tool["parameters"]["required"] == ["view", "code"]
            assert not d.commands
        finally:
            try:
                d.peer.push("session.closed")
                await d.s.live_stop()
            finally:
                await d.s.close()

    asyncio.run(run())
