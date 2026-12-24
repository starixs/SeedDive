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
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..redact import MARK as REDACT_MARK, redact as _redact_secrets
from .vision import ScaledFrame

MAX_BLOB_BYTES = 8 * 1024 * 1024  # 8 MiB per local blob
_ENC_MAGIC = b"SDENC1"
SKYDIVE_KEYCHAIN_SERVICE = "com.starixs.StarDive"
SKYDIVE_KEYCHAIN_ACCOUNT = "skydive-memory-key"
_SECURITY_BIN = "/usr/bin/security"
_SAFE_KEYCHAIN_ID = re.compile(r"^[A-Za-z0-9._-]+$")

# Context-aware sensitive patterns beyond API keys/tokens already handled by redact().
_SENSITIVE_KV_RE = re.compile(
    r"((?:密码|口令|验证码|动态码|校验码|登录码|取件码|私钥|助记词|银行卡号|信用卡号|身份证号|安全码|"
    r"\b(?:password|passwd|passcode|pwd|pin|otp|verification\s+code|auth\s+code|passphrase|"
    r"private[_ -]?key|secret[_ -]?key|cvv|cvc)\b)"
    r"\s*(?:[:=：]|(?:是|为|填|输入)\s*)\s*)"
    r"([^\s，。；！？、,;!?'\"<>]{3,128})",
    re.I,
)
_SENSITIVE_SPACED_RE = re.compile(
    r"((?:密码|口令|验证码|动态码|校验码|登录码|取件码|"
    r"\b(?:password|passwd|passcode|otp|pin|cvv|cvc)\b)\s+)"
    r"([A-Za-z0-9._@#$%^&*!+\-/]{4,128})",
    re.I,
)
_SENSITIVE_INTENT_RE = re.compile(
    r"(?:密码|口令|验证码|动态码|校验码|登录码|私钥|助记词|银行卡号|信用卡号|身份证号|安全码|"
    r"\b(?:password|passwd|passcode|pwd|pin|otp|verification\s+code|auth\s+code|passphrase|"
    r"private[_ -]?key|secret[_ -]?key|api[_ -]?key|access[_ -]?token|bearer|cvv|cvc)\b)",
    re.I,
)
_TYPE_LINE_RE = re.compile(r"^(\s*(?:type|输入)\s+)(.+)$", re.I | re.M)


def sanitize_memory_text(text: str, *, redact_type_lines: bool = False) -> str:
    """Scrub API keys, tokens, passwords, OTPs, and sensitive credentials before memory storage."""
    if not text:
        return text
    cleaned = _redact_secrets(text)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1" + REDACT_MARK, cleaned)
    cleaned = _SENSITIVE_SPACED_RE.sub(r"\1" + REDACT_MARK, cleaned)
    if redact_type_lines:
        cleaned = _TYPE_LINE_RE.sub(r"\1" + REDACT_MARK, cleaned)
    return cleaned


def _sanitize_meta(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_memory_text(value)
    if isinstance(value, dict):
        return {k: _sanitize_meta(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_meta(v) for v in value]
    return value


def _contains_sensitive_intent(text: str) -> bool:
    return bool(text and _SENSITIVE_INTENT_RE.search(text))


def _estimate_text_tokens(text: str) -> int:
    return max(1, (len(text.encode("utf-8")) + 2) // 3) if text else 0


def _estimate_audio_tokens(wav: bytes) -> int:
    if not wav:
        return 0
    byte_rate, payload_bytes = 32_000, len(wav)
    if len(wav) >= 44 and wav[:4] == b"RIFF" and wav[8:12] == b"WAVE":
        parsed_rate = int.from_bytes(wav[28:32], "little")
        if parsed_rate > 0:
            byte_rate = parsed_rate
        payload_bytes = max(0, len(wav) - 44)
    return max(1, int((payload_bytes / byte_rate) * 25 + 0.999))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate tokens directly from the serialized outbound message payload."""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += _estimate_text_tokens(content)
            continue
        if isinstance(content, list):
            for part in content:
                kind = part.get("type")
                if kind == "text":
                    total += _estimate_text_tokens(part.get("text") or "")
                elif kind == "image" and (frame := part.get("frame")) is not None:
                    total += frame.tiles if frame.tiles > 0 else (frame.width // 32) * (frame.height // 32)
                elif kind == "audio_wav":
                    total += _estimate_audio_tokens(part.get("wav") or b"")
    return total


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


def _keychain_service() -> str:
    return os.environ.get("FREEFALL_KEYCHAIN_SERVICE", "").strip() or SKYDIVE_KEYCHAIN_SERVICE


def _run_security(argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _load_keychain_key(service: str, account: str) -> bytes | None:
    if not (_SAFE_KEYCHAIN_ID.fullmatch(service) and _SAFE_KEYCHAIN_ID.fullmatch(account)):
        return None
    proc = _run_security([_SECURITY_BIN, "find-generic-password", "-s", service, "-a", account, "-w"])
    if proc is None or proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) >= 32:
            return decoded[:32]
    except Exception:
        pass
    try:
        decoded = bytes.fromhex(raw)
        if len(decoded) >= 32:
            return decoded[:32]
    except ValueError:
        pass
    return None


def _save_keychain_key(service: str, account: str, key: bytes) -> bool:
    if not (_SAFE_KEYCHAIN_ID.fullmatch(service) and _SAFE_KEYCHAIN_ID.fullmatch(account)):
        return False
    encoded = base64.b64encode(key).decode("ascii")
    # Pass the secret over stdin to `security -i` so it never appears in process argv.
    cmd = f'add-generic-password -U -s "{service}" -a "{account}" -w "{encoded}"\n'
    proc = _run_security([_SECURITY_BIN, "-i"], input_text=cmd)
    return proc is not None and proc.returncode == 0


def _write_key_file_atomic(kp: Path, key: bytes) -> None:
    kp.parent.mkdir(parents=True, exist_ok=True)
    tmp = kp.parent / f".{kp.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        os.replace(tmp, kp)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _secure_unlink(kp: Path) -> None:
    try:
        size = kp.stat().st_size
        if size > 0:
            with open(kp, "r+b") as f:
                f.write(b"\x00" * size)
                f.flush()
    except OSError:
        pass
    try:
        kp.unlink()
    except OSError:
        pass


def load_or_create_local_key(key_path: Path | None = None, *, use_keychain: bool | None = None) -> bytes:
    env_key = os.environ.get("SKYDIVE_MEMORY_KEY", "").strip()
    if env_key:
        return hashlib.sha256(env_key.encode("utf-8")).digest()

    if key_path is not None:
        if key_path.exists():
            raw = key_path.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        key = os.urandom(32)
        _write_key_file_atomic(key_path, key)
        return key

    legacy_path = Path.home() / ".local" / "share" / "stardive" / ".skydive_mem.key"
    want_keychain = (sys.platform == "darwin") if use_keychain is None else use_keychain
    if want_keychain:
        service = _keychain_service()
        existing = _load_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT)
        if existing is not None:
            if legacy_path.exists():
                _secure_unlink(legacy_path)
            return existing
        if legacy_path.exists():
            raw = legacy_path.read_bytes()
            if len(raw) >= 32:
                migrated = raw[:32]
                if _save_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT, migrated):
                    _secure_unlink(legacy_path)
                return migrated
        key = os.urandom(32)
        if _save_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT, key):
            return key
        _write_key_file_atomic(legacy_path, key)
        return key

    if legacy_path.exists():
        raw = legacy_path.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    key = os.urandom(32)
    _write_key_file_atomic(legacy_path, key)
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
- scroll X Y DX DY (DX DY in pixels, positive right/down. For a longer downward scroll, try 0 360 and check the new frame.)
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
7. If an expected control has not appeared yet (e.g. loading / delayed options), output `wait 500` rather than clicking empty space. If dense small text or small controls are hard to read or locate accurately in a cruise frame, output `inspect` for a high-resolution frame before clicking.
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

    Optionally encrypts sensitive payloads at rest (`tasks.title`, `tasks.meta_json`,
    VFS `files.content`, `history_items.summary`, and `history_blobs.data`) using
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
        self._lock = threading.RLock()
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
        with self._lock:
            self.db.close()

    def purge(self, *, prefix: str = "", archive_ids: Sequence[int] = ()) -> None:
        """Delete tasks, VFS files, history items, and blobs for this session (or entire store if unprefixed)."""
        with self._lock, self.db:
            if not prefix:
                self.db.execute("DELETE FROM tasks")
                self.db.execute("DELETE FROM files")
                self.db.execute("DELETE FROM history_items")
                self.db.execute("DELETE FROM history_blobs")
                if self._frame_refs is not None:
                    self._frame_refs.clear()
                return
            plen = len(prefix)
            self.db.execute("DELETE FROM tasks WHERE substr(task_id, 1, ?) = ?", (plen, prefix))
            self.db.execute("DELETE FROM files WHERE substr(path, 1, ?) = ?", (plen, prefix))
            self.db.execute("DELETE FROM history_blobs WHERE substr(blob_id, 1, ?) = ?", (plen, prefix))
            self.db.execute(
                "DELETE FROM history_items "
                "WHERE (frame_blob_id IS NOT NULL AND substr(frame_blob_id, 1, ?) = ?) "
                "   OR (audio_blob_id IS NOT NULL AND substr(audio_blob_id, 1, ?) = ?)",
                (plen, prefix, plen, prefix),
            )
            if archive_ids:
                placeholders = ",".join("?" for _ in archive_ids)
                self.db.execute(f"DELETE FROM history_items WHERE step_id IN ({placeholders})", tuple(archive_ids))
            if self._frame_refs is not None:
                for key in [k for k in self._frame_refs if k and k[0] == prefix]:
                    self._frame_refs.pop(key, None)

    def upsert_task(self, task_id: str, title: str, status: str = "active", meta: dict[str, Any] | None = None) -> None:
        now = time.time()
        safe_title = sanitize_memory_text(title)
        safe_meta = _sanitize_meta(meta or {})
        stored_title = self._seal_text(safe_title)
        stored_meta = self._seal_text(json.dumps(safe_meta, ensure_ascii=False))
        with self._lock:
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
                (task_id, stored_title, status, now, stored_meta),
            )
            self.db.commit()

    def list_tasks(self, *, prefix: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT task_id, title, status, revision, updated_at, meta_json FROM tasks "
                "WHERE substr(task_id, 1, ?) = ? ORDER BY updated_at ASC",
                (len(prefix), prefix),
            ).fetchall()
        return [
            {
                "task_id": r[0].removeprefix(prefix),
                "title": self._open_text(r[1]),
                "status": r[2],
                "revision": r[3],
                "updated_at": r[4],
                "meta": json.loads(self._open_text(r[5])),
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
        stored = self._seal_text(sanitize_memory_text(content))
        with self._lock:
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
        safe_line = sanitize_memory_text(line)
        with self._lock:
            existing = self.read_file(path) or ""
            updated = (existing + "\n" + safe_line).strip() if existing else safe_line.strip()
            self.write_file(path, updated)

    def read_file(self, path: str) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT content FROM files WHERE path = ?", (path,)).fetchone()
        return self._open_text(row[0]) if row else None

    def list_files(self, *, prefix: str = "") -> dict[str, str]:
        with self._lock:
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
        with self._lock, self.db:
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
        with self._lock:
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
        sensitive = _contains_sensitive_intent(turn.user_text)
        safe_user = sanitize_memory_text(turn.user_text)
        safe_assistant = sanitize_memory_text(turn.assistant_text, redact_type_lines=sensitive)
        safe_receipt = sanitize_memory_text(turn.receipt)
        with self._lock, self.db:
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
            summary = self._seal_text(f"U: {safe_user[:200]} | A: {safe_assistant[:200]}")
            # Allocate below all existing keys in the INSERT itself, so concurrent
            # connections cannot claim the same row. Legacy steps start at one.
            cursor = self.db.execute(
                """
                INSERT OR REPLACE INTO history_items
                    (step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt)
                VALUES (COALESCE(?, (SELECT COALESCE(min(step_id), 0) - 1 FROM history_items WHERE step_id < 0)),
                        ?, 'turn', ?, ?, ?, ?)
                """,
                (None if prefix else turn.step_id, turn.ts, summary, frame_blob_id, audio_blob_id, safe_receipt),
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

    def list_history(self, *, prefix: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt "
                "FROM history_items ORDER BY ts ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if prefix and not ((r[4] or "").startswith(prefix) or (r[5] or "").startswith(prefix)):
                continue
            out.append(
                {
                    "step_id": r[0],
                    "ts": r[1],
                    "role": r[2],
                    "summary": self._open_text(r[3]),
                    "frame_blob_id": r[4],
                    "audio_blob_id": r[5],
                    "receipt": r[6],
                }
            )
        return out

    def load_step_frame(self, step_id: int) -> ScaledFrame | None:
        with self._lock:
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
        # Active user intent tracked across compactions; later corrections replace older goals.
        self._goal: tuple[int, str, bytes | None] | None = None
        self._header_goal: tuple[int, str, bytes | None] | None = None
        self._header_step: int = 0
        # Outbound HTTP watermark accounting (real provider usage overrides underestimate within active window).
        self._default_include_audio: bool = False
        self._default_strip_older_images: bool = False
        self._observed_usage: tuple[int, int] | None = None
        self._last_prepared_est: int | None = None

    @property
    def step_count(self) -> int:
        return self._step_counter

    def _current_turn_sensitive(self) -> bool:
        if self._goal is not None and _contains_sensitive_intent(self._goal[1]):
            return True
        if self._window_turns and _contains_sensitive_intent(self._window_turns[-1].user_text):
            return True
        return False

    def clear_memory(self) -> None:
        """Erase hot window, in-memory state, and this session's 4 SQLite tables."""
        self._window_turns.clear()
        self._window_header = ""
        self._goal = None
        self._header_goal = None
        self._header_step = 0
        self._live_tasks.clear()
        self._live_notes = ""
        self._live_actions.clear()
        self._observed_usage = None
        self._last_prepared_est = None
        self.compactions = 0
        archive_ids = list(self._archive_ids.values())
        self._archive_ids.clear()
        self.store.purge(prefix=self._prefix, archive_ids=archive_ids)

    def add_note(self, text: str) -> None:
        note = f"[step {self._step_counter}] {sanitize_memory_text(text)}"
        self.store.append_note(self._prefix + "vfs/notes.md", note)
        self._live_notes = f"{self._live_notes}\n{note}"[-1200:]

    def set_task(self, task_id: str, title: str, status: str = "active", *, snapshot: bool = True) -> None:
        safe_title = sanitize_memory_text(title)
        self.store.upsert_task(self._prefix + task_id, safe_title, status)
        self._live_tasks.pop(task_id, None)
        if not snapshot:
            return
        self._live_tasks[task_id] = f"{task_id}:{status}:{safe_title}"[:600]
        if len(self._live_tasks) > 8:
            self._live_tasks.pop(next(iter(self._live_tasks)))

    def remember_action(self, line: str, receipt: str) -> None:
        # Keep executed lines separate from user notes and unexecuted model output.
        safe_line = sanitize_memory_text(line, redact_type_lines=self._current_turn_sensitive())
        safe_receipt = sanitize_memory_text(receipt)
        self._live_actions.append(f"[step {self.step_count}] {safe_line[:120]} -> {safe_receipt[:64]}")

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

    def _record_goal(
        self,
        step_id: int,
        *,
        user_text: str = "",
        audio_wav: bytes | None = None,
        append_text: bool = False,
    ) -> None:
        cleaned = sanitize_memory_text(user_text.strip())
        if not cleaned and not audio_wav:
            return
        if self._goal is not None and self._goal[0] == step_id:
            prev_text, prev_wav = self._goal[1], self._goal[2]
            new_text = f"{prev_text}\n{cleaned}" if (append_text and prev_text and cleaned) else (cleaned or prev_text)
            self._goal = (step_id, new_text, audio_wav or prev_wav)
        else:
            self._goal = (step_id, cleaned, audio_wav)
        # Refresh a freshly rolled header if a late correction lands on the same unsent step.
        if self._header_step == step_id and self._header_goal is not None:
            self._header_goal = None
            self._window_header = self._compact_header("")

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
        if receipt and self._window_turns and not self._window_turns[-1].receipt:
            self._window_turns[-1].receipt = receipt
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
            receipt="",
            recalled_frame=recalled_frame,
        )
        self._last_prepared_est = None
        self._record_goal(self._step_counter, user_text=user_text, audio_wav=audio_wav)
        self._window_turns.append(rec)
        self._maybe_compact()
        return rec

    def finish_turn(self, turn: TurnRecord, assistant_text: str, receipt: str = "") -> None:
        sensitive = _contains_sensitive_intent(turn.user_text) or self._current_turn_sensitive()
        turn.user_text = sanitize_memory_text(turn.user_text)
        turn.assistant_text = sanitize_memory_text(assistant_text, redact_type_lines=sensitive)
        if receipt:
            turn.receipt = sanitize_memory_text(receipt)
        if self._prefix:
            self._archive_ids[turn.step_id] = self.store._archive_turn(turn, self._prefix)
        else:
            self.store.archive_turn(turn)

    def append_turn_user_text(self, text: str) -> None:
        """Append late-arriving text (e.g. ASR transcript) onto the current open turn."""
        if self._window_turns and text:
            safe = sanitize_memory_text(text)
            cur = self._window_turns[-1]
            cur.user_text = f"{cur.user_text}\n{safe}" if cur.user_text else safe
            self._record_goal(cur.step_id, user_text=safe, append_text=True)

    def attach_turn_audio(self, audio_wav: bytes) -> None:
        """Attach one-shot WAV audio to the current open turn so prefix and rollover stay consistent."""
        if not audio_wav or not self._window_turns:
            return
        cur = self._window_turns[-1]
        if cur.audio_wav is None:
            cur.audio_wav = audio_wav
            self._record_goal(cur.step_id, audio_wav=audio_wav)

    def observe_usage(self, input_tokens: int) -> None:
        """Record real provider-reported input_tokens for the current active window."""
        if input_tokens <= 0:
            return
        est = self._last_prepared_est if self._last_prepared_est is not None else self.estimated_tokens()
        self._observed_usage = (int(input_tokens), est)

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

    def estimated_tokens(
        self,
        *,
        include_audio: bool | None = None,
        strip_older_images: bool | None = None,
    ) -> int:
        inc_audio = self._default_include_audio if include_audio is None else include_audio
        strip_imgs = self._default_strip_older_images if strip_older_images is None else strip_older_images
        return estimate_messages_tokens(self.build_messages(include_audio=inc_audio, strip_older_images=strip_imgs))

    def _effective_tokens(self, est: int) -> int:
        if self._observed_usage is None:
            return est
        obs_in, obs_est = self._observed_usage
        return max(est, obs_in + max(0, est - obs_est))

    def _turn_keeps_image(self, idx: int) -> bool:
        return idx >= max(0, len(self._window_turns) - self.policy.max_hot_images)

    def _evict_turns(self, evicted: list[TurnRecord], retained: list[TurnRecord], current: TurnRecord) -> None:
        retained_ids = {t.step_id for t in retained} | {current.step_id}
        self._header_goal = self._goal if (self._goal is not None and self._goal[0] not in retained_ids) else None
        self._header_step = current.step_id
        summary = "\n".join(
            f"- step {t.step_id}: act={' ; '.join(line.strip() for line in t.assistant_text.splitlines() if line.strip())[:160] or 'none'} | receipt={t.receipt[:120]}"
            for t in evicted
        )
        self._window_header = self._compact_header(summary)
        self._window_turns = [*retained, current]

    def _maybe_compact(
        self,
        *,
        include_audio: bool | None = None,
        strip_older_images: bool | None = None,
        check_turns: bool = True,
    ) -> tuple[list[dict[str, Any]], int]:
        inc_audio = self._default_include_audio if include_audio is None else include_audio
        strip_imgs = self._default_strip_older_images if strip_older_images is None else strip_older_images
        msgs = self.build_messages(include_audio=inc_audio, strip_older_images=strip_imgs)
        est = estimate_messages_tokens(msgs)
        if len(self._window_turns) <= 1:
            return msgs, est
        prior, current = self._window_turns[:-1], self._window_turns[-1]
        over_turns = check_turns and len(prior) >= self.policy.max_turns_before_compact
        over_tokens = self._effective_tokens(est) >= self.policy.max_est_tokens
        if not (over_turns or over_tokens):
            return msgs, est

        keep = (
            0
            if over_tokens
            else min(len(prior) - 1, self.policy.max_hot_images, max(1, self.policy.max_turns_before_compact - 2))
        )
        evicted = prior[:-keep] if keep > 0 else prior
        retained = prior[-keep:] if keep > 0 else []
        self._evict_turns(evicted, retained, current)
        msgs = self.build_messages(include_audio=inc_audio, strip_older_images=strip_imgs)
        est = estimate_messages_tokens(msgs)
        if retained and est >= self.policy.max_est_tokens:
            self._evict_turns(retained, [], current)
            msgs = self.build_messages(include_audio=inc_audio, strip_older_images=strip_imgs)
            est = estimate_messages_tokens(msgs)
        self._observed_usage = None
        self._last_prepared_est = None
        self.compactions += 1
        return msgs, est

    def _format_snapshot(
        self,
        *,
        tasks: list[str],
        files: list[tuple[str, str]],
    ) -> str:
        header_parts = ["[MEMORY SNAPSHOT]"]
        if self._header_goal is not None:
            g_step, g_text, g_wav = self._header_goal
            if g_text:
                header_parts.append(f"Active goal (step {g_step}): {g_text[:600]}")
            elif g_wav is not None and self._default_include_audio:
                header_parts.append(f"Active voice goal (step {g_step}): [audio attached]")
        if tasks:
            header_parts.append("Tasks: " + "; ".join(tasks)[-1200:])
        for path, content in files:
            if content:
                header_parts.append(f"VFS {path}:\n{content[-1200:]}")
        return "\n".join(header_parts)

    def _compact_header(self, summary: str) -> str:
        if summary:
            self.store.append_note(self._prefix + "vfs/compacted.md", summary)
        tasks = [f"{x['task_id']}:{x['status']}:{x['title']}" for x in self.store.list_tasks(prefix=self._prefix)]
        files = list(self.store.list_files(prefix=self._prefix).items())
        return self._format_snapshot(tasks=tasks, files=files)

    def prepare_messages(
        self,
        *,
        include_audio: bool = False,
        strip_older_images: bool = False,
    ) -> list[dict[str, Any]]:
        """Enforce token watermark for the actual outbound format, then build messages."""
        self._default_include_audio = include_audio
        self._default_strip_older_images = strip_older_images
        msgs, self._last_prepared_est = self._maybe_compact(
            include_audio=include_audio,
            strip_older_images=strip_older_images,
            check_turns=False,
        )
        return msgs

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
            header_parts: list[dict[str, Any]] = [{"type": "text", "text": self._window_header}]
            if include_audio and self._header_goal is not None and self._header_goal[2]:
                header_parts.append({"type": "audio_wav", "wav": self._header_goal[2]})
            msgs.append({"role": "user", "content": header_parts})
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
