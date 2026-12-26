"""One local owner template. No file or credential-store fallback."""

from __future__ import annotations

import ctypes as ct
import hashlib
import os
import re
import stat
import struct
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from freefall.audio.speaker_embedding import DIM

if TYPE_CHECKING:
    import numpy as np

_HEADER = struct.Struct(">BH32sB")  # format version, dimension, model digest, enabled
WINDOWS_PROFILE_NAME = "speaker-eres2netv2-v1.bin"
LEGACY_WINDOWS_CAM_FILE = "speaker-cam-v1.bin"
LEGACY_WINDOWS_FILTER_DIR = "voice-filter-v1"
MAX_DPAPI_PROFILE_BYTES = 64 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class SpeakerProfileError(RuntimeError):
    pass


def _is_reparse_or_symlink(path: Path, st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode) or path.is_symlink():
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _resolve_windows_data_dir(data_dir: Path | str | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser()
    from freefall.config import Config

    return Path(Config().data_dir).expanduser()


def default_windows_profile_path(data_dir: Path | str | None = None) -> Path:
    return _resolve_windows_data_dir(data_dir) / WINDOWS_PROFILE_NAME


def has_legacy_windows_profile(data_dir: Path | str | None = None) -> bool:
    """Return True when legacy CAM++ / voice-filter templates exist on disk."""
    base = _resolve_windows_data_dir(data_dir)
    for candidate in (base / LEGACY_WINDOWS_CAM_FILE, base / LEGACY_WINDOWS_FILTER_DIR / "profile.bin"):
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if not _is_reparse_or_symlink(candidate, st) and stat.S_ISREG(st.st_mode):
            return True
    return False


def cleanup_legacy_windows_profiles(data_dir: Path | str | None = None) -> list[str]:
    """Safely remove legacy Windows CAM++ and voice-filter-v1 artifacts without following symlinks."""
    base = _resolve_windows_data_dir(data_dir)
    removed: list[str] = []

    cam_file = base / LEGACY_WINDOWS_CAM_FILE
    try:
        st = os.lstat(cam_file)
    except FileNotFoundError:
        st = None
    except OSError:
        st = None
    if st is not None and not _is_reparse_or_symlink(cam_file, st) and stat.S_ISREG(st.st_mode):
        try:
            cam_file.unlink(missing_ok=True)
            removed.append(LEGACY_WINDOWS_CAM_FILE)
        except OSError:
            pass

    legacy_dir = base / LEGACY_WINDOWS_FILTER_DIR
    try:
        dir_st = os.lstat(legacy_dir)
    except FileNotFoundError:
        dir_st = None
    except OSError:
        dir_st = None
    if dir_st is not None and not _is_reparse_or_symlink(legacy_dir, dir_st) and stat.S_ISDIR(dir_st.st_mode):
        try:
            for entry in list(legacy_dir.iterdir()):
                try:
                    entry_st = os.lstat(entry)
                except OSError:
                    continue
                if _is_reparse_or_symlink(entry, entry_st):
                    continue
                if stat.S_ISREG(entry_st.st_mode):
                    entry.unlink(missing_ok=True)
            legacy_dir.rmdir()
            removed.append(LEGACY_WINDOWS_FILTER_DIR)
        except OSError:
            pass

    return removed


def _numpy():
    try:
        import numpy as np
    except ImportError as exc:
        raise SpeakerProfileError("numpy is required for speaker profiles") from exc
    return np


@dataclass(frozen=True)
class SpeakerProfileRecord:
    version: int
    model_sha256: str
    enabled: bool
    vector: np.ndarray = field(repr=False, compare=False)
    dim: int = DIM

    def valid(self) -> bool:
        np = _numpy()
        return (
            self.version == 1
            and self.dim == DIM
            and type(self.enabled) is bool
            and re.fullmatch("[0-9a-f]{64}", self.model_sha256) is not None
            and self.vector.shape == (DIM,)
            and abs(float(np.linalg.norm(self.vector)) - 1) < 1e-5
        )


class SecretStoreBackend(Protocol):
    def read(self) -> bytes | None: ...
    def write(self, data: bytes) -> None: ...
    def delete(self) -> None: ...


class MemoryProfileBackend:
    def __init__(self):
        self.data = None

    def read(self):
        return self.data

    def write(self, data):
        self.data = data

    def delete(self):
        self.data = None


class KeychainProfileBackend:
    service = "com.starixs.StarDive.speaker-profile"
    account = "owner-cam-v1"

    def __init__(self):
        self._sec = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self._cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        key = [ct.c_void_p, ct.c_uint32, ct.c_char_p, ct.c_uint32, ct.c_char_p]
        self._sec.SecKeychainFindGenericPassword.argtypes = key + [
            ct.POINTER(ct.c_uint32),
            ct.POINTER(ct.c_void_p),
            ct.POINTER(ct.c_void_p),
        ]
        self._sec.SecKeychainFindGenericPassword.restype = ct.c_int32
        self._sec.SecKeychainAddGenericPassword.argtypes = key + [
            ct.c_uint32,
            ct.c_char_p,
            ct.POINTER(ct.c_void_p),
        ]
        self._sec.SecKeychainAddGenericPassword.restype = ct.c_int32
        self._sec.SecKeychainItemModifyAttributesAndData.argtypes = [
            ct.c_void_p,
            ct.c_void_p,
            ct.c_uint32,
            ct.c_char_p,
        ]
        self._sec.SecKeychainItemModifyAttributesAndData.restype = ct.c_int32
        self._sec.SecKeychainItemDelete.argtypes = [ct.c_void_p]
        self._sec.SecKeychainItemDelete.restype = ct.c_int32
        self._sec.SecKeychainItemFreeContent.argtypes = [ct.c_void_p, ct.c_void_p]
        self._sec.SecKeychainItemFreeContent.restype = ct.c_int32
        self._cf.CFRelease.argtypes = [ct.c_void_p]
        self._cf.CFRelease.restype = None

    @staticmethod
    def _check(code):
        if code:
            raise SpeakerProfileError(f"Speaker Keychain operation failed (OSStatus {code})")

    def _access(self, *, data=None, delete=False):
        sec = self._sec
        service, account = self.service.encode(), self.account.encode()
        key = (None, len(service), service, len(account), account)
        item, buf, size = ct.c_void_p(), ct.c_void_p(), ct.c_uint32()
        reading = data is None and not delete
        code = sec.SecKeychainFindGenericPassword(
            *key, ct.byref(size) if reading else None, ct.byref(buf) if reading else None, ct.byref(item)
        )
        if code == -25300:  # errSecItemNotFound
            if data is not None:
                self._check(sec.SecKeychainAddGenericPassword(*key, len(data), data, None))
            return None
        self._check(code)
        try:
            if delete:
                self._check(sec.SecKeychainItemDelete(item))
            elif reading:
                return ct.string_at(buf, size.value)
            else:
                self._check(sec.SecKeychainItemModifyAttributesAndData(item, None, len(data), data))
        finally:
            if buf:
                sec.SecKeychainItemFreeContent(None, buf)
            self._cf.CFRelease(item)

    def read(self):
        return self._access()

    def write(self, data):
        self._access(data=data)

    def delete(self):
        self._access(delete=True)


class DpapiProfileBackend:
    """Current-user Windows DPAPI encrypted local speaker template."""

    def __init__(self, path: Path | str | None = None, *, protect_fn=None):
        self.path = default_windows_profile_path() if path is None else Path(path).expanduser()
        self._protect_fn = protect_fn

    def _transform(self, data: bytes, *, protect: bool) -> bytes:
        if self._protect_fn is not None:
            return self._protect_fn(data, protect=protect)
        if sys.platform != "win32":
            raise SpeakerProfileError("Windows DPAPI is only available on Windows")
        from freefall.raixis_auth import _windows_session_bytes

        return _windows_session_bytes(data, protect=protect)

    @staticmethod
    def _validate_parent_dir(parent: Path) -> None:
        """Reject a symlink/reparse or non-directory parent before/after mkdir without tripping OS roots."""
        cur = parent
        while True:
            try:
                st = os.lstat(cur)
                break
            except FileNotFoundError:
                if cur == cur.parent:
                    return
                cur = cur.parent
            except OSError as exc:
                raise SpeakerProfileError("Cannot inspect speaker template parent directory") from exc
        if _is_reparse_or_symlink(cur, st) or not stat.S_ISDIR(st.st_mode):
            raise SpeakerProfileError("Refusing symlink or non-directory speaker template parent")

    def read(self) -> bytes | None:
        from freefall.raixis_auth import _while_shared

        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SpeakerProfileError("Cannot stat speaker template") from exc
        if _is_reparse_or_symlink(self.path, st) or not stat.S_ISREG(st.st_mode):
            raise SpeakerProfileError("Refusing non-regular speaker template")
        if st.st_size > MAX_DPAPI_PROFILE_BYTES:
            raise SpeakerProfileError("Speaker template exceeds size limit")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = _while_shared(lambda: os.open(self.path, flags))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SpeakerProfileError("Cannot open speaker template") from exc
        try:
            try:
                fst = os.fstat(fd)
            except OSError as exc:
                raise SpeakerProfileError("Cannot stat speaker template") from exc
            if not stat.S_ISREG(fst.st_mode):
                raise SpeakerProfileError("Refusing non-regular speaker template")
            if st.st_ino and fst.st_ino and (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
                raise SpeakerProfileError("Refusing replaced speaker template")
            if fst.st_size > MAX_DPAPI_PROFILE_BYTES:
                raise SpeakerProfileError("Speaker template exceeds size limit")
        except BaseException:
            os.close(fd)
            raise
        try:
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read(MAX_DPAPI_PROFILE_BYTES + 1)
            if len(raw) > MAX_DPAPI_PROFILE_BYTES:
                raise SpeakerProfileError("Speaker template exceeds size limit")
            return self._transform(raw, protect=False)
        except SpeakerProfileError:
            raise
        except Exception as exc:
            raise SpeakerProfileError("Cannot decrypt speaker template") from exc

    def write(self, data: bytes) -> None:
        from freefall.raixis_auth import _while_shared

        self._validate_parent_dir(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._validate_parent_dir(self.path.parent)
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise SpeakerProfileError("Cannot inspect speaker template path") from exc
        if st is not None and (_is_reparse_or_symlink(self.path, st) or not stat.S_ISREG(st.st_mode)):
            raise SpeakerProfileError("Refusing to overwrite non-regular speaker template")
        try:
            protected = self._transform(data, protect=True)
        except SpeakerProfileError:
            raise
        except Exception as exc:
            raise SpeakerProfileError("Cannot encrypt speaker template") from exc
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, prefix=".speaker-", suffix=".tmp", delete=False
            ) as tmp:
                tmp_name = tmp.name
                tmp.write(protected)
                tmp.flush()
                os.fsync(tmp.fileno())
            _while_shared(lambda: os.replace(tmp_name, self.path))
            tmp_name = None
        except OSError as exc:
            raise SpeakerProfileError("Cannot write speaker template") from exc
        finally:
            if tmp_name is not None:
                Path(tmp_name).unlink(missing_ok=True)

    def delete(self) -> None:
        from freefall.raixis_auth import _while_shared

        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SpeakerProfileError("Cannot inspect speaker template path") from exc
        if _is_reparse_or_symlink(self.path, st):
            raise SpeakerProfileError("Refusing to delete symlink speaker template")
        try:
            _while_shared(lambda: self.path.unlink(missing_ok=True))
        except OSError as exc:
            raise SpeakerProfileError("Cannot delete speaker template") from exc


class SpeakerProfileStore:
    """Share one instance per gateway so replacement revokes outstanding references."""

    def __init__(self, backend: SecretStoreBackend | None = None):
        self._backend = backend if backend is not None else KeychainProfileBackend()
        self._current: SpeakerProfileRecord | None = None

    def _clear(self):
        if self._current is not None:
            self._current.vector.fill(0)
            self._current = None

    def _save(self, record):
        if not record.valid():
            raise SpeakerProfileError("Invalid speaker template")
        header = _HEADER.pack(record.version, record.dim, bytes.fromhex(record.model_sha256), record.enabled)
        payload = header + record.vector.astype("<f4").tobytes()
        self._backend.write(payload + hashlib.sha256(payload).digest())
        self._clear()
        self._current = record
        return record

    def save_enrollment(self, vector, *, model_sha256, enabled=False) -> SpeakerProfileRecord:
        np = _numpy()
        return self._save(SpeakerProfileRecord(1, model_sha256, enabled, np.array(vector, dtype="<f4", copy=True)))

    def load(self, *, expected_model_sha256) -> SpeakerProfileRecord | None:
        try:
            data = self._backend.read()
            if data is None:
                self._clear()
                return None
            np = _numpy()
            if len(data) != _HEADER.size + DIM * 4 + 32 or hashlib.sha256(data[:-32]).digest() != data[-32:]:
                raise SpeakerProfileError("Corrupt speaker template")
            version, dim, digest, enabled = _HEADER.unpack_from(data)
            if digest.hex() != expected_model_sha256:
                raise SpeakerProfileError("Speaker model mismatch")
            vector = np.frombuffer(data, "<f4", DIM, _HEADER.size).copy()
            record = SpeakerProfileRecord(version, digest.hex(), bool(enabled), vector, dim)
            if enabled > 1 or not record.valid():
                raise SpeakerProfileError("Invalid speaker template")
        except Exception:
            self._clear()
            raise
        if self._current == record and np.array_equal(self._current.vector, vector):
            vector.fill(0)
            return self._current
        self._clear()
        self._current = record
        return record

    def set_enabled(self, enabled: bool, *, expected_model_sha256) -> SpeakerProfileRecord:
        record = self.load(expected_model_sha256=expected_model_sha256)
        if record is None:
            raise SpeakerProfileError("No enrollment")
        return self._save(replace(record, enabled=enabled, vector=record.vector.copy()))

    def delete(self):
        self._clear()
        self._backend.delete()

    def status(self, *, expected_model_sha256) -> str:
        record = self.load(expected_model_sha256=expected_model_sha256)
        if record is None:
            return "missing"
        return "enabled" if record.enabled else "disabled"


MacSpeakerProfileStore = SpeakerProfileStore


class WindowsVoiceFilter:
    """Strict FireRedVAD + optional ERes2NetV2 owner check for 24 kHz mono PCM16 clips."""

    def __init__(self, *, profile: SpeakerProfileRecord | None = None, encoder=None, detector=None):
        self._profile = profile
        self._encoder = encoder
        self._detector = detector

    def _get_detector(self):
        if self._detector is None:
            from freefall.audio.silero import SileroDetector

            det = SileroDetector(require_firered=True)
            if not det.available or det.backend != "firered":
                raise SpeakerProfileError(
                    f"本地 FireRedVAD 语音检测未就绪（已禁止降级）：{det.reason or '缺少模型或运行时'}。"
                )
            self._detector = det
        return self._detector

    def process(self, pcm24k: bytes) -> bytes:
        if not pcm24k or len(pcm24k) % 2:
            return b""
        from freefall.audio.speaker_embedding import SpeakerEncoder, cosine_similarity, default_threshold
        from freefall.live.base import resample_pcm16

        pcm16k = resample_pcm16(pcm24k, 24000, 16000)
        if len(pcm16k) < 640:
            return b""
        det = self._get_detector()
        det.reset()
        voiced_frames = 0
        for off in range(0, len(pcm16k) - 639, 640):
            if det.feed(pcm16k[off : off + 640]) >= 0.5:
                voiced_frames += 1
        if voiced_frames < 3:
            return b""
        if self._profile is not None and self._profile.enabled:
            if self._encoder is None:
                self._encoder = SpeakerEncoder()
            vec = self._encoder.extract_16k(pcm16k, minimum_s=0.35)
            if vec is None:
                return b""
            if cosine_similarity(vec, self._profile.vector) < default_threshold():
                return b""
        return pcm24k
