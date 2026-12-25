"""Measure offline Chinese label choice on synthetic option lists (no desktop or model)."""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.local import LocalDecider
from freefall.decide.base import Question


def cases() -> list[dict]:
    out = []
    for query, options, expected in [
        ("点击项目2", ["项目记录2", "项目2"], "项目2"),
        ("打开项目2", ["项目记录2", "项目2"], "项目2"),
        ("请选择项目2", ["项目记录2", "项目2"], "项目2"),
        ("帮我点一下项目2", ["项目记录2", "项目2"], "项目2"),
        ("项目2按钮", ["项目记录2", "项目2"], "项目2"),
        ("点击保存", ["保存并发送", "保存"], "保存"),
        ("打开保存", ["保存草稿", "保存"], "保存"),
        ("请点击保存", ["保存草稿", "保存"], "保存"),
        ("点击Save", ["Save As", "Save"], "Save"),
        ("打开Save", ["Save a Copy", "Save"], "Save"),
        ("点击Download", ["Download All", "Download"], "Download"),
        ("打开项目2", ["Button '项目记录2'", "Button '项目2'"], "Button '项目2'"),
    ]:
        out.append(
            dict(id=f"request-{query}-{expected}", group="request", text=query, options=options, expected=expected)
        )
    for query, options, expected in [
        ("项目20", ["项目2", "项目20"], "项目20"),
        ("打开项目20", ["项目2", "项目20"], "项目20"),
        ("项目2", ["项目20", "项目2"], "项目2"),
        ("点击保存", ["取消", "保存"], "保存"),
        ("点击取消", ["取消", "保存"], "取消"),
        ("保存", ["保存并发送", "保存"], "保存"),
        ("点击 Save As", ["Save", "Save As"], "Save As"),
    ]:
        out.append(dict(id=f"guard-{query}-{expected}", group="guard", text=query, options=options, expected=expected))
    return out


async def run_cases(items: list[dict]) -> list[dict]:
    decider = LocalDecider()
    results = []
    for case in items:
        question = Question("target", "choice", "Which?", options=case["options"])
        answer = (await decider.decide([question], text=case["text"]))[0]
        selected = answer.choice
        outcome = "correct" if selected == case["expected"] else "wrong_target"
        results.append(
            dict(
                id=case["id"],
                group=case["group"],
                text=case["text"],
                options=case["options"],
                expected=case["expected"],
                selected=selected,
                outcome=outcome,
            )
        )
    return results


def summarize(results: list[dict], group: str | None = None) -> dict[str, int]:
    rows = [r for r in results if group is None or r["group"] == group]
    return {name: sum(r["outcome"] == name for r in rows) for name in ("correct", "wrong_target")}


def run() -> dict:
    results = asyncio.run(run_cases(cases()))
    return dict(
        cases=len(results),
        summary=summarize(results),
        guard_summary=summarize(results, "guard"),
        results=results,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
