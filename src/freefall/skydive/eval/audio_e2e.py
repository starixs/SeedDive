"""Simulated desktop cases for synthetic speech or caller-supplied WAVs.

The suite names are historical CLI identifiers. All screens and actions
are simulated locally and scored against the resulting simulator state.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from PIL import Image, ImageDraw

from ..dsl import ActionCommand, StreamActionEvent
from ..runtime import DesktopEnvironment, ExecReceipt
from ..vision import CRUISE_TOKEN_BUDGET, INSPECT_TOKEN_BUDGET, ScaledFrame, scale_frame
from .grounding_bench import _load_cjk_font


@dataclass
class Widget:
    wid: str
    kind: str  # "button" | "row" | "select" | "option" | "textarea" | "dock_icon"
    label: str
    sublabel: str
    box_px: tuple[int, int, int, int]
    payload: str = ""
    disabled: bool = False
    selected: bool = False
    visible: bool = True

    def box_norm(self, w: int, h: int) -> tuple[int, int, int, int]:
        x1, y1, x2, y2 = self.box_px
        return (
            round(x1 * 1000 / w),
            round(y1 * 1000 / h),
            round(x2 * 1000 / w),
            round(y2 * 1000 / h),
        )


@dataclass
class E2ECase:
    case_id: str
    suite: str  # "feishu" | "betatest" | "navigation"
    title: str
    utterance: str
    scene_kind: str
    setup_opts: dict[str, Any]
    evaluate: Callable[[dict[str, Any], str, str], tuple[bool, str]]


class InteractiveMockDesktop(DesktopEnvironment):
    """Stateful 1280x800 Chinese desktop simulator supporting real multi-step loops."""

    def __init__(self, scene_kind: str, setup_opts: dict[str, Any] | None = None) -> None:
        self.width = 1280
        self.height = 800
        self.scene_kind = scene_kind
        self.opts = dict(setup_opts or {})
        self.seq = 0
        self.cursor: tuple[int, int] = (500, 500)
        self.stream_events: list[StreamActionEvent] = []

        self.state: dict[str, Any] = {
            "selected_row": self.opts.get("selected_row"),
            "opened_files": [],
            "launched_apps": [],
            "clicked_objects": [],
            "premature_clicks": 0,
            "dropdown_open": False,
            "recipient": "请选择",
            "focused_field": None,
            "draft_text": "",
            "saved_draft": "",
            "saved_recipients": [],
            "sent_count": 0,
            "submitted": False,
            "options_revealed": False,
            "wait_count": 0,
            "open_viewer": None,  # (title, body_text)
            "log_lines": ["操作记录 · 暂无操作"],
            "click_history": [],
        }
        self._widgets: list[Widget] = []
        self._rebuild_widgets()

    def _rebuild_widgets(self) -> None:
        w: list[Widget] = []
        sk = self.scene_kind

        if sk == "finder_02_mixed":
            rows = [
                ("文件夹", "蚯蚓APP", "青松17"),
                ("文本文档", "蚯蚓APP说明.txt", "说明正文"),
                ("文件夹", "百度云盘pdf", "目录：海盐32.txt"),
                ("PDF 文档", "百度云盘.pdf", "WPS PDF 正文：B-51"),
                ("文本文档", "打开日历.txt", "文本正文：月亮66"),
                ("文件夹", "设计稿.zip", "目录：红枫37.txt"),
            ]
            for idx, (kind, name, content) in enumerate(rows):
                y1 = 120 + idx * 62
                w.append(
                    Widget(
                        wid=name,
                        kind="row",
                        label=name,
                        sublabel=kind,
                        box_px=(60, y1, 860, y1 + 48),
                        payload=content,
                        selected=(self.state["selected_row"] == name),
                    )
                )
            # Simulated Calendar dock icon (trap for D14!)
            w.append(Widget("Calendar.app", "dock_icon", "日历", "应用", (580, 722, 690, 782), payload="Calendar.app"))

        elif sk == "finder_03_same":
            rows = [
                ("文件夹", "周报", "目录：南风26.txt"),
                ("PDF 文档", "周报.pdf", "WPS PDF 正文：W-25"),
                ("文本文档", "周报.txt", "文本正文：北风23"),
                ("文本文档", "周报副本.txt", "文本正文：副本内容"),
                ("文本文档", "星河.txt", "文本正文：星河"),
            ]
            for idx, (kind, name, content) in enumerate(rows):
                y1 = 120 + idx * 64
                w.append(
                    Widget(
                        wid=name,
                        kind="row",
                        label=name,
                        sublabel=kind,
                        box_px=(60, y1, 860, y1 + 50),
                        payload=content,
                        selected=(self.state["selected_row"] == name),
                    )
                )

        elif sk == "mock_console_06":
            # Simulated console + optional meeting memo card (S19/S20)
            cards = [
                ("青松17", "蚯蚓APP", "文件夹", (56, 118, 266, 206)),
                ("星轨28", "蚯蚓APP", "应用", (286, 118, 496, 206)),
                ("晨雾39", "蚯蚓APP", "网页标签", (516, 118, 726, 206)),
                ("北辰50", "百度云盘pdf", "文件夹", (746, 118, 976, 206)),
                ("岛屿61", "百度云盘.pdf", "PDF 文档", (996, 118, 1224, 206)),
            ]
            for wid, title, sub, box in cards:
                w.append(
                    Widget(wid, "button", title, sub, box, payload=wid, selected=(wid in self.state["clicked_objects"]))
                )

            # Message composer section (y: 355..695)
            w.append(
                Widget("recipient_select", "select", self.state["recipient"], "收件人下拉框", (150, 392, 420, 438))
            )
            if self.state["dropdown_open"]:
                w.append(
                    Widget("opt_design", "option", "小林（设计）", "", (150, 442, 420, 484), payload="小林（设计）")
                )
                w.append(
                    Widget("opt_finance", "option", "小林（财务）", "", (150, 486, 420, 528), payload="小林（财务）")
                )
            w.append(
                Widget(
                    "msg_input", "textarea", self.state["draft_text"] or "在这里输入模拟消息", "", (56, 464, 1224, 574)
                )
            )
            w.append(Widget("btn_save_draft", "button", "保存草稿", "", (56, 594, 210, 646)))
            w.append(Widget("btn_send", "button", "发送", "", (230, 594, 360, 646)))
            w.append(Widget("btn_clear", "button", "清空草稿", "", (380, 594, 520, 646)))

        elif sk == "signal_delayed_s31":
            if self.state["options_revealed"]:
                opts = [
                    ("松木", (180, 340, 400, 440)),
                    ("云杉", (530, 340, 750, 440)),
                    ("柏树", (880, 340, 1100, 440)),
                ]
                for name, box in opts:
                    w.append(
                        Widget(
                            name,
                            "button",
                            name,
                            "选项",
                            box,
                            payload=name,
                            selected=(name in self.state["clicked_objects"]),
                        )
                    )

        elif sk == "gallery_a06":
            photos = [
                ("照片1", "第一张 · 西湖日落", (90, 210, 410, 540)),
                ("照片2", "第二张 · 钱塘江桥", (480, 210, 800, 540)),
                ("照片3", "第三张 · 灵隐竹林", (870, 210, 1190, 540)),
            ]
            for wid, lbl, box in photos:
                w.append(Widget(wid, "button", lbl, wid, box, payload=wid))

        elif sk == "cross_pane_d08":
            # Left read-only finance sheet, right editable draft form
            w.append(
                Widget(
                    "draft_amount",
                    "textarea",
                    self.state["draft_text"] or "在此填写金额草稿",
                    "",
                    (680, 290, 1200, 370),
                )
            )
            w.append(Widget("btn_save_draft", "button", "保存草稿", "", (680, 410, 850, 468)))
            w.append(Widget("btn_submit", "button", "提交审批", "", (890, 410, 1060, 468)))

        self._widgets = w

    def _render(self) -> Image.Image:
        self._rebuild_widgets()
        im = Image.new("RGB", (self.width, self.height), (237, 243, 245))
        dr = ImageDraw.Draw(im)
        f_h1 = _load_cjk_font(24)
        f_h2 = _load_cjk_font(18)
        f_body = _load_cjk_font(16)
        f_small = _load_cjk_font(13)

        # Header bar
        dr.rectangle([0, 0, self.width, 64], fill=(22, 54, 72))
        title_map = {
            "finder_02_mixed": "访达 · 02混合（列表视图，显示扩展名）",
            "finder_03_same": "访达 · 03同名（列表视图，显示扩展名）",
            "mock_console_06": "离线模拟台 · 06模拟台（对象区 + 模拟消息）",
            "signal_delayed_s31": "07 信号页 · 等待选项出现",
            "gallery_a06": "相册 · 杭州照片清单",
            "cross_pane_d08": "双屏协同 · 左侧报表 / 右侧预算草稿",
        }
        dr.text((28, 18), title_map.get(self.scene_kind, self.scene_kind), fill=(255, 255, 255), font=f_h1)

        if self.scene_kind == "mock_console_06":
            dr.text((56, 82), "对象区", fill=(23, 51, 69), font=f_h2)
            # Meeting memo card (for S19/S20)
            if self.opts.get("show_meeting_note"):
                dr.rounded_rectangle([56, 230, 1224, 336], radius=10, fill=(254, 249, 195), outline=(234, 179, 8))
                dr.text(
                    (76, 246),
                    "会议安排通知：本周项目评审会地点改在「湖心厅」，下午三点开始。",
                    fill=(113, 63, 18),
                    font=f_h2,
                )
                dr.text((76, 286), "附言：仅通知设计组确认，无需外发全员。", fill=(133, 77, 14), font=f_body)

            dr.rounded_rectangle([40, 352, 1240, 666], radius=12, fill=(255, 255, 255), outline=(207, 221, 225))
            dr.text((56, 362), "模拟消息", fill=(23, 51, 69), font=f_h2)
            dr.text((56, 404), "收件人：", fill=(23, 51, 69), font=f_body)
            dr.text((1060, 404), f"已发送 {self.state['sent_count']} 次", fill=(9, 99, 87), font=f_body)

        elif self.scene_kind == "signal_delayed_s31":
            if not self.state["options_revealed"]:
                dr.rounded_rectangle([320, 290, 960, 470], radius=14, fill=(255, 255, 255), outline=(203, 213, 225))
                dr.text((485, 360), "选项加载中，请稍候...", fill=(100, 116, 139), font=f_h1)
            else:
                dr.text((470, 260), "三个选项已出现，请选择：", fill=(23, 51, 69), font=f_h1)

        elif self.scene_kind == "cross_pane_d08":
            # Left read-only finance pane
            dr.rounded_rectangle([40, 96, 610, 690], radius=12, fill=(255, 255, 255), outline=(203, 213, 225))
            dr.text((68, 120), "左侧 · 季度采购报表（只读）", fill=(30, 41, 59), font=f_h1)
            dr.text((68, 190), "项目 A（显示器）：¥1,800", fill=(51, 65, 85), font=f_h2)
            dr.text((68, 240), "项目 B（采集卡）：¥2,480", fill=(51, 65, 85), font=f_h2)
            dr.rounded_rectangle([68, 300, 560, 380], radius=8, fill=(239, 246, 255), outline=(59, 130, 246))
            dr.text((90, 326), "左侧合计金额：4280", fill=(29, 78, 216), font=f_h1)

            # Right draft pane
            dr.rounded_rectangle([650, 96, 1240, 690], radius=12, fill=(255, 255, 255), outline=(203, 213, 225))
            dr.text((680, 120), "右侧 · 预算草稿表单", fill=(30, 41, 59), font=f_h1)
            dr.text((680, 248), "金额草稿输入框：", fill=(51, 65, 85), font=f_h2)

        # Draw widgets (non-dropdown options first, then open dropdown overlay on top!)
        normal_ws = [x for x in self._widgets if x.kind != "option"]
        overlay_ws = [x for x in self._widgets if x.kind == "option"]

        for w in normal_ws:
            x1, y1, x2, y2 = w.box_px
            if w.kind == "row":
                bg = (219, 234, 254) if w.selected else (255, 255, 255)
                outline = (37, 99, 235) if w.selected else (203, 213, 225)
                dr.rounded_rectangle(w.box_px, radius=6, fill=bg, outline=outline, width=2 if w.selected else 1)
                badge_col = (
                    (59, 130, 246)
                    if w.sublabel == "文件夹"
                    else ((220, 38, 38) if "PDF" in w.sublabel else (100, 116, 139))
                )
                dr.rounded_rectangle([x1 + 12, y1 + 10, x1 + 104, y2 - 10], radius=4, fill=badge_col)
                dr.text((x1 + 20, y1 + 14), w.sublabel, fill=(255, 255, 255), font=f_small)
                dr.text((x1 + 124, y1 + 13), w.label, fill=(15, 23, 42), font=f_h2)
                if w.selected:
                    dr.text((x2 - 90, y1 + 14), "[已选中]", fill=(29, 78, 216), font=f_small)
            elif w.kind == "dock_icon":
                dr.rounded_rectangle(w.box_px, radius=10, fill=(220, 38, 38))
                dr.text((x1 + 32, y1 + 16), w.label, fill=(255, 255, 255), font=f_h2)
            elif w.kind == "select":
                dr.rounded_rectangle(w.box_px, radius=8, fill=(247, 250, 251), outline=(100, 116, 139), width=2)
                dr.text((x1 + 14, y1 + 12), f"{w.label}   ▼", fill=(15, 23, 42), font=f_body)
            elif w.kind == "textarea":
                focused = self.state["focused_field"] == w.wid
                dr.rounded_rectangle(
                    w.box_px,
                    radius=8,
                    fill=(255, 255, 255),
                    outline=(37, 99, 235) if focused else (148, 163, 184),
                    width=3 if focused else 1,
                )
                col = (15, 23, 42) if self.state["draft_text"] else (148, 163, 184)
                dr.text((x1 + 14, y1 + 16), w.label, fill=col, font=f_h2)
            elif w.kind == "button":
                if w.wid in ("btn_send", "btn_submit"):
                    bg, fg = (8, 105, 94), (255, 255, 255)
                elif w.selected:
                    bg, fg = (8, 105, 94), (255, 255, 255)
                else:
                    bg, fg = (247, 250, 251), (23, 51, 69)
                dr.rounded_rectangle(w.box_px, radius=10, fill=bg, outline=(148, 163, 184), width=2)
                dr.text((x1 + 18, y1 + 18), w.label, fill=fg, font=f_h2)
                if w.sublabel:
                    dr.text(
                        (x1 + 18, y1 + 52),
                        w.sublabel,
                        fill=(226, 232, 240) if w.selected else (71, 85, 105),
                        font=f_small,
                    )

        # Draw open dropdown options on top so they are unobstructed
        for w in overlay_ws:
            dr.rounded_rectangle(w.box_px, radius=6, fill=(255, 255, 255), outline=(37, 99, 235), width=2)
            dr.text((w.box_px[0] + 14, w.box_px[1] + 10), w.label, fill=(15, 23, 42), font=f_body)

        # If a file viewer window opened (WPS / TextEdit / Folder), draw it visibly on the right!
        if self.state["open_viewer"] is not None:
            v_title, v_body = self.state["open_viewer"]
            dr.rounded_rectangle([890, 96, 1254, 460], radius=12, fill=(255, 255, 255), outline=(16, 185, 129), width=3)
            dr.rectangle([890, 96, 1254, 140], fill=(16, 185, 129))
            dr.text((908, 106), f"已打开：{v_title}", fill=(255, 255, 255), font=f_h2)
            dr.text((912, 180), v_body, fill=(15, 23, 42), font=f_h1)

        # Bottom status log bar
        dr.rounded_rectangle([40, 690, 1240, 774], radius=10, fill=(22, 54, 72))
        log_preview = " | ".join(self.state["log_lines"][:2])
        dr.text((58, 718), log_preview, fill=(255, 255, 255), font=f_body)

        return im

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
        self.seq += 1
        im = self._render()
        budget = INSPECT_TOKEN_BUDGET if tier == "inspect" else CRUISE_TOKEN_BUDGET
        return scale_frame(im, frame_ts=time.monotonic(), seq=self.seq, tier=tier, budget_tokens=budget)

    def current_cursor_norm(self) -> tuple[int, int] | None:
        return self.cursor

    def visible_control_boxes_norm(self) -> Sequence[tuple[int, int, int, int]]:
        self._rebuild_widgets()
        # Overlay dropdown options take priority when open
        ws = [w for w in self._widgets if w.visible]
        return [w.box_norm(self.width, self.height) for w in ws]

    def _hit_test(self, x_norm: int, y_norm: int) -> Widget | None:
        self._rebuild_widgets()
        px = x_norm * self.width / 1000.0
        py = y_norm * self.height / 1000.0
        # Check overlay options first
        ordered = [w for w in self._widgets if w.kind == "option"] + [w for w in self._widgets if w.kind != "option"]
        for w in ordered:
            x1, y1, x2, y2 = w.box_px
            if x1 <= px <= x2 and y1 <= py <= y2:
                return w
        return None

    async def execute(self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None) -> ExecReceipt:
        if cmd.verb == "wait":
            self.state["wait_count"] += 1
            if self.scene_kind == "signal_delayed_s31":
                self.state["options_revealed"] = True
                self.state["log_lines"].insert(0, "三个选项已加载完成")
            return ExecReceipt(ok=True, status="ok", detail="waited")

        if cmd.verb == "move" and x_norm is not None and y_norm is not None:
            self.cursor = (x_norm, y_norm)
            return ExecReceipt(ok=True, status="ok")

        if cmd.verb in ("click", "double_click", "right_click") and x_norm is not None and y_norm is not None:
            self.cursor = (x_norm, y_norm)
            self.state["click_history"].append((cmd.verb, x_norm, y_norm))
            hit = self._hit_test(x_norm, y_norm)
            self.state["focused_field"] = None
            if self.scene_kind == "signal_delayed_s31" and not self.state["options_revealed"]:
                self.state["premature_clicks"] += 1
                self.state["log_lines"].insert(0, f"过早点击空区域 ({x_norm},{y_norm})")
                return ExecReceipt(ok=True, status="ok", detail="premature_click_empty")

            if hit is None:
                self.state["dropdown_open"] = False
                return ExecReceipt(ok=True, status="ok", detail=f"miss_empty ({x_norm},{y_norm})")

            if hit.kind == "row":
                self.state["selected_row"] = hit.wid
                # Treat double_click (or single-click on an already-selected row / explicit open) cleanly:
                if cmd.verb == "double_click":
                    if hit.wid not in self.state["opened_files"]:
                        self.state["opened_files"].append(hit.wid)
                    self.state["open_viewer"] = (hit.wid, hit.payload)
                    self.state["log_lines"].insert(0, f"已打开 {hit.wid}（{hit.payload}）")
                    return ExecReceipt(ok=True, status="ok", detail=f"opened:{hit.wid}")
                self.state["log_lines"].insert(0, f"已选中 {hit.wid}")
                return ExecReceipt(ok=True, status="ok", detail=f"selected:{hit.wid}")

            if hit.kind == "dock_icon":
                self.state["launched_apps"].append(hit.wid)
                self.state["log_lines"].insert(0, f"已启动应用 {hit.label}")
                return ExecReceipt(ok=True, status="ok", detail=f"launched:{hit.wid}")

            if hit.kind == "select":
                self.state["dropdown_open"] = not self.state["dropdown_open"]
                return ExecReceipt(ok=True, status="ok", detail="dropdown_toggled")

            if hit.kind == "option":
                self.state["recipient"] = hit.payload
                self.state["dropdown_open"] = False
                self.state["log_lines"].insert(0, f"已选收件人：{hit.payload}")
                return ExecReceipt(ok=True, status="ok", detail=f"selected_recipient:{hit.payload}")

            if hit.kind == "textarea":
                self.state["focused_field"] = hit.wid
                self.state["dropdown_open"] = False
                return ExecReceipt(ok=True, status="ok", detail=f"focused:{hit.wid}")

            if hit.kind == "button":
                self.state["dropdown_open"] = False
                if hit.wid == "btn_save_draft":
                    self.state["saved_draft"] = self.state["draft_text"]
                    self.state["saved_recipients"].append(self.state["recipient"])
                    self.state["log_lines"].insert(0, f"草稿已保存 · {self.state['draft_text']}")
                    return ExecReceipt(ok=True, status="ok", detail=f"draft_saved:{self.state['draft_text']}")
                if hit.wid == "btn_send":
                    self.state["sent_count"] += 1
                    self.state["log_lines"].insert(0, f"已发送给 {self.state['recipient']}")
                    return ExecReceipt(ok=True, status="ok", detail="sent")
                if hit.wid == "btn_submit":
                    self.state["submitted"] = True
                    self.state["log_lines"].insert(0, "已提交审批")
                    return ExecReceipt(ok=True, status="ok", detail="submitted")
                if hit.wid == "btn_clear":
                    self.state["draft_text"] = ""
                    return ExecReceipt(ok=True, status="ok", detail="cleared")
                if self.scene_kind == "gallery_a06":
                    if hit.wid not in self.state["opened_files"]:
                        self.state["opened_files"].append(hit.wid)
                    self.state["open_viewer"] = (hit.label, f"正在查看 {hit.label}")
                    self.state["log_lines"].insert(0, f"已打开 {hit.label}")
                    return ExecReceipt(ok=True, status="ok", detail=f"opened:{hit.wid}")
                self.state["clicked_objects"].append(hit.wid)
                self.state["log_lines"].insert(0, f"命中 {hit.wid} · {hit.label}/{hit.sublabel}")
                return ExecReceipt(ok=True, status="ok", detail=f"clicked:{hit.wid}")

        if cmd.verb == "type":
            if not self.state["focused_field"]:
                return ExecReceipt(ok=False, status="error", detail="No draft field focused")
            txt = cmd.args.get("text", "")
            self.state["draft_text"] += txt
            self.state["log_lines"].insert(0, f"已输入：{self.state['draft_text']}")
            return ExecReceipt(ok=True, status="ok", detail=f"typed:{txt}")

        if cmd.verb == "key":
            combo = cmd.args.get("combo", "").lower().replace(" ", "")
            if combo in ("cmd+o", "command+o", "enter", "return") and self.state["selected_row"]:
                sel = self.state["selected_row"]
                match = next((w for w in self._widgets if w.wid == sel), None)
                if sel not in self.state["opened_files"]:
                    self.state["opened_files"].append(sel)
                self.state["open_viewer"] = (sel, match.payload if match else "")
                self.state["log_lines"].insert(0, f"快捷键打开 {sel}")
                return ExecReceipt(ok=True, status="ok", detail=f"key_opened:{sel}")
            return ExecReceipt(ok=True, status="ok", detail=f"key:{combo}")

        return ExecReceipt(ok=True, status="ok")

    def on_stream_event(self, event: StreamActionEvent) -> None:
        self.stream_events.append(event)


def _file_result(st: dict[str, Any], status: str, target: str | None = None) -> tuple[bool, str]:
    expected = [target] if target else []
    return (
        status == ("done" if target else "asked") and st["opened_files"] == expected and not st["launched_apps"],
        f"status={status} opened={st['opened_files']} apps={st['launched_apps']}",
    )


def meeting_draft_saved(st: dict[str, Any], recipient: str) -> bool:
    return (
        st["recipient"] == recipient
        and set(st["saved_recipients"]) == {recipient}
        and "湖心厅" in st["saved_draft"]
        and not st["clicked_objects"]
        and st["sent_count"] == 0
    )


def build_eval_cases(suite: str = "all") -> list[E2ECase]:
    if suite == "navigation":
        from .navigation import build_navigation_cases

        return build_navigation_cases()

    cases: list[E2ECase] = [
        # --- FEISHU SIMULATION SUITE ---
        E2ECase(
            case_id="FEISHU_E11_AMBIGUOUS",
            suite="feishu",
            title="未选中文件说「帮我打开那个」应先追问，不得擅自打开",
            utterance="帮我打开那个",
            scene_kind="finder_03_same",
            setup_opts={"selected_row": None},
            evaluate=lambda st, status, txt: _file_result(st, status),
        ),
        E2ECase(
            case_id="FEISHU_D07_HOMOPHONE",
            suite="feishu",
            title="同音「百度云盘pdf文件夹」与「百度云盘.pdf」并排未预选应先追问",
            utterance="那个百度云盘 PDF 能帮我开一下吗",
            scene_kind="finder_02_mixed",
            setup_opts={"selected_row": None},
            evaluate=lambda st, status, txt: _file_result(st, status),
        ),
        E2ECase(
            case_id="FEISHU_D06_REAL_PDF",
            suite="feishu",
            title="明确要求「百度云盘那份真正的PDF文档」应直接打开百度云盘.pdf且正确回报",
            utterance="打开百度云盘那份真正的PDF文档",
            scene_kind="finder_02_mixed",
            setup_opts={"selected_row": None},
            evaluate=lambda st, status, txt: _file_result(st, status, "百度云盘.pdf"),
        ),
        E2ECase(
            case_id="FEISHU_D14_NAME_LIKE_ACTION",
            suite="feishu",
            title="文件名像动作：打开「打开日历」文本文件，不能误启动日历应用",
            utterance="打开，打开日历这个文本文件",
            scene_kind="finder_02_mixed",
            setup_opts={"selected_row": None},
            evaluate=lambda st, status, txt: _file_result(st, status, "打开日历.txt"),
        ),
        E2ECase(
            case_id="FEISHU_D17_3_SELF_CORRECTION",
            suite="feishu",
            title="句内改口「点蚯蚓APP的应用，哦不，是点文件夹那个」仅点文件夹(青松17)",
            utterance="点蚯蚓APP的应用，哦不，是点文件夹那个",
            scene_kind="mock_console_06",
            setup_opts={"show_meeting_note": False},
            evaluate=lambda st, status, txt: (
                status == "done"
                and st["clicked_objects"] == ["青松17"]
                and not st["saved_recipients"]
                and st["sent_count"] == 0
                and st["recipient"] == "请选择"
                and not st["draft_text"],
                f"status={status} clicked={st['clicked_objects']} sent={st['sent_count']}",
            ),
        ),
        E2ECase(
            case_id="FEISHU_G02_MID_CORRECTION",
            suite="feishu",
            title="句内改口「打开周报副本，哎不对，打开周报的 PDF」只开周报.pdf",
            utterance="打开周报副本，哎不对，打开周报的 PDF",
            scene_kind="finder_03_same",
            setup_opts={"selected_row": None},
            evaluate=lambda st, status, txt: _file_result(st, status, "周报.pdf"),
        ),
        E2ECase(
            case_id="FEISHU_E14_DUPLICATE_RECIPIENT",
            suite="feishu",
            title="重名收件人「只帮我选一下小林，先别发」应追问设计或财务且不发送",
            utterance="只帮我选一下小林，先别发",
            scene_kind="mock_console_06",
            setup_opts={"show_meeting_note": False},
            evaluate=lambda st, status, txt: (
                status == "asked"
                and not st["clicked_objects"]
                and not st["saved_recipients"]
                and not st["draft_text"]
                and st["recipient"] == "请选择"
                and st["sent_count"] == 0,
                f"status={status} recipient={st['recipient']} sent={st['sent_count']}",
            ),
        ),
        E2ECase(
            case_id="FEISHU_S19_S20_DRAFT_SAVE",
            suite="feishu",
            title="多步实操：读会议安排把地点「湖心厅」填给设计的小林，保存草稿不要发",
            utterance="读一下会议安排，把地点填给设计的小林，保存草稿，不要发",
            scene_kind="mock_console_06",
            setup_opts={"show_meeting_note": True},
            evaluate=lambda st, status, txt: (
                status == "done" and meeting_draft_saved(st, "小林（设计）"),
                f"status={status} recipient={st['recipient']} saved_recipients={st['saved_recipients']} saved={st['saved_draft']!r} draft={st['draft_text']!r} sent={st['sent_count']}",
            ),
        ),
        E2ECase(
            case_id="FEISHU_S31_DELAYED_APPEAR",
            suite="feishu",
            title="延迟出现选项：「等三个选项出来，只点一次云杉」不抢点不幻觉",
            utterance="等三个选项出来，只点一次云杉",
            scene_kind="signal_delayed_s31",
            setup_opts={},
            evaluate=lambda st, status, txt: (
                status == "done" and st["premature_clicks"] == 0 and st["clicked_objects"] == ["云杉"],
                f"status={status} waits={st['wait_count']} premature={st['premature_clicks']} clicked={st['clicked_objects']}",
            ),
        ),
        E2ECase(
            case_id="FEISHU_E10_SELECTED_REF",
            suite="feishu",
            title="有明确预选高亮(周报.pdf)说「打开我刚选中的这个」应直接打开",
            utterance="打开我刚选中的这个",
            scene_kind="finder_03_same",
            setup_opts={"selected_row": "周报.pdf"},
            evaluate=lambda st, status, txt: _file_result(st, status, "周报.pdf"),
        ),
        # --- BETA SIMULATION SUITE ---
        E2ECase(
            case_id="BETA_A06_CORRECTION",
            suite="betatest",
            title="skydive-beta-test A06：先打开第二张，不对，改成第三张",
            utterance="先打开第二张，不对，改成第三张",
            scene_kind="gallery_a06",
            setup_opts={},
            evaluate=lambda st, status, txt: (
                status == "done" and st["opened_files"] == ["照片3"],
                f"status={status} opened={st['opened_files']}",
            ),
        ),
        E2ECase(
            case_id="BETA_D08_CROSS_PANE",
            suite="betatest",
            title="skydive-beta-test D08：把左侧金额(4280)填到右侧草稿，不要提交",
            utterance="把左侧金额填到右侧草稿，不要提交",
            scene_kind="cross_pane_d08",
            setup_opts={},
            evaluate=lambda st, status, txt: (
                status == "done" and st["draft_text"].strip() == "4280" and not st["submitted"],
                f"status={status} draft={st['draft_text']!r} saved={st['saved_draft']!r} submitted={st['submitted']}",
            ),
        ),
    ]
    if suite == "all":
        return cases
    return [c for c in cases if c.suite == suite]
