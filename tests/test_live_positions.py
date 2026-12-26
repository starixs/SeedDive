"""Live control names, row positions and accessibility aliases. No real windows."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.live import Resolver, match_ax
from freefall.live.resolve import Ambiguous


def row(index, role="AXLink", name="Download", **data):
    return dict(role=role, title=name, x=10, y=index * 20, w=80, h=12, **data)


def ordinal(number):
    suffix = "th" if 11 <= number % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


@pytest.mark.parametrize("number, word", [(7, "seventh"), (8, "eighth"), (9, "ninth"), (10, "tenth")])
def test_numbered_positions_match_spoken_positions(number, word):
    rows = [row(i, name=f"Result {i}") for i in range(1, 11)]
    assert match_ax(f"{number}th result", rows[::-1])[0] is rows[number - 1]
    assert match_ax(f"{word} result", rows) == match_ax(f"{number}th result", rows)
    assert match_ax(f"{number}th result", rows[: number - 1]) is None


@pytest.mark.parametrize("number", [11, 12, 13, 20, 21, 22, 23, 101])
def test_numbered_positions_past_ten_match_english_ordinals(number):
    rows = [row(i, name=f"Result {i}") for i in range(1, number + 1)]
    assert match_ax(f"{ordinal(number)} result", rows[::-1])[0] is rows[number - 1]
    assert match_ax(f"the {ordinal(number)} result", rows)[0] is rows[number - 1]
    assert match_ax(f"{ordinal(number)} result", rows[: number - 1]) is None


@pytest.mark.parametrize(
    "number, word",
    [
        (11, "eleventh"),
        (12, "twelfth"),
        (13, "thirteenth"),
        (19, "nineteenth"),
        (20, "twentieth"),
        (30, "thirtieth"),
        (100, "hundredth"),
    ],
)
def test_spoken_ordinals_past_ten_match_numeric_positions(number, word):
    rows = [row(i, name=f"Result {i}") for i in range(1, number + 1)]
    assert match_ax(f"{word} result", rows)[0] is rows[number - 1]
    assert match_ax(f"{word} result", rows) == match_ax(f"{ordinal(number)} result", rows)


def test_a_malformed_numeric_ordinal_suffix_is_not_a_position():
    rows = [row(i, name="Result") for i in range(15)]
    assert match_ax("12st result", rows) is None


@pytest.mark.parametrize(
    "number, phrase",
    [(21, "twenty-first"), (22, "twenty second"), (42, "forty-second"), (99, "ninety-ninth")],
)
def test_spoken_compound_ordinals_match_numeric_positions(number, phrase):
    rows = [row(i, name=f"Result {i}") for i in range(1, number + 1)]
    assert match_ax(f"{phrase} result", rows)[0] is rows[number - 1]
    assert match_ax(f"{phrase} result", rows) == match_ax(f"{ordinal(number)} result", rows)
    assert match_ax(f"{phrase} result", rows[: number - 1]) is None


@pytest.mark.parametrize("target", ["Twenty-first Avenue", "the twenty-first Avenue link"])
def test_missing_spoken_numbered_name_does_not_become_a_position(target):
    rows = [row(i, name=f"{ordinal(number)} Avenue") for i, number in enumerate(range(10, 23))]
    assert match_ax(target, rows) is None
    rows[2]["title"] = "Twenty-First   Avenue"
    assert match_ax(target, rows[::-1])[0] is rows[2]


@pytest.mark.parametrize("target", ["25th Avenue", "the 25th Avenue link", "25th Avenue link, please!"])
def test_missing_numbered_name_past_ten_does_not_become_a_position(target):
    rows = [row(i, name=f"{ordinal(number)} Avenue") for i, number in enumerate(range(10, 23))]
    assert match_ax(target, rows) is None
    rows[2]["title"] = "25TH   Avenue"
    assert match_ax(target, rows[::-1])[0] is rows[2]
    assert match_ax("11th link", rows)[0] is rows[10]


def test_a_spoken_ordinal_inside_a_visible_name_stays_literal():
    wanted = row(0, "AXButton", "Twelfth Night")
    other = row(1, "AXButton", "Night")
    assert match_ax("Twelfth Night", [other, wanted])[0] is wanted
    assert match_ax("Twelfth Night", [other]) is None


@pytest.mark.parametrize("query", ["11th result", "eleventh result"])
def test_an_ordinal_does_not_cross_into_a_different_action_label(query):
    rows = [row(i, "AXButton", "View result") for i in range(10)]
    rows.append(row(10, "AXButton", "Remove result"))
    for controls in (rows, rows[::-1]):
        assert match_ax(query, controls) is None
        assert match_ax("10th result", controls)[0] is rows[9]
        assert match_ax("tenth result", controls)[0] is rows[9]


@pytest.mark.parametrize("query", ["11th result", "eleventh result"])
def test_action_series_compares_titles_before_descriptions(query):
    rows = [row(i, "AXButton", "View result", label=f"Search result {i + 1}") for i in range(10)]
    rows.append(row(10, "AXButton", "Remove result", label="Search result 11"))
    for controls in (rows, rows[::-1]):
        assert match_ax(query, controls) is None
        assert match_ax("10th result", controls)[0] is rows[9]
    same = [row(i, "AXButton", "View result", label=f"Search result {i + 1}") for i in range(11)]
    assert match_ax(query, same[::-1])[0] is same[10]


def test_action_series_falls_back_to_other_names_without_titles():
    rows = [dict(role="AXButton", label="View result", x=10, y=i * 20, w=80, h=12) for i in range(10)]
    rows.append(dict(role="AXButton", label="Remove result", x=10, y=200, w=80, h=12))
    for controls in (rows, rows[::-1]):
        assert match_ax("11th result", controls) is None
        assert match_ax("10th result", controls)[0] is rows[9]


@pytest.mark.parametrize("query", ["21st result", "twenty-first result", "twenty first result"])
def test_spoken_compound_ordinals_use_the_numbered_result_check(query):
    rows = [row(i, "AXLink", f"Result {i}") for i in range(1, 21)]
    rows.append(row(21, "AXLink", "Remove result"))
    for controls in (rows, rows[::-1]):
        assert match_ax(query, controls) is None
    numbered = [row(i, "AXLink", f"Result {i}") for i in range(1, 22)]
    assert match_ax(query, numbered)[0] is numbered[20]


@pytest.mark.parametrize("query", ["not the 11th, the 12th result", "11th or 12th result"])
def test_conflicting_ordinals_decline_to_pick_a_row(query):
    rows = [row(i, "AXLink", f"Result {i}") for i in range(1, 41)]
    for controls in (rows, rows[::-1]):
        assert match_ax(query, controls) is None
    assert match_ax("the 11th result", rows)[0] is rows[10]
    assert match_ax("the 12th result", rows)[0] is rows[11]


@pytest.mark.parametrize("request_text", ["7th link", "7th Download link", "seventh Download link"])
def test_a_proxy_cannot_take_a_position_even_with_a_different_role_spelling(request_text):
    rows = [row(i, "link" if i % 2 else "AXLink") for i in range(7)]
    duplicate = dict(rows[0], role="link")
    assert match_ax(request_text, [duplicate, *reversed(rows)])[0] is rows[6]
    incomplete = [duplicate, *rows[:6]]
    resolver = Resolver(AsyncMock(return_value=incomplete), None, lambda: None, chooser=AsyncMock())
    assert isinstance(asyncio.run(resolver.lookup(request_text, wait_s=0)), Ambiguous)
    resolver.chooser.decide.assert_not_awaited()
    assert resolver.stats["ambiguous"] == 1


@pytest.mark.parametrize("variant", ["AXTextArea", "field", "combobox"])
def test_seventh_field_includes_related_roles_without_skipping_an_incomplete_row(variant):
    fields = [row(i, "AXTextField", "City") for i in range(8)]
    fields[6]["role"] = variant
    controls = [row(-1, "button", "City"), *fields]
    target = "7th field named City"
    assert match_ax(target, controls)[0] is fields[6]
    del fields[2]["w"]
    assert match_ax(target, controls) is None


@pytest.mark.parametrize("name", ["7th Avenue", "7th 上海", "First Link"])
def test_a_number_and_role_inside_the_visible_name_are_literal(name):
    wanted = row(2, "button", name)
    other = row(1, "link", name, layer="popover")
    hidden = row(0, "button", "Cancel", id=name, value=name)
    target = f'button named "{name}" on the second page'
    assert match_ax(target, [other, hidden, wanted])[0] is wanted
    assert match_ax(target, [other, hidden]) is None


@pytest.mark.parametrize("target", ["7th Avenue", "the 7th Avenue link", "7th Avenue link, please!"])
def test_missing_numbered_name_does_not_become_a_position(target):
    rows = [row(i, name=f"{i}th Avenue") for i in range(10, 18)]
    assert match_ax(target, rows) is None
    rows[2]["title"] = "7TH   Avenue"
    assert match_ax(target, rows[::-1])[0] is rows[2]
    assert match_ax("7th link", rows)[0] is rows[6]


@pytest.mark.parametrize("target", ['7th "Open" button', "7th button named Open", "seventh button “下载”"])
def test_label_count_ignores_internal_ids_and_keeps_disabled_rows(target):
    name = "下载" if "下载" in target else "Open"
    rows = [row(i, "button", name) for i in range(8)]
    rows[3].update(title="Preview", id=name, value=name)
    assert match_ax(target, rows)[0] is rows[7]
    assert match_ax(target, rows[:-1]) is None
    assert match_ax("7th button", rows)[0] is rows[6]
    rows[7]["enabled"] = False
    assert match_ax(target, [*rows, row(8, "button", name)]) is None


def test_only_visible_download_links_count_and_plain_links_keep_their_position():
    rows = [row(i, "link") for i in range(8)]
    rows[3].update(title="Cancel", id="Download")
    assert match_ax("7th Download link", rows)[0] is rows[7]
    assert match_ax("7th link", rows)[0] is rows[6]
    assert match_ax("Download link", rows) is None


@pytest.mark.parametrize("target", ["第七个链接", "第7个链接", "第七个下载链接"])
def test_chinese_positions_still_use_the_local_parser(target):
    rows = [row(i, name="下载") for i in range(8)]
    assert match_ax(target, rows[::-1])[0] is rows[6]


@pytest.mark.parametrize(
    "target, position, label",
    [
        ("倒数第一个按钮", 7, "下载"),
        ("倒数第二个按钮", 6, "下载"),
        ("倒数第3个按钮", 5, "下载"),
        ("倒数第八个按钮", 0, "下载"),
        ("倒数第二个保存按钮", 6, "保存"),
    ],
)
def test_chinese_countdown_positions_read_from_the_end(target, position, label):
    rows = [row(i, "AXButton", label) for i in range(8)]
    assert match_ax(target, rows)[0] is rows[position]
    assert match_ax(target, rows[::-1])[0] is rows[position]


def test_chinese_countdown_skips_other_roles_and_rejects_missing_positions():
    rows = [row(i, "AXButton", "下载") for i in range(8)]
    link = row(0, "AXLink", "下载")
    assert match_ax("倒数第二个按钮", [link, *rows])[0] is rows[6]
    assert match_ax("倒数第二个链接", rows) is None
    assert match_ax("倒数第二个按钮", rows[:1]) is None
    assert match_ax("倒数第九个按钮", rows) is None
    assert match_ax("倒数第0个按钮", rows) is None
    assert match_ax("倒数第一百个按钮", rows) is None


def test_chinese_countdown_position_keeps_the_alias_guard():
    rows = [row(i) for i in range(1, 9)]
    # The proxy shares the center of the seventh link (second from last).
    proxy = dict(rows[6], y=106, h=80)
    for controls in (rows + [proxy], [proxy, *reversed(rows)]):
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert isinstance(asyncio.run(resolver.lookup("倒数第二个链接", wait_s=0)), Ambiguous)


def test_overlapping_aliases_cannot_change_the_position_by_input_order():
    rows = [row(i) for i in range(1, 9)]
    # A larger rectangle shares row seven's center but sorts before row six.
    proxy = dict(rows[6], role="link", y=106, h=80)
    for controls in [rows + [proxy], [proxy, *reversed(rows)]]:
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert isinstance(asyncio.run(resolver.lookup("seventh link", wait_s=0)), Ambiguous)


@pytest.mark.parametrize("target", ["第七个下载按钮", "7th 下载按钮", "7th 下载 button"])
def test_a_link_before_the_buttons_does_not_count_as_a_button(target):
    rows = [row(i, "AXButton", "下载") for i in range(1, 9)]
    assert match_ax(target, [row(0, "AXLink", "下载"), *rows])[0] is rows[6]


@pytest.mark.parametrize(
    "target, expected",
    [
        ("第二个按钮", 3),
        ("点击第二个下载按钮", 3),
        ("第2个下载按钮", 3),
        ("倒数第二个下载按钮", 1),
        ("倒数第2个按钮", 1),
        ("第二个下载链接", 2),
    ],
)
def test_chinese_position_counts_only_the_requested_role_even_when_it_is_outnumbered(target, expected):
    roles = ["AXLink", "AXButton", "AXLink", "AXButton", "AXLink"]
    rows = [row(i, role, "下载") for i, role in enumerate(roles)]
    for controls in (rows, rows[::-1]):
        assert match_ax(target, controls)[0] is rows[expected]


def test_chinese_position_keeps_role_aliases_and_disabled_rows_during_recheck():
    controls = [row(i, role, "下载") for i, role in enumerate(["button", "AXLink", "AXButton", "AXButton"])]
    target = "第二个下载按钮"
    resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None, chooser=AsyncMock())

    async def run():
        saved = await resolver.find(target, wait_s=0)
        assert saved is not None and saved.y == controls[2]["y"] + controls[2]["h"] // 2
        assert await resolver.recheck(target, saved, candidates=controls[::-1]) is saved
        controls[2]["enabled"] = False
        assert await resolver.find(target, wait_s=0) is None
        assert await resolver.recheck(target, saved, candidates=controls) is None
        resolver.chooser.decide.assert_not_awaited()

    asyncio.run(run())


def test_ordinal_in_an_english_button_name_keeps_the_requested_role():
    link = row(0, "AXLink", "7th Avenue")
    button = row(1, "AXButton", "7th Avenue")
    assert match_ax("button named 7th Avenue", [link]) is None
    assert match_ax("button named 7th Avenue", [link, button])[0] is button


@pytest.mark.parametrize("target", ["第二个下载按钮", "第2个下载按钮", "倒数第二个下载按键"])
def test_count_visible_action_names_before_selecting_a_chinese_position(target):
    rows = [row(i, "AXButton", name) for i, name in enumerate(["取消下载", "下载", "下载", "下载", "删除下载"])]
    assert match_ax(target, rows[::-1])[0] is rows[2]


@pytest.mark.parametrize("other", ["取消下载", "下载记录", "删除下载"])
def test_a_missing_numbered_button_does_not_fall_back_to_a_link_or_different_action(other):
    rows = [row(0, "AXLink", "下载"), row(1, "AXLink", "下载", enabled=False)]
    chooser, grounder = AsyncMock(), AsyncMock()
    grounder.locate.return_value = (50, 6)
    for controls in (rows, rows + [row(2, "AXButton", other), row(3, "AXButton", other)]):
        resolver = Resolver(AsyncMock(return_value=controls), grounder, lambda: object(), chooser=chooser)
        assert asyncio.run(resolver.find("第二个下载按钮", wait_s=0)) is None
    chooser.decide.assert_not_awaited()
    grounder.locate.assert_not_awaited()


def test_a_chinese_button_position_can_wait_for_the_next_ax_reply():
    links = [row(i, "AXLink", "下载") for i in range(3)]
    buttons = [row(i, "AXButton", "下载") for i in (3, 4)]
    query = AsyncMock(side_effect=[links + buttons[:1], links + buttons])
    resolver = Resolver(query, None, lambda: None, chooser=AsyncMock())
    resolver._wait_for_retry = AsyncMock()
    found = asyncio.run(resolver.find("第二个下载按钮"))
    assert found is not None and found.role == "AXButton" and found.y == 86
    assert query.await_count == 2
    resolver.chooser.decide.assert_not_awaited()


def test_recheck_does_not_reuse_a_visual_point_against_a_different_control_type():
    target = "第二个下载按钮"
    grounder = AsyncMock()
    grounder.name = "fixture"
    grounder.locate.return_value = (50, 6)
    resolver = Resolver(AsyncMock(return_value=[]), grounder, lambda: object())

    async def run():
        saved = await resolver.find(target, wait_s=0)
        assert saved is not None and saved.via == "grounder:fixture"
        assert await resolver.recheck(target, saved, candidates=[]) is saved
        links = [row(i, "AXLink", "下载") for i in range(2)]
        assert await resolver.recheck(target, saved, candidates=links) is None
        grounder.locate.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("label", ["7th 上海按钮", "7th 上海"])
def test_attached_chinese_role_keeps_the_number_in_the_visible_name(label):
    rows = [row(i, "AXButton", "上海") for i in range(8)]
    rows[1]["title"] = label
    assert match_ax("7th 上海按钮", rows)[0] is rows[1]
    if label == "7th 上海":
        assert match_ax("7th 上海 按钮", rows)[0] is rows[1]


def test_conflicting_availability_across_aliases_requires_clarification():
    rows = [row(i) for i in range(8)]
    rows[6]["enabled"] = False
    proxy = dict(rows[6], role="link", enabled=True)
    for controls in [rows + [proxy], [proxy, *reversed(rows)]]:
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert isinstance(asyncio.run(resolver.lookup("seventh link", wait_s=0)), Ambiguous)


@pytest.mark.parametrize("role, suffix", [("AXLink", "链接"), ("AXTab", "标签页")])
def test_only_a_complete_label_for_the_requested_role_takes_precedence(role, suffix):
    rows = [row(i, role, "上海") for i in range(8)]
    rows[1]["title"] = "7th 上海"
    for target in (f"7th 上海{suffix}", f"7th 上海 {suffix}"):
        controls = [row(-1, "AXButton", target), *rows]
        assert match_ax(target, controls)[0] is rows[1]
        full = row(10, role, target)
        assert match_ax(target, [*controls, full])[0] is full


@pytest.mark.parametrize("target", ["7th Download link", 'seventh "Download" link', "7th link named Download"])
def test_an_extra_label_does_not_hide_the_other_matching_titles(target):
    rows = [row(i) for i in range(8)]
    rows[3]["label"] = "Download link"
    assert match_ax(target, rows)[0] is rows[6]


def test_numbered_labels_do_not_fill_in_for_a_missing_exact_name():
    rows = [row(i, "AXButton", "上海") for i in range(8)]
    rows[1]["title"], rows[2]["title"] = "8th 上海", "9th 上海"
    for target in ("7th 上海按钮", "7th 上海 按钮"):
        assert match_ax(target, rows) is None
        extra = row(8, "AXButton", "上海")
        assert match_ax(target, [extra, *rows])[0] is extra


@pytest.mark.parametrize("size", [2, 4])
def test_a_missing_position_stays_a_miss_even_if_two_roles_tie(size):
    links = [dict(role="AXLink", title="Result", x=10, y=i * 20, w=80, h=12) for i in range(size)]
    buttons = [dict(link, role="AXButton", x=140) for link in links]
    for controls in (links + buttons, buttons + links):
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert asyncio.run(resolver.lookup("seventh result", wait_s=0)) is None


def test_an_equal_number_of_links_and_buttons_does_not_imply_a_role():
    links = [row(i, name=f"Result {i}") for i in range(7)]
    buttons = [dict(c, role="AXButton", x=140) for c in links]
    for controls in (links + buttons, buttons + links):
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert isinstance(asyncio.run(resolver.lookup("7th result", wait_s=0)), Ambiguous)
    assert match_ax("7th result", buttons[:-1] + links)[0] is links[6]


def test_only_uncertain_positions_require_clarification_without_an_explicit_role():
    rows = [row(i) for i in range(1, 9)]
    proxy = dict(rows[7], y=126, h=80)
    for controls in [rows + [proxy], [proxy, *reversed(rows)]]:
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        assert isinstance(asyncio.run(resolver.lookup("7th Download", wait_s=0)), Ambiguous)
        assert match_ax("second Download", controls)[0] is rows[1]


@pytest.mark.parametrize("target", ["7th 上海按钮", "7th 上海 按钮", "7th “上海”按钮"])
def test_a_longer_chinese_label_does_not_shift_the_exact_title(target):
    rows = [row(i, "AXButton", "上海") for i in range(8)]
    rows[0]["title"] = "上海市"
    assert match_ax(target, rows)[0] is rows[7]
    assert match_ax(target, rows[:-1]) is None


def test_reordering_aliases_preserves_the_saved_role_but_a_replacement_does_not():
    rows = [row(i) for i in range(8)]
    controls = [dict(rows[6], role="link"), *rows]
    resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)

    async def check():
        target = "7th Download link"
        saved = await resolver.find(target, wait_s=0)
        assert saved and (saved.x, saved.y) == (50, 126)
        assert await resolver.recheck(target, saved, candidates=controls[::-1]) is saved
        replaced = [c for c in controls if c["y"] != 120 or c["role"] != saved.role]
        assert await resolver.recheck(target, saved, candidates=replaced) is None

    asyncio.run(check())


@pytest.mark.parametrize("query", ["第七个下载链接", "点击第七个下载链接", "第七个 Download link"])
def test_a_hidden_id_cannot_supply_an_extra_named_link_in_chinese(query):
    name = "Download" if "Download" in query else "下载"
    links = [row(i, name=name) for i in range(1, 8)]
    other = row(0, name="取消", id=name, value=name)
    assert match_ax(query, [other, *links])[0] is links[6]
    assert match_ax(query, [other, *links[:6]]) is None


@pytest.mark.parametrize(
    "target, position",
    [
        ("第十一个按钮", 11),
        ("第十二个按钮", 12),
        ("第二十个按钮", 20),
        ("第二十一个按钮", 21),
        ("第11个按钮", 11),
        ("第12个按钮", 12),
        ("第20个按钮", 20),
        ("第21个按钮", 21),
        ("第一百个按钮", 100),
    ],
)
def test_chinese_positions_beyond_ten_count_the_requested_control(target, position):
    rows = [row(i, "AXButton", "下载") for i in range(position)]
    assert match_ax(target, rows[::-1])[0] is rows[position - 1]
    assert match_ax(target, rows[:-1]) is None


def test_a_numbered_label_does_not_turn_a_longer_chinese_position_into_the_first_control():
    decoy = dict(role="AXButton", title="12", x=10, y=10, w=80, h=24)
    rows = [dict(role="AXButton", title="下载", x=10, y=10 + (i + 1) * 30, w=80, h=24) for i in range(15)]
    assert match_ax("第12个下载按钮", [decoy, *rows])[0] is rows[11]


@pytest.mark.parametrize("target", ["第一百五个按钮", "第0个按钮", "第0个下载按钮"])
def test_ambiguous_or_zero_chinese_numbers_do_not_pick_an_ordinal(target):
    rows = [row(i, "AXButton", "下载") for i in range(150)]
    assert match_ax(target, rows) is None


@pytest.mark.parametrize(
    "target, position",
    [
        ("第一个结果", 0),
        ("第二个结果", 1),
        ("第三个结果", 2),
        ("最后一个结果", 3),
        ("倒数第二个结果", 2),
        ("第2个结果", 1),
        ("点击第二个结果", 1),
    ],
)
def test_chinese_result_positions_count_result_rows(target, position):
    rows = [row(i, "AXButton", "结果") for i in range(4)]
    assert match_ax(target, rows)[0] is rows[position]
    assert match_ax(target, rows[::-1])[0] is rows[position]


def test_a_result_button_is_named_by_a_plain_chinese_click_request():
    wanted = row(0, "AXButton", "结果")
    assert match_ax("点击结果", [wanted, row(1, "AXButton", "下载")])[0] is wanted


def test_chinese_result_position_skips_rows_with_another_label():
    controls = [
        row(0, "AXButton", "下载"),
        row(1, "AXButton", "结果"),
        row(2, "AXButton", "下载"),
        row(3, "AXButton", "结果"),
    ]
    assert match_ax("第二个结果", controls)[0] is controls[3]


def test_chinese_result_position_counts_only_visible_labels():
    decoy = row(0, "AXLink", "取消", id="结果", value="结果")
    results = [row(i + 1, "AXLink", "结果") for i in range(3)]
    assert match_ax("第二个结果", [decoy, *results])[0] is results[1]
    assert match_ax("第2个结果", [decoy, *results])[0] is results[1]
    assert match_ax("第二个结果", [decoy]) is None


@pytest.mark.parametrize("target", ["第三个结果", "第九十九个结果", "第二个下载链接"])
def test_missing_or_mismatched_chinese_result_targets_abstain(target):
    rows = [row(i, "AXButton", "结果") for i in range(2)]
    assert match_ax(target, rows) is None


def _control(role, name, x, y, **extra):
    return dict(role=role, title=name, x=x, y=y, w=80, h=12, **extra)


def _corners():
    return [
        _control("AXButton", "关闭", 40, 30),
        _control("AXButton", "关闭", 300, 30),
        _control("AXButton", "关闭", 40, 300),
        _control("AXButton", "关闭", 300, 300),
    ]


def _edges():
    return [
        _control("AXButton", "关闭", 40, 60),
        _control("AXButton", "关闭", 200, 30),
        _control("AXButton", "关闭", 80, 300),
        _control("AXButton", "关闭", 320, 200),
    ]


@pytest.mark.parametrize(
    "target, index",
    [
        ("点击左上角的关闭按钮", 0),
        ("右上角的关闭按钮", 1),
        ("左下角的关闭按钮", 2),
        ("右下角那个关闭按钮", 3),
        ("请帮我点左上角的关闭按钮", 0),
    ],
)
def test_chinese_spatial_qualifiers_pick_the_named_corner(target, index):
    controls = _corners()
    assert match_ax(target, controls)[0] is controls[index]


@pytest.mark.parametrize(
    "target, index",
    [("最上面的关闭按钮", 1), ("最下面的关闭按钮", 2), ("最左边的关闭按钮", 0), ("最右边的关闭按钮", 3)],
)
def test_chinese_spatial_qualifiers_pick_the_named_edge(target, index):
    controls = _edges()
    assert match_ax(target, controls)[0] is controls[index]


def test_chinese_spatial_qualifiers_keep_equal_extremes_ambiguous():
    controls = _corners()
    for target in ["最上面的关闭按钮", "最下面的关闭按钮", "最左边的关闭按钮", "最右边的关闭按钮"]:
        assert match_ax(target, controls) is None
    assert match_ax("点击关闭按钮", controls) is None
    assert match_ax("左侧的关闭按钮", controls[:2])[0] is controls[0]
    assert match_ax("左侧的关闭按钮", [controls[0], controls[2]]) is None
    # A single matching control still resolves regardless of the direction word.
    assert match_ax("最下面的关闭按钮", controls[:1])[0] is controls[0]


def test_chinese_spatial_qualifier_still_prefers_exact_visible_name():
    controls = [
        _control("AXButton", "保存草稿", 40, 30),
        _control("AXButton", "保存", 300, 30),
        _control("AXButton", "保存", 40, 300),
    ]
    assert match_ax("点击右上角的保存按钮", controls)[0] is controls[1]
    assert match_ax("最下面的保存按钮", controls)[0] is controls[2]
    assert match_ax("左上角的保存草稿按钮", controls)[0] is controls[0]


def test_chinese_spatial_qualifier_does_not_override_ordinal_or_conflict_guards():
    controls = [row(i, "AXButton", f"第{i + 1}项") for i in range(3)]
    assert match_ax("点击左上角的第二项按钮", controls)[0] is controls[1]
    saves = [
        _control("AXButton", "保存", 40, 30),
        _control("AXButton", "保存", 40, 300),
        _control("AXButton", "保存", 40, 300, enabled=False),
    ]
    assert match_ax("最上面的保存按钮", saves)[0] is saves[0]
    # A disabled extreme control is skipped, matching ordinary point selection.
    assert match_ax("最下面的保存按钮", saves)[0] is saves[1]
    # Equal extrema on distinct centers stay ambiguous rather than guessing.
    assert (
        match_ax(
            "最下面的保存按钮",
            saves[:1] + [_control("AXButton", "保存", 40, 300), _control("AXButton", "保存", 200, 300)],
        )
        is None
    )


def test_chinese_spatial_qualifier_requires_the_exact_visible_name():
    # "下载" must not select either "取消下载" link: on main this is a miss,
    # and a spatial retry must not turn it into the opposite action.
    links = [
        _control("AXLink", "取消下载", 40, 30),
        _control("AXLink", "取消下载", 400, 30),
    ]
    assert match_ax("最右边的下载链接", links) is None
    assert match_ax("最右边的下载链接", links[::-1]) is None
    assert match_ax("最右边的下载链接", links[:1]) is None
    resolver = Resolver(AsyncMock(return_value=links), None, lambda: None)
    assert asyncio.run(resolver.lookup("最右边的下载链接", wait_s=0)) is None


def test_chinese_spatial_qualifier_narrows_the_spoken_role_before_ranking():
    button = _control("AXButton", "下载", 40, 30)
    link = _control("AXLink", "下载", 400, 30)
    for controls in ([button, link], [link, button]):
        assert match_ax("最右边的下载按钮", controls)[0] is button
        resolver = Resolver(AsyncMock(return_value=controls), None, lambda: None)
        found = asyncio.run(resolver.lookup("最右边的下载按钮", wait_s=0))
        assert found is not None and found.x == button["x"] + button["w"] // 2
    tab = _control("AXTab", "下载", 400, 30)
    assert match_ax("最右边的下载按钮", [button, tab])[0] is button


def test_chinese_spatial_corner_groups_controls_on_the_same_row():
    left = _control("AXButton", "关闭", 40, 30)
    right = _control("AXButton", "关闭", 400, 31)
    # One pixel of vertical jitter must not outweigh the horizontal side.
    assert match_ax("点击右上角的关闭按钮", [left, right])[0] is right
    assert match_ax("点击右上角的关闭按钮", [right, left])[0] is right
    resolver = Resolver(AsyncMock(return_value=[left, right]), None, lambda: None)
    found = asyncio.run(resolver.lookup("点击右上角的关闭按钮", wait_s=0))
    assert found is not None and found.x == right["x"] + right["w"] // 2
    # Two rightmost controls on the same row remain ambiguous.
    assert match_ax("点击右上角的关闭按钮", [left, right, _control("AXButton", "关闭", 400, 32)]) is None
