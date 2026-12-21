"""One isolated FreefallApp --shot run for ui-shots.sh check."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess as sp
import sys
import tempfile
import time

APP = Path(__file__).resolve().parents[1]
ROOT = APP.parent
BINARY = APP / ".build/debug/FreefallApp"
QUIET = dict(stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def git(*args):
    return sp.check_output(["git", *args], cwd=ROOT, stderr=sp.DEVNULL, text=True, timeout=10).strip()


class CheckError(Exception):
    """Only fixed, non-sensitive messages may be included in the report."""


@contextmanager
def ready_window(scene, theme, home):
    frame = home / "window-id"
    env = dict(
        os.environ,
        HOME=str(home),
        CFFIXED_USER_HOME=str(home),
        FREEFALL_KEYCHAIN_SERVICE="com.starixs.StarDive.preview",
    )
    cmd = [BINARY, "--shot", scene, "--theme", theme, "--frame-file", frame]
    proc = sp.Popen(cmd, env=env, **QUIET)
    try:
        deadline = time.monotonic() + 10
        while not frame.exists():
            if proc.poll() is not None:
                raise CheckError("app_exited")
            if time.monotonic() >= deadline:
                raise CheckError("readiness_timeout")
            time.sleep(0.05)

        # Shots.swift publishes the ID by atomic rename in this run's private home.
        raw = frame.read_bytes()
        if not re.fullmatch(rb"[1-9][0-9]{0,9}", raw) or int(raw) > 0xFFFFFFFF:
            raise CheckError("invalid_window_id")
        if proc.poll() is not None:
            raise CheckError("app_exited")
        yield raw.decode()
        if proc.poll() is not None:
            raise CheckError("app_exited_during_capture")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def main(args):
    scratch = ROOT / ".scratch"
    scratch.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="ui-check-", dir=scratch))
    scene = args[0] if args else "island"
    theme = args[1] if len(args) > 1 else "light"
    if scene not in ("island", "popover", "settings", "privacy", "history"):
        scene = None
    if theme not in ("light", "dark"):
        theme = None
    report = dict(
        result="failed",
        started_at=datetime.now(timezone.utc).isoformat(),
        macos=platform.mac_ver()[0],
        revision=None,
        dirty=None,
        scene=scene,
        theme=theme,
        screenshot=None,
        width=None,
        height=None,
        rerun=f"app/scripts/ui-shots.sh check {scene or 'island'} {theme or 'light'}",
    )
    stage = "source"
    try:
        report.update(revision=git("rev-parse", "HEAD"), dirty=bool(git("status", "--porcelain")))
        stage = "arguments"
        if not scene or not theme or len(args) > 2:
            raise CheckError("invalid_arguments")
        stage = "pillow"
        from PIL import Image

        stage = "build"
        sp.run(["swift", "build", "--product", "FreefallApp"], cwd=APP, timeout=300, check=True, stdout=sp.DEVNULL)
        report["binary_sha256"] = hashlib.sha256(BINARY.read_bytes()).hexdigest()
        stage = "window"
        with tempfile.TemporaryDirectory(dir=out) as tmp:
            png = Path(tmp) / "window.png"
            with ready_window(scene, theme, Path(tmp)) as window_id:
                stage = "capture"
                sp.run(["/usr/sbin/screencapture", "-x", "-o", "-l", window_id, png], timeout=3, check=True, **QUIET)
            stage = "png"
            with Image.open(png, formats=["PNG"]) as image:
                image.verify()
            with Image.open(png) as image:
                rgba = image.convert("RGBA")
                if not rgba.getbbox() or all(lo == hi for lo, hi in rgba.convert("RGBa").getextrema()):
                    raise CheckError("blank_png")
                png.rename(out / png.name)
                report.update(screenshot=png.name, width=image.width, height=image.height)
        report.update(result="ok", failure_stage=None)
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) if isinstance(exc, CheckError) else type(exc).__name__
        report.update(failure_stage=stage, error=error)
        if isinstance(exc, sp.CalledProcessError):
            report["exit_code"] = exc.returncode
    path = out / "report.json"
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(path.relative_to(ROOT))
    if report["result"] != "ok":
        print(f"UI check failed at {stage}: {report['error']}", file=sys.stderr)
    return int(report["result"] != "ok")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main(sys.argv[1:]))
