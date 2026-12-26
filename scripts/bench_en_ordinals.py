"""Measure English ordinal grounding past ten (11th, 21st, twelfth) on synthetic lists."""

from __future__ import annotations

import argparse
import json

from freefall.live.resolve import match_ax


def rows(count: int, name: str = "Result", role: str = "AXLink") -> list[dict]:
    return [dict(role=role, title=f"{name} {i}", x=10, y=20 + i * 24, w=80, h=20) for i in range(1, count + 1)]


def avenue_rows() -> list[dict]:
    names = ["10th", "11th", "12th", "13th", "14th", "15th", "16th", "17th", "18th", "19th", "20th", "21st", "22nd"]
    return [
        dict(role="AXLink", title=f"{name} Avenue", x=10, y=20 + i * 24, w=80, h=20) for i, name in enumerate(names)
    ]


def mixed_action_rows() -> list[dict]:
    rows = [dict(role="AXButton", title="View result", x=10, y=20 + i * 24, w=80, h=20) for i in range(10)]
    rows.append(dict(role="AXButton", title="Remove result", x=10, y=20 + 10 * 24, w=80, h=20))
    return rows


def numbered_with_remove_rows() -> list[dict]:
    controls = rows(20, "Result")
    controls.append(dict(role="AXLink", title="Remove result", x=10, y=20 + 20 * 24, w=80, h=20))
    return controls


def titled_with_descriptions(count: int = 10, remove: bool = True) -> list[dict]:
    controls = [
        dict(role="AXButton", title="View result", label=f"Search result {i + 1}", x=10, y=20 + i * 24, w=80, h=20)
        for i in range(count)
    ]
    if remove:
        controls.append(
            dict(
                role="AXButton",
                title="Remove result",
                label=f"Search result {count + 1}",
                x=10,
                y=20 + count * 24,
                w=80,
                h=20,
            )
        )
    return controls


def untitled_description_rows(remove: bool = True) -> list[dict]:
    controls = [dict(role="AXButton", label="View result", x=10, y=20 + i * 24, w=80, h=20) for i in range(10)]
    if remove:
        controls.append(dict(role="AXButton", label="Remove result", x=10, y=20 + 10 * 24, w=80, h=20))
    return controls


def cases() -> list[dict]:
    literal_rows = avenue_rows()
    literal_rows[2]["title"] = "25TH   Avenue"
    spoken_literal_rows = avenue_rows()
    spoken_literal_rows[2]["title"] = "Twenty-First   Avenue"
    return [
        dict(id="11th", query="11th result", controls=rows(11), expected=10),
        dict(id="12th", query="12th result", controls=rows(15), expected=11),
        dict(id="13th", query="13th result", controls=rows(20), expected=12),
        dict(id="20th", query="20th result", controls=rows(25), expected=19),
        dict(id="21st", query="21st result", controls=rows(25), expected=20),
        dict(id="22nd", query="22nd result", controls=rows(25), expected=21),
        dict(id="23rd", query="23rd result", controls=rows(25), expected=22),
        dict(id="31st", query="31st result", controls=rows(40), expected=30),
        dict(id="eleventh", query="eleventh result", controls=rows(15), expected=10),
        dict(id="twelfth", query="twelfth result", controls=rows(15), expected=11),
        dict(id="thirteenth", query="thirteenth result", controls=rows(20), expected=12),
        dict(id="twentieth", query="twentieth result", controls=rows(25), expected=19),
        dict(id="thirtieth", query="thirtieth result", controls=rows(35), expected=29),
        dict(id="hundredth", query="hundredth result", controls=rows(105), expected=99),
        dict(id="twenty-first", query="twenty-first result", controls=rows(25), expected=20),
        dict(id="twenty-second", query="twenty second result", controls=rows(25), expected=21),
        dict(id="forty-second", query="forty-second result", controls=rows(45), expected=41),
        dict(id="ninety-ninth", query="ninety-ninth result", controls=rows(99), expected=98),
        dict(id="past-the-end", query="12th result", controls=rows(11), expected=None),
        dict(id="zero", query="0th result", controls=rows(5), expected=None),
        dict(id="malformed-suffix", query="12st result", controls=rows(15), expected=None),
        dict(id="role-mismatch", query="12th link", controls=rows(15, role="AXButton"), expected=None),
        dict(id="missing-numbered-name", query="25th Avenue", controls=avenue_rows(), expected=None),
        dict(id="literal-numbered-name", query="25th Avenue", controls=literal_rows, expected=2),
        dict(id="missing-spoken-name", query="twenty-first Avenue", controls=avenue_rows(), expected=None),
        dict(id="literal-spoken-name", query="twenty-first Avenue", controls=spoken_literal_rows, expected=2),
        dict(id="mixed-action-crosses", query="11th result", controls=mixed_action_rows(), expected=None),
        dict(id="mixed-action-crosses-spoken", query="eleventh result", controls=mixed_action_rows(), expected=None),
        dict(id="mixed-action-stays", query="10th result", controls=mixed_action_rows(), expected=9),
        dict(id="titled-description-crosses", query="11th result", controls=titled_with_descriptions(), expected=None),
        dict(
            id="titled-description-crosses-spoken",
            query="eleventh result",
            controls=titled_with_descriptions(),
            expected=None,
        ),
        dict(id="titled-description-stays", query="10th result", controls=titled_with_descriptions(), expected=9),
        dict(
            id="titled-description-same-action",
            query="11th result",
            controls=titled_with_descriptions(11, remove=False),
            expected=10,
        ),
        dict(
            id="untitled-description-crosses",
            query="11th result",
            controls=untitled_description_rows(),
            expected=None,
        ),
        dict(id="untitled-description-stays", query="10th result", controls=untitled_description_rows(), expected=9),
        dict(id="numbered-remove-21st", query="21st result", controls=numbered_with_remove_rows(), expected=None),
        dict(
            id="numbered-remove-compound-hyphen",
            query="twenty-first result",
            controls=numbered_with_remove_rows(),
            expected=None,
        ),
        dict(
            id="numbered-remove-compound-space",
            query="twenty first result",
            controls=numbered_with_remove_rows(),
            expected=None,
        ),
        dict(id="conflicting-comma", query="not the 11th, the 12th result", controls=rows(40), expected=None),
        dict(id="conflicting-or", query="11th or 12th result", controls=rows(40), expected=None),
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
