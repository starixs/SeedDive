"""Offline regression tests for the StarDive macOS DMG left-to-right Finder layout."""

from __future__ import annotations

import importlib.util
import plistlib
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_dmg_layout():
    spec = importlib.util.spec_from_file_location("dmg_layout", ROOT / "scripts" / "dmg_layout.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_ds_store_roundtrip_places_app_left_of_applications():
    mod = _load_dmg_layout()
    alias = mod.build_hfs_alias_v2(
        volname="StarDive",
        rel_path=".background/background.tiff",
        vol_crtime_unix=1_700_000_000,
        target_crtime_unix=1_700_000_005,
        parent_cnid=42,
        target_cnid=99,
    )
    records = mod.make_layout_records(background_alias=alias)
    blob = mod.build_ds_store(records)

    parsed = mod.parse_ds_store(blob)
    by_key = {(r.filename, r.code): r for r in parsed}

    assert by_key[(".", "vSrn")].value == 1
    assert by_key[(".", "vstl")].value == "icnv"

    bwsp = plistlib.loads(by_key[(".", "bwsp")].value)
    assert bwsp["ShowToolbar"] is False
    assert bwsp["ShowSidebar"] is False
    assert bwsp["ShowStatusBar"] is False
    assert bwsp["ShowPathbar"] is False
    assert bwsp["WindowBounds"] == "{{200, 200}, {600, 380}}"

    icvp = plistlib.loads(by_key[(".", "icvp")].value)
    assert icvp["arrangeBy"] == "none"
    assert icvp["backgroundType"] == 2
    assert icvp["backgroundImageAlias"] == alias
    assert icvp["iconSize"] == mod.ICON_SIZE

    app_pos = mod.decode_iloc(by_key[("StarDive.app", "Iloc")].value)
    apps_pos = mod.decode_iloc(by_key[("Applications", "Iloc")].value)
    assert app_pos == mod.APP_POS
    assert apps_pos == mod.APPS_POS
    assert app_pos[0] < apps_pos[0]
    assert app_pos[1] == apps_pos[1]


def test_reversed_icon_positions_are_rejected():
    mod = _load_dmg_layout()
    with pytest.raises(ValueError, match="left of Applications"):
        mod.make_layout_records(app_pos=(430, 140), apps_pos=(162, 140))


def test_hfs_alias_v2_embeds_only_volume_relative_metadata():
    mod = _load_dmg_layout()
    alias = mod.build_hfs_alias_v2(
        volname="StarDive",
        rel_path=".background/background.tiff",
        vol_crtime_unix=1_700_000_000,
        target_crtime_unix=1_700_000_010,
        parent_cnid=17,
        target_cnid=23,
    )
    rec_size, version, kind = struct.unpack_from(">HHH", alias, 4)
    assert rec_size == len(alias)
    assert version == 2
    assert kind == 0
    assert alias[42:44] == b"H+"
    assert struct.unpack_from(">I", alias, 46)[0] == 17
    assert struct.unpack_from(">I", alias, 114)[0] == 23
    assert b"StarDive:.background:background.tiff" in alias
    assert b".background/background.tiff" in alias
    assert b"/Volumes/StarDive" in alias
    assert alias[-4:] == struct.pack(">hH", -1, 0)
    assert b"/Users/" not in alias and b"/home/" not in alias


def test_wide_host_file_ids_use_relative_alias_without_truncation():
    mod = _load_dmg_layout()
    alias = mod.build_hfs_alias_v2(
        volname="StarDive",
        rel_path=".background/background.tiff",
        vol_crtime_unix=1_700_000_000,
        target_crtime_unix=1_700_000_010,
        parent_cnid=(1 << 64) + 17,
        target_cnid=(1 << 80) + 23,
        cnid_path=[(1 << 64) + 17],
    )
    assert struct.unpack_from(">I", alias, 46)[0] == 0xFFFFFFFF
    assert struct.unpack_from(">I", alias, 114)[0] == 0xFFFFFFFF
    assert b".background/background.tiff" in alias


def test_apply_and_verify_cli_offline_without_leaking_host_paths(tmp_path):
    vol = tmp_path / "Users" / "someone" / "dmgmnt"
    (vol / "StarDive.app").mkdir(parents=True)
    (vol / ".background").mkdir(parents=True)
    (vol / ".background" / "background.tiff").write_bytes(b"II*\x00fake-tiff")
    (vol / "Applications").mkdir()

    res_apply = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "dmg_layout.py"),
            "apply",
            "--volume",
            str(vol),
            "--volname",
            "StarDive",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "StarDive.app at (162, 140) -> Applications at (430, 140)" in res_apply.stdout

    raw = (vol / ".DS_Store").read_bytes()
    assert b"/Users/" not in raw and b"someone" not in raw

    res_verify = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dmg_layout.py"), "verify", str(vol)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "dmg layout verified:" in res_verify.stdout


def test_verify_rejects_reversed_ds_store(tmp_path):
    mod = _load_dmg_layout()
    records = [
        mod.DSStoreRecord(".", "vSrn", "long", 1),
        mod.DSStoreRecord(".", "vstl", "type", "icnv"),
        mod.DSStoreRecord(
            ".", "bwsp", "blob", plistlib.dumps({"ShowToolbar": False, "ShowSidebar": False}, fmt=plistlib.FMT_BINARY)
        ),
        mod.DSStoreRecord(
            ".", "icvp", "blob", plistlib.dumps({"arrangeBy": "none", "backgroundType": 0}, fmt=plistlib.FMT_BINARY)
        ),
        mod.DSStoreRecord("StarDive.app", "Iloc", "blob", mod.encode_iloc(430, 140)),
        mod.DSStoreRecord("Applications", "Iloc", "blob", mod.encode_iloc(162, 140)),
    ]
    ds = tmp_path / ".DS_Store"
    ds.write_bytes(mod.build_ds_store(records))
    with pytest.raises(ValueError, match="must be to the LEFT"):
        mod.verify_ds_store(ds, require_background=False)


def test_background_artwork_geometry_matches_ds_store_positions():
    mod = _load_dmg_layout()
    swift_src = (ROOT / "scripts" / "make_dmg_background.swift").read_text(encoding="utf-8")

    def extract_num(name: str) -> int:
        m = re.search(rf"let\s+{name}(?:\s*:\s*CGFloat)?\s*=\s*(\d+)", swift_src)
        assert m, f"missing {name} in make_dmg_background.swift"
        return int(m.group(1))

    assert extract_num("widthPt") == mod.CONTENT_WIDTH
    assert extract_num("appCenterX") == mod.APP_POS[0]
    assert extract_num("appsCenterX") == mod.APPS_POS[0]
    assert extract_num("iconCenterY") == mod.APP_POS[1] == mod.APPS_POS[1]
    assert extract_num("appCenterX") < extract_num("appsCenterX")


def test_dmg_build_and_check_scripts_wire_layout_and_background():
    build_sh = (ROOT / "scripts" / "build_dmg.sh").read_text(encoding="utf-8")
    assert "make_dmg_background.swift" in build_sh
    assert "dmg_layout.py" in build_sh
    assert "-fs HFS+" in build_sh
    assert "-format UDRW" in build_sh
    assert "hdiutil convert" in build_sh

    check_sh = (ROOT / "scripts" / "check_dmg.sh").read_text(encoding="utf-8")
    assert "dmg_layout.py" in check_sh
    assert ".background/background.tiff" in check_sh


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swift"), reason="needs macOS swift")
def test_make_dmg_background_produces_clean_hidpi_tiff(tmp_path):
    out = tmp_path / "background.tiff"
    modcache = tmp_path / "modcache"
    modcache.mkdir()
    subprocess.run(
        [
            "swift",
            "-module-cache-path",
            str(modcache),
            str(ROOT / "scripts" / "make_dmg_background.swift"),
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = out.read_bytes()
    assert data[:4] in (b"II*\x00", b"MM\x00*")
    assert len(data) > 10_000
    assert b"/Users/" not in data and b"/home/" not in data and b"\\Users\\" not in data
