"""Live must ask about tied controls before it hands out or uses a point."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.live import LiveAgent, Resolver, match_ax
from freefall.live.fake import FakeLiveBackend
from freefall.server.session import Session
from freefall.types import Frame


def button(title="Save", x=10, y=20, **extra):
    return dict(role="AXButton", title=title, x=x, y=y, w=80, h=20, **extra)


@pytest.mark.parametrize("position", [{"y": 80}, {"x": 120}])
@pytest.mark.parametrize("layer", ["", "popover"])
def test_same_name_different_points_need_an_ordinal(position, layer):
    left = button(layer=layer, id="toolbar-save")
    right = button(layer=layer, id="footer-save", **position)
    for controls in ([left, right], [right, left]):
        assert match_ax("Save button", controls) is None
        assert match_ax("first Save button", controls)[0] is left
        assert match_ax("second Save button", controls)[0] is right
        assert match_ax("footer Save button", controls)[0] is right


@pytest.mark.parametrize(
    "target, distractor",
    [
        ("Save", "Save As"),
        ("Invoice 123", "Invoice 1234"),
        ("Printer", "Print"),
        ("Notes", "Note"),
        ("Open", "Open Recent"),
    ],
)
def test_requested_words_can_break_a_fuzzy_tie_in_either_order(target, distractor):
    for y in (10, 90):
        wanted = button(target, y=50)
        other = button(distractor, y=y)
        for controls in ([other, wanted], [wanted, other]):
            assert match_ax(target + " button", controls)[0] is wanted


@pytest.mark.parametrize("attr", ["title", "label", "placeholder"])
def test_which_words_are_visible_matters_more_than_an_id_or_value(attr):
    wanted = dict(button("", y=80), **{attr: "Save"})
    assert match_ax("the Save button", [button("Discard", id="save", value="Save"), wanted])[0] is wanted


def test_neither_a_shared_prefix_nor_a_role_alone_is_enough_to_choose():
    assert match_ax("Save button", [button("Save Draft"), button("Save As PDF", y=50)]) is None
    assert match_ax("button", [button("Button"), button("Save", y=50)]) is None
    assert match_ax("Save button", [button(), button(y=60)], threshold=1.1) is None


def test_only_distinct_top_points_can_be_ambiguous():
    wanted = button(y=80)
    assert match_ax("Save", [wanted, dict(wanted, id="also-save")]) == (wanted, 1.0)
    others = [dict(button(), w=0), dict(button(), role="AXStaticText"), button("Discard")]
    assert match_ax("Save", [*others, wanted]) == (wanted, 1.0)
    assert match_ax("Save button", [dict(button(), role="AXTextField"), wanted]) == (wanted, 1.0)
    assert match_ax("Save button", [dict(button(), enabled=False), wanted]) == (wanted, 1.0)


def make_agent(controls):
    session = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    session.tasks.close()  # These resolver tests never use the session's in-memory task store.
    session.ring.push(Frame(b"", 320, 200, 0))
    session.live_act = AsyncMock(return_value=["click (ok)"])
    session.emit = AsyncMock()
    chooser = FakeDecider()
    vision = Mock(locate=AsyncMock(return_value=(50, 30)))
    vision.name = "fake"
    resolver = Resolver(AsyncMock(return_value=controls), vision, session.ring.newest, chooser)
    return LiveAgent(session, FakeLiveBackend(), resolver, chooser)


def test_ambiguity_stops_find_act_and_draw_without_fallback_or_input():
    async def run():
        agent = make_agent([button(), button(y=80)])
        assert await agent.resolver.find("Save button", wait_s=0) is None
        reply = await agent.tool_find("Save button")
        assert reply["clarify"] and not reply["found"] and "ref" not in reply
        action = await agent.tool_act(['click @"Save button"', "press enter"])
        assert not action["ok"] and action["clarify"] and action["done"] == []
        draw = await agent.tool_draw('circle @"Save button" 30')
        assert not draw["ok"] and draw["clarify"]
        assert not agent.refs and not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.emit.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()
        assert (await agent.tool_act('click @"second Save button"'))["ok"]
        agent.s.live_act.assert_awaited_once_with(["click 50 90"])

    asyncio.run(run())


@pytest.mark.parametrize("line", ["click @t1", "click 51 31", "drag @t1 @t1", "circle @t1 30"])
def test_a_saved_ref_cannot_bypass_a_new_tie(line):
    async def run():
        controls = [button()]
        agent = make_agent(controls)
        assert (await agent.tool_find("Save button"))["ref"] == "t1"
        controls.append(button(y=80))
        tool = agent.tool_draw if line.startswith("circle") else agent.tool_act
        reply = await tool(line)
        assert not reply["ok"] and reply["clarify"]
        assert not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_local_chooser_scores_numbered_controls_against_the_target():
    async def run():
        from freefall.decide.local import LocalDecider
        from freefall.live.resolve import Resolver

        controls = [button("Save"), button("Cancel", y=80)]
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None, chooser=LocalDecider())
        found = await resolver.lookup("blue cancel file", wait_s=0)
        assert found is not None and found.label == "AXButton 'Cancel'" and found.via == "ax+choice"
        assert await resolver.lookup("blue publish file", wait_s=0) is None
        single = Resolver(AsyncMock(return_value=[controls[0]]), None, lambda: None, chooser=LocalDecider())
        assert await single.lookup("Publish", wait_s=0) is None
        picked = await single.lookup("blue save file", wait_s=0)
        assert picked is not None and picked.label == "AXButton 'Save'"

    asyncio.run(run())


def test_local_chooser_scores_visible_names_not_element_values():
    async def run():
        from freefall.decide.local import LocalDecider
        from freefall.live.resolve import Resolver

        controls = [
            dict(role="AXButton", title="Store", value="Send", x=40, y=30, w=80, h=24),
            dict(role="AXButton", title="Discard", value="Keep", x=40, y=80, w=80, h=24),
        ]
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None, chooser=LocalDecider())
        # "send" is only the Store button's current value, not a visible name.
        assert await resolver.lookup("blue send file", wait_s=0) is None
        picked = await resolver.lookup("blue discard file", wait_s=0)
        assert picked is not None and picked.label == "AXButton 'Discard'" and picked.via == "ax+choice"

    asyncio.run(run())


def test_an_ordinary_miss_can_still_retry_then_use_choice_or_vision(monkeypatch):
    monkeypatch.setattr("freefall.live.resolve.AX_POLL_S", 0)

    async def run():
        agent = make_agent([button()])
        resolver = agent.resolver
        resolver.ax_query.side_effect = [[], [button()]]
        assert (await resolver.find("Save button")).via == "ax"
        resolver.ax_query.side_effect = None
        assert (await resolver.find("Publish", wait_s=0)).via == "ax+choice"
        agent.decider.answers["target"] = "none of these"
        assert (await resolver.find("Publish", wait_s=0)).via == "grounder:" + resolver.grounder.name
        assert len(agent.decider.calls) == 2
        resolver.grounder.locate.assert_awaited_once()

    asyncio.run(run())


def test_known_points_need_complete_geometry_to_count_as_one():
    incomplete = [dict(role="AXButton", title="Save", y=y) for y in (10, 90)]
    assert match_ax("Save button", incomplete) is None


@pytest.mark.parametrize(
    "titles",
    [
        ("First result", "Second result", "Third result"),
        ("1st result", "2nd result", "3rd result"),
        ("Result", "Second result", "Result"),
    ],
)
def test_position_in_a_numbered_list_does_not_depend_on_ordinal_spelling(titles):
    rows = [dict(role="AXLink", title=t, x=20, y=20 * i, w=80, h=16) for i, t in enumerate(titles, 1)]
    for controls in (rows, rows[::-1]):
        for query in ("second result", "2nd result", "the second result in the list"):
            assert match_ax(query, controls)[0] is rows[1]
        assert match_ax("last result", controls)[0] is rows[2]
        assert match_ax("fourth result", controls) is None

    rows[1]["enabled"] = False
    assert match_ax("2nd result", rows) is None
    del rows[1]["enabled"], rows[1]["w"]
    assert match_ax("second result", rows) is None


@pytest.mark.parametrize(
    "controls",
    [
        [button("Second result", enabled=False), button("Result summary", y=80)],
        [button("Result"), button("Delete result", y=60), button("Second result", y=100)],
    ],
)
def test_a_numbered_result_cannot_authorize_a_different_action(controls):
    async def run():
        agent = make_agent(controls)
        for query in ("second result", "2nd result", "2nd result?", "second result!"):
            assert match_ax(query, controls) is None
            assert (await agent.tool_find(query))["clarify"]
            assert (await agent.tool_act(f'click @"{query}"'))["clarify"]
        assert not agent.refs and not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "query,controls",
    [
        ("first result", [button("Delete result")]),
        ("last result", [button("First Aid", id="result")]),
        ("please click the second result", [button("First result"), button("Delete result", y=80)]),
        (
            "2nd result link",
            [dict(button(t, y=y), role="AXLink") for t, y in [("First result", 20), ("Delete result", 80)]],
        ),
    ],
)
def test_positional_result_request_does_not_authorize_a_fuzzy_action(query, controls):
    async def run():
        agent = make_agent(controls)
        assert (await agent.tool_act(f'click @"{query}"'))["clarify"]
        agent.s.live_act.assert_not_awaited()
        agent.resolver.grounder.locate.assert_not_awaited()
        assert not agent.decider.calls

    asyncio.run(run())


def test_a_numbered_result_list_can_mix_words_digits_and_numeric_suffixes():
    titles = ["Result 1", "Second result", "3rd result", *(f"{i}th result" for i in range(4, 13))]
    rows = [button(t, y=i * 20) for i, t in enumerate(titles, 1)]
    assert match_ax("second result", rows)[0] is rows[1]
    assert match_ax("2nd result", rows)[0] is rows[1]
    assert match_ax("11th result", rows)[0] is rows[10]
    assert match_ax("12th result", rows)[0] is rows[11]
    assert match_ax("last result", rows)[0] is rows[-1]


@pytest.mark.parametrize(
    "query, controls",
    [
        (
            "11th result",
            [button("View result", y=i * 20) for i in range(10)] + [button("Remove result", y=200)],
        ),
        (
            "eleventh result",
            [button("View result", y=i * 20) for i in range(10)] + [button("Remove result", y=200)],
        ),
        (
            "twenty first result",
            [dict(button(f"Result {i}", y=i * 20), role="AXLink") for i in range(1, 21)]
            + [dict(button("Remove result", y=420), role="AXLink")],
        ),
        (
            "not the 11th, the 12th result",
            [dict(button(f"Result {i}", y=i * 20), role="AXLink") for i in range(1, 41)],
        ),
        (
            "11th or 12th result",
            [dict(button(f"Result {i}", y=i * 20), role="AXLink") for i in range(1, 41)],
        ),
    ],
)
def test_conflicting_or_mixed_action_ordinals_clarify_without_input(query, controls):
    async def run():
        agent = make_agent(controls)
        assert (await agent.tool_find(query))["clarify"]
        assert (await agent.tool_act(f'click @"{query}"'))["clarify"]
        assert not agent.refs and not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "query,controls",
    [
        ("first result", [button("Delete result"), button("Delete result")]),
        ("2nd result", [button("Result 1"), button("Delete result", y=80)]),
        ("last result", [button("Result 1"), button("Result 2", y=50), button("Delete result", y=80)]),
        ("first result!", [button("Result"), button("Result!", y=50, enabled=False), button("Third result", y=80)]),
    ],
)
def test_duplicate_or_numbered_controls_cannot_authorize_a_different_result(query, controls):
    async def run():
        agent = make_agent(controls)
        assert (await agent.tool_act(f'click @"{query}"'))["clarify"]
        agent.s.live_act.assert_not_awaited()
        agent.resolver.grounder.locate.assert_not_awaited()
        assert not agent.decider.calls

    asyncio.run(run())


def test_a_numeric_suffix_does_not_override_an_unavailable_literal_label():
    controls = [button("Result"), button("Result!", y=50, enabled=False), button("Result 3", y=80)]
    assert match_ax("first result!", controls) is None
    assert match_ax("first result", controls)[0] is controls[0]


def test_positional_words_inside_an_explicit_name_still_identify_the_control():
    rows = [button("Result"), button("First result", y=80)]
    for query in ('button named "First result"', "button called First result"):
        assert match_ax(query, rows)[0] is rows[1]
    assert match_ax("last Result List button", [button("Result List"), button("Result", y=80)])[0]["y"] == 20


def test_ordered_rows_can_be_matched_but_do_not_supply_a_live_point():
    rows = [dict(role="AXLink", title=f"Result {i}", y=i * 20) for i in (3, 1, 2)]
    assert match_ax("second result", rows)[0] is rows[2]
    assert match_ax("last result", rows)[0] is rows[0]
    assert match_ax("fourth result", rows) is None
    assert match_ax("second result", [*rows, dict(rows[1])]) is None

    async def run():
        agent = make_agent(rows)
        assert (await agent.tool_find("second result"))["clarify"]
        assert (await agent.tool_act('click @"second result"'))["clarify"]
        assert not agent.refs and not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("width,expected_y", [(80, 140), (None, None), (0, 160)], ids=["visible", "missing", "hidden"])
def test_missing_width_does_not_renumber_the_next_field(width, expected_y):
    rows = [dict(role="AXTextField", title="City", x=10, y=20 * i, w=80, h=16) for i in range(1, 9)]
    if width is None:
        del rows[6]["w"]
    else:
        rows[6]["w"] = width
    for controls in (rows, rows[::-1]):
        match = match_ax("seventh field named City", controls)
        assert (match[0]["y"] if match else None) == expected_y


@pytest.mark.parametrize("missing", ["x", "y", "w", "h"])
@pytest.mark.parametrize("present", [False, True], ids=["missing", "null"])
def test_an_incomplete_row_never_shifts_the_ordinal_or_reuses_a_saved_point(missing, present):
    async def run():
        controls = [button(y=y) for y in (20, 60, 100)]
        agent = make_agent(controls)
        assert (await agent.tool_find("second Save button"))["found"]
        if present:
            controls[1][missing] = None
        else:
            del controls[1][missing]
        assert match_ax("second Save button", controls) is None
        for line in ('click @"second Save button"', "click @t1", "click 50 70"):
            assert (await agent.tool_act(line))["clarify"]
        assert not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_a_single_named_control_without_a_box_cannot_supply_a_point():
    async def run():
        agent = make_agent([dict(role="AXButton", title="Save", y=10)])
        assert (await agent.tool_find("Save button"))["clarify"]
        assert not agent.refs
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_a_nearby_newer_reference_cannot_authorize_a_tied_point():
    async def run():
        controls = [button(), dict(button("Close", y=35), h=10)]
        agent = make_agent(controls)
        await agent.tool_find("Save button")
        await agent.tool_find("Close button")
        controls.append(button(y=80))
        reply = await agent.tool_act("click 50 30")
        assert reply["clarify"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("replacement", [[], [button(y=90)], [button("Save As")]])
def test_missing_moved_or_renamed_ax_references_need_a_new_find(replacement):
    async def run():
        controls = [button()]
        agent = make_agent(controls)
        await agent.tool_find("Save button")
        controls[:] = replacement
        reply = await agent.tool_act("click @t1")
        assert not reply["ok"] and "stale" in reply["error"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_raw_points_between_two_saved_controls_need_a_reference():
    async def run():
        agent = make_agent([button(), button("Close", y=40)])
        await agent.tool_find("Save button")
        await agent.tool_find("Close button")
        reply = await agent.tool_act("click 50 40")
        assert not reply["ok"] and "raw coordinates" in reply["error"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("via", ["ax+choice", "grounder:fake"])
def test_a_fallback_reference_cannot_override_a_new_ax_tie(via):
    async def run():
        controls = [button("Close")]
        agent = make_agent(controls)
        if via == "grounder:fake":
            agent.decider.answers["target"] = "none of these"
        found = await agent.tool_find("Save button")
        assert found["via"] == via
        controls[:] = [button(), button(y=80)]
        reply = await agent.tool_act("click @t1")
        assert not reply["ok"] and reply["clarify"]
        assert len(agent.decider.calls) == 1
        assert agent.resolver.grounder.locate.await_count == int(via == "grounder:fake")
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("role", "query"), [("AXButton", "Save button"), ("button", "Save"), ("button", "Save button")]
)
def test_a_disabled_requested_name_does_not_redirect_to_a_different_control(role, query):
    async def run():
        exact = dict(button(), role=role, enabled=False)
        other = dict(button("Save As", y=80), role=role)
        for controls in ([other, exact], [exact, other], [exact]):
            agent = make_agent(controls)
            assert match_ax(query, controls) is None
            assert not (await agent.tool_find(query))["found"]
            assert not (await agent.tool_act(f'click @"{query}"'))["ok"]
            assert not agent.decider.calls and not agent.refs
            agent.resolver.grounder.locate.assert_not_awaited()
            agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("field", ["label", "placeholder"])
@pytest.mark.parametrize(("name", "short"), [("Sign In", "Sign"), ("Log In", "Log"), ("Export List", "Export")])
def test_visible_words_in_another_field_can_distinguish_controls(field, name, short):
    wanted = dict(button("↪"), **{field: name})
    distractor = button(short, y=80)
    for controls in ([wanted, distractor], [distractor, wanted]):
        assert match_ax(name + " button", controls)[0] is wanted
        assert match_ax(short + " button", controls)[0] is distractor
        assert match_ax(name + " button", [wanted, button(name, y=80)]) is None


def test_ordinal_after_clarification_counts_distinct_positions():
    async def run():
        controls = [button(id="one"), button(id="proxy"), button(y=80, id="two"), button("Save As", y=2)]
        agent = make_agent(controls)
        assert (await agent.tool_find("Save button"))["clarify"]
        assert (await agent.tool_act('click @"second Save button"'))["ok"]
        agent.s.live_act.assert_awaited_once_with(["click 50 90"])

    asyncio.run(run())


def test_raw_near_a_reference_must_stay_inside_its_current_box():
    async def run():
        controls = [button("Close", y=30)]
        agent = make_agent(controls)
        await agent.tool_find("Close button")
        controls[:] = [dict(button("Close", y=35), h=10), dict(button(y=49), h=10), button(y=90)]
        assert (await agent.tool_act('click @"Save button"'))["clarify"]
        for line in ("click 50 54", "click 50 45", "click 50 34"):
            assert not (await agent.tool_act(line))["ok"]
        agent.s.live_act.assert_not_awaited()
        assert (await agent.tool_act("click 51 44"))["ok"]
        agent.s.live_act.assert_awaited_once_with(["click 51 44"])

    asyncio.run(run())


def test_choice_rechecks_the_selected_control_when_the_request_is_a_synonym():
    async def run():
        controls = [button("Next")]
        agent = make_agent(controls)
        assert (await agent.tool_find("Continue"))["via"] == "ax+choice"
        assert (await agent.tool_act("click @t1"))["ok"]
        agent.s.live_act.assert_awaited_once_with(["click 50 30"])
        agent.s.live_act.reset_mock()
        for changed in ([], [button("Cancel")], [button("Next", enabled=False)], [button("Next", y=90)]):
            controls[:] = changed
            assert not (await agent.tool_act("click @t1"))["ok"]
        controls[:] = [button("Next"), button("Next", y=90)]
        assert (await agent.tool_act("click @t1"))["clarify"]
        assert (await agent.tool_act("click 51 31"))["clarify"]
        assert len(agent.decider.calls) == 1
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("change", [{"id": "another"}, {"layer": "dialog"}, {"enabled": False}])
def test_same_center_does_not_make_a_changed_ax_reference_current(change):
    async def run():
        controls = [button(id="original")]
        agent = make_agent(controls)
        await agent.tool_find("Save button")
        controls[0].update(change)
        assert not (await agent.tool_act("click @t1"))["ok"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_drag_cannot_use_an_origin_that_became_ambiguous():
    async def run():
        initial = [button("Archive"), button("Destination", x=160)]
        changed = [*initial, button("Archive", y=80)]
        agent = make_agent(initial)
        agent.resolver.ax_query.side_effect = [initial, changed, changed, changed]
        reply = await agent.tool_act('drag @"Archive button" @"Destination button"')
        assert not reply["ok"] and reply["clarify"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_two_proxies_for_one_position_cannot_supply_an_ordinal():
    async def run():
        agent = make_agent([button(id="one"), button(id="proxy")])
        reply = await agent.tool_act('click @"second Save button"')
        assert not reply["ok"] and not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


def test_inline_click_uses_just_one_fresh_query():
    async def run():
        agent = make_agent([button()])
        assert (await agent.tool_act('click @"Save button"'))["ok"]
        assert agent.resolver.ax_query.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("icon_first", [True, False])
def test_saved_choice_recognizes_duplicate_names_across_ax_fields(icon_first):
    async def run():
        icon, plain = button("↪", label="Next"), button("Next", y=80)
        controls = [icon if icon_first else plain]
        agent = make_agent(controls)
        assert (await agent.tool_find("Continue"))["via"] == "ax+choice"
        controls.append(plain if icon_first else icon)
        assert (await agent.tool_act("click @t1"))["clarify"]
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("phrase", ["{}.", "{}!", "the “{}” button"])
def test_punctuation_cannot_redirect_a_disabled_name_or_shorten_an_icon_label(phrase):
    async def run():
        agent = make_agent([button(enabled=False), button("Save As", y=80)])
        query = phrase.format("Save")
        assert not (await agent.tool_find(query))["found"]
        assert not (await agent.tool_act(f'click @"{query}"'))["ok"]
        assert not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

        icon = button("↪", label="Sign In")
        query = phrase.format("Sign In")
        assert match_ax(query, [button("Sign", y=80), icon])[0] is icon
        assert match_ax(query, [button("Sign In", y=80), icon]) is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "other"),
    [("C++", "C"), ("C#", "C"), ("A/B", "A B"), ("v1.2", "v1.20"), ("Notes", "Note"), ("Save!", "Save")],
)
def test_literal_control_names_survive_sentence_punctuation(name, other):
    wanted, distractor = button(name, y=80), button(other)
    for query in (name, f"{name}.", f"the “{name}” button"):
        assert match_ax(query, [distractor, wanted])[0] is wanted


@pytest.mark.parametrize(
    ("query", "visible"),
    [
        ("Reply button", "Reply All"),
        ("the “Sign In” button", "Sign Out"),
        ("button named Save", "Save As…"),
        ("Printer button", "Print"),
        ("Notes button", "Note"),
        ("Export PDF button", "Export CSV"),
        ("Send Later button", "Send"),
        ("C++ button", "C#"),
        ("Reply All button", "All"),
        ("Delete account button", "Account"),
        ("the Close button", "Close All (Ctrl + W)"),
        ("button called Sign In", "Sign Out"),
    ],
)
def test_one_conflicting_button_name_stops_find_and_act_without_a_fallback(query, visible):
    async def run():
        controls = [button(visible)]
        agent = make_agent(controls)
        assert match_ax(query, controls) is None
        found = await agent.tool_find(query)
        assert found["clarify"] and not found["found"] and "ref" not in found
        action = await agent.tool_act([f'click @"{query}"', "press enter"])
        assert not action["ok"] and action["clarify"] and action["done"] == []
        assert not agent.decider.calls and not agent.refs
        agent.resolver.grounder.locate.assert_not_awaited()
        agent.s.emit.assert_not_awaited()
        agent.s.live_act.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("query", "candidate"),
    [
        ("Reply", button("Reply All")),
        ("Reply button", button("REPLY…")),
        ("the 「Search」 button", button("Search...")),
        ("Sign In button", button("↪", label="Sign In")),
        ("Save button", button("Save ⌘S")),
        ("Save button", button("Save (Ctrl+S)")),
        ("Print button", button("Print\tCtrl+P")),
        ("Save button", button("Save (Ctrl + S)")),
        ("Save button", button("Save  (Control+S)")),
        ("Close button", button("Close (Esc)")),
        ("Find button", button("🔎 Find")),
        ("Pref button", button("Preferences")),
        ("the Pref button", button("Preferences")),
        ("the blue Save button", button("Save")),
        ("the top orange Print Preview button", button("Print Preview")),
        ("left toolbar Save button", button("Save")),
        ("search button", button("", id="search-button")),
        ("toolbar-download button", button("Download", id="toolbar-download")),
        ("button", button("Reply All")),
        ("first Reply button", button("Reply All")),
        ("search field", dict(button("Search messages"), role="AXTextField")),
    ],
)
def test_valid_button_names_and_ordinary_descriptions_still_resolve(query, candidate):
    assert match_ax(query, [candidate])[0] is candidate


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("请点击保存按钮", "保存"),
        ("请点击蓝色的保存按钮", "保存"),
        ("请点击蓝色的保存", "保存"),
        ("帮我点一下那个保存按钮", "保存"),
        ("麻烦你点击红色保存按钮", "保存"),
        ("点击一下保存按钮", "保存"),
        ("点击左上角的保存按钮", "保存"),
        ("点击最左边的保存按钮", "保存"),
        ("点一下右侧的保存按钮", "保存"),
        ("点击“保存”按钮", "保存"),
        ("请点击蓝色的保存按钮。", "保存"),
        ("please click the blue Save button", "Save"),
    ],
)
def test_polite_and_presentation_words_qualifying_a_button_name_still_resolve(query, title):
    wanted = button(title)
    assert match_ax(query, [wanted])[0] is wanted


@pytest.mark.parametrize(
    ("query", "visible"),
    [
        ("请点击确认按钮", "确认并发送"),
        ("点击删除账号按钮", "账号"),
        ("点击蓝色的删除账号按钮", "账号"),
        ("点击红色的取消删除按钮", "删除"),
        ("确认删除按钮", "删除"),
        ("点击发送邮件按钮", "邮件"),
        ("请点击发送按钮", "发送草稿"),
        ("点击红色保存按钮", "另存为"),
        ("请点击删除按钮", "删除并关闭"),
    ],
)
def test_action_words_before_a_chinese_button_name_still_name_a_different_button(query, visible):
    assert match_ax(query, [button(visible)]) is None


def test_a_chinese_qualified_button_request_resolves_through_ax_without_asking():
    async def run():
        agent = make_agent([button("保存")])
        found = await agent.tool_find("请点击蓝色的保存按钮")
        assert found["found"] and found["via"] == "ax"
        action = await agent.tool_act(['click @"请点击蓝色的保存按钮"'])
        assert action["ok"] and agent.s.live_act.await_count == 1
        assert not agent.decider.calls
        agent.resolver.grounder.locate.assert_not_awaited()

    asyncio.run(run())


def test_a_real_miss_retries_and_uses_the_button_that_appears(monkeypatch):
    monkeypatch.setattr("freefall.live.resolve.AX_POLL_S", 0)

    async def run():
        agent = make_agent([])
        agent.resolver.ax_query.side_effect = [[button("Cancel")], [button("Reply All"), button("Reply", y=80)]]
        assert (await agent.tool_act('click @"Reply button"'))["ok"]
        assert agent.resolver.ax_query.await_count == 2 and not agent.decider.calls
        agent.s.live_act.assert_awaited_once_with(["click 50 90"])

    asyncio.run(run())


def test_an_id_or_value_matching_the_request_cannot_hide_a_conflicting_visible_label():
    for field in ("id", "value"):
        misleading = button("Reply All", **{field: "reply"})
        assert match_ax("Reply button", [misleading]) is None
        assert match_ax("Delete account button", [button("Account", **{field: "delete-account"})]) is None


def test_grounded_point_cannot_mask_a_new_conflicting_ax_button():
    async def run():
        agent = make_agent([])
        agent.decider.answers["target"] = "none of these"
        # The first search has no AX answer. The saved point later acquires
        # a conflicting name at the very same coordinates.
        agent.resolver.ax_query = AsyncMock(return_value=None)
        found = await agent.tool_find("Reply button")
        assert found["via"] == "grounder:fake"
        agent.resolver.ax_query = AsyncMock(return_value=[button("Reply All")])
        for command in ("click @t1", "click 50 30"):
            result = await agent.tool_act(command)
            assert not result["ok"] and result["clarify"]
        agent.s.live_act.assert_not_awaited()
        assert agent.resolver.grounder.locate.await_count == 1

    asyncio.run(run())
