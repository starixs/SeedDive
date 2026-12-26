"""On-device speech-to-text: catalog and install, offline."""

import ast
import asyncio
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest

from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.cli import main
from freefall.config import Config

SPEC = "sensevoice:small"


@pytest.fixture
def files(monkeypatch, tmp_path):
    data = {"a.onnx": b"a" * 5000, "vocab.txt": b"b" * 10}
    remote = {"a.onnx": "onnx/a.onnx", "vocab.txt": "vocab.txt"}
    files = {n: (remote[n], len(d), hashlib.sha256(d).hexdigest()) for n, d in data.items()}
    monkeypatch.setitem(
        local_speech.MODELS,
        SPEC,
        local_speech.LocalModel(
            "tiny", "org/tiny", "abc123", files, backend="sherpa-sensevoice", copy_folders=("blurt-tiny",)
        ),
    )
    monkeypatch.setattr(local_speech, "other_copies", lambda: [])
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("FREEFALL_BUNDLED_MODELS_DIR", "")
    return data


def web(data, seen=None):
    def handler(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(200, content=data[name]) if name in data else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_install_retries_only_the_file_interrupted_mid_download(files, monkeypatch):
    folder = local_speech.model_dir(SPEC)
    first, second = files["a.onnx"], files["vocab.txt"]
    prefix = second[: len(second) // 2]
    # Force httpx to deliver some bytes to the installer before the timeout.
    monkeypatch.setattr(local_speech, "CHUNK", len(prefix))
    progress, seen, events = [], [], []

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield prefix
            assert list(folder.glob("*.part"))
            events.append("timeout")
            raise httpx.ReadTimeout("transfer interrupted")

        def close(self):
            events.append("closed")

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/a.onnx"):
            return httpx.Response(200, content=first)
        return httpx.Response(200, stream=Interrupted())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(local_speech.LocalSpeechError):
            local_speech.install(SPEC, progress.append, copies=[], http=client)
        assert events == ["timeout", "closed"]
    assert progress[-1] == pytest.approx((len(first) + len(prefix)) / (len(first) + len(second)))

    assert seen == ["/org/tiny/resolve/abc123/onnx/a.onnx", "/org/tiny/resolve/abc123/vocab.txt"]
    assert (folder / "a.onnx").read_bytes() == first
    assert not (folder / "vocab.txt").exists() and not local_speech.installed(SPEC)
    assert not list(folder.glob("*.part"))

    seen.clear()
    with web(files, seen) as client:
        local_speech.install(SPEC, copies=[], http=client)
    assert seen == ["https://huggingface.co/org/tiny/resolve/abc123/vocab.txt"]
    assert local_speech.installed(SPEC) and not list(folder.glob("*.part"))
    assert all((folder / name).read_bytes() == data for name, data in files.items())


def test_install_downloads_a_pinned_revision_and_reports_progress(files):
    seen, steps = [], []
    assert not local_speech.installed(SPEC)
    folder = local_speech.install(SPEC, steps.append, http=web(files, seen))
    assert local_speech.installed(SPEC) and (folder / "a.onnx").read_bytes() == files["a.onnx"]
    assert all(u.startswith("https://huggingface.co/org/tiny/resolve/abc123/") for u in seen)
    assert steps == sorted(steps) and steps[-1] == 1.0
    local_speech.remove(SPEC)
    assert not local_speech.installed(SPEC)


@pytest.mark.parametrize("failed, corrupt", [("a.onnx", False), ("vocab.txt", False), ("vocab.txt", True)])
def test_interrupted_upgrade_retries_only_the_files_still_needed(files, monkeypatch, failed, corrupt):
    # Two files change in place, as in the Canary update. Different sizes distinguish the catalogs.
    old = local_speech.MODELS[SPEC]
    with web(files) as client:
        folder = local_speech.install(SPEC, copies=[], http=client)
    assert local_speech.installed(SPEC)

    updated = {name: content + b"!" for name, content in files.items()}
    catalog = {
        name: (old.files[name][0], len(content), hashlib.sha256(content).hexdigest())
        for name, content in updated.items()
    }
    monkeypatch.setitem(local_speech.MODELS, SPEC, dataclasses.replace(old, revision="def456", files=catalog))
    available = updated.copy()
    if corrupt:
        available[failed] = b"?" * len(updated[failed])
    else:
        del available[failed]
    seen = []
    urls = [f"https://huggingface.co/org/tiny/resolve/def456/{path}" for path, _, _ in catalog.values()]
    with web(available, seen) as client, pytest.raises(local_speech.LocalSpeechError):
        local_speech.install(SPEC, copies=[], http=client)

    # A failure before the first replacement leaves the old install usable.
    # A failure after it leaves a mix that satisfies neither catalog.
    intact = failed == "a.onnx"
    assert seen == (urls[:1] if intact else urls)
    assert (folder / "a.onnx").read_bytes() == (files if intact else updated)["a.onnx"]
    assert (folder / "vocab.txt").read_bytes() == files["vocab.txt"]
    assert not list(folder.glob("*.part"))
    assert not local_speech.installed(SPEC)
    with monkeypatch.context() as previous:
        previous.setitem(local_speech.MODELS, SPEC, old)
        assert local_speech.installed(SPEC) is intact

    seen.clear()
    with web(updated, seen) as client:
        local_speech.install(SPEC, copies=[], http=client)
    assert seen == (urls if intact else urls[1:])
    assert not list(folder.glob("*.part"))
    assert local_speech.installed(SPEC)
    assert all((folder / name).read_bytes() == data for name, data in updated.items())


def test_overlapping_speech_installs_keep_each_download_intact(files):
    second_folder = None

    def progress(_):
        nonlocal second_folder
        if second_folder is None:
            # Pause the first write while the other installer completes.
            with web(files) as other_client:
                second_folder = local_speech.install(SPEC, http=other_client)

    with web(files) as client:
        folder = local_speech.install(SPEC, progress, http=client)

    assert folder == second_folder
    assert all((folder / name).read_bytes() == data for name, data in files.items())
    assert not list(folder.glob("*.part"))


def test_a_wrong_or_failed_download_never_looks_installed(files):
    with pytest.raises(local_speech.LocalSpeechError, match="not the expected"):
        local_speech.install(SPEC, http=web({**files, "a.onnx": b"x" * 5000}))
    with pytest.raises(
        local_speech.LocalSpeechError, match=r"Download failed for vocab\.txt \(HTTP 404 from Hugging Face\)"
    ):
        local_speech.install(SPEC, http=web({"a.onnx": files["a.onnx"]}))
    assert not local_speech.installed(SPEC) and not list(local_speech.model_dir(SPEC).glob("*.part"))


def test_install_reuses_a_verified_copy(files, tmp_path):
    other = tmp_path / "other"
    (other / "tiny/onnx").mkdir(parents=True)
    (other / "tiny/onnx/a.onnx").write_bytes(files["a.onnx"])
    (other / "tiny/vocab.txt").write_bytes(b"z" * 10)  # right size, wrong content
    seen = []
    local_speech.install(SPEC, copies=[other], http=web(files, seen))
    assert local_speech.installed(SPEC) and [u.rsplit("/", 1)[-1] for u in seen] == ["vocab.txt"]


def test_repair_leaves_a_verified_file_in_place(files, monkeypatch):
    folder = local_speech.model_dir(SPEC)
    folder.mkdir(parents=True)
    existing = folder / "a.onnx"
    existing.write_bytes(files["a.onnx"])
    seen, steps = [], []
    mkstemp = local_speech.tempfile.mkstemp

    def stage(*, prefix, **kwargs):
        assert not prefix.startswith("a.onnx.")
        return mkstemp(prefix=prefix, **kwargs)

    monkeypatch.setattr(local_speech.tempfile, "mkstemp", stage)
    with web(files, seen) as client:
        local_speech.install(SPEC, steps.append, http=client)
    assert existing.read_bytes() == files["a.onnx"]
    assert [url.rsplit("/", 1)[-1] for url in seen] == ["vocab.txt"]
    assert steps == sorted(steps) and steps[-1] == 1.0


def test_repair_replaces_a_same_size_corrupt_file(files):
    folder = local_speech.model_dir(SPEC)
    folder.mkdir(parents=True)
    (folder / "a.onnx").write_bytes(b"z" * len(files["a.onnx"]))
    (folder / "vocab.txt").write_bytes(files["vocab.txt"])
    seen = []
    with web(files, seen) as client:
        local_speech.install(SPEC, http=client)
    assert (folder / "a.onnx").read_bytes() == files["a.onnx"]
    assert [url.rsplit("/", 1)[-1] for url in seen] == ["a.onnx"]


def test_speech_model_command(files, monkeypatch, capsys):
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda spec=None: True)
    assert main(["speech-model", "status"]) == 0
    out = capsys.readouterr().out
    assert f"{SPEC} missing\n" in out and "needs-runtime" not in out
    monkeypatch.setattr(local_speech, "user_installed", lambda spec: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda spec=None: False)
    assert main(["speech-model", "status"]) == 0
    out = capsys.readouterr().out  # a model without the extra cannot run, so it is offered again
    assert out.startswith("needs-runtime\n") and f"{SPEC} missing\n" in out
    monkeypatch.setattr(local_speech, "python_supported", lambda: False)
    assert main(["speech-model", "status"]) == 0 and capsys.readouterr().out == "unavailable\n"
    assert (
        main(["speech-model", "install", SPEC]) == 1
        and "error On-device speech needs Python 3.12" in capsys.readouterr().out
    )


def test_bundled_model_status_and_remove_protection(files, monkeypatch, tmp_path, capsys):
    bundled_root = tmp_path / "bundled"
    bundled_folder = bundled_root / "tiny"
    bundled_folder.mkdir(parents=True)
    for name, content in files.items():
        (bundled_folder / name).write_bytes(content)
    monkeypatch.setenv("FREEFALL_BUNDLED_MODELS_DIR", str(bundled_root))
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda spec=None: True)

    assert local_speech.is_bundled(SPEC)
    assert local_speech.installed(SPEC)
    assert local_speech.resolved_model_dir(SPEC) == bundled_folder
    assert main(["speech-model", "status"]) == 0
    assert f"{SPEC} bundled\n" in capsys.readouterr().out

    # Cannot delete the read-only bundled model when no user override exists.
    assert main(["speech-model", "remove", SPEC]) == 1
    assert "bundled with StarDive" in capsys.readouterr().out

    # Installing a user override takes precedence; removing it falls back to bundled.
    local_speech.install(SPEC, copies=[], http=web(files))
    assert local_speech.resolved_model_dir(SPEC) == local_speech.model_dir(SPEC)
    assert main(["speech-model", "status"]) == 0
    assert f"{SPEC} ready\n" in capsys.readouterr().out
    assert main(["speech-model", "remove", SPEC]) == 0
    assert capsys.readouterr().out == "bundled\n"
    assert local_speech.resolved_model_dir(SPEC) == bundled_folder


@pytest.mark.parametrize("status", [404, 410, 503])
def test_only_missing_model_files_suggest_an_update(files, status):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as client:
        with pytest.raises(local_speech.LocalSpeechError) as error:
            local_speech.install(SPEC, copies=[], http=client)
    message = str(error.value)
    assert f"a.onnx (HTTP {status} from Hugging Face)" in message
    assert ("Check for an app update" in message) == (status in (404, 410))
    assert not local_speech.installed(SPEC)


@pytest.mark.parametrize(
    "statuses, suggest_update",
    [((404, 410), True), ((410, 404), True), ((503, 404), False), ((404, 503), False), ((403, 410), False)],
)
def test_install_suggests_an_update_only_if_every_source_lacks_the_file(files, monkeypatch, statuses, suggest_update):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(statuses[len(seen) - 1])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(local_speech.httpx, "Client", lambda **kw: client)
    with pytest.raises(local_speech.LocalSpeechError) as error:
        local_speech.install(SPEC, copies=[])

    assert seen == ["huggingface.co", "hf-mirror.com"]
    message = str(error.value)
    assert f"a.onnx (HTTP {statuses[-1]}" in message
    assert "from Hugging Face" not in message  # the last response was from the mirror
    assert ("Check for an app update" in message) == suggest_update
    assert client.is_closed and not local_speech.installed(SPEC)


def test_install_falls_back_to_hf_mirror(files):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.host == "huggingface.co":
            raise httpx.ConnectError("blocked")
        name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, content=files[name])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        local_speech.install(SPEC, copies=[], http=client, hosts=local_speech.DOWNLOAD_HOSTS)
    assert local_speech.installed(SPEC)
    assert any(u.startswith("https://hf-mirror.com/") for u in seen)


def test_install_reuses_copy_folder_aliases(files, tmp_path):
    other = tmp_path / "blurt"
    (other / "blurt-tiny/onnx").mkdir(parents=True)
    (other / "blurt-tiny/onnx/a.onnx").write_bytes(files["a.onnx"])
    (other / "blurt-tiny/vocab.txt").write_bytes(files["vocab.txt"])
    seen = []
    local_speech.install(SPEC, copies=[other], http=web(files, seen))
    assert local_speech.installed(SPEC) and seen == []


@pytest.fixture
def speech_packages(monkeypatch):
    """Simulate complete package metadata independently of native loading."""
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "user_installed", lambda spec: spec == SPEC)
    monkeypatch.setattr(local_speech, "is_bundled", lambda spec: False)
    package = SimpleNamespace(read_text=lambda name: "pip")
    metadata = SimpleNamespace(distribution=lambda name: package)
    calls = []
    monkeypatch.setattr(local_speech, "importlib", SimpleNamespace(metadata=metadata, import_module=calls.append))
    local_speech._runtime_imports.cache_clear()
    yield package, calls
    local_speech._runtime_imports.cache_clear()


@pytest.mark.parametrize(
    ("module", "error"),
    [("numpy", ImportError), ("sherpa_onnx", OSError)],
)
def test_unloadable_runtime_is_neither_ready_nor_a_fallback(speech_packages, module, error, capsys):
    _, calls = speech_packages

    def load(name):
        calls.append(name)
        if name == module:
            raise error("private native library path")

    local_speech.importlib.import_module = load
    assert main(["speech-model", "status"]) == 0
    out, err = capsys.readouterr()
    assert out.startswith("needs-runtime\n") and f"{SPEC} missing\n" in out
    assert "private native library path" not in out + err
    assert local_speech.installed(SPEC)
    assert local_speech.problem(SPEC) == local_speech.NO_RUNTIME
    assert local_speech.downloaded() is None
    assert calls.count(module) == 1


def test_runtime_imports_only_after_installation_and_only_once(speech_packages, capsys):
    package, calls = speech_packages
    package.read_text = lambda name: None
    assert not local_speech.runtime_available()
    assert calls == []
    package.read_text = lambda name: "pip"
    assert main(["speech-model", "status"]) == 0
    assert f"{SPEC} ready\n" in capsys.readouterr().out
    assert local_speech.downloaded() == SPEC
    assert local_speech.problem(SPEC) is None
    assert calls[:2] == ["numpy", "sherpa_onnx"]


@pytest.mark.parametrize("works", [True, False])
def test_overlapping_runtime_checks_share_the_first_result(speech_packages, works):
    package, calls = speech_packages
    ready = Barrier(2)
    duplicate = Event()

    def distribution(name):
        if name == "numpy":  # Both callers have reached the last metadata check.
            ready.wait(timeout=5)
        return package

    def load(name):
        calls.append(name)
        if name == "numpy":
            if len(calls) > 1:
                duplicate.set()
            duplicate.wait(timeout=0.25)  # Keep the first import in flight during the other check.
            if not works:
                raise ImportError("broken runtime")

    local_speech.importlib.metadata.distribution = distribution
    local_speech.importlib.import_module = load
    with ThreadPoolExecutor(max_workers=2) as pool:
        checks = [pool.submit(local_speech.runtime_available) for _ in range(2)]
        assert [check.result(timeout=5) for check in checks] == [works, works]
    assert calls == (["numpy", "sherpa_onnx"] if works else ["numpy"])


@pytest.fixture
def no_extra(monkeypatch):
    """A brain without the local-stt extra. Any attempt to install Python
    packages at runtime fails the test: the extra ships with the brain."""
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda spec=None: False)
    for module, name in (
        (subprocess, "run"),
        (subprocess, "Popen"),
        (subprocess, "call"),
        (subprocess, "check_call"),
        (subprocess, "check_output"),
        (os, "system"),
        (asyncio, "create_subprocess_exec"),
        (asyncio, "create_subprocess_shell"),
    ):
        monkeypatch.setattr(module, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} ran {a[:1]!r} at runtime"))


def test_without_the_extra_install_says_so_and_installs_nothing(files, no_extra, monkeypatch, capsys):
    monkeypatch.setattr(local_speech, "install", lambda *a: pytest.fail("downloaded a model that cannot run"))
    assert main(["speech-model", "install", SPEC]) == 1
    out = capsys.readouterr().out
    assert out.startswith("error On-device speech is not part of this brain") and "make app" in out


def test_preload_checks_the_runtime_in_the_background(monkeypatch):
    from threading import Event, current_thread
    from types import SimpleNamespace

    from freefall import cli, server

    caller = current_thread()
    checked, warned = [], Event()

    def problem(spec):
        checked.append(current_thread())
        return local_speech.NO_RUNTIME

    def output(line, **kwargs):
        if local_speech.NO_RUNTIME in line:
            warned.set()

    async def serve(*args, on_ready):
        on_ready(args[0], 49152)

    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.setattr(local_speech, "problem", problem)
    monkeypatch.setattr(local_speech, "_model", None)
    monkeypatch.setattr(cli, "print", output, raising=False)
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(stt=SPEC, provider="fake:demo", decider="fake"))
    monkeypatch.setattr(server, "serve", serve)
    cli.cmd_serve(SimpleNamespace(host="127.0.0.1", port=0))
    assert warned.wait(timeout=3)
    assert len(checked) == 1 and checked[0] is not caller


def test_nothing_installs_python_packages_at_runtime():
    for name in ("install_runtime", "runtime_pins", "_installer"):
        assert not hasattr(local_speech, name), name


# An installer in an argv list ("pip", "-m", "ensurepip", "uv") or a shell
# command line that starts with one. Hints such as "... needs pip install ..."
# in an error message are words in a sentence and do not match.
INSTALLER_ARG = {"pip", "pip3", "uv", "ensurepip", "get-pip.py"}
INSTALLER_SHELL = re.compile(r"^\s*(\S*/)?(pip3?|uv|python3?\s+-m\s+(pip|ensurepip))(\s|$)")


def installer_uses(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            found += [f"import {n}" for n in names if n.split(".")[0] in {"pip", "ensurepip"}]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in INSTALLER_ARG or INSTALLER_SHELL.match(node.value):
                found.append(repr(node.value))
    return found


def test_the_guard_catches_an_installer_in_code_and_skips_hints():
    assert installer_uses('subprocess.run([sys.executable, "-m", "pip", "install", "x"])') == ["'pip'"]
    assert installer_uses('os.system("uv pip install x")') == ["'uv pip install x'"]
    assert installer_uses("import ensurepip") == ["import ensurepip"]
    assert installer_uses('raise RuntimeError("needs the extra: pip install x")') == []


def test_no_brain_code_runs_an_installer():
    # The brain ships its extras; no code path may install packages at
    # runtime, whatever it would call (subprocess, os.system, asyncio).
    src = Path(__file__).parents[1] / "src"
    hits = [
        f"{p.relative_to(src)}: {u}"
        for p in sorted(src.rglob("*.py"))
        for u in installer_uses(p.read_text(encoding="utf-8"))
    ]
    assert hits == []


def test_a_missing_extra_is_explained(files, no_extra, capsys):
    with pytest.raises(local_speech.LocalSpeechError, match="not part of this brain .the local-stt extra."):
        local_speech._run(SPEC, b"")
    assert main(["run", "--voice-file", "x.wav", "--stt", SPEC, "--provider", "fake:demo"]) == 2


def test_the_extra_stays_out_of_the_default_install():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extra = {p.split("==")[0] for p in project["optional-dependencies"]["local-stt"]}
    assert {"sherpa-onnx", "sherpa-onnx-core", "mlx-qwen3-asr", "numpy"} <= extra
    assert not extra & {p.split("==")[0] for p in project["dependencies"]}


def test_local_speech_needs_no_key():
    from freefall.cli import serve_notes

    cfg = Config(provider="fake:demo", decider="local", stt="sensevoice:small")
    assert serve_notes(cfg) == [] and cfg.stt == "sensevoice:small"


def test_the_catalog_is_pinned_and_each_spec_makes_a_recognizer():
    for spec, m in local_speech.MODELS.items():
        assert len(m.revision) == 40 and all(len(sha) == 64 and size > 0 for _, size, sha in m.files.values())
        assert make_stt(spec, Config()).name == spec
    assert len({m.folder for m in local_speech.MODELS.values()}) == len(local_speech.MODELS)


def test_language_follows_the_user(monkeypatch):
    monkeypatch.setenv("FREEFALL_SPEECH_LANGUAGE", "fr-FR")
    assert local_speech.language(("en", "de", "es", "fr")) == "fr"


def test_dmg_brain_stages_bundled_speech_model(files, monkeypatch, tmp_path):
    import sys

    root = Path(__file__).parents[1]
    sys.path.insert(0, str(root / "scripts"))
    try:
        import dmg_brain
    finally:
        sys.path.remove(str(root / "scripts"))

    # Mark SPEC as the only bundled model and seed local cache so staging stays completely offline.
    bundled_model = dataclasses.replace(local_speech.MODELS[SPEC], bundled=True)
    monkeypatch.setattr(local_speech, "MODELS", {SPEC: bundled_model})
    cache = tmp_path / "cache"
    seed = cache / "models" / bundled_model.folder
    seed.mkdir(parents=True)
    for name, content in files.items():
        (seed / name).write_bytes(content)

    # Supply both required VAD files locally. A missing cache entry must not
    # silently turn this offline packaging test into a model download.
    from freefall.audio import speaker_embedding

    vad = {speaker_embedding.FIRERED: b"offline-vad", speaker_embedding.CMVN: b"{}"}
    vad_cache = cache / "models" / speaker_embedding.BUNDLED_FIRERED_DIR
    vad_cache.mkdir()
    for name, content in vad.items():
        digest = hashlib.sha256(content).hexdigest()
        monkeypatch.setitem(speaker_embedding.MODELS, name, (digest, "https://example.invalid/" + name))
        (vad_cache / name).write_bytes(content)
    monkeypatch.setattr(speaker_embedding, "model_urls", lambda name: pytest.fail(f"unexpected download: {name}"))

    brain = tmp_path / "StarDive.app" / "Contents" / "Resources" / "brain"
    brain.mkdir(parents=True)
    report = tmp_path / "models.json"
    args = ["stage-models", "--brain", str(brain), "--cache", str(cache), "--report", str(report)]
    assert dmg_brain.main(args) == 0
    rows = json.loads(report.read_text(encoding="utf-8"))
    assert [row["spec"] for row in rows] == [SPEC, "firered-vad:v1"]
    assert rows[1]["folder"] == speaker_embedding.BUNDLED_FIRERED_DIR
    assert rows[1]["files"] == [
        {"name": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        for name, content in vad.items()
    ]
    assert all((brain / "models" / rows[1]["folder"] / name).read_bytes() == data for name, data in vad.items())
    dest = brain / "models" / bundled_model.folder
    assert all((dest / name).read_bytes() == content for name, content in files.items())
