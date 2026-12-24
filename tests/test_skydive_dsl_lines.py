import pytest

from freefall.skydive.dsl import DSLStreamParser, parse_dsl_line


@pytest.mark.parametrize(
    "line",
    [
        "Click option 1 or 2",
        "点击 2026-12-23 报告",
        "double_click 12 34 56",
        "右击 12 34 报告",
        "move -1 500",
        "click 1001 0",
        "click 1.2 3",
        "drag 1 2 to 3 4",
        "scroll 1 2 3",
        "draw_line 1 2 3 4 5",
        "draw_box item 1 2 3 4",
        "draw_ink 1 2 3 4 5",
        '<click x="1001" y="2" />',
        "<click>option 1 or 2</click>",
        "Click option <｜｜point｜｜>[[1,2]]<｜｜/point｜｜>",
    ],
)
def test_reject_invalid_coordinates(line):
    assert parse_dsl_line(line) is None


def test_only_valid_pointer_lines_become_ready():
    parser = DSLStreamParser()
    events = parser.feed("Click option 1") + parser.feed(" or 2\n点击 2026-12-23 报告\n点击 0, 1000")
    events += parser.finish()
    assert [e.command.args for e in events if e.kind == "ready"] == [{"x": 0, "y": 1000}]


def test_scroll_deltas_and_numeric_labels():
    assert parse_dsl_line("scroll 0 -120").args == {"x": 500, "y": 500, "dx": 0, "dy": -120}
    assert parse_dsl_line("scroll 1 2 -3 4").args == {"x": 1, "y": 2, "dx": -3, "dy": 4}
    assert parse_dsl_line("draw_label 1 2 2026-12-23 报告").args["text"] == "2026-12-23 报告"


def test_multi_point_commands_preserve_order():
    assert parse_dsl_line("拖动 10 20 30 40").args == {"x1": 10, "y1": 20, "x2": 30, "y2": 40}
    assert parse_dsl_line("ink 10,20 30,40 50,60").args["points"] == [(10, 20), (30, 40), (50, 60)]
