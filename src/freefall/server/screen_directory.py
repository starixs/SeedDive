"""One task, one local window proof. No application-wide AX table for screen sharing."""

from __future__ import annotations

import re
import uuid

from ..brain.completion import folder_shortcut, navigation_target, result_only_navigation, spoken_folder
from ..commands import quote
from ..elements import parse_table


def names_for(task):
    if spoken := spoken_folder(task):
        if not spoken.name:
            return []
        names = [spoken.name, spoken.literal]
        if spoken.demonstrative:
            # Both the demonstrative and the folder suffix can be literal.
            names += [spoken.demonstrative + n for n in (spoken.name, spoken.literal)]
        return list(dict.fromkeys(names))
    raw = navigation_target(task)
    if not raw:
        return []
    name = raw.removesuffix("文件夹").strip()
    if raw.endswith("文件夹"):
        name = name.removesuffix("的").strip()
    name = re.sub(r"^folder\s+(?:named\s+)?", "", name.removeprefix("名为"), flags=re.I)
    if len(name) >= 2 and (name[0], name[-1]) in [("「", "」"), ("“", "”"), ('"', '"')]:
        names = [name[1:-1]]
    else:
        names = [name]
        if name.startswith(("那个", "这个")) and len(name) > 2:
            names.append(name[2:])
        if raw != name:
            names.append(raw)
    return [n for n in names if n and len(n) <= 255 and "/" not in n and n.isprintable()]


class ScreenDirectory:
    def __init__(self, brain):
        self.brain = brain
        self.s = brain.executor.s
        self.scope = self.current_scope()
        self.token = None
        self.lines = []

    def current_scope(self):
        s = self.s
        return (s.mode, s.capture_mode, s.target_app, s._frame_generation, s.job, s.current)

    def valid(self):
        return (
            self.current_scope() == self.scope
            and not self.s._closed
            and not self.brain._stopping()
            and not self.brain._frames_held_now()
        )

    async def query(self, frame, timeout, **fields):
        if not self.valid():
            return {}, "stale"
        key = "dir_" + uuid.uuid4().hex
        reply = await self.s.request(key, "ax.query", timeout, query_id=key, directory_frame=frame.seq, **fields)
        if not self.valid() or not isinstance(reply, dict) or reply.get("frame") != [frame.width, frame.height]:
            return {}, "stale"
        status = reply.get("directory_status")
        if status not in ("ready", "missing", "ambiguous", "blocked", "stale", "opened", "pending", "not_front"):
            status = "stale"
        self.brain._progress(check="screen_directory", frame=frame.seq, reason=status)
        return reply, status

    async def prepare(self, frame, names):
        b = self.brain
        # A menu command addresses the whole process. Multiple windows can
        # share it. Bind background input to the proven row from the start.
        gesture = "open" if result_only_navigation(b.task) and not b.cfg.background else "double"
        if folder_shortcut(b.task):
            gesture = "shortcut"
        # AXQuery can carry at most three names. A partial set cannot prove uniqueness.
        if len(names) > 3:
            self.lines = ['say "请重新说完整指令，用“名为…的文件夹”说出全名。指定了窗口时，请带上应用和位置。"']
            return
        fields = {}
        spoken = spoken_folder(b.task)
        if spoken and spoken.side:
            if "ax.directory.window" not in self.s.capabilities:
                self.lines = ['say "当前客户端无法核对窗口位置，请只显示目标窗口并重新指定文件夹。"']
                return
            fields["directory_side"] = spoken.side
            if spoken.app:
                fields["directory_app"] = spoken.app
        reply, status = await self.query(frame, 2.0, directory_names=names, directory_gesture=gesture, **fields)
        token = reply.get("directory_token")
        if status == "ready" and isinstance(token, str) and re.fullmatch(r"dir_[a-zA-Z0-9-]{1,60}", token):
            try:
                table = parse_table(
                    dict(table=token, frame_seq=frame.seq, frame=reply["frame"], elements=reply.get("elements"))
                )
            except ValueError:
                table = None
            if (
                table
                and len(table) == 1
                and (row := table.get(1))
                and row["role"] == "AXTextField"
                and row.get("enabled") is not False
            ):
                self.token = token
                x, y = table.center(1, b.space)
                if b.cfg.guide:
                    label = "选中后按 ⌘O" if gesture == "shortcut" else "双击此文件夹"
                    self.lines = [f"point {x} {y} {quote(label)}", f"say {quote(label + '，打开后核对窗口标题。')}"]
                else:
                    self.lines = [f"click {x} {y}", "press cmd+o"] if gesture == "shortcut" else [f"double {x} {y}"]
                    if b.cfg.dry_run:
                        self.lines.append('done "已预演打开步骤，未操作文件夹。"')
                return
        if status == "missing" and not b._named_folder and gesture != "shortcut":
            return
        message = {
            "ambiguous": "找到多个匹配项，请指出要操作的窗口或文件夹。",
            "not_front": "请先把目标窗口切到前台，再告诉我。",
            "blocked": "目标被遮挡或无法安全操作，请让它完整显示。",
            "missing": "没有找到匹配的可见文件夹，请确认名称并显示目录列表。",
        }.get(status, "目标窗口已变化或暂时无法核对，请确认当前窗口。")
        self.lines = ["say " + quote(message)]

    async def opened(self) -> bool | None:
        """Only missing evidence on the bound window permits visual verification."""
        if trace := getattr(self.brain.executor, "voice_trace", None):
            trace("verify")
        missing = False
        contradicted = False
        b = self.brain
        deadline = b.clock.now() + b.cfg.app_response_timeout_s
        frame = b.ring.newest()
        while self.valid() and frame and (remaining := deadline - b.clock.now()) > 0:
            if b._seq_at_mutation is not None and frame.seq > b._seq_at_mutation and b._navigation_changed():
                reply, status = await self.query(frame, remaining, directory_token=self.token)
                if reply.get("directory_token") != self.token or status not in ("opened", "pending", "missing"):
                    return False
                if reply.get("_directory_received_at", b.clock.now()) >= deadline:
                    return False
                if status == "opened" and self.valid():
                    return True
                contradicted |= status == "pending"
                missing |= status == "missing"
            frame = await b.ring.wait_for(lambda f, seq=frame.seq: f.seq > seq, max(0, deadline - b.clock.now()))
        return None if missing and not contradicted and self.valid() else False
