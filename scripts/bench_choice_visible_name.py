"""Measure whether the offline choice decider scores only a control's visible name."""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, _CLARIFY, _choice_name


def cases() -> list[dict]:
    draft_vs_final = ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"]
    rows = [
        ("decoy-value-final", "decoy", "点击最终版", draft_vs_final, "none of these"),
        ("decoy-value-draft", "decoy", "点击草稿", draft_vs_final, "none of these"),
        (
            "decoy-value-button",
            "decoy",
            "点击发送",
            ["1. AXButton '保存' = '发送'", "2. AXButton '取消'", "none of these"],
            "none of these",
        ),
        ("guard-name-first", "guard", "点击名称", draft_vs_final, draft_vs_final[0]),
        ("guard-name-second", "guard", "点击备注", draft_vs_final, draft_vs_final[1]),
        (
            "guard-whole-label",
            "guard",
            "点击保存",
            ["1. AXButton '保存并发送' = '发送'", "2. AXButton '保存'", "none of these"],
            "2. AXButton '保存'",
        ),
        (
            "guard-numbered-name",
            "guard",
            "点击文档2",
            ["1. AXButton '文档1'", "2. AXButton '文档2'", "none of these"],
            "2. AXButton '文档2'",
        ),
        (
            "guard-single-character",
            "guard",
            "点击是",
            ["1. AXButton '否'", "2. AXButton '是'", "none of these"],
            "2. AXButton '是'",
        ),
        (
            "guard-value-decorated-name",
            "guard",
            "点击保存",
            ["1. AXButton '保存' = '已保存'", "2. AXButton '取消'", "none of these"],
            "1. AXButton '保存' = '已保存'",
        ),
        (
            "guard-unrelated",
            "guard",
            "点击发送",
            ["1. AXButton '保存'", "2. AXButton '取消'", "none of these"],
            "none of these",
        ),
    ]
    return [dict(id=i, group=g, text=t, options=o, expected=e) for i, g, t, o, e in rows]


def _abstains(answer) -> bool:
    return not answer.choice or answer.choice == "none of these" or bool(_CLARIFY.match(_choice_name(answer.choice)))


async def run_cases(items: list[dict]) -> list[dict]:
    decider = LocalDecider()
    results = []
    for case in items:
        question = Question("target", "choice", "Which?", options=case["options"])
        answer = (await decider.decide([question], text=case["text"]))[0]
        selected = answer.choice
        if selected == case["expected"]:
            outcome = "correct"
        elif _abstains(answer):
            outcome = "abstained"
        else:
            outcome = "wrong_target"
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
    keys = ("correct", "abstained", "wrong_target")
    return {name: sum(r["outcome"] == name for r in rows) for name in keys}


def run() -> dict:
    results = asyncio.run(run_cases(cases()))
    return dict(
        cases=len(results),
        summary=summarize(results),
        decoy_summary=summarize(results, "decoy"),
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
