"""One task, one local window proof. No application-wide AX table for screen sharing."""

from __future__ import annotations

import re
import uuid

from ..brain.completion import (
    directory_names,
    folder_shortcut,
    navigation_target,
    result_only_navigation,
    spoken_folder,
)
from ..commands import quote
from ..elements import parse_table


def names_for(task):
    spoken = spoken_folder(task)
    raw = spoken.literal if spoken else navigation_target(task)
    if not raw:
        return []
    names = directory_names(raw)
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
        selected = getattr(self.brain, "chosen_control", None)
        if selected and selected.role == "folder" and "directory_names" in fields:
            fields["directory_choice"] = selected.uid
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
        # Older background clients map open to a process-wide menu. Only the
        # new client can open an exact local directory without taking focus.
        native = not b.cfg.background or (
            "ax.directory.local" in self.s.capabilities and self.s.owner and self.s.current in self.s.user_tasks
        )
        gesture = "open" if result_only_navigation(b.task) and native else "double"
        if folder_shortcut(b.task):
            gesture = "shortcut"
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
                # Native rows already use the captured frame. A model grid would
                # round the hit twice and break the exact command bound to the token.
                x, y = table.center(1, "pixels")
                if b.cfg.guide:
                    label = "选中后按 ⌘O" if gesture == "shortcut" else "双击此文件夹"
                    self.lines = [f"point {x} {y} {quote(label)}", f"say {quote(label + '，打开后核对窗口标题。')}"]
                else:
                    self.lines = [f"click {x} {y}", "press cmd+o"] if gesture == "shortcut" else [f"double {x} {y}"]
                    if b.cfg.dry_run:
                        self.lines.append('done "已预演打开步骤，未操作文件夹。"')
                return
        if (
            status in ("ambiguous", "missing")
            and "ax.controls" in self.s.capabilities
            and self.s.owner
            and self.s.current in self.s.user_tasks
        ):
            from .controls import ask, folder_options

            if options := folder_options(reply.get("directory_options")):
                ask(self.s, options)
        if (
            status == "missing"
            and not b._named_folder
            and gesture != "shortcut"
            and not getattr(b, "chosen_control", None)
            and not getattr(self.s, "control_question", None)
        ):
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
                if status == "opened" and self.valid():
                    return True
                contradicted |= status == "pending"
                missing |= status == "missing"
            frame = await b.ring.wait_for(lambda f, seq=frame.seq: f.seq > seq, max(0, deadline - b.clock.now()))
        return None if missing and not contradicted and self.valid() else False
