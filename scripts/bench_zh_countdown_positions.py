"""Measure Chinese countdown grounding (倒数第二个) on synthetic control lists."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def rows(count: int, name: str = "下载", role: str = "AXButton") -> list[dict]:
    return [dict(role=role, title=name, x=10, y=20 + i * 24, w=80, h=20) for i in range(count)]


def cases() -> list[dict]:
    return [
        dict(id="last", query="倒数第一个按钮", controls=rows(8), expected=7),
        dict(id="second-last", query="倒数第二个按钮", controls=rows(8), expected=6),
        dict(id="second-last-digit", query="倒数第2个按钮", controls=rows(8), expected=6),
        dict(id="third-last-long-list", query="倒数第三个按钮", controls=rows(12), expected=9),
        dict(id="first-of-twelve", query="倒数第十二个按钮", controls=rows(12), expected=0),
        dict(id="first-of-twelve-digit", query="倒数第12个按钮", controls=rows(12), expected=0),
        dict(id="named-button", query="倒数第二个保存按钮", controls=rows(8, "保存"), expected=6),
        dict(id="link-role", query="倒数第二个链接", controls=rows(8, role="AXLink"), expected=6),
        dict(id="past-the-start", query="倒数第九个按钮", controls=rows(8), expected=None),
        dict(id="zero-is-invalid", query="倒数第0个按钮", controls=rows(8), expected=None),
        dict(id="role-mismatch", query="倒数第二个链接", controls=rows(8), expected=None),
    ]


def run() -> dict:
    results = []
    for case in cases():
        controls = case["controls"]
        hit = match_ax(case["query"], controls)
        selected = next((i for i, c in enumerate(controls) if hit and c is hit[0]), None)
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
