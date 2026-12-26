"""Generated PCM, a fake WebSocket peer and mocked HTTP. Never open a microphone or send input."""

import asyncio
import base64
import json
import math
import struct
from types import SimpleNamespace

import httpx
import pytest

from freefall.config import ARK_SEED, Config
from freefall.live import ark
from freefall.providers import _http
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, LiveStartError, Session

from test_providers import sse
from test_server import frame

WORD = b"\x00\x20" * 960 * 6
SILENCE = bytes(960 * 2 * 20)
SENTENCE = WORD + SILENCE


def microphone(s, pcm=SENTENCE):
    s.media(HEADER.pack(2, 0.6, 1) + pcm)


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "test")
    monkeypatch.delenv("FREEFALL_ARK_BASE_URL", raising=False)

    async def send(raw):
        event = json.loads(raw)
        s.events.append((event["type"], event["data"]))
        if event["type"] == "computer.commands":
            for cmd in event["data"]["cmds"]:
                s.resolve(cmd["cmd_id"], {"ok": True})

    # A standalone brain authorizes Live and its planner independently.
    cfg = Config(provider=ARK_SEED, live_provider=ARK_SEED, decider="fake", max_turns=1)
    s = Session(cfg, ws=SimpleNamespace(send=send))
    s.events = []
    s.media(frame())
    yield s
    s.tasks.close()


def events(s, kind):
    return [data for name, data in s.events if name == kind]


def reply(text):
    return sse(
        [
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.output_text.done", "text": text},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
    )


async def hold_mode_change(s, monkeypatch, mode):
    """A control request is waiting for a cancelled transcription to drain."""
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def transcribe(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            closing.set()
            await release.wait()

    monkeypatch.setattr(ark, "recognize", transcribe)
    s.modes.add(mode)
    await s.live_start()
    microphone(s)
    await started.wait()
    change = asyncio.create_task(s.call("set_mode", mode=mode))
    await closing.wait()
    return change, release


@pytest.mark.parametrize("refuse", [False, True])
def test_live_restart_waits_for_the_mode_change_to_report_off(session, monkeypatch, refuse):
    async def run():
        change, release = await hold_mode_change(session, monkeypatch, "background")
        if refuse:
            monkeypatch.delenv("ARK_API_KEY")
        restarting = asyncio.Event()

        async def app():
            # The app sends these in order on one WebSocket. The mode change
            # came through the independent control connection.
            restarting.set()
            await session.receive(json.dumps({"type": "live.stop", "data": {}}))
            await session.receive(json.dumps({"type": "live.start", "data": {"provider": ARK_SEED}}))

        retry = asyncio.create_task(app())
        await restarting.wait()
        release.set()
        await asyncio.gather(change, retry)
        states = events(session, "live.state")
        assert [r["on"] for r in states] == [True, False, not refuse]
        assert not states[1].get("error") and bool(states[2].get("error")) == refuse
        assert session.mode == "background" and bool(session.live) != refuse
        assert not events(session, "live.transcript") and not events(session, "computer.commands")
        await session.close()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_mode_change_rechecks_the_session_after_speech_stops(session, monkeypatch):
    async def run():
        change, release = await hold_mode_change(session, monkeypatch, "background")
        session.acting = True
        release.set()
        with pytest.raises(ValueError, match="busy"):
            await change
        assert session.mode == "drive" and session.live is None
        session.acting = False
        await session.close()

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("case", ["missing", "other_planner", "other_model", "local", "local_model"])
def test_voice_requires_an_explicit_matching_seed_route(session, monkeypatch, case):
    s = session
    spec = ARK_SEED
    if case == "missing":
        monkeypatch.delenv("ARK_API_KEY")
    if case == "other_planner":
        s.cfg.provider = "openai:other"
    if case == "other_model":
        spec = s.cfg.provider = s.cfg.live_provider = "ark:doubao-pro-32k"
    if case.startswith("local"):
        s.cfg.stt = "whisper-local" if case == "local" else "sensevoice:small"
    reason = "matching Doubao Seed model"
    if case == "missing":
        reason = "ARK_API_KEY"
    if case.startswith("local"):
        reason = "voice stays on this Mac"
    with pytest.raises(ValueError if case.startswith("local") else LiveStartError, match=reason):
        asyncio.run(s.live_start(spec))
    assert not s.live and events(s, "live.state")[-1]["on"] is False


@pytest.mark.parametrize("stt", ["whisper-local", "sensevoice:small"])
def test_local_speech_explains_clips_once_on_a_doubao_live_request(session, stt):
    session.cfg.stt = stt
    # No provider override. The brain must describe the selected Live route.
    asyncio.run(session.receive(json.dumps({"type": "live.start", "data": {}})))
    assert session.live is None
    [(kind, data)] = session.events
    assert kind == "live.state" and not data["on"] and data["provider"] == ARK_SEED
    error = data["error"]
    assert ("Voice stays on this Mac" if stt == "whisper-local" else stt) in error
    assert "voice clip" in error and "Ark" in error and "pause" in error
    assert "stream" not in error


def test_seed_planner_with_realtime_live_still_explains_streaming(session):
    session.cfg.stt = "whisper-local"
    session.cfg.live_provider = "gemini-live:gemini-4-live"
    with pytest.raises(ValueError, match="voice stays on this Mac"):
        asyncio.run(session.live_start())
    message = events(session, "live.state")[-1]["error"]
    assert "stream" in message and "Ark" not in message


def test_only_an_addressed_utterance_reaches_the_planner_on_the_current_frame(session, monkeypatch):
    s = session
    requests = []
    responses = iter(
        [
            '{"transcript":"下午见","addressed":false}',
            r'{"transcript":"请指出搜索框\ud83d\udd0d","addressed":true}',
            'say "在左边"\ndone "已指出"\n',
        ]
    )

    def http(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 2:
            s.media(frame(seq=18, color="blue"))  # changed while transcribing
        return reply(next(responses))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
            monkeypatch.setattr(_http, "client", lambda *_: client)
            await s.receive(json.dumps({"type": "live.start", "data": {"provider": ARK_SEED}}))
            assert events(s, "live.state")[-1]["provider"] == ARK_SEED
            microphone(s, SILENCE)
            assert not requests and not s.audio and not s.live.turn
            microphone(s)
            await s.live.turn
            assert len(requests) == 1 and not s.job and not events(s, "live.transcript")
            for i in range(0, len(SENTENCE), 314):
                microphone(s, SENTENCE[i : i + 314])
            await asyncio.wait_for(s.live.turn, 3)
            assert [t["text"] for t in events(s, "live.transcript")] == ["请指出搜索框🔍"]
            assert len(requests) == 3
            for body in requests[:2]:
                parts = body["input"][-1]["content"]
                assert len(parts) == 1 and parts[0]["audio_url"].startswith("data:audio/wav;base64,UklGR")
                assert body["text"]["format"]["type"] == "json_object"
            assert all(not body["store"] and body["model"] == ARK_SEED.split(":")[1] for body in requests)
            newest = requests[2]["input"][-1]["content"][-1]["image_url"]
            assert base64.b64decode(newest.split(",")[1]) == s.ring.newest().jpeg
            assert all(cmd["mode"] == "drive" for batch in events(s, "computer.commands") for cmd in batch["cmds"])
            assert events(s, "say") == [{"text": "在左边"}]
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "data",
    [
        '{"transcript":"send","addressed":"true"}',
        '{"transcript":"send","addressed":1}',
        '{"transcript":"send","addressed":false,"addressed":true}',
        '{"transcript":"send","addressed":true,"lines":["click 1 1"]}',
        '{"transcript":null,"addressed":true}',
        r'{"transcript":"send \ud800","addressed":true}',
        r'{"transcript":"send \udfff","addressed":true}',
        "not json",
    ],
)
def test_malformed_speech_never_starts_a_job(session, monkeypatch, data):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply(data))) as client:
            monkeypatch.setattr(_http, "client", lambda *_: client)
            await session.live_start(ARK_SEED)
            microphone(session)
            await session.live.turn
            assert not session.job and not events(session, "live.transcript")
            errors = events(session, "error")
            assert errors and "send" not in str(errors) and data not in str(errors)
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("status", [401, 403, 404, 429, 503, 200, "stale"])
def test_direct_ark_speech_keeps_the_http_status_but_not_the_response(session, monkeypatch, filtered, status):
    s = session
    live = s.live = ark.ArkConversation(s, ARK_SEED)
    requests = []

    def fail(request):
        requests.append(request.url.path)
        if status == "stale":
            if filtered:
                live._caption_seq += 1
            else:
                live.generation += 1
            return httpx.Response(403, json={"error": {"message": "private"}})
        if status == 200:
            return sse([{"type": "error", "error": {"code": 403, "message": "private"}}])
        return httpx.Response(status, json={"error": {"message": "private, quotes HTTP 418"}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
            monkeypatch.setattr(_http, "client", lambda *_: client)
            live.scope = live._scope()
            live.previous_job = s.job
            if filtered:
                live.microphone = SimpleNamespace(process=lambda pcm: pcm)
                live._pending_phrases = 1
                await live._check_phrase((live.scope, s.job), WORD, live._caption_seq)
            else:
                ready = asyncio.get_running_loop().create_future()
                ready.set_result(None)
                await live._finish(live.generation, ready, WORD)
        assert len(requests) == 1 and requests[0].endswith("/responses")
        assert not s.job and not events(s, "computer.commands") and not events(s, "live.transcript")
        if status == "stale":
            assert not events(s, "error")
            return
        fallback = (
            "语音核对失败，未提交此句。" if filtered else "Doubao Live could not process that request. Try again."
        )
        message = fallback if status == 200 else f"Transcription failed (HTTP {status})."
        assert events(s, "error") == [{"code": "audio", "message": message}]

    asyncio.run(run())


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize(
    "source", ["account", "upstream", "busy", "other", "no_status", "old", "no_proof", "in_band", "legacy"]
)
def test_gateway_speech_status_is_scoped_to_the_current_phrase(session, monkeypatch, filtered, source):
    from freefall.config import RAIXIS_SEED
    from freefall.providers.base import ProviderError, UpstreamAuthError

    s = session
    s.cfg.provider = s.cfg.live_provider = RAIXIS_SEED
    s.platform = "windows"
    s.owner = True
    s.owner_proof = None if source == "no_proof" else "a" * 64
    s.capabilities.add("live")
    if source == "legacy":
        s.desktop = SimpleNamespace(send=lambda *a, **kw: None)
    live = s.live = ark.ArkConversation(s, RAIXIS_SEED, verified_logged_in=True)

    async def reject(*_):
        if source == "old":
            if filtered:
                live._caption_seq += 1
            else:
                live.generation += 1
        if source == "upstream":
            raise UpstreamAuthError("private sample", status=502, vendor="raixis")
        vendor = "ark" if source == "other" else "raixis"
        status = {"no_status": None, "busy": 429}.get(source, 401)
        error = ProviderError("private sample quoting Raixis HTTP 404", status=status, vendor=vendor)
        if source == "in_band":
            error.stream_output = False
        raise error

    monkeypatch.setattr(ark, "recognize", reject)

    async def run():
        live.scope = live._scope()
        live.previous_job = s.job
        if filtered:
            live.microphone = SimpleNamespace(process=lambda pcm: pcm)
            live._pending_phrases = 1
            await live._check_phrase((live.scope, s.job), WORD, live._caption_seq)
        else:
            ready = asyncio.get_running_loop().create_future()
            ready.set_result(None)
            await live._finish(live.generation, ready, WORD)
        assert not s.job and not events(s, "computer.commands") and not events(s, "live.transcript")
        if source == "old":
            assert not events(s, "error")
            return
        fallback = (
            "语音核对失败，未提交此句。" if filtered else "Doubao Live could not process that request. Try again."
        )
        expected = {
            "account": "请检查锐识账号登录和实时语音权限",
            "legacy": "请检查锐识账号登录和实时语音权限",
            "upstream": "锐识上游语音服务认证失败，请稍后重试。",
            "busy": "锐识实时请求过于频繁，请稍后重试。",
        }
        assert events(s, "error") == [{"code": "audio", "message": expected.get(source, fallback)}]

    asyncio.run(run())


def test_cancelled_transcript_cannot_come_back_after_new_speech(session, monkeypatch):
    s = session
    started = asyncio.Event()

    async def recognize(*_):
        if started.is_set():
            return "停止。"
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return "send anyway"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        microphone(s)
        old = s.live.turn
        await asyncio.wait_for(started.wait(), 1)
        microphone(s, WORD)
        await asyncio.wait_for(old, 1)
        microphone(s, SILENCE)
        await s.live.turn
        assert not s.job and [t["text"] for t in events(s, "live.transcript")] == ["停止。"]
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("during", ["speech", "escape", "off"])
def test_interrupt_a_running_plan_before_the_first_command(session, monkeypatch, during):
    s = session
    planning = asyncio.Event()

    async def recognize(*_):
        return "查找日历"

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            planning.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                yield "click 10 10\n"  # late completion from a cancelled transport

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
        await s.live_start(ARK_SEED)
        microphone(s)
        await asyncio.wait_for(planning.wait(), 2)
        if during == "speech":
            s.pending["other"] = asyncio.get_running_loop().create_future()
            microphone(s, WORD)  # no pause or second transcript yet
            await asyncio.wait_for(s.live.ready, 2)
            assert not s.pending.pop("other").done()
        elif during == "escape":
            await s.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "escape"}}))
        else:
            await s.live_stop()
        assert (s.live is not None) == (during == "speech")
        assert s.job.done() and s.current is None and not s.turn_busy()
        assert not events(s, "computer.commands") and not s.pending
        await s.close()

    asyncio.run(run())


def test_cutoff_discards_the_tail_then_accepts_the_next_whole_sentence(session, monkeypatch):
    s = session
    clips = []

    async def recognize(_, pcm, rate):
        clips.append(pcm)
        return "stop"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        for _ in range(25):  # 25 x 1.2 s reaches the actual 30 s cap.
            microphone(s, WORD * 5)
        microphone(s, WORD)  # tail without a pause
        microphone(s, SILENCE)
        await s.live.turn
        assert not clips and events(s, "error")
        microphone(s)
        await s.live.turn
        assert len(clips) == 1 and not s.job
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("during", ["mode", "share", "stop", "other_task", "guard", "provider_timeout"])
def test_late_reply_is_not_an_instruction_after_context_changes(session, monkeypatch, during):
    s = session
    started = asyncio.Event()
    release = asyncio.Event()

    async def recognize(*_):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # deliberately emulate a transport that returns after cancellation
        return "open the last file"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        agent = s.live
        if during == "provider_timeout":
            agent.timeout = 0.01
        microphone(s)
        await asyncio.wait_for(started.wait(), 1)
        if during == "mode":
            s.modes.add("background")
            await s.call("set_mode", mode="background")
            assert not s.live
        elif during == "share":
            s.target_app = "Different window"
        elif during == "other_task":
            s.job = asyncio.create_task(asyncio.sleep(0))
            await s.job
        elif during == "stop":
            await s.stop()
        elif during == "guard":
            s.frame_guard = SimpleNamespace(tripped=True)
        if during != "provider_timeout":
            release.set()
        await asyncio.wait_for(asyncio.gather(agent.turn, return_exceptions=True), 1)
        assert not s.tasks.list() and not events(s, "live.transcript")
        if during == "provider_timeout":
            assert events(s, "error")
        await s.close()

    asyncio.run(run())


def test_unrelated_work_owns_the_entire_utterance_even_if_it_finishes_mid_word(session, monkeypatch):
    s = session
    calls = []

    async def recognize(*args):
        calls.append(args)
        return "stop"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        other = asyncio.Event()
        s.job = asyncio.create_task(other.wait())
        microphone(s, WORD)
        other.set()
        assert await s.job
        microphone(s, WORD + SILENCE)
        assert not s.live.turn and not calls
        microphone(s)
        await s.live.turn
        assert len(calls) == 1
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["stop", "odd_sample", "oversize"])
def test_never_send_the_rest_of_a_cut_sentence(session, monkeypatch, reason):
    s = session
    clips = []

    async def recognize(_, pcm, rate):
        clips.append(pcm)
        return "cancel"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        microphone(s, WORD)
        if reason == "stop":
            await s.stop()
        else:
            with pytest.raises(ValueError):
                microphone(s, b"x" if reason == "odd_sample" else bytes(96002))
        microphone(s)
        assert not clips and not s.live.turn
        microphone(s)
        await s.live.turn
        assert len(clips) == 1
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "quiet_ms, onset_ms, gap_ms",
    [(800, 20, 0), (820, 20, 0), (800, 20, 40), (820, 0, 0), (20, 0, 0)],
)
def test_stop_between_audio_blocks(session, monkeypatch, quiet_ms, onset_ms, gap_ms):
    s = session
    clips = []

    async def recognize(_, pcm, rate):
        clips.append(pcm)
        return "cancel"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        samples_per_ms = s.live.rate // 1000
        # At 800 ms the onset is still in a partial block. At 820 ms the VAD has seen it.
        quiet = b"\x01\x00" * (samples_per_ms * quiet_ms)  # mark the pre-Stop samples
        microphone(s, quiet + WORD[: 2 * samples_per_ms * onset_ms])
        await s.stop()
        s.media(frame(seq=18))
        if onset_ms:
            microphone(s, bytes(2 * samples_per_ms * gap_ms) + SENTENCE)
            assert s.live.turn is None and not clips
        microphone(s)
        assert s.live.turn is not None
        await s.live.turn
        assert len(clips) == 1 and WORD in clips[0]
        assert b"\x01\x00" not in clips[0]
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("bad_size", [0, 1, 96002], ids=["onset", "odd", "oversize"])
def test_repeated_stop_counts_only_silence_since_the_cut(session, bad_size):
    async def run():
        s = session
        s.cfg.live_silence_ms = 700
        await s.live_start(ARK_SEED)
        microphone(s, SILENCE)
        if bad_size:
            with pytest.raises(ValueError):
                microphone(s, bytes(bad_size))
        else:
            microphone(s, WORD[:960])  # 20 ms of speech
        await s.stop()
        microphone(s, bytes(48 * 680))
        await s.stop()
        assert s.live.discard
        microphone(s, bytes(48 * 20))  # The pause is complete but the block is not.
        await s.stop()
        assert not s.live.discard
        await s.close()

    asyncio.run(run())


@pytest.fixture
def captured_clips(monkeypatch):
    """Record only the audio offered for transcription. Never start the planner."""
    clips = []

    async def recognize(_, pcm, rate):
        clips.append(pcm)
        return "cancel"

    monkeypatch.setattr(ark, "recognize", recognize)
    return clips


def feed_after_stop(session, tail, gap, fresh, pause_ms=700):
    """Cut the first word, then feed its tail and a new phrase across 40 ms packets."""
    s = session

    async def run():
        s.cfg.live_silence_ms = pause_ms
        await s.live_start(ARK_SEED)
        try:
            microphone(s, WORD[:960])  # 20 ms onset
            await s.stop()
            s.media(frame(seq=18))
            pcm = tail + gap + fresh + bytes(48 * (pause_ms + 80))
            for offset in range(0, len(pcm), 1920):
                microphone(s, pcm[offset : offset + 1920])
            if s.live.turn:
                await s.live.turn
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "pause_ms, tail_samples",
    [(700, 960), (720, 960), (740, 960), (760, 960), (700, 480), (700, 492), (2000, 960)],
)
def test_new_sentence_after_an_exact_pause(session, captured_clips, pause_ms, tail_samples):
    tail = b"\x00\x10" * tail_samples
    feed_after_stop(session, tail, bytes(48 * pause_ms), WORD, pause_ms)
    assert len(captured_clips) == 1 and WORD in captured_clips[0]
    assert b"\x00\x10" not in captured_clips[0]


@pytest.mark.parametrize("silence_samples", [16_799, 16_800, 16_801])
@pytest.mark.parametrize("soft_tail", [True, False])
def test_soft_speech_at_either_edge_of_the_pause(session, captured_clips, silence_samples, soft_tail):
    # 700 ms is exactly 16,800 samples. One missing sample still joins the words.
    tail = (b"\xf0\x00" if soft_tail else b"\x00\x10") * 492  # 20.5 ms
    fresh = WORD if soft_tail else b"\xf0\x00" * 5760
    feed_after_stop(session, tail, bytes(2 * silence_samples), fresh)
    if silence_samples < 16_800:
        assert not captured_clips
    else:
        assert len(captured_clips) == 1 and fresh in captured_clips[0]
        assert tail[:2] not in captured_clips[0]


@pytest.mark.parametrize("silence_samples", [16_799, 16_800])
def test_pause_after_a_zero_crossing(session, captured_clips, silence_samples):
    # The 200 Hz tail crosses zero at sample 480 but continues for 12 more samples.
    tail = b"".join(struct.pack("<h", round(400 * math.sin(2 * math.pi * i / 120))) for i in range(492))
    feed_after_stop(session, tail, bytes(2 * silence_samples), WORD)
    assert len(captured_clips) == int(silence_samples >= 16_800)


@pytest.mark.parametrize("extra_ms", [0, 5, 100])
def test_isolated_noise_peaks_do_not_hold_a_cancelled_turn_open(session, captured_clips, extra_ms):
    # One sample above the level threshold per millisecond, with quiet gaps.
    room = (bytes(46) + b"\xf0\x00") * 700 + bytes(48 * extra_ms)
    feed_after_stop(session, b"\x00\x10" * 960, room, WORD)
    assert len(captured_clips) == 1 and WORD in captured_clips[0]


@pytest.mark.parametrize("lead_ms, onset_ms, silence_ms", [(820, 20, 0), (820, 20, 420), (805, 10, 10)])
def test_stop_remembers_a_quiet_onset_even_after_pre_roll(session, captured_clips, lead_ms, onset_ms, silence_ms):
    s = session

    async def run():
        s.cfg.live_silence_ms = 700
        await s.live_start(ARK_SEED)
        try:
            # -42.7 dBFS alone, but below -45 when pooled with the preceding silence.
            microphone(s, bytes(48 * lead_ms) + b"\xf0\x00" * (24 * onset_ms) + bytes(48 * silence_ms))
            await s.stop()
            s.media(frame(seq=18))
            microphone(s)
            if s.live.turn:
                await s.live.turn
            assert not captured_clips
            microphone(s)
            await s.live.turn
            assert len(captured_clips) == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("extra_samples", [0, 492])
def test_complete_pause_closes_the_phrase_without_waiting_for_the_next_word(session, captured_clips, extra_samples):
    s = session

    async def run():
        s.cfg.live_silence_ms = 700
        await s.live_start(ARK_SEED)
        try:
            first = WORD + b"\x00\x20" * extra_samples
            second = b"\x00\x10" * 5760
            pause = bytes(2 * 16_800)
            microphone(s, first + pause[:-2])
            assert s.live.turn is None
            microphone(s, pause[-2:])
            assert s.live.turn is not None
            await s.live.turn
            microphone(s, second + pause)
            await s.live.turn
            assert captured_clips == [first + pause, second + pause]
        finally:
            await s.close()

    asyncio.run(run())


def test_new_phrase_in_the_same_packet_supersedes_pending_transcription(session, captured_clips):
    s = session

    async def run():
        s.cfg.live_silence_ms = 700
        await s.live_start(ARK_SEED)
        try:
            pause = bytes(2 * 16_800)
            latest = b"\x00\x10" * 5760
            # The second phrase starts before the first transcription can run.
            microphone(s, WORD + pause + latest + pause)
            assert s.live.turn is not None
            await s.live.turn
            assert captured_clips == [latest + pause]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("speak", [False, True])
def test_an_option_from_a_question_is_only_an_echo_when_spoken(session, monkeypatch, speak):
    s = session

    async def recognize(*_):
        return "查看日历"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script='done "ok"\n'))
        try:
            await s.live_start(ARK_SEED, speak=speak)
            await s.emit("say", text="你想查看天气还是查看日历？")
            microphone(s)
            await asyncio.wait_for(s.live.turn, 3)
            heard = [t["text"] for t in events(s, "live.transcript") if t["role"] == "user"]
            assert heard == ([] if speak else ["查看日历"])
            assert [t.title for t in s.tasks.list()] == ([] if speak else ["查看日历"])
        finally:
            await s.close()

    asyncio.run(run())


def test_playback_echo_does_not_become_an_instruction(session, monkeypatch):
    s = session

    async def recognize(*_):
        return "请点击搜索。"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED, speak=True)
        await s.emit("say", text="请点击搜索")
        microphone(s)
        await s.live.turn
        assert not s.job and not events(s, "live.transcript")
        await s.close()

    asyncio.run(run())


def test_bench_rejects_a_clip_backend_before_starting_realtime_tools(capsys):
    from freefall.bench_live import bench_live

    args = SimpleNamespace(live_provider=ARK_SEED, modes="live")
    assert asyncio.run(bench_live(args, Config())) == 2
    assert "realtime" in capsys.readouterr().out


@pytest.mark.parametrize(
    "mode, speech",
    [
        ("background", "允许"),
        ("drive", "好的"),
        ("drive", "停止。"),
        ("drive", "拒绝"),
        ("drive", "late"),
        ("drive", "tail"),
        ("drive", "timeout"),
    ],
)
def test_spoken_requests_keep_the_mode_and_its_confirmation_gate(session, monkeypatch, mode, speech):
    from brain_host import as_brain_host
    from test_server import DELETE

    as_brain_host(monkeypatch, "macos")
    s = session
    s.platform = "macos"
    s.mode, s.modes = mode, {mode}
    if speech == "timeout":
        request = s.request

        async def short_request(key, kind, timeout, **data):
            if kind == "confirm.request":
                assert timeout == data["countdown_s"] == 60
                timeout = 0.5
            return await request(key, kind, timeout, **data)

        monkeypatch.setattr(s, "request", short_request)
    planner = FakeProvider(script=DELETE + "\n")
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def recognize(*_):
        return "请删除选中的文件"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        microphone(s)
        if mode in ("background", "drive"):
            async with asyncio.timeout(3):
                while not events(s, "confirm.request"):
                    await asyncio.sleep(0.01)
            request = events(s, "confirm.request")[0]
            key = request["confirm_id"]
            entered, release = asyncio.Event(), asyncio.Event()

            async def answer(*_):
                entered.set()
                if speech == "late":
                    await release.wait()
                    return "停"
                return speech

            monkeypatch.setattr(ark, "recognize", answer)
            job = s.job
            microphone(s, WORD[:960] if speech == "tail" else WORD)
            await asyncio.sleep(0)
            assert not job.cancelling() and not s.pending[key].done()
            if speech != "tail":
                microphone(s, SILENCE)
                await asyncio.wait_for(entered.wait(), 1)
            assert not events(s, "computer.commands")
            if speech not in ("停止。", "拒绝", "timeout"):
                assert not s.pending[key].done()
                await s.receive(
                    json.dumps(
                        {
                            "type": "confirm.reply",
                            "data": {"confirm_id": key, "approved": mode == "drive"},
                        }
                    )
                )
                release.set()
            await asyncio.wait_for(asyncio.shield(job), 3)
            if speech == "tail":
                microphone(s, SENTENCE)
                await asyncio.sleep(0)
                assert not entered.is_set()
            assert s.job is job and key not in s.pending
        await asyncio.wait_for(asyncio.gather(s.live.turn, return_exceptions=True), 3)
        assert planner.calls
        cmds = [c for batch in events(s, "computer.commands") for c in batch["cmds"]]
        allowed = mode == "drive" and speech not in ("停止。", "拒绝", "timeout")
        assert [c["line"] for c in cmds] == ([DELETE] if allowed else [])
        assert all(c["mode"] == mode for c in cmds)
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("late", ["拒绝", "允许本次"])
def test_late_decisions_do_not_cross_consecutive_live_requests(session, monkeypatch, late):
    from brain_host import as_brain_host
    from test_server import DELETE

    as_brain_host(monkeypatch, "macos")
    s = session
    s.platform = "macos"
    s.mode, s.modes = "drive", {"drive"}
    planner = FakeProvider(script=(DELETE + "\n") * 2)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def recognize(*_):
            if not events(s, "confirm.request"):
                return "请删除选中的文件"
            started.set()
            await release.wait()
            return late

        async def wait_for_request(n):
            async with asyncio.timeout(3):
                while len(events(s, "confirm.request")) < n:
                    await asyncio.sleep(0.01)
            return events(s, "confirm.request")[n - 1]["confirm_id"]

        async def decide(key, approved):
            await s.receive(
                json.dumps(
                    {
                        "type": "confirm.reply",
                        "data": {"confirm_id": key, "approved": approved},
                    }
                )
            )

        monkeypatch.setattr(ark, "recognize", recognize)
        await s.live_start(ARK_SEED)
        microphone(s)
        first = await wait_for_request(1)
        job = s.job
        microphone(s)
        await asyncio.wait_for(started.wait(), 1)
        await decide(first, True)
        second = await wait_for_request(2)
        assert second != first and s.job is job
        release.set()
        await asyncio.sleep(0)
        await decide(first, True)
        assert not any("confirm_id" in t for t in events(s, "live.transcript"))
        assert not s.pending[second].done()
        await decide(second, False)
        await asyncio.wait_for(asyncio.shield(job), 3)
        assert [c["line"] for batch in events(s, "computer.commands") for c in batch["cmds"]] == [DELETE]
        await s.close()

    asyncio.run(run())


def test_live_start_retry_and_stop_over_the_v1_wire(monkeypatch):
    from test_server import client, send, until

    async def run():
        monkeypatch.delenv("ARK_API_KEY", raising=False)
        monkeypatch.delenv("FREEFALL_ARK_BASE_URL", raising=False)
        async with client() as (ws, s):
            s.cfg.provider = ARK_SEED
            s.cfg.live_provider = ARK_SEED
            s.cfg.stt = ARK_SEED
            await send(ws, "live.start", provider=ARK_SEED)
            assert "ARK_API_KEY" in (await until(ws, "live.state", on=False))["error"]
            monkeypatch.setenv("ARK_API_KEY", "test")
            await send(ws, "live.start")  # use the authorized Live default from the brain
            state = await until(ws, "live.state", on=True)
            assert state["provider"] == ARK_SEED
            assert state["audio_rate"] == 24_000 and state.get("fps") is None
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: reply('{"transcript":"停止","addressed":true}'))
            ) as http:
                monkeypatch.setattr(_http, "client", lambda *_: http)
                await ws.send(HEADER.pack(2, 1.0, 1) + SENTENCE)
                await until(ws, "live.transcript", role="user", text="停止", final=True)
                await send(ws, "live.stop")
                await until(ws, "live.state", on=False)
                assert not s.live and not s.job and not s.audio

    asyncio.run(run())


@pytest.mark.parametrize("bridge", [True, False])
@pytest.mark.parametrize("receipt", ["verified", "missing", "other"])
def test_windows_live_native_open_needs_exact_receipt(session, monkeypatch, receipt, bridge):
    from brain_host import as_brain_host
    from freefall.config import RAIXIS_SEED

    as_brain_host(monkeypatch, "windows")

    async def run():
        s = session
        s.cfg.provider = RAIXIS_SEED
        s.platform, s.mode, s.modes, s.owner = "windows", "drive", {"drive"}, True
        records, lines, reads, sent = [], [], [], []
        s.owner_proof = "verified"
        s.capabilities.update({"ax.query", "input.open_app"})

        def desktop_send(event, **data):
            records.append((event, data))
            if event == "ack" and receipt == "verified":
                # The client supplies a new shared frame after the launch receipt.
                asyncio.get_running_loop().call_soon(s.media, frame(seq=18, color="blue"))

        if bridge:
            s.desktop = SimpleNamespace(send=desktop_send, surface=lambda *_: None)
        live = s.live = ark.ArkConversation(s, RAIXIS_SEED, verified_logged_in=True)
        original = s.ws.send

        async def send(raw):
            msg = json.loads(raw)
            if msg["type"] == "ax.query" and "open_cmd_id" in msg["data"]:
                reads.append(msg["data"]["open_cmd_id"])
                s.resolve(msg["data"]["query_id"], {"open_state": "foreground"})
                return
            if msg["type"] != "computer.commands":
                return await original(raw)
            for cmd in msg["data"]["cmds"]:
                lines.append(cmd["line"])
                sent.append(cmd["cmd_id"])
                observed = {"via": "windows-app", "open": "app", "opened_app": "微信" if receipt == "other" else "飞书"}
                s.resolve(cmd["cmd_id"], {"ok": True, "observed": None if receipt == "missing" else observed})
                if not bridge and receipt == "verified":
                    asyncio.get_running_loop().call_soon(s.media, frame(seq=18, color="blue"))

        async def submit():
            await s.start("打开飞书", provider=live.backend.name)
            live.job, live.task_id = s.job, s.current
            await live.job

        s.ws.send = send
        try:
            live.turn = asyncio.create_task(submit())
            await asyncio.wait_for(live.turn, 4)
            assert lines == ['open "飞书"']
            done = [m for e, m in records if e == "live" and m.get("state") == "done"]
            if bridge:
                assert len(done) == int(receipt == "verified")
            assert reads == (sent if receipt == "verified" else [])
            assert bool(events(s, "error")) == (receipt != "verified")
        finally:
            s.desktop = None
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "request_text,mode,private,owner,expected",
    [
        ("打开计算器", "drive", False, True, "open"),
        ("向下滚动", "drive", False, True, "scroll"),
        ("打开飞书，查看未读消息", "drive", False, True, "planner"),
        ("打开飞书", "background", False, True, "planner"),
        ("打开飞书", "drive", True, True, "planner"),
        ("打开飞书", "drive", False, False, "planner"),
        ("open https://example.com", "drive", False, True, "planner"),
        ('type "secret"', "drive", False, True, "planner"),
        ("press enter", "drive", False, True, "planner"),
    ],
)
def test_windows_live_route(session, monkeypatch, request_text, mode, private, owner, expected):
    from freefall.config import RAIXIS_SEED

    class Planner(Exception):
        pass

    async def planning(*_):
        raise Planner()

    async def run():
        s = session
        s.cfg.provider = RAIXIS_SEED
        s.platform, s.mode, s.modes, s.owner = "windows", mode, {mode}, owner
        s.desktop = SimpleNamespace()
        s.owner_proof = "verified"
        s.capabilities.add("input.open_app")
        if private:
            s.target_app, s.capture_mode = "Sample", "app"
        live = s.live = ark.ArkConversation(s, RAIXIS_SEED, verified_logged_in=True)
        monkeypatch.setattr(s, "_require_key_async", planning)
        monkeypatch.setattr(s, "start_instant", lambda text, intent, *args, **kwargs: intent.kind)
        live.turn = asyncio.create_task(s.start(request_text, provider=live.backend.name))
        try:
            try:
                route = await live.turn
            except Planner:
                route = "planner"
            assert route == expected
        finally:
            s.desktop = None
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change, expected",
    [
        ("before_queue", []),
        ("queued", []),
        ("discard", []),
        ("filtered", ["filter"]),
        ("decoded", ["filter", "local"]),
        ("none", ["filter", "local", "preview"]),
    ],
)
def test_windows_preview_rechecks_the_utterance_scope(session, change, expected):
    async def run():
        s = session
        await s.live_start(ARK_SEED)
        live = s.live
        calls = []

        def stage(event, **data):
            if event == "speech_stage" and data["stage"] == "preview":
                calls.append("preview")

        async def filtered(pcm):
            calls.append("filter")
            if change == "filtered":
                s.target_app = "Other"
            return pcm

        async def draft(pcm, rate):
            calls.append("local")
            if change == "decoded":
                s.target_app = "Other"
            return "本机草稿"

        s.desktop = SimpleNamespace(send=stage)
        live.microphone = SimpleNamespace()
        live._preview_audio = filtered
        live.captioner = SimpleNamespace(transcribe=draft)
        try:
            microphone(s, WORD)
            if change == "before_queue":
                s.target_app = "Other"
            microphone(s, SILENCE[: 960 * 2 * 8])
            if change == "queued":
                s.target_app = "Other"
            if change == "discard":
                live._discard_audio(gap=True)
            if live._preview is not None:
                await asyncio.wait_for(live._preview, 2)
            assert calls == expected
            assert not events(s, "live.transcript") and not events(s, "computer.commands")
        finally:
            s.desktop = None
            await s.close()

    asyncio.run(run())


def test_windows_current_preview_can_arrive_during_recognition(session, monkeypatch):
    async def run():
        s = session
        await s.live_start(ARK_SEED)
        live = s.live
        stages = []
        recognizing, finish = asyncio.Event(), asyncio.Event()

        async def draft(pcm, rate):
            await recognizing.wait()
            return "本机草稿"

        async def recognize(*_):
            recognizing.set()
            await finish.wait()
            return ""

        monkeypatch.setattr(ark, "recognize", recognize)
        s.desktop = SimpleNamespace(send=lambda event, **data: stages.append(data.get("stage")))
        live.microphone = SimpleNamespace(process=lambda pcm: pcm)
        live.captioner = SimpleNamespace(transcribe=draft)
        try:
            microphone(s)
            await asyncio.wait_for(live._preview, 2)
            assert stages == ["onset", "checking", "recognizing", "preview"]
            assert not events(s, "live.transcript") and not events(s, "computer.commands")
            finish.set()
            await asyncio.wait_for(live._listening.wait(), 2)
            assert stages[-1] == "ignored"
        finally:
            finish.set()
            s.desktop = None
            await s.close()

    asyncio.run(run())


def test_windows_skips_a_queued_draft_after_the_next_phrase_starts(session, monkeypatch):
    from freefall import raixis_auth
    from freefall.config import RAIXIS_SEED
    from freefall.server import windows_ui

    s = session
    filtered, final, drafts = [], [], []

    def process(pcm):
        filtered.append(pcm)
        return pcm

    async def recognize(provider, pcm, rate):
        final.append(pcm)
        return ""

    async def caption(pcm, rate):
        drafts.append(pcm)
        return "本机草稿"

    def packets(sample, count):
        payload = base64.b64encode(sample * 1024).decode("ascii")
        for _ in range(count):
            windows_ui._receive({"pcm": payload})

    monkeypatch.setenv("STARDIVE_LIVE", "1")
    monkeypatch.setattr(windows_ui, "_session", s)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr(ark, "recognize", recognize)
    s.owner = True
    s.cfg.provider = s.cfg.live_provider = s.cfg.stt = RAIXIS_SEED
    s.desktop = SimpleNamespace(send=lambda *a, **kw: None)

    async def run():
        try:
            await s.live_start()
            s.live.microphone = SimpleNamespace(process=process)
            s.live.vad.pre_blocks = 13
            s.live.vad.min_db = -58.0
            s.live.captioner = SimpleNamespace(transcribe=caption)
            # Both utterances have arrived before the preview task gets a turn.
            for sample in (b"\x00\x20", b"\x00\x30"):
                packets(sample, 10)
                packets(b"\x00\x00", 20)
            assert s.live._preview is not None
            await asyncio.wait_for(asyncio.gather(*s.live.pending), 4)
            assert len(final) == 2 and final[0] != final[1]
            assert filtered == final and not drafts
            assert not events(s, "live.transcript") and not events(s, "computer.commands")
        finally:
            s.desktop = None
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("matched", [True, False])
def test_windows_preview_cannot_act_or_overwrite_final(session, monkeypatch, matched):
    async def run():
        s = session
        await s.live_start(ARK_SEED)
        live = s.live
        stages = []
        s.desktop = SimpleNamespace(send=lambda event, **m: stages.append(m.get("stage")))
        waiting, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def draft(pcm, rate):
            waiting.set()
            await release.wait()
            return "草稿不要执行"

        async def recognize(*_):
            calls.append(True)
            return ""

        monkeypatch.setattr(ark, "recognize", recognize)
        live.captioner = SimpleNamespace(transcribe=draft)
        live.microphone = SimpleNamespace(process=lambda pcm: pcm if matched else b"")
        try:
            microphone(s, WORD + SILENCE[: 960 * 2 * 8])
            assert stages == ["onset"]
            if matched:
                await asyncio.wait_for(waiting.wait(), 2)
            else:
                await asyncio.wait_for(live._preview, 2)
                assert not waiting.is_set()
            microphone(s, SILENCE)
            await asyncio.wait_for(live._listening.wait(), 3)
            release.set()
            await asyncio.wait_for(live._preview, 2)
            assert len(calls) == int(matched)
            assert stages[-1] == "ignored" and "preview" not in stages
            assert not events(s, "live.transcript") and not events(s, "computer.commands")
        finally:
            s.desktop = None
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("heard", ["", "嗯。", "打开日历", "停止"])
def test_windows_candidate_pauses_before_cancelling(session, monkeypatch, heard):
    async def run():
        s = session
        await s.live_start(ARK_SEED)
        live = s.live
        live.microphone = SimpleNamespace(process=lambda pcm: pcm)
        s.job = live.job = asyncio.create_task(asyncio.sleep(30))
        job = s.job
        transcribing, resume = asyncio.Event(), asyncio.Event()

        async def recognize(*_):
            transcribing.set()
            await resume.wait()
            return heard

        monkeypatch.setattr(ark, "recognize", recognize)
        try:
            microphone(s, WORD)
            assert not live._listening.is_set() and not job.cancelling()
            barrier = asyncio.create_task(live.wait_for_speech())
            microphone(s, SILENCE)
            await asyncio.wait_for(transcribing.wait(), 3)
            assert not barrier.done() and not job.cancelling()
            resume.set()
            await asyncio.wait_for(barrier, 3)
            assert bool(job.cancelling()) == (heard in {"打开日历", "停止"})
        finally:
            job.cancel()
            await s.close()

    asyncio.run(run())


def test_background_voice_respects_the_acting_lock_and_releases_it_on_interruption(session, monkeypatch):
    from freefall.safety.acting import AgentActing, acting

    s = session
    s.mode, s.modes = "background", {"background"}
    planning = asyncio.Event()

    async def recognize(*_):
        return "请找到日历"

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            planning.set()
            await asyncio.Future()
            yield "click 10 10\n"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
        await s.live_start(ARK_SEED)
        with acting():
            microphone(s)
            await asyncio.wait_for(s.live.turn, 3)
            assert not planning.is_set()
            assert events(s, "error")[-1]["code"] == "agent_acting"
        microphone(s)
        await asyncio.wait_for(planning.wait(), 3)
        with pytest.raises(AgentActing), acting():
            pass
        microphone(s, WORD)
        await asyncio.wait_for(s.live.ready, 3)
        with acting():
            assert not events(s, "computer.commands")
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("withdraw", [None, "partial", "slow_no", "slow_yes"])
def test_voice_proposal_needs_current_card_and_client_reply(session, monkeypatch, withdraw):
    from brain_host import as_brain_host
    from test_server import DELETE

    as_brain_host(monkeypatch, "macos")
    s = session
    s.platform = "macos"
    s.mode, s.modes = "drive", {"drive"}
    planner = FakeProvider(script=DELETE + "\n")
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        text, addressed = "删除选中的文件", True

        def respond(request):
            return reply(json.dumps({"transcript": text, "addressed": addressed}))

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            monkeypatch.setattr(_http, "client", lambda *_: http)
            await s.live_start(ARK_SEED, speak=True)
            microphone(s)
            async with asyncio.timeout(3):
                while not events(s, "confirm.request"):
                    await asyncio.sleep(0.01)
            card = events(s, "confirm.request")[0]
            key = card["confirm_id"]
            assert card["voice"] is True and card["countdown_s"] == 60
            job = s.job

            def proposals():
                return [t for t in events(s, "live.transcript") if "confirm_id" in t]

            async def hear(words, tail=b""):
                nonlocal text
                text = words
                s.media(HEADER.pack(2, 1, 0xFFFFFFFF) + WORD[:960])
                s.media(HEADER.pack(2, 2, 0) + SENTENCE[960:] + tail)
                await asyncio.wait_for(asyncio.gather(*(t for t in s.live.pending if t != s.live.turn)), 2)

            if withdraw in ("slow_no", "slow_yes"):
                entered, release, second_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def delayed(*_):
                    if not entered.is_set():
                        entered.set()
                        await release.wait()
                        return "拒绝" if withdraw == "slow_no" else "允许本次"
                    second_done.set()
                    return "允许本次" if withdraw == "slow_no" else "取消"

                monkeypatch.setattr(ark, "recognize", delayed)
                microphone(s)
                await asyncio.wait_for(entered.wait(), 1)
                microphone(s)
                await asyncio.wait_for(second_done.wait(), 1)
                assert not proposals()
                release.set()
            elif withdraw:
                await hear("允许本次", WORD[:480])
                assert not proposals() and not s.pending[key].done()
                await hear("拒绝")
            else:
                for words in (
                    "允许",
                    "好的",
                    "不允许本次",
                    "允许本次？",
                    "“允许本次”",
                    "允许本次(不确定)",
                    "我说允许本次",
                    "allow once?",
                    "allow once or twice",
                ):
                    await hear(words)
                addressed = False
                await hear("允许本次")
                addressed = True
                await s.emit("say", text="请说允许本次")
                await hear("允许本次")
                assert not proposals()
                await s.emit("say", text="等待确认")
                for words, expected in [("允许本次。", "允许本次"), ("Allow once.", "allow once")]:
                    await hear(words)
                    assert proposals()
                    assert proposals()[-1] == dict(
                        role="user", final=True, text=expected, confirm_id=key, audio_seq=0xFFFFFFFF
                    )
                    assert not s.pending[key].done() and not events(s, "computer.commands")
                # One quiet tick in the buffered tail must not be mistaken for
                # the start of a correction while the transcript is in flight.
                count = len(proposals())
                await hear("允许本次", struct.pack("<h", 300) + bytes(476))
                assert len(proposals()) == count + 1
                await s.receive(json.dumps({"type": "confirm.reply", "data": {"confirm_id": key, "approved": True}}))
            await asyncio.wait_for(asyncio.shield(job), 3)
            if withdraw:
                assert not proposals()
            assert s.job is job and bool(events(s, "computer.commands")) == (not withdraw)
            await s.close()

    asyncio.run(run())
