"""Verify the real client and embedded brain handshake only. No task or screen data."""

from pathlib import Path
import os
import secrets
import socket
import subprocess
import time

base = Path(__file__).resolve().parent.parent
root = base / "clients/windows/packaging/out/stage"
profile = base / "clients/windows/packaging/out/probe-profile"
profile.mkdir(exist_ok=True)
env = {
    k: v
    for k, v in os.environ.items()
    if not k.upper().startswith(("STARDIVE_", "FREEFALL_")) and not k.upper().endswith(("_API_KEY", "_BASE_URL"))
}
for spec, key, vendor in [
    ("ark:coze-2-2-turbo-261215", "ARK_API_KEY", "Volcengine Ark"),
    ("openrouter:anthropic/claude-haiku-5.5", "OPENROUTER_API_KEY", "OpenRouter"),
]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"ws://127.0.0.1:{port}/v1/session"
    env.update(
        FREEFALL_OWNER_TOKEN=secrets.token_hex(32),
        FREEFALL_OWNER_BRAIN=url,
        STARDIVE_DESKTOP_UI="1",
        USERPROFILE=str(profile),
    )
    with subprocess.Popen(
        [
            root / "brain/python/python.exe",
            "-I",
            "-B",
            "-X",
            "utf8",
            "-u",
            "-m",
            "freefall.cli",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--only-named-hosted",
            "--config",
            "desktop.toml",
            "--stt",
            "off",
            "--provider",
            spec,
        ],
        cwd=root,
        env=dict(env, FREEFALL_EXIT_WITH_APP="1", **{key: "invalid-handshake-only"}),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as p:
        try:
            for _ in range(250):
                if p.poll() is not None:
                    raise RuntimeError(p.stdout.read().decode("utf8", "replace"))
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("startup")
            result = subprocess.run(
                [root / "bin/stardive-windows.exe", "--brain", url],
                cwd=root,
                env=env,
                capture_output=True,
                timeout=13,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out = result.stdout.decode("utf8", "replace")
            print(out, result.stderr.decode("utf8", "replace"))
            assert result.returncode == 0 and "brain verified:" in out
            assert any(line.startswith("hosted services") and vendor in line for line in out.splitlines())
        finally:
            p.stdin.close()
            try:
                p.wait(4)
            except subprocess.TimeoutExpired:
                p.kill()
                raise
