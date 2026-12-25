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

    from freefall.modes import ExecutionMode
    from freefall.server.screen_directory import ScreenDirectory

    async def run():
        route = object.__new__(ScreenDirectory)
        route.s = SimpleNamespace(capabilities={"ax.directory"})
        route.brain = SimpleNamespace(task="打开左边窗口里的夏季文件夹", cfg=SimpleNamespace(mode=ExecutionMode.DRIVE))
        route.query = AsyncMock()
        await route.prepare(None, ["夏季"])
        route.query.assert_not_called()
        assert len(route.lines) == 1 and route.lines[0].startswith("say ")

    asyncio.run(run())


def test_spoken_window_preserves_literal_and_spoken_candidates():
    assert names_for("打开左边窗口里叫做夏季的那个文件夹") == ["叫做夏季的那个", "夏季", "叫做夏季的那个文件夹"]
    assert names_for("打开右边窗口里的「项目那个」文件夹") == ["项目那个"]
    assert "那个夏季" in names_for("把那个夏季文件夹打开")
    assert not names_for("把夏季和冬季文件夹打开")
