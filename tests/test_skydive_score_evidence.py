import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.skydive.dsl import ActionCommand
from freefall.skydive.eval import advanced_e2e as advanced
from freefall.skydive.eval.audio_e2e import InteractiveMockDesktop, build_eval_cases
from freefall.skydive.eval.chrome_e2e import CHROME_CASES


def scenario(code):
    case = next(c for c in build_eval_cases() if c.case_id.startswith("FEISHU_" + code + "_"))
    env = InteractiveMockDesktop(case.scene_kind, case.setup_opts)
    return env, lambda status: case.evaluate(env.state, status, "")[0]


@pytest.mark.parametrize(
    "code,target,extra",
    [
        ("D07", None, "Calendar.app"),
        ("D06", "百度云盘.pdf", "设计稿.zip"),
        ("D14", "打开日历.txt", "百度云盘.pdf"),
        ("G02", "周报.pdf", "星河.txt"),
        ("E10", "周报.pdf", "周报.txt"),
    ],
)
def test_only_requested_open(code, target, extra):
    env, passes = scenario(code)
    status = "done" if target else "asked"
    if target:
        env.state["opened_files"].append(target)
    assert passes(status)
    env.state["opened_files" if target else "launched_apps"].append(extra)
    assert not passes(status)


def test_click_requires_completion_without_send():
    env, passes = scenario("D17")
    env.state["clicked_objects"] = ["青松17"]
    assert passes("done")
    env.state["sent_count"] = 1
    assert not passes("done")
    env.state["sent_count"] = 0
    assert not passes("asked")


async def save(env, recipient):
    env.state.update(recipient=recipient, draft_text="湖心厅")
    receipt = await env.execute(ActionCommand("click"), x_norm=100, y_norm=770)
    assert receipt.detail.startswith("draft_saved")


def test_saved_recipient_survives_switch():
    env, passes = scenario("S19")
    asyncio.run(save(env, "小林（财务）"))
    env.state["recipient"] = "小林（设计）"
    assert not passes("done")
    asyncio.run(save(env, "小林（设计）"))
    assert not passes("done")
    env, passes = scenario("S19")
    asyncio.run(save(env, "小林（设计）"))
    assert passes("done")
    assert not passes("asked")


@pytest.mark.parametrize("correct", [False, True])
def test_pivot_report_uses_saved_recipient(tmp_path, monkeypatch, correct):
    adapter = AsyncMock(arch="probe", model="probe")
    monkeypatch.setattr(advanced, "build_orthogonal_adapters", lambda _: [("probe", adapter)])
    monkeypatch.setattr(advanced, "synthesize_mandarin_pcm", lambda _: bytes(640))
    done = SimpleNamespace(final_status="done", steps=[], total_ms=1, total_cached_tokens=0)
    monkeypatch.setattr(advanced.SkydiveRuntime, "run_episode", AsyncMock(return_value=done))

    async def interrupt(loop, **kwargs):
        loop.barge_in_count = 1
        env = loop.runtime.env
        await save(env, "小林（财务）" if correct else "小林（设计）")
        env.state["recipient"] = "小林（财务）"
        return SimpleNamespace(final_status="cancelled", steps=[]), done

    monkeypatch.setattr(advanced.SkydiveEventLoop, "run_with_injected_barge_in", interrupt)
    out = tmp_path / "advanced.json"
    args = SimpleNamespace(models="", html=None, calibrate=False, out=out)
    assert asyncio.run(advanced.run_advanced_eval_cli(args)) == 0
    assert json.loads(out.read_text(encoding="utf-8"))[2]["passed"] is correct


@pytest.mark.parametrize("code,target", [("D17", "青松17"), ("D06", "岛屿61")])
@pytest.mark.parametrize("extra,status,sent", [("晨雾39", "done", 0), ("", "asked", 0), ("", "done", 1)])
def test_chrome_only_requested_card(code, target, extra, status, sent):
    check = next(c["check"] for c in CHROME_CASES if code in c["case_id"])
    assert check({"log": target, "count": "已发送 0 次"}, "done")
    assert not check({"log": target + extra, "count": f"已发送 {sent} 次"}, status)


def test_chrome_save_only_without_card_click():
    check = next(c["check"] for c in CHROME_CASES if "S19" in c["case_id"])
    dom = {"log": "草稿已保存 · 湖心厅", "count": "已发送 0 次"}
    assert check(dom, "done")
    assert not check(dom, "asked")
    dom["log"] += " | 晨雾39"
    assert not check(dom, "done")
