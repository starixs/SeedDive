"""Measure Chinese standalone-request recognition for bare 点 verbs (no desktop or model)."""

from __future__ import annotations

import argparse
import json

from freefall.live.hosted_tasks import standalone_request

# Spoken requests that name an explicit target and should open a task when idle.
REQUESTS = (
    "点击保存",
    "点保存",
    "点一下保存",
    "点一下发送按钮",
    "点开设置",
    "轻点保存",
    "点发送",
    "点蓝色保存按钮",
    "帮我点保存按钮",
    "帮我点一下发送",
    "请点保存",
    "再点一下保存",
    "然后点保存",
    "在对话框点一下保存",
    "在搜索框里点搜索",
    "单击保存",
    "双击保存",
    "按下回车",
    "按保存",
    "选择保存",
)

# Fragments, questions and negations that must stay out of a new task.
FRAGMENTS = (
    "点",
    "点一下",
    "点哪个？",
    "在列表里点它",
    "在对话框不要点保存",
    "刚才点了保存吗",
    "继续点保存",
    "我点了一个外卖",
    "这个按钮点了没反应",
    "有没有点过保存",
    "打开",
    "从菜单打开",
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
