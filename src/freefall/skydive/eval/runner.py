"""Orthogonal model x architecture real-audio E2E evaluation runner."""

from __future__ import annotations

import asyncio
import json
import os
import statistics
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
from ..audio import EnergyVAD, QwenRealtimeASR, synthesize_mandarin_pcm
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
        specs.append(("A2_doubao_realtime", DoubaoSeedRealtimeAdapter(seed_rt_key, model="1.3.0.0", use_tool_channel=True)))
    if qwen_key:
        specs.append(("B_qwen_omni_http", QwenOmniHttpAdapter(qwen_key, model="qwen3.8-omni-flash")))
        specs.append(("B_qwen35_omni_plus", QwenOmniHttpAdapter(qwen_key, model="qwen3.5-omni-plus")))
    if ark_key:
        specs.append(("B_seed_21_lite", ArkSeedAdapter(ark_key, model="doubao-seed-2-1-lite-260915", use_previous_response_id=True)))
        specs.append(("B_seed_22_turbo", ArkSeedAdapter(ark_key, model="doubao-seed-2-2-turbo-261215", use_previous_response_id=True)))
    if ds_key:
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
) -> dict[str, Any]:
    env = InteractiveMockDesktop(case.scene_kind, case.setup_opts)
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
    rt = SkydiveRuntime(
        adapter,
        env,
        context=ctx,
        calibration=calibration or ClickCalibration(),
        enable_roi_guard=False,  # Isolated pure mock surface; no asynchronous popup during synchronous eval step
        max_steps=6,
        settle_delay_s=0.0,
    )

    # For Arch B (HTTP multimodal WAV), run audio through real local EnergyVAD (650ms endpoint).
    effective_pcm = pcm
    vad_ms = 0.0
    if adapter.arch == "multimodal_http":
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
    ep = await rt.run_episode(
        user_text="",  # Real audio-only user command! No cheating text transcript!
        audio_pcm=effective_pcm,
        task_id=case.case_id,
        task_title=case.title,
    )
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
        "detail": detail,
        "final_status": ep.final_status,
        "final_text": ep.final_text[:120],
        "steps": len(ep.steps),
        "commands": [[f"{c.verb}:{c.args}" for c in s.commands] for s in ep.steps],
        "transcript": " / ".join(transcripts),
        "asr_ms": round(sum(asrs), 1),
        "first_ttft_ms": round(first_step.telemetry.ttft_ms, 1) if first_step else 0.0,
        "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
        "total_ms": round(ep.total_ms, 1),
        "cached_tokens": ep.total_cached_tokens,
        "input_tokens": ep.total_input_tokens,
        "output_tokens": ep.total_output_tokens,
        "vad_utt_ms": round(vad_ms, 1),
    }


async def run_eval_cli(args) -> int:
    cases = build_eval_cases(args.suite)
    adapters = build_orthogonal_adapters(args.models)
    if not adapters:
        print("No adapters configured. Check --env-file.")
        return 1

    # Pre-synthesize all real Mandarin audio clips once so synthesis time never pollutes latency telemetry.
    audio_map: dict[str, bytes] = {}
    for c in cases:
        audio_map[c.case_id] = synthesize_mandarin_pcm(c.utterance)
    print(f"Synthesized {len(audio_map)} real Mandarin PCM16 speech clips (16kHz mono).")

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
        feishu_rows = [r for r in rows if r["suite"] == "feishu"]
        beta_rows = [r for r in rows if r["suite"] == "betatest"]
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
            "feishu_passed": f"{sum(1 for r in feishu_rows if r['passed'])}/{len(feishu_rows)}",
            "betatest_passed": f"{sum(1 for r in beta_rows if r['passed'])}/{len(beta_rows)}",
            "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
            "median_total_ms": round(statistics.median(totals), 1) if totals else 0.0,
            "total_cached_tokens": sum(r["cached_tokens"] for r in rows),
        }
        summaries.append(summary)
        print(
            f"  SUMMARY {label}: {summary['passed']}/{summary['total']} ({summary['pass_rate']*100:.0f}%) "
            f"[Feishu {summary['feishu_passed']}, Beta {summary['betatest_passed']}] | "
            f"med_ttft={summary['median_ttft_ms']}ms med_total={summary['median_total_ms']}ms "
            f"cached={summary['total_cached_tokens']}"
        )

    payload = {"summaries": summaries, "cases": all_rows}
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved E2E report -> {out_p}")
    return 0
