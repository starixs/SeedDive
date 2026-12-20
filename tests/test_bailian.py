"""Offline request/response checks for Beijing Model Studio and Qianwen AI."""

import asyncio
import base64
import json

import httpx
import pytest

from freefall.audio import stt
from freefall.commands import NORM1000, coordinate_space
from freefall.config import Config, bailian_host, load_config
from freefall.decide import Question, get_decider
from freefall.providers import Frame, Message, ProviderError, _http, get_provider

VISION = "bailian:qwen3-vl-plus"
ASR = "bailian:qwen3-asr-flash"
FRAME = Frame(b"synthetic-jpeg", 1280, 800, 0)
ENDPOINT = "https://ws-a1.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
KEY = "offline-test-value"


@pytest.mark.parametrize("workspace", ["a", "0", "ws-a1", "w" * 63])
def test_workspace_host(workspace):
    assert bailian_host(workspace) == f"{workspace}.cn-beijing.maas.aliyuncs.com"


@pytest.mark.parametrize(
    "workspace",
    [
        "",
        "a-",
        "-a",
        "A",
        "a_b",
        "ws.dev",
        "ws/xx",
        "ws@host",
        "ws:443",
        " x",
        "foo\n",
        "a" * 64,
        "中文",
        "https://host",
        None,
        1,
    ],
)
def test_invalid_workspace_rejected(workspace):
    with pytest.raises(ValueError, match="FREEFALL_BAILIAN_WORKSPACE"):
        bailian_host(workspace)


def test_workspace_env_and_untrusted_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FREEFALL_BAILIAN_WORKSPACE", raising=False)
    monkeypatch.delenv("FREEFALL_BAILIAN_PLATFORM", raising=False)
    (tmp_path / "stardive.toml").write_text('bailian_workspace = "unexpected"\nbailian_platform = "qianwen"\n')
    from freefall import config

    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    assert load_config().bailian_workspace == ""
    assert load_config().bailian_platform == "beijing"
    monkeypatch.setenv("FREEFALL_BAILIAN_WORKSPACE", "ws-a1")
    assert load_config().bailian_workspace == "ws-a1"
    monkeypatch.setenv("FREEFALL_BAILIAN_PLATFORM", "qianwen")
    assert load_config().qwen_host() == "maas.qianwenaiapi.com"


@pytest.fixture
def mock(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "other-service")
    monkeypatch.setenv("FREEFALL_BAILIAN_BASE_URL", "https://unrelated.invalid/v1")
    monkeypatch.setenv("FREEFALL_DASHSCOPE_BASE_URL", "https://unrelated.invalid/v1")
    cfg = Config(bailian_workspace="ws-a1")
    cfg.base_urls["bailian"] = "http://elsewhere.invalid"
    requests = []

    def install(response, endpoint=ENDPOINT):
        def send(request):
            requests.append(request)
            assert request.method == "POST" and request.url == endpoint
            assert request.headers["authorization"] == f"Bearer {KEY}"
            if isinstance(response, Exception):
                raise response
            return response

        c = httpx.AsyncClient(transport=httpx.MockTransport(send))
        monkeypatch.setattr(_http, "client", lambda base_url: c)
        monkeypatch.setattr(stt, "client", lambda base_url: c)
        return cfg, requests

    return install


def sse(text):
    events = [
        {"choices": [{"delta": {"reasoning_content": "click 0 0\n"}}]},
        {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 42, "completion_tokens": 11}},
    ]
    return httpx.Response(200, text="".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n")


async def read(provider):
    messages = [Message("system", "Return lines"), Message("user", "找到 JSON 文件")]
    return "".join([s async for s in provider.stream(messages, images=[FRAME])])


def test_vision_stream_uses_beijing_and_command_text(mock):
    cfg, requests = mock(sse("move 150 250\n"))
    provider = get_provider(VISION, cfg)
    assert coordinate_space(provider) == NORM1000
    assert asyncio.run(read(provider)) == "move 150 250\n"
    (request,) = requests
    body = json.loads(request.content)
    assert body["model"] == "qwen3-vl-plus" and body["enable_thinking"] is False
    assert body["stream"] and body["stream_options"]["include_usage"]
    assert "response_format" not in body
    assert body["messages"][-1]["content"] == [
        {"type": "image_url", "image_url": {"url": FRAME.data_url()}},
        {"type": "text", "text": "找到 JSON 文件"},
    ]
    assert (provider.timing.input_tokens, provider.timing.output_tokens) == (42, 11)


def test_structured_decision_with_screenshot(mock):
    cfg, requests = mock(sse('{"answers":[{"name":"check","type":"predicate","probability":0.93}]}'))
    decider = get_decider(f"structured:{VISION}", cfg)
    question = Question(name="check", kind="predicate", instructions="输入框中有年报吗？")
    (answer,) = asyncio.run(decider.decide([question], images=[FRAME]))
    assert answer.probability == 0.93
    body = json.loads(requests[0].content)
    assert body["response_format"] == {"type": "json_object"}
    assert body["enable_thinking"] is False
    assert FRAME.data_url().encode() in requests[0].content


def test_asr_uses_inline_wav_and_nonstreaming_chat(mock):
    cfg, requests = mock(
        httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "  输入年报  "}, "finish_reason": "stop"}],
            },
        )
    )
    speech = stt.make_stt(ASR, cfg)
    pcm = bytes(480)
    assert asyncio.run(speech.transcribe(pcm, 24000)) == "输入年报"
    (request,) = requests
    body = json.loads(request.content)
    assert body["model"] == "qwen3-asr-flash" and body["stream"] is False
    (message,) = body["messages"]
    assert message["role"] == "user"
    (part,) = message["content"]
    assert part["type"] == "input_audio"
    prefix, data = part["input_audio"]["data"].split(",", 1)
    assert prefix == "data:audio/wav;base64"
    assert base64.b64decode(data) == stt.pcm_to_wav(pcm, 24000)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": {"message": KEY}}),
        httpx.Response(200, json={"choices": [{"message": {"content": KEY}, "finish_reason": "length"}]}),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, text=KEY),
        httpx.ConnectError(KEY),
    ],
)
def test_asr_safely_rejects_incomplete_or_invalid_transcript(mock, response):
    cfg, _ = mock(response)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(stt.make_stt(ASR, cfg).transcribe(bytes(8), 16000))
    assert KEY not in str(exc.value)


def test_vision_error_does_not_echo_request(mock):
    cfg, _ = mock(httpx.Response(401, json={"error": {"message": KEY + " private"}}))
    with pytest.raises(ProviderError, match="401") as exc:
        asyncio.run(read(get_provider(VISION, cfg)))
    assert KEY not in str(exc.value) and "private" not in str(exc.value)


@pytest.mark.parametrize("route", ["vision", "speech"])
def test_qianwen_keys_never_retried_on_bailian(mock, route):
    endpoint = "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions"
    cfg, requests = mock(httpx.Response(401, text=KEY), endpoint)
    cfg.bailian_platform = "qianwen"
    cfg.bailian_workspace = ""
    with pytest.raises(RuntimeError, match="401"):
        if route == "vision":
            asyncio.run(read(get_provider(VISION, cfg)))
        else:
            asyncio.run(stt.make_stt(ASR, cfg).transcribe(bytes(8), 16000))
    assert len(requests) == 1


def test_reject_unrecognized_platform(mock):
    cfg, requests = mock(httpx.Response(200))
    cfg.bailian_platform = "anything.invalid"
    with pytest.raises(ValueError, match="FREEFALL_BAILIAN_PLATFORM"):
        get_provider(VISION, cfg)
    with pytest.raises(ValueError, match="FREEFALL_BAILIAN_PLATFORM"):
        stt.make_stt(ASR, cfg)
    assert not requests


def test_no_other_key_or_host_fallback(mock, monkeypatch):
    cfg, requests = mock(httpx.Response(200))
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(ProviderError, match="DASHSCOPE_API_KEY"):
        asyncio.run(read(get_provider(VISION, cfg)))
    with pytest.raises(RuntimeError, match="DASHSCOPE_API_KEY"):
        asyncio.run(stt.make_stt(ASR, cfg).transcribe(bytes(8), 16000))
    cfg.bailian_workspace = ""
    with pytest.raises(ValueError):
        get_provider(VISION, cfg)
    with pytest.raises(ValueError):
        stt.make_stt(ASR, cfg)
    assert requests == []
