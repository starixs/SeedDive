"""Phase F0 contract tests: Audio In Only lock, protocol control fields, and 0..1000 convergence."""

from __future__ import annotations

import asyncio
import json
import re
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import jsonschema
import pytest
from PIL import Image

from freefall import raixis_auth
from freefall.config import RAIXIS_SEED, RAIXIS_SKYDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.context import CompactionPolicy, ContextManager
from freefall.skydive.vision import CRUISE_TOKEN_BUDGET, INSPECT_TOKEN_BUDGET, scale_frame

SPEC = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json").read_text(encoding="utf-8")
)
VALIDATOR = jsonschema.Draft202012Validator(SPEC)
PIXEL_DIM_RE = re.compile(r"\b\d{3,4}\s*[x×]\s*\d{3,4}\b", re.I)


def _jpeg(w: int, h: int, color=(230, 235, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _RecordingWS:
    def __init__(self, holder: list[Session | None], *, frame_size: tuple[int, int] = (1088, 704)) -> None:
        self.messages: list[dict] = []
        self._holder = holder
        self._frame_size = frame_size

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True, "at": 12.6})
                    seq = s.ring.seq + 1
                    img = _jpeg(*self._frame_size, color=((seq * 31) % 255, 40, 80))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, 10.0 + seq, seq) + img)


class _StubRealtimeSocket:
    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self._in: list[str] = [json.dumps({"type": "session.created"})]
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, raw: str | bytes) -> None:
        ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        self.sent.append(ev)
        et = ev.get("type")
        if et == "session.update":
            self._in.append(json.dumps({"type": "session.updated"}))
        elif et == "response.create":
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self._in.append(json.dumps({"type": "response.text.delta", "delta": txt}))
            self._in.append(
                json.dumps(
                    {
                        "type": "response.done",
                        "response": {"status": "completed", "output": [{"id": "out_1"}], "usage": {"input_tokens": 90}},
                    }
                )
            )

    async def recv(self) -> str:
        return self._in.pop(0)

    async def close(self) -> None:
        self.closed = True


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:fastbrain"

    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self._replies = list(replies)

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream", raw_text=txt)
        yield txt


def test_fastbrain_locks_audio_in_only_even_when_speak_requested(monkeypatch):
    peer = _StubRealtimeSocket(["done ok\n"])
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder)
        s = holder[0] = Session(Config(provider=RAIXIS_SEED, stt="none"), ws)
        s.owner = True
        await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime", speak=True)
        try:
            assert isinstance(s.live, QwenDirectLiveAgent)
            assert s.live.speak is False
            # Handshake now belongs to the first request, never to live.start.
            assert not peer.sent
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(640, 400))
            await s.live._run_utterance(None, "test", text_input=True)
            update = next(ev for ev in peer.sent if ev.get("type") == "session.update")
            assert update["session"]["modalities"] == ["text"]
        finally:
            await s.live_stop()

        direct = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), speak=True)
        assert direct.speak is False
        await direct.close()

        s.voice_session_id = "offline-voice-session"
        hosted = QwenDirectLiveAgent(s, RAIXIS_SKYDIVE, speak=True)
        assert hosted.speak is False
        await hosted.close()

    asyncio.run(run())


def test_fastbrain_zero_pixel_dimensions_sent_to_model(monkeypatch):
    peer = _StubRealtimeSocket(
        [
            "scroll 500 500 0 360\n",
            "scroll 500 500 0 360\n",
            "scroll 500 500 0 360\n",
            "inspect\n",
            "click 500 500\n",
            "done 完成\n",
        ]
    )
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder, frame_size=(1088, 704))
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.displays = {1: {"id": 1, "width_pt": 1512, "height_pt": 982, "scale": 2, "origin": [0, 0]}}
        adapter = qwen_realtime.QwenRealtimeAdapter("offline-key", max_hot_ws_turns=2)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=6)
        await agent.start()
        try:
            # 1088x704 cruise frame + cursor pointer to exercise pointer normalization and inspect promotion.
            s.media(HEADER.pack(1, 12.25, 1) + _jpeg(1088, 704))
            agent.update_pointer(756, 491, display_origin=(0, 0), display_size=(1512, 982))
            await agent._run_utterance(bytes(640))
        finally:
            await agent.close()

        outbound_texts: list[str] = []
        for ev in peer.sent:
            if ev.get("type") == "session.update":
                outbound_texts.append(ev["session"].get("instructions", ""))
            elif ev.get("type") == "conversation.item.create":
                for part in (ev.get("item") or {}).get("content") or []:
                    if part.get("type") == "input_text":
                        outbound_texts.append(part.get("text", ""))
        assert outbound_texts, "expected outbound model instructions and step text"
        for text in outbound_texts:
            assert not PIXEL_DIM_RE.search(text), f"physical pixel dimensions leaked to model: {text!r}"
            for forbidden in ("1088", "704", "1512", "982", "1920", "1080", "3024", "1964"):
                assert forbidden not in text, f"pixel size {forbidden} leaked to model: {text!r}"

    asyncio.run(run())

    # Also verify ContextManager directly across cruise, inspect, and compaction on Retina dimensions.
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=2))
    cruise = scale_frame(_jpeg(3024, 1964), frame_ts=1.0, seq=1, tier="cruise", budget_tokens=CRUISE_TOKEN_BUDGET)
    inspect = scale_frame(_jpeg(3024, 1964), frame_ts=2.0, seq=2, tier="inspect", budget_tokens=INSPECT_TOKEN_BUDGET)
    for idx, frame in enumerate((cruise, inspect, cruise), 1):
        rec = ctx.start_turn(user_text=f"turn {idx}", frame=frame, cursor_norm=(500, 500))
        ctx.finish_turn(rec, "click 500 500", receipt="click->ok")
    for msg in ctx.build_messages():
        content = msg["content"]
        texts = [content] if isinstance(content, str) else [p["text"] for p in content if p.get("type") == "text"]
        for text in texts:
            assert not PIXEL_DIM_RE.search(text), text
            for dim in (
                f"{cruise.width}x{cruise.height}",
                f"{inspect.width}x{inspect.height}",
                "3024x1964",
            ):
                assert dim not in text


def test_fastbrain_wire_commands_carry_frame_ts_epoch_and_elapsed_credit_ms(monkeypatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder, frame_size=(1280, 800))
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        adapter = _StubAdapter(["click 500 500\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=3)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 25.5, 1) + _jpeg(1280, 800))
            await agent._run_utterance(bytes(640))

            # Interrupt advances epoch monotonically; subsequent commands carry the new epoch.
            before_epoch = agent._interrupt_seq
            agent._interrupt_for_voice()
            assert agent._interrupt_seq == before_epoch + 1
            agent._cancel_event.clear()
            adapter._replies = ["key ArrowRight\n", "done ok\n"]
            s.media(HEADER.pack(1, 31.25, 9) + _jpeg(1280, 800, color=(10, 20, 30)))
            await agent._run_utterance(bytes(640))

            # Explicit LiveStep wait credit & readonly_mode wire pass-through.
            from freefall.server.dispatch import LiveStep

            newest = s.ring.newest()
            assert newest is not None
            step = LiveStep(
                newest,
                "drive",
                frame_ts=31.25,
                epoch=2,
                elapsed_credit_ms=140.5,
                readonly_mode=False,
                sensitive_intent=True,
            )
            await s.live_act(["wait 300"], step=step)
        finally:
            await agent.close()

        cmd_envelopes = [m for m in ws.messages if m.get("type") == "computer.commands"]
        assert len(cmd_envelopes) == 3
        for env in cmd_envelopes:
            VALIDATOR.validate(env)
        first = cmd_envelopes[0]["data"]["cmds"][0]
        second = cmd_envelopes[1]["data"]["cmds"][0]
        third = cmd_envelopes[2]["data"]["cmds"][0]
        assert first["frame_ts"] == pytest.approx(25.5)
        assert first["epoch"] == 0
        assert second["frame_ts"] == pytest.approx(31.25)
        assert second["epoch"] == 1
        assert third["frame_ts"] == pytest.approx(31.25)
        assert third["epoch"] == 2
        assert third["elapsed_credit_ms"] == pytest.approx(140.5)
        assert third["readonly_mode"] is False
        assert third["sensitive_intent"] is True

    asyncio.run(run())


def test_fastbrain_ink_draw_converges_to_norm1000_with_capability_and_keeps_legacy_fallback():
    async def run(with_cap: bool, size: tuple[int, int]):
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder, frame_size=size)
        s = holder[0] = Session(Config(stt="none"), ws)
        s.mode = "drive"
        s.platform = "macos"
        if with_cap:
            s.capabilities.add("ink.norm1000")
        replies = [
            'draw_box 100 200 300 150 "保存"\n'
            'draw_circle 500 500 80 "中心"\n'
            'draw_arrow 100 200 900 800 "去这里"\n'
            "draw_ink 100 200 300 400 500 600\n"
            'callout 420 280 tone=warn "核对"\n'
            "done ok\n"
        ]
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter(replies), stream_dsl_deltas=False)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 44.5, 1) + _jpeg(*size))
            await agent._run_utterance(bytes(640))
        finally:
            await agent.close()

        inks = [m for m in ws.messages if m.get("type") == "ink.draw"]
        for env in inks:
            VALIDATOR.validate(env)
        return [m["data"] for m in inks]

    norm_a = asyncio.run(run(True, (1088, 704)))
    norm_b = asyncio.run(run(True, (1920, 1080)))
    # Resolution-invariant 0..1000 overlay wire payloads!
    assert norm_a == norm_b
    assert len(norm_a) == 6  # rect, circle, arrow, 2 ink lines, callout text
    assert all(
        d["coord_space"] == "norm_1000" and d["frame_ts"] == pytest.approx(44.5) and d["epoch"] == 0 for d in norm_a
    )
    assert norm_a[0]["params"] == {"x": 100, "y": 200, "w": 300, "h": 150, "label": "保存"}
    assert norm_a[1]["params"] == {"x": 500, "y": 500, "r": 80, "label": "中心"}
    assert norm_a[2]["params"] == {"x1": 100, "y1": 200, "x2": 900, "y2": 800, "label": "去这里"}
    assert norm_a[3]["params"] == {"x1": 100, "y1": 200, "x2": 300, "y2": 400}
    assert norm_a[4]["params"] == {"x1": 300, "y1": 400, "x2": 500, "y2": 600}
    assert norm_a[5]["params"] == {"x": 420, "y": 280, "text": "⚠ 核对"}

    legacy = asyncio.run(run(False, (1000, 500)))
    assert all("coord_space" not in d for d in legacy)
    assert legacy[0]["params"] == {"x": 100, "y": 100, "w": 300, "h": 75, "label": "保存"}
    assert legacy[5]["params"] == {"x": 420, "y": 140, "text": "⚠ 核对"}


@pytest.mark.parametrize(
    "instruction,expected_sensitive",
    [
        ("把消息发给小王", None),
        ("发送付款提醒", None),
        ("看看茅台买入价和当日委托", None),
        ("查看提现记录和还款计划", None),
        ("修改邮件签名", None),
        ("把这个文件删掉", True),
        ("确认付款下单", True),
        ("帮我买 100 股腾讯", True),
        ("把这只基金全部赎回", True),
        ("提现 5000 元到银行卡", True),
    ],
)
def test_fastbrain_propagates_sensitive_intent_only_for_spending_or_deletion(
    monkeypatch, instruction, expected_sensitive
):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder, frame_size=(1280, 800))
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.consent = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.capabilities.add("seed.direct")
        adapter = _StubAdapter(["click 500 500\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, stream_dsl_deltas=False)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 50.0, 1) + _jpeg(1280, 800))
            await agent._run_utterance(None, user_note=instruction, text_input=True)
        finally:
            await agent.close()

        cmds = [m for m in ws.messages if m.get("type") == "computer.commands"]
        assert len(cmds) == 1
        VALIDATOR.validate(cmds[0])
        wire = cmds[0]["data"]["cmds"][0]
        assert wire.get("sensitive_intent") is expected_sensitive

    asyncio.run(run())


def test_fastbrain_ask_options_and_choice_continuation_preserves_sensitive_intent(monkeypatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder, frame_size=(1280, 800))
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.consent = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.capabilities.add("seed.direct")
        adapter = _StubAdapter(
            [
                "ask 要删除哪个应用的草稿？ | 微信 | 浏览器\n",
                "click 500 500\n",
                "done ok\n",
                "ask 要发到哪个页面？ | 飞书 | 钉钉\n",
            ]
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, stream_dsl_deltas=False)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 60.0, 1) + _jpeg(1280, 800))
            # Turn 1: text request triggers structured ask with clickable options.
            await agent._run_utterance(None, user_note="帮我删掉旧草稿", text_input=True)
            says = [m for m in ws.messages if m.get("type") == "say"]
            assert len(says) == 1
            VALIDATOR.validate(says[0])
            assert says[0]["data"] == {
                "text": "要删除哪个应用的草稿？",
                "kind": "question",
                "options": ["微信", "浏览器"],
            }
            assert agent._pending_ask_options == ["微信", "浏览器"]

            # Turn 2: clicking an option continues the original deletion goal and keeps sensitive_intent=True.
            await agent._run_utterance(None, user_note="微信", text_input=True)
            cmds = [m for m in ws.messages if m.get("type") == "computer.commands"]
            assert len(cmds) == 1
            VALIDATOR.validate(cmds[0])
            assert cmds[0]["data"]["cmds"][0].get("sensitive_intent") is True
            assert agent.context.primary_goal is not None
            assert agent.context.primary_goal.text == "帮我删掉旧草稿"

            # Turn 3: voice utterance ask emits schema-valid live.transcript with kind=question & options.
            await agent._run_utterance(bytes(640))
            transcripts = [
                m
                for m in ws.messages
                if m.get("type") == "live.transcript" and m.get("data", {}).get("role") == "agent"
            ]
            assert len(transcripts) == 1
            VALIDATOR.validate(transcripts[0])
            assert transcripts[0]["data"]["kind"] == "question"
            assert transcripts[0]["data"]["options"] == ["飞书", "钉钉"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("error", ["stale_target", "stale_context"])
@pytest.mark.parametrize("case", ["fresh", "frozen", "partial", "contradictory"])
def test_fastbrain_stale_refusal_requires_zero_delivery_and_a_fresh_frame(monkeypatch, case, error):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    class _ZeroDeliveryThenSuccessWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.messages: list[dict] = []
            self._holder = holder
            self._attempts = 0

        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            if msg.get("type") == "computer.commands":
                s = self._holder[0]
                assert s is not None
                for item in (msg.get("data") or {}).get("cmds") or []:
                    self._attempts += 1
                    if self._attempts == 1:
                        observed = {"via": "none"}
                        if case == "partial":
                            observed = {"via": "pid-events", "posted": "1"}
                        if case == "contradictory":
                            observed["posted"] = "1"
                        s.resolve(
                            item["cmd_id"],
                            {"ok": False, "error": error, "observed": observed},
                        )
                        if case == "frozen":
                            continue
                    else:
                        s.resolve(item["cmd_id"], {"ok": True, "at": 22.5, "observed": {"via": "hid-events"}})
                    # Supply complete, ordered client evidence before the server resumes.
                    # Frame 2 precedes the successful input. Only frame 3 can confirm it.
                    seq = s.ring.seq + 1
                    img = _jpeg(1280, 800, color=((seq * 47) % 255, 60, 90))
                    s.media(HEADER.pack(1, 20.0 + seq, seq) + img)
                    meta = {"seq": seq, "captured": 20.0 + seq}
                    await s.receive(json.dumps({"type": "media.frame.meta", "data": meta}))

    async def run():
        holder: list[Session | None] = [None]
        ws = _ZeroDeliveryThenSuccessWS(holder)
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        adapter = _StubAdapter(["click 500 500\n", "click 500 500\n", "done 已点击\n"])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=2, max_observe_steps=1, stream_dsl_deltas=False, heartbeat_s=0.1
        )
        await agent.start()
        try:
            s.media(HEADER.pack(1, 10.0, 1) + _jpeg(1280, 800))
            await agent._run_utterance(None, "点击中间按钮", text_input=True)
        finally:
            await agent.close()

        cmds = [m for m in ws.messages if m.get("type") == "computer.commands"]
        assert agent.stats["observe_steps"] == int(case == "fresh")
        if case != "fresh":
            assert len(cmds) == 1
            assert ("click 640 400" in agent._unknown_lines) == (case != "frozen")
            return
        assert [m["data"]["cmds"][0]["frame_seq"] for m in cmds] == [1, 2]
        assert "click 640 400" not in agent._unknown_lines
        says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
        assert any("已点击" in t for t in says), f"Expected clean completion, got {says}"

    asyncio.run(run())


def test_fastbrain_qwen_text_agent_preserves_monotonic_epoch_across_scope_recreation(monkeypatch):
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "dashscope" else "")

    async def run():
        holder: list[Session | None] = [None]
        ws = _RecordingWS(holder)
        s = holder[0] = Session(Config(provider=RAIXIS_SEED, stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        spec = "qwen-direct:qwen3.8-omni-flash-realtime"

        # Seed initial text agent and simulate two interrupts advancing epoch to 2.
        s._qwen_text_agent = QwenDirectLiveAgent(s, spec, adapter=_StubAdapter([]), stream_audio_live=False)
        s._qwen_text_scope = (spec, s.mode, s.capture_mode, s.target_app, s.voice_session_id, s.memory)
        s._qwen_text_agent.cancel_tools()
        s._qwen_text_agent.cancel_tools()
        assert s._qwen_text_agent._interrupt_seq == 2

        # Closing and recreating text agent on scope change must keep epoch >= 2.
        await s._close_qwen_text_agent()
        assert s._skydive_text_epoch == 2
        recreated = QwenDirectLiveAgent(
            s, spec, adapter=_StubAdapter([]), stream_audio_live=False, initial_epoch=s._skydive_text_epoch
        )
        assert recreated._interrupt_seq == 2
        await recreated.close()

    asyncio.run(run())


def test_fastbrain_frame_wire_ts_omits_when_client_ts_missing():
    from freefall.types import Frame

    raw_no_client_ts = Frame(jpeg=_jpeg(640, 400), width=640, height=400, t=99999.0, seq=1, meta={})
    assert QwenDirectLiveAgent._frame_wire_ts(raw_no_client_ts, 99999.0) is None

    raw_with_client_ts = Frame(jpeg=_jpeg(640, 400), width=640, height=400, t=99999.0, seq=2, meta={"client_ts": 12.75})
    assert QwenDirectLiveAgent._frame_wire_ts(raw_with_client_ts, 99999.0) == pytest.approx(12.75)
    for value in (None, True, False, "1.5", -1, float("inf"), float("-inf"), float("nan"), 10**400):
        raw_with_client_ts.meta["client_ts"] = value
        assert QwenDirectLiveAgent._frame_wire_ts(raw_with_client_ts, 99999.0) is None
    raw_with_client_ts.meta["client_ts"] = 0
    assert QwenDirectLiveAgent._frame_wire_ts(raw_with_client_ts, 99999.0) == 0.0


@pytest.mark.parametrize("pause_first", [False, True])
def test_live_stop_preserves_epoch_for_sensitive_typed_turn(monkeypatch, pause_first):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)

    async def run():
        holder = [None]
        ws = _RecordingWS(holder, frame_size=(1280, 800))
        s = holder[0] = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.media(HEADER.pack(1, 10.0, 1) + _jpeg(1280, 800))
        s.platform = "macos"
        s.capabilities.add("seed.direct")
        spec = "qwen-direct:qwen3.8-omni-flash-realtime"
        live = s.live = QwenDirectLiveAgent(s, spec, adapter=_StubAdapter([]))
        for _ in range(3):
            live.cancel_tools()
        assert live._interrupt_seq == 3
        if pause_first:
            active = asyncio.create_task(asyncio.Event().wait())
            live._active_turn = active
            try:
                await s.live_stop(keep_task=True)
                assert s.live is live and live.audio_paused
                assert live._interrupt_seq == 3
            finally:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
                live._active_turn = None
            await s.retire_paused_live(live)
        else:
            await s.live_stop()
        assert s.live is None
        original = QwenDirectLiveAgent.__init__

        def init(self, session, spec, **kwargs):
            original(self, session, spec, adapter=_StubAdapter(["click 250 500\n", "done ok\n"]), **kwargs)

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", init)
        try:
            await s.receive(
                json.dumps({"type": "input.text.append", "data": {"text": "把这个文件删掉", "live_provider": spec}})
            )
            await s.job
            assert s.live is None
            (item,) = [m["data"]["cmds"][0] for m in ws.messages if m["type"] == "computer.commands"]
            assert item["sensitive_intent"] is True
            assert item["epoch"] > 3
            assert s._qwen_text_agent._interrupt_seq == item["epoch"]
        finally:
            await s.close()

    asyncio.run(run())
