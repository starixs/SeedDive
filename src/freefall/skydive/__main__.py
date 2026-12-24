"""CLI entry point for the independent Skydive mode & orthogonal benchmark runner."""

from __future__ import annotations

import argparse
import asyncio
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
    p = argparse.ArgumentParser(
        prog="python -m freefall.skydive", description="Skydive independent mode & orthogonal eval"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    replay = sub.add_parser("replay", help="View a recorded timeline offline without executing actions")
    replay.add_argument("episode_dir", type=Path, metavar="episode-dir")
    replay.add_argument("--cases", action="store_true", help="Index a closed local run or episode as anonymous JSON")

    g = sub.add_parser("grounding", help="Grounding on a simulated desktop")
    g.add_argument("--models", default="all", help="Comma list or 'all'")
    g.add_argument("--out", default="", help="Optional JSON report path")

    e = sub.add_parser("eval", help="Mock desktop with synthetic speech or supplied WAVs")
    e.add_argument("--models", default="all", help="Comma list or 'all'")
    e.add_argument(
        "--suite",
        default="all",
        choices=["all", "feishu", "betatest", "navigation"],
        help="all runs feishu and betatest. Select navigation explicitly with --wav-dir (up to 16 steps per case).",
    )
    e.add_argument("--wav-dir", type=Path, help="Use only <case_id>.wav (16 kHz mono PCM16) for every selected case")
    e.add_argument("--calibrate", action="store_true", help="Apply measured per-model click calibration + local snap")
    e.add_argument("--out", default="", help="Optional JSON report path")

    c = sub.add_parser("chrome-eval", help="Synthetic speech on a local Chrome fixture")
    c.add_argument("--models", default="all", help="Comma list or 'all'")
    c.add_argument("--html", required=True, help="Trusted local simulator HTML")
    c.add_argument("--calibrate", action="store_true", help="Enable local DOM hitbox snapping")
    c.add_argument("--out", default="", help="Optional JSON report path")

    a = sub.add_parser(
        "advanced-eval", help="Synthetic speech, simulated tabs, interruptions and optional Chrome overlays"
    )
    a.add_argument("--models", default="all", help="Comma list or 'all'")
    a.add_argument("--html", default="", help="Trusted local simulator HTML for overlay drawing")
    a.add_argument("--calibrate", action="store_true", help="Enable per-model calibration")
    a.add_argument("--out", default="", help="Optional JSON report path")

    g2048 = sub.add_parser("play-2048", help="Synthetic speech and local Chrome 2048")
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

    osw = sub.add_parser("osworld-bench", help="Five simulated Chrome tasks with synthetic speech (unofficial)")
    osw.add_argument("--models", default="A_qwen_realtime,C_deepseek_flash_asr")
    osw.add_argument("--out", default="", help="Optional JSON result path")
    osw.add_argument("--flywheel-dir", default="", help="Optional FlywheelRecorder output directory")
    for command in (g, e, c, a, g2048, osw):
        command.allow_abbrev = False
        command.add_argument("--env-file", type=Path, help="Defaults to ~/.config/seeddive/skydive_eval.env if present")
        command.add_argument(
            "--allow-paid", required=True, action="store_true", help="Allow network calls to metered model APIs"
        )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "replay" and not args.cases:
        from .replay import replay

        return replay(args.episode_dir)

    from ..edition import is_official_build

    if is_official_build():
        parser.error("Experiments are only available in open-source developer builds")
    if args.cmd == "replay":
        from .eval.trace_cases import print_index

        return print_index(args.episode_dir)
    if args.env_file is not None and not args.env_file.expanduser().is_file():
        parser.error("Missing --env-file")
    env = load_env_file(args.env_file or "~/.config/seeddive/skydive_eval.env")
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
