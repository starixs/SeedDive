"""Single-task visible controls. Never promote a hint to an actionable table."""

import re
import unicodedata
import uuid
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..commands import quote
from ..elements import parse_table


def read_controls(reply, frame):
    if not isinstance(reply, dict) or reply.get("frame") != [frame.width, frame.height]:
        return None
    token = reply.get("controls_table")
    if not isinstance(token, str) or not re.fullmatch(r"ui_[a-zA-Z0-9-]{1,60}", token):
        return None
    try:
        table = parse_table(dict(reply, table=token, frame_seq=frame.seq))
    except (ValueError, TypeError, AttributeError):
        return None
    if not table or table.truncated or len(table) != len(reply["elements"]):
        return None
    ids = set()
    for element in table.elements.values():
        # The reference is not a field name. Keep actual AX identifiers and
        # aliases visible to the safety gate, including OTP and delete labels.
        ref, _, native = element.pop("id", "").partition("|")
        if not ref or ref in ids:
            return None
        ids.add(ref)
        element["control_ref"] = ref
        if native:
            element["id"] = native
    return table


async def visible_controls(s, frame):
    key = "ui_" + uuid.uuid4().hex
    reply = await s.request(key, "ax.query", 0.35, query_id=key, controls_frame=frame.seq)
    return read_controls(reply, frame)


FIELDS = {"AXSearchField", "AXTextField", "AXTextArea"}
NON_SEARCH_FIELDS = {"AXTextField", "AXTextArea"}
ROLES = FIELDS | {"AXLink", "AXButton", "AXTab", "AXDisclosureTriangle", "AXMenuButton", "AXPopUpButton"}


def norm(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class Request:
    target: str
    side: str = ""
    text: str | None = None
    role: str = ""

    @classmethod
    def parse(cls, words):
        words = re.sub(r"^(?:请|请你|帮我|麻烦你|你帮我|please\s+)*", "", words.strip(), flags=re.I)
        if re.search(
            r"[\r\n？?]|然后|接着|[,，；;]再|再点|并且|并发送|不要|不了|不用|别点|或者|还是|能否|是否|吗[。！]?$", words
        ):
            return None
        typing = re.fullmatch(r"在(.{1,40}?)(?:里|中)?输入\s*(.+)", words)
        if typing:
            name, text = typing.groups()
            if len(text) > 500 or re.search(r"并|提交|回车|再按|发送", text):
                return None
        else:
            m = re.fullmatch(
                r"(?:点击|点开|点一下|单击|点|click\s+|打开(?=.+(?:链接|按钮|选项卡|标签页|菜单)))(?:一下)?\s*(.{1,64})",
                words.rstrip("。！"),
                re.I,
            )
            if not m:
                return None
            name, text = m[1], None
        side = re.match(r"^([左右上下])(?:边|侧|面)(?:的)?", name)
        if side:
            name = name[side.end() :]
        role = ""
        for suffix, kind in [
            ("按钮", "AXButton"),
            ("链接", "AXLink"),
            ("选项卡", "AXTab"),
            ("标签页", "AXTab"),
            ("输入框", "field"),
            ("对话框", "text_field"),
            ("聊天框", "text_field"),
            ("消息框", "text_field"),
            ("文本框", "text_field"),
            ("搜索框", "search"),
        ]:
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                role = kind
                break
        if not name and role not in {"search", "field", "text_field"}:
            return None
        return cls(norm(name), side[1] if side else "", text, role)


@dataclass(frozen=True)
class Choice:
    n: int
    uid: str
    role: str
    name: str
    box: tuple

    def same(self, other):
        return (self.uid, self.role, self.name) == (other.uid, other.role, other.name)


@dataclass(frozen=True)
class Proposal:
    request: Request
    options: tuple
    direct: bool = False

    def line(self, guide):
        if not self.direct or len(self.options) != 1:
            return None
        n = self.options[0].n
        if guide:
            return f'point #{n} "这里"'
        return f"type #{n} {quote(self.request.text)}" if self.request.text else f"press #{n}"

    def choose(self, words):
        answer = norm(words).strip("。！!，,")
        if len(self.options) == 1 and answer in {
            "对",
            "是",
            "好的",
            "是的",
            "就是它",
            "对就是它",
            "对，就是这个",
            "对就是这个",
            "就是这个",
            "确认",
            "yes",
            "可以",
            "好",
        }:
            return self.options[0]
        m = re.fullmatch(r"(?:选|点|点击|就要)?第?([一二两三123])(?:个|项)?", answer)
        if m:
            index = "一二三".find(m[1].replace("两", "二")) if not m[1].isdigit() else int(m[1]) - 1
            return self.options[index] if 0 <= index < len(self.options) else None
        if m := re.fullmatch(r"([上下左右])(?:面|边|侧)(?:的)?(?:那个|这个)?", answer):
            return extreme(self.options, m[1])
        return None


def extreme(items, side):
    if len(items) < 2:
        return None
    axis = int(side in "上下")
    low = side in "左上"
    ordered = sorted(items, key=lambda x: x.box[axis] if low else -x.box[axis] - x.box[axis + 2])
    first = ordered[0].box
    if all(
        (first[axis] + first[axis + 2] <= c.box[axis] if low else c.box[axis] + c.box[axis + 2] <= first[axis])
        for c in ordered[1:]
    ):
        return ordered[0]
    return None


def choices(request, table):
    for n, el in table.elements.items():
        role = el["role"]
        if role not in ROLES or el.get("enabled") is False or el.get("dialog") or el.get("layer"):
            continue
        if request.text and (role not in FIELDS or el.get("can_type") is False):
            continue
        if request.role == "search":
            if role != "AXSearchField":
                continue
        elif request.role == "text_field":
            if role not in NON_SEARCH_FIELDS:
                continue
        elif request.role == "field":
            if role not in FIELDS:
                continue
        elif request.role and request.role != role:
            continue
        if name := el.get("title"):
            yield Choice(n, el["control_ref"], role, name, tuple(el[k] for k in ("x", "y", "w", "h")))


def resolve(request, table, chosen=None):
    items = list(choices(request, table))
    if chosen:
        return Proposal(request, tuple(c for c in items if chosen.same(c)), True)
    exact = [c for c in items if not request.target or norm(c.name) == request.target]
    if request.side:
        hit = extreme(exact, request.side)
        if hit:
            return Proposal(request, (hit,), True)
        return Proposal(request, tuple(exact))
    if exact:
        return Proposal(request, tuple(exact), len(exact) == 1)
    near = [c for c in items if request.target and SequenceMatcher(None, request.target, norm(c.name)).ratio() >= 0.66]
    return Proposal(request, tuple(near))


def scope(s):
    return (
        s.voice_context.owner,
        s.mode,
        s.capture_mode,
        s.target_app,
        s._frame_generation,
        s.state.get("frontmost_bundle") if not s.target_app else None,
    )


@dataclass(frozen=True)
class Question:
    task_id: int
    context: tuple
    expires: float
    proposal: Proposal

    def valid(self, s):
        return (
            s.owner
            and self.task_id in s.user_tasks
            and self.task_id in s.asked
            and self.context == scope(s)
            and s.clock.now() < self.expires
            and not s._closed
            and not s.stopping
            and not s.guard_tripped()
        )


def ask(s, proposal):
    if not 1 <= len(proposal.options) <= 3:
        return "请补充控件的名称或所在位置。"
    s.control_question = Question(s.current, scope(s), s.clock.now() + 45, proposal)
    return "请选择目标 " + " ".join(f"#{c.n}" for c in proposal.options)


def proposal_from_model(req, table, text):
    if not re.fullmatch(r"候选(?: #[1-9]\d{0,2}){1,3}", text):
        return None
    nums = [int(part[1:]) for part in text.split()[1:]]
    allowed = {c.n: c for c in choices(req, table)}
    if len(set(nums)) != len(nums) or not all(n in allowed for n in nums):
        return None
    return Proposal(req, tuple(allowed[n] for n in nums))


def folder_options(tokens):
    """Names and filesystem identities stay on the Mac, including on requery."""
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 3:
        return None
    if any(not isinstance(token, str) or not re.fullmatch(r"pick_[a-zA-Z0-9-]{1,50}", token) for token in tokens):
        return None
    if len(set(tokens)) != len(tokens):
        return None
    return Proposal(Request(""), tuple(Choice(i, t, "folder", "", (0, 0, 1, 1)) for i, t in enumerate(tokens, 1)))
