"""Measure how multi-character Chinese verbs split from their target in standalone requests."""

from __future__ import annotations

import argparse
import json

from freefall.live.hosted_tasks import standalone_request

# Spoken requests with an explicit target after the verb; these must stay accepted.
REQUESTS = (
    "点击保存",
    "点保存",
    "点一下保存",
    "点开设置",
    "轻点发送",
    "按下回车",
    "按保存",
    "选择保存",
    "双击保存",
    "单击保存",
    "切换到主页",
    "切换设置",
    "在对话框点一下保存",
    "帮我点保存按钮",
    "请点保存",
    "再点一下保存",
    "然后点保存",
    "点击一下保存",
    "按2",
    "点A",
    "点这里",
    "点击按钮",
    "点保存按钮",
    "在列表里点击保存",
)

# Bare verbs, polite forms and scoped forms with no target left after the verb.
# They are fragments and must not open a new task.
FRAGMENTS = (
    "点",
    "点一下",
    "点击",
    "点开",
    "按下",
    "切换到",
    "轻点",
    "单击",
    "双击",
    "打开",
    "搜索",
    "查看",
    "切换",
    "帮我点击",
    "麻烦点开",
    "请按下",
    "再切换到",
    "在对话框点击",
    "点击一下",
)


def run() -> dict:
    requests = [dict(text=text, accepted=standalone_request(text, scoped=True)) for text in REQUESTS]
    fragments = [dict(text=text, accepted=standalone_request(text, scoped=True)) for text in FRAGMENTS]
    return dict(
        summary=dict(
            requests_accepted=sum(row["accepted"] for row in requests),
            requests_total=len(requests),
            fragments_accepted=sum(row["accepted"] for row in fragments),
            fragments_total=len(fragments),
        ),
        requests=requests,
        fragments=fragments,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
