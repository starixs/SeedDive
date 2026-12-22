"""A native receipt describes dispatch, never the observed task outcome."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.providers.fake import FakeProvider
from test_typed_element_receipt import session


@pytest.mark.parametrize(
    "reply,expected",
    [
        (dict(ok=True, observed=dict(via="pid-events", value="private")), "receipt=ack via=pid-events"),
        (dict(ok=False, error="mode_unavailable", observed=dict(via="none")), "receipt=mode_unavailable via=none"),
        (dict(ok=False, error="private error", observed=dict(via="private")), "receipt=other via=unknown"),
        (None, "receipt=no_ack via=unknown"),
    ],
)
def test_receipts_are_redacted_and_never_retry_unknown_input(reply, expected):
    async def run():
        s = await session()
        try:
            s.request = AsyncMock(return_value=reply)
            brain = s.brain(model=FakeProvider(script=["double 20 14\n"]), planning=True)
            brain.cfg.max_turns = 1
            events = []
            brain.completion_trace = events.append
            result = await brain.run("private target")
            trace = "\n".join(events)
            assert expected in trace
            assert "private" not in trace and "20 14" not in trace
            assert s.request.await_count == 1
            assert result.status != "done"
            if reply and reply.get("error") == "mode_unavailable":
                assert "paused" in result.summary.lower() or "暂停" in result.summary
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error,transition,expected",
    [
        ("press_unverified", "late", "done"),
        ("press_unverified", "before_ack", "done"),
        ("press_unverified", "none", "unverified"),
        ("press_unverified", "selection", "unverified"),
        ("press_unverified", "stale", "unverified"),
        ("press_unverified", "wrong", "unverified"),
        ("press_unverified", "takeover", "stopped"),
        ("mode_unavailable", "before_ack", "stopped"),
        (None, "late", "done"),
    ],
)
def test_uncertain_folder_receipt_stops_queue_and_checks_only_new_evidence(monkeypatch, error, transition, expected):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            first = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            s.elements.put(listing(first.seq, "Home", ["Archive"]))
            model = FakeProvider(script=['double 170 118\nclick 300 200\ndone "ok"\n', "double 170 118\n"])
            brain = s.brain(model=model, planning=True)
            brain.cfg.app_response_timeout_s = 0.05
            actions = []

            def update():
                if transition == "takeover":
                    brain.interrupt("user input")
                captured = 1.0 if transition == "stale" else 3.0
                f = s.ring.push(Frame(b"new", 1280, 831, s.clock.now(), meta={"captured": captured}))
                title = {"selection": "Home", "wrong": "Other"}.get(transition, "Archive")
                s.elements.put(listing(f.seq, title, ["Archive"] if title == "Home" else []))

            async def request(*args, cmds):
                actions.append(cmds[0]["line"])
                if transition in ("late", "takeover"):
                    asyncio.get_running_loop().call_soon(update)
                elif transition != "none":
                    update()
                return dict(ok=False, error=error, observed={"via": "ax-press"}, at=2.0) if error else None

            s.request = request
            result = await brain.run("双击Archive文件夹")
            assert result.status == expected
            assert len(model.calls) == 1
            assert actions == ["double 170 118"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "script,channel,expected",
    [
        ("press cmd+o", "ax-value", []),
        ("click 170 150\npress cmd+o", "ax-value", []),
        ("press #6\npress cmd+o", "ax-value", []),
        ("double 170 150", "ax-value", []),
        ("click 170 118\npress cmd+o", "pid-events", ["click 170 118"]),
        ("press #4\npress cmd+o", "ax-focus", ["press #4"]),
        ("press #4\npress cmd+o", "unverified_value", ["press #4"]),
        ("click 170 118\npress cmd+o", "ax-value", ["click 170 118", "press cmd+o"]),
    ],
)
def test_folder_shortcut_requires_confirmed_target(monkeypatch, script, channel, expected):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            first = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            s.elements.put(listing(first.seq, "Home", ["Archive", "Archive old"]))
            model = FakeProvider(script=[script + "\n"])
            brain = s.brain(model=model, planning=True)
            brain.cfg.max_turns = 1
            brain.cfg.app_response_timeout_s = 0.05
            actions = []

            async def request(*args, cmds):
                actions.append(cmds[0]["line"])
                if actions[-1] == "press cmd+o":
                    f = s.ring.push(Frame(b"opened", 1280, 831, s.clock.now()))
                    s.elements.put(listing(f.seq, "Archive", []))
                if channel == "unverified_value":
                    return dict(ok=True, observed={"via": "ax-value"})
                return dict(ok=True, observed={"via": channel, "ax_result": "selected"})

            s.request = request
            result = await brain.run("选中Archive文件夹，然后按 Command+O")
            assert actions == expected
            assert (result.status == "done") == (len(expected) == 2)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["parent", "row", "missing", "dialog", "moved_after_selection"])
def test_shortcut_does_not_use_a_replaced_list(monkeypatch, change):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            f = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            s.elements.put(listing(f.seq, "Home", ["Archive"]))
            model = FakeProvider(script=["click 170 118\npress cmd+o\n"])
            brain = s.brain(model=model, planning=True)
            actions = []

            async def request(*args, cmds):
                actions.append(cmds[0]["line"])
                newer = s.ring.push(Frame(b"new", 1280, 831, s.clock.now()))
                changed = listing(newer.seq, "Other" if change == "parent" else "Home", ["Archive"])
                if change == "row":
                    changed.elements[4]["value"] = "Archive old"
                if change == "moved_after_selection":
                    changed.elements[4]["y"] += 4
                if change == "dialog":
                    changed.elements[1]["layer"] = "dialog"
                if change == "missing":
                    s.elements.clear()
                else:
                    s.elements.put(changed)
                return dict(ok=True, observed={"via": "ax-value", "ax_result": "selected"})

            s.request = request
            trace = []
            brain.completion_trace = trace.append
            result = await brain.run("打开Archive文件夹")
            log = "\n".join(trace)
            reason = {
                "parent": "parent_changed",
                "row": "target_missing",
                "missing": "table_missing",
                "dialog": "overlay",
                "moved_after_selection": "row_changed",
            }[change]
            assert f"stage=preflight reason={reason}" in log
            assert "sent=0" in log and "verb=press" in log
            assert "Archive" not in log and "Home" not in log and "170 118" not in log
            assert actions == ["click 170 118"]
            assert result.status != "done"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("moved", [False, True])
def test_numbered_folder_survives_unrelated_table_refresh_only(monkeypatch, moved):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            f = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            first = listing(f.seq, "Home", ["Archive"])
            s.elements.put(first)
            brain = s.brain(model=FakeProvider(script=["press #4\npress cmd+o\n"]), planning=True)
            brain.cfg.max_turns = 1
            original = s.label
            actions = []

            async def refresh(label, *args, **kwargs):
                if label == "Working" and not actions and brain.table is first:
                    current = listing(f.seq, "Home", ["Archive"])
                    current.table = "refreshed"
                    current.elements[3]["value"] = "free space changed"
                    if moved:
                        current.elements[4]["x"] += 40
                    s.elements.put(current)
                await original(label, *args, **kwargs)

            async def request(*args, cmds):
                actions.append(cmds[0]["line"])
                if actions[-1] == "press cmd+o":
                    fresh = s.ring.push(Frame(b"opened", 1280, 831, s.clock.now()))
                    s.elements.put(listing(fresh.seq, "Archive", []))
                return dict(ok=True, observed={"via": "ax-value", "ax_result": "selected"})

            s.label = refresh
            s.request = request
            result = await brain.run("选中Archive文件夹，然后按 Command+O")
            assert actions == ([] if moved else ["press #4", "press cmd+o"])
            assert (result.status == "done") == (not moved)
        finally:
            await s.close()

    asyncio.run(run())


def test_native_diagnostics_only_include_allowed_fields():
    from freefall.server.dispatch import input_diagnostics

    assert input_diagnostics(
        {"front": "0", "posted": "5", "ax_result": "cannot_complete", "value": "private title", "detail": "secret"}
    ) == {"front": 0, "posted": 5, "ax_result": "cannot_complete"}
    for value in ("secret", -1, "300000", True, [], None, {}):
        assert input_diagnostics({"front": value, "posted": value, "ax_result": value}) == {}
    assert input_diagnostics(None) == {}
    assert input_diagnostics(
        {"ax_action": "AXOpenFinderItem", "ax_code": "-25208", "ax_result": "not_implemented"}
    ) == {
        "ax_action": "AXOpenFinderItem",
        "ax_code": -25208,
        "ax_result": "not_implemented",
    }
    for reason in ("menu_disabled", "menu_ambiguous", "menu_missing", "menu_changed", "menu_command_mismatch"):
        assert input_diagnostics({"ax_action": "AXPressMenu", "ax_result": reason, "title": "private"}) == {
            "ax_action": "AXPressMenu",
            "ax_result": reason,
        }
    for private in ("-25208 x", " -22", "１２", "04", "-0", "-2147483649", "1" * 200, None, [], 12):
        assert input_diagnostics({"ax_action": private, "ax_code": private}) == {}


@pytest.mark.parametrize("case", ["missing", "ambiguous", "no_table", "dialog", "truncated", "no_kind"])
def test_requested_folder_shortcut_requires_a_unique_source_row(monkeypatch, case):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            frame = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            rows = {"missing": ["Other"], "ambiguous": ["Archive", "Archive"]}.get(case, ["Archive"])
            source = listing(frame.seq, "Home", rows)
            if case == "dialog":
                source.elements[1]["layer"] = "dialog"
            if case == "no_kind":
                source.elements[5]["value"] = "Document"
            source.truncated = case == "truncated"
            if case == "no_table":
                s.elements.clear()
            else:
                s.elements.put(source)
            s.request = AsyncMock(return_value=dict(ok=True, observed={"via": "pid-events"}))
            brain = s.brain(model=FakeProvider(script=["press cmd+o\n"]), planning=True)
            brain.cfg.max_turns = 1
            trace = []
            brain.completion_trace = trace.append
            result = await brain.run("选中Archive文件夹，然后按 Command+O")
            s.request.assert_not_awaited()
            assert result.status != "done"
            reason = {
                "missing": "target_missing",
                "ambiguous": "target_ambiguous",
                "no_table": "table_missing",
                "dialog": "overlay",
                "truncated": "table_truncated",
                "no_kind": "folder_kind_missing",
            }[case]
            assert any(
                "stage=preflight" in line and "verb=press" in line and f"reason={reason}" in line for line in trace
            )
            assert not any("Archive" in line for line in trace)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("gesture", ["double 170 118", "click 170 118 x2"])
@pytest.mark.parametrize("effect", ["selected", "opened", "uncertain"])
def test_equivalent_directory_gestures_verify_once_without_replay(monkeypatch, gesture, effect):
    from brain_host import as_brain_host
    from freefall.decide.fake import FakeDecider
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            first = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            s.elements.put(listing(first.seq, "Home", ["Archive"]))
            sent = []
            tail = 'done "ok"' if effect == "selected" else "double 170 118"
            brain = s.brain(model=FakeProvider(script=[f"{gesture}\n{tail}\n"]), planning=True)
            brain.cfg.max_turns = 1
            brain.cfg.app_response_timeout_s = 0.01
            brain.decider = FakeDecider({"step_done": 0.99})

            async def request(*args, cmds):
                line = cmds[0]["line"]
                if not line.startswith("done "):
                    sent.append(line)
                    fresh = s.ring.push(Frame(b"after", 1280, 831, s.clock.now()))
                    if effect == "selected":
                        s.elements.put(listing(fresh.seq, "Home", ["Archive"]))
                    else:
                        s.elements.put(listing(fresh.seq, "Archive", []))
                return None if effect == "uncertain" else dict(ok=True, observed={"via": "pid-events"})

            s.request = request
            result = await brain.run("打开Archive")
            assert sent == [gesture]
            assert result.status == ("unverified" if effect == "selected" else "done")
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "task,gesture,bind",
    [
        ("打开Archive", "double 170 118", True),
        ("进入Archive文件夹", "click 170 118 x2", True),
        ("open folder Archive", "double 170 118", True),
        ("双击Archive文件夹", "double 170 118", False),
        ("double-click Archive", "click 170 118 x2", False),
        ("选中Archive文件夹，然后按 Command+O", "double 170 118", False),
        ("打开Archive", "click 170 118", False),
    ],
)
def test_only_result_navigation_binds_folder_row(monkeypatch, task, gesture, bind):
    from brain_host import as_brain_host
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            # The native Mac client omits platform in session.create.
            if task != "打开Archive":
                s.platform = "macos"
            first = s.ring.push(Frame(b"home", 1280, 831, s.clock.now()))
            s.elements.put(listing(first.seq, "Home", ["Archive"]))
            brain = s.brain(model=FakeProvider(script=[gesture + "\n"]), planning=True)
            brain.cfg.max_turns = 1
            s.request = AsyncMock(return_value=dict(ok=False, error="mode_unavailable"))
            await brain.run(task)
            assert s.request.await_count == 1
            sent = s.request.await_args.kwargs["cmds"][0]
            assert sent["line"] == gesture
            assert sent.get("open_folder") == (dict(table=str(first.seq), n=4) if bind else None)
        finally:
            await s.close()

    asyncio.run(run())
