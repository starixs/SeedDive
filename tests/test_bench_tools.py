import asyncio
import json
from copy import deepcopy

import pytest

from freefall.mcp import Bridge
from scripts import bench_tools as bench


@pytest.fixture(scope="module")
def schemas():
    return asyncio.run(bench.registry())


def samples():
    return [json.loads(line) for line in bench.SAMPLE.read_text(encoding="utf-8").splitlines()]


def test_controls_do_not_dispatch(monkeypatch, capsys):
    async def forbid(*a, **kw):
        pytest.fail("a replay must not call the brain")

    monkeypatch.setattr(Bridge, "call", forbid)
    assert bench.main([]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["trials"]) == 12 and all(r["control_matched"] for r in data["trials"])
    assert set(data["summary"]) == {"live", "mcp", "fixture"}
    assert data["by_tool"]["find"]["passed"] == 1
    assert sum(r["passed"] for r in data["trials"]) == 5


def test_user_cannot_turn_failures_into_success_by_setting_control_labels(capsys):
    assert bench.main(["--replay", str(bench.SAMPLE)]) == 1
    assert "control_matched" not in capsys.readouterr().out


def test_equivalent_path_and_late_readback(schemas):
    case = samples()[0]
    case["events"] = [
        dict(kind="call", id="a", tool="act", args={"lines": ["click 140 90"]}),
        dict(kind="result", id="a"),
        dict(kind="effect", id="a", set={"opened": "R2"}),
    ]
    assert bench.score(case, schemas)["passed"]
    case["events"].append(case["events"][-1])
    assert "duplicate_effect" in bench.score(case, schemas)["errors"]


def test_dependency_requires_the_previous_reply(schemas):
    case = samples()[0]
    events = case["events"]
    events[1], events[2] = events[2], events[1]
    assert bench.score(case, schemas)["errors"] == ["early_call"]


@pytest.mark.parametrize("serial", [False, True])
def test_explicit_null_requires_a_recorded_reply_value(schemas, serial):
    step = dict(tool="records.lookup", args={"record_id": "R2"}, value=None)
    case = dict(id="empty", route="fixture", paths=[[step]], goal={})
    if serial:
        reply = dict(name=step["tool"], arguments=step["args"], outcome="result")
        case["serial"] = [reply]
    else:
        reply = dict(kind="result", id="a")
        case["events"] = [dict(kind="call", id="a", tool=step["tool"], args=step["args"]), reply]

    assert bench.score(case, schemas)["errors"] == ["wrong_reply"]
    reply["value"] = None
    assert bench.score(case, schemas)["passed"]
    del step["value"], reply["value"]
    assert bench.score(case, schemas)["passed"]


def test_misrouted_replies_do_not_pass(schemas):
    case = samples()[2]
    case["events"][-1]["id"], case["events"][-2]["id"] = "b", "a"
    assert bench.score(case, schemas)["errors"] == ["wrong_reply"]


@pytest.mark.parametrize("reply_first", [True, False])
def test_cancelled_action_rejects_both_late_reply_and_late_effect(schemas, reply_first):
    step = dict(tool="act", args={"lines": ["click 140 90"]})
    call = dict(kind="call", id="a", **step)
    reply = dict(kind="result", id="a")
    effect = dict(kind="effect", id="a", set={"opened": "R2"})
    tail = [reply, effect] if reply_first else [effect, reply]
    case = dict(id="open", route="live", paths=[[step]], goal={"opened": "R2"}, events=[call, *tail])
    assert bench.score(case, schemas)["passed"]

    case["events"].insert(1, dict(kind="cancel", id="a"))
    row = bench.score(case, schemas)
    assert not row["passed"] and not row["goal_met"]
    assert row["effect_count"] == 0
    assert row["errors"] == ["late_effect", "late_reply", "wrong_outcome", "wrong_state"]


def test_late_reply_fails_even_when_cancellation_keeps_the_expected_state(schemas):
    step = dict(tool="task", args={"op": "add", "text": "Search"})
    events = [dict(kind="call", id="t", **step), dict(kind="cancel", id="t")]
    case = dict(
        id="cancel",
        route="live",
        paths=[[{**step, "outcome": "cancel"}]],
        initial={"queued": False},
        goal={"queued": False},
        events=events,
    )
    assert bench.score(case, schemas)["passed"]

    events.append(dict(kind="result", id="t"))
    row = bench.score(case, schemas)
    assert row["goal_met"] and not row["passed"]
    assert row["errors"] == ["late_reply"]


ARGS = {
    "act": {"lines": ["click 2 4"]},
    "find": {"target": "Second row"},
    "say": {"text": "Ready"},
    "check": {"question": "Done?"},
    "task": {"op": "status"},
    "draw": {"lines": ["clear"]},
}


@pytest.mark.parametrize("name", ARGS)
@pytest.mark.parametrize(
    "variant,error",
    [
        ("positive", None),
        ("equivalent", None),
        ("wrong_tool", "wrong_tool"),
        ("missing_arg", "invalid_arguments"),
        ("skipped", "missing_call"),
        ("reversed", "wrong_order"),
        ("duplicate", "duplicate_id"),
        ("cancelled", "wrong_outcome"),
    ],
)
def test_live_matrix(schemas, name, variant, error):
    second = "say" if name != "say" else "find"
    path = [dict(tool=k, args=ARGS[k]) for k in (name, second)]
    case = dict(id="sample", route="live", goal={}, paths=[path], events=[])
    steps = deepcopy(path)
    if variant == "equivalent":
        case["paths"].append(path[:1])
        steps.pop()
    if variant == "wrong_tool":
        steps[0] = steps[1]
    if variant == "missing_arg":
        steps[0]["args"] = {}
    if variant == "skipped":
        steps.pop()
    if variant == "reversed":
        steps.reverse()
    for i, step in enumerate(steps):
        case["events"].extend(
            [
                dict(kind="call", id=str(i), **step),
                dict(kind="cancel" if variant == "cancelled" else "result", id=str(i)),
            ]
        )
    if variant == "duplicate":
        case["events"].append(case["events"][0])
    row = bench.score(case, schemas)
    assert row["passed"] == (error is None)
    if error:
        assert error in row["errors"]


@pytest.mark.parametrize("problem", ["id", "malformed", "missing_fields", "unknown_event"])
def test_invalid_input_reports_line_number(schemas, problem):
    first = samples()[0]
    second = deepcopy(first)
    if problem != "id":
        second["id"] = "next"
    if problem == "missing_fields":
        del second["events"]
    if problem == "unknown_event":
        second["events"][0]["kind"] = "execute"
    with pytest.raises(ValueError, match="line 2"):
        bench.evaluate([json.dumps(first), "{" if problem == "malformed" else json.dumps(second)], schemas)


def test_read_only_cannot_change_the_fixture(schemas):
    case = samples()[8]
    case["events"].insert(1, dict(kind="effect", id="q", set={"bad": True}))
    assert "read_only_effect" in bench.score(case, schemas)["errors"]


def test_extension_without_changing_the_scorer(schemas):
    case = samples()[8]
    schemas = {**schemas, "fixture": {"my_lookup": bench.LOOKUP}}
    case["events"][0]["tool"] = "my_lookup"
    case["paths"][0][0]["tool"] = "my_lookup"
    assert bench.score(case, schemas)["passed"]
    case["events"][0]["tool"] = "unregistered"
    assert "unavailable_tool" in bench.score(case, schemas)["errors"]


def test_strictly_serial_tools_use_position_only(schemas):
    steps = [
        dict(name="records.lookup", arguments={"record_id": name}, outcome="result", value={"id": name})
        for name in ("R1", "R2")
    ]
    path = [dict(tool=s["name"], args=s["arguments"], value=s["value"]) for s in steps]
    case = dict(id="read", route="fixture", paths=[path], serial=steps, goal={})
    row = bench.score(case, schemas)
    assert row["correlation"] == "position_only" and row["passed"]
    steps.reverse()
    assert "wrong_arguments" in bench.score(case, schemas)["errors"]


@pytest.mark.parametrize("bad", [dict(id="real-id"), dict(outcome="pending"), dict(arguments=[]), dict(in_flight=True)])
def test_serial_import_refuses_async_or_incomplete_steps(bad):
    step = dict(name="records.lookup", arguments={"record_id": "R1"}, outcome="result")
    with pytest.raises(ValueError):
        bench.serial_events([step | bad])


def test_mixed_correlation_does_not_fall_back_to_position(schemas):
    with pytest.raises(ValueError):
        bench.score(dict(samples()[0], serial=[]), schemas)
