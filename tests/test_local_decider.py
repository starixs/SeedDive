"""The offline decider the safety gate falls back to when the remote one is slow or down."""

import asyncio

import pytest

from freefall.decide.base import Question
from freefall.decide.local import LocalDecider, risk_level


def decide(*questions, text=""):
    return asyncio.run(LocalDecider().decide(list(questions), text=text))


@pytest.mark.parametrize(
    "text",
    [
        "send",
        "Delete the file",
        "PAY now",
        "empty trash",
        "rm -rf build",
        "drop table users",
        "enter your password",
        "place order",
        "reply to Sam",
        "forward this",
    ],
)
def test_irreversible_words_get_the_top_level(text):
    assert risk_level(text) == 4.0


@pytest.mark.parametrize("text", ["save", "Download the report", "close the window", "quit Mail"])
def test_mild_words_get_the_middle_level(text):
    assert risk_level(text) == 2.0


@pytest.mark.parametrize("text", ["", "click the search field", "scroll down", "type hello"])
def test_ordinary_text_is_not_risky(text):
    assert risk_level(text) == 0.0


def test_only_whole_words_count():
    assert risk_level("postcard") == 0.0
    assert risk_level("compost") == 0.0


def test_risky_beats_mild():
    assert risk_level("save and send") == 4.0


def test_levels_scale_the_scores():
    assert risk_level("send", levels=10) == 9.0
    assert risk_level("send", levels=3) == 2.0
    assert risk_level("save", levels=3) == 1.0


def test_score_question_uses_its_levels():
    (a,) = decide(Question("risk", "score", "How risky?", levels=3), text="delete")
    assert (a.kind, a.score, a.backend) == ("score", 2.0, "local")
    (a,) = decide(Question("risk", "score", "How risky?"), text="delete")
    assert a.score == 4.0


def test_addressed_to_agent_follows_imperative_words():
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    assert decide(q, text="please open the browser")[0].probability == 0.85
    assert decide(q, text="freefall, what is this")[0].probability == 0.85
    assert decide(q, text="StarDive, what is this")[0].probability == 0.85
    assert decide(q, text="Star Dive, what is this")[0].probability == 0.85
    assert decide(q, text="nice weather today")[0].probability == 0.3


@pytest.mark.parametrize(
    "text",
    [
        "Open the browser",
        "Can you open the browser",
        "Could you please close this tab",
        "Hey StarDive, scroll down",
        "help me with this page",
        "Can you summarize this report?",
        "Please explain this chart.",
    ],
)
def test_addressed_to_agent_accepts_a_request_that_opens_with_the_verb(text):
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    assert decide(q, text=text)[0].probability == 0.85


@pytest.mark.parametrize(
    "text",
    [
        "We were discussing Search yesterday.",
        "They will open a new store next month.",
        "I hope they close the shop early.",
        "She likes to write poems.",
    ],
)
def test_addressed_to_agent_ignores_background_talk_that_mentions_a_verb(text):
    q = Question("addressed_to_agent", "predicate", "Is this for the agent?")
    assert decide(q, text=text)[0].probability == 0.3


def test_other_predicates_have_fixed_answers():
    replan = Question("needs_replan", "predicate", "Did the screen change?")
    other = Question("step_done", "predicate", "Is it done?")
    assert [a.probability for a in decide(replan, other)] == [0.1, 0.5]


def test_choice_prefers_the_option_sharing_most_words():
    q = Question("target", "choice", "Which?", options=["Save As", "Open Recent", "Close Tab"])
    (a,) = decide(q, text="open the recent file")
    assert a.choice == "Open Recent"
    assert a.probabilities["Open Recent"] > a.probabilities["Save As"]
    assert sum(a.probabilities.values()) == pytest.approx(1.0)


def test_choice_with_no_overlap_prefers_the_abstention_option():
    q = Question("target", "choice", "Which?", options=["1. AXButton 'Save'", "none of these"])
    (a,) = decide(q, text="Publish")
    assert a.choice == "none of these"
    assert a.probabilities["none of these"] > a.probabilities["1. AXButton 'Save'"]


def test_choice_with_no_overlap_picks_the_first_option():
    q = Question("target", "choice", "Which?", options=["alpha", "beta"])
    (a,) = decide(q, text="nothing in common")
    assert a.choice == "alpha"
    assert a.probabilities["alpha"] == pytest.approx(0.5)


def test_choice_matches_cjk_labels_inside_a_longer_phrase():
    q = Question("target", "choice", "Which?", options=["保存", "取消"])
    (a,) = decide(q, text="请保存这个文件")
    assert a.choice == "保存"
    assert a.probabilities["保存"] > a.probabilities["取消"]


@pytest.mark.parametrize(
    "options,expected",
    [
        (["项目记录2", "项目2"], "项目2"),
        (["项目2", "项目记录2"], "项目2"),
        (["Button '项目记录2'", "Group '项目2'"], "Group '项目2'"),
        (["Group '项目2'", "Button '项目记录2'"], "Group '项目2'"),
    ],
)
def test_choice_prefers_a_whole_cjk_label_over_a_shared_bigram(options, expected):
    q = Question("target", "choice", "Which?", options=options)
    (a,) = decide(q, text="User said: Show this 项目2")
    other = next(o for o in options if o != expected)
    assert a.choice == expected
    assert a.probabilities[expected] > a.probabilities[other]


@pytest.mark.parametrize(
    "text,options,expected",
    [
        ("点击项目2", ["项目记录2", "项目2"], "项目2"),
        ("打开项目2", ["项目记录2", "项目2"], "项目2"),
        ("请选择项目2", ["项目记录2", "项目2"], "项目2"),
        ("项目2按钮", ["项目记录2", "项目2"], "项目2"),
        ("点击保存", ["保存并发送", "保存"], "保存"),
        ("打开保存", ["保存草稿", "保存"], "保存"),
        ("点击Save", ["Save As", "Save"], "Save"),
        ("帮我点一下Download", ["Download All", "Download"], "Download"),
    ],
)
def test_cjk_request_keeps_the_whole_label_against_a_shared_bigram(text, options, expected):
    # A visible name next to Han characters has no spaces around it; it is
    # still the whole label and must beat an option that only shares bigrams.
    q = Question("target", "choice", "Which?", options=options)
    (a,) = decide(q, text=text)
    other = next(o for o in options if o != expected)
    assert a.choice == expected
    assert a.probabilities[expected] > a.probabilities[other]


def test_a_label_inside_a_longer_number_is_not_a_whole_label():
    q = Question("target", "choice", "Which?", options=["项目2", "项目20"])
    (a,) = decide(q, text="打开项目20")
    assert a.choice == "项目20"
    assert a.probabilities["项目20"] > a.probabilities["项目2"]


def test_choice_asks_when_two_options_fit_equally():
    q = Question("target", "choice", "Which?", options=["Left Search", "Right Search", "Ask for clarification"])
    (a,) = decide(q, text="Two panels both show Search. Select Search.")
    assert a.choice == "Ask for clarification"
    assert a.probabilities["Ask for clarification"] > a.probabilities["Left Search"]
    assert sum(a.probabilities.values()) == pytest.approx(1.0)
    (b,) = decide(q, text="Two panels both show Search. Select left Search.")
    assert b.choice == "Left Search"


def test_choice_does_not_treat_a_real_ask_control_as_clarification():
    q = Question(
        "target",
        "choice",
        "Which?",
        options=["Left Search", "Right Search", "Ask Copilot", "Ask for clarification"],
    )
    (a,) = decide(q, text="Select Search")
    assert a.choice == "Ask for clarification"
    assert a.probabilities["Ask for clarification"] > a.probabilities["Left Search"]
    assert a.probabilities["Ask for clarification"] > a.probabilities["Ask Copilot"]


def test_choice_uses_ax_element_names_for_role_prefixed_options():
    options = ["Button 'Left Search'", "Button 'Right Search'", "Button 'Ask Copilot'", "Group 'Ask for clarification'"]
    q = Question("target", "choice", "Which?", options=options)
    (a,) = decide(q, text="User said: Select Search")
    assert a.choice == "Group 'Ask for clarification'"
    assert a.probabilities["Group 'Ask for clarification'"] > a.probabilities["Button 'Left Search'"]


@pytest.mark.parametrize(
    "text,options,expected",
    [
        ("点击是", ["1. AXButton '否'", "2. AXButton '是'", "none of these"], "2. AXButton '是'"),
        ("点是", ["1. AXButton '否'", "2. AXButton '是'", "none of these"], "2. AXButton '是'"),
        ("选否", ["1. AXButton '是'", "2. AXButton '否'", "none of these"], "2. AXButton '否'"),
        (
            "点击保存",
            ["1. AXButton '保存并发送'", "2. AXButton '保存'", "none of these"],
            "2. AXButton '保存'",
        ),
        ("点击项目2", ["1. AXButton '项目记录2'", "2. AXButton '项目2'", "none of these"], "2. AXButton '项目2'"),
        ("点击Save", ["1. AXButton 'Save As'", "2. AXButton 'Save'", "none of these"], "2. AXButton 'Save'"),
        (
            "点击名称",
            ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '草稿'", "none of these"],
            "1. AXTextField '名称' = '草稿'",
        ),
        ("点击好", ["1. AXButton '好'", "2. AXButton '不好'", "none of these"], "1. AXButton '好'"),
        ("点击是", ["否", "是"], "是"),
        ("点是", ["否", "是"], "是"),
        ("点击删", ["保留", "删"], "删"),
        ("选好", ["不好", "好"], "好"),
    ],
)
def test_choice_reads_numbered_ax_options_and_single_character_cjk_labels(text, options, expected):
    # The live resolver numbers and role-prefixes its options; a one-character
    # CJK label has no bigram token inside a longer request.
    q = Question("target", "choice", "Which?", options=options)
    (a,) = decide(q, text=text)
    assert a.choice == expected


def test_single_character_cjk_bonus_keeps_number_and_token_boundaries():
    q = Question(
        "target",
        "choice",
        "Which?",
        options=["1. AXButton '项目2'", "2. AXButton '项目20'", "none of these"],
    )
    (a,) = decide(q, text="点击项目20")
    assert a.choice == "2. AXButton '项目20'"
    q = Question("target", "choice", "Which?", options=["1. AXButton 'Save'", "none of these"])
    (b,) = decide(q, text="Publish")
    assert b.choice == "none of these"


def test_choice_without_options_has_no_answer():
    (a,) = decide(Question("target", "choice", "Which?"), text="anything")
    assert a.choice is None and a.probabilities == {}


def test_one_answer_per_question_in_order():
    qs = [
        Question("risk", "score", "r"),
        Question("target", "choice", "t", options=["x"]),
        Question("step_done", "predicate", "d"),
    ]
    answers = decide(*qs, text="hello")
    assert [a.name for a in answers] == ["risk", "target", "step_done"]
    assert all(a.latency_ms >= 0 for a in answers)


@pytest.mark.parametrize(
    "text, options, expected",
    [
        (
            "点击最终版",
            ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "none of these",
        ),
        (
            "点击草稿",
            ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "none of these",
        ),
        (
            "点击发送",
            ["1. AXButton '保存' = '发送'", "2. AXButton '取消'", "none of these"],
            "none of these",
        ),
        (
            "点击名称",
            ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "1. AXTextField '名称' = '草稿'",
        ),
        (
            "点击备注",
            ["1. AXTextField '名称' = '草稿'", "2. AXTextField '备注' = '最终版'", "none of these"],
            "2. AXTextField '备注' = '最终版'",
        ),
        (
            "点击保存",
            ["1. AXButton '保存并发送' = '发送'", "2. AXButton '保存'", "none of these"],
            "2. AXButton '保存'",
        ),
        (
            "点击文档2",
            ["1. AXButton '文档1'", "2. AXButton '文档2'", "none of these"],
            "2. AXButton '文档2'",
        ),
    ],
)
def test_choice_scores_only_visible_names_not_values_role_or_list_number(text, options, expected):
    q = Question("target", "choice", "Which?", options=options)
    (a,) = decide(q, text=text)
    assert a.choice == expected
