"""One retry for a model blip, only before any line of the turn ran.

A single 429, 5xx, timeout or dropped stream used to end the task with "That
did not work". The brain now plans the same turn once more after a short wait
(1 s, or the server's Retry-After up to 5 s) when nothing of the turn went to
the dispatcher, and a failure that ends the task says what to do next.
Offline: a fake provider, a recording input backend, no model or real input.
"""

import asyncio

import httpx
import pytest

from freefall.decide.fake import FakeDecider
from freefall.providers import _http
from freefall.providers.base import ProviderError, blip_delay, next_step, parse_retry_after
from test_brain import _clicks, _live
from test_unreadable_reply_retry import Planner, turn_of

REQ = httpx.Request("POST", "https://api.example.com/v1/chat")


def run(*replies, max_turns=4, stop_during_wait=False):
    brain, _, backend, _ = _live(
        "", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=max_turns, early_done_threshold=None
    )
    brain.provider = Planner(*replies)
    waits: list[float] = []

    async def no_wait(s):
        waits.append(s)
        if stop_during_wait:
            brain.killswitch.trigger("user")

    brain._blip_sleep = no_wait
    try:
        result = asyncio.run(brain.run("open the report"))
    finally:
        brain.tasks.close()
    return result, brain.provider, backend, waits


@pytest.mark.parametrize(
    "exc",
    [
        ProviderError("HTTP 503 from api.example.com: overloaded", status=503),
        ProviderError("HTTP 429 from api.example.com: rate limited", status=429),
        ProviderError("HTTP 502 from api.example.com: bad gateway"),  # an adapter that sets no status
        httpx.ReadTimeout("timed out", request=REQ),
        httpx.ConnectError("refused", request=REQ),
        httpx.RemoteProtocolError("peer closed connection without sending complete message body", request=REQ),
    ],
)
def test_a_blip_before_any_line_is_planned_once_more(exc):
    result, provider, backend, waits = run(exc, "click 100 200\n", max_turns=1)
    assert len(provider.calls) == 2
    assert _clicks(backend) == 1
    assert result.status != "error", result.error
    assert turn_of(provider.calls[0]) == turn_of(provider.calls[1]) == "Turn 1"
    assert waits == [1.0]


def test_retry_after_is_honoured_up_to_five_seconds():
    assert blip_delay(ProviderError("HTTP 429 from x", status=429, retry_after=3)) == 3
    assert blip_delay(ProviderError("HTTP 429 from x", status=429, retry_after=120)) == 5
    _, _, _, waits = run(ProviderError("HTTP 503 from x", status=503, retry_after=2.5), "click 1 1\n", max_turns=1)
    assert waits == [2.5]
    assert parse_retry_after("7") == 7 and parse_retry_after(" 1.5 ") == 1.5
    assert parse_retry_after("not a date") is None and parse_retry_after("-1") is None
    assert parse_retry_after(None) is None


def test_two_blips_in_a_row_stop_with_a_next_step():
    result, provider, backend, waits = run(
        ProviderError("HTTP 429 from api.example.com: rate limited", status=429),
        ProviderError("HTTP 429 from api.example.com: rate limited", status=429),
        'click 1 1\ndone "never"\n',
    )
    assert len(provider.calls) == 2, "one retry, never a second"
    assert _clicks(backend) == 0
    assert result.status == "error"
    assert result.error.startswith("Wait a minute or pick another model.")
    assert "after one retry" in result.error and "HTTP 429" in result.error


@pytest.mark.parametrize(
    "exc",
    [
        ProviderError("HTTP 401 from api.example.com: invalid key", status=401),
        ProviderError("HTTP 400 from api.example.com: bad request", status=400),
        ProviderError("HTTP 404 from api.example.com: model not found", status=404),
        ProviderError("the planner returned no text"),
    ],
)
def test_other_failures_are_not_retried(exc):
    result, provider, _, waits = run(exc, 'done "never"\n')
    assert len(provider.calls) == 1 and waits == []
    assert result.status == "error"


@pytest.mark.parametrize(
    "status, message",
    [(401, "invalid key"), (401, "XML syntax error"), (403, "tool call parsing failed")],
)
def test_a_refused_key_says_where_to_fix_it(status, message):
    exc = ProviderError(f"HTTP {status} from api.example.com: {message}", status=status)
    result, provider, _, waits = run(exc)
    assert len(provider.calls) == 1 and waits == []
    assert result.status == "error"
    assert result.error.startswith("Re-enter the key in Settings > Models")
    assert "after one retry" not in result.error


def test_a_refused_key_is_not_retried_for_an_earlier_read_error():
    exc = ProviderError("HTTP 403 from api.example.com: access denied", status=403)
    exc.__cause__ = httpx.ReadError("reset", request=REQ)
    result, provider, _, waits = run(exc)
    assert len(provider.calls) == 1 and waits == []
    assert result.status == "error" and result.error.startswith("Re-enter the key")


def test_never_again_once_a_line_of_the_turn_went_out():
    result, provider, backend, waits = run(
        ["click 100 200\n", ProviderError("HTTP 503 from x", status=503)], 'click 100 200\ndone "twice"\n'
    )
    assert len(provider.calls) == 1, "a line of the turn was handed on: planning again could repeat it"
    # Handed to the dispatcher, but the failed stream cancels it before the
    # click is posted (the fake fails on the very next chunk). It still counts
    # as gone: no second plan of this turn.
    assert _clicks(backend) == 0
    assert waits == []
    assert result.status == "error" and result.error.startswith("Try again in a minute")


def test_a_stop_during_the_wait_ends_the_task_without_planning_again():
    result, provider, backend, waits = run(
        ProviderError("HTTP 503 from x", status=503), "click 1 1\n", stop_during_wait=True
    )
    assert waits == [1.0]
    assert len(provider.calls) == 1
    assert _clicks(backend) == 0
    assert result.status == "stopped"


def test_once_per_turn_a_later_turn_may_retry_too():
    blip = ProviderError("HTTP 503 from x", status=503)
    result, provider, backend, waits = run(blip, "click 100 200\n", blip, "click 300 400\n", max_turns=2)
    assert [turn_of(c) for c in provider.calls] == ["Turn 1", "Turn 1", "Turn 2", "Turn 2"]
    assert _clicks(backend) == 2 and waits == [1.0, 1.0]
    assert result.status != "error", result.error


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("kind", ["legacy", "legacy_read", "wrapped", "parse_wrapper", "hidden"])
def test_refusal_order_stops_both_retries(status, kind):
    if kind == "legacy":
        failure = ProviderError(f"HTTP {status} from example.invalid: XML syntax error")
    elif kind == "legacy_read":
        failure = ProviderError(f"HTTP {status} from example.invalid")
    else:
        failure = ProviderError("refused", status=status)
    failure.__cause__ = httpx.ReadError("earlier reset", request=REQ)
    if kind == "wrapped":
        outer = RuntimeError("wrapper")
        outer.__cause__ = failure
    elif kind in ("parse_wrapper", "hidden"):
        outer = ProviderError("tool call parsing failed")
        outer.__context__ = failure
        outer.__suppress_context__ = kind == "hidden"
    else:
        outer = failure
    result, provider, _, waits = run(outer, 'done "unexpected"\n')
    assert result.status == "error" and len(provider.calls) == 1 and not waits


@pytest.mark.parametrize("status", [429, 503, None])
def test_an_earlier_refusal_does_not_hide_the_current_failure(status):
    if status is None:
        current = httpx.ReadError("reset", request=REQ)
    else:
        current = ProviderError("busy", status=status, retry_after=2)
    current.__context__ = ProviderError("earlier refusal", status=403)
    result, provider, _, waits = run(current, 'done "recovered"\n')
    assert result.status == "done" and len(provider.calls) == 2
    assert waits == [2 if status else 1]


def test_quoted_refusal_keeps_parser_recovery():
    exc = ProviderError("ollama error: tool call parsing failed; earlier HTTP 403 from example.invalid")
    result, provider, _, waits = run(exc, 'done "recovered"\n')
    assert result.status == "done" and len(provider.calls) == 2 and not waits


def test_next_steps_by_cause():
    assert next_step(ProviderError("x", status=403)).startswith("Re-enter the key")
    assert next_step(ProviderError("x", status=429)) == "Wait a minute or pick another model."
    assert next_step(ProviderError("HTTP 500 from x: boom")) == "Try again in a minute or pick another model."
    assert next_step(httpx.ConnectTimeout("slow", request=REQ)) == "Check your connection or proxy, then try again."
    wrapped = ProviderError("stream failed")
    wrapped.__cause__ = httpx.ReadError("reset", request=REQ)
    assert next_step(wrapped).startswith("Check your connection") and blip_delay(wrapped) == 1.0
    assert next_step(ProviderError("HTTP 400 from x", status=400)) is None
    assert next_step(ValueError("x")) is None


@pytest.mark.parametrize("host", ["localhost", "localhost.", "127.0.0.1", "[::1]", "[::ffff:127.0.0.1]"])
def test_a_refused_local_server_says_to_start_it(host):
    # Nothing listens at the local model server's port (Ollama not running or
    # not installed): the network is fine, so "check your connection or proxy"
    # sends the user the wrong way.
    local = httpx.Request("POST", f"http://{host}:11434/api/chat")
    wrapped = ProviderError("stream failed")
    wrapped.__cause__ = httpx.ConnectError("All connection attempts failed", request=local)
    assert next_step(wrapped) == (
        "Start your local model server (for Ollama: open the Ollama app or run `ollama serve`), then try again."
    )
    assert blip_delay(wrapped) == 1.0  # still retried once: the server may be starting


def test_a_refused_remote_server_still_says_check_the_connection():
    assert next_step(httpx.ConnectError("refused", request=REQ)) == "Check your connection or proxy, then try again."
    assert next_step(httpx.ConnectError("refused")) == "Check your connection or proxy, then try again."  # no request


@pytest.mark.parametrize(
    "cause", [ConnectionRefusedError(), ExceptionGroup("addresses", [ConnectionRefusedError()] * 2)]
)
def test_local_refusal_can_be_wrapped_by_the_transport(cause):
    request = httpx.Request("POST", "https://localhost:11434/v1")
    error = httpx.ConnectError("All connection attempts failed", request=request)
    error.__cause__ = cause
    assert next_step(error).startswith("Start your local model server")


def test_other_local_connection_errors_keep_the_network_hint():
    request = httpx.Request("POST", "https://localhost:11434/v1")
    denied = httpx.ConnectError("All connection attempts failed", request=request)
    denied.__cause__ = PermissionError()
    stale = ProviderError("invalid response", status=400)
    stale.__context__ = httpx.ConnectError("refused", request=request)
    for error in (httpx.ConnectError("certificate verify failed", request=request), denied, stale):
        assert next_step(error) == "Check your connection or proxy, then try again."


def test_http_errors_carry_the_status_and_retry_after():
    def handler(request):
        return httpx.Response(503, headers={"retry-after": "2"}, json={"error": {"message": "overloaded"}})

    async def go():
        _http._clients.clear()
        loop = asyncio.get_running_loop()
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        _http._clients["https://api.example.com"] = (loop, c)
        try:
            with pytest.raises(ProviderError) as streamed:
                async for _ in _http.sse_json("https://api.example.com/v1/chat", headers={}, payload={}):
                    pass
            with pytest.raises(ProviderError) as posted:
                await _http.post_json("https://api.example.com/v1/chat", headers={}, payload={})
        finally:
            await c.aclose()
            _http._clients.clear()
        return streamed.value, posted.value

    streamed, posted = asyncio.run(go())
    for e in (streamed, posted):
        assert e.status == 503 and e.retry_after == 2
        assert "HTTP 503" in str(e) and "overloaded" in str(e)


def test_the_turn_planned_again_still_gets_the_feedback_of_the_turn_before():
    """The failed call took the previous turn's feedback with it; the retry gets it back."""
    result, provider, _, waits = run(
        "frobnicate 1 2\n", ProviderError("HTTP 503 from x", status=503), 'done "ok"\n', max_turns=3
    )
    assert len(provider.calls) == 3 and waits == [1.0]
    failed, retried = (c["messages"][1].content for c in provider.calls[1:])
    said = "Your last reply had no valid command lines"
    assert said in failed, "turn 2 is told what went wrong in turn 1"
    assert said in retried, "and so is the same turn planned again"
    assert turn_of(provider.calls[1]) == turn_of(provider.calls[2])


@pytest.mark.parametrize("busy_first", [True, False])
def test_mixed_model_failures_still_share_one_retry(busy_first):
    busy = ProviderError("HTTP 503 from fixture", status=503)
    unreadable = ProviderError("ollama error: XML syntax error on line 3: unexpected EOF")
    failures = (busy, unreadable) if busy_first else (unreadable, busy)
    result, provider, backend, waits = run(*failures, max_turns=1)
    assert len(provider.calls) == 2
    assert waits == ([1.0] if busy_first else [])
    assert result.status == "error"
    assert not backend.posted
