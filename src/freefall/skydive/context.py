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

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .vision import ScaledFrame

MAX_BLOB_BYTES = 8 * 1024 * 1024  # 8 MiB per local blob
_ENC_MAGIC = b"SDENC1"


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    ctr = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + ctr.to_bytes(4, "big"), hashlib.sha256).digest())
        ctr += 1
    return bytes(out[:length])


def seal_local_bytes(plain: bytes, key: bytes) -> bytes:
    """Authenticated local encryption-at-rest (HMAC-SHA256 CTR + EtM MAC, stdlib only)."""
    nonce = os.urandom(16)
    ks = _keystream(key, nonce, len(plain))
    ct = bytes(a ^ b for a, b in zip(plain, ks))
    tag = hmac.new(key, _ENC_MAGIC + nonce + ct, hashlib.sha256).digest()
    return _ENC_MAGIC + nonce + tag + ct


def open_local_bytes(blob: bytes, key: bytes) -> bytes:
    """Verify MAC and decrypt local bytes sealed with `seal_local_bytes`."""
    if not blob.startswith(_ENC_MAGIC):
        return blob
    if len(blob) < len(_ENC_MAGIC) + 16 + 32:
        raise ValueError("corrupted encrypted memory blob")
    off = len(_ENC_MAGIC)
    nonce = blob[off : off + 16]
    tag = blob[off + 16 : off + 48]
    ct = blob[off + 48 :]
    expected = hmac.new(key, _ENC_MAGIC + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("MAC verification failed on encrypted memory blob")
    ks = _keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks))


def load_or_create_local_key(key_path: Path | None = None) -> bytes:
    env_key = os.environ.get("SKYDIVE_MEMORY_KEY", "").strip()
    if env_key:
        return hashlib.sha256(env_key.encode("utf-8")).digest()
    kp = key_path or (Path.home() / ".local" / "share" / "stardive" / ".skydive_mem.key")
    kp.parent.mkdir(parents=True, exist_ok=True)
    if kp.exists():
        raw = kp.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    key = os.urandom(32)
    kp.write_bytes(key)
    try:
        os.chmod(kp, 0o600)
    except OSError:
        pass
    return key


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
- draw_circle X Y R LABEL
- draw_arrow X1 Y1 X2 Y2 LABEL
- draw_line X1 Y1 X2 Y2
- draw_label X Y TEXT
- draw_ink X1 Y1 X2 Y2 ...
- clear
- done REASON

Operating rules:
1. Listen to user audio or read user text and inspect the attached screen frame(s). All coordinates X Y MUST be integers on the normalized 0-1000 grid (0,0 top-left; 1000,1000 bottom-right), regardless of image resolution.
2. If the user corrects themselves mid-sentence (e.g. "不对", "哦不", "改成", "不要X，点Y"), strictly obey the final corrected target and never click the discarded target.
3. If the target is genuinely ambiguous — such as a bare pronoun with nothing selected, a spoken name plus a format word (e.g. "XX PDF") WITHOUT explicitly qualifying folder vs file when BOTH a folder whose literal name includes that format word AND a real file with that extension appear side-by-side on screen, or multiple contacts sharing a name without a qualifier — do NOT guess or click. Output `ask ...` listing the distinguishing options.
4. If the target is uniquely identified (by an explicit type qualifier such as "真正的PDF文档" or "文件夹", by an existing highlighted selection when referring to the selected item, or by a unique role/department qualifier), act directly without unnecessary questions.
5. Use one `click X Y` to click or select an item, including a file. Use `double_click X Y` only for an explicit double-click or to open a file in a list that requires it. Before `type`, click the target input unless visibly focused.
6. Never emit `done` in the same response as an unverified UI action (`click`, `double_click`, `type`, `key`). Execute the action first, inspect the next frame to visually confirm every requested effect (opened content/viewer, dropdown selection, typed text, save confirmation), and only then output `done REASON`.
7. If an expected control has not appeared yet (e.g. loading / delayed options), output `wait 500` rather than clicking empty space. If dense small text is unreadable in a cruise frame, output `inspect` for a high-resolution frame.
8. When asked to point out a control, do not click. Use `draw_circle X Y R LABEL` with the same center X Y you would click, and a radius R that excludes adjacent controls. For an explicit box use `draw_box X Y W H LABEL` (top-left and size on the 0-1000 grid). Use `draw_label X Y TEXT` for text and `clear` to erase. End with `done`.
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
    """Local 4-table SQLite cold store matching the Skydive memory schema.

    Optionally encrypts VFS `files` and `history_blobs` payloads at rest using
    authenticated local encryption (`SDENC1`).
    """

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        encrypt: bool = False,
        encryption_key: bytes | None = None,
        reuse_frames: bool = False,
    ) -> None:
        self.path = str(path)
        self._read_uri = None if self.path == ":memory:" else Path(path).absolute().as_uri() + "?mode=ro"
        self._frame_refs: OrderedDict[tuple, str] | None = OrderedDict() if reuse_frames else None
        self._enc_key: bytes | None = (
            encryption_key if encryption_key is not None else (load_or_create_local_key() if encrypt else None)
        )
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

    def list_tasks(self, *, prefix: str = "") -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT task_id, title, status, revision, updated_at, meta_json FROM tasks "
            "WHERE substr(task_id, 1, ?) = ? ORDER BY updated_at ASC",
            (len(prefix), prefix),
        ).fetchall()
        return [
            {
                "task_id": r[0].removeprefix(prefix),
                "title": r[1],
                "status": r[2],
                "revision": r[3],
                "updated_at": r[4],
                "meta": json.loads(r[5]),
            }
            for r in rows
        ]

    def _seal_text(self, text: str) -> str:
        if self._enc_key is None:
            return text
        return "ENC:" + base64.b64encode(seal_local_bytes(text.encode("utf-8"), self._enc_key)).decode("ascii")

    def _open_text(self, stored: str) -> str:
        if self._enc_key is None or not stored.startswith("ENC:"):
            return stored
        raw = base64.b64decode(stored[4:])
        return open_local_bytes(raw, self._enc_key).decode("utf-8")

    def write_file(self, path: str, content: str) -> None:
        now = time.time()
        stored = self._seal_text(content)
        self.db.execute(
            """
            INSERT INTO files (path, content, revision, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(path) DO UPDATE SET
                content=excluded.content,
                revision=files.revision + 1,
                updated_at=excluded.updated_at
            """,
            (path, stored, now),
        )
        self.db.commit()

    def append_note(self, path: str, line: str) -> None:
        existing = self.read_file(path) or ""
        updated = (existing + "\n" + line).strip() if existing else line.strip()
        self.write_file(path, updated)

    def read_file(self, path: str) -> str | None:
        row = self.db.execute("SELECT content FROM files WHERE path = ?", (path,)).fetchone()
        return self._open_text(row[0]) if row else None

    def list_files(self, *, prefix: str = "") -> dict[str, str]:
        rows = self.db.execute(
            "SELECT path, content FROM files WHERE substr(path, 1, ?) = ? ORDER BY path ASC",
            (len(prefix), prefix),
        ).fetchall()
        return {r[0].removeprefix(prefix): self._open_text(r[1]) for r in rows}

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
        with self.db:
            return self._insert_blob(blob_id, kind, mime, data, (width, height, src_width, src_height))

    def _insert_blob(
        self, blob_id: str, kind: str, mime: str, data: bytes, size: tuple[int, int, int, int] = (0, 0, 0, 0)
    ) -> str:
        if len(data) > MAX_BLOB_BYTES:
            raise ValueError(f"blob {blob_id} exceeds {MAX_BLOB_BYTES} bytes")
        stored = seal_local_bytes(data, self._enc_key) if self._enc_key is not None else data
        self.db.execute(
            """
            INSERT OR REPLACE INTO history_blobs
                (blob_id, kind, mime, width, height, src_width, src_height, data, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (blob_id, kind, mime, *size, stored, time.time()),
        )
        return blob_id

    def get_blob(self, blob_id: str) -> dict[str, Any] | None:
        return self._get_blob(self.db, blob_id)

    def _get_blob(self, db: sqlite3.Connection, blob_id: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT kind, mime, width, height, src_width, src_height, data FROM history_blobs WHERE blob_id = ?",
            (blob_id,),
        ).fetchone()
        if not row:
            return None
        raw_data = open_local_bytes(row[6], self._enc_key) if self._enc_key is not None else row[6]
        return {
            "kind": row[0],
            "mime": row[1],
            "width": row[2],
            "height": row[3],
            "src_width": row[4],
            "src_height": row[5],
            "data": raw_data,
        }

    def archive_turn(self, turn: TurnRecord) -> None:
        self._archive_turn(turn, "")

    def _archive_turn(self, turn: TurnRecord, prefix: str) -> int:
        # One transaction per step. A failed receipt must not leave its media
        # behind, or publish a reference that a later turn could reuse.
        refs = self._frame_refs
        frame = turn.frame
        key = None
        frame_blob_id = audio_blob_id = None
        with self.db:
            if frame is not None:
                size = (frame.width, frame.height, frame.src_width, frame.src_height)
                if refs is not None:
                    key = (prefix, size, hashlib.sha256(frame.jpeg).digest())
                    frame_blob_id = refs.get(key)
                if frame_blob_id is None:
                    frame_blob_id = self._insert_blob(
                        f"{prefix}frame:{turn.step_id}", "frame", "image/jpeg", frame.jpeg, size
                    )
            if turn.audio_wav:
                audio_blob_id = self._insert_blob(f"{prefix}audio:{turn.step_id}", "audio", "audio/wav", turn.audio_wav)
            summary = f"U: {turn.user_text[:200]} | A: {turn.assistant_text[:200]}"
            # Allocate below all existing keys in the INSERT itself, so concurrent
            # connections cannot claim the same row. Legacy steps start at one.
            cursor = self.db.execute(
                """
                INSERT OR REPLACE INTO history_items
                    (step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt)
                VALUES (COALESCE(?, (SELECT COALESCE(min(step_id), 0) - 1 FROM history_items WHERE step_id < 0)),
                        ?, 'turn', ?, ?, ?, ?)
                """,
                (None if prefix else turn.step_id, turn.ts, summary, frame_blob_id, audio_blob_id, turn.receipt),
            )
        # Only live, immutable step IDs opt in. Digests stay in this session.
        if refs is not None and key is not None:
            assert frame_blob_id is not None
            refs[key] = frame_blob_id
            refs.move_to_end(key)
            if len(refs) > 128:
                refs.popitem(last=False)
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def load_step_frame(self, step_id: int) -> ScaledFrame | None:
        return self._load_frame(self.db, step_id)

    def load_committed_frame(self, archive_id: int, prefix: str) -> ScaledFrame | None:
        """Use a short-lived WAL reader for an already committed live step."""
        assert self._read_uri is not None and prefix
        with closing(sqlite3.connect(self._read_uri, uri=True)) as db:
            return self._load_frame(db, archive_id, prefix)

    def _load_frame(self, db: sqlite3.Connection, step_id: int, prefix: str = "") -> ScaledFrame | None:
        row = db.execute("SELECT ts, frame_blob_id FROM history_items WHERE step_id = ?", (step_id,)).fetchone()
        if not row or not row[1] or not row[1].startswith(prefix):
            return None
        blob = self._get_blob(db, row[1])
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
        # Private in-memory stores retain the unprefixed evaluation API.
        self._prefix = "" if self.store.path == ":memory:" else f"session/{os.urandom(16).hex()}/"
        self._archive_ids: dict[int, int] = {}
        self._window_turns: list[TurnRecord] = []
        self._step_counter = 0
        self.compactions = 0
        self._window_header: str = ""
        # A persistent store can contain other sessions. Only carry forward
        # tasks and notes written through this context on a live connection.
        self._live_tasks: dict[str, str] = {}
        self._live_notes = ""
        self._live_actions: deque[str] = deque(maxlen=8)

    @property
    def step_count(self) -> int:
        return self._step_counter

    def add_note(self, text: str) -> None:
        note = f"[step {self._step_counter}] {text}"
        self.store.append_note(self._prefix + "vfs/notes.md", note)
        self._live_notes = f"{self._live_notes}\n{note}"[-1200:]

    def set_task(self, task_id: str, title: str, status: str = "active", *, snapshot: bool = True) -> None:
        self.store.upsert_task(self._prefix + task_id, title, status)
        self._live_tasks.pop(task_id, None)
        if not snapshot:
            return
        self._live_tasks[task_id] = f"{task_id}:{status}:{title}"[:600]
        if len(self._live_tasks) > 8:
            self._live_tasks.pop(next(iter(self._live_tasks)))

    def remember_action(self, line: str, receipt: str) -> None:
        # Keep executed lines separate from user notes and unexecuted model output.
        self._live_actions.append(f"[step {self.step_count}] {line[:120]} -> {receipt[:64]}")

    def live_snapshot(self) -> str:
        """Bounded session-local state, independent of the on-disk archive."""
        if not (self._live_tasks or self._live_notes or self._live_actions):
            return ""
        parts = ["[MEMORY SNAPSHOT]"]
        if self._live_tasks:
            parts.append("Tasks: " + "; ".join(self._live_tasks.values())[-1200:])
        if self._live_actions:
            parts.append("Prior actions and receipts (reference only):\n" + "\n".join(self._live_actions))
        if self._live_notes:
            parts.append("VFS vfs/notes.md:" + self._live_notes)
        return "\n".join(parts)

    def start_turn(
        self,
        *,
        user_text: str,
        frame: ScaledFrame | None,
        audio_wav: bytes | None = None,
        cursor_norm: tuple[int, int] | None = None,
        sei_note: str = "",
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
        if sei_note:
            tail_parts.append(sei_note)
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
        if self._prefix:
            self._archive_ids[turn.step_id] = self.store._archive_turn(turn, self._prefix)
        else:
            self.store.archive_turn(turn)

    def append_turn_user_text(self, text: str) -> None:
        """Append late-arriving text (e.g. ASR transcript) onto the current open turn."""
        if self._window_turns and text:
            cur = self._window_turns[-1]
            cur.user_text = f"{cur.user_text}\n{text}" if cur.user_text else text

    def latest_turn_text(self) -> str:
        return self._window_turns[-1].user_text if self._window_turns else ""

    def latest_recalled_frame(self) -> ScaledFrame | None:
        return self._window_turns[-1].recalled_frame if self._window_turns else None

    def _hot_frame(self, step_id: int) -> ScaledFrame | None:
        # A visual follow-up can arrive before the previous turn is archived.
        for turn in reversed(self._window_turns):
            if turn.step_id == step_id and step_id < self._step_counter and turn.frame is not None:
                return replace(turn.frame, seq=step_id, tier="recalled")
        return None

    def recall_frame(self, step_id: int) -> ScaledFrame | None:
        if frame := self._hot_frame(step_id):
            return frame
        if not self._prefix:
            return self.store.load_step_frame(step_id)
        archive_id = self._archive_ids.get(step_id)
        if archive_id is None:
            return None
        frame = self.store.load_step_frame(archive_id)
        return replace(frame, seq=step_id) if frame is not None else None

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
        summary = "\n".join(
            f"- step {t.step_id}: act={t.assistant_text.splitlines()[0] if t.assistant_text else 'none'} | receipt={t.receipt[:80]}"
            for t in evicted
        )
        self._window_header = self._compact_header(summary)
        self._window_turns = retained
        self.compactions += 1

    def _compact_header(self, summary: str) -> str:
        if summary:
            self.store.append_note(self._prefix + "vfs/compacted.md", summary)
        tasks = self.store.list_tasks(prefix=self._prefix)
        files = self.store.list_files(prefix=self._prefix)
        header_parts = ["[MEMORY SNAPSHOT]"]
        if tasks:
            header_parts.append("Tasks: " + "; ".join(f"{x['task_id']}:{x['status']}:{x['title']}" for x in tasks))
        for path, content in files.items():
            header_parts.append(f"VFS {path}:\n{content[-1200:]}")
        return "\n".join(header_parts)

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
