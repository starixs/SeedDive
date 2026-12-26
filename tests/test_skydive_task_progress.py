"""Exercise the native session and the actual realtime messages, without a network."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.progress import TaskProgress
from test_qwen_direct_session import _jpeg
from test_qwen_live_control import Client
from test_skydive_wire_observer import CREATED, UPDATED, Socket


async def exercise(monkeypatch, replies, *, limit=16, outcome="success", utterances=1):
    frames = []
    for i, text in enumerate(replies):
        frames.extend(
            [
                json.dumps({"type": "input_audio_buffer.committed", "item_id": f"audio-{i}"}),
                json.dumps({"type": "response.text.delta", "delta": text + "\n"}),
                '{"type":"response.done","response":{"status":"completed"}}',
            ]
        )
    ws = Socket(CREATED, UPDATED, *frames)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=ws))
    client = Client(outcome)
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    session = client.session
    agent = session.live = QwenDirectLiveAgent(
        session, adapter=adapter, max_steps=limit, heartbeat_s=0.1, db_path=":memory:"
    )
    await agent.start()
    client.frame(1)
    try:
        for _ in range(utterances):
            await agent._run_utterance(bytes(640))
        assert not adapter.last_telemetry.error
        assert not session.pending
    finally:
        await agent.close()

    requests, messages = [], []
    for direction, raw in ws.wire:
        if direction != "send":
            continue
        msg = json.loads(raw)
        if msg["type"] == "session.update":
            messages.append(msg["session"]["instructions"])
        if msg["type"] == "conversation.item.create":
            messages.extend(part["text"] for part in msg["item"]["content"] if part.get("text"))
        if msg["type"] == "response.create":
            requests.append("\n".join(messages))
            messages.clear()
    return client, requests


@pytest.mark.parametrize("reply", ["done ok", "ok", "done"])
def test_typing_receipt_is_not_field_readback(monkeypatch, reply):
    replies = ["type 7", "inspect", reply, "done 下一句"]
    client, requests = asyncio.run(exercise(monkeypatch, replies, utterances=2))
    assert client.commands == ['type "7"']
    assert len(requests) == len(replies)
    assert [i for i, text in enumerate(requests) if "核对目标输入框" in text] == [1]
    assert "prev_receipt: type->dispatched_check_new_frame" in requests[1]
    assert "不要重复输入" in requests[1]
    assert client.answers == [
        "未能核实文字是否写入目标输入框。" + ("" if reply == "done" else "\n模型回复「ok」"),
        "下一句",
    ]


def test_unverified_type_keeps_followup_question(monkeypatch):
    client, requests = asyncio.run(exercise(monkeypatch, ["type 7", "ask 输入框里显示 7 吗？"]))
    assert client.commands == ['type "7"'] and len(requests) == 2
    assert client.answers == ["输入框里显示 7 吗？"]


def test_repeated_type_is_dispatched_but_not_verified_by_a_changed_frame(monkeypatch):
    replies = ["type 7", "wait 0", 'type "7"', "done ok"]
    client, requests = asyncio.run(exercise(monkeypatch, replies))
    assert client.commands == ['type "7"'] * 2
    assert len(requests) == 4
    assert client.answers == ["未能核实文字是否写入目标输入框。\n模型回复「ok」"]


def test_new_utterance_can_request_the_same_text_again(monkeypatch):
    replies = ["type 7", "ask 请核对"] * 2
    client, requests = asyncio.run(exercise(monkeypatch, replies, utterances=2))
    assert client.commands == ['type "7"'] * 2 and len(requests) == 4
    assert client.answers == ["请核对"] * 2


def test_static_waits_prompt_reinspection_then_accept_new_route(monkeypatch):
    replies = ["wait 0"] * 3 + ["click 200 250", "done 看到结果"]
    client, requests = asyncio.run(exercise(monkeypatch, replies))
    assert len(requests) == 5
    assert all("连续等待" not in text for text in requests[:3])
    assert "连续等待" in requests[3] and "tier=inspect" in requests[3]
    assert "prev_receipt: wait->waited" in requests[3]
    assert "连续等待" not in requests[4] and "tier=cruise" in requests[4]
    assert client.commands == ["click 128 100"]
    assert client.answers == ["看到结果"]


@pytest.mark.parametrize(
    ("reply", "hint", "commands"),
    [
        ("note loading\nwait 0", "连续等待 3 次", []),
        ("move 500 500\nscroll 500 500 0 10", "同向连续滚动 3 次", ["move 320 200", "scroll 320 200 0 10"]),
    ],
)
def test_progress_counts_observation_steps_with_leading_actions(monkeypatch, reply, hint, commands):
    frame = Client.frame

    def frame_on_content_change(self, seq):
        # The pointer moves over empty space. Only scrolling changes this page.
        if not self.commands or not self.commands[-1].startswith("move "):
            frame(self, seq)

    monkeypatch.setattr(Client, "frame", frame_on_content_change)
    replies = [reply] * 3 + ["note check", "ask 请确认"]
    client, requests = asyncio.run(exercise(monkeypatch, replies))
    assert client.commands == commands * 3
    assert len(requests) == 5
    assert [i for i, request in enumerate(requests) if hint in request] == [3]
    assert "tier=inspect" in requests[3] and "tier=cruise" in requests[4]


@pytest.mark.parametrize("direction", ["0 10", "-4 0"])
def test_moving_content_is_not_evidence_of_reaching_the_requested_page(monkeypatch, direction):
    replies = [f"scroll 500 500 {direction}"] * 6 + ["ask 请确认要找的章节"]
    client, requests = asyncio.run(exercise(monkeypatch, replies))
    assert len(requests) == 7
    assert "连续滚动" in requests[3] and "连续滚动" in requests[6]
    assert "tier=inspect" in requests[3] and "tier=cruise" in requests[6]
    assert "连续等待" not in requests[3] and "画面未变化" not in requests[3]
    assert "prev_receipt: scroll->dispatched_check_new_frame" in requests[6]
    assert client.commands == [f"scroll 320 200 {direction}"] * 6
    assert client.answers == ["请确认要找的章节"]


def test_scroll_advice_uses_the_requested_pixel_delta_without_rescaling_input(monkeypatch):
    replies = ["scroll 250 750 0 10"] * 3 + ["scroll 250 750 0 360"] * 3 + ["done ok"]
    client, requests = asyncio.run(exercise(monkeypatch, replies))
    assert client.commands == ["scroll 160 300 0 10"] * 3 + ["scroll 160 300 0 360"] * 3
    assert len(requests) == len(replies)
    assert "DX DY in pixels, positive right/down" in requests[0]
    assert "请求 DX=0 DY=10 像素" in requests[3]
    assert "请求 DX=0 DY=360 像素" in requests[6]
    assert "实际位移" in requests[3] and "翻页" in requests[3]
    assert all("请求 DX=" not in requests[i] for i in (0, 1, 2, 4, 5))


def test_reversal_and_new_utterance_reset_progress(monkeypatch):
    replies = ["scroll 500 500 0 2"] * 2 + ["scroll 500 500 0 -2", "done ok"]
    replies += ["wait 0", "wait 0", "done ok"] * 2
    client, requests = asyncio.run(exercise(monkeypatch, replies, utterances=3))
    assert len(requests) == len(replies)
    assert all("连续滚动" not in t and "连续等待" not in t for t in requests)
    assert client.answers == ["ok"] * 3


def test_last_observation_reports_a_limit_without_claiming_success(monkeypatch):
    # Static wait loop halts early via stall budget without leaking countdown prompts ("最后一步").
    client, requests = asyncio.run(exercise(monkeypatch, ["wait 0"] * 7, limit=7))
    assert len(requests) == 5
    assert all("最后一步" not in req for req in requests)
    assert len(client.answers) == 1
    assert "停滞" in client.answers[0] and "尚未确认" in client.answers[0] and "等待" in client.answers[0]
    assert not client.commands


def test_visible_change_resets_waits_but_compression_noise_does_not():
    progress = TaskProgress()
    wait = ActionCommand("wait", {"ms": 100}, raw="wait 100")
    source = _jpeg(320, 200, (34, 34, 34))
    for i, gray in enumerate([34, 35, 200, 201, 200, 201]):
        progress.observe(wait, source)
        source = _jpeg(320, 200, (gray, gray, gray))
        assert bool(progress.next_hint(source)) == (i == 5)


@pytest.mark.parametrize("outcome", ["refused", "missing", "frozen"])
def test_unconfirmed_input_takes_priority_over_progress_hints(monkeypatch, outcome):
    client, requests = asyncio.run(exercise(monkeypatch, ["scroll 500 500 0 5"] * 6, limit=1, outcome=outcome))
    assert client.commands == ["scroll 320 200 0 5"] and len(requests) == 1
    if outcome == "frozen":
        assert len(client.answers) == 1 and "步数上限" in client.answers[0]
        return
    expected = {
        "refused": "操作前目标画面发生变化，未执行该动作，已停止。",
        "missing": "未收到客户端执行回执，无法核实动作是否生效，为防误操作已停止。",
    }[outcome]
    assert client.answers == [expected]


def test_small_key_updates_are_distinct_but_a_real_return_is_a_cycle():
    progress = TaskProgress()
    states = []
    for i in range(8):
        grid = bytearray([96] * 1024)
        grid[8 * i : 8 * i + 8] = bytes([109] * 8)
        states.append(bytes(grid))
    progress.seed_initial_state(None, frame_luma=states[0])
    for before, after in zip(states, states[1:]):
        verdict = progress.evaluate_step(verbs=["key"], before_luma=before, after_luma=after)
        assert verdict.progressed and not verdict.is_cycle
        assert not progress.consume_inspect_flag()
    back = progress.evaluate_step(verbs=["key"], before_luma=states[-1], after_luma=states[0])
    assert back.is_cycle and back.stall_reason == "oscillation"


def test_key_updates_with_equal_luma_and_distinct_rgb_do_not_revisit():
    progress = TaskProgress()
    luma = bytes([76]) * 1024
    red, green = bytes((255, 0, 0)), bytes((0, 130, 0))
    before = red * 1024
    progress.seed_initial_state(None, frame_luma=luma, frame_rgb=before)
    for i in range(5, 31, 5):
        after = green * i + red * (1024 - i)
        verdict = progress.evaluate_step(
            verbs=["key"], before_luma=luma, after_luma=luma, before_rgb=before, after_rgb=after
        )
        assert verdict.progressed and not verdict.is_cycle
        before = after


def test_watchdog_inspects_once_per_stall_and_still_halts():
    progress = TaskProgress(stall_limit=6)
    a, b = bytes(1024), bytes([255]) * 1024
    for screen in (a, b):
        requests = []
        for _ in range(5):
            progress.evaluate_step(verbs=["key"], before_luma=screen, after_luma=screen)
            if request := progress.consume_inspect_flag():
                requests.append(request)
        assert requests == [("watchdog", None)]
        if screen == a:
            assert progress.evaluate_step(verbs=["key"], before_luma=a, after_luma=b).progressed
    assert progress.evaluate_step(verbs=["key"], before_luma=b, after_luma=b).should_halt


@pytest.mark.parametrize("channels", [1, 3])
def test_page_revisit_beyond_short_ring_tolerates_low_bit_and_clock_noise(channels):
    def grid(seed):
        return bytes((seed * 37 + i * 13) % 256 for i in range(1024 * channels))

    progress = TaskProgress(stall_limit=10, max_revisits_without_artifact=3)
    hub = ("Chrome", "Hub")
    before = grid(0)

    click = ActionCommand("click", {"x": 200, "y": 200}, raw="click 200 200")
    progress.seed_initial_state(
        None, page_key=hub, frame_luma=before[::channels], frame_rgb=before if channels == 3 else None
    )
    for visit in range(2):
        for k in range(1, 19):
            if k < 18:
                page = ("Chrome", f"Doc{visit}-{k}")
                after = grid(18 * visit + k)
            else:
                page = hub
                noisy = bytearray(grid(0))
                noisy[0] ^= 1
                if visit:
                    noisy[500 * channels] ^= 1
                    noisy[31 * channels] ^= 128
                after = bytes(noisy)
            progress.observe(click, b"", frame_luma=before[::channels])
            verdict = progress.evaluate_step(
                verbs=["click"],
                before_luma=before[::channels],
                after_luma=after[::channels],
                before_rgb=before if channels == 3 else None,
                after_rgb=after if channels == 3 else None,
                page_key=page,
            )
            before = after
            if visit == 0 or k < 18:
                assert verdict.progressed and not verdict.is_cycle
    assert verdict.is_cycle and verdict.stall_reason == "page_revisit"
    assert progress.consume_inspect_flag() == ("watchdog", None)
