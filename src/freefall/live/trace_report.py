"""Read a local Seed trace as a timeline. Never execute a recorded command or load a provider."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from .seed_trace import EVENTS, TRACE_DIRECTORY, click_coordinates, safe_fields


def timeline(path: Path, *, frames: bool = False) -> int:
    outcomes: Counter[str] = Counter()
    trace_id = None
    ended = False
    complete = True
    previous = 0
    last_action = None
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                if not line.endswith(b"\n"):
                    raise ValueError
                row = json.loads(line)
                if not isinstance(row, dict) or row.get("schema") != 1 or row.get("event") not in EVENTS:
                    raise ValueError
                if not re.fullmatch("[0-9a-f]{32}", row["trace_id"]) or trace_id not in (None, row["trace_id"]):
                    raise ValueError
                if any(type(row[k]) is not int or row[k] < 0 for k in ("seq", "ms", "turn", "response")):
                    raise ValueError
                if ended or row["seq"] <= previous or type(row.get("call", 0)) is not int:
                    raise ValueError
            except (ValueError, TypeError, KeyError, RecursionError):
                print(f"第 {number} 行不完整或格式不支持，以上仅为部分记录。", file=sys.stderr)
                return 2
            event = row["event"]
            if number == 1:
                trace_id = row["trace_id"]
                stamp = ""
                if isinstance(row.get("ts"), str):
                    try:
                        stamp = datetime.fromisoformat(row["ts"]).astimezone().isoformat(timespec="seconds")
                    except (ValueError, OSError, OverflowError):
                        pass
                print(f"语音会话 {trace_id}  {stamp}")
                complete = event == "session_start"
            if row["seq"] != previous + 1:
                print(f"事件序号缺失 {previous + 1} 至 {row['seq'] - 1}", file=sys.stderr)
                complete = False
            previous = row["seq"]
            if event == "view_sent" and not frames:
                continue
            info = safe_fields(row)
            if info.get("verb") in ("click", "double"):
                info.update(click_coordinates(row))
            call = row.get("call", 0)
            detail = " ".join(f"{k}={v}" for k, v in info.items())
            print(
                f"{row['ms'] / 1000:8.3f}s  轮{row['turn']} 回复{row['response']} 调用{call or '-'}  {event}  {detail}"
            )
            if event == "speech_completed" and info.get("waiting"):
                print("  这句转写未解除接管，仍在等新的语音。")
            if event == "speech_completed":
                last_action = None
            if event == "result":
                outcomes[info.get("outcome", "unknown")] += 1
                if info.get("tool") in ("cua_run_code", "act"):
                    last_action = (call, info.get("outcome"), info.get("effect"), row["turn"])
            if info.get("send_claim_hint"):
                if last_action and last_action[3] == row["turn"]:
                    print(
                        f"  请复核疑似发送成功表述。最近桌面调用 {last_action[0]}，结果 {last_action[1]}，画面核验 {last_action[2]}。"
                    )
                else:
                    print("  请复核疑似发送成功表述。本轮未见桌面工具结果。")
            if event == "session_end":
                ended = True
                complete &= not info.get("dropped")
    if not ended or not complete:
        print("记录不完整，可能仍在运行、已截断或有事件丢失。", file=sys.stderr)
    print(f"工具结果共 {outcomes.total()} 条", dict(outcomes))
    return 0 if ended and complete else 2


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="只读查看 Seed-Realtime 本地调用时间线，不执行桌面动作。")
    parser.add_argument("path", nargs="?", type=Path, help="指定 JSONL 文件，默认读取最新一轮")
    parser.add_argument("--frames", action="store_true", help="展开每一次画面发送")
    args = parser.parse_args(argv)
    try:
        path = args.path
        if path is None:
            from ..config import load_config

            root = Path(os.path.expanduser(load_config().data_dir)) / TRACE_DIRECTORY
            paths = (
                p
                for p in root.glob("seed-*.jsonl")
                if re.fullmatch("seed-[0-9a-f]{32}[.]jsonl", p.name) and p.is_file() and not p.is_symlink()
            )
            path = max(paths, key=lambda p: p.stat().st_mtime_ns, default=None)
        if path is None or not path.is_file():
            print("未找到本地 Seed Trace。请检查运行版本、数据目录和 seed_trace 设置。", file=sys.stderr)
            return 2
        return timeline(path, frames=args.frames)
    except (OSError, ValueError):
        print("无法读取本地 Trace 或配置。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
