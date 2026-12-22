"""A single, explicit objective for the classic 4 x 4 board."""

import re
import unicodedata

from . import Strategy, merge_search
from .merge_board import Board, read_board

# A classifier can decline a request, but cannot expand it. Keep the local
# permission narrow, including for ASR punctuation and spoken digits.
_DIGITS = r"(?:2048|二[零〇]四八|两千零四十八|二千零四十八)"
_GAME = rf"(?:这[一]?[局个盘]|当前(?:这局|的)?|这个)?(?:{_DIGITS})?(?:游戏|小游戏)?"
_GOAL = re.compile(
    rf"(?:请|麻烦)?(?:你)?(?:帮我|给我|替我|帮忙)?(?:自动|直接|一直|继续|在后台|后台)*(?:把|将)?"
    rf"(?:(?:玩|打)?{_GAME}(?:玩到|打到|合到|合成到?|合出|拼出|玩出|赢到){_DIGITS}(?:方块|为止)?"
    rf"|(?:玩|打){_GAME}(?:直到|一直到|直至)(?:合成|合出|拼出){_DIGITS}(?:方块|为止)?"
    rf"|(?:打通|通关|赢下|赢得|打赢)(?:这局|当前的)?{_DIGITS}(?:游戏)?"
    rf"|(?:玩|打)?(?:这局|这一局|当前这局)?{_DIGITS}(?:直到|一直)?(?:通关|获胜|玩到赢|玩到通关|打通关|玩通关))"
    r"(?:吧|谢谢)?"
)
_ENGLISH = re.compile(
    r"(?:please )?(?:win (?:this (?:game of )?)?2048|play (?:this (?:game of )?)?2048 until "
    r"(?:(?:you |we )?win|(?:you )?(?:reach|make|get) (?:the )?2048(?: tile)?))"
)


def requested(text: str) -> bool:
    clean = unicodedata.normalize("NFKC", text).strip().lower().rstrip("。!.")
    return bool(_GOAL.fullmatch(re.sub(r"[\s,、]+", "", clean)) or _ENGLISH.fullmatch(" ".join(clean.split())))


def _verified(old: Board, move: str, new: Board) -> bool:
    return (
        old.geometry == new.geometry
        and merge_search.verified(old.cells, move, new.cells)
        and new.score == old.score + merge_search.slide(old.cells, move)[1]
    )


def _result(board: Board) -> str | None:
    if max(board.cells) >= 2048:
        return f"已看到 2048 方块，当前得分 {board.score}。"
    return None


MERGE = Strategy[Board](
    name="merge_2048",
    requested=requested,
    read=read_board,
    choose=lambda board: merge_search.choose(board.cells),
    verified=_verified,
    result=_result,
    instructions="请在独立窗口打开 classic.play2048.co，关闭弹窗并完整显示一局棋盘，选择仅共享该应用和后台模式。",
    max_steps=1300,
    max_seconds=1200,
)
