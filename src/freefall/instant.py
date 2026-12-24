"""Instant commands: a small multilingual grammar matched before any model call.

    open <app or folder>       -> open "<name>"
    scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
    scroll down a [full] page | page down | scroll up 2 pages | half a page
                               -> scroll X Y 0 DY   (a page is 85% of the frame height)
    next tab | previous tab    -> press control+tab | press control+shift+tab
    zoom in | zoom out         -> press cmd+= | press cmd+-   (ctrl on Windows and Linux)
    find | open the find bar | go back | go forward | reload | new tab | undo
    (and Spanish: buscar en esta página, atrás, adelante, recargar, nueva pestaña, deshacer)
                               -> press cmd+f | cmd+[ | cmd+] | cmd+r | cmd+t | cmd+z
                                  (ctrl+f, alt+left, alt+right, ctrl+r, ctrl+t, ctrl+z off macOS)
                                  all but undo only in a known browser (is_browser)
    press <key chord>          -> press <chord>
    click | double click | right click   -> at the pointer
    type <text>                -> type "<text>"
    again | a little more      -> within 15 s of a scroll, and no other input
                                  since: the same scroll (a little more: half of it)
    another page | one more page -> the same scroll again within 15 s, else one page down

A match becomes ordinary command lines. The session runs them through the
safety gate and its mode (dry-run, background, drive) exactly like lines a
model wrote. Anything else, including a phrase that only looks like one of
these ("open the settings and turn on dark mode", "type a reply to Anna"),
returns None and goes to the model as before. No model, network or key is
needed for a match.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from .act.keys import parse_combo
from .platforms import resolve_platform
from .commands import MAX_TYPE_CHARS, quote
from .commands import MAX_OPEN_CHARS as MAX_LINK_CHARS
from .open_links import instant_link, link_error

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120  # one scroll notch: 3 lines of 40 px in screenshot space
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60
PAGE_FRACTION = 0.85  # a page: this much of the frame height, so a little context stays
MAX_PAGES = 10

# Words that make a phrase a task for the model rather than an instant command.
_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
# A UI description ends in an object ("the first Gmail message"). Let the
# planner find it. Keep paths, file extensions and explicit app/folder names.
_OPEN_UI_OBJECT = re.compile(
    r"(?:^|\s)(?:messages?|emails?|threads?|inbox|post|link|result|item|row|card|"
    r"menu|sidebar|dialog|modal|dropdown|button|video|report)$",
    re.I,
)
# "open the app" or "open the folder" names no target once the kind word is
# stripped; the planner decides what is meant. A name in front of the kind
# ("open the Messages app") still matches. "applications" stays out: it is the
# real macOS folder alias (OpenTarget.folders) that "open the Applications
# folder" should keep opening instantly.
_OPEN_BARE_KIND = {"app", "apps", "application", "folder", "folders"}
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(
    r"^(?:please\s+|(?:hey\s+)?(?:star ?dive|seed ?dive|freefall)[,，\s]+|can you\s+|could you\s+)+", re.I
)
# For trailing words (also app, folder and key below), match only the last
# separator and strip the rest. On a miss, \s+ retries at every space in a run.
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$", re.I)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
# Natural Mandarin dictation mapped onto the same platform and browser checks.
_ZH_POLITE_PREFIX = re.compile(r"^(?:(?:豆包|star ?dive|seed ?dive)[，,\s]*|(?:请|麻烦)?(?:帮我)?)+", re.I)
_ZH_COMMANDS = {
    # Scroll
    "向下滚动": "scroll down",
    "往下滚动": "scroll down",
    "向下滚": "scroll down",
    "往下滚": "scroll down",
    "向下滑": "scroll down",
    "往下滑": "scroll down",
    "下滑": "scroll down",
    "滑下去": "scroll down",
    "往下翻": "scroll down",
    "向下翻": "scroll down",
    "往下拉": "scroll down",
    "向下拉": "scroll down",
    "向上滚动": "scroll up",
    "往上滚动": "scroll up",
    "向上滚": "scroll up",
    "往上滚": "scroll up",
    "向上滑": "scroll up",
    "往上滑": "scroll up",
    "上滑": "scroll up",
    "滑上去": "scroll up",
    "往上翻": "scroll up",
    "向上翻": "scroll up",
    "往上拉": "scroll up",
    "向上拉": "scroll up",
    "往下滑一点": "scroll down a little",
    "往下滚一点": "scroll down a little",
    "向下滑一点": "scroll down a little",
    "往下翻一点": "scroll down a little",
    "往上滑一点": "scroll up a little",
    "往上滚一点": "scroll up a little",
    "向上滑一点": "scroll up a little",
    "往上翻一点": "scroll up a little",
    "往下多滑一点": "scroll down a lot",
    "往下多滚一点": "scroll down a lot",
    "往下多翻一点": "scroll down a lot",
    "往上多滑一点": "scroll up a lot",
    "往上多滚一点": "scroll up a lot",
    "往上多翻一点": "scroll up a lot",
    # Page scroll
    "向下翻页": "page down",
    "往下翻页": "page down",
    "往下翻一页": "page down",
    "向下翻一页": "page down",
    "翻下一页": "page down",
    "下一页": "page down",
    "向上翻页": "page up",
    "往上翻页": "page up",
    "往上翻一页": "page up",
    "向上翻一页": "page up",
    "翻上一页": "page up",
    "上一页": "page up",
    "往下翻半页": "scroll down half a page",
    "向下翻半页": "scroll down half a page",
    "翻半页": "scroll down half a page",
    "往上翻半页": "scroll up half a page",
    "向上翻半页": "scroll up half a page",
    # Repeat scroll (only runs within REPEAT_WINDOW_S of a prior scroll)
    "再滑一下": "again",
    "再滚一下": "again",
    "再翻一下": "again",
    "继续滑": "again",
    "继续滚": "again",
    "继续翻": "again",
    "再来一次": "again",
    "再滑一点": "a little more",
    "再滚一点": "a little more",
    "再翻一点": "a little more",
    "稍微再滑一点": "a little more",
    # Tabs & zoom
    "下一个标签页": "next tab",
    "下一个标签": "next tab",
    "下个标签页": "next tab",
    "下个标签": "next tab",
    "切到下一个标签页": "next tab",
    "切到下一个标签": "next tab",
    "上一个标签页": "previous tab",
    "上一个标签": "previous tab",
    "上个标签页": "previous tab",
    "上个标签": "previous tab",
    "切到上一个标签页": "previous tab",
    "切到上一个标签": "previous tab",
    "新建标签页": "new tab",
    "新建标签": "new tab",
    "开个新标签": "new tab",
    "打开新标签页": "new tab",
    "新标签页": "new tab",
    "放大": "zoom in",
    "放大一点": "zoom in",
    "放大页面": "zoom in",
    "缩小": "zoom out",
    "缩小一点": "zoom out",
    "缩小页面": "zoom out",
    # Browser nav, find & undo
    "在本页查找": "find",
    "页内查找": "find",
    "页面查找": "find",
    "查找本页": "find",
    "搜索本页": "find",
    "刷新页面": "reload",
    "刷新": "reload",
    "刷新一下": "reload",
    "重新加载": "reload",
    "重新加载页面": "reload",
    "后退": "go back",
    "返回上一页": "go back",
    "退回上一页": "go back",
    "前进": "go forward",
    "前进一页": "go forward",
    "撤销": "undo",
    "撤回": "undo",
    "撤销一下": "undo",
    # Pointer clicks
    "点一下": "click",
    "单击": "click",
    "点这里": "click",
    "点击这里": "click",
    "双击": "double click",
    "双击这里": "double click",
    "点两下": "double click",
    "右键": "right click",
    "右键点击": "right click",
    "右键这里": "right click",
    "点右键": "right click",
}
_ZH_OPEN = re.compile(r"^(?:打开|切换到|切到)\s*(.+)$")
_ZH_OPEN_TASKY = re.compile(
    r"[，,。；;！？!?]|然后|并且|接着|再去|去查|去搜|去看|发消息|发送|输入|点击|新建|创建|删除|下载|导出|并|里|中的"
)
_ZH_KNOWN_APPS = frozenset(
    {
        "飞书",
        "微信",
        "企业微信",
        "钉钉",
        "备忘录",
        "日历",
        "邮件",
        "访达",
        "终端",
        "音乐",
        "照片",
        "提醒事项",
        "信息",
        "地图",
        "天气",
        "计算器",
        "系统设置",
        "文本编辑",
        "预览",
        "活动监视器",
        "快捷指令",
        "播客",
        "图书",
        "语音备忘录",
        "时钟",
        "无边记",
        "腾讯会议",
        "网易云音乐",
        "金山文档",
        "剪映",
        "百度网盘",
        "阿里云盘",
        "小红书",
        "抖音",
        "哔哩哔哩",
    }
)
_ZH_EXPLICIT_APP_SUFFIX = re.compile(r"(?:应用|软件|客户端|程序|app)$", re.I)
_ASCII_APP_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 .'&+-]{0,40}$")
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I)
# Common app shortcuts, English and Spanish, by exact phrasing only: anything
# longer ("find Jev on this page", "go back to the inbox") goes to the model.
# Each is one key chord, so nothing is typed and no text field is involved.
_SHORTCUT_PHRASES = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
        r"|abr[ea]\s+(?:la\s+)?barra\s+de\s+b[uú]squeda|buscar\s+en\s+(?:la|esta)\s+p[aá]gina"
    ),
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page|(?:ir\s+)?atr[aá]s|vuelve\s+atr[aá]s|volver(?:\s+atr[aá]s)?|regresar",
    "forward": r"go\s+forward|(?:ir\s+)?adelante|avanzar",  # a bare "forward" could mean an email
    "reload": (
        r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?"
        r"|(?:recarga|recargar|actualiza|actualizar)(?:\s+(?:la|esta)\s+p[aá]gina)?"
    ),
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab|(?:abr[ea]\s+)?(?:una\s+)?nueva\s+pesta[nñ]a",
    "undo": r"undo(?:\s+(?:that|it|this))?|deshac(?:er|e)(?:\s+eso)?",
}
_SHORTCUT = re.compile("^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$", re.I)
# These keys mean something else outside a browser: cmd+r is Run in Xcode and
# Reply in Mail, cmd+[ outdents in code editors, cmd+t opens the Fonts panel
# in Mail, cmd+f finds in the source, not on a page. They run locally only
# when the app input goes to is a known browser; anywhere else (or when the
# brain does not know the app) the phrase goes to the model. Undo is global.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})
# Browser app names as the clients report them (macOS localizedName, the
# Windows and Linux target's name), lowercased, without ".exe".
_BROWSER_NAMES = frozenset(
    {
        "chrome",
        "msedge",
        "edge",
        "arc",
        "orion",
        "zen",
        "zen browser",
        "duckduckgo",
        "librewolf",
        "tor browser",
        "mullvad browser",
        "waterfox",
        "floorp",
        "vivaldi",
        "sigmaos",
        "dia",
        "comet",
        "thorium",
        "yandex",
        "whale",
        "naver whale",
        "epiphany",
        "gnome web",
        "konqueror",
    }
)
# Families with channels and editions: "Google Chrome Canary", "Firefox
# Developer Edition", "Safari Technology Preview", "Microsoft Edge Beta".
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera)"
    r"(?:\s.*)?$"
)


def is_browser(app: str | None) -> bool:
    """True when `app` (a reported or target app name) is a known web browser."""
    if not isinstance(app, str):
        return False
    name = re.sub(r"\.exe$", "", app.strip().lower()).strip()
    return name in _BROWSER_NAMES or bool(_BROWSER_FAMILY.match(name))


def _shortcut_keys(name: str, platform: str | None) -> tuple[str, ...]:
    mac = resolve_platform(platform) == "macos"
    if name == "back":
        return ("cmd", "[") if mac else ("alt", "left")
    if name == "forward":
        return ("cmd", "]") if mac else ("alt", "right")
    key = {"find": "f", "reload": "r", "new_tab": "t", "undo": "z"}[name]
    return ("cmd" if mac else "control", key)


_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)


class InstantError(ValueError):
    """A matched command that cannot run here; the message is for the user."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | click | type | repeat
    text: str = ""  # open: the name; type: the text
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0  # repeat: 1 = again, 0.5 = a little more
    pages: float = 0.0  # scroll: signed pages (down > 0); plan() turns it into pixels of the frame


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "“" and s[-1] == "”":
        return s[1:-1]
    return None


def match(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `last_scroll` is (time, dx, dy) of the last scroll that ran in this
    session; "again" and "a little more" match only within 15 s of it.
    `platform` (session.create; None: the brain's own OS): zoom uses ctrl off macOS.
    `app` is the app input goes to (the target app, else the frontmost app
    the client reports; None: unknown). Find, back, forward, reload and new
    tab match only when it is a known browser (BROWSER_ONLY).
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    # Do this before stripping sentence punctuation: a final dot or ! may
    # belong to the address. Keep multi-part requests on the planner path.
    request = _POLITE.sub("", text.strip())
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")
    if match_open := re.fullmatch(r"open\s+(.+)", request, re.I):
        rest = match_open[1]
        quoted = _quoted(rest)
        if quoted is not None or not any(c.isspace() for c in rest):
            link = instant_link(quoted or rest)
            # A dictated sentence ends in a full stop: "Open Amazon.com."
            # Retry an unquoted bare name without one trailing period, and
            # keep the result only when it is an https link to a host with a
            # real TLD. Quoted addresses and anything with a path, query or
            # fragment keep the period, which may belong to the address.
            # App names win: "Notes." and "Safari.app." are no host, so they
            # stay app names below. The retry runs before accepting a
            # scheme-like reading ("example.org:8443." reads as a scheme).
            if (
                quoted is None
                and rest.endswith(".")
                and not any(c in rest for c in "/#?")
                and (link is None or not link.startswith("https://"))
            ):
                retry = instant_link(rest[:-1])
                if retry is not None and retry.startswith("https://"):
                    link = retry
            if link:
                return Intent("open", text=link)
    s = request.replace("’", "'").rstrip(" .!。！").strip()
    zh_candidate = _ZH_POLITE_PREFIX.sub("", s).strip()
    if zh_mapped := _ZH_COMMANDS.get(s) or _ZH_COMMANDS.get(zh_candidate):
        s = zh_mapped
    elif m_zh_open := _ZH_OPEN.fullmatch(zh_candidate):
        target = m_zh_open.group(1).strip()
        target_quoted = _quoted(target)
        raw_target = target_quoted or target
        if target_quoted is not None or not any(c.isspace() for c in raw_target):
            link = instant_link(raw_target)
            if link:
                return Intent("open", text=link)
        explicit_app = bool(_ZH_EXPLICIT_APP_SUFFIX.search(raw_target))
        name = _ZH_EXPLICIT_APP_SUFFIX.sub("", raw_target).strip()
        is_known_or_explicit = (
            name in _ZH_KNOWN_APPS
            or bool(_ASCII_APP_NAME.match(name))
            or (explicit_app and name not in {"这个", "那个", "它"})
        )
        if (
            name
            and is_known_or_explicit
            and len(name) <= MAX_OPEN_CHARS
            and len(name.split()) <= 3
            and not _ZH_OPEN_TASKY.search(name)
            and not _ARTICLE.match(name)
            and not _TASKY.search(name)
            and _OPEN_NAME.match(name)
        ):
            return Intent("open", text=name)
    if not s:
        return None
    low = s.lower()
    # Split the verb on any whitespace run, not just a literal space: pasted
    # or dictated text may carry a tab or nonbreaking space after the verb
    # ("press\tcmd+t"), which must not send the command to the model (#422).
    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    # Quoted words are text to act on, never a shortcut ("search 'undo'").
    if not any(q in s for q in "\"'“”‘«»"):
        # Dictation and some keyboards send decomposed accents ("atra" plus a
        # combining acute), which the phrases below never match. Normalise
        # only this copy: the text that gets typed must stay as it was sent.
        m = _SHORTCUT.match(unicodedata.normalize("NFC", low).lstrip("¡¿").strip())
        if m and m.lastgroup:
            if m.lastgroup in BROWSER_ONLY and not is_browser(app):
                # Not here, and not as anything else either: "open the find
                # bar" must not become `open "find bar"`.
                return None
            return Intent("press", keys=_shortcut_keys(m.lastgroup, platform))

    if verb == "type" and rest:
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task
            # ("type a reply to Anna" goes to the model; quote it to type it).
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb == "open" and rest:
        named_kind = re.search(r"\s(?:app|application|folder)$", rest, re.I)
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s(app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\sfolder$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
            or name.lower() in _OPEN_BARE_KIND
        ):
            return None
        if (
            not named_kind
            and "/" not in name
            and not name.startswith("~")
            and " ".join(name.lower().split()) not in {"messages", "phone link"}
            and _OPEN_UI_OBJECT.search(name)
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _PAGE_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        n = _NUM.get(m.group(3)) or int(m.group(3))
        if not 1 <= n <= MAX_PAGES:
            return None
        return Intent("scroll", pages=float(sign * n))

    m = _PAGE_KEY.match(low)
    if m:
        return Intent("scroll", pages=1.0 if m.group(1) == "down" else -1.0)

    if _ANOTHER_PAGE.match(low):
        if last_scroll is not None and now is not None:
            t, dx, dy = last_scroll
            if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
                return Intent("repeat", dx=dx, dy=dy)
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None  # a bare "another" means nothing without a scroll just before
        return Intent("scroll", pages=1.0)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1) == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        shortcut = "cmd" if resolve_platform(platform) == "macos" else "control"  # ctrl on Windows and Linux
        return Intent("press", keys=(shortcut, "=") if m.group(1) == "in" else (shortcut, "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        keys = parse_combo("+".join(words))
        if keys is None:
            return None
        return Intent("press", keys=tuple(keys))

    m = _CLICK.match(low)
    if m:
        modifier = m.group(1)
        if modifier == "double":
            return Intent("click", count=2)
        if modifier == "right":
            return Intent("click", button="right")
        return Intent("click")

    m = _REPEAT.match(low)
    if m and last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            return Intent("repeat", dx=dx, dy=dy, scale=0.5 if m.group(2) else 1.0)
    return None


def _scaled(v: int, k: float) -> int:
    """`v` times `k`, at least one 40 px line, same direction."""
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def plan(intent: Intent, width: int, height: int, pointer: tuple[int, int] | None = None) -> list[str]:
    """Command lines for `intent` on a frame of `width` x `height` pixels.

    `pointer` is the user's pointer in that frame's pixels, or None when it
    is unknown or outside the frame. Scrolls land at the pointer when known
    (the pointer then does not jump), else at the frame centre. A click
    needs the pointer.
    """
    if width <= 0 or height <= 0:
        raise InstantError("no screen frame yet")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k == "scroll":
        dy = intent.dy
        if intent.pages:
            dy = int(math.copysign(max(NOTCH_PX, round(abs(intent.pages) * height * PAGE_FRACTION)), intent.pages))
        return [f"scroll {x} {y} {intent.dx} {dy}"]
    if k == "repeat":
        return [f"scroll {x} {y} {_scaled(intent.dx, intent.scale)} {_scaled(intent.dy, intent.scale)}"]
    if k == "press":
        return ["press " + "+".join(intent.keys)]
    if k == "type":
        return ["type " + quote(intent.text)]
    if k == "open":
        if error := link_error(intent.text):
            raise InstantError(error)
        if len(intent.text) > MAX_LINK_CHARS:
            raise InstantError(f"open address exceeds {MAX_LINK_CHARS} characters")
        return ["open " + quote(intent.text)]
    if k == "click":
        if pointer is None:
            raise InstantError(
                "Point at what to click, then hold the talk keys and say “click”: "
                "the pointer is not over the screen StarDive sees."
            )
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    raise InstantError(f"unknown instant command {k!r}")


def pointer_in_frame(gx: float, gy: float, frame, displays: dict) -> tuple[int, int] | None:
    """Global Quartz point -> pixels of `frame`, or None when outside it.

    A cropped frame (target-app capture) carries `region` [x, y, w, h] in
    global points; a whole-display frame maps through its display's origin
    and size from `session.create`.
    """
    if not (isinstance(gx, (int, float)) and isinstance(gy, (int, float)) and math.isfinite(gx) and math.isfinite(gy)):
        return None
    region = frame.meta.get("region")
    if isinstance(region, list) and len(region) == 4 and all(isinstance(v, (int, float)) for v in region):
        ox, oy, w_pt, h_pt = region
    else:
        d = displays.get(frame.meta.get("display"))
        if not d:
            return None
        try:
            ox, oy = float(d["origin"][0]), float(d["origin"][1])
            w_pt, h_pt = float(d["width_pt"]), float(d["height_pt"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    if not (w_pt > 0 and h_pt > 0):
        return None
    lx, ly = gx - ox, gy - oy
    if not (0 <= lx < w_pt and 0 <= ly < h_pt):
        return None
    return int(lx * frame.width / w_pt), int(ly * frame.height / h_pt)
