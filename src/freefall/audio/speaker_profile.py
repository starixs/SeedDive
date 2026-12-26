"""One local owner template. No file or credential-store fallback."""

from __future__ import annotations

import ctypes as ct
import hashlib
import re
import struct
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol

from .speaker_embedding import DIM

if TYPE_CHECKING:
    import numpy as np

_HEADER = struct.Struct(">BH32sB")  # format version, dimension, model digest, enabled


class SpeakerProfileError(RuntimeError):
    pass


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


class MacSpeakerProfileStore:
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
