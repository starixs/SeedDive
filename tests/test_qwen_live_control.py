"""Drive the live protocol, including client result and takeover messages."""

import asyncio
import json
import time

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from test_qwen_direct_session import _StubAdapter, _jpeg


def speech_gate():
    from freefall.audio.silero import SileroDetector
    from freefall.skydive.audio_gate import AudioGate

    # Synthetic sine waves exercise the real packet/onset gate with deterministic VAD.
    return AudioGate(SileroDetector(probability=lambda samples: 1))


class Client:
    def __init__(self, outcome):
        self.outcome = outcome
        self.sent = asyncio.Event()
        self.commands = []
        self.answers = []
        self.states = []
        self.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), self)
        self.session.modes = {"drive", "background"}
        self.session.mode = "drive"

    def frame(self, seq):
        self.session.media(HEADER.pack(1, float(seq), seq) + _jpeg(640, 400, (seq * 20, 20, 20)))

    async def send(self, raw):
        msg = json.loads(raw)
        d = msg["data"]
        if msg["type"] == "live.state":
            self.states.append(d)
        if msg["type"] == "live.transcript":
            self.answers.append(d["text"])
        if msg["type"] != "computer.commands":
            return
        for item in d["cmds"]:
            self.commands.append(item["line"])
            self.sent.set()
            if self.outcome == "takeover":
                return
            if self.outcome == "missing":
                self.session.resolve(item["cmd_id"], None)
                return
            failed = self.outcome == "refused"
            result = {"cmd_id": item["cmd_id"], "ok": not failed}
            if failed:
                result["error"] = "stale_target"
            await self.session.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            if self.outcome in {"success", "refused"}:
                asyncio.get_running_loop().call_soon(self.frame, len(self.commands) + 1)


@pytest.mark.parametrize("outcome", ["success", "refused", "missing", "takeover", "frozen"])
def test_live_input_requires_ack_and_replans_on_latest_screen(outcome, tmp_path):
    async def run():
        client = Client(outcome)
        s = client.session
        replies = ["click 500 500\ntype wrong\nkey Enter\ndone false"]
        if outcome == "success":
            replies = ["click 500 500\n", "type correct\n", "done verified\n"]
        if outcome == "frozen":
            replies = ["click 500 500\n", "click 500 500\ndone false\n"]
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(replies),
            heartbeat_s=0.1,
            flywheel_dir=tmp_path,
        )
        await agent.start()
        client.frame(1)
        try:
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            async with asyncio.timeout(3):
                while agent.turn is None:
                    await asyncio.sleep(0)
                if outcome == "takeover":
                    await client.sent.wait()
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.input.nack",
                                "data": {
                                    "scope": "user-input",
                                    "cmd_ids": [s.cmd_id],
                                },
                            }
                        )
                    )
                await asyncio.gather(agent.turn, return_exceptions=True)
            assert not s.pending and not s.acting
            if outcome == "success":
                assert client.commands == ["click 320 200", 'type "correct"']
                assert client.answers == ["未能核实文字是否写入目标输入框。\n模型回复「verified」"]
            elif outcome == "frozen":
                assert client.commands == ["click 320 200"] * 2
                assert client.answers == ["ok"]
            else:
                assert client.commands == ["click 320 200"]
                assert "false" not in client.answers
        finally:
            await agent.close()
        rows = [json.loads(line) for line in agent.flywheel.trajectory_path.read_text().splitlines()]
        if outcome == "success":
            assert [r["payload"]["status"] for r in rows if r["kind"] == "turn_end"] == ["unknown"]
        if outcome == "takeover":
            assert agent.stats["takeovers"] == 1
            assert [r["payload"]["scope"] for r in rows if r["kind"] == "takeover"] == ["input"]

    asyncio.run(run())


def test_live_owns_and_closes_one_history_connection(monkeypatch):
    import sqlite3

    connect = sqlite3.connect
    opened = []

    def track(*args, **kwargs):
        db = connect(*args, **kwargs)
        opened.append(db)
        return db

    async def run():
        s = Client("success").session
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", track)
            agent = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")
        try:
            await agent.start()
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def test_cancel_before_first_text_turn_shares_one_nonblocking_disk_close(monkeypatch):
    import threading
    from types import SimpleNamespace

    async def run():
        s = Client("success").session
        agent = s._qwen_text_agent = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:")
        original = agent.context.store
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        entered, release = asyncio.Event(), threading.Event()
        calls, closing = [], []

        def close_disk():
            calls.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            if calls[-1] != owner:
                assert release.wait(5)

        monkeypatch.setattr(agent.context, "store", SimpleNamespace(path="synthetic.db", close=close_disk))
        try:
            job = s.job = asyncio.create_task(agent.run_text_once("synthetic"))
            await s.stop(False)
            assert job.cancelled() and agent._write_worker is None
            closing.append(asyncio.create_task(s._close_qwen_text_agent()))
            await asyncio.wait_for(entered.wait(), 5)
            assert calls[0] != owner
            closing.append(asyncio.create_task(agent.close()))
            await asyncio.sleep(0)
            for _ in range(2):
                closing[0].cancel()
                await asyncio.sleep(0)
                assert not any(task.done() for task in closing)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await closing[0]
            await closing[1]
            assert len(calls) == 1 and agent.context.writes.empty()
        finally:
            release.set()
            await asyncio.gather(*closing, return_exceptions=True)
            await s.close()
            original.close()

    asyncio.run(run())


def test_unstarted_disk_close_failure_still_releases_the_adapter(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    async def run():
        s = Client("success").session
        adapter = _StubAdapter([])
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        original = agent.context.store
        failed = Mock(side_effect=OSError("synthetic close failure"))
        monkeypatch.setattr(agent.context, "store", SimpleNamespace(path="synthetic.db", close=failed))
        monkeypatch.setattr(adapter, "close", AsyncMock())
        try:
            with pytest.raises(OSError, match="synthetic close failure"):
                await agent.close()
            failed.assert_called_once()
            adapter.close.assert_awaited_once()
        finally:
            await s.close()
            original.close()

    asyncio.run(run())


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_retired_writer_reports_only_the_error_type_once_and_preserves_close(monkeypatch, typed, cancel):
    from unittest.mock import AsyncMock, Mock

    from freefall.live import qwen_direct

    async def run():
        session = Client("success").session
        agent = QwenDirectLiveAgent(session, adapter=_StubAdapter([]), db_path=":memory:")
        entered, release = asyncio.Event(), asyncio.Event()
        failure = OSError("synthetic history detail /fixture/store")
        warning = Mock()

        async def finish():
            entered.set()
            await release.wait()
            raise failure

        monkeypatch.setattr(qwen_direct, "proxy_passwords", lambda: ())
        monkeypatch.setattr(agent.context, "close_after_writes", finish)
        monkeypatch.setattr(agent, "_try_live_strategy", AsyncMock(return_value=True))
        if typed:
            await agent.run_text_once("synthetic")
        else:
            await agent.start()
        writer = agent._write_worker
        assert writer is not None
        monkeypatch.setattr(qwen_direct._log, "warning", warning)
        try:
            await agent.stop_stream(session._live_writes)
            await agent.stop_stream(session._live_writes)
            await asyncio.wait_for(entered.wait(), 5)
            assert writer in session._live_writes and not writer.done()
            if cancel:
                writer.cancel()
            release.set()
            await asyncio.wait([writer])  # Let the callbacks run without retrieving the exception.
            assert not session._live_writes
            if cancel:
                warning.assert_not_called()
                with pytest.raises(asyncio.CancelledError):
                    await agent.close()
            else:
                warning.assert_called_once_with("qwen_direct_writer_failed exc_type=%s", "OSError")
                with pytest.raises(OSError) as observed:
                    await agent.close()
                assert observed.value is failure
        finally:
            release.set()
            if not writer.done():
                writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            await session.close()
            agent.context.store.close()

    asyncio.run(run())


def test_stop_acknowledges_before_locked_history_and_disconnect_drains(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))
    path = tmp_path / "history.db"

    class Adapter(_StubAdapter):
        closed = False

        async def close(self):
            self.closed = True

    async def run():
        client = Client("success")
        s = client.session
        adapter = Adapter(["done first\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=path)
        attempted = asyncio.Event()
        loop = asyncio.get_running_loop()

        def trace(sql):
            if sql.lstrip().startswith("INSERT"):
                loop.call_soon_threadsafe(attempted.set)

        db = agent.context.store.db
        db.set_trace_callback(trace)
        other = sqlite3.connect(path)
        await agent.start()
        stop = disconnect = None
        try:
            other.execute("BEGIN IMMEDIATE")
            client.frame(1)
            await agent._run_utterance(bytes(640))
            await asyncio.wait_for(attempted.wait(), 2)
            stop = asyncio.create_task(s.receive('{"type":"live.stop","data":{}}'))
            done, _ = await asyncio.wait({stop}, timeout=1)
            assert stop in done, "live.stop is blocked on the archive"
            await stop
            assert adapter.closed and s.live is None
            assert [d["on"] for d in client.states] == [False]
            assert other.execute("SELECT COUNT(*) FROM history_items").fetchone() == (0,)

            # Restart on the same file, then disconnect before either write commits.
            next_agent = s.live = QwenDirectLiveAgent(s, adapter=Adapter(["done second\n"]), db_path=path)
            await next_agent.start()
            client.frame(2)
            await next_agent._run_utterance(bytes(640))
            await s.live_stop()
            assert [d["on"] for d in client.states] == [False, False]
            disconnect = asyncio.create_task(s.close())
            async with asyncio.timeout(1):
                while not s._closed:
                    await asyncio.sleep(0)
            assert not disconnect.done()
        finally:
            other.close()
            if stop is not None:
                await stop
            await (disconnect or s.close())

        with closing(sqlite3.connect(path)) as check:
            assert check.execute("SELECT COUNT(*) FROM history_items").fetchone() == (2,)
        for retired in agent, next_agent:
            assert retired.stats["write_failures"] == 0
            with pytest.raises(sqlite3.ProgrammingError):
                retired.context.store.db.execute("SELECT 1")

    asyncio.run(run())


def test_interrupted_stop_still_finishes_the_writer_and_audio(tmp_path, monkeypatch):
    import sqlite3

    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    async def run():
        closing = asyncio.Event()

        from unittest.mock import AsyncMock
        from test_skydive_ws_window import _Peer, _Turn

        class Socket(_Peer):
            async def close(self):
                closing.set()
                await asyncio.Future()

        socket = Socket([_Turn("click 500 500", "点击")])
        socket.transport = None
        dial = AsyncMock(return_value=socket)
        monkeypatch.setattr("freefall.skydive.adapters.qwen_realtime.ws_connect", dial)
        client = Client("takeover")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=QwenRealtimeAdapter("offline"), stream_audio_live=True, flywheel_dir=tmp_path
        )
        await agent.start()
        dial.assert_not_called()
        client.frame(1)
        agent._queue.put_nowait(("utterance", (bytes(640), False)))
        async with asyncio.timeout(3):
            await client.sent.wait()
            dial.assert_awaited_once()
            stop = asyncio.create_task(s.live_stop())
            await closing.wait()
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop
            await s.close()
            assert agent._write_worker.done() and agent._worker.done()
            assert agent.duplex.current is None and agent.duplex.transport._closed
            assert agent.duplex.transport._turn is None and agent.adapter._ws is None
            with pytest.raises(sqlite3.ProgrammingError):
                agent.context.store.db.execute("SELECT 1")
            assert len(client.commands) == 1 and not s.pending

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["created", "updated", "cancel"])
def test_direct_handshake_failure_closes_socket_and_store(monkeypatch, stage):
    import sqlite3

    from freefall.skydive.adapters import qwen_realtime

    class Socket:
        def __init__(self):
            self.sent = []
            self.closed = 0
            self.transport = self
            self.waiting = asyncio.Event()

        def abort(self):
            self.closed += 1

        async def send(self, raw):
            self.sent.append(json.loads(raw)["type"])

        async def recv(self):
            if stage != "created" and not self.sent:
                return '{"type":"session.created"}'
            if stage == "cancel":
                self.waiting.set()
                await asyncio.Future()
            return '{"type":"error","error":{"message":"private detail"}}'

        async def close(self):
            self.closed += 1

    async def run():
        socket = Socket()

        from unittest.mock import AsyncMock

        connect = AsyncMock(return_value=socket)
        monkeypatch.setattr(qwen_realtime, "ws_connect", connect)
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        client = Client("success")
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=adapter)
        await agent.start()
        try:
            connect.assert_not_called()
            client.frame(1)
            request = asyncio.create_task(agent._run_utterance(bytes(640)))
            if stage == "cancel":
                await asyncio.wait_for(socket.waiting.wait(), 2)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            else:
                await request
                assert agent.stats["last_error"] == "RuntimeError"
                assert client.answers and "private detail" not in str(client.answers)
            connect.assert_awaited_once()
            assert socket.closed == 1 and adapter._ws is None
        finally:
            await agent.close()
        assert socket.sent == ([] if stage == "created" else ["session.update"])
        assert socket.closed == 1 and adapter._ws is None
        with pytest.raises(sqlite3.ProgrammingError):
            agent.context.store.db.execute("SELECT 1")
        assert agent._worker.done() and agent._write_worker.done()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("missing", "no_ack"),
        ("frozen", ""),
        ("refused", "stale_target"),
        ("success", ""),
    ],
)
def test_new_spoken_question_does_not_inherit_a_previous_replay_lock(outcome, reason):
    async def run():
        client = Client(outcome)
        s = client.session
        replies = ["click 500 500\ntype unexecuted\nkey Enter\ndone false\n"]
        if not reason:
            replies.append("done observed\n")
        replies.extend(["done checked\n", "done next\n"])
        adapter = _StubAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.08)
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            client.frame(3)
            await agent._run_utterance(bytes(640), "follow-up")
            await agent._run_utterance(bytes(640), "next question")
            follow, other = adapter.turn_texts[-2:]
            assert client.commands == ["click 320 200"]
            assert "follow-up" in follow and "unexecuted" not in follow
            if reason:
                assert agent.stats["last_error"] == reason
            assert "后续指令未执行" not in follow
            assert "后续指令未执行" not in other
        finally:
            await agent.close()

    asyncio.run(run())


def test_live_wait_replans_before_accepting_more_input(tmp_path):
    async def run():
        client = Client("success")
        s = client.session
        seen = []

        class Adapter(_StubAdapter):
            async def stream_turn(self, **kwargs):
                seen.append(kwargs["frame"].seq)
                async for delta in super().stream_turn(**kwargs):
                    yield delta
                if len(seen) == 1:
                    client.frame(2)

        adapter = Adapter(["wait 0\nclick 500 500\ndone premature\n", "done checked\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, flywheel_dir=tmp_path)
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            assert not client.commands
            assert seen == [1, 2]
            assert "wait->waited(" in adapter.turn_texts[1]
            assert client.answers == ["checked"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("delayed_result", [False, True])
def test_reverted_flash_does_not_establish_a_click_result(delayed_result, tmp_path, monkeypatch):
    async def run():
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(["click 500 500\n", "done saved\n" if delayed_result else "ask 是否已保存\n"]),
            heartbeat_s=0.1,
            flywheel_dir=tmp_path,
        )
        first_change = s.ring.wait_change_after

        async def flash(*args):
            changed = await first_change(*args)
            assert changed is not None and changed.seq == 2
            s.media(HEADER.pack(1, 3.0, 3) + _jpeg(640, 400, (20, 20, 20)))  # back to frame 1
            if delayed_result:
                asyncio.get_running_loop().call_soon(client.frame, 4)
            return changed

        monkeypatch.setattr(s.ring, "wait_change_after", flash)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 320 200"]
            if delayed_result:
                assert client.answers == ["saved"]
            else:
                assert "dispatched_no_visual_change" in agent.adapter.turn_texts[1]
                assert client.answers == ["是否已保存"]
        finally:
            await agent.close()
        evidence = agent.flywheel.trajectory_path.parent / "frames/evidence_000001.jpg"
        if delayed_result:
            assert evidence.read_bytes() == _jpeg(640, 400, (80, 20, 20))
        else:
            assert not evidence.exists()

    asyncio.run(run())


def test_fast_click_forwards_first_meaningful_frame_with_zero_settle_delay(tmp_path, monkeypatch):
    seen = []

    class Adapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            seen.append(kwargs["frame"].seq)
            async for delta in super().stream_turn(**kwargs):
                yield delta

    async def run():
        client = Client("frozen")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=Adapter(["click 500 500\n", "done ok\n"]),
            flywheel_dir=tmp_path,
        )
        first_change = s.ring.wait_change_after

        async def fail_if_waits_for_second_frame(*args, **kwargs):
            raise AssertionError("fast-brain click should not wait for a transition settle frame")

        async def render(ack, *args):
            monkeypatch.setattr(s.clock, "now", lambda: ack + 0.05)
            client.frame(2)
            first = await first_change(ack, *args)
            assert first is not None and first.seq == 2
            monkeypatch.setattr(s.ring, "wait_for", fail_if_waits_for_second_frame)
            return first

        monkeypatch.setattr(s.ring, "wait_change_after", render)
        await agent.start()
        s.media(HEADER.pack(1, 1.0, 1) + _jpeg(640, 400, (56, 36, 36)))
        try:
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 320 200"]
            assert seen == [1, 2]
        finally:
            await agent.close()
        evidence = agent.flywheel.trajectory_path.parent / "frames/evidence_000001.jpg"
        assert evidence.read_bytes() == _jpeg(640, 400, (40, 20, 20))

    asyncio.run(run())


def _frame_with_corner_tick(tick: bool) -> bytes:
    from io import BytesIO
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (640, 400), (240, 240, 240))
    if tick:
        # A clock tick in the top-right corner, far from the intended click.
        ImageDraw.Draw(im).rectangle((620, 2, 630, 12), fill=(20, 20, 20))
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_corner_tick_before_dispatch_vetoes_the_stale_click(tmp_path):
    async def run():
        client = Client("frozen")
        s = client.session

        class Adapter(_StubAdapter):
            async def stream_turn(self, **kwargs):
                if not self.turn_texts:
                    # The model saw frame 1, but the target changed before it answered.
                    s.media(HEADER.pack(1, 2.0, 2) + _frame_with_corner_tick(True))
                async for delta in super().stream_turn(**kwargs):
                    yield delta

        adapter = Adapter(["click 500 500\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.06, flywheel_dir=tmp_path)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 1.0, 1) + _frame_with_corner_tick(False))
            await agent._run_utterance(bytes(640))
            assert client.commands == []
            assert agent.stats["commands_dispatched"] == 0
            assert "stale_target" in adapter.turn_texts[1]
            assert not agent._unknown_lines
        finally:
            await agent.close()

    asyncio.run(run())


def test_unrelated_corner_noise_prompts_inspection_only_in_current_turn(tmp_path, monkeypatch):
    tiers = []

    class Adapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            tiers.append((kwargs["frame"].tier, kwargs["user_text"]))
            async for delta in super().stream_turn(**kwargs):
                yield delta

    async def run():
        client = Client("frozen")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=Adapter(["click 500 500\n", "done ok\n"]),
            heartbeat_s=0.06,
            flywheel_dir=tmp_path,
        )
        await agent.start()
        s.media(HEADER.pack(1, 1.0, 1) + _frame_with_corner_tick(False))

        # Anchor the repaint to the actual acknowledgement. A fixed timer
        # can instead fire during preparation, testing a pre-dispatch veto.
        observed = []
        wait_for_change = s.ring.wait_change_after
        tick = HEADER.pack(1, 2.0, 2) + _frame_with_corner_tick(True)

        async def after_ack(*args, **kwargs):
            if not observed and client.commands:
                asyncio.get_running_loop().call_soon(s.media, tick)
            changed = await wait_for_change(*args, **kwargs)
            if changed is not None:
                observed.append(changed.seq)
            return changed

        monkeypatch.setattr(s.ring, "wait_change_after", after_ack)
        try:
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 320 200"]
            assert observed == [2]
            assert "dispatched_no_visual_change" in tiers[1][1] and "inspect" in tiers[1][1]
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 320 200"]
            assert tiers[2][0] == "cruise" and "prev_receipt:" not in tiers[2][1]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.fixture
def without_local_asr(monkeypatch):
    # Onset-only interruption must not depend on the host's installed speech models.
    from freefall.audio import local_speech

    monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)


@pytest.mark.parametrize("after_takeover", [False, True])
def test_voice_burst_supersedes_a_queued_turn_before_the_worker_runs(without_local_asr, after_takeover):
    from freefall.live.base import resample_pcm16
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        received = asyncio.Event()
        turns = []

        class Voice(_StubAdapter):
            async def stream_turn(self, **kwargs):
                turns.append((kwargs["user_text"], kwargs["audio_pcm"]))
                received.set()
                yield "done ok\n"

        client = Client("success")
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=Voice([]))
        await agent.start()
        try:
            client.frame(1)
            if after_takeover:
                await agent.takeover()
            first = _pcm24k_tone(320)
            second = _pcm24k_tone(340, amp=2700)
            # Give the worker no scheduling gap across this speech boundary.
            for pcm in (first, bytes(960 * 32), second):
                for off in range(0, len(pcm), 960):
                    agent.feed_audio(pcm[off : off + 960])
            agent.flush_audio()
            async with asyncio.timeout(2):
                await received.wait()
                await agent.turn
            assert len(turns) == 1 and "VOICE BARGE-IN" in turns[0][0]
            expected = b"".join(resample_pcm16(second[i : i + 960], 24000, 16000) for i in range(0, len(second), 960))
            assert turns[0][1] == expected
            assert agent.stats["barge_ins"] == 1 and not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("voice", [True, False])
@pytest.mark.parametrize("bundled", [False, True])
def test_barge_in_and_recording_agree_after_background_noise(monkeypatch, voice, bundled):
    import struct

    from freefall.audio import local_speech
    from test_qwen_direct_session import _pcm24k_tone

    checked = []

    async def transcribe(self, pcm, rate):
        checked.append((pcm, rate))
        return "改点这里"

    monkeypatch.setattr(local_speech, "is_bundled", lambda _: bundled)
    monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)

    async def run():
        client = Client("success")
        agent = client.session.live = QwenDirectLiveAgent(client.session, adapter=_StubAdapter([]))
        try:
            # Leave the previous utterance pending and build up a background
            # noise floor. A constant DC offset alone must never interrupt.
            agent.feed_audio(_pcm24k_tone(400))
            agent.feed_audio(struct.pack("<h", 200) * (480 * 60))
            if voice:
                agent.feed_audio(_pcm24k_tone(400, amp=480))
            else:
                agent.feed_audio(struct.pack("<h", 1500) * (480 * 20))
            agent.flush_audio()
            if bundled and voice:
                assert agent.stats["barge_ins"] == 0
                assert not agent._speech_ready.is_set()
                (check,) = agent._speech_checks
                await check
            assert agent.stats["barge_ins"] == int(voice)
            pending = []
            while not agent._queue.empty():
                kind, payload = agent._queue.get_nowait()
                if kind == "utterance":
                    pending.append(payload[0])
            assert len(pending) == 1
            (pcm,) = pending
            assert checked == ([(pcm, 16000)] if bundled and voice else [])
            peak = max(struct.unpack(f"<{len(pcm) // 2}h", pcm))
            assert 400 < peak <= 480 if voice else peak > 4000
        finally:
            await agent.close()

    asyncio.run(run())


def test_sustained_voice_interrupts_blocked_response_without_losing_new_audio(without_local_asr):
    from freefall.live.base import resample_pcm16
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        reading = asyncio.Event()
        stopped = asyncio.Event()
        resumed = asyncio.Event()
        turns = []

        class Stalled(_StubAdapter):
            async def stream_turn(self, **kwargs):
                turns.append((kwargs["user_text"], kwargs["audio_pcm"]))
                if len(turns) == 1:
                    reading.set()
                    try:
                        await asyncio.Future()
                    finally:
                        stopped.set()
                else:
                    resumed.set()
                    yield "done corrected\n"

        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=Stalled([]))
        await agent.start()
        try:
            client.frame(1)
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(reading.wait(), 2)
            pcm = _pcm24k_tone(320)
            chunks = [pcm[i : i + 960] for i in range(0, len(pcm), 960)]
            for i, chunk in enumerate(chunks, 1):
                s.media(HEADER.pack(2, i * 0.02, i) + chunk)
                if i == 4:
                    assert agent.stats["barge_ins"] == 0
                if i == 5:
                    await asyncio.wait_for(stopped.wait(), 2)
            agent.flush_audio()
            await asyncio.wait_for(resumed.wait(), 2)
            await agent.turn
            assert len(turns) == 2 and "VOICE BARGE-IN" in turns[1][0]
            assert turns[1][1] == b"".join(resample_pcm16(c, 24000, 16000) for c in chunks)
            assert client.answers == ["corrected"] and not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["ready", "late", "takeover", "stop", "reject", "hold", "stalled_hold"])
def test_voice_correction_prepares_only_the_connection(without_local_asr, monkeypatch, case):
    import base64

    from freefall.live.base import resample_pcm16
    from freefall.skydive.adapters import qwen_realtime
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        reading = asyncio.Event()
        opening = asyncio.Event()
        release = asyncio.Event()
        delivered = asyncio.Event()
        sockets = []

        class Socket:
            def __init__(self):
                self.sent = []
                self.closed = False
                self.transport = self
                self.events = ["session.created", "session.updated", "response.text.delta", "response.done"]

            def abort(self):
                self.closed = True

            async def send(self, raw):
                assert not self.closed
                self.sent.append(json.loads(raw))

            async def recv(self):
                kind = self.events.pop(0)
                if kind == "response.text.delta" and self is sockets[0]:
                    reading.set()
                    await asyncio.Future()
                if kind == "session.updated" and self is not sockets[0] and len(sockets) == 2:
                    opening.set()
                    await release.wait()
                    if case == "reject":
                        return '{"type":"error"}'
                return json.dumps({"type": kind, "delta": "done corrected\n"})

            async def close(self):
                if self is not sockets[0] and case in {"stalled_hold", "takeover", "stop"}:
                    # The peer never acknowledges the close during an incomplete handshake.
                    await release.wait()
                self.closed = True

        async def connect(*args, **kwargs):
            assert not sockets or sockets[-1].closed
            sockets.append(Socket())
            return sockets[-1]

        class Desktop(Client):
            async def send(self, raw):
                await super().send(raw)
                if self.answers:
                    delivered.set()

        monkeypatch.setattr(qwen_realtime, "ws_connect", connect)
        client = Desktop("success")
        s = client.session
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, stream_audio_live=True, heartbeat_s=0.05)
        agent.duplex.gate = speech_gate()
        await agent.start()
        try:
            assert not sockets
            client.frame(1)
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            async with asyncio.timeout(2):
                await reading.wait()
                old = agent.turn
                pcm = _pcm24k_tone(320)
                agent.feed_audio(pcm)
                await asyncio.gather(old, return_exceptions=True)
                await agent.duplex.events.join()
                assert agent.duplex.gate.state == "open" and sockets[0].closed
                assert len(sockets) == 1 and agent.stats["barge_ins"] == 1
                if case == "hold":
                    s.note_frames_held("private")
                if case == "ready":
                    release.set()
                agent.flush_audio()
                await agent.duplex.events.join()
                if case == "hold":
                    assert agent.stats["last_error"] == "frame_held" and len(client.answers) == 1
                    assert len(sockets) == 1 and not client.commands
                    return
                await opening.wait()
                if case != "ready":
                    assert [m["type"] for m in sockets[1].sent] == ["session.update"]
                if case == "stop":
                    await agent.close()
                    assert sockets[1].closed and agent._worker.done()
                    assert len(sockets[1].sent) == 1 and not client.commands
                    return
                if case == "takeover":
                    await agent.takeover()
                    assert sockets[1].closed and agent.duplex.gate.state == "closed"
                    assert len(sockets[1].sent) == 1
                    agent.feed_audio(pcm)
                    agent.flush_audio()
                if case == "stalled_hold":
                    s.note_frames_held("private")
                release.set()
                await delivered.wait()
                await agent.turn
                assert not client.commands and agent.stats["barge_ins"] == 1
                if case in {"reject", "stalled_hold"}:
                    assert len(sockets) == 2 and sockets[1].closed
                    assert [m["type"] for m in sockets[1].sent] == ["session.update"]
                    assert agent.stats["last_error"] == ("RuntimeError" if case == "reject" else "frame_held")
                    assert len(client.answers) == 1 and "corrected" not in client.answers
                    return
                assert len(sockets) == (3 if case == "takeover" else 2)
                messages = sockets[-1].sent
                assert ("VOICE BARGE-IN" in json.dumps(messages)) == (case != "takeover")
                assert sum(m["type"] == "response.create" for m in messages) == 1
                audio = b"".join(base64.b64decode(m["audio"]) for m in messages if "audio" in m)
                assert audio == resample_pcm16(pcm, 24000, 16000)
                assert client.answers == ["corrected"]
        finally:
            release.set()
            if not agent._closed:
                await agent.close()

    if case == "takeover":
        # Adjacent interrupts can share one coarse clock tick (Windows GetTickCount64).
        monkeypatch.setattr(time, "monotonic", lambda: 1234.5)
    asyncio.run(run())


def test_voice_barge_in_stops_pending_client_input_before_model_socket_close(without_local_asr):
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        labels = []
        closing = asyncio.Event()
        release = asyncio.Event()

        class Desktop(Client):
            async def send(self, raw):
                message = json.loads(raw)
                if message["type"] == "computer.label.updated":
                    labels.append(message["data"]["label"])
                await super().send(raw)

        class Socket:
            async def close(self):
                closing.set()
                await release.wait()

        class Model(QwenRealtimeAdapter):
            async def open(self, prompt):
                self._ws = Socket()

            async def stream_turn(self, **kwargs):
                yield "click 500 500\n"

        client = Desktop("takeover")
        agent = client.session.live = QwenDirectLiveAgent(
            client.session, adapter=Model("offline"), audio_gate=speech_gate()
        )
        await agent.start()
        try:
            client.frame(1)
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            async with asyncio.timeout(3):
                await client.sent.wait()
                agent.feed_audio(_pcm24k_tone(160))
                await closing.wait()
                assert labels[-1] == "Listening"
                assert agent.stats["barge_ins"] == 1
                assert len(client.commands) == 1
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_second_takeover_during_close_cannot_reuse_the_previous_socket():
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    async def run():
        closing = asyncio.Event()
        sent = []

        class Socket:
            async def send(self, raw):
                if closing.is_set():
                    raise AssertionError("sent audio to the retired socket")
                sent.append(json.loads(raw)["type"])

            async def close(self):
                closing.set()
                await asyncio.Future()

        adapter = QwenRealtimeAdapter("offline")
        adapter._ws = Socket()
        assert await adapter.push_live_audio(bytes(640))
        async with asyncio.timeout(1):
            teardown = asyncio.create_task(adapter.close())
            await closing.wait()
            teardown.cancel()
            with pytest.raises(asyncio.CancelledError):
                await teardown
        assert not await adapter.push_live_audio(bytes(640))
        assert not adapter._prestreamed
        assert sent == ["input_audio_buffer.append"]

    asyncio.run(run())


def test_nack_discards_unread_model_response_and_queued_voice():
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.reading = asyncio.Event()
            self.closed = False
            self.requests = 0

        async def send(self, raw):
            if json.loads(raw)["type"] == "response.create":
                self.requests += 1

        async def recv(self):
            self.reading.set()
            await asyncio.Future()

        async def close(self):
            self.closed = True

    async def run():
        client = Client("success")
        s = client.session
        socket = Socket()
        adapter = QwenRealtimeAdapter("test")
        adapter._ws = socket
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        await agent.start()
        try:
            client.frame(1)
            for _ in range(2):
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(socket.reading.wait(), 2)
            await s.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "user-input", "cmd_ids": []}}))
            assert socket.closed
            assert agent._queue.empty() and socket.requests == 1
            assert not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "delta"),
    [
        ("failed", "click 500 500"),
        ("incomplete", "invoice"),
        ("canceled", "done invoice\n"),
        ("cancelled", "ask invoice\n"),
        ("incomplete", "draw_label 120 100 inv"),
        ("completed", "done invoice"),
    ],
)
def test_live_response_status_controls_final_output(status, delta):
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.incoming = []
            self.requests = 0

        async def send(self, raw):
            if json.loads(raw)["type"] == "response.create":
                self.requests += 1
                self.incoming.extend(
                    [
                        json.dumps({"type": "response.text.delta", "delta": delta}),
                        json.dumps(
                            {
                                "type": "response.done",
                                "response": {
                                    "status": status,
                                    "usage": {"output_tokens": 2},
                                },
                            }
                        ),
                    ]
                )

        async def recv(self):
            return self.incoming.pop(0)

        async def close(self):
            pass

    async def run():
        client = Client("success")
        s = client.session
        adapter = QwenRealtimeAdapter("offline")
        socket = adapter._ws = Socket()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=2)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(bytes(640))
            assert not client.commands and socket.requests == 1
            assert adapter.last_telemetry.output_tokens == 2
            assert ("invoice" in client.answers) == (status == "completed")
            assert (adapter._ws is None) == (status != "completed")
            assert adapter.last_telemetry.cancelled == status.startswith("cancel")
            if delta.startswith("draw"):
                assert agent.stats["stream_cancels_emitted"] == 1
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["direct", "no_frame", "held", "windows", "guest", "legacy"])
def test_direct_sends_detected_speech_early_only_in_the_native_session(monkeypatch, case):
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        client = Client("success")
        s = client.session
        s.owner = case != "guest"
        s.platform = "windows" if case == "windows" else None
        if case != "legacy":
            s.capabilities.add("seed.direct")
        s.cfg.live_provider = "qwen-direct:qwen3.8-omni-flash-realtime"
        from test_lazy_transport import Peer
        from unittest.mock import AsyncMock

        peer = Peer()
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr("freefall.skydive.adapters.qwen_realtime.ws_connect", dial)
        monkeypatch.setattr(Config, "api_key", lambda self, vendor: "offline")
        await s.live_start()
        try:
            assert client.states[-1]["fps"] == s.live.backend.max_fps
            if case != "no_frame":
                client.frame(1)
            if case == "held":
                s.frames_held = ("secure", s.clock.now())
            agent = s.live
            agent.duplex.gate = speech_gate()
            agent.feed_audio(bytes(960 * 10) + _pcm24k_tone(40))
            await agent.duplex.events.join()
            dial.assert_not_called()
            agent.feed_audio(_pcm24k_tone(300))
            await agent.duplex.events.join()
            assert agent.duplex.gate.state == "open"
            if case == "held":
                dial.assert_not_called()
                assert not peer.sent and not peer.audio
                assert agent.turn is None
                agent.feed_audio(bytes(960 * 35))
                await agent.duplex.events.join()
                assert agent.duplex.gate.state == "closed"
                assert not peer.audio
            assert agent.turn is None
            if case == "direct":
                await asyncio.wait_for(peer.appended.wait(), 2)
                dial.assert_awaited_once()
                assert peer.audio and {m["type"] for m in peer.sent} == {"session.update", "input_audio_buffer.append"}
            else:
                dial.assert_not_called()
                assert not peer.sent
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["takeover", "close"])
def test_pending_live_audio_is_discarded_on_interrupt(stop):
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.started = asyncio.Event()
            self.resume = asyncio.Event()
            self.appends = 0

        async def send(self, raw):
            if json.loads(raw)["type"] == "input_audio_buffer.append":
                self.appends += 1
                self.started.set()
                await self.resume.wait()

        async def close(self):
            pass

    async def run():
        from test_qwen_direct_session import _pcm24k_tone

        client = Client("success")
        s = client.session
        socket = Socket()

        class Offline(QwenRealtimeAdapter):
            async def open(self, prompt):
                self._ws = socket

        adapter = Offline("offline")
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, stream_audio_live=True, audio_gate=speech_gate())
        await agent.start()
        try:
            client.frame(1)
            agent.feed_audio(_pcm24k_tone(320))
            await agent.duplex.events.join()
            await asyncio.wait_for(socket.started.wait(), 2)
            # The network never resumes on its own. Stopping must release the
            # in-flight write as well as the queued tail, with no second append.
            async with asyncio.timeout(2):
                if stop == "takeover":
                    await agent.takeover()
                else:
                    await agent.close()
                assert agent.duplex.transport._turn is None
                assert agent.duplex.current is None
            assert socket.appends == 1
            assert adapter._ws is None
        finally:
            socket.resume.set()
            if not agent._closed:
                await agent.close()

    asyncio.run(run())


def test_bound_legacy_value_must_not_be_a_truncated_preview():
    from freefall.server.dispatch import _bound_text_verified

    text = "字" * 200
    legacy = {"via": "ax-insert", "value": text}
    assert not _bound_text_verified(legacy, text)
    assert not _bound_text_verified(dict(legacy, value="abc", truncated=True), "abc")
    assert _bound_text_verified(dict(legacy, value=text[:-1]), text[:-1])
    assert _bound_text_verified({"via": "ax-insert", "ax_result": "insertion_verified"}, text)


@pytest.mark.parametrize(
    "via,evidence,screen,platform,verified",
    [
        ("", {"value": ""}, "changed", "macos", False),
        ("ax-value", {"value": "abc"}, "same", "macos", True),
        ("ax-value", {"value": "abc"}, "same", "implicit", True),
        ("ax-insert", {"value": "abc"}, "same", "macos", True),
        ("ax-value", {"value": "abcd"}, "same", "macos", False),
        ("pid-events", {"value": "abc"}, "same", "macos", False),
        ("ax-value", {"value": "abc"}, "absent", "macos", False),
        ("ax-value", {"value": "abc"}, "same", None, False),
        ("ax-value", {"ax_result": "insertion_verified"}, "same", "macos", True),
        ("ax-insert", {"ax_result": "insertion_verified"}, "same", "implicit", True),
        ("ax-insert", {"ax_result": "insertion_verified"}, "absent", "macos", False),
        ("ax-insert", {"ax_result": "insertion_verified"}, "same", None, False),
        ("pid-events", {"ax_result": "insertion_verified"}, "same", "macos", False),
        ("ax-value", {"ax_result": "insertion_verified"}, "same", "linux", False),
        ("ax-value", {"ax_result": "insertion_verified", "value": "abc"}, "same", "macos", False),
        ("ax-value", {"ax_result": "unverified", "value": "abc"}, "same", "macos", False),
    ],
)
def test_background_type_follows_bound_click_on_unchanged_heartbeat(
    via, evidence, screen, platform, verified, monkeypatch
):
    from brain_host import as_brain_host

    if platform:
        as_brain_host(monkeypatch, "macos")

    class Field(Client):
        async def send(self, raw):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                await super().send(raw)
                return
            (item,) = msg["data"]["cmds"]
            self.commands.append(item)
            seq = len(self.commands) + 1
            result = {"ok": True, "cmd_id": item["cmd_id"]}
            if seq == 2:
                result["observed"] = {"text_target": "bound"}
                image = _jpeg(640, 400, (20, 20, 20))
            else:
                result["observed"] = {"via": via, **evidence}
                image = _jpeg(640, 400, (70 if screen == "changed" else 20, 20, 20))
            self.session.resolve(item["cmd_id"], result)
            if seq == 2 or screen != "absent":
                asyncio.get_running_loop().call_soon(self.session.media, HEADER.pack(1, float(seq), seq) + image)

    async def run():
        client = Field("bound")
        s = client.session
        if platform:
            s.owner = True
            if platform != "implicit":
                s.platform = platform
            s.capabilities.add("seed.direct")
        s.mode = "background"
        s.modes.add("background")
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=_StubAdapter(["click 500 500\n", "type abc\n", "done verified\n"]), heartbeat_s=0.1
        )
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(bytes(640))
            click, write = client.commands
            assert write["after_click"] == click["cmd_id"]
            assert write["frame_seq"] > click["frame_seq"]
            if screen == "changed" or verified:
                assert client.answers == (
                    ["verified"] if verified else ["未能核实文字是否写入目标输入框。\n模型回复「verified」"]
                )
                assert ("type->field_value_verified" in agent.adapter.turn_texts[-1]) is verified
                assert ("核对目标输入框" in agent.adapter.turn_texts[-1]) is (not verified)
            else:
                assert "type->dispatched_no_visual_change" in agent.adapter.turn_texts[-1]
                assert "核对目标输入框" in agent.adapter.turn_texts[-1]
                assert client.answers == ["未能核实文字是否写入目标输入框。\n模型回复「verified」"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["hold", "cleared", "resumed"])
def test_direct_requires_a_new_shared_frame_after_hold(case):
    class Capture(_StubAdapter):
        async def stream_turn(self, **kwargs):
            seen.append(kwargs["frame"].seq)
            async for delta in super().stream_turn(**kwargs):
                yield delta

    seen = []

    async def run():
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=Capture(["done ok"]), heartbeat_s=0.1)
        await agent.start()
        try:
            client.frame(1)
            await s.receive(json.dumps({"type": "client.state", "data": {"frames_held": "secure"}}))
            client.frame(2)  # A frame in flight during the hold cannot establish recovery.
            if case != "hold":
                await s.receive(json.dumps({"type": "client.state", "data": {}}))
            if case == "resumed":
                loop = asyncio.get_running_loop()
                loop.call_soon(client.frame, 3)
                loop.call_soon(client.frame, 4)
            await agent._run_utterance(bytes(3200))
            if case == "resumed":
                assert seen == [4]
                assert client.answers == ["ok"]
            else:
                assert not seen
                assert agent.stats["last_error"] == "frame_held"
                assert len(client.answers) == 1 and "屏幕" in client.answers[0]
            assert not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("origin", [(0, 0), (-320, 50)])
def test_direct_click_keeps_model_frame_and_shot_pixels_through_a_refresh(origin, monkeypatch):
    import time

    from brain_host import as_brain_host
    from freefall.skydive.dsl import ActionCommand

    as_brain_host(monkeypatch, "macos")

    class Capture(Client):
        async def send(self, raw):
            msg = json.loads(raw)
            if msg["type"] == "computer.commands":
                self.wire = msg["data"]["cmds"][0]
            await super().send(raw)

    async def run():
        client = Capture("missing")
        s = client.session
        s.owner, s.platform = True, "macos"
        s.capabilities.add("seed.direct")
        s.display = 7
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]))
        await agent.start()
        try:
            client.frame(1)
            source = s.ring.newest()
            client.frame(9)
            s.media(HEADER.pack(1, 10.0, 10) + source.jpeg)
            agent.update_pointer(0, 0, display_origin=origin, display_size=(320, 200))
            await agent._dispatch_dsl(ActionCommand("click", {"x": 500, "y": 500}), source, time.monotonic())
            assert client.commands == ["click 320 200"]
            assert client.wire["target"] == {"x": 320, "y": 200, "display": 7}
            assert client.wire["frame_seq"] == client.wire["seq"] == 1
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("early_frame", [False, True])
def test_direct_wait_wakes_on_a_settled_new_view_without_auto_wake(early_frame):
    import time

    from freefall.skydive.dsl import ActionCommand

    async def run():
        client = Client("normal")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), auto_screen_wake=False)
        await agent.start()
        try:
            client.frame(1)
            original = agent._latest_frame
            agent.diff_detector.settle_ms = 0
            if early_frame:
                client.frame(9)
            else:
                asyncio.get_running_loop().call_soon(client.frame, 9)
            asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, 10.0, 10) + _jpeg(640, 400, (180, 20, 20)))
            async with asyncio.timeout(1):
                receipt, control = await agent._dispatch_dsl(
                    ActionCommand("wait", {"ms": 5000}), original, time.monotonic()
                )
            assert "screen_settled" in receipt and control == "observe"
            assert agent._latest_frame.seq == 10 and not client.commands and agent._queue.empty()
            assert not agent.diff_detector.waiting_for_change
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("wake,record", [(False, False), (True, False), (False, True)])
def test_frame_diff_requires_a_consumer(wake, record, tmp_path, monkeypatch):
    from unittest.mock import patch

    monkeypatch.delenv("STARDIVE_FLYWHEEL_DIR", raising=False)

    async def run():
        client = Client("normal")
        agent = client.session.live = QwenDirectLiveAgent(
            client.session,
            adapter=_StubAdapter([]),
            auto_screen_wake=wake,
            flywheel_dir=tmp_path if record else None,
        )
        try:
            with patch.object(type(agent.diff_detector), "feed", return_value=(True, 0.2, False)) as feed:
                client.frame(1)
                assert agent._latest_frame.seq == 1 and agent._frame_arrived.is_set()
                assert feed.call_count == int(wake or record)
                assert agent.stats["screen_wakes"] == 0
                client.frame(2)
                assert agent.stats["screen_wakes"] == int(wake)
        finally:
            await agent.close()

        if record:
            assert (agent.flywheel.dir / "frames/f_000002.jpg").read_bytes() == agent._latest_frame.jpeg

    asyncio.run(run())


def test_opted_in_screen_wakes_once_per_change_and_gives_voice_priority():
    from unittest.mock import patch

    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        client = Client("normal")
        agent = client.session.live = QwenDirectLiveAgent(
            client.session, adapter=_StubAdapter([]), auto_screen_wake=True
        )

        def frame(seq, changed=False, ratio=0.0, settled=False):
            with patch.object(agent.diff_detector, "feed", return_value=(changed, ratio, settled)):
                client.frame(seq)

        try:
            frame(1, True, 1.0)
            assert agent._queue.empty()
            frame(2, True, 0.25)
            assert agent._queue.get_nowait()[1][0] == "popup_changed"
            frame(3, settled=True)
            frame(4, settled=True)
            frame(5, True, 0.05)
            assert agent._queue.empty()
            frame(6, settled=True)
            assert agent._queue.get_nowait()[1][0] == "screen_settled"
            frame(7, settled=True)
            frame(8, True, 0.08)
            agent.cancel_tools()
            frame(9, settled=True)
            agent.feed_audio(_pcm24k_tone(400))
            assert agent.vad.is_speaking
            frame(10, True, 0.9)
            assert agent._queue.empty()
            assert agent.stats["screen_wakes"] == 2
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("owner, direct", [(True, True), (False, True), (True, False)])
def test_live_final_review_belongs_to_the_authenticated_native_client(owner, direct, monkeypatch):
    from brain_host import as_brain_host
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "macos")

    async def run():
        client = Client("success")
        s = client.session
        s.owner = owner
        s.platform = "macos"
        if direct:
            s.capabilities.add("seed.direct")
        old = WireGate.risk
        reviews = []

        async def observed(self, *args, **kwargs):
            reviews.append(self.direct)
            return await old(self, *args, **kwargs)

        monkeypatch.setattr(WireGate, "risk", observed)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=_StubAdapter(["click 500 500\n", "done verified\n"]), heartbeat_s=0.2
        )
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            if owner and direct:
                assert not reviews
                assert client.commands == ["click 320 200"]
            else:
                assert reviews
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "frozen", "missing", "refused", "takeover"])
def test_replay_correlates_voice_with_actual_result(tmp_path, outcome, capsys):
    from freefall.skydive import __main__ as cli
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        client = Client(outcome)
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(["click 500 500\n", "done PRIVATE\n"]),
            flywheel_dir=tmp_path,
            heartbeat_s=0.1,
        )
        await agent.start()
        try:
            client.frame(1)
            pcm = _pcm24k_tone(400) + bytes(48000)
            for packet, pos in enumerate(range(0, len(pcm), 960), 100):
                s.media(HEADER.pack(2, packet / 50, packet) + pcm[pos : pos + 960])
            async with asyncio.timeout(3):
                await client.sent.wait()
                if outcome == "takeover":
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.input.nack",
                                "data": {
                                    "scope": "user-input",
                                    "cmd_ids": [s.cmd_id],
                                },
                            }
                        )
                    )
                await asyncio.gather(agent.turn, return_exceptions=True)
        finally:
            await agent.close()
        assert client.commands == ["click 320 200"]
        return agent.flywheel.dir

    episode = asyncio.run(run())
    rows = [json.loads(r) for r in (episode / "trajectory.jsonl").read_text().splitlines()]
    audio = [r for r in rows if r["kind"] == "audio"]
    assert [r["audio_seq"] for r in audio] == list(range(100, 170))
    assert audio[0]["client_ts"] == 2.0
    end, start = [r["payload"] for r in rows if r["kind"] in ("speech_end", "utterance")]
    assert end["audio_seq"] == start["audio_seq"] and start["turn"] == 1
    assert cli.main(["replay", str(episode)]) == 0
    out = capsys.readouterr().out
    assert "PRIVATE" not in out and "PRIVATE" not in (episode / "trajectory.jsonl").read_text()
    assert out.index("utterance") < out.index("model_start") < out.index("first_output") < out.index("action")
    assert "action turn=1 step=1 frame_seq=1 verb=click" in out
    assert out.count("ms dispatch ") == 1
    assert "status=verified" not in out
    if outcome == "success":
        assert "status=dispatched evidence_seq=2" in out and "turn_end turn=1 status=done" in out
    elif outcome == "frozen":
        assert "receipt turn=1 step=1 status=dispatched" in out
        assert "evidence_seq=" not in out and "turn_end turn=1 status=done" in out
    elif outcome == "takeover":
        assert "takeover" in out and "turn_end turn=1 status=cancelled" in out
    else:
        assert "turn_end turn=1 status=failed" in out
        expected = "unknown" if outcome == "missing" else "failed"
        assert f"receipt turn=1 step=1 status={expected}" in out


def test_replay_distinguishes_history_step_from_original_frame(tmp_path, capsys):
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from freefall.skydive.replay import replay

    async def run():
        client = Client("success")
        s = client.session
        replies = iter(["wait 0", "load_history 1", "done ok"])

        class Model(QwenRealtimeAdapter):
            async def open(self, prompt):
                pass

            async def stream_turn(self, **kwargs):
                if kwargs["frame"].seq == 7:
                    client.frame(9)
                yield next(replies)

        agent = s.live = QwenDirectLiveAgent(s, adapter=Model("offline"), flywheel_dir=tmp_path)
        await agent.start()
        try:
            client.frame(7)
            await agent._run_utterance(bytes(640))
            return agent.flywheel.dir
        finally:
            await agent.close()

    folder = asyncio.run(run())
    assert replay(folder) == 0
    out = capsys.readouterr().out
    assert "recall step=3 source_step=1 frame_seq=7" in out
    assert "view step=3 frame_seq=9" in out
    frames = folder / "frames"
    assert (frames / "view_000001.jpg").read_bytes() == (frames / "recall_000003.jpg").read_bytes()


def test_replay_pins_actual_model_view_and_evidence_when_diff_skips_both(tmp_path, monkeypatch):
    class Images(_StubAdapter):
        async def stream_turn(self, **kwargs):
            frames.append(kwargs["frame"].jpeg)
            async for delta in super().stream_turn(**kwargs):
                yield delta

    frames = []

    async def run():
        client = Client("success")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=Images(["click 500 500\n", "done ok\n"]),
            flywheel_dir=tmp_path,
        )
        monkeypatch.setattr(type(agent.diff_detector), "feed", lambda *args: (False, 0, False))
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            return agent.flywheel.dir, s.ring.newest().jpeg
        finally:
            await agent.close()

    episode, evidence = asyncio.run(run())
    assert len(frames) == 2
    assert not list((episode / "frames").glob("f_*.jpg"))
    for step, expected in enumerate(frames, 1):
        assert (episode / "frames" / f"view_{step:06d}.jpg").read_bytes() == expected
    assert (episode / "frames/evidence_000001.jpg").read_bytes() == evidence


@pytest.mark.parametrize("case", ["whole", "cropped", "app", "unknown", "invalid", "outside"])
def test_model_grid_uses_current_shared_bounds_without_exposing_desktop_geometry(case):
    views = []

    class Model(_StubAdapter):
        async def stream_turn(self, **kwargs):
            views.append(kwargs["frame"])
            async for delta in super().stream_turn(**kwargs):
                yield delta

    async def run():
        client = Client("success")
        s = client.session
        s.displays = {7: dict(origin=[-1920, -40], width_pt=1920, height_pt=1080)}
        adapter = Model(["inspect", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        client.frame(1)
        frame = s.ring.newest()
        frame.meta["display"] = 8 if case == "unknown" else 7
        if case in ("cropped", "app", "invalid"):
            frame.meta["region"] = [-1500, 50, 960 if case != "invalid" else 0, 600]
        if case == "app":
            s.capture_mode = "app"
            s.target_app = "FixtureApp"
        agent.update_pointer(500 if case == "outside" else -1440, 200, vx=9, vy=-4, display_size=(800, 600))
        try:
            await agent._run_utterance(None)
            assert len(adapter.turn_texts) == len(views) == 2
            assert [view.tier for view in views] == ["cruise", "inspect"]
            assert all(view.frame_ts == frame.t for view in views)
            for text in adapter.turn_texts:
                assert "grid=0..1000" in text
                assert not any(key in text for key in ("sei_cursor_pt", "display_origin", "pt_per_px", "vel=", "-1440"))
                if case == "whole":
                    assert "cursor=(250,222)" in text
                elif case == "cropped":
                    assert "cursor=(62,250)" in text
                else:
                    assert "cursor=" not in text
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["moved", "outside", "no_frame", "missing", "stale", "app", "switched"])
def test_audio_samples_shared_cursor_at_speech_end(case):
    from freefall.skydive.audio import VADUtterance

    class Model(_StubAdapter):
        async def stream_turn(self, **kwargs):
            from io import BytesIO
            from PIL import Image

            sent.append(kwargs["user_text"])
            with Image.open(BytesIO(kwargs["frame"].jpeg)) as im:
                x, y = im.width // 4, im.height // 2
                patch = im.crop((x - 16, y - 16, x + 16, y + 16))
                marked.append(any(g > 150 and b > 150 and r < 110 for _, (r, g, b) in patch.getcolors(1024)))
            async for delta in super().stream_turn(**kwargs):
                yield delta

    sent, marked = [], []

    async def run():
        client = Client("success")
        s = client.session
        s.displays = {7: dict(origin=[-1600, 0], width_pt=1600, height_pt=800)}
        if case == "app":
            s.capture_mode = "app"
            s.target_app = "FixtureApp"
        agent = s.live = QwenDirectLiveAgent(s, adapter=Model(["click 500 500\n", "done ok\n"]))

        async def report(x):
            data = {} if x is None else {"pointer": {"x": x, "y": 400}}
            await s.receive(json.dumps({"type": "client.state", "data": data}))

        def shared_frame():
            client.frame(1)
            s.ring.newest().meta["display"] = 7

        if case != "no_frame":
            shared_frame()
        await report(0 if case == "outside" else -1200)
        if case == "missing":
            await report(None)
        if case == "stale":
            s.state_t -= 7
        agent._enqueue_utterance(VADUtterance(bytes(640), 0, 20, 20), 1)
        if case == "no_frame":
            shared_frame()
        await report(-400)
        if case == "switched":
            client.frame(2)
            s.ring.newest().meta["display"] = 8
        await agent.start()
        try:
            async with asyncio.timeout(3):
                while agent.turn is None:
                    await asyncio.sleep(0)
                await agent.turn
            assert not marked[0]
            if case == "moved":
                assert not marked[1]
                assert "cursor=(250,500)" in sent[0]
                assert all("display_origin" not in text and "pt_per_px" not in text for text in sent)
                assert "指代" in sent[0] and "click" in sent[0]
                assert "cursor=" not in sent[1]
            else:
                assert "cursor=" not in sent[0]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("pending", [False, True])
def test_barge_in_streams_directly_without_waiting_for_upstream_asr(without_local_asr, pending):
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        client = Client("takeover" if pending else "missing")
        ready, finished = asyncio.Event(), asyncio.Event()
        click = dict(type="response.text.delta", delta="click 500 500\n")
        correction = dict(type="response.text.delta", delta="click 250 500\n")
        old_input = [dict(type="input_audio_buffer.committed", item_id="old"), click]
        batches = iter(
            [
                old_input if pending else [],
                [
                    dict(type="conversation.item.created", item=dict(id="new", role="user")),
                    correction,
                    dict(type="response.done"),
                ],
            ]
        )

        class Wire:
            def __init__(self):
                self.events = next(batches)

            async def send(self, raw):
                pass

            async def close(self):
                pass

            async def recv(self):
                if not self.events:
                    ready.set()
                    await asyncio.Future()
                if self.events[0]["type"] == "response.done":
                    finished.set()
                return json.dumps(self.events.pop(0))

        class Offline(QwenRealtimeAdapter):
            async def _connect(self, prompt):
                self._ws = Wire()

        s = client.session
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=Offline("offline"), stream_audio_live=True, audio_gate=speech_gate()
        )
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await (client.sent if pending else ready).wait()
                old = agent.turn
                agent.feed_audio(_pcm24k_tone(80))
                assert not old.cancelling()
                agent.feed_audio(_pcm24k_tone(20))
                await asyncio.gather(old, return_exceptions=True)
                client.outcome = "missing"
                agent.flush_audio()
                await finished.wait()
                await agent.turn
                expected = ["click 320 200", "click 160 200"] if pending else ["click 160 200"]
                assert client.commands == expected
                assert agent.stats["commands_dispatched"] == len(expected)
                assert not s.pending
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("text", ["", "嗯。", "改点这里", "停止", "unavailable"])
@pytest.mark.parametrize("pending", [False, True])
def test_local_barge_in_holds_unsent_input_until_a_new_request(monkeypatch, text, pending):
    from freefall.audio import local_speech
    from freefall.live.base import resample_pcm16
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        ready, propose, checking, release, corrected = (asyncio.Event() for _ in range(5))
        calls, turns = [], []

        async def transcribe(self, pcm, rate):
            calls.append((self.name, pcm, rate))
            checking.set()
            await release.wait()
            if text == "unavailable":
                raise RuntimeError("local model unavailable")
            return text

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)

        class Voice(_StubAdapter):
            async def stream_turn(self, **kwargs):
                turns.append((kwargs["user_text"], kwargs["audio_pcm"]))
                if len(turns) == 1:
                    ready.set()
                    if not pending:
                        await propose.wait()
                    yield "click 500 500\ntype wrong\n"
                else:
                    corrected.set()
                    # A new instruction may explicitly request the same click again.
                    yield "click 500 500\n" if pending else "click 250 500\n"

        client = Client("takeover" if pending else "missing")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=Voice([]), stream_audio_live=True)
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                first = _pcm24k_tone(300) + bytes(960 * agent.vad.silence_chunks)
                agent.feed_audio(first)
                await (client.sent if pending else ready).wait()
                assert not calls and turns == [("", resample_pcm16(first, 24000, 16000))]
                old = agent.turn
                pcm = _pcm24k_tone(100, amp=2700)
                agent.feed_audio(pcm)
                assert not old.cancelling()
                propose.set()
                agent.flush_audio()
                await checking.wait()
                received = ["click 320 200"] if pending else []
                assert client.commands == received and bool(s.pending) == pending
                assert not old.done()
                expected = resample_pcm16(pcm, 24000, 16000)
                assert calls == [(local_speech.BUNDLED_DEFAULT, expected, 16000)]
                client.outcome = "missing"
                release.set()
                if text in ("", "嗯。"):
                    if pending:
                        s.resolve(s.cmd_id, None)
                    await old
                    assert client.commands == ["click 320 200"]
                    assert agent.stats["last_error"] == "no_ack"
                    assert len(turns) == 1
                elif text == "停止":
                    await asyncio.gather(old, return_exceptions=True)
                    while agent.turn is old or agent._busy:
                        await asyncio.sleep(0)
                    await agent.turn
                    assert old.cancelled() and len(turns) == 1
                    assert client.commands == received
                else:
                    await corrected.wait()
                    await agent.turn
                    assert old.cancelled() and len(turns) == 2
                    assert "VOICE BARGE-IN" in turns[1][0] and turns[1][1] == expected
                    received.append("click 320 200" if pending else "click 160 200")
                    assert client.commands == received
                    assert agent.stats["last_error"] == "no_ack"
                assert not s.pending and not s.acting
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", ["takeover", "close", "second_stop", "second_filler"])
def test_pending_local_speech_cannot_resume_superseded_input(monkeypatch, interrupt):
    from freefall.audio import local_speech
    from freefall.live.base import resample_pcm16
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        checking, release, retired, second, received = (asyncio.Event() for _ in range(5))
        turns = []
        first = _pcm24k_tone(100)
        last = _pcm24k_tone(160, amp=2700)

        async def transcribe(self, pcm, rate):
            if pcm == resample_pcm16(first, 24000, rate):
                checking.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # Even an uncooperative recognizer must lose ownership.
                    pass
                retired.set()
                return "改点这里"
            second.set()
            return "停" if interrupt == "second_stop" else "嗯"

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)

        class Voice(_StubAdapter):
            async def stream_turn(self, **kwargs):
                turns.append(kwargs["audio_pcm"])
                if len(turns) > 1:
                    received.set()
                yield "click 500 500\n" if len(turns) == 1 else "click 250 500\n"

        client = Client("takeover")
        s = client.session
        agent = s.live = QwenDirectLiveAgent(s, adapter=Voice([]))
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await client.sent.wait()
                agent.feed_audio(first)
                agent.flush_audio()
                await checking.wait()
                if interrupt == "takeover":
                    data = {"scope": "user-input", "cmd_ids": [s.cmd_id]}
                    await s.receive(json.dumps({"type": "computer.input.nack", "data": data}))
                    assert agent.stats["takeovers"] == 1
                elif interrupt == "close":
                    await agent.close()
                else:
                    client.outcome = "missing"
                    agent.feed_audio(last)
                    agent.flush_audio()
                    await second.wait()
                    if interrupt == "second_filler":
                        assert s.pending and not agent.turn.cancelling()
                        release.set()
                        await received.wait()
                    else:
                        while agent._busy or not agent._queue.empty():
                            await asyncio.sleep(0)
                    await agent.turn
                await retired.wait()
                assert not s.pending and not s.acting
                assert agent._worker.done() if interrupt == "close" else agent._queue.empty()
                expected = [bytes(640)]
                if interrupt == "second_filler":
                    expected.append(resample_pcm16(first, 24000, 16000))
                assert turns == expected
                assert client.commands == ["click 320 200"] + (
                    ["click 160 200"] if interrupt == "second_filler" else []
                )
        finally:
            release.set()
            if not agent._closed:
                await agent.close()

    asyncio.run(run())


def test_filler_keeps_the_pending_click_and_resumes_only_the_next_step(monkeypatch):
    from freefall.audio import local_speech
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        checking, release, acknowledged, observed = (asyncio.Event() for _ in range(4))

        async def transcribe(self, pcm, rate):
            checking.set()
            await release.wait()
            return "嗯"

        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)

        client = Client("takeover")
        s = client.session
        model = _StubAdapter(["click 500 500\n", "type next\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=model)
        wait_change = s.ring.wait_change_after

        async def observe(*args):
            acknowledged.set()
            frame = await wait_change(*args)
            observed.set()
            return frame

        monkeypatch.setattr(s.ring, "wait_change_after", observe)
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await client.sent.wait()
                old = agent.turn
                agent.feed_audio(_pcm24k_tone(100))
                agent.flush_audio()
                await checking.wait()
                client.outcome = "success"
                s.resolve(s.cmd_id, {"ok": True})
                await acknowledged.wait()
                client.frame(2)
                await observed.wait()
                assert len(model.turn_texts) == 1
                assert client.commands == ["click 320 200"]
                release.set()
                await old
                assert client.commands == ["click 320 200", 'type "next"']
                assert client.answers == ["未能核实文字是否写入目标输入框。\n模型回复「ok」"]
                assert agent.stats["turns"] == 1
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_correction_starts_a_new_turn_after_an_interrupted_click(without_local_asr):
    from test_qwen_direct_session import _pcm24k_tone

    async def run():
        client = Client("takeover")
        s = client.session
        model = _StubAdapter(["click 500 500\n", "click 250 500\n", "click 500 500\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=model)
        await agent.start()
        try:
            async with asyncio.timeout(3):
                client.frame(1)
                agent._queue.put_nowait(("utterance", (bytes(640), False)))
                await client.sent.wait()
                old = agent.turn
                client.outcome = "success"
                client.sent.clear()
                agent.feed_audio(_pcm24k_tone(100))
                agent.flush_audio()
                await client.sent.wait()
                await agent.turn
                assert old.cancelled() and len(model.turn_texts) == 4
                assert client.commands == ["click 320 200", "click 160 200", "click 320 200"]
                assert client.answers == ["ok"]
        finally:
            await agent.close()

    asyncio.run(run())
