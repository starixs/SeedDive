"""Offline integration tests for QwenDirectLiveAgent inside real StarDive Session."""

from __future__ import annotations

import asyncio
import io
import math
import struct
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, dsl_to_stardive_line
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand
from freefall.types import Frame


def _jpeg(w: int = 1280, h: int = 800, color=(240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _pcm24k_tone(ms: int = 400, amp: int = 5000) -> bytes:
    n = int(24000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)])


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], delay_s: float = 0.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._delay_s = delay_s

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None) -> AsyncIterator[str]:
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=12.0, raw_text=txt)
        for ch in txt:
            if cancel_event is not None and cancel_event.is_set():
                self.last_telemetry.cancelled = True
                return
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield ch


class _FakeWS:
    def __init__(self, session_holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._session_holder = session_holder

    async def send(self, raw) -> None:
        import json

        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._session_holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})


def test_dsl_to_stardive_line_translation():
    assert dsl_to_stardive_line(ActionCommand("click", {"x": 500, "y": 500}), 1280, 800) == "click 640 400"
    assert dsl_to_stardive_line(ActionCommand("double_click", {"x": 250, "y": 500}), 1000, 1000) == "double 250 500"
    assert dsl_to_stardive_line(ActionCommand("key", {"combo": "ArrowRight"}), 1280, 800) == "press right"
    assert dsl_to_stardive_line(ActionCommand("type", {"text": "湖心厅"}), 1280, 800) == 'type "湖心厅"'
    assert dsl_to_stardive_line(ActionCommand("draw_box", {"x": 100, "y": 200, "w": 50, "h": 40, "label": "保存"}), 1000, 1000) == 'box 100 200 50 40 "保存"'


def test_qwen_direct_inside_real_stardive_session_drive_guide_and_takeover():
    async def _run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"

        # 1. Drive mode: binary frame + binary 24kHz audio -> click + press right + ink.draw + done
        adapter = _StubAdapter(["click 500 500\nkey ArrowRight\ndraw_box 100 200 100 50 按钮\ndone 完成\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=3)
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        pcm = _pcm24k_tone(400) + bytes(24000 * 2)  # 400ms tone + 1s silence -> triggers 650ms VAD
        step = 960  # 20ms @ 24kHz
        for i in range(0, len(pcm), step):
            s.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])

        for _ in range(50):
            if agent.stats["commands_dispatched"] >= 2 and agent.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)

        cmd_lines = [c["line"] for m in ws.messages if m.get("type") == "computer.commands" for c in (m.get("data") or {}).get("cmds", [])]
        draw_msgs = [m.get("data") or {} for m in ws.messages if m.get("type") == "ink.draw"]
        assert "click 640 400" in cmd_lines
        assert "press right" in cmd_lines
        assert any(d.get("shape") == "rect" for d in draw_msgs)
        assert any(
            m.get("type") == "live.transcript" and (m.get("data") or {}).get("role") == "agent"
            for m in ws.messages
        )
        await agent.close()

        # 2. Guide mode: MUST block mutating clicks while STILL allowing ink.draw overlays!
        ws2 = _FakeWS(holder)
        s2 = Session(cfg, ws2)
        holder[0] = s2
        s2.mode = "guide"
        adapter2 = _StubAdapter(["click 500 500\ndraw_label 300 400 点这里\ndone 仅标注\n"])
        agent2 = QwenDirectLiveAgent(s2, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter2, max_steps=2)
        s2.live = agent2
        await agent2.start()
        s2.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s2.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        for _ in range(50):
            if agent2.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)
        assert not [m for m in ws2.messages if m.get("type") == "computer.commands"]
        assert any(m.get("type") == "ink.draw" and (m.get("data") or {}).get("shape") == "text" for m in ws2.messages)
        await agent2.close()

        # 3. Takeover NACK aborts mid-stream without posting commands
        ws3 = _FakeWS(holder)
        s3 = Session(cfg, ws3)
        holder[0] = s3
        s3.mode = "drive"
        adapter3 = _StubAdapter(["click 500 500\nclick 600 600\n"], delay_s=0.01)
        agent3 = QwenDirectLiveAgent(s3, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter3, max_steps=2)
        s3.live = agent3
        await agent3.start()
        s3.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s3.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        await asyncio.sleep(0.03)
        await agent3.takeover("escape")
        assert agent3.stats["takeovers"] == 1
        assert not [m for m in ws3.messages if m.get("type") == "computer.commands"]
        await agent3.close()

    asyncio.run(_run())


def test_scale_frame_zero_copy_and_qwen_ws_pruning():
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from freefall.skydive.context import ContextManager
    from freefall.skydive.vision import scale_frame

    # 1. Zero-copy JPEG pass-through when already 32x32-aligned within budget
    raw_jpg = _jpeg(384, 448)
    sf = scale_frame(raw_jpg, frame_ts=1.0, seq=1, tier="cruise", budget_tokens=168)
    assert sf.width == 384 and sf.height == 448 and sf.tiles == 168
    assert sf.jpeg == raw_jpg

    # 2. In-place WS pruning deletes older turn items while preserving pinned voice goal
    class _FakeRTWS:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self._queue: list[str] = []
            self._seq = 0

        async def send(self, raw: str) -> None:
            import json

            ev = json.loads(raw)
            self.sent.append(ev)
            et = ev.get("type")
            if et == "conversation.item.create":
                self._seq += 1
                item = dict(ev.get("item") or {})
                item["id"] = f"item_{self._seq}"
                self._queue.append(json.dumps({"type": "conversation.item.created", "item": item}))
            elif et == "response.create":
                self._seq += 1
                self._queue.append(json.dumps({"type": "conversation.item.created", "item": {"id": f"resp_{self._seq}"}}))
                if self._seq == 1:
                    self._queue.append(
                        json.dumps({"type": "conversation.item.input_audio_transcription.completed", "transcript": "帮我玩到2048"})
                    )
                self._queue.append(json.dumps({"type": "response.text.delta", "delta": "key right"}))
                self._queue.append(json.dumps({"type": "response.done", "response": {"usage": {"input_tokens": 200}}}))

        async def recv(self) -> str:
            return self._queue.pop(0)

        async def close(self) -> None:
            return None

    async def _run_prune():
        ad = QwenRealtimeAdapter("sk-test-only", max_hot_ws_turns=2)
        fake_ws = _FakeRTWS()
        ad._ws = fake_ws
        ctx = ContextManager(system_prompt="test")
        for i in range(4):
            ctx.start_turn(user_text=f"step {i}", frame=sf)
            chunks = []
            async for d in ad.stream_turn(
                context=ctx,
                frame=sf,
                user_text="" if i == 0 else f"step {i}",
                audio_pcm=(b"\x01\x00" * 640) if i == 0 else None,
            ):
                chunks.append(d)
            assert "".join(chunks) == "key right"

        deletes = [m["item_id"] for m in fake_ws.sent if m.get("type") == "conversation.item.delete"]
        pinned = [
            m
            for m in fake_ws.sent
            if m.get("type") == "conversation.item.create"
            and any("[Active voice goal]: 帮我玩到2048" in str(c.get("text", "")) for c in (m.get("item") or {}).get("content", []))
        ]
        assert len(deletes) >= 1
        assert len(pinned) == 1
        assert ad._ws_pruned_items == len(deletes)

    asyncio.run(_run_prune())


def test_p0_p1_p2_encrypted_memory_spectral_vad_roi_load_history_streaming_ink_sei_flywheel(tmp_path):
    import json
    import pytest
    from freefall.skydive.audio import SpectralSileroVAD
    from freefall.skydive.context import ColdMemoryStore, open_local_bytes, seal_local_bytes
    from freefall.skydive.dsl import parse_dsl_line

    # 1. Authenticated local encryption-at-rest + tamper detection
    key = b"k" * 32
    db_file = tmp_path / "mem.db"
    store = ColdMemoryStore(db_file, encrypt=True, encryption_key=key)
    store.write_file("vfs/secret.md", "机密采购预算 4280")
    store.put_blob("b1", "frame", "image/jpeg", b"\xff\xd8RAW_JPEG_DATA\xff\xd9")
    # Raw SQLite row MUST NOT contain plaintext
    raw_row = store.db.execute("SELECT content FROM files WHERE path='vfs/secret.md'").fetchone()[0]
    assert raw_row.startswith("ENC:") and "4280" not in raw_row
    assert store.read_file("vfs/secret.md") == "机密采购预算 4280"
    assert store.get_blob("b1")["data"] == b"\xff\xd8RAW_JPEG_DATA\xff\xd9"
    # Tampered ciphertext must fail MAC verification
    sealed = bytearray(seal_local_bytes(b"hello", key))
    sealed[-1] ^= 0xFF
    with pytest.raises(ValueError):
        open_local_bytes(bytes(sealed), key)
    store.close()

    # 2. SpectralSileroVAD rejects single 20ms broadband click impulse, accepts real sustained speech tone
    vad = SpectralSileroVAD(silence_ms=100)
    click_impulse = struct.pack("<320h", *[18000 if i % 2 == 0 else -18000 for i in range(320)])
    assert vad.feed(click_impulse) is None
    assert not vad.is_speaking
    speech_chunk = struct.pack("<320h", *[int(5000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)])
    silent_chunk = bytes(640)
    utt = None
    for _ in range(10):
        vad.feed(speech_chunk)
    assert vad.is_speaking
    for _ in range(8):
        res = vad.feed(silent_chunk)
        if res is not None:
            utt = res
    assert utt is not None and len(utt.pcm) > 0

    # 3. Full drawing primitives (circle, arrow, line, ink)
    assert parse_dsl_line("draw_circle 500 400 80 重点").verb == "draw_circle"
    assert parse_dsl_line("draw_arrow 100 100 400 400 这里").verb == "draw_arrow"
    assert parse_dsl_line("draw_line 10 20 300 400").verb == "draw_line"
    ink_cmd = parse_dsl_line("draw_ink 100 100 200 150 300 200")
    assert ink_cmd is not None and len(ink_cmd.args["points"]) == 3

    # 4. Full P0+P1+P2 integration inside real StarDive Session
    async def _run_full():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"

        fw_dir = tmp_path / "flywheel"
        adapter = _StubAdapter(
            [
                "draw_circle 500 500 60 提示\ndraw_arrow 100 100 300 300 点这\ndraw_ink 100 100 200 200 300 250\nload_history 1\ndone 完成\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=2,
            db_path=tmp_path / "session_mem.db",
            encrypt_memory=True,
            flywheel_dir=fw_dir,
            stream_dsl_deltas=True,
        )
        s.live = agent
        await agent.start()
        agent.update_pointer(320.0, 240.0, vx=12.0, vy=-4.0, display_origin=(0, 0), display_size=(1280, 800))
        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(20, 20, 20)))

        pcm = _pcm24k_tone(400) + bytes(24000 * 2)
        step = 960
        for i in range(0, len(pcm), step):
            s.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])

        for _ in range(60):
            if agent.stats["steps"] >= 1 and agent.stats["async_writes_completed"] >= 1:
                break
            await asyncio.sleep(0.02)

        draw_shapes = {(m.get("data") or {}).get("shape") for m in ws.messages if m.get("type") == "ink.draw"}
        assert {"circle", "arrow", "line"} <= draw_shapes
        assert agent.stats["history_recalls"] == 1
        assert agent.stats["async_writes_completed"] >= 1
        assert "sei_cursor_pt=(320,240)" in agent.context.latest_turn_text()

        # Verify ROI mutation guard blocks stale click when bright popup appears on newer frame!
        s.media(HEADER.pack(1, 0.5, 2) + _jpeg(1280, 800, color=(240, 240, 240)))
        old_frame = Frame(t=0.1, jpeg=_jpeg(1280, 800, color=(20, 20, 20)), width=1280, height=800, seq=1)
        rcpt, _ = await agent._dispatch_dsl(ActionCommand("click", {"x": 500, "y": 500}), old_frame, 0.4)
        assert rcpt.startswith("skipped_roi_mutated")
        assert agent.stats["roi_blocks"] == 1

        await agent.close()
        # Verify FlywheelRecorder wrote synchronized manifest + trajectory + audio.wav + frames
        ep_dirs = list(fw_dir.iterdir())
        assert len(ep_dirs) == 1
        manifest = json.loads((ep_dirs[0] / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema"] == "stardive-flywheel-v1"
        assert manifest["frames"] >= 1 and manifest["has_audio_wav"] and manifest["events"] >= 1

    asyncio.run(_run_full())
