"""Opt-in local-only desktop exercise. Run with the staged embedded Python."""

import asyncio
import ctypes as c
import io
import os
import re
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes as w

from PIL import Image
from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native import identity, screens, u, k

here = Path(__file__).resolve().parent


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


def idle():
    sample = LastInput(c.sizeof(LastInput), 0)
    return u.GetLastInputInfo(c.byref(sample)) and ((k.GetTickCount() - sample.tick) & 0xFFFFFFFF) >= 5000


stage = Path(sys.executable).parents[2]
binary = stage / "bin/stardive-windows.exe"


def locate(frame, side, success=False, *, private=False):
    with Image.open(io.BytesIO(frame.jpeg)) as img:
        img = img.convert("RGB")
        rgb = (36, 202, 77) if success else [(237, 64, 48), (32, 96, 237)][side]
        coords = [
            (x, y)
            for y in range(5, img.height, 10)
            for x in range(5, img.width, 10)
            if not success or private or (x < img.width // 2) == (side == 0)
            if max(abs(a - b) for a, b in zip(img.getpixel((x, y)), rgb)) < 18
        ]
        if len(coords) < 15:
            return
        return tuple(round(sum(col) / len(col)) for col in zip(*coords))


async def exercise(home, case):
    from freefall.config import Config
    from freefall.server import Hub, take_owner_token
    from freefall.providers import VENDORS
    from types import ModuleType

    screen = screens()[0]
    x, y, r, b = screen["bounds"]
    assert x == y == 0 and r >= 900 and b >= 480
    private = case == "private"
    stop = case == "stop"
    instruction = "在左侧红框输入 ALPHA7" + ("" if private else "，再在右侧蓝框输入 BETA9") + "，复查结果。"
    checks = []
    processes = []
    targets = {}
    token = secrets.token_hex(32)
    os.environ["FREEFALL_OWNER_TOKEN"] = token
    cfg = Config(provider="local:patches", decider="fake", stt="off", data_dir=home, log_sessions=False)
    hub = Hub(cfg, owner_token=take_owner_token())

    async def vision(self, messages, *, images=(), **kwargs):
        session = next(s for s in hub.sessions if s.owner)
        frame = session.ring.newest()
        assert frame and images
        print(case, "WGC", frame.width, frame.height, "seq", frame.seq, flush=True)
        if stop:
            yield "wait 2000\n"
            await asyncio.sleep(2)
            yield 'done "should not finish"\n'
            return
        # A private frame must contain no pixels from the blue window.
        if private:
            assert not locate(frame, 1)
        # A deterministic, offline substitute for visual planning. Parse the
        # actual user message and use the same normalized grid as DeepSeek.
        prompt = next(m.content for m in reversed(messages) if instruction in m.content)
        values = re.findall(r"输入 ([A-Z0-9]+)", prompt[prompt.index(instruction) :][: len(instruction)])
        print("instruction matched", len(values), "fields", flush=True)
        assert values == (["ALPHA7"] if private else ["ALPHA7", "BETA9"])
        for side in range(1 if private else 2):
            point = locate(frame, side)
            assert point, "no patch"
            px, py = point
            region = frame.meta.get("region") or (0, 0, r, b)
            physical = w.POINT(
                int(region[0] + px * region[2] / frame.width), int(region[1] + py * region[3] / frame.height)
            )
            pid = w.DWORD()
            u.GetWindowThreadProcessId(w.HWND(u.WindowFromPoint(physical)), c.byref(pid))
            assert pid.value == processes[side].pid, "obscured"
            print("located", side, point, flush=True)
            started = time.monotonic()
            nx, ny = round(1000 * px / frame.width), round(1000 * py / frame.height)
            yield f'click {nx} {ny}\ntype "{values[side]}"\n'
            for _ in range(45):
                await asyncio.sleep(0.06)
                later = session.ring.newest()
                if later.seq > frame.seq and locate(later, side, True, private=private):
                    print(
                        "verified",
                        side,
                        "next frame",
                        later.seq,
                        "ms",
                        round(1000 * (time.monotonic() - started)),
                        flush=True,
                    )
                    checks.append(side)
                    frame = later
                    break
            else:
                raise AssertionError("no confirmed change")
        assert all(locate(frame, i, True, private=private) for i in checks)
        yield 'done "local verification"\n'

    class PatchDetector:
        coordinate_space = "norm1000"
        name = "local:patches"
        supports_images = True
        supports_audio_in = False
        stream = vision

    module = ModuleType("freefall.providers.patches")
    module.create = lambda model, config: PatchDetector()
    sys.modules[module.__name__] = module
    VENDORS["local"] = "patches"
    child = None
    try:
        async with serve(hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None]) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/session"
            for i in range(2):
                exe = fixture_dir / f"VisionSample{i}.exe"
                p = subprocess.Popen(
                    [
                        exe,
                        "-I",
                        "-B",
                        "-u",
                        here / "fixture.py",
                        str(i),
                        str(i * r // 2),
                        "0",
                        str(r // 2 if not i else r - r // 2),
                        str(b),
                    ],
                    stdout=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                processes.append(p)
                assert p.stdout.readline().strip() == b"ready"
                name, key = identity(p.pid)
                assert name == exe.stem
                targets[name] = key
            await asyncio.sleep(0.35)
            env = dict(
                os.environ,
                FREEFALL_OWNER_TOKEN=token,
                FREEFALL_OWNER_BRAIN=url,
                STARDIVE_DESKTOP_UI="1",
                STARDIVE_BACKGROUND_LIMIT=",".join(v.replace(",", ":") for v in targets.values()),
                STARDIVE_DISPLAY=screen["key"],
                STARDIVE_RESULT="1",
            )
            args = ["--desktop-background", "--mode", "drive"]
            if private:
                args = ["--private", "VisionSample0", "--mode", "background"]
                env["STARDIVE_BOUND_INSTANCE"] = targets["VisionSample0"]
            assert all(p.poll() is None for p in processes)
            assert idle(), "desktop in use"
            child = await asyncio.create_subprocess_exec(
                binary,
                *args,
                "--brain",
                url,
                "--seconds",
                "9",
                "--yes",
                "--text",
                instruction,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            if stop:
                for _ in range(60):
                    if any(s.ring.newest() for s in hub.sessions):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise RuntimeError("no active capture")
                child.stdin.close()
            deadline = time.monotonic() + 12
            while child.returncode is None:
                if not idle() or time.monotonic() > deadline:
                    child.stdin.close()
                    raise RuntimeError("desktop in use or timed out")
                await asyncio.sleep(0.06)
            result = (await child.stdout.read()).decode(errors="replace")
            from bridge import terminal

            status = terminal(result, child.returncode)
            print("code", child.returncode, "terminal", status, "accepted", result.count("SD accepted"))
            assert "SD verified" in result and child.returncode == 0
            if stop:
                assert status == "pipe"
            else:
                assert checks == ([0] if private else [0, 1]) and status == "done" and "SD refused" not in result
    finally:
        if child and child.returncode is None:
            child.kill()
            await child.wait()
        results = []
        for i, p in enumerate(processes):
            if p.poll() is None:
                p.kill()
            evidence = p.communicate()[0].decode().splitlines()
            print("fixture", i, evidence, flush=True)
            results.append(evidence)
    assert results == (
        [[], []] if stop else [["click True", "typed ALPHA7"], [] if private else ["click True", "typed BETA9"]]
    )


if __name__ == "__main__":
    if not __debug__ or os.getenv("STARDIVE_TEST_BACKGROUND") != "1":
        raise SystemExit("Requires explicit authorization for local background samples")
    if sys.argv[1:] not in (["full"], ["private"], ["stop"]):
        raise SystemExit("Expected full, private or stop")
    deadline = time.monotonic() + 35
    while not idle():
        if time.monotonic() >= deadline:
            raise SystemExit("desktop in use")
        time.sleep(0.25)
    print("displays", len(screens()), "dpi", u.GetDpiForSystem(), flush=True)
    fixture_dir = Path(os.environ.get("STARDIVE_FIXTURE_DIR", Path(sys.executable).parent))
    import filecmp

    for i in range(2):
        assert filecmp.cmp(sys.executable, fixture_dir / f"VisionSample{i}.exe", shallow=False)
    for key in list(os.environ):
        if key.startswith(("STARDIVE_", "FREEFALL_", "RAIXIS_", "SEEDDIVE_")) or key.endswith(
            ("_BASE_URL", "_API_KEY")
        ):
            del os.environ[key]
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(HOME=home, USERPROFILE=home)
        asyncio.run(exercise(home, sys.argv[1]))
