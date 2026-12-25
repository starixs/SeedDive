"""Link commands use the normal gate. No browser, mail app or provider is run."""

import asyncio

import pytest

from freefall import instant
from freefall.commands import Command, Rejected, parse_line, quote
from freefall.safety.gate import SafetyGate
from test_brain import make
from test_instant import ack, client, send, until
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    # The gates in this file name macOS: the brain reads key names like a Mac
    # on every runner (tests/conftest.py).
    as_brain_host(monkeypatch, "macos")


@pytest.mark.parametrize(
    "request_text, address",
    [
        ("open example.com", "https://example.com"),
        ("Open Amazon.com.", "https://Amazon.com"),
        ("please open example.org:8443.", "https://example.org:8443"),
        ("Open github.com/trending", "https://github.com/trending"),
        ('please open "example.com/path?q=one&sort=two#top"', "https://example.com/path?q=one&sort=two#top"),
        ("open http://example.org:8080/a", "http://example.org:8080/a"),
        ("open https://example.org/a!", "https://example.org/a!"),
        ("open HTTPS://example.org", "HTTPS://example.org"),
        ("open example.org:8443/path", "https://example.org:8443/path"),
        (
            "open mailto:me@example.org?subject=Hi%20there&body=Hello",
            "mailto:me@example.org?subject=Hi%20there&body=Hello",
        ),
    ],
)
def test_instant_link_is_one_gated_command(request_text, address):
    lines = instant.plan(instant.match(request_text), 640, 400)
    assert lines == ["open " + quote(address)]
    command = parse_line(lines[0])
    assert isinstance(command, Command) and command.args["text"] == address
    assert SafetyGate(platform="macos").needs_risk_check(command)


@pytest.mark.parametrize("address", ["file:///tmp/test", "ftp://example.org", "custom:abc", "data:text/plain,hello"])
def test_unknown_scheme_never_falls_back_to_a_planner(address):
    cmd = parse_line("open " + quote(address))
    assert isinstance(cmd, Rejected) and "open_scheme_refused" in cmd.reason
    with pytest.raises(instant.InstantError, match="open_scheme_refused"):
        instant.plan(instant.match("open " + address), 640, 400)


@pytest.mark.parametrize(
    "address",
    [
        "https:///missing",
        "http://user@example.org",
        "https://example.org:99999",
        "https://example.org/%00",
        "https://example.org/%zz",
        "https://example.org/a b",
        "mailto://other@example.org",
        "mailto:a@example.org?attach=example",
        "mailto:a@example.org?subject=test%0D%0Aheader",
        "mailto:missing",
    ],
)
def test_malformed_link_is_rejected(address):
    assert isinstance(parse_line("open " + quote(address)), Rejected)


def test_app_folder_and_longer_tasks_keep_their_meaning():
    for name in ["Safari.app", "com.apple.Safari", "README.md", "Downloads", "~/example.com", "/tmp/example.org"]:
        assert instant.match("open " + name).text == name
    assert instant.match("open example.com and find the docs") is None


def test_explicit_local_targets_with_ui_words_stay_instant():
    # App bundles, bundle identifiers and paths name a concrete local target,
    # so a UI word inside them ("Messages", "Inbox") must not send them to the
    # planner, unlike "open unread messages" or "open the latest email".
    for name in ["Messages.app", "com.apple.Messages", "~/Inbox", "/tmp/Inbox"]:
        assert instant.match("open " + name).text == name
    assert instant.match("Open Messages.app.").text == "Messages.app"
    assert instant.match("open the Messages.app").text == "Messages.app"
    assert instant.plan(instant.match("open ~/Inbox"), 640, 400) == ['open "~/Inbox"']
    assert instant.match("open the latest email") is None


def test_sentence_punctuation_only_leaves_a_bare_domain():
    # Quoted addresses are exact, and a path may really end in punctuation.
    assert instant.match('open "example.com."') is None
    assert instant.match("open example.com/path.").text == "https://example.com/path."
    # Local names keep their meaning with a dictated full stop.
    assert instant.match("open Safari.app.").text == "Safari.app"
    assert instant.match("open Notes.").text == "Notes"


def test_open_with_a_full_stop_follows_the_lead_rule():
    # The release lead's rule for public #923: an app name always wins first;
    # the URL fallback needs a host with a real TLD after stripping one
    # trailing period, and opens https only.
    assert instant.match("Open Notes.").text == "Notes"
    assert instant.match("open Notes.app.").text == "Notes.app"
    assert instant.match("open com.apple.Notes.").text == "com.apple.Notes"
    assert instant.match("open Amazon.com.").text == "https://Amazon.com"
    assert instant.match("open news.bbc.co.uk.").text == "https://news.bbc.co.uk"
    # Only one period comes off, and only a period.
    assert not instant.match("open Amazon.com..").text.startswith("https://")
    assert not instant.match("open example.com!").text.startswith("https://")
    # A name without a real TLD stays a name for the client to resolve.
    for name in ["budget.csv", "notes.notatld", "photo.heic"]:
        assert instant.match(f"open {name}.").text == name
        assert instant.match(f"open {name}").text == name
    # An explicit http link is never upgraded or stripped.
    assert instant.match("open http://example.com.").text == "http://example.com."


def test_tld_list_is_the_iana_root_zone():
    from freefall.tlds import TLDS

    assert {"com", "org", "io", "uk", "de", "dev", "app"} <= TLDS
    assert not {"csv", "notatld", "heic", "local", "localhost"} & TLDS
    assert all(t.isascii() and t.isalpha() and t.islower() for t in TLDS)
    assert len(TLDS) > 1000


def test_url_is_not_compared_to_the_frontmost_app_name():
    brain, _, backend, _ = make('open "https://example.org"\ndone "opened"\n', verify_done=False)
    brain.frontmost_app = lambda: "Safari"
    result = asyncio.run(brain.run("show the site"))
    assert result.timings[0].command == 'open "https://example.org"'
    assert result.timings[0].extra["verdict"] == "allow"
    assert brain._app_check() is None
    assert not backend.posted


@pytest.mark.parametrize("mode", ["background", "drive"])
@pytest.mark.parametrize(
    "address, kind, changed, hint",
    [
        ("https://example.org/page", "url", False, True),
        ("HTTP://example.org/page", "url", False, True),
        ("https://example.org/page", "url", True, False),
        ("https://example.org/page", None, False, False),
        ("https://example.org/page", "app", False, False),
        ("mailto:info@example.org", "url", False, False),
    ],
)
def test_open_link_feedback_needs_an_ack_and_no_visible_change(mode, address, kind, changed, hint):
    from freefall.types import Frame

    brain, provider, backend, _ = make(
        [f'open "{address}"\n', 'say "Where is the page?"\n'],
        platform="macos",
        app_client=True,
        mode=mode,
        app_response_timeout_s=0,
        early_done_threshold=None,
    )
    send = brain.executor.execute

    async def execute(cmd, frame):
        result = await send(cmd, frame)
        if cmd.verb == "open":
            result.opened_kind = kind
            if changed:
                brain.ring.push(Frame(b"changed", frame.width, frame.height, brain.clock.now(), display=frame.display))
        return result

    brain.executor.execute = execute
    asyncio.run(brain.run("Read the page heading"))
    context = provider.calls[1]["messages"][1].content
    feedback = next((line for line in context.splitlines() if line.startswith("Feedback: ")), "")
    assert ("accepted the link request" in feedback) is hint
    assert address not in feedback
    assert "Keys and typing now go to it" not in feedback
    assert not backend.posted


def test_wire_opens_without_planner_and_refuses_unknown_scheme():
    async def run():
        async with client("drive", decider="local") as (ws, session):
            await send(ws, "input.text.append", text="open example.com")
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == 'open "https://example.com"' and command["mode"] == "drive"
            await ack(ws, command)
            await asyncio.wait_for(session.job, 2)
            await send(ws, "input.text.append", text="open custom:unknown")
            assert "open_scheme_refused" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(session.job, 2)

    asyncio.run(asyncio.wait_for(run(), 6))
