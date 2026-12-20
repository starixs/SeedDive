"""The Mac client accepts mixed-case open verbs and preserves the target."""

import pytest

from everyday_mac import FakeMac


@pytest.mark.parametrize("mode", ["background", "drive"])
@pytest.mark.parametrize("sep", [" ", "\t"])
def test_mixed_case_open_records_every_app_and_folder(mode, sep):
    mac = FakeMac(front="TextEdit", mode=mode)
    lines = [f'Open{sep}"Safari"', f'oPeN{sep}"Notes"', f'OPEN{sep}"Mail"', f'Open{sep}"Downloads"']
    for line in lines:
        ok, error, _ = mac.run(line)
        assert ok and error is None

    assert mac.lines == lines
    assert mac.opens == ["Safari", "Notes", "Mail"]
    assert mac.finder_window == "Downloads"
    if mode == "background":
        assert mac.front == "TextEdit" and mac.key_app == "Mail"
    else:
        assert mac.front == "Finder"


def test_mixed_case_open_still_rejects_an_unknown_app():
    mac = FakeMac(front="Finder")
    assert mac.run('Open "Missing App"') == (False, "open_not_found", {})
    assert not mac.opens and mac.key_app is None
