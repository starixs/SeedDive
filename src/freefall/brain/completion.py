"""Bound observation waits for a single visual navigation request."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..commands import element_name, element_role
from ..elements import MAX_ELEMENTS, ElementTable


_POLITE = r"(?:请帮我|请你|请|帮我|麻烦你?(?:帮我)?)?(?:再)?"
_OPEN = _POLITE + r"(?:打开|点开|进入|open\s+)"
_BA_OPEN = _POLITE + r"把(.+?)(?:打开|点开)(?:一下)?。?"


@dataclass(frozen=True)
class SpokenFolder:
    name: str
    literal: str
    side: str | None = None
    app: str | None = None


def spoken_folder(task: str) -> SpokenFolder | None:
    """Extract constraints only from a single explicit operation, never an action sequence."""
    words = re.sub(r"^(?:请帮我|帮我|请|麻烦你)?", "", task.strip()).removesuffix("。")
    window = re.fullmatch(
        r"(?:打开|进入)(?:在)?([左右上下])(?:边|面|侧|方)?(?:的)?(?:那个|这个)?"
        r"([^，,。！？；\n]{0,100}?)窗口(?:里面|里|中|内|[，,]里面|[，,]里)(?:的)?(?:那个|这个)?(.+)",
        words,
    )
    side = app = None
    if window:
        direction, application, name = window.groups()
        side = {"左": "left", "右": "right", "上": "top", "下": "bottom"}[direction]
        app = application.strip() or None
    else:
        inverted = re.fullmatch(r"把(?:那个|这个)?(?:…+|\.{2,}|[，,])\s*(.+文件夹)打开", words)
        if not inverted:
            return None
        name = inverted[1]
    literal = name.strip()
    name = literal.removesuffix("文件夹").strip()
    if (
        not name
        or len(name) > 250
        or re.search(r"然后|接着|再|并|之后|等待|直到|[，,;；。！？?!/\n]|^(?:它|那个|这个|刚才那个|旁边那个)$", name)
    ):
        return None
    return SpokenFolder(name, literal, side, app)


def navigation_target(task: str) -> str | None:
    if spoken := spoken_folder(task):
        return spoken.name + "文件夹"
    # Opt in only for simple requests. A delay, condition or second step is
    # part of the user's instructions, never an optional observation wait.
    m = re.fullmatch(_OPEN + r"(.+?)。?", task.strip(), re.I)
    if not m:
        m = re.fullmatch(_BA_OPEN, task.strip())
        if m and re.search(r"和|或|都|一起|[、]|不要|别|如果|打开|点开", m[1]):
            return None
    if not m:
        m = re.fullmatch(_POLITE + r"(?:双击|double[- ]click\s+)(.+?)。?", task.strip(), re.I)
    if not m:
        m = re.fullmatch(
            r"(?:选中|选择|select\s+)(.+?)(?:[，, ]*然后按|,? then press)\s*(?:command|cmd|⌘)\s*\+?\s*o[。.]?",
            task.strip(),
            re.I,
        )
    if not m:
        return None
    name = m[1].strip()
    if name.endswith("文件夹吧"):
        name = name[:-1]
    if re.fullmatch(r"(?:一下\s*)?(?:它|这一个|那一个|这个|那个)?", name.removesuffix("文件夹").strip()):
        return None
    if re.search(
        r"等|秒|分钟|延迟|再|然后|接着|之后|并|后|直到|[，,;；。！？?!\n]|"
        r"\b(?:wait|after|then|and|until|for|seconds?|minutes?)\b",
        name,
        re.I,
    ):
        return None
    return name or None


def result_only_navigation(task: str) -> bool:
    """Only plain open/enter requests allow a native equivalent gesture."""
    return navigation_target(task) is not None and bool(
        re.match(_OPEN, task.strip(), re.I) or re.fullmatch(_BA_OPEN, task.strip())
    )


def folder_shortcut(task: str) -> bool:
    """For an already parsed navigation request, keep an explicit shortcut in every mode."""
    return bool(re.match(r"(?:选中|选择|select\s+)", task.strip(), re.I))


def folder_demo(row: int, point: tuple[int, int], *, guide: bool, shortcut: bool, chinese: bool) -> list[str]:
    """Display a proven row without interpolating an untrusted filename into commands."""
    if guide:
        if shortcut:
            label = "选中后按 ⌘O" if chinese else "Select, then press ⌘O"
        else:
            label = "双击此文件夹" if chinese else "Double-click this folder"
        check = "打开后核对窗口标题。" if chinese else "Check the window title after opening."
        return [f'point #{row} "{label}"', f'say "{label}。{check}"' if chinese else f'say "{label}. {check}"']
    steps = [f"press #{row}", "press cmd+o"] if shortcut else [f"double {point[0]} {point[1]}"]
    summary = "已预演打开步骤，未操作文件夹。" if chinese else "Preview only. The folder was not opened."
    return [*steps, f'done "{summary}"']


def _listing(table: ElementTable) -> tuple[list[dict], str]:
    elements = list(table.elements.values())
    # macOS reports the permanent window-sharing titlebar control in
    # a dialog layer even when the list is unobstructed.
    if table.truncated:
        return [], "table_truncated"
    if any(
        el.get("layer")
        and not (
            el["layer"] == "dialog"
            and element_role(el) == "button"
            and element_name(el) == "WindowSharingSessionButton"
        )
        for el in elements
    ):
        return [], "overlay"
    # A directory list has an item-count status bar. Avoid treating text
    # in a document, browser tab, menu or confirmation sheet as a title.
    if sum(element_name(el) == "statusBarText" for el in elements) != 1:
        return [], "list_missing"
    return elements, ""


def _row(elements: list[dict], name: str) -> list[dict]:
    return [el for el in elements if element_role(el) == "textfield" and el.get("value") == name]


def _spoken_name(name: str) -> str:
    # Preserve word boundaries and extensions. Speech transcripts can insert a
    # space at the boundary between Han characters and a Latin product name.
    name = unicodedata.normalize("NFC", name).lower()
    return re.sub(r"(?<=[一-鿿]) +(?=[a-z])|(?<=[a-z]) +(?=[一-鿿])", "", name)


def _header(elements: list[dict]) -> dict | None:
    labels = [el for el in elements if element_role(el) == "statictext" and el.get("value")]
    if not labels:
        return None
    first = min(labels, key=lambda el: el["y"])
    # Require a single header above the column names.
    if sum(el["y"] < first["y"] + first["h"] for el in labels) != 1:
        return None
    return first


@dataclass(frozen=True)
class ListRow:
    name: str
    title_y: int
    width: int
    height: int
    parent: str

    def row_id(self, table: ElementTable) -> int:
        # Call only after resolution has established uniqueness.
        return next(
            n for n, el in table.elements.items() if element_role(el) == "textfield" and el.get("value") == self.name
        )

    def same_row(self, source: ElementTable, latest: ElementTable) -> bool:
        # The list's status text and element numbers can refresh while a
        # decision is pending. Match the unique item in each snapshot.
        original = source.elements[self.row_id(source)]
        current = latest.elements[self.row_id(latest)]
        return all(original.get(k) == current.get(k) for k in ("x", "y", "w", "h", "role", "id", "enabled"))

    def contains(self, table: ElementTable, args: dict) -> bool:
        n = self.row_id(table)
        if "el" in args:
            return args["el"] == n and args["table"] == table.table
        row = table.elements[n]
        return row["x"] <= args["x"] < row["x"] + row["w"] and row["y"] <= args["y"] < row["y"] + row["h"]


@dataclass(frozen=True)
class FolderGoal(ListRow):
    @classmethod
    def from_table(cls, task: str, table: ElementTable) -> FolderGoal | None:
        return cls.resolve(task, table)[0]

    @classmethod
    def resolve(cls, task: str, table: ElementTable | None) -> tuple[FolderGoal | None, str]:
        goal, issue = selection_target(task, table, allow_file=False)
        return goal if isinstance(goal, FolderGoal) else None, issue

    def matches(self, table: ElementTable) -> bool:
        elements, _ = _listing(table)
        header = _header(elements)
        return bool(
            table.fits(self.width, self.height)
            and header
            and header["value"] == self.name
            and abs(header["y"] - self.title_y) <= 2
            and not _row(elements, self.name)
        )


def _explicit_folder(raw: str) -> bool:
    return raw.endswith("文件夹") or bool(re.match(r"folder\s+", raw.removeprefix("名为"), re.I))


def explorer_target(app: str | None) -> bool:
    return (app or "").casefold() in {"explorer", "explorer.exe"}


@dataclass(frozen=True)
class ExplorerGoal(FolderGoal):
    """Private Windows UIA evidence. An identical basename alone never confirms a transition."""

    child: str

    def row_id(self, table: ElementTable) -> int:
        return next(n for n, el in table.elements.items() if el.get("id") == "explorer-child-" + self.child)

    def matches(self, table: ElementTable) -> bool:
        header = _explorer_header(table)
        return bool(
            table.fits(self.width, self.height)
            and header
            and header["id"] == "explorer-dir-" + self.child
            and header.get("title") == self.name
        )


def _explorer_header(table):
    if table.truncated or any(el.get("dialog") or el.get("layer") for el in table.elements.values()):
        return None
    bars = [
        el
        for el in table.elements.values()
        if element_role(el) == "text" and re.fullmatch(r"explorer-dir-[0-9a-f]{16}", el.get("id") or "")
    ]
    return bars[0] if len(bars) == 1 else None


def _explorer_goal(table, header, name, quoted):
    rows = [el for el in table.elements.values() if element_role(el) == "row" and el.get("title")]
    matches = [el for el in rows if el["title"] == name]
    if not matches and not quoted:
        matches = [el for el in rows if _spoken_name(el["title"]) == _spoken_name(name)]
    if len(matches) != 1:
        return None, "target_ambiguous" if matches else "target_missing"
    row = matches[0]
    if row.get("enabled") is False:
        return None, "target_disabled"
    ident = row.get("id") or ""
    if not re.fullmatch(r"explorer-child-[0-9a-f]{16}", ident):
        return None, "folder_kind_missing"
    if sum(el.get("id") == ident for el in table.elements.values()) != 1:
        return None, "target_ambiguous"
    return ExplorerGoal(
        row["title"], header["y"], table.width, table.height, header["id"], ident.removeprefix("explorer-child-")
    ), ""


def _requested_name(raw: str) -> tuple[str, bool]:
    name = raw
    if name.endswith("文件夹"):
        name = name.removesuffix("文件夹").removesuffix("的").strip()
    name = name.removeprefix("名为")
    name = re.sub(r"^folder\s+(?:named\s+)?", "", name, flags=re.I)
    quoted = False
    for left, right in (("「", "」"), ("“", "”"), ('"', '"')):
        if name.startswith(left) and name.endswith(right):
            quoted = True
            name = name[1:-1]
            break
    return name, quoted


def directory_names(raw: str) -> list[str]:
    """Keep literal alternatives so a speech simplification cannot hide a conflict."""
    name, quoted = _requested_name(raw)
    if quoted:
        return [name]
    simpler = re.sub(r"^(?:一下\s*)?(?:(?:那个|这个)\s*)?", "", name)
    if _explicit_folder(raw):
        simpler = re.sub(r"\s*的?(?:那个|这个)$", "", simpler)
        simpler = re.sub(r"^(?:叫做|名字叫|名为)\s*", "", simpler)
    simpler = re.sub(r"(?<=[一-鿿]) +(?=[一-鿿])", "", simpler)
    return list(dict.fromkeys(n for n in (name, simpler, raw) if n))


def _requested_rows(raw: str, elements: list[dict]) -> tuple[str, list[dict], bool]:
    name, quoted = _requested_name(raw)
    variants = directory_names(raw)
    if _explicit_folder(raw) and not quoted and any(n not in (name, raw) for n in variants):
        # A demonstrative can be part of the actual name. Keep both spellings
        # for the uniqueness and truncated-list checks.
        candidates = {_spoken_name(n) for n in variants}
        matches = [
            el
            for el in elements
            if element_role(el) == "textfield"
            and isinstance(el.get("value"), str)
            and _spoken_name(el["value"]) in candidates
        ]
        return name, matches, False
    rows = _row(elements, name)
    exact = bool(rows)
    if not rows and not quoted:
        key = _spoken_name(name)
        rows = [
            el
            for el in elements
            if element_role(el) == "textfield" and isinstance(el.get("value"), str) and _spoken_name(el["value"]) == key
        ]
    return name, rows, exact


def _folder_kind(elements: list[dict], row: dict) -> bool:
    return any(
        element_role(el) == "statictext"
        and el.get("value") in ("文件夹", "Folder", "檔案夾")
        and el["x"] > row["x"]
        and abs(el["y"] - row["y"]) < row["h"] / 2
        for el in elements
    )


def unresolved_folder(task: str, table: ElementTable | None, issue: str) -> bool:
    """Only use incomplete evidence to stop. It can never identify a row to act on."""
    if not table or issue not in ("table_truncated", "target_ambiguous") or not result_only_navigation(task):
        return False
    raw = navigation_target(task)
    elements = list(table.elements.values())
    header = _header(elements)
    if not raw or not header:
        return False
    # When the client caps a list, the bottom status bar itself can be cut.
    bars = sum(element_name(el) == "statusBarText" for el in elements)
    if bars != 1 and not (bars == 0 and table.truncated and len(table) == MAX_ELEMENTS):
        return False
    _, rows, _ = _requested_rows(raw, elements)
    return any(header["y"] + header["h"] <= row["y"] and _folder_kind(elements, row) for row in rows)


def selection_target(task: str, table: ElementTable | None, *, allow_file: bool) -> tuple[ListRow | None, str]:
    """Return only fixed diagnostic labels alongside the private goal."""
    if table is None:
        return None, "table_missing"
    raw = navigation_target(task)
    if not raw:
        return None, "not_navigation"
    if bar := _explorer_header(table):
        return _explorer_goal(table, bar, *_requested_name(raw))
    folder_required = _explicit_folder(raw)
    elements, issue = _listing(table)
    if issue:
        return None, issue
    header = _header(elements)
    if not header:
        return None, "header_ambiguous"
    name, rows, exact = _requested_rows(raw, elements)
    if not name or header["value"] == name or (raw != name and _row(elements, raw)):
        return None, "target_ambiguous"
    if len(rows) != 1:
        return None, "target_ambiguous" if rows else "target_missing"
    row = rows[0]
    # All later checks use the exact spelling from the current list.
    name = row["value"]
    if name == header["value"]:
        return None, "target_ambiguous"
    if row.get("enabled") is False:
        return None, "target_disabled"
    if not _folder_kind(elements, row):
        # A verified file selection can authorize ⌘O, never a folder
        # transition. Do not infer a file from a fuzzy match or drop an
        # explicit folder qualifier.
        if allow_file and exact and not folder_required:
            return ListRow(name, header["y"], table.width, table.height, header["value"]), ""
        return None, "folder_kind_missing"
    return FolderGoal(name, header["y"], table.width, table.height, header["value"]), ""
