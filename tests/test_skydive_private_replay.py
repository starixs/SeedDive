"""Opt-in recordings use a private directory, independent of task and benchmark logs."""

import asyncio
import base64
import json
import os
import re
import wave
from unittest.mock import AsyncMock

import brain_host
import pytest

from freefall.config import Config
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.audio import VADUtterance
from freefall.skydive.private_replay import replay_root
from test_qwen_direct_session import _FakeWS, _jpeg


PROVIDER = "qwen-direct:qwen3.8-omni-flash-realtime"


@pytest.fixture(autouse=True)
def isolate_replays(tmp_path, monkeypatch):
    # Path.home() uses USERPROFILE on Windows even when the simulated client is a Mac.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert replay_root().is_relative_to(tmp_path)


def read_index(path, name="index.html"):
    html = (path / name).read_text(encoding="utf-8")
    raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
    return json.loads(raw)


class Peer:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.say("session.created", authorization="NEVER-STORE")
        self.answers = iter(["click 500 500\n", "done 测试</script><b>ok\n", "ask 下一步？\n"])

    def say(self, kind, **kw):
        self.incoming.put_nowait(json.dumps({"type": kind, **kw}))

    async def send(self, raw):
        data = json.loads(raw)
        self.sent.append(data)
        if data["type"] == "session.update":
            self.say("session.updated")
        if data["type"] == "response.create":
            if sum(p["type"] == "response.create" for p in self.sent) == 1:
                self.say("conversation.item.input_audio_transcription.completed", transcript="仅作测试")
            answer = next(self.answers)
            for text in (answer[:4], answer[4:]):
                self.say("response.text.delta", delta=text, extra="NEVER-STORE")
            self.say("response.done", response={"status": "completed", "usage": {"input_tokens": 20}})

    async def recv(self):
        return await self.incoming.get()

    async def close(self):
        pass


def setup(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    monkeypatch.delenv("STARDIVE_FLYWHEEL_DIR", raising=False)
    monkeypatch.delenv("STARDIVE_SKYDIVE_DB", raising=False)
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: "FAKE-KEY-DO-NOT-LOG")
    peer = Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    holder = [None]
    app = _FakeWS(holder)
    s = Session(Config(provider="fake:scripted", stt="none", decider="local"), app)
    holder[0] = s
    s.owner, s.owner_proof = True, "a" * 64
    s.mode, s.modes, s.consent = "drive", {"drive"}, True
    s.capabilities.add("seed.direct")
    return s, app, peer


async def start(s, flag=None):
    data = {"provider": PROVIDER}
    if flag is not None:
        data["record_replay"] = flag
    await s.receive(json.dumps({"type": "live.start", "data": data}))


def states(app):
    return [e["data"] for e in app.messages if e.get("type") == "live.state"]


async def phrase(agent, seq):
    # Silence exercises the transport only. The explicit boundary avoids an ASR/VAD dependency.
    agent.feed_audio_packet(bytes(960), seq, seq / 50)
    agent._enqueue_utterance(VADUtterance(bytes(640), 0, 20, 20), seq)
    before = agent.stats["turns"]
    async with asyncio.timeout(4):
        while agent.stats["turns"] == before or agent._busy:
            await asyncio.sleep(0.005)


def test_only_explicit_owner_request_records_one_session(tmp_path, monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        root = tmp_path / "Library/Application Support/StarDive/Skydive Replays"
        try:
            await start(s, True)
            replay_id = states(app)[-1].get("replay_id")
            assert replay_id and re.fullmatch(r"ep-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{32}", replay_id)
            ep = root / replay_id
            assert ep.is_dir()
            if os.name == "posix":
                assert ep.stat().st_mode & 0o077 == 0
            assert read_index(ep)["state"] == "recording"
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            await phrase(s.live, 1)
            await phrase(s.live, 2)
            await s.live_stop()
            assert not states(app)[-1]["on"]
            result = read_index(ep)
            assert result["state"] == "closed"
            rows = result["events"]

            def find(kind):
                return [e for e in rows if e["kind"] == kind]

            assert [e["turn"] for e in find("utterance")] == [1, 2]
            assert [e["speech"] for e in find("utterance")] == [1, 2]
            assert [e["status"] for e in find("turn_end")] == ["done", "asked"]
            sends = [e for e in find("wire") if e["direction"] == "send"]
            assert [e["type"] for e in sends] == [e["type"] for e in peer.sent]
            assert sends[0]["session"]["instructions"] == peer.sent[0]["session"]["instructions"]
            output = "".join(e["delta"] for e in find("wire") if e["type"] == "response.text.delta")
            assert output == "click 500 500\ndone 测试</script><b>ok\nask 下一步？\n"
            assert [e["transcript"] for e in find("wire") if "transcript" in e] == ["仅作测试"]
            assert [e["verb"] for e in find("parsed") if e["phase"] == "ready"] == ["click", "done", "ask"]
            assert find("command")[0]["line"] == "click 640 400"
            assert find("client_ack")[0]["ok"]
            assert find("receipt")[0]["status"] == "dispatched"
            assert find("evidence")[0]["frame_seq"] == find("receipt")[0]["evidence_seq"]
            assert find("model_start")[0]["step"] == find("command")[0]["step"]
            blobs = [e for e in sends if e["type"] == "input_image_buffer.append"]
            assert [(ep / e["file"]).read_bytes() for e in blobs] == [
                base64.b64decode(p["image"]) for p in peer.sent if "image" in p
            ]
            sent_pcm = []
            for e in sends:
                if e["type"] == "input_audio_buffer.commit":
                    with wave.open(str(ep / e["file"])) as w:
                        assert w.getframerate() == 16000
                        sent_pcm.append(w.readframes(w.getnframes()))
            assert b"".join(sent_pcm) == b"".join(base64.b64decode(p["audio"]) for p in peer.sent if "audio" in p)
            with wave.open(str(ep / "audio.wav")) as w:
                assert w.getnframes() == 640
            for f in ep.rglob("*"):
                if f.is_file():
                    assert b"NEVER-STORE" not in f.read_bytes() and b"FAKE-KEY-DO-NOT-LOG" not in f.read_bytes()
            assert "仅作测试" not in (ep / "trajectory.jsonl").read_text(encoding="utf-8")
            assert "测试</script>" not in (ep / "index.html").read_text(encoding="utf-8")
            peer.say("session.created")
            await start(s)
            assert "replay_id" not in states(app)[-1] and s.live.flywheel is None
            await s.live_stop()
            assert list(root.iterdir()) == [ep]
        finally:
            await s.close()

    asyncio.run(run())


def test_escape_records_takeover_and_acknowledges_the_same_event(tmp_path, monkeypatch):
    async def run():
        s, app, _ = setup(monkeypatch)
        s.capabilities.add("audio.fallback_id")
        try:
            await start(s, True)
            agent = s.live
            event = {"type": "computer.input.nack", "id": "esc-1", "data": {"scope": "escape"}}
            await s.receive(json.dumps(event))
            assert s.live is None and not states(app)[-1]["on"]
            labels = [m["data"] for m in app.messages if m["type"] == "computer.label.updated"]
            assert [d for d in labels if d["label"] == "Paused"] == [{"label": "Paused", "nack_id": "esc-1"}]
            assert agent.stats["takeovers"] == 1
            rows = read_index(next(tmp_path.rglob("index.html")).parent)["events"]
            assert [row["scope"] for row in rows if row["kind"] == "takeover"] == ["escape"]
        finally:
            await s.close()

    asyncio.run(run())


def test_other_clients_cannot_request_private_recording(tmp_path, monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        s.owner = False
        try:
            await start(s, True)
            assert not states(app)[-1]["on"] and not peer.sent
            assert "本机服务" in states(app)[-1]["error"]
            assert "Skydive 设置" not in states(app)[-1]["error"]
            assert not list(tmp_path.rglob("index.html"))
        finally:
            await s.close()

    asyncio.run(run())


def test_official_edition_rejects_replay_even_for_local_owner(tmp_path, monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        monkeypatch.setenv("STARDIVE_EDITION", "official")
        try:
            await start(s, True)
            assert not states(app)[-1]["on"] and not peer.sent
            assert s.live is None and not list(tmp_path.rglob("index.html"))
        finally:
            await s.close()

    asyncio.run(run())


def test_replay_keeps_packet_times_separate_from_client_clock_and_does_not_save_raw_errors(monkeypatch):
    async def run():
        s, app, _ = setup(monkeypatch)
        try:
            await start(s, True)
            replay = s.live.replay
            # One native batch may finish a sentence well before its final packet.
            from freefall.skydive.audio_gate import GateEvent

            boundaries = iter(
                [
                    [],
                    [
                        GateEvent("open", 1, bytes(1280), 0, 640, 889.0, 0),
                        GateEvent("close", 1, b"", 640, 640, 889.0, 0),
                    ],
                    [],
                ]
            )
            gate = s.live.duplex.gate
            feed = gate.feed_packet

            def segmented(*args, **kwargs):
                feed(*args, **kwargs)
                return next(boundaries)

            monkeypatch.setattr(gate, "feed_packet", segmented)
            s.media(HEADER.pack(2, 889.0, 44) + bytes(960 * 3))
            await s.live.duplex.events.join()
            replay.command({"cmd_id": "cmd-01", "line": "click 20 30"}, None)
            replay.command(
                None,
                {
                    "cmd_id": "cmd-01",
                    "ok": False,
                    "at": 992211.75,
                    "error": "stale_target: PRIVATE_DETAIL",
                    "observed": {
                        "screen_x": "44",
                        "screen_y": "55",
                        "via": "hid-events",
                        "text_target": "bound",
                        "ax_result": "selected",
                        "value": "PRIVATE_VALUE",
                    },
                },
            )
            replay.command(None, {"cmd_id": "cmd-02", "ok": False, "error": "PRIVATE_RAW_ERROR"})
            await s.live_stop()
            index = read_index(replay.dir)
            rows = index["events"]
            a, b = [e for e in rows if e["kind"] == "client_ack"]
            assert a["at"] <= index["duration"] + 1 and a["client_at"] == 992211.75
            assert a["error"] == "stale_target" and b["error"] == "other"
            assert a["observed"]["text_target"] == "bound"
            assert "PRIVATE_" not in json.dumps(index)
            assert [(e["audio_seq"], e["client_ts"]) for e in rows if e["kind"] == "mic"] == [(44, 889.0)]
            assert next(e for e in rows if e["kind"] == "voice")["mic_end_ms"] == 40
            assert next(e for e in rows if e["kind"] == "end")["reason"] == "stop_listening"
        finally:
            await s.close()

    asyncio.run(run())


def test_replay_stops_without_an_utterance_and_does_not_commit_pending_audio(monkeypatch):
    async def run():
        s, _, peer = setup(monkeypatch)
        await start(s, True)
        replay = s.live.replay
        s.live.feed_audio_packet(bytes(960), 1, 0.02)
        assert not peer.sent
        await s.live.adapter.open(s.live.context.system_prompt)
        assert await s.live.adapter.push_live_audio(bytes(640))
        await s.close()
        index = read_index(replay.dir)
        rows = index["events"]
        assert index["state"] == "closed" and index["mic_ms"] == 20
        assert not any(e["type"] in ("response.create", "input_audio_buffer.commit") for e in peer.sent)
        assert not any(e["kind"] == "voice" for e in rows)
        uncommitted = next(e for e in rows if e["kind"] == "uncommitted")
        assert uncommitted["bytes"] == 640 and (replay.dir / uncommitted["file"]).is_file()
        assert next(e for e in rows if e["kind"] == "end")["reason"] == "session_closed"

    asyncio.run(run())


def volumes(root):
    links = re.findall(r'href="([^"]+)"', (root / "index.html").read_text(encoding="utf-8"))
    assert len(links) >= 2
    for link in links:
        assert re.fullmatch(r"part-0001.html|part-[0-9]+/index.html", link)
        page = root / link
        data = read_index(page.parent, page.name)
        assert data["id"] == root.name and data["state"] == "closed" and not data["issue"]
        yield page.parent, data["events"]


def test_replay_continues_after_silent_audio_and_frame_limit():
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        replay = PrivateReplay(model="test", mode="dry-run", capture="app")
        replay.byte_budget = 600
        replay.start()
        for i in range(3):
            replay.record_audio(replay._origin + i * 0.02, bytes(640), seq=i)
        for i in range(3):
            replay.record_frame(i, replay._origin, bytes([i]) * 640)
        replay.detail("end", reason="stop_listening")
        await replay.close()
        parts = list(volumes(replay.dir))
        assert [e["audio_seq"] for _, rows in parts for e in rows if e["kind"] == "mic"] == [0, 1, 2]
        frames = []
        for path, rows in parts:
            if any(e["kind"] == "mic" for e in rows):
                with wave.open(str(path / "audio.wav")) as w:
                    assert w.readframes(w.getnframes()) == bytes(640)
            frames.extend((path / e["file"]).read_bytes() for e in rows if e["kind"] == "frame")
        assert frames == [bytes([i]) * 640 for i in range(3)]
        assert parts[-1][1][-1]["reason"] == "stop_listening"
        assert list(replay.dir.parent.iterdir()) == [replay.dir]

    asyncio.run(run())


def test_replay_rotates_between_turns_and_reopens():
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        replay = PrivateReplay(model="test", mode="dry-run", capture="app")
        replay.event_budget = 6
        replay.start()
        for turn in (1, 2):
            replay.voice(bytes(640), turn)
            replay.record_event("utterance", {"turn": turn, "speech": turn})
            for field, blob in (("image", bytes([turn])), ("audio", bytes(640))):
                replay.wire(
                    1,
                    "send",
                    json.dumps({"type": f"input_{field}_buffer.append", field: base64.b64encode(blob).decode()}),
                )
            replay.wire(1, "send", '{"type":"input_audio_buffer.commit"}')
            replay.command({"cmd_id": str(turn)}, None)
            replay.command(None, {"ok": True})
            replay.record_event("turn_end", {"turn": turn})
        await replay.close()
        other = PrivateReplay(model="test", mode="dry-run", capture="app")
        await other.close()
        assert other.dir != replay.dir and read_index(other.dir)["events"] == []
        parts = list(volumes(replay.dir))
        assert len(parts) == 2
        for turn, (path, rows) in enumerate(parts, 1):
            assert rows[0]["speech"] == turn and rows[-1]["kind"] == "turn_end"
            assert rows[-2]["kind"] == "client_ack" and rows[-2]["cmd_id"] == str(turn)
            assert (path / rows[2]["file"]).read_bytes() == bytes([turn])
            for e in (rows[0], rows[4]):
                with wave.open(str(path / e["file"])) as w:
                    assert w.readframes(w.getnframes()) == bytes(640)

    asyncio.run(run())


def test_open_turn_preserves_pending_wire_audio_across_volumes():
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        replay = PrivateReplay(model="test", mode="dry-run", capture="app")
        replay.event_budget = 2
        replay.start()
        replay.record_event("utterance", {"turn": 1})
        for i in range(9):
            audio = base64.b64encode(bytes([i]) * 640).decode()
            replay.wire(1, "send", json.dumps({"type": "input_audio_buffer.append", "audio": audio}))
        replay.wire(1, "send", '{"type":"input_audio_buffer.commit"}')
        await replay.close()
        packets = []
        for path, rows in volumes(replay.dir):
            assert len(rows) <= 5
            for e in rows:
                if "file" in e:
                    with wave.open(str(path / e["file"])) as w:
                        packets.append(w.readframes(w.getnframes()))
        assert b"".join(packets) == b"".join(bytes([i]) * 640 for i in range(9))

    asyncio.run(run())


def test_replay_snapshot_survives_final_write_failure(monkeypatch):
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        replay = PrivateReplay(model="test", mode="dry-run", capture="app")
        replay.start()
        replay.detail("wire", raw="invalid", direction="recv", socket=1)
        replay.record_event("turn_end", {"turn": 1, "status": "done"})
        async with asyncio.timeout(3):
            while not read_index(replay.dir)["events"]:
                await asyncio.sleep(0.005)
        before = read_index(replay.dir)
        assert before["state"] == "recording" and before["events"][0]["type"] == "invalid"

        def disk_full(*args):
            raise OSError("no space")

        monkeypatch.setattr(replay, "_snapshot", disk_full)
        assert await replay.close() == {}
        assert replay._damage == "write_failed"
        assert read_index(replay.dir) == before

    asyncio.run(run())


def test_replay_omits_transcript_when_client_socket_write_fails(monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        try:
            await start(s, True)
            replay = s.live.replay
            old = app.send
            app.send = AsyncMock(side_effect=ConnectionError("connection closed"))
            try:
                await s.emit("live.transcript", role="agent", text="NOT_WRITTEN_TO_SOCKET", final=True)
            except ConnectionError:
                pass
            finally:
                app.send = old
            await s.live_stop(disconnected=True)
            rows = read_index(replay.dir)["events"]
            assert "NOT_WRITTEN_TO_SOCKET" not in json.dumps(rows)
            assert next(e for e in rows if e["kind"] == "end")["reason"] == "disconnected"
        finally:
            await s.close()

    asyncio.run(run())


def test_replay_tracks_move_then_failed_click_by_command_and_action(monkeypatch):
    async def run():
        s, app, peer = setup(monkeypatch)
        peer.answers = iter(["move 200 200\nclick 500 500\n"])
        original = app.send

        async def acknowledge(raw):
            msg = json.loads(raw)
            if msg["type"] != "computer.commands":
                return await original(raw)
            for item in msg["data"]["cmds"]:
                ok = item["line"].startswith("move ")
                s.resolve(item["cmd_id"], {"ok": ok, "error": "" if ok else "stale_target"})

        app.send = acknowledge
        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            await phrase(s.live, 1)
            await s.live_stop()
            rows = read_index(replay.dir)["events"]
            commands = [e for e in rows if e["kind"] == "command"]
            acks = [e for e in rows if e["kind"] == "client_ack"]
            assert [e["line"] for e in commands] == ["move 256 160", "click 640 400"]
            assert [e["ok"] for e in acks] == [True, False]
            assert [e["cmd_id"] for e in commands] == [e["cmd_id"] for e in acks]
            assert [e["action_id"] for e in commands] == [1, 2]
            assert [e["action_id"] for e in acks] == [1, 2]
            assert [e["status"] for e in rows if e["kind"] == "turn_end"] == ["failed"]
        finally:
            await s.close()

    asyncio.run(run())


def test_no_transcript_is_invented_for_an_all_zero_segment(monkeypatch):
    from freefall.audio import local_speech
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: True)
        transcribe = AsyncMock(return_value="unexpected")
        monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", transcribe)
        r = PrivateReplay(model="test", mode="guide", capture="screen")
        r.start()
        r.voice(bytes(16000), 7)
        await r.close()
        transcribe.assert_not_awaited()
        assert [e["kind"] for e in read_index(r.dir)["events"]] == ["voice"]

    asyncio.run(run())


def test_end_detail_stays_with_full_turn():
    from freefall.skydive.private_replay import PrivateReplay
    from freefall.skydive.replay import replay

    rec = PrivateReplay(model="test", mode="dry-run", capture="app")
    rec.event_budget = 2
    rec.record_event("utterance", {"turn": 1})
    rec.record_event("turn_end", {"turn": 1})
    rec.detail("end", reason="stop_listening")
    asyncio.run(rec.close())
    assert not (rec.dir / "part-0002").exists()
    assert read_index(rec.dir)["events"][-1]["reason"] == "stop_listening"
    assert replay(rec.dir) == 0


def test_emergency_rotation_keeps_adjacent_step_images_with_references():
    from freefall.skydive.private_replay import PrivateReplay
    from freefall.skydive.replay import replay

    rec = PrivateReplay(model="test", mode="dry-run", capture="app")
    rec.event_budget = 1
    rec.record_event("utterance", {"turn": 1})
    expected = ["utterance"]
    images = {}
    for step in range(1, 4):
        for role, kind, field in (("view", "model_start", "frame_seq"), ("evidence", "receipt", "evidence_seq")):
            # Force the other pair over the limit too, then resume back-to-back pairs.
            if step == 2 and role == "evidence":
                rec.record_event("action", {"step": step})
                expected.append("action")
            seq = len(images) + 1
            images[seq] = _jpeg(8, 8, (seq * 30, 0, 0))
            rec.record_image(role, step, seq, images[seq])
            rec.record_event(kind, {"step": step, field: seq})
            expected.extend([role, kind])
    asyncio.run(rec.close())
    actual = []
    for path, rows in volumes(rec.dir):
        assert replay(path) == 0
        kinds = [
            json.loads(line)["kind"] for line in (path / "trajectory.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert kinds == [row["kind"] for row in rows]
        assert len(kinds) <= 3
        actual.extend(kinds)
        for row in rows:
            if "file" in row:
                assert (path / row["file"]).read_bytes() == images[row["frame_seq"]]
    assert actual == expected


def test_new_volume_snapshot_exposes_short_wav_before_close():
    from freefall.skydive.private_replay import PrivateReplay

    async def run():
        rec = PrivateReplay(model="test", mode="dry-run", capture="app")
        rec.event_budget = 1
        rec.start()
        rec.record_audio(rec._origin, bytes(640))
        pcm = b"\x01\x02" * 320
        rec.record_audio(rec._origin + 0.02, pcm)
        part = rec.dir / "part-0002"
        try:
            async with asyncio.timeout(3):
                while "part-0002/index.html" not in (rec.dir / "index.html").read_text(encoding="utf-8"):
                    await asyncio.sleep(0.005)
            assert read_index(part)["mic_ms"] == 20
            with wave.open(str(part / "audio.wav")) as wav:
                assert wav.readframes(wav.getnframes()) == pcm
        finally:
            await rec.close()

    asyncio.run(run())
