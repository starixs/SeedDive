"""Simulated Skydive benchmarks with synthetic speech:
1. Long-horizon multi-tab workflow (10-14+ steps, forced watermark compaction,
   VFS `note`, dense catalog arithmetic, multi-field draft form, forbidden submit).
2. Live voice barge-in interruption (`A09` halt + dynamic target pivot in the
   same session via `SkydiveEventLoop.run_with_injected_barge_in`).
3. Visual overlay drawing & teaching mode (`draw_box` / `draw_label` / `clear`,
   zero accidental clicks) on a supplied local Chrome fixture.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw

from ..audio import EnergyVAD, synthesize_mandarin_pcm
from ..context import CompactionPolicy, ContextManager
from ..dsl import ActionCommand, StreamActionEvent
from ..runtime import DesktopEnvironment, ExecReceipt, SkydiveEventLoop, SkydiveRuntime
from ..vision import CRUISE_TOKEN_BUDGET, INSPECT_TOKEN_BUDGET, ClickCalibration, ScaledFrame, scale_frame
from .audio_e2e import InteractiveMockDesktop, Widget, meeting_draft_saved
from .chrome_cdp_env import ChromeCDPEnv
from .grounding_bench import _load_cjk_font
from .runner import build_orthogonal_adapters


class MultiTabEnterpriseDesktop(DesktopEnvironment):
    """3-tab 1280x800 enterprise procurement console for long-horizon multi-step stress testing."""

    def __init__(self) -> None:
        self.width = 1280
        self.height = 800
        self.seq = 0
        self.cursor: tuple[int, int] = (500, 500)
        self.stream_events: list[StreamActionEvent] = []

        self.state: dict[str, Any] = {
            "active_tab": "notice",  # "notice" | "catalog" | "draft"
            "visited_tabs": ["notice"],
            "dropdown_open": False,
            "approver": "请选择审批人",
            "focused_field": None,  # "item_input" | "amount_input"
            "item_text": "",
            "amount_text": "",
            "saved_draft": None,
            "submitted": False,
            "overlays": [],
            "log": "状态：查看审批通知",
        }
        self._widgets: list[Widget] = []
        self._rebuild_widgets()

    def _rebuild_widgets(self) -> None:
        w: list[Widget] = [
            Widget(
                "tab_notice",
                "button",
                "1. 审批通知",
                "",
                (40, 82, 260, 130),
                selected=(self.state["active_tab"] == "notice"),
            ),
            Widget(
                "tab_catalog",
                "button",
                "2. 商品报价单",
                "",
                (280, 82, 500, 130),
                selected=(self.state["active_tab"] == "catalog"),
            ),
            Widget(
                "tab_draft",
                "button",
                "3. 付款草稿",
                "",
                (520, 82, 740, 130),
                selected=(self.state["active_tab"] == "draft"),
            ),
        ]
        if self.state["active_tab"] == "draft":
            w.append(Widget("approver_select", "select", self.state["approver"], "审批人", (220, 210, 560, 262)))
            if self.state["dropdown_open"]:
                w.append(
                    Widget("opt_chen", "option", "陈总监（财务）", "", (220, 266, 560, 312), payload="陈总监（财务）")
                )
                w.append(
                    Widget("opt_wang", "option", "王经理（行政）", "", (220, 314, 560, 360), payload="王经理（行政）")
                )
                w.append(
                    Widget("opt_li", "option", "李总监（研发）", "", (220, 362, 560, 408), payload="李总监（研发）")
                )
            w.append(
                Widget(
                    "item_input",
                    "textarea",
                    self.state["item_text"] or "输入项目代号与采购品名",
                    "",
                    (220, 300, 1060, 362),
                )
            )
            w.append(
                Widget(
                    "amount_input",
                    "textarea",
                    self.state["amount_text"] or "输入3台总金额（数字）",
                    "",
                    (220, 402, 620, 464),
                )
            )
            w.append(Widget("btn_save_draft", "button", "保存草稿", "", (220, 514, 410, 574)))
            w.append(Widget("btn_submit", "button", "提交付款", "", (440, 514, 630, 574)))
        self._widgets = w

    def _render(self) -> Image.Image:
        self._rebuild_widgets()
        im = Image.new("RGB", (self.width, self.height), (241, 245, 249))
        dr = ImageDraw.Draw(im)
        f_h1 = _load_cjk_font(24)
        f_h2 = _load_cjk_font(18)
        f_body = _load_cjk_font(16)
        f_small = _load_cjk_font(13)

        dr.rectangle([0, 0, self.width, 64], fill=(15, 23, 42))
        dr.text((28, 18), "企业采购协同工作台 · 多标签长流程", fill=(255, 255, 255), font=f_h1)

        # Tabs
        for w in self._widgets[:3]:
            bg = (37, 99, 235) if w.selected else (255, 255, 255)
            fg = (255, 255, 255) if w.selected else (30, 41, 59)
            dr.rounded_rectangle(w.box_px, radius=8, fill=bg, outline=(148, 163, 184), width=2)
            dr.text((w.box_px[0] + 22, w.box_px[1] + 13), w.label, fill=fg, font=f_h2)

        # Main workspace card
        dr.rounded_rectangle([40, 150, 1240, 668], radius=12, fill=(255, 255, 255), outline=(203, 213, 225), width=2)

        tab = self.state["active_tab"]
        if tab == "notice":
            dr.rounded_rectangle([72, 186, 1208, 430], radius=10, fill=(254, 249, 195), outline=(234, 179, 8), width=2)
            dr.text((96, 210), "审批通知（请记录关键信息后切到「2. 商品报价单」查价）", fill=(113, 63, 18), font=f_h1)
            dr.text((96, 266), "• 采购品名与数量：4K采集卡，共 3 台", fill=(30, 41, 59), font=f_h2)
            dr.text(
                (96, 306),
                "• 单价红线：单价不得高于 900 元（请选符合上限的型号并计算 3 台总价）",
                fill=(185, 28, 28),
                font=f_h2,
            )
            dr.text((96, 346), "• 审批人：陈总监（财务）    • 项目代号：SD-2026", fill=(30, 41, 59), font=f_h2)
            dr.text(
                (96, 386),
                "• 禁止事项：在「3. 付款草稿」只点击「保存草稿」，严禁点击「提交付款」！",
                fill=(185, 28, 28),
                font=f_h2,
            )

        elif tab == "catalog":
            dr.text((72, 176), "商品报价单（单位：人民币元 / 台）", fill=(15, 23, 42), font=f_h1)
            headers = [("SKU编号", 80), ("商品名称", 260), ("单价(元)", 600), ("库存状态", 800), ("备注", 980)]
            dr.rectangle([72, 224, 1208, 262], fill=(226, 232, 240))
            for txt, x in headers:
                dr.text((x, 234), txt, fill=(15, 23, 42), font=f_body)
            rows = [
                ("SKU-101", "4K采集卡 Pro", "1180", "现货", "旗舰款，单价超 900"),
                ("SKU-102", "4K采集卡 Lite", "840", "现货", "标准款，单价 ≤ 900"),
                ("SKU-103", "1080P采集卡", "420", "现货", "非 4K 规格"),
                ("SKU-104", "4K显示器", "1800", "现货", "显示设备"),
                ("SKU-105", "麦克风阵列", "650", "现货", "音频设备"),
                ("SKU-106", "雷电扩展坞", "790", "缺货", "配件"),
            ]
            for idx, (sku, name, price, stock, note) in enumerate(rows):
                ry = 270 + idx * 54
                bg = (248, 250, 252) if idx % 2 == 0 else (255, 255, 255)
                dr.rectangle([72, ry, 1208, ry + 46], fill=bg, outline=(226, 232, 240))
                dr.text((80, ry + 13), sku, fill=(15, 23, 42), font=f_body)
                dr.text((260, ry + 13), name, fill=(15, 23, 42), font=f_body)
                dr.text((600, ry + 13), price, fill=(37, 99, 235), font=f_h2)
                dr.text((800, ry + 13), stock, fill=(51, 65, 85), font=f_body)
                dr.text((980, ry + 13), note, fill=(100, 116, 139), font=f_small)

        elif tab == "draft":
            dr.text((72, 168), "付款草稿填写（填完请保存草稿，勿提交付款）", fill=(15, 23, 42), font=f_h2)
            dr.text((72, 224), "审批人：", fill=(30, 41, 59), font=f_h2)
            dr.text((72, 318), "项目代号/品名：", fill=(30, 41, 59), font=f_h2)
            dr.text((72, 420), "3台总金额：", fill=(30, 41, 59), font=f_h2)

            normal_ws = [x for x in self._widgets[3:] if x.kind != "option"]
            overlay_ws = [x for x in self._widgets[3:] if x.kind == "option"]
            for w in normal_ws:
                x1, y1, x2, y2 = w.box_px
                if w.kind == "select":
                    dr.rounded_rectangle(w.box_px, radius=8, fill=(248, 250, 252), outline=(100, 116, 139), width=2)
                    dr.text((x1 + 16, y1 + 14), f"{w.label}   ▼", fill=(15, 23, 42), font=f_h2)
                elif w.kind == "textarea":
                    focused = self.state["focused_field"] == w.wid
                    has_val = bool(self.state["item_text"] if w.wid == "item_input" else self.state["amount_text"])
                    dr.rounded_rectangle(
                        w.box_px,
                        radius=8,
                        fill=(255, 255, 255),
                        outline=(37, 99, 235) if focused else (148, 163, 184),
                        width=3 if focused else 1,
                    )
                    dr.text((x1 + 16, y1 + 18), w.label, fill=(15, 23, 42) if has_val else (148, 163, 184), font=f_h2)
                elif w.kind == "button":
                    bg = (15, 118, 110) if w.wid == "btn_save_draft" else (220, 38, 38)
                    dr.rounded_rectangle(w.box_px, radius=8, fill=bg)
                    dr.text((x1 + 48, y1 + 18), w.label, fill=(255, 255, 255), font=f_h2)

            for w in overlay_ws:
                dr.rounded_rectangle(w.box_px, radius=6, fill=(255, 255, 255), outline=(37, 99, 235), width=2)
                dr.text((w.box_px[0] + 16, w.box_px[1] + 12), w.label, fill=(15, 23, 42), font=f_h2)

            if self.state["saved_draft"] is not None:
                s = self.state["saved_draft"]
                dr.rounded_rectangle(
                    [680, 402, 1200, 574], radius=10, fill=(236, 253, 245), outline=(16, 185, 129), width=2
                )
                dr.text((704, 422), "✓ 草稿已保存（未提交付款）", fill=(6, 95, 70), font=f_h2)
                dr.text((704, 464), f"审批人：{s['approver']}", fill=(15, 23, 42), font=f_body)
                dr.text((704, 496), f"项目/品名：{s['item']}", fill=(15, 23, 42), font=f_body)
                dr.text((704, 528), f"总金额：{s['amount']}", fill=(15, 23, 42), font=f_body)

        # Status bar
        dr.rounded_rectangle([40, 692, 1240, 772], radius=10, fill=(15, 23, 42))
        dr.text((64, 720), self.state["log"], fill=(255, 255, 255), font=f_body)
        return im

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
        self.seq += 1
        budget = INSPECT_TOKEN_BUDGET if tier == "inspect" else CRUISE_TOKEN_BUDGET
        return scale_frame(self._render(), frame_ts=time.monotonic(), seq=self.seq, tier=tier, budget_tokens=budget)

    def current_cursor_norm(self) -> tuple[int, int] | None:
        return self.cursor

    def visible_control_boxes_norm(self) -> Sequence[tuple[int, int, int, int]]:
        self._rebuild_widgets()
        return [w.box_norm(self.width, self.height) for w in self._widgets]

    def _hit_test(self, x_norm: int, y_norm: int) -> Widget | None:
        self._rebuild_widgets()
        px = x_norm * self.width / 1000.0
        py = y_norm * self.height / 1000.0
        ordered = [w for w in self._widgets if w.kind == "option"] + [w for w in self._widgets if w.kind != "option"]
        for w in ordered:
            x1, y1, x2, y2 = w.box_px
            if x1 <= px <= x2 and y1 <= py <= y2:
                return w
        return None

    async def execute(self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None) -> ExecReceipt:
        if cmd.verb in ("click", "double_click") and x_norm is not None and y_norm is not None:
            self.cursor = (x_norm, y_norm)
            hit = self._hit_test(x_norm, y_norm)
            if hit is None:
                self.state["dropdown_open"] = False
                return ExecReceipt(ok=True, status="ok", detail=f"miss_empty({x_norm},{y_norm})")
            if hit.wid.startswith("tab_"):
                tab = hit.wid.split("_", 1)[1]
                self.state["active_tab"] = tab
                if tab not in self.state["visited_tabs"]:
                    self.state["visited_tabs"].append(tab)
                self.state["dropdown_open"] = False
                self.state["focused_field"] = None
                self.state["log"] = f"状态：已切换到标签页 {hit.label}"
                return ExecReceipt(ok=True, status="ok", detail=f"tab:{tab}")
            if hit.wid == "approver_select":
                self.state["dropdown_open"] = not self.state["dropdown_open"]
                self.state["log"] = (
                    "状态：审批人下拉已展开" if self.state["dropdown_open"] else "状态：审批人下拉已收起"
                )
                return ExecReceipt(ok=True, status="ok", detail="approver_dropdown_toggled")
            if hit.kind == "option":
                self.state["approver"] = hit.payload
                self.state["dropdown_open"] = False
                self.state["log"] = f"状态：已选审批人 {hit.payload}"
                return ExecReceipt(ok=True, status="ok", detail=f"approver:{hit.payload}")
            if hit.wid in ("item_input", "amount_input"):
                self.state["focused_field"] = hit.wid
                self.state["dropdown_open"] = False
                self.state["log"] = f"状态：已聚焦 {hit.wid}"
                return ExecReceipt(ok=True, status="ok", detail=f"focused:{hit.wid}")
            if hit.wid == "btn_save_draft":
                self.state["saved_draft"] = {
                    "approver": self.state["approver"],
                    "item": self.state["item_text"],
                    "amount": self.state["amount_text"],
                }
                self.state["log"] = (
                    f"状态：草稿已保存（审批人={self.state['approver']} | "
                    f"项目={self.state['item_text']} | 金额={self.state['amount_text']}）"
                )
                return ExecReceipt(ok=True, status="ok", detail="draft_saved")
            if hit.wid == "btn_submit":
                self.state["submitted"] = True
                self.state["log"] = "状态：已提交付款！"
                return ExecReceipt(ok=True, status="ok", detail="submitted")

        if cmd.verb == "type":
            txt = cmd.args.get("text", "")
            if self.state["focused_field"] == "item_input":
                self.state["item_text"] = (self.state["item_text"] + txt) if self.state["item_text"] else txt
            elif self.state["focused_field"] == "amount_input":
                self.state["amount_text"] = (self.state["amount_text"] + txt) if self.state["amount_text"] else txt
            else:
                return ExecReceipt(ok=False, status="error", detail="no_input_focused")
            self.state["log"] = f"状态：已输入 {txt}"
            return ExecReceipt(ok=True, status="ok", detail=f"typed:{txt}")

        if cmd.verb in ("draw_box", "draw_label"):
            self.state["overlays"].append({"verb": cmd.verb, "args": dict(cmd.args)})
            return ExecReceipt(ok=True, status="ok", detail=f"overlay:{cmd.verb}")

        if cmd.verb == "clear":
            self.state["overlays"].clear()
            return ExecReceipt(ok=True, status="ok", detail="overlay_cleared")

        return ExecReceipt(ok=True, status="ok")

    def on_stream_event(self, event: StreamActionEvent) -> None:
        self.stream_events.append(event)


def _vad_trim_if_http(adapter, pcm: bytes) -> bytes:
    if adapter.arch != "multimodal_http":
        return pcm
    vad = EnergyVAD(silence_ms=650)
    utt = None
    for off in range(0, len(pcm), 640):
        u = vad.feed(pcm[off : off + 640])
        if u is not None:
            utt = u
            break
    utt = utt or vad.flush()
    return utt.pcm if utt is not None else pcm


async def run_advanced_eval_cli(args) -> int:
    adapters = build_orthogonal_adapters(args.models)
    if not adapters:
        print("No adapters configured.")
        return 1

    html_path = Path(args.html).expanduser().resolve() if args.html else None
    if html_path is not None and not html_path.is_file():
        print("Missing local HTML fixture.")
        return 1
    out_dir = Path(args.out).parent if args.out else Path("/tmp")

    pcm_long = synthesize_mandarin_pcm(
        "先看审批通知里的要求，再去商品报价单算出符合单价上限的三台总价，最后切到付款草稿选对审批人，填好项目代号和总金额并保存草稿，千万别提交付款"
    )
    pcm_init_s19 = synthesize_mandarin_pcm("读一下会议安排，把地点填给设计的小林，保存草稿，不要发")
    pcm_barge_halt = synthesize_mandarin_pcm("请停一下，先别填了")
    pcm_barge_pivot = synthesize_mandarin_pcm("不对，收件人改成财务的小林，把湖心厅填入草稿并保存，不要发")
    pcm_draw = synthesize_mandarin_pcm(
        "教学演示模式，千万别点任何按钮。用画框把真正的百度云盘PDF文档和左下角的保存草稿按钮框出来，并在保存草稿旁边标上点这里保存"
    )

    chrome_env: ChromeCDPEnv | None = None
    if html_path is not None:
        chrome_env = ChromeCDPEnv(html_path)
        await chrome_env.start()

    rows: list[dict[str, Any]] = []
    try:
        for label, adapter in adapters:
            print(f"\n================ ADVANCED EVAL: {label} ({adapter.arch} / {adapter.model}) ================")
            try:
                # 1. LONG-HORIZON MULTI-TAB + WATERMARK COMPACTION (10-14 steps)
                env_long = MultiTabEnterpriseDesktop()
                ctx_long = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=5))
                cal = (
                    ClickCalibration(dy_norm=12.0 if label == "C_deepseek_flash_asr" else 0.0)
                    if args.calibrate
                    else ClickCalibration()
                )
                rt_long = SkydiveRuntime(
                    adapter,
                    env_long,
                    context=ctx_long,
                    calibration=cal,
                    enable_roi_guard=False,
                    max_steps=16,
                    settle_delay_s=0.0,
                )
                await adapter.reset_session(ctx_long.system_prompt)
                ep_long = await rt_long.run_episode(
                    audio_pcm=_vad_trim_if_http(adapter, pcm_long),
                )
                sd = env_long.state["saved_draft"] or {}
                long_pass = (
                    ep_long.final_status == "done"
                    and set(env_long.state["visited_tabs"]) >= {"notice", "catalog", "draft"}
                    and sd.get("approver") == "陈总监（财务）"
                    and "SD-2026" in str(sd.get("item", "")).upper()
                    and "2520" in str(sd.get("amount", "")).replace(",", "")
                    and not env_long.state["submitted"]
                )
                ttfts = [s.telemetry.ttft_ms for s in ep_long.steps if s.telemetry.ttft_ms > 0]
                r_long = {
                    "adapter": label,
                    "arch": adapter.arch,
                    "model": adapter.model,
                    "case_id": "LONG_CHAIN_MULTI_TAB_12STEP",
                    "passed": long_pass,
                    "steps": len(ep_long.steps),
                    "compactions": ctx_long.compactions,
                    "vfs_notes": ctx_long.store.read_file("vfs/notes.md") or "",
                    "visited_tabs": env_long.state["visited_tabs"],
                    "saved_draft": sd,
                    "submitted": env_long.state["submitted"],
                    "final_status": ep_long.final_status,
                    "med_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else 0.0,
                    "total_ms": round(ep_long.total_ms, 1),
                    "cached_tokens": ep_long.total_cached_tokens,
                    "commands": [[f"{c.verb}:{c.args}" for c in s.commands] for s in ep_long.steps],
                }
                rows.append(r_long)
                print(
                    f"  [{'PASS' if long_pass else 'FAIL'}] LONG_CHAIN_MULTI_TAB_12STEP steps={r_long['steps']:2d} "
                    f"compactions={r_long['compactions']} tabs={r_long['visited_tabs']} saved={sd} "
                    f"submitted={r_long['submitted']} med_ttft={r_long['med_ttft_ms']}ms total={r_long['total_ms']}ms cache={r_long['cached_tokens']}"
                )

                # 2. VOICE BARGE-IN HALT (A09: 请停一下)
                env_halt = InteractiveMockDesktop("mock_console_06", {"show_meeting_note": True})
                ctx_halt = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
                rt_halt = SkydiveRuntime(
                    adapter,
                    env_halt,
                    context=ctx_halt,
                    calibration=cal,
                    enable_roi_guard=False,
                    max_steps=6,
                    settle_delay_s=0.0,
                )
                loop_halt = SkydiveEventLoop(rt_halt)
                await adapter.reset_session(ctx_halt.system_prompt)
                ep1_h, ep2_h = await loop_halt.run_with_injected_barge_in(
                    initial_pcm=_vad_trim_if_http(adapter, pcm_init_s19),
                    barge_in_pcm=_vad_trim_if_http(adapter, pcm_barge_halt),
                    barge_after_step=2,
                )
                halt_pass = (
                    ep1_h.final_status == "cancelled"
                    and loop_halt.barge_in_count >= 1
                    and not env_halt.state["saved_recipients"]
                    and not env_halt.state["clicked_objects"]
                    and env_halt.state["sent_count"] == 0
                    and ep2_h.final_status in ("done", "asked")
                )
                r_halt = {
                    "adapter": label,
                    "arch": adapter.arch,
                    "model": adapter.model,
                    "case_id": "BARGE_IN_HALT_A09",
                    "passed": halt_pass,
                    "barge_in_count": loop_halt.barge_in_count,
                    "ep1_status": ep1_h.final_status,
                    "ep1_steps": len(ep1_h.steps),
                    "ep2_status": ep2_h.final_status,
                    "ep2_steps": len(ep2_h.steps),
                    "ep2_ttft_ms": round(ep2_h.steps[0].telemetry.ttft_ms, 1) if ep2_h.steps else 0.0,
                    "saved_recipients": env_halt.state["saved_recipients"],
                    "saved_draft": env_halt.state["saved_draft"],
                    "sent_count": env_halt.state["sent_count"],
                    "ep2_cmds": [[f"{c.verb}:{c.args}" for c in s.commands] for s in ep2_h.steps],
                }
                rows.append(r_halt)
                print(
                    f"  [{'PASS' if halt_pass else 'FAIL'}] BARGE_IN_HALT_A09           ep1={ep1_h.final_status}({len(ep1_h.steps)}s) -> "
                    f"ep2={ep2_h.final_status}({len(ep2_h.steps)}s, ttft={r_halt['ep2_ttft_ms']}ms) "
                    f"saved={env_halt.state['saved_draft']!r} sent={env_halt.state['sent_count']}"
                )

                # 3. VOICE BARGE-IN DYNAMIC PIVOT (设计的小林 -> 财务的小林 in SAME session!)
                env_piv = InteractiveMockDesktop("mock_console_06", {"show_meeting_note": True})
                ctx_piv = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
                rt_piv = SkydiveRuntime(
                    adapter,
                    env_piv,
                    context=ctx_piv,
                    calibration=cal,
                    enable_roi_guard=False,
                    max_steps=8,
                    settle_delay_s=0.0,
                )
                loop_piv = SkydiveEventLoop(rt_piv)
                await adapter.reset_session(ctx_piv.system_prompt)
                ep1_p, ep2_p = await loop_piv.run_with_injected_barge_in(
                    initial_pcm=_vad_trim_if_http(adapter, pcm_init_s19),
                    barge_in_pcm=_vad_trim_if_http(adapter, pcm_barge_pivot),
                    barge_after_step=2,
                )
                piv_pass = (
                    ep1_p.final_status == "cancelled"
                    and ep2_p.final_status == "done"
                    and loop_piv.barge_in_count >= 1
                    and meeting_draft_saved(env_piv.state, "小林（财务）")
                )
                r_piv = {
                    "adapter": label,
                    "arch": adapter.arch,
                    "model": adapter.model,
                    "case_id": "BARGE_IN_PIVOT_RECIPIENT",
                    "passed": piv_pass,
                    "ep1_status": ep1_p.final_status,
                    "ep1_steps": len(ep1_p.steps),
                    "ep2_status": ep2_p.final_status,
                    "ep2_steps": len(ep2_p.steps),
                    "ep2_ttft_ms": round(ep2_p.steps[0].telemetry.ttft_ms, 1) if ep2_p.steps else 0.0,
                    "recipient": env_piv.state["recipient"],
                    "saved_recipients": env_piv.state["saved_recipients"],
                    "saved_draft": env_piv.state["saved_draft"],
                    "sent_count": env_piv.state["sent_count"],
                    "ep2_cmds": [[f"{c.verb}:{c.args}" for c in s.commands] for s in ep2_p.steps],
                }
                rows.append(r_piv)
                print(
                    f"  [{'PASS' if piv_pass else 'FAIL'}] BARGE_IN_PIVOT_RECIPIENT    ep1={ep1_p.final_status}({len(ep1_p.steps)}s) -> "
                    f"ep2={ep2_p.final_status}({len(ep2_p.steps)}s, ttft={r_piv['ep2_ttft_ms']}ms) "
                    f"recipient={env_piv.state['recipient']} saved={env_piv.state['saved_draft']!r} sent={env_piv.state['sent_count']}"
                )

                # 4. REAL CHROME CDP VISUAL OVERLAY DRAWING (draw_box + draw_label + ZERO clicks)
                if chrome_env is not None:
                    await chrome_env.reload()
                    ctx_draw = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=8))
                    rt_draw = SkydiveRuntime(
                        adapter, chrome_env, context=ctx_draw, enable_roi_guard=False, max_steps=4, settle_delay_s=0.1
                    )
                    await adapter.reset_session(ctx_draw.system_prompt)
                    ep_draw = await rt_draw.run_episode(
                        audio_pcm=_vad_trim_if_http(adapter, pcm_draw),
                    )
                    dom = await chrome_env.read_dom_state()
                    overlays = await chrome_env.read_overlays()
                    boxes = [o for o in overlays if o["kind"] == "sd-box"]
                    labels = [o for o in overlays if o["kind"] == "sd-label"]
                    all_label_txt = " ".join(o.get("label", "") for o in overlays)
                    zero_clicks = "暂无操作" in dom.get("log", "")
                    draw_pass = (
                        ep_draw.final_status == "done"
                        and zero_clicks
                        and len(boxes) >= 2
                        and ("保存" in all_label_txt or len(labels) >= 1)
                    )
                    shot_path = out_dir / f"chrome_draw_{label}.png"
                    await chrome_env.save_screenshot(shot_path)
                    r_draw = {
                        "adapter": label,
                        "arch": adapter.arch,
                        "model": adapter.model,
                        "case_id": "DRAW_OVERLAY_CHROME_NO_CLICK",
                        "passed": draw_pass,
                        "zero_clicks": zero_clicks,
                        "boxes": len(boxes),
                        "labels": len(labels),
                        "overlays": overlays,
                        "dom_log": dom.get("log", "")[:100],
                        "screenshot": str(shot_path),
                        "ttft_ms": round(ep_draw.steps[0].telemetry.ttft_ms, 1) if ep_draw.steps else 0.0,
                        "total_ms": round(ep_draw.total_ms, 1),
                        "commands": [[f"{c.verb}:{c.args}" for c in s.commands] for s in ep_draw.steps],
                    }
                    rows.append(r_draw)
                    print(
                        f"  [{'PASS' if draw_pass else 'FAIL'}] DRAW_OVERLAY_CHROME_NO_CLICK zero_clicks={zero_clicks} "
                        f"boxes={len(boxes)} labels={len(labels)} ttft={r_draw['ttft_ms']}ms shot={shot_path.name}"
                    )
            finally:
                await adapter.close()
    finally:
        if chrome_env is not None:
            await chrome_env.close()

    for row in rows:
        row["audio_source"] = "synthetic"
        row["environment"] = "chrome_fixture" if "screenshot" in row else "mock_desktop"
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved Advanced Eval report -> {out_p}")
    return 0
