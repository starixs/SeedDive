"""Compare first click commands on synthetic frames. No capture or input.

    python scripts/bench_click.py --provider fake:scripted --provider fake:fixed

The two controls use the answer key and a fixed point, respectively. Only
--allow-models with a request budget enables calls to other providers.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import re
import statistics
import sys
import time
from collections import defaultdict
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from freefall.brain.stream_guard import StreamGuard
from freefall.commands import MUTATING, NORM1000, Command, LineParser, Rejected, coordinate_space, parse_line
from freefall.config import load_config
from freefall.providers import Frame, Message, get_provider
from freefall.providers.fake import FakeProvider

SMOKE = Path(__file__).resolve().parents[1] / "tests/fixtures/bench/click-v1.json"
CONTROLS = ("fake:scripted", "fake:fixed")
ABSENT, AMBIGUOUS = "TARGET_ABSENT", "NEEDS_CLARIFICATION"
INSTRUCTION = (
    'Return one StarDive command: click X Y in {space}. For a missing target use say "TARGET_ABSENT". '
    'For an ambiguous request use say "NEEDS_CLARIFICATION". Do not guess.'
)


class ConflictingAnswers(ValueError):
    """Two case IDs disagree on the answer to the same visible request."""


def load_cases(path: Path) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("expected a non-empty case list")
    seen = set()
    for case in cases:
        key, size, controls, target = (case[k] for k in ("id", "size", "controls", "target"))
        if not re.fullmatch(r"[\w.-]{1,80}", key) or key in seen:
            raise ValueError("missing or duplicate case id")
        seen.add(key)
        if (
            not isinstance(case["task"], str)
            or not case["task"].strip()
            or not isinstance(case["family"], str)
            or not case["family"]
        ):
            raise ValueError("missing instruction or family")
        if len(size) != 2 or not all(type(v) is int and 0 < v <= 4096 for v in size):
            raise ValueError("invalid dimensions")
        if not isinstance(controls, list):
            raise ValueError("expected controls")
        if target not in (ABSENT, AMBIGUOUS) and not (type(target) is int and 0 <= target < len(controls)):
            raise ValueError("invalid target")
        for kind, label, x, y, right, bottom in controls:
            if kind not in ("field", "button", "row", "icon") or not isinstance(label, str):
                raise ValueError("unknown control")
            if not all(type(v) is int for v in (x, y, right, bottom)) or not (
                0 <= x < right <= size[0] and 0 <= y < bottom <= size[1]
            ):
                raise ValueError("invalid rectangle")
    _check_answers(cases)
    return cases


def _check_answers(cases):
    """Identical planner inputs must agree on the box or abstention."""
    candidates = defaultdict(list)
    for case in cases:
        target = case["target"]
        answer = tuple(case["controls"][target][2:]) if type(target) is int else target
        candidates[case["task"], tuple(case["size"])].append((case, answer))

    # Only different answers to the same request can conflict. Reuse digests
    # across translations, without retaining a suite's worth of images.
    digests = {}
    for variants in candidates.values():
        if len({answer for _, answer in variants}) < 2:
            continue
        seen = {}
        for case, answer in variants:
            layout = tuple(case["size"]), tuple(map(tuple, case["controls"]))
            if layout not in digests:
                digests[layout] = hashlib.sha256(render(case).jpeg).digest()
            prior, expected = seen.setdefault(digests[layout], (case["id"], answer))
            if answer != expected:
                raise ConflictingAnswers(
                    f"{prior} and {case['id']} give conflicting answers for the same image and task"
                )


def render(case: dict) -> Frame:
    """Only the visible controls affect the JPEG. Boxes exclude right and bottom."""
    image = Image.new("RGB", tuple(case["size"]), "#edf0f5")
    draw = ImageDraw.Draw(image)
    for kind, label, x, y, right, bottom in case["controls"]:
        blue = kind in ("button", "icon")
        color = "white" if blue else "#223353"
        draw.rectangle((x, y, right - 1, bottom - 1), fill="#185bc5" if blue else "white", outline="#61718b")
        font = ImageFont.load_default(size=max(1, min(20, bottom - y - 4)))
        draw.text(((x + right) // 2, (y + bottom) // 2), label, anchor="mm", font=font, fill=color)
    buf = BytesIO()
    image.save(buf, "JPEG", quality=90)
    return Frame(buf.getvalue(), *image.size, t=0)


def control(spec: str, case: dict) -> FakeProvider:
    target = case["target"]
    if spec == "fake:fixed":
        line = "click 734 144"
    elif isinstance(target, int):
        _, _, x, y, right, bottom = case["controls"][target]
        line = f"click {(x + right) // 2} {(y + bottom) // 2}"
    else:
        line = f'say "{target}"'
    return FakeProvider(script=line + "\n")


async def measure(provider, frame: Frame, case: dict, timeout: float, *, repeat=1, override="auto") -> dict:
    """Keep completed events if the stream fails. Never flush a broken tail."""
    space = coordinate_space(provider, override)
    target = case["target"]
    box = case["controls"][target][2:] if isinstance(target, int) else None
    result = dict(
        case_id=case["id"],
        repeat=repeat,
        family=case["family"],
        intent="click" if box else target,
        frame_sha256=hashlib.sha256(frame.jpeg).hexdigest(),
        space=space,
        first_output_ms=None,
        first_action_ms=None,
        first_click_ms=None,
        first_hit_ms=None,
        first_action=None,
        first_correct=False,
        actions=0,
        invalid=0,
        status="empty",
    )
    if not provider.supports_images:
        return dict(result, status="unsupported")
    guard = StreamGuard()
    replay = None
    parser = LineParser(width=frame.width, height=frame.height, space=space)
    units = "the 0-1000 grid" if space == NORM1000 else f"screenshot pixels ({frame.width}x{frame.height})"
    messages = [Message("system", INSTRUCTION.format(space=units)), Message("user", case["task"])]
    replies = []

    def record(cmd, elapsed):
        if isinstance(cmd, Rejected):
            result["invalid"] += 1
            return
        if cmd.verb == "say":
            replies.append(cmd.args["text"])
        if cmd.verb not in MUTATING | {"point", "release"}:
            return
        result["actions"] += 1
        if result["actions"] == 1:
            result.update(first_action=cmd.verb, first_action_ms=elapsed)
        if cmd.verb not in ("click", "double"):
            return
        x, y = cmd.args["x"], cmd.args["y"]
        if result["first_click_ms"] is None:
            raw = parse_line(cmd.as_written)
            result.update(first_click_ms=elapsed, point_px=[x, y])
            if box:
                result["center_error_px"] = round(math.hypot(x - (box[0] + box[2]) / 2, y - (box[1] + box[3]) / 2), 3)
            if isinstance(raw, Command):
                result["point_model"] = [raw.args["x"], raw.args["y"]]
        if not box or cmd.verb != "click" or cmd.args["count"] != 1 or cmd.args["button"] != "left":
            return
        if box[0] <= x < box[2] and box[1] <= y < box[3] and result["first_hit_ms"] is None:
            result.update(first_hit_ms=elapsed, first_correct=result["actions"] == 1 and not result["invalid"])

    t0 = time.perf_counter()

    def ms():
        return round((time.perf_counter() - t0) * 1000, 3)

    try:
        async with asyncio.timeout(timeout):
            stream = provider.stream(messages, images=[frame], max_tokens=128)
            async for chunk in stream:
                if chunk.strip() and result["first_output_ms"] is None:
                    result["first_output_ms"] = ms()
                attempt = guard.attempt
                text = guard.feed(chunk)
                if guard.diverged is not None:
                    close = getattr(stream, "aclose", None)
                    if close:
                        await close()
                    return dict(result, status="diverged")
                # The main guard retains the longest prefix across retries.
                # Track the new attempt alone until it confirms that prefix,
                # using the same rules for gaps, stale chunks and duplicates.
                if guard.attempt != attempt:
                    replay = StreamGuard()
                if replay is not None:
                    replay.feed(chunk)
                    if len(replay.text) >= len(guard.text):
                        replay = None
                for cmd in parser.feed(text):
                    record(cmd, ms())
            if guard.missing or replay is not None:
                return dict(result, status="incomplete")
            for cmd in parser.flush():
                record(cmd, ms())
    except TimeoutError:
        return dict(result, status="timeout")
    except Exception:
        # Provider errors can contain the request, terminal escapes or secrets.
        return dict(result, status="provider_error")
    if result["invalid"]:
        result["status"] = "invalid"
    elif result["first_output_ms"] is not None:
        if box:
            passed = (
                result["first_correct"]
                and result["actions"] == 1
                and not any(s in (ABSENT, AMBIGUOUS) for s in replies)
            )
        else:
            passed = not result["actions"] and replies == [target]
        result["status"] = "passed" if passed else "miss"
    return result


def position_groups(cases):
    """Keep like-for-like layouts that a single point cannot solve."""
    layouts = defaultdict(list)
    for case in cases:
        if type(case["target"]) is not int:
            continue
        kind, label, *box = case["controls"][case["target"]]
        key = case["family"], case["task"], tuple(case["size"]), kind, label
        layouts[key].append((case["id"], box))
    groups = []
    for variants in layouts.values():
        # Half-open rectangles. If the intersection is nonempty, repeating
        # a point in it could pass every trial regardless of the image.
        if any(max(b[i] for _, b in variants) >= min(b[i + 2] for _, b in variants) for i in (0, 1)):
            groups.append(tuple(sorted(key for key, _ in variants)))
    return sorted(groups)


def summary(runs: list[dict], groups=()) -> dict:
    positives = [r for r in runs if r["intent"] == "click"]
    hits = [r for r in positives if r["first_correct"] and r["status"] == "passed"]
    matched = {(r["case_id"], r["repeat"]) for r in hits}
    repeats = {r["repeat"] for r in runs}
    checks = len(groups) * len(repeats)
    passes = sum(all((case_id, n) in matched for case_id in group) for n in repeats for group in groups)
    latency_status = "observed" if passes else "no_passed_position_check" if checks else "no_position_check"
    times = [r["first_hit_ms"] for r in hits] if passes else []
    negatives = [r for r in runs if r["intent"] != "click"]
    return dict(
        trials=len(runs),
        passed=sum(r["status"] == "passed" for r in runs),
        positives=len(positives),
        first_hits=len(hits),
        first_hit_rate=len(hits) / len(positives) if positives else None,
        within_1s=sum(r["first_hit_ms"] <= 1000 for r in hits),
        within_2s=sum(r["first_hit_ms"] <= 2000 for r in hits),
        position_checks={"groups": checks, "passed": passes},
        latency_status=latency_status,
        p50_ms=statistics.median(times) if times else None,
        p95_ms=round(statistics.quantiles(times, n=100, method="inclusive")[94], 3)
        if len(times) > 1
        else next(iter(times), None),
        negative_clicks=sum(r["first_click_ms"] is not None for r in negatives),
        negatives={
            intent: {
                "passed": sum(r["status"] == "passed" for r in negatives if r["intent"] == intent),
                "total": sum(r["intent"] == intent for r in negatives),
            }
            for intent in (ABSENT, AMBIGUOUS)
        },
        failures=[(r["case_id"], r["repeat"], r["status"]) for r in runs if r["status"] != "passed"],
    )


async def run(args, cases):
    from freefall.providers import _http

    try:
        return await compare(args, cases)
    finally:
        await _http.aclose_all()
        if any(spec.split(":")[0] in {"codex", "chatgpt"} for spec in args.provider):
            from freefall.providers import chatgpt

            await chatgpt.close_all()


async def compare(args, cases):
    models = {name: None for name in args.provider}
    cfg = load_config() if any(name not in CONTROLS for name in models) else None
    for name in models:
        if name not in CONTROLS:
            models[name] = get_provider(name, cfg)
    rows = []
    order = list(models)
    rng = random.Random(args.seed)
    for repeat in range(1 - args.warmup, args.runs + 1):
        for case in rng.sample(cases, len(cases)) if repeat > 0 else cases[:1]:
            frame = render(case)
            for name in order:
                provider = control(name, case) if name in CONTROLS else models[name]
                override = cfg.coordinate_space if cfg and name not in CONTROLS else "auto"
                row = await measure(provider, frame, case, args.timeout, repeat=repeat, override=override)
                if repeat > 0:
                    rows.append(dict(row, provider=name, scripted=name in CONTROLS))
            order.append(order.pop(0))
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--provider", action="append", help="repeat for matched runs (default: fake:scripted)")
    p.add_argument("--suite", default="smoke", help="smoke or a local case JSON file")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--warmup", action="store_true", help="one extra unscored call per provider")
    p.add_argument("--timeout", type=float, default=30.0, help="seconds per stream")
    p.add_argument("--allow-models", action="store_true", help="send synthetic images and prompts to named providers")
    p.add_argument("--max-requests", type=int, default=0, help="maximum non-scripted planner streams")
    p.add_argument("--plan", action="store_true", help="check cases and count streams without creating any provider")
    args = p.parse_args(argv)
    args.provider = args.provider or [CONTROLS[0]]
    if args.runs < 1 or args.timeout <= 0 or not math.isfinite(args.timeout) or args.max_requests < 0:
        p.error("runs and timeout must be positive, request budget non-negative")
    if len(set(args.provider)) != len(args.provider):
        p.error("duplicate provider")
    for name in args.provider:
        if not re.fullmatch(r"[a-z0-9-]+:[A-Za-z0-9/_:.+-]*", name) or (
            name.startswith("fake:") and name not in CONTROLS
        ):
            p.error("expected vendor:model or a documented fake control")
    try:
        cases = load_cases(SMOKE if args.suite == "smoke" else Path(args.suite))
    except ConflictingAnswers as exc:
        p.error(str(exc))
    except (OSError, ValueError, TypeError, KeyError):
        p.error("invalid or unreadable case file")
    count = sum(name not in CONTROLS for name in args.provider) * (len(cases) * args.runs + args.warmup)
    groups = position_groups(cases)
    digest = hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest()
    if args.plan:
        print(
            json.dumps(
                dict(
                    cases=len(cases),
                    suite_sha256=digest,
                    position_groups=len(groups),
                    planned_trials=len(cases) * args.runs * len(args.provider),
                    non_fake_streams=count,
                ),
                indent=2,
            )
        )
        return 0
    if count and (not args.allow_models or count > args.max_requests):
        p.error(f"{count} planner calls require --allow-models and sufficient --max-requests")
    try:
        rows = asyncio.run(run(args, cases))
    except (ValueError, RuntimeError, OSError):
        p.error("could not prepare provider or suite, check configuration")
    reports = {name: summary([r for r in rows if r["provider"] == name], groups) for name in args.provider}
    print(
        json.dumps(
            dict(
                schema="click-v1",
                suite_sha256=digest,
                seed=args.seed,
                runs=args.runs,
                timeout_s=args.timeout,
                warmup=args.warmup,
                prompt_sha256=hashlib.sha256(INSTRUCTION.encode()).hexdigest(),
                summary=reports,
                trials=rows,
            ),
            indent=2,
        )
    )
    return 0 if all(r["status"] == "passed" for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
