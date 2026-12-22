"""Offline planner regressions. Never record the request or app contents."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_brain import make


@pytest.fixture(autouse=True)
def mac_host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def test_completion_trace_links_turn_action_observation_verdict_without_text():
    brain, _, _, _ = make(
        ["double 20 40\nwait 1\n", 'done "private answer"\n'],
        dry_run=False,
        app_response_timeout_s=0.01,
        early_done_threshold=None,
    )
    events = []
    brain.completion_trace = events.append
    asyncio.run(brain.run("private target"))
    log = "\n".join(events)
    assert "turn=1" in log and "action=double" in log and "action=wait" in log
    assert "frame=" in log and "observation=" in log and "check=explicit" in log
    assert "status=done" in log and "elapsed_ms=" in log
    assert "private" not in log and "20 40" not in log


def navigation(script, **kwargs):
    brain, provider, backend, decider = make(
        script, dry_run=False, platform="macos", app_client=True, background=True, app_response_timeout_s=0.02, **kwargs
    )
    return brain, provider, backend, decider


def test_no_change_after_open_shortcut_cannot_be_verified_by_guess():
    brain, *_ = navigation(['press cmd+o\ndone "attempted"\n'], max_turns=1)
    result = asyncio.run(brain.run("打开文件夹 A"))
    assert result.status == "unverified"


def test_idle_wait_does_not_spend_six_turns_or_accept_stale_frame():
    brain, provider, *_ = navigation(["double 10 10\nwait 50\n"] + ["wait 50\n"] * 5, max_turns=6)
    result = asyncio.run(brain.run("双击项目 A"))
    assert result.status == "unverified"
    assert len(provider.calls) <= 2
    assert [t.command for t in result.timings] == ["double 10 10"]


def test_explicit_delay_and_wait_before_action_are_preserved():
    for task, script in [
        ("双击项目 A，等待一秒", "double 10 10\nwait 1\n"),
        ("打开项目 A", "double 10 10\nwait 1\nclick 20 20\n"),
    ]:
        brain, *_ = navigation([script], max_turns=1)
        result = asyncio.run(brain.run(task))
        assert "wait 1" in [t.command for t in result.timings]


def listing(seq, heading, rows):
    from freefall.elements import ElementTable

    def label(value, x, y, role="AXStaticText", **extra):
        return dict(role=role, value=value, x=x, y=y, w=70, h=16, **extra)

    items = [label(heading, 300, 20), label("Name", 150, 65), label(f"{len(rows)} items", 300, 790, id="statusBarText")]
    for i, name in enumerate(rows):
        items += [label(name, 150, 110 + i * 32, "AXTextField"), label("Folder", 520, 110 + i * 32)]
    return ElementTable(str(seq), seq, 1280, 831, dict(enumerate(items, 1)))


def test_open_empty_folder_finishes_on_fresh_evidence_before_replanning():
    from freefall.elements import ElementStore
    from freefall.types import Frame

    brain, provider, _, decider = navigation(["double 170 118\nwait 1000\n", "wait 1000\n"])
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["Archive", "Archive.txt"]))
    execute = brain.executor.execute

    async def navigate(cmd, frame):
        result = await execute(cmd, frame)
        current = brain.ring.push(Frame(b"next", 1280, 831, brain.clock.now()))
        brain.elements.put(listing(current.seq, "Archive", []))
        return result

    brain.executor.execute = navigate
    result = asyncio.run(brain.run("双击Archive文件夹"))
    assert result.status == "done" and len(provider.calls) == 1
    assert not any("step_done" in c["questions"] for c in decider.calls)


def test_folder_evidence_rejects_ambiguous_and_incomplete_transitions():
    from freefall.brain.completion import FolderGoal

    before = listing(1, "Home", ["Archive", "Archive.txt"])
    goal = FolderGoal.from_table("打开名为「Archive」的文件夹", before)
    assert goal is not None
    assert not goal.matches(listing(2, "Home", ["Archive"]))
    assert not goal.matches(listing(2, "Archive.txt", []))
    assert not goal.matches(listing(2, "Archive", ["Archive"]))
    assert goal.matches(listing(2, "Archive", ["Child"]))
    assert FolderGoal.from_table("打开Archive然后找合同", before) is None
    assert FolderGoal.from_table("打开Archive", listing(1, "Home", ["Archive", "Archive"])) is None


def test_window_sharing_control_is_not_a_modal_but_dialog_content_still_blocks():
    from freefall.brain.completion import FolderGoal

    before = listing(1, "Home", ["Archive"])
    after = listing(2, "Archive", [])
    for table in (before, after):
        table.elements[77] = dict(
            role="AXButton", id="WindowSharingSessionButton", layer="dialog", x=10, y=20, w=12, h=12
        )
    goal = FolderGoal.from_table("双击Archive文件夹", before)
    assert goal and goal.matches(after)
    after.elements[78] = dict(role="AXButton", title="OK", layer="dialog", x=30, y=40, w=12, h=12)
    assert not goal.matches(after)


def test_unchanged_list_does_not_replay_a_dispatched_double_or_report_success():
    from freefall.elements import ElementStore

    brain, provider, *_ = navigation(["double 170 118\n", 'double 170 118\ndone "ok"\n'])
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["Archive"]))
    result = asyncio.run(brain.run("打开Archive"))
    assert len(provider.calls) == 1
    assert result.status == "unverified"


def test_selection_and_open_shortcut_require_actual_navigation():
    brain, *_ = navigation(['press cmd+o\ndone "attempted"\n'], max_turns=1)
    result = asyncio.run(brain.run("选中Archive文件夹，然后按 Command+O"))
    assert result.status == "unverified"


def test_real_planner_context_names_current_row_and_success_condition_only_for_single_goal():
    from freefall.elements import ElementStore

    for task, prefer_double in [
        ("打开Archive", True),
        ("双击Archive文件夹", True),
        ("打开Archive然后找合同", False),
        ("选中Archive文件夹，然后按 Command+O", False),
    ]:
        brain, provider, *_ = navigation(['say "clarify"\n'])
        brain.elements = ElementStore()
        brain.elements.put(listing(brain.ring.seq, "Home", ["Archive", "Archive.txt"]))
        asyncio.run(brain.run(task))
        context = provider.calls[0]["messages"][1].content
        assert task in context
        assert ("double the center of row #4" in context) == prefer_double
        if prefer_double:
            assert "empty folder" in context and "title" in context
            assert "wait" in context and "selection" in context


def test_verifier_keeps_requested_outcome_when_planner_only_claims_attempt():
    brain, _, _, decider = navigation(['done "attempted"\n'], max_turns=1)
    asyncio.run(brain.run("打开Archive文件夹"))
    prompt = next(c["text"] for c in decider.calls if "step_done" in c["questions"])
    assert "打开Archive文件夹" in prompt and "requested outcome" in prompt and "attempted" in prompt
    assert "regardless of the opening method" in prompt


@pytest.mark.parametrize(
    "task,command,overlap_read",
    [
        ("打开Archive", "double 170 118", True),
        ("双击Archive文件夹", "press cmd+o", False),
        ("选中Archive文件夹，然后按 Command+O", "double 170 118", False),
    ],
)
def test_last_frame_proves_folder_result_independent_of_opening_method(task, command, overlap_read):
    from freefall.elements import ElementStore
    from freefall.types import Frame

    brain, provider, *_ = navigation([command + "\n"], max_turns=1)
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["Archive"]))
    execute = brain.executor.execute
    read = brain.elements.wait_for

    async def navigate(cmd, frame):
        result = await execute(cmd, frame)
        current = brain.ring.push(Frame(b"animation", 1280, 831, brain.clock.now()))
        brain.elements.put(listing(current.seq, "Home", ["Archive"]))
        return result

    async def overlap(seq, *args, **kwargs):
        table = await read(seq, *args, **kwargs)
        if seq == 2:
            last = brain.ring.push(Frame(b"opened", 1280, 831, brain.clock.now()))
            brain.elements.put(listing(last.seq, "Archive", []))
            if not overlap_read:
                return brain.elements.latest
        return table

    brain.executor.execute = navigate
    brain.elements.wait_for = overlap
    result = asyncio.run(brain.run(task))
    assert result.status == "done"
    assert len(provider.calls) == 1


def test_planner_and_verifier_agree_on_explicit_shortcut_with_whitespace():
    from freefall.elements import ElementStore

    brain, provider, *_ = navigation(['say "clarify"\n'])
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["Archive"]))
    asyncio.run(brain.run("Select\tArchive then press Command+O"))
    context = provider.calls[0]["messages"][1].content
    assert "press #4" in context and "press cmd+o" in context
    assert "double the center" not in context


def test_unquoted_unique_folder_uses_exact_visible_spelling_for_verification():
    from freefall.brain.completion import FolderGoal

    table = listing(1, "Home", ["样本pdf.txt", "样本pdf"])
    goal = FolderGoal.from_table("打开样本 PDF", table)
    assert goal and goal.name == "样本pdf" and goal.row_id(table) == 6
    assert goal.matches(listing(2, "样本pdf", []))
    assert not goal.matches(listing(2, "样本 PDF", []))
    assert FolderGoal.from_table("打开「样本 PDF」", table) is None
    assert FolderGoal.from_table("打开样本 PDF", listing(1, "Home", ["样本pdf.txt"])) is None
    assert FolderGoal.from_table("打开样本 PDF", listing(1, "Home", ["样本pdf", "样本PDF"])) is None
    assert FolderGoal.from_table("打开样本 PDF", listing(1, "样本pdf", ["样本pdf"])) is None
    assert FolderGoal.from_table("打开A B", listing(1, "Home", ["AB"])) is None
    mixed = listing(1, "Home", ["样本 PDF", "样本pdf"])
    mixed.elements[5]["value"] = "Plain text"
    assert FolderGoal.from_table("打开样本 PDF", mixed) is None
    assert FolderGoal.from_table("打开样本 pDf", mixed) is None
    mixed.elements[5]["value"] = "Folder"
    assert FolderGoal.from_table("打开样本 PDF", mixed).row_id(mixed) == 4


@pytest.mark.parametrize(
    "task,expected",
    [
        ("打开样本 PDF", "double the center of row #4"),
        ("open 样本pdf", "double the center of row #4"),
        ("选中样本pdf文件夹，然后按 Command+O", "press #4"),
        ("请双击样本pdf文件夹", "double the center of row #4"),
        ("double-click 样本pdf", "double the center of row #4"),
    ],
)
def test_planner_chooses_one_method_and_keeps_the_actual_goal(task, expected):
    from freefall.elements import ElementStore

    brain, provider, *_ = navigation(['say "clarify"\n'])
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["样本pdf", "样本pdf.txt"]))
    asyncio.run(brain.run(task))
    context = provider.calls[0]["messages"][1].content
    assert task in context and expected in context
    assert ("press cmd+o" in context) == (expected == "press #4")
    assert ("double the center" in context) == (expected != "press #4")
    assert "empty folder" in context and "title" in context


def test_visible_control_and_shortcut_policy_is_mac_acting_only():
    from freefall.brain.prompt import system_prompt

    mac = system_prompt(platform="macos", app_client=True)
    assert "selection alone" in mac and "visible button" in mac
    assert "Prefer keyboard shortcuts inside an app" not in mac
    for options in (dict(platform="windows"), dict(platform="macos", guide=True), dict(platform="linux")):
        assert "selection alone" not in system_prompt(app_client=True, **options)


@pytest.mark.parametrize("space,point", [("pixels", "185 118"), ("norm1000", "145 142")])
def test_folder_gesture_uses_the_same_coordinates_as_the_list(space, point):
    from freefall.elements import ElementStore

    brain, provider, *_ = navigation(['say "clarify"\n'])
    brain.space = space
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", ["样本pdf", "样本pdf.txt"]))
    asyncio.run(brain.run("打开样本 PDF"))
    context = provider.calls[0]["messages"][1].content
    assert "@" + point.replace(" ", ",") in context
    assert f"double {point}" in context
    assert "press cmd+o" not in context


def test_mac_element_guidance_allows_list_gestures_without_changing_other_clients():
    from freefall.brain.prompt import system_prompt

    mac = system_prompt(platform="macos", app_client=True, elements=True)
    assert "Use coordinates only for things the list does not have" not in mac
    assert "they are faster and do not miss" not in mac
    assert "double X Y" in mac and "press #N selects" in mac
    assert "stale_target" in mac
    for platform, app_client in [("macos", False), ("windows", True), ("linux", True)]:
        other = system_prompt(platform=platform, app_client=app_client, elements=True)
        assert "Use coordinates only for things the list does not have" in other
        assert "press #N selects" not in other


@pytest.mark.parametrize("mode", ["background", "private_drive", "guide", "dry_run"])
@pytest.mark.parametrize("task", ["打开百度云盘 PDF", "打开蚯蚓 APP"])
def test_named_folder_context_across_mac_modes(mode, task):
    from freefall.elements import ElementStore

    target = "百度云盘pdf" if "PDF" in task else "蚯蚓APP"
    brain, provider, *_ = make(
        ['say "ok"\n'],
        platform="macos",
        app_client=True,
        dry_run=mode == "dry_run",
        guide=mode == "guide",
        private_drive=mode == "private_drive",
        background=mode == "background",
        max_turns=1,
    )
    brain.elements = ElementStore()
    brain.elements.put(listing(brain.ring.seq, "Home", [target + ".txt", target]))
    log = []
    brain.completion_trace = log.append
    result = asyncio.run(brain.run(task))
    assert any("hint=folder row=6" in entry for entry in log)
    assert target not in "\n".join(log)
    if mode in ("dry_run", "guide"):
        assert not provider.calls
        assert result.status == "done"
        commands = [t.command for t in result.timings]
        if mode == "guide":
            assert len(commands) == 2 and commands[0].startswith("point #6 ") and commands[1].startswith("say ")
        else:
            assert len(commands) == 2 and commands[0] == "double 185 150" and "预演" in result.summary
    else:
        assert "double 185 150" in provider.calls[0]["messages"][1].content


@pytest.mark.parametrize("mode", ["private_drive", "guide", "dry_run"])
@pytest.mark.parametrize("case", ["ambiguous", "stale", "multistep", "other_platform", "missing_kind"])
def test_no_inferred_folder_when_evidence_is_insufficient(mode, case, monkeypatch):
    from freefall.elements import ElementStore

    if case == "other_platform":
        as_brain_host(monkeypatch, "windows")
    brain, provider, *_ = make(
        ['say "ok"\n'],
        platform="windows" if case == "other_platform" else "macos",
        app_client=True,
        dry_run=mode == "dry_run",
        guide=mode == "guide",
        private_drive=mode == "private_drive",
        max_turns=1,
    )
    brain.elements = ElementStore()
    table = listing(brain.ring.seq - int(case == "stale"), "Home", ["Archive"] * (2 if case == "ambiguous" else 1))
    if case == "missing_kind":
        table.elements[5]["value"] = "Text"
    brain.elements.put(table)
    log = []
    brain.completion_trace = log.append
    asyncio.run(brain.run("打开Archive然后找合同" if case == "multistep" else "打开Archive"))
    assert not any("hint=folder" in entry for entry in log)
