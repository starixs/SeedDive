"""Offline tests for extracting privacy-safe benchmark cases from PrivateReplay events."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

from freefall.server.session import HEADER
from freefall.skydive import __main__ as cli
from freefall.skydive.audio import VADUtterance
from freefall.skydive.dsl import VERBS
from freefall.skydive.eval.trace_cases import ISSUES, STATUSES, extract_cases
from freefall.skydive.private_replay import PrivateReplay, replay_root
from test_qwen_direct_session import _jpeg
from test_skydive_private_replay import phrase, read_index, setup, start, volumes

REQUIRED_KEYS = {
    "speech",
    "turn",
    "steps",
    "status",
    "issue",
    "commands",
    "ack_ok",
    "evidence",
    "sent",
    "actions",
}


@pytest.fixture(autouse=True)
def isolate_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert replay_root().is_relative_to(tmp_path)


def _assert_schema(cases: list[dict]) -> None:
    for case in cases:
        assert set(case) == REQUIRED_KEYS
        assert type(case["speech"]) is int and case["speech"] > 0
        assert case["turn"] is None or (type(case["turn"]) is int and case["turn"] > 0)
        assert isinstance(case["steps"], list) and all(type(s) is int and s > 0 for s in case["steps"])
        assert case["status"] in STATUSES
        assert case["status"] not in {"success", "ok", "passed"}
        assert case["issue"] in ISSUES
        assert type(case["commands"]) is int and case["commands"] >= 0
        assert type(case["ack_ok"]) is int and 0 <= case["ack_ok"] <= case["commands"]
        assert type(case["evidence"]) is int and case["evidence"] >= 0
        assert type(case["sent"]) is bool
        assert isinstance(case["actions"], list) and all(a in VERBS for a in case["actions"])


def test_real_session_writer_multi_turn_and_privacy(monkeypatch):
    async def run():
        s, _, _ = setup(monkeypatch)
        try:
            await start(s, True)
            replay = s.live.replay
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg())
            # Use non-zero PCM so wire audio commit is non-silent on step 1.
            tone = b"\x01\x02" * 320
            s.live.feed_audio_packet(bytes(960), 1, 0.02)
            s.live._enqueue_utterance(VADUtterance(tone, 0, 20, 20), 1)
            async with asyncio.timeout(4):
                while s.live.stats["turns"] < 1 or s.live._busy:
                    await asyncio.sleep(0.005)
            # Second turn sends all-zero silence (sent must stay False).
            await phrase(s.live, 2)
            await s.live_stop()
            events = read_index(replay.dir)["events"]
        finally:
            await s.close()

        cases = extract_cases(events)
        _assert_schema(cases)
        assert len(cases) == 2

        first, second = cases
        assert first == {
            "speech": 1,
            "turn": 1,
            "steps": [1, 2],
            "status": "done",
            "issue": "none",
            "commands": 1,
            "ack_ok": 1,
            "evidence": 1,
            "sent": True,
            "actions": ["click", "done"],
        }
        assert second == {
            "speech": 2,
            "turn": 2,
            "steps": [3],
            "status": "asked",
            "issue": "none",
            "commands": 0,
            "ack_ok": 0,
            "evidence": 0,
            "sent": False,
            "actions": ["ask"],
        }
        serialized = json.dumps(cases, ensure_ascii=False)
        for canary in ("仅作测试", "测试</script>", "下一步", "voice-", "sent-", "frames/", "FAKE-KEY", "c_"):
            assert canary not in serialized

    asyncio.run(run())


def test_multi_volume_rotation_preserves_whole_session_ids(monkeypatch, capsys):
    async def run():
        replay = PrivateReplay(model="test", mode="drive", capture="app")
        replay.event_budget = 4
        replay.start()

        # Turn 1 spans volumes: voice + utterance + model_start(step=1) + commit + command in part 1,
        # client_ack + evidence + receipt + model_start(step=2) + turn_end in later volume(s).
        tone = b"\x11\x22" * 320
        replay.voice(tone, 1)
        replay.record_event("utterance", {"turn": 1, "speech": 1})
        replay.record_event("model_start", {"turn": 1, "step": 1, "frame_seq": 10})
        replay.wire(
            1,
            "send",
            json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(tone).decode()}),
        )
        replay.wire(1, "send", '{"type":"input_audio_buffer.commit"}')
        replay.record_event("action", {"turn": 1, "step": 1, "verb": "click", "action_id": 1})
        replay.command({"cmd_id": "c_0001", "line": "click 100 200"}, None)
        replay.command(None, {"cmd_id": "c_0001", "ok": True})
        replay.record_image("evidence", 1, 11, _jpeg(8, 8, (10, 20, 30)))
        replay.record_event("receipt", {"turn": 1, "step": 1, "status": "dispatched", "evidence_seq": 11})
        replay.record_event("model_start", {"turn": 1, "step": 2, "frame_seq": 11})
        replay.record_event("action", {"turn": 1, "step": 2, "verb": "done", "action_id": 1})
        replay.record_event("turn_end", {"turn": 1, "status": "done"})

        # Interleaved screen_wake (turn 2, step 3) must NOT produce a case or pollute turn 1 / turn 3.
        replay.record_event("screen_wake", {"turn": 2})
        replay.record_event("model_start", {"turn": 2, "step": 3, "frame_seq": 12})
        replay.record_event("action", {"turn": 2, "step": 3, "verb": "click", "action_id": 1})
        replay.command({"cmd_id": "c_0002", "line": "click 300 400"}, None)
        replay.command(None, {"cmd_id": "c_0002", "ok": False, "error": "stale_target"})
        replay.record_event("turn_end", {"turn": 2, "status": "failed"})

        # Turn 3 (speech 2, step 4)
        replay.voice(tone, 2)
        replay.record_event("utterance", {"turn": 3, "speech": 2})
        replay.record_event("model_start", {"turn": 3, "step": 4, "frame_seq": 13})
        replay.wire(
            1,
            "send",
            json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(tone).decode()}),
        )
        replay.wire(1, "send", '{"type":"input_audio_buffer.commit"}')
        replay.record_event("action", {"turn": 3, "step": 4, "verb": "ask", "action_id": 1})
        replay.record_event("turn_end", {"turn": 3, "status": "asked"})

        await replay.close()
        parts = list(volumes(replay.dir))
        assert len(parts) >= 2
        merged = [row for _, rows in parts for row in rows]

        cases = extract_cases(merged)
        monkeypatch.setattr(cli, "load_env_file", lambda *_: pytest.fail("read secrets"))
        assert cli.main(["replay", "--cases", str(replay.dir)]) == 0
        assert json.loads(capsys.readouterr().out) == {"episodes": [{"ordinal": 1, "cases": cases}]}
        (replay.dir / "part-0002" / "index.html").unlink()
        assert cli.main(["replay", "--cases", str(replay.dir)]) == 1
        assert not capsys.readouterr().out
        _assert_schema(cases)
        assert cases == [
            {
                "speech": 1,
                "turn": 1,
                "steps": [1, 2],
                "status": "done",
                "issue": "none",
                "commands": 1,
                "ack_ok": 1,
                "evidence": 1,
                "sent": True,
                "actions": ["click", "done"],
            },
            {
                "speech": 2,
                "turn": 3,
                "steps": [4],
                "status": "asked",
                "issue": "none",
                "commands": 0,
                "ack_ok": 0,
                "evidence": 0,
                "sent": True,
                "actions": ["ask"],
            },
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("ending", "expected"),
    [("empty", True), ("silent_tail", True), ("clear", False), ("new_socket", False), ("uncommitted", False)],
)
def test_fragment_follows_the_socket_until_commit_or_clear(ending, expected, capsys):
    async def run():
        rec = PrivateReplay(model="test", mode="dry-run", capture="app")
        rec.event_budget = 1
        rec.start()
        pcm = b"\x01\x02" * 320

        def append(data):
            rec.wire(
                1, "send", json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(data).decode()})
            )

        # The first live audio packet precedes VAD completion and has no turn yet.
        append(pcm)
        rec.detail("voice", speech=1, pcm=pcm, audio_seq=1, remaining_bytes=0)
        rec.record_event("utterance", {"turn": 1, "speech": 1})
        rec.record_event("model_start", {"turn": 1, "step": 1})
        if ending == "clear":
            rec.wire(1, "send", '{"type":"input_audio_buffer.clear"}')
        if ending == "silent_tail":
            append(bytes(640))
        if ending != "uncommitted":
            rec.wire(2 if ending == "new_socket" else 1, "send", '{"type":"input_audio_buffer.commit"}')
        rec.record_event("turn_end", {"turn": 1, "status": "asked"})
        await rec.close()
        rows = [row for _, events in volumes(rec.dir) for row in events]
        assert any(row["kind"] == "audio_fragment" and row["silence"] is False for row in rows)
        assert extract_cases(rows)[0]["sent"] is expected
        assert cli.main(["replay", "--cases", str(rec.dir)]) == 0
        assert json.loads(capsys.readouterr().out)["episodes"][0]["cases"][0]["sent"] is expected

    asyncio.run(run())


def test_unpublished_final_volume_cannot_return_a_partial_index(monkeypatch, capsys):
    async def run():
        rec = PrivateReplay(model="test", mode="dry-run", capture="app")
        rec.event_budget = 1
        snapshot = rec._snapshot

        def fault(*args, **kwargs):
            if rec._part >= 3:
                raise OSError("simulated disk full")
            return snapshot(*args, **kwargs)

        monkeypatch.setattr(rec, "_snapshot", fault)
        rec.start()
        for turn in (1, 2, 3):
            rec.record_event("turn_end", {"turn": turn, "status": "done"})
        await rec.close()
        assert rec._damage == "write_failed" and (rec.dir / "part-0003").is_dir()
        assert "part-0002/index.html" in (rec.dir / "index.html").read_text(encoding="utf-8")
        assert cli.main(["replay", "--cases", str(rec.dir)]) == 1
        assert not capsys.readouterr().out

    asyncio.run(run())


def test_out_of_order_local_text_and_voice_turn_never_guess_ownership():
    events = [
        # Voice 1 recorded while turn=0; becomes turn 1.
        {"at": 10.0, "kind": "voice", "turn": 0, "step": 0, "speech": 1, "file": "voice-0001.wav"},
        {"at": 15.0, "kind": "utterance", "turn": 1, "speech": 1},
        {"at": 20.0, "kind": "model_start", "turn": 1, "step": 1, "frame_seq": 1},
        {"at": 25.0, "kind": "action", "turn": 1, "step": 1, "verb": "ask"},
        # Voice 2 recorded during turn 1 (so voice.turn == 1), never becomes a turn!
        {"at": 30.0, "kind": "voice", "turn": 1, "step": 1, "speech": 2, "file": "voice-0002.wav"},
        {"at": 40.0, "kind": "turn_end", "turn": 1, "status": "asked"},
        # Voice 3 recorded at t=50, becomes turn 2.
        {"at": 50.0, "kind": "voice", "turn": 1, "step": 0, "speech": 3, "file": "voice-0003.wav"},
        {"at": 55.0, "kind": "utterance", "turn": 2, "speech": 3},
        {"at": 60.0, "kind": "model_start", "turn": 2, "step": 2, "frame_seq": 2},
        # Out-of-order local_text for speech 1 and speech 2 arrive during turn 2!
        {"at": 62.0, "kind": "local_text", "turn": 2, "step": 2, "speech": 1, "text": "PRIVATE_SPEECH_1"},
        {"at": 63.0, "kind": "local_text", "turn": 2, "step": 2, "speech": 2, "text": "PRIVATE_SPEECH_2"},
        {"at": 65.0, "kind": "action", "turn": 2, "step": 2, "verb": "done"},
        {"at": 70.0, "kind": "turn_end", "turn": 2, "status": "done"},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert [c["speech"] for c in cases] == [1, 2, 3]
    assert [(c["turn"], c["steps"], c["status"], c["issue"]) for c in cases] == [
        (1, [1], "asked", "none"),
        (None, [], "no_turn", "no_turn"),
        (2, [2], "done", "none"),
    ]
    assert "PRIVATE_SPEECH" not in json.dumps(cases)


def test_mixed_receipts_any_failure_or_missing_ack_cannot_be_done():
    # Case 1: two commands, first ok=True, second ok=False, even if turn_end claims "done".
    # Case 2: two commands, first ok=True, second has no matching client_ack (wrong cmd_id).
    # Case 3: one command with explicit status="no_ack".
    # Case 4: one command acked late with turn=0 matched by cmd_id, plus evidence.
    events = [
        {"kind": "voice", "speech": 1},
        {"kind": "utterance", "turn": 1, "speech": 1},
        {"kind": "model_start", "turn": 1, "step": 1},
        {"kind": "action", "turn": 1, "step": 1, "verb": "move"},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": "c_1", "line": "move 10 20"},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": "c_1", "ok": True},
        {"kind": "action", "turn": 1, "step": 1, "verb": "click"},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": "c_2", "line": "click 10 20"},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": "c_2", "ok": False, "error": "stale_target"},
        {"kind": "turn_end", "turn": 1, "status": "done"},
        {"kind": "voice", "speech": 2},
        {"kind": "utterance", "turn": 2, "speech": 2},
        {"kind": "model_start", "turn": 2, "step": 2},
        {"kind": "action", "turn": 2, "step": 2, "verb": "move"},
        {"kind": "command", "turn": 2, "step": 2, "cmd_id": "c_3", "line": "move 10 20"},
        {"kind": "client_ack", "turn": 2, "step": 2, "cmd_id": "c_3", "ok": True},
        {"kind": "action", "turn": 2, "step": 2, "verb": "click"},
        {"kind": "command", "turn": 2, "step": 2, "cmd_id": "c_4", "line": "click 10 20"},
        {"kind": "client_ack", "turn": 2, "step": 2, "cmd_id": "c_wrong", "ok": True},
        {"kind": "turn_end", "turn": 2, "status": "done"},
        {"kind": "voice", "speech": 3},
        {"kind": "utterance", "turn": 3, "speech": 3},
        {"kind": "model_start", "turn": 3, "step": 3},
        {"kind": "action", "turn": 3, "step": 3, "verb": "click"},
        {"kind": "command", "turn": 3, "step": 3, "cmd_id": "c_5", "line": "click 10 20"},
        {"kind": "client_ack", "turn": 3, "step": 3, "cmd_id": "c_5", "status": "no_ack"},
        {"kind": "decision", "turn": 3, "step": 3, "receipt": "no_ack", "control": "failed"},
        {"kind": "receipt", "turn": 3, "step": 3, "status": "unknown"},
        {"kind": "turn_end", "turn": 3, "status": "failed"},
        {"kind": "voice", "speech": 4},
        {"kind": "utterance", "turn": 4, "speech": 4},
        {"kind": "model_start", "turn": 4, "step": 4},
        {"kind": "action", "turn": 4, "step": 4, "verb": "click"},
        {"kind": "command", "turn": 4, "step": 4, "cmd_id": "c_6", "line": "click 10 20"},
        {"kind": "evidence", "step": 4, "frame_seq": 9},
        {"kind": "turn_end", "turn": 4, "status": "done"},
        {"kind": "client_ack", "turn": 0, "step": 0, "cmd_id": "c_6", "ok": True},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert cases[0]["commands"] == 2 and cases[0]["ack_ok"] == 1
    assert cases[0]["status"] == "failed" and cases[0]["issue"] == "rejected"
    assert cases[1]["commands"] == 2 and cases[1]["ack_ok"] == 1
    assert cases[1]["status"] == "unknown" and cases[1]["issue"] == "no_ack"
    assert cases[2]["commands"] == 1 and cases[2]["ack_ok"] == 0
    assert cases[2]["status"] == "failed" and cases[2]["issue"] == "no_ack"
    assert cases[3]["commands"] == 1 and cases[3]["ack_ok"] == 1 and cases[3]["evidence"] == 1
    assert cases[3]["status"] == "done" and cases[3]["issue"] == "none"


def test_real_move_then_failed_click_replay(monkeypatch):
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
            events = read_index(replay.dir)["events"]
        finally:
            await s.close()

        cases = extract_cases(events)
        _assert_schema(cases)
        assert cases == [
            {
                "speech": 1,
                "turn": 1,
                "steps": [1],
                "status": "failed",
                "issue": "rejected",
                "commands": 2,
                "ack_ok": 1,
                "evidence": 0,
                "sent": False,
                "actions": ["move", "click"],
            }
        ]

    asyncio.run(run())


def test_paused_unknown_cancelled_blocked_disconnect_and_no_evidence():
    events = [
        # 1: paused (frame_held)
        {"kind": "voice", "speech": 1},
        {"kind": "utterance", "turn": 1, "speech": 1},
        {"kind": "interruption", "turn": 1, "step": 0, "reason": "frame_held"},
        {"kind": "turn_end", "turn": 1, "status": "error"},
        # 2: effect_unknown (acked ok, no evidence, receipt unknown)
        {"kind": "voice", "speech": 2},
        {"kind": "utterance", "turn": 2, "speech": 2},
        {"kind": "model_start", "turn": 2, "step": 1},
        {"kind": "action", "turn": 2, "step": 1, "verb": "click"},
        {"kind": "command", "turn": 2, "step": 1, "cmd_id": "c_u", "line": "click 10 10"},
        {"kind": "client_ack", "turn": 2, "step": 1, "cmd_id": "c_u", "ok": True},
        {"kind": "decision", "turn": 2, "step": 1, "receipt": "effect_unknown", "control": "failed"},
        {"kind": "receipt", "turn": 2, "step": 1, "status": "unknown"},
        {"kind": "turn_end", "turn": 2, "status": "failed"},
        # 3: cancelled (barge-in)
        {"kind": "voice", "speech": 3},
        {"kind": "utterance", "turn": 3, "speech": 3},
        {"kind": "model_start", "turn": 3, "step": 2},
        {"kind": "model_end", "turn": 3, "step": 2, "cancelled": True, "error": "response_cancelled"},
        {"kind": "turn_end", "turn": 3, "status": "cancelled"},
        # 4: guide mode blocked (rejected)
        {"kind": "voice", "speech": 4},
        {"kind": "utterance", "turn": 4, "speech": 4},
        {"kind": "model_start", "turn": 4, "step": 3},
        {"kind": "action", "turn": 4, "step": 3, "verb": "click"},
        {"kind": "decision", "turn": 4, "step": 3, "receipt": "blocked_mode:guide", "control": "blocked"},
        {"kind": "receipt", "turn": 4, "step": 3, "status": "blocked"},
        {"kind": "turn_end", "turn": 4, "status": "blocked"},
        # 5: disconnect mid-stream (no turn_end, no commands)
        {"kind": "voice", "speech": 5},
        {"kind": "utterance", "turn": 5, "speech": 5},
        {"kind": "model_start", "turn": 5, "step": 4},
        {
            "kind": "wire",
            "turn": 5,
            "step": 4,
            "direction": "send",
            "type": "input_audio_buffer.commit",
            "bytes": 640,
            "silence": False,
        },
        {"kind": "end", "turn": 5, "step": 4, "reason": "disconnected"},
        # 6: disconnect mid-command (command sent, no client_ack, no turn_end -> no_ack)
        {"kind": "voice", "speech": 6},
        {"kind": "utterance", "turn": 6, "speech": 6},
        {"kind": "model_start", "turn": 6, "step": 5},
        {"kind": "action", "turn": 6, "step": 5, "verb": "click"},
        {"kind": "command", "turn": 6, "step": 5, "cmd_id": "c_drop", "line": "click 50 50"},
        {"kind": "end", "turn": 6, "step": 5, "reason": "disconnected"},
        # 7: command acked ok, turn_end done, but zero evidence -> no_evidence
        {"kind": "voice", "speech": 7},
        {"kind": "utterance", "turn": 7, "speech": 7},
        {"kind": "model_start", "turn": 7, "step": 6},
        {"kind": "action", "turn": 7, "step": 6, "verb": "click"},
        {"kind": "command", "turn": 7, "step": 6, "cmd_id": "c_ne", "line": "click 50 50"},
        {"kind": "client_ack", "turn": 7, "step": 6, "cmd_id": "c_ne", "ok": True},
        {"kind": "turn_end", "turn": 7, "status": "done"},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert [(c["speech"], c["status"], c["issue"], c["sent"], c["evidence"]) for c in cases] == [
        (1, "error", "paused", False, 0),
        (2, "failed", "unknown", False, 0),
        (3, "cancelled", "cancelled", False, 0),
        (4, "blocked", "rejected", False, 0),
        (5, "incomplete", "unknown", True, 0),
        (6, "incomplete", "no_ack", False, 0),
        (7, "done", "no_evidence", False, 0),
    ]


def test_repeat_wait_and_scroll_loops_and_non_loops():
    def turn_with_chains(speech: int, turn: int, base_step: int, chains: list[list[str]], status: str = "max_steps"):
        rows: list[dict] = [
            {"kind": "voice", "speech": speech},
            {"kind": "utterance", "turn": turn, "speech": speech},
        ]
        for offset, verbs in enumerate(chains):
            step = base_step + offset
            rows.append({"kind": "model_start", "turn": turn, "step": step})
            for i, verb in enumerate(verbs, 1):
                rows.append({"kind": "action", "turn": turn, "step": step, "verb": verb, "action_id": i})
                if verb in ("scroll", "click"):
                    cid = f"c_{turn}_{step}_{i}"
                    rows.append({"kind": "command", "turn": turn, "step": step, "cmd_id": cid, "line": f"{verb} 1 1"})
                    rows.append({"kind": "client_ack", "turn": turn, "step": step, "cmd_id": cid, "ok": True})
                    rows.append({"kind": "evidence", "step": step, "frame_seq": step})
        rows.append({"kind": "turn_end", "turn": turn, "status": status})
        return rows

    events = (
        # 1: 3 consecutive waits -> wait_loop
        turn_with_chains(1, 1, 1, [["wait"], ["wait"], ["wait"]], status="done")
        # 2: click then 3 consecutive scrolls -> scroll_loop
        + turn_with_chains(2, 2, 10, [["click"], ["scroll"], ["scroll"], ["scroll"]], status="max_steps")
        # 3: 3 consecutive identical ("scroll", "wait") chains -> repeat_loop
        + turn_with_chains(3, 3, 20, [["scroll", "wait"], ["scroll", "wait"], ["scroll", "wait"]], status="done")
        # 4: alternating scroll / wait / scroll -> NOT identical chain
        + turn_with_chains(4, 4, 30, [["scroll"], ["wait"], ["scroll"]], status="done")
        # 5: only 2 consecutive waits -> NOT >= 3
        + turn_with_chains(5, 5, 40, [["wait"], ["wait"], ["done"]], status="done")
        # 6: 3 consecutive clicks -> NOT wait/scroll
        + turn_with_chains(6, 6, 50, [["click"], ["click"], ["click"]], status="done")
    )
    cases = extract_cases(events)
    _assert_schema(cases)
    assert [(c["speech"], c["issue"], c["actions"]) for c in cases] == [
        (1, "wait_loop", ["wait", "wait", "wait"]),
        (2, "scroll_loop", ["click", "scroll", "scroll", "scroll"]),
        (3, "repeat_loop", ["scroll", "wait", "scroll", "wait", "scroll", "wait"]),
        (4, "none", ["scroll", "wait", "scroll"]),
        (5, "none", ["wait", "wait", "done"]),
        (6, "none", ["click", "click", "click"]),
    ]


def test_wire_commit_ignores_silence_clear_and_recv_and_sanitizes_untrusted_fields():
    secret = "SECRET_TOKEN_sk-1234567890abcdef"
    events = [
        "not-a-dict",
        {"kind": "voice", "speech": True},  # bool is not a valid int speech ID
        {"kind": "voice", "speech": 0},
        {"kind": "voice", "speech": 1, "file": f"/fixtures/recordings/{secret}.wav"},
        {"kind": "utterance", "turn": 1, "speech": 1},
        {"kind": "model_start", "turn": 1, "step": 1, "frame_seq": 1},
        # Silence commit, empty commit, clear, and recv must NOT set sent=True.
        {
            "kind": "wire",
            "turn": 1,
            "step": 1,
            "direction": "send",
            "type": "input_audio_buffer.commit",
            "bytes": 1280,
            "silence": True,
            "sha256": secret,
        },
        {"kind": "wire", "turn": 1, "step": 1, "direction": "send", "type": "input_audio_buffer.commit"},
        {
            "kind": "wire",
            "turn": 1,
            "step": 1,
            "direction": "send",
            "type": "input_audio_buffer.clear",
            "bytes": 640,
            "silence": False,
        },
        {
            "kind": "wire",
            "turn": 1,
            "step": 1,
            "direction": "recv",
            "type": "input_audio_buffer.commit",
            "bytes": 640,
            "silence": False,
            "transcript": secret,
        },
        {"kind": "action", "turn": 1, "step": 1, "verb": secret},
        {"kind": "action", "turn": 1, "step": 1, "verb": {"unhashable": 1}},
        {"kind": "parsed", "turn": 1, "step": 1, "phase": "ready", "verb": "type", "raw": f"type {secret}"},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": secret, "line": f'type "{secret}"'},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": secret, "ok": True, "error": secret},
        {"kind": "evidence", "step": 1, "frame_seq": 2, "file": f"frames/{secret}.jpg"},
        {"kind": "turn_end", "turn": 1, "status": [secret]},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert cases == [
        {
            "speech": 1,
            "turn": 1,
            "steps": [1],
            "status": "unknown",
            "issue": "unknown",
            "commands": 1,
            "ack_ok": 1,
            "evidence": 1,
            "sent": False,
            "actions": ["type"],
        }
    ]
    assert secret not in json.dumps(cases)
    assert extract_cases([]) == []


def test_command_line_verb_fallback_and_command_only_scroll_loop():
    events = [
        {"kind": "voice", "speech": 1},
        {"kind": "utterance", "turn": 1, "speech": 1},
        {"kind": "model_start", "turn": 1, "step": 1},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": "c1", "line": "double 10 20"},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": "c1", "ok": True},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": "c2", "line": "click 10 20 right"},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": "c2", "ok": True},
        {"kind": "command", "turn": 1, "step": 1, "cmd_id": "c3", "line": "press cmd+c"},
        {"kind": "client_ack", "turn": 1, "step": 1, "cmd_id": "c3", "ok": True},
        {"kind": "evidence", "step": 1, "frame_seq": 2},
        {"kind": "turn_end", "turn": 1, "status": "done"},
        {"kind": "voice", "speech": 2},
        {"kind": "utterance", "turn": 2, "speech": 2},
        {"kind": "model_start", "turn": 2, "step": 2},
        {"kind": "command", "turn": 2, "step": 2, "cmd_id": "s1", "line": "scroll 500 500 0 -300"},
        {"kind": "client_ack", "turn": 2, "step": 2, "cmd_id": "s1", "ok": True},
        {"kind": "evidence", "step": 2, "frame_seq": 3},
        {"kind": "model_start", "turn": 2, "step": 3},
        {"kind": "command", "turn": 2, "step": 3, "cmd_id": "s2", "line": "scroll 500 500 0 -300"},
        {"kind": "client_ack", "turn": 2, "step": 3, "cmd_id": "s2", "ok": True},
        {"kind": "evidence", "step": 3, "frame_seq": 4},
        {"kind": "model_start", "turn": 2, "step": 4},
        {"kind": "command", "turn": 2, "step": 4, "cmd_id": "s3", "line": "scroll 500 500 0 -300"},
        {"kind": "client_ack", "turn": 2, "step": 4, "cmd_id": "s3", "ok": True},
        {"kind": "evidence", "step": 4, "frame_seq": 5},
        {"kind": "turn_end", "turn": 2, "status": "max_steps"},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert cases[0]["actions"] == ["double_click", "right_click", "key"]
    assert cases[0]["issue"] == "none"
    assert cases[1]["actions"] == ["scroll", "scroll", "scroll"]
    assert cases[1]["issue"] == "scroll_loop"


def test_run_index_keeps_reconnects_separate_and_never_evaluates_javascript(tmp_path, capsys, monkeypatch):
    root = tmp_path / "local-run"
    root.mkdir()
    manifest = {"state": "closed", "segments": ["part-0001.js", "part-0002.js"]}
    (root / "manifest.js").write_text("window.STARDIVE_RUN=" + json.dumps(manifest) + ";", encoding="utf-8")
    for n in [1, 2]:
        name = f"ep-20260101T000000Z-{n:032x}"
        ep = tmp_path / name
        ep.mkdir()
        data = {
            "schema": "skydive-local-v1",
            "id": name,
            "state": "closed",
            "events": [
                {"kind": "voice", "speech": 1, "file": "PRIVATE.wav"},
                {"kind": "utterance", "turn": 1, "speech": 1},
                {"kind": "model_start", "turn": 1, "step": 1},
                {"kind": "turn_end", "turn": 1, "status": "asked" if n == 1 else "cancelled"},
            ],
        }
        page = '<script id="trace" type="application/json">' + json.dumps(data) + "</script>"
        (ep / "index.html").write_text(page, encoding="utf-8")
        event = {"kind": "episode", "detail": name}
        part = json.dumps({"events": [event, event, {"kind": "action", "detail": "PRIVATE"}]})
        (root / f"part-{n:04d}.js").write_text(f"window.STARDIVE_PART({part});", encoding="utf-8")

    assert cli.main(["replay", "--cases", str(root)]) == 0
    raw = capsys.readouterr().out
    assert "PRIVATE" not in raw and "ep-" not in raw and str(tmp_path) not in raw
    episodes = json.loads(raw)["episodes"]
    assert [p["ordinal"] for p in episodes] == [1, 2]
    assert [p["cases"][0]["status"] for p in episodes] == ["asked", "cancelled"]
    for directory, count in [(root, 2), (ep, 1)]:
        monkeypatch.chdir(directory)
        assert cli.main(["replay", "--cases", "."]) == 0
        assert len(json.loads(capsys.readouterr().out)["episodes"]) == count
        (directory / "media").mkdir()
        monkeypatch.chdir(directory / "media")
        assert cli.main(["replay", "--cases", ".."]) == 0
        assert len(json.loads(capsys.readouterr().out)["episodes"]) == count

    manifest_path = root / "manifest.js"
    for change in ({"state": "recording"}, {"segments": ["../PRIVATE.js"]}, {"issue": "PRIVATE"}):
        manifest_path.write_text("window.STARDIVE_RUN=" + json.dumps(manifest | change) + ";", encoding="utf-8")
        assert cli.main(["replay", "--cases", str(root)]) == 1
        capture = capsys.readouterr()
        assert not capture.out and "PRIVATE" not in capture.err and str(root) not in capture.err

    monkeypatch.setenv("STARDIVE_EDITION", "official")
    with pytest.raises(SystemExit) as rejected:
        cli.main(["replay", "--cases", str(root)])
    assert rejected.value.code == 2


def test_speech_skip_maps_whitelisted_no_turn_reasons_without_overriding_turns_or_leaking():
    secret = "SECRET_SKIP_TEXT_42"
    events = [
        # 1: active turn 1; even if a bogus speech_skip for speech=1 appears, turn owns it.
        {"kind": "voice", "speech": 1},
        {"kind": "utterance", "turn": 1, "speech": 1},
        {"kind": "model_start", "turn": 1, "step": 1},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 1, "reason": "filler"},
        # 2-8: no_turn speeches skipped during turn 1 (so turn=1, step=1 must not bleed into turn 1).
        {"kind": "voice", "turn": 1, "step": 1, "speech": 2},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 2, "reason": "filler"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 3},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 3, "reason": "superseded"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 4},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 4, "reason": "cancelled"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 5},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 5, "reason": "frame_held"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 6},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 6, "reason": "sharing_disabled"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 7},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 7, "reason": "scope_changed"},
        {"kind": "voice", "turn": 1, "step": 1, "speech": 8},
        {"kind": "speech_skip", "turn": 1, "step": 1, "speech": 8, "reason": secret},
        # 9: legacy no_turn with no speech_skip event at all.
        {"kind": "voice", "turn": 1, "step": 1, "speech": 9},
        # Orphan / invalid speech_skip rows must not invent cases or leak.
        {"kind": "speech_skip", "speech": 99, "reason": "filler"},
        {"kind": "speech_skip", "speech": True, "reason": "cancelled"},
        {"kind": "speech_skip", "speech": 9, "reason": [secret]},
        {"kind": "action", "turn": 1, "step": 1, "verb": "done"},
        {"kind": "turn_end", "turn": 1, "status": "done"},
    ]
    cases = extract_cases(events)
    _assert_schema(cases)
    assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
        (1, 1, "done", "none"),
        (2, None, "no_turn", "filler"),
        (3, None, "no_turn", "superseded"),
        (4, None, "no_turn", "cancelled"),
        (5, None, "no_turn", "paused"),
        (6, None, "no_turn", "paused"),
        (7, None, "no_turn", "rejected"),
        (8, None, "no_turn", "no_turn"),
        (9, None, "no_turn", "no_turn"),
    ]
    assert secret not in json.dumps(cases)


def test_speech_skip_pairs_across_replay_volumes(capsys):
    async def run():
        rec = PrivateReplay(model="test", mode="drive", capture="app")
        rec.event_budget = 2
        rec.start()
        rec.voice(b"\x01\x02" * 320, 1)
        rec.record_event("utterance", {"turn": 1, "speech": 1})
        rec.record_event("model_start", {"turn": 1, "step": 1})
        rec.voice(b"\x03\x04" * 320, 2)
        rec.record_event("turn_end", {"turn": 1, "status": "asked"})
        rec.detail("speech_skip", speech=2, reason="filler")
        await rec.close()
        parts = list(volumes(rec.dir))
        assert len(parts) >= 2
        assert cli.main(["replay", "--cases", str(rec.dir)]) == 0
        cases = json.loads(capsys.readouterr().out)["episodes"][0]["cases"]
        _assert_schema(cases)
        assert [(c["speech"], c["turn"], c["status"], c["issue"]) for c in cases] == [
            (1, 1, "asked", "none"),
            (2, None, "no_turn", "filler"),
        ]

    asyncio.run(run())
