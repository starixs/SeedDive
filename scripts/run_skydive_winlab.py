#!/usr/bin/env python3
"""Run the mock desktop suite via an external win_lab.py helper.

Only the JSON report is collected. No native Windows actions are replayed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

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


def _check_report(path: Path, case_ids: set[str], source: str) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["environment"] != "mock_desktop" or data["audio_source"] != source:
        raise ValueError("Unexpected remote evaluation source")
    summaries, rows = data["summaries"], data["cases"]
    if (
        not summaries
        or len(rows) != len(summaries) * len(case_ids)
        or len({summary["adapter"] for summary in summaries}) != len(summaries)
    ):
        raise ValueError("Incomplete remote report")
    for summary in summaries:
        cases = [row for row in rows if row["adapter"] == summary["adapter"]]
        if (
            {row["case_id"] for row in cases} != case_ids
            or len(cases) != len(case_ids)
            or len(cases) != summary["total"]
            or any(type(row["passed"]) is not bool for row in cases)
            or sum(row["passed"] for row in cases) != summary["passed"]
        ):
            raise ValueError("Inconsistent remote scores")


def main() -> int:
    ap = argparse.ArgumentParser(
        allow_abbrev=False, description="Run Skydive orthogonal eval on remote Windows test host"
    )
    ap.add_argument("--config", default="~/.config/seeddive/winlab-tailscale.toml", help="winlab toml path")
    ap.add_argument("--fallback-config", default=None, help="fallback LAN toml")
    ap.add_argument("--env-file", help="Local secrets file to upload to the selected host")
    ap.add_argument("--models", default="all")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--helper", type=Path, default=ROOT / "scripts/win_lab.py", help="Trusted external win_lab.py")
    audio = ap.add_mutually_exclusive_group()
    audio.add_argument("--audio-cache", type=Path, help="Complete Preview 6 synthetic WAV cache")
    audio.add_argument("--wav-dir", type=Path, help="Complete directory of <case_id>.wav inputs")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true", help="Only verify SSH reachability")
    mode.add_argument("--allow-paid", action="store_true", help="Sync repo, upload env and run metered model calls")
    args = ap.parse_args()

    if args.allow_paid:
        from freefall.edition import is_official_build

        if is_official_build():
            ap.error("WinLab evaluation is only available in open-source developer builds")
        if not args.env_file:
            ap.error("--env-file is required for remote evaluation")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+(?:,[a-zA-Z0-9_.-]+)*", args.models):
            ap.error("invalid model list")
        helper = args.helper.expanduser().resolve()
        if not helper.is_file():
            ap.error("remote evaluation requires an external win_lab.py (--helper)")
        env_path = Path(args.env_file).expanduser().resolve()
        if not env_path.is_file():
            ap.error("missing --env-file")
        from freefall.skydive.audio import pcm16_to_wav
        from freefall.skydive.eval.runner import build_eval_cases, load_case_wavs

        cases = build_eval_cases()
        directory = args.wav_dir or args.audio_cache
        source = "synthetic"
        clips = {}
        if directory is not None:
            source = "cached_synthetic" if args.audio_cache is not None else "wav"
            try:
                clips = load_case_wavs(cases, directory.expanduser(), cached=args.audio_cache is not None)
            except ValueError as exc:
                ap.error(str(exc))

    cfg = None
    connected_cfg_path: Path | None = None
    for cand in (args.config, args.fallback_config):
        if not cand:
            continue
        p = Path(cand).expanduser()
        c = _load_host_cfg(p)
        if c is None:
            continue
        if not all(re.fullmatch(r"[A-Za-z]:[/\\][A-Za-z0-9_ ./\\-]+", path) for path in (c.remote_repo, c.remote_lab)):
            ap.error("expected simple absolute Windows paths for remote_repo and remote_lab")
        try:
            probe = subprocess.run(
                _ssh_base(c) + [c.ssh_target, "hostname"], capture_output=True, text=True, timeout=15
            )
        except (OSError, subprocess.TimeoutExpired):
            print("SSH probe unavailable.")
            continue
        if probe.returncode == 0 and probe.stdout.strip():
            cfg = c
            connected_cfg_path = p
            print("SSH reachable. No native action replay or interactive session check.")
            break
        print("SSH probe failed.")

    if cfg is None:
        print("ERROR: Remote Windows test host is unreachable.")
        return 2

    if args.check_only:
        return 0

    assert connected_cfg_path is not None
    helper_cmd = [sys.executable, str(helper), "--config", str(connected_cfg_path)]
    run_id = uuid.uuid4().hex
    lab = PureWindowsPath(cfg.remote_lab)
    remote_env = lab / f"skydive_eval_{run_id}.env"
    remote_audio = lab / f"skydive_audio_{run_id}"
    remote_out = lab / "runs" / f"skydive_{run_id}.json"
    remote_cmd = f'set "PYTHONPATH={PureWindowsPath(cfg.remote_repo)}\\src" && '
    if source == "cached_synthetic":
        remote_cmd += f'set "SKYDIVE_AUDIO_CACHE={remote_audio}" && '
    remote_cmd += (
        f'"{lab}\\.venv\\Scripts\\python.exe" -m freefall.skydive eval --allow-paid '
        f'--env-file "{remote_env}" --models {args.models} --out "{remote_out}"'
    )
    if args.calibrate:
        remote_cmd += " --calibrate"
    if source == "wav":
        remote_cmd += f' --wav-dir "{remote_audio}"'

    stage = "sync"
    try:
        subprocess.run([*helper_cmd, "sync"], check=True)
        cleanup = [remote_env]
        try:
            stage = "env upload"
            subprocess.run([*_scp_base(cfg), str(env_path), f"{cfg.ssh_target}:{remote_env.as_posix()}"], check=True)
            if clips:
                stage = "WAV upload"
                cleanup.append(remote_audio)
                with tempfile.TemporaryDirectory() as tmp:
                    for case in cases:
                        name = case.case_id
                        if source == "cached_synthetic":
                            # Preserve Preview 6 cache names expected by load_case_wavs.
                            key = hashlib.sha256(f"Tingting:185:800:{case.utterance}".encode()).hexdigest()[:16]
                            name = f"zh_{key}"
                        (Path(tmp) / f"{name}.wav").write_bytes(pcm16_to_wav(clips[case.case_id]))
                    subprocess.run(
                        [*_scp_base(cfg), "-r", tmp, f"{cfg.ssh_target}:{remote_audio.as_posix()}"], check=True
                    )

            stage = "scenario"
            subprocess.run([*helper_cmd, "run-scenario", "--cmd", remote_cmd, "--timeout", "480"], check=True)
            stage = "report download"
            local_out = ROOT / "runs" / remote_out.name
            local_out.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([*_scp_base(cfg), f"{cfg.ssh_target}:{remote_out.as_posix()}", str(local_out)], check=True)
            stage = "report validation"
            _check_report(local_out, {case.case_id for case in cases}, source)
        finally:
            paths = ",".join(f"'{path}'" for path in cleanup)
            remove = (
                f'powershell -NoProfile -Command "foreach ($p in @({paths})) {{ '
                "if (Test-Path -LiteralPath $p -ErrorAction Stop) { "
                'Remove-Item -LiteralPath $p -Force -Recurse -ErrorAction Stop } }"'
            )
            try:
                subprocess.run([*_ssh_base(cfg), cfg.ssh_target, remove], check=True)
            except (OSError, subprocess.CalledProcessError):
                print(f"Remote cleanup unconfirmed for run {run_id}. Check the temporary inputs.", file=sys.stderr)
                stage = "remote cleanup"
                raise
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as exc:
        print(f"WinLab failed during {stage} ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(f"Validated mock desktop report -> {local_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
