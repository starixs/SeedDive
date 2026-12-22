"""CLI entry point for the independent Skydive mode & orthogonal benchmark runner."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path


def load_env_file(path: str | Path) -> dict[str, str]:
    out: dict[str, str] = {}
    p = Path(path).expanduser()
    if not p.exists():
        return out
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m freefall.skydive", description="Skydive independent mode & orthogonal eval")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("grounding", help="Run pure-vision grounding & bias calibration bench across models")
    g.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    g.add_argument("--models", default="all", help="Comma list or 'all'")
    g.add_argument("--out", default="", help="Optional JSON report path")

    e = sub.add_parser("eval", help="Run real-audio E2E bench (skydive-beta-test + Feishu P0 regressions)")
    e.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    e.add_argument("--models", default="all", help="Comma list or 'all'")
    e.add_argument("--suite", default="all", choices=["all", "feishu", "betatest"])
    e.add_argument("--calibrate", action="store_true", help="Apply measured per-model click calibration + local snap")
    e.add_argument("--out", default="", help="Optional JSON report path")

    c = sub.add_parser("chrome-eval", help="Run real headless Chrome CDP E2E on official Feishu 06模拟台.html")
    c.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    c.add_argument("--models", default="all", help="Comma list or 'all'")
    c.add_argument("--html", required=True, help="Path to 06模拟台.html")
    c.add_argument("--calibrate", action="store_true", help="Enable local DOM hitbox snapping")
    c.add_argument("--out", default="", help="Optional JSON report path")

    a = sub.add_parser("advanced-eval", help="Run long-horizon multi-tab, voice barge-in, and Chrome overlay drawing evals")
    a.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    a.add_argument("--models", default="all", help="Comma list or 'all'")
    a.add_argument("--html", default="", help="Optional path to 06模拟台.html for real Chrome overlay drawing")
    a.add_argument("--calibrate", action="store_true", help="Enable per-model calibration")
    a.add_argument("--out", default="", help="Optional JSON report path")

    g2048 = sub.add_parser("play-2048", help="Run real StarDive Session + Chrome 2048 benchmark ('帮我玩到2048')")
    g2048.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    g2048.add_argument(
        "--provider",
        default="qwen_realtime",
        choices=[
            "qwen_realtime",
            "qwen_realtime_cot",
            "qwen35_omni_plus_rt",
            "deepseek_flash",
            "doubao_seed_21_lite",
            "doubao_seed_22_turbo",
            "qwen_omni_http",
            "qwen35_omni_plus",
            "qwen4_max",
            "qwen38_max",
        ],
    )
    g2048.add_argument("--max-seconds", type=float, default=0.0, help="0 = unlimited until win or game over")
    g2048.add_argument("--max-keys", type=int, default=0, help="0 = unlimited until win or game over")
    g2048.add_argument("--out", default="", help="Optional JSON result path")
    g2048.add_argument("--screenshot", default="", help="Optional end-game PNG path")
    g2048.add_argument("--record-video", default="", help="Optional 1x real-time H.264 MP4 recording path")
    g2048.add_argument("--flywheel-dir", default="", help="Optional FlywheelRecorder synchronized bundle directory")

    osw = sub.add_parser("osworld-bench", help="Run OSWorld 2.1-aligned 5-domain Chrome CDP benchmark + flywheel")
    osw.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    osw.add_argument("--models", default="A_qwen_realtime,C_deepseek_flash_asr")
    osw.add_argument("--out", default="", help="Optional JSON result path")
    osw.add_argument("--flywheel-dir", default="", help="Optional FlywheelRecorder output directory")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env = load_env_file(args.env_file)
    for k, v in env.items():
        os.environ.setdefault(k, v)

    if args.cmd == "grounding":
        from .eval.grounding_bench import run_grounding_cli

        return asyncio.run(run_grounding_cli(args))
    if args.cmd == "eval":
        from .eval.runner import run_eval_cli

        return asyncio.run(run_eval_cli(args))
    if args.cmd == "chrome-eval":
        from .eval.chrome_e2e import run_chrome_eval_cli

        return asyncio.run(run_chrome_eval_cli(args))
    if args.cmd == "advanced-eval":
        from .eval.advanced_e2e import run_advanced_eval_cli

        return asyncio.run(run_advanced_eval_cli(args))
    if args.cmd == "play-2048":
        from .eval.game_2048 import run_2048_cli

        return asyncio.run(run_2048_cli(args))
    if args.cmd == "osworld-bench":
        from .eval.osworld_bench import run_osworld_cli

        return asyncio.run(run_osworld_cli(args))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
