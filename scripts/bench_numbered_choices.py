"""Measure offline choice resolution on numbered AX options (no desktop or model)."""

from __future__ import annotations

import argparse
import asyncio
import json

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, _choice_name, _CLARIFY


def options(*labels: str, values: dict[str, str] | None = None) -> list[str]:
    out = []
    for i, label in enumerate(labels, 1):
        role = label.split(" ", 1)[0]
        name = label.split(" ", 1)[1]
        out.append(f"{i}. {role} {name}")
    if values:
        for i, label in enumerate(labels):
            if label in values:
                out[i] += f" = {values[label]!r}"
    return out


def cases() -> list[dict]:
    out = []
    numbered = [
        ("点击是", options("AXButton '否'", "AXButton '是'"), 1),
        ("点是", options("AXButton '否'", "AXButton '是'"), 1),
        ("选否", options("AXButton '是'", "AXButton '否'"), 1),
        ("点击保存", options("AXButton '保存并发送'", "AXButton '保存'"), 1),
        ("打开保存", options("AXButton '保存草稿'", "AXButton '保存'"), 1),
        ("点击项目2", options("AXButton '项目记录2'", "AXButton '项目2'"), 1),
        ("点击取消", options("AXButton '取消订阅'", "AXButton '取消'"), 1),
        ("点击Save", options("AXButton 'Save As'", "AXButton 'Save'"), 1),
        ("帮我点一下Download", options("AXButton 'Download All'", "AXButton 'Download'"), 1),
        ("点击好", options("AXButton '好'", "AXButton '不好'"), 0),
    ]
    for text, opts, index in numbered:
        full = opts + ["none of these"]
        expected = full[index]
        out.append(dict(id=f"numbered-{text}-{expected}", group="numbered", text=text, options=full, expected=expected))
    value_opts = options("AXTextField '名称'", "AXTextField '备注'", values={"AXTextField '名称'": "草稿"})
    out.append(
        dict(
            id="numbered-值-名称",
            group="numbered",
            text="点击名称",
            options=value_opts + ["none of these"],
            expected=value_opts[0],
        )
    )
    for text, opts, expected in [
        ("点击是", ["否", "是"], "是"),
        ("点是", ["否", "是"], "是"),
        ("点击删", ["保留", "删"], "删"),
        ("选好", ["不好", "好"], "好"),
    ]:
        out.append(dict(id=f"plain-{text}-{expected}", group="plain", text=text, options=opts, expected=expected))
    for text, opts, expected in [
        ("打开项目20", ["项目2", "项目20"], "项目20"),
        ("点击 Save As", ["Save", "Save As"], "Save As"),
        ("点击保存", ["取消", "保存"], "保存"),
        ("点击取消", ["取消", "保存"], "取消"),
        ("Publish", ["1. AXButton 'Save'", "none of these"], "none of these"),
        (
            "点击项目20",
            options("AXButton '项目2'", "AXButton '项目20'") + ["none of these"],
            "2. AXButton '项目20'",
        ),
        ("打开项目2", ["项目记录2", "项目2"], "项目2"),
    ]:
        out.append(dict(id=f"guard-{text}-{expected}", group="guard", text=text, options=opts, expected=expected))
    return out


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
    keys = ("correct", "abstained", "wrong_target") if group != "guard" else ("correct", "wrong_target")
    return {name: sum(r["outcome"] == name for r in rows) for name in keys}


def run() -> dict:
    results = asyncio.run(run_cases(cases()))
    return dict(
        cases=len(results),
        summary=summarize(results),
        numbered_summary=summarize(results, "numbered"),
        plain_summary=summarize(results, "plain"),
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
