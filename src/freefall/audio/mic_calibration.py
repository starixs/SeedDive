"""Per-input acoustic settings and text-free paired observations."""

import asyncio
import hashlib
import json
import math
import os
import stat
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Literal, get_args

from freefall.skydive.audio import pcm_rms, pcm_zcr

SensitivityMode = Literal["quiet", "auto", "nearfield"]
IsolationGrade = Literal["high_nearfield", "moderate", "farfield_overlap"]


@dataclass(frozen=True)
class GateProfile:
    min_rms: float = 300.0
    hold_min_rms: float = 300.0
    vad_threshold: float = 0.5
    noise_margin: float = 1.5
    initial_noise_floor: float = 0.0
    adaptive_floor: bool = False
    sensitivity_mode: SensitivityMode = "auto"
    calibrated: bool = False

    def __post_init__(self):
        if not (
            all(
                map(
                    math.isfinite,
                    (self.min_rms, self.hold_min_rms, self.vad_threshold, self.noise_margin, self.initial_noise_floor),
                )
            )
            and 0 < self.hold_min_rms <= self.min_rms
            and 0 < self.vad_threshold < 1
            and self.noise_margin >= 1
            and self.initial_noise_floor >= 0
            and self.sensitivity_mode in get_args(SensitivityMode)
        ):
            raise ValueError("无效的收音参数")


@dataclass
class MicAcousticProfile:
    mic_uid: str
    device_name: str
    sensitivity_mode: SensitivityMode = "auto"
    calibrated: bool = False
    calibrated_at: str = ""
    ambient_rms_p50: float = 0.0
    ambient_rms_p95: float = 0.0
    ambient_dbfs_p50: float = -96.0
    speech_rms_p10: float = 0.0
    speech_rms_p50: float = 0.0
    speech_dbfs_p50: float = -96.0
    speech_voiced_ratio: float = 0.0
    snr_db: float = 0.0
    nearfield_rms_threshold: float = 300.0
    isolation_grade: IsolationGrade = "moderate"
    diagnosis: str = ""


def percentile(values, q):
    if not values:
        return 0.0
    data = sorted(values)
    pos = (len(data) - 1) * q
    i = int(pos)
    return data[i] + (data[math.ceil(pos)] - data[i]) * (pos - i)


def db(level, reference=32768.0):
    return round(20 * math.log10(max(1.0, level) / max(1.0, reference)), 1)


def analyze_calibration(ambient_pcm16: bytes, speech_pcm16: bytes, *, vad=None) -> dict:
    def frames(data, low, high):
        if len(data) % 2 or not low <= len(data) <= high:
            raise ValueError("录音长度异常，请重新校准。")
        return [data[i : i + 640] for i in range(0, len(data) - 639, 640)]

    noise = list(map(pcm_rms, frames(ambient_pcm16, 64000, 192000)))
    a, b = median(noise), percentile(noise, 0.95)
    speech = frames(speech_pcm16, 128000, 480000)
    levels = list(map(pcm_rms, speech))
    if vad is not None and vad.available:
        voiced = [r for f, r in zip(speech, levels) if vad.feed(f) >= 0.5 and r > max(80, a * 1.3)]
    else:
        minimum = max(150, b * 1.4, max(levels) * 0.2)
        voiced = [r for f, r in zip(speech, levels) if r >= minimum and 0.012 <= pcm_zcr(f) <= 0.38]
    if len(voiced) < 75:
        raise ValueError("有效人声不足，请靠近麦克风自然朗读。")
    low, mid = percentile(voiced, 0.1), median(voiced)
    snr = db(mid, a)
    guard = max(90, b * 1.35, a * 1.8)
    cap = max(120, low * 0.72)
    threshold = math.sqrt(guard * cap) if cap >= guard else max(120, min(mid * 0.5, guard))
    if snr >= 18 and low >= b * 1.8:
        grade, note = "high_nearfield", "近场人声分离清晰，自动档即可有效滤除背景杂音。"
    elif snr >= 10:
        grade, note = "moderate", "有一定环境底噪，嘈杂时可切到「近场抗扰」或开启个人声纹。"
    else:
        grade, note = "farfield_overlap", "背景声与人声接近，单靠音量难以区分旁人，建议开启个人声纹。"
    return dict(
        ambient_rms_p50=a,
        ambient_rms_p95=b,
        ambient_dbfs_p50=20 * math.log10(max(a, 1) / 32768),
        speech_rms_p10=low,
        speech_rms_p50=mid,
        speech_dbfs_p50=20 * math.log10(max(mid, 1) / 32768),
        speech_voiced_ratio=len(voiced) / len(speech),
        snr_db=snr,
        nearfield_rms_threshold=round(threshold, 1),
        isolation_grade=grade,
        diagnosis=note,
    )


def gate_profile_for(
    profile: MicAcousticProfile | None, *, mode_override: SensitivityMode | None = None
) -> GateProfile:
    p = profile or MicAcousticProfile("default", "")
    mode = p.sensitivity_mode if mode_override is None else mode_override
    if mode == "quiet":
        start, hold, vad, margin = 160, 110, 0.45, 1.25
        if p.calibrated:
            start = max(90, min(p.nearfield_rms_threshold * 0.68, p.speech_rms_p10 * 0.60))
            hold = max(70, start * 0.7)
    elif mode == "nearfield":
        start, hold, vad, margin = 520, 320, 0.62, 1.85
        if p.calibrated:
            start = max(p.nearfield_rms_threshold * 1.35, min(p.speech_rms_p50 * 0.45, p.speech_rms_p10 * 0.9))
            hold = max(120, start * 0.72)
    else:
        start, hold, vad, margin = 300, 200, 0.50, 1.50
        if p.calibrated:
            start = p.nearfield_rms_threshold
            hold = max(90, start * 0.72)
    return GateProfile(
        start, min(start, hold), vad, margin, p.ambient_rms_p50 if p.calibrated else 0.0, True, mode, p.calibrated
    )


def _replace(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp_name = f.name
            f.write(data)
            f.flush()
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)


class MicProfileStore:
    def __init__(self, data_dir: Path | None = None):
        if data_dir is None:
            from ..config import load_config

            data_dir = Path(load_config().data_dir).expanduser()
        self.path = data_dir / "mic-profiles.json"

    def _read(self):
        try:
            doc = json.loads(self.path.read_bytes())
            if not isinstance(doc["active_mic_uid"], str) or not isinstance(doc["profiles"], dict):
                raise ValueError
            doc["active_mic_uid"].encode()
            return doc
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return {"active_mic_uid": "", "profiles": {}}

    def get_profile(self, mic_uid=None):
        doc = self._read()
        uid = mic_uid or doc["active_mic_uid"] or os.getenv("FREEFALL_MIC_UID") or "default"
        try:
            p = MicAcousticProfile(**doc["profiles"][uid])
            if p.calibrated and not (
                0 < p.speech_rms_p10 <= p.speech_rms_p50 <= 32768
                and 0 <= p.ambient_rms_p50 <= p.ambient_rms_p95 <= 32768
                and 0 < p.nearfield_rms_threshold <= 32768
            ):
                raise ValueError
            if p.mic_uid != uid or type(p.calibrated) is not bool or p.isolation_grade not in get_args(IsolationGrade):
                raise ValueError
            for k, v in asdict(p).items():
                if k == "calibrated":
                    continue
                if k in ("mic_uid", "device_name", "diagnosis", "calibrated_at", "isolation_grade", "sensitivity_mode"):
                    if not isinstance(v, str):
                        raise ValueError
                    v.encode()
                elif isinstance(v, bool) or not math.isfinite(v):
                    raise ValueError
            gate_profile_for(p)
            return p
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            return MicAcousticProfile(uid, "")

    def _save(self, p, delete=False):
        gate_profile_for(p)
        doc = self._read()
        doc["active_mic_uid"] = p.mic_uid
        if delete:
            doc["profiles"].pop(p.mic_uid, None)
        else:
            doc["profiles"][p.mic_uid] = asdict(p)
        directory = self.path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError("请使用仅自己可写的数据目录")
            if info.st_mode & 0o077:
                directory.chmod(0o700)
        _replace(self.path, json.dumps(doc, ensure_ascii=False, allow_nan=False).encode())
        return p

    def select_mic(self, mic_uid, device_name=""):
        p = self.get_profile(mic_uid)
        p.device_name = device_name or p.device_name
        return self._save(p)

    def save_calibration(self, mic_uid, device_name, analysis):
        old = self.get_profile(mic_uid)
        return self._save(
            MicAcousticProfile(
                mic_uid,
                device_name or old.device_name,
                old.sensitivity_mode,
                True,
                datetime.now(timezone.utc).isoformat(),
                **analysis,
            )
        )

    def set_mode(self, mic_uid, mode, device_name=""):
        p = self.get_profile(mic_uid)
        p.sensitivity_mode = mode
        p.device_name = device_name or p.device_name
        return self._save(p)

    def delete_profile(self, mic_uid):
        self._save(MicAcousticProfile(mic_uid, ""), delete=True)

    def status_payload(self, mic_uid=None, device_name=""):
        p = self.get_profile(mic_uid)
        p.device_name = device_name or p.device_name
        return asdict(p)

    def resolve_gate_profile(self, mic_uid=None):
        p = self.get_profile(mic_uid)
        return gate_profile_for(p), p


_COUNTERS = "frames_total frames_vad_pos frames_blocked_by_rms opens false_bursts_suppressed steady_escapes shadow_default_opens shadow_only_opens calibrated_only_opens".split()
_WINDOW = (
    _COUNTERS
    + "profile_snr_db effective_min_rms effective_vad_threshold speaker_lock_enabled duration_s ambient_rms_p50 ambient_rms_p95 ambient_dbfs_p50 noise_floor_end".split()
)
_UTTERANCE = (
    "utterance_id duration_ms voiced_ms speech_rms_p50 noise_floor_at_open snr_db_live speaker_similarity".split()
)
_SPEAKER_REASONS = frozenset(
    {
        "too_short",
        "mismatch",
        "insufficient_speech",
        "model_error",
        "profile_revoked",
        "invalid_embedding",
        "borderline_deferred",
        "local_stop",
        "cancelled",
        "buffer_limit",
        "invalid_pcm",
    }
)


def _open_eval_log(path: str, flags: int) -> int:
    """Append to the checked regular file only, including on Windows."""

    def check_file():
        info = os.lstat(path)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise PermissionError("invalid audio log")
        return info

    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | os.O_EXCL, 0o600)
    except FileExistsError:
        check_file()
        # Do not create a target through a dangling link if the path changes.
        fd = os.open(path, flags & ~os.O_CREAT)
    try:
        # File type and identity must still agree after opening. Windows has
        # neither O_NOFOLLOW nor POSIX descriptor permissions.
        if not os.path.samestat(check_file(), os.fstat(fd)):
            raise PermissionError("audio log changed")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


class AudioEvalLog:
    def __init__(self, path: Path, *, meta):
        self.path = path
        self.session_id = uuid.uuid4().hex
        self.meta = meta
        self._write_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

    def _get_executor(self) -> ThreadPoolExecutor | None:
        if self._closed:
            return None
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-eval")
        return self._executor

    def write(self, kind, metrics):
        m = self.meta
        name = m.get("device_name") or "默认麦克风"
        if any(
            c.casefold() in name.casefold()
            for c in ("/", "\\", "@", "\n", "\r", "sk-", "bearer ", os.getenv("USER") or "\0")
        ):
            name = "麦克风"
        row = dict(
            kind=kind,
            ts=time.time(),
            session_id=self.session_id,
            mic_uid_hash=hashlib.sha256(m["mic_uid"].encode()).hexdigest()[:12],
            device_name=name,
            calibrated=m["calibrated"],
            sensitivity_mode=m["sensitivity_mode"],
        )
        if kind == "window":
            row["vad_backend"] = m["vad_backend"]
            fields = _WINDOW
        elif kind == "utterance":
            fields = _UTTERANCE
            row["outcome"] = "finished" if metrics["outcome"] == "finished" else "discarded"
            reason = metrics["close_reason"]
            row["close_reason"] = (
                reason
                if reason
                in ("speaker_rejected", "steady", "audio_error", "silence", "limit", "flush", "semantic", "cancelled")
                else "other"
            )
            spk_reason = metrics.get("speaker_reason")
            if isinstance(spk_reason, str) and spk_reason in _SPEAKER_REASONS:
                row["speaker_reason"] = spk_reason
        else:
            return
        values = m | metrics
        row.update({k: values[k] for k in fields if isinstance(values.get(k), (float, int))})
        try:
            line = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode()
            with self._write_lock:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                retained = None
                with open(self.path, "a+b", opener=_open_eval_log) as f:
                    f.write(line)
                    size = f.tell()
                    if size > 2 * 1024**2:
                        f.seek(size // 2)
                        f.readline()
                        retained = f.read()
                if retained is not None:
                    _replace(self.path, retained)
        except (OSError, ValueError):
            pass

    async def write_async(self, kind, metrics) -> None:
        """Write one eval record serially on a dedicated background thread (never blocks event loop)."""
        executor = self._get_executor()
        if executor is None:
            return
        snapshot = dict(metrics)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(executor, self.write, kind, snapshot)

    def write_background(self, kind, metrics) -> None:
        """Schedule a non-blocking serialized background write without stalling the audio callback."""
        if self._closed:
            return
        snapshot = dict(metrics)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.write(kind, snapshot)
            return
        executor = self._get_executor()
        if executor is None:
            return
        try:
            executor.submit(self.write, kind, snapshot)
        except RuntimeError:
            pass

    async def flush_async(self) -> None:
        """Wait for all queued background eval writes to hit disk in FIFO order."""
        executor = self._executor
        if executor is None:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(executor, lambda: None)

    async def aclose(self) -> None:
        """Drain pending background writes and release the dedicated worker thread."""
        self._closed = True
        executor, self._executor = self._executor, None
        if executor is None:
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(executor, lambda: None)
        finally:
            executor.shutdown(wait=False)


def summarize_eval_log(path, *, days=7):
    cutoff = time.time() - days * 86400
    groups = {}
    pending = {}
    latest = {}

    def add(g, u):
        g["speaker_rejections"] += u.get("close_reason") == "speaker_rejected"
        snr = u.get("snr_db_live")
        if isinstance(snr, (int, float)) and not isinstance(snr, bool) and math.isfinite(snr):
            g["snrs"].append(snr)

    try:
        stream = Path(path).open("rb")
    except FileNotFoundError:
        return []
    with stream:
        for line in stream:
            try:
                r = json.loads(line)
                if r["ts"] < cutoff:
                    continue
                sid = r["session_id"]
                if r["kind"] == "utterance":
                    pending.setdefault(sid, []).append(r)
                    continue
                noise = r["ambient_dbfs_p50"]
                bucket = "安静" if noise < -45 else "嘈杂" if noise > -32 else "日常"
                key = (r["device_name"], r["sensitivity_mode"], r["calibrated"], bucket)
                g = groups.setdefault(
                    key,
                    dict(
                        device_name=key[0],
                        sensitivity_mode=key[1],
                        calibrated=key[2],
                        noise_bucket=bucket,
                        duration_s=0.0,
                        speaker_rejections=0,
                        snrs=[],
                        floors=[],
                        highs=[],
                        **dict.fromkeys(_COUNTERS, 0),
                    ),
                )
                latest[sid] = g
                for k in ["duration_s", *_COUNTERS]:
                    g[k] += r.get(k, 0)
                g["floors"].append(r["ambient_rms_p50"])
                g["highs"].append(r["ambient_rms_p95"])
                for u in pending.pop(sid, []):
                    add(g, u)
            except (ValueError, KeyError, TypeError):
                continue
    for sid, items in pending.items():
        if sid in latest:
            for u in items:
                add(latest[sid], u)
    for g in groups.values():
        g["opens_per_hour"] = round(g["opens"] * 3600 / g["duration_s"], 2) if g["duration_s"] else 0
        g["ambient_rms_p50"] = percentile(g.pop("floors"), 0.5)
        g["ambient_rms_p95"] = percentile(g.pop("highs"), 0.95)
        snrs = g.pop("snrs")
        g["snr_db_live"] = median(snrs) if snrs else None
    return list(groups.values())


def format_eval_report(summary):
    if not summary:
        return "暂无监听记录。"
    lines = ["影子独开和当前独开分别提示可能减少的误开与救回的轻声，仍需人工核实。"]
    for g in summary:
        lines.append(
            (
                "{device_name} · {sensitivity_mode} · "
                + ("已校准" if g["calibrated"] else "未校准")
                + " · {noise_bucket} | {duration_s:.1f} 秒，底噪 RMS 中位/P95 {ambient_rms_p50:.1f}/{ambient_rms_p95:.1f}，"
                "开门 {opens} 次（每小时 {opens_per_hour}），拦截 {frames_blocked_by_rms} 帧，"
                "默认开门 {shadow_default_opens}，影子独开 {shadow_only_opens}，当前独开 {calibrated_only_opens}，"
                "声纹拒识 {speaker_rejections}，稳态逃逸 {steady_escapes}，人声 SNR 中位 {snr}"
            ).format(**g, snr="未知" if g["snr_db_live"] is None else str(g["snr_db_live"]) + " dB")
        )
    return "\n".join(lines)
