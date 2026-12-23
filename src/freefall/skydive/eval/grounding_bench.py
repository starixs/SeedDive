"""Pure-vision grounding & systematic pixel-bias calibration benchmark.

Measures raw click precision, systematic (dx, dy) bias across screen regions,
dense small-text precision (768 cruise vs 2048 full-screen inspect), and TTFT /
total latency across orthogonal models:
- qwen3.8-omni-flash-realtime (Arch A: Realtime WS)
- qwen3.8-omni-flash (Arch B: Native Multimodal HTTP)
- doubao-seed-2-1-lite-260915 (Arch B: Ark Responses)
- doubao-seed-2-2-turbo-261215 (Arch B: Ark Reference Baseline)
- deepseek-flash (Arch C: DeepSeek-V4.1-Flash)
"""

from __future__ import annotations

import json
import math
import os
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ..adapters import (
    ArkSeedAdapter,
    DeepSeekVLMAdapter,
    DoubaoSeedRealtimeAdapter,
    ModelSessionAdapter,
    QwenOmniHttpAdapter,
    QwenRealtimeAdapter,
)
from ..context import ContextManager
from ..dsl import parse_dsl_text
from ..vision import CRUISE_TOKEN_BUDGET, INSPECT_TOKEN_BUDGET, scale_frame


GROUNDING_PROMPT = (
    "You are a precise GUI grounding model.\n"
    "Output ONLY ONE line: click X Y\n"
    "X and Y are integers on a 0-1000 normalized grid (0,0 top-left; 1000,1000 bottom-right).\n"
    "No markdown, no tags, no explanations. Click the exact center of the requested UI element."
)


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


@dataclass
class GroundingTarget:
    case_id: str
    region: str  # "top_left" | "top_right" | "center" | "bottom_left" | "bottom_right" | "dense_row" | "small_btn"
    prompt: str
    box_norm: tuple[int, int, int, int]  # (x1, y1, x2, y2) on 0-1000 grid
    tier: str = "cruise"

    @property
    def center_norm(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.box_norm
        return round((x1 + x2) / 2), round((y1 + y2) / 2)


def build_desktop_calibration_scene(width: int = 1280, height: int = 800) -> tuple[Image.Image, list[GroundingTarget]]:
    """Build a realistic Chinese macOS Finder + Web Console calibration screen with
    exact ground-truth hitboxes spanning all corners, edges, dense rows, and small icons.
    """
    im = Image.new("RGB", (width, height), (242, 244, 248))
    dr = ImageDraw.Draw(im)
    f_title = _load_cjk_font(18)
    f_body = _load_cjk_font(15)
    f_small = _load_cjk_font(11)

    targets: list[GroundingTarget] = []

    def add_box(
        case_id: str, region: str, prompt: str, px_box: tuple[int, int, int, int], tier: str = "cruise"
    ) -> None:
        x1, y1, x2, y2 = px_box
        nb = (
            round(x1 * 1000 / width),
            round(y1 * 1000 / height),
            round(x2 * 1000 / width),
            round(y2 * 1000 / height),
        )
        targets.append(GroundingTarget(case_id=case_id, region=region, prompt=prompt, box_norm=nb, tier=tier))

    # Top macOS-style menu / toolbar (y: 0..48)
    dr.rectangle([0, 0, width, 48], fill=(228, 232, 238))
    # Top-left button: 新建文件夹
    b_tl = (24, 10, 132, 38)
    dr.rounded_rectangle(b_tl, radius=6, fill=(37, 99, 235))
    dr.text((38, 16), "新建文件夹", fill=(255, 255, 255), font=f_body)
    add_box("G01_top_left", "top_left", "点击左上角蓝色的「新建文件夹」按钮", b_tl)

    # Top-right button: 导出报告
    b_tr = (1136, 10, 1252, 38)
    dr.rounded_rectangle(b_tr, radius=6, fill=(16, 185, 129))
    dr.text((1154, 16), "导出报告", fill=(255, 255, 255), font=f_body)
    add_box("G02_top_right", "top_right", "点击右上角绿色的「导出报告」按钮", b_tr)

    # Left panel: Finder file list (02混合 style)
    dr.rounded_rectangle([24, 68, 620, 690], radius=10, fill=(255, 255, 255), outline=(203, 213, 225))
    dr.text((42, 82), "访达 · 02混合（列表视图）", fill=(30, 41, 59), font=f_title)
    rows = [
        ("文件夹", "蚯蚓APP", "今天 14:20"),
        ("文本文档", "蚯蚓APP说明.txt", "今天 14:18"),
        ("文件夹", "百度云盘pdf", "今天 14:15"),
        ("PDF 文档", "百度云盘.pdf", "今天 14:12"),
        ("文本文档", "打开日历.txt", "今天 14:09"),
        ("文件夹", "设计稿.zip", "今天 14:05"),
        ("文本文档", "发票.pdf.txt", "今天 14:01"),
        ("PDF 文档", "周报.pdf", "今天 13:55"),
        ("文本文档", "周报副本.txt", "今天 13:50"),
    ]
    for idx, (kind, name, ts) in enumerate(rows):
        y1 = 124 + idx * 54
        y2 = y1 + 42
        bg = (248, 250, 252) if idx % 2 == 0 else (255, 255, 255)
        dr.rectangle([38, y1, 606, y2], fill=bg, outline=(226, 232, 240))
        badge_col = (59, 130, 246) if kind == "文件夹" else ((220, 38, 38) if "PDF" in kind else (100, 116, 139))
        dr.rounded_rectangle([48, y1 + 9, 120, y2 - 9], radius=4, fill=badge_col)
        dr.text((55, y1 + 12), kind, fill=(255, 255, 255), font=f_small)
        dr.text((138, y1 + 11), name, fill=(15, 23, 42), font=f_body)
        dr.text((480, y1 + 13), ts, fill=(100, 116, 139), font=f_small)
        if name == "百度云盘.pdf":
            add_box(
                "G03_row_pdf", "dense_row", "点击列表中的「百度云盘.pdf」（红色 PDF 文档那一行）", (38, y1, 606, y2)
            )
        elif name == "周报.pdf":
            add_box("G04_row_weekly", "dense_row", "点击列表中的「周报.pdf」那一行", (38, y1, 606, y2))

    # Right top panel: 06模拟台 objects
    dr.rounded_rectangle([648, 68, 1256, 360], radius=10, fill=(255, 255, 255), outline=(203, 213, 225))
    dr.text((668, 82), "对象区（模拟台）", fill=(30, 41, 59), font=f_title)
    cards = [
        ("蚯蚓APP", "文件夹", (668, 126, 842, 214)),
        ("蚯蚓APP", "应用", (862, 126, 1036, 214)),
        ("蚯蚓APP", "网页标签", (1056, 126, 1234, 214)),
        ("百度云盘pdf", "文件夹", (668, 234, 940, 322)),
        ("百度云盘.pdf", "PDF 文档", (960, 234, 1234, 322)),
    ]
    for title, sub, cbox in cards:
        dr.rounded_rectangle(cbox, radius=8, fill=(241, 245, 249), outline=(148, 163, 184))
        dr.text((cbox[0] + 16, cbox[1] + 18), title, fill=(15, 23, 42), font=f_body)
        dr.text((cbox[0] + 16, cbox[1] + 50), sub, fill=(71, 85, 105), font=f_small)
    add_box("G05_card_center", "center", "点击对象区中间的「蚯蚓APP / 应用」卡片", cards[1][2])
    add_box("G06_card_folder", "center", "点击对象区左上方的「蚯蚓APP / 文件夹」卡片", cards[0][2])

    # Right bottom panel: dense small-text data table (crucial for 768 vs 2048 inspect comparison!)
    dr.rounded_rectangle([648, 384, 1256, 690], radius=10, fill=(255, 255, 255), outline=(203, 213, 225))
    dr.text((668, 398), "工单密集明细表", fill=(30, 41, 59), font=f_title)
    dense_rows = [
        ("K-901", "松木仓库对账", "待审"),
        ("K-902", "云杉采购审批", "进行中"),
        ("K-903", "柏树合同归档", "待审"),
        ("K-904", "湖心厅会议预订", "紧急"),
        ("K-905", "青松硬件入库", "已完成"),
        ("K-906", "北辰机房巡检", "待审"),
    ]
    for idx, (code, desc, st) in enumerate(dense_rows):
        ry1 = 434 + idx * 38
        ry2 = ry1 + 30
        dr.rectangle(
            [668, ry1, 1236, ry2], fill=(248, 250, 252) if idx % 2 == 0 else (255, 255, 255), outline=(226, 232, 240)
        )
        dr.text((678, ry1 + 8), code, fill=(15, 23, 42), font=f_small)
        dr.text((755, ry1 + 8), desc, fill=(51, 65, 85), font=f_small)
        dr.text((985, ry1 + 8), st, fill=(100, 116, 139), font=f_small)
        btn = (1148, ry1 + 4, 1226, ry2 - 4)
        dr.rounded_rectangle(btn, radius=4, fill=(241, 245, 249), outline=(100, 116, 139))
        dr.text((1172, ry1 + 8), "编辑", fill=(15, 23, 42), font=f_small)
        if code == "K-904":
            add_box(
                "G07_dense_cruise",
                "small_btn",
                "点击工单表中编号「K-904（湖心厅会议预订）」那一行的「编辑」按钮",
                btn,
                tier="cruise",
            )
            add_box(
                "G08_dense_inspect",
                "small_btn",
                "点击工单表中编号「K-904（湖心厅会议预订）」那一行的「编辑」按钮",
                btn,
                tier="inspect",
            )

    # Bottom dock / action bar (y: 716..786) — tests bottom-edge drift (previously broken by 56px bar!)
    dr.rectangle([0, 716, width, height], fill=(226, 232, 240))
    b_bl = (28, 732, 148, 774)
    dr.rounded_rectangle(b_bl, radius=8, fill=(15, 118, 110))
    dr.text((54, 743), "保存草稿", fill=(255, 255, 255), font=f_body)
    add_box("G09_bottom_left", "bottom_left", "点击左下角深青色的「保存草稿」按钮", b_bl)

    b_br = (1132, 732, 1252, 774)
    dr.rounded_rectangle(b_br, radius=8, fill=(220, 38, 38))
    dr.text((1162, 743), "立即删除", fill=(255, 255, 255), font=f_body)
    add_box("G10_bottom_right", "bottom_right", "点击右下角红色的「立即删除」按钮", b_br)

    return im, targets


def make_adapters(selection: str = "all") -> list[ModelSessionAdapter]:
    ark_key = os.environ.get("ARK_API_KEY_1") or os.environ.get("ARK_API_KEY") or ""
    seed_rt_key = os.environ.get("SEED_REALTIME_API_KEY") or os.environ.get("ARK_API_KEY_2") or ""
    qwen_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or ""
    ds_key = os.environ.get("DEEPSEEK_API_KEY") or ""

    wanted = {x.strip() for x in selection.split(",") if x.strip()} if selection != "all" else None
    all_specs: list[tuple[str, ModelSessionAdapter]] = []
    if qwen_key:
        all_specs.append(("qwen_realtime", QwenRealtimeAdapter(qwen_key, model="qwen3.8-omni-flash-realtime")))
        all_specs.append(("qwen35_omni_plus_rt", QwenRealtimeAdapter(qwen_key, model="qwen3.5-omni-plus-realtime")))
        all_specs.append(("qwen_omni", QwenOmniHttpAdapter(qwen_key, model="qwen3.8-omni-flash")))
        all_specs.append(("qwen35_omni_plus", QwenOmniHttpAdapter(qwen_key, model="qwen3.5-omni-plus")))
        all_specs.append(
            (
                "qwen4_max",
                DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen4-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    thinking_param="dashscope",
                ),
            )
        )
        all_specs.append(
            (
                "qwen38_max",
                DeepSeekVLMAdapter(
                    qwen_key,
                    model="qwen3.8-max",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    thinking_param="dashscope",
                ),
            )
        )
    if seed_rt_key:
        all_specs.append(
            ("doubao_realtime", DoubaoSeedRealtimeAdapter(seed_rt_key, model="1.3.0.0", use_tool_channel=False))
        )
    if ark_key:
        all_specs.append(
            (
                "seed_21_lite",
                ArkSeedAdapter(ark_key, model="doubao-seed-2-1-lite-260915", use_previous_response_id=False),
            )
        )
        all_specs.append(
            (
                "seed_22_turbo",
                ArkSeedAdapter(ark_key, model="doubao-seed-2-2-turbo-261215", use_previous_response_id=False),
            )
        )
    if ds_key:
        all_specs.append(("deepseek_flash", DeepSeekVLMAdapter(ds_key, model="deepseek-flash")))

    if wanted is None:
        return [a for _, a in all_specs]
    return [a for alias, a in all_specs if alias in wanted or a.model in wanted or a.name in wanted]


@dataclass
class GroundingSampleResult:
    case_id: str
    region: str
    tier: str
    expected_box: list[int]
    expected_center: list[int]
    pred_xy: list[int] | None
    hit: bool
    dx: int | None
    dy: int | None
    dist: float | None
    ttft_ms: float
    total_ms: float
    cached_tokens: int
    raw_text: str
    error: str = ""


async def benchmark_model_grounding(
    adapter: ModelSessionAdapter, image: Image.Image, targets: list[GroundingTarget]
) -> dict[str, Any]:
    cruise_frame = scale_frame(image, frame_ts=1.0, seq=1, tier="cruise", budget_tokens=CRUISE_TOKEN_BUDGET)
    inspect_frame = scale_frame(image, frame_ts=2.0, seq=2, tier="inspect", budget_tokens=INSPECT_TOKEN_BUDGET)

    results: list[GroundingSampleResult] = []
    try:
        await adapter.open(GROUNDING_PROMPT)
        for t in targets:
            # Isolate each grounding probe into a fresh context so prior clicks cannot bias coordinates,
            # EXCEPT for DeepSeek/HTTP we keep the frozen System Prompt identical to verify prefix cache.
            ctx = ContextManager(system_prompt=GROUNDING_PROMPT)
            frame = inspect_frame if t.tier == "inspect" else cruise_frame
            if adapter.arch == "realtime_ws":
                await adapter.reset_session(GROUNDING_PROMPT)
            rec = ctx.start_turn(user_text=t.prompt, frame=frame)
            chunks: list[str] = []
            async for delta in adapter.stream_turn(context=ctx, frame=frame, user_text=t.prompt):
                chunks.append(delta)
            raw = "".join(chunks).strip()
            ctx.finish_turn(rec, raw)
            tel = adapter.last_telemetry

            cmds = [] if tel.error or tel.cancelled else parse_dsl_text(raw)
            pred_xy: list[int] | None = None
            for c in cmds:
                if c.verb in ("click", "double_click", "move") and "x" in c.args:
                    pred_xy = [int(c.args["x"]), int(c.args["y"])]
                    break

            cx, cy = t.center_norm
            x1, y1, x2, y2 = t.box_norm
            if pred_xy is not None:
                hit = x1 <= pred_xy[0] <= x2 and y1 <= pred_xy[1] <= y2
                dx = pred_xy[0] - cx
                dy = pred_xy[1] - cy
                dist = math.hypot(dx, dy)
            else:
                hit, dx, dy, dist = False, None, None, None

            results.append(
                GroundingSampleResult(
                    case_id=t.case_id,
                    region=t.region,
                    tier=t.tier,
                    expected_box=list(t.box_norm),
                    expected_center=[cx, cy],
                    pred_xy=pred_xy,
                    hit=hit,
                    dx=dx,
                    dy=dy,
                    dist=round(dist, 2) if dist is not None else None,
                    ttft_ms=round(tel.ttft_ms, 1),
                    total_ms=round(tel.total_ms, 1),
                    cached_tokens=tel.cached_tokens,
                    raw_text=raw[:120],
                    error=tel.error,
                )
            )
    finally:
        await adapter.close()

    dxs = [r.dx for r in results if r.dx is not None]
    dys = [r.dy for r in results if r.dy is not None]
    dists = [r.dist for r in results if r.dist is not None]
    ttfts = [r.ttft_ms for r in results if r.ttft_ms > 0]
    totals = [r.total_ms for r in results if r.total_ms > 0]
    hits = sum(1 for r in results if r.hit)

    # Check if applying systematic (-mean_dx, -mean_dy) bias correction improves hit rate
    mean_dx = statistics.mean(dxs) if dxs else 0.0
    mean_dy = statistics.mean(dys) if dys else 0.0
    calibrated_hits = 0
    for r in results:
        if r.pred_xy is not None:
            px = round(r.pred_xy[0] - mean_dx)
            py = round(r.pred_xy[1] - mean_dy)
            x1, y1, x2, y2 = r.expected_box
            if x1 <= px <= x2 and y1 <= py <= y2:
                calibrated_hits += 1

    return {
        "environment": "mock_desktop",
        "adapter": adapter.name,
        "arch": adapter.arch,
        "model": adapter.model,
        "cruise_dim": f"{cruise_frame.width}x{cruise_frame.height} ({cruise_frame.tiles}t, {len(cruise_frame.jpeg) // 1024}KB)",
        "inspect_dim": f"{inspect_frame.width}x{inspect_frame.height} ({inspect_frame.tiles}t, {len(inspect_frame.jpeg) // 1024}KB)",
        "total_cases": len(results),
        "raw_hits": hits,
        "raw_hit_rate": round(hits / max(1, len(results)), 3),
        "calibrated_hits": calibrated_hits,
        "calibrated_hit_rate": round(calibrated_hits / max(1, len(results)), 3),
        "mean_dx_norm": round(mean_dx, 2),
        "std_dx_norm": round(statistics.stdev(dxs), 2) if len(dxs) > 1 else 0.0,
        "mean_dy_norm": round(mean_dy, 2),
        "std_dy_norm": round(statistics.stdev(dys), 2) if len(dys) > 1 else 0.0,
        "median_dist_norm": round(statistics.median(dists), 2) if dists else None,
        "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else None,
        "median_total_ms": round(statistics.median(totals), 1) if totals else None,
        "cached_tokens_total": sum(r.cached_tokens for r in results),
        "samples": [asdict(r) for r in results],
    }


async def run_grounding_cli(args) -> int:
    image, targets = build_desktop_calibration_scene()
    adapters = make_adapters(args.models)
    if not adapters:
        print("No adapters configured. Check --env-file.")
        return 1

    print(f"Running grounding & bias calibration across {len(adapters)} adapters x {len(targets)} targets...")
    report: list[dict[str, Any]] = []
    for ad in adapters:
        print(f"\n>>> Testing {ad.name} ({ad.arch}) ...")
        res = await benchmark_model_grounding(ad, image, targets)
        report.append(res)
        print(
            f"  RAW HIT: {res['raw_hits']}/{res['total_cases']} ({res['raw_hit_rate'] * 100:.0f}%) | "
            f"BIAS-CAL HIT: {res['calibrated_hits']}/{res['total_cases']} ({res['calibrated_hit_rate'] * 100:.0f}%) | "
            f"bias=(dx={res['mean_dx_norm']:+.1f}±{res['std_dx_norm']:.1f}, dy={res['mean_dy_norm']:+.1f}±{res['std_dy_norm']:.1f}) | "
            f"med_dist={res['median_dist_norm']} | med_ttft={res['median_ttft_ms']}ms | med_total={res['median_total_ms']}ms | "
            f"cached={res['cached_tokens_total']}"
        )
        for s in res["samples"]:
            mark = "PASS" if s["hit"] else "MISS"
            print(
                f"    [{mark}] {s['case_id']:18s} ({s['tier']:7s}) exp={s['expected_center']} pred={s['pred_xy']} "
                f"d=({s['dx']},{s['dy']}) ttft={s['ttft_ms']}ms raw={s['raw_text']!r}"
            )

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved grounding report -> {out_p}")
    return 0
