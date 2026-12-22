#!/usr/bin/env python3
"""Sync and run the independent Skydive orthogonal benchmark on the remote
Windows test host (configured in ~/.config/seeddive/winlab.toml or
~/.config/seeddive/winlab-tailscale.toml).

Never embeds host IPs or API keys in repository files: copies the local 0600
env file over SCP into the remote user's temp config only for the run, executes
inside interactive Session 1 via `win_lab.py`, pulls JSON/video/UIA artifacts
back to `runs/skydive-win-<ts>/`, and cleans up remote key files on exit.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class _HostCfg:
    address: str
    user: str = "administrator"
    ssh_key: str = "~/.ssh/id_ed25519"
    remote_repo: str = "D:/sd"
    remote_lab: str = "D:/winlab"
    bind_interface: str = ""

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.address}"

    @property
    def resolved_key(self) -> str:
        return str(Path(self.ssh_key).expanduser())


def _load_host_cfg(path: Path) -> _HostCfg | None:
    if not path.is_file():
        return None
    raw = dict(tomllib.loads(path.read_text(encoding="utf-8")).get("host", {}))
    addr = str(raw.get("address", "")).strip()
    if not addr:
        return None
    return _HostCfg(
        address=addr,
        user=str(raw.get("user", "administrator")),
        ssh_key=str(raw.get("ssh_key", "~/.ssh/id_ed25519")),
        remote_repo=str(raw.get("remote_repo", "D:/sd")),
        remote_lab=str(raw.get("remote_lab", "D:/winlab")),
        bind_interface=str(raw.get("bind_interface", "")),
    )


def _ssh_base(cfg) -> list[str]:
    cmd = [
        "ssh",
        "-i",
        cfg.resolved_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=6",
    ]
    if cfg.bind_interface:
        cmd += ["-o", f"BindInterface={cfg.bind_interface}"]
    return cmd


def _scp_base(cfg) -> list[str]:
    cmd = [
        "scp",
        "-i",
        cfg.resolved_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=6",
    ]
    if cfg.bind_interface:
        cmd += ["-o", f"BindInterface={cfg.bind_interface}"]
    return cmd


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Skydive orthogonal eval on remote Windows test host")
    ap.add_argument("--config", default="~/.config/seeddive/winlab-tailscale.toml", help="winlab toml path")
    ap.add_argument("--fallback-config", default="~/.config/seeddive/winlab.toml", help="fallback LAN toml")
    ap.add_argument("--env-file", default="~/.config/seeddive/skydive_eval.env")
    ap.add_argument("--models", default="all")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--check-only", action="store_true", help="Only verify SSH + Session 1 reachability")
    args = ap.parse_args()

    cfg = None
    connected_cfg_path: Path | None = None
    for cand in (args.config, args.fallback_config):
        p = Path(cand).expanduser()
        c = _load_host_cfg(p)
        if c is None:
            continue
        probe = subprocess.run(_ssh_base(c) + [c.ssh_target, "hostname"], capture_output=True, text=True)
        if probe.returncode == 0:
            cfg = c
            connected_cfg_path = p
            print(f"Connected to remote Windows test host ({p.name}): {probe.stdout.strip()}")
            break
        print(f"Host from {p.name} unreachable: {probe.stderr.strip()}")

    if cfg is None:
        print("ERROR: Remote Windows test host is unreachable (check Tailscale or office LAN).")
        return 2

    if args.check_only:
        return 0

    env_path = Path(args.env_file).expanduser()
    if not env_path.is_file():
        print(f"ERROR: Missing local env file: {env_path}")
        return 1

    # 1. Sync repo via win_lab.py
    py = sys.executable
    assert connected_cfg_path is not None
    subprocess.run([py, str(ROOT / "scripts" / "win_lab.py"), "--config", str(connected_cfg_path), "sync"], check=True)

    # 2. Push temp env file + cached real Mandarin WAV clips so Windows uses identical waveforms
    remote_env = f"{cfg.remote_lab}/skydive_eval_tmp.env"
    remote_out = f"{cfg.remote_lab}/runs/skydive_{int(time.time())}.json"
    subprocess.run(_scp_base(cfg) + [str(env_path), f"{cfg.ssh_target}:{remote_env}"], check=True)

    local_audio_cache = Path("/tmp/skydive_audio_cache")
    if local_audio_cache.is_dir():
        subprocess.run(
            _scp_base(cfg) + ["-r", str(local_audio_cache), f"{cfg.ssh_target}:{cfg.remote_lab}/skydive_audio_cache"],
            check=False,
        )

    cal_flag = "--calibrate" if args.calibrate else ""
    remote_cmd = (
        f"set PYTHONPATH={cfg.remote_repo}\\src && "
        f"set SKYDIVE_AUDIO_CACHE={cfg.remote_lab}\\skydive_audio_cache && "
        f"{cfg.remote_lab}\\.venv\\Scripts\\python.exe -m freefall.skydive eval "
        f"--env-file {remote_env} --models {args.models} {cal_flag} --out {remote_out}"
    )
    try:
        subprocess.run(
            [
                py,
                str(ROOT / "scripts" / "win_lab.py"),
                "--config",
                str(connected_cfg_path),
                "run-scenario",
                "--cmd",
                remote_cmd,
                "--timeout",
                "480",
            ],
            check=True,
        )
        local_out = ROOT / "runs" / Path(remote_out).name
        local_out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(_scp_base(cfg) + [f"{cfg.ssh_target}:{remote_out}", str(local_out)], check=False)
        print(f"Pulled Windows eval report -> {local_out}")
    finally:
        subprocess.run(
            _ssh_base(cfg) + [cfg.ssh_target, f"powershell -NoProfile -Command \"Remove-Item -Force -ErrorAction SilentlyContinue '{remote_env}'\""],
            check=False,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
