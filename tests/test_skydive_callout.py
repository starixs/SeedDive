"""Offline tests for Skydive callout and overlay primitives across Mac and Windows."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import jsonschema
import pytest

from freefall.config import Config, RAIXIS_SKYDIVE
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server import windows_ui
from freefall.server.session import HEADER, NoModel, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand, parse_dsl_line, parse_dsl_text
from freefall.skydive.runtime import SkydiveRuntime
from freefall.types import Frame
from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg
from test_qwen_live_control import Client
from test_skydive_core import _FakeAdapter, _FakeEnv

VALIDATOR = jsonschema.Draft202012Validator(
    json.loads(
        (Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json").read_text(encoding="utf-8")
    )
)
# Shapes accepted by the legacy Windows desktop ink handler (pre-DComp WS ink.norm1000).
WINDOWS_INK_SHAPES = {
    "clear",
    "erase",
    "highlight",
    "box",
    "rect",
    "ellipse",
    "line",
    "arrow",
    "point",
    "circle",
    "ring",
    "text",
    "label",
}


class _ChunkedAdapter(ModelSessionAdapter):
    arch, model, name = "realtime_ws", "qwen3.8-omni-flash-realtime", "stub:chunked"

    def __init__(self, chunks: list[str], *, error: str = "", cancel_after: int | None = None, on_cancel=None) -> None:
        super().__init__()
        self._chunks, self._error, self._cancel_after, self._on_cancel = list(chunks), error, cancel_after, on_cancel

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream")
        for idx, chunk in enumerate(self._chunks, 1):
            if cancel_event is not None and cancel_event.is_set():
                self.last_telemetry.cancelled = True
                return
            yield chunk
            if self._cancel_after == idx and self._on_cancel is not None:
                await self._on_cancel()
                if cancel_event is not None and cancel_event.is_set():
                    self.last_telemetry.cancelled = True
                    return
        if self._error:
            self.last_telemetry.error = self._error


def _mac_session(mode: str = "drive"):
    holder: list[Session | None] = [None]
    ws = _FakeWS(holder)
    s = holder[0] = Session(Config(stt="none"), ws)
    s.mode = mode
    s.modes.add(mode)
    return s, ws


def _windows_session(monkeypatch, mode: str = "drive"):
    s = Client("success").session
    s.platform, s.owner, s.desktop, s.mode = "windows", True, windows_ui, mode
    s.modes.add(mode)
    s.brain = partial(s.brain, model=NoModel())
    s.cfg.provider, s.voice_session_id = "raixis:test", "offline"
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(windows_ui, "ask_ui", ask)
    s.ws.send = AsyncMock()
    return s, ask


def _valid_inks(messages: list[dict]) -> list[dict]:
    inks = [m for m in messages if m.get("type") == "ink.draw"]
    for msg in inks:
        VALIDATOR.validate(msg)
    return inks


def test_overlay_and_callout_parsing():
    assert parse_dsl_line('callout 420 280 tone=warn "请先核对价格"') == ActionCommand(
        "callout",
        {"x": 420, "y": 280, "tone": "warn", "text": "请先核对价格"},
        raw='callout 420 280 tone=warn "请先核对价格"',
    )
    assert parse_dsl_line('callout 420, 280 "默认提示"').args == {
        "x": 420,
        "y": 280,
        "tone": "info",
        "text": "默认提示",
    }
    assert parse_dsl_line('callout 420 280 "后缀选项" tone=ok').args == {
        "x": 420,
        "y": 280,
        "tone": "ok",
        "text": "后缀选项",
    }
    assert (
        parse_dsl_line('callout 420 280 tone=error "路径 C:\\\\tmp\\n点击\\"保存\\""').args["text"]
        == '路径 C:\\tmp\n点击"保存"'
    )
    assert parse_dsl_line('box 100 200 300 40 tone=ok "确认"').args == {
        "x": 100,
        "y": 200,
        "w": 300,
        "h": 40,
        "label": "确认",
        "tone": "ok",
    }
    assert parse_dsl_line('circle 500 500 60 tone=warn "看这里"').args == {
        "x": 500,
        "y": 500,
        "r": 60,
        "label": "看这里",
        "tone": "warn",
    }
    assert parse_dsl_line('arrow 100 200 400 300 tone=info "点这"').args == {
        "x1": 100,
        "y1": 200,
        "x2": 400,
        "y2": 300,
        "label": "点这",
        "tone": "info",
    }
    assert parse_dsl_line("line 10 20 300 400").args == {"x1": 10, "y1": 20, "x2": 300, "y2": 400}
    assert parse_dsl_line('draw_label 100 200 "旧标注"').args == {"x": 100, "y": 200, "text": "旧标注"}


@pytest.mark.parametrize(
    "line",
    [
        "spotlight 100 100 200 200",
        'replace_text @1 "译文"',
        'mindmap 100 100 "节点"',
        "slider 100 100 0 100",
        'card 420 280 "卡片"',
        "callout 420 280",
        "callout 420 280 tone=warn",
        'callout 420 280 tone=warn "   "',
        'draw_label 420 280 ""',
        'callout 420 280 tone=bogus "文字"',
        'callout 420 280 color=#ff6600 "文字"',
        'callout 420 280 color=orange "文字"',
        'callout 420 280 icon=star.fill "文字"',
        'callout 420 280 keep "文字"',
        'callout 420 280 @badge1 "文字"',
        'callout 420 280 tone=warn tone=info "文字"',
        'callout 420 280 "文字" 多余',
        'box 100 200 300 40 width=4 "按钮"',
        "clear extra",
        'callout -1 280 "越界"',
        'callout 420 1001 "越界"',
        'callout 420.5 280 "小数"',
        'callout 420 280 tone=warn "未闭合',
        'callout 420 280 tone=warn "转义未闭合\\"',
        'callout 420 280 "bad\x00char"',
        'type "未闭合输入',
        'type "hello" into the search box',
        "Type the password here",
        'key "cmd+a',
        "Press Enter to confirm",
    ],
)
def test_reject_unsupported_bad_params_and_input_leaks(line):
    assert parse_dsl_line(line) is None


@pytest.mark.parametrize(
    "invalid",
    [
        'type "unclosed',
        "输入 “没有结束",
        'type "quoted" inside the input field',
        'type "quoted" then press Return',
        'type "quoted" and click Submit',
        'type "quoted" 到搜索框',
        "type 'can't stop' into a text field",
        "type “quoted”，然后按回车",
    ],
)
def test_leading_quote_is_not_a_fallback_for_prose_or_broken_literals(invalid):
    assert parse_dsl_line(invalid) is None


def test_streamed_unclosed_type_does_not_execute_following_commands():
    from freefall.skydive.dsl import DSLStreamParser

    parser = DSLStreamParser()
    events = []
    for chunk in ("ty", "pe “abc", "\nclick 100 200\n", "type still inside”\n", "done ok\n"):
        events.extend(parser.feed(chunk))
    events.extend(parser.finish())
    assert [e.command.verb for e in events if e.kind == "ready"] == ["done"]
    assert any(e.verb == "type" and e.kind == "cancelled" for e in events)
    assert parse_dsl_line('type "hello" world').args == {"text": '"hello" world'}
    assert parse_dsl_line("type 'can't stop'").args == {"text": "'can't stop'"}
    assert parse_dsl_line('type "type into the search box"').args == {"text": "type into the search box"}


def test_unclosed_quote_never_leaks_following_lines_as_click_or_type():
    assert parse_dsl_text(
        'callout 420 280 tone=warn "第一行说明\nclick 500 500\ntype secret"\nbox 100 200 300 40 "安全标注"\n'
    ) == [
        ActionCommand(
            "draw_box",
            {"x": 100, "y": 200, "w": 300, "h": 40, "label": "安全标注"},
            raw='box 100 200 300 40 "安全标注"',
        )
    ]
    assert parse_dsl_text('callout 420 280 tone=warn "第一行\n点"保存"按钮\nclick 500 500\n') == []
    assert parse_dsl_text('callout 420 280 tone=warn "第一行\n点"保存"按钮"\nbox 100 200 300 40 "恢复"\n') == [
        ActionCommand(
            "draw_box", {"x": 100, "y": 200, "w": 300, "h": 40, "label": "恢复"}, raw='box 100 200 300 40 "恢复"'
        )
    ]
    assert parse_dsl_text('callout 420 280 tone=warn "点击"保存"\nclick 500 500\n') == []
    assert parse_dsl_text('callout 420 280 text="第一行\nclick 500 500\n') == []
    assert parse_dsl_text('card 420 280 "第一行\nclick 500 500\n') == []
    assert parse_dsl_text('callout 1200 280 "越界且未闭合\nclick 500 500\ntype secret\n') == []
    assert parse_dsl_text('callout 420 280 "转义未闭合\\"\nclick 500 500\n') == []
    assert parse_dsl_text('type "未闭合\nclick 500 500\n') == []
    assert parse_dsl_text("I'm ready.\n这是 Bob’s 页面，点击“保存”按钮\nUsers' settings:\nclick 500 500\n") == [
        ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500")
    ]
    assert parse_dsl_text("type don't\ndraw_label 100 200 “旧标注”\ndone 'ok'\n") == [
        ActionCommand("type", {"text": "don't"}, raw="type don't"),
        ActionCommand("draw_label", {"x": 100, "y": 200, "text": "旧标注"}, raw="draw_label 100 200 “旧标注”"),
        ActionCommand("done", {"text": "ok"}, raw="done 'ok'"),
    ]


def test_streamed_callout_tones_and_escapes_mac_and_windows(monkeypatch):
    chunks = [
        "call",
        "out ",
        "420 2",
        "80 ",
        "ton",
        "e=wa",
        "rn ",
        '"',
        "请先",
        "检查\\",
        '"保存\\',
        '"\\',
        "n第二",
        '行"\n',
        'callout 100 200 tone=info "信息"\n',
        'callout 100 200 tone=error "错误"\n',
        'callout 100 200 tone=ok "完成"\n',
        'callout 100 200 tone=note "批注"\n',
        'callout 300 400 "路径 C:\\',
        '\\n不是换行"\n',
        'box 100 200 300 100 tone=ok "目标"\n',
        "done ok\n",
    ]
    expected_texts = [
        ("#d97706", "⚠ 请先"),
        ("#d97706", "⚠ 请先检查"),
        ("#d97706", '⚠ 请先检查"保存'),
        ("#d97706", '⚠ 请先检查"保存"'),
        ("#d97706", '⚠ 请先检查"保存"\n第二'),
        ("#d97706", '⚠ 请先检查"保存"\n第二行'),
        ("#2563eb", "信息"),
        ("#dc2626", "✕ 错误"),
        ("#16a34a", "✓ 完成"),
        ("#475569", "批注"),
        ("#2563eb", "路径 C:"),
        ("#2563eb", "路径 C:\\n不是换行"),
    ]

    async def run():
        s_mac, ws = _mac_session("drive")
        s_win, ask = _windows_session(monkeypatch, "drive")
        a_mac = s_mac.live = QwenDirectLiveAgent(s_mac, adapter=_ChunkedAdapter(chunks), stream_dsl_deltas=True)
        a_win = s_win.live = QwenDirectLiveAgent(s_win, RAIXIS_SKYDIVE, stream_dsl_deltas=True)
        a_win.adapter = _ChunkedAdapter(chunks)
        assert "callout" in a_mac.context.system_prompt
        await a_mac.start()
        await a_win.start()
        try:
            s_mac.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            f = s_win.ring.push(
                Frame(_jpeg(640, 360), 640, 360, s_win.clock.now(), meta={"region": [-1280, 0, 1280, 720]})
            )
            await a_mac._run_utterance(bytes(640))
            await a_win._run_utterance(bytes(640))

            inks = _valid_inks(ws.messages)
            mac_texts = [m["data"] for m in inks if m["data"]["shape"] == "text"]
            mac_rects = [m["data"] for m in inks if m["data"]["shape"] == "rect"]
            assert [(d["color"], d["params"]["text"]) for d in mac_texts] == expected_texts
            assert mac_texts[0]["params"]["x"] == 420 and mac_texts[0]["params"]["y"] == 140
            assert all(set(d["params"]) == {"x", "y", "text"} and d["frame_seq"] == 1 for d in mac_texts)
            assert mac_rects == [
                {
                    "shape": "rect",
                    "params": {"x": 100, "y": 100, "w": 300, "h": 50, "label": "目标"},
                    "frame_seq": 1,
                    "color": "#16a34a",
                    "ttl_ms": 8000,
                }
            ]
            assert not any(m.get("type") == "computer.commands" for m in ws.messages)

            calls = [c.kwargs for c in ask.await_args_list]
            assert all(c["shape"] in WINDOWS_INK_SHAPES for c in calls)
            win_texts = [c for c in calls if c["shape"] == "text"]
            win_rects = [c for c in calls if c["shape"] == "rect"]
            assert [(c["args"]["color"], c["args"]["text"]) for c in win_texts] == expected_texts
            # Each partial word replaces the previous one. Distinct lines at
            # the same coordinates must still have independent lifetimes.
            names = [c["args"].get("id") for c in win_texts]
            assert names[0] and names[:6] == [names[0]] * 6
            assert names[-1] and names[-2] == names[-1] != names[0]
            assert win_texts[0]["region"] == [-1280, 0, 1280, 720] and win_texts[0]["seq"] == f.seq
            assert win_rects[0]["args"] == {"x": 64, "y": 72, "w": 192, "h": 36, "label": "目标", "color": "#16a34a"}
            ws_types = [json.loads(c.args[0])["type"] for c in s_win.ws.send.await_args_list]
            assert "ink.draw" not in ws_types and "computer.commands" not in ws_types
        finally:
            await a_mac.close()
            await a_win.close()

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("visible", [False, True])
def test_windows_ink_skips_segments_that_round_to_one_pixel(monkeypatch, streaming, visible):
    def show(*_, shape, args, **geometry):
        # RawDrawEvent rejects a line that has no extent on the capture.
        return shape != "line" or (args["x1"], args["y1"]) != (args["x2"], args["y2"])

    async def run():
        s, ask = _windows_session(monkeypatch)
        ask.side_effect = show
        chunks = ["draw_ink 100 101 100 102 "]
        if visible:
            chunks += ["200 201 200 202 ", "300 301 300 302 "]
        chunks.append("\ndone ok\n")
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_SKYDIVE, stream_dsl_deltas=streaming)
        agent.adapter = _ChunkedAdapter(chunks)
        await agent.start()
        try:
            s.ring.push(Frame(_jpeg(1280, 720), 1280, 720, s.clock.now(), meta={"region": [-1280, 0, 1280, 720]}))
            await agent._run_utterance(bytes(640))
            expected = [dict(x1=128, y1=73, x2=256, y2=145), dict(x1=256, y1=145, x2=384, y2=217)] if visible else []
            assert [(c.kwargs["shape"], c.kwargs["args"]) for c in ask.await_args_list] == [
                ("line", segment) for segment in expected
            ]
            assert agent.stats["draws_emitted"] == len(expected)
            assert agent.stats["last_error"] == ("" if visible else "draw_failed")
            assert not agent._streaming_ink_active
        finally:
            await agent.close()

    asyncio.run(run())


def test_failed_windows_ink_segment_never_replays_the_line(monkeypatch):
    async def run():
        s, ask = _windows_session(monkeypatch)
        chunks = ["draw_ink 100 100 200 200 300 300 ", "400 400 ", "500 500\ndone ok\n"]
        agent = s.live = QwenDirectLiveAgent(s, RAIXIS_SKYDIVE, stream_dsl_deltas=True)
        agent.adapter = _ChunkedAdapter(chunks)
        ask.side_effect = lambda *a, **kw: kw["shape"] != "line" or kw["args"]["x1"] != 128
        await agent.start()
        try:
            s.ring.push(Frame(_jpeg(640, 360), 640, 360, s.clock.now(), meta={"region": [0, 0, 640, 360]}))
            await agent._run_utterance(bytes(640))
            sent = [c.kwargs for c in ask.await_args_list]
            assert [msg["shape"] for msg in sent] == ["line", "line", "clear"]
            assert [msg["args"]["x1"] for msg in sent[:2]] == [64, 128]
            assert agent.stats["last_error"] == "draw_failed"
            assert not agent._streaming_ink_active
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["takeover", "model_error", "unclosed_quote"])
def test_streamed_callout_cancel_clears_mac_and_windows(monkeypatch, reason):
    async def run(platform: str):
        s, ws = _mac_session("drive") if platform == "mac" else (None, None)
        ask = None
        if platform == "windows":
            s, ask = _windows_session(monkeypatch, "drive")

        async def do_cancel():
            agent._cancel_event.set()
            agent._interrupt_reason = "nack"

        adapter = (
            _ChunkedAdapter(['callout 420 280 tone=warn "正在', "提示\n"])
            if reason == "unclosed_quote"
            else _ChunkedAdapter(['callout 420 280 tone=warn "正在', "提示"], error="response_incomplete")
            if reason == "model_error"
            else _ChunkedAdapter(
                ['callout 420 280 tone=warn "正在', "提示", '完成"\n'], cancel_after=1, on_cancel=do_cancel
            )
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, stream_dsl_deltas=True)
        await agent.start()
        try:
            if platform == "mac":
                s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            else:
                s.ring.push(Frame(_jpeg(640, 360), 640, 360, s.clock.now(), meta={"region": [0, 0, 640, 360]}))
            await agent._run_utterance(bytes(640))
            if platform == "mac":
                inks = _valid_inks(ws.messages)
                assert inks[0]["data"]["shape"] == "text" and inks[-1]["data"] == {"shape": "clear", "params": {}}
            else:
                shapes = [c.kwargs["shape"] for c in ask.await_args_list]
                assert shapes[0] == "text" and shapes[-1] == "clear" and ask.await_args_list[-1].kwargs["args"] == {}
            assert agent.stats["stream_cancels_emitted"] >= 1
        finally:
            await agent.close()

    for platform in ("mac", "windows"):
        asyncio.run(run(platform))


def test_invalid_followup_callout_preserves_committed_overlay():
    async def run():
        s, ws = _mac_session("drive")
        chunks = ['callout 420 280 tone=info "已确认提示"\n', 'callout 1200 280 tone=warn "越界无效"\n', "done ok\n"]
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ChunkedAdapter(chunks), stream_dsl_deltas=True)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            await agent._run_utterance(bytes(640))
            assert [(m["data"]["shape"], m["data"]["params"]["text"]) for m in _valid_inks(ws.messages)] == [
                ("text", "已确认提示")
            ]
        finally:
            await agent.close()

    asyncio.run(run())


def test_callout_and_malformed_lines_never_dispatch_input_in_drive_or_guide(monkeypatch):
    async def run_drive():
        s, ws = _mac_session("drive")
        reply = (
            'callout 420 280 tone=warn "click 500 500\\ntype secret\\nkey Enter"\n'
            'callout 420 280 tone=warn "未闭合引号\nclick 500 500\ntype secret"\n'
            "Type natural language\n"
            "done only_overlay\n"
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([reply]), stream_dsl_deltas=True)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            await agent._run_utterance(bytes(640))
            assert agent.stats["commands_dispatched"] == 0 and not any(
                m.get("type") == "computer.commands" for m in ws.messages
            )
            texts = [m["data"]["params"]["text"] for m in _valid_inks(ws.messages) if m["data"]["shape"] == "text"]
            assert any("click 500 500\ntype secret\nkey Enter" in t for t in texts)
        finally:
            await agent.close()

    async def run_readonly():
        s, ask = _windows_session(monkeypatch, "drive")
        reply = 'click 500 500\ntype 误输入\ncallout 420 280 tone=warn "请用户自行确认"\narrow 100 100 420 280 tone=error "指向这里"\ndone 仅提示\n'
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([reply]), stream_dsl_deltas=True)
        await agent.start()
        try:
            s.ring.push(Frame(_jpeg(640, 360), 640, 360, s.clock.now(), meta={"region": [0, 0, 640, 360]}))
            await agent._run_utterance(None, "别点只标注", text_input=True)
            assert agent.stats["commands_dispatched"] == 0
            assert {"text", "arrow"} <= {c.kwargs["shape"] for c in ask.await_args_list}
            assert (
                next(c.kwargs for c in ask.await_args_list if c.kwargs["shape"] == "arrow")["args"]["color"]
                == "#dc2626"
            )
        finally:
            await agent.close()

    asyncio.run(run_drive())
    asyncio.run(run_readonly())


def test_skydive_runtime_executes_streamed_callout():
    async def run():
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter(['callout 420 280 tone=warn "检查这里"\ndone ok\n']), env, settle_delay_s=0)
        try:
            res = await rt.run_episode(user_text="指一下")
            assert res.final_status == "done" and [verb for verb, _, _ in env.executed] == ["callout"]
            assert res.steps[0].commands[0].args == {"x": 420, "y": 280, "tone": "warn", "text": "检查这里"}
            assert any(e.kind == "begin" and e.verb == "callout" for e in env.stream_events)
            assert any(e.kind == "delta" and e.verb == "callout" for e in env.stream_events)
        finally:
            rt.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("chunks", "expect_preview_clear"),
    [
        (['callout 420 280 tone=warn "第一行', '\n点"保存"按钮\n', "click 500 500\n"], True),
        (['callout 420 280 tone=warn "点击', '"保存"\n', "click 500 500\n"], True),
        (['callout 420 280 text="第一行\n', "click 500 500\n"], False),
        (['card 420 280 "第一行\n', "click 500 500\n"], False),
    ],
)
def test_streamed_unclosed_quote_variants_never_dispatch_click(chunks, expect_preview_clear):
    async def run():
        s, ws = _mac_session("drive")
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ChunkedAdapter(chunks), stream_dsl_deltas=True, max_steps=1)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            await agent._run_utterance(bytes(640))
            assert not any(m.get("type") == "computer.commands" for m in ws.messages)
            inks = _valid_inks(ws.messages)
            if expect_preview_clear:
                assert inks[0]["data"]["shape"] == "text" and inks[-1]["data"] == {"shape": "clear", "params": {}}
            else:
                assert inks == []
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["option_split", "followup_model_error"])
def test_option_split_and_followup_error_preserve_committed_overlay(monkeypatch, case):
    chunks = (
        ['callout 420 280 tone=info "已确认提示"\n', "callout 420 280 color", '=#ff6600 "误绘"\n', "done ok\n"]
        if case == "option_split"
        else ['callout 420 280 tone=info "已确认', '提示"\n', "done 总结中"]
    )
    error = "response_incomplete" if case == "followup_model_error" else ""
    expected = [("text", "已确认提示")] if case == "option_split" else [("text", "已确认"), ("text", "已确认提示")]

    async def run(platform: str):
        s, ws = _mac_session("drive") if platform == "mac" else (None, None)
        ask = None
        if platform == "windows":
            s, ask = _windows_session(monkeypatch, "drive")
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=_ChunkedAdapter(chunks, error=error), stream_dsl_deltas=True, max_steps=1
        )
        await agent.start()
        try:
            if platform == "mac":
                s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            else:
                s.ring.push(Frame(_jpeg(640, 360), 640, 360, s.clock.now(), meta={"region": [0, 0, 640, 360]}))
            await agent._run_utterance(bytes(640))
            if platform == "mac":
                got = [(m["data"]["shape"], m["data"]["params"].get("text")) for m in _valid_inks(ws.messages)]
            else:
                got = [(c.kwargs["shape"], c.kwargs["args"].get("text")) for c in ask.await_args_list]
            assert got == expected
        finally:
            await agent.close()

    for platform in ("mac", "windows"):
        asyncio.run(run(platform))


@pytest.mark.parametrize(
    "case",
    ["held_blocks_new_allows_clear", "held_mid_preview_clears", "cleared_stale_frame", "held_without_clear", "between"],
)
def test_frame_hold_rejects_new_overlay_but_keeps_clear(monkeypatch, case):
    async def run(platform: str):
        s, ws = _mac_session("drive") if platform == "mac" else (None, None)
        ask = None
        if platform == "windows":
            s, ask = _windows_session(monkeypatch, "drive")

        async def trigger_hold():
            s.note_frames_held("secure")
            if case == "cleared_stale_frame":
                s.note_frames_held(None)

        chunks = (
            ['callout 420 280 tone=warn "正在', '提示"\n', "done ok\n"]
            if case == "held_mid_preview_clears"
            else [" ", "clear\n", 'callout 420 280 tone=warn "暂停期间"\n', "done ok\n"]
        )
        if case == "held_without_clear":
            chunks = [" ", 'callout 420 280 "暂停期间"\n', "click 500 500\n"]
        if case == "between":
            chunks = ['callout 420 280 "步骤一"\ninspect\n']
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_ChunkedAdapter(chunks, cancel_after=1, on_cancel=trigger_hold),
            stream_dsl_deltas=case != "between",
            max_steps=2 if case == "between" else 1,
        )
        await agent.start()
        try:
            if platform == "mac":
                s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            else:
                s.ring.push(Frame(_jpeg(640, 360), 640, 360, s.clock.now(), meta={"region": [0, 0, 640, 360]}))
            await agent._run_utterance(bytes(640))
            if platform == "mac":
                got = [(m["data"]["shape"], m["data"]["params"].get("text")) for m in _valid_inks(ws.messages)]
                transcripts = [m["data"]["text"] for m in ws.messages if m.get("type") == "live.transcript"]
                assert "ok" not in transcripts
            else:
                got = [(c.kwargs["shape"], c.kwargs["args"].get("text")) for c in ask.await_args_list]
            if case == "held_mid_preview_clears":
                assert got == [("text", "⚠ 正在"), ("clear", None)]
            elif case == "between":
                assert got == [("text", "步骤一"), ("clear", None)]
            else:
                assert got == [("clear", None)]
            if case == "cleared_stale_frame":
                if platform == "mac":
                    ws.messages.clear()
                    s.media(HEADER.pack(1, 0.2, 2) + _jpeg(1000, 500))
                else:
                    ask.reset_mock()
                    s.ring.push(
                        Frame(
                            _jpeg(640, 360),
                            640,
                            360,
                            s.clock.now(),
                            meta={"region": [0, 0, 640, 360], "hold_generation": s._frame_generation},
                        )
                    )
                agent.adapter = _ChunkedAdapter(['callout 420 280 tone=ok "恢复后标注"\n', "done ok\n"])
                await agent._run_utterance(bytes(640))
                resumed = (
                    [(m["data"]["shape"], m["data"]["params"].get("text")) for m in _valid_inks(ws.messages)]
                    if platform == "mac"
                    else [(c.kwargs["shape"], c.kwargs["args"].get("text")) for c in ask.await_args_list]
                )
                assert resumed == [("text", "✓ 恢复后标注")]
        finally:
            await agent.close()

    for platform in ("mac", "windows"):
        asyncio.run(run(platform))


def test_windows_norm1000_streams_ws_ink_draw_and_clear_without_desktop():
    async def run():
        s, ws = _mac_session("drive")
        s.platform = "windows"
        s.owner = True
        s.desktop = None
        s.capabilities.update({"draw", "ink.norm1000"})
        chunks = [
            'callout 420 280 tone=warn "正在',
            '确认"\n',
            'box 100 200 300 100 tone=ok "目标"\n',
            "clear\n",
            "done ok\n",
        ]
        agent = s.live = QwenDirectLiveAgent(s, adapter=_ChunkedAdapter(chunks), stream_dsl_deltas=True)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1000, 500))
            await agent._run_utterance(bytes(640))
            inks = _valid_inks(ws.messages)
            shapes = [m["data"]["shape"] for m in inks]
            assert shapes == ["text", "text", "rect", "clear"]
            for msg in inks[:-1]:
                assert msg["data"]["coord_space"] == "norm_1000"
                assert msg["data"]["frame_seq"] == 1
            assert inks[0]["data"]["params"]["x"] == 420 and inks[0]["data"]["params"]["y"] == 280
            assert inks[0]["data"]["params"]["id"] == inks[1]["data"]["params"]["id"]
            assert inks[1]["data"]["params"]["text"] == "⚠ 正在确认"
            assert inks[2]["data"]["params"] == {"x": 100, "y": 200, "w": 300, "h": 100, "label": "目标"}
            assert inks[3]["data"] == {"shape": "clear", "params": {}}
        finally:
            await agent.close()

    asyncio.run(run())
