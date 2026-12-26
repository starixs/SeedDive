"""Offline regressions for the voice path from confirmed onset through reconnect."""

import asyncio
from unittest.mock import Mock

import pytest

from freefall import raixis_auth as auth
from freefall.skydive.adapters import qwen_realtime as wire
from test_skydive_hosted import MODEL

pytest_plugins = ["test_hosted_dial"]


@pytest.mark.parametrize("status", [401, 403])
def test_account_reuse_and_upgrade_denial(dial, monkeypatch, status):
    clients = Mock(wraps=auth._http_client)
    monkeypatch.setattr(auth, "_http_client", clients)

    async def run():
        adapter = dial.adapter
        for _ in range(2):
            await adapter.open("prompt")
            await adapter.disconnect_idle()
        assert dial.accounts == ["Bearer saved"]
        dial.ws.append(status)
        if status == 401:
            await adapter.open("prompt")
            dial.refresh.assert_called_once()
            assert dial.accounts == ["Bearer saved", "Bearer new"]
        else:
            with pytest.raises(wire.HostedError, match="开通"):
                await adapter.open("prompt")
            await adapter.open("prompt")
            assert dial.accounts == ["Bearer saved"] * 2
        await adapter.close()
        assert clients.call_count == 1

    asyncio.run(run())


def test_account_cache_scope_and_expiry(dial, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(wire, "time", Mock(monotonic=lambda: now[0]))

    async def reconnect():
        await dial.adapter.open("prompt")
        await dial.adapter.disconnect_idle()

    async def run():
        await reconnect()
        await reconnect()
        now[0] += 301
        await reconnect()
        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "other")
        await reconnect()
        monkeypatch.delenv("RAIXIS_ACCESS_TOKEN")
        await reconnect()
        monkeypatch.setattr(auth, "api_base", lambda *args: "https://other.invalid")
        await reconnect()
        assert dial.accounts == ["Bearer saved"] * 2 + ["Bearer other"] + ["Bearer saved"] * 2
        fetch = Mock(return_value={"realtime_models": [MODEL]})
        monkeypatch.setattr(auth, "fetch_account", fetch)
        await reconnect()
        await reconnect()
        fetch.assert_called_once()
        dial.adapter.model = "unavailable"
        with pytest.raises(wire.HostedError, match="开通"):
            await reconnect()
        assert fetch.call_count == 2
        await dial.adapter.close()

    asyncio.run(run())
