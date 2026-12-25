"""One authenticated Windows session and its launcher's private stdio pipes.

Only typed UI messages travel on this pipe. Model replies are data, never
commands. The app cannot replace the model's input gate or grant blanket
approval. A response must match a fresh, pending request on this pipe.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import json
import os
import sys
import threading
import time
import uuid

from ..windows_pipe import lines
from ..windows_timing import mark as timeline_mark

_enabled = False
_loop = None
_session = None
_pending = {}
_previous = None
_prepared_mic = None
_prepared_asr = None
_paused_live_spec = None
_paused_live_speak = False
_windows_muted_with_task = False
_suppress_live_off = False
_live_ctrl_queue: deque[tuple[str, object]] = deque()
_live_audio_worker = None


async def prepare_planner(cfg):
    from ..providers._http import client

    timeline_mark("planner_pool_start")
    try:
        await client(cfg.base_url("raixis")).prepare()
    except Exception:
        # Optional warmup only. A real request still uses the configured proxy,
        # certificate checks and the normal error reporting path.
        timeline_mark("planner_pool_failed")
    else:
        timeline_mark("planner_pool_ready")


def prepare_asr():
    """Overlap local model initialization with mic and gateway setup. No audio here."""
    global _prepared_asr
    spec = os.environ.get("STARDIVE_WINDOWS_ASR")
    if not spec or os.environ.get("STARDIVE_LIVE") != "1":
        return
    from ..audio.windows_asr import recognizer
    from ..windows_timing import mark

    language = os.environ.get("STARDIVE_SPEECH_LANGUAGE", "")
    model = recognizer(spec, language)
    _prepared_asr = (spec, language, model)

    def load():
        mark("local_asr_warm_start")
        try:
            asyncio.run(model.warm())
        except Exception:
            # Recognition retries locally under the same model lock.
            mark("local_asr_warm_failed")
        else:
            mark("local_asr_warm_ready")

    threading.Thread(target=load, name="windows-asr", daemon=True).start()


def take_asr(spec, language):
    global _prepared_asr
    prepared, _prepared_asr = _prepared_asr, None
    if prepared and prepared[:2] == (spec, language):
        return prepared[2]
    from ..audio.windows_asr import recognizer

    return recognizer(spec, language)


def take_microphone():
    """Each live agent gets a fresh detector, never a previous call's buffers."""
    global _prepared_mic
    if _prepared_mic is not None:
        mic, _prepared_mic = _prepared_mic, None
        return mic
    from ..audio.windows_frontend import Microphone

    return Microphone()


def start():
    global _enabled, _previous, _prepared_mic
    _enabled = True
    prepare_asr()
    if os.environ.get("STARDIVE_FILTER_MIC") == "1":
        # No dependency on the UI sending PCM: the island waits for live_on.
        send("mic_loading")
        try:
            _prepared_mic = take_microphone()
        except Exception:
            send("mic_failed")
            raise RuntimeError("Windows microphone initialization failed") from None
        send("mic_ready")
    incoming = lines(sys.stdin.buffer)
    # One launcher-owned pipe per job. Consume the optional private preamble
    # before starting the regular reader; history cannot be an approval/PCM message.
    if os.environ.pop("STARDIVE_CONTEXT_PIPE", "") == "1":
        _previous = json.loads(next(incoming))
    if os.environ.get("STARDIVE_SPEAKER", "off") != "off":
        # Import native speech libraries before the input reader blocks in stdin.
        from importlib import import_module

        import_module("freefall.audio.windows_speaker")

    def reader():
        try:
            for line in incoming:
                if not _loop or len(line) > 4096:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8-sig"))
                    if isinstance(msg, dict):
                        _loop.call_soon_threadsafe(_receive, msg)
                except (ValueError, RuntimeError):
                    continue
        finally:
            os._exit(0)  # parent exited, never leave its service running

    threading.Thread(target=reader, daemon=True).start()


def attach(session):
    global _loop, _session, _paused_live_spec, _paused_live_speak, _windows_muted_with_task
    global _suppress_live_off, _live_audio_worker
    if not (_enabled and session.owner and session.platform == "windows"):
        return False
    _loop = asyncio.get_running_loop()
    _session = session
    _paused_live_spec = None
    _paused_live_speak = False
    _windows_muted_with_task = False
    _suppress_live_off = False
    _live_ctrl_queue.clear()
    _live_audio_worker = None
    provider = os.environ.get("STARDIVE_MEMORY_PROVIDER")
    if provider in ("ark", "raixis") and session.cfg.provider.startswith(provider + ":"):
        from .windows_memory import Memory

        try:
            store = Memory(provider)
            if store.enabled:
                session.desktop_memory = store
                session.set_memory(store.context())
                restore_context(session, _previous)
        except (OSError, ValueError):
            send("status", label="本机记忆不可用")
    # Only this launcher's authenticated session may use its safety preference.
    # The gate still denies forbidden actions and asks for close/quit.
    if os.environ.get("STARDIVE_CONFIRM_RISKY") == "0":
        session.confirmations = False
    return True


def restore_context(session, previous):
    """Rebase monotonic stamps between Windows' one-job Python processes."""
    from .session import GUIDE_HISTORY, HISTORY_TTL_S, TASK_HISTORY

    if not isinstance(previous, dict) or session.desktop_memory is None:
        return
    now = session.clock.now()
    for stamp, mode, question, answer, user in previous.get("tasks", [])[-TASK_HISTORY:]:
        t = session.clock.from_mono(stamp)
        if 0 <= now - t <= HISTORY_TTL_S:
            session._history.append((t, mode, question, answer, user))
    for stamp, question, answer in previous.get("guide", [])[-GUIDE_HISTORY:]:
        t = session.clock.from_mono(stamp)
        if 0 <= now - t <= HISTORY_TTL_S:
            session._guide_history_times.append(t)
            session.guide_history.append((question, answer))


def save_context(session):
    from .windows_memory import clean

    # Only the native process receives this bounded state. No task logs or webviews.
    t0 = session.clock.t0_mono
    tasks = [
        [t0 + t, mode, question, answer, user]
        for t, mode, q, a, user in session._history
        if (question := clean(q, 300)) and (answer := clean(a, 400))
    ]
    guide = [
        [t0 + t, question, answer]
        for t, (q, a) in zip(session._guide_history_times, session.guide_history, strict=True)
        if (question := clean(q, 300)) and (answer := clean(a, 600))
    ]
    send("private_context", value=dict(tasks=tasks, guide=guide))


# A 2048-byte PCM16 packet spans 42.7 ms at 24 kHz. The UI pipe can
# deliver several together after a scheduling pause. Bound both count
# and age, and never drop a prefix to make room for a later command.
_MIC_BURST = 8
_MIC_LIMIT = 24


def _stop_backlog(session, agent, reason, arrived, **clocks):
    if agent.mic_overflow or session.live is not agent or session._closed:
        return
    clocks["queue_age"] = (time.monotonic() - arrived) * 1000
    timeline_mark("mic_overflow", reason=reason, clocks=clocks)
    agent.mic_overflow = True
    agent.mic_packets.clear()
    send("problem", code="audio", text="本机处理积压，已停止通话。")

    async def stop_current():
        if session.live is agent:
            await session.live_stop()

    asyncio.create_task(stop_current())


async def _filter_packets(session, agent):
    # Keep stop requests and screen acknowledgements independent of CPU inference.
    try:
        while (
            agent.mic_packets
            and session.live is agent
            and not session._closed
            and not getattr(agent, "audio_paused", False)
        ):
            arrived, packet, generation = agent.mic_packets.popleft()
            if generation != getattr(agent, "_generation", None):
                continue
            if time.monotonic() - arrived > 1.0:
                _stop_backlog(session, agent, "queue_expired", arrived)
                return
            filtering = time.monotonic()
            pcm = await asyncio.to_thread(agent.windows_input.push, packet)
            if getattr(agent, "audio_paused", False):
                return
            filtered = time.monotonic()
            blocked = getattr(agent, "audio_backpressured", None)
            waiting = False
            while (
                session.live is agent
                and not session._closed
                and not agent.mic_overflow
                and not getattr(agent, "audio_paused", False)
            ):
                if generation != getattr(agent, "_generation", None):
                    break
                if time.monotonic() - arrived > 1.0:
                    _stop_backlog(
                        session,
                        agent,
                        "sender_timeout" if waiting else "filter_timeout",
                        arrived,
                        filter=(filtered - filtering) * 1000,
                        send_wait=(time.monotonic() - filtered) * 1000,
                    )
                    return
                if blocked and blocked(len(pcm)):
                    if not waiting:
                        timeline_mark("seed_send_wait")
                        waiting = True
                    await asyncio.sleep(0.01)
                    continue
                if waiting:
                    timeline_mark("seed_send_resume")
                if getattr(agent, "_mic_delayed", False) and not agent.mic_packets:
                    agent._mic_delayed = False
                    timeline_mark("mic_recovered")
                if not getattr(agent, "_first_filtered", False) and any(pcm):
                    agent._first_filtered = True
                    timeline_mark("mic_first_voice")
                agent.feed_audio(pcm)
                break
    except Exception:
        if session.live is agent:
            send("problem", code="audio", text="本地语音过滤异常，已停止通话。")
            await session.live_stop()


def _has_active_windows_task(session) -> bool:
    live = getattr(session, "live", None)
    running_live = callable(getattr(live, "is_running_task", None)) and bool(live.is_running_task())
    return running_live or bool(session.turn_busy())


def notify_muted_idle(session) -> None:
    global _paused_live_spec, _windows_muted_with_task
    if session._closed or session.live is not None or session.turn_busy():
        return
    if not (_windows_muted_with_task or _paused_live_spec):
        return
    _paused_live_spec = None
    _windows_muted_with_task = False
    send("live", kind="ended", reason="muted")


def _watch_detached_job(session, job) -> None:
    if job is None or job.done():
        return

    def _done(done_job) -> None:
        if session._closed or not _windows_muted_with_task or session.live is not None:
            return
        if session.job is not done_job:
            return
        if getattr(session, "asked", None):
            return
        notify_muted_idle(session)

    job.add_done_callback(_done)


async def _set_live_audio(session, active: bool) -> None:
    global _paused_live_spec, _paused_live_speak, _windows_muted_with_task, _suppress_live_off
    if session._closed or not session.owner:
        return
    if not active:
        agent = session.live
        if agent is None:
            if not session.turn_busy():
                notify_muted_idle(session)
            return
        if hasattr(agent, "mic_packets"):
            agent.mic_packets.clear()
        spec = getattr(agent, "spec", None) or getattr(getattr(agent, "backend", None), "name", None)
        speak = bool(getattr(agent, "speak", False))
        pause_fn = getattr(agent, "pause_audio", None)
        if callable(pause_fn) and pause_fn():
            _paused_live_spec = spec
            _paused_live_speak = speak
            _windows_muted_with_task = True
            send("live", kind="audio_paused", paused=True)
            return
        if _has_active_windows_task(session):
            _paused_live_spec = spec
            _paused_live_speak = speak
            _windows_muted_with_task = True
            running_job = session.job
            await session.live_stop(notify=False, keep_task=True)
            _watch_detached_job(session, running_job)
            send("live", kind="audio_paused", paused=True)
            return
        # Idle mute on Windows: cleanly release the live session and screen capture.
        _paused_live_spec = None
        _windows_muted_with_task = False
        await session.live_stop(notify=False, keep_task=False)
        send("live", kind="ended", reason="muted")
        return
    agent = session.live
    if agent is not None and getattr(agent, "audio_paused", False):
        spec = getattr(agent, "spec", None) or getattr(getattr(agent, "backend", None), "name", None)
        resume_fn = getattr(agent, "resume_audio", None)
        if spec and callable(resume_fn) and resume_fn(spec):
            _paused_live_spec = None
            _windows_muted_with_task = False
            send("live", kind="audio_paused", paused=False)
            return
    if session.live is None and _paused_live_spec:
        spec, speak = _paused_live_spec, _paused_live_speak
        _suppress_live_off = True
        try:
            await session.live_start(spec, speak=speak)
        except Exception:
            # Keep the running task alive and roll UI back to muted on failure.
            send("live", kind="audio_paused", paused=True, error="恢复收音失败，当前任务继续执行。")
            return
        finally:
            _suppress_live_off = False
        _paused_live_spec = None
        _windows_muted_with_task = False
        send("live", kind="audio_paused", paused=False)


async def _drain_live_audio(session) -> None:
    global _live_audio_worker
    try:
        while _live_ctrl_queue and not session._closed:
            kind, value = _live_ctrl_queue.popleft()
            if kind == "audio":
                await _set_live_audio(session, bool(value))
            elif kind == "text":
                await _submit_live_text(session, str(value))
    finally:
        _live_audio_worker = None
        if _live_ctrl_queue and not session._closed:
            _live_audio_worker = asyncio.create_task(_drain_live_audio(session))


def _enqueue_live_ctrl(session, kind: str, value: object) -> None:
    global _live_audio_worker
    if kind == "audio" and _live_ctrl_queue and _live_ctrl_queue[-1][0] == "audio":
        _live_ctrl_queue[-1] = ("audio", value)
    else:
        _live_ctrl_queue.append((kind, value))
    if _live_audio_worker is None or _live_audio_worker.done():
        _live_audio_worker = asyncio.create_task(_drain_live_audio(session))


async def _submit_live_text(session, text: str) -> None:
    if session._closed or not session.owner:
        return
    live = getattr(session, "live", None)
    if live is not None and hasattr(live, "submit_text") and live.submit_text(text):
        return
    from ..config import RAIXIS_SKYDIVE

    spec = _paused_live_spec
    try:
        if spec and (spec == RAIXIS_SKYDIVE or spec.startswith("qwen-direct:")):
            job = await session.start_qwen_text(text, spec)
            if _windows_muted_with_task:
                _watch_detached_job(session, job)
            return
        await session.start(text, user=True)
        if _windows_muted_with_task:
            _watch_detached_job(session, session.job)
    except Exception:
        send("problem", code="task", text="提交选项失败，请重试。")


def _receive(msg):
    if "live_audio" in msg and isinstance(msg["live_audio"], bool):
        session = _session
        if session and not session._closed and session.owner and os.environ.get("STARDIVE_LIVE") == "1":
            _enqueue_live_ctrl(session, "audio", msg["live_audio"])
        return
    if "pcm" in msg:
        session = _session
        if (
            session
            and not session._closed
            and session.owner
            and session.live is not None
            and not getattr(session.live, "audio_paused", False)
            and os.environ.get("STARDIVE_LIVE") == "1"
            and isinstance(msg["pcm"], str)
            and len(msg["pcm"]) == 2732
        ):
            try:
                pcm = base64.b64decode(msg["pcm"], validate=True)
            except ValueError:
                return
            if len(pcm) == 2048:
                if not getattr(session.live, "_first_packet", False):
                    session.live._first_packet = True
                    timeline_mark("mic_first_packet")
                stream = getattr(session.live, "windows_input", None)
                if stream is not None:
                    agent = session.live
                    if agent.mic_overflow:
                        return
                    if len(agent.mic_packets) >= _MIC_LIMIT:
                        _stop_backlog(session, agent, "queue_full", agent.mic_packets[0][0])
                        return
                    if len(agent.mic_packets) >= _MIC_BURST and not getattr(agent, "_mic_delayed", False):
                        agent._mic_delayed = True
                        timeline_mark("mic_delayed")
                    agent.mic_packets.append((time.monotonic(), pcm, getattr(agent, "_generation", None)))
                    if agent.mic_task is None or agent.mic_task.done():
                        agent.mic_task = asyncio.create_task(_filter_packets(session, agent))
                    return
                session.live.feed_audio(pcm)
        return
    key = msg.get("id")
    if isinstance(key, str) and key in _pending:
        session, future = _pending[key]
        if session is _session and not future.done():
            future.set_result(msg.get("ok") is True)
    elif isinstance(msg.get("live_text"), str) and _session and not _session._closed and _session.owner:
        text = msg["live_text"].strip()[:200]
        if text:
            ctrl_busy = (_live_audio_worker is not None and not _live_audio_worker.done()) or bool(_live_ctrl_queue)
            live = getattr(_session, "live", None)
            if not ctrl_busy and live is not None and hasattr(live, "submit_text") and live.submit_text(text):
                return
            _enqueue_live_ctrl(_session, "text", text)
    elif msg.get("action") == "clear" and _session and not _session._closed:
        _session.draw_event({"kind": "cleared", "by": "user", "ids": []})


def send(event, **data):
    if _suppress_live_off and event == "live" and data.get("kind") == "state" and data.get("on") is False:
        return
    print("SDUI " + json.dumps(dict(event=event, **data), ensure_ascii=True, allow_nan=False), flush=True)


async def ask_ui(session, event, timeout, **data):
    key = uuid.uuid4().hex
    future = asyncio.get_running_loop().create_future()
    _pending[key] = session, future
    if event == "approve":
        timeline_mark("confirmation_wait")
    try:
        send(event, id=key, **data)
        async with asyncio.timeout(timeout):
            result = await future
            if event == "approve":
                timeline_mark("confirmation_end", reason="accepted" if result is True else "denied")
            return result
    except asyncio.CancelledError:
        if event == "approve":
            timeline_mark("confirmation_end", reason="cancelled")
        raise
    except TimeoutError:
        if event == "approve":
            timeline_mark("confirmation_end", reason="timeout")
            send("approval_timeout", id=key)
        return False
    finally:
        _pending.pop(key, None)
        if event == "approve":
            send("dismiss", id=key)


def surface(session, frame):
    if frame is None or not frame.width or not frame.height:
        return None
    region = frame.meta.get("region")
    if not region:
        display = session.displays.get(frame.meta.get("display", session.display), {})
        region = [
            *display.get("origin", [0, 0]),
            display.get("width_pt", frame.width),
            display.get("height_pt", frame.height),
        ]
    return dict(region=region, width=frame.width, height=frame.height, seq=frame.seq)


async def show(session, cmd, frame):
    geometry = surface(session, frame)
    if not geometry:
        return False
    args = {
        k: v
        for k, v in cmd.args.items()
        if k
        in {
            "x",
            "y",
            "w",
            "h",
            "r",
            "n",
            "x1",
            "x2",
            "y1",
            "y2",
            "pts",
            "moves",
            "label",
            "text",
            "id",
            "color",
            "width",
            "speed",
            "icon",
            "keep",
            "straight",
        }
    }
    verb = cmd.verb.removeprefix("el_")
    if el := cmd.args.get("element"):
        x, y, w, h = (el[k] for k in ("x", "y", "w", "h"))
        args["element"] = dict(x=x, y=y, w=w, h=h)
        args.update(x=x + w / 2, y=y + h / 2, r=max(w, h) / 2)
        if verb in ("box", "highlight", "ellipse"):
            args.update(x=x, y=y, w=w, h=h)
    return await ask_ui(session, "draw", 3, shape=verb, args=args, **geometry)


def selection(session):
    raw = os.environ.get("STARDIVE_GUIDE_POINTS")
    if not raw or session.mode != "guide":
        return None
    frame = session.ring.newest()
    geo = surface(session, frame)
    if not geo:
        return None
    x, y, w, h = geo["region"]
    try:
        points = [
            {"x": int((px - x) * frame.width // w), "y": int((py - y) * frame.height // h)}
            for px, py in json.loads(raw)
        ]
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        return None
    return session._guide_selection({"seq": frame.seq, "points": points})


async def transcribe(model, pcm, *, on_fallback=None):
    """An opt-in one-shot pipe, separate from screen/task sessions."""
    from ..audio import local_speech
    from ..audio.stt import AudioTooLong, make_stt
    from ..config import RAIXIS_SEED, Config

    if not 0 < len(pcm) <= 24000 * 2 * 30 or len(pcm) % 2:
        raise ValueError("invalid PCM length")
    cfg = Config()
    cfg.stt_language = os.environ.get("STARDIVE_SPEECH_LANGUAGE", "")
    spec = model if model in (RAIXIS_SEED, "whisper-local") or local_speech.is_local(model) else f"ark:{model}"
    # Match Session.transcribe. Keep time for the bundled recognizer inside
    # the launcher's 42 s deadline and never upload a local recording.
    try:
        async with asyncio.timeout(22 if spec == RAIXIS_SEED else 35):
            return await make_stt(spec, cfg).transcribe(pcm, 24000)
    except AudioTooLong:
        raise
    except Exception as exc:
        if spec != RAIXIS_SEED:
            raise
        local = await asyncio.to_thread(local_speech.downloaded, exclude=spec)
        if not local:
            raise
        if on_fallback:
            on_fallback()
        try:
            async with asyncio.timeout(15):
                return await make_stt(local, cfg).transcribe(pcm, 24000)
        except Exception:
            raise exc from None


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--transcribe":
    from ..audio.utterance import clean_transcript
    from ..providers.base import UpstreamAuthError

    try:
        audio = sys.stdin.buffer.read(24000 * 2 * 30 + 1)
        result = asyncio.run(
            transcribe(sys.argv[2], audio, on_fallback=lambda: print("SDSTT LOCAL", file=sys.stderr, flush=True))
        )
        result = clean_transcript(result)
    except UpstreamAuthError:
        sys.exit(3)
    except Exception:
        sys.exit(1)
    if not result:
        sys.exit(2)
    print(result)
