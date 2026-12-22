import pytest

from freefall.brain.completion import spoken_folder
from freefall.server.screen_directory import names_for


@pytest.mark.parametrize("name", [f"项目 {n} 文档" for n in range(75)])
@pytest.mark.parametrize(
    "template,side,app",
    [
        ("打开右边那个访达窗口里的{}文件夹。", "right", "访达"),
        ("帮我打开左边那个窗口，里面那个{}。", "left", None),
        ("帮我把那个……{}文件夹打开。", None, None),
        ("请进入上方的窗口中的{}文件夹", "top", None),
    ],
)
def test_spoken_constraints(template, side, app, name):
    words = template.format(name)
    goal = spoken_folder(words)
    assert (goal.side, goal.app) == (side, app)
    assert names_for(words)[0] == name


@pytest.mark.parametrize(
    "words", ["打开右边窗口里的项目文件夹然后删除", "打开左边窗口里的项目并退出", "打开右边窗口里的项目，等待三秒"]
)
def test_no_truncated_instruction(words):
    assert spoken_folder(words) is None


def test_same_name_with_or_without_folder_suffix_remains_ambiguous():
    assert names_for("打开左边窗口里的夏季文件夹") == ["夏季", "夏季文件夹"]
    assert names_for("打开左边窗口里的夏季") == ["夏季"]


def test_unsupported_client_never_falls_back_to_coordinate_input():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.server.screen_directory import ScreenDirectory

    async def run():
        route = object.__new__(ScreenDirectory)
        route.s = SimpleNamespace(capabilities={"ax.directory"})
        route.brain = SimpleNamespace(task="打开左边窗口里的夏季文件夹", cfg=SimpleNamespace(background=False))
        route.query = AsyncMock()
        await route.prepare(None, ["夏季"])
        route.query.assert_not_called()
        assert len(route.lines) == 1 and route.lines[0].startswith("say ")

    asyncio.run(run())


@pytest.mark.parametrize("prefix", ["这个", "那个"])
def test_spoken_directory_keeps_literal_demonstratives(prefix):
    words = f"打开右边那个访达窗口里的{prefix}夏季"
    assert names_for(words) == ["夏季", prefix + "夏季"]
    assert names_for("帮我把那个……夏季文件夹打开") == ["夏季", "夏季文件夹"]


@pytest.mark.parametrize("words", ["打开右边窗口里的那个夏季文件夹", "把这个夏季文件夹打开"])
def test_four_spoken_spellings_never_send_a_partial_query(words):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.server.screen_directory import ScreenDirectory

    route = object.__new__(ScreenDirectory)
    route.s = SimpleNamespace(capabilities={"ax.directory", "ax.directory.window"})
    route.brain = SimpleNamespace(task=words, cfg=SimpleNamespace(background=False))
    route.query = AsyncMock(return_value=({}, "missing"))
    route.lines = []
    asyncio.run(route.prepare(None, names_for(words)))
    route.query.assert_not_called()
    assert len(route.lines) == 1 and route.lines[0].startswith("say ")


@pytest.mark.parametrize("name", ["夏季", "那个夏季", "这个夏季", "夏季文件夹", "那个夏季文件夹"])
def test_spoken_name_after_clarification_is_exact(name):
    words = f"打开右边那个访达窗口里名为{name}的文件夹"
    goal = spoken_folder(words)
    assert (goal.side, goal.app) == ("right", "访达")
    assert names_for(words) == [name]
    assert names_for(f"把名为{name}的文件夹打开") == [name]


@pytest.mark.parametrize(
    "name", ["", "夏季/记录", "夏季然后重命名", "夏季如果存在", "夏季等三秒", "夏季 then wait", "售后", "后端"]
)
def test_unsupported_explicit_name_stays_on_the_clarification_path(name):
    from freefall.brain.completion import navigation_target

    words = f"打开右边窗口里名为{name}的文件夹"
    goal = spoken_folder(words)
    assert goal is not None and not goal.name
    assert navigation_target(words) is None
    assert names_for(words) == []
