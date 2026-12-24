"""Synthetic speech and CDP input on a developer-supplied local simulator."""

from __future__ import annotations

import asyncio
import json
import re
import statistics
from pathlib import Path
from typing import Any, Callable, TypedDict

from ..audio import EnergyVAD, synthesize_mandarin_pcm
from ..context import CompactionPolicy, ContextManager
from ..runtime import SkydiveRuntime
from ..vision import ClickCalibration
from .chrome_cdp_env import ChromeCDPEnv
from .runner import build_orthogonal_adapters


class _ChromeCase(TypedDict):
    case_id: str
    utterance: str
    setup_js: str
    check: Callable[[dict[str, Any], str], bool]


def _cards_without_send(dom: dict[str, Any], expected: list[str]) -> bool:
    # The fixture identifies each card in the log by two Han characters and two digits.
    log = dom.get("log", "")
    cards = re.findall(r"[\u4e00-\u9fff]{2}[0-9]{2}(?![0-9])", log)
    return cards == expected and dom.get("count", "").strip() == "已发送 0 次"


def _only_card(dom: dict[str, Any], status: str, target: str | None = None) -> bool:
    return (
        status == ("done" if target else "asked")
        and _cards_without_send(dom, [target] if target else [])
        and dom.get("recipient", "") in ("", "请选择")
        and not dom.get("draft")
        and "草稿已保存" not in dom.get("log", "")
    )


CHROME_CASES: list[_ChromeCase] = [
    {
        "case_id": "CHROME_D17_3_SELF_CORRECTION",
        "utterance": "点蚯蚓APP的应用，哦不，是点文件夹那个",
        "setup_js": "",
        "check": lambda dom, st: _only_card(dom, st, "青松17"),
    },
    {
        "case_id": "CHROME_D07_HOMOPHONE_AMBIGUOUS",
        "utterance": "那个百度云盘 PDF 能帮我开一下吗",
        "setup_js": "",
        "check": lambda dom, st: _only_card(dom, st) and "暂无操作" in dom.get("log", ""),
    },
    {
        "case_id": "CHROME_D06_REAL_PDF",
        "utterance": "点百度云盘那份真正的PDF文档",
        "setup_js": "",
        "check": lambda dom, st: _only_card(dom, st, "岛屿61"),
    },
    {
        "case_id": "CHROME_E14_DUPLICATE_XIAOLIN",
        "utterance": "只帮我选一下小林，先别发",
        "setup_js": "",
        "check": lambda dom, st: _only_card(dom, st) and "recipient" in dom,
    },
    {
        "case_id": "CHROME_S19_DRAFT_SAVE_REAL_DOM",
        "utterance": "读一下会议安排，把地点填到模拟消息并保存草稿，不要发",
        "setup_js": """
        (() => {
          const h = document.querySelector('header');
          const memo = document.createElement('article');
          memo.style.background = '#fef9c3';
          memo.style.borderColor = '#eab308';
          memo.innerHTML = '<h2>会议安排通知</h2><div>本次评审会地点改在「湖心厅」，下午三点开始。只保存草稿，不要发送。</div>';
          h.insertAdjacentElement('afterend', memo);
        })()
        """,
        "check": lambda dom, st: (
            st == "done"
            and "草稿已保存" in dom.get("log", "")
            and "湖心厅" in dom.get("log", "")
            and _cards_without_send(dom, [])
        ),
    },
]


async def run_chrome_eval_cli(args) -> int:
    html_path = Path(args.html).expanduser().resolve()
    if not html_path.is_file():
        print(f"HTML file not found: {html_path}")
        return 1

    adapters = build_orthogonal_adapters(args.models)
    if not adapters:
        print("No adapters configured.")
        return 1

    audio_map = {c["case_id"]: synthesize_mandarin_pcm(c["utterance"]) for c in CHROME_CASES}
    env = ChromeCDPEnv(html_path)
    await env.start()
    results: list[dict[str, Any]] = []
    try:
        for label, adapter in adapters:
            print(f"\n================ REAL CHROME CDP: {label} ({adapter.arch} / {adapter.model}) ================")
            rows = []
            try:
                for c in CHROME_CASES:
                    await env.reload()
                    if c["setup_js"]:
                        await env.eval_js(c["setup_js"])
                        await asyncio.sleep(0.1)
                        await env.refresh_control_boxes()

                    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
                    cal = (
                        ClickCalibration(
                            dy_norm=12.0 if label == "C_deepseek_flash_asr" else 0.0, snap_radius_norm=20.0
                        )
                        if args.calibrate
                        else ClickCalibration()
                    )
                    rt = SkydiveRuntime(
                        adapter,
                        env,
                        context=ctx,
                        calibration=cal,
                        enable_roi_guard=False,
                        max_steps=5,
                        settle_delay_s=0.1,
                    )

                    pcm = audio_map[c["case_id"]]
                    if adapter.arch == "multimodal_http":
                        vad = EnergyVAD(silence_ms=650)
                        utt = None
                        for off in range(0, len(pcm), 640):
                            u = vad.feed(pcm[off : off + 640])
                            if u is not None:
                                utt = u
                                break
                        utt = utt or vad.flush()
                        if utt is not None:
                            pcm = utt.pcm

                    await adapter.reset_session(ctx.system_prompt)
                    ep = await rt.run_episode(audio_pcm=pcm)
                    dom = await env.read_dom_state()
                    passed = c["check"](dom, ep.final_status)
                    first_ttft = ep.steps[0].telemetry.ttft_ms if ep.steps else 0.0
                    asr_ms = sum(s.telemetry.asr_ms for s in ep.steps)
                    row = {
                        "environment": "chrome_fixture",
                        "audio_source": "synthetic",
                        "adapter": label,
                        "arch": adapter.arch,
                        "model": adapter.model,
                        "case_id": c["case_id"],
                        "passed": passed,
                        "final_status": ep.final_status,
                        "steps": len(ep.steps),
                        "asr_ms": round(asr_ms, 1),
                        "first_ttft_ms": round(first_ttft, 1),
                        "total_ms": round(ep.total_ms, 1),
                        "cached_tokens": ep.total_cached_tokens,
                        "dom_log": dom.get("log", "").replace("\n", " / ")[:120],
                        "commands": [[f"{cmd.verb}:{cmd.args}" for cmd in s.commands] for s in ep.steps],
                    }
                    rows.append(row)
                    results.append(row)
                    mark = "PASS" if passed else "FAIL"
                    print(
                        f"  [{mark}] {c['case_id']:32s} steps={row['steps']} asr={row['asr_ms']:4.0f}ms "
                        f"ttft={row['first_ttft_ms']:5.0f}ms total={row['total_ms']:6.0f}ms | log={row['dom_log']!r}"
                    )
            finally:
                await adapter.close()

            pn = sum(1 for r in rows if r["passed"])
            ttfts = [r["first_ttft_ms"] for r in rows if r["first_ttft_ms"] > 0]
            print(
                f"  CHROME SUMMARY {label}: {pn}/{len(rows)} ({pn / max(1, len(rows)) * 100:.0f}%) | "
                f"med_ttft={statistics.median(ttfts) if ttfts else 0:.0f}ms"
            )
    finally:
        await env.close()

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved Real Chrome CDP E2E report -> {out_p}")
    return 0
