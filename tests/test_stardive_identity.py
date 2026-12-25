"""Guard the product surfaces without breaking the upstream protocol or fixture titles."""

import configparser
import csv
import plistlib
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "app/Resources"
WIN = ROOT / "clients/windows/packaging"
LINUX = ROOT / "clients/linux/packaging"
ID = "com.starixs.StarDive"
STAR_HISTORY_IMAGES = {
    "https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left",
    "https://api.star-history.com/svg?repos=starixs/StarDive&type=date&theme=dark&legend=top-left",
}
EXTERNAL_BADGE_PREFIXES = (
    "https://img.shields.io/",
    "https://contrib.rocks/image?repo=starixs/StarDive",
)
JSDELIVR_ASSET_PREFIX = "https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/"


def read(path):
    return path.read_text(encoding="utf-8")


def test_macos_identity_is_consistent_from_install_through_updates():
    info = plistlib.loads((RES / "StarDive-Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == ID
    assert info["CFBundleName"] == info["CFBundleDisplayName"] == info["CFBundleExecutable"] == "StarDive"
    assert set(info["CFBundleLocalizations"]) == {"en", "zh-Hans"}
    for locale in info["CFBundleLocalizations"]:
        localized = read(RES / f"{locale}.lproj/InfoPlist.strings")
        for key in (k for k in info if k.endswith("UsageDescription")):
            assert f'"{key}"' in localized
        assert "StarDive" in localized and "Freefall" not in localized
    assert f'?? "{ID}"' in read(ROOT / "app/Sources/FreefallClient/KeychainWrite.swift")
    assert f'APP_ID = "{ID}"' in read(ROOT / "src/freefall/cli.py")
    assert "StarDive.app" in read(ROOT / "scripts/build_dmg.sh")
    assert "StarDive.app" in read(ROOT / "app/Sources/FreefallCore/UpdateInstall.swift")
    assert "LICENSES/Freefall-MIT.txt" in read(ROOT / "app/scripts/bundle.sh")


def test_macos_app_is_visible_in_the_dock_and_keeps_its_menu_bar_entry():
    info = plistlib.loads((RES / "StarDive-Info.plist").read_bytes())
    assert info["CFBundlePackageType"] == "APPL"
    assert info["CFBundleIconFile"] == "AppIcon"
    assert info.get("LSUIElement", False) is False
    assert info.get("LSBackgroundOnly", False) is False

    # A runtime override can hide the Dock icon even with a regular app bundle.
    main = read(ROOT / "app/Sources/FreefallApp/main.swift")
    assert "app.setActivationPolicy(.regular)" in main
    assert "NSStatusBar.system.statusItem(" in main
    assert "func applicationShouldHandleReopen(" in main


def test_no_upstream_brand_in_user_facing_mac_views():
    for directory in ("FreefallApp", "FreefallClient/UI", "stardive-client"):
        for source in (ROOT / "app/Sources" / directory).glob("*.swift"):
            for number, text in enumerate(read(source).splitlines(), start=1):
                if text.strip().startswith("//"):
                    continue
                assert not re.search(r"\bFreefall\b|ai\.freefall\.app", text), (source.name, number)


def test_mac_and_windows_icons_are_multiresolution():
    icns = (RES / "AppIcon.icns").read_bytes()
    assert icns[:4] == b"icns" and int.from_bytes(icns[4:8], "big") == len(icns)
    assert b"ic10" in icns and b"ic07" in icns
    ico = (WIN / "StarDive.ico").read_bytes()
    assert struct.unpack_from("<HHH", ico) == (0, 1, 7)
    for i, px in enumerate([16, 24, 32, 48, 64, 128, 256]):
        w, h, _, _, planes, depth, length, offset = struct.unpack_from("<BBBBHHII", ico, 6 + i * 16)
        assert (w or 256) == (h or 256) == px and planes == 1 and depth == 32
        image = ico[offset : offset + length]
        assert len(image) == length and image.startswith(b"\x89PNG\r\n\x1a\n")
        assert struct.unpack_from(">II", image, 16) == (px, px)


@pytest.mark.parametrize(("role", "height"), [("Banner", 58), ("Dialog", 312)])
def test_wix_graphics_match_the_dialog_slots(role, height):
    ns = "{http://wixtoolset.org/schemas/v4/wxs}"
    pkg = ET.parse(WIN / "StarDive.wxs").find(f"{ns}Package")
    var = pkg.find(f"{ns}WixVariable[@Id='WixUI{role}Bmp']")
    assert var.get("Value") == f"$(var.ArtDir)\\StarDive{role}.bmp"
    image = (WIN / f"StarDive{role}.bmp").read_bytes()
    assert image[:2] == b"BM"
    assert struct.unpack_from("<IIHHI", image, 18) == (493, height, 1, 24, 0)
    assert '-d "ArtDir=$Here"' in read(WIN / "build-msi.ps1")


def test_linux_desktop_icon_and_portal_registration_have_one_identity():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(read(LINUX / "stardive.desktop"))
    entry = parser["Desktop Entry"]
    assert entry["Name"] == "StarDive" and entry["Exec"] == entry["Icon"] == "stardive"
    assert entry.getboolean("Terminal")
    assert ET.parse(LINUX / "stardive.svg").getroot().find("{http://www.w3.org/2000/svg}title").text == "StarDive"
    assert f"{ID}.desktop" in read(LINUX / "build-appimage.sh")
    assert f'DEFAULT_APP_ID: &str = "{ID}"' in read(ROOT / "clients/linux/src/monitor.rs")


def test_current_readmes_use_the_new_previews_and_keep_source_attribution():
    for name in ("README.md", "README.en.md", "DOUBAO.zh-CN.md"):
        page = read(ROOT / name)
        for image in re.findall(r'(?:src|srcset)="([^"]+)"', page):
            if image in STAR_HISTORY_IMAGES or image.startswith(EXTERNAL_BADGE_PREFIXES):
                assert name in ("README.md", "README.en.md"), (name, image)
                continue
            local_image = image
            if name in ("README.md", "README.en.md"):
                local_image = image.removeprefix(JSDELIVR_ASSET_PREFIX)
            assert (ROOT / local_image).is_file(), image
            assert "freefall-" not in local_image.lower()
    for name in ("README.md", "README.en.md"):
        page = read(ROOT / name)
        for image in STAR_HISTORY_IMAGES:
            assert image in page, (name, image)
    assert "Freefall" in read(ROOT / "LICENSES/Freefall-MIT.txt") or "Copyright" in read(
        ROOT / "LICENSES/Freefall-MIT.txt"
    )
    assert "LICENSES/Freefall-MIT.txt" in read(ROOT / "NOTICE.md")


def test_catalog_preserves_every_original_reference():
    with (ROOT / "docs/design/base-elements.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len({row["编号"] for row in rows}) == len(rows) == 5164
    assert len({row["源文件"] for row in rows}) == 153
    assert len({row["区域"] for row in rows}) == 33
    assert all(row["替换方案"] and row["参考项"] for row in rows)


def test_no_local_workstation_paths_are_embedded_in_desktop_art():
    orbit = RES / "StarDive/Orbit.png"
    for asset in [orbit, RES / "AppIcon.icns", WIN / "StarDive.ico", *WIN.glob("*.bmp"), *ROOT.glob("assets/*.png")]:
        data = asset.read_bytes()
        assert b"/Users/" not in data and b"/home/" not in data and b"\\Users\\" not in data, asset.name
    # A stamp can contain a workstation path even when it isn't drawn.
    data = orbit.read_bytes()
    offset = 8
    while offset < len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        if kind in (b"tEXt", b"zTXt", b"iTXt"):
            assert data[offset + 8 : offset + 13] != b"File\x00"
        offset += size + 12
    assert offset == len(data)
    assert "scene.render.use_stamp_filename = False" in read(ROOT / "scripts/design/seed_sculpture.py")
