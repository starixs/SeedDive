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
import logging
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Literal

from ..redact import MARK as REDACT_MARK, batch_redactor, mask_after_prefix, redact as _redact_secrets
from .vision import ScaledFrame

MAX_BLOB_BYTES = 8 * 1024 * 1024  # 8 MiB per local blob
DEFAULT_MAX_DB_BYTES = 256 * 1024 * 1024  # 256 MiB total managed DB quota
DEFAULT_TTL_SECONDS = 7.0 * 24.0 * 3600.0  # 7 days
DEFAULT_MAX_MEMORY_FRAMES = 32
DEFAULT_MAX_MEMORY_BLOB_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_MEMORY_ITEMS = 128
MAX_VFS_NOTE_CHARS = 32_768
CHECKPOINT_VFS_PATH = "vfs/.checkpoint.json"
_ENC_MAGIC = b"SDENC1"
_GC_INTERVAL_WRITES = 16
_ARCHIVE_ID_LIMIT = 128
SKYDIVE_KEYCHAIN_SERVICE = "com.starixs.StarDive"
SKYDIVE_KEYCHAIN_ACCOUNT = "skydive-memory-key"
_SECURITY_BIN = "/usr/bin/security"
_SAFE_KEYCHAIN_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_KEYCHAIN_KEY_CACHE_LOCK = threading.Lock()
_KEYCHAIN_KEY_CACHE: dict[tuple[str, str], bytes] = {}
_DB_MAINT_LOCKS_GUARD = threading.Lock()
_DB_MAINT_LOCKS: dict[str, threading.RLock] = {}
_log = logging.getLogger(__name__)


class KeychainUnavailableError(RuntimeError):
    """Raised when macOS Keychain cannot be accessed (locked, denied, timed out, or save failed)."""

    def __init__(self, message: str, *, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


def _db_maint_lock(path: str) -> threading.RLock:
    """Serialize VACUUM / purge maintenance across concurrent connections to the same SQLite file."""
    key = str(Path(path).expanduser().resolve()) if path != ":memory:" else ":memory:"
    with _DB_MAINT_LOCKS_GUARD:
        lock = _DB_MAINT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_MAINT_LOCKS[key] = lock
        return lock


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


def sanitize_memory_text(
    text: str, *, redact_type_lines: bool = False, scrub: Callable[[str], str] = _redact_secrets
) -> str:
    """Scrub API keys, tokens, passwords, OTPs, and sensitive credentials before memory storage."""
    if not text:
        return text
    cleaned = scrub(text)
    cleaned = _SENSITIVE_KV_RE.sub(mask_after_prefix, cleaned)
    cleaned = _SENSITIVE_SPACED_RE.sub(mask_after_prefix, cleaned)
    if redact_type_lines:
        cleaned = _TYPE_LINE_RE.sub(mask_after_prefix, cleaned)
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


_SECRET_PREFIXES = re.compile(r"(?:sk-|gh[pousr]_|github_pat_|akia|eyj)[a-z0-9_./+=-]{6,}", re.I)
_BEARER_PATTERN = re.compile(r"\bBearer\s+\S+", re.I)
_CORRECTION_ZH = re.compile(
    r"(?:改成|改为|换个任务|不用.*改|取消.*改|别做.*改|不要做.*改|"
    r"(?:^|[，,\s])(?:不对|算了|不是)[，,\s]*(?:改成|改为|改去|换去|帮我(?:打开|导出|整理|查|发|写|搜索)))"
)
_CORRECTION_EN = re.compile(
    r"^(?:(?:no|actually|wait|instead|cancel that|forget that)[,\s]+)?(?:switch to|change to|instead[, ]+|open a new|do )",
    re.I,
)
_STEERING_ZH_DEICTIC = re.compile(
    r"(?:上面|下面|左边|右边|左侧|右侧|左上|左下|右上|右下|中间|旁边|那个|这个|这里|那儿|这儿|"
    r"上一个|下一个|第一个|第二个|第三个|最后一个|往[上下左右]|再[上下左右]|稍微|一点点?|多滑|再滑|"
    r"换[个一]?[上下左右边侧]|点[上下左右边侧]|选第|第[一二三四五1-9]个)"
)
_STEERING_ZH_CONSTRAINT = re.compile(r"^(?:先看|先点|先选|只看|不要点|别点|别发|不要发|先别发|继续|接着|恢复刚才)")
_STEERING_SHORT_ACK = re.compile(
    r"^(?:继续|好|好的|确定|确认|对|是的|再试一次|再点一下|点一下|回车|continue|resume|confirm|yes|ok|go ahead|try again)[。！!.,\s]*$",
    re.I,
)
_STEERING_EN_DEICTIC = re.compile(
    r"^(?:(?:no|not that one|try|click|pick|select|scroll|move|go)[,\s]+)*"
    r"(?:the )?(?:top|bottom|left|right|middle|upper|lower|first|second|third|last|next|previous|other|above|below)"
    r"(?: one| button| item| link| tab| row)?(?:\s+(?:a bit|slightly|more|again))?[.,!\s]*$",
    re.I,
)
_NEW_TASK_VERBS_ZH = re.compile(r"(?:帮我(?:打开|导出|整理|发送|查询|搜索|创建|写|总结)|导出.+报|发(?:邮件|消息|周报))")


def _looks_secret_word(word: str) -> bool:
    core = word.strip(".,:;()[]{}'\"<>，。；：！“”")
    if _SECRET_PREFIXES.match(core):
        return True
    return (
        len(core) >= 20
        and bool(re.fullmatch(r"[\w./+=-]+", core))
        and any(c.isalpha() for c in core)
        and any(c.isdigit() for c in core)
    )


def contains_sensitive_secret(text: str, *, scrub: Callable[[str], str] = _redact_secrets) -> bool:
    """Return True if text contains passwords, OTPs, bearer tokens, or API keys."""
    if not isinstance(text, str) or not text:
        return False
    if _contains_sensitive_intent(text) or _BEARER_PATTERN.search(text) or _SECRET_PREFIXES.search(text):
        return True
    if scrub(text) != text:
        return True
    return any(_looks_secret_word(w) for w in text.split())


def redact_memory_text(text: str, *, limit: int | None = None, scrub: Callable[[str], str] = _redact_secrets) -> str:
    """Scrub credentials and sensitive payloads before writing to RAM or SQLite."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = sanitize_memory_text(text, scrub=scrub)
    scrubbed_lines: list[str] = []
    for line in cleaned.splitlines():
        if _contains_sensitive_intent(line) and REDACT_MARK not in line:
            scrubbed_lines.append("[redacted_sensitive]")
            continue
        words = [REDACT_MARK if _looks_secret_word(w) else w for w in line.split(" ")]
        scrubbed_lines.append(" ".join(words))
    out = "\n".join(scrubbed_lines)
    return out[:limit] if limit is not None else out


def sanitize_action_for_memory(raw_line: str, *, scrub: Callable[[str], str] = _redact_secrets) -> str:
    """Redact sensitive typed values while keeping harmless commands inspectable."""
    line = (raw_line or "").strip()
    if not line:
        return ""
    if line.lower().startswith("type ") and contains_sensitive_secret(line[5:], scrub=scrub):
        return "type [redacted]"
    return redact_memory_text(line, limit=160, scrub=scrub)


def workspace_scope_key(workspace_id: str) -> str:
    """Derive a stable, non-sensitive SQLite namespace key for a workspace/user profile."""
    digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()[:16]
    return f"workspace/{digest}/"


def classify_utterance(text: str, *, has_active_goal: bool) -> Literal["new_goal", "steering", "correction"]:
    """Classify a user utterance into a primary-goal update vs a mid-task steering note."""
    cleaned = (text or "").strip()
    if cleaned.lower().startswith("user said:"):
        cleaned = cleaned[10:].strip()
    if not has_active_goal or not cleaned:
        return "new_goal"
    if _CORRECTION_ZH.search(cleaned):
        return "correction"
    if _STEERING_SHORT_ACK.fullmatch(cleaned):
        return "steering"
    if _STEERING_ZH_CONSTRAINT.match(cleaned) and len(cleaned) <= 18 and not _NEW_TASK_VERBS_ZH.search(cleaned):
        return "steering"
    if _STEERING_ZH_DEICTIC.search(cleaned) and len(cleaned) <= 24 and not _NEW_TASK_VERBS_ZH.search(cleaned):
        return "steering"
    if _STEERING_EN_DEICTIC.fullmatch(cleaned) and len(cleaned) <= 48:
        return "steering"
    if _CORRECTION_EN.match(cleaned) and not _STEERING_EN_DEICTIC.fullmatch(cleaned):
        return "correction"
    return "new_goal"


_CHECKPOINT_RESUME_RE = re.compile(
    r"^(?:请|好的?[,，\s]*)?(?:继续(?:刚才的任务|执行|做|吧|一下)?|接着(?:做|干|执行|吧)?|恢复(?:刚才(?:的任务)?)?|"
    r"resume|continue|go ahead|keep going)(?:[。！!.,\s]*)$",
    re.I,
)


def is_checkpoint_resume_phrase(text: str) -> bool:
    """Return True when a short utterance/text explicitly resumes a paused checkpoint or takeover."""
    cleaned = (text or "").strip()
    if cleaned.lower().startswith("user said:"):
        cleaned = cleaned[10:].strip()
    return bool(cleaned and len(cleaned) <= 32 and _CHECKPOINT_RESUME_RE.fullmatch(cleaned))


def compact_lines_budget(
    raw: str,
    *,
    max_chars: int = 1200,
    head_lines: int = 2,
    head_chars: int = 280,
    leading_newline: bool = False,
) -> str:
    """Trim existing note/compaction text on clean line boundaries without dynamic counters.

    When total length fits within `max_chars`, returns the input verbatim (with optional
    leading newline). When overflowing, retains earliest anchor line(s) + static `...`
    separator + newest tail lines so prefix bytes stay cache-stable and lines never chop mid-word.
    """
    text = (raw or "").strip("\n")
    if not text:
        return ""
    if len(text) <= max_chars:
        return ("\n" + text) if leading_newline else text
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 1:
        trimmed = text[-max_chars:]
        return ("\n" + trimmed) if leading_newline else trimmed

    head: list[str] = []
    head_used = 0
    for ln in lines[:head_lines]:
        if head and head_used + len(ln) + 1 > head_chars:
            break
        piece = ln[:head_chars] if not head else ln
        head.append(piece)
        head_used += len(piece) + 1

    rest = lines[len(head) :]
    if not rest:
        out = "\n".join(head)[:max_chars]
        return ("\n" + out) if leading_newline else out

    tail_budget = max(200, max_chars - head_used - 5)
    tail: list[str] = []
    tail_used = 0
    for ln in reversed(rest):
        cost = len(ln) + (1 if tail else 0)
        if tail and tail_used + cost > tail_budget:
            break
        piece = ln[-tail_budget:] if not tail and len(ln) > tail_budget else ln
        tail.append(piece)
        tail_used += len(piece) + (1 if len(tail) > 1 else 0)
    tail.reverse()

    omitted = len(rest) > len(tail)
    parts = list(head)
    if omitted:
        parts.append("...")
    parts.extend(tail)
    out = "\n".join(parts)
    if len(out) > max_chars:
        out = out[-max_chars:]
    return ("\n" + out) if leading_newline else out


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
    if length <= 0:
        return b""
    digest = hmac.digest
    # SDENC1 already uses a random binary key and HMAC-SHA256 on nonce ||
    # big-endian uint32 counter. RFC 8018 §5.2, U1 is exactly that operation
    # for counters 1..N. Keep block 0 explicit and batch the remaining blocks
    # in the native library, which releases the GIL. This is not password
    # stretching. Changing the count would break existing SDENC1 records.
    bulk = getattr(hashlib, "pbkdf2_hmac", None)
    if length >= 256 and bulk is not None:
        first = digest(key, nonce + bytes(4), "sha256")
        return first + bulk("sha256", key, nonce, 1, dklen=length - 32)
    blocks = (length + 31) // 32
    chunks = [digest(key, nonce + ctr.to_bytes(4, "big"), "sha256") for ctr in range(blocks)]
    return b"".join(chunks)[:length]


def _xor_bytes(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    return (int.from_bytes(data, "little") ^ int.from_bytes(mask, "little")).to_bytes(len(data), "little")


def seal_local_bytes(plain: bytes, key: bytes) -> bytes:
    """Authenticated local encryption-at-rest (HMAC-SHA256 CTR + EtM MAC, stdlib only)."""
    nonce = os.urandom(16)
    ks = _keystream(key, nonce, len(plain))
    ct = _xor_bytes(plain, ks)
    tag = hmac.digest(key, _ENC_MAGIC + nonce + ct, "sha256")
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
    expected = hmac.digest(key, _ENC_MAGIC + nonce + ct, "sha256")
    if not hmac.compare_digest(tag, expected):
        raise ValueError("MAC verification failed on encrypted memory blob")
    ks = _keystream(key, nonce, len(ct))
    return _xor_bytes(ct, ks)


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


_DEFAULT_RUN_SECURITY = _run_security


def _load_keychain_key(
    service: str,
    account: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[bytes | None, int | None]:
    if not (_SAFE_KEYCHAIN_ID.fullmatch(service) and _SAFE_KEYCHAIN_ID.fullmatch(account)):
        return None, None
    if runner is not None:
        try:
            proc = runner(
                [_SECURITY_BIN, "find-generic-password", "-s", service, "-a", account, "-w"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
    else:
        proc = _run_security([_SECURITY_BIN, "find-generic-password", "-s", service, "-a", account, "-w"])
    if proc is None:
        return None, None
    if proc.returncode != 0:
        return None, proc.returncode
    raw = (proc.stdout or "").strip()
    if not raw:
        return None, 0
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) >= 32:
            return decoded[:32], 0
    except Exception:
        pass
    try:
        decoded = bytes.fromhex(raw)
        if len(decoded) >= 32:
            return decoded[:32], 0
    except ValueError:
        pass
    return None, 0


def _save_keychain_key(
    service: str,
    account: str,
    key: bytes,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    if not (_SAFE_KEYCHAIN_ID.fullmatch(service) and _SAFE_KEYCHAIN_ID.fullmatch(account)):
        return False
    encoded = base64.b64encode(key).decode("ascii")
    # Pass the secret over stdin to `security -i` so it never appears in process argv.
    cmd = f'add-generic-password -U -s "{service}" -a "{account}" -w "{encoded}"\n'
    if runner is not None:
        try:
            proc = runner(
                [_SECURITY_BIN, "-i"],
                input=cmd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
    else:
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


def load_or_create_local_key(
    key_path: Path | None = None,
    *,
    use_keychain: bool | None = None,
    keychain_service: str | None = None,
    security_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bytes:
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
        service = keychain_service or _keychain_service()
        cache_key = (service, SKYDIVE_KEYCHAIN_ACCOUNT)
        use_cache = security_runner is None and _run_security is _DEFAULT_RUN_SECURITY and not legacy_path.exists()
        if use_cache:
            with _KEYCHAIN_KEY_CACHE_LOCK:
                cached = _KEYCHAIN_KEY_CACHE.get(cache_key)
            if cached is not None:
                return cached
        existing, rc = _load_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT, runner=security_runner)
        if existing is not None:
            if legacy_path.exists():
                _secure_unlink(legacy_path)
            if use_cache:
                with _KEYCHAIN_KEY_CACHE_LOCK:
                    _KEYCHAIN_KEY_CACHE[cache_key] = existing
            return existing
        # Non-44 Keychain failure (locked, denied, timeout, or unreadable item):
        # never fall through to generating a new plaintext key file on disk,
        # which would fail MAC decryption on an existing Keychain-encrypted DB.
        if rc != 44:
            _log.warning("skydive_keychain_unavailable service=%s returncode=%s", service, rc)
            raise KeychainUnavailableError(
                f"macOS Keychain unavailable for {service} (rc={rc}); refusing plaintext key fallback",
                returncode=rc,
            )
        if legacy_path.exists():
            raw = legacy_path.read_bytes()
            if len(raw) >= 32:
                migrated = raw[:32]
                if _save_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT, migrated, runner=security_runner):
                    _secure_unlink(legacy_path)
                    if security_runner is None and _run_security is _DEFAULT_RUN_SECURITY:
                        with _KEYCHAIN_KEY_CACHE_LOCK:
                            _KEYCHAIN_KEY_CACHE[cache_key] = migrated
                return migrated
        key = os.urandom(32)
        if _save_keychain_key(service, SKYDIVE_KEYCHAIN_ACCOUNT, key, runner=security_runner):
            if use_cache:
                with _KEYCHAIN_KEY_CACHE_LOCK:
                    _KEYCHAIN_KEY_CACHE[cache_key] = key
            return key
        _log.warning("skydive_keychain_save_failed service=%s", service)
        raise KeychainUnavailableError(
            f"macOS Keychain save failed for {service}; refusing plaintext key fallback",
            returncode=None,
        )

    if sys.platform == "win32":
        dpapi_path = Path.home() / ".stardive" / ".skydive_mem.dpapi"
        try:
            from ..raixis_auth import _windows_session_bytes

            if dpapi_path.exists() and not dpapi_path.is_symlink():
                raw = _windows_session_bytes(dpapi_path.read_bytes(), protect=False)
                if len(raw) >= 32:
                    return raw[:32]
            if not legacy_path.exists():
                key = os.urandom(32)
                _write_key_file_atomic(dpapi_path, _windows_session_bytes(key, protect=True))
                return key
        except Exception:
            pass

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
- inspect [X Y]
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
3. If the target page, window, or item is genuinely ambiguous — such as multiple open windows/tabs matching the request, a bare pronoun with nothing selected, a spoken name plus a format word (e.g. "XX PDF") WITHOUT explicitly qualifying folder vs file when BOTH a folder whose literal name includes that format word AND a real file with that extension appear side-by-side on screen, or multiple contacts sharing a name without a qualifier — do NOT guess or click. Output `ask QUESTION | Option 1 | Option 2` with 2-4 concise clickable options so the user can reply by voice or click once to continue.
4. If the target is uniquely identified (by an explicit type qualifier such as "真正的PDF文档" or "文件夹", by an existing highlighted selection when referring to the selected item, or by a unique role/department qualifier), act directly without asking for permission or confirmation.
   For voice-spoken Chinese person/contact lookup (`[Active voice goal]` / `voice ASR` homophones):
   - Match contacts by pronunciation/pinyin (e.g. "洪波" -> "王洪波"), not strict characters.
   - In search boxes, type lowercase full pinyin without spaces (e.g. `hongbo`) first; if 0 results, fall back once to recognized characters or near-homophone pinyin (z/zh, c/ch, s/sh, n/ng, l/n). Never convert `[Active text goal]`, non-person words, file names, or message body to pinyin.
   - Count individual contacts only (ignore group chats/messages/files): 1 same-pinyin match -> select; 2 or more -> `ask QUESTION | Option 1 | Option 2` with differentiators; 1 near-homophone -> open/view ok (name actual contact in `done`), ask before sending; 0 -> `ask` to confirm spelling.
5. Use one `click X Y` to click or select an item, including a file. Use `double_click X Y` only for an explicit double-click or to open a file in a list that requires it. Before `type`, click the target input unless visibly focused.
6. Never emit `done` in the same response as an unverified UI action (`click`, `double_click`, `type`, `key`). Execute the action first, inspect the next frame to visually confirm every requested effect (opened content/viewer, dropdown selection, typed text, save confirmation), and only then output `done REASON`.
7. If an expected control has not appeared yet (e.g. loading / delayed options), output `wait 500` rather than clicking empty space. If the cruise preview is too small to read or click accurately, use `inspect` (full screen) or `inspect X Y` (local zoom) before clicking.
8. When asked to point out a control, do not click. Use `draw_circle X Y R LABEL` with the same center X Y you would click, and a radius R that excludes adjacent controls. For an explicit box use `draw_box X Y W H LABEL` (top-left and size on the 0-1000 grid). Use `draw_label X Y TEXT` for text and `clear` to erase. End with `done`.
"""


@dataclass
class CompactionPolicy:
    max_hot_images: int = 2
    max_turns_before_compact: int = 12
    max_est_tokens: int = 32_000


@dataclass(frozen=True)
class PrimaryGoal:
    """User's main task objective, isolated from transient mid-task steering notes."""

    text: str
    step_id: int
    status: str = "active"
    updated_at: float = 0.0
    source: str = "voice"

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "step_id": self.step_id,
            "status": self.status,
            "updated_at": self.updated_at,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrimaryGoal | None:
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        return cls(
            text=text.strip()[:600],
            step_id=int(data.get("step_id") or 0),
            status=str(data.get("status") or "active"),
            updated_at=float(data.get("updated_at") or 0.0),
            source=str(data.get("source") or "voice"),
        )


@dataclass(frozen=True)
class SteeringNote:
    """Mid-task directional/local adjustment that refines without erasing PrimaryGoal."""

    text: str
    step_id: int
    ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "step_id": self.step_id, "ts": self.ts}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SteeringNote | None:
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        return cls(text=text.strip()[:240], step_id=int(data.get("step_id") or 0), ts=float(data.get("ts") or 0.0))


@dataclass(frozen=True)
class FailureRecord:
    """Structured execution failure used for anti-loop avoidance across steps and reconnects."""

    step_id: int
    verb: str
    raw: str
    reason: str
    x_norm: int | None = None
    y_norm: int | None = None
    x_px: int | None = None
    y_px: int | None = None
    frame_w: int = 0
    frame_h: int = 0
    frame_hash: str = ""
    hits: int = 1
    avoid_radius_px: int = 16
    ts: float = 0.0

    def avoidance_key(self) -> str:
        # Expose only 0..1000 normalized grid coordinates to the model (ADR 0002).
        loc = f" avoid=({self.x_norm},{self.y_norm})" if self.x_norm is not None and self.y_norm is not None else ""
        return f"{self.raw[:100]} -> {self.reason[:64]}{loc}"

    def format_line(self) -> str:
        return f"[step {self.step_id}] {self.avoidance_key()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "verb": self.verb,
            "raw": self.raw,
            "reason": self.reason,
            "x_norm": self.x_norm,
            "y_norm": self.y_norm,
            "x_px": self.x_px,
            "y_px": self.y_px,
            "frame_w": self.frame_w,
            "frame_h": self.frame_h,
            "frame_hash": self.frame_hash,
            "hits": self.hits,
            "avoid_radius_px": self.avoid_radius_px,
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FailureRecord | None:
        verb = data.get("verb")
        reason = data.get("reason")
        if not isinstance(verb, str) or not isinstance(reason, str):
            return None
        return cls(
            step_id=int(data.get("step_id") or 0),
            verb=verb,
            raw=str(data.get("raw") or verb)[:160],
            reason=reason[:80],
            x_norm=int(data["x_norm"]) if data.get("x_norm") is not None else None,
            y_norm=int(data["y_norm"]) if data.get("y_norm") is not None else None,
            x_px=int(data["x_px"]) if data.get("x_px") is not None else None,
            y_px=int(data["y_px"]) if data.get("y_px") is not None else None,
            frame_w=int(data.get("frame_w") or 0),
            frame_h=int(data.get("frame_h") or 0),
            frame_hash=str(data.get("frame_hash") or "")[:64],
            hits=max(1, int(data.get("hits") or 1)),
            avoid_radius_px=int(data.get("avoid_radius_px") or 16),
            ts=float(data.get("ts") or 0.0),
        )


@dataclass(frozen=True)
class StepSummary:
    """Compact index entry so the model knows valid `step_id`s for `load_history`."""

    step_id: int
    has_frame: bool
    action: str = ""
    receipt: str = ""
    ts: float = 0.0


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


@dataclass(frozen=True, slots=True)
class CheckpointSnapshot:
    """Copy only immutable records on the owner loop. Encode on the writer."""

    step_counter: int
    primary: PrimaryGoal | None
    steering: tuple[SteeringNote, ...]
    failures: tuple[FailureRecord, ...]
    actions: tuple[str, ...]

    def encode(self, scrub: Callable[[str], str] | None = None) -> str:
        # Scrub values before JSON escaping. A rotated credential may itself
        # contain quotes, and replacing text in serialized JSON can break keys.
        def record(item: PrimaryGoal | SteeringNote | FailureRecord) -> dict[str, Any]:
            values = item.to_dict()
            if scrub is not None:
                for name, value in values.items():
                    if isinstance(value, str) and name in ("text", "raw", "reason"):
                        values[name] = scrub(value)
            return values

        return json.dumps(
            {
                "version": 1,
                "step_counter": self.step_counter,
                "primary_goal": record(self.primary) if self.primary else None,
                "steering_notes": [record(note) for note in self.steering],
                "failures": [record(failure) for failure in self.failures],
                "live_actions": [scrub(action) for action in self.actions] if scrub is not None else self.actions,
            },
            ensure_ascii=False,
        )


class ColdMemoryStore:
    """Local 4-table SQLite cold store matching the Skydive memory schema.

    Optionally encrypts sensitive payloads at rest (`tasks.title`, `tasks.meta_json`,
    VFS `files.content`, `history_items.summary`, and `history_blobs.data`) using
    authenticated local encryption (`SDENC1`), and enforces bounded `:memory:`
    frame rings, disk quota, 4-table TTL expiry, shared-blob-safe orphan GC, and VACUUM.
    """

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        encrypt: bool = False,
        encryption_key: bytes | None = None,
        reuse_frames: bool = False,
        max_db_bytes: int = DEFAULT_MAX_DB_BYTES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_memory_frames: int = DEFAULT_MAX_MEMORY_FRAMES,
        max_memory_blob_bytes: int = DEFAULT_MAX_MEMORY_BLOB_BYTES,
        max_memory_items: int = DEFAULT_MAX_MEMORY_ITEMS,
    ) -> None:
        self.path = str(path)
        self._managed_clear_marker: Path | None = None
        self._managed_clear_recorded = False
        self.max_db_bytes = max_db_bytes
        self.ttl_seconds = ttl_seconds
        self.max_memory_frames = max_memory_frames
        self.max_memory_blob_bytes = max_memory_blob_bytes
        self.max_memory_items = max_memory_items
        self._lock = threading.RLock()
        self._read_uri = None if self.path == ":memory:" else Path(path).absolute().as_uri() + "?mode=ro"
        self._frame_refs: OrderedDict[tuple, str] | None = OrderedDict() if reuse_frames else None
        self._writes_since_gc = 0
        self._wal_hardened = False
        self._enc_key: bytes | None = (
            encryption_key if encryption_key is not None else (load_or_create_local_key() if encrypt else None)
        )
        if self.path != ":memory:":
            db_path = Path(self.path)
            wal_path = Path(f"{self.path}-wal")
            shm_path = Path(f"{self.path}-shm")
            if db_path.parent.is_symlink() or db_path.is_symlink() or wal_path.is_symlink() or shm_path.is_symlink():
                raise OSError("refusing symlink for memory database")
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    home_resolved = Path.home().resolve()
                    parent_resolved = db_path.parent.resolve()
                    parent_info = db_path.parent.lstat()
                    if (
                        parent_resolved != home_resolved
                        and parent_info.st_uid == os.getuid()
                        and not (parent_info.st_mode & stat.S_ISVTX)
                    ):
                        os.chmod(db_path.parent, 0o700)
                except OSError:
                    pass
        self.db = sqlite3.connect(self.path, timeout=15.0 if self.path != ":memory:" else 5.0, check_same_thread=False)
        try:
            if self.path == ":memory:":
                self.db.execute("PRAGMA auto_vacuum=FULL;")
                self.db.execute("PRAGMA cache_size=-4096;")
                self.db.execute("PRAGMA journal_mode=WAL;")
            else:
                self.db.execute("PRAGMA busy_timeout=5000;")
                self.db.execute("PRAGMA synchronous=NORMAL;")
                cur_mode = self.db.execute("PRAGMA journal_mode;").fetchone()
                if not cur_mode or str(cur_mode[0]).lower() != "wal":
                    self.db.execute("PRAGMA journal_mode=WAL;")
                self.db.execute("PRAGMA journal_size_limit=16777216;")
                self._harden_db_files()
            self._init_schema()
            self._harden_db_files()
        except BaseException:
            with suppress(Exception):
                self.db.close()
            raise

    def _harden_db_files(self) -> None:
        """Tighten POSIX file permissions on the SQLite DB and its WAL/SHM sidecars without TOCTOU."""
        if self.path == ":memory:" or os.name != "posix":
            self._wal_hardened = True
            return
        wal_seen = False
        shm_seen = False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        uid = os.getuid()
        for candidate in (self.path, f"{self.path}-wal", f"{self.path}-shm"):
            fd = -1
            try:
                fd = os.open(candidate, flags)
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_uid == uid:
                    os.fchmod(fd, 0o600)
                    if candidate.endswith("-wal"):
                        wal_seen = True
                    elif candidate.endswith("-shm"):
                        shm_seen = True
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        if wal_seen and shm_seen:
            self._wal_hardened = True

    def _init_schema(self) -> None:
        existing_tables = {
            row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if not ({"tasks", "files", "history_items", "history_blobs"} - existing_tables):
            self._migrate_schema()
            return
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
                receipt TEXT NOT NULL DEFAULT '',
                scope_key TEXT NOT NULL DEFAULT '',
                logical_step INTEGER NOT NULL DEFAULT 0,
                archived_at REAL NOT NULL DEFAULT 0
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
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Idempotently add scope/logical_step/archived_at columns and indexes to existing DBs."""
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(history_items)").fetchall()}
        existing_idx = {
            row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        needed_cols = {"scope_key", "logical_step", "archived_at"} - cols
        needed_idx = {
            "idx_history_scope_step",
            "idx_history_expiry",
            "idx_history_frame_ref",
            "idx_history_audio_ref",
        } - existing_idx
        if not needed_cols and not needed_idx:
            return
        with self._lock, self.db:
            if "scope_key" in needed_cols:
                self.db.execute("ALTER TABLE history_items ADD COLUMN scope_key TEXT NOT NULL DEFAULT ''")
            if "logical_step" in needed_cols:
                self.db.execute("ALTER TABLE history_items ADD COLUMN logical_step INTEGER NOT NULL DEFAULT 0")
            if "archived_at" in needed_cols:
                self.db.execute("ALTER TABLE history_items ADD COLUMN archived_at REAL NOT NULL DEFAULT 0")
            if "idx_history_scope_step" in needed_idx:
                self.db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_history_scope_step ON history_items(scope_key, logical_step)"
                )
            if "idx_history_expiry" in needed_idx:
                self.db.execute("CREATE INDEX IF NOT EXISTS idx_history_expiry ON history_items(archived_at)")
            if "idx_history_frame_ref" in needed_idx:
                self.db.execute("CREATE INDEX IF NOT EXISTS idx_history_frame_ref ON history_items(frame_blob_id)")
            if "idx_history_audio_ref" in needed_idx:
                self.db.execute("CREATE INDEX IF NOT EXISTS idx_history_audio_ref ON history_items(audio_blob_id)")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def purge(self, *, prefix: str = "", archive_ids: Sequence[int] = ()) -> None:
        """Delete tasks, VFS files, history items, and blobs for this session (or entire store if unprefixed)."""
        self.purge_scope(prefix, vacuum=False, archive_ids=archive_ids)

    def purge_scope(
        self,
        prefix: str = "",
        *,
        vacuum: bool = False,
        archive_ids: Sequence[int] = (),
    ) -> dict[str, int]:
        """Delete all rows across the 4 tables for `prefix` (or the entire DB when `prefix == ''`)."""
        removed: dict[str, int] = {}
        with self._lock, self.db:
            if not prefix:
                for table in ("history_items", "history_blobs", "files", "tasks"):
                    cur = self.db.execute(f"DELETE FROM {table}")
                    removed[table] = max(0, cur.rowcount or 0)
            else:
                plen = len(prefix)
                c1 = self.db.execute(
                    "DELETE FROM history_items WHERE scope_key = ? "
                    "OR (frame_blob_id IS NOT NULL AND substr(frame_blob_id, 1, ?) = ?) "
                    "OR (audio_blob_id IS NOT NULL AND substr(audio_blob_id, 1, ?) = ?)",
                    (prefix, plen, prefix, plen, prefix),
                )
                extra_items = 0
                if archive_ids:
                    placeholders = ",".join("?" for _ in archive_ids)
                    cx = self.db.execute(
                        f"DELETE FROM history_items WHERE step_id IN ({placeholders})", tuple(archive_ids)
                    )
                    extra_items = max(0, cx.rowcount or 0)
                c2 = self.db.execute(
                    "DELETE FROM history_blobs WHERE substr(blob_id, 1, ?) = ? "
                    "AND NOT EXISTS (SELECT 1 FROM history_items WHERE frame_blob_id = history_blobs.blob_id) "
                    "AND NOT EXISTS (SELECT 1 FROM history_items WHERE audio_blob_id = history_blobs.blob_id)",
                    (plen, prefix),
                )
                c3 = self.db.execute("DELETE FROM files WHERE substr(path, 1, ?) = ?", (plen, prefix))
                c4 = self.db.execute("DELETE FROM tasks WHERE substr(task_id, 1, ?) = ?", (plen, prefix))
                removed = {
                    "history_items": max(0, c1.rowcount or 0) + extra_items,
                    "history_blobs": max(0, c2.rowcount or 0),
                    "files": max(0, c3.rowcount or 0),
                    "tasks": max(0, c4.rowcount or 0),
                }
            if self._frame_refs is not None:
                if not prefix:
                    self._frame_refs.clear()
                else:
                    self._prune_frame_refs()
        if vacuum and self.path != ":memory:":
            self._checkpoint_and_vacuum(force=True, raise_on_error=True)
        return removed

    def max_logical_step(self, prefix: str = "") -> int:
        """Return the highest persisted logical_step for `prefix` (0 if none)."""
        with self._lock:
            if prefix:
                row = self.db.execute(
                    "SELECT COALESCE(MAX(CASE WHEN logical_step > 0 THEN logical_step ELSE abs(step_id) END), 0) "
                    "FROM history_items WHERE scope_key = ?",
                    (prefix,),
                ).fetchone()
            else:
                row = self.db.execute(
                    "SELECT COALESCE(MAX(CASE WHEN logical_step > 0 THEN logical_step ELSE abs(step_id) END), 0) "
                    "FROM history_items"
                ).fetchone()
        return int(row[0] or 0) if row else 0

    def delete_file(self, path: str) -> None:
        """Remove a single VFS file entry if present."""
        with self._lock:
            self.db.execute("DELETE FROM files WHERE path = ?", (path,))
            self.db.commit()
            if not self._wal_hardened:
                self._harden_db_files()

    def delete_task(self, task_id: str) -> None:
        """Remove a single task entry if present."""
        with self._lock:
            self.db.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            self.db.commit()
            if not self._wal_hardened:
                self._harden_db_files()

    def upsert_task(
        self,
        task_id: str,
        title: str,
        status: str = "active",
        meta: dict[str, Any] | None = None,
        *,
        scrub: Callable[[str], str] = _redact_secrets,
    ) -> None:
        now = time.time()
        safe_title = sanitize_memory_text(title, scrub=scrub)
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
            if not self._wal_hardened:
                self._harden_db_files()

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

    def write_file(self, path: str, content: str, *, redact: bool = True) -> None:
        now = time.time()
        clean_content = redact_memory_text(content) if redact else content
        stored = self._seal_text(clean_content)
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
            if not self._wal_hardened:
                self._harden_db_files()

    def write_checkpoint(self, path: str, snapshot: CheckpointSnapshot) -> None:
        self.write_file(path, snapshot.encode(batch_redactor()), redact=False)

    def append_note(self, path: str, line: str, *, scrub: Callable[[str], str] = _redact_secrets) -> None:
        safe_line = redact_memory_text(line, scrub=scrub).strip()
        with self._lock:
            existing = self.read_file(path) or ""
            updated = (existing + "\n" + safe_line).strip() if existing else safe_line
            if len(updated) > MAX_VFS_NOTE_CHARS:
                updated = updated[-MAX_VFS_NOTE_CHARS:]
            self.write_file(path, updated, redact=False)

    def read_file(self, path: str) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT content FROM files WHERE path = ?", (path,)).fetchone()
        return self._open_text(row[0]) if row else None

    def read_file_with_ts(self, path: str) -> tuple[str, float] | None:
        with self._lock:
            row = self.db.execute("SELECT content, updated_at FROM files WHERE path = ?", (path,)).fetchone()
        return (self._open_text(row[0]), float(row[1] or 0.0)) if row else None

    def list_files(
        self,
        *,
        prefix: str = "",
        include_internal: bool = False,
        max_age_s: float | None = None,
        now: float | None = None,
    ) -> dict[str, str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT path, content, updated_at FROM files WHERE substr(path, 1, ?) = ? ORDER BY path ASC",
                (len(prefix), prefix),
            ).fetchall()
        ts_now = time.time() if now is None else now
        out: dict[str, str] = {}
        for full_path, raw_content, updated_at in rows:
            rel = full_path.removeprefix(prefix)
            if not include_internal and rel == CHECKPOINT_VFS_PATH:
                continue
            if max_age_s is not None and max_age_s > 0 and updated_at and (ts_now - float(updated_at)) > max_age_s:
                continue
            out[rel] = self._open_text(raw_content)
        return out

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
            bid = self._insert_blob(blob_id, kind, mime, data, (width, height, src_width, src_height))
        if not self._wal_hardened:
            self._harden_db_files()
        return bid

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

    def _delete_orphan_media_blobs(self) -> int:
        cur = self.db.execute(
            """
            DELETE FROM history_blobs
            WHERE (blob_id LIKE '%frame:%' OR blob_id LIKE '%audio:%')
              AND NOT EXISTS (SELECT 1 FROM history_items WHERE frame_blob_id = history_blobs.blob_id)
              AND NOT EXISTS (SELECT 1 FROM history_items WHERE audio_blob_id = history_blobs.blob_id)
            """
        )
        return max(0, cur.rowcount or 0)

    def _prune_frame_refs(self) -> None:
        if not self._frame_refs:
            return
        live = {r[0] for r in self.db.execute("SELECT blob_id FROM history_blobs").fetchall()}
        for k in [k for k, bid in self._frame_refs.items() if bid not in live]:
            self._frame_refs.pop(k, None)

    def _enforce_memory_bounds(self) -> int:
        """Keep `:memory:` stores strictly bounded in both frame count and RAM bytes."""
        deleted_items = 0
        if self.max_memory_frames > 0:
            rows = self.db.execute(
                "SELECT step_id FROM history_items WHERE frame_blob_id IS NOT NULL ORDER BY archived_at ASC, abs(step_id) ASC"
            ).fetchall()
            excess = len(rows) - self.max_memory_frames
            if excess > 0:
                to_drop = [(r[0],) for r in rows[:excess]]
                self.db.executemany("DELETE FROM history_items WHERE step_id = ?", to_drop)
                deleted_items += len(to_drop)

        if self.max_memory_items > 0:
            rows = self.db.execute(
                "SELECT step_id FROM history_items ORDER BY archived_at ASC, abs(step_id) ASC"
            ).fetchall()
            excess = len(rows) - self.max_memory_items
            if excess > 0:
                to_drop = [(r[0],) for r in rows[:excess]]
                self.db.executemany("DELETE FROM history_items WHERE step_id = ?", to_drop)
                deleted_items += len(to_drop)

        if deleted_items:
            self._delete_orphan_media_blobs()

        if self.max_memory_blob_bytes > 0:
            while True:
                total_bytes = int(
                    self.db.execute("SELECT COALESCE(SUM(length(data)), 0) FROM history_blobs").fetchone()[0] or 0
                )
                if total_bytes <= self.max_memory_blob_bytes:
                    break
                oldest = self.db.execute(
                    "SELECT step_id FROM history_items WHERE frame_blob_id IS NOT NULL OR audio_blob_id IS NOT NULL "
                    "ORDER BY archived_at ASC, abs(step_id) ASC LIMIT 4"
                ).fetchall()
                if not oldest:
                    break
                self.db.executemany("DELETE FROM history_items WHERE step_id = ?", [(r[0],) for r in oldest])
                deleted_items += len(oldest)
                self._delete_orphan_media_blobs()
        return deleted_items

    def _archive_turn(self, turn: TurnRecord, prefix: str, *, scrub: Callable[[str], str] | None = None) -> int:
        # One transaction per step. A failed receipt must not leave its media
        # behind, or publish a reference that a later turn could reuse.
        refs = self._frame_refs
        frame = turn.frame
        key = None
        frame_blob_id = audio_blob_id = None
        now = time.time()
        sensitive = _contains_sensitive_intent(turn.user_text)
        # Take a fresh snapshot on the writer, separate from the enqueue
        # pass. Avoid repeated environment and proxy lookups for each field.
        if scrub is None:
            scrub = batch_redactor()
        safe_user = redact_memory_text(turn.user_text, limit=200, scrub=scrub)
        safe_assistant = sanitize_memory_text(turn.assistant_text, redact_type_lines=sensitive, scrub=scrub)
        safe_assistant = "\n".join(
            sanitize_action_for_memory(line, scrub=scrub) for line in safe_assistant.splitlines() if line.strip()
        )[:200]
        safe_receipt = redact_memory_text(turn.receipt, limit=200, scrub=scrub)
        with self._lock, self.db:
            if frame is not None:
                size = (frame.width, frame.height, frame.src_width, frame.src_height)
                if refs is not None:
                    key = (prefix, size, hashlib.sha256(frame.jpeg).digest())
                    candidate = refs.get(key)
                    if candidate is not None:
                        if self.db.execute("SELECT 1 FROM history_blobs WHERE blob_id = ?", (candidate,)).fetchone():
                            frame_blob_id = candidate
                        else:
                            refs.pop(key, None)
                if frame_blob_id is None:
                    bid = f"{prefix}frame:{turn.step_id}:{os.urandom(6).hex()}" if prefix else f"frame:{turn.step_id}"
                    frame_blob_id = self._insert_blob(bid, "frame", "image/jpeg", frame.jpeg, size)
            if turn.audio_wav:
                aid = f"{prefix}audio:{turn.step_id}:{os.urandom(6).hex()}" if prefix else f"audio:{turn.step_id}"
                audio_blob_id = self._insert_blob(aid, "audio", "audio/wav", turn.audio_wav)
            summary = self._seal_text(f"U: {safe_user} | A: {safe_assistant}")
            # Allocate below all existing keys in the INSERT itself, so concurrent
            # connections cannot claim the same row. Legacy steps start at one.
            cursor = self.db.execute(
                """
                INSERT OR REPLACE INTO history_items
                    (step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt, scope_key, logical_step, archived_at)
                VALUES (COALESCE(?, (SELECT COALESCE(min(step_id), 0) - 1 FROM history_items WHERE step_id < 0)),
                        ?, 'turn', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    None if prefix else turn.step_id,
                    turn.ts,
                    summary,
                    frame_blob_id,
                    audio_blob_id,
                    safe_receipt,
                    prefix,
                    turn.step_id,
                    now,
                ),
            )
            pruned = self._enforce_memory_bounds() if self.path == ":memory:" else 0
            if refs is not None:
                if pruned:
                    self._prune_frame_refs()
                if key is not None:
                    assert frame_blob_id is not None
                    refs[key] = frame_blob_id
                    refs.move_to_end(key)
                    if len(refs) > _ARCHIVE_ID_LIMIT:
                        refs.popitem(last=False)
            last_row = cursor.lastrowid
        if not self._wal_hardened:
            self._harden_db_files()
        self._writes_since_gc += 1
        if self.path != ":memory:" and self._writes_since_gc >= _GC_INTERVAL_WRITES:
            self._writes_since_gc = 0
            self.gc(now=now, vacuum=False)
        assert last_row is not None
        return last_row

    def list_history(self, *, prefix: str = "", limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if prefix:
                sql = (
                    "SELECT step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt, logical_step, archived_at "
                    "FROM history_items WHERE scope_key = ? "
                    "OR (scope_key = '' AND ((frame_blob_id IS NOT NULL AND substr(frame_blob_id, 1, ?) = ?) "
                    "OR (audio_blob_id IS NOT NULL AND substr(audio_blob_id, 1, ?) = ?))) "
                    "ORDER BY CASE WHEN logical_step > 0 THEN logical_step ELSE abs(step_id) END DESC, archived_at DESC"
                )
                params: tuple[Any, ...] = (prefix, len(prefix), prefix, len(prefix), prefix)
                if limit is not None:
                    sql += " LIMIT ?"
                    params = (*params, limit)
                rows = self.db.execute(sql, params).fetchall()
                rows.reverse()
            else:
                sql = (
                    "SELECT step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt, logical_step, archived_at "
                    "FROM history_items ORDER BY ts ASC"
                )
                if limit is not None:
                    sql = (
                        "SELECT step_id, ts, role, summary, frame_blob_id, audio_blob_id, receipt, logical_step, archived_at "
                        "FROM history_items ORDER BY archived_at DESC, abs(step_id) DESC LIMIT ?"
                    )
                    rows = self.db.execute(sql, (limit,)).fetchall()
                    rows.reverse()
                else:
                    rows = self.db.execute(sql).fetchall()
        return [
            {
                "step_id": r[0],
                "archive_id": r[0],
                "ts": r[1],
                "role": r[2],
                "summary": self._open_text(r[3]),
                "has_frame": bool(r[4]),
                "frame_blob_id": r[4],
                "audio_blob_id": r[5],
                "receipt": r[6],
                "logical_step": r[7] if r[7] > 0 else abs(r[0]),
                "archived_at": r[8],
            }
            for r in rows
        ]

    def load_scope_frame(self, prefix: str, logical_step: int) -> ScaledFrame | None:
        """Load the most recent non-expired archived frame for `(prefix, logical_step)` via WAL reader."""
        cutoff = (time.time() - self.ttl_seconds) if self.ttl_seconds > 0 else 0.0

        def _query(db: sqlite3.Connection) -> ScaledFrame | None:
            row = db.execute(
                """
                SELECT step_id, archived_at FROM history_items
                WHERE scope_key = ? AND logical_step = ? AND frame_blob_id IS NOT NULL
                ORDER BY archived_at DESC, abs(step_id) DESC
                LIMIT 1
                """,
                (prefix, logical_step),
            ).fetchone()
            if not row:
                return None
            if cutoff > 0 and row[1] and float(row[1]) < cutoff:
                return None
            frame = self._load_frame(db, row[0], prefix)
            return replace(frame, seq=logical_step) if frame is not None else None

        if self._read_uri is not None:
            with closing(sqlite3.connect(self._read_uri, uri=True, timeout=2.0)) as db:
                db.execute("PRAGMA busy_timeout=2000;")
                return _query(db)
        with self._lock:
            return _query(self.db)

    def load_step_frame(self, step_id: int) -> ScaledFrame | None:
        with self._lock:
            return self._load_frame(self.db, step_id)

    def load_committed_frame(self, archive_id: int, prefix: str) -> ScaledFrame | None:
        """Use a short-lived WAL reader for an already committed live step."""
        assert self._read_uri is not None and prefix
        with closing(sqlite3.connect(self._read_uri, uri=True, timeout=2.0)) as db:
            db.execute("PRAGMA busy_timeout=2000;")
            return self._load_frame(db, archive_id, prefix)

    def _load_frame(self, db: sqlite3.Connection, step_id: int, prefix: str = "") -> ScaledFrame | None:
        row = db.execute(
            "SELECT ts, frame_blob_id, archived_at FROM history_items WHERE step_id = ?", (step_id,)
        ).fetchone()
        if not row or not row[1] or not row[1].startswith(prefix):
            return None
        if self.ttl_seconds > 0 and row[2] and float(row[2]) < (time.time() - self.ttl_seconds):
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

    def table_counts(self, prefix: str | None = None) -> dict[str, int]:
        """Row counts across all 4 tables (optionally filtered by scope prefix)."""
        with self._lock:
            if not prefix:
                return {
                    table: int(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                    for table in ("tasks", "files", "history_items", "history_blobs")
                }
            n = len(prefix)
            return {
                "tasks": int(
                    self.db.execute(
                        "SELECT COUNT(*) FROM tasks WHERE substr(task_id, 1, ?) = ?", (n, prefix)
                    ).fetchone()[0]
                ),
                "files": int(
                    self.db.execute("SELECT COUNT(*) FROM files WHERE substr(path, 1, ?) = ?", (n, prefix)).fetchone()[
                        0
                    ]
                ),
                "history_items": int(
                    self.db.execute("SELECT COUNT(*) FROM history_items WHERE scope_key = ?", (prefix,)).fetchone()[0]
                ),
                "history_blobs": int(
                    self.db.execute(
                        "SELECT COUNT(*) FROM history_blobs WHERE substr(blob_id, 1, ?) = ?", (n, prefix)
                    ).fetchone()[0]
                ),
            }

    def db_size_bytes(self) -> int:
        """Current storage footprint in bytes (DB + WAL + SHM on disk; pages in `:memory:`)."""
        if self.path == ":memory:":
            with self._lock:
                pages = int(self.db.execute("PRAGMA page_count").fetchone()[0] or 0)
                page_size = int(self.db.execute("PRAGMA page_size").fetchone()[0] or 4096)
            return pages * page_size
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(self.path + suffix)
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                continue
        return total

    def _logical_db_bytes(self) -> int:
        pages = int(self.db.execute("PRAGMA page_count").fetchone()[0] or 0)
        free = int(self.db.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        page_size = int(self.db.execute("PRAGMA page_size").fetchone()[0] or 4096)
        return max(0, pages - free) * page_size

    def _checkpoint_and_vacuum(self, *, force: bool = False, raise_on_error: bool = False) -> bool:
        if self.path == ":memory:":
            return False
        with _db_maint_lock(self.path), self._lock:
            if self.db.in_transaction:
                if raise_on_error:
                    raise sqlite3.OperationalError("cannot VACUUM inside an active transaction")
                return False
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if not force:
                    pages = int(self.db.execute("PRAGMA page_count").fetchone()[0] or 0)
                    free = int(self.db.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                    page_size = int(self.db.execute("PRAGMA page_size").fetchone()[0] or 4096)
                    if free * page_size < max(4 * 1024 * 1024, (pages * page_size) // 4):
                        return False
                self.db.execute("VACUUM")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                return True
            except sqlite3.Error:
                if raise_on_error:
                    raise
                return False

    def gc(self, *, now: float | None = None, vacuum: bool = False) -> dict[str, int]:
        """Enforce 4-table TTL expiry, shared-blob-safe orphan cleanup, disk quota, and optional VACUUM."""
        ts_now = time.time() if now is None else now
        expired_items = 0
        quota_items = 0
        orphan_blobs = 0
        with self._lock, self.db:
            if self.ttl_seconds > 0:
                cutoff = ts_now - self.ttl_seconds
                cur = self.db.execute("DELETE FROM history_items WHERE archived_at > 0 AND archived_at < ?", (cutoff,))
                expired_items += max(0, cur.rowcount or 0)
                cur_tasks = self.db.execute("DELETE FROM tasks WHERE updated_at > 0 AND updated_at < ?", (cutoff,))
                expired_items += max(0, cur_tasks.rowcount or 0)
                cur_files = self.db.execute("DELETE FROM files WHERE updated_at > 0 AND updated_at < ?", (cutoff,))
                expired_items += max(0, cur_files.rowcount or 0)
                cur_blobs = self.db.execute(
                    """
                    DELETE FROM history_blobs
                    WHERE created_at > 0 AND created_at < ?
                      AND NOT EXISTS (SELECT 1 FROM history_items WHERE frame_blob_id = history_blobs.blob_id)
                      AND NOT EXISTS (SELECT 1 FROM history_items WHERE audio_blob_id = history_blobs.blob_id)
                    """,
                    (cutoff,),
                )
                orphan_blobs += max(0, cur_blobs.rowcount or 0)
            orphan_blobs += self._delete_orphan_media_blobs()

            if self.path == ":memory:":
                quota_items += self._enforce_memory_bounds()
            elif self.max_db_bytes > 0:
                target_bytes = int(self.max_db_bytes * 0.8)
                over_quota = max(self._logical_db_bytes(), self.db_size_bytes()) > self.max_db_bytes
                while over_quota and self._logical_db_bytes() > target_bytes:
                    batch = self.db.execute(
                        "SELECT step_id FROM history_items ORDER BY archived_at ASC, abs(step_id) ASC LIMIT 16"
                    ).fetchall()
                    if batch:
                        self.db.executemany("DELETE FROM history_items WHERE step_id = ?", [(r[0],) for r in batch])
                        quota_items += len(batch)
                        orphan_blobs += self._delete_orphan_media_blobs()
                        continue
                    old_files = self.db.execute("SELECT path FROM files ORDER BY updated_at ASC LIMIT 8").fetchall()
                    if old_files:
                        self.db.executemany("DELETE FROM files WHERE path = ?", [(r[0],) for r in old_files])
                        quota_items += len(old_files)
                        continue
                    old_tasks = self.db.execute("SELECT task_id FROM tasks ORDER BY updated_at ASC LIMIT 8").fetchall()
                    if old_tasks:
                        self.db.executemany("DELETE FROM tasks WHERE task_id = ?", [(r[0],) for r in old_tasks])
                        quota_items += len(old_tasks)
                        continue
                    break
            if expired_items or quota_items or orphan_blobs:
                self._prune_frame_refs()
        vacuumed = False
        if self.path != ":memory:":
            need_vacuum = (
                vacuum or quota_items > 0 or (self.max_db_bytes > 0 and self.db_size_bytes() > self.max_db_bytes)
            )
            if need_vacuum:
                vacuumed = self._checkpoint_and_vacuum(force=vacuum or quota_items > 0)
        return {
            "expired_items": expired_items,
            "quota_items": quota_items,
            "orphan_blobs": orphan_blobs,
            "vacuumed": int(vacuumed),
        }


class ContextManager:
    """Single-owner fast-brain context manager: Append-Only hot window + cold archive."""

    def __init__(
        self,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        *,
        policy: CompactionPolicy | None = None,
        store: ColdMemoryStore | None = None,
        scope_key: str | None = None,
        hydrate: bool = True,
    ) -> None:
        self.system_prompt = system_prompt
        self.policy = policy or CompactionPolicy()
        self.store = store or ColdMemoryStore(":memory:")
        if scope_key is not None:
            norm = scope_key.strip()
            self._prefix = "" if not norm else (norm if norm.endswith("/") else norm + "/")
            self._stable_scope = True
        else:
            self._prefix = "" if self.store.path == ":memory:" else f"session/{os.urandom(16).hex()}/"
            self._stable_scope = False
        self._archive_ids: OrderedDict[int, int] = OrderedDict()
        self._window_turns: list[TurnRecord] = []
        self._step_counter = 0
        self.compactions = 0
        self._window_header: str = ""
        self._compacted_summary: str = ""
        self._primary_goal: PrimaryGoal | None = None
        self._steering_notes: deque[SteeringNote] = deque(maxlen=6)
        self._failures: deque[FailureRecord] = deque(maxlen=12)
        self._step_index: deque[StepSummary] = deque(maxlen=16)
        self._live_tasks: dict[str, str] = {}
        self._live_notes = ""
        self._live_actions: deque[str] = deque(maxlen=8)
        self._durable_rev = 0
        self._action_rev = 0
        self._hydrated = False
        self._hydration_error = ""
        self._persistence_enabled = True
        self._goal: tuple[int, str, bytes | None] | None = None
        self._header_goal: tuple[int, str, bytes | None] | None = None
        self._header_step: int = 0
        self._default_include_audio: bool = False
        self._default_strip_older_images: bool = False
        self._observed_usage: tuple[int, int] | None = None
        self._last_prepared_est: int | None = None

        if self._stable_scope and hydrate and self.store.path != ":memory:":
            self._hydrate_from_store()

    @property
    def step_count(self) -> int:
        return self._step_counter

    @property
    def primary_goal(self) -> PrimaryGoal | None:
        return self._primary_goal

    @property
    def active_primary_goal_text(self) -> str:
        if self._primary_goal is not None and self._primary_goal.status not in ("done", "cancelled"):
            return self._primary_goal.text
        return ""

    @property
    def steering_notes(self) -> list[SteeringNote]:
        return list(self._steering_notes)

    @property
    def failures(self) -> list[FailureRecord]:
        return list(self._failures)

    @property
    def compacted_summary(self) -> str:
        return self._compacted_summary

    @property
    def hydrated(self) -> bool:
        return self._hydrated

    def _current_turn_sensitive(self) -> bool:
        if self._goal is not None and _contains_sensitive_intent(self._goal[1]):
            return True
        if self._window_turns and _contains_sensitive_intent(self._window_turns[-1].user_text):
            return True
        return False

    def _checkpoint_snapshot(self) -> CheckpointSnapshot:
        return CheckpointSnapshot(
            self._step_counter,
            self._primary_goal,
            tuple(self._steering_notes),
            tuple(self._failures),
            tuple(self._live_actions),
        )

    def checkpoint_payload(self) -> str:
        return self._checkpoint_snapshot().encode()

    def _persist_checkpoint(self) -> None:
        if not self._stable_scope or not self._persistence_enabled or self.store.path == ":memory:":
            return
        self.store.write_file(self._prefix + CHECKPOINT_VFS_PATH, self.checkpoint_payload(), redact=False)

    def _record_archive_id(self, logical_step: int, archive_id: int) -> None:
        self._archive_ids[logical_step] = archive_id
        self._archive_ids.move_to_end(logical_step)
        while len(self._archive_ids) > _ARCHIVE_ID_LIMIT:
            self._archive_ids.popitem(last=False)

    def _hydrate_from_store(self) -> None:
        """Read durable state across all 4 tables for a stable workspace/user scope (strictly read-only)."""
        restored_any = False
        now = time.time()
        ttl = self.store.ttl_seconds

        try:
            ckpt_row = self.store.read_file_with_ts(self._prefix + CHECKPOINT_VFS_PATH)
        except (ValueError, sqlite3.Error) as exc:
            self._hydration_error = type(exc).__name__
            self._persistence_enabled = False
            return
        raw_ckpt = None
        if ckpt_row is not None:
            ckpt_text, ckpt_ts = ckpt_row
            if not (ttl > 0 and ckpt_ts > 0 and (now - ckpt_ts) > ttl):
                raw_ckpt = ckpt_text
        if raw_ckpt:
            try:
                data = json.loads(raw_ckpt)
            except ValueError:
                data = {}
            if isinstance(data, dict):
                self._step_counter = max(self._step_counter, int(data.get("step_counter") or 0))
                if isinstance(data.get("primary_goal"), dict):
                    goal = PrimaryGoal.from_dict(data["primary_goal"])
                    expired = bool(goal and ttl > 0 and goal.updated_at > 0 and (now - goal.updated_at) > ttl)
                    if goal is not None and goal.status != "cancelled" and not expired:
                        self._primary_goal = goal
                        restored_any = True
                for item in data.get("steering_notes") or ():
                    if isinstance(item, dict) and (note := SteeringNote.from_dict(item)) is not None:
                        if not (ttl > 0 and note.ts > 0 and (now - note.ts) > ttl):
                            self._steering_notes.append(note)
                            restored_any = True
                keep_actions = self._primary_goal is None or self._primary_goal.status not in (
                    "done",
                    "cancelled",
                    "error",
                )
                if keep_actions:
                    for item in data.get("failures") or ():
                        if isinstance(item, dict) and (fail := FailureRecord.from_dict(item)) is not None:
                            if not (ttl > 0 and fail.ts > 0 and (now - fail.ts) > ttl):
                                self._failures.append(fail)
                                restored_any = True
                    for act in data.get("live_actions") or ():
                        if isinstance(act, str) and act.strip():
                            self._live_actions.append(act.strip()[:220])
                            restored_any = True

        try:
            tasks = self.store.list_tasks(prefix=self._prefix)
            files = self.store.list_files(prefix=self._prefix, include_internal=False, max_age_s=ttl, now=now)
            history_rows = self.store.list_history(prefix=self._prefix, limit=32)
        except (ValueError, sqlite3.Error) as exc:
            self._hydration_error = type(exc).__name__
            self._persistence_enabled = False
            self._primary_goal = None
            self._steering_notes.clear()
            self._failures.clear()
            self._live_actions.clear()
            return

        for t in tasks:
            tid = t["task_id"]
            if ttl > 0 and t.get("updated_at") and (now - float(t["updated_at"])) > ttl:
                continue
            if tid == "voice_goal":
                if self._primary_goal is None and t["status"] != "cancelled" and t["title"]:
                    self._primary_goal = PrimaryGoal(
                        text=t["title"],
                        step_id=max(1, self._step_counter),
                        status=t["status"],
                        updated_at=float(t.get("updated_at") or 0.0),
                    )
                    restored_any = True
                continue
            self._live_tasks[tid] = f"{tid}:{t['status']}:{t['title']}"[:600]
            if len(self._live_tasks) > 8:
                self._live_tasks.pop(next(iter(self._live_tasks)))
            restored_any = True

        if notes := files.get("vfs/notes.md"):
            self._live_notes = compact_lines_budget(notes, max_chars=1200, leading_newline=True)
            restored_any = True
        if compacted := files.get("vfs/compacted.md"):
            self._compacted_summary = compact_lines_budget(compacted.strip(), max_chars=1200)
            restored_any = True

        for row in history_rows:
            if ttl > 0 and row.get("archived_at") and (now - float(row["archived_at"])) > ttl:
                continue
            lstep = int(row["logical_step"])
            self._step_counter = max(self._step_counter, lstep)
            if row["has_frame"]:
                self._record_archive_id(lstep, int(row["archive_id"]))
            self._step_index.append(
                StepSummary(
                    step_id=lstep,
                    has_frame=bool(row["has_frame"]),
                    action=str(row["summary"] or "")[:120],
                    receipt=str(row["receipt"] or "")[:80],
                    ts=float(row["ts"] or 0.0),
                )
            )
            restored_any = True

        if restored_any:
            self._hydrated = True
            self._durable_rev += 1
            if self._primary_goal is not None and self._primary_goal.status not in ("done", "cancelled"):
                self._goal = (self._primary_goal.step_id, self._primary_goal.text, None)
            self._window_header = self.build_recovery_packet()

    def clear_memory(self) -> None:
        """Erase hot window, in-memory state, and this session's 4 SQLite tables."""
        self.clear_all(purge_store=True, vacuum=False)

    def clear_all(self, *, purge_store: bool = True, vacuum: bool = False) -> dict[str, int]:
        """Erase all in-memory state and optionally purge all 4 SQLite tables for this scope."""
        self._primary_goal = None
        self._steering_notes.clear()
        self._failures.clear()
        self._step_index.clear()
        self._window_turns.clear()
        self._window_header = ""
        self._compacted_summary = ""
        self._goal = None
        self._header_goal = None
        self._header_step = 0
        self._live_tasks.clear()
        self._live_notes = ""
        self._live_actions.clear()
        self._observed_usage = None
        self._last_prepared_est = None
        self._hydrated = False
        self.compactions = 0
        self._durable_rev += 1
        self._action_rev += 1
        archive_ids = list(self._archive_ids.values())
        self._archive_ids.clear()
        if purge_store:
            return self.store.purge_scope(self._prefix, vacuum=vacuum, archive_ids=archive_ids)
        return {}

    def record_user_intent(
        self,
        text: str,
        *,
        step_id: int | None = None,
        audio_wav: bytes | None = None,
        source: str = "voice",
        force_new_goal: bool = False,
        force_steering: bool = False,
        persist: bool = True,
    ) -> Literal["new_goal", "steering", "correction"]:
        """Classify and record user intent without letting mid-task steering erase PrimaryGoal."""
        cleaned = redact_memory_text((text or "").strip(), limit=600, scrub=self._memory_scrubber())
        if not cleaned:
            return "steering" if self.active_primary_goal_text else "new_goal"
        sid = self._step_counter if step_id is None else step_id
        has_active = bool(self.active_primary_goal_text)
        kind: Literal["new_goal", "steering", "correction"] = (
            "steering"
            if force_steering and has_active
            else "new_goal"
            if force_new_goal
            else classify_utterance(cleaned, has_active_goal=has_active)
        )
        now = time.time()
        if kind == "steering" and self._primary_goal is not None:
            note = SteeringNote(text=cleaned[:240], step_id=sid, ts=now)
            if not self._steering_notes or self._steering_notes[-1].text != note.text:
                self._steering_notes.append(note)
                self._durable_rev += 1
        else:
            is_continuation = bool(_STEERING_SHORT_ACK.fullmatch(cleaned) or _STEERING_ZH_CONSTRAINT.match(cleaned))
            self._primary_goal = PrimaryGoal(text=cleaned, step_id=sid, status="active", updated_at=now, source=source)
            self._steering_notes.clear()
            if kind == "new_goal":
                self._live_actions.clear()
            if kind == "correction" or not is_continuation:
                self._failures.clear()
            self._goal = (sid, cleaned, audio_wav)
            self._durable_rev += 1
        if persist:
            self._persist_checkpoint()
        return kind

    def set_primary_goal_status(self, status: str, *, persist: bool = True) -> None:
        if self._primary_goal is None:
            return
        self._primary_goal = replace(self._primary_goal, status=status, updated_at=time.time())
        if status == "cancelled":
            self._steering_notes.clear()
        self._durable_rev += 1
        if persist:
            self._persist_checkpoint()

    def add_note(self, text: str) -> None:
        safe = redact_memory_text(text, limit=400)
        if not safe:
            return
        note = f"[step {self._step_counter}] {safe}"
        self.store.append_note(self._prefix + "vfs/notes.md", note)
        self._live_notes = compact_lines_budget(f"{self._live_notes}\n{note}", max_chars=1200, leading_newline=True)
        self._durable_rev += 1

    def set_task(self, task_id: str, title: str, status: str = "active", *, snapshot: bool = True) -> None:
        safe_title = redact_memory_text(title, limit=600)
        self.store.upsert_task(self._prefix + task_id, safe_title, status)
        self._live_tasks.pop(task_id, None)
        if not snapshot:
            return
        self._live_tasks[task_id] = f"{task_id}:{status}:{safe_title}"[:600]
        if len(self._live_tasks) > 8:
            self._live_tasks.pop(next(iter(self._live_tasks)))
        self._durable_rev += 1

    def remember_action(self, line: str, receipt: str) -> None:
        scrub = self._memory_scrubber()
        safe_line = sanitize_memory_text(line, redact_type_lines=self._current_turn_sensitive(), scrub=scrub)
        safe_line = sanitize_action_for_memory(safe_line, scrub=scrub)
        safe_receipt = redact_memory_text(receipt, limit=64, scrub=scrub)
        if not safe_line:
            return
        self._live_actions.append(f"[step {self.step_count}] {safe_line[:120]} -> {safe_receipt[:64]}")
        self._action_rev += 1

    def remember_failure(
        self,
        verb: str,
        raw: str,
        reason: str,
        *,
        x_norm: int | None = None,
        y_norm: int | None = None,
        x_px: int | None = None,
        y_px: int | None = None,
        frame_w: int = 0,
        frame_h: int = 0,
        frame_hash: str = "",
        hits: int = 1,
        avoid_radius_px: int = 16,
        persist: bool = True,
    ) -> FailureRecord:
        scrub = self._memory_scrubber()
        rec = FailureRecord(
            step_id=self.step_count,
            verb=verb,
            raw=sanitize_action_for_memory(raw, scrub=scrub) or verb,
            reason=redact_memory_text(reason, limit=80, scrub=scrub),
            x_norm=x_norm,
            y_norm=y_norm,
            x_px=x_px,
            y_px=y_px,
            frame_w=frame_w,
            frame_h=frame_h,
            frame_hash=frame_hash,
            hits=max(1, hits),
            avoid_radius_px=avoid_radius_px,
            ts=time.time(),
        )
        self._failures.append(rec)
        self._durable_rev += 1
        self._action_rev += 1
        if persist:
            self._persist_checkpoint()
        return rec

    def clear_failures(self, *, persist: bool = True) -> None:
        if not self._failures:
            return
        self._failures.clear()
        self._durable_rev += 1
        if persist:
            self._persist_checkpoint()

    def history_frame_steps(self) -> list[int]:
        """Step IDs currently recallable via `load_history STEP_ID`."""
        steps: list[int] = []
        seen: set[int] = set()
        for item in self._step_index:
            if item.has_frame and item.step_id not in seen:
                seen.add(item.step_id)
                steps.append(item.step_id)
        for turn in self._window_turns:
            if turn.frame is not None and turn.step_id < self._step_counter and turn.step_id not in seen:
                seen.add(turn.step_id)
                steps.append(turn.step_id)
        return sorted(steps)[-12:]

    def snapshot_failures(self) -> dict[str, FailureRecord]:
        """Keep the latest occurrence of each visible failure, independent of step number."""
        return {f.avoidance_key(): f for f in self._failures}

    def live_snapshot(
        self,
        *,
        include_compacted: bool = False,
        include_goal: bool = False,
        include_history_index: bool = False,
    ) -> str:
        """Bounded session-local memory snapshot for WS pruning, compaction, and recovery."""
        has_goal = include_goal and bool(self.active_primary_goal_text)
        has_compacted = include_compacted and bool(self._compacted_summary)
        frame_steps = self.history_frame_steps() if include_history_index else []
        if not (
            has_goal
            or self._steering_notes
            or self._live_tasks
            or has_compacted
            or self._live_notes
            or self._live_actions
            or self._failures
            or frame_steps
        ):
            return ""
        parts = ["[MEMORY SNAPSHOT]"]
        if has_goal and self._primary_goal is not None:
            goal_source = ", voice ASR; spoken names may be homophones" if self._primary_goal.source == "voice" else ""
            parts.append(
                f"Primary goal (step {self._primary_goal.step_id}{goal_source}): {self._primary_goal.text[:600]}"
            )
        if self._steering_notes:
            parts.append("Steering notes: " + " | ".join(f"[step {n.step_id}] {n.text}" for n in self._steering_notes))
        if self._live_tasks:
            parts.append("Tasks: " + "; ".join(self._live_tasks.values())[-1200:])
        if has_compacted:
            parts.append("Compacted summary:\n" + self._compacted_summary[-1200:])
        if self._live_actions:
            parts.append("Prior actions and receipts (reference only):\n" + "\n".join(self._live_actions))
        if self._failures:
            parts.append(
                "Failed actions & avoid zones (do not repeat same failed area):\n"
                + "\n".join(f.format_line() for f in self.snapshot_failures().values())
            )
        if frame_steps:
            parts.append("History frames (load_history STEP_ID): " + ", ".join(str(s) for s in frame_steps))
        if self._live_notes:
            parts.append("VFS vfs/notes.md:" + self._live_notes)
        return "\n".join(parts)

    def build_recovery_packet(self) -> str:
        """Complete bounded context packet injected after WS disconnect, 30s idle, or restart."""
        return self.live_snapshot(include_compacted=True, include_goal=True, include_history_index=True)

    def snapshot_durable_key(self, snapshot: str | None = None) -> str:
        text = self.live_snapshot() if snapshot is None else snapshot
        if not text:
            return ""
        durable_parts: list[str] = []
        if self._steering_notes:
            durable_parts.append("steering:" + "|".join(f"{n.step_id}:{n.text}" for n in self._steering_notes))
        if self._live_tasks:
            durable_parts.append("tasks:" + ";".join(self._live_tasks.values()))
        if self._failures:
            durable_parts.append("failures:" + "|".join(sorted(self.snapshot_failures())))
        if self._live_notes:
            durable_parts.append("notes:" + self._live_notes)
        if durable_parts:
            return hashlib.sha256("\n".join(durable_parts).encode("utf-8")).hexdigest()[:24]
        if self._compacted_summary or self._live_actions:
            seen_actions: list[str] = []
            for a in self._live_actions:
                norm_a = re.sub(r"^\[step \d+\]\s*", "", a)
                if not seen_actions or seen_actions[-1] != norm_a:
                    seen_actions.append(norm_a)
            raw = self._compacted_summary + "\n" + "\n".join(seen_actions)
            return "actions:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return "frames"

    def _memory_scrubber(self) -> Callable[[str], str]:
        return _redact_secrets

    def _record_goal(
        self,
        step_id: int,
        *,
        user_text: str = "",
        audio_wav: bytes | None = None,
        append_text: bool = False,
    ) -> None:
        cleaned = sanitize_memory_text(user_text.strip(), scrub=self._memory_scrubber()) if user_text else ""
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

    def _record_step_summary(self, turn: TurnRecord, *, scrub: Callable[[str], str] = _redact_secrets) -> None:
        act = " ; ".join(
            sanitize_action_for_memory(line, scrub=scrub)
            for line in (turn.assistant_text or "").splitlines()
            if line.strip()
        )[:120]
        self._step_index.append(
            StepSummary(
                step_id=turn.step_id,
                has_frame=turn.frame is not None,
                action=act,
                receipt=redact_memory_text(turn.receipt, limit=80, scrub=scrub),
                ts=turn.ts,
            )
        )

    def finish_turn(self, turn: TurnRecord, assistant_text: str, receipt: str = "") -> None:
        sensitive = _contains_sensitive_intent(turn.user_text) or self._current_turn_sensitive()
        turn.user_text = sanitize_memory_text(turn.user_text)
        turn.assistant_text = sanitize_memory_text(assistant_text, redact_type_lines=sensitive)
        if receipt:
            turn.receipt = sanitize_memory_text(receipt)
        self._record_step_summary(turn)
        if self._prefix:
            archive_id = self.store._archive_turn(turn, self._prefix)
            self._record_archive_id(turn.step_id, archive_id)
        else:
            self.store.archive_turn(turn)
        self._persist_checkpoint()

    def append_turn_user_text(self, text: str) -> None:
        """Append late-arriving text (e.g. ASR transcript) onto the current open turn."""
        if self._window_turns and text:
            safe = sanitize_memory_text(text, scrub=self._memory_scrubber())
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
        if not self._persistence_enabled or self._hydration_error:
            return None
        if not self._prefix:
            return self.store.load_step_frame(step_id)
        archive_id = self._archive_ids.get(step_id)
        if archive_id is not None:
            frame = self.store.load_step_frame(archive_id)
            if frame is not None:
                return replace(frame, seq=step_id)
        if self._stable_scope:
            return self.store.load_scope_frame(self._prefix, step_id)
        return None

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
                header_parts.append(f"VFS {path}:\n{compact_lines_budget(content, max_chars=1200)}")
        return "\n".join(header_parts)

    def _compact_header(self, summary: str) -> str:
        if summary:
            safe_summary = sanitize_memory_text(summary)
            self._compacted_summary = compact_lines_budget(
                f"{self._compacted_summary}\n{safe_summary}".strip(), max_chars=1200
            )
            self.store.append_note(self._prefix + "vfs/compacted.md", safe_summary)
        tasks = [f"{x['task_id']}:{x['status']}:{x['title']}" for x in self.store.list_tasks(prefix=self._prefix)]
        files = list(self.store.list_files(prefix=self._prefix, include_internal=False).items())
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
