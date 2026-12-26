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
        self.assertIn("5 分钟", result["text"])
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

    def test_gateway_rejections_keep_only_the_current_status(self):
        prefix = "Model call failed (raixis:doubao-seed-2-2-turbo): "
        retry = "Wait a minute or pick another model. (the model call failed after one retry: Raixis HTTP 429)"
        for detail, expected in (
            ("锐识登录已失效，请重新登录（stardive login）。", "登录"),
            ("锐识积分余额不足，请前往 https://example.invalid/ 充值后重试。", "积分"),
            ("Raixis HTTP 404", "404"),
            (retry, "429"),
            ("UpstreamAuthError: Raixis HTTP 502 (upstream HTTP 401)", "上游"),
        ):
            notice = bridge.problem(prefix + detail)
            self.assertIn(expected, notice)
            self.assertNotIn("https://", notice)
            self.assertEqual(bridge.live_problem("error", prefix + detail), notice)
        self.assertIn("登录", bridge.problem("ProviderError: 尚未登录锐识账号，请先执行 stardive login 登录。"))
        for text in ("1401 ms", "2402 pixels", "85027", "Raixis HTTP 4010", "report quotes Raixis HTTP 401"):
            self.assertEqual(bridge.problem(prefix + text), bridge.problem(""))
            self.assertEqual(bridge.live_problem("error", prefix + text), bridge.live_problem("error", ""))
        self.assertIn("前台", bridge.live_problem("error", prefix + "Raixis HTTP 404", "off_target_app"))
        self.assertIn("429", bridge.live_problem("audio", "Raixis HTTP 429", "off_target_app"))

    def test_speaker_retry_passes_only_fixed_status_hints(self):
        task = bridge.Task()
        task.live_id = "call"
        task.record = Mock()
        events = [
            {"event": "speaker", "state": state, "text": text}
            for state, text in (("retry", "Raixis HTTP 429"), ("retry", "private sample"), ("short", "Raixis HTTP 401"))
        ]
        task.service = SimpleNamespace(stdout=[("SDUI " + json.dumps(row) + "\n").encode() for row in events])
        with patch.object(bridge, "emit") as send:
            task.read_events()
        first, second, third = [c.kwargs for c in send.call_args_list]
        self.assertEqual((first["kind"], first["state"]), ("speaker", "retry"))
        self.assertIn("429", first["text"])
        self.assertNotIn("text", second)
        self.assertNotIn("text", third)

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
