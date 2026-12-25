"""Measure Chinese result-target grounding (结果 / 第二个结果) on synthetic control lists."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def c(i: int, name: str = "结果", role: str = "AXButton", **extra) -> dict:
    return dict(role=role, title=name, x=10, y=20 + i * 24, w=80, h=20, **extra)


def rows(count: int, name: str = "结果", role: str = "AXButton") -> list[dict]:
    return [c(i, name, role) for i in range(count)]


def cases() -> list[dict]:
    decoy = c(0, "取消", id="结果", value="结果")
    return [
        dict(id="click-plain-result", query="点击结果", controls=[c(0, "结果"), c(1, "下载")], expected=0),
        dict(id="first-result", query="第一个结果", controls=rows(4), expected=0),
        dict(id="second-result", query="第二个结果", controls=rows(4), expected=1),
        dict(id="third-result", query="第三个结果", controls=rows(4), expected=2),
        dict(id="last-result", query="最后一个结果", controls=rows(4), expected=3),
        dict(id="countdown-second-result", query="倒数第二个结果", controls=rows(4), expected=2),
        dict(id="digit-position", query="第2个结果", controls=rows(4), expected=1),
        dict(id="click-second-result", query="点击第二个结果", controls=rows(4), expected=1),
        dict(
            id="mixed-labels",
            query="第二个结果",
            controls=[c(0, "下载"), c(1, "结果"), c(2, "下载"), c(3, "结果")],
            expected=3,
        ),
        dict(id="ten-results", query="第十个结果", controls=rows(12), expected=9),
        dict(id="hidden-id-second", query="第二个结果", controls=[decoy, c(1), c(2), c(3)], expected=2),
        dict(id="hidden-id-digit", query="第2个结果", controls=[decoy, c(1), c(2), c(3)], expected=2),
        dict(id="too-far", query="第三个结果", controls=rows(2), expected=None),
        dict(id="no-result-rows", query="第一个结果", controls=rows(3, "下载"), expected=None),
        dict(id="hidden-id-only", query="第二个结果", controls=[decoy], expected=None),
        dict(id="role-mismatch", query="第二个下载链接", controls=rows(8, "结果", "AXLink"), expected=None),
        dict(id="zero-result", query="第0个结果", controls=rows(4), expected=None),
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
