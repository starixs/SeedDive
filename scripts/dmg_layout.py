"""Deterministic macOS DMG Finder layout (.DS_Store + HFS+ Alias v2).

Stdlib only (Python 3.11+): no Finder AppleScript, no GUI popup, no Automation
permission, and no third-party Python packages. Works identically on developer
Macs and headless GitHub Actions macOS runners.

Layout:
    StarDive.app on the LEFT  ->  Applications on the RIGHT
    Window: 600 x 360 pt content area, Icon View, arrangeBy=none, no chrome.

Subcommands:
    python3 scripts/dmg_layout.py apply --volume DIR --volname NAME
        [--app StarDive.app] [--background .background/background.tiff]
    python3 scripts/dmg_layout.py verify PATH
        (PATH may be a .DS_Store file or a mounted volume directory)
"""

from __future__ import annotations

import argparse
import ctypes
import os
import plistlib
import stat
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# HFS+ epoch (1904-01-01 00:00:00 UTC) offset relative to Unix epoch (1970-01-01).
MAC_EPOCH_OFFSET = 2_082_844_800

# Default StarDive DMG window geometry (points).
# Must stay aligned with scripts/make_dmg_background.swift.
WINDOW_X = 200
WINDOW_Y = 200
CONTENT_WIDTH = 600
CONTENT_HEIGHT = 352
TITLEBAR_HEIGHT = 28  # Finder bare icon-view window titlebar height in points.

APP_POS = (162, 140)  # LEFT: StarDive.app
APPS_POS = (430, 140)  # RIGHT: Applications
ICON_SIZE = 112.0
TEXT_SIZE = 13.0
GRID_SPACING = 100.0


@dataclass(frozen=True)
class DSStoreRecord:
    filename: str
    code: str  # 4-char ASCII structure ID (e.g. 'Iloc', 'bwsp', 'icvp', 'vstl', 'vSrn')
    dtype: str  # 4-char ASCII type ('blob', 'long', 'shor', 'bool', 'type', 'ustr', 'comp', 'dutc')
    value: Any

    def sort_key(self) -> tuple[str, str]:
        # Finder's DSDB B-tree sorts filenames case-insensitively in UTF-16 order,
        # then by 4-char structure code.
        return (self.filename.lower(), self.code)


def _encode_record(rec: DSStoreRecord) -> bytes:
    name_u16 = rec.filename.encode("utf-16-be")
    code_b = rec.code.encode("ascii")
    dtype_b = rec.dtype.encode("ascii")
    if len(code_b) != 4 or len(dtype_b) != 4:
        raise ValueError(f"invalid DS_Store code/type: {rec.code!r}/{rec.dtype!r}")

    out = bytearray()
    out += struct.pack(">I", len(name_u16) // 2)
    out += name_u16
    out += code_b
    out += dtype_b

    if rec.dtype in ("long", "shor"):
        out += struct.pack(">I", int(rec.value))
    elif rec.dtype == "bool":
        out += struct.pack(">B", 1 if rec.value else 0)
    elif rec.dtype == "type":
        raw = rec.value.encode("ascii") if isinstance(rec.value, str) else bytes(rec.value)
        if len(raw) != 4:
            raise ValueError(f"DS_Store type value must be 4 bytes, got {raw!r}")
        out += raw
    elif rec.dtype == "blob":
        raw = bytes(rec.value)
        out += struct.pack(">I", len(raw))
        out += raw
    elif rec.dtype == "ustr":
        u16 = str(rec.value).encode("utf-16-be")
        out += struct.pack(">I", len(u16) // 2)
        out += u16
    elif rec.dtype in ("comp", "dutc"):
        out += struct.pack(">Q", int(rec.value))
    else:
        raise ValueError(f"unsupported DS_Store dtype: {rec.dtype!r}")
    return bytes(out)


def build_ds_store(records: list[DSStoreRecord]) -> bytes:
    """Serialize records into a valid macOS .DS_Store (Bud1 + single-page DSDB)."""
    ordered = sorted(records, key=lambda r: r.sort_key())

    # Single leaf B-tree node (page size 4096 bytes = 2^12).
    page_size = 4096
    leaf = bytearray()
    leaf += struct.pack(">II", 0, len(ordered))  # P = 0 (leaf), count
    for rec in ordered:
        leaf += _encode_record(rec)
    if len(leaf) > page_size:
        raise ValueError(f"DS_Store leaf overflow ({len(leaf)} > {page_size} bytes)")
    leaf.extend(b"\x00" * (page_size - len(leaf)))

    # DSDB header block (32 bytes = 2^5 at offset 0x40 in buddy space).
    dsdb = bytearray(struct.pack(">IIIII", 2, 0, len(ordered), 1, page_size))
    dsdb.extend(b"\x00" * (32 - len(dsdb)))

    # Buddy allocator root block (2048 bytes = 2^11 at offset 0x2000 in buddy space).
    # Allocated blocks (matching macOS Finder's exact layout):
    #   block 0: root block at 0x2000, size 2^11 (2048) -> addr = 0x2000 | 11 = 0x200b
    #   block 1: DSDB       at 0x0040, size 2^5  (32)   -> addr = 0x0040 | 5  = 0x0045
    #   block 2: B-tree     at 0x1000, size 2^12 (4096) -> addr = 0x1000 | 12 = 0x100c
    root_off = 0x2000
    root_size = 0x800
    addrs = [0x2000 | 11, 0x0040 | 5, 0x1000 | 12]

    root = bytearray()
    root += struct.pack(">II", len(addrs), 0)
    for addr in addrs:
        root += struct.pack(">I", addr)
    root.extend(b"\x00" * ((256 - len(addrs)) * 4))

    # Table of contents: 1 entry "DSDB" -> block 1.
    root += struct.pack(">I", 1)
    root += struct.pack(">B", 4) + b"DSDB" + struct.pack(">I", 1)

    # 32 free lists covering the exact remaining buddy blocks up to 2^31.
    # Occupied regions: [0x0000..0x0020) header, [0x0040..0x0060) DSDB,
    # [0x1000..0x2000) leaf node, [0x2000..0x2800) root block.
    free_lists: dict[int, list[int]] = {
        5: [0x20, 0x60],
        7: [0x80],
        8: [0x100],
        9: [0x200],
        10: [0x400],
        11: [0x800, 0x2800],
        12: [0x3000],
    }
    for exp in range(14, 31):
        free_lists[exp] = [1 << exp]
    for exp in range(32):
        entries = free_lists.get(exp, [])
        root += struct.pack(">I", len(entries))
        for off in entries:
            root += struct.pack(">I", off)
    if len(root) > root_size:
        raise ValueError(f"DS_Store root block overflow ({len(root)} > {root_size})")
    root.extend(b"\x00" * (root_size - len(root)))

    # Assemble buddy space (0x2800 = 10240 bytes) prefixed by 4-byte magic 0x00000001.
    buddy = bytearray(root_off + root_size)
    buddy[0:20] = struct.pack(">4sIII", b"Bud1", root_off, root_size, root_off)
    buddy[20:24] = struct.pack(">I", 0x100C)
    buddy[0x0040 : 0x0040 + len(dsdb)] = dsdb
    buddy[0x1000 : 0x1000 + len(leaf)] = leaf
    buddy[root_off : root_off + root_size] = root
    return b"\x00\x00\x00\x01" + bytes(buddy)


def parse_ds_store(data: bytes) -> list[DSStoreRecord]:
    """Parse a macOS .DS_Store binary into records (for verification & tests)."""
    if len(data) < 36 or data[:4] != b"\x00\x00\x00\x01" or data[4:8] != b"Bud1":
        raise ValueError("not a valid Bud1 .DS_Store file")
    root_off, _root_sz, root_off2 = struct.unpack_from(">III", data, 8)
    if root_off != root_off2:
        raise ValueError("mismatched Bud1 root offsets")

    buf = data[4:]
    count, _ = struct.unpack_from(">II", buf, root_off)
    addrs = list(struct.unpack_from(f">{count}I", buf, root_off + 8))
    # Address table is stored in chunks of 256 uint32 slots.
    slot_count = ((count + 255) // 256) * 256
    pos = root_off + 8 + slot_count * 4
    n_dir = struct.unpack_from(">I", buf, pos)[0]
    pos += 4
    dirs: dict[str, int] = {}
    for _ in range(n_dir):
        nlen = buf[pos]
        pos += 1
        name = buf[pos : pos + nlen].decode("ascii")
        pos += nlen
        blk_id = struct.unpack_from(">I", buf, pos)[0]
        pos += 4
        dirs[name] = blk_id

    if "DSDB" not in dirs:
        raise ValueError("missing DSDB directory entry")

    def read_block(blk_id: int) -> bytes:
        val = addrs[blk_id]
        off = val & ~0x1F
        size = 1 << (val & 0x1F)
        return buf[off : off + size]

    dsdb = read_block(dirs["DSDB"])
    root_node, _levels, _n_recs, _n_nodes, _page_sz = struct.unpack_from(">IIIII", dsdb, 0)
    records: list[DSStoreRecord] = []

    def walk(node_id: int) -> None:
        nb = read_block(node_id)
        p, cnt = struct.unpack_from(">II", nb, 0)
        off = 8
        for _ in range(cnt):
            if p != 0:
                child = struct.unpack_from(">I", nb, off)[0]
                off += 4
                walk(child)
            flen = struct.unpack_from(">I", nb, off)[0]
            off += 4
            fname = nb[off : off + flen * 2].decode("utf-16-be")
            off += flen * 2
            code = nb[off : off + 4].decode("ascii")
            off += 4
            dtype = nb[off : off + 4].decode("ascii")
            off += 4
            if dtype in ("long", "shor"):
                val: Any = struct.unpack_from(">I", nb, off)[0]
                off += 4
            elif dtype == "bool":
                val = bool(nb[off])
                off += 1
            elif dtype == "type":
                val = nb[off : off + 4].decode("ascii")
                off += 4
            elif dtype == "blob":
                blen = struct.unpack_from(">I", nb, off)[0]
                off += 4
                val = nb[off : off + blen]
                off += blen
            elif dtype == "ustr":
                ulen = struct.unpack_from(">I", nb, off)[0]
                off += 4
                val = nb[off : off + ulen * 2].decode("utf-16-be")
                off += ulen * 2
            elif dtype in ("comp", "dutc"):
                val = struct.unpack_from(">Q", nb, off)[0]
                off += 8
            else:
                raise ValueError(f"unknown DS_Store dtype: {dtype!r}")
            records.append(DSStoreRecord(fname, code, dtype, val))
        if p != 0:
            walk(p)

    walk(root_node)
    return records


def encode_iloc(x: int, y: int) -> bytes:
    """Encode Finder icon position ('Iloc' 16-byte blob)."""
    return struct.pack(">IIHHHH", x, y, 0xFFFF, 0xFFFF, 0xFFFF, 0x0000)


def decode_iloc(blob: bytes) -> tuple[int, int]:
    """Decode Finder icon position ('Iloc' 16-byte blob) into (x, y)."""
    if len(blob) != 16:
        raise ValueError(f"Iloc blob must be 16 bytes, got {len(blob)}")
    x, y = struct.unpack_from(">II", blob, 0)
    return (x, y)


def _mac_timestamp(unix_ts: float) -> int:
    val = int(unix_ts) + MAC_EPOCH_OFFSET
    return max(0, min(0xFFFFFFFF, val))


def _volume_creation_time(volume_path: Path) -> float:
    """Read the volume creation time via macOS getattrlist, falling back to st_birthtime."""
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")

            class AttrList(ctypes.Structure):
                _fields_ = [
                    ("bitmapcount", ctypes.c_uint16),
                    ("reserved", ctypes.c_uint16),
                    ("commonattr", ctypes.c_uint32),
                    ("volattr", ctypes.c_uint32),
                    ("dirattr", ctypes.c_uint32),
                    ("fileattr", ctypes.c_uint32),
                    ("forkattr", ctypes.c_uint32),
                ]

            class Timespec(ctypes.Structure):
                _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

            class VolCreateBuf(ctypes.Structure):
                _fields_ = [("length", ctypes.c_uint32), ("crtime", Timespec)]

            # ATTR_BIT_MAP_COUNT=5, ATTR_VOL_INFO=0x80000000, ATTR_VOL_CREATETIME=0x00000002
            al = AttrList(5, 0, 0, 0x80000000 | 0x00000002, 0, 0, 0)
            buf = VolCreateBuf()
            rc = libc.getattrlist(
                os.fsencode(volume_path),
                ctypes.byref(al),
                ctypes.byref(buf),
                ctypes.sizeof(buf),
                0,
            )
            if rc == 0 and buf.crtime.tv_sec > 0:
                return float(buf.crtime.tv_sec)
        except Exception:
            pass
    st = volume_path.stat()
    return float(getattr(st, "st_birthtime", st.st_mtime))


def build_hfs_alias_v2(
    *,
    volname: str,
    rel_path: str,
    vol_crtime_unix: float,
    target_crtime_unix: float,
    parent_cnid: int,
    target_cnid: int,
    cnid_path: list[int] | None = None,
) -> bytes:
    """Build a macOS Alias v2 record for a file inside an HFS+ DMG volume.

    Contains only volume-relative paths and CNIDs. Excludes the build
    machine's mount point and home directory.
    """
    parts = [p for p in rel_path.strip("/").split("/") if p]
    if not parts:
        raise ValueError("rel_path must name a file inside the volume")
    target_name = parts[-1]
    parent_name = parts[-2] if len(parts) >= 2 else volname

    def pascal_bytes(text: str, max_len: int) -> bytes:
        raw = text.encode("mac_roman", errors="replace")[:max_len]
        return bytes([len(raw)]) + raw + b"\x00" * (max_len - len(raw))

    def pack_tag(tag: int, payload: bytes) -> bytes:
        chunk = struct.pack(">hH", tag, len(payload)) + payload
        if len(payload) % 2 == 1:
            chunk += b"\x00"
        return chunk

    tags = bytearray()
    # Tag 0: parent directory name (MacRoman)
    tags += pack_tag(0, parent_name.encode("mac_roman", errors="replace"))
    # Tag 1: ancestor CNID path (uint32 BE each)
    ancestors = cnid_path if cnid_path is not None else ([parent_cnid] if len(parts) >= 2 else [])
    # Alias v2 can encode only HFS 32-bit catalog IDs. A host file ID
    # (notably on NTFS) can be wider. Use the unknown ID and the relative
    # path instead of truncating an unrelated file's ID into the alias.
    if any(not 0 <= n < 0xFFFFFFFF for n in [parent_cnid, target_cnid, *ancestors]):
        parent_cnid = target_cnid = 0xFFFFFFFF
        ancestors = []
    if ancestors:
        tags += pack_tag(1, struct.pack(f">{len(ancestors)}I", *ancestors))
    # Tag 2: Carbon colon-delimited path (VolName:dir:file)
    carbon_path = ":".join([volname, *parts])
    tags += pack_tag(2, carbon_path.encode("mac_roman", errors="replace"))
    # Tag 14: Unicode target filename
    t_u16 = target_name.encode("utf-16-be")
    tags += pack_tag(14, struct.pack(">H", len(t_u16) // 2) + t_u16)
    # Tag 15: Unicode volume name
    v_u16 = volname.encode("utf-16-be")
    tags += pack_tag(15, struct.pack(">H", len(v_u16) // 2) + v_u16)
    # Tag 18: Volume-relative POSIX path (no leading slash)
    tags += pack_tag(18, "/".join(parts).encode("utf-8"))
    # Tag 19: Canonical Finder mount point (/Volumes/<volname>)
    tags += pack_tag(19, f"/Volumes/{volname}".encode("utf-8"))
    # End marker
    tags += struct.pack(">hH", -1, 0)

    header_len = 150
    total_len = header_len + len(tags)
    header = struct.pack(
        ">4sHHH28sI2sHI64sII4s4shhIH10s",
        b"\x00\x00\x00\x00",  # app info
        total_len,  # record length
        2,  # alias version 2
        0,  # kind: 0 = file
        pascal_bytes(volname, 27),  # volume name (28 bytes)
        _mac_timestamp(vol_crtime_unix),  # volume creation date
        b"H+",  # HFS+ filesystem signature
        5,  # disk type: ejectable / disk image
        parent_cnid,  # parent directory CNID
        pascal_bytes(target_name, 63),  # target filename (64 bytes)
        target_cnid,  # target file CNID
        _mac_timestamp(target_crtime_unix),  # target creation date
        b"\x00\x00\x00\x00",  # file type
        b"\x00\x00\x00\x00",  # file creator
        -1,  # nlvl_from
        -1,  # nlvl_to
        0x00000D02,  # volume attributes
        0,  # volume fs id
        b"\x00" * 10,  # reserved
    )
    assert len(header) == header_len
    return header + bytes(tags)


def alias_for_mounted_file(volume: Path, volname: str, rel_path: str) -> bytes:
    """Create an HFS+ Alias v2 record by inspecting a file on a mounted DMG volume."""
    target = volume / rel_path
    if not target.is_file():
        raise FileNotFoundError(f"DMG background image not found at {target}")
    rel = target.relative_to(volume)
    ancestors: list[int] = []
    cur = target.parent
    while cur != volume and cur != cur.parent:
        ancestors.append(cur.stat().st_ino)
        cur = cur.parent
    parent_cnid = ancestors[0] if ancestors else volume.stat().st_ino
    target_st = target.stat()
    return build_hfs_alias_v2(
        volname=volname,
        rel_path=rel.as_posix(),
        vol_crtime_unix=_volume_creation_time(volume),
        target_crtime_unix=float(getattr(target_st, "st_birthtime", target_st.st_mtime)),
        parent_cnid=parent_cnid,
        target_cnid=target_st.st_ino,
        cnid_path=ancestors,
    )


def make_layout_records(
    *,
    app_name: str = "StarDive.app",
    apps_name: str = "Applications",
    app_pos: tuple[int, int] = APP_POS,
    apps_pos: tuple[int, int] = APPS_POS,
    window_x: int = WINDOW_X,
    window_y: int = WINDOW_Y,
    content_width: int = CONTENT_WIDTH,
    content_height: int = CONTENT_HEIGHT,
    titlebar_height: int = TITLEBAR_HEIGHT,
    icon_size: float = ICON_SIZE,
    text_size: float = TEXT_SIZE,
    grid_spacing: float = GRID_SPACING,
    background_alias: bytes | None = None,
) -> list[DSStoreRecord]:
    """Build the full record set for StarDive.dmg's Finder window."""
    if app_pos[0] >= apps_pos[0]:
        raise ValueError(f"app icon must sit left of Applications: {app_pos} vs {apps_pos}")

    bwsp = {
        "ContainerShowSidebar": False,
        "ShowPathbar": False,
        "ShowSidebar": False,
        "ShowStatusBar": False,
        "ShowTabView": False,
        "ShowToolbar": False,
        "SidebarWidth": 0,
        "WindowBounds": f"{{{{{window_x}, {window_y}}}, {{{content_width}, {content_height + titlebar_height}}}}}",
    }

    icvp: dict[str, Any] = {
        "arrangeBy": "none",
        "backgroundColorBlue": 1.0,
        "backgroundColorGreen": 1.0,
        "backgroundColorRed": 1.0,
        "backgroundType": 2 if background_alias is not None else 0,
        "gridOffsetX": 0.0,
        "gridOffsetY": 0.0,
        "gridSpacing": float(grid_spacing),
        "iconSize": float(icon_size),
        "labelOnBottom": True,
        "showIconPreview": True,
        "showItemInfo": False,
        "textSize": float(text_size),
        "viewOptionsVersion": 1,
    }
    if background_alias is not None:
        icvp["backgroundImageAlias"] = background_alias

    return [
        DSStoreRecord(".", "vSrn", "long", 1),
        DSStoreRecord(".", "vstl", "type", "icnv"),
        DSStoreRecord(".", "bwsp", "blob", plistlib.dumps(bwsp, fmt=plistlib.FMT_BINARY)),
        DSStoreRecord(".", "icvp", "blob", plistlib.dumps(icvp, fmt=plistlib.FMT_BINARY)),
        DSStoreRecord(app_name, "Iloc", "blob", encode_iloc(*app_pos)),
        DSStoreRecord(apps_name, "Iloc", "blob", encode_iloc(*apps_pos)),
    ]


def _hide_path(path: Path) -> None:
    if hasattr(os, "chflags") and hasattr(stat, "UF_HIDDEN"):
        try:
            st = path.stat()
            os.chflags(path, st.st_flags | stat.UF_HIDDEN)
        except OSError:
            pass


def apply_layout(
    volume: Path,
    *,
    volname: str = "StarDive",
    app_name: str = "StarDive.app",
    apps_name: str = "Applications",
    background_rel: str | None = ".background/background.tiff",
) -> Path:
    """Write .DS_Store into a mounted writable DMG volume."""
    if not (volume / app_name).exists():
        raise FileNotFoundError(f"missing {app_name} in {volume}")
    if not (volume / apps_name).is_symlink() and not (volume / apps_name).exists():
        raise FileNotFoundError(f"missing {apps_name} in {volume}")

    bg_alias: bytes | None = None
    if background_rel:
        bg_path = volume / background_rel
        bg_alias = alias_for_mounted_file(volume, volname, background_rel)
        # Mark .background folder and image hidden in Finder in addition to dot-prefix.
        if bg_path.parent != volume:
            _hide_path(bg_path.parent)
        _hide_path(bg_path)

    records = make_layout_records(
        app_name=app_name,
        apps_name=apps_name,
        background_alias=bg_alias,
    )
    ds_path = volume / ".DS_Store"
    ds_path.write_bytes(build_ds_store(records))
    return ds_path


def verify_ds_store(
    path: Path,
    *,
    app_name: str = "StarDive.app",
    apps_name: str = "Applications",
    require_background: bool = True,
) -> dict[str, Any]:
    """Validate that a .DS_Store enforces left-to-right drag layout with no path leaks."""
    ds_path = path / ".DS_Store" if path.is_dir() else path
    raw = ds_path.read_bytes()
    for forbidden in (b"/Users/", b"/home/", b"\\Users\\"):
        if forbidden in raw:
            raise ValueError(f"local workstation path leaked into {ds_path}: {forbidden!r}")

    records = parse_ds_store(raw)
    by_key = {(r.filename, r.code): r for r in records}

    vstl = by_key.get((".", "vstl"))
    if not vstl or vstl.value != "icnv":
        raise ValueError(f"expected Icon View (icnv), got {vstl}")

    bwsp_rec = by_key.get((".", "bwsp"))
    if not bwsp_rec:
        raise ValueError("missing bwsp window bounds record")
    bwsp = plistlib.loads(bwsp_rec.value)
    if bwsp.get("ShowToolbar") or bwsp.get("ShowSidebar"):
        raise ValueError(f"expected clean DMG chrome, got {bwsp}")

    icvp_rec = by_key.get((".", "icvp"))
    if not icvp_rec:
        raise ValueError("missing icvp icon-view options record")
    icvp = plistlib.loads(icvp_rec.value)
    if icvp.get("arrangeBy") != "none":
        raise ValueError(
            f"arrangeBy must be 'none' so Finder keeps left-to-right positions, got {icvp.get('arrangeBy')!r}"
        )
    if require_background:
        if icvp.get("backgroundType") != 2 or not icvp.get("backgroundImageAlias"):
            raise ValueError("expected backgroundType=2 with backgroundImageAlias")

    app_rec = by_key.get((app_name, "Iloc"))
    apps_rec = by_key.get((apps_name, "Iloc"))
    if not app_rec or not apps_rec:
        raise ValueError(f"missing Iloc records for {app_name} and/or {apps_name}")

    app_pos = decode_iloc(app_rec.value)
    apps_pos = decode_iloc(apps_rec.value)
    if app_pos[0] >= apps_pos[0]:
        raise ValueError(f"{app_name} ({app_pos}) must be to the LEFT of {apps_name} ({apps_pos})")

    return {
        "app_pos": app_pos,
        "apps_pos": apps_pos,
        "window_bounds": bwsp.get("WindowBounds"),
        "icon_size": icvp.get("iconSize"),
        "background_type": icvp.get("backgroundType"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply or verify StarDive DMG Finder layout.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_apply = sub.add_parser("apply", help="Write .DS_Store layout into a mounted writable DMG volume")
    p_apply.add_argument("--volume", required=True, type=Path)
    p_apply.add_argument("--volname", default="StarDive")
    p_apply.add_argument("--app", default="StarDive.app")
    p_apply.add_argument("--apps", default="Applications")
    p_apply.add_argument("--background", default=".background/background.tiff")
    p_apply.add_argument("--no-background", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify .DS_Store left-to-right layout")
    p_verify.add_argument("path", type=Path)
    p_verify.add_argument("--app", default="StarDive.app")
    p_verify.add_argument("--apps", default="Applications")
    p_verify.add_argument("--allow-no-background", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "apply":
        bg = None if args.no_background else args.background
        ds = apply_layout(
            args.volume,
            volname=args.volname,
            app_name=args.app,
            apps_name=args.apps,
            background_rel=bg,
        )
        info = verify_ds_store(
            ds,
            app_name=args.app,
            apps_name=args.apps,
            require_background=bg is not None,
        )
        print(
            f"dmg layout ok: {args.app} at {info['app_pos']} -> {args.apps} at {info['apps_pos']} "
            f"(bounds {info['window_bounds']}, bg={info['background_type']})"
        )
        return 0

    info = verify_ds_store(
        args.path,
        app_name=args.app,
        apps_name=args.apps,
        require_background=not args.allow_no_background,
    )
    print(
        f"dmg layout verified: {args.app} at {info['app_pos']} -> {args.apps} at {info['apps_pos']} "
        f"(bounds {info['window_bounds']}, bg={info['background_type']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
