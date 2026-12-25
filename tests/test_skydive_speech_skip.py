"""Offline regressions for PrivateReplay speech_skip disposition tracking."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.audio import local_speech
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER
from freefall.skydive import __main__ as cli
from freefall.skydive.eval.trace_cases import extract_cases
from freefall.skydive.private_replay import replay_root
from test_qwen_direct_session import _StubAdapter, _jpeg, _pcm24k_tone
from test_qwen_live_control import Client, speech_gate
from test_skydive_private_replay import Peer, read_index, setup, start


@pytest.fixture(autouse=True)
def isolate_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert replay_root().is_relative_to(tmp_path)


def _feed_vad_speech(
    session, *, voiced_ms: int = 160, silence_ms: int = 750, seq_start: int = 1, amp: int = 2400
) -> int:
    agent = session.live
    if agent.duplex:
        if seq_start == 1:
            agent.duplex.gate = speech_gate()
        agent.feed_audio(_pcm24k_tone(voiced_ms, amp=amp))
        if silence_ms:
            agent.flush_audio()
        return seq_start + voiced_ms // 20
    pcm = _pcm24k_tone(voiced_ms, amp=amp) + (bytes(int(24000 * 2 * silence_ms / 1000)) if silence_ms else b"")
    step = 960  # 20ms @ 24kHz
    seq = seq_start
    for i in range(0, len(pcm), step):
        session.media(HEADER.pack(2, 0.1 + i / 48000.0, seq) + pcm[i : i + step])
        seq += 1
    return seq


def _second_turn_session(monkeypatch):
    from freefall.skydive.adapters import qwen_realtime

    session, _, _ = setup(monkeypatch)

    async def connect(*args, **kwargs):
        # Each connection must supply its own session.created handshake.
        peer = Peer()
        peer.answers = iter(["done second\n"])
        return peer

    monkeypatch.setattr(qwen_realtime, "ws_connect", connect)
    return session


def _replay_cases(replay_dir, capsys) -> list[dict]:
    assert cli.main(["replay", "--cases", str(replay_dir)]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert len(data["episodes"]) == 1
    return data["episodes"][0]["cases"]


def test_real_writer_filler_barge_in_records_speech_skip_once_without_leaking_text(monkeypatch, capsys):
    async def run():
        s, _, peer = setup(monkeypatch)
        checking, release_turn1, release_rec = (asyncio.Event() for _ in range(3))
        turn1_started = asyncio.Event()
        orig_send = peer.send

        async def gated_send(raw):
            msg = json.loads(raw)
            if msg["type"] == "response.create":
                turn1_started.set()
                await release_turn1.wait()
            await orig_send(raw)

        peer.send = gated_send

        async def fake_transcribe(self, pcm, rate):
            if asyncio.current_task() is not s.live.duplex.worker:
                return "后台复核文本"
            checking.set()
            await release_rec.wait()
            return "嗯。"

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fake_transcribe)

        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                await turn1_started.wait()
                # Speak a sustained filler during turn 1.
                _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2700)
                await checking.wait()
                release_rec.set()
                while s.live.holding_input():
                    await asyncio.sleep(0.005)
                release_turn1.set()
                while s.live.stats["turns"] < 1 or s.live._busy:
                    await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            release_turn1.set()
            release_rec.set()
            await s.close()

        skips = [e for e in rows if e["kind"] == "speech_skip"]
        assert [(e["speech"], e["reason"]) for e in skips] == [(2, "filler")]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [1]

        cases = _replay_cases(replay.dir, capsys)
        assert cases == extract_cases(rows)
        assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
            (1, 1, "done", "none"),
            (2, None, "no_turn", "filler"),
        ]
        serialized = json.dumps(cases, ensure_ascii=False)
        assert "嗯" not in serialized and "后台复核文本" not in serialized

    asyncio.run(run())


def test_real_writer_superseded_pending_check_records_once_even_when_uncooperative(monkeypatch, capsys):
    async def run():
        from freefall.skydive.adapters import qwen_realtime

        s, _, peer = setup(monkeypatch)
        answers = iter(["done first\n", "done second\n"])
        turn1_started, release_turn1, check2_started, release_check2, check2_retired = (
            asyncio.Event() for _ in range(5)
        )
        peer.answers = answers
        orig_send = peer.send
        calls = 0

        async def gated_send(raw):
            nonlocal calls
            msg = json.loads(raw)
            if msg["type"] == "response.create":
                calls += 1
                if calls == 1:
                    turn1_started.set()
                    await release_turn1.wait()
            await orig_send(raw)

        peer.send = gated_send

        async def reconnect(*args, **kwargs):
            if calls > 0:
                peer.say("session.created")
            return peer

        monkeypatch.setattr(qwen_realtime, "ws_connect", reconnect)

        check_n = 0

        async def fake_transcribe(self, pcm, rate):
            nonlocal check_n
            if asyncio.current_task() is not s.live.duplex.worker:
                return "回放本地转写"
            check_n += 1
            if check_n == 1:
                check2_started.set()
                try:
                    await release_check2.wait()
                except asyncio.CancelledError:
                    pass
                check2_retired.set()
                return "改点这里"
            return "改成点确定"

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fake_transcribe)

        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                await turn1_started.wait()
                seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2600)
                await check2_started.wait()
                # Speech 3 finishes first and supersedes speech 2.
                _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2900)
                await check2_retired.wait()
                # Steering cancels the turn but drains its reply on the same socket.
                await s.live._cancel_event.wait()
                release_turn1.set()
                while s.live.stats["turns"] < 2 or s.live._busy:
                    await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            release_turn1.set()
            release_check2.set()
            await s.close()

        skips = [e for e in rows if e["kind"] == "speech_skip"]
        assert [(e["speech"], e["reason"]) for e in skips] == [(2, "superseded")]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [1, 3]

        cases = _replay_cases(replay.dir, capsys)
        assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
            (1, 1, "cancelled", "cancelled"),
            (2, None, "no_turn", "superseded"),
            (3, 2, "done", "none"),
        ]

    asyncio.run(run())


def test_real_writer_voice_burst_supersedes_queued_utterance(monkeypatch, capsys):
    async def run():
        s = _second_turn_session(monkeypatch)
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)

        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            # Feed speech 1 + silence + speech 2 synchronously without yielding to _loop.
            seq = _feed_vad_speech(s, voiced_ms=320, silence_ms=680, seq_start=1, amp=2400)
            _feed_vad_speech(s, voiced_ms=320, silence_ms=0, seq_start=seq, amp=2700)
            s.live.flush_audio()
            async with asyncio.timeout(3):
                while s.live.stats["turns"] < 1 or s.live._busy:
                    await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            await s.close()

        skips = [e for e in rows if e["kind"] == "speech_skip"]
        assert [(e["speech"], e["reason"]) for e in skips] == [(1, "superseded")]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [2]

        cases = _replay_cases(replay.dir, capsys)
        assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
            (1, None, "no_turn", "superseded"),
            (2, 1, "done", "none"),
        ]

    asyncio.run(run())


@pytest.mark.parametrize("case", ["queued_takeover", "check_takeover", "check_stop"])
def test_real_writer_takeover_and_stop_cancel_only_unstarted_speech(monkeypatch, capsys, case):
    async def run():
        s, app, peer = setup(monkeypatch)
        cmd_sent = asyncio.Event()
        checking, release_rec = (asyncio.Event() for _ in range(2))
        orig_app_send = app.send

        async def hold_command(raw):
            msg = json.loads(raw)
            if msg["type"] == "computer.commands":
                cmd_sent.set()
                return
            await orig_app_send(raw)

        app.send = hold_command

        if case == "queued_takeover":
            monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)
        else:

            async def fake_transcribe(self, pcm, rate):
                if asyncio.current_task() is not s.live.duplex.worker:
                    return "回放本地转写"
                checking.set()
                await release_rec.wait()
                return "点这里"

            monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
            monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fake_transcribe)

        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                await cmd_sent.wait()
                if case == "queued_takeover":
                    from freefall.skydive.audio import VADUtterance

                    s.live._enqueue_utterance(VADUtterance(bytes(3200), 0, 100, 100), seq)
                    assert not s.live._queue.empty()
                else:
                    _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2700)
                    await checking.wait()

                if case == "check_stop":
                    await s.live_stop()
                else:
                    await s.receive(
                        json.dumps({"type": "computer.input.nack", "data": {"scope": "user-input", "cmd_ids": []}})
                    )
                    await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            release_rec.set()
            await s.close()

        # Active turn 1 (which already sent a command) must NOT get a speech_skip.
        skips = [e for e in rows if e["kind"] == "speech_skip"]
        assert [(e["speech"], e["reason"]) for e in skips] == [(2, "cancelled")]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [1]

        cases = _replay_cases(replay.dir, capsys)
        assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
            (1, 1, "cancelled", "no_ack"),
            (2, None, "no_turn", "cancelled"),
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("block_case", "expected_reason", "expected_issue"),
    [
        ("frame_held", "frame_held", "paused"),
        ("sharing_disabled", "sharing_disabled", "paused"),
        ("scope_changed", "scope_changed", "rejected"),
    ],
)
def test_real_writer_authority_blocked_check_records_skip_without_leaking(
    monkeypatch, capsys, block_case, expected_reason, expected_issue
):
    secret = "SECRET_HOLD_REASON_99"

    async def run():
        s, _, peer = setup(monkeypatch)
        peer.answers = iter(["done first\n"])
        turn1_started, release_turn1, checking, release_rec = (asyncio.Event() for _ in range(4))
        orig_send = peer.send

        async def gated_send(raw):
            msg = json.loads(raw)
            if msg["type"] == "response.create":
                turn1_started.set()
                await release_turn1.wait()
            await orig_send(raw)

        peer.send = gated_send

        async def fake_transcribe(self, pcm, rate):
            if asyncio.current_task() is not s.live.duplex.worker:
                return "回放本地转写"
            checking.set()
            await release_rec.wait()
            return "帮我点确定"

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fake_transcribe)

        try:
            await s.create(
                {"modes": ["drive"], "mode": "drive", "drive_consent": True, "capture": "app", "target_app": "Notes"}
            )
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                await turn1_started.wait()
                if block_case == "sharing_disabled":
                    s.target_app = None
                    _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2700)
                else:
                    _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2700)
                    await checking.wait()
                    if block_case == "frame_held":
                        await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": secret}}))
                    else:
                        s.target_app = "Mail"
                release_turn1.set()
                release_rec.set()
                while s.live.holding_input() or s.live._busy:
                    await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            release_turn1.set()
            release_rec.set()
            await s.close()

        skips = [e for e in rows if e["kind"] == "speech_skip"]
        assert [(e["speech"], e["reason"]) for e in skips] == [(2, expected_reason)]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [1]

        cases = _replay_cases(replay.dir, capsys)
        assert cases[1] == {
            "speech": 2,
            "turn": None,
            "steps": [],
            "status": "no_turn",
            "issue": expected_issue,
            "commands": 0,
            "ack_ok": 0,
            "evidence": 0,
            "sent": False,
            "actions": [],
        }
        serialized = json.dumps(cases, ensure_ascii=False)
        assert secret not in serialized and "帮我点确定" not in serialized

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", ["takeover", "voice_barge_in"])
def test_real_writer_pre_utterance_cancel_records_speech_skip(monkeypatch, capsys, interrupt):
    async def run():
        s = _second_turn_session(monkeypatch)
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)

        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            # Pause after dequeue but before the first utterance event.
            joined = asyncio.Event()
            release_join = asyncio.Event()
            run_turn = s.live._run_utterance

            async def paused(*args, **kwargs):
                joined.set()
                await release_join.wait()
                await run_turn(*args, **kwargs)

            monkeypatch.setattr(s.live, "_run_utterance", paused)

            seq = _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                await joined.wait()
                assert s.live.stats["turns"] == 0
                if interrupt == "takeover":
                    await s.live.takeover("input")
                else:
                    release_join.set()
                    _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=seq, amp=2700)
                    while s.live.stats["turns"] < 1 or s.live._busy:
                        await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            release_join.set()
            await s.close()

        skips = [e for e in rows if e["kind"] == "speech_skip"]
        expected_reason = "cancelled" if interrupt == "takeover" else "superseded"
        assert [(e["speech"], e["reason"]) for e in skips] == [(1, expected_reason)]
        cases = _replay_cases(replay.dir, capsys)
        if interrupt == "voice_barge_in":
            assert [(case["speech"], case["status"]) for case in cases] == [(1, "no_turn"), (2, "done")]
        assert (cases[0]["speech"], cases[0]["turn"], cases[0]["status"], cases[0]["issue"]) == (
            1,
            None,
            "no_turn",
            expected_reason,
        )

    asyncio.run(run())


def test_real_writer_model_entered_filler_never_fabricates_speech_skip(monkeypatch, capsys):
    async def run():
        s, _, peer = setup(monkeypatch)
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)

        async def send_filler_transcript(raw):
            data = json.loads(raw)
            peer.sent.append(data)
            if data["type"] == "session.update":
                peer.say("session.updated")
            elif data["type"] == "response.create":
                peer.say("conversation.item.input_audio_transcription.completed", transcript="嗯。")
                peer.say("response.done", response={"status": "completed", "usage": {"input_tokens": 12}})

        peer.send = send_filler_transcript
        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            _feed_vad_speech(s, voiced_ms=160, silence_ms=750, seq_start=1)
            async with asyncio.timeout(3):
                while s.live.stats["turns"] < 1 or s.live._busy:
                    await asyncio.sleep(0.005)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
        finally:
            await s.close()

        assert not [e for e in rows if e["kind"] == "speech_skip"]
        assert [e["speech"] for e in rows if e["kind"] == "utterance"] == [1]
        cases = _replay_cases(replay.dir, capsys)
        assert [(c["speech"], c["turn"], c["steps"], c["status"]) for c in cases] == [(1, 1, [1], "incomplete")]

    asyncio.run(run())


def test_non_replay_flywheel_never_records_speech_skip(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(["done ok\n"]),
            flywheel_dir=tmp_path,
            record_replay=False,
        )
        await agent.start()
        try:
            client.frame(1)
            seq = _feed_vad_speech(s, voiced_ms=320, silence_ms=680, seq_start=1, amp=2400)
            _feed_vad_speech(s, voiced_ms=320, silence_ms=0, seq_start=seq, amp=2700)
            agent.flush_audio()
            async with asyncio.timeout(3):
                while agent.stats["turns"] < 1 or agent._busy:
                    await asyncio.sleep(0.005)
        finally:
            await agent.close()

        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text(encoding="utf-8").splitlines()]
        assert not any(r["kind"] == "speech_skip" for r in rows)

    asyncio.run(run())
