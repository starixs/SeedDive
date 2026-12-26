"""Post-dispatch observation and pre-click ROI regressions for fast-brain actions."""

import asyncio
import time

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.dsl import parse_dsl_line
from test_skydive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame


@pytest.mark.parametrize(
    "scenario, receipt, earliest, latest",
    [
        ("quiet", "dispatched_no_visual_change", 0.28, 0.60),
        ("late_paint", "dispatched_check_new_frame", 0.24, 0.42),
        ("digit", "dispatched_check_new_frame", 0.25, 0.50),
        ("unproven", "effect_unknown", 0.95, 1.25),
        ("flash", "effect_unknown", 0.25, 1.25),
    ],
)
def test_post_action_observation(monkeypatch, scenario, receipt, earliest, latest):
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    repaint = _jpeg(640, 400, (60, 60, 60))
    digit = _jpeg(640, 400, (240, 240, 240), (220, 90, 238, 108, (10, 10, 10)))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})

            def deliver():
                if scenario == "unproven":
                    _push_frame(session, 2, 640, 400, base, ts=at)
                    frame = _push_frame(session, 3, 640, 400, repaint, ts=at + 0.15)
                    frame.meta.pop("meta_received")
                elif scenario == "digit":
                    _push_frame(session, 2, 640, 400, digit, ts=at + 0.15)
                else:
                    _push_frame(session, 2, 640, 400, base, ts=at + 0.15)
                    if scenario in ("late_paint", "flash"):
                        loop.call_later(0.10, paint)

            def paint():
                _push_frame(session, 3, 640, 400, repaint, ts=at + 0.25)
                if scenario == "flash":
                    _push_frame(session, 4, 640, 400, base, ts=at + 0.26)

            loop.call_later(0.15, deliver)

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.0)
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            cmd = parse_dsl_line("click 500 500" if scenario == "digit" else "key right")
            start = time.monotonic()
            result = await agent._dispatch_dsl(cmd, raw, start)
            elapsed = time.monotonic() - start
            assert result == (receipt, "failed" if receipt == "effect_unknown" else "observe")
            assert earliest <= elapsed < latest
            assert len(ws.commands) == 1
        finally:
            await agent.close()

    asyncio.run(run())
