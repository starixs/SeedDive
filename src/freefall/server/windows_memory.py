"""Windows equivalent of FreefallCore/Memory.swift, scoped to a local user and provider."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from freefall.raixis_auth import _windows_session_bytes

_LIMIT = 12
_SENSITIVE = re.compile(
    r"password|passwd|passcode|api[\s_-]*key|secret|token|private[\s_-]*key|credential|"
    r"密码|口令|验证码|密钥|令牌|私钥|助记词|银行卡号|身份证号",
    re.I,
)
_KEY = re.compile(r"(?:sk-|gh[pousr]_|github_pat_|akia|eyj)[a-z0-9_./+=-]{6,}", re.I)
_REMEMBER = re.compile(r"^(?:remember(?: that|:)?\s+|(?:请帮我记住|帮我记住|请记住|记住|记一下|备忘)[\s:：,，]*)", re.I)
_STATED = re.compile(
    r"^(?:i (?:prefer|always|never|like|use) |call me |always |never |my name is |"
    r"我习惯|我喜欢|我偏好|我常用|我平时用|我一般用|我通常|以后都|以后请|以后用|以后别|以后不要|"
    r"总是|始终|永远|默认|叫我|请叫我|我叫|我的名字是).",
    re.I,
)


def clean(text, limit=200):
    if not isinstance(text, str) or _SENSITIVE.search(text) or _KEY.search(text):
        return ""
    words = []
    for word in text.split():
        core = word.strip(".,:;()[]{}'\"<>，。；：！“”")
        if (
            len(core) >= 20
            and re.fullmatch(r"[\w./+=-]+", core)
            and any(c.isalpha() for c in core)
            and any(c.isdigit() for c in core)
        ):
            continue
        words.append(word)
    return " ".join(words)[:limit]


def preference(text):
    text = text.strip()
    if match := _REMEMBER.match(text):
        return text[match.end() :].strip()
    return text if _STATED.match(text) else ""


def _recent(items, text):
    return [text, *(t for t in items if t.casefold() != text.casefold())][:_LIMIT]


class Memory:
    def __init__(self, provider):
        if provider not in ("ark", "raixis"):
            raise ValueError("invalid memory provider")
        self.path = Path.home() / ".stardive" / f"memory-{provider}.bin"
        self.tag = f"stardive-memory-{provider}-v1\0".encode()
        self.enabled = True
        self.tasks = []
        self.preferences = []
        if (
            self.path.parent.is_symlink()
            or getattr(self.path.parent, "is_junction", lambda: False)()
            or self.path.is_symlink()
        ):
            raise OSError("invalid memory location")
        if not self.path.exists():
            return
        if self.path.stat().st_size > 65536:
            raise ValueError("invalid memory size")
        raw = _windows_session_bytes(self.path.read_bytes(), protect=False)
        if not raw.startswith(self.tag):
            raise ValueError("invalid memory tag")
        data = json.loads(raw[len(self.tag) :])
        for key in ("tasks", "preferences"):
            entries = data.get(key)
            if (
                not isinstance(entries, list)
                or len(entries) > _LIMIT
                or not all(isinstance(t, str) and 0 < len(t) <= 200 for t in entries)
            ):
                raise ValueError("invalid memory entries")
        self.enabled = data.get("enabled") is True
        self.tasks, self.preferences = data["tasks"], data["preferences"]

    def snapshot(self):
        return dict(enabled=self.enabled, tasks=self.tasks, preferences=self.preferences)

    def save(self):
        # Absence means enabled. Keep an explicit opt-out even after clearing every entry.
        if self.enabled and not self.preferences and not self.tasks:
            self.path.unlink(missing_ok=True)
            return
        payload = self.tag + json.dumps(self.snapshot(), ensure_ascii=False).encode()
        encrypted = _windows_session_bytes(payload, protect=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        tmp = Path(f.name)
        try:
            with f:
                f.write(encrypted)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def update(self, req):
        action, text = req.get("action"), req.get("text")
        if action == "read":
            return self.snapshot()
        if action == "toggle" and isinstance(req.get("enabled"), bool):
            self.enabled = req["enabled"]
        elif action == "add" and clean(text) and (value := clean(preference(text) or text)):
            self.preferences = _recent(self.preferences, value)
        elif action == "edit":
            old_text = req.get("old_text")
            if not isinstance(old_text, str) or old_text not in self.preferences:
                raise ValueError("missing preference to edit")
            if not clean(text) or not (value := clean(preference(text) or text)):
                raise ValueError("invalid memory change")
            idx = self.preferences.index(old_text)
            self.preferences[idx] = value
            deduped = []
            for i, item in enumerate(self.preferences):
                if i != idx and item.casefold() == value.casefold():
                    continue
                deduped.append(item)
            self.preferences = deduped[:_LIMIT]
        elif action == "remove" and req.get("kind") in ("tasks", "preferences"):
            getattr(self, req["kind"]).remove(text)
        elif action == "clear":
            self.tasks.clear()
            self.preferences.clear()
        else:
            raise ValueError("invalid memory change")
        self.save()
        return self.snapshot()

    def record(self, title):
        if not self.enabled or not (task := clean(title)):
            return
        self.tasks = _recent(self.tasks, task)
        if value := clean(preference(title)):
            self.preferences = _recent(self.preferences, value)
        self.save()

    def context(self):
        if not self.enabled:
            return ""
        lines = []
        if self.preferences:
            lines.append("Stated preferences: " + " | ".join(self.preferences))
        if self.tasks:
            lines.append("Recent tasks (newest first): " + " | ".join(self.tasks))
        return "\n".join(lines)[:1500]
