"""Canonical two-mode execution contract (drive default, background)."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.brain import BrainConfig
from freefall.config import Config
from freefall.modes import DEFAULT_MODE, VALID_MODES, ExecutionMode, parse_mode
from freefall.server.session import Session
from freefall.skydive.readonly_guard import evaluate_readonly_dispatch


def test_execution_mode_enum_and_parser():
    assert DEFAULT_MODE is ExecutionMode.DRIVE
    assert VALID_MODES == frozenset({"drive", "background"})
    assert parse_mode(None) is ExecutionMode.DRIVE
    assert parse_mode("drive") is ExecutionMode.DRIVE
    assert parse_mode("background") is ExecutionMode.BACKGROUND
    assert parse_mode(ExecutionMode.BACKGROUND) is ExecutionMode.BACKGROUND
    for removed in ("", "BACKGROUND", "guide", "dry-run", "dry_run", "unknown"):
        with pytest.raises(ValueError, match="unsupported mode"):
            parse_mode(removed)


def test_brain_config_normalizes_and_rejects_removed_modes():
    assert BrainConfig().mode is ExecutionMode.DRIVE
    assert BrainConfig(mode="background").mode is ExecutionMode.BACKGROUND
    for removed in ("guide", "dry-run"):
        with pytest.raises(ValueError, match="unsupported mode"):
            BrainConfig(mode=removed)


def test_session_create_defaults_to_drive_and_rejects_removed_modes():
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        try:
            await s.create({})
            assert s.mode is ExecutionMode.DRIVE
            assert s.modes == {ExecutionMode.DRIVE}
        finally:
            await s.close()

        for removed in ("guide", "dry-run"):
            bad = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
            try:
                with pytest.raises(ValueError, match="unsupported mode"):
                    await bad.create({"mode": removed, "modes": [removed]})
            finally:
                await bad.close()

    asyncio.run(run())


def test_readonly_dispatch_preserves_adr_0002_in_both_modes():
    assert evaluate_readonly_dispatch("click", readonly=True).blocked
    assert not evaluate_readonly_dispatch("click", readonly=False).blocked
    assert not evaluate_readonly_dispatch("say", readonly=True).blocked
    assert not evaluate_readonly_dispatch("draw", readonly=True).blocked
