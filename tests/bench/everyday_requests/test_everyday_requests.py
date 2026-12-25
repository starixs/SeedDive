"""Everyday spoken requests, first try, with a stub model (docs/bench-everyday.md).

Each request is spoken the way the app sends an on-device transcript
(`input.text.append`, spoken), to a real brain session over a real
WebSocket, in Background mode (the app's default). The client is a
simulated Mac (everyday_mac.FakeMac); the planner is a fixed stub, and every
network call fails the test. A case passes when its check finds the Mac in
the right state after the first try.

RECORDED is the result we last measured. A case that starts passing or
failing fails this test until RECORDED and docs/bench-everyday.md say so.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import pytest

from everyday_cases import CASES, STILL_PAGE, Case, Outcome
from everyday_mac import FakeMac
from brain_host import as_brain_host
from freefall.config import Config
from freefall.server import Hub
from freefall.server.session import HEADER, Session
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

# True: correct on the first try. Measured with this stub model and FakeMac.
RECORDED = {
    "press-7": True,
    "scroll-down": True,
    "open-calculator-and-add": True,
    "open-safari-and-mail": True,
    "switch-to-safari": True,
    "reload-in-text-editor": True,
    "next-tab": True,
    "zoom-in": True,
    "type-hello-world": True,
    "open-downloads": True,
    # Was reported done while the page stayed still (the benchmark's failure);
    # an instant scroll now waits for the screen and says nothing moved.
    "scroll-down-still-page": True,
}
MEASURED: dict[str, bool] = {}


class StubModel:
    """Writes the case's lines, one string per turn; past the end, done."""

    name = "fake:everyday"
    timing = None

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0

    async def stream(self, *args, **kwargs):
        i = self.calls
        self.calls += 1
        yield self.turns[i] if i < len(self.turns) else 'done "nothing more to do"\n'


async def _send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def run_case(case: Case, monkeypatch, timeout: float = 20.0) -> tuple[FakeMac, Outcome]:
    as_brain_host(monkeypatch, "macos")
    model = StubModel(case.model)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *a, **k: model)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")  # never used: the stub plans
    mac = FakeMac(front=case.front, running=set(case.running), page_scrolls=case.page_scrolls)
    config = Config(provider="openai:gpt-6-luna", decider="local", stt="fake:search", app_response_timeout_s=0.4)
    hub = Hub(config, owner_token=APP_OWNER_TOKEN)
    t0 = time.monotonic()
    seq = 0
    errors: list[str] = []
    seen: list[str] = []  # event types, for a failure message
    asked: list[str] = []  # confirmations the user was asked
    state = "none"

    def now() -> float:
        return time.monotonic() - t0

    async def show(ws) -> None:
        """A new frame of the Mac as it is now (the same picture if nothing changed)."""
        nonlocal seq
        seq += 1
        at = now()
        await ws.send(HEADER.pack(1, at, seq) + mac.jpeg())
        await _send(ws, "media.frame.meta", seq=seq, display=7, captured=at)
        await _send(ws, "client.state", held=[], frontmost_app=mac.front)

    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await _send(
                ws,
                "session.create",
                mode="background",
                modes=["drive", "background"],
                **owner_fields(),
                displays=[dict(id=7, width_pt=64, height_pt=48, scale=2, origin=[0, 0])],
            )
            async with asyncio.timeout(3):
                while not hub.sessions:
                    await asyncio.sleep(0.01)
            await show(ws)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()

            async def loop() -> None:
                """Act as the Mac until the task ends: answer every command, then show the screen."""
                nonlocal state
                # The server job can finish while its final messages are still
                # in transit. Score the state the client actually received.
                while state not in ("done", "stopped"):
                    raw = await ws.recv()
                    if isinstance(raw, bytes):
                        continue
                    event = json.loads(raw)
                    data = event["data"]
                    seen.append(event["type"])
                    if event["type"] == "error":
                        errors.append(data.get("message", ""))
                    elif event["type"] == "confirm.request":
                        # The user says yes; the count goes in the outcome.
                        asked.append(data.get("summary") or data.get("line") or "?")
                        await _send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=True)
                    elif event["type"] == "task.updated" and data.get("title") == case.text:
                        state = data.get("state", state)
                    elif event["type"] == "computer.commands":
                        for c in data["cmds"]:
                            ok, error, observed = mac.run(c["line"])
                            result = dict(cmd_id=c["cmd_id"], at=now(), ok=ok, observed=observed)
                            if error:
                                result["error"] = error
                            await _send(ws, "computer.command.results", results=[result])
                            await asyncio.sleep(0.01)
                            await show(ws)

            await _send(ws, "input.text.append", text=case.text, spoken=True)
            try:
                await asyncio.wait_for(loop(), timeout)
            except TimeoutError:
                if s.job is not None and s.job.done() and not s.job.cancelled():
                    s.job.result()  # Surface a failed job if it never sent the final state.
                raise AssertionError(
                    f"{case.id} did not finish in {timeout} s, last state {state}, errors {errors}, events {seen[-30:]}"
                ) from None
            await asyncio.wait_for(s.job, 1)
    return mac, Outcome(state=state, errors=tuple(errors), model_turns=model.calls, confirmations=tuple(asked))


ALL = CASES + (STILL_PAGE,)


@pytest.mark.parametrize("case", ALL, ids=[c.id for c in ALL])
def test_everyday_request_first_try(case, monkeypatch):
    mac, outcome = asyncio.run(run_case(case, monkeypatch))
    why = case.check(mac, outcome)
    print(f"\n{case.id}: {'correct' if why is None else 'wrong: ' + why} | lines {mac.lines} | {outcome}")
    MEASURED[case.id] = why is None
    assert (why is None) == RECORDED[case.id], (
        f"{case.id} is now {'correct' if why is None else 'wrong'} ({why}); update RECORDED and docs/bench-everyday.md"
    )


def test_ten_requests_and_their_sources():
    assert len(CASES) == 10 and len({c.id for c in CASES}) == 10
    assert sum(c.source == "benchmark" for c in CASES) == 5
    assert sum(c.source == "ours" for c in CASES) == 4
    assert set(RECORDED) == {c.id for c in ALL}


DECLINE = next(c for c in CASES if c.id == "reload-in-text-editor")


@pytest.mark.parametrize(
    "first_turn",
    [
        'open "Safari"',
        'open "Downloads"',
        "click 10 10",
        "scroll 10 10 0 120",
        'Open "Safari"',
        "CLICK 10 10",
        "keypress cmd+r",
    ],
)
def test_declined_reload_rejects_desktop_actions(first_turn, monkeypatch):
    case = replace(DECLINE, model=(first_turn + "\n",) + DECLINE.model)
    mac, outcome = asyncio.run(run_case(case, monkeypatch))

    assert first_turn in mac.lines
    why = DECLINE.check(mac, outcome)
    assert why is not None and first_turn in why


def test_declined_reload_still_allows_wait(monkeypatch):
    case = replace(DECLINE, model=("wait 100\n",) + DECLINE.model)
    mac, outcome = asyncio.run(run_case(case, monkeypatch))

    assert mac.lines[0] == "wait 100"
    assert DECLINE.check(mac, outcome) is None


@pytest.mark.parametrize(
    "line",
    [
        "click 10 10",
        "double 10 10",
        "drag 1 1 2 2",
        'type "sample"',
        "press return",
        "hold cmd",
        "scroll 10 10 0 120",
        'open "Safari"',
        "copy 10 10 20 20",
        'Open "Safari"',
        "CLICK 10 10",
        "keypress cmd+r",
        '  open "Safari"',
        '`open "Safari"`',
    ],
)
def test_declined_reload_rejects_mutating_wire_spellings(line):
    mac = FakeMac(front="TextEdit", running={"TextEdit"})
    mac.lines.append(line)
    outcome = Outcome(state="done", errors=(), model_turns=1)

    why = DECLINE.check(mac, outcome)
    assert why == f"attempted desktop actions: {mac.lines}"


@pytest.mark.parametrize(
    "line",
    [
        'say "TextEdit has nothing to reload."',
        'done "nothing to reload in TextEdit"',
        "wait 100",
        'note "TextEdit has nothing to reload"',
        'task add "reload"',
        "Wait 100",
    ],
)
def test_declined_reload_allows_non_mutating_lines(line):
    mac = FakeMac(front="TextEdit", running={"TextEdit"})
    mac.lines.append(line)
    outcome = Outcome(state="done", errors=(), model_turns=1)

    assert DECLINE.check(mac, outcome) is None


def test_first_try_score():
    """The score line CI prints: the ten requests, then the still page."""
    if set(MEASURED) != set(RECORDED):
        pytest.skip("score needs every case in this run (run the whole folder)")
    ten = sum(MEASURED[c.id] for c in CASES)
    print(f"\neveryday requests, first try with a stub model: {ten}/10; still page: {MEASURED[STILL_PAGE.id]}")
    assert ten == sum(RECORDED[c.id] for c in CASES)


@pytest.mark.parametrize("fail_job", [False, True], ids=["other-task", "failed-job"])
def test_case_requires_its_own_final_update(monkeypatch, fail_job):
    """A finished server job is no substitute for the requested task's final update."""
    case = next(c for c in CASES if c.id == "press-7")
    emit = Session.emit
    failure = RuntimeError("failed to publish the final state")

    async def lose_update(self, kind, **data):
        if kind == "task.updated" and data["title"] == case.text and data["state"] == "done":
            if fail_job:
                raise failure
            await emit(self, "error", code="test", message="missing final update")
            data.update(task_id=data["task_id"] + 1, title="another request")
        await emit(self, kind, **data)

    monkeypatch.setattr(Session, "emit", lose_update)
    with pytest.raises(RuntimeError if fail_job else AssertionError) as caught:
        asyncio.run(run_case(case, monkeypatch, timeout=1))
    if fail_job:
        assert caught.value is failure
    else:
        assert "last state active" in str(caught.value)
        assert "missing final update" in str(caught.value)
