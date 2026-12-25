"""A Background type #N can be acknowledged by a different field."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server.dispatch import WireSink
from freefall.server.session import Session
from freefall.types import Frame

DRAFT = dict(n=1, role="AXTextField", id="draft", x=5, y=10, w=80, h=16)
NOTES = dict(DRAFT, n=2, id="notes", y=40)
TYPE = 'type #1 "kite"'


def table(*fields, name="t1", seq=1, truncated=False):
    return dict(table=name, frame_seq=seq, frame=[128, 96], elements=list(fields), truncated=truncated)


async def session():
    cfg = Config(provider="fake", decider="fake", app_notes=False, max_turns=2, app_response_timeout_s=0.005)
    s = Session(cfg, ws=AsyncMock())
    await s.create(dict(mode="background", modes=["background"], target_app="FixtureApp"))
    s.ring.push(Frame(b"synthetic", 128, 96, s.clock.now()))
    s.elements.receive(table(DRAFT, NOTES))
    return s


@pytest.mark.parametrize("via", ["ax-insert", "ax-value"])
@pytest.mark.parametrize(
    "field,verify,tail",
    [
        ("draft", True, 'done "typed"'),
        ("notes", True, 'done "typed"'),
        ("notes", False, 'done "typed"'),
        ("notes", True, "press right"),
        ("notes", True, ""),
    ],
)
def test_field_receipt_precedes_done_and_the_next_action(via, field, verify, tail):
    async def run():
        s = await session()
        lines, states = [], []

        async def send(message):
            event = json.loads(message)
            data = event["data"]
            if event["type"] == "task.updated":
                states.append(data["state"])
            if event["type"] == "computer.commands":
                (cmd,) = data["cmds"]
                lines.append(cmd["line"])
                # The receipt is for t1, even if a newer frame and table beat it here.
                s.ring.push(Frame(b"changed", 128, 96, s.clock.now(), meta={"captured": 2.1}))
                s.elements.receive(table(DRAFT, name="t2", seq=2))
                observed = dict(via=via, role="AXTextField", id=field) if cmd["line"] == TYPE else {"via": "noop"}
                result = dict(cmd_id=cmd["cmd_id"], at=2.0, ok=True, observed=observed)
                await s.receive(json.dumps(dict(type="computer.command.results", data=dict(results=[result]))))

        s.ws.send = send
        planner = FakeProvider(script=[f"{TYPE}\n{tail}\n", 'done "typed"\n'])
        brain = s.brain(model=planner, planning=True)
        brain.decider = FakeDecider({"step_done": 0.95})
        brain.cfg.verify_done = verify
        task = s.tasks.add("Fill in Draft", activate=True)
        try:
            await s.plan(brain, task)
            if field == "draft":
                assert states == ["active", "done"] and lines == [TYPE, tail]
                assert len(s.acted) == len(s.action_times) == 1
                return
            assert states == ["active", "stopped"]
            assert lines == [TYPE] and not s.acted and not s.action_times
            assert brain.timings[0].extra["error"] == "type_target_mismatch"
            assert not brain.decider.calls
            assert "another field" in s.tasks.notes(task.id)[-1]
        finally:
            await s.close()

    asyncio.run(run())


class NoValue(dict):
    """Neither the AX receipt nor table values are evidence of field identity."""

    def get(self, key, default=None):
        assert key != "value"
        return super().get(key, default)

    def __getitem__(self, key):
        assert key != "value"
        return super().__getitem__(key)


RECEIPT = dict(via="ax-insert", role="AXTextField", id="notes")


def wire_result(observed, *, fields=None, line=TYPE, mode="background", before=None, during=None, error=None):
    async def run():
        s = await session()
        try:
            s.modes.add(mode)
            s.mode, s.cmd_id = mode, "c_000000000001"
            if fields:
                s.elements.receive(fields)
            original = s.elements.latest
            original.elements = {n: NoValue(el) for n, el in original.elements.items()}
            cmd = parse_line(line, elements=original)
            if before:
                s.elements.receive(before)

            async def request(key, kind, timeout, *, cmds):
                if during:
                    s.elements.receive(during)
                return dict(ok=not error, error=error, observed=observed, at=2.0)

            s.request = request
            result = await WireSink(s).execute(cmd, s.ring.newest())
            assert bool(s.acted) == (result.error is None)
            return result.error
        finally:
            await s.close()

    return asyncio.run(run())


@pytest.mark.parametrize("role", ["AXTextField", "AXSearchField", "AXTextArea"])
def test_two_known_identifiers_are_sufficient_without_reading_field_values(role):
    fields = table(dict(DRAFT, role=role), dict(NOTES, role=role))
    assert wire_result(NoValue(RECEIPT, role=role), fields=fields) == "type_target_mismatch"


@pytest.mark.parametrize(
    "observed",
    [
        None,
        [],
        {},
        dict(RECEIPT, id="draft", value=""),
        dict(RECEIPT, id=None),
        dict(RECEIPT, id=" "),
        dict(RECEIPT, id=42),
        dict(RECEIPT, id="unlisted"),
        dict(RECEIPT, via="pid-events"),
        dict(RECEIPT, role="AXTextArea"),
        dict(RECEIPT, subrole="AXSecureTextField"),
        dict(RECEIPT, truncated=True),
    ],
)
def test_matching_or_inconclusive_receipt_keeps_the_acknowledgement(observed):
    assert wire_result(observed) is None


@pytest.mark.parametrize(
    "fields",
    [
        table(DRAFT, NOTES, truncated=True),
        table(DRAFT, NOTES, dict(DRAFT, n=3)),
        table(DRAFT, NOTES, dict(NOTES, n=3)),
        table(dict(DRAFT, id=""), NOTES),
        table(dict(DRAFT, id="x" * 201), NOTES),
        table(DRAFT, dict(NOTES, role="AXTextArea")),
        table(dict(DRAFT, role="AXSecureTextField"), NOTES),
    ],
)
def test_incomplete_or_ambiguous_table_cannot_prove_a_mismatch(fields):
    assert wire_result(RECEIPT, fields=fields) is None


def test_only_the_original_table_can_establish_a_conflict():
    # Even a table that reuses the model's id cannot bind a different field.
    assert wire_result(RECEIPT, before=table(NOTES)) is None
    assert wire_result(RECEIPT, before=table(DRAFT, NOTES)) is None
    assert wire_result(RECEIPT, before=table(DRAFT, NOTES, name="t2")) is None
    assert wire_result(RECEIPT, fields=table(DRAFT), during=table(DRAFT, NOTES, name="t2")) is None
    assert wire_result(RECEIPT, during=table(DRAFT, name="t2")) == "type_target_mismatch"


def test_canonically_identical_and_capped_identifiers_are_not_distinct_fields():
    fields = table(dict(DRAFT, id="café"), dict(NOTES, id="cafe\u0301"))
    assert wire_result(dict(RECEIPT, id="cafe\u0301"), fields=fields) is None
    fields = table(DRAFT, dict(NOTES, id="n" * 201))
    assert wire_result(dict(RECEIPT, id="n" * 200), fields=fields) is None


def test_no_interference_with_failures_or_untargeted_typing():
    assert wire_result(RECEIPT, error="type_unverified") == "type_unverified"
    assert wire_result(RECEIPT, mode="drive") is None
    assert wire_result(RECEIPT, line='type "kite"') is None


@pytest.mark.parametrize("field", ["draft", "notes", "declined"])
@pytest.mark.parametrize("via", ["ax-insert", "ax-value"])
def test_focus_retry_checks_the_first_table_even_if_a_new_one_arrived(field, via):
    async def run():
        s = await session()
        sent, confirmations = [], []

        async def request(key, kind, timeout, **data):
            if kind == "confirm.request":
                confirmations.append(key)
                return False
            (item,) = data["cmds"]
            sent.append(item)
            if item.get("ax_only"):
                # A later frame can change the table before the slow check.
                s.elements.receive(table(DRAFT, NOTES, dict(NOTES, n=3, id="other"), name="t2", seq=2))
                return dict(ok=False, error="ax_focus_failed")
            return dict(ok=True, observed=dict(id=field, role="AXTextField", via=via))

        s.request = request
        brain = s.brain(model=FakeProvider(script=[f'{TYPE}\npress right\ndone "typed"\n']), planning=True)
        brain.gate.decider = brain.decider = FakeDecider({"risk": 4 if field == "declined" else 0, "step_done": 1})
        task = s.tasks.add("Fill in Draft", activate=True)
        try:
            await s.plan(brain, task)
            attempts = [item for item in sent if item["line"] == TYPE]
            assert brain.executor._type_retry is None
            if field == "declined":
                assert len(confirmations) == 1 and len(sent) == len(attempts) == 1 and not s.acted
                return
            assert [item.get("ax_only") for item in attempts] == [True, None]
            assert all(item["element"] == {"table": "t1", "n": 1} for item in attempts)
            if field == "notes":
                assert len(sent) == 2 and not s.acted
                assert brain.timings[0].extra["error"] == "type_target_mismatch"
            else:
                assert s.acted and not brain.timings[0].extra.get("error")
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("fast", "error", "expected"),
    [
        (True, "ax_focus_failed", "type_target_mismatch"),
        (True, "ax_focus_failed: refused", "type_target_mismatch"),
        (False, "ax_focus_failed", None),
        (True, "other refusal", None),
        (True, None, None),
    ],
)
def test_only_a_refused_ax_attempt_keeps_evidence_for_one_retry(fast, error, expected):
    async def run():
        s = await session()
        s.cmd_id = "c_000000000001"
        sink = WireSink(s)
        frame = s.ring.newest()
        cmd = parse_line(TYPE, elements=s.elements.latest)
        try:
            failure = dict(ok=False, error=error) if error else None
            s.request = AsyncMock(return_value=failure)
            attempt = replace(cmd, args={**cmd.args, "ax_only": fast})
            assert (await sink.execute(attempt, frame)).error == (error or "no acknowledgement")
            s.elements.receive(table(DRAFT, NOTES, name="t2", seq=2))
            s.cmd_id = "c_000000000002"
            s.request.return_value = dict(ok=True, observed=RECEIPT)
            assert (await sink.execute(cmd, frame)).error == expected
            assert (await sink.execute(cmd, frame)).error is None
        finally:
            await s.close()

    asyncio.run(run())


def test_reused_table_number_cannot_carry_evidence_to_a_different_field():
    async def run():
        s = await session()
        s.cmd_id = "c_000000000001"
        sink = WireSink(s)
        frame = s.ring.newest()
        cmd = parse_line(TYPE, elements=s.elements.latest)
        try:
            s.request = AsyncMock(return_value=dict(ok=False, error="ax_focus_failed"))
            await sink.execute(replace(cmd, args={**cmd.args, "ax_only": True}), frame)
            s.elements.receive(table(dict(NOTES, n=1), dict(DRAFT, n=2), seq=2))
            new_cmd = parse_line(TYPE, elements=s.elements.latest)
            s.request.return_value = dict(ok=True, observed=dict(RECEIPT, id="draft"))
            assert (await sink.execute(new_cmd, frame)).error == "type_target_mismatch"
        finally:
            await s.close()

    asyncio.run(run())
