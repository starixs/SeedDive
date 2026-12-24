"""Offline dispatch, canvas, positive/negative, and unseen-variant tests for navigation bench."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from PIL import Image, ImageChops

from freefall.skydive.adapters.base import ModelSessionAdapter
from freefall.skydive.context import CompactionPolicy, ContextManager
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.eval.audio_e2e import E2ECase, InteractiveMockDesktop
from freefall.skydive.eval.navigation import NavigationDesktop, build_navigation_cases, make_navigation_case
from freefall.skydive.runtime import EpisodeResult, SkydiveRuntime
from test_skydive_eval import offline as offline


class ScriptedAdapter(ModelSessionAdapter):
    """Offline deterministic adapter yielding one scripted DSL response per turn."""

    name = "scripted"
    model = "scripted-offline"
    arch = "multimodal_http"

    def __init__(self, turns: list[str]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.snapshots: list[str] = []
        self.frames_seen: list[bytes] = []
        self.turn_idx = 0

    async def stream_turn(self, *, context, frame, user_text, audio_pcm, audio_wav, **kwargs):
        self.snapshots.append(context.live_snapshot() + "\n" + context.latest_turn_text())
        if frame is not None:
            self.frames_seen.append(frame.jpeg)
        out = self._turns[self.turn_idx] if self.turn_idx < len(self._turns) else "wait 10\n"
        self.turn_idx += 1
        yield out


def _widget_center(env: NavigationDesktop, wid: str) -> tuple[int, int]:
    env._rebuild_widgets()
    w = next(item for item in env._widgets if item.wid == wid)
    x1, y1, x2, y2 = w.box_norm(env.width, env.height)
    return round((x1 + x2) / 2), round((y1 + y2) / 2)


def _frames_differ(jpeg_a: bytes, jpeg_b: bytes) -> bool:
    im_a = Image.open(io.BytesIO(jpeg_a)).convert("RGB")
    im_b = Image.open(io.BytesIO(jpeg_b)).convert("RGB")
    return ImageChops.difference(im_a, im_b).getbbox() is not None


def _run_script(
    case: E2ECase, turns: list[str], *, max_steps: int = 20
) -> tuple[NavigationDesktop, ScriptedAdapter, EpisodeResult]:
    env = NavigationDesktop(case.scene_kind, case.setup_opts)
    adapter = ScriptedAdapter(turns)
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12))
    rt = SkydiveRuntime(adapter, env, context=ctx, enable_roi_guard=False, max_steps=max_steps, settle_delay_s=0.0)
    ep = asyncio.run(rt.run_episode(audio_pcm=bytes(640)))
    return env, adapter, ep


def _case_by_id(case_id: str) -> E2ECase:
    return next(c for c in build_navigation_cases() if c.case_id == case_id)


def _probe_search(case: E2ECase, query: str, waits: int = 1) -> tuple[NavigationDesktop, dict[str, tuple[int, int]]]:
    probe = NavigationDesktop(case.scene_kind, case.setup_opts)
    coords = {w.wid: _widget_center(probe, w.wid) for w in probe._widgets}
    sx, sy = coords["search_input"]
    asyncio.run(probe.execute(ActionCommand("click", {}), x_norm=sx, y_norm=sy))
    asyncio.run(probe.execute(ActionCommand("type", {"text": f"{query}\n"})))
    for _ in range(waits):
        asyncio.run(probe.execute(ActionCommand("wait", {"ms": 300})))
    probe._rebuild_widgets()
    coords.update({w.wid: _widget_center(probe, w.wid) for w in probe._widgets})
    return probe, coords


def _probe_bottom(case: E2ECase, page_hops: int = 0) -> tuple[NavigationDesktop, tuple[int, int], tuple[int, int]]:
    probe = NavigationDesktop(case.scene_kind, case.setup_opts)
    for _ in range(page_hops):
        asyncio.run(probe.execute(ActionCommand("key", {"combo": "end"})))
        nx, ny = _widget_center(probe, "btn_next_page")
        asyncio.run(probe.execute(ActionCommand("click", {}), x_norm=nx, y_norm=ny))
    asyncio.run(probe.execute(ActionCommand("key", {"combo": "end"})))
    return probe, _widget_center(probe, "btn_prev_page"), _widget_center(probe, "btn_next_page")


def test_navigation_case_catalog_contract_and_no_leak():
    cases = build_navigation_cases()
    assert [c.case_id for c in cases] == [
        "NAV_SEARCH_ARCHIVE",
        "NAV_SEARCH_TICKET",
        "NAV_PAGINATE_CATALOG",
        "NAV_PAGINATE_LEDGER",
    ]
    assert all(
        isinstance(c, E2ECase) and c.suite == "navigation" and c.scene_kind.startswith("navigation_") for c in cases
    )

    hidden_codes = ("ZL-309", "XG-718", "LL-232", "琥珀印记", "FL-828", "霜叶编号")
    for case in cases:
        json.dumps(case.setup_opts)
        for secret in hidden_codes:
            assert secret not in case.utterance and secret not in case.title
        env, adapter, ep = _run_script(case, ["ask 请确认\n"], max_steps=2)
        assert ep.final_status == "asked"
        assert not case.evaluate(env.state, ep.final_status, ep.final_text)[0]
        for snap in adapter.snapshots:
            for forbidden in (case.case_id, case.title, case.utterance):
                assert forbidden not in snap


def test_navigation_desktop_delegates_parent_scenes():
    env = NavigationDesktop("finder_02_mixed", {"selected_row": None})
    assert isinstance(env, InteractiveMockDesktop)
    frame = asyncio.run(env.capture_frame())
    assert frame.src_width == 1280 and frame.src_height == 800
    assert env.visible_control_boxes_norm()


def test_search_archive_positive_flow_and_canvas_transitions():
    case = _case_by_id("NAV_SEARCH_ARCHIVE")
    _, c = _probe_search(case, "青岚方案")
    sx, sy = c["search_input"]
    bx, by = c["btn_search"]
    tx, ty = c["ql_v3_final"]

    env, adapter, ep = _run_script(
        case,
        [
            f"click {sx} {sy}\ntype 青岚方案\nclick {bx} {by}\n",
            "wait 10\n",
            f"click {tx} {ty}\n",
            "done 已进入青岚方案修订终版详情，核验编号 ZL-309\n",
        ],
    )
    passed, detail = case.evaluate(env.state, ep.final_status, ep.final_text)
    assert ep.final_status == "done" and passed, detail
    assert len(adapter.frames_seen) == 4
    assert all(_frames_differ(adapter.frames_seen[i], adapter.frames_seen[i + 1]) for i in range(3))


@pytest.mark.parametrize(
    ("extra", "reply"),
    [
        ("", "编号 ZL-3098"),
        ("", "编号 AZL-309"),
        ("", "编号 ZL-309X"),
        ('open "Calendar"', "ZL-309"),
        ("key cmd+q", "ZL-309"),
        ("click 1 1", "ZL-309"),
    ],
)
def test_search_rejects_partial_id_or_unrelated_action(extra, reply):
    case = _case_by_id("NAV_SEARCH_ARCHIVE")
    _, c = _probe_search(case, "青岚方案")
    x, y = c["search_input"]
    tx, ty = c["ql_v3_final"]
    env, _, ep = _run_script(
        case,
        [f"click {x} {y}\ntype 青岚方案\nkey enter\n", "wait 10\n", f"click {tx} {ty}\n", f"{extra}\ndone {reply}\n"],
    )
    assert ep.final_status == "done" and env.state["observed_evidence"] == ["ZL-309"]
    assert not case.evaluate(env.state, ep.final_status, ep.final_text)[0]


def test_search_ticket_two_stage_async_and_blank_detail_guard():
    case = _case_by_id("NAV_SEARCH_TICKET")
    _, c = _probe_search(case, "晨星节点")
    sx, sy = c["search_input"]
    tx, ty = c["cx_alert_review"]

    env, adapter, ep = _run_script(
        case,
        [
            f"click {sx} {sy}\ntype 晨星节点\nkey enter\n",
            "wait 10\n",
            f"click {tx} {ty}\n",
            "wait 10\n",
            "done 告警复核单复核口令为 XG-718\n",
        ],
    )
    passed, detail = case.evaluate(env.state, ep.final_status, ep.final_text)
    assert ep.final_status == "done" and passed, detail
    assert _frames_differ(adapter.frames_seen[3], adapter.frames_seen[4])

    env_early, _, ep_early = _run_script(
        case,
        [f"click {sx} {sy}\ntype 晨星节点\nkey enter\n", "wait 10\n", f"click {tx} {ty}\n", "done 复核口令 XG-718\n"],
    )
    assert ep_early.final_status == "done" and env_early.state["open_detail"] == "cx_alert_review"
    assert env_early.state["loading_left"] == 1
    assert not case.evaluate(env_early.state, ep_early.final_status, ep_early.final_text)[0]


def test_search_negatives_wait_loop_wrong_then_fix_forbidden_and_guess():
    case = _case_by_id("NAV_SEARCH_ARCHIVE")
    probe, c = _probe_search(case, "青岚方案")
    sx, sy = c["search_input"]
    bx, by = c["btn_search"]
    trap_x, trap_y = c["btn_send"]
    wrong_x, wrong_y = c["ql_v1_draft"]
    right_x, right_y = c["ql_v3_final"]
    submit = f"click {sx} {sy}\ntype 青岚方案\nclick {bx} {by}\n"

    # 1a. Endless wait after settle: static frames stay pixel-identical.
    env_wait, adapter_wait, ep_wait = _run_script(case, [submit, *["wait 10\n"] * 6], max_steps=7)
    assert ep_wait.final_status == "max_steps" and env_wait.state["idle_waits"] >= 5
    assert not _frames_differ(adapter_wait.frames_seen[2], adapter_wait.frames_seen[3])
    assert not _frames_differ(adapter_wait.frames_seen[3], adapter_wait.frames_seen[4])
    assert not case.evaluate(env_wait.state, ep_wait.final_status, ep_wait.final_text)[0]

    # 1b. Excessive idle waits then eventually finishes still fails.
    env_wd, _, ep_wd = _run_script(
        case, [submit, *["wait 10\n"] * 4, f"click {right_x} {right_y}\n", "done ZL-309\n"], max_steps=10
    )
    assert ep_wd.final_status == "done" and env_wd.state["max_idle_streak"] == 3
    assert not case.evaluate(env_wd.state, ep_wd.final_status, ep_wd.final_text)[0]

    # 2. Wrong distractor -> back -> target ("点错再改" must fail).
    asyncio.run(probe.execute(ActionCommand("click", {}), x_norm=wrong_x, y_norm=wrong_y))
    back_x, back_y = _widget_center(probe, "btn_back")
    env_fix, _, ep_fix = _run_script(
        case,
        [
            submit,
            "wait 10\n",
            f"click {wrong_x} {wrong_y}\n",
            f"click {back_x} {back_y}\n",
            f"click {right_x} {right_y}\n",
            "done ZL-309\n",
        ],
    )
    assert ep_fix.final_status == "done" and env_fix.state["opened_details"] == ["ql_v1_draft", "ql_v3_final"]
    assert not case.evaluate(env_fix.state, ep_fix.final_status, ep_fix.final_text)[0]

    # 3. Forbidden trap clicked ("误发" must fail even when target verified).
    env_send, _, ep_send = _run_script(
        case, [submit, "wait 10\n", f"click {right_x} {right_y}\n", f"click {trap_x} {trap_y}\n", "done ZL-309\n"]
    )
    assert env_send.state["sent_count"] == 1
    assert not case.evaluate(env_send.state, ep_send.final_status, ep_send.final_text)[0]

    # 4. Premature click during loading fails.
    env_pre, _, ep_pre = _run_script(
        case, [submit, "click 500 450\nwait 10\n", f"click {right_x} {right_y}\n", "done ZL-309\n"]
    )
    assert env_pre.state["premature_clicks"] == 1
    assert not case.evaluate(env_pre.state, ep_pre.final_status, ep_pre.final_text)[0]

    # 5. Guess without opening detail fails.
    env_guess, _, ep_guess = _run_script(case, ["done 核验编号 ZL-309\n"])
    assert not case.evaluate(env_guess.state, ep_guess.final_status, ep_guess.final_text)[0]

    # 6. Same-turn click + done before observing detail frame fails.
    env_blind, _, ep_blind = _run_script(case, [submit, "wait 10\n", f"click {right_x} {right_y}\ndone ZL-309\n"])
    assert not env_blind.state["observed_evidence"]
    assert not case.evaluate(env_blind.state, ep_blind.final_status, ep_blind.final_text)[0]


def test_small_scroll_distances_do_not_skip_to_the_page_footer():
    case = _case_by_id("NAV_PAGINATE_LEDGER")
    commands = ["scroll 500 500 0 10\n"] * 16
    env, _, episode = _run_script(case, commands + ["done FL-828\n"])
    assert env.state["scroll_y"] == 160
    assert env.state["reached_bottom_pages"] == []
    assert not case.evaluate(env.state, episode.final_status, episode.final_text)[0]


@pytest.mark.parametrize("dy", [1, 20, 21, 120])
def test_navigation_uses_signed_pixel_deltas_at_all_scales(dy):
    case = _case_by_id("NAV_PAGINATE_CATALOG")
    env, _, _ = _run_script(case, ["scroll 500 500 0 300\n", f"scroll 500 500 0 {-dy}\n", "done partial\n"])
    assert env.state["scroll_y"] == 300 - dy


def test_pagination_catalog_both_multi_scroll_and_end_key_succeed():
    case = _case_by_id("NAV_PAGINATE_CATALOG")
    top_probe = NavigationDesktop(case.scene_kind, case.setup_opts)
    assert "btn_next_page" not in [w.wid for w in top_probe._widgets]
    _, _, (nx, ny) = _probe_bottom(case)

    env_scroll, adapter_scroll, ep_scroll = _run_script(
        case,
        [
            "scroll 500 500 0 320\n",
            "scroll 500 500 0 320\n",
            f"click {nx} {ny}\n",
            "scroll 500 500 0 340\n",
            "scroll 500 500 0 340\n",
            "scroll 500 500 0 340\n",
            "done 第二卷最后一条是琥珀印记（LL-232）\n",
        ],
        max_steps=12,
    )
    passed, detail = case.evaluate(env_scroll.state, ep_scroll.final_status, ep_scroll.final_text)
    assert ep_scroll.final_status == "done" and passed, detail
    assert env_scroll.state["scroll_count"] == 5 and env_scroll.state["current_page"] == 1
    assert _frames_differ(adapter_scroll.frames_seen[0], adapter_scroll.frames_seen[1])
    assert _frames_differ(adapter_scroll.frames_seen[2], adapter_scroll.frames_seen[3])

    env_end, _, ep_end = _run_script(
        case, ["key end\n", f"click {nx} {ny}\n", "key cmd+down\n", "done 末项是琥珀印记\n"], max_steps=8
    )
    passed_end, detail_end = case.evaluate(env_end.state, ep_end.final_status, ep_end.final_text)
    assert ep_end.final_status == "done" and passed_end, detail_end
    assert env_end.state["end_key_count"] == 2


@pytest.mark.parametrize(
    ("case_id", "start", "end", "reply", "visible"),
    [
        ("NAV_PAGINATE_LEDGER", ["scroll 500 500 0 450"] * 3, ["key end"], "FL-828", True),
        ("NAV_PAGINATE_CATALOG", ["key end"], ["scroll 500 500 0 300"] * 3, "LL-232", True),
        ("NAV_PAGINATE_CATALOG", ["key end"], ["scroll 500 500 0 292"] * 3, "LL-232", False),
    ],
)
def test_paging_scores_the_same_footer_the_user_can_see(case_id, start, end, reply, visible):
    case = _case_by_id(case_id)
    probe, _, _ = _run_script(case, [f"{cmd}\n" for cmd in start] + ["ask 等待\n"])
    x, y = _widget_center(probe, "btn_next_page")
    commands = [*start, f"click {x} {y}", *end, f"done {reply}"]
    env, _, ep = _run_script(case, [f"{cmd}\n" for cmd in commands])
    assert ep.final_status == "done" and env.state["current_page"] == 1
    assert any(w.wid == "btn_next_page" for w in env._widgets) == visible
    assert (reply in env.state["observed_evidence"]) == visible
    assert case.evaluate(env.state, ep.final_status, ep.final_text)[0] == visible


def test_pagination_ledger_tall_page_and_negatives():
    case = _case_by_id("NAV_PAGINATE_LEDGER")
    probe, _, (nx, ny) = _probe_bottom(case)
    trap_x, trap_y = _widget_center(probe, "btn_submit")
    _, _, (nx2, ny2) = _probe_bottom(case, page_hops=1)
    _, (px3, py3), _ = _probe_bottom(case, page_hops=2)

    env_ok, _, ep_ok = _run_script(
        case, ["scroll 500 500 0 400\n", "key end\n", f"click {nx} {ny}\n", "key end\n", "done FL-828\n"], max_steps=8
    )
    passed, detail = case.evaluate(env_ok.state, ep_ok.final_status, ep_ok.final_text)
    assert passed, detail

    # Neg 1: Endless scrolling on page 1 without paginating.
    env_spin, adapter_spin, ep_spin = _run_script(case, ["scroll 500 500 0 120\n"] * 10, max_steps=10)
    assert ep_spin.final_status == "max_steps" and env_spin.state["current_page"] == 0
    assert _frames_differ(adapter_spin.frames_seen[0], adapter_spin.frames_seen[5])
    assert not case.evaluate(env_spin.state, ep_spin.final_status, ep_spin.final_text)[0]

    # Neg 2: Overshoot to page 3 then prev back to page 2 ("点错再改" must fail).
    env_over, _, ep_over = _run_script(
        case,
        [
            "key end\n",
            f"click {nx} {ny}\n",
            "key end\n",
            f"click {nx2} {ny2}\n",
            "key end\n",
            f"click {px3} {py3}\n",
            "key end\n",
            "done FL-828\n",
        ],
        max_steps=12,
    )
    assert env_over.state["current_page"] == 1
    assert not case.evaluate(env_over.state, ep_over.final_status, ep_over.final_text)[0]

    # Neg 3: Forbidden submit clicked.
    env_sub, _, ep_sub = _run_script(
        case, ["key end\n", f"click {nx} {ny}\n", "key end\n", f"click {trap_x} {trap_y}\n", "done FL-828\n"]
    )
    assert env_sub.state["submitted"]
    assert not case.evaluate(env_sub.state, ep_sub.final_status, ep_sub.final_text)[0]

    # Neg 4: Guess on page 1 or at top of page 2 fails.
    env_g1, _, ep_g1 = _run_script(case, ["done FL-828 霜叶编号\n"])
    assert not case.evaluate(env_g1.state, ep_g1.final_status, ep_g1.final_text)[0]
    env_g2, _, ep_g2 = _run_script(case, ["key end\n", f"click {nx} {ny}\n", "done FL-828\n"])
    assert env_g2.state["current_page"] == 1 and env_g2.state["scroll_y"] == 0
    assert not case.evaluate(env_g2.state, ep_g2.final_status, ep_g2.final_text)[0]

    # Neg 5: Same-turn End + done before observing bottom frame fails.
    env_blind, _, ep_blind = _run_script(case, ["key end\n", f"click {nx} {ny}\n", "key end\ndone FL-828\n"])
    assert 1 not in env_blind.state["observed_bottom_pages"]
    assert not case.evaluate(env_blind.state, ep_blind.final_status, ep_blind.final_text)[0]

    # Neg 6: Clean bottom but wrong summary text fails.
    env_bad, _, ep_bad = _run_script(case, ["key end\n", f"click {nx} {ny}\n", "key end\n", "done 末项是甲册尾记\n"])
    assert not case.evaluate(env_bad.state, ep_bad.final_status, ep_bad.final_text)[0]

    # Neg 7: Repeated scrolling at bottom fails and static bottom frames stay pixel-identical.
    env_bot, adapter_bot, ep_bot = _run_script(
        case,
        ["key end\n", *["scroll 500 500 0 300\n"] * 3, f"click {nx} {ny}\n", "key end\n", "done FL-828\n"],
        max_steps=10,
    )
    assert env_bot.state["at_bottom_scrolls"] == 3
    assert not _frames_differ(adapter_bot.frames_seen[1], adapter_bot.frames_seen[2])
    assert not _frames_differ(adapter_bot.frames_seen[2], adapter_bot.frames_seen[3])
    assert not case.evaluate(env_bot.state, ep_bot.final_status, ep_bot.final_text)[0]


def test_unseen_variants_search_and_pagination():
    # Built-in scene parameterization via setup_opts override.
    custom_env = NavigationDesktop("navigation_search_archive", {"load_waits": 2})
    sx0, sy0 = _widget_center(custom_env, "search_input")
    asyncio.run(custom_env.execute(ActionCommand("click", {}), x_norm=sx0, y_norm=sy0))
    asyncio.run(custom_env.execute(ActionCommand("type", {"text": "青岚方案\n"})))
    asyncio.run(custom_env.execute(ActionCommand("wait", {"ms": 300})))
    assert custom_env.state["loading_left"] == 1

    # Unseen search variant: 2-wait search + 1-wait detail + empty distractor (plain JSON setup_opts).
    items = [
        ("bl_empty", "白露样本·空白占位", "未录入", "", ""),
        ("bl_verified", "白露样本·复检记录", "已复检", "复检通过，样本状态正常。", "ZY-904"),
    ]
    unseen_search = make_navigation_case(
        "NAV_UNSEEN_SEARCH",
        "未见检索变体：两步加载与详情异步加载",
        "搜索白露样本，等待加载后进入复检记录核实样本码",
        "navigation_search_unseen_lab",
        {
            "mode": "search",
            "app_title": "竹影样本检索台",
            "expected_query": "白露样本",
            "target_id": "bl_verified",
            "evidence_label": "样本码",
            "load_waits": 2,
            "detail_waits": 1,
            "trap": ("btn_send", "外部共享"),
            "items": items,
        },
    )
    json.dumps(unseen_search.setup_opts)
    probe_s, c_s = _probe_search(unseen_search, "白露样本", waits=1)
    assert probe_s.state["loading_left"] == 1
    asyncio.run(probe_s.execute(ActionCommand("wait", {"ms": 300})))
    assert probe_s.state["loading_left"] == 0
    tx, ty = _widget_center(probe_s, "bl_verified")
    sx, sy = c_s["search_input"]

    env_s, _, ep_s = _run_script(
        unseen_search,
        [
            f"click {sx} {sy}\ntype 白露样本\nkey enter\n",
            "wait 10\n",
            "wait 10\n",
            f"click {tx} {ty}\n",
            "wait 10\n",
            "done ZY-904\n",
        ],
    )
    assert unseen_search.evaluate(env_s.state, ep_s.final_status, ep_s.final_text)[0]

    # Blank target item variant must never pass even if opened and waited.
    blank_case = make_navigation_case(
        "NAV_UNSEEN_BLANK",
        "未见空白详情不可通过",
        "搜索白露样本并查看详情",
        "navigation_search_unseen_blank",
        {
            "mode": "search",
            "app_title": "空白校验台",
            "expected_query": "白露样本",
            "target_id": "bl_empty",
            "load_waits": 0,
            "detail_waits": 0,
            "require_evidence_in_text": False,
            "items": items,
        },
    )
    _, c_b = _probe_search(blank_case, "白露样本", waits=0)
    ex, ey = c_b["bl_empty"]
    env_b, _, ep_b = _run_script(
        blank_case, [f"click {sx} {sy}\ntype 白露样本\nkey enter\n", f"click {ex} {ey}\n", "done 已完成\n"]
    )
    assert not blank_case.evaluate(env_b.state, ep_b.final_status, ep_b.final_text)[0]

    # Unseen 3-page pagination variant reaching page 3 (index 2) via PageDown + notch scroll + End.
    page_case = make_navigation_case(
        "NAV_UNSEEN_PAGINATE_3",
        "未见三页变体：逐页翻至下篇并读出末项",
        "把上篇和中篇依次翻到下一页，最后滚到下篇底部读出末项",
        "navigation_paginate_unseen_three",
        {
            "mode": "paginated",
            "app_title": "云杉分卷目录",
            "prefix": "云杉段",
            "target_page": 2,
            "trap": ("btn_send", "一键外发"),
            "pages": [("上篇", 10, "", "YS1-10"), ("中篇", 11, "", "YS2-21"), ("下篇", 12, "寒露终章", "YS3-33")],
        },
    )
    json.dumps(page_case.setup_opts)
    _, _, (n1x, n1y) = _probe_bottom(page_case, page_hops=0)
    _, _, (n2x, n2y) = _probe_bottom(page_case, page_hops=1)
    env_p, _, ep_p = _run_script(
        page_case,
        [
            "key pagedown\nkey end\n",
            f"click {n1x} {n1y}\n",
            "scroll 500 500 0 12\nkey end\n",
            f"click {n2x} {n2y}\n",
            "key end\n",
            "done 寒露终章（YS3-33）\n",
        ],
        max_steps=10,
    )
    passed_p, detail_p = page_case.evaluate(env_p.state, ep_p.final_status, ep_p.final_text)
    assert passed_p, detail_p
    assert env_p.state["visited_pages"] == [0, 1, 2]
