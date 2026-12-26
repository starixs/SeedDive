"""Compare candidate boundaries with full scans, including matched text and offsets."""

import re

import pytest

from freefall.safety import gate


def _span(pattern, text):
    hit = pattern.search(text)
    return None if hit is None else (hit.span(), hit.groups())


@pytest.mark.parametrize("sep", ["|", " | ", "|&", " >(", " || ", "\n", "\r\n", "\t|\t", "|\n"])
def test_scanning_whole_runs_keeps_fetch_and_pipeline_boundaries(sep):
    previous = rf"(?:(?!{gate._FETCH})[^\r\n])*?"
    old = gate.DENY_TEXT.pattern.removeprefix(r"(?=[a-z.:])").replace(gate._FETCH_BODY, previous)
    reference = re.compile(old, gate.DENY_TEXT.flags)
    for unit in [" -drtm", "CW", " url ", "CURL ", "|", ">", " wGet ", "混合文本 ", " C ", " K "]:
        for copies in (1, 24, 120):
            for end in ("sh", "python", "notes"):
                text = " curl x" + unit * copies + sep + end
                assert _span(gate.DENY_TEXT, text) == _span(reference, text)


@pytest.mark.parametrize("pattern", [gate.WINDOWS_DENY_TEXT, gate.WINDOWS_DENY_TEXT_ANYWHERE])
def test_command_boundary_does_not_skip_the_name_after_path_separators(pattern):
    reference = re.compile(pattern.pattern.replace(gate._WIN_COMMAND_HEAD, gate._WIN_PATH), pattern.flags)
    for part in [r"\1", r"\c", "/a", "/[", "/目录", "/_"]:
        for end in [r"\del x", "/format C:", r"\[scriptblock]::create(", "/ſc delete", "/file"]:
            for prefix in ("", "$'", "start ", "cmd /c "):
                text = prefix + "C:" + part * 100 + end
                assert _span(pattern, text) == _span(reference, text)


def test_windows_conditionals_do_not_rescan_a_missing_start_command(monkeypatch):
    original = gate.WINDOWS_DENY_TEXT
    inspected = []

    class Tracked:
        @staticmethod
        def search(text):
            inspected.append(text)
            return original.search(text)

    monkeypatch.setattr(gate, "WINDOWS_DENY_TEXT", Tracked())
    for prefix in ("$'", "cmd /c ", "start before-condition "):
        for copies in (40, 80, 320):
            assert not gate.windows_deny(prefix + "if x " * copies)
    assert not inspected
    # The conditional alternative must remain active on every normalized
    # reading that has a launcher, including after removing an invisible mark.
    for name in ("start", "saps", "Start-Process", "ſtart", "s^tart", "st\u200bart"):
        inspected.clear()
        assert gate.windows_deny("if exist data " + name + " shutdown /s")
        assert inspected


def test_optimized_conditional_readings_match_the_full_expression():
    for lead in ("", "prefix ", "$'", "if x " * 40, "if x " * 80):
        for name in ("saps", "Start-Process", "ſTART", "start", "starter", "other"):
            for spaces in (0, 1, 255, 256, 257):
                text = lead + "If " + "x" * spaces + " " + name + " del x"
                assert gate._windows_search(gate.WINDOWS_DENY_TEXT, text) == bool(gate.WINDOWS_DENY_TEXT.search(text))
