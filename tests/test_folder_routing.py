"""Routing regressions at the session boundary, before app-name shortening."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from brain_host import as_brain_host
from freefall.types import Frame
from test_completion_feedback import listing
from test_typed_element_receipt import session


@pytest.mark.parametrize("mode", ["guide", "dry-run", "drive", "background"])
@pytest.mark.parametrize(
    "task,rows,planned",
    [
        ("打开蚯蚓 APP", ["蚯蚓APP", "蚯蚓APP.txt"], True),
        ("打开蚯蚓APP", ["蚯蚓APP"], True),
        ("打开Star Dive", ["Star Dive"], True),
        ("打开蚯蚓 APP", ["蚯蚓APP", "蚯蚓App"], True),
        ("打开Safari应用", ["Safari"], False),
        ("打开Safari", ["Safari.txt"], False),
        ("open https://example.com", ["https://example.com"], False),
        ("打开蚯蚓 APP", ["蚯蚓APP.txt"], False),
    ],
)
def test_open_route_uses_the_original_request(monkeypatch, mode, task, rows, planned):
    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.mode = mode
            s.modes = {mode}
            s.platform = "macos"
            s.consent = True
            frame = s.ring.push(Frame(b"finder", 1280, 831, s.clock.now()))
            s.elements.put(listing(frame.seq, "Home", rows))
            s.start_instant = Mock()
            s.plan = AsyncMock()
            monkeypatch.setattr("freefall.server.session.scripted", lambda _: False)
            await s.start(task)
            if planned:
                s.start_instant.assert_not_called()
                await s.job
                assert s.plan.await_args.args[1].title == task
            else:
                s.start_instant.assert_called_once()
                s.plan.assert_not_called()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "text,target,kind,expected",
    [
        ("打开蚯蚓 APP", "蚯蚓APP", "Folder", True),
        ("打开Safari应用", "Safari", "Folder", False),
        ("打开蚯蚓 APP", "蚯蚓APP.txt", "Folder", False),
        ("打开Archive", "Archive", "Document", False),
    ],
)
def test_truncated_list_never_proves_a_shorter_app_name(monkeypatch, text, target, kind, expected):
    from freefall import instant

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            f = s.ring.push(Frame(b"list", 1280, 831, s.clock.now()))
            source = listing(f.seq, "Home", [target])
            source.truncated = True
            source.elements[5]["value"] = kind
            s.elements.put(source)
            intent = instant.match(text, platform=s.platform, app=s.target_app)
            assert intent and intent.kind == "open"
            assert await s._needs_screen_open(text, intent) is expected
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind, header, expected", [("Folder", True, True), ("Text", True, False), ("Folder", False, False)]
)
def test_full_truncated_table_may_lose_the_status_bar(monkeypatch, kind, header, expected):
    from freefall import instant
    from freefall.elements import MAX_ELEMENTS

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.platform = "macos"
            f = s.ring.push(Frame(b"list", 1280, 831, s.clock.now()))
            source = listing(f.seq, "Home", ["蚯蚓APP"])
            # Actionable controls sort before labels. The status bar at the
            # bottom can be outside the first MAX_ELEMENTS of a real table.
            del source.elements[3]
            if not header:
                source.elements[1]["role"] = source.elements[2]["role"] = "AXGroup"
            source.truncated = True
            source.elements[5]["value"] = kind
            for n in range(6, MAX_ELEMENTS + 2):
                source.elements[n] = dict(role="AXStaticText", value="Other", x=700, y=120, w=50, h=16)
            assert len(source) == MAX_ELEMENTS
            s.elements.put(source)
            text = "打开蚯蚓 APP"
            intent = instant.match(text, platform=s.platform, app=s.target_app)
            assert await s._needs_screen_open(text, intent) is expected
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["guide", "dry-run", "drive", "background"])
def test_directory_capable_screen_keeps_full_app_like_folder_name(monkeypatch, mode):
    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.mode, s.modes, s.platform, s.consent = mode, {mode}, "macos", True
            s.capture_mode, s.target_app = "screen", None
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.directory"}
            s.ring.push(Frame(b"finder", 1280, 831, s.clock.now()))
            s.start_instant, s.plan = Mock(), AsyncMock()
            monkeypatch.setattr("freefall.server.session.scripted", lambda _: False)
            await s.start("打开蚯蚓 APP")
            s.start_instant.assert_not_called()
            await s.job
            assert s.plan.await_args.args[1].title == "打开蚯蚓 APP"
        finally:
            await s.close()

    asyncio.run(run())


def test_explicit_followup_open_is_independent_but_sequences_are_not():
    from freefall.brain.completion import result_only_navigation
    from freefall.server.screen_directory import names_for

    assert names_for("再打开归档文件夹。")[0] == "归档"
    assert result_only_navigation("再打开归档文件夹。")
    assert not names_for("打开归档文件夹再打开其他文件夹")
    assert not names_for("再试一次")


@pytest.mark.parametrize(
    "task",
    [
        "请帮我把归档文件夹打开。",
        "把归档点开",
        "麻烦你打开一下归档文件夹。",
        "打开归档那个文件夹",
        "打开那个归档文件夹",
        "帮我点开归档",
        "打开归 档文件夹。",
    ],
)
def test_spoken_directory_request(task):
    from freefall.brain.completion import result_only_navigation
    from freefall.server.screen_directory import names_for

    assert result_only_navigation(task)
    names = names_for(task)
    assert "归档" in names
    assert len(names) <= 3


def test_spoken_directory_preserves_literal_and_intent_boundaries():
    from freefall.server.screen_directory import names_for

    assert "项目那个" in names_for("打开项目那个文件夹")
    assert names_for("打开「项目那个」文件夹") == ["项目那个"]
    assert names_for("打开归档文件") == ["归档文件"]
    for text in (
        "把归档打开然后删除",
        "不要把归档打开",
        "把归档打开吗？",
        "把归档和计划都打开",
        "把它打开",
        "把这个打开",
        "先把归档打开",
        "打开那个文件夹",
        "打开归档，接着删除",
    ):
        assert not names_for(text)


@pytest.mark.parametrize("task", ["麻烦帮我打开一下那个归档文件夹", "把叫做归档的那个文件夹打开", "请打开归档文件夹吧"])
def test_spoken_fillers_can_be_combined(task):
    from freefall.server.screen_directory import names_for

    assert "归档" in names_for(task)


def test_no_unqualified_or_partial_name_when_speech_is_unclear():
    from freefall.server.screen_directory import names_for

    for task in (
        "打开一下那个文件夹",
        "打开这个文件夹",
        "把这个和那个一起打开",
        "把归档删掉再打开",
        "打开文件夹",
        "把这个文件夹打开",
        "打开一下它",
    ):
        assert not names_for(task)
    assert names_for("打开「那个」文件夹") == ["那个"]
