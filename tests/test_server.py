"""No TCP, external services or real OS input. Exercise actual WebSocket frames."""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from mcp.shared.memory import create_connected_server_and_client_session

from brain_host import as_brain_host
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.config import Config
from freefall.mcp import build
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER, Session
from freefall.server.dispatch import WireGate, WireSink, stale
from freefall.commands import parse_line

# Use a shortcut that triggers the real platform's confirmation rule.
# A Mac delete shortcut the gate always asks about; the tests using it run as a
# Mac brain (brain_host.as_brain_host), on every runner.
DELETE = "press cmd+delete"


def frame(seq=17, color="white", size=(128, 96)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


@pytest.mark.parametrize("phase", ["active", "working"])
@pytest.mark.parametrize("change", ["same", "display", "crop", "new-display", "new-same"])
def test_instant_pointer_keeps_its_frame_mapping(phase, change):
    async def run():
        s = Session(Config(provider="fake", decider="fake", grounder=""), ws=AsyncMock())
        s.request = AsyncMock(return_value={"ok": True})
        errors = []
        delivered = False

        async def meta(seq, display, **extra):
            data = dict(seq=seq, display=display, scale=2, **extra)
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))

        async def emit(kind, **data):
            nonlocal delivered
            if kind == "error":
                errors.append(data["message"])
            active = kind == "task.updated" and data["state"] == "active"
            working = kind == "computer.label.updated" and data["label"] == "Working"
            if delivered or not (active if phase == "active" else working):
                return
            delivered = True
            if change.startswith("new-"):
                s.media(frame(18))
                await meta(18, 8 if change == "new-display" else 7)
            elif change == "crop":
                await meta(17, 7, region=[105, 55, 64, 48])
            else:
                await meta(17, 8 if change == "display" else 7)

        s.emit = emit
        try:
            displays = [dict(id=d, origin=[x, 50], width_pt=64, height_pt=48) for d, x in [(7, 100), (8, 164)]]
            await s.create(dict(mode="drive", capture="screen", displays=displays))
            s.media(frame(17))
            if change.startswith("new-"):
                await meta(17, 7)
            data = dict(text="click", pointer=dict(x=110, y=60))
            await s.receive(json.dumps(dict(type="input.text.append", data=data)))
            await s.job
            assert delivered
            if change in ("same", "new-same"):
                s.request.assert_awaited_once()
                cmd = s.request.await_args.kwargs["cmds"][0]
                assert (cmd["line"], cmd["frame_seq"], cmd["target"]["display"]) == ("click 20 20", 17, 7)
                assert not errors
            else:
                s.request.assert_not_awaited()
                assert len(errors) == 1 and "screen changed" in errors[0]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case,expected",
    [
        ("same", None),
        ("changed", "no_frame_mapping"),
        ("approval_changed", "approval_stale"),
        ("approval_late_crop", "approval_stale"),
        ("late_crop", "stale_target"),
    ],
)
def test_instant_pointer_preserves_windows_approval_and_mapping_checks(case, expected):
    from unittest.mock import Mock

    from freefall.server.dispatch import WireSink

    async def run():
        s = Session(Config(provider="fake", decider="fake", grounder=""), ws=AsyncMock())
        try:
            s.desktop = Mock()
            s.owner, s.platform, s.mode = True, "windows", "drive"
            s.modes, s.cmd_id = {"drive"}, "c_1"
            s.request = AsyncMock(return_value={"ok": True})
            s.media(frame(17))
            original = s.ring.newest()
            original.meta.update(display=7, scale=2)
            sink = WireSink(s)
            sink.instant_mapping = sink.pointer_mapping(original)
            approved = case.startswith("approval_")
            s.desktop_approval = (s.cmd_id, original) if approved else None
            if case.endswith("late_crop"):
                # Metadata can arrive on the same frame after the pointer was mapped.
                original.meta["region"] = [100, 50, 64, 48]
                seq = 17
            else:
                s.mapping_floor = 18
                s.media(frame(18, "white" if case == "same" else "red"))
                s.ring.newest().meta.update(display=7, scale=2)
                seq = 18
            result = await sink.execute(parse_line("click 20 20"), original)
            assert result.error == expected
            assert s.desktop_approval is None
            if expected is None:
                s.request.assert_awaited_once()
                item = s.request.await_args.kwargs["cmds"][0]
                assert (item["seq"], item["frame_seq"], item["line"]) == (seq, seq, "click 20 20")
            else:
                s.request.assert_not_awaited()
                if approved:
                    s.desktop.send.assert_any_call("approval_stale", cause="geometry" if seq == 17 else "pixels")
        finally:
            await s.close()

    asyncio.run(run())


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            assert event["session"] and event["id"] and event["ts"] >= 0
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data
            assert event["type"] != "computer.commands", event


@asynccontextmanager
async def client(mode="drive", **create):
    """A session from the app that started the brain (it proves the owner
    token); owner_token=None: any client of a brain started by hand (no
    owner token), which serves every local client."""
    token = create.pop("owner_token", APP_OWNER_TOKEN)
    create.pop("drive_consent", None)
    modes = create.pop("modes", ["drive", "background"])
    hub = Hub(
        Config(provider="fake", decider="fake", stt="fake:search"),
        owner_token=None if token is None else APP_OWNER_TOKEN,
    )
    if token is not None:
        create.update(owner_fields(token))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=modes,
                **create,
            )
            await until(ws, "session.created", brain="freefall/0.2")
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def ack(ws, c, ok=True):
    await send(
        ws,
        "computer.command.results",
        results=[dict(cmd_id=c["cmd_id"], at=1, ok=ok, error="" if ok else "stale_target")],
    )


def test_streaming_and_audio(monkeypatch):
    ready = asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield "click 4"
            yield " 6\n"
            await ready.wait()
            yield 'done "ok"'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        async with client() as (ws, s):
            # Not silence: the brain skips transcribing a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            await until(ws, "task.updated", title="search")
            await until(ws, "computer.safety.started")
            await until(ws, "computer.safety.finished", outcome="allow")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 17 and c["target"] == dict(x=4, y=6, display=7)
            await ack(ws, c)
            await ws.send(frame(18, "gray"))
            assert (await until(ws, "clock.report"))["disp"] >= 0
            ready.set()
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_nack_stops_pending_and_requires_fresh_frame(monkeypatch):
    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            await until(ws, "computer.commands")
            # The old frame, Stop and a new heartbeat can all share a clock tick.
            tick = s.ring.newest().t
            monkeypatch.setattr(s.clock, "now", lambda: tick)
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[])
            await until(ws, "task.updated", state="stopped")
            await until(ws, "computer.label.updated", label="Paused")
            assert not s.pending and s.job.done()
            await send(ws, "input.text.append", text="retry")
            await until(ws, "computer.label.updated", label="Thinking")
            await ws.send(frame(18))
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("fail_publish", [False, True])
def test_stop_requeues_the_other_task_and_always_sends_idle(monkeypatch, cancel, fail_publish):
    from test_protocol_spec import FakeWS

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="local"), ws=ws)
        try:
            first = s.tasks.add("same title")
            s.current = first.id
            s.user_tasks.add(first.id)
            s.tasks.done(first.id)  # The planner can mark its own task done before the run finishes.
            other = s.tasks.add(first.title)
            await s.publish_tasks()
            s.held.add("shift")
            if fail_publish:

                async def failed():
                    raise OSError("fixture failure")

                monkeypatch.setattr(s, "publish_tasks", failed)
            await s.label("Working")
            ws.text.clear()
            if cancel:
                s.job = asyncio.current_task()
                try:
                    await s._cancelled_job(first)
                finally:
                    s.job = None
            elif fail_publish:
                with pytest.raises(OSError, match="fixture failure"):
                    await s.stop()
            else:
                await s.stop()
            assert not s.held and s.current is None and s.tasks.active() is None
            assert s.tasks.get(other.id).status == "queued"
            assert ws.text[-1]["data"].get("label") == ("Listening" if cancel else "Paused")
            if not fail_publish:
                updates = [(e["data"]["task_id"], e["data"]["state"]) for e in ws.text[:-1]]
                assert updates == [(first.id, "stopped"), (other.id, "queued")]
        finally:
            await s.close()

    asyncio.run(run())


def test_a_second_stop_on_the_same_tick_requires_another_heartbeat(monkeypatch):
    async def run():
        async with client() as (_, s):
            first = s.ring.newest()
            monkeypatch.setattr(s.clock, "now", lambda: first.t)
            planner = s.brain(planning=True)
            await s.stop(notify=False)
            assert not planner.frame_ready(first)
            waiting = asyncio.create_task(s.fresh())
            await asyncio.sleep(0)
            assert not waiting.done()
            s.media(frame(18))
            assert planner.frame_ready(s.ring.newest())
            # Stop again before the first wait can clear its cutoff.
            await s.stop(notify=False)
            assert not planner.frame_ready(s.ring.newest())
            await asyncio.sleep(0)
            assert not waiting.done()
            s.media(frame(19))
            await asyncio.wait_for(waiting, 1)

    asyncio.run(run())


def test_live_interruption_can_set_a_timestamp_without_running_stop(monkeypatch):
    async def run():
        async with client() as (_, s):
            first = s.ring.newest()
            monkeypatch.setattr(s.clock, "now", lambda: first.t)
            planner = s.brain(planning=True)
            # A speech interruption can cancel its own job synchronously.
            s.fresh_after = s.clock.now()
            assert s.fresh_after == first.t
            assert not planner.frame_ready(first)
            s.media(frame(18))
            assert planner.frame_ready(s.ring.newest())
            await asyncio.wait_for(s.fresh(), 1)
            assert s.fresh_after is None

    asyncio.run(run())


def test_held_modifier_runs_without_confirmation_but_delete_asks(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background") as (ws, s):
            # Holding keys is not irreversible: no prompt (a prompt would
            # stall here until the 3 s timeout).
            lines = ["hold cmd", "press t", "release cmd"]  # cmd+t: cmd+q would ask (it quits)
            work = asyncio.create_task(s.call("act", lines=lines))
            for line in lines:
                command = (await until(ws, "computer.commands"))["cmds"][0]
                assert command["line"] == line
                await ack(ws, command)
            assert all("denied" not in r for r in await work)
            assert not s.held
            # Deleting still asks, and a no is a no.
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[-1]

    asyncio.run(run())


def test_confirmations_off_never_asks():
    async def run():
        async with client("background", confirmations=False) as (ws, s):
            assert s.confirmations is False and s.capture_mode == "screen"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == DELETE
            await ack(ws, command)
            assert (await work) == [f"{DELETE} (ok)"]

    asyncio.run(run())


def test_confirmation_denial_and_mode_validation(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive") as (ws, s):
            with pytest.raises(ValueError):
                await s.call("set_mode", mode="guide")
            await send(ws, "bad")
            await until(ws, "error")
            await s.call("set_mode", mode="background")
            await s.call("set_mode", mode="drive")
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    asyncio.run(run())


def test_frontmost_app_included_in_planner_hints():
    async def run():
        async with client() as (ws, s):
            await send(ws, "client.state", frontmost_app="Notes")
            await asyncio.sleep(0.05)
            hints = "\n".join(s.brain(planning=False).hints)
            assert "Notes" in hints

    asyncio.run(run())


@pytest.mark.parametrize(
    "text, delivery, expected",
    [
        ("click", "crop", "click 5 5"),
        ("scroll down", "crop", "scroll 5 5 0 360"),
        ("scroll down", "outside", "scroll 64 48 0 360"),
        ("scroll down", "moved", None),
        ("click", "uncropped", "click 40 0"),
        ("click", "short", None),
        ("click", "absent", None),
        ("click", "stop", None),
    ],
)
def test_private_instant_uses_its_own_first_mapping(text, delivery, expected):
    async def run():
        sent = []

        async def record(message):
            event = json.loads(message)
            if event["type"] == "task.updated" and event["data"]["state"] == "active" and delivery == "moved":
                await s.receive(frame(18))
                meta = dict(seq=18, display=7, scale=1, region=[420, 0, 128, 96])
                await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))
            if event["type"] == "computer.commands":
                (cmd,) = event["data"]["cmds"]
                sent.append((cmd["line"], cmd["frame_seq"]))
                reply = dict(results=[dict(cmd_id=cmd["cmd_id"], ok=True, at=0.5)])
                await s.receive(json.dumps(dict(type="computer.command.results", data=reply)))
                if cmd["line"].startswith("scroll"):
                    await s.receive(HEADER.pack(1, 0.6, 18) + frame(18, "gray")[HEADER.size :])
                    meta = dict(seq=18, display=7, scale=1, region=[400, 0, 128, 96], captured=0.6)
                    await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))

        s = Session(Config(provider="fake", decider="fake"), ws=SimpleNamespace(send=record))
        try:
            display = dict(id=7, origin=[0, 0], width_pt=1280, height_pt=960)
            await s.create(dict(mode="drive", capture="app", target_app="Fixture", displays=[display]))
            await s.receive(frame(17))
            x = 50 if delivery in ("outside", "moved") else 405
            data = dict(text=text, pointer=dict(x=x, y=5))
            await s.receive(json.dumps(dict(type="input.text.append", data=data)))
            # Let the job enter its first wait without depending on a delay.
            checkpoint = asyncio.Event()
            asyncio.get_running_loop().call_soon(checkpoint.set)
            await checkpoint.wait()
            assert not sent
            if delivery == "stop":
                await s.stop()
            if delivery != "absent":
                meta = dict(seq=17, display=7, scale=1)
                if delivery != "uncropped":
                    meta["region"] = [400, 0, 128] if delivery == "short" else [400, 0, 128, 96]
                await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))
            if delivery != "stop":
                await asyncio.wait_for(s.job, 1)
            assert sent == ([(expected, 17)] if expected else [])
            assert (await s.call("tasks"))[0]["state"] == ("done" if expected else "stopped")
        finally:
            await s.close()

    asyncio.run(run())


def test_rejected_followup_cannot_move_an_instant_waiting_for_its_first_frame():
    async def run():
        sent = []

        async def record(message):
            event = json.loads(message)
            if event["type"] == "computer.commands":
                (cmd,) = event["data"]["cmds"]
                sent.append(cmd)
                reply = dict(results=[dict(cmd_id=cmd["cmd_id"], ok=True, at=0.5)])
                await s.receive(json.dumps(dict(type="computer.command.results", data=reply)))
                if cmd["line"].startswith("scroll"):
                    await s.receive(HEADER.pack(1, 0.6, 18) + frame(18, "gray")[HEADER.size :])
                    meta = dict(seq=18, display=7, scale=1, region=[400, 0, 128, 96], captured=0.6)
                    await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))

        s = Session(Config(provider="fake", decider="fake"), ws=SimpleNamespace(send=record))
        try:
            display = dict(id=7, origin=[0, 0], width_pt=1280, height_pt=960)
            await s.create(dict(mode="drive", capture="app", target_app="Fixture", displays=[display]))

            async def click(x, y):
                data = dict(text="click", pointer=dict(x=x, y=y))
                await s.receive(json.dumps(dict(type="input.text.append", data=data)))

            await click(405, 5)
            with pytest.raises(ValueError, match="busy"):
                await click(415, 8)
            await s.receive(frame(17))
            meta = dict(seq=17, display=7, scale=1, region=[400, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))
            await s.job
            assert [c["line"] for c in sent] == ["click 5 5"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("early", [False, True])
def test_transcript_keeps_the_release_pointer_across_a_typed_request(monkeypatch, early):
    async def run():
        started, finish = asyncio.Event(), asyncio.Event()
        sent = []

        async def transcribe(self, pcm, rate):
            started.set()
            await finish.wait()
            return "click"

        async def record(message):
            event = json.loads(message)
            if event["type"] == "computer.commands":
                (cmd,) = event["data"]["cmds"]
                sent.append(cmd["line"])
                reply = dict(results=[dict(cmd_id=cmd["cmd_id"], ok=True, at=0.5)])
                await s.receive(json.dumps(dict(type="computer.command.results", data=reply)))
                if cmd["line"].startswith("scroll"):
                    await s.receive(HEADER.pack(1, 0.6, 18) + frame(18, "gray")[HEADER.size :])
                    meta = dict(seq=18, display=7, scale=1, region=[400, 0, 128, 96], captured=0.6)
                    await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))

        monkeypatch.setattr("freefall.audio.stt.FakeSTT.transcribe", transcribe)
        cfg = Config(stt="fake:fixture", stt_early="on" if early else "off", provider="fake", decider="fake")
        s = Session(cfg, ws=SimpleNamespace(send=record))
        try:
            display = dict(id=7, origin=[0, 0], width_pt=1280, height_pt=960)
            await s.create(dict(mode="drive", capture="app", target_app="Fixture", displays=[display]))
            await s.receive(frame(17))
            meta = dict(seq=17, display=7, scale=1, region=[400, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))
            await s.receive(HEADER.pack(2, 0.3, 1) + b"\x00\x10\x00\xf0" * 7200 + bytes(19200))
            if early:
                await asyncio.wait_for(started.wait(), 1)
            await s.receive(json.dumps(dict(type="input.audio.end", data=dict(pointer=dict(x=405, y=5)))))
            await asyncio.wait_for(started.wait(), 1)
            typed = dict(text="scroll down", pointer=dict(x=415, y=8))
            await s.receive(json.dumps(dict(type="input.text.append", data=typed)))
            await s.job
            finish.set()
            await s.transcription
            await s.job
            await s.call("run_task", text="scroll down")
            await s.job
            with pytest.raises((TypeError, ValueError)):
                await s.call("run_task", text="scroll down", pointer=dict(x=405, y=5))
            assert sent == ["scroll 15 8 0 360", "click 5 5", "scroll 64 48 0 360"]
        finally:
            finish.set()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error, hint",
    [
        ("stale_context", "screen changed"),
        ("readonly_mode", "read-only"),
        ("skipped:readonly_mode", "read-only"),
        ("local_ax_guard_timeout", "timed out"),
        ("local_ax_guard_cancelled: private detail", "cancelled"),
    ],
)
def test_final_review_stops_without_replanning_or_echoing_details(monkeypatch, error, hint):
    planner = FakeProvider(script=["click 2 3\npress space\n", "click 4 5\n"])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))
            await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=False, error=error)])
            failed = await until(ws, "error", code="stopped")
            assert hint in failed["message"] and "private detail" not in failed["message"]
            await until(ws, "task.updated", state="stopped")
            assert len(planner.calls) == 1

    asyncio.run(run())


def test_stale_replans(monkeypatch):
    planner = FakeProvider(script=["click 2 3\npress space\n", 'done "new"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))
            await ack(ws, c, False)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 18 and c["line"] == 'done "new"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


@pytest.mark.parametrize("newer_frame", [False, True])
@pytest.mark.parametrize("refusal", ["stale_target", "stale_context"])
def test_stale_instant_click_reports_the_refusal_without_waiting_to_replan(newer_frame, refusal):
    async def run():
        display = dict(id=7, origin=[0, 0], width_pt=128, height_pt=96)
        async with client(capture="screen", displays=[display]) as (ws, s):
            s.ring.wait_for = AsyncMock(return_value=None)
            await send(ws, "input.text.append", text="click", pointer=dict(x=20, y=20))
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["line"] == "click 20 20" and cmd["frame_seq"] == 17
            if newer_frame:
                await ws.send(frame(18, "red"))
            await send(
                ws, "computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=False, error=refusal)]
            )
            error = await until(ws, "error", code="instant")
            assert "screen changed" in error["message"]
            await until(ws, "task.updated", state="stopped")
            s.ring.wait_for.assert_not_awaited()
            # The next request still needs a fresh screen if none has arrived.
            assert (s.fresh_after is None) == newer_frame

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_wire_gate_still_asks_in_live_modes_with_risk_check_off(mode):
    # A config file must not turn off the send/delete/pay confirmation when input is real.
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        s.mode = mode
        gate = WireGate(s, decider)
        assert gate.mode == "mutating" and gate.live
        asked = []

        async def confirm(cmd, verdict):
            asked.append(cmd.raw)
            return False

        gate.confirm = confirm
        verdict = asyncio.run(gate.check(parse_line("click 10 10")))
        assert decider.calls and asked == ["click 10 10"]
        assert verdict.action == "deny" and "not confirmed" in verdict.reason
    finally:
        s.tasks.close()


@pytest.mark.parametrize(
    "size, meta",
    [
        ((160, 96), {}),
        ((128, 80), {}),
        ((128, 96), {"display": 2}),
        ((128, 96), {"scale": 2}),
        ((128, 96), {"region": [300, 40, 128, 96]}),
        ((128, 96), {"region": [0, 0, 256, 192]}),
        ((128, 96), {"region": None}),
    ],
)
def test_pointer_geometry_has_no_grace_period(size, meta):
    s = Session(Config())
    try:
        s.media(frame())
        old = s.ring.newest()
        old.meta.update(scale=1, region=[0, 0, 128, 96])
        s.media(frame(18, size=size))
        latest = s.ring.newest()
        latest.meta.update({**old.meta, **meta})
        for age in (0.1, 2):
            assert stale(parse_line("drag 5 5 10 10"), old, latest, old.t + age)
            assert not stale(parse_line("press enter"), old, latest, old.t + age)
    finally:
        s.tasks.close()


@pytest.mark.parametrize("pending", [17, 18])
@pytest.mark.parametrize("outcome", ["same", "moved", "missing", "superseded"])
def test_pointer_waits_for_matching_frame_metadata(pending, outcome):
    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.cmd_id = "test"
        s.request = AsyncMock(return_value={"ok": True})

        async def meta(seq, left=20):
            data = dict(seq=seq, display=7, scale=1, region=[left, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))

        try:
            s.media(frame(17))
            old = s.ring.newest()
            s.media(frame(18))
            await meta(18 if pending == 17 else 17)
            job = asyncio.create_task(WireSink(s).execute(parse_line("click 5 5"), old))
            await asyncio.sleep(0)  # dispatch between the JPEG and its metadata
            s.request.assert_not_awaited()
            if outcome == "superseded":
                s.media(frame(19))
                await meta(19, 400)
            if outcome != "missing":
                await meta(pending, 400 if outcome == "moved" else 20)
            result = await job
            if outcome == "same":
                assert result.error is None
                s.request.assert_awaited_once()
                cmd = s.request.await_args.kwargs["cmds"][0]
                assert cmd["frame_seq"] == 17 and cmd["target"]["display"] == 7
            else:
                assert result.error == "stale_target"
                s.request.assert_not_awaited()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("line", ["click 5 5", "inspect 1 2 30 40"])
def test_mapping_changes_while_sending_the_working_label(line):
    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.cmd_id = "test"
        s.request = AsyncMock(return_value={"ok": True})

        async def label(_):
            s.media(frame(18))
            if line.startswith("click"):
                s.ring.newest().meta.update(meta_received=True, region=[400, 0, 128, 96])

        try:
            s.media(frame(17))
            old = s.ring.newest()
            old.meta.update(meta_received=True, region=[20, 0, 128, 96])
            s.label = label
            result = await WireSink(s).execute(parse_line(line), old)
            if line.startswith("click"):
                assert result.error == "stale_target"
                s.request.assert_not_awaited()
            else:
                # Inspect reads the old frame even if the new JPEG has no mapping yet.
                assert result.error is None
                s.request.assert_awaited_once()
                assert s.request.await_args.kwargs["cmds"][0]["frame_seq"] == 17
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("arrival", ["waiting", "working", "same_frame", "moved"])
def test_desktop_step_matches_the_dispatched_pointer(arrival):
    from freefall.server import windows_ui

    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.cmd_id = "test"
        s.request = AsyncMock(return_value={"ok": True})
        steps = []

        def send(event, **data):
            if event == "step":
                steps.append(data)

        s.desktop = SimpleNamespace(send=send, surface=windows_ui.surface)

        async def meta(seq, display):
            data = dict(seq=seq, display=display, scale=1, region=[300, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))

        try:
            s.media(frame(17))
            old = s.ring.newest()
            if arrival not in ("working", "same_frame"):
                s.media(frame(18))
            if arrival == "moved":
                old.t -= 2
                await meta(17, 7)
                await meta(18, 8)
            elif arrival in ("working", "same_frame"):
                # Metadata for the source can arrive during the label, with or without a second JPEG.
                async def during_label(value):
                    assert value == "Working"
                    await meta(17, 7)
                    if arrival == "working":
                        s.media(frame(18))
                        await meta(18, 7)

                s.label = during_label
            else:
                await meta(18, 7)
                # The original frame's display arrives while dispatch is waiting.
                wait = s.ring.wait_for

                async def deliver(predicate, timeout, poll=None):
                    await meta(17, 7)
                    return await wait(predicate, timeout, poll)

                s.ring.wait_for = deliver
            result = await WireSink(s).execute(parse_line("click 5 5"), old)
            if arrival == "moved":
                assert result.error == "stale_target"
                s.request.assert_not_awaited()
                assert steps == []
            else:
                assert result.error is None
                s.request.assert_awaited_once()
                (step,) = steps
                (cmd,) = s.request.await_args.kwargs["cmds"]
                assert step["cmd_id"] == cmd["cmd_id"] == "test"
                assert step["point"] == cmd["target"] == {"x": 5, "y": 5, "display": 7}
                assert step["surface"]["region"] == [300, 0, 128, 96]
                assert step["surface"]["seq"] == cmd["frame_seq"] == 17
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("moved", "approved", "floor", "error"),
    [
        (False, True, None, None),
        (True, True, None, "approval_stale"),
        (True, False, 17, "stale_target"),
        (True, False, 18, "no_frame_mapping"),
    ],
)
def test_desktop_mapping_checks_precede_the_step(monkeypatch, moved, approved, floor, error):
    from freefall.server import windows_ui

    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.modes.add("drive")
        s.platform, s.mode = "windows", "drive"
        s.owner = True
        s.cmd_id = "test"
        s.mapping_floor = floor
        s.request = AsyncMock(return_value={"ok": True})
        events = []
        s.desktop = SimpleNamespace(send=lambda name, **data: events.append((name, data)), surface=windows_ui.surface)

        try:
            s.media(frame(17))
            old = s.ring.newest()
            old.meta.update(display=7, region=[300, 0, 128, 96], scale=1)
            s.desktop_approval = (s.cmd_id, old) if approved else None
            if not approved:
                old.meta["meta_received"] = True

            async def during_label(value):
                assert value == "Working"
                s.media(frame(18))
                latest = s.ring.newest()
                latest.t = s.clock.now()
                latest.meta.update(display=7, region=[400 if moved else 300, 0, 128, 96], scale=1, meta_received=True)

            s.label = during_label
            # The approval can outlive the original frame's separate metadata notification.
            s.wait_for_frame_meta = AsyncMock(return_value=False)
            result = await WireSink(s).execute(parse_line("click 5 5"), old)
            s.wait_for_frame_meta.assert_not_awaited()
            assert s.desktop_approval is None
            assert result.error == error
            if error:
                s.request.assert_not_awaited()
                if error == "approval_stale":
                    assert events == [("approval_stale", {"cause": "geometry"})]
                elif error == "no_frame_mapping":
                    assert events == [("frame_refresh", {"same": False}), ("input_refused", {"reason": error})]
                else:
                    assert events == []
            else:
                s.request.assert_awaited_once()
                (sent,) = s.request.await_args.kwargs["cmds"]
                (name, step), ack = events
                assert ack == ("ack", {"cmd_id": sent["cmd_id"], "verb": "click"})
                assert name == "step" and step["surface"]["seq"] == sent["frame_seq"] == 18
                assert step["cmd_id"] == sent["cmd_id"] == "test"
                assert step["point"] == sent["target"] == {"x": 5, "y": 5, "display": 7}
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reason",
    ["stale_context", "readonly_mode", "local_ax_guard_timeout", "local_ax_guard_cancelled"],
)
def test_windows_final_review_keeps_refusal_code_and_expires_stale_approval(monkeypatch, reason):
    from unittest.mock import Mock

    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        try:
            s.platform, s.owner, s.mode, s.cmd_id = "windows", True, "drive", "c_1"
            s.modes.add("drive")
            s.desktop = Mock()
            s.request = AsyncMock(return_value={"ok": False, "error": reason})
            s.media(frame(17))
            old = s.ring.newest()
            old.meta.update(display=7, scale=1, meta_received=True)
            s.desktop_approval = (s.cmd_id, old)
            result = await WireSink(s).execute(parse_line("click 5 5"), old)
            s.request.assert_awaited_once()
            s.desktop.send.assert_any_call("input_refused", reason=reason)
            assert result.error == ("approval_stale" if reason == "stale_context" else reason)
            assert s.desktop_approval is None
        finally:
            await s.close()

    asyncio.run(run())


def test_region_freshness():
    s = Session(Config())
    s.media(frame())
    old = s.ring.newest()
    cmd = parse_line("click 5 5")
    s.media(frame(18))
    assert not stale(cmd, old, s.ring.newest(), old.t + 2)
    s.media(frame(19, "red"))
    assert not stale(cmd, old, s.ring.newest(), old.t + 1)
    assert stale(cmd, old, s.ring.newest(), old.t + 2)
    s.tasks.close()


def test_brain_rejects_browser_origins_and_bad_handshakes(monkeypatch):
    from pathlib import Path
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve as listen
    from websockets.exceptions import InvalidStatus, ConnectionClosedError
    from freefall import server

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            uri = f"ws://127.0.0.1:{await asyncio.wait_for(ready, 5)}/v1/session"
            with pytest.raises(InvalidStatus) as error:
                await connect(uri, origin="https://example.invalid", proxy=None)
            assert error.value.response.status_code == 403
            for bad in (b"{}", '{"type":"session.create","data":null}', "[" * 2000):
                async with connect(uri, proxy=None) as ws:
                    await ws.send(bad)
                    with pytest.raises(ConnectionClosedError):
                        await ws.recv()
                    assert ws.close_code == 1008
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run())


def test_http_auth(monkeypatch):
    import httpx
    import secrets

    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    with pytest.raises(ValueError, match="FREEFALL_MCP_TOKEN"):
        build(http=True).streamable_http_app()
    token = secrets.token_hex(32)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)

    async def run():
        app = build(http=True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as c,
        ):
            auth = ("Authorization", "Bearer " + token)
            for headers in ([], [("Authorization", "Bearer wrong")], [auth, auth]):
                assert (await c.post("/mcp", headers=headers)).status_code == 401
            response = await c.post(
                "/mcp",
                headers=[auth, ("Accept", "application/json, text/event-stream")],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200 and "freefall_observe" in response.text

    asyncio.run(run())


def test_sdk_tools():
    async def run():
        async with (
            client() as (ws, s),
            create_connected_server_and_client_session(build(s)) as c,
        ):
            tools = (await c.list_tools()).tools
            assert len(tools) == 11 and all(t.description and t.inputSchema for t in tools)
            assert (await c.call_tool("freefall_observe", {})).content[1].mimeType == "image/jpeg"
            assert (await c.call_tool("freefall_set_mode", {"mode": "guide"})).isError
            assert (await c.call_tool("freefall_set_mode", {"mode": "dry-run"})).isError
            q = dict(name="ok", kind="predicate", instructions="Ready?")
            assert "probability" in (await c.call_tool("freefall_decide", {"questions": [q]})).content[0].text
            assert "denied" in (await c.call_tool("freefall_act", {"lines": ['type "sudo test"']})).content[0].text
            assert (await c.call_tool("freefall_act", {"lines": ["click 500 500"]})).isError
            result = await c.call_tool("freefall_run_task", {"text": "hello"})
            key = json.loads(result.content[0].text)["task_id"]
            await until(ws, "computer.commands")
            assert not (await c.call_tool("freefall_stop", {})).isError
            assert "stopped" in (await c.call_tool("freefall_task_status", {"id": key})).content[0].text
            assert "hello" in (await c.call_tool("freefall_tasks", {})).content[0].text

    asyncio.run(run())


def test_linux_local_mcp_needs_a_client_only_for_screen_tools(monkeypatch):
    monkeypatch.setattr("freefall.server.session.sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: pytest.fail("local capture"))

    async def run():
        session = Session(Config(provider="fake", decider="fake"))
        async with create_connected_server_and_client_session(build(session)) as client:
            for name, args in [
                ("observe", {}),
                ("act", {"lines": ["click 2 3"]}),
                ("point", {"instruction": "Click Apply"}),
                ("decide", {"questions": [{"name": "q", "kind": "predicate", "instructions": "Ready?"}]}),
                ("run_task", {"text": "hi"}),
            ]:
                result = await client.call_tool(f"freefall_{name}", args)
                assert result.isError
                text = result.content[0].text
                assert "Linux" in text and "client" in text and "brain" in text and "Quartz" not in text
                assert "FREEFALL_PORT" in text and "8765" in text
            assert session.capture is None
            denied = await client.call_tool("freefall_run_task", {"text": "hi", "mode": "background"})
            assert denied.isError and "mode unavailable" in denied.content[0].text
            assert not (await client.call_tool("freefall_tasks", {})).isError
            assert not (await client.call_tool("freefall_stop", {})).isError

    asyncio.run(run())


def test_local_observe_uses_capture_settings(monkeypatch):
    from base64 import b64decode

    from freefall.capture.capturer import Capturer
    from freefall.capture.gate import downscale
    from freefall.types import DisplayGeometry

    screen = Image.new("RGB", (128, 96), "white")
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)

    class Backend:
        name = "synthetic"

        def grab(self, display, max_edge):
            return downscale(screen, max_edge)

    def capture_one(self):
        self.capture_once()
        return self

    monkeypatch.setattr("freefall.server.session.sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: Backend())
    monkeypatch.setattr(Capturer, "start", capture_one)

    async def run():
        cfg = Config(
            fps=1.0,
            max_edge=64,
            jpeg_quality=50,
            change_threshold=4.0,
            heartbeat_s=5.0,
        )
        session = Session(cfg)
        async with create_connected_server_and_client_session(build(session)) as client:
            result = await client.call_tool("freefall_observe", {})
            capture = session.capture
        assert capture is not None and session.capture is None
        assert not result.isError
        with Image.open(BytesIO(b64decode(result.content[1].data))) as image:
            assert image.size == (64, 48)
        assert capture.fps == cfg.fps
        assert capture.jpeg_quality == cfg.jpeg_quality
        assert capture.gate.threshold == cfg.change_threshold
        assert capture.gate.heartbeat_s == cfg.heartbeat_s

    asyncio.run(run())


def test_fallback_starts_capture_and_simulates(monkeypatch, tmp_path):
    from freefall.mcp import Bridge
    from freefall.capture.capturer import Capturer
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("freefall.mcp.socket_path", lambda _: "unused")
    monkeypatch.setattr("freefall.mcp.load_config", lambda: Config(provider="fake", decider="fake"))
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)
    monkeypatch.setattr("freefall.server.session.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: None)

    def fake_start(self):
        self.ring.push(Frame(frame()[13:], 128, 96, 0, display=display))
        return self

    monkeypatch.setattr(Capturer, "start", fake_start)

    async def run():
        bridge = Bridge()
        try:
            assert (await bridge.call("observe"))["mode"] == "drive"
            assert "ok" in (await bridge.call("act", lines=["click 2 3"]))[0]
            for mode in ("guide", "dry-run"):
                with pytest.raises(ValueError):
                    await bridge.call("set_mode", mode=mode)
        finally:
            await bridge.close()

    asyncio.run(run())


def test_observe_returns_the_element_table(monkeypatch, tmp_path):
    """MCP observe hands the driver the same #N table the planner sees."""
    from freefall.mcp import Bridge
    from freefall.capture.capturer import Capturer
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("freefall.server.session.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("freefall.mcp.socket_path", lambda _: "unused")
    monkeypatch.setattr("freefall.mcp.load_config", lambda: Config(provider="fake", decider="fake"))
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: None)

    def fake_start(self):
        self.ring.push(Frame(frame()[13:], 128, 96, 0, display=display))
        return self

    monkeypatch.setattr(Capturer, "start", fake_start)

    async def run():
        bridge = Bridge()
        try:
            # A local session has no element source: no key, not an empty list
            # an agent could read as "this app has no controls" (#1685).
            assert "elements" not in (await bridge.call("observe"))
            s = bridge.local
            s.local = False  # as a real client bound to one app reports
            assert "elements" not in (await bridge.call("observe"))  # still no target app
            s.target_app = "FixtureApp"
            s.elements.receive(
                {
                    "table": "t0",
                    "frame_seq": 0,
                    "frame": [64, 48],
                    "elements": [{"n": 1, "role": "AXButton", "x": 1, "y": 1, "w": 4, "h": 4}],
                }
            )
            assert (await bridge.call("observe"))["elements"] == []  # a table for another frame size
            s.elements.receive(
                {
                    "table": "t1",
                    "frame_seq": 0,
                    "frame": [128, 96],
                    "elements": [
                        {"n": 2, "role": "AXButton", "x": 10, "y": 10, "w": 20, "h": 10, "title": "Search"},
                        # A secure field a buggy client sent anyway: never in the tool output.
                        {
                            "n": 3,
                            "role": "AXTextField",
                            "x": 10,
                            "y": 40,
                            "w": 60,
                            "h": 10,
                            "secure": True,
                            "value": "hunter2",
                        },
                    ],
                }
            )
            elements = (await bridge.call("observe"))["elements"]
            assert elements == ['#2 button "Search" @20,15']
            assert "hunter2" not in " ".join(elements)
        finally:
            await bridge.close()

    asyncio.run(run())


def test_confirmation_approval_and_task_events(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    # A background task needs a non-scripted planner (fake: runs in dry-run only),
    # so stand one in under a real-looking spec.
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())
    monkeypatch.setenv(
        "OPENROUTER_API_KEY", "test-key"
    )  # stand-in planner: no real key, but a task's start checks that one is set (missing_key)

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["mode"] == "background" and c["frame_seq"] == 17
            await ack(ws, c)
            assert (await work) == [f"{DELETE} (ok)"]
            task = s.tasks.add("one")
            await send(ws, "task.dismiss", task_id=task.id)
            await until(ws, "task.updated", state="stopped")
            await send(ws, "task.activate", task_id=task.id)
            await until(ws, "task.updated", state="active")
            await until(ws, "computer.commands")
            await send(ws, "task.finish", task_id=task.id)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_malformed_media_does_not_end_session():
    async def run():
        async with client() as (ws, s):
            for bad in (
                b"bad",
                HEADER.pack(1, float("nan"), 18) + frame(18)[HEADER.size :],
                '{"type":"client.state","data":{"held":null}}',
                '{"type":"client.state","data":[]}',
                "[" * 2000 + "]" * 2000,
                frame(16),
                HEADER.pack(2, 1, 2) + b"x",
                HEADER.pack(1, 1, 18) + b"bad",
            ):
                await ws.send(bad)
                await until(ws, "error", code="bad_event")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="continue")
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_inspect_overlay_and_say():
    async def run():
        async with client() as (ws, s):
            result = asyncio.create_task(s.call("act", lines=["inspect 1 2 30 40", 'say "look"']))
            ink = await until(ws, "ink.draw", shape="rect")
            assert ink["params"]["w"] == 30
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "say", text="look")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert len(await result) == 2

    asyncio.run(run())


def test_port_probes_do_not_log_handshake_tracebacks(monkeypatch):
    """The app checks the port with a bare connect-and-close; plain HTTP
    clients send Connection: close. Neither is worth a traceback in
    brain.log. A malformed request still is."""
    import logging
    from pathlib import Path
    from websockets.asyncio.server import serve as listen
    from freefall import server

    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Keep()
    log = server.ws_logger()
    log.addHandler(handler)

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            port = await asyncio.wait_for(ready, 5)

            async def send(data: bytes) -> None:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                if data:
                    writer.write(data)
                    await writer.drain()
                    await reader.read(100)
                writer.close()
                await writer.wait_closed()

            await send(b"")  # BrainProcess.listening: connect, close
            await send(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await asyncio.sleep(0.2)
            assert [r.getMessage() for r in records] == []
            await send(b"NOT HTTP\r\n\r\n")  # a broken client, not a probe
            for _ in range(50):
                if records:
                    break
                await asyncio.sleep(0.02)
            assert [r.getMessage() for r in records] == ["opening handshake failed"]
            assert records[0].exc_info is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        with socket_dir() as directory:
            asyncio.run(run())
    finally:
        log.removeHandler(handler)


@pytest.mark.parametrize(
    "stt, label",
    [
        ("openai:gpt-4o-mini-transcribe", "OpenAI"),
        ("groq:whisper-large-v3-turbo", "Groq"),
        ("gemini:gemini-3.5-flash-lite", "Gemini"),
        ("deepseek:asr", "DeepSeek"),
    ],
)
def test_missing_speech_key_names_the_configured_vendor(monkeypatch, stt, label):
    async def run():
        async with client() as (ws, s):
            s.cfg.stt = stt
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: None)
            # Not silence: the brain never transcribes a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert label in message and message.endswith("See Settings.") and len(message) <= 40

    asyncio.run(run())


def test_push_to_talk_over_the_cap_says_so_and_sends_nothing(monkeypatch):
    """Past 120 s (DeepSeek's cap, and the most the brain keeps) push to talk
    used to answer every extra chunk with "Invalid event or busy session".
    Now the rest is dropped quietly, the end says so plainly, and no audio
    leaves the Mac."""
    from freefall.audio import stt as stt_mod

    sent = []
    monkeypatch.setattr(stt_mod, "client", lambda *_a, **_k: sent.append(1))  # any request would land here

    async def run():
        async with client() as (ws, s):
            s.cfg.stt = "deepseek:asr"
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "deepseek" else None)
            # 121 s at 24 kHz, 16-bit mono: audible, sent in chunks like the app does.
            chunk = b"\x00\x10\x00\xf0" * 12000  # 1 s
            for i in range(121):
                await ws.send(HEADER.pack(2, i * 1000, i + 1) + chunk)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert message == "Over 120 s. Say it in parts."  # the detail is in brain.log
            # The next push to talk works again.
            assert not s.audio_overflow and not s.audio

    asyncio.run(run())
    assert sent == []


@pytest.mark.parametrize("display", [{}, 1, {"id": True}, {"id": -1}, {"id": 2**32}])
def test_session_create_rejects_malformed_displays(display):
    async def run():
        session = Session(Config())
        try:
            with pytest.raises(ValueError):
                await session.create({"modes": ["drive"], "displays": [display]})
        finally:
            await session.close()

    asyncio.run(run())
