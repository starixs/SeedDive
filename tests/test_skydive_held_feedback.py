"""Offline regressions for Skydive held-frame feedback, recovery, scope changes, and takeover."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from freefall.audio import local_speech
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from test_qwen_direct_session import _StubAdapter, _pcm24k_tone
from test_qwen_live_control import Client, speech_gate


class _MockWire:
    def __init__(self, next_batch, *, before_event=None) -> None:
        self._next_batch = next_batch
        self._events: list[dict] = []
        self._ready = asyncio.Event()
        self._before_event = before_event
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "response.create":
            self._events.extend(self._next_batch())
            self._ready.set()

    async def close(self) -> None:
        self.closed = True

    async def recv(self) -> str:
        while not self._events:
            self._ready.clear()
            await self._ready.wait()
        ev = self._events.pop(0)
        if self._before_event is not None:
            await self._before_event(ev)
        return json.dumps(ev)


class _MockWSAdapter(QwenRealtimeAdapter):
    def __init__(self, batches: list[list[dict]], *, before_event=None) -> None:
        super().__init__("offline")
        self._batches = list(batches)
        self._before_event = before_event
        self.wires: list[_MockWire] = []

    def _pop_batch(self) -> list[dict]:
        return self._batches.pop(0) if self._batches else [{"type": "response.done"}]

    async def _connect(self, system_prompt: str) -> None:
        wire = _MockWire(self._pop_batch, before_event=self._before_event)
        self.wires.append(wire)
        self._ws = wire

    def response_creates(self) -> int:
        return sum(1 for wire in self.wires for msg in wire.sent if msg.get("type") == "response.create")

    def audio_appends(self) -> int:
        return sum(1 for wire in self.wires for msg in wire.sent if msg.get("type") == "input_audio_buffer.append")


async def _feed_vad_speech(session, *, voiced_ms: int = 160, silence_ms: int = 0, seq_start: int = 1) -> int:
    pcm = _pcm24k_tone(voiced_ms) + (bytes(int(24000 * 2 * silence_ms / 1000)) if silence_ms else b"")
    step = 960  # 20ms @ 24kHz
    seq = seq_start
    for i in range(0, len(pcm), step):
        session.media(HEADER.pack(2, time.monotonic(), seq) + pcm[i : i + step])
        seq += 1
        await asyncio.sleep(0)
    return seq


async def _create_scope(session, *, mode: str = "drive", consent: bool = True, **extra) -> None:
    session.owner = True
    await session.create({"modes": ["drive", "guide"], "mode": mode, "drive_consent": consent, **extra})


def _ws_reply(text: str) -> list[dict]:
    return [{"type": "response.text.delta", "delta": text}, {"type": "response.done"}]


class _CountingRealtimeAdapter(QwenRealtimeAdapter):
    def __init__(self, replies: list[str] | None = None) -> None:
        super().__init__("offline")
        self._replies = list(replies or ["done ok\n"])
        self.calls: list[int] = []
        self.closes = 0
        self.aborts = 0

    async def open(self, system_prompt: str) -> None:
        self._ws = SimpleNamespace()

    async def close(self, *, abort: bool = False) -> None:
        self.closes += 1
        self.aborts += int(abort)
        self._ws = None

    async def stream_turn(self, **kwargs):
        self.calls.append(kwargs["frame"].seq)
        yield self._replies.pop(0) if self._replies else "done ok\n"


def test_three_consecutive_held_turns_fail_immediately_without_calling_model_or_leaking_reason():
    marker = "private-field-example"
    raw_reason = f"frame held: focused password field has no bounds ({marker})"

    async def run():
        client = Client("success")
        s = client.session
        adapter = _CountingRealtimeAdapter(["done recovered\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        await agent.start()
        try:
            client.frame(1)
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": raw_reason}}))

            started = time.monotonic()
            for _ in range(3):
                await agent._run_utterance(bytes(640))
            elapsed = time.monotonic() - started

            assert elapsed < 0.5, f"held turns stalled for {elapsed:.2f}s"
            assert adapter.calls == []
            assert adapter.closes >= 3
            assert adapter.aborts == 3
            assert client.commands == []
            assert agent.stats["last_error"] == "frame_held"
            assert len(client.answers) == 3
            for ans in client.answers:
                assert "屏幕" in ans
                assert marker not in ans
                assert "password" not in ans
                assert "bounds" not in ans

            # Clearing hold + fresh frame must not auto-replay the 3 failed requests.
            await s.receive(json.dumps({"type": "client.state", "data": {}}))
            client.frame(2)
            await asyncio.sleep(0.02)
            assert adapter.calls == []
            assert client.commands == []

            # A new utterance after recovery works on the new post-clear frame.
            await agent._run_utterance(bytes(640))
            assert adapter.calls == [2]
            assert client.answers[-1] == "recovered"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["app_no_target", "app_no_target_with_old_frame", "guard_tripped"])
def test_sharing_disabled_or_guard_tripped_fails_immediately_without_leaking(case):
    secret = "PRIVATE_GUARD_TOKEN_99"

    async def run():
        client = Client("success")
        s = client.session
        adapter = _CountingRealtimeAdapter(["done unexpected\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        await agent.start()
        try:
            if case == "app_no_target":
                s.capture_mode = "app"
                s.target_app = None
            elif case == "app_no_target_with_old_frame":
                s.owner = True
                client.frame(1)
                assert s.ring.newest() is not None and agent._latest_frame is not None
                await s.create({"modes": ["drive"], "mode": "drive", "drive_consent": True, "capture": "app"})
            else:
                client.frame(1)
                s.frame_guard = SimpleNamespace(tripped=secret)

            started = time.monotonic()
            await agent._run_utterance(bytes(640))
            elapsed = time.monotonic() - started

            assert elapsed < 0.5, f"{case} stalled for {elapsed:.2f}s"
            assert adapter.calls == []
            assert adapter.closes >= 1
            assert client.commands == []
            assert len(client.answers) == 1
            assert "屏幕" in client.answers[0] or "共享" in client.answers[0]
            assert secret not in client.answers[0]
            expected_err = "sharing_disabled" if case.startswith("app_no_target") else "frame_held"
            assert agent.stats["last_error"] == expected_err
        finally:
            await agent.close()

    asyncio.run(run())


def test_online_and_same_scope_temporary_recovery_preserve_valid_tasks():
    seen: list[int] = []

    class Capture(_StubAdapter):
        async def stream_turn(self, **kwargs):
            seen.append(kwargs["frame"].seq)
            async for delta in super().stream_turn(**kwargs):
                yield delta

    async def run():
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=Capture(["done online\n", "done resumed\n"]), heartbeat_s=1.5)
        await agent.start()
        try:
            # Persistent online: immediate frame, no wait.
            client.frame(1)
            started = time.monotonic()
            await agent._run_utterance(bytes(640))
            assert time.monotonic() - started < 0.5
            assert seen == [1]
            assert client.answers == ["online"]

            # Temporary recovery in the same scope: hold -> in-hold frame -> clear -> post-clear frame.
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
            client.frame(2)  # In-hold frame must not satisfy recovery.
            await s.receive(json.dumps({"type": "client.state", "data": {}}))

            async def deliver_new_frame():
                await asyncio.sleep(0.02)
                client.frame(3)

            feeder = asyncio.create_task(deliver_new_frame())
            await agent._run_utterance(bytes(640))
            await feeder
            assert seen == [1, 3]
            assert client.answers == ["online", "resumed"]
            assert client.commands == []
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["mode", "consent", "capture_mode", "target_app", "display", "displays"])
def test_scope_change_during_recovery_blocks_old_request_in_new_scope(change):
    async def run():
        client = Client("success")
        s = client.session
        s.modes = {"drive", "guide", "dry-run"}
        if change == "mode":
            s.mode = "guide"
        elif change == "consent":
            s.consent = False
        elif change in ("capture_mode", "target_app"):
            s.capture_mode = "app"
            s.target_app = "Notes"
        elif change in ("display", "displays"):
            s.display = 1
            s.displays = {1: {"id": 1}, 2: {"id": 2}}

        adapter = _CountingRealtimeAdapter(["click 500 500\n", "done new_scope\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        await agent.start()
        try:
            client.frame(1)
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
            await s.receive(json.dumps({"type": "client.state", "data": {}}))

            async def mutate_scope_and_send_frame():
                await asyncio.sleep(0.02)
                if change == "mode":
                    s.mode = "drive"
                elif change == "consent":
                    s.consent = True
                elif change == "capture_mode":
                    s.capture_mode = "screen"
                    s.target_app = None
                elif change == "target_app":
                    s.target_app = "Mail"
                elif change == "display":
                    s.display = 2
                elif change == "displays":
                    s.displays = {1: {"id": 1}, 3: {"id": 3}}
                client.frame(2)

            feeder = asyncio.create_task(mutate_scope_and_send_frame())
            started = time.monotonic()
            await agent._run_utterance(bytes(640))
            elapsed = time.monotonic() - started
            await feeder

            assert elapsed < 0.5, f"scope change wait stalled for {elapsed:.2f}s"
            assert adapter.calls == []
            assert adapter.closes >= 1
            assert client.commands == []
            assert agent.stats["last_error"] == "scope_changed"
            assert len(client.answers) == 1
            assert "共享" in client.answers[0] or "权限" in client.answers[0]

            # A fresh utterance under the new scope executes normally.
            adapter._replies = ["done new_scope\n"]
            await agent._run_utterance(bytes(640))
            assert adapter.calls == [2]
            assert client.answers[-1] == "new_scope"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("recleared", [False, True])
def test_second_hold_during_recovery_fails_immediately_without_accepting_later_generation(recleared):
    async def run():
        client = Client("success")
        s = client.session
        adapter = _CountingRealtimeAdapter(["click 500 500\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        await agent.start()
        try:
            client.frame(1)
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
            await s.receive(json.dumps({"type": "client.state", "data": {}}))

            async def second_hold():
                await asyncio.sleep(0.02)
                s.note_frames_held("paused_again")
                if recleared:
                    s.note_frames_held(None)
                    client.frame(2)

            feeder = asyncio.create_task(second_hold())
            started = time.monotonic()
            await agent._run_utterance(bytes(640))
            elapsed = time.monotonic() - started
            await feeder

            assert elapsed < 0.5, f"second hold during recovery stalled for {elapsed:.2f}s"
            assert adapter.calls == []
            assert client.commands == []
            assert agent.stats["last_error"] == "frame_held"
            assert len(client.answers) == 1
            assert "paused_again" not in client.answers[0]
        finally:
            await agent.close()

    asyncio.run(run())


def test_takeover_during_recovery_wait_cancels_cleanly_without_error_transcript_or_resend():
    async def run():
        client = Client("success")
        s = client.session
        adapter = _CountingRealtimeAdapter(["click 500 500\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        await agent.start()
        try:
            client.frame(1)
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
            await s.receive(json.dumps({"type": "client.state", "data": {}}))

            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            async with asyncio.timeout(2):
                while agent.turn is None:
                    await asyncio.sleep(0)
                await asyncio.sleep(0.02)
                started = time.monotonic()
                await s.receive(
                    json.dumps(
                        {
                            "type": "computer.input.nack",
                            "data": {"scope": "user-input", "cmd_ids": []},
                        }
                    )
                )
                await asyncio.gather(agent.turn, return_exceptions=True)
                elapsed = time.monotonic() - started

            # Even if a fresh frame arrives right after takeover, the cancelled request must not resend.
            client.frame(2)
            await asyncio.sleep(0.02)

            assert elapsed < 0.5
            assert adapter.calls == []
            assert adapter.closes >= 1
            assert client.commands == []
            assert client.answers == []
            assert adapter.aborts == 1
            assert agent.stats["takeovers"] == 1
            assert agent._queue.empty()
            assert not s.pending and not s.acting
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["hold", "scope_change", "hold_clear_after_inspect", "hold_clear_after_click"])
def test_hold_or_scope_change_between_steps_stops_immediately_without_resending(event, monkeypatch):
    secret = "STEP_HOLD_SECRET_7"
    step1_inspect = event == "hold_clear_after_inspect"

    async def run():
        client = Client("success")
        s = client.session
        s.modes = {"drive", "guide", "dry-run"}
        first_reply = "inspect\n" if step1_inspect else "click 500 500\n"
        adapter = _CountingRealtimeAdapter([first_reply, "click 250 500\ndone bad\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5)
        orig_dispatch = agent._dispatch_dsl
        triggered = False

        async def after_first_step(*args, **kwargs):
            nonlocal triggered
            result = await orig_dispatch(*args, **kwargs)
            if not triggered:
                triggered = True
                if event == "hold":
                    s.note_frames_held(secret)
                elif event == "scope_change":
                    s.mode = "guide"
                else:
                    await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": secret}}))
                    await s.receive(json.dumps({"type": "client.state", "data": {}}))
                    client.frame(10)
            return result

        monkeypatch.setattr(agent, "_dispatch_dsl", after_first_step)
        await agent.start()
        try:
            client.frame(1)
            started = time.monotonic()
            await agent._run_utterance(bytes(640))
            elapsed = time.monotonic() - started

            assert elapsed < 0.5, f"inter-step {event} stalled for {elapsed:.2f}s"
            assert adapter.calls == [1]
            assert adapter.closes >= 1
            assert client.commands == ([] if step1_inspect else ["click 320 200"])
            if event.startswith("hold_clear_"):
                assert s.frame_hold() is None
            assert agent.stats["last_error"] == ("scope_changed" if event == "scope_change" else "frame_held")
            assert len(client.answers) == 1
            assert secret not in client.answers[0]
            assert "bad" not in client.answers[0]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    ["mode", "consent", "capture_mode", "target_app", "display", "displays", "new_generation"],
)
def test_vad_speech_captures_scope_at_onset_and_blocks_post_onset_change(change):
    async def run():
        client = Client("success")
        s = client.session
        if change == "mode":
            await _create_scope(s, mode="guide")
        elif change == "consent":
            await _create_scope(s, mode="guide", consent=False)
        elif change in ("capture_mode", "target_app"):
            await _create_scope(s, capture="app", target_app="Notes")
        elif change in ("display", "displays"):
            await _create_scope(s, displays=[{"id": 1}, {"id": 2}])
        else:
            await _create_scope(s)

        adapter = _MockWSAdapter([_ws_reply("click 500 500\n"), _ws_reply("done fresh_scope\n")])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, stream_audio_live=True, heartbeat_s=1.5, audio_gate=speech_gate()
        )
        await agent.start()
        try:
            client.frame(1)
            seq = await _feed_vad_speech(s, voiced_ms=160, seq_start=1)
            await agent.duplex.events.join()
            assert agent.duplex.gate.state == "open"
            assert adapter.audio_appends() >= 1

            # Mutate scope / generation AFTER speech onset via real Session messages.
            if change == "mode":
                await s.call("set_mode", mode="drive")
            elif change == "consent":
                await s.receive(json.dumps({"type": "client.state", "data": {"drive_consent": True}}))
            elif change == "capture_mode":
                await _create_scope(s, capture="screen")
            elif change == "target_app":
                await _create_scope(s, capture="app", target_app="Mail")
            elif change == "display":
                s.display = 2
            elif change == "displays":
                await _create_scope(s, displays=[{"id": 1}, {"id": 3}])
            elif change == "new_generation":
                await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
                await s.receive(json.dumps({"type": "client.state", "data": {}}))
                client.frame(2)

            # Finish the original utterance via real VAD silence endpointing.
            seq = await _feed_vad_speech(s, voiced_ms=40, silence_ms=750, seq_start=seq)
            async with asyncio.timeout(2):
                await agent.duplex.events.join()

            assert adapter.response_creates() == 0
            assert adapter.wires[0].closed
            assert client.commands == []
            assert agent.stats["last_error"] == ("frame_held" if change == "new_generation" else "scope_changed")
            assert len(client.answers) == 1

            # A fresh utterance spoken under the new scope runs normally.
            adapter._batches = [_ws_reply("done fresh_scope\n")]
            old_turn = agent.turn
            await _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq)
            async with asyncio.timeout(2):
                while agent.turn is old_turn:
                    await asyncio.sleep(0)
                await agent.turn
            assert adapter.response_creates() == 1
            assert client.answers[-1] == "fresh_scope"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["queued", "pending_recognition"])
def test_scope_change_while_queued_or_pending_recognition_blocks_execution(stage, monkeypatch):
    async def run():
        client = Client("success")
        s = client.session
        await _create_scope(s, capture="app", target_app="Notes")
        turn1_started, release_turn1, checking, release_rec = (asyncio.Event() for _ in range(4))

        if stage == "pending_recognition":

            async def fake_transcribe(self, pcm, rate):
                if not turn1_started.is_set():
                    return "查询状态"
                checking.set()
                await release_rec.wait()
                return "点保存"

            monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
            monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fake_transcribe)
        else:
            monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)

        class _GateAdapter(_CountingRealtimeAdapter):
            async def stream_turn(self, **kwargs):
                self.calls.append(kwargs["frame"].seq)
                if len(self.calls) == 1:
                    turn1_started.set()
                    await release_turn1.wait()
                    yield "done first\n"
                else:
                    yield "click 500 500\n"

        adapter = _GateAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5, audio_gate=speech_gate())
        await agent.start()
        try:
            client.frame(1)
            seq = await _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(2):
                await turn1_started.wait()
                turn1 = agent.turn
                if stage == "queued":
                    # Queue an already segmented request behind the active model turn.
                    from freefall.skydive.audio import VADUtterance

                    agent._enqueue_utterance(VADUtterance(bytes(3200), 0, 100, 100), seq)
                    assert not agent._queue.empty()
                    await _create_scope(s, capture="app", target_app="Mail")
                    release_turn1.set()
                    await turn1
                    while agent.turn is turn1:
                        await asyncio.sleep(0)
                    await agent.turn
                else:
                    await _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq)
                    await checking.wait()
                    await _create_scope(s, capture="app", target_app="Mail")
                    release_turn1.set()
                    release_rec.set()
                    await asyncio.gather(turn1, return_exceptions=True)
                    await agent.duplex.events.join()

            assert adapter.calls == [1]
            assert client.commands == []
            assert agent.stats["last_error"] == "scope_changed"
            assert not agent.holding_input()
        finally:
            release_turn1.set()
            release_rec.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["guide_to_drive", "new_generation", "sharing_disabled", "before_live_act_send"])
def test_scope_or_generation_change_during_stream_turn_blocks_dispatch(case, monkeypatch):
    async def run():
        client = Client("success")
        s = client.session
        await _create_scope(s, mode="guide" if case == "guide_to_drive" else "drive")
        mutated = False

        async def mutate_mid_stream(ev: dict) -> None:
            nonlocal mutated
            if mutated or ev.get("type") != "response.text.delta":
                return
            mutated = True
            if case == "guide_to_drive":
                s.mode = "drive"
            elif case == "new_generation":
                await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
                await s.receive(json.dumps({"type": "client.state", "data": {}}))
                client.frame(2)
            elif case == "sharing_disabled":
                await _create_scope(s, capture="app")

        if case == "before_live_act_send":
            orig_fresh = s.fresh

            async def mutate_during_fresh():
                await orig_fresh()
                s.mode = "guide"

            monkeypatch.setattr(s, "fresh", mutate_during_fresh)

        adapter = _MockWSAdapter(
            [_ws_reply("click 500 500\n"), _ws_reply("done ok_after\n")],
            before_event=None if case == "before_live_act_send" else mutate_mid_stream,
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=1.5, audio_gate=speech_gate())
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))

            assert client.commands == []
            assert adapter.wires[0].closed
            assert agent.stats["last_error"] == ("frame_held" if case == "new_generation" else "scope_changed")
            assert len(client.answers) == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_first_frame_startup_and_fast_audio_path_still_work():
    async def run():
        client = Client("success")
        s = client.session
        await _create_scope(s)
        adapter = _MockWSAdapter([_ws_reply("done first_frame\n"), _ws_reply("done fast_path\n")])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, stream_audio_live=True, heartbeat_s=1.5, audio_gate=speech_gate()
        )
        await agent.start()
        try:
            seq = await _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(2):
                while agent.turn is None:
                    await asyncio.sleep(0)
                await asyncio.sleep(0.02)
                client.frame(1)
                await agent.turn
            assert client.answers == ["first_frame"]
            assert adapter.response_creates() == 1

            old_turn = agent.turn
            previous_appends = adapter.audio_appends()
            seq = await _feed_vad_speech(s, voiced_ms=160, seq_start=seq)
            await agent.duplex.events.join()
            assert adapter.audio_appends() > previous_appends
            await _feed_vad_speech(s, voiced_ms=40, silence_ms=750, seq_start=seq)
            async with asyncio.timeout(2):
                while agent.turn is old_turn:
                    await asyncio.sleep(0)
                await agent.turn
            assert client.answers == ["first_frame", "fast_path"]
            assert adapter.response_creates() == 2
        finally:
            await agent.close()

    asyncio.run(run())
