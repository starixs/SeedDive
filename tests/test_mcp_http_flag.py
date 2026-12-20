"""`stardive mcp --http HOST:PORT` reports a bad address as an argument error.

mcp.run() checks the host itself and lets bind() find a port it cannot use,
but both checks run after the CLI has handed over, so the user saw a
ValueError or OverflowError traceback instead of a sentence (issue #240).
"""

from __future__ import annotations

import pytest

from freefall.cli import build_parser


@pytest.mark.parametrize(
    "value",
    [
        "localhost:8766",  # no host the loopback guard accepts
        "127.0.0.1:abc",  # not a number
        "127.0.0.1:99999",  # outside 0-65535
        "0.0.0.0:8799",  # not loopback
        ":8799",  # no host at all
        "127.0.0.1:8799:1",  # two colons
    ],
)
def test_a_bad_address_is_an_argument_error_not_a_traceback(value, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["mcp", "--http", value])
    assert exc.value.code == 2
    assert "--http" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["127.0.0.1:8766", "127.0.0.1:0", "127.0.0.1:65535"])
def test_a_loopback_address_is_kept_as_typed(value):
    # run() parses the value again for callers that are not the CLI, so the
    # argument type checks it and hands it on unchanged.
    assert build_parser().parse_args(["mcp", "--http", value]).http == value


def test_without_http_the_flag_stays_off():
    assert build_parser().parse_args(["mcp"]).http is None


@pytest.mark.parametrize("argv", [["mcp", "--http", ""], ["mcp", "--http="]])
def test_an_empty_address_is_an_argument_error(argv, capsys):
    # main read an empty --http as "no flag" and started stdio, so the flag now
    # means an address and an empty one is a mistake worth naming. Both spellings
    # of the empty value are refused.
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 2
    assert "--http" in capsys.readouterr().err


def test_a_missing_token_is_reported_as_an_error(monkeypatch, capsys):
    """The other half of #240: the HTTP server needs FREEFALL_MCP_TOKEN, and a
    missing one raised from inside the SDK's startup, so it read as a crash."""
    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    from freefall.cli import main

    assert main(["mcp", "--http", "127.0.0.1:8799"]) == 2
    assert capsys.readouterr().err.startswith("error: Set FREEFALL_MCP_TOKEN")
