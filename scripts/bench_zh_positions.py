"""Measure Chinese ordinal grounding on synthetic control lists (no desktop or model)."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def rows(count: int, name: str = "下载", role: str = "AXButton") -> list[dict]:
    return [dict(role=role, title=name, x=10, y=20 + i * 24, w=80, h=20) for i in range(count)]


def download_rows_with_numbered_decoy():
    decoy = dict(role="AXButton", title="12", x=10, y=10, w=80, h=24)
    downloads = [dict(role="AXButton", title="下载", x=10, y=10 + (i + 1) * 30, w=80, h=24) for i in range(15)]
    return [decoy, *downloads]


def cases() -> list[dict]:
    out = []
    for query, total, position in [
        ("第十一个按钮", 12, 11),
        ("第十二个按钮", 12, 12),
        ("第二十个按钮", 20, 20),
        ("第二十一个按钮", 21, 21),
        ("第11个按钮", 11, 11),
        ("第12个按钮", 12, 12),
        ("第20个按钮", 20, 20),
        ("第21个按钮", 21, 21),
        ("第一百个按钮", 100, 100),
    ]:
        out.append(dict(id=f"position-{query}", query=query, controls=rows(total), expected=position - 1))
    out.append(
        dict(
            id="decoy-numbered-label",
            query="第12个下载按钮",
            controls=download_rows_with_numbered_decoy(),
            expected=12,
        )
    )
    out.append(dict(id="ambiguous-numeral", query="第一百五个按钮", controls=rows(150), expected=None))
    out.append(dict(id="out-of-range", query="第二十一个按钮", controls=rows(20), expected=None))
    return out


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
