"""Per-utterance observations for the next model request. Never synthesize input."""

from __future__ import annotations

from dataclasses import dataclass

from .dsl import ActionCommand
from .vision import TileDiffDetector


@dataclass
class TaskProgress:
    """Track only repeated observations, never command text or a completion guess."""

    waits: int = 0
    scrolls: int = 0
    direction: tuple[int, int] | None = None
    last_delta: tuple[int, int] = (0, 0)
    wait_source: bytes | None = None

    def observe(self, action: ActionCommand | None, jpeg: bytes) -> None:
        self.wait_source = jpeg if action and action.verb == "wait" else None
        if self.wait_source is None:
            self.waits = 0
        if action is None or action.verb != "scroll":
            self.direction = None
            self.scrolls = 0
            return
        dx, dy = action.args["dx"], action.args["dy"]
        direction = ((dx > 0) - (dx < 0), (dy > 0) - (dy < 0))
        self.scrolls = self.scrolls + 1 if direction == self.direction else 1
        self.direction = direction
        self.last_delta = (dx, dy)

    def limit_message(self) -> str:
        detail = ""
        if self.wait_source is not None:
            detail = "，最后在等待画面更新"
        elif self.scrolls:
            detail = f"，最后连续滚动了 {self.scrolls} 次"
        return f"本轮已到步数上限{detail}，尚未确认任务完成。请告诉我接下来要做哪一步。"

    def next_hint(self, jpeg: bytes) -> str:
        before, self.wait_source = self.wait_source, None
        if before is not None:
            changed = False
            if before != jpeg:
                # Do not disturb the live detector's pending wait or settling clock.
                detector = TileDiffDetector()
                detector.feed(before, 0)
                changed, _, _ = detector.feed(jpeg, 0)
            self.waits = 0 if changed else self.waits + 1
        if self.waits and self.waits % 3 == 0:
            return (
                f"连续等待 {self.waits} 次，未见明显画面变化。重新查看当前画面，核对原目标。"
                "如无加载迹象，换一条有依据的路径或说明卡点。不要重放结果不明的操作。"
            )
        if self.scrolls and self.scrolls % 3 == 0:
            dx, dy = self.last_delta
            return (
                f"同向连续滚动 {self.scrolls} 次。上次请求 DX={dx} DY={dy} 像素。"
                "对照画面检查实际位移。若需长距离移动且进展很小，调整像素步长。"
                "内容移动不代表已经到底或翻页。核对页码和可见的导航控件，无法判断时请询问用户。"
            )
        return ""
