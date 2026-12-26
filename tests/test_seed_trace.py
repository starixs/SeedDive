"""End-to-end probes using the same simulated Seed peer and desktop as the input tests."""

import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest

from freefall import config
from freefall.cli import _desktop_profile
from freefall.live.seed_trace import click_coordinates, error_code, safe_fields
from freefall.live.trace_report import main
from test_seed_control import ARK_SEED, Desktop, desktop, until

PRIVATE = "不能进入日志的合成信息"
posix = pytest.mark.skipif(os.name != "posix", reason="POSIX trace storage")


@pytest.fixture
def journal(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    d = Desktop()
    d.s.cfg.seed_trace = True
    d.s.cfg.data_dir = str(root)
    d.s.memory = PRIVATE
    monkeypatch.setattr("test_seed_control.Desktop", lambda: d)
    return root / "seed-traces"


def test_only_desktop_defaults_to_safe_trace(monkeypatch, tmp_path):
    monkeypatch.delenv("FREEFALL_SEED_TRACE", raising=False)
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    cfg = config.Config(provider=ARK_SEED)
    _desktop_profile(cfg, {}, ARK_SEED)
    assert cfg.seed_trace and not cfg.log_sessions
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text("seed_trace = false")
    cfg = config.load_config(cfgfile)
    _desktop_profile(cfg, {}, ARK_SEED)
    assert not cfg.seed_trace
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    config.CWD_CONFIG.write_text("seed_trace = true")
    cfg = config.load_config()
    _desktop_profile(cfg, {}, ARK_SEED)
    assert not cfg.seed_trace


def test_only_known_fields_and_categories_survive():
    assert error_code("readonly_mode") == error_code("skipped:readonly_mode") == "readonly_mode"
    assert error_code("skipped:stale_target") == "other"
    assert error_code(f"skipped:readonly_mode:{PRIVATE}") == "other"
    assert error_code("no permission to post events (Accessibility)") == "post_permission_denied"
    assert error_code(f"could not create {PRIVATE} event") == "event_creation_failed"
    assert error_code(PRIVATE) == "other"
    assert error_code(f"local_ax_guard_cancelled:{PRIVATE}") == "local_ax_guard_cancelled"
    fields = dict(
        code=PRIVATE,
        transcript=PRIVATE,
        raw=PRIVATE,
        reason=PRIVATE,
        via=PRIVATE,
        requested=["type", PRIVATE, {}],
        view=PRIVATE,
        playing=PRIVATE,
        desktop_session=PRIVATE,
    )
    assert safe_fields(fields) == {"reason": "other", "via": "other", "requested": ["type", "other", "other"]}


@posix
def test_read_failure_timeline_after_session_closed(monkeypatch, journal, capsys):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.ack = False
            d.call(
                PRIVATE, "cua_run_code", view=1, code=f'cua.type("{PRIVATE}");cua.press("enter");', description=PRIVATE
            )
            await until(lambda: d.commands)
            d.s.resolve(
                d.commands[0]["cmd_id"],
                {
                    "ok": False,
                    "error": "target_changed: " + PRIVATE,
                    "observed": {"via": "pid-events", "text": PRIVATE},
                },
            )
            assert not (await d.result(PRIVATE))["ok"]
            d.peer.push("response.created", response_id=PRIVATE)
            d.peer.push("response.output_text.delta", response_id=PRIVATE, delta="已发送" + PRIVATE)
            d.peer.push("response.done", response_id=PRIVATE)
            await until(lambda: any(e["event"] == "turn_complete" for e in d.s.live.diagnostics()["flow"]))
            for n in range(500):
                d.s.live._record("view_sent", view=n + 2, age_ms=1)
        return (await d.s.call("status"))["seed_realtime"]

    status = asyncio.run(run())
    assert status["trace"]["error"] is None and status["trace"]["dropped"] == 0
    path = journal / ("seed-" + status["trace"]["trace_id"] + ".jsonl")
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert PRIVATE not in json.dumps([rows, status], ensure_ascii=False)
    assert rows[0]["event"] == "session_start" and rows[0]["memory"] and rows[-1]["event"] == "session_end"
    assert sum(r["event"] == "view_sent" for r in rows) == 501
    assert any(e["event"] == "failed" for e in status["flow"])
    call = [r for r in rows if r.get("call") == 1]
    assert [r["event"] for r in call] == ["tool_call", "program", "dispatch", "failed", "result", "tool_delivery"]
    assert all((r["turn"], r["response"]) == (1, 1) for r in call)
    assert call[1]["requested"] == ["type", "press"]
    assert call[2]["serial"] == call[3]["serial"] and call[2]["verb"] == "type"
    assert call[3]["via"] == "pid-events" and call[3]["reason"] == "target_changed"
    assert call[4]["effect"] == "not_checked" and call[5]["state"] == "sent"
    finish = next(r for r in rows if r["event"] == "turn_complete")
    assert finish["send_claim_hint"] and (finish["turn"], finish["response"]) == (1, 2)
    assert finish["output_suppressed"]
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(journal.parent))
    monkeypatch.setattr(config, "CONFIG_PATHS", [])
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "请复核" in out and "target_changed" in out and "view_sent" not in out
    assert main([str(path), "--frames"]) == 0
    assert "view_sent" in capsys.readouterr().out


@posix
def test_parallel_results_share_wire_batch_but_keep_origin(monkeypatch, journal):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct", "ax.query"}) as d:
            d.s.live.resolver.ax_query = AsyncMock(
                return_value=[dict(role="AXRow", title=PRIVATE, x=10, y=y, w=40, h=10) for y in (30, 50)]
            )
            d.peer.push(
                "response.function_call_arguments.done",
                response_id="old",
                items=[
                    dict(
                        name="cua_run_code",
                        call_id=PRIVATE + str(i),
                        arguments=json.dumps(dict(view=v, code=f'cua.click("联系人:{PRIVATE}");')),
                    )
                    for i, v in enumerate([1, 999])
                ],
            )
            assert (await d.result(PRIVATE + "0"))["clarify"]
            assert (await d.result(PRIVATE + "1"))["error"] == "stale_view"
            assert len(d.sent("conversation.item.create")) == 1 and not d.commands

    asyncio.run(run())
    rows = [json.loads(line) for line in next(journal.glob("*.jsonl")).read_bytes().splitlines()]
    assert PRIVATE not in json.dumps(rows, ensure_ascii=False)
    lookup = next(r for r in rows if r["event"] == "lookup")
    assert lookup["call"] == 1 and lookup["decision"] == "ambiguous" and lookup["contact"] and lookup["rows"] == 2
    stale = next(r for r in rows if r["event"] == "stale")
    assert stale["call"] == 2 and stale["requested"] == 999 and stale["latest"] == 1
    assert {r["call"]: r["outcome"] for r in rows if r["event"] == "result"} == {1: "ambiguous", 2: "stale_view"}
    assert [r["call"] for r in rows if r["event"] == "tool_delivery" and r["state"] == "sent"] == [1, 2]


@posix
def test_unwritable_trace_does_not_cancel_commands(monkeypatch, journal):
    journal.touch()

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.call("a", "cua_run_code", view=1, code='cua.press("tab");')
            assert (await d.result("a"))["ok"] and len(d.commands) == 1
        return (await d.s.call("status"))["seed_realtime"]["trace"]

    status = asyncio.run(run())
    assert status["error"] == "open" and status["dropped"] > 0


@pytest.mark.parametrize("damage", ["empty", "partial", "gap", "missing_end", "wrong_session", "schema"])
def test_report_rejects_incomplete_or_mixed_records(damage, tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = [
        dict(seq=i, schema=1, ms=i, turn=0, response=0, trace_id="a" * 32, event=e, body=PRIVATE)
        for i, e in enumerate(("session_start", "connected", "session_end"), 1)
    ]
    if damage == "gap":
        del rows[1]
    if damage == "missing_end":
        rows.pop()
    if damage == "wrong_session":
        rows[1]["trace_id"] = "b" * 32
    if damage == "schema":
        rows[1]["schema"] = 99
    raw = "".join(json.dumps(r) + "\n" for r in rows)
    path.write_text("" if damage == "empty" else raw[:-3] if damage == "partial" else raw)
    assert main([str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.err and PRIVATE not in captured.out + captured.err


@posix
def test_client_ack_is_not_effect_or_model_delivery(monkeypatch, journal):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            original = d.peer.send

            async def offline_send(raw):
                if json.loads(raw)["type"] == "conversation.item.create":
                    raise OSError(PRIVATE)
                await original(raw)

            monkeypatch.setattr(d.peer, "send", offline_send)
            d.call("enter", "cua_run_code", view=1, code='cua.press("enter");')
            await until(lambda: any(e["event"] == "tool_delivery" for e in d.s.live.diagnostics()["flow"]))
            assert len(d.commands) == 1

    asyncio.run(run())
    rows = [json.loads(line) for line in next(journal.glob("*.jsonl")).read_bytes().splitlines()]
    assert PRIVATE not in json.dumps(rows, ensure_ascii=False)
    assert next(e for e in rows if e["event"] == "ack")["return_key"]
    result = next(e for e in rows if e["event"] == "result")
    assert result["outcome"] == "ok" and result["effect"] == "not_checked"
    assert next(e for e in rows if e["event"] == "tool_delivery")["state"] == "send_unknown"


@posix
def test_click_coordinates_stay_in_local_trace(monkeypatch, journal, capsys):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            d.ack = False
            d.call("points", "cua_run_code", view=1, code="cua.click(100,200); cua.double(110,220)")
            await until(lambda: len(d.commands) == 1)
            d.s.resolve(
                d.commands[0]["cmd_id"],
                {
                    "ok": True,
                    "observed": {
                        "via": "hid-events",
                        "screen_x": "-21.5",
                        "screen_y": "82.0",
                        "text": PRIVATE,
                    },
                },
            )
            await until(lambda: len(d.commands) == 2)
            d.s.resolve(
                d.commands[1]["cmd_id"],
                {
                    "ok": False,
                    "error": "off_target_window: " + PRIVATE,
                    "observed": {"via": "none", "screen_x": "88", "screen_y": "22"},
                },
            )
            assert not (await d.result("points"))["ok"]
            return d.commands, d.s.live.diagnostics()

    commands, status = asyncio.run(run())
    path = next(journal.glob("*.jsonl"))
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    points = [r for r in rows if r["event"] == "dispatch"]
    assert [(r["grid_x"], r["grid_y"]) for r in points] == [(100, 200), (110, 220)]
    for p, command in zip(points, commands, strict=True):
        assert [p["source_x"], p["source_y"]] == list(map(int, command["line"].split()[1:3]))
        assert (p["source_w"], p["source_h"]) == (128, 96)
    ack = next(r for r in rows if r["event"] == "ack")
    assert ack["serial"] == points[0]["serial"] and (ack["screen_x"], ack["screen_y"]) == (-21.5, 82)
    refused = next(r for r in rows if r["event"] == "failed")
    assert refused["serial"] == points[1]["serial"] and refused["reason"] == "off_target_window"
    assert "screen_x" not in refused and "screen_y" not in refused
    assert PRIVATE not in json.dumps(rows, ensure_ascii=False)
    assert not any(k in json.dumps(status) for k in ("grid_x", "source_x", "screen_x"))
    assert main([str(path)]) == 0
    report = capsys.readouterr().out
    assert "screen_x=-21.5" in report and "off_target_window" in report and PRIVATE not in report


@posix
def test_named_click_has_no_invented_grid_or_screen_point(monkeypatch, journal):
    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct", "ax.query"}) as d:
            d.call("button", "cua_run_code", view=1, code='cua.click("保存")')
            assert (await d.result("button"))["ok"]

    asyncio.run(run())
    rows = [json.loads(line) for line in next(journal.glob("*.jsonl")).read_bytes().splitlines()]
    point = next(r for r in rows if r["event"] == "dispatch")
    assert (point["source_x"], point["source_y"]) == (30, 15)
    assert "grid_x" not in point and all("screen_x" not in row for row in rows)


@pytest.mark.parametrize("bad", [False, float("nan"), float("inf"), None, "NaN", "42px", PRIVATE])
def test_click_trace_drops_invalid_coordinate_pairs(bad):
    assert click_coordinates({"grid_x": 500, "grid_y": bad, "screen_x": "-42.0", "screen_y": bad}) == {}


def test_click_trace_rejects_out_of_bounds_pixels():
    assert click_coordinates(dict(source_x=128, source_y=95, source_w=128, source_h=96)) == {}
    assert click_coordinates(dict(grid_x=1001, grid_y=1000)) == {}
