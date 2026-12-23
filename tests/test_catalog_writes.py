"""A cache write must not cost the caller a successful model lookup."""

import json
import os
from pathlib import Path

import httpx
import pytest

from freefall import catalog
from freefall.cli import main
from freefall.config import Config


def refresh(cfg, model):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [{"id": model}]}))
    return catalog.load("openrouter", cfg, refresh=True, transport=transport)


@pytest.mark.parametrize("vendor", ["openrouter", "vercel"])
def test_cache_follows_the_server_that_served_the_catalog(tmp_path, monkeypatch, vendor):
    cfg = Config(data_dir=str(tmp_path))
    env = f"FREEFALL_{vendor.upper()}_BASE_URL"
    monkeypatch.delenv(env, raising=False)
    offline = httpx.MockTransport(lambda _: httpx.Response(503))

    def publish(model):
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [{"id": model}]}))
        assert catalog.load(vendor, cfg, refresh=True, transport=transport).source == "network"

    publish("public")
    assert catalog.cache_path(cfg, vendor).name == f"{vendor}.json"
    monkeypatch.setenv(env, "https://custom.example/mirror-a/v1")
    with pytest.raises(catalog.CatalogError, match="no cached copy"):
        catalog.load(vendor, cfg, transport=offline)
    publish("mirror-a")
    monkeypatch.setenv(env, "https://custom.example/mirror-b/v1")
    publish("mirror-b")
    assert [m.id for m in catalog.load(vendor, cfg, transport=offline).models] == ["mirror-b"]

    monkeypatch.setenv(env, "https://custom.example/mirror-a/v1/")
    fallback = catalog.load(vendor, cfg, refresh=True, transport=offline)
    assert fallback.source.startswith("stale cache") and [m.id for m in fallback.models] == ["mirror-a"]
    monkeypatch.delenv(env)
    assert [m.id for m in catalog.load(vendor, cfg, transport=offline).models] == ["public"]


def test_overlapping_refreshes_publish_only_complete_files(tmp_path, monkeypatch):
    cfg = Config(data_dir=str(tmp_path))
    target = catalog.cache_path(cfg, "openrouter")
    replace = os.replace
    staged = []

    def overlap(src, dst):
        staged.append(Path(src))
        if len(staged) == 1:
            # Finish another lookup while the first is ready to publish.
            second = refresh(cfg, "second")
            assert second.models[0].id == "second"
            assert json.loads(target.read_text())["models"][0]["id"] == "second"
        replace(src, dst)

    monkeypatch.setattr(catalog.os, "replace", overlap)
    first = refresh(cfg, "first")
    assert first.models[0].id == "first" and first.source == "network"
    assert len(set(staged)) == 2
    assert json.loads(target.read_text())["models"][0]["id"] == "first"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("winerror", [5, 32])
def test_transient_windows_lock_retries_publication_without_refetching(tmp_path, monkeypatch, winerror):
    cfg = Config(data_dir=str(tmp_path))
    target = catalog.cache_path(cfg, "openrouter")
    replace = os.replace
    attempts = []

    def busy_once(src, dst):
        attempts.append(src)
        if len(attempts) == 1:
            exc = PermissionError("file in use")
            exc.winerror = winerror
            raise exc
        replace(src, dst)

    monkeypatch.setattr(catalog.os, "replace", busy_once)
    assert refresh(cfg, "new").source == "network"
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert json.loads(target.read_text())["models"][0]["id"] == "new"


def test_blocked_replace_preserves_the_last_copy_and_cleans_up(tmp_path, monkeypatch):
    cfg = Config(data_dir=str(tmp_path))
    refresh(cfg, "saved")
    target = catalog.cache_path(cfg, "openrouter")
    original = target.read_bytes()

    def locked(src, dst):
        exc = PermissionError("private path")
        exc.winerror = 5
        raise exc

    monkeypatch.setattr(catalog.os, "replace", locked)
    fresh = refresh(cfg, "new")
    assert fresh.models[0].id == "new"
    assert fresh.source == "network (cache write failed)"
    assert target.read_bytes() == original
    assert list(target.parent.iterdir()) == [target]
    offline = httpx.MockTransport(lambda _: httpx.Response(503))
    fallback = catalog.load("openrouter", cfg, transport=offline, refresh=True)
    assert fallback.models[0].id == "saved" and fallback.source.startswith("stale cache")


@pytest.mark.parametrize("vendor", ["openrouter", "vercel"])
def test_models_cli_can_list_models_without_a_writable_cache(tmp_path, monkeypatch, capsys, vendor):
    (tmp_path / "catalog").write_text("occupied")
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(catalog, "fetch", lambda url, transport: {"data": [{"id": "available"}]})
    assert main(["models", "--config", str(config), "--provider", vendor, "--json"]) == 0
    assert '"available"' in capsys.readouterr().out
    result = catalog.load(vendor, Config(data_dir=str(tmp_path)), refresh=True)
    assert result.models[0].id == "available"
    assert result.source == "network (cache write failed)"
    assert (tmp_path / "catalog").read_text() == "occupied"
