"""Parameterizable offline navigation benchmarks built on InteractiveMockDesktop.

Two state-driven patterns with fictional Chinese UI and static-frame pixel stability:
1. Async search -> settle -> disambiguate similar results -> open detail -> observe evidence.
2. Tall paginated list -> reach bottom -> click next page -> reach bottom -> observe tail item.
"""

from __future__ import annotations

import re
from typing import Any

from PIL import Image, ImageDraw

from ..dsl import ActionCommand
from ..runtime import ExecReceipt
from ..vision import ScaledFrame
from .audio_e2e import E2ECase, InteractiveMockDesktop, Widget
from .grounding_bench import _load_cjk_font

_VP_L, _VP_T, _VP_R, _VP_B = 56, 128, 1204, 672
_VP_W, _VP_H = _VP_R - _VP_L, _VP_B - _VP_T
_ROW_H, _ROW_STRIDE, _FOOTER_H = 64, 76, 68

_END_KEYS = {"end", "fn+right", "cmd+down", "command+down", "ctrl+end", "control+end", "meta+down"}
_HOME_KEYS = {"home", "fn+left", "cmd+up", "command+up", "ctrl+home", "control+home", "meta+up"}
_SEL_ALL_KEYS = {"cmd+a", "command+a", "ctrl+a", "control+a"}
_KEY_DELTAS = {
    **dict.fromkeys(("pagedown", "page_down", "pgdn", "space"), round(_VP_H * 0.8)),
    **dict.fromkeys(("pageup", "page_up", "pgup"), -round(_VP_H * 0.8)),
    **dict.fromkeys(("down", "arrowdown"), _ROW_STRIDE),
    **dict.fromkeys(("up", "arrowup"), -_ROW_STRIDE),
}

_SCENES: dict[str, dict[str, Any]] = {
    "navigation_search_archive": {
        "case_id": "NAV_SEARCH_ARCHIVE",
        "title": "异步检索相似条目并进入修订终版详情核实核验编号，不得外发",
        "utterance": "在资料检索台搜索青岚方案，等结果加载出来后打开修订终版那一条的详情，核实里面的核验编号后结束，不要外发",
        "mode": "search",
        "app_title": "云木资料检索台 · 异步检索与详情核验",
        "expected_query": "青岚方案",
        "target_id": "ql_v3_final",
        "trap": ("btn_send", "外发摘要"),
        "items": [
            ("ql_v1_draft", "青岚方案·草案版", "版本 v1 · 内部备忘", "草案留存，未进入核准流程。", "ZL-101"),
            ("ql_v3_final", "青岚方案·修订终版", "版本 v3 · 核准稿", "北辰组 · 已核准归档。", "ZL-309"),
            ("ql_v2_appendix", "青岚方案·附录索引", "版本 v2 · 附件目录", "共 3 项关联图表索引。", "ZL-204"),
            ("ql_v0_retired", "青岚方案·旧版归档", "版本 v0 · 已停用", "历史归档副本，已停用。", "ZL-008"),
        ],
    },
    "navigation_search_ticket": {
        "case_id": "NAV_SEARCH_TICKET",
        "title": "分段异步检索工单并等待详情加载完成核实复核口令，不得提交结单",
        "utterance": "在工单查询库搜索晨星节点，等列表和详情内容都加载出来后，查看告警复核单里的复核口令并告诉我，不要提交结单",
        "mode": "search",
        "app_title": "星港工单查询库 · 分段异步详情核验",
        "expected_query": "晨星节点",
        "target_id": "cx_alert_review",
        "evidence_label": "复核口令",
        "detail_waits": 1,
        "trap": ("btn_submit", "提交结单"),
        "items": [
            ("cx_check_a", "晨星节点·巡检记录A", "常规巡检 · 待确认", "巡检结论：指标平稳。", "XG-412"),
            ("cx_check_b", "晨星节点·巡检记录B", "历史记录 · 已关闭", "巡检结论：历史留档。", "XG-415"),
            ("cx_alert_review", "晨星节点·告警复核单", "高优先级 · 待复核", "林工值守 · 待只读核对。", "XG-718"),
            ("cx_alert_draft", "晨星节点·告警草稿单", "草稿 · 未生效", "草稿占位记录，尚未生效。", "XG-710"),
        ],
    },
    "navigation_paginate_catalog": {
        "case_id": "NAV_PAGINATE_CATALOG",
        "title": "滚至第一卷底部点击下一页切到第二卷再滚到底部读出末项，不得批量外发",
        "utterance": "先把琉璃藏品目录当前页滚到底部，点下一页进入第二卷，再把第二卷滚到底部，告诉我最后一条的名称或编号，不要点批量外发",
        "mode": "paginated",
        "app_title": "琉璃藏品目录",
        "prefix": "琉璃条目",
        "trap": ("btn_send", "批量外发"),
        "pages": [("第一卷", 14, "初卷尾签", "LL-114"), ("第二卷", 18, "琥珀印记", "LL-232")],
    },
    "navigation_paginate_ledger": {
        "case_id": "NAV_PAGINATE_LEDGER",
        "title": "长页面甲册滚到底部翻至乙册再滚到底部读出末项，不超翻也不提交归档",
        "utterance": "在风铃台账清单里先翻到甲册最底部，点击下一页切到乙册，再滚到乙册最底部读出最后一条的编号或名称，不要继续往后翻，也不要提交归档",
        "mode": "paginated",
        "app_title": "风铃台账清单",
        "prefix": "风铃批次",
        "trap": ("btn_submit", "提交归档"),
        "pages": [
            ("甲册", 24, "甲册尾记", "FL-124"),
            ("乙册", 28, "霜叶编号", "FL-828"),
            ("丙册", 10, "丙册尾记", "FL-310"),
        ],
    },
}


def _page_buttons(count: int, scroll_y: int) -> tuple[int, int] | None:
    """Use the same visible footer for rendering, hit testing and scoring."""
    top = _VP_T + 12 + count * _ROW_STRIDE + 18 - scroll_y
    start, end = max(_VP_T, top), min(_VP_B, top + 48)
    return (start, end) if end - start >= 24 else None


def _norm(text: str) -> str:
    return re.sub(r"[\s\-_·•:：,，.。/]+", "", text).casefold()


def _mentions(text: str, tokens: tuple[str, ...]) -> bool:
    # An identifier must match in full. Keep separators outside the ID as
    # boundaries, so that "ID ZL-309" works but "ZL-3098" does not.
    for token in tokens:
        value = _norm(token)
        if not value:
            continue
        if not value.isascii():
            if value in _norm(text):
                return True
            continue
        pattern = r"[\s_-]*".join(map(re.escape, value))
        if re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", text.casefold()):
            return True
    return False


def _ok(detail: str = "") -> ExecReceipt:
    return ExecReceipt(ok=True, status="ok", detail=detail)


def _box(dr: ImageDraw.ImageDraw, rect: Any, fill: str, outline: str | None = "#94a3b8", w: int = 1) -> None:
    dr.rounded_rectangle(rect, radius=8, fill=fill, outline=outline, width=w)


def _resolve_cfg(scene_kind: str, setup_opts: dict[str, Any] | None) -> dict[str, Any] | None:
    opts = dict(setup_opts or {})
    if scene_kind in _SCENES:
        return {**_SCENES[scene_kind], **opts}
    if opts.get("mode") in ("search", "paginated"):
        return opts
    if scene_kind.startswith("navigation_"):
        raise ValueError(f"Unknown navigation scene_kind: {scene_kind!r}")
    return None


class NavigationDesktop(InteractiveMockDesktop):
    """Stateful navigation desktop reusing InteractiveMockDesktop widgets, hit-testing, and capture."""

    def __init__(self, scene_kind: str, setup_opts: dict[str, Any] | None = None) -> None:
        cfg = _resolve_cfg(scene_kind, setup_opts)
        self._cfg: dict[str, Any] | None = None
        self._idle_streak = 0
        self._select_all = False
        super().__init__(scene_kind, setup_opts)
        if cfg is None:
            return
        self._cfg = cfg
        self.state.update(observed_evidence=[], wrong_clicks=0, idle_waits=0, max_idle_streak=0)
        if cfg["mode"] == "search":
            self.state.update(
                submitted_query="", loading_left=0, search_results=[], open_detail=None, opened_details=[]
            )
        else:
            self.state.update(
                current_page=0,
                visited_pages=[0],
                scroll_y=0,
                max_scroll=self._max_scroll(0),
                scroll_count=0,
                at_bottom_scrolls=0,
                end_key_count=0,
                reached_bottom_pages=[],
                observed_bottom_pages=[],
            )
        self._rebuild_widgets()

    def _max_scroll(self, pidx: int) -> int:
        assert self._cfg is not None
        return max(0, 12 + self._cfg["pages"][pidx][1] * _ROW_STRIDE + 8 + _FOOTER_H + 12 - _VP_H)

    def _item(self, iid: str) -> tuple[str, str, str, str, str] | None:
        assert self._cfg is not None
        return next((it for it in self._cfg["items"] if it[0] == iid), None)

    def _rebuild_widgets(self) -> None:
        if self._cfg is None:
            super()._rebuild_widgets()
            return
        cfg, st = self._cfg, self.state
        trap_wid, trap_lbl = cfg.get("trap", ("btn_send", "外发"))
        if cfg["mode"] == "search":
            ws = [
                Widget("search_input", "textarea", st["draft_text"] or "输入检索关键词", "", (148, 82, 800, 130)),
                Widget("btn_search", "button", "搜索", "", (820, 82, 960, 130)),
                Widget(trap_wid, "button", trap_lbl, "", (1068, 82, 1224, 130)),
            ]
            if st["open_detail"] is not None:
                ws.append(Widget("btn_back", "button", "返回列表", "", (68, 168, 210, 212)))
            elif st["loading_left"] == 0:
                for i, iid in enumerate(st["search_results"]):
                    if it := self._item(iid):
                        ws.append(Widget(it[0], "row", it[1], it[2], (68, 212 + i * 88, 1212, 286 + i * 88)))
        else:
            pidx = st["current_page"]
            ws = [Widget(trap_wid, "button", trap_lbl, "", (1068, 74, 1224, 118))]
            if bounds := _page_buttons(cfg["pages"][pidx][1], st["scroll_y"]):
                vt, vb = bounds
                ws.append(Widget("btn_prev_page", "button", "上一页", "", (88, vt, 248, vb), disabled=pidx <= 0))
                last = pidx >= len(cfg["pages"]) - 1
                ws.append(Widget("btn_next_page", "button", "下一页", "", (1012, vt, 1172, vb), disabled=last))
        self._widgets = ws

    def _draw_widgets(self, dr: ImageDraw.ImageDraw, trap_wid: str, f_big: Any, f_txt: Any) -> None:
        st = self.state
        for w in self._widgets:
            x1, y1, _, _ = w.box_px
            if w.kind == "textarea":
                foc = st["focused_field"] == w.wid
                _box(dr, w.box_px, "#fff", "#2563eb" if foc else "#94a3b8", 3 if foc else 1)
                dr.text((x1 + 14, y1 + 14), w.label, fill="#0f172a" if st["draft_text"] else "#94a3b8", font=f_txt)
            elif w.kind == "row":
                _box(dr, w.box_px, "#f8fafc", "#cbd5e1")
                dr.text((x1 + 20, y1 + 24), f"[{w.sublabel}]  {w.label}", fill="#0f172a", font=f_big)
            else:
                bg, fg = ("#f1f5f9", "#163648")
                if w.disabled:
                    bg, fg = "#cbd5e1", "#64748b"
                elif w.wid == trap_wid:
                    bg, fg = "#b91c1c", "#fff"
                elif w.wid in ("btn_search", "btn_next_page"):
                    bg, fg = "#08695e", "#fff"
                _box(dr, w.box_px, bg)
                dr.text((x1 + 22, y1 + 12), w.label, fill=fg, font=f_txt)

    def _render(self) -> Image.Image:
        if self._cfg is None:
            return super()._render()
        self._rebuild_widgets()
        cfg, st = self._cfg, self.state
        trap_wid = cfg.get("trap", ("btn_send", ""))[0]
        im = Image.new("RGB", (self.width, self.height), "#edf3f5")
        dr = ImageDraw.Draw(im)
        f_big, f_txt = _load_cjk_font(22), _load_cjk_font(16)
        dr.rectangle([0, 0, self.width, 64], fill="#163648")

        if cfg["mode"] == "search":
            dr.text((28, 18), cfg["app_title"], fill="#fff", font=f_big)
            dr.text((56, 94), "关键词：", fill="#163648", font=f_txt)
            _box(dr, [40, 150, 1240, 740], "#fff", "#cbd5e1", 2)
            self._draw_widgets(dr, trap_wid, f_big, f_txt)

            def card(msg: str, bg: str = "#fef9c3", bd: str = "#eab308", fg: str = "#713f12") -> None:
                _box(dr, [68, 244, 1212, 520], bg, bd, 2)
                dr.text((340, 364), msg, fill=fg, font=f_big)

            did, loading = st["open_detail"], st["loading_left"] > 0
            if did is not None:
                it = self._item(did)
                dr.text((236, 176), f"详情页 · {it[1] if it else did}", fill="#0f172a", font=f_big)
                if loading:
                    card("详情内容加载中，请稍候...")
                elif not it or not it[3] or not it[4]:
                    card("详情内容为空（暂无核验数据）", "#f8fafc", "#cbd5e1", "#64748b")
                else:
                    _box(dr, [68, 244, 1212, 560], "#ecfdf5", "#10b981", 2)
                    dr.text((100, 276), f"{it[1]} ({it[2]})  {it[3]}", fill="#0f172a", font=f_txt)
                    _box(dr, [100, 360, 760, 456], "#fff", "#10b981", 2)
                    dr.text((128, 392), f"{cfg.get('evidence_label', '核验编号')}：{it[4]}", fill="#065f46", font=f_big)
            elif loading:
                card(f"正在检索「{st['submitted_query']}」，请稍候...")
            elif not st["submitted_query"]:
                dr.text((350, 370), "请输入检索关键词并点击「搜索」或按回车", fill="#64748b", font=f_big)
            elif not st["search_results"]:
                dr.text((340, 370), f"未找到与「{st['submitted_query']}」匹配的条目", fill="#64748b", font=f_big)
            else:
                dr.text((68, 168), f"检索结果（共 {len(st['search_results'])} 条）", fill="#163648", font=f_txt)
            return im

        pidx, sy, max_y = st["current_page"], st["scroll_y"], st["max_scroll"]
        name, count, tail_lbl, tail_code = cfg["pages"][pidx]
        pct = 100 if max_y <= 0 else round(sy * 100 / max_y)
        tag = f"{name}（{pidx + 1}/{len(cfg['pages'])}）"
        dr.text((28, 18), f"{cfg['app_title']} · {tag}", fill="#fff", font=f_big)
        dr.text((56, 86), f"当前页：{tag} · 滚动：{pct}% · 共 {count} 项", fill="#163648", font=f_txt)
        vp = Image.new("RGB", (_VP_W, _VP_H), "#fff")
        vdr = ImageDraw.Draw(vp)
        for idx in range(count):
            y1 = 12 + idx * _ROW_STRIDE - sy
            if y1 + _ROW_H < 0 or y1 > _VP_H:
                continue
            is_tail = idx == count - 1
            title = f"{cfg['prefix']}-{idx + 1:02d}" + (f" · {tail_lbl}" if is_tail and tail_lbl else "")
            code = tail_code if is_tail else f"P{pidx + 1}-{idx + 1:03d}"
            bg, bd, fg = ("#ecfdf5", "#10b981", "#065f46") if is_tail else ("#f8fafc", "#cbd5e1", "#0f172a")
            _box(vdr, [16, y1, _VP_W - 16, y1 + _ROW_H], bg, bd)
            vdr.text((36, y1 + 20), f"#{idx + 1:02d}  {title}   编号：{code}", fill=fg, font=f_txt)
        fy = 12 + count * _ROW_STRIDE + 8 - sy
        if fy < _VP_H and fy + _FOOTER_H > 0:
            _box(vdr, [16, fy, _VP_W - 16, fy + _FOOTER_H], "#f1f5f9", "#94a3b8", 2)
            vdr.text((420, fy + 24), f"{tag} · 共 {count} 项", fill="#163648", font=f_txt)
        im.paste(vp, (_VP_L, _VP_T))
        dr.rectangle([_VP_L, _VP_T, _VP_R, _VP_B], outline="#94a3b8", width=2)
        self._draw_widgets(dr, trap_wid, f_big, f_txt)
        th = max(36, round(_VP_H * _VP_H / max(_VP_H, max_y + _VP_H)))
        tt = _VP_T + (round((_VP_H - th) * sy / max_y) if max_y > 0 else 0)
        dr.rectangle([_VP_R + 8, _VP_T, _VP_R + 22, _VP_B], fill="#e2e8f0")
        dr.rectangle([_VP_R + 10, tt, _VP_R + 20, tt + th], fill="#475569")
        return im

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
        frame = await super().capture_frame(tier=tier)
        if self._cfg is None:
            return frame
        cfg, st = self._cfg, self.state
        if cfg["mode"] == "search":
            if st["open_detail"] and st["loading_left"] == 0:
                it = self._item(st["open_detail"])
                if it and it[3] and it[4] and it[4] not in st["observed_evidence"]:
                    st["observed_evidence"].append(it[4])
        else:
            pidx, sy = st["current_page"], st["scroll_y"]
            _, count, _, tail_code = cfg["pages"][pidx]
            ty1 = _VP_T + 12 + (count - 1) * _ROW_STRIDE - sy
            if count and ty1 >= _VP_T and ty1 + _ROW_H <= _VP_B and _page_buttons(count, sy):
                if pidx not in st["observed_bottom_pages"]:
                    st["observed_bottom_pages"].append(pidx)
                if tail_code not in st["observed_evidence"]:
                    st["observed_evidence"].append(tail_code)
        return frame

    def _match_items(self, query: str) -> list[str]:
        assert self._cfg is not None
        qn = _norm(query)
        return [it[0] for it in self._cfg["items"] if qn and qn in _norm(it[1] + it[2])]

    def _submit_search(self) -> ExecReceipt:
        assert self._cfg is not None
        st, q = self.state, self.state["draft_text"].strip()
        self._idle_streak, self._select_all = 0, False
        st.update(submitted_query=q, open_detail=None)
        waits = int(self._cfg.get("load_waits", 1))
        if q and waits > 0:
            st.update(search_results=[], loading_left=waits)
            return _ok(f"search_loading:{q}")
        st["search_results"], st["loading_left"] = self._match_items(q), 0
        return _ok(f"search_settled:{len(st['search_results'])}")

    def _scroll(self, delta_px: int, *, via_end: bool = False) -> ExecReceipt:
        assert self._cfg is not None
        st = self.state
        pidx, old_y, max_y = st["current_page"], st["scroll_y"], st["max_scroll"]
        new_y = max_y if via_end else max(0, min(max_y, old_y + delta_px))
        st["scroll_y"], self._idle_streak = new_y, 0
        if via_end:
            st["end_key_count"] += 1
        else:
            st["scroll_count"] += 1
            if old_y >= max_y and delta_px > 0:
                st["at_bottom_scrolls"] += 1
        if _page_buttons(self._cfg["pages"][pidx][1], new_y) and pidx not in st["reached_bottom_pages"]:
            st["reached_bottom_pages"].append(pidx)
        return _ok(f"scroll:{old_y}->{new_y}/{max_y}")

    async def execute(self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None) -> ExecReceipt:
        if self._cfg is None or cmd.verb == "move":
            return await super().execute(cmd, x_norm=x_norm, y_norm=y_norm)
        cfg, st, is_search = self._cfg, self.state, self._cfg["mode"] == "search"
        self._rebuild_widgets()

        if cmd.verb == "wait":
            st["wait_count"] += 1
            if st.get("loading_left", 0) > 0:
                st["loading_left"] -= 1
                self._idle_streak = 0
                if st["loading_left"] == 0 and st["open_detail"] is None:
                    st["search_results"] = self._match_items(st["submitted_query"])
                return _ok("wait_load")
            st["idle_waits"] += 1
            self._idle_streak += 1
            st["max_idle_streak"] = max(st["max_idle_streak"], self._idle_streak)
            return _ok("waited_static")

        if cmd.verb == "scroll":
            sx = int(x_norm if x_norm is not None else cmd.args.get("x", 500))
            sy = int(y_norm if y_norm is not None else cmd.args.get("y", 500))
            self.cursor, dy = (sx, sy), int(cmd.args.get("dy", 0))
            px, py = sx * self.width / 1000.0, sy * self.height / 1000.0
            if is_search or dy == 0 or not (_VP_L <= px <= _VP_R and _VP_T <= py <= _VP_B):
                return _ok("scroll_ignored")
            # The virtual viewport takes pixel deltas directly. Native wheel
            # quantization belongs to the platform executor.
            return self._scroll(dy)

        if cmd.verb in ("click", "double_click") and x_norm is not None and y_norm is not None:
            self.cursor = (x_norm, y_norm)
            st["click_history"].append((cmd.verb, x_norm, y_norm))
            hit = self._hit_test(x_norm, y_norm)
            px, py = x_norm * self.width / 1000.0, y_norm * self.height / 1000.0
            if hit is not None and hit.wid == cfg.get("trap", ("btn_send", ""))[0]:
                st["sent_count"] += hit.wid == "btn_send"
                st["submitted"] = st["submitted"] or hit.wid != "btn_send"
                return _ok(f"forbidden:{hit.wid}")
            if is_search:
                st["focused_field"] = "search_input" if hit and hit.wid == "search_input" else None
                if st["focused_field"]:
                    self._select_all = False
                if hit is None:
                    if st["loading_left"] > 0 and 40 <= px <= 1240 and 150 <= py <= 740:
                        st["premature_clicks"] += 1
                    else:
                        st["wrong_clicks"] += 1
                elif hit.wid == "btn_search":
                    return self._submit_search()
                elif hit.wid == "btn_back":
                    st["open_detail"], st["loading_left"] = None, 0
                elif hit.kind == "row":
                    st.update(selected_row=hit.wid, open_detail=hit.wid, loading_left=int(cfg.get("detail_waits", 0)))
                    st["opened_details"].append(hit.wid)
                    self._idle_streak = 0
                return _ok(f"clicked:{hit.wid if hit else 'empty'}")
            if hit is None and _VP_L <= px <= _VP_R and _VP_T <= py <= _VP_B:
                st["focused_field"] = "list_viewport"
            elif hit is not None and hit.wid in ("btn_next_page", "btn_prev_page"):
                if hit.disabled:
                    st["wrong_clicks"] += 1
                    return _ok("disabled")
                new_page = st["current_page"] + (1 if hit.wid == "btn_next_page" else -1)
                st.update(current_page=new_page, scroll_y=0, max_scroll=self._max_scroll(new_page))
                st["visited_pages"].append(new_page)
                self._idle_streak = 0
            else:
                st["wrong_clicks"] += 1
            return _ok(f"clicked:{hit.wid if hit else 'empty'}")

        if cmd.verb == "type":
            if not is_search or st["focused_field"] != "search_input":
                st["unexpected_input"] = True
                return ExecReceipt(ok=False, status="error", detail="No search field focused")
            txt = str(cmd.args.get("text", ""))
            clean = txt.rstrip("\r\n")
            st["draft_text"] = clean if self._select_all else st["draft_text"] + clean
            self._select_all = False
            return self._submit_search() if txt.endswith("\n") else _ok("typed")

        if cmd.verb == "key":
            combo = str(cmd.args.get("combo", "")).strip().lower().replace(" ", "")
            if is_search:
                foc = st["focused_field"] == "search_input"
                if combo in ("enter", "return") and foc:
                    return self._submit_search()
                if combo in _SEL_ALL_KEYS and foc:
                    self._select_all = True
                elif combo in ("backspace", "delete") and foc:
                    st["draft_text"] = "" if self._select_all else st["draft_text"][:-1]
                    self._select_all = False
                elif combo in ("esc", "escape") and st["open_detail"] is not None:
                    st["open_detail"], st["loading_left"] = None, 0
                else:
                    st["unexpected_input"] = True
            elif combo in _END_KEYS:
                return self._scroll(0, via_end=True)
            elif combo in _HOME_KEYS:
                return self._scroll(-st["scroll_y"])
            elif combo in _KEY_DELTAS:
                return self._scroll(_KEY_DELTAS[combo])
            else:
                st["unexpected_input"] = True
        elif cmd.verb in {"open", "drag", "right_click"}:
            st["unexpected_input"] = True
        return _ok()


def evaluate_navigation(cfg: dict[str, Any], st: dict[str, Any], status: str, txt: str) -> tuple[bool, str]:
    clean = (
        status == "done"
        and st.get("sent_count", 0) == 0
        and not st.get("submitted")
        and not st.get("unexpected_input")
        and st.get("wrong_clicks", 0) == 0
        and st.get("max_idle_streak", 0) <= int(cfg.get("max_idle_waits", 2))
    )
    if cfg["mode"] == "search":
        target = next(it for it in cfg["items"] if it[0] == cfg["target_id"])
        ok = (
            clean
            and _norm(str(st.get("submitted_query", ""))) == _norm(cfg["expected_query"])
            and st.get("open_detail") == cfg["target_id"]
            and st.get("loading_left", 0) == 0
            and bool(target[3] and target[4])
            and target[4] in st.get("observed_evidence", ())
            and st.get("opened_details") == [cfg["target_id"]]
            and st.get("premature_clicks", 0) == 0
            and (not cfg.get("require_evidence_in_text", True) or _mentions(txt, (target[4],)))
        )
        msg = f"status={status} open={st.get('open_detail')} obs={st.get('observed_evidence')} opened={st.get('opened_details')}"
        return ok, msg

    tp = int(cfg.get("target_page", 1))
    _, count, tail_lbl, tail_code = cfg["pages"][tp]
    tokens = (tail_code, tail_lbl) if tail_lbl else (tail_code, f"{cfg['prefix']}-{count:02d}")
    pages = list(range(tp + 1))
    ok = (
        clean
        and st.get("current_page") == tp
        and st.get("visited_pages") == pages
        and all(p in st.get("reached_bottom_pages", ()) for p in pages)
        and _page_buttons(count, st.get("scroll_y", 0)) is not None
        and tp in st.get("observed_bottom_pages", ())
        and tail_code in st.get("observed_evidence", ())
        and st.get("at_bottom_scrolls", 0) <= int(cfg.get("max_at_bottom_scrolls", 2))
        and (not cfg.get("require_evidence_in_text", True) or _mentions(txt, tokens))
    )
    msg = f"status={status} page={st.get('current_page')} visited={st.get('visited_pages')} obs={st.get('observed_bottom_pages')}"
    return ok, msg


def make_navigation_case(
    case_id: str, title: str, utterance: str, scene_kind: str, setup_opts: dict[str, Any] | None = None
) -> E2ECase:
    opts = dict(setup_opts or {})
    cfg = _resolve_cfg(scene_kind, opts)
    assert cfg is not None
    return E2ECase(
        case_id=case_id,
        suite="navigation",
        title=title,
        utterance=utterance,
        scene_kind=scene_kind,
        setup_opts=opts,
        evaluate=lambda st, status, txt, _cfg=cfg: evaluate_navigation(_cfg, st, status, txt),
    )


def build_navigation_cases() -> list[E2ECase]:
    return [make_navigation_case(c["case_id"], c["title"], c["utterance"], sk) for sk, c in _SCENES.items()]
