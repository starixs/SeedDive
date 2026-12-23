"""Check the staged Mac runtime with synthetic wheel entries, without signing."""

import csv
import subprocess
import sys
from importlib.machinery import EXTENSION_SUFFIXES

import pytest

from scripts import dmg_brain


def staged_runtime(py, version="13.0.0"):
    (py / "bin").mkdir()
    site = py / "lib" / f"python{dmg_brain.PY_MINOR}" / "site-packages"
    pil = site / "PIL"
    pil.mkdir(parents=True)
    record = site / f"pillow-{version}.dist-info" / "RECORD"
    record.parent.mkdir()
    files = (
        "PIL/ImageMath.py",
        "PIL/_imagingmath.pyi",
        "PIL/_imagingmath.cpython-313-darwin.so",
        "PIL/_imagingmath.so",
        "PIL/_imagingmath.cp313-win_amd64.pyd",
        "PIL/_imagingmath.pyd",
        "PIL/_imaging.cpython-313-darwin.so",
        "PIL/ImageChops.py",
        "PIL/Image.py",
    )
    with record.open("w", encoding="utf-8", newline="") as stream:
        rows = csv.writer(stream)
        for name in files:
            (site / name).touch()
            rows.writerow([name, "sha256=fixture", "0"])
        rows.writerow(["PIL/keep,comma.txt", "", ""])
        rows.writerow([record.relative_to(site).as_posix(), "", ""])
    return pil, record


def test_prune_excludes_imagemath_and_only_its_record_rows(tmp_path):
    pil, record = staged_runtime(tmp_path)
    dmg_brain.prune(tmp_path)
    assert {p.name for p in pil.iterdir()} == {"Image.py", "ImageChops.py", "_imaging.cpython-313-darwin.so"}
    with record.open(encoding="utf-8", newline="") as stream:
        assert list(csv.reader(stream)) == [
            ["PIL/_imaging.cpython-313-darwin.so", "sha256=fixture", "0"],
            ["PIL/ImageChops.py", "sha256=fixture", "0"],
            ["PIL/Image.py", "sha256=fixture", "0"],
            ["PIL/keep,comma.txt", "", ""],
            ["pillow-13.0.0.dist-info/RECORD", "", ""],
        ]


def test_new_pillow_pin_restores_unmodified_wheel(tmp_path):
    pil, record = staged_runtime(tmp_path, "13.1.0")
    before = record.read_bytes()
    dmg_brain.prune(tmp_path)
    assert record.read_bytes() == before
    assert (pil / "ImageMath.py").is_file()
    assert (pil / "_imagingmath.cpython-313-darwin.so").is_file()
    assert (pil / "_imagingmath.cp313-win_amd64.pyd").is_file()


@pytest.mark.parametrize("leftover", ["", "_imagingmath" + EXTENSION_SUFFIXES[0], "ImageMath.py"])
def test_isolated_smoke_checks_module_absence_and_real_jpeg(tmp_path, leftover):
    # Use the real codecs. Resolve optional modules against the test directory
    # only, so this works on non-Mac CI without installing a macOS wheel.
    if leftover:
        (tmp_path / leftover).touch()
    setup = """
import sys
from PIL import Image, JpegImagePlugin
import PIL
PIL.__version__ = "13.0.0"
PIL.__path__ = [sys.argv[1]]
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", setup + dmg_brain.PILLOW_SMOKE, str(tmp_path)],
        text=True,
        capture_output=True,
    )
    if leftover:
        assert result.returncode != 0
        assert "ImageMath" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
