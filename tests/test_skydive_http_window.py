"""Offline HTTP slow-brain window, watermark, prefix-cache, and cold-recall tests."""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from freefall.live.qwen_direct import _LiveContext
from freefall.skydive.adapters.ark_seed import ArkSeedAdapter
from freefall.skydive.adapters.deepseek_vlm import DeepSeekVLMAdapter
from freefall.skydive.adapters.qwen_omni import QwenOmniHttpAdapter
from freefall.skydive.audio import pcm16_to_wav
from freefall.skydive.context import ColdMemoryStore, CompactionPolicy, ContextManager
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.runtime import ExecReceipt, SkydiveRuntime
from freefall.skydive.vision import ScaledFrame, scale_frame


def _frame(step: int, *, tier: str = "cruise", size: tuple[int, int] = (1280, 800)) -> ScaledFrame:
    im = Image.new("RGB", size, ((step * 37) % 255, (step * 73) % 255, (step * 113) % 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return scale_frame(buf.getvalue(), frame_ts=float(step), seq=step, tier=tier)


def _wav(tag: int, *, duration_ms: int = 1000) -> bytes:
    samples = int(16000 * duration_ms / 1000)
    sample = (tag & 0x7F).to_bytes(1, "little") + b"\x01"
    return pcm16_to_wav(sample * samples)


def _chat_sse(text: str, *, prompt_tokens: int | None = None, completion_tokens: int = 8) -> str:
    events: list[dict[str, Any]] = [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"finish_reason": "stop"}]},
    ]
    if prompt_tokens is not None:
        events.append(
            {"choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}}
        )
    return "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"


def _responses_sse(text: str, *, resp_id: str, input_tokens: int | None = None, output_tokens: int = 8) -> str:
    completed: dict[str, Any] = {"id": resp_id, "status": "completed"}
    if input_tokens is not None:
        completed["usage"] = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    events = [
        {"type": "response.output_text.delta", "delta": text},
        {"type": "response.completed", "response": completed},
    ]
    return "".join(f"data: {json.dumps(ev)}\n\n" for ev in events)


def _count_media(messages: list[dict[str, Any]]) -> tuple[int, list[str], list[str]]:
    images: list[str] = []
    audios: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            kind = part.get("type")
            if kind == "image_url":
                images.append(part["image_url"]["url"])
            elif kind == "input_image":
                images.append(part["image_url"])
            elif kind == "input_audio":
                audios.append(
                    part["input_audio"]["data"] if isinstance(part.get("input_audio"), dict) else part["audio_url"]
                )
    return len(images), images, audios


def _flatten_text(messages: list[dict[str, Any]]) -> str:
    out: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") in ("text", "input_text") and part.get("text"):
                    out.append(part["text"])
    return "\n".join(out)


class _WindowChecker:
    """Asserts Append-Only prefix stability and clean hard-cut rollovers across steps."""

    def __init__(self, ctx: ContextManager) -> None:
        self.ctx = ctx
        self.compaction_steps: list[int] = []
        self._last_compactions = 0
        self._prev_msgs: list[dict[str, Any]] | None = None

    def observe(
        self, step: int, sent: list[dict[str, Any]], *, recalled: ScaledFrame | None, check_prefix: bool = True
    ) -> bool:
        img_count, _, _ = _count_media(sent)
        compacted = self.ctx.compactions > self._last_compactions
        if compacted:
            self.compaction_steps.append(step)
            self._last_compactions = self.ctx.compactions
            assert sent[0] == {"role": "system", "content": self.ctx.system_prompt}
            assert img_count == (2 if recalled is not None else 1)
            self._prev_msgs = sent
        elif check_prefix:
            assert sent[0] == {"role": "system", "content": self.ctx.system_prompt}
            if self._prev_msgs is not None:
                assert sent[: len(self._prev_msgs)] == self._prev_msgs
            self._prev_msgs = sent
        return compacted

    def assert_no_thrashing(self, min_compactions: int = 3) -> None:
        assert len(self.compaction_steps) >= min_compactions
        assert all(b - a >= 2 for a, b in zip(self.compaction_steps, self.compaction_steps[1:]))


def test_turn_append_only_renders_the_two_compacted_windows(monkeypatch):
    ctx = _LiveContext(system_prompt="static", policy=CompactionPolicy(max_turns_before_compact=10))
    frame = _frame(1, size=(1088, 704))
    rendered = []
    build = ctx.build_messages

    def counted(**kwargs):
        rendered.append(ctx.step_count)
        return build(**kwargs)

    monkeypatch.setattr(ctx, "build_messages", counted)
    try:
        for i in range(25):
            turn = ctx.start_turn(user_text=f"步骤 {i}", frame=frame)
            ctx.queue_turn(turn, "click 100 100", "ok")
            ctx.queue_note(f"摘要 {i}")
        assert rendered == [11, 19] and ctx.compactions == 2
        assert ctx.prepare_messages() == build()
        assert ctx._last_prepared_est == ctx.estimated_tokens()
    finally:
        ctx.store.close()


@pytest.mark.parametrize("mode", ["text", "audio", "strip", "recall", "usage"])
def test_turn_append_uses_exact_budget_at_the_watermark(mode):
    frame = _frame(1, size=(320, 192))

    def append_pair(limit):
        ctx = _LiveContext(system_prompt="字🙂", policy=CompactionPolicy(max_hot_images=1, max_est_tokens=limit))
        try:
            ctx.start_turn(user_text="第一步", frame=frame, audio_wav=_wav(1) if mode == "audio" else None)
            ctx.prepare_messages(include_audio=mode == "audio", strip_older_images=mode == "strip")
            if mode == "usage":
                ctx.observe_usage(10_000)
            ctx.start_turn(user_text="第二步", frame=frame, recalled_frame=frame if mode == "recall" else None)
            return ctx.compactions, ctx._effective_tokens(ctx.estimated_tokens())
        finally:
            ctx.store.close()

    _, exact = append_pair(100_000)
    assert append_pair(exact + 1) == (0, exact)
    assert append_pair(exact)[0] == 1


def test_turn_rollover_rechecks_the_new_header_before_retaining_history():
    ctx = _LiveContext(system_prompt="s", policy=CompactionPolicy(max_turns_before_compact=2, max_est_tokens=250))
    try:
        ctx.queue_note("例" * 320)
        for _ in range(3):
            ctx.start_turn(user_text="a", frame=None)
        assert ctx.compactions == 1
        assert [turn.step_id for turn in ctx._window_turns] == [3]
        assert "- step 1:" in ctx.compacted_summary and "- step 2:" in ctx.compacted_summary
    finally:
        ctx.store.close()


def test_estimated_tokens_matches_outbound_images_and_audio():
    ctx = ContextManager(
        system_prompt="static-prompt",
        policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=100_000),
    )
    wav = _wav(1, duration_ms=4000)  # 4s -> ~100 audio tokens
    frames = [_frame(i) for i in range(1, 7)]
    for i, fr in enumerate(frames, 1):
        rec = ctx.start_turn(user_text="" if i > 1 else "open report", frame=fr, audio_wav=wav if i == 1 else None)
        ctx.finish_turn(rec, f"click {i * 100} 300", receipt=f"click->{i}")

    all_tiles = sum(f.tiles for f in frames)
    hot_tiles = sum(f.tiles for f in frames[-2:])

    est_with_audio = ctx.estimated_tokens(include_audio=True)
    est_no_audio = ctx.estimated_tokens(include_audio=False)
    est_stripped = ctx.estimated_tokens(include_audio=False, strip_older_images=True)

    assert est_no_audio >= all_tiles
    assert est_with_audio - est_no_audio >= 90
    assert hot_tiles <= est_stripped < all_tiles
    assert ctx.estimated_tokens() == est_no_audio


@pytest.mark.parametrize("audio_context", [ContextManager, _LiveContext])
def test_late_correction_on_compaction_step_does_not_mix_old_goal(audio_context):
    wav1, wav2 = _wav(10), _wav(20)
    policy = CompactionPolicy(max_hot_images=2, max_turns_before_compact=2, max_est_tokens=100_000)

    # 1. Late audio correction arriving after start_turn already rolled over.
    ctx_audio = audio_context(system_prompt="static", policy=policy)
    r1 = ctx_audio.start_turn(user_text="", frame=_frame(1))
    ctx_audio.attach_turn_audio(wav1)
    ctx_audio.prepare_messages(include_audio=True)
    ctx_audio.finish_turn(r1, "click 100 100", receipt="ok_1")
    r2 = ctx_audio.start_turn(user_text="", frame=_frame(2), receipt="ok_1")
    ctx_audio.prepare_messages(include_audio=True)
    ctx_audio.finish_turn(r2, "click 200 200", receipt="ok_2")

    ctx_audio.start_turn(user_text="", frame=_frame(3), receipt="ok_2")
    assert ctx_audio.compactions == 1
    ctx_audio.attach_turn_audio(wav2)
    msgs_audio = ctx_audio.prepare_messages(include_audio=True)
    wavs = [
        p["wav"]
        for m in msgs_audio
        if isinstance(m["content"], list)
        for p in m["content"]
        if p.get("type") == "audio_wav"
    ]
    assert wavs == [wav2]
    assert "Active voice goal" not in _flatten_text(msgs_audio)


def test_late_transcript_supersedes_the_previous_goal_on_compaction():
    policy = CompactionPolicy(max_hot_images=2, max_turns_before_compact=2, max_est_tokens=100_000)
    ctx_asr = ContextManager(system_prompt="static", policy=policy)
    a1 = ctx_asr.start_turn(user_text="", frame=_frame(1))
    ctx_asr.append_turn_user_text("User said: open old sheet")
    ctx_asr.prepare_messages(include_audio=False)
    ctx_asr.finish_turn(a1, "click 100 100", receipt="ok_1")
    a2 = ctx_asr.start_turn(user_text="", frame=_frame(2), receipt="ok_1")
    ctx_asr.prepare_messages(include_audio=False)
    ctx_asr.finish_turn(a2, "click 200 200", receipt="ok_2")

    ctx_asr.start_turn(user_text="", frame=_frame(3), receipt="ok_2")
    assert ctx_asr.compactions == 1
    ctx_asr.append_turn_user_text("User said: switch to new folder")
    flat_asr = _flatten_text(ctx_asr.prepare_messages(include_audio=False))
    assert "switch to new folder" in flat_asr and "open old sheet" not in flat_asr


def test_receipt_attribution_on_compaction_with_retained_and_omitted_finish_receipt():
    ctx = ContextManager(
        system_prompt="static",
        policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=3, max_est_tokens=100_000),
    )
    for step in range(1, 4):
        rec = ctx.start_turn(
            user_text="go" if step == 1 else "", frame=None, receipt=f"rcpt_step_{step - 1}" if step > 1 else ""
        )
        ctx.finish_turn(rec, f"click {step} {step}")
    # Step 4 compacts keeping step 3 (keep=1); evicted=[step 1, step 2].
    ctx.start_turn(user_text="", frame=None, receipt="rcpt_step_3")
    assert ctx.compactions == 1
    compacted = ctx.store.read_file("vfs/compacted.md") or ""
    assert "- step 1: act=click 1 1 | receipt=rcpt_step_1" in compacted
    assert "- step 2: act=click 2 2 | receipt=rcpt_step_2" in compacted
    assert "rcpt_step_3" not in compacted


def test_qwen_omni_14_step_http_watermarks_prefix_cache_voice_goal_and_cold_recall(tmp_path):
    async def run():
        payloads: list[dict[str, Any]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, text=_chat_sse(f"click {100 + len(payloads) * 10} 200"))

        adapter = QwenOmniHttpAdapter("offline")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        store = ColdMemoryStore(tmp_path / "qwen_http.sqlite")
        ctx = ContextManager(
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=3650),
            store=store,
        )
        ctx.set_task("t-budget", "verify quarterly budget")
        ctx.add_note("limit=4280")

        wav1, wav2 = _wav(11), _wav(22)
        frames: dict[int, ScaledFrame] = {}
        checker = _WindowChecker(ctx)

        try:
            for step in range(1, 15):
                fr = _frame(step)
                frames[step] = fr
                recalled = ctx.recall_frame(1) if step == 14 else None
                step_wav = wav1 if step == 1 else (wav2 if step == 8 else None)
                receipt = (
                    "load_history->ok(recall_1)" if step == 14 else (f"click->ok_step_{step - 1}" if step > 1 else "")
                )

                rec = ctx.start_turn(
                    user_text="",
                    frame=fr,
                    audio_wav=step_wav,
                    cursor_norm=(500, 500),
                    receipt=receipt,
                    recalled_frame=recalled,
                )
                chunks = [d async for d in adapter.stream_turn(context=ctx, frame=fr, user_text="", audio_wav=step_wav)]
                assert chunks
                ctx.finish_turn(rec, "".join(chunks), receipt=f"click->ok_step_{step}")

                sent = payloads[-1]["messages"]
                assert "verify quarterly budget" not in sent[0]["content"] and "limit=4280" not in sent[0]["content"]
                compacted_now = checker.observe(step, sent, recalled=recalled)
                _, img_urls, audio_urls = _count_media(sent)
                if compacted_now:
                    header_text = sent[1]["content"][0]["text"]
                    assert all(
                        tok in header_text
                        for tok in (
                            "verify quarterly budget",
                            "limit=4280",
                            f"step {step - 1}",
                            f"click->ok_step_{step - 1}",
                        )
                    )

                if step == 1:
                    assert len(audio_urls) == 1
                    wav1_data = audio_urls[0]
                elif step < 8:
                    assert audio_urls == [wav1_data]
                elif step == 8:
                    assert len(audio_urls) >= 1 and audio_urls[-1] != wav1_data
                    wav2_data = audio_urls[-1]
                elif compacted_now and all(t.step_id != 8 for t in ctx._window_turns[:-1]):
                    assert audio_urls == [wav2_data]

                if step == 14:
                    assert recalled is not None and recalled.jpeg == frames[1].jpeg
                    assert frames[1].data_url() in img_urls and frames[14].data_url() in img_urls
                    assert "[Recalled history frame step=1]" in _flatten_text(sent)

            checker.assert_no_thrashing(3)
            assert _count_media(payloads[-1]["messages"])[2] == [wav2_data]
        finally:
            await adapter.close()
            store.close()

    asyncio.run(run())


def test_deepseek_vlm_14_step_asr_goal_correction_real_usage_watermark_and_no_audio_wire():
    class _FakeASR:
        def __init__(self, transcripts: list[str]) -> None:
            self._transcripts = list(transcripts)

        async def transcribe_stream(self, pcm: bytes):
            return SimpleNamespace(transcript=self._transcripts.pop(0), final_ms=5.0)

    async def run():
        payloads: list[dict[str, Any]] = []
        billed_by_step = {2: 3900, 5: None}

        def handler(req: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(req.content.decode("utf-8")))
            step = len(payloads)
            return httpx.Response(
                200, text=_chat_sse(f"click {200 + step} 400", prompt_tokens=billed_by_step.get(step, 1800))
            )

        adapter = DeepSeekVLMAdapter("offline", asr=_FakeASR(["open invoice sheet", "switch to archive folder"]))
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ctx = ContextManager(
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=3850)
        )
        ctx.set_task("t-ds", "collect archive receipt")
        ctx.add_note("folder=Q4")

        frames: dict[int, ScaledFrame] = {}
        checker = _WindowChecker(ctx)
        pcm_dummy = b"\x01\x00" * 1600

        try:
            for step in range(1, 15):
                fr = _frame(step)
                frames[step] = fr
                recalled = ctx.recall_frame(1) if step == 13 else None
                step_pcm = pcm_dummy if step in (1, 7) else None
                rec = ctx.start_turn(
                    user_text="",
                    frame=fr,
                    audio_wav=pcm16_to_wav(step_pcm) if step_pcm else None,
                    receipt=f"click->ok_{step - 1}" if step > 1 else "",
                    recalled_frame=recalled,
                )
                chunks = [d async for d in adapter.stream_turn(context=ctx, frame=fr, user_text="", audio_pcm=step_pcm)]
                assert chunks
                if step == 5:
                    assert adapter.last_telemetry.input_tokens == 0
                ctx.finish_turn(rec, "".join(chunks), receipt=f"click->ok_{step}")

                sent = payloads[-1]["messages"]
                _, img_urls, audio_urls = _count_media(sent)
                assert audio_urls == []
                compacted_now = checker.observe(step, sent, recalled=recalled)
                if step == 3:
                    assert compacted_now and "open invoice sheet" in _flatten_text(sent)
                if step == 13:
                    assert frames[1].data_url() in img_urls and frames[13].data_url() in img_urls

            checker.assert_no_thrashing(3)
            final_text = _flatten_text(payloads[-1]["messages"])
            assert (
                "switch to archive folder" in final_text
                and "open invoice sheet" not in final_text
                and "folder=Q4" in final_text
            )
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("chained", [True, False], ids=["chained", "stateless"])
def test_ark_seed_responses_chained_and_stateless_watermark_compaction(chained):
    async def run():
        payloads: list[dict[str, Any]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(req.content.decode("utf-8")))
            step = len(payloads)
            # Step 2 returns real API usage above watermark to verify usage-triggered hard-cut.
            billed = 3900 if step == 2 else 1500
            return httpx.Response(
                200, text=_responses_sse(f"click {150 + step * 5} 250", resp_id=f"resp_{step}", input_tokens=billed)
            )

        adapter = ArkSeedAdapter("offline", use_previous_response_id=chained)
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ctx = ContextManager(
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=3600)
        )
        ctx.set_task("t-ark", "export summary")
        ctx.add_note("format=csv")

        wav1 = _wav(33)
        frames: dict[int, ScaledFrame] = {}
        checker = _WindowChecker(ctx)

        try:
            for step in range(1, 14):
                fr = _frame(step)
                frames[step] = fr
                recalled = ctx.recall_frame(1) if step == 13 else None
                step_wav = wav1 if step == 1 else None
                step_text = "cancel export and close tab" if step == 8 else ""

                rec = ctx.start_turn(
                    user_text=step_text,
                    frame=fr,
                    audio_wav=step_wav,
                    receipt=f"click->ark_{step - 1}" if step > 1 else "",
                    recalled_frame=recalled,
                )
                chunks = [
                    d async for d in adapter.stream_turn(context=ctx, frame=fr, user_text=step_text, audio_wav=step_wav)
                ]
                assert chunks
                ctx.finish_turn(rec, "".join(chunks), receipt=f"click->ark_{step}")

                body = payloads[-1]
                inp = body["input"]
                img_count, img_urls, audio_urls = _count_media(inp)
                compacted_now = checker.observe(step, inp, recalled=recalled, check_prefix=not chained)

                if step == 3:
                    assert compacted_now
                if chained:
                    if step == 1 or compacted_now:
                        assert "previous_response_id" not in body
                        if compacted_now:
                            flat = _flatten_text(inp)
                            assert all(
                                tok in flat for tok in ("export summary", "format=csv", f"click->ark_{step - 1}")
                            )
                    else:
                        assert body["previous_response_id"] == f"resp_{step - 1}"
                        assert len(inp) == 1 and img_count == (2 if recalled is not None else 1) and audio_urls == []
                else:
                    assert "previous_response_id" not in body

                if step == 1:
                    assert len(audio_urls) == 1
                    wav1_data = audio_urls[0]
                elif compacted_now and step < 8:
                    assert audio_urls == [wav1_data]
                if step == 13:
                    assert frames[1].data_url() in img_urls and frames[13].data_url() in img_urls

            checker.assert_no_thrashing(3)
            last_rollover = payloads[checker.compaction_steps[-1] - 1]["input"]
            assert _count_media(last_rollover)[2] == []
            assert "cancel export and close tab" in _flatten_text(last_rollover)
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_compaction_does_not_thrash_on_tight_turn_or_token_watermark(tmp_path):
    for label, policy, store_path, min_c in (
        ("turn", CompactionPolicy(max_hot_images=2, max_turns_before_compact=3, max_est_tokens=100_000), ":memory:", 2),
        (
            "token",
            CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=2200),
            tmp_path / "tight.sqlite",
            3,
        ),
    ):
        store = ColdMemoryStore(store_path)
        ctx = ContextManager(system_prompt="short", policy=policy, store=store)
        steps: list[int] = []
        prev = 0
        first_frame = None
        for step in range(1, 13):
            fr = _frame(step)
            if step == 1:
                first_frame = fr
            rec = ctx.start_turn(user_text=f"goal-{label}" if step == 1 else "", frame=fr, receipt=f"ok_{step}")
            ctx.finish_turn(rec, f"click {step} 200", receipt=f"ok_{step}")
            if ctx.compactions > prev:
                steps.append(step)
                prev = ctx.compactions
        assert len(steps) >= min_c and all(b - a >= 2 for a, b in zip(steps, steps[1:]))
        assert f"goal-{label}" in _flatten_text(ctx.build_messages())
        assert ctx.recall_frame(1).jpeg == first_frame.jpeg
        store.close()


@pytest.mark.parametrize("adapter_cls", [QwenOmniHttpAdapter, ArkSeedAdapter])
def test_attach_audio_in_stream_turn_preserves_prefix_and_goal(adapter_cls):
    async def run():
        payloads: list[dict[str, Any]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(req.content.decode("utf-8")))
            if adapter_cls is ArkSeedAdapter:
                return httpx.Response(200, text=_responses_sse("click 400 400", resp_id=f"r{len(payloads)}"))
            return httpx.Response(200, text=_chat_sse("click 400 400"))

        kwargs = {"use_previous_response_id": False} if adapter_cls is ArkSeedAdapter else {}
        adapter = adapter_cls("offline", **kwargs)
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ctx = ContextManager(
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=2850)
        )
        pcm = b"\x05\x00" * 16000

        try:
            compactions = []
            for step in range(1, 6):
                fr = _frame(step)
                rec = ctx.start_turn(user_text="", frame=fr, receipt=f"ok_{step - 1}" if step > 1 else "")
                chunks = [
                    d
                    async for d in adapter.stream_turn(
                        context=ctx, frame=fr, user_text="", audio_pcm=pcm if step == 1 else None
                    )
                ]
                assert chunks
                ctx.finish_turn(rec, "".join(chunks), receipt=f"ok_{step}")
                compactions.append(ctx.compactions)

            key = "input" if adapter_cls is ArkSeedAdapter else "messages"
            # With the real system prompt, a second frame must still reuse
            # the prefix. The third must exercise the token-budget rollover.
            assert compactions[:3] == [0, 0, 1]
            assert payloads[1][key][: len(payloads[0][key])] == payloads[0][key]
            a1 = _count_media(payloads[0][key])[2]
            assert len(a1) == 1 and _count_media(payloads[1][key])[2] == a1
            assert ctx.compactions >= 1 and _count_media(payloads[-1][key])[2] == a1
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_runtime_13_step_http_episode_compaction_and_load_history(tmp_path):
    class _Env:
        def __init__(self) -> None:
            self.seq = 0
            self.captured: dict[int, ScaledFrame] = {}

        async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
            self.seq += 1
            await asyncio.sleep(0)
            self.captured[self.seq] = _frame(self.seq, tier=tier)
            return self.captured[self.seq]

        def current_cursor_norm(self):
            return (500, 500)

        def visible_control_boxes_norm(self):
            return ()

        async def execute(self, cmd: ActionCommand, *, x_norm=None, y_norm=None) -> ExecReceipt:
            return ExecReceipt(ok=True, status="ok")

        def on_stream_event(self, event) -> None:
            return None

    async def run():
        payloads: list[dict[str, Any]] = []
        replies = (
            ["note budget=4280\nclick 200 300\n"]
            + [f"click {210 + i * 10} 300\n" for i in range(10)]
            + ["load_history 1\n", "done verified\n"]
        )

        def handler(req: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, text=_chat_sse(replies[len(payloads) - 1]))

        adapter = QwenOmniHttpAdapter("offline")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        store = ColdMemoryStore(tmp_path / "runtime_http.sqlite")
        ctx = ContextManager(
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12, max_est_tokens=3400), store=store
        )
        env = _Env()
        rt = SkydiveRuntime(adapter, env, context=ctx, enable_roi_guard=False, max_steps=13, settle_delay_s=0)

        try:
            res = await rt.run_episode(
                user_text="", audio_pcm=(b"\x07\x00") * 16000, task_id="ep-1", task_title="voice-task"
            )
            assert res.final_status == "done" and res.final_text == "verified"
            assert len(payloads) == 13 and ctx.compactions >= 3

            a1 = _count_media(payloads[0]["messages"])[2]
            img_count, img_urls, a_last = _count_media(payloads[-1]["messages"])
            assert len(a1) == 1 and a_last == a1
            assert img_count >= 2 and env.captured[1].data_url() in img_urls and env.captured[13].data_url() in img_urls
            final_text = _flatten_text(payloads[-1]["messages"])
            assert "budget=4280" in final_text and "[Recalled history frame step=1]" in final_text
        finally:
            await adapter.close()
            store.close()

    asyncio.run(run())


def test_cold_memory_store_encrypts_all_sensitive_four_table_columns(tmp_path):
    """When encrypt=True, tasks/files/history_items.summary/history_blobs must not leak plaintext."""
    from freefall.skydive.context import TurnRecord

    key = b"s" * 32
    db_file = tmp_path / "encrypted_four_tables.sqlite"
    store = ColdMemoryStore(db_file, encrypt=True, encryption_key=key)
    try:
        store.upsert_task("t-1", "机密合同审批 9981", status="active", meta={"owner": "secret-alice"})
        store.write_file("vfs/notes.md", "机密笔记 7742")
        turn = TurnRecord(
            step_id=1,
            ts=1.0,
            user_text="请核对机密金额 8848",
            frame=_frame(1),
            assistant_text="click 500 500",
            receipt="ok",
        )
        store.archive_turn(turn)

        raw_task = store.db.execute("SELECT title, meta_json FROM tasks WHERE task_id='t-1'").fetchone()
        raw_file = store.db.execute("SELECT content FROM files WHERE path='vfs/notes.md'").fetchone()[0]
        raw_hist = store.db.execute("SELECT summary, receipt FROM history_items WHERE step_id=1").fetchone()
        assert raw_task[0].startswith("ENC:") and "9981" not in raw_task[0]
        assert raw_task[1].startswith("ENC:") and "secret-alice" not in raw_task[1]
        assert raw_file.startswith("ENC:") and "7742" not in raw_file
        assert raw_hist[0].startswith("ENC:") and "8848" not in raw_hist[0]
        assert raw_hist[1] == "ok"

        tasks = store.list_tasks()
        assert tasks[0]["title"] == "机密合同审批 9981"
        assert tasks[0]["meta"] == {"owner": "secret-alice"}
        assert store.read_file("vfs/notes.md") == "机密笔记 7742"
        hist = store.list_history()
        assert len(hist) == 1 and "8848" in hist[0]["summary"] and hist[0]["receipt"] == "ok"

        # Legacy unencrypted rows remain readable under an encrypted store.
        store.db.execute(
            "INSERT INTO tasks (task_id, title, status, revision, updated_at, meta_json) "
            "VALUES ('legacy-1', 'plain task', 'done', 1, 2.0, '{\"legacy\": true}')"
        )
        store.db.commit()
        by_id = {t["task_id"]: t for t in store.list_tasks()}
        assert by_id["legacy-1"]["title"] == "plain task" and by_id["legacy-1"]["meta"] == {"legacy": True}
    finally:
        store.close()


def test_live_context_compaction_preserves_active_goal_like_context_manager():
    """_LiveContext must retain Active goal (self._header_goal) across compaction, matching ContextManager."""
    policy = CompactionPolicy(max_hot_images=2, max_turns_before_compact=3, max_est_tokens=64_000)
    live_ctx = _LiveContext(policy=policy, store=ColdMemoryStore(":memory:"))
    try:
        t1 = live_ctx.start_turn(user_text="帮我把发票金额核对完并导出 PDF", frame=_frame(1))
        live_ctx.queue_turn(t1, "click 200 300", "ok")
        for step in (2, 3, 4):
            t = live_ctx.start_turn(user_text="", frame=_frame(step))
            live_ctx.queue_turn(t, f"click {200 + step * 10} 300", "ok")
        assert live_ctx.compactions >= 1
        assert "Active goal (step 1): 帮我把发票金额核对完并导出 PDF" in live_ctx._window_header
    finally:
        live_ctx.store.close()
