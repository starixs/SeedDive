"""The standalone planner has no enclosing WebSocket session timeout."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_brain import make as make_brain


@pytest.fixture
def make(request):
    """Close only the in-memory stores this test creates, including on cancellation."""

    def build(*args, **kwargs):
        case = make_brain(*args, **kwargs)
        request.addfinalizer(case[0].tasks.close)
        return case

    return build


def test_late_first_token_never_clicks(make):
    brain, provider, backend, _ = make('click 10 10\ndone "ok"\n', max_seconds=0.05)
    provider.first_token_s = 0.2
    result = asyncio.run(brain.run("select the field"))
    assert result.status == "timeout"
    assert not backend.posted and result.commands == 0


def test_deadline_cancels_queued_input_and_releases_held_keys(make):
    script = 'hold shift\nwait 500\nclick 10 10\ndone "ok"\n'
    brain, provider, backend, _ = make(script, max_seconds=0.15)
    provider.chunk = len(script)
    result = asyncio.run(brain.run("extend selection"))
    assert result.status == "timeout" and result.turns == 1
    assert [t.command for t in result.timings] == ["hold shift"]
    assert result.commands == 1
    assert [(e.kind, e.key) for e in backend.posted] == [("key_down", "shift"), ("key_up", "shift")]
    assert brain.executor.held.describe() == "none"


def test_deadline_includes_final_verification(make):
    brain, _, _, decider = make('done "checked"\n', max_seconds=0.1)
    decider.delay_s = 0.4
    result = asyncio.run(brain.run("check the label"))
    assert result.status == "timeout" and result.verified_p is None
    assert result.turns == result.commands == 1


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("hold shift\n", ["key_down", "key_up"]),
        ("move 10 10\nhold mouse\nmove 80 50\n", ["mouse_move", "mouse_down", "mouse_drag", "mouse_drag", "mouse_up"]),
    ],
)
def test_deadline_releases_input_before_a_stalled_stream_finishes_closing(script, expected, make):
    async def run():
        brain, provider, backend, _ = make("", max_seconds=0.15)
        closing, finish = asyncio.Event(), asyncio.Event()
        events = []

        async def stream(*args, **kwargs):
            try:
                yield script
                await asyncio.Event().wait()
            finally:
                closing.set()
                await finish.wait()

        provider.stream = stream
        brain._log = lambda kind, **fields: events.append((kind, fields))
        job = asyncio.create_task(brain.run("select"))
        try:
            await asyncio.wait_for(closing.wait(), 2)
            assert not job.done()
            assert [e.kind for e in backend.posted] == expected
            if expected[-1] == "mouse_up":
                start, back = backend.posted[0], backend.posted[-2]
                assert (back.x, back.y) == (start.x, start.y)
        finally:
            finish.set()
            result = await asyncio.wait_for(job, 2)
        assert result.status == "timeout" and result.commands == len(script.splitlines())
        assert [e.kind for e in backend.posted] == expected
        assert [data["status"] for kind, data in events if kind == "run_done"] == ["timeout"]

    asyncio.run(run())


def test_confirmation_returning_after_deadline_cannot_start_input(monkeypatch, make):
    brain, _, backend, decider = make('type "sample"\ndone "ok"\n', max_seconds=5)
    decider.answers["risk"] = 4

    async def late_confirmation(cmd, verdict):
        # Advance the session clock without yielding to the timeout callback.
        monkeypatch.setattr(brain.clock, "now", lambda: 10.0)
        return True

    brain.gate.live = True
    brain.gate.confirm = late_confirmation
    result = asyncio.run(brain.run("fill the form"))
    assert result.status == "timeout" and backend.posted == []


@pytest.mark.parametrize(
    ("expiry", "expected"),
    [
        ("focus", ["focus"]),
        ("confirmation", ["focus", "confirmation"]),
        (None, ["focus", "confirmation", "type"]),
    ],
)
def test_deadline_still_applies_when_a_field_needs_a_second_check(monkeypatch, expiry, expected, make):
    from freefall.act.executor import ExecResult
    from freefall.elements import ElementStore

    from test_elements import FIELD, table

    as_brain_host(monkeypatch, "macos")
    brain, _, _, decider = make('type #1 "sample"\ndone "ok"\n', platform="macos", max_seconds=5)
    brain.elements = ElementStore()
    brain.elements.put(table(FIELD, size=(1280, 831)))
    decider.answers["risk"] = 4
    attempts = []

    async def execute(cmd, frame):
        if cmd.args.get("ax_only"):
            attempts.append("focus")
            if expiry == "focus":
                monkeypatch.setattr(brain.clock, "now", lambda: 10.0)
            return ExecResult(cmd, error="ax_focus_failed")
        if cmd.verb == "el_type":
            attempts.append("type")
        return ExecResult(cmd)

    async def confirm(cmd, verdict):
        attempts.append("confirmation")
        if expiry == "confirmation":
            monkeypatch.setattr(brain.clock, "now", lambda: 10.0)
        return True

    brain.executor.execute = execute
    brain.gate.live = True
    brain.gate.confirm = confirm
    result = asyncio.run(brain.run("fill the search field"))
    assert result.status == ("timeout" if expiry else "done")
    assert attempts == expected


@pytest.mark.parametrize(("error", "status"), [("open_not_found", "done"), ("refused", "stopped")])
def test_refused_command_does_not_wait_for_another_token(monkeypatch, error, status):
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider

    from test_server import client

    as_brain_host(monkeypatch, "macos")

    async def run():
        lines, turns = [], []
        closed = asyncio.Event()

        class Planner(FakeProvider):
            async def stream(self, messages, *args, **kwargs):
                turns.append(messages[-1].content)
                if len(turns) == 1:
                    try:
                        yield 'open "Missing"\n'
                        await asyncio.Event().wait()
                    finally:
                        closed.set()
                else:
                    assert closed.is_set()
                    yield 'open "Calendar"\ndone "opened"\n'

        async def request(key, kind, timeout, *, cmds):
            lines.append(cmds[0]["line"])
            return {"ok": False, "error": error} if len(lines) == 1 else {"ok": True}

        monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"step_done": 0.95}))
        async with client("background", platform="macos") as (_, session):
            session.request = request
            brain = session.brain(model=Planner())
            brain.cfg.max_seconds = 2
            brain.cfg.app_response_timeout_s = 0.01
            result = await asyncio.wait_for(brain.run("find the meeting"), 3)
            assert result.status == status and closed.is_set()
            if status == "done":
                assert lines == ['open "Missing"', 'open "Calendar"', 'done "opened"']
                assert len(turns) == 2 and "open_not_found" in turns[1]
            else:
                assert lines == ['open "Missing"'] and len(turns) == 1

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["takeover", "stop", "slow_stop", "cancel"])
def test_silent_turn_releases_shift_before_the_reader_finishes_closing(reason, monkeypatch, make):
    async def run():
        brain, provider, backend, _ = make("", max_seconds=5, early_done_threshold=None)
        closing, finish, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
        post = backend.post

        def interrupt():
            if reason == "takeover":
                brain.interrupt("user mouse_down")
            elif reason in ("stop", "slow_stop"):
                # A kill switch also works without an input-monitor callback.
                brain.killswitch.trigger("Esc pressed twice")
            else:
                job.cancel()

        def record(event):
            post(event)
            if event.kind == "key_down":
                asyncio.get_running_loop().call_soon(interrupt)
            elif event.kind == "key_up":
                released.set()

        async def stream(*args, **kwargs):
            if closing.is_set():
                yield 'done "fresh"\n'
                return
            yield "hold shift\n"
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                closing.set()
                await finish.wait()
                if reason == "slow_stop":
                    # The stop happened in time. Draining the reader took the rest of the budget.
                    monkeypatch.setattr(brain.clock, "now", lambda: 10.0)
                yield 'type "late"\ndone "old"\n'

        backend.post = record
        provider.stream = stream
        job = asyncio.create_task(brain.run("select text"))
        try:
            await asyncio.wait_for(asyncio.gather(closing.wait(), released.wait()), 2)
            assert not job.done() and not brain.executor.held.keys
        finally:
            finish.set()
            if not closing.is_set():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        if reason == "cancel":
            assert job.cancelled()
        elif reason in ("stop", "slow_stop"):
            assert job.result().status == "stopped" and job.result().summary == "Esc pressed twice"
        else:
            assert job.result().summary == "fresh"
        assert [(e.kind, e.key) for e in backend.posted] == [("key_down", "shift"), ("key_up", "shift")]

    asyncio.run(run())


def test_dispatch_error_reaches_the_caller_even_if_the_stream_stalls(make):
    brain, provider, _, _ = make("", max_seconds=1)
    closed = asyncio.Event()

    async def stream(*args, **kwargs):
        try:
            yield "click 10 10\n"
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def fail(cmd, frame):
        raise RuntimeError("client disconnected")

    provider.stream = stream
    brain.executor.execute = fail
    result = asyncio.run(asyncio.wait_for(brain.run("select the field"), 3))
    assert result.status == "error" and "client disconnected" in result.error
    assert closed.is_set()


@pytest.mark.parametrize("first_completed", [False, True])
def test_cancelled_reader_discards_only_pending_clicks(make, first_completed):
    brain, provider, backend, _ = make("", max_seconds=5)
    clicked = asyncio.Event()
    execute = brain.executor.execute

    async def record(cmd, frame):
        result = await execute(cmd, frame)
        clicked.set()
        return result

    async def stream(*args, **kwargs):
        if first_completed:
            yield "click 20 20\n"
            await clicked.wait()
        yield "click 100 200\n"
        raise asyncio.CancelledError

    brain.executor.execute = record
    provider.stream = stream
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(brain.run("select the field"), 3))
    assert [event.kind for event in backend.posted].count("mouse_down") == int(first_completed)


def test_provider_timeout_is_still_a_provider_error(make):
    async def stream(*args, **kwargs):
        yield "wait 0\n"
        raise TimeoutError("provider timed out")

    brain, provider, *_ = make("", max_seconds=5)
    provider.stream = stream
    result = asyncio.run(brain.run("test"))
    assert result.status == "error" and "provider timed out" in result.error


def test_external_cancel_is_not_a_deadline(make):
    async def run():
        brain, provider, *_ = make("", max_seconds=5)
        provider.first_token_s = 60
        task = asyncio.create_task(brain.run("test"))
        async with asyncio.timeout(2):
            while not provider.calls:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_deadline_during_the_last_label_update_prevents_the_wire_send(monkeypatch, make):
    from freefall.server.dispatch import WireSink

    from test_stop_before_send import LabelSession

    brain, *_ = make('click 10 10\ndone "ok"\n', max_seconds=5)

    def expire(brain):
        monkeypatch.setattr(brain.clock, "now", lambda: 10.0)

    session = LabelSession({"brain": brain}, expire)
    session.clock, session.ring = brain.clock, brain.ring
    brain.executor = WireSink(session)
    brain.executor.stopping = brain._stopping
    result = asyncio.run(brain.run("select the field"))
    assert result.status == "timeout" and result.commands == 0
    assert not session.posted and not brain._turn_actions


def test_waiting_for_a_click_response_cannot_extend_the_task(monkeypatch, make):
    async def run():
        brain, provider, backend, _ = make(
            ["hold shift\nclick 10 10\n", 'click 54 21\ndone "selected"\n'],
            replan_check=False,
            early_done_threshold=None,
            app_response_timeout_s=1.5,
            max_seconds=0.25,
        )
        assert not brain.executor.live and brain.cfg.app_response_timeout_s == 1.5
        settling, watching = asyncio.Event(), asyncio.Event()
        wait_for_frame = brain.ring.wait_change_after

        async def wait(*args, **kwargs):
            (watching if asyncio.current_task() in brain._watchers else settling).set()
            return await wait_for_frame(*args, **kwargs)

        monkeypatch.setattr(brain.ring, "wait_change_after", wait)
        task = asyncio.create_task(brain.run("Select both items"))
        try:
            await asyncio.wait_for(asyncio.gather(settling.wait(), watching.wait()), 2)
            watchers = list(brain._watchers)
            assert watchers and brain.executor.held.keys == ["shift"]
            # Observe a missed deadline without cancelling the planner from the test.
            done, _ = await asyncio.wait({task}, timeout=0.65)
            assert task in done
            assert task.result().status == "timeout"
            assert len(provider.calls) == 1
            assert [e.kind for e in backend.posted] == ["key_down", "mouse_move", "mouse_down", "mouse_up", "key_up"]
            assert backend.posted[-1].key == "shift" and brain.executor.held.describe() == "none"
            assert not brain._watchers and all(w.done() for w in watchers)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_caller_cancellation_during_the_move_back_still_releases_the_mouse(make):
    async def run():
        brain, _, backend, _ = make('move 10 10\nhold mouse\nmove 90 70\ndone "selected"\n')
        moving_back = asyncio.Event()
        execute = brain.executor.execute

        async def pause_on_return(cmd, frame):
            if brain._moving_back:
                moving_back.set()
                await asyncio.Event().wait()
            return await execute(cmd, frame)

        brain.executor.execute = pause_on_return
        job = asyncio.create_task(brain.run("select"))
        try:
            await asyncio.wait_for(moving_back.wait(), 2)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(job, 2)
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        assert [e.kind for e in backend.posted] == ["mouse_move", "mouse_down", "mouse_drag", "mouse_drag", "mouse_up"]
        first, back = backend.posted[0], backend.posted[-2]
        assert (back.x, back.y) == (first.x, first.y)
        assert brain.executor.held.describe() == "none"

    asyncio.run(run())
