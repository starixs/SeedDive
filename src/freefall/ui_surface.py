"""Declarative micro-surface (A2UI v1 subset) schema validation and helpers.

Keeps StarDive's hard security boundaries intact:
- Only whitelisted primitive component types and attributes are accepted.
- No HTML, CSS, scripts, or arbitrary URLs cross the wire.
- Local widget operations (`local_op`, checklist toggling, clipboard copy) run
  entirely on the client (e.g. 60fps countdown/stopwatch ticking, pause/resume,
  dismiss) with zero model round-trips.
- KeyValue `insertable` actions route through the existing `answer.insert` path.
- Brain-bound actions (`action` / `on_finish` / `ChoiceList`) are explicitly
  registered per surface so `Session` can validate `surface_id`, `action`, and
  `epoch`, and invalidate deferred `on_finish` callbacks on Escape stops or
  scope changes.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import unicodedata
import uuid
from typing import Any

from freefall.types import ToolSpec

CAP_UI_SURFACE = "ui.surface.v1"
CAP_UI_PINNED = "ui.pinned.v1"

MAX_COMPONENTS = 32
MAX_TREE_DEPTH = 8
MAX_PINNED_SURFACES = 3
MAX_SURFACE_ID_LEN = 64
MAX_FALLBACK_TEXT_LEN = 500
MAX_TEXT_LEN = 500
MAX_LABEL_LEN = 64
MAX_ACTION_NAME_LEN = 64
MAX_CONTEXT_BYTES = 4096
MAX_CHECKLIST_ITEMS = 12
MAX_KEYVALUE_ITEMS = 12
MAX_CHOICE_ITEMS = 8
MIN_COUNTDOWN_MS = 1_000
MAX_COUNTDOWN_MS = 86_400_000
MAX_TTL_MS = 86_400_000

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,120}$")

ALLOWED_OPS = frozenset({"upsert", "patch_data"})
ALLOWED_PLACEMENTS = frozenset({"island", "corner_pill"})
ALLOWED_LIFECYCLES = frozenset({"ephemeral", "pinned"})
ALLOWED_GAPS = frozenset({"sm", "md"})
ALLOWED_JUSTIFY = frozenset({"start", "between", "end"})
ALLOWED_TEXT_STYLES = frozenset({"title", "body", "caption", "mono"})
ALLOWED_BADGE_TONES = frozenset({"neutral", "info", "success", "warning", "danger"})
ALLOWED_BUTTON_TONES = frozenset({"primary", "secondary", "danger"})
ALLOWED_LOCAL_OPS = frozenset({"toggle_pause", "reset", "dismiss"})

# Phase 1 + Phase 2 primitive catalog (10 whitelisted components).
CATALOG_V1_TYPES = frozenset(
    {
        "Column",
        "Row",
        "Text",
        "Badge",
        "Countdown",
        "Stopwatch",
        "Checklist",
        "KeyValue",
        "ChoiceList",
        "Button",
    }
)

_COMPONENT_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "Column": frozenset({"id", "type", "children", "gap"}),
    "Row": frozenset({"id", "type", "children", "gap", "justify"}),
    "Text": frozenset({"id", "type", "text", "style"}),
    "Badge": frozenset({"id", "type", "text", "tone"}),
    "Countdown": frozenset({"id", "type", "duration_ms", "end_ts", "label", "sound_on_end", "on_finish"}),
    "Stopwatch": frozenset({"id", "type", "label", "autostart"}),
    "Checklist": frozenset({"id", "type", "title", "items"}),
    "KeyValue": frozenset({"id", "type", "items"}),
    "ChoiceList": frozenset({"id", "type", "items", "action"}),
    "Button": frozenset({"id", "type", "label", "tone", "local_op", "action"}),
}


class SurfaceValidationError(ValueError):
    """Raised when a model or caller produces an invalid micro-surface spec."""


@dataclass(frozen=True)
class ValidatedSurface:
    """Normalized, schema-safe `ui.surface` payload plus registration metadata."""

    wire: dict[str, Any]
    surface_id: str
    op: str
    placement: str
    lifecycle: str
    epoch: int | None
    fallback_text: str
    allowed_actions: frozenset[str]
    finish_actions: frozenset[str]


@dataclass
class ActiveSurfaceRecord:
    """Server-side tracking record for an active client micro-surface."""

    surface_id: str
    placement: str
    lifecycle: str
    epoch: int | None
    allowed_actions: frozenset[str]
    finish_actions: frozenset[str]
    finish_invalidated: bool = False


def _clean_text(value: Any, *, max_len: int, field_name: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SurfaceValidationError(f"{field_name} must be a string")
    cleaned = "".join(ch for ch in value if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cc", "Cf"))
    cleaned = cleaned.strip()
    if not cleaned and not allow_empty:
        raise SurfaceValidationError(f"{field_name} must not be empty")
    return cleaned[:max_len]


def _clean_id(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise SurfaceValidationError(f"{field_name} must match {_ID_RE.pattern}")
    return value


def _validate_text_or_path(value: Any, *, max_len: int, field_name: str) -> str | dict[str, str]:
    if isinstance(value, str):
        return _clean_text(value, max_len=max_len, field_name=field_name)
    if isinstance(value, dict) and set(value.keys()) == {"@path"}:
        path = value["@path"]
        if not isinstance(path, str) or not _PATH_RE.fullmatch(path):
            raise SurfaceValidationError(f"{field_name}.@path is invalid")
        return {"@path": path}
    raise SurfaceValidationError(f"{field_name} must be a string or {{'@path': '/...'}}")


def _validate_context_map(raw: Any, *, field_name: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SurfaceValidationError(f"{field_name} must be an object")
    if len(raw) > 24:
        raise SurfaceValidationError(f"{field_name} has too many keys")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not _ID_RE.fullmatch(k):
            raise SurfaceValidationError(f"{field_name} key {k!r} is invalid")
        if isinstance(v, dict) and set(v.keys()) == {"@path"}:
            out[k] = _validate_text_or_path(v, max_len=MAX_TEXT_LEN, field_name=f"{field_name}.{k}")
        elif isinstance(v, str):
            out[k] = _clean_text(v, max_len=MAX_TEXT_LEN, field_name=f"{field_name}.{k}", allow_empty=True)
        elif isinstance(v, (bool, int, float)) and not isinstance(v, complex):
            out[k] = v
        else:
            raise SurfaceValidationError(f"{field_name}.{k} must be a primitive or @path binding")
    encoded = json.dumps(out, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_CONTEXT_BYTES:
        raise SurfaceValidationError(f"{field_name} exceeds {MAX_CONTEXT_BYTES} bytes")
    return out


def _validate_action_spec(raw: Any, *, field_name: str) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, dict):
        raise SurfaceValidationError(f"{field_name} must be an object")
    unknown = set(raw.keys()) - {"name", "context"}
    if unknown:
        raise SurfaceValidationError(f"{field_name} has unknown fields: {sorted(unknown)}")
    name = _clean_id(raw.get("name"), field_name=f"{field_name}.name")
    spec: dict[str, Any] = {"name": name}
    if "context" in raw and raw["context"] is not None:
        spec["context"] = _validate_context_map(raw["context"], field_name=f"{field_name}.context")
    return spec, name


def _validate_data_tree(raw: Any, *, depth: int = 0) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SurfaceValidationError("data must be an object")
    if depth > 4:
        raise SurfaceValidationError("data nesting too deep")
    if len(raw) > 32:
        raise SurfaceValidationError("data has too many keys")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not _ID_RE.fullmatch(k):
            raise SurfaceValidationError(f"data key {k!r} is invalid")
        if isinstance(v, str):
            out[k] = _clean_text(v, max_len=MAX_TEXT_LEN, field_name=f"data.{k}", allow_empty=True)
        elif isinstance(v, (bool, int, float)):
            out[k] = v
        elif v is None:
            out[k] = None
        elif isinstance(v, dict):
            out[k] = _validate_data_tree(v, depth=depth + 1)
        else:
            raise SurfaceValidationError(f"data.{k} has unsupported value type")
    encoded = json.dumps(out, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_CONTEXT_BYTES:
        raise SurfaceValidationError(f"data exceeds {MAX_CONTEXT_BYTES} bytes")
    return out


def _validate_checklist_items(raw_items: Any, *, comp_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_CHECKLIST_ITEMS):
        raise SurfaceValidationError(f"{comp_id}.items must contain 1..{MAX_CHECKLIST_ITEMS} items")
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] must be an object")
        unknown = set(entry.keys()) - {"id", "text", "checked"}
        if unknown:
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] has unknown fields: {sorted(unknown)}")
        item_id = _clean_id(entry.get("id", f"item_{idx + 1}"), field_name=f"{comp_id}.items[{idx}].id")
        if item_id in seen_ids:
            raise SurfaceValidationError(f"{comp_id}.items has duplicate id {item_id!r}")
        seen_ids.add(item_id)
        text = _clean_text(entry.get("text"), max_len=200, field_name=f"{comp_id}.items[{idx}].text")
        checked = entry.get("checked", False)
        if not isinstance(checked, bool):
            raise SurfaceValidationError(f"{comp_id}.items[{idx}].checked must be boolean")
        out.append({"id": item_id, "text": text, "checked": checked})
    return out


def _validate_keyvalue_items(raw_items: Any, *, comp_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_KEYVALUE_ITEMS):
        raise SurfaceValidationError(f"{comp_id}.items must contain 1..{MAX_KEYVALUE_ITEMS} items")
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] must be an object")
        unknown = set(entry.keys()) - {"label", "value", "copyable", "insertable"}
        if unknown:
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] has unknown fields: {sorted(unknown)}")
        label = _clean_text(entry.get("label"), max_len=MAX_LABEL_LEN, field_name=f"{comp_id}.items[{idx}].label")
        value = _validate_text_or_path(
            entry.get("value"), max_len=MAX_TEXT_LEN, field_name=f"{comp_id}.items[{idx}].value"
        )
        copyable = entry.get("copyable", True)
        insertable = entry.get("insertable", False)
        if not isinstance(copyable, bool) or not isinstance(insertable, bool):
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] copyable/insertable must be boolean")
        row: dict[str, Any] = {"label": label, "value": value}
        if not copyable:
            row["copyable"] = False
        if insertable:
            row["insertable"] = True
        out.append(row)
    return out


def _validate_choice_items(raw_items: Any, *, comp_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_CHOICE_ITEMS):
        raise SurfaceValidationError(f"{comp_id}.items must contain 1..{MAX_CHOICE_ITEMS} items")
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] must be an object")
        unknown = set(entry.keys()) - {"id", "title", "subtitle", "badge"}
        if unknown:
            raise SurfaceValidationError(f"{comp_id}.items[{idx}] has unknown fields: {sorted(unknown)}")
        item_id = _clean_id(entry.get("id", f"choice_{idx + 1}"), field_name=f"{comp_id}.items[{idx}].id")
        if item_id in seen_ids:
            raise SurfaceValidationError(f"{comp_id}.items has duplicate id {item_id!r}")
        seen_ids.add(item_id)
        title = _clean_text(entry.get("title"), max_len=120, field_name=f"{comp_id}.items[{idx}].title")
        row: dict[str, Any] = {"id": item_id, "title": title}
        if entry.get("subtitle") is not None:
            row["subtitle"] = _clean_text(entry["subtitle"], max_len=160, field_name=f"{comp_id}.items[{idx}].subtitle")
        if entry.get("badge") is not None:
            row["badge"] = _clean_text(entry["badge"], max_len=32, field_name=f"{comp_id}.items[{idx}].badge")
        out.append(row)
    return out


def _validate_components(raw_components: Any) -> tuple[list[dict[str, Any]], frozenset[str], frozenset[str]]:
    if not isinstance(raw_components, list) or not (1 <= len(raw_components) <= MAX_COMPONENTS):
        raise SurfaceValidationError(f"components must contain 1..{MAX_COMPONENTS} items")

    cleaned: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    allowed_actions: set[str] = set()
    finish_actions: set[str] = set()
    children_map: dict[str, list[str]] = {}

    for idx, item in enumerate(raw_components):
        if not isinstance(item, dict):
            raise SurfaceValidationError(f"components[{idx}] must be an object")
        comp_id = _clean_id(item.get("id"), field_name=f"components[{idx}].id")
        if comp_id in by_id:
            raise SurfaceValidationError(f"duplicate component id {comp_id!r}")
        comp_type = item.get("type")
        if not isinstance(comp_type, str) or comp_type not in CATALOG_V1_TYPES:
            raise SurfaceValidationError(f"unsupported component type {comp_type!r}")
        unknown = set(item.keys()) - _COMPONENT_ALLOWED_KEYS[comp_type]
        if unknown:
            raise SurfaceValidationError(f"component {comp_id} ({comp_type}) has unknown fields: {sorted(unknown)}")

        node: dict[str, Any] = {"id": comp_id, "type": comp_type}

        if comp_type in ("Column", "Row"):
            raw_children = item.get("children")
            if not isinstance(raw_children, list) or not (1 <= len(raw_children) <= MAX_COMPONENTS):
                raise SurfaceValidationError(f"{comp_id}.children must be a non-empty list of ids")
            child_ids = [_clean_id(cid, field_name=f"{comp_id}.children") for cid in raw_children]
            node["children"] = child_ids
            children_map[comp_id] = child_ids
            if "gap" in item:
                if item["gap"] not in ALLOWED_GAPS:
                    raise SurfaceValidationError(f"{comp_id}.gap must be one of {sorted(ALLOWED_GAPS)}")
                node["gap"] = item["gap"]
            if comp_type == "Row" and "justify" in item:
                if item["justify"] not in ALLOWED_JUSTIFY:
                    raise SurfaceValidationError(f"{comp_id}.justify must be one of {sorted(ALLOWED_JUSTIFY)}")
                node["justify"] = item["justify"]

        elif comp_type == "Text":
            node["text"] = _validate_text_or_path(item.get("text"), max_len=MAX_TEXT_LEN, field_name=f"{comp_id}.text")
            if "style" in item:
                if item["style"] not in ALLOWED_TEXT_STYLES:
                    raise SurfaceValidationError(f"{comp_id}.style invalid")
                node["style"] = item["style"]

        elif comp_type == "Badge":
            node["text"] = _validate_text_or_path(item.get("text"), max_len=MAX_LABEL_LEN, field_name=f"{comp_id}.text")
            if "tone" in item:
                if item["tone"] not in ALLOWED_BADGE_TONES:
                    raise SurfaceValidationError(f"{comp_id}.tone invalid")
                node["tone"] = item["tone"]

        elif comp_type == "Countdown":
            has_dur = "duration_ms" in item and item["duration_ms"] is not None
            has_end = "end_ts" in item and item["end_ts"] is not None
            if not has_dur and not has_end:
                raise SurfaceValidationError(f"{comp_id} requires duration_ms or end_ts")
            if has_dur:
                dur = item["duration_ms"]
                if type(dur) is not int or not (MIN_COUNTDOWN_MS <= dur <= MAX_COUNTDOWN_MS):
                    raise SurfaceValidationError(
                        f"{comp_id}.duration_ms must be an integer in {MIN_COUNTDOWN_MS}..{MAX_COUNTDOWN_MS}"
                    )
                node["duration_ms"] = dur
            if has_end:
                end_ts = item["end_ts"]
                if type(end_ts) not in (int, float) or end_ts <= 0:
                    raise SurfaceValidationError(f"{comp_id}.end_ts must be a positive timestamp")
                node["end_ts"] = float(end_ts)
            if "label" in item and item["label"] is not None:
                node["label"] = _clean_text(item["label"], max_len=MAX_LABEL_LEN, field_name=f"{comp_id}.label")
            if "sound_on_end" in item:
                if not isinstance(item["sound_on_end"], bool):
                    raise SurfaceValidationError(f"{comp_id}.sound_on_end must be boolean")
                node["sound_on_end"] = item["sound_on_end"]
            if "on_finish" in item and item["on_finish"] is not None:
                spec, action_name = _validate_action_spec(item["on_finish"], field_name=f"{comp_id}.on_finish")
                node["on_finish"] = spec
                allowed_actions.add(action_name)
                finish_actions.add(action_name)

        elif comp_type == "Stopwatch":
            if "label" in item and item["label"] is not None:
                node["label"] = _clean_text(item["label"], max_len=MAX_LABEL_LEN, field_name=f"{comp_id}.label")
            if "autostart" in item:
                if not isinstance(item["autostart"], bool):
                    raise SurfaceValidationError(f"{comp_id}.autostart must be boolean")
                node["autostart"] = item["autostart"]

        elif comp_type == "Checklist":
            if "title" in item and item["title"] is not None:
                node["title"] = _clean_text(item["title"], max_len=MAX_LABEL_LEN, field_name=f"{comp_id}.title")
            node["items"] = _validate_checklist_items(item.get("items"), comp_id=comp_id)

        elif comp_type == "KeyValue":
            node["items"] = _validate_keyvalue_items(item.get("items"), comp_id=comp_id)

        elif comp_type == "ChoiceList":
            node["items"] = _validate_choice_items(item.get("items"), comp_id=comp_id)
            action_name = _clean_id(item.get("action"), field_name=f"{comp_id}.action")
            node["action"] = action_name
            allowed_actions.add(action_name)

        elif comp_type == "Button":
            node["label"] = _clean_text(item.get("label"), max_len=48, field_name=f"{comp_id}.label")
            if "tone" in item:
                if item["tone"] not in ALLOWED_BUTTON_TONES:
                    raise SurfaceValidationError(f"{comp_id}.tone invalid")
                node["tone"] = item["tone"]
            has_local = "local_op" in item and item["local_op"] is not None
            has_action = "action" in item and item["action"] is not None
            if has_local == has_action:
                raise SurfaceValidationError(f"{comp_id} must define exactly one of local_op or action")
            if has_local:
                lop = item["local_op"]
                if not isinstance(lop, dict) or set(lop.keys()) != {"target", "op"}:
                    raise SurfaceValidationError(f"{comp_id}.local_op requires exact keys target and op")
                target = _clean_id(lop["target"], field_name=f"{comp_id}.local_op.target")
                op_name = lop["op"]
                if op_name not in ALLOWED_LOCAL_OPS:
                    raise SurfaceValidationError(f"{comp_id}.local_op.op invalid")
                node["local_op"] = {"target": target, "op": op_name}
            else:
                spec, action_name = _validate_action_spec(item["action"], field_name=f"{comp_id}.action")
                node["action"] = spec
                allowed_actions.add(action_name)

        cleaned.append(node)
        by_id[comp_id] = node

    # Validate children references, local_op targets, tree acyclicity, and max depth.
    for parent_id, child_ids in children_map.items():
        for cid in child_ids:
            if cid not in by_id:
                raise SurfaceValidationError(f"{parent_id} references unknown child {cid!r}")

    for node in cleaned:
        if node["type"] == "Button" and "local_op" in node:
            target = node["local_op"]["target"]
            op_name = node["local_op"]["op"]
            if op_name == "dismiss":
                if target != "surface":
                    raise SurfaceValidationError(f"{node['id']} dismiss target must be 'surface'")
            elif target not in by_id or by_id[target]["type"] not in ("Countdown", "Stopwatch"):
                raise SurfaceValidationError(
                    f"{node['id']} local_op target {target!r} must reference a Countdown or Stopwatch"
                )

    root_id = "root" if "root" in by_id else cleaned[0]["id"]
    visiting: set[str] = set()
    visited: set[str] = set()

    def _walk(nid: str, depth: int) -> None:
        if depth > MAX_TREE_DEPTH:
            raise SurfaceValidationError(f"component tree exceeds max depth {MAX_TREE_DEPTH}")
        if nid in visiting:
            raise SurfaceValidationError(f"cycle detected at component {nid!r}")
        if nid in visited:
            raise SurfaceValidationError(f"component {nid!r} is referenced more than once")
        visiting.add(nid)
        for cid in children_map.get(nid, ()):
            _walk(cid, depth + 1)
        visiting.remove(nid)
        visited.add(nid)

    _walk(root_id, 1)
    return cleaned, frozenset(allowed_actions), frozenset(finish_actions)


def validate_surface_payload(
    raw: dict[str, Any],
    *,
    capabilities: set[str],
    default_epoch: int | None = None,
) -> ValidatedSurface:
    """Validate and normalize a `ui.surface` payload against capabilities."""
    if not isinstance(raw, dict):
        raise SurfaceValidationError("surface payload must be an object")

    raw_id = raw.get("surface_id")
    surface_id = _clean_id(raw_id, field_name="surface_id") if raw_id is not None else f"ui_{uuid.uuid4().hex[:10]}"

    op = raw.get("op", "upsert")
    if op not in ALLOWED_OPS:
        raise SurfaceValidationError(f"op must be one of {sorted(ALLOWED_OPS)}")

    placement = raw.get("placement", "island")
    if placement not in ALLOWED_PLACEMENTS:
        raise SurfaceValidationError(f"placement must be one of {sorted(ALLOWED_PLACEMENTS)}")

    lifecycle = raw.get("lifecycle", "ephemeral")
    if lifecycle not in ALLOWED_LIFECYCLES:
        raise SurfaceValidationError(f"lifecycle must be one of {sorted(ALLOWED_LIFECYCLES)}")

    # Downgrade pinned/corner_pill cleanly when client only advertises ui.surface.v1.
    if CAP_UI_PINNED not in capabilities and (placement == "corner_pill" or lifecycle == "pinned"):
        placement = "island"
        lifecycle = "ephemeral"

    fallback_text = _clean_text(
        raw.get("fallback_text"),
        max_len=MAX_FALLBACK_TEXT_LEN,
        field_name="fallback_text",
    )

    epoch = raw.get("epoch", default_epoch)
    if epoch is not None and (type(epoch) is not int or epoch < 0):
        raise SurfaceValidationError("epoch must be a non-negative integer")

    ttl_ms = raw.get("ttl_ms")
    if ttl_ms is not None and (type(ttl_ms) is not int or not (0 <= ttl_ms <= MAX_TTL_MS)):
        raise SurfaceValidationError(f"ttl_ms must be an integer in 0..{MAX_TTL_MS}")

    wire: dict[str, Any] = {
        "surface_id": surface_id,
        "op": op,
        "placement": placement,
        "lifecycle": lifecycle,
        "fallback_text": fallback_text,
    }
    if epoch is not None:
        wire["epoch"] = epoch
    if ttl_ms is not None:
        wire["ttl_ms"] = ttl_ms

    allowed_actions: frozenset[str] = frozenset()
    finish_actions: frozenset[str] = frozenset()

    if op == "upsert":
        components, allowed_actions, finish_actions = _validate_components(raw.get("components"))
        wire["components"] = components
    elif raw.get("components") is not None:
        raise SurfaceValidationError("patch_data must not include components")

    if "data" in raw and raw["data"] is not None:
        wire["data"] = _validate_data_tree(raw["data"])
    elif op == "patch_data":
        raise SurfaceValidationError("patch_data requires a data object")

    return ValidatedSurface(
        wire=wire,
        surface_id=surface_id,
        op=op,
        placement=placement,
        lifecycle=lifecycle,
        epoch=epoch,
        fallback_text=fallback_text,
        allowed_actions=allowed_actions,
        finish_actions=finish_actions,
    )


def format_duration_label(duration_ms: int) -> str:
    """Human-readable Chinese duration summary for fallback text."""
    total_s = max(1, round(duration_ms / 1000))
    hours, rem = divmod(total_s, 3600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} 小时")
    if minutes:
        parts.append(f"{minutes} 分钟")
    if seconds or not parts:
        parts.append(f"{seconds} 秒")
    return "".join(parts)


def build_countdown_surface(
    duration_ms: int,
    *,
    label: str = "倒计时",
    surface_id: str | None = None,
    sound_on_end: bool = True,
    on_finish: dict[str, Any] | None = None,
    epoch: int | None = None,
) -> dict[str, Any]:
    """Construct a standard pinned corner-pill countdown micro-surface payload."""
    clean_label = _clean_text(label, max_len=MAX_LABEL_LEN, field_name="label")
    timer: dict[str, Any] = {
        "id": "timer",
        "type": "Countdown",
        "duration_ms": duration_ms,
        "label": clean_label,
        "sound_on_end": sound_on_end,
    }
    if on_finish is not None:
        timer["on_finish"] = on_finish
    payload: dict[str, Any] = {
        "surface_id": surface_id or f"countdown_{uuid.uuid4().hex[:8]}",
        "op": "upsert",
        "placement": "corner_pill",
        "lifecycle": "pinned",
        "fallback_text": f"已开始 {format_duration_label(duration_ms)} {clean_label}。",
        "components": [
            {"id": "root", "type": "Row", "gap": "sm", "justify": "between", "children": ["timer", "controls"]},
            timer,
            {"id": "controls", "type": "Row", "gap": "sm", "children": ["pause", "close"]},
            {
                "id": "pause",
                "type": "Button",
                "label": "暂停",
                "tone": "secondary",
                "local_op": {"target": "timer", "op": "toggle_pause"},
            },
            {
                "id": "close",
                "type": "Button",
                "label": "关闭",
                "tone": "secondary",
                "local_op": {"target": "surface", "op": "dismiss"},
            },
        ],
    }
    if epoch is not None:
        payload["epoch"] = epoch
    return payload


def build_stopwatch_surface(
    *,
    label: str = "计时",
    autostart: bool = True,
    surface_id: str | None = None,
    epoch: int | None = None,
) -> dict[str, Any]:
    """Construct a standard pinned corner-pill stopwatch micro-surface payload."""
    clean_label = _clean_text(label, max_len=MAX_LABEL_LEN, field_name="label")
    payload: dict[str, Any] = {
        "surface_id": surface_id or f"stopwatch_{uuid.uuid4().hex[:8]}",
        "op": "upsert",
        "placement": "corner_pill",
        "lifecycle": "pinned",
        "fallback_text": f"已开始 {clean_label}。",
        "components": [
            {"id": "root", "type": "Row", "gap": "sm", "justify": "between", "children": ["sw", "controls"]},
            {"id": "sw", "type": "Stopwatch", "label": clean_label, "autostart": autostart},
            {"id": "controls", "type": "Row", "gap": "sm", "children": ["pause", "reset", "close"]},
            {
                "id": "pause",
                "type": "Button",
                "label": "暂停",
                "tone": "secondary",
                "local_op": {"target": "sw", "op": "toggle_pause"},
            },
            {
                "id": "reset",
                "type": "Button",
                "label": "重置",
                "tone": "secondary",
                "local_op": {"target": "sw", "op": "reset"},
            },
            {
                "id": "close",
                "type": "Button",
                "label": "关闭",
                "tone": "secondary",
                "local_op": {"target": "surface", "op": "dismiss"},
            },
        ],
    }
    if epoch is not None:
        payload["epoch"] = epoch
    return payload


def build_checklist_surface(
    items: list[Any],
    *,
    title: str = "待办清单",
    surface_id: str | None = None,
    pinned: bool = True,
    epoch: int | None = None,
) -> dict[str, Any]:
    """Construct a locally checkable pinned note/checklist micro-surface payload."""
    if not isinstance(items, list) or not items:
        raise SurfaceValidationError("checklist preset requires non-empty items")
    clean_title = _clean_text(title, max_len=MAX_LABEL_LEN, field_name="title")
    normalized_items: list[dict[str, Any]] = []
    summary_parts: list[str] = []
    for idx, entry in enumerate(items[:MAX_CHECKLIST_ITEMS]):
        if isinstance(entry, str):
            text = _clean_text(entry, max_len=200, field_name=f"items[{idx}]")
            normalized_items.append({"id": f"todo_{idx + 1}", "text": text, "checked": False})
            summary_parts.append(text)
        elif isinstance(entry, dict):
            text = _clean_text(entry.get("text"), max_len=200, field_name=f"items[{idx}].text")
            normalized_items.append(
                {
                    "id": str(entry.get("id") or f"todo_{idx + 1}"),
                    "text": text,
                    "checked": bool(entry.get("checked", False)),
                }
            )
            summary_parts.append(text)
        else:
            raise SurfaceValidationError(f"items[{idx}] must be string or object")
    fallback = f"{clean_title}：" + "、".join(summary_parts[:5])
    payload: dict[str, Any] = {
        "surface_id": surface_id or f"checklist_{uuid.uuid4().hex[:8]}",
        "op": "upsert",
        "placement": "corner_pill" if pinned else "island",
        "lifecycle": "pinned" if pinned else "ephemeral",
        "fallback_text": fallback[:MAX_FALLBACK_TEXT_LEN],
        "components": [
            {"id": "root", "type": "Column", "gap": "sm", "children": ["head", "list"]},
            {"id": "head", "type": "Row", "gap": "sm", "justify": "between", "children": ["title", "close"]},
            {"id": "title", "type": "Text", "text": clean_title, "style": "title"},
            {
                "id": "close",
                "type": "Button",
                "label": "关闭",
                "tone": "secondary",
                "local_op": {"target": "surface", "op": "dismiss"},
            },
            {"id": "list", "type": "Checklist", "items": normalized_items},
        ],
    }
    if epoch is not None:
        payload["epoch"] = epoch
    return payload


def build_keyvalue_surface(
    items: list[dict[str, Any]],
    *,
    title: str = "提取结果",
    surface_id: str | None = None,
    pinned: bool = False,
    epoch: int | None = None,
) -> dict[str, Any]:
    """Construct a structured key-value card with one-click copy and optional insert."""
    if not isinstance(items, list) or not items:
        raise SurfaceValidationError("keyvalue preset requires non-empty items")
    clean_title = _clean_text(title, max_len=MAX_LABEL_LEN, field_name="title")
    kv_items = _validate_keyvalue_items(items, comp_id="kv")
    preview = "；".join(f"{row['label']}: {row['value']}" for row in kv_items[:4] if isinstance(row.get("value"), str))
    payload: dict[str, Any] = {
        "surface_id": surface_id or f"kv_{uuid.uuid4().hex[:8]}",
        "op": "upsert",
        "placement": "corner_pill" if pinned else "island",
        "lifecycle": "pinned" if pinned else "ephemeral",
        "fallback_text": f"{clean_title}：{preview}"[:MAX_FALLBACK_TEXT_LEN] if preview else clean_title,
        "components": [
            {"id": "root", "type": "Column", "gap": "sm", "children": ["head", "kv"]},
            {"id": "head", "type": "Row", "gap": "sm", "justify": "between", "children": ["title", "close"]},
            {"id": "title", "type": "Text", "text": clean_title, "style": "title"},
            {
                "id": "close",
                "type": "Button",
                "label": "关闭",
                "tone": "secondary",
                "local_op": {"target": "surface", "op": "dismiss"},
            },
            {"id": "kv", "type": "KeyValue", "items": kv_items},
        ],
    }
    if epoch is not None:
        payload["epoch"] = epoch
    return payload


def build_choices_surface(
    items: list[Any],
    *,
    title: str = "请选择一项",
    action: str = "choose_item",
    surface_id: str | None = None,
    epoch: int | None = None,
) -> dict[str, Any]:
    """Construct a rich ephemeral island disambiguation choice card."""
    if not isinstance(items, list) or not items:
        raise SurfaceValidationError("choices preset requires non-empty items")
    clean_title = _clean_text(title, max_len=MAX_LABEL_LEN, field_name="title")
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(items[:MAX_CHOICE_ITEMS]):
        if isinstance(entry, str):
            normalized.append({"id": f"choice_{idx + 1}", "title": entry})
        elif isinstance(entry, dict):
            normalized.append(entry)
        else:
            raise SurfaceValidationError(f"items[{idx}] must be string or object")
    choice_items = _validate_choice_items(normalized, comp_id="choices")
    names = " / ".join(c["title"] for c in choice_items[:4])
    payload: dict[str, Any] = {
        "surface_id": surface_id or f"choices_{uuid.uuid4().hex[:8]}",
        "op": "upsert",
        "placement": "island",
        "lifecycle": "ephemeral",
        "fallback_text": f"{clean_title}：{names}"[:MAX_FALLBACK_TEXT_LEN],
        "components": [
            {"id": "root", "type": "Column", "gap": "sm", "children": ["title", "choices"]},
            {"id": "title", "type": "Text", "text": clean_title, "style": "title"},
            {"id": "choices", "type": "ChoiceList", "items": choice_items, "action": action},
        ],
    }
    if epoch is not None:
        payload["epoch"] = epoch
    return payload


def normalize_ui_tool_args(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Normalize unified `ui` tool arguments into ('surface', payload) or ('close', payload).

    Supports both full A2UI component lists and concise presets (countdown,
    stopwatch, checklist, keyvalue, choices) so voice/live models can emit
    low-latency widgets reliably.
    """
    if not isinstance(args, dict):
        raise SurfaceValidationError("ui tool arguments must be an object")

    op = str(args.get("op", "upsert")).strip()
    if op == "close":
        surface_id = (
            _clean_id(args.get("surface_id", "*"), field_name="surface_id") if args.get("surface_id") != "*" else "*"
        )
        out: dict[str, Any] = {"surface_id": surface_id}
        if isinstance(args.get("include_pinned"), bool):
            out["include_pinned"] = args["include_pinned"]
        if isinstance(args.get("reason"), str) and args["reason"].strip():
            out["reason"] = _clean_text(args["reason"], max_len=120, field_name="reason")
        return "close", out

    preset = args.get("preset")
    if preset == "countdown":
        raw_dur = args.get("duration_ms")
        if raw_dur is None and args.get("duration_s") is not None:
            dur_s = args["duration_s"]
            if type(dur_s) not in (int, float) or dur_s <= 0:
                raise SurfaceValidationError("duration_s must be a positive number")
            raw_dur = int(round(float(dur_s) * 1000))
        if type(raw_dur) is not int:
            raise SurfaceValidationError("countdown preset requires integer duration_ms or positive duration_s")
        payload = build_countdown_surface(
            raw_dur,
            label=str(args.get("label") or "倒计时"),
            surface_id=args.get("surface_id"),
            sound_on_end=args.get("sound_on_end", True) if isinstance(args.get("sound_on_end", True), bool) else True,
            on_finish=args.get("on_finish"),
        )
        if args.get("fallback_text"):
            payload["fallback_text"] = args["fallback_text"]
        return "surface", payload

    if preset == "stopwatch":
        payload = build_stopwatch_surface(
            label=str(args.get("label") or "计时"),
            autostart=args.get("autostart", True) if isinstance(args.get("autostart", True), bool) else True,
            surface_id=args.get("surface_id"),
        )
        if args.get("fallback_text"):
            payload["fallback_text"] = args["fallback_text"]
        return "surface", payload

    if preset == "checklist":
        pinned = args.get("pinned", True) if isinstance(args.get("pinned", True), bool) else True
        payload = build_checklist_surface(
            args.get("items") or [],
            title=str(args.get("title") or args.get("label") or "待办清单"),
            surface_id=args.get("surface_id"),
            pinned=pinned,
        )
        if args.get("fallback_text"):
            payload["fallback_text"] = args["fallback_text"]
        return "surface", payload

    if preset == "keyvalue":
        pinned = args.get("pinned", False) if isinstance(args.get("pinned", False), bool) else False
        payload = build_keyvalue_surface(
            args.get("items") or [],
            title=str(args.get("title") or args.get("label") or "提取结果"),
            surface_id=args.get("surface_id"),
            pinned=pinned,
        )
        if args.get("fallback_text"):
            payload["fallback_text"] = args["fallback_text"]
        return "surface", payload

    if preset == "choices":
        payload = build_choices_surface(
            args.get("items") or [],
            title=str(args.get("title") or args.get("label") or "请选择一项"),
            action=str(args.get("action") or "choose_item"),
            surface_id=args.get("surface_id"),
        )
        if args.get("fallback_text"):
            payload["fallback_text"] = args["fallback_text"]
        return "surface", payload

    return "surface", dict(args)


def format_ui_action_prompt(surface_id: str, action: str, context: dict[str, Any] | None = None) -> str:
    """Format a validated client `ui.action` into structured user turn text."""
    if context:
        compact = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        return f"[界面交互 {surface_id}:{action}] {compact}"
    return f"[界面交互 {surface_id}:{action}]"


UI_TOOL = ToolSpec(
    "ui",
    (
        "Show or close a lightweight native micro-surface on the user's screen (such as a locally ticking "
        "pinned countdown/stopwatch widget, a checkable sticky checklist, a structured key-value copy/insert card, "
        "or a rich disambiguation choice list). Never use it for high-risk confirmations or permissions. "
        "Presets: preset='countdown' (duration_s/duration_ms, label), preset='stopwatch' (label), "
        "preset='checklist' (title, items), preset='keyvalue' (title, items:[{label,value,copyable,insertable}]), "
        "preset='choices' (title, items:[{title,subtitle,badge}], action). Or pass custom op='upsert' with components "
        "(Column/Row/Text/Badge/Countdown/Stopwatch/Checklist/KeyValue/ChoiceList/Button), or op='close'."
    ),
    {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["upsert", "patch_data", "close"]},
            "preset": {"type": "string", "enum": ["countdown", "stopwatch", "checklist", "keyvalue", "choices"]},
            "surface_id": {"type": "string"},
            "duration_s": {"type": "number"},
            "duration_ms": {"type": "integer"},
            "label": {"type": "string"},
            "title": {"type": "string"},
            "pinned": {"type": "boolean"},
            "autostart": {"type": "boolean"},
            "sound_on_end": {"type": "boolean"},
            "action": {"type": "string"},
            "items": {"type": "array"},
            "placement": {"type": "string", "enum": ["island", "corner_pill"]},
            "lifecycle": {"type": "string", "enum": ["ephemeral", "pinned"]},
            "ttl_ms": {"type": "integer"},
            "fallback_text": {"type": "string"},
            "components": {"type": "array", "items": {"type": "object"}},
            "data": {"type": "object"},
            "include_pinned": {"type": "boolean"},
            "reason": {"type": "string"},
        },
    },
)
