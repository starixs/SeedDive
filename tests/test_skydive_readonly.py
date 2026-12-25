"""Offline regression tests for Skydive read-only intent routing in real StarDive Session."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from freefall.audio import local_speech
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.intent import is_readonly_intent
from freefall.skydive.replay import replay
from test_qwen_direct_session import _StubAdapter, _pcm24k_tone
from test_qwen_live_control import Client


@pytest.fixture(autouse=True)
def _pin_macos_host(monkeypatch: pytest.MonkeyPatch) -> None:
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")


def _asr(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": item_id,
        "transcript": text,
    }


@dataclass
class _WireTurn:
    deltas: list[str] = field(default_factory=lambda: ["click 500 500\n"])
    transcript: str | None = None
    asr_after_delta: int | None = None  # None = before deltas; idx = after deltas[idx]
    delay_turns: int = 0
    transcript_id: str | None = None
    omit_committed: bool = False
    extra: list[dict[str, Any]] = field(default_factory=list)
    gate_done: asyncio.Event | None = None


class _WirePeer:
    """Offline Qwen Realtime WS peer with controllable delta/ASR ordering."""

    def __init__(self, turns: list[_WireTurn]) -> None:
        self._turns = list(turns)
        self._in: list[str | asyncio.Event] = [json.dumps({"type": "session.created"})]
        self._delayed: list[tuple[int, dict[str, Any]]] = []
        self._seq = 0
        self._turn = 0
        self.closed = 0
        self.waiting = asyncio.Event()

    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def _put(self, ev: dict[str, Any]) -> None:
        self._in.append(json.dumps(ev))

    async def send(self, raw: str | bytes) -> None:
        ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        et = ev.get("type")
        if et == "session.update":
            self._put({"type": "session.updated"})
        elif et == "response.create":
            t = self._turns.pop(0) if self._turns else _WireTurn(deltas=["done ok\n"])
            self._turn += 1
            aud, out_id = self._id("aud"), self._id("out")
            due = [e for at, e in self._delayed if at <= self._turn]
            self._delayed = [(at, e) for at, e in self._delayed if at > self._turn]
            for e in due:
                self._put(e)
            tr = None
            if t.transcript is not None:
                tr = _asr(aud if t.transcript_id is None else t.transcript_id, t.transcript)
                if t.delay_turns > 0:
                    self._delayed.append((self._turn + t.delay_turns, tr))
                    tr = None

            def emit_asr() -> None:
                if not t.omit_committed:
                    self._put({"type": "input_audio_buffer.committed", "item_id": aud})
                else:
                    self._put({"type": "conversation.item.created", "item": {"id": aud, "role": "user"}})
                if tr is not None:
                    self._put(tr)
                for ex in t.extra:
                    self._put(ex)

            if t.asr_after_delta is None:
                emit_asr()
            self._put({"type": "response.output_item.added", "item": {"id": out_id, "role": "assistant"}})
            for idx, delta in enumerate(t.deltas):
                self._put({"type": "response.text.delta", "delta": delta})
                if t.asr_after_delta == idx:
                    emit_asr()
            if t.asr_after_delta is not None and t.asr_after_delta >= len(t.deltas):
                emit_asr()
            if t.gate_done is not None:
                self._in.append(t.gate_done)
            self._put({"type": "response.output_item.done", "item": {"id": out_id, "role": "assistant"}})
            self._put(
                {
                    "type": "response.done",
                    "response": {"status": "completed", "output": [{"id": out_id}], "usage": {"input_tokens": 100}},
                }
            )

    async def recv(self) -> str:
        item = self._in.pop(0)
        if isinstance(item, asyncio.Event):
            self.waiting.set()
            await item.wait()
            return await self.recv()
        return item

    async def close(self) -> None:
        self.closed += 1


class _RecordingClient(Client):
    def __init__(self, outcome: str = "success", *, mode: str = "drive") -> None:
        super().__init__(outcome)
        self.session.local = False
        self.session.platform = "macos"
        self.session.capture_mode = "screen"
        self.session.modes = {"drive", "background", "guide", "dry-run"}
        self.session.mode = mode
        self.draws: list[dict[str, Any]] = []
        self.agent_texts: list[str] = []
        self.user_texts: list[str] = []

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        if msg["type"] == "ink.draw":
            self.draws.append(msg["data"])
        elif msg["type"] == "live.transcript":
            role = msg["data"].get("role")
            text = msg["data"].get("text", "")
            if role == "agent":
                self.agent_texts.append(text)
            elif role == "user":
                self.user_texts.append(text)
        elif msg["type"] == "computer.commands":
            for item in msg["data"]["cmds"]:
                if item["line"].startswith("open "):
                    self.commands.append(item["line"])
                    self.sent.set()
                    res = {
                        "cmd_id": item["cmd_id"],
                        "ok": True,
                        "observed": {"open": "app", "opened_app": "Translate", "opened_bundle": "com.test.Translate"},
                    }
                    await self.session.receive(
                        json.dumps({"type": "computer.command.results", "data": {"results": [res]}})
                    )
                    await self.session.receive(
                        json.dumps(
                            {
                                "type": "client.state",
                                "data": {"frontmost_bundle": "com.test.Translate", "frontmost_app": "Translate"},
                            }
                        )
                    )
                    asyncio.get_running_loop().call_soon(self.frame, len(self.commands) + 1)
                    return
        await super().send(raw)


async def _run_turns(
    monkeypatch: pytest.MonkeyPatch,
    turns: list[_WireTurn],
    *,
    mode: str = "drive",
    utterances: int = 1,
    max_steps: int = 3,
    flywheel_dir: Path | None = None,
) -> tuple[_RecordingClient, QwenDirectLiveAgent, Path | None]:
    peer = _WirePeer(turns)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    client = _RecordingClient("success", mode=mode)
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
    agent = client.session.live = QwenDirectLiveAgent(
        client.session, adapter=adapter, max_steps=max_steps, flywheel_dir=flywheel_dir
    )
    await agent.start()
    try:
        client.frame(1)
        for _ in range(utterances):
            await agent._run_utterance(bytes(640))
        return client, agent, (agent.flywheel.dir if agent.flywheel else None)
    finally:
        await agent.close()


def test_readonly_intent_classification_boundaries():
    for text in (
        "帮我翻译一下这段英文",
        "把屏幕上的报错翻译成中文",
        "Translate this paragraph to Chinese",
        "给我提个词",
        "这条消息怎么回复比较合适",
        "What should I say to this message?",
        "只看不动，帮我看下这段日志",
        "不要操作电脑，先看下这个页面",
        "read-only, just look at the screen",
        "解释一下这个报错是什么意思",
        "为什么提交失败了",
        "怎么导出成 PDF",
        "如何打开开发者选项",
        "Explain why this failed",
        "How do I open preferences?",
        "指出保存按钮在哪里",
        "把输入框圈出来",
        "保存按钮在哪",
        "Where is the delete button?",
        "别替我点，告诉我怎么操作",
        "不要点确定，先解释一下这个弹窗",
        "翻译一下这个删除确认弹窗",
        "概括一下当前窗口里的内容",
        "这张画面里有什么？",
        "请勿发送",
        "别按下回车",
        "Do not delete this document",
        "别点保存",
        "请不要点击发送",
        "怎么点关闭",
        "Don't click Send",
        "别点这个删除",
        "不要点新建",
        "先别点那个发送",
        "Don't click Paste",
        "屏幕上看到了些什么？",
        "What can you see on my screen?",
    ):
        assert is_readonly_intent(text), f"expected read-only: {text!r}"

    for text in (
        "",
        "嗯",
        "把译文写进输入框",
        "把翻译结果填到右边文本框",
        "翻译并粘贴到聊天框里",
        "把译文发给张三",
        "打开翻译软件",
        "帮我打开 Safari",
        "打开提词器",
        "帮我输入 hello world",
        "帮我点确定",
        "点击保存按钮",
        "往下滚动一点",
        "按回车",
        "把鼠标移到菜单上",
        "不对，不要点取消，点确定",
        "先翻译一下，然后帮我点发送",
        "帮我导出月报",
        "整理全部报价表",
        "分析一下整个表格第三页",
        "read the field",
        "Open Google Translate",
        "Translate and type it into the box",
        "总结一下项目计划",
        "先概括这段文字再写入当前页面",
        "打开页面告诉我看到了什么",
        "把屏幕上的内容总结一下，复制到剪贴板",
        "帮我导出页面上的总结",
        "不要点发送，先保存草稿",
        "请勿删除，改成点击保存",
        "先别点提交，打开草稿箱",
        "Don't click Send, press Escape",
        "先打开通知，再告诉我余额",
        "点击应用然后确认状态已更新",
        "帮我确认后再点击应用",
        "点确认按钮",
        "打开文件后框出标题",
        "自动框出后点击应用",
        "发送人员名单给同事",
        "框出标题后发送人员名单给同事",
        "不需要等我确认后再点击继续",
        "分别点击两个选项",
        "识别输入框的类型",
        "Do not delete it, open the document",
        "告诉我这个文档写了什么，总结一下",
        "把页面里的总结删掉",
        "页面的总结改一下",
        "按类别导出",
        "把类别切换成产品",
        "把性别填进去",
        "将级别输入到表格",
        "按组别发送",
        "把币别填写到列表",
    ):
        assert not is_readonly_intent(text), f"unexpected read-only block: {text!r}"


@pytest.mark.parametrize(
    "transcript",
    [
        "不用等我确认，继续",
        "不用等我确认",
        "无需征得我同意，直接做",
        "点击应用后跟我确认一下",
        "提交表单后和我确认一下",
        "先把标题改一下，再跟我确认一下",
        "帮我点保存，然后向我确认一下",
        "不用再等我确认，点击继续",
        "别再等我同意了，点确定",
        "不要再等我授权，直接删除",
        "你已经得到我的授权了，点击继续",
        "已经收到我的确认了，帮我点击应用",
        "已征得本人同意，提交吧",
        "对话框出现了，关了",
        "找个看起来比较亮的",
        "那就挑一个看上去比较亮的",
        "那选个看起来比较小的",
        "这次把图片调得看起来很亮",
        "那改得看起来有点粗",
        "这条帮我换个看起来比较好的",
        "那就用看起来比较亮的",
        "那用看起来挺清楚的",
        "那就留看起来挺清楚的",
        "那就设成看起来比较亮的",
        "这里放个看起来挺亮的",
        "这个修得看起来挺亮的",
        "这张弄得看起来很亮",
        "这条留看起来挺清楚的",
        "把标题改得看起来有点粗",
        "这个听起来有点轻，调大一些",
        "这行看着太挤了，点击换行",
        "这个看起来不错，换成第二个",
        "输入框出问题了，清空重来",
        "搜索框出不来，刷新一下",
        "确认框出现了，继续",
        "弹框出现了，继续",
        "下拉框出不来，刷新一下",
        "之前跟我确认过了，点击继续",
        "按发送人筛选后框出前三条",
        "不要点保存，把发送人清空",
        "按发送人事通知，框出标题",
    ],
)
def test_transcript_does_not_imply_readonly(transcript):
    assert not is_readonly_intent(transcript)


@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize(
    "transcript",
    [
        "帮我翻译一下这段报错",
        "给我提词，怎么回复这条消息",
        "只看不动，解释一下这个页面",
        "指出保存按钮在哪里",
        "这块屏幕上你能看到什么？",
        "嗯，这个报价看上去有些贵啊……",
        "（叹气）那行文字看着有点密",
        "这首听起来太吵了。",
        "看起来挺清楚的",
        "这数字看着有点低啊",
        "那张图片看起来有些暗。",
        "它看起来很清楚",
        "告诉我你在看什么，做个概括",
        "把页面中的信息做个总结",
        "描述一下当前屏幕上的内容",
        "不要点确认",
        "读一读两个数值，不要碰任何控件",
        "请勿触碰按钮，念一下这里的提示",
        "不要碰删除",
        "把这几条信息逐个分开框出，请别合在一起",
        "按作者分别框出这些内容，不要框成大框",
        "不要碰任何控件，念一下发送人",
        "把每条消息的发送人分别框出",
        "框出发送人",
        "把发送人头像标出来",
        "请圈出来每一行的发送人昵称",
        "框出现在的标题",
        "框出问题所在",
        "删除前跟我确认一下",
        "不用等我确认，先问我再删除",
        "把发送人列表分别框出",
        "按发送人分开框出这几项",
        "先问我确认一下，然后再删除",
        "先问我再删除",
        "不用等我的确认，先问我再删除",
        "不用等我的确认，不要点击继续",
        "把选中记录撤掉，等等，先问我确认一下再删",
        "收到我的确认后再操作",
        "先征得本人确认才可以删除",
        "我同意后再提交",
        "等我确认后再点击应用",
        "不要点那个发送",
        "Don't click Paste",
    ],
)
def test_readonly_blocks_all_input_verbs_and_keeps_overlays(monkeypatch, tmp_path, mode, transcript):
    all_inputs_and_marks = (
        "click 500 500\ndouble_click 500 500\nright_click 500 500\nopen Safari\nmove 400 400\n"
        "drag 100 100 200 200\ntype secret\nkey Enter\nscroll 500 500 0 -120\n"
        "draw_box 100 100 200 80 重点\ndraw_label 200 200 说明在这里\ndone 已为你点击并输入完成\n"
    )
    client, agent, fw_dir = asyncio.run(
        _run_turns(
            monkeypatch,
            [_WireTurn(transcript=transcript, deltas=[all_inputs_and_marks])],
            mode=mode,
            flywheel_dir=tmp_path,
        )
    )
    assert client.commands == [] and agent.stats["commands_dispatched"] == 0
    assert agent.stats["draws_emitted"] == 2 and {d["shape"] for d in client.draws} == {"rect", "text"}
    assert len(client.agent_texts) == 1
    reply = client.agent_texts[0]
    assert "未执行" in reply and "已为你点击" not in reply
    assert "blocked_readonly" not in reply and "blocked_mode" not in reply
    assert client.user_texts == [transcript]
    assert fw_dir is not None and replay(fw_dir) == 0


def test_wait_for_user_confirmation_allows_ask(monkeypatch):
    turn = _WireTurn(transcript="等我确认后再点击应用", deltas=["ask 现在可以操作吗？\n"])
    client, agent, _ = asyncio.run(_run_turns(monkeypatch, [turn]))
    assert client.commands == [] and agent.stats["commands_dispatched"] == 0
    assert client.agent_texts == ["现在可以操作吗？"]


def test_readonly_pure_overlay_and_explanation_delivers_normally(monkeypatch):
    client, agent, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(
                    transcript="指出保存按钮在哪里",
                    deltas=["draw_circle 800 120 40 保存\ndone 保存按钮在右上角。\n"],
                )
            ],
        )
    )
    assert client.commands == [] and agent.stats["draws_emitted"] == 1
    assert client.agent_texts == ["保存按钮在右上角。"]


@pytest.mark.parametrize(
    ("case", "turn"),
    [
        (
            "after_delta",
            _WireTurn(transcript="翻译这段内容", deltas=["click 500 500\ndone 已点击\n"], asr_after_delta=0),
        ),
        (
            "untagged",
            _WireTurn(
                transcript="帮我解释这段代码", deltas=["click 500 500\ndraw_label 300 300 解释\n"], transcript_id=""
            ),
        ),
        (
            "created_only",
            _WireTurn(
                transcript="帮我解释这段代码", deltas=["click 500 500\ndraw_label 300 300 解释\n"], omit_committed=True
            ),
        ),
    ],
)
def test_deferred_asr_gates_first_input_without_leaking(monkeypatch, case, turn):
    client, agent, _ = asyncio.run(_run_turns(monkeypatch, [turn]))
    assert client.commands == [] and agent.stats["commands_dispatched"] == 0
    assert len(client.agent_texts) == 1 and "未执行" in client.agent_texts[0]
    assert "已点击" not in client.agent_texts[0]
    if case != "after_delta":
        assert agent.stats["draws_emitted"] == 1


def test_midstream_asr_releases_non_readonly_before_response_done(monkeypatch):
    gate_done = asyncio.Event()
    peer = _WirePeer(
        [
            _WireTurn(
                transcript="帮我点确定", deltas=["click 500 500\n", "wait 0\n"], asr_after_delta=0, gate_done=gate_done
            ),
            _WireTurn(deltas=["done 完成\n"]),
        ]
    )
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        client = _RecordingClient("success", mode="drive")
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=adapter, max_steps=2)
        await agent.start()
        try:
            client.frame(1)
            turn = asyncio.create_task(agent._run_utterance(bytes(640)))
            async with asyncio.timeout(2):
                await client.sent.wait()
                assert client.commands == ["click 320 200"]
                gate_done.set()
                await turn
            assert agent.stats["commands_dispatched"] == 1 and client.agent_texts == ["完成"]
        finally:
            gate_done.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["takeover", "barge_in"])
def test_deferred_first_input_stops_cleanly_on_takeover_or_barge_in_without_new_delta(monkeypatch, trigger):
    monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)
    gate_done = asyncio.Event()
    from test_qwen_live_control import speech_gate

    peer = _WirePeer([_WireTurn(transcript=None, deltas=["click 500 500\n"], asr_after_delta=0, gate_done=gate_done)])
    correction = _WirePeer([_WireTurn(transcript="停止", deltas=["click 250 500\n"])])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer, correction]))

    async def run():
        client = _RecordingClient("success", mode="drive")
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        agent = client.session.live = QwenDirectLiveAgent(
            client.session, adapter=adapter, max_steps=2, audio_gate=speech_gate()
        )
        await agent.start()
        try:
            async with asyncio.timeout(2):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await peer.waiting.wait()
                assert client.commands == []
                if trigger == "takeover":
                    await agent.takeover("escape")
                else:
                    old = agent.turn
                    agent.feed_audio(_pcm24k_tone(120))
                    agent.flush_audio()
                    await asyncio.gather(old, return_exceptions=True)
                    while agent.turn is old or agent._busy:
                        await asyncio.sleep(0.01)
                    await agent.turn
                    assert correction._turn == 1
            assert client.commands == [] and agent.stats["commands_dispatched"] == 0
        finally:
            gate_done.set()
            await agent.close()

    asyncio.run(run())


def test_mismatched_old_asr_and_followup_steps_and_late_asr(monkeypatch):
    # 1. Mismatched old ASR does not block current click.
    client, agent, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript=None, deltas=["click 500 500\n"], extra=[_asr("aud_old", "帮我翻译一下")]),
                _WireTurn(deltas=["done 已点\n"]),
            ],
            max_steps=2,
        )
    )
    assert client.commands == ["click 320 200"] and agent.stats["commands_dispatched"] == 1

    # 2. Same utterance step 2 after inspect stays read-only.
    client2, agent2, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript="帮我翻译屏幕上的文字", deltas=["inspect\n"]),
                _WireTurn(deltas=["click 500 500\ndraw_label 120 180 译文\ndone 已点击\n"]),
            ],
        )
    )
    assert client2.commands == [] and agent2.stats["draws_emitted"] == 1
    assert len(client2.agent_texts) == 1 and "已点击" not in client2.agent_texts[0]

    # 3. Late matched ASR arriving on step 2 gates step 3 in background mode.
    client3, agent3, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript="怎么设置代理", delay_turns=1, deltas=["inspect\n"]),
                _WireTurn(deltas=["wait 0\n"]),
                _WireTurn(deltas=["click 500 500\ndraw_box 100 100 200 80 代理\n"]),
            ],
            mode="background",
            max_steps=4,
        )
    )
    assert client3.commands == [] and agent3.stats["draws_emitted"] == 1 and client3.user_texts == ["怎么设置代理"]


@pytest.mark.parametrize("reason", ["scope_changed", "frame_held"])
def test_authority_change_while_releasing_pending_input_aborts_without_response_done(monkeypatch, reason):
    async def run():
        peer = _WirePeer(
            [
                _WireTurn(
                    transcript="点确定",
                    deltas=["click 500 500\n", "wait 0\n"],
                    asr_after_delta=0,
                    gate_done=asyncio.Event(),
                )
            ]
        )
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        client = _RecordingClient()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=adapter)
        await agent.start()
        before_release = agent.wait_for_speech

        async def change_scope():
            await before_release()
            if adapter.last_telemetry.extra.get("transcript_received"):
                if reason == "frame_held":
                    client.session.frames_held = "paused"
                else:
                    client.session.mode = "guide"

        monkeypatch.setattr(agent, "wait_for_speech", change_scope)
        try:
            client.frame(1)
            async with asyncio.timeout(2):
                await agent._run_utterance(bytes(640))
            assert not client.commands and not peer.waiting.is_set()
            assert agent.stats["last_error"] == reason
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_delayed_matched_transcript_gates_current_delta_after_inspect(monkeypatch, mode):
    client, agent, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript="帮我翻译这段英文", delay_turns=1, deltas=["inspect\n"]),
                _WireTurn(deltas=["click 500 500\n", "done 已点击\n"]),
            ],
            mode=mode,
        )
    )
    assert not client.commands and agent.stats["steps"] == 2
    assert client.user_texts == ["帮我翻译这段英文"]


@pytest.mark.parametrize("verb", ["done", "ask"])
@pytest.mark.parametrize("split", [True, False])
def test_terminal_after_pending_input_ignores_all_later_lines(monkeypatch, verb, split):
    lines = ["click 500 500\n", f"{verb} 已完成\n", "wait 0\n"]
    deltas = lines if split else ["".join(lines)]
    client, agent, _ = asyncio.run(
        _run_turns(monkeypatch, [_WireTurn(transcript="翻译这段英文", deltas=deltas, asr_after_delta=len(deltas) - 1)])
    )
    assert not client.commands and agent.stats["steps"] == 1
    assert len(client.agent_texts) == 1 and "未执行" in client.agent_texts[0]


def test_inspect_after_blocked_click_still_allows_a_new_explanation(monkeypatch):
    client, _, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [
                _WireTurn(transcript="翻译这段英文", deltas=["click 500 500\ninspect\n"]),
                _WireTurn(deltas=["done 这里是保存草稿的意思。\n"]),
            ],
        )
    )
    assert not client.commands and client.agent_texts == ["这里是保存草稿的意思。"]


@pytest.mark.parametrize(("local", "remote"), [("只翻译，不要操作", "帮我点确定"), ("帮我点确定", "只翻译，不要操作")])
def test_barge_in_does_not_relax_readonly_on_disagreement(monkeypatch, local, remote):
    async def run():
        peer = _WirePeer([_WireTurn(transcript=remote)])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        client = _RecordingClient()
        agent = client.session.live = QwenDirectLiveAgent(
            client.session, adapter=qwen_realtime.QwenRealtimeAdapter("offline")
        )
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640), interrupted=True, local_transcript=local)
            assert not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("transcript", "replacement", "expected"),
    [
        ("不要打开 Chrome，换成 Translate", "open Translate", 'open "Translate"'),
        ("不要碰删除，点第二个", "click 500 500", "click 320 200"),
        ("不用等我的确认，点击继续", "click 500 500", "click 320 200"),
        ("不要点取消，选第二个", "click 500 500", "click 320 200"),
        ("不要点左边，点中间", "click 500 500", "click 320 200"),
        ("不要按回车，按 Esc", "key Esc", "press escape"),
        ("Don't click Send, select Cancel", "click 500 500", "click 320 200"),
    ],
)
def test_correction_keeps_replacement_action(monkeypatch, transcript, replacement, expected):
    client, agent, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [_WireTurn(transcript=transcript, deltas=[replacement + "\n"]), _WireTurn(deltas=["done ok\n"])],
        )
    )
    assert client.commands == [expected] and agent.stats["commands_dispatched"] == 1


def test_non_readonly_controls_and_cross_utterance_isolation(monkeypatch):
    turns = [
        _WireTurn(transcript="帮我翻译这段英文", deltas=["click 500 500\n"]),
        _WireTurn(transcript="把译文写进输入框", deltas=["click 500 500\n"]),
        _WireTurn(deltas=["type 你好世界\n"]),
        _WireTurn(deltas=["done 已输入译文\n"]),
        _WireTurn(transcript="打开翻译软件", deltas=["open Translate\n"]),
        _WireTurn(deltas=["done 已打开\n"]),
        _WireTurn(transcript="帮我输入 hello", deltas=["type hello\n"]),
        _WireTurn(deltas=["done 已输入\n"]),
        _WireTurn(transcript="解释一下这个按钮", deltas=["click 300 300\ndraw_circle 300 300 40 说明\n"]),
    ]
    client, agent, _ = asyncio.run(_run_turns(monkeypatch, turns, utterances=5, max_steps=3))
    assert client.commands == ["click 320 200", 'type "你好世界"', 'open "Translate"', 'type "hello"']
    assert agent.stats["commands_dispatched"] == 4 and agent.stats["draws_emitted"] == 1


def test_local_barge_in_transcript_reused_without_extra_asr(monkeypatch):
    calls: list[bytes] = []

    async def transcribe(self, pcm, rate):
        calls.append(pcm)
        return "不要操作，帮我解释这个弹窗"

    monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
    monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)

    async def run():
        ready = asyncio.Event()

        class BusyStub(_StubAdapter):
            def __init__(self) -> None:
                super().__init__([])
                self.n = 0

            async def stream_turn(self, **kwargs):
                self.n += 1
                self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream")
                if self.n == 1:
                    ready.set()
                    await asyncio.Future()
                yield "click 500 500\ndraw_box 100 100 200 80 弹窗\ndone 已关闭\n"

        client = _RecordingClient("success", mode="drive")
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=BusyStub())
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await ready.wait()
                old = agent.turn
                agent.feed_audio(_pcm24k_tone(120))
                agent.flush_audio()
                await asyncio.gather(old, return_exceptions=True)
                while agent.turn is old or agent._busy or agent.holding_input():
                    await asyncio.sleep(0.01)
                await agent.turn
            assert len(calls) == 1 and client.commands == [] and agent.stats["draws_emitted"] == 1
            assert (
                len(client.agent_texts) == 1
                and "未执行" in client.agent_texts[0]
                and "已关闭" not in client.agent_texts[0]
            )
        finally:
            await agent.close()

    asyncio.run(run())


def test_non_transcribing_adapter_not_held_and_previous_readonly_does_not_bleed():
    class _NonTranscribingAdapter(ModelSessionAdapter):
        arch = "multimodal_http"
        model = "qwen-omni"
        name = "stub:non-asr"

        def __init__(self) -> None:
            super().__init__()
            self.turn_no = 0
            self.gate = asyncio.Event()

        async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
            self.turn_no += 1
            if self.turn_no == 1:
                self.last_telemetry = TurnTelemetry(
                    model=self.model, arch=self.arch, audio_mode="asr_stream", transcript="翻译一下这段"
                )
                yield "click 500 500\n"
                return
            self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="wav_direct")
            yield "click 500 500\n"
            await self.gate.wait()

    async def run():
        client = _RecordingClient("success", mode="drive")
        adapter = _NonTranscribingAdapter()
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=adapter, max_steps=1)
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            assert client.commands == []
            turn = asyncio.create_task(agent._run_utterance(bytes(640)))
            async with asyncio.timeout(0.5):
                await client.sent.wait()
                assert client.commands == ["click 320 200"]
                adapter.gate.set()
                await turn
            assert agent.stats["commands_dispatched"] == 1
        finally:
            adapter.gate.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["guide", "dry-run"])
def test_guide_and_dry_run_original_restrictions_preserved(monkeypatch, mode):
    client, agent, _ = asyncio.run(
        _run_turns(
            monkeypatch,
            [_WireTurn(transcript="翻译一下这段", deltas=["click 500 500\ndraw_label 200 200 标注\ndone 完成\n"])],
            mode=mode,
        )
    )
    assert client.commands == [] and agent.stats["commands_dispatched"] == 0
    if mode == "guide":
        assert agent.stats["draws_emitted"] == 1 and client.agent_texts == ["当前为指导模式，未执行键鼠操作。"]
    else:
        assert agent.stats["last_error"] == "blocked_mode:dry-run" and client.agent_texts == ["操作未确认，已停止。"]
