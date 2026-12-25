"""A task reported completed whose job is still sending its last task list and
"Listening" label (the app reads slowly) must not refuse the caller's next
start: the start waits for those sends, up to FINISHING_JOB_WAIT_S.

A real Hub and Session over the in-process websocket and the real MCP control
handler. A slow app reader is the websocket library's own flow control on the
brain's connection: the message is written and its send waits in drain. A
stand-in planner answers at once. No network, model or real input."""

import asyncio
import contextlib
import json

from freefall.config import Config
from freefall.server import Hub
from freefall.server import session as session_module
from freefall.server.session import CALLER_GONE
from test_instant import NoNetwork, ack, frame, send, until
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

BUSY = "busy, stop the active task first"


class AnsweringPlanner:
    name = "fake:test"
    timing = None

    async def stream(self, messages, *a, **kw):
        yield 'done "ok"\n'


def no_model(monkeypatch):
    NoNetwork(monkeypatch)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *a, **kw: AnsweringPlanner())
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")  # stand-in planner: a task's start checks that one is set


@contextlib.asynccontextmanager
async def app():
    """The app's connection: it reads every event (into a queue) and acks every command."""
    hub = Hub(Config(provider="openai:gpt-6-luna", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode="drive",
                modes=["drive", "background"],
                **owner_fields(),
                displays=[dict(id=7, width_pt=64, height_pt=48, scale=2, origin=[100, 50])],
            )
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            events = asyncio.Queue()

            async def read():
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == "computer.commands":
                        for c in event["data"]["cmds"]:
                            await ack(ws, c)
                    events.put_nowait(event)

            reader = asyncio.create_task(read())
            try:
                yield ws, s, hub, events
            finally:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader


class Answer:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        pass


async def mcp(hub, caller=None, **request):
    """One request through Hub.control, as the MCP bridge sends it: one line,
    and the connection stays open until the answer (feed_eof on `caller` is
    the bridge hanging up)."""
    reader = caller or asyncio.StreamReader()
    reader.feed_data((json.dumps(request) + "\n").encode())
    answer = Answer()
    await hub.control(reader, answer)
    return json.loads(answer.data)


class SlowReader:
    """From the first brain-to-app message that matches, writes wait in drain
    (as when the app reads slowly) until `catch_up`."""

    def __init__(self, conn, match):
        self.conn, self.reached = conn, asyncio.Event()
        real = conn.send

        async def paused_send(message, *a, **kw):
            if not self.reached.is_set() and isinstance(message, str) and match(json.loads(message)):
                conn.pause_writing()
                self.reached.set()
            return await real(message, *a, **kw)

        conn.send = paused_send

    def catch_up(self):
        self.conn.resume_writing()


def done(title):
    return lambda e: e["type"] == "task.updated" and e["data"]["title"] == title and e["data"]["state"] == "done"


def listening(e):
    return e["type"] == "computer.label.updated" and e["data"]["label"] == "Listening"


def started_or_refused(title):
    return lambda e: e["type"] == "error" or (e["type"] == "task.updated" and e["data"]["title"] == title)


async def job_ends(s):
    while s.job is not None and not s.job.done():
        await asyncio.sleep(0)


async def next_event(events, match, seen=None):
    async with asyncio.timeout(5):
        while True:
            event = await events.get()
            if seen is not None:
                seen.append(event)
            if match(event):
                return event


def mcp_start_after_completed(monkeypatch, slow_at):
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, done("first") if slow_at == "task list" else listening)
            first = (await mcp(hub, op="run_task", text="first"))["value"]
            await asyncio.wait_for(slow.reached.wait(), 5)
            status = (await mcp(hub, op="task_status", id=first["task_id"]))["value"]
            second = asyncio.create_task(mcp(hub, op="run_task", text="second"))
            await asyncio.sleep(0.05)
            waiting = not second.done()
            slow.catch_up()
            answer = await asyncio.wait_for(second, 5)
            await job_ends(s)
            return status, waiting, answer

    return asyncio.run(run())


def test_mcp_run_task_after_completed_starts_once_the_task_list_send_drains(monkeypatch):
    status, waiting, answer = mcp_start_after_completed(monkeypatch, "task list")
    assert status["state"] == "done" and status["outcome"] == "completed"
    assert waiting  # it waited for the old job instead of refusing busy
    assert "error" not in answer and answer["value"]["title"] == "second"


def test_mcp_run_task_after_completed_starts_once_the_listening_label_drains(monkeypatch):
    status, waiting, answer = mcp_start_after_completed(monkeypatch, "label")
    assert status["outcome"] == "completed" and waiting
    assert "error" not in answer and answer["value"]["title"] == "second"


def test_app_request_after_done_starts_once_the_listening_label_drains(monkeypatch):
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, listening)
            await send(ws, "input.text.append", text="first")
            await next_event(events, done("first"))
            await asyncio.wait_for(slow.reached.wait(), 5)
            await send(ws, "input.text.append", text="second")
            await asyncio.sleep(0.05)
            slow.catch_up()
            seen = []
            got = await next_event(events, started_or_refused("second"), seen)
            await job_ends(s)
            return got, seen

    got, seen = asyncio.run(run())
    assert got["type"] == "task.updated" and got["data"]["title"] == "second"
    # The old job's Listening label went out before the new task, so it cannot
    # overwrite the new task's labels.
    assert any(listening(e) for e in seen)


def test_a_job_that_never_finishes_sending_is_still_refused_busy_after_the_bound(monkeypatch):
    no_model(monkeypatch)
    monkeypatch.setattr(session_module, "FINISHING_JOB_WAIT_S", 0.2)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, listening)
            await mcp(hub, op="run_task", text="first")
            await asyncio.wait_for(slow.reached.wait(), 5)
            loop = asyncio.get_running_loop()
            began = loop.time()
            refused = await mcp(hub, op="run_task", text="second")
            waited = loop.time() - began
            still_running = not s.job.done()  # the wait never cancels the old job
            slow.catch_up()
            await job_ends(s)
            after = await mcp(hub, op="run_task", text="second")
            await job_ends(s)
            return refused, waited, still_running, after

    refused, waited, still_running, after = asyncio.run(run())
    assert refused == {"error": BUSY} and 0.15 <= waited < 2
    assert still_running
    assert after["value"]["title"] == "second"  # once the old job ended, the same call starts


def test_a_running_mcp_act_job_is_refused_busy_at_once(monkeypatch):
    """Only a job whose task finished is waited for: an act batch in flight
    holds the turn, and a start is refused straight away as before."""
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            gate = asyncio.Event()

            async def act():
                await gate.wait()

            s.job = asyncio.create_task(act())
            loop = asyncio.get_running_loop()
            began = loop.time()
            refused = await mcp(hub, op="run_task", text="second")
            waited = loop.time() - began
            gate.set()
            await job_ends(s)
            return refused, waited

    refused, waited = asyncio.run(run())
    assert refused == {"error": BUSY} and waited < 0.5


CYCLES = 30


def test_prompt_sends_mcp_poll_then_start_is_never_busy(monkeypatch):
    no_model(monkeypatch)

    async def run():
        refusals = 0
        async with app() as (ws, s, hub, events):
            task = (await mcp(hub, op="run_task", text="t0"))["value"]
            for i in range(1, CYCLES + 1):
                while (await mcp(hub, op="task_status", id=task["task_id"]))["value"]["outcome"] is None:
                    await asyncio.sleep(0)
                got = await mcp(hub, op="run_task", text=f"t{i}")
                if "error" in got:
                    refusals += 1
                    await job_ends(s)
                    got = await mcp(hub, op="run_task", text=f"t{i}")
                task = got["value"]
            await job_ends(s)
        return refusals

    assert asyncio.run(run()) == 0


def test_prompt_sends_app_start_on_done_is_never_refused(monkeypatch):
    no_model(monkeypatch)

    async def run():
        refusals = 0
        async with app() as (ws, s, hub, events):
            await send(ws, "input.text.append", text="a0")
            for i in range(1, CYCLES + 1):
                await next_event(events, done(f"a{i - 1}"))
                await send(ws, "input.text.append", text=f"a{i}")
                if (await next_event(events, started_or_refused(f"a{i}")))["type"] == "error":
                    refusals += 1
                    await job_ends(s)
                    await send(ws, "input.text.append", text=f"a{i}")
            await next_event(events, done(f"a{CYCLES}"))
            await job_ends(s)
        return refusals

    assert asyncio.run(run()) == 0


def test_a_caller_that_hangs_up_during_the_wait_starts_no_task(monkeypatch):
    """The MCP request is cancelled (the bridge closes its connection) while
    its start waits for the finishing job: the caller has no task ID to follow
    or stop, so no task may start for it once the old sends drain."""
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, listening)
            await mcp(hub, op="run_task", text="first")
            await asyncio.wait_for(slow.reached.wait(), 5)
            caller = asyncio.StreamReader()
            second = asyncio.create_task(mcp(hub, caller, op="run_task", text="second"))
            await asyncio.sleep(0.05)
            waiting = not second.done()
            caller.feed_eof()  # the caller cancelled: the bridge closed the connection
            answer = await asyncio.wait_for(second, 5)
            slow.catch_up()
            await job_ends(s)
            await asyncio.sleep(0.05)
            started = [e for e in drained(events) if e["type"] == "task.updated" and e["data"]["title"] == "second"]
            # Nothing is held up: the same request from a caller that stays starts.
            after = await mcp(hub, op="run_task", text="third")
            await job_ends(s)
            return waiting, answer, started, after

    waiting, answer, started, after = asyncio.run(run())
    assert waiting
    assert answer == {"error": CALLER_GONE}
    assert started == []  # no task ran for the caller that went away
    assert after["value"]["title"] == "third"


def test_of_two_waiting_callers_only_the_one_that_stays_gets_a_task(monkeypatch):
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, listening)
            await mcp(hub, op="run_task", text="first")
            await asyncio.wait_for(slow.reached.wait(), 5)
            leaving = asyncio.StreamReader()
            gone = asyncio.create_task(mcp(hub, leaving, op="run_task", text="gone"))
            stays = asyncio.create_task(mcp(hub, op="run_task", text="stays"))
            await asyncio.sleep(0.05)
            leaving.feed_eof()
            gone_answer = await asyncio.wait_for(gone, 5)
            slow.catch_up()
            stays_answer = await asyncio.wait_for(stays, 5)
            await job_ends(s)
            await asyncio.sleep(0.05)
            started = {e["data"]["title"] for e in drained(events) if e["type"] == "task.updated"}
            return gone_answer, stays_answer, started

    gone_answer, stays_answer, started = asyncio.run(run())
    assert gone_answer == {"error": CALLER_GONE}
    assert stays_answer["value"]["title"] == "stays"
    assert "stays" in started and "gone" not in started


def start_while_waiting(monkeypatch, during):
    """A run_task that waits for a finishing job; `during(caller)` acts on the
    caller's connection while it waits. Returns the answer, whether a task of
    that title started, and the caller's reader."""
    no_model(monkeypatch)

    async def run():
        async with app() as (ws, s, hub, events):
            slow = SlowReader(s.ws, listening)
            await mcp(hub, op="run_task", text="first")
            await asyncio.wait_for(slow.reached.wait(), 5)
            caller = asyncio.StreamReader()
            second = asyncio.create_task(mcp(hub, caller, op="run_task", text="second"))
            await asyncio.sleep(0.05)
            during(caller)
            await asyncio.sleep(0.1)
            slow.catch_up()
            answer = await asyncio.wait_for(second, 5)
            await job_ends(s)
            await asyncio.sleep(0.05)
            started = any(e["type"] == "task.updated" and e["data"]["title"] == "second" for e in drained(events))
            return answer, started, caller

    return asyncio.run(run())


def test_a_reset_connection_during_the_wait_starts_no_task(monkeypatch):
    answer, started, _ = start_while_waiting(monkeypatch, lambda c: c.set_exception(ConnectionResetError()))
    assert answer == {"error": CALLER_GONE} and not started


def test_the_wait_reads_nothing_the_caller_sends(monkeypatch):
    """Watching for a hang-up never reads from the connection: bytes the
    caller sends while it waits are still there afterwards."""
    answer, started, caller = start_while_waiting(monkeypatch, lambda c: c.feed_data(b"next\n"))
    assert answer["value"]["title"] == "second" and started
    assert asyncio.run(caller.readline()) == b"next\n"


def drained(events):
    out = []
    while not events.empty():
        out.append(events.get_nowait())
    return out
