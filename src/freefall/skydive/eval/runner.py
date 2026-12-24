"""Developer benchmark with a simulated desktop and synthetic or supplied audio."""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import sys
import wave
from pathlib import Path
from typing import Any

from ..adapters import (
    ArkSeedAdapter,
    DeepSeekVLMAdapter,
    DoubaoSeedRealtimeAdapter,
    ModelSessionAdapter,
    QwenOmniHttpAdapter,
    QwenRealtimeAdapter,
)
from ..audio import SAMPLE_RATE, EnergyVAD, QwenRealtimeASR, synthesize_mandarin_pcm
from ..context import CompactionPolicy, ContextManager
from ..runtime import SkydiveRuntime
from ..vision import ClickCalibration
from .audio_e2e import E2ECase, InteractiveMockDesktop, build_eval_cases


def build_orthogonal_adapters(selection: str = "all") -> list[tuple[str, ModelSessionAdapter]]:
    ark_key = os.environ.get("ARK_API_KEY_1") or os.environ.get("ARK_API_KEY") or ""
    seed_rt_key = os.environ.get("SEED_REALTIME_API_KEY") or os.environ.get("ARK_API_KEY_2") or ""
    qwen_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or ""
    ds_key = os.environ.get("DEEPSEEK_API_KEY") or ""

    wanted = {x.strip() for x in selection.split(",") if x.strip()} if selection != "all" else None
    asr = QwenRealtimeASR(qwen_key) if qwen_key else None

    specs: list[tuple[str, ModelSessionAdapter]] = []
    if qwen_key:
        specs.append(("A_qwen_realtime", QwenRealtimeAdapter(qwen_key, model="qwen3.8-omni-flash-realtime")))
        specs.append(("A1_qwen35_omni_plus_rt", QwenRealtimeAdapter(qwen_key, model="qwen3.5-omni-plus-realtime")))
    if seed_rt_key:
        specs.append(
            ("A2_doubao_realtime", DoubaoSeedRealtimeAdapter(seed_rt_key, model="1.3.0.0", use_tool_channel=True))
        )
    if qwen_key:
        specs.append(("B_qwen_omni_http", QwenOmniHttpAdapter(qwen_key, model="qwen3.8-omni-flash")))
        specs.append(("B_qwen35_omni_plus", QwenOmniHttpAdapter(qwen_key, model="qwen3.5-omni-plus")))
    if ark_key:
        specs.append(
            (
                "B_seed_21_lite",
                ArkSeedAdapter(ark_key, model="doubao-seed-2-1-lite-260915", use_previous_response_id=True),
            )
        )
        specs.append(
            (
                "B_seed_22_turbo",
                ArkSeedAdapter(ark_key, model="doubao-seed-2-2-turbo-261215", use_previous_response_id=True),
            )
        )
    if ds_key and asr:
        specs.append(("C_deepseek_flash_asr", DeepSeekVLMAdapter(ds_key, model="deepseek-flash", asr=asr)))
    if qwen_key:
        specs.append(
            (
                "C_qwen4_max_asr",
                DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen4-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    asr=asr,
                    thinking_param="dashscope",
                ),
            )
        )
        specs.append(
            (
                "C_qwen38_max_asr",
                DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen3.8-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    asr=asr,
                    thinking_param="dashscope",
                ),
            )
        )

    if wanted is None:
        return specs
    return [(k, a) for k, a in specs if k in wanted or a.model in wanted or a.name in wanted]


async def run_case_for_adapter(
    label: str,
    adapter: ModelSessionAdapter,
    case: E2ECase,
    pcm: bytes,
    *,
    calibration: ClickCalibration | None = None,
    synthetic: bool = False,
) -> dict[str, Any]:
    if case.suite == "navigation":
        from .navigation import NavigationDesktop

        env = NavigationDesktop(case.scene_kind, case.setup_opts)
    else:
        env = InteractiveMockDesktop(case.scene_kind, case.setup_opts)
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
    rt = SkydiveRuntime(
        adapter,
        env,
        context=ctx,
        calibration=calibration or ClickCalibration(),
        enable_roi_guard=False,  # Isolated pure mock surface; no asynchronous popup during synchronous eval step
        max_steps=16 if case.suite == "navigation" else 6,
        settle_delay_s=0.0,
    )

    # For Arch B (HTTP multimodal WAV), run audio through real local EnergyVAD (650ms endpoint).
    effective_pcm = pcm
    vad_ms = 0.0
    if synthetic and adapter.arch == "multimodal_http":
        vad = EnergyVAD(silence_ms=650)
        utt = None
        for off in range(0, len(pcm), 640):
            u = vad.feed(pcm[off : off + 640])
            if u is not None:
                utt = u
                break
        if utt is None:
            utt = vad.flush()
        if utt is not None:
            effective_pcm = utt.pcm
            vad_ms = utt.duration_ms

    await adapter.reset_session(ctx.system_prompt)
    # Case IDs and titles contain expected actions. Keep them out of model memory.
    ep = await rt.run_episode(audio_pcm=effective_pcm)
    passed, detail = case.evaluate(env.state, ep.final_status, ep.final_text)

    first_step = ep.steps[0] if ep.steps else None
    ttfts = [s.telemetry.ttft_ms for s in ep.steps if s.telemetry.ttft_ms > 0]
    asrs = [s.telemetry.asr_ms for s in ep.steps if s.telemetry.asr_ms > 0]
    transcripts = [s.telemetry.transcript for s in ep.steps if s.telemetry.transcript]

    return {
        "adapter": label,
        "arch": adapter.arch,
        "model": adapter.model,
        "case_id": case.case_id,
        "suite": case.suite,
        "passed": passed,
        "detail": detail if synthetic else f"status={ep.final_status}",
        "final_status": ep.final_status,
        "final_text": ep.final_text[:120] if synthetic and ep.final_status != "error" else "",
        "steps": len(ep.steps),
        "commands": [[f"{c.verb}:{c.args}" if synthetic else c.verb for c in s.commands] for s in ep.steps],
        "transcript": " / ".join(transcripts) if synthetic else "",
        "asr_ms": round(sum(asrs), 1),
        "first_ttft_ms": round(first_step.telemetry.ttft_ms, 1) if first_step else 0.0,
        "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
        "total_ms": round(ep.total_ms, 1),
        "cached_tokens": ep.total_cached_tokens,
        "input_tokens": ep.total_input_tokens,
        "output_tokens": ep.total_output_tokens,
        "vad_utt_ms": round(vad_ms, 1),
    }


def load_case_wavs(cases: list[E2ECase], directory: Path, *, cached: bool = False) -> dict[str, bytes]:
    """Validate the entire selection before starting any model session."""
    clips = {}
    for case in cases:
        name = case.case_id
        if cached:
            # Preview 6 audio.synthesize_mandarin_pcm default cache key.
            key = hashlib.sha256(f"Tingting:185:800:{case.utterance}".encode()).hexdigest()[:16]
            name = f"zh_{key}"
        path = directory / f"{name}.wav"
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError
            with wave.open(str(path), "rb") as wav:
                frames = wav.getnframes()
                if not frames or (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (SAMPLE_RATE, 1, 2):
                    raise ValueError
                pcm = wav.readframes(frames)
                if len(pcm) != frames * 2 or wav.readframes(1):
                    raise ValueError
                clips[case.case_id] = pcm
        except (OSError, EOFError, wave.Error, ValueError) as exc:
            raise ValueError(f"{case.case_id}: expected complete 16 kHz mono PCM16 file {path.name}") from exc
    return clips


async def run_eval_cli(args) -> int:
    if args.suite == "navigation" and args.wav_dir is None:
        print("Navigation requires --wav-dir with one 16 kHz mono PCM16 recording per case.", file=sys.stderr)
        return 1
    cases = build_eval_cases(args.suite)
    adapters = build_orthogonal_adapters(args.models)
    if not adapters:
        print("No adapters configured. Check --env-file.")
        return 1

    cache = os.environ.get("SKYDIVE_AUDIO_CACHE")
    source = "synthetic"
    try:
        if args.wav_dir is not None:
            source = "wav"
            audio_map = load_case_wavs(cases, args.wav_dir.expanduser())
        elif cache:
            source = "cached_synthetic"
            audio_map = load_case_wavs(cases, Path(cache).expanduser(), cached=True)
        else:
            audio_map = {c.case_id: synthesize_mandarin_pcm(c.utterance) for c in cases}
    except ValueError as exc:
        print(f"Audio input error: {exc}", file=sys.stderr)
        return 1
    print(f"Mock desktop, {source} audio, {len(audio_map)} clips.")

    # Calibration profiles (only enabled when --calibrate is passed, derived from grounding_bench measurements)
    cal_map: dict[str, ClickCalibration] = {}
    if args.calibrate:
        cal_map = {
            "A_qwen_realtime": ClickCalibration(snap_radius_norm=20.0),
            "B_qwen_omni_http": ClickCalibration(snap_radius_norm=20.0),
            "B_seed_21_lite": ClickCalibration(snap_radius_norm=20.0),
            "B_seed_22_turbo": ClickCalibration(snap_radius_norm=20.0),
            "C_deepseek_flash_asr": ClickCalibration(dy_norm=12.0, snap_radius_norm=20.0),
        }

    all_rows: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []

    for label, adapter in adapters:
        print(f"\n================ {label} ({adapter.arch} / {adapter.model}) ================")
        rows: list[dict[str, Any]] = []
        try:
            for c in cases:
                row = await run_case_for_adapter(
                    label,
                    adapter,
                    c,
                    audio_map[c.case_id],
                    calibration=cal_map.get(label),
                    synthetic=source == "synthetic",
                )
                rows.append(row)
                all_rows.append(row)
                mark = "PASS" if row["passed"] else "FAIL"
                print(
                    f"  [{mark}] {c.case_id:28s} steps={row['steps']} asr={row['asr_ms']:5.0f}ms "
                    f"ttft={row['first_ttft_ms']:5.0f}ms total={row['total_ms']:6.0f}ms "
                    f"cache={row['cached_tokens']:5d} | {row['detail']} | cmds={row['commands']}"
                )
        finally:
            await adapter.close()

        passed_n = sum(1 for r in rows if r["passed"])
        suites = (
            {"navigation": "Navigation"} if args.suite == "navigation" else {"feishu": "Feishu", "betatest": "Beta"}
        )
        scores = {}
        for suite in suites:
            selected = [r for r in rows if r["suite"] == suite]
            scores[f"{suite}_passed"] = f"{sum(1 for r in selected if r['passed'])}/{len(selected)}"
        ttfts = [r["first_ttft_ms"] for r in rows if r["first_ttft_ms"] > 0]
        totals = [r["total_ms"] for r in rows if r["total_ms"] > 0]
        summary = {
            "adapter": label,
            "arch": adapter.arch,
            "model": adapter.model,
            "calibrated": bool(args.calibrate),
            "passed": passed_n,
            "total": len(rows),
            "pass_rate": round(passed_n / max(1, len(rows)), 3),
            **scores,
            "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
            "median_total_ms": round(statistics.median(totals), 1) if totals else 0.0,
            "total_cached_tokens": sum(r["cached_tokens"] for r in rows),
        }
        summaries.append(summary)
        breakdown = ", ".join(f"{name} {scores[suite + '_passed']}" for suite, name in suites.items())
        print(
            f"  SUMMARY {label}: {summary['passed']}/{summary['total']} ({summary['pass_rate'] * 100:.0f}%) "
            f"[{breakdown}] | "
            f"med_ttft={summary['median_ttft_ms']}ms med_total={summary['median_total_ms']}ms "
            f"cached={summary['total_cached_tokens']}"
        )

    payload = {"audio_source": source, "environment": "mock_desktop", "summaries": summaries, "cases": all_rows}
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved E2E report -> {out_p}")
    return 0
