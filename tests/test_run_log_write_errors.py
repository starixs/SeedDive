"""A run log that cannot be written (a full disk, a lost folder) never changes
the outcome of the task it records: the log stops, once and visibly."""

import asyncio
import errno
import io
from unittest.mock import AsyncMock

import pytest

from freefall import cli
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.providers.base import ProviderError
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.telemetry import RunRecordError, Telemetry, iter_run
from freefall.types import Frame
from test_voice_local import _fake_capture

FULL = OSError(errno.ENOSPC, "No space left on device")


class FullDisk(io.StringIO):
    """An in-memory run log that fails every write from the first record of
    type `fail_from` on, as a disk that just filled up."""

    def __init__(self, fail_from=None):
        super().__init__()
        self.fail_from, self.failing, self.writes = fail_from, False, 0

    def write(self, s):
        self.writes += 1
        if self.fail_from and f'"type": "{self.fail_from}"' in s:
            self.failing = True
        if self.failing:
            raise FULL
        return super().write(s)

    def close(self):
        self.kept = self.getvalue()
        super().close()


class FailedModel(FakeProvider):
    async def stream(self, *args, **kwargs):
        raise ProviderError("HTTP 401 from api.example.com: invalid key")
        yield


def _session(store):
    """A dry-run session whose run log is `store`."""
    s = Session(Config(provider="fake", decider="fake"))
    s.local = False
    s.mode, s.modes = "drive", {"drive", "background"}
    s.ring.push(Frame(b"test", 80, 60, s.clock.now()))
    s.emit = AsyncMock()

    async def acked(key, kind, timeout, *, cmds):
        return {"ok": True}

    s.request = acked
    s.telemetry = Telemetry("unused", s.clock, enabled=False)
    s.telemetry.path, s.telemetry._fh = "runs/session.jsonl", store
    return s


def _errors(s):
    return [c.kwargs for c in s.emit.await_args_list if c.args == ("error",)]


def _task(store, model):
    """One planner task in a dry-run session whose run log is `store`."""

    async def go():
        s = _session(store)
        task = s.tasks.add("open Notepad", activate=True)
        s.current = task.id
        try:
            b = s.brain(planning=True, model=model)
            orig_exec = b.executor.execute

            async def _exec(cmd, frame):
                res = await orig_exec(cmd, frame)
                if cmd.verb == "click":
                    from freefall.types import Frame

                    s.ring.push(Frame(b"changed", frame.width, frame.height, s.clock.now()))
                return res

            b.executor.execute = _exec
            await s.plan(b, task)
            return _errors(s), s.tasks.notes(task.id)
        finally:
            await s.close()

    return asyncio.run(go())


def _types(text):
    return [line.split('"type": "')[1].split('"')[0] for line in text.splitlines()]


def test_a_working_log_keeps_every_record_in_order():
    store = FullDisk()
    errors, notes = _task(store, FakeProvider(script='click 10 10\ndone "opened"\n'))
    assert errors == [] and notes == ["opened"]
    assert _types(store.kept) == ["turn", "turn_done", "decision", "timing", "timing", "run_done"]


@pytest.mark.parametrize("fail_from", ["timing", "run_done"])
def test_a_finished_task_stays_done_when_the_disk_fills_up(capsys, fail_from):
    store = FullDisk(fail_from)
    errors, notes = _task(store, FakeProvider(script='click 10 10\ndone "opened"\n'))
    assert errors == [] and notes == ["opened"]  # on main: Task failed: OSError: [Errno 28] ...
    assert fail_from not in _types(store.kept)
    err = capsys.readouterr().err
    assert err.count("run log stopped: cannot write runs/session.jsonl: No space left on device") == 1


@pytest.mark.parametrize("fail_from", ["task_start", "timing", "run_done"])  # task_start: its first write
def test_the_next_task_in_the_session_still_starts_and_finishes(capsys, fail_from):
    async def go():
        s = _session(FullDisk(fail_from))
        try:
            first = s.tasks.add("open Notepad", activate=True)
            s.current = first.id
            await s.plan(s.brain(planning=True, model=FakeProvider(script='done "opened"\n')), first)
            await s.start("open Notepad again", provider="fake:scripted")  # logs task_start first
            second = s.current
            await s.job
            return _errors(s), first.id, second, s.tasks.get(second).status
        finally:
            await s.close()

    errors, first, second, status = asyncio.run(go())
    assert errors == []  # on main: start() raises OSError: [Errno 28] ...
    assert second != first and status == "done"
    assert capsys.readouterr().err.count("run log stopped") == 1


def test_a_model_failure_keeps_its_own_message(capsys):
    store = FullDisk("run_done")
    errors, notes = _task(store, FailedModel(script=""))
    assert [e["code"] for e in errors] == ["error"]
    message = errors[0]["message"]
    assert message.startswith("Model call failed (fake:scripted): ") and "HTTP 401" in message
    assert notes == [message] and "OSError" not in message
    assert capsys.readouterr().err.count("run log stopped") == 1


class ShortWrite:
    """A real run-log file whose next write gets only part of its record onto
    the disk before the disk is full."""

    def __init__(self, fh):
        self.fh, self.closed_after = fh, False

    def write(self, s):
        self.fh.write(s[: len(s) // 2])
        self.fh.flush()
        raise FULL

    def flush(self):
        self.fh.flush()

    def close(self):
        self.fh.close()
        self.closed_after = True


def test_the_log_stops_for_good_and_keeps_what_it_wrote(tmp_path, capsys):
    tel = Telemetry(tmp_path, SessionClock(), session_id="s")
    tel.event("task_start", task_id=1)
    short = tel._fh = ShortWrite(tel._fh)
    tel.event("typed", text="a secret the user typed")
    tel.event("run_done", status="done")  # not written: the log stopped
    tel.close()  # still fine after the failed write
    assert short.closed_after and tel._fh is None
    records = iter_run(tmp_path / "s.jsonl")
    assert next(records)["type"] == "task_start"
    with pytest.raises(RunRecordError) as cut:
        next(records)
    assert cut.value.unterminated  # the only damage: one unterminated last line
    assert (tmp_path / "s.jsonl").read_text(encoding="utf-8").count("\n") == 1
    err = capsys.readouterr().err
    assert err.count("run log stopped: cannot write ") == 1 and str(tmp_path / "s.jsonl") in err
    assert "secret" not in err  # the path, never a record


def test_a_record_that_cannot_be_written_as_json_still_raises(tmp_path, capsys):
    tel = Telemetry(tmp_path, SessionClock(), session_id="s")
    loop = {}
    loop["self"] = loop
    with pytest.raises(ValueError, match="Circular"):
        tel.event("bad", value=loop)
    tel.event("ok")  # the log is still working
    tel.close()
    assert [r["type"] for r in iter_run(tmp_path / "s.jsonl")] == ["ok"]
    assert "run log stopped" not in capsys.readouterr().err


class CloseFails:
    """A real run-log file whose every write and flush succeeds, but whose
    close reports a delayed write error, as a network drive can."""

    def __init__(self, fh):
        self.fh = fh

    def write(self, s):
        return self.fh.write(s)

    def flush(self):
        self.fh.flush()

    def close(self):
        self.fh.close()
        raise OSError(errno.EIO, "Input/output error")


def test_a_log_that_cannot_be_closed_warns_once_and_then_does_nothing(tmp_path, capsys):
    tel = Telemetry(tmp_path, SessionClock(), session_id="s")
    tel._fh = CloseFails(tel._fh)
    tel.event("run_done", status="done")
    tel.close()  # on main: OSError: [Errno 5] Input/output error
    tel.event("timing", ms=1)  # a writer after the close: nothing, not ValueError
    tel.close()
    assert tel._fh is None
    assert [r["type"] for r in iter_run(tmp_path / "s.jsonl")] == ["run_done"]
    err = capsys.readouterr().err
    assert err.count("run log may be incomplete: cannot close ") == 1 and str(tmp_path / "s.jsonl") in err
    assert "run log stopped" not in err


@pytest.mark.parametrize(
    ("outcome", "code", "result"),
    [("done", 0, "result: done after 1 turn(s)"), ("model error", 1, "HTTP 401 from api.example.com: invalid key")],
)
def test_the_cli_keeps_its_exit_code_when_the_log_cannot_close(monkeypatch, tmp_path, capsys, outcome, code, result):
    from freefall.act.quartz import RecordingBackend

    model = FakeProvider(script='done "opened"\n') if outcome == "done" else FailedModel(script="")
    _fake_capture(monkeypatch)
    monkeypatch.setattr("freefall.providers.get_provider", lambda *_: model)
    monkeypatch.setattr("freefall.act.backend.live_backend", lambda: RecordingBackend())
    cfg = cli.Config(
        provider="ollama:scripted", decider="fake", data_dir=str(tmp_path), runs_dir=str(tmp_path / "runs")
    )
    monkeypatch.setattr(cli, "load_config", lambda *_: cfg)
    opened = Telemetry.__init__

    def on_a_network_drive(self, *args, **kwargs):
        opened(self, *args, **kwargs)
        self._fh = CloseFails(self._fh)

    monkeypatch.setattr(Telemetry, "__init__", on_a_network_drive)
    assert cli.main(["run", "--yes-live", "--text", "open Notepad"]) == code  # on main: OSError, exit 1
    out, err = capsys.readouterr()
    assert result in out
    assert err.count("run log may be incomplete: cannot close ") == 1
