"""Cache-first Append-Only context manager and 4-table SQLite cold memory store.

Follows the Skydive memory & caching design:
1. Frozen static System Prompt at message 0 (zero volatile fields in prefix).
2. Append-Only turns during active window to maximize cloud Prefix Cache hits.
3. Watermark compaction: flushes progress into structured `tasks` + VFS `files`
   notes and opens a clean new window retaining only [System Prompt, Task/VFS
   index, last 1-3 hot frames].
4. Local SQLite cold store with 4 tables (`tasks`, `files`, `history_items`,
   `history_blobs` capped at 8 MiB per blob) supporting lazy recall by step_id.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .vision import ScaledFrame

MAX_BLOB_BYTES = 8 * 1024 * 1024  # 8 MiB per local blob

DEFAULT_SYSTEM_PROMPT = """\
You are Skydive, a real-time desktop control agent.
Reply ONLY with raw plain-text single-line DSL commands. Never output XML tags (like <seed:tool_call> or <click>), never output markdown, JSON, or explanations.

Available commands (coordinates X Y are integers on 0-1000 normalized screen grid, origin top-left):
- click X Y
- double_click X Y
- right_click X Y
- move X Y
- drag X1 Y1 X2 Y2
- scroll X Y DX DY
- type TEXT
- key COMBO
- wait MS
- inspect
- ask QUESTION
- note TEXT
- load_history STEP_ID
- draw_box X Y W H LABEL
- draw_label X Y TEXT
- clear
- done REASON

Operating rules:
1. Listen to user audio or read user text and inspect the attached screen frame(s). All coordinates X Y MUST be integers on the normalized 0-1000 grid (0,0 top-left; 1000,1000 bottom-right), regardless of image resolution.
2. If the user corrects themselves mid-sentence (e.g. "不对", "哦不", "改成", "不要X，点Y"), strictly obey the final corrected target and never click the discarded target.
3. If the target is genuinely ambiguous — such as a bare pronoun with nothing selected, multiple items sharing the same spoken/phonetic name (e.g. a folder whose name ends in a format word vs an actual file with that extension), or multiple contacts sharing a name without a qualifier — do NOT guess or click. Output `ask ...` listing the distinguishing options.
4. If the target is uniquely identified (by explicit file/object type, by an existing highlighted selection when referring to the selected item, or by a unique qualifier/role), act directly without unnecessary questions.
5. In file-list views, "open" ("打开") requires `double_click X Y` (or `key cmd+o` / `key enter` on a selected row); a single `click` only selects the row. Before `type`, always `click` the target input box first unless it is visibly focused.
6. Never emit `done` in the same response as an unverified UI action (`click`, `double_click`, `type`, `key`). Execute the action first, inspect the next frame to visually confirm every requested effect (opened content/viewer, dropdown selection, typed text, save confirmation), and only then output `done REASON`.
7. If an expected control has not appeared yet (e.g. loading / delayed options), output `wait 500` rather than clicking empty space. If dense small text is unreadable in a cruise frame, output `inspect` for a high-resolution frame.
8. For teaching/annotation requests ("框出来", "标一下", "别点任何按钮", "高亮提示"), NEVER click any UI control; use `draw_box X Y W H LABEL` (top-left X Y, width W, height H on 0-1000 grid), `draw_label X Y TEXT`, and `clear` to annotate the screen visually, then confirm via `done`.
"""


@dataclass
class CompactionPolicy:
    max_hot_images: int = 2
    max_turns_before_compact: int = 12
    max_est_tokens: int = 32_000


@dataclass
class TurnRecord:
    step_id: int
    ts: float
    user_text: str
    frame: ScaledFrame | None = None
    audio_wav: bytes | None = None
    assistant_text: str = ""
    receipt: str = ""
    recalled_frame: ScaledFrame | None = None


class ColdMemoryStore:
    """Local 4-table SQLite cold store matching the Skydive memory schema."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_items (
                step_id INTEGER PRIMARY KEY,
                ts REAL NOT NULL,
                role TEXT NOT NULL,
                summary TEXT NOT NULL,
                frame_blob_id TEXT,
                audio_blob_id TEXT,
                receipt TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS history_blobs (
                blob_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                mime TEXT NOT NULL,
                width INTEGER DEFAULT 0,
                height INTEGER DEFAULT 0,
                src_width INTEGER DEFAULT 0,
                src_height INTEGER DEFAULT 0,
                data BLOB NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def upsert_task(self, task_id: str, title: str, status: str = "active", meta: dict[str, Any] | None = None) -> None:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO tasks (task_id, title, status, revision, updated_at, meta_json)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                title=excluded.title,
                status=excluded.status,
                revision=tasks.revision + 1,
                updated_at=excluded.updated_at,
                meta_json=excluded.meta_json
            """,
            (task_id, title, status, now, json.dumps(meta or {}, ensure_ascii=False)),
        )
        self.db.commit()

    def list_tasks(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT task_id, title, status, revision, updated_at, meta_json FROM tasks ORDER BY updated_at ASC"
        ).fetchall()
        return [
            {
                "task_id": r[0],
                "title": r[1],
                "status": r[2],
                "revision": r[3],
                "updated_at": r[4],
                "meta": json.loads(r[5]),
            }
            for r in rows
        ]

    def write_file(self, path: str, content: str) -> None:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO files (path, content, revision, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(path) DO UPDATE SET
                content=excluded.content,
                revision=files.revision + 1,
                updated_at=excluded.updated_at
            """,
            (path, content, now),
        )
        self.db.commit()

    def append_note(self, path: str, line: str) -> None:
        existing = self.read_file(path) or ""
        updated = (existing + "\n" + line).strip() if existing else line.strip()
        self.write_file(path, updated)

    def read_file(self, path: str) -> str | None:
        row = self.db.execute("SELECT content FROM files WHERE path = ?", (path,)).fetchone()
        return row[0] if row else None

    def list_files(self) -> dict[str, str]:
        rows = self.db.execute("SELECT path, content FROM files ORDER BY path ASC").fetchall()
        return {r[0]: r[1] for r in rows}

    def put_blob(
        self,
        blob_id: str,
        kind: str,
        mime: str,
        data: bytes,
        *,
        width: int = 0,
        height: int = 0,
        src_width: int = 0,
        src_height: int = 0,
    ) -> str:
        if len(data) > MAX_BLOB_BYTES:
            raise ValueError(f"blob {blob_id} exceeds {MAX_BLOB_BYTES} bytes")
        self.db.execute(
            """
            INSERT OR REPLACE INTO history_blobs
                (blob_id, kind, mime, width, height, src_width, src_height, data, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (blob_id, kind, mime, width, height, src_width, src_height, data, time.time()),
        )
        self.db.commit()
        return blob_id

    def get_blob(self, blob_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT kind, mime, width, height, src_width, src_height, data FROM history_blobs WHERE blob_id = ?",
            (blob_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "kind": row[0],
            "mime": row[1],
            "width": row[2],
            "height": row[3],
            "src_width": row[4],
            "src_height": row[5],
            "data": row[6],
        }

    def archive_turn(self, turn: TurnRecord) -> None:
        frame_blob_id = None
        if turn.frame is not None:
            frame_blob_id = f"frame:{turn.step_id}"
            self.put_blob(
                frame_blob_id,
                "frame",
                "image/jpeg",
                turn.frame.jpeg,
                width=turn.frame.width,
                height=turn.frame.height,
                src_width=turn.frame.src_width,
                src_height=turn.frame.src_height,
            )
        audio_blob_id = None
        if turn.audio_wav:
            audio_blob_id = f"audio:{turn.step_id}"
            self.put_blob(audio_blob_id, "audio", "audio/wav", turn.audio_wav)
        summary = f"U: {turn.user_text[:200]} | A: {turn.assistant_text[:200]}"
        self.db.execute(
            """
            INSERT OR REPLACE INTO history_items
                (step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt)
            VALUES (?, ?, 'turn', ?, ?, ?, ?)
            """,
            (turn.step_id, turn.ts, summary, frame_blob_id, audio_blob_id, turn.receipt),
        )
        self.db.commit()

    def load_step_frame(self, step_id: int) -> ScaledFrame | None:
        row = self.db.execute(
            "SELECT ts, frame_blob_id FROM history_items WHERE step_id = ?", (step_id,)
        ).fetchone()
        if not row or not row[1]:
            return None
        blob = self.get_blob(row[1])
        if not blob:
            return None
        w, h = blob["width"], blob["height"]
        return ScaledFrame(
            jpeg=blob["data"],
            width=w,
            height=h,
            src_width=blob["src_width"] or w,
            src_height=blob["src_height"] or h,
            frame_ts=row[0],
            seq=step_id,
            tiles=(w // 32) * (h // 32),
            tier="recalled",
        )


class ContextManager:
    """Maintains an Append-Only prefix-cache-friendly hot window + cold archive."""

    def __init__(
        self,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        *,
        policy: CompactionPolicy | None = None,
        store: ColdMemoryStore | None = None,
    ) -> None:
        self.system_prompt = system_prompt
        self.policy = policy or CompactionPolicy()
        self.store = store or ColdMemoryStore(":memory:")
        self._window_turns: list[TurnRecord] = []
        self._step_counter = 0
        self.compactions = 0
        self._window_header: str = ""

    @property
    def step_count(self) -> int:
        return self._step_counter

    def add_note(self, text: str) -> None:
        self.store.append_note("vfs/notes.md", f"[step {self._step_counter}] {text}")

    def set_task(self, task_id: str, title: str, status: str = "active") -> None:
        self.store.upsert_task(task_id, title, status)

    def start_turn(
        self,
        *,
        user_text: str,
        frame: ScaledFrame | None,
        audio_wav: bytes | None = None,
        cursor_norm: tuple[int, int] | None = None,
        receipt: str = "",
        recalled_frame: ScaledFrame | None = None,
    ) -> TurnRecord:
        self._maybe_compact()
        self._step_counter += 1
        tail_parts: list[str] = []
        if frame is not None:
            tail_parts.append(f"[step={self._step_counter} t={frame.frame_ts:.3f}s tier={frame.tier} grid=0..1000]")
        else:
            tail_parts.append(f"[step={self._step_counter} grid=0..1000]")
        if cursor_norm is not None:
            tail_parts.append(f"cursor=({cursor_norm[0]},{cursor_norm[1]})")
        if receipt:
            tail_parts.append(f"prev_receipt: {receipt}")
        if user_text:
            tail_parts.append(user_text)
        composed = "\n".join(tail_parts)

        rec = TurnRecord(
            step_id=self._step_counter,
            ts=frame.frame_ts if frame else time.monotonic(),
            user_text=composed,
            frame=frame,
            audio_wav=audio_wav,
            receipt=receipt,
            recalled_frame=recalled_frame,
        )
        self._window_turns.append(rec)
        return rec

    def finish_turn(self, turn: TurnRecord, assistant_text: str, receipt: str = "") -> None:
        turn.assistant_text = assistant_text
        if receipt:
            turn.receipt = receipt
        self.store.archive_turn(turn)

    def append_turn_user_text(self, text: str) -> None:
        """Append late-arriving text (e.g. ASR transcript) onto the current open turn."""
        if self._window_turns and text:
            cur = self._window_turns[-1]
            cur.user_text = f"{cur.user_text}\n{text}" if cur.user_text else text

    def latest_turn_text(self) -> str:
        return self._window_turns[-1].user_text if self._window_turns else ""

    def recall_frame(self, step_id: int) -> ScaledFrame | None:
        return self.store.load_step_frame(step_id)

    def estimated_tokens(self) -> int:
        total = len(self.system_prompt) // 3 + len(self._window_header) // 3
        for idx, t in enumerate(self._window_turns):
            total += (len(t.user_text) + len(t.assistant_text)) // 3
            if self._turn_keeps_image(idx):
                if t.frame is not None:
                    total += t.frame.tiles
                if t.recalled_frame is not None:
                    total += t.recalled_frame.tiles
        return total

    def _turn_keeps_image(self, idx: int) -> bool:
        return idx >= max(0, len(self._window_turns) - self.policy.max_hot_images)

    def _maybe_compact(self) -> None:
        need = (
            len(self._window_turns) >= self.policy.max_turns_before_compact
            or self.estimated_tokens() >= self.policy.max_est_tokens
        )
        if not need or not self._window_turns:
            return

        # Archive older turns into VFS summary and roll over a clean hot window.
        keep = max(1, min(self.policy.max_hot_images, len(self._window_turns)))
        evicted = self._window_turns[:-keep]
        retained = self._window_turns[-keep:]
        if evicted:
            summary_lines = [
                f"- step {t.step_id}: act={t.assistant_text.splitlines()[0] if t.assistant_text else 'none'} | receipt={t.receipt[:80]}"
                for t in evicted
            ]
            self.store.append_note("vfs/compacted.md", "\n".join(summary_lines))

        tasks = self.store.list_tasks()
        files = self.store.list_files()
        header_parts = ["[MEMORY SNAPSHOT]"]
        if tasks:
            header_parts.append("Tasks: " + "; ".join(f"{x['task_id']}:{x['status']}:{x['title']}" for x in tasks))
        for path, content in files.items():
            header_parts.append(f"VFS {path}:\n{content[-1200:]}")
        self._window_header = "\n".join(header_parts)
        self._window_turns = retained
        self.compactions += 1

    def build_messages(
        self,
        *,
        include_audio: bool = False,
        strip_older_images: bool = False,
    ) -> list[dict[str, Any]]:
        """Build an Append-Only message list.

        When `strip_older_images=False` (default inside an active window), every
        prior turn stays byte-identical (including original turn audio when
        `include_audio=True`) so stateless HTTP adapters remember the user's
        voice instruction across steps and keep cloud Prefix Cache hot until
        watermark compaction rolls the window cleanly.
        """
        msgs: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        if self._window_header:
            msgs.append({"role": "user", "content": [{"type": "text", "text": self._window_header}]})
            msgs.append({"role": "assistant", "content": "note memory_loaded"})

        for idx, t in enumerate(self._window_turns):
            keep_img = True if not strip_older_images else self._turn_keeps_image(idx)
            parts: list[dict[str, Any]] = []
            if keep_img and t.recalled_frame is not None:
                parts.append({"type": "text", "text": f"[Recalled history frame step={t.recalled_frame.seq}]"})
                parts.append({"type": "image", "frame": t.recalled_frame})
            if keep_img and t.frame is not None:
                parts.append({"type": "image", "frame": t.frame})
            elif t.frame is not None:
                parts.append({"type": "text", "text": f"[Archived frame step={t.step_id}]"})
            if include_audio and t.audio_wav:
                parts.append({"type": "audio_wav", "wav": t.audio_wav})
            parts.append({"type": "text", "text": t.user_text})
            msgs.append({"role": "user", "content": parts})
            if t.assistant_text:
                msgs.append({"role": "assistant", "content": t.assistant_text})
        return msgs
