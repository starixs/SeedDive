"""Validate the solid NSIS bundle against the staging tree without installing it."""

import hashlib
import lzma
from pathlib import Path
import struct
import zlib

base = Path(__file__).resolve().parent.parent
setup = base / "dist/SeedDive-Assistant-0.0.2.0-zh-CN-x64.exe"
stage = base / "clients/windows/packaging/out/stage"
data = setup.read_bytes()


def u32(buf, pos):
    return struct.unpack_from("<I", buf, pos)[0]


assert data[:2] == b"MZ"
n = data.index(b"NullsoftInst") - 8
assert n + u32(data, n + 24) == len(data)
assert zlib.crc32(data[512:-4]) == u32(data, len(data) - 4)
print("NSIS CRC OK", hex(u32(data, len(data) - 4)))
assert data[n + 28] == 0x5D
body = lzma.decompress(
    data[n + 33 : -4], format=lzma.FORMAT_RAW, filters=[dict(id=lzma.FILTER_LZMA1, dict_size=u32(data, n + 29))]
)
assert u32(data, n + 20) == u32(body, 0)
offset = 4 + u32(body, 0)
header = body[4:offset]
for value in (
    "选择安装目录",
    "打开 SeedDive 智能助手",
    "打开安装目录",
    "SeedDiveDesktop.exe",
    "完成",
    "SeedDive 智能助手.lnk",
):
    assert value.encode("utf-16-le") in header, value
assert "demo.txt".encode("utf-16-le") not in header
print("Chinese directory and finish controls, shortcut and launcher present")
parts = set()
while offset < len(body):
    size = u32(body, offset)
    offset += 4
    parts.add(hashlib.sha256(body[offset : offset + size]).digest())
    offset += size
assert offset == len(body)
files = [f for f in stage.rglob("*") if f.is_file()]
missing = [f.relative_to(stage) for f in files if hashlib.sha256(f.read_bytes()).digest() not in parts]
assert not missing, missing[:10]
assert files
print("SHA-256 matched all", len(files), "staged file contents, including shared blocks")
mods = list((base / "src/freefall").rglob("*.py"))
for f in mods:
    assert f.read_bytes() == (stage / "brain/python/Lib/site-packages" / f.relative_to(base / "src")).read_bytes(), f
print("Python sources match", len(mods))
for name in ("SeedDiveDesktop.exe", "bin/seeddive-windows.exe"):
    exe = (stage / name).read_bytes()
    pe = u32(exe, 60)
    assert exe[pe : pe + 6] == b"PE\0\0\x64\x86"
    if name == "SeedDiveDesktop.exe":
        assert struct.unpack_from("<H", exe, pe + 24 + 68)[0] == 2
    print(name, "x64", hashlib.sha256(exe).hexdigest())
print(setup.name, len(data), hashlib.sha256(data).hexdigest())
