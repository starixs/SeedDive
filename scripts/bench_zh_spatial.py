"""Measure Chinese spatial-qualifier grounding (左上角 / 右上角 / 最下面 ...) on synthetic controls."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def ctrl(name: str, x: int, y: int, role: str = "AXButton", **extra) -> dict:
    return dict(role=role, title=name, x=x, y=y, w=80, h=24, **extra)


def corners(name: str = "关闭") -> list[dict]:
    return [
        ctrl(name, 40, 30),
        ctrl(name, 300, 30),
        ctrl(name, 40, 300),
        ctrl(name, 300, 300),
    ]


def edges(name: str = "关闭") -> list[dict]:
    return [
        ctrl(name, 40, 60),
        ctrl(name, 200, 30),
        ctrl(name, 80, 300),
        ctrl(name, 320, 200),
    ]


def cases() -> list[dict]:
    corner_controls = corners()
    edge_controls = edges()
    saves_with_draft = [ctrl("保存草稿", 40, 30), ctrl("保存", 300, 30), ctrl("保存", 40, 300)]
    list_controls = [ctrl("下载", 20, 20 + i * 30) for i in range(4)]
    return [
        dict(id="top-left-corner", query="点击左上角的关闭按钮", controls=corner_controls, expected=0),
        dict(id="top-right-corner", query="右上角的关闭按钮", controls=corner_controls, expected=1),
        dict(id="bottom-left-corner", query="左下角的关闭按钮", controls=corner_controls, expected=2),
        dict(id="bottom-right-corner", query="右下角那个关闭按钮", controls=corner_controls, expected=3),
        dict(id="polite-top-left", query="请帮我点左上角的关闭按钮", controls=corner_controls, expected=0),
        dict(id="top-edge", query="最上面的关闭按钮", controls=edge_controls, expected=1),
        dict(id="bottom-edge", query="最下面的关闭按钮", controls=edge_controls, expected=2),
        dict(id="left-edge", query="最左边的关闭按钮", controls=edge_controls, expected=0),
        dict(id="right-edge", query="最右边的关闭按钮", controls=edge_controls, expected=3),
        dict(id="top-synonym", query="点击最上方的关闭按钮", controls=edge_controls, expected=1),
        dict(id="right-synonym", query="点击右侧的关闭按钮", controls=edge_controls, expected=3),
        dict(id="exact-name-beats-draft", query="右上角的保存按钮", controls=saves_with_draft, expected=1),
        dict(id="bottom-exact-name", query="最下面的保存按钮", controls=saves_with_draft, expected=2),
        dict(id="single-control", query="左上角的关闭按钮", controls=corner_controls[:1], expected=0),
        dict(id="list-first", query="最上面的下载按钮", controls=list_controls, expected=0),
        dict(id="list-last", query="最下面的下载按钮", controls=list_controls, expected=3),
        dict(id="guard-top-tie", query="最上面的关闭按钮", controls=corner_controls, expected=None),
        dict(id="guard-left-tie", query="最左边的关闭按钮", controls=corner_controls, expected=None),
        dict(id="guard-no-direction", query="点击关闭按钮", controls=corner_controls, expected=None),
        dict(id="guard-wrong-name", query="左上角的保持按钮", controls=corner_controls, expected=None),
        dict(id="guard-role-mismatch", query="左上角的关闭链接", controls=corner_controls, expected=None),
        dict(
            id="guard-disabled-skipped",
            query="最下面的关闭按钮",
            controls=[ctrl("关闭", 40, 30), ctrl("关闭", 40, 300), ctrl("关闭", 40, 300, enabled=False)],
            expected=1,
        ),
        dict(
            id="guard-opposite-action",
            query="最右边的下载链接",
            controls=[ctrl("取消下载", 40, 30, "AXLink"), ctrl("取消下载", 400, 30, "AXLink")],
            expected=None,
        ),
        dict(
            id="role-button-over-link",
            query="最右边的下载按钮",
            controls=[ctrl("下载", 40, 30), ctrl("下载", 400, 30, "AXLink")],
            expected=0,
        ),
        dict(
            id="role-button-over-tab",
            query="最右边的下载按钮",
            controls=[ctrl("下载", 40, 30), ctrl("下载", 400, 30, "AXTab")],
            expected=0,
        ),
        dict(
            id="corner-row-jitter",
            query="点击右上角的关闭按钮",
            controls=[ctrl("关闭", 40, 30), ctrl("关闭", 400, 31)],
            expected=1,
        ),
        dict(
            id="corner-row-jitter-reversed",
            query="点击右上角的关闭按钮",
            controls=[ctrl("关闭", 400, 31), ctrl("关闭", 40, 30)],
            expected=0,
        ),
    ]


def run() -> dict:
    results = []
    for case in cases():
        controls = case["controls"]
        hit = match_ax(case["query"], controls)
        selected = next((i for i, ctrl in enumerate(controls) if hit and ctrl is hit[0]), None)
        expected = case["expected"]
        if selected == expected:
            outcome = "resolved" if expected is not None else "abstained"
        elif selected is None:
            outcome = "abstained"
        else:
            outcome = "wrong_target"
        results.append(dict(id=case["id"], query=case["query"], selected=selected, expected=expected, outcome=outcome))
    summary = {name: sum(r["outcome"] == name for r in results) for name in ("resolved", "abstained", "wrong_target")}
    return dict(cases=len(results), summary=summary, results=results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
