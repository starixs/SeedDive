"""Run with the packaged interpreter. No actual windows, microphones, or credentials."""

import json
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge
from freefall.live.seed_realtime import SeedRealtimeBackend


class LiveTests(unittest.TestCase):
    def test_call_limit_turn_timeout_and_launcher_watchdog_are_distinct(self):
        t = bridge.Task()
        t.record = Mock()
        t.live_id = "isolated"
        self.assertIn("本轮", bridge.live_problem("timeout", ""))
        with self.assertRaisesRegex(bridge.Failure, "345 秒"):
            t.finish("", 1, expired=True)
        t.record.assert_called_with("live_watchdog")
        result = t.finish("SD verified\nSD live_limit\nSD terminal done\n", 0)
        self.assertTrue(result["limit"])
        self.assertIn("设定时限", result["text"])
        with self.assertRaisesRegex(bridge.Failure, "拒绝"):
            t.finish("SD verified\nSD refused\nSD live_limit\nSD terminal done\n", 0)
        t.live_id = None
        with self.assertRaisesRegex(bridge.Failure, "任务超时"):
            t.finish("", 1, expired=True)

    def test_diagnostics_are_allowlisted_and_do_not_drop_done_summary(self):
        t = bridge.Task()
        t.record = Mock()
        messages = [
            {"event": "input_refused", "reason": "off_target_window", "detail": "landing"},
            {"event": "ack", "verb": "click", "channel": "sendinput"},
            {"event": "post_frame", "fresh": True},
            {"event": "summary", "text": "isolated test"},
            {"event": "summary", "text": "duplicate"},
            {"event": "input_refused", "reason": "off_target_window", "detail": "private"},
        ]
        t.service = SimpleNamespace(stdout=[b"SDUI " + json.dumps(m).encode() for m in messages])
        with patch.object(bridge, "emit"):
            t.events()
        t.record.assert_any_call("guard_landing")
        t.record.assert_any_call("via_sendinput")
        t.record.assert_any_call("fresh_after_input")
        self.assertNotIn("private", str(t.record.call_args_list))
        self.assertEqual(t.answers, ["isolated test"])
        self.assertEqual(t.refusal, "off_target_window")

    def test_final_review_reasons_reach_only_fixed_notices(self):
        for reason, hint in (
            ("stale_context", "已中断"),
            ("readonly_mode", "只读"),
            ("local_ax_guard_timeout", "超时"),
            ("local_ax_guard_cancelled", "已取消"),
        ):
            t = bridge.Task()
            t.record = Mock()
            msg = {"event": "input_refused", "reason": reason, "detail": "private detail"}
            t.service = SimpleNamespace(stdout=[b"SDUI " + json.dumps(msg).encode()])
            with patch.object(bridge, "emit"):
                t.read_events()
            self.assertEqual(t.refusal, reason)
            self.assertIn(hint, bridge.live_problem("stopped", "", t.refusal))
            with self.assertRaisesRegex(bridge.Failure, hint):
                t.finish("SD terminal task_stopped\n", 1)
            self.assertNotIn("private detail", str(t.record.call_args_list))

    def test_pending_dialog_does_not_block_live_or_approve_after_dismiss(self):
        task = bridge.Task()
        task.live_id = "call"
        task.scope_note = "Sample"
        task.provider = "raixis"
        task.record, task.reply = Mock(), Mock()
        opened, release = Event(), Event()
        workers = []

        def worker(**kwargs):
            thread = Thread(**kwargs)
            workers.append(thread)
            return thread

        def prompt(*args):
            opened.set()
            release.wait(5)
            return "approved"

        def events():
            yield b'SDUI {"event":"approve","id":"a","summary":"sample","seconds":10}'
            self.assertTrue(opened.wait(3))
            yield b'SDUI {"event":"live","kind":"state","on":true}'
            self.assertTrue(task.live_ready)
            self.assertIsNotNone(task.pending_prompt)
            yield b'SDUI {"event":"dismiss","id":"a"}'

        task.service = SimpleNamespace(stdout=events())
        with (
            patch.object(bridge, "emit"),
            patch.object(bridge, "dismissible_dialog", return_value=nullcontext()),
            patch.object(bridge, "operation_prompt", side_effect=prompt),
            patch.object(bridge.threading, "Thread", side_effect=worker),
        ):
            try:
                task.read_events()
                self.assertIsNone(task.pending_prompt)
            finally:
                release.set()
                for thread in workers:
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
        task.reply.assert_not_called()

    def test_noise_during_synthesis_vs_new_instruction(self):
        for after in ("noise", "new", "stop"):
            t = bridge.Task()
            t.provider = "raixis"
            t.live_id = "call"
            t.reply_voice = t.live_ready = True
            t.record = Mock()
            t.service = SimpleNamespace()

            def events(*messages, t=t):
                t.service.stdout = [b"SDUI " + json.dumps(dict(event="live", **m)).encode() for m in messages]
                t.events()

            with (
                patch.object(bridge, "emit") as emit,
                patch.object(bridge, "saved_key", return_value="fake"),
                patch.object(bridge.threading, "Thread") as thread,
                patch.object(SeedRealtimeBackend, "render_reply", new=AsyncMock(return_value=bytes(2400))) as render,
            ):
                t.answer("已完成")
                events(dict(kind="turn", state="done"))
                args = thread.call_args.kwargs["args"]
                events(dict(kind="activity", interrupted=True))
                t.record.assert_any_call("voice_pending_at_onset")
                if after == "new":
                    events(dict(kind="transcript", role="user", final=True, text="下一句"))
                elif after == "stop":
                    t.cancelled.set()
                t.speak_reply(*args)
                self.assertEqual(render.await_count, int(after == "noise"))
                self.assertEqual(any(m.kwargs.get("kind") == "audio" for m in emit.call_args_list), after == "noise")


if __name__ == "__main__":
    unittest.main()
