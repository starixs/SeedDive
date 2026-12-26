"""Resolve a spoken target ("the search field", "the second result") to a point.

Order, cheapest first:
1. the accessibility tree from the client (zero model cost, a few ms);
2. a grounding model on the newest frame (configurable: Gemini computer use,
   any vision model through a provider spec, or a local MLX/LM Studio server
   through `openai-compatible:` / `lmstudio:`).

The live model never sends raw coordinates it is unsure of: it names the
target and this module finds it.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeGuard

from ..capture.ring import FrameRing
from ..commands import POINTER, Command, parse_line
from ..elements import ElementStore, ElementTable
from ..providers.base import Message
from ..types import Frame

TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXCheckBox",
    "AXRadioButton",
    "AXTab",
    "AXMenuItem",
}
ROLE_WORDS: dict[str, set[str]] = {
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "link": {"AXLink"},
    "checkbox": {"AXCheckBox"},
    "tab": {"AXTab", "AXRadioButton"},
    "menu": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
    # Chinese role words for zero-latency local AX resolution
    "输入框": TEXT_ROLES,
    "文本框": TEXT_ROLES,
    "输入栏": TEXT_ROLES,
    "编辑框": TEXT_ROLES,
    "下拉框": {"AXComboBox", "AXPopUpButton"},
    "按钮": BUTTON_ROLES,
    "按键": BUTTON_ROLES,
    "链接": {"AXLink"},
    "复选框": {"AXCheckBox"},
    "勾选框": {"AXCheckBox"},
    "单选框": {"AXRadioButton"},
    "标签页": {"AXTab", "AXRadioButton"},
    "标签": {"AXTab", "AXRadioButton"},
    "菜单项": {"AXMenuItem"},
    "菜单": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
}
# Chinese suffix-only role words that split off a preceding label ("搜索框" -> "搜索" + TEXT_ROLES).
_ZH_ROLE_SUFFIXES: tuple[tuple[str, set[str]], ...] = (
    ("输入框", TEXT_ROLES),
    ("文本框", TEXT_ROLES),
    ("输入栏", TEXT_ROLES),
    ("编辑框", TEXT_ROLES),
    ("下拉框", {"AXComboBox", "AXPopUpButton"}),
    ("复选框", {"AXCheckBox"}),
    ("勾选框", {"AXCheckBox"}),
    ("单选框", {"AXRadioButton"}),
    ("标签页", {"AXTab", "AXRadioButton"}),
    ("菜单项", {"AXMenuItem"}),
    ("按钮", BUTTON_ROLES),
    ("按键", BUTTON_ROLES),
    ("链接", {"AXLink"}),
    ("标签", {"AXTab", "AXRadioButton"}),
    ("菜单", {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"}),
    ("框", TEXT_ROLES),
    ("栏", TEXT_ROLES),
)
ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "7th": 7,
    "eighth": 8,
    "8th": 8,
    "ninth": 9,
    "9th": 9,
    "tenth": 10,
    "10th": 10,
    "last": -1,
    # Chinese ordinals
    "第一": 1,
    "首个": 1,
    "头一个": 1,
    "第二": 2,
    "第三": 3,
    "第四": 4,
    "第五": 5,
    "第六": 6,
    "第七": 7,
    "第八": 8,
    "第九": 9,
    "第十": 10,
    "最后": -1,
    # Spoken English ordinals past ten. Numeric forms ("11th", "21st") are
    # read by _ordinal_value for any positive number; compound words such as
    # "twenty-first" are folded and read there as well.
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "thirtieth": 30,
    "fortieth": 40,
    "fiftieth": 50,
    "sixtieth": 60,
    "seventieth": 70,
    "eightieth": 80,
    "ninetieth": 90,
    "hundredth": 100,
}
_EN_ORDINAL_RE = re.compile(r"([1-9][0-9]*)(st|nd|rd|th)")
_TENS_WORDS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_UNIT_ORDINALS = {
    word: value for word, value in ORDINALS.items() if word.isascii() and word.isalpha() and 1 <= value <= 9
}


def _ordinal_value(token: str) -> int | None:
    """Read an English ordinal: spelled ("twelfth", "twenty-first") or numeric ("12th")."""
    token = token.casefold()
    if token in ORDINALS:
        return ORDINALS[token]
    parts = re.split(r"[-\s]+", token)
    if len(parts) == 2:
        tens, unit = parts
        if tens in _TENS_WORDS and unit in _UNIT_ORDINALS:
            return _TENS_WORDS[tens] + _UNIT_ORDINALS[unit]
        return None
    match = _EN_ORDINAL_RE.fullmatch(token)
    if not match:
        return None
    number = int(match[1])
    if 11 <= number % 100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return number if match[2] == suffix else None


def _fold_ordinal_tokens(toks: list[str]) -> list[str]:
    """Join a tens word with a unit ordinal ("twenty first", "twenty-first")."""
    out: list[str] = []
    i = 0
    while i < len(toks):
        if i + 1 < len(toks) and toks[i] in _TENS_WORDS and toks[i + 1] in _UNIT_ORDINALS:
            out.append(f"{toks[i]}-{toks[i + 1]}")
            i += 2
            continue
        out.append(toks[i])
        i += 1
    return out


# Spoken ordinals are not limited to one to ten: "第十二个" is twelve and
# "第20个" is twenty, not the tenth and second controls. Read the whole
# numeral after 第 so a longer number can never be mistaken for a shorter one.
_ZH_NUMERAL_CHARS = "零〇一二两三四五六七八九十百千"
_ZH_ORDINAL_RE = re.compile(
    rf"((?:倒数)?第(?:[0-9]+|[{_ZH_NUMERAL_CHARS}]+)|首个|头一个|最后一个|最后)(?:个|条|项|行)?"
)
_ZH_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_ZH_UNITS = {"十": 10, "百": 100, "千": 1000}


def _zh_number(text: str) -> int | None:
    """Read a Chinese numeral below ten thousand; None when malformed."""
    if not text:
        return None
    total = 0
    digit = 0
    last_unit: int | None = None
    zero = False
    for ch in text:
        if ch in _ZH_DIGITS:
            value = _ZH_DIGITS[ch]
            if value == 0:
                if digit or zero:
                    return None
                zero = True
                continue
            if digit:
                return None
            digit = value
        elif ch in _ZH_UNITS:
            unit = _ZH_UNITS[ch]
            if last_unit is not None and unit >= last_unit:
                return None
            if not digit:
                # Only 十 may drop its leading 一 ("十二"); 百 and 千 may not.
                if unit != 10 or zero:
                    return None
                digit = 1
            total += digit * unit
            digit = 0
            last_unit = unit
            zero = False
        else:
            return None
    if digit:
        # "一百五" is 150 in speech and 105 written out; refuse to pick one.
        if last_unit is not None and last_unit >= 100 and not zero:
            return None
        total += digit
    elif zero:
        return None
    return total or None


def _zh_ordinal_value(phrase: str) -> int | None:
    if phrase in ("最后", "最后一个"):
        return -1
    if phrase in ("首个", "头一个"):
        return 1
    countdown = phrase.startswith("倒数第")
    if countdown:
        phrase = phrase[2:]  # count backwards from the end: 倒数第二 -> -2
    elif not phrase.startswith("第"):
        return None
    tail = phrase[1:]
    number = int(tail) if tail.isascii() and tail.isdigit() else _zh_number(tail)
    if not number:
        return None
    return -number if countdown else number


_ZH_STOP_PREFIX = re.compile(r"^(?:请|帮我|麻烦)?(?:点击|点一下|按一下|按下|点|按|打开|选择|选中)?(?:这个|那个)?")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
NAME_MARKERS = ("named", "called", "labeled")
NAME_MARKER = re.compile(r"\b(?:" + "|".join(NAME_MARKERS) + r")\s+", re.I)
STOP = {
    "the",
    "a",
    "an",
    "on",
    "in",
    "of",
    "to",
    "at",
    "for",
    "please",
    "that",
    "this",
    "it",
    "one",
    "item",
    "element",
    *NAME_MARKERS,
    "with",
    "list",
    "page",
    "screen",
    "window",
    "click",
    "open",
    "press",
    "tap",
}
# Only presentation words may qualify a shorter visible name. In particular,
# verbs such as "Open" can themselves be the entire requested button label.
BUTTON_PREFIXES = frozenset(
    "the a an click press tap please top bottom left right toolbar header footer sidebar "
    "black white gray grey blue red green yellow orange purple pink".split()
)
# Mandarin writes the same qualifiers without spaces and before the name
# ("请点击蓝色的保存按钮" for button "保存"), so the part in front of a visible
# name is read as a run of these whole words rather than split on spaces.
# Only polite lead-ins, demonstratives and presentation words are listed: an
# action word ("删除账号按钮" for button "账号") still names a different control.
_ZH_BUTTON_PREFIXES = tuple(
    sorted(
        {
            # polite lead-ins, click verbs and demonstratives
            "请帮我",
            "请你帮我",
            "麻烦你",
            "麻烦",
            "请你",
            "帮我",
            "你帮我",
            "请",
            "点一下",
            "点开",
            "单击",
            "点击",
            "按一下",
            "按下",
            "点",
            "按",
            "一下",
            "那个",
            "这个",
            "那",
            "这",
            # colours
            "深青色",
            "深蓝色",
            "深绿色",
            "浅蓝色",
            "浅绿色",
            "浅灰色",
            "深灰色",
            "红色",
            "蓝色",
            "绿色",
            "黄色",
            "橙色",
            "紫色",
            "粉色",
            "黑色",
            "白色",
            "灰色",
            "青色",
            "红",
            "蓝",
            "绿",
            "黄",
            "橙",
            "紫",
            "粉",
            "黑",
            "白",
            "灰",
            "青",
            # positions
            "左上角",
            "右上角",
            "左下角",
            "右下角",
            "最左边",
            "最右边",
            "最上面",
            "最下面",
            "最左侧",
            "最右侧",
            "最上方",
            "最下方",
            "左上",
            "右上",
            "左下",
            "右下",
            "最左",
            "最右",
            "最上",
            "最下",
            "左边",
            "右边",
            "上边",
            "下边",
            "左面",
            "右面",
            "上面",
            "下面",
            "左侧",
            "右侧",
            "上侧",
            "下侧",
            "中间",
            "中央",
            "顶部",
            "底部",
            "顶栏",
            "底栏",
            "侧边栏",
            "工具栏",
            "菜单栏",
        },
        key=lambda word: (-len(word), word),
    )
)
# Leading Chinese spatial qualifiers choose one control among several with
# the same visible name ("左上角的关闭按钮", "最上面的保存按钮").
_ZH_SPATIAL_DIRECTIONS: dict[str, str] = {
    "左上角": "top-left",
    "左上": "top-left",
    "右上角": "top-right",
    "右上": "top-right",
    "左下角": "bottom-left",
    "左下": "bottom-left",
    "右下角": "bottom-right",
    "右下": "bottom-right",
    "最上面": "top",
    "最上方": "top",
    "最上": "top",
    "顶部": "top",
    "上面": "top",
    "上边": "top",
    "上侧": "top",
    "最下面": "bottom",
    "最下方": "bottom",
    "最下": "bottom",
    "底部": "bottom",
    "下面": "bottom",
    "下边": "bottom",
    "下侧": "bottom",
    "最左边": "left",
    "最左侧": "left",
    "最左": "left",
    "左边": "left",
    "左面": "left",
    "左侧": "left",
    "最右边": "right",
    "最右侧": "right",
    "最右": "right",
    "右边": "right",
    "右面": "right",
    "右侧": "right",
}
_ZH_SPATIAL_WORDS = "|".join(re.escape(w) for w in sorted(_ZH_SPATIAL_DIRECTIONS, key=len, reverse=True))
_ZH_SPATIAL_RE = re.compile(
    r"^(?:(?:请你帮我|请帮我|麻烦你|麻烦|请你|帮我|你帮我|请))?"
    r"(?:(?:点一下|点开|单击|点击|按一下|按下|打开|选择|选中|点|按))?"
    r"(?:一下)?(?:那个|这个|这|那)?"
    r"(" + _ZH_SPATIAL_WORDS + r")"
    r"(?:那个|这个)?的?(.+)$"
)

INTERACTIVE = (
    TEXT_ROLES | BUTTON_ROLES | {"AXCell", "AXRow", "AXMenuBarItem", "AXDisclosureTriangle", "AXImage", "AXStaticText"}
)


def _is_cjk(token: str) -> bool:
    return bool(token) and all("\u4e00" <= ch <= "\u9fff" for ch in token)


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.lower()):
        if _is_cjk(w):
            out.append(w)
        else:
            out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def _parse_query(target: str) -> tuple[list[str], int | None, set[str] | None, list[str], bool]:
    """Extract (tokens, ordinal, roles, content, conflicting) supporting English and Chinese targets."""
    toks = _fold_ordinal_tokens(words(target))
    ordinals = [value for t in toks if (value := _ordinal_value(t)) is not None]
    ordinal = ordinals[0] if ordinals else None
    # "not the 11th, the 12th result" names two different rows; do not pick the first.
    conflicting = len(set(ordinals)) > 1
    roles: set[str] | None = None
    content: list[str] = []
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t] | ({t} if not _is_cjk(t) else set())
            continue
        if _is_cjk(t):
            rest = _ZH_STOP_PREFIX.sub("", t)
            if ordinal is None:
                m_ord = _ZH_ORDINAL_RE.search(rest)
                value = _zh_ordinal_value(m_ord.group(1)) if m_ord else None
                if m_ord and value is not None:
                    ordinal = value
                    rest = (rest[: m_ord.start()] + rest[m_ord.end() :]).strip()
            for suffix, role_set in _ZH_ROLE_SUFFIXES:
                if rest == suffix:
                    roles = (roles or set()) | role_set
                    rest = ""
                    break
                if rest.endswith(suffix) and len(rest) > len(suffix):
                    roles = (roles or set()) | role_set
                    rest = rest[: -len(suffix)]
                    break
            rest = rest.strip("的")
            if rest and rest not in {"个", "条", "项", "行", "按钮", "页面", "窗口", "列表"}:
                content.append(rest)
            continue
        if t not in STOP and _ordinal_value(t) is None:
            content.append(t)
    # Also detect mixed ASCII+Chinese ordinals like "第2个按钮" where tokens split into "第", "2", "个按钮".
    if ordinal is None:
        m_ord = _ZH_ORDINAL_RE.search(target)
        value = _zh_ordinal_value(m_ord.group(1)) if m_ord else None
        if m_ord and value is not None:
            ordinal = value
            content = [c for c in content if c not in {"第", "倒数第", "倒数", str(abs(ordinal))}]
    return toks, ordinal, roles, content, conflicting


@dataclass(frozen=True)
class _AXKey:
    role: str
    identifier: str
    layer: str
    names: frozenset[str]


@dataclass
class Found:
    x: int
    y: int
    label: str
    via: str  # "ax" | "grounder:<name>"
    ms: float
    score: float = 1.0
    role: str = ""
    ax_key: _AXKey | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "label": self.label, "via": self.via, "ms": round(self.ms, 1)}


@dataclass(frozen=True)
class Ambiguous:
    """A fresh AX reply leaves the requested control uncertain."""

    target: str


def _coordinate(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _has_box(c: dict) -> bool:
    return all(_coordinate(c.get(k)) for k in ("x", "y", "w", "h"))


def _center(c: dict) -> tuple[int, int]:
    return int(c["x"] + c["w"] / 2), int(c["y"] + c["h"] / 2)


def _visible_names(c: dict) -> frozenset[str]:
    return frozenset(
        name.strip().casefold()
        for key in ("title", "label", "placeholder")
        if isinstance(name := c.get(key), str) and name.strip()
    )


def _normalized_labels(c: dict) -> tuple[str, ...]:
    return tuple(" ".join(label.split()) for label in _visible_names(c))


def _position_roles(roles: set[str]) -> set[str]:
    # A link can act like a button, but it must not take one of the numbered
    # buttons' positions. Use the parsed role set for "7th 下载按钮" too.
    if BUTTON_ROLES <= roles:
        return {"AXButton", "AXMenuButton", "AXPopUpButton", "button"}
    if TEXT_ROLES <= roles:
        return roles | {"field", "combobox"}
    aliases = {"AXLink": "link", "AXMenuItem": "menuitem", "AXCheckBox": "checkbox", "AXTab": "tab"}
    return roles | {short for ax, short in aliases.items() if ax in roles}


def _split_role(name: str, candidates: list[dict]) -> tuple[str, str]:
    """Separate the trailing control type from an unquoted numbered label."""
    head, _, tail = name.rpartition(" ")
    if tail.isascii() and tail.lower() in ROLE_WORDS:
        return tail, head
    # "7th 上海按钮" and "7th 上海 按钮" can both mean the button
    # "7th 上海". Prefer the complete label if a button actually has it.
    for suffix, roles in _ZH_ROLE_SUFFIXES:
        if name.endswith(suffix):
            family = _position_roles(roles)
            if not any(c.get("role") in family and name.casefold() in _normalized_labels(c) for c in candidates):
                name = name.removesuffix(suffix).rstrip()
            return suffix, name
    return "", name


def _numbered_suffix(name: str) -> str | None:
    head, _, tail = name.partition(" ")
    return tail if tail and _ordinal_prefix(head) else None


def _ordinal_name(target: str, candidates: list[dict]) -> tuple[str, str] | None:
    """Separate the requested position and role from a name like '7th Avenue'."""
    # Quotes delimit the label even without "named". Only the words outside
    # them can specify a position or role, as in '7th "Link" button'.
    opening = re.search(r"""(?<!\S)["'“‘]""", target)
    marker = NAME_MARKER.search(target)
    if opening and (not marker or marker.start() > opening.start() or marker.end() == opening.start()):
        closing = {'"': '"', "'": "'", "“": "”", "‘": "’"}[opening[0]]
        end = target.rfind(closing, opening.end())
        if end >= 0:
            name = target[opening.end() : end]
            request = target[: opening.start()]
            trailing = words(target[end + 1 :])
            if trailing and trailing[0] in ROLE_WORDS:
                request += " " + trailing[0]
            return request, " ".join(name.casefold().split())

    request = target[: marker.start()] if marker else ""
    name = " ".join((target[marker.end() :] if marker else target).split())
    # A spoken request may end in punctuation or "please". Prefer a literal
    # label containing that ending, including after "named" or "called".
    plain = re.sub(r",? please$", "", name.rstrip(" .!?。！？"), flags=re.I)
    if plain != name and not any(name.casefold() in _normalized_labels(c) for c in candidates):
        name = plain
    if marker:
        return request, name.casefold()

    request, name = _split_role(name, candidates)
    name = name.casefold()
    # "7th link" and "7th result" are positions even if a label matches.
    terms = set(re.findall(r"\w+", name))
    if not {t for t in terms if _ordinal_value(t) is None}.difference(ROLE_WORDS, STOP, {"result", "results"}):
        return None

    roles = _position_roles(ROLE_WORDS.get(request.casefold(), set()))
    labels = {label for c in candidates if not roles or c.get("role") in roles for label in _normalized_labels(c)}
    if name not in labels:
        name = name.removeprefix("the ")
    if name in labels:
        return request, name

    # Count only exact labels when the name repeats. A second attribute
    # such as "Download link" must not outrank the visible title "Download".
    position, _, label = name.partition(" ")
    if request and _ordinal_value(position) is not None and label in labels:
        return f"{position} {request}", label

    # Two numbered names with the same suffix establish a series. If
    # "7th Avenue" is absent, a different number is not a substitute.
    suffix = _numbered_suffix(name)
    if suffix and suffix not in labels and sum(_numbered_suffix(s) == suffix for s in labels) >= 2:
        return request, name
    return None


def _ax_key(c: dict) -> _AXKey:
    # Keep the identity of the control, never its editable value.
    return _AXKey(c.get("role", ""), c.get("id", ""), c.get("layer", ""), _visible_names(c))


def candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def describe(c: dict) -> str:
    name = next((c[k] for k in ("title", "label", "placeholder", "id") if c.get(k)), "")
    return f"{c.get('role', '')} '{name}'".strip()


def score_candidate(target_words: list[str], roles: set[str] | None, c: dict, *, labels_only: bool = False) -> float:
    cw = set(words(" ".join(_normalized_labels(c)) if labels_only else candidate_text(c)))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = 0.0
        for w in target_words:
            if w in cw:
                hit += 1.0
            elif _is_cjk(w):
                if any(w in x for x in cw if _is_cjk(x)) or (
                    len(w) >= 2 and any(x in w for x in cw if _is_cjk(x) and len(x) >= 2)
                ):
                    # Partial CJK match scores strictly below exact match even after role bonus (+0.3).
                    hit += 0.65
            elif any(x.startswith(w) or w.startswith(x) for x in cw if len(x) > 2 and not _is_cjk(x)):
                hit += 1.0
        s = hit / len(target_words)
    role = c.get("role", "")
    if roles:
        if s > 0 or not target_words:
            s = s + 0.3 if role in roles else s * 0.5
        else:
            s = 0.0
    if role == "AXStaticText":
        s *= 0.8
    elif role not in INTERACTIVE and not (labels_only and roles and role in roles):
        s *= 0.6
    if any(_coordinate(side) and side <= 0 for side in (c.get("w"), c.get("h"))):
        s = 0.0
    return min(s, 1.0)


def match_ax(target: str, candidates: list[dict], threshold: float = 0.5) -> tuple[dict, float] | None:
    """Match a candidate by name or row order. Live requires a full box before acting."""
    result = _direct_ax(target, candidates, threshold, allow_rows=True)
    if result is None or isinstance(result, Ambiguous) or result[0].get("enabled") is False:
        return None
    return result


def _direct_ax(
    target: str, candidates: list[dict], threshold: float = 0.5, *, allow_rows: bool = False
) -> tuple[dict, float] | Ambiguous | None:
    """A lone fuzzy hit can still be a different action, e.g. Reply All for Reply."""
    result = _match_ax(target, candidates, threshold, allow_rows=allow_rows)
    if not isinstance(result, tuple) or result[0].get("enabled") is False:
        return result
    text = " ".join(target.casefold().split()).rstrip(".!?。！？")
    named = re.fullmatch(
        r"(.+) button|(?:the )?button (?:named|called|labeled) (.+)|(?:(?:点击|点一下|按一下|点|按))?(.+?)(?:的)?按钮",
        text,
    )
    if not named:
        return result
    raw_name = named[1] or named[2] or named[3]
    requested = " ".join(p.strip("\"'“”‘’「」『』") for p in raw_name.split()).rstrip(" .…")
    if any(_zh_ordinal_value(m.group(1)) is not None for m in _ZH_ORDINAL_RE.finditer(requested)):
        return result
    terms = set(words(requested))
    if any(_ordinal_value(t) is not None for t in terms) or not terms.difference(
        {"a", "an", "the", "click", "press", "tap", "please"}
    ):
        return result
    labels = _visible_names(result[0])
    if not any(words(name) for name in labels):
        return result  # No readable name to contradict the request.
    identifier = str(result[0].get("id", "")).casefold()
    if any(_supports_button(requested, name, identifier) for name in labels):
        return result
    return Ambiguous(target)


def _zh_button_prefix(prefix: str) -> bool:
    """True when `prefix` is only Chinese polite and presentation words
    ("请点击", "蓝色的", "左上角的") that qualify a following visible name."""
    i, matched = 0, False
    while i < len(prefix):
        if prefix[i].isspace() or prefix[i] == "的":
            i += 1
            continue
        for word in _ZH_BUTTON_PREFIXES:
            if prefix.startswith(word, i):
                i += len(word)
                matched = True
                break
        else:
            return False
    return matched


def _supports_button(requested: str, name: str, identifier: str) -> bool:
    """Ignore a leading icon and a displayed shortcut, but keep action words."""
    label = re.split(
        r"\t|\s+\(?(?:[⌘⌥⌃⇧]|(?:ctrl|control|cmd|command|alt|option|shift)\s*\+|esc(?:ape)?\)?$)",
        name,
        maxsplit=1,
    )[0]
    label = " ".join(label.split()).removesuffix(" button").removesuffix("按钮").rstrip(" .…")
    icon, _, rest = label.partition(" ")
    if rest and not any(ch.isalnum() for ch in icon):
        label = rest
    if not label:
        return False
    # A structured identifier can qualify a visible label ("toolbar-download").
    if requested == identifier and label in re.split(r"[-_.]", identifier):
        return True
    # Descriptors can precede the name, but "Delete account" must not
    # resolve to "Account" just because the final word matched.
    if requested == label:
        return True
    prefix, _, rest = requested.rpartition(" " + label)
    if prefix and not rest and set(prefix.split()) <= BUTTON_PREFIXES:
        return True
    # Chinese qualifiers join the name without spaces: "请点击保存" and
    # "蓝色的保存" both name button "保存".
    if requested.endswith(label) and _zh_button_prefix(requested[: -len(label)]):
        return True
    short = requested.removeprefix("the ")
    return short.isascii() and label.isascii() and short.isalpha() and label.isalpha() and label.startswith(short)


def _zh_position_name(target: str) -> str | None:
    """The visible name in 第二个下载按钮 or 第2个下载按钮, empty for a bare position."""
    text = " ".join(target.casefold().split()).rstrip(".!?。！？")
    match = _ZH_ORDINAL_RE.search(text)
    if not match or not _zh_ordinal_value(match[1]):
        return None
    role, label = _split_role(text[match.end() :].strip(), [])
    if not role:
        return None
    prefix = _ZH_STOP_PREFIX.sub("", text[: match.start()].strip())
    return (prefix + label).strip(" 的\"'“”‘’「」『』")


def _conflicting_position(target: str, candidates: list[dict]) -> bool:
    """Do not let a fallback silently renumber disabled rows or change the requested action."""
    name = _zh_position_name(target)
    if name is None:
        return False
    terms = words(name)
    return any(not terms or score_candidate(terms, None, c) > 0 for c in candidates)


def _strip_zh_spatial(target: str) -> tuple[str, str] | None:
    """Return (target without the leading spatial word, direction) when present."""
    text = " ".join(target.casefold().split())
    match = _ZH_SPATIAL_RE.match(text)
    if not match:
        return None
    rest = match[2].strip()
    if not rest:
        return None
    return rest, _ZH_SPATIAL_DIRECTIONS[match[1]]


def _spatial_point(
    target: str, tied: list[dict], score: float, direction: str, roles: set[str] | None = None
) -> tuple[dict, float] | Ambiguous | None:
    """Pick the extreme control among equal-name candidates without guessing ties."""
    if roles:
        tied = [c for c in tied if c.get("role") in roles]
        if not tied:
            return None
    tied = [c for c in tied if c.get("layer")] or tied
    tied = [c for c in tied if c.get("enabled") is not False] or tied
    if not all(_has_box(c) for c in tied):
        return Ambiguous(target)
    points: dict[tuple[int, int], list[dict]] = {}
    for c in tied:
        points.setdefault(_center(c), []).append(c)
    if not points:
        return None
    if len(points) == 1:
        return next(iter(points.values()))[0], score

    def edge_rank(point: tuple[int, int]) -> tuple[int, ...]:
        x, y = point
        if direction == "top":
            return (y,)
        if direction == "bottom":
            return (-y,)
        if direction == "left":
            return (x,)
        return (-x,)

    def same_row(a: dict, b: dict) -> bool:
        # One pixel of vertical jitter must not split one visual row.
        top, bottom = a["y"], a["y"] + a["h"]
        other_top, other_bottom = b["y"], b["y"] + b["h"]
        overlap = min(bottom, other_bottom) - max(top, other_top)
        return overlap > 0 and overlap * 2 >= min(a["h"], b["h"])

    if direction not in {"top-left", "top-right", "bottom-left", "bottom-right"}:
        best = min(map(edge_rank, points))
        winners = [point for point in points if edge_rank(point) == best]
        if len(winners) != 1:
            return Ambiguous(target)
        return points[winners[0]][0], score

    # A corner first groups controls into visual rows: one pixel of vertical
    # difference must not outweigh the horizontal side. An extreme row or
    # column shared by two controls stays ambiguous.
    rows: list[list[tuple[int, int]]] = []
    for point in sorted(points, key=lambda p: (p[1], p[0])):
        for row in rows:
            if any(same_row(points[point][0], points[other][0]) for other in row):
                row.append(point)
                break
        else:
            rows.append([point])
    row_keys = [min(p[1] for p in row) for row in rows]
    y_extreme = min(row_keys) if direction.startswith("top") else max(row_keys)
    chosen = [row for row, key in zip(rows, row_keys) if key == y_extreme]
    if len(chosen) != 1:
        return Ambiguous(target)
    row = chosen[0]
    x_extreme = max(p[0] for p in row) if direction.endswith("right") else min(p[0] for p in row)
    winners = [point for point in row if point[0] == x_extreme]
    if len(winners) != 1:
        return Ambiguous(target)
    return points[winners[0]][0], score


def _match_ax(
    target: str, candidates: list[dict], threshold: float = 0.5, *, allow_rows: bool = False
) -> tuple[dict, float] | Ambiguous | None:
    result = _match_ax_once(target, candidates, threshold, allow_rows=allow_rows, spatial=None)
    if result is None or isinstance(result, Ambiguous):
        parsed = _strip_zh_spatial(target)
        if parsed:
            stripped, direction = parsed
            retry = _match_ax_once(stripped, candidates, threshold, allow_rows=allow_rows, spatial=direction)
            if retry is not None:
                return retry
    return result


def _match_ax_once(
    target: str,
    candidates: list[dict],
    threshold: float = 0.5,
    *,
    allow_rows: bool = False,
    spatial: str | None = None,
) -> tuple[dict, float] | Ambiguous | None:
    """Keep a tie distinct from a miss so later tiers cannot guess a point."""
    # A spoken Chinese given name can omit a surname. Count distinct
    # positions before choosing so two people sharing a name remain a tie.
    contact = target.startswith("联系人:")
    name = target.removeprefix("联系人:").strip()
    if contact or re.fullmatch(r"[\u3400-\u9fff]{2,}", name):
        given_name = contact and re.fullmatch(r"[\u3400-\u9fff]{2,3}", name)
        exact, suffix = [], []
        for c in candidates:
            if contact and c.get("role") in TEXT_ROLES:
                continue
            names = _visible_names(c)
            if name.casefold() in names:
                exact.append(c)
            elif given_name and any(re.fullmatch(r"[\u3400-\u9fff]{1,2}" + name, n) for n in names):
                suffix.append(c)
        if exact or suffix:
            if contact and any(not _has_box(c) or c["w"] <= 0 or c["h"] <= 0 for c in exact + suffix):
                return Ambiguous(target)
            if contact and len({_center(c) for c in exact + suffix}) > 1:
                return Ambiguous(target)
            return _one_point(target, exact or suffix, 1.0 if exact else 0.9)
        if contact:
            return None  # Never fuzzy-match a person's name against a field value or an unrelated label.
    toks, ordinal, roles, content, conflicting = _parse_query(target)
    # A quoted name may itself contain an ordinal or a role. Parse the
    # request outside the name before deciding which rows to count.
    positional = ordinal is not None and any(t.isascii() and _ordinal_value(t) is not None for t in toks)
    named = _ordinal_name(target, candidates) if positional else None
    if named:
        toks, ordinal, roles, content, conflicting = _parse_query(named[0])
        name = named[1]
        if not name:
            return None
        candidates = [c for c in candidates if name in _normalized_labels(c)]
        content.extend(words(name))
    if conflicting:
        return Ambiguous(target)
    if spatial and ordinal is None:
        # A spatial retry must name a visible control exactly once the
        # qualifier and role are removed: a partial match ("下载" against
        # "取消下载") would turn a miss into the opposite action. The role,
        # when spoken, narrows the candidates before ranking.
        name = " ".join(content)
        if not name:
            return None
        roles = _position_roles(roles) if roles else None
        candidates = [c for c in candidates if (not roles or c.get("role") in roles) and name in _normalized_labels(c)]
        if not candidates:
            return None
    # Count the requested control type across client role spellings. A
    # hidden automation ID must not add a row to "7th Download link".
    explicit_role = (positional or ordinal is not None) and bool(roles)
    if explicit_role and roles:
        roles = _position_roles(roles)
        candidates = [c for c in candidates if c.get("role") in roles]
        if not positional and (requested := _zh_position_name(target)):
            # Count 下载, not 取消下载. An internal identifier cannot supply the name.
            candidates = [
                c for c in candidates if any(_supports_button(requested, label, "") for label in _visible_names(c))
            ]
            content = words(requested)
    # Native Chinese ordinals also use visible text when counting labels.
    # So does an ordinaled Chinese name even without a role word ("第二个结果"):
    # a hidden id or value must not add a row or replace a visible result.
    labels_only = explicit_role or (
        ordinal is not None and not positional and any(_is_cjk(t) for t in toks) and bool(content)
    )
    scored = [(score_candidate(content, roles, c, labels_only=labels_only), c) for c in candidates]
    scored = [(s, c) for s, c in scored if s > 0]
    if not scored:
        return None
    best = max(s for s, _ in scored)
    if best < threshold:
        return None
    cutoff = best if ordinal is None else best - 0.15
    tied = [c for s, c in scored if s >= cutoff]
    # A position like "second result" can itself be a row's label. Do not
    # filter out the other rows just because the spelling happens to match.
    count_rows = _counts_numbered_results(target, tied) if ordinal is not None else False
    if isinstance(count_rows, Ambiguous):
        return count_rows
    if not named and not count_rows and len(tied) > 1:
        # Check all visible names before availability or ordinal counting.
        # A disabled Save must never redirect to an enabled Save As.
        requested = set(content) or {t for t in toks if _ordinal_value(t) is None}.difference(
            ROLE_WORDS, {"a", "an", "the"}
        )
        if requested:
            spoken = _spoken_parts(target)
            ranked = [(_visible_support(c, requested, spoken), c) for c in tied]
            strongest = max(n for n, _ in ranked)
            tied = [c for n, c in ranked if n == strongest]
    if ordinal is None:
        if spatial:
            return _spatial_point(target, tied, best, spatial, roles)
        return _one_point(target, tied, best)
    # Dropping an incomplete row would renumber all later matches. A list of
    # distinct rows can answer a ranking query, but never supply a Live point.
    if not all(_has_box(c) for c in tied):
        if not allow_rows or any(not _coordinate(c.get("y")) or "w" in c or "h" in c for c in tied):
            return Ambiguous(target)
        if len({c.get("role") for c in tied}) != 1 or len({round(c["y"] / 8) for c in tied}) != len(tied):
            return Ambiguous(target)
        rows = sorted(tied, key=lambda c: c["y"])
        index = len(rows) + ordinal if ordinal < 0 else ordinal - 1
        if not 0 <= index < len(rows):
            return None
        if content and not _same_action_series(rows[index:] if ordinal < 0 else rows[: index + 1]):
            return Ambiguous(target)
        return rows[index], best
    if not explicit_role:
        # Prefer the most common role, counting each center once. If no
        # leading role has enough records, this is still an ordinary miss.
        by_role: dict[str, list[dict]] = {}
        for c in tied:
            by_role.setdefault(c.get("role", ""), []).append(c)
        ranks = {
            role: (len({_center(c) for c in rows}), role in INTERACTIVE and role != "AXStaticText")
            for role, rows in by_role.items()
        }
        top = max(ranks.values())
        leaders = [rows for role, rows in by_role.items() if ranks[role] == top]
        if ordinal > max(map(len, leaders)):
            return None
        if len(leaders) > 1:
            return Ambiguous(target)
        tied = leaders[0]
    return _at_position(target, tied, ordinal, best, check_actions=bool(content))


def _at_position(
    target: str, tied: list[dict], ordinal: int, score: float, *, check_actions: bool = False
) -> tuple[dict, float] | Ambiguous | None:
    """Count distinct centers. Each alias must put the requested point in the same position."""

    def order(c: dict) -> tuple[int, float]:
        return round(c["y"] / 8), c["x"]

    points: dict[tuple[int, int], list[dict]] = {}
    for c in sorted(tied, key=order):
        points.setdefault(_center(c), []).append(c)
    groups = list(points.values())
    i = len(groups) + ordinal if ordinal < 0 else ordinal - 1
    if i < 0:
        return None
    if i >= len(groups):
        # Duplicate records don't authorize a fallback click on the first.
        return Ambiguous(target) if i < len(tied) else None

    # Alias rectangles can differ in height. Every earlier group must end
    # before this one starts, and every later group must start after it ends.
    # A conflict entirely above or below the requested row is harmless.
    chosen = groups[i]
    # An ordinal counts one repeated action label. When the requested row
    # crosses into a different action sharing the noun ("View result" vs
    # "Remove result"), it is not the same series; decline it.
    if check_actions:
        series = [c for group in (groups[i:] if ordinal < 0 else groups[: i + 1]) for c in group]
        if not _same_action_series(series):
            return Ambiguous(target)
    first, last = order(chosen[0]), order(chosen[-1])
    if any(order(g[-1]) >= first for g in groups[:i]) or any(order(g[0]) <= last for g in groups[i + 1 :]):
        return Ambiguous(target)
    if len({c.get("enabled") is False for c in chosen}) > 1:
        return Ambiguous(target)
    # The role is part of a saved AX reference. Reordering the same aliases
    # must not invalidate it, and a real role change must still fail recheck.
    return min(chosen, key=lambda c: str(c.get("role", ""))), score


def _action_shape(name: str) -> str:
    """Visible label with row ordinals and numbers removed ("11th Result" -> "result")."""
    text = _ZH_ORDINAL_RE.sub(" ", name.casefold())
    toks = _fold_ordinal_tokens(words(text))
    return " ".join(t for t in toks if _ordinal_value(t) is None and not t.isdecimal())


def _same_action_series(controls: list[dict]) -> bool:
    """True when every control can share one visible action label shape.

    A title is the primary visible name. When every row has one, compare title
    shapes only: a shared description ("Search result 11") must not hide a
    different action title ("Remove result"). Rows without a title fall back to
    the remaining visible names.
    """
    titles = [c.get("title") for c in controls]
    if all(isinstance(title, str) and title.strip() for title in titles):
        shapes = [{_action_shape(title)} for title in titles]
    else:
        shapes = [{_action_shape(name) for name in _normalized_labels(c)} for c in controls]
    return not all(shapes) or bool(set.intersection(*shapes))


def _counts_numbered_results(target: str, tied: list[dict]) -> bool | Ambiguous:
    """Keep literal name ranking unless a position is also a row label."""
    phrase = " ".join(target.casefold().split()).rstrip(".!?")
    phrase = " ".join(_fold_ordinal_tokens(phrase.split()))
    query = re.fullmatch(
        r"(?:please )?(?:(?:click|tap|press) )?(?:the )?([a-z0-9]+(?:-[a-z0-9]+)?) results?"
        r"(?: link| button)?(?: in the list)?(?: please)?",
        phrase,
    )
    if not query or _ordinal_value(query[1]) is None:
        return False

    names = [_visible_names(c) for c in tied]
    labels = {name for group in names for name in group}
    prefixed = any(_ordinal_prefix(name.split()[0]) for name in labels)
    numbered = any(re.fullmatch(r"results?\s+[0-9]+[.!?]*", name) for name in labels)
    one_point = all(_has_box(c) for c in tied) and len({_center(c) for c in tied}) == 1
    if prefixed or numbered or one_point or len(tied) == 1:
        # A fuzzy hit like "Delete result" is not a row, even if several
        # accessibility records describe the same button.
        if not all(names) or not all(_result_label(name) for name in labels):
            return Ambiguous(target)
        # Counting must not collapse e.g. "Result" and "Result!" into one name.
        if prefixed and len({name.rstrip(".!?") for name in labels}) < len(labels):
            return Ambiguous(target)
    return prefixed


def _ordinal_prefix(word: str) -> bool:
    # A visible row can have a higher number than the positions Live accepts.
    return _ordinal_value(word) is not None


def _result_label(name: str) -> bool:
    parts = name.rstrip(".!?").split()
    if parts and _ordinal_prefix(parts[0]):
        parts = parts[1:]
    if len(parts) == 2 and parts[1].isdecimal():
        parts = parts[:1]
    return parts in (["result"], ["results"])


def _spoken_parts(target: str) -> dict[str, int]:
    # Rank literal spellings above quoted or sentence-final variants. Never
    # strip the AX name itself: Save! can be a different control from Save.
    literal = set(target.casefold().split())
    quotes = "\"'“”‘’"
    unquoted = {part.strip(quotes) for part in literal}
    plain = {part[:-1].strip(quotes) for part in unquoted if part.endswith((".", "!", "?"))}
    return dict.fromkeys(plain, 0) | dict.fromkeys(unquoted, 1) | dict.fromkeys(literal, 2)


def _visible_support(c: dict, requested: set[str], spoken: dict[str, int]) -> tuple[int, int]:
    """An icon title can have a spoken label. Count explicit words such as 'In' in 'Sign In'."""
    best = (0, 0)
    for name in _visible_names(c):
        parts = set(name.split())
        if parts <= spoken.keys() and requested.issubset(words(name)):
            best = max(best, (len(parts), min(spoken[part] for part in parts)))
    return best


def _one_point(target: str, tied: list[dict], score: float) -> tuple[dict, float] | Ambiguous:
    # An open menu, popover, sheet or dialog can cover the window.
    tied = [c for c in tied if c.get("layer")] or tied
    tied = [c for c in tied if c.get("enabled") is not False] or tied
    if not all(_has_box(c) for c in tied) or len({_center(c) for c in tied}) > 1:
        return Ambiguous(target)
    return tied[0], score


class ProviderGrounder:
    """Ask a vision model for one `click X Y` line on the newest frame.

    Works with `gemini-computer-use:<model>` (native computer-use actions on
    a 0-999 grid, mapped back to frame pixels by the adapter), any provider
    that takes images, and local servers (MLX via `mlx_vlm.server` or LM
    Studio) through `openai-compatible:` / `lmstudio:` specs.
    """

    def __init__(self, spec: str, config):
        from ..providers import get_provider

        self.spec = spec
        self.provider = get_provider(spec, config)
        self.name = spec
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
        from ..commands import GRID, NORM1000, coordinate_space, grid_to_frame

        grid = coordinate_space(self.provider) == NORM1000  # e.g. Gemini models point on a 0-1000 grid
        units = (
            f"on a 0-{GRID} grid (0 0 top-left, {GRID} {GRID} bottom-right)"
            if grid
            else f"in screenshot pixels (the screenshot is {frame.width}x{frame.height})"
        )
        prompt = (
            f"Click the center of: {target}.\n"
            f'Reply with exactly one line `click X Y` {units}, or `say "not found"` if it is not visible.'
        )
        msgs = [
            Message("system", "You are a GUI grounding model. Output one command line only."),
            Message("user", prompt),
        ]
        text = ""
        self.calls += 1
        async for chunk in self.provider.stream(msgs, images=[frame], max_tokens=200):
            text += chunk
        t = getattr(self.provider, "timing", None)
        self.input_tokens += getattr(t, "input_tokens", 0) or 0
        self.output_tokens += getattr(t, "output_tokens", 0) or 0
        for line in text.splitlines():
            if grid:
                p = parse_line(line, width=GRID + 1, height=GRID + 1)
                p = grid_to_frame(p, frame.width, frame.height) if isinstance(p, Command) else p
            else:
                p = parse_line(line, width=frame.width, height=frame.height)
            if isinstance(p, Command) and p.verb in POINTER and "x" in p.args:
                return int(p.args["x"]), int(p.args["y"])
        return None


AxQuery = Callable[[], Awaitable[list[dict] | None]]
AX_POLL_S = 0.25


class Resolver:
    """Tiers: AX fuzzy match (free, ms) -> a choice question over the numbered
    AX table (Decisions API, text only) -> pixel grounder on the frame."""

    def __init__(
        self,
        ax_query: AxQuery | None,
        grounder: ProviderGrounder | None,
        frame: Callable[[], Frame | None],
        chooser=None,
        max_choices: int = 40,
        *,
        elements: ElementStore | None = None,
        ring: FrameRing | None = None,
    ):
        self.ax_query = ax_query
        self.elements = elements
        self.ring = ring  # a changed frame wakes a pending AX retry
        self.grounder = grounder
        self.frame = frame
        self.chooser = chooser  # a Decider; None disables the choice tier
        self.max_choices = max_choices
        self.on_lookup: Callable[..., None] | None = None
        self.stats = {"ax": 0, "ax_choice": 0, "grounder": 0, "miss": 0, "ambiguous": 0}

    def _found(self, c: dict, via: str, t0: float, score: float) -> Found:
        return Found(
            *_center(c),
            describe(c),
            via,
            (time.perf_counter() - t0) * 1000,
            score,
            c.get("role", ""),
            _ax_key(c),
        )

    async def _choose(self, target: str, cands: list[dict]) -> dict | None:
        from ..decide.base import Question

        usable = [c for c in cands if c.get("enabled") is not False and _has_box(c) and c["w"] > 0 and c["h"] > 0][
            : self.max_choices
        ]
        if not usable:
            return None
        # Reading order, numbered, so "second" and "below X" are answerable.
        usable.sort(key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0)))
        options = [
            f"{i + 1}. {describe(c)}" + (f" = {c['value'][:40]!r}" if c.get("value") else "")
            for i, c in enumerate(usable)
        ]
        options.append("none of these")
        q = Question(
            name="target",
            kind="choice",
            instructions=f"Elements of the app on screen, in reading order (top to bottom). Which one does the user mean by: {target!r}?",
            options=options,
        )
        try:
            async with asyncio.timeout(6):
                answers = await self.chooser.decide([q], text=target)
        except Exception:
            return None
        a = answers[0] if answers else None
        if a is None or not a.choice or a.choice == "none of these":
            return None
        p = (a.probabilities or {}).get(a.choice, a.confidence if a.confidence is not None else 1.0)
        if p is not None and p < 0.4:
            return None
        return usable[options.index(a.choice)] if a.choice in options else None

    async def _matching_table(self, target: str, previous: ElementTable | None) -> None:
        while True:
            previous = await self.elements.next_table(previous)
            if match_ax(target, list(previous.elements.values())):
                return

    async def _wait_for_retry(self, target: str, previous: ElementTable | None, delay: float, seq: int) -> None:
        """Wait up to `delay` for a reason to query AX again: a pushed table
        that matches (never act on its coordinates) or a changed screen frame
        after `seq` (public #71: the control usually appears with the frame,
        so the retry runs then instead of at the end of a fixed delay)."""
        waits = []
        if self.elements is not None:
            waits.append(self._matching_table(target, previous))
        if self.ring is not None:
            waits.append(self.ring.wait_for(lambda f: f.seq > seq and f.changed, timeout=delay))
        if not waits:
            await asyncio.sleep(delay)
            return
        tasks = [asyncio.ensure_future(w) for w in waits]
        try:
            # The table can be truncated or the client may not push one: the delay still bounds the wait.
            await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def recheck(
        self, target: str, saved: Found, *, point: tuple[int, int] | None = None, candidates: list[dict] | None = None
    ) -> Found | Ambiguous | None:
        """Bind a saved reference, including nearby raw points, to the current control."""
        if self.ax_query is None:
            return saved
        if candidates is None:
            candidates = await self.ax_query() or []
        # Saved AX controls have a complete identity check below. A point
        # from vision alone still needs the visible-name check.
        current = _match_ax(target, candidates) if saved.ax_key else _direct_ax(target, candidates)
        if current is None and _conflicting_position(target, candidates):
            return None
        if current is None and saved.via == "ax+choice" and saved.ax_key:
            # A chooser may have resolved "Continue" to "Next". Recheck the
            # actual AX name even when the original wording still misses.
            names = saved.ax_key.names
            same = [
                c
                for c in candidates
                if c.get("role", "") == saved.role
                and _has_box(c)
                and c["w"] > 0
                and c["h"] > 0
                and (names.intersection(_visible_names(c)) if names else describe(c) == saved.label)
            ]
            if same:
                current = _one_point(target, same, saved.score)
        if isinstance(current, Ambiguous):
            self.stats["ambiguous"] += 1
            return current
        if current is None:
            return saved if saved.via.startswith("grounder:") else None
        c, _ = current
        if (
            c.get("enabled") is False
            or _center(c) != (saved.x, saved.y)
            or (saved.ax_key and _ax_key(c) != saved.ax_key)
        ):
            return None
        if point is not None:
            x, y = point
            if not (c["x"] <= x < c["x"] + c["w"] and c["y"] <= y < c["y"] + c["h"]):
                return None
        return saved

    async def find(self, target: str, *, wait_s: float = 1.5) -> Found | None:
        """Return just the point, if there is one."""
        result = await self.lookup(target, wait_s=wait_s)
        return result if isinstance(result, Found) else None

    async def lookup(self, target: str, *, wait_s: float = 1.5) -> Found | Ambiguous | None:
        """Retry a missing target. Ask about a tie before any model fallback."""
        t0 = time.perf_counter()
        deadline = t0 + wait_s
        cands: list[dict] | None = None
        contact = target.startswith("联系人:")
        attempts = 0

        def report(decision: str):
            if self.on_lookup:
                self.on_lookup(
                    "lookup",
                    contact=contact,
                    decision=decision,
                    attempts=attempts,
                    candidates=len(cands) if cands is not None else None,
                    rows=sum(c.get("role") in ("AXRow", "AXCell") for c in cands or []),
                    elapsed_ms=round((time.perf_counter() - t0) * 1000),
                )

        while self.ax_query is not None:
            # A table can arrive while the client is answering ax.query.
            previous = self.elements.latest if self.elements is not None else None
            seq = self.ring.seq if self.ring is not None else 0  # a frame during the query wakes the retry
            attempts += 1
            cands = await self.ax_query()
            if cands is None:  # client cannot answer AX queries
                break
            m = _direct_ax(target, cands)
            if isinstance(m, Ambiguous):
                self.stats["ambiguous"] += 1
                report("ambiguous")
                return m
            if m:
                c, s = m
                if c.get("enabled") is False:
                    self.stats["miss"] += 1
                    report("disabled")
                    return None  # A known disabled target is not a model fallback.
                self.stats["ax"] += 1
                report("ax")
                return self._found(c, "ax", t0, s)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            await self._wait_for_retry(target, previous, min(AX_POLL_S, remaining), seq)
        if contact and (
            not target.removeprefix("联系人:").strip() or any(c.get("role") in {"AXRow", "AXCell"} for c in cands or [])
        ):
            self.stats["miss"] += 1
            report("contact_miss")
            return None
        if not contact and cands and _conflicting_position(target, cands):
            self.stats["ambiguous"] += 1
            report("ambiguous")
            return Ambiguous(target)
        if not contact and cands and self.chooser is not None:
            c = await self._choose(target, cands)
            if c is not None:
                self.stats["ax_choice"] += 1
                report("ax_choice")
                return self._found(c, "ax+choice", t0, 0.8)
        frame = self.frame()
        miss = "no_grounder" if self.grounder is None else "no_frame"
        if self.grounder is not None and frame is not None:
            miss = "visual_miss"
            try:
                async with asyncio.timeout(15):
                    query = target
                    if contact:
                        query += "。仅定位唯一匹配的联系人结果行，可省略姓氏。排除输入框、群聊、消息和标题；没有唯一匹配时不返回框。"
                    pt = await self.grounder.locate(query, frame)
            except Exception:
                miss = "visual_error"
                pt = None
            if (
                pt
                and contact
                and any(
                    c.get("role") in TEXT_ROLES
                    and _has_box(c)
                    and c["x"] <= pt[0] < c["x"] + c["w"]
                    and c["y"] <= pt[1] < c["y"] + c["h"]
                    for c in cands or []
                )
            ):
                miss = "text_field"
                pt = None
            if pt:
                report("visual")
                self.stats["grounder"] += 1
                return Found(
                    pt[0], pt[1], target, f"grounder:{self.grounder.name}", (time.perf_counter() - t0) * 1000, 0.7
                )
        self.stats["miss"] += 1
        report(miss)
        return None
