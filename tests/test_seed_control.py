import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.config import ARK_SEED, SEED_REALTIME, Config
from freefall.live import seed_realtime as seed
from freefall.live.agent import ACT_LINE_LIMIT
from freefall.server.session import HEADER, Session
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
async def desktop(monkeypatch, mode="dry-run", target_app=None):
    d = Desktop()
    monkeypatch.setenv("SEED_REALTIME_API_KEY", "offline")
    monkeypatch.setenv("ARK_API_KEY", "offline")
    monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
    d.s.mode = mode
    d.s.target_app = target_app
    d.s.modes.add(mode)
    d.s.consent = mode == "drive"
    d.s.capabilities.add("draw")
    d.peer.push("session.created")
    await d.s.receive(control("live.start", provider=SEED_REALTIME))
    try:
        d.s.media(HEADER.pack(2, 0, 1) + bytes(1920))
        await d.picture(1)
        d.peer.push("response.created", response_id="old")
        yield d
    finally:
        d.peer.push("session.closed")
        await d.s.live_stop()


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
            assert {"inspect", "act", "draw"} <= {t["name"] for t in tools}
            d.s.capabilities.add("ax.query")
            d.call("read", "inspect", query="保存")
            info = await d.result("read")
            assert info["controls"] == [dict(role="AXButton", name="保存", x=30, y=15)]
            assert "private" not in str(info)
            for cid, args in [
                ("no-id", dict(line="click 30 15")),
                ("unknown", dict(view=3, line="click 30 15")),
                ("footer", dict(view=1, line="click 30 96")),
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


def test_guide_can_annotate_but_cannot_click(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "guide") as d:
            assert "open_app" not in {t["name"] for t in d.peer.sent[0]["session"]["tools"]}
            d.call("open", "open_app", app="飞书")
            assert not (await d.result("open"))["ok"]
            d.call("ink", "draw", view=1, line="circle 30 30 10")
            assert (await d.result("ink"))["ok"]
            d.call("click", view=1, line="click 30 30")
            assert not (await d.result("click"))["ok"]
            assert [c["line"] for c in d.commands] == ["circle 30 30 10"]

    asyncio.run(run())


@pytest.mark.parametrize("api", ["open_app", "commands", "lines"])
def test_seed_can_open_named_app_then_waits_for_its_view(monkeypatch, api):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            assert "open_app" in {t["name"] for t in d.peer.sent[0]["session"]["tools"]}
            d.ack = False
            if api == "open_app":
                d.call("open", "open_app", app="飞书")
            else:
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
        assert recent[0]["outcome"] == "ok"
        assert "stale_view" in {e["outcome"] for e in recent}
        assert "app_not_in_front" in {e["outcome"] for e in recent}
        for secret in ("飞书", "Lark", "synthetic-recipient", "private", "cmd+f"):
            assert secret not in json.dumps(metrics, ensure_ascii=False)

    asyncio.run(run())


def test_open_app_rejects_paths_links_injection_and_missing_client_target(monkeypatch):
    async def run():
        async with desktop(monkeypatch, "drive") as d:
            for i, bad in enumerate(
                ("", None, 42, "https://example.org", "~/Documents", 'A"\npress enter', "mailto:test@example.org")
            ):
                d.call(str(i), "open_app", app=bad)
                assert not (await d.result(str(i)))["ok"]
            d.call("link", view=1, lines=['open "https://example.org"'])
            assert not (await d.result("link"))["ok"] and not d.commands
            d.ack = False
            d.call("missing", "open_app", app="MissingName")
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
            assert "lines" in tools["act"]["parameters"]["properties"]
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


@pytest.mark.parametrize("mode", ["drive", "dry-run"])
def test_movement_does_not_wait_for_the_app_element_table(monkeypatch, mode):
    async def run():
        async with desktop(monkeypatch, mode, target_app="Canvas") as d:
            d.s.elements.receive(dict(table="old", frame_seq=0, frame=[128, 96], elements=[]))
            d.s.elements.wait_for = AsyncMock(side_effect=AssertionError("No element table for this view"))
            lines = ["move 20 20", "move 80 60"]
            if mode == "dry-run":
                lines += ["click 20 20", "drag 80 60 40 30"]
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
            # This tiny canvas has both right padding and a footer. Measure
            # the sent image, independently of the command translator.
            with Image.open(BytesIO(base64.b64decode(d.sent("input_image_buffer.append")[0]["image"]))) as im:
                w, h = im.size
            assert w > 128 and h > 96
            for i, line in enumerate(["click -1 20", "move 1001 0", "click 900 20", "drag 10 20 100 999"]):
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
