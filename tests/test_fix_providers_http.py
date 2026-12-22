"""Provider stream bugs: text lost at odd line breaks, refusals read as
success, answers that are no stream, and OpenAI's 16-token floor."""
import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from freefall.config import Config
from freefall.providers import _http, get_provider
from freefall.providers.base import Message, ProviderError

MSGS = [Message("system", "sys"), Message("user", "do it")]
SPECS = {
    "openrouter": "openrouter:a/b",
    "anthropic": "anthropic:claude-haiku-5-5",
    "gemini": "gemini:gemini-3.1-flash-lite",
    "gemini-cu": "gemini-computer-use:gemini-4-neon",
    "openai": "openai:gpt-6-luna",
}


@pytest.fixture
def run(monkeypatch):
    for name in ("OPENROUTER", "ANTHROPIC", "GEMINI", "OPENAI"):
        monkeypatch.setenv(f"{name}_API_KEY", "k")

    def go(vendor, answer, max_tokens=50, seen=None):
        def handler(request):
            if seen is not None:
                seen.append(json.loads(request.content))
            return answer

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(_http, "client", lambda base_url="": http)

        async def collect():
            with patch("httpx.AsyncClient", return_value=http):  # the OpenAI adapter opens its own
                stream = get_provider(SPECS[vendor], Config()).stream(MSGS, max_tokens=max_tokens)
                return "".join([text async for text in stream])

        return asyncio.run(collect())

    return go


def sse(*events, done=False):
    body = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
@pytest.mark.parametrize("vendor", ["openrouter", "openai"])
def test_unicode_line_separators_inside_the_text_are_not_line_breaks(run, vendor, sep):
    line = f'type "one{sep}two"\n'
    events = {"openrouter": [{"choices": [{"delta": {"content": line}}]}],
              "openai": [{"type": "response.output_text.delta", "delta": line},
                         {"type": "response.completed", "response": {}}]}[vendor]
    assert run(vendor, sse(*events, done=True)) == line


def test_line_breaks_split_between_chunks():
    async def chunks():
        for c in (b"data: 1\r", b"\n\r\ndata", b": 2\r\r", b"tail"):
            yield c

    async def go():
        return [x async for x in _http.sse_lines(httpx.Response(200, content=chunks()))]

    assert asyncio.run(go()) == ["data: 1", "", "data: 2", "", "tail"]


@pytest.mark.parametrize(("vendor", "events"), [
    ("anthropic", [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "click 412 2"}},
                   {"type": "message_delta", "delta": {"stop_reason": "refusal"}, "usage": {"output_tokens": 3}},
                   {"type": "message_stop"}]),
    ("gemini", [{"promptFeedback": {"blockReason": "SAFETY"}}]),
    ("gemini", [{"candidates": [{"content": {"parts": [{"text": "click 412 2"}]}, "finishReason": "PROHIBITED_CONTENT"}]}]),
    ("gemini-cu", [{"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}]),
    ("openrouter", [{"choices": [{"delta": {"content": "click 412 2"}, "finish_reason": "content_filter"}]}]),
])
def test_a_refused_reply_is_an_error_not_an_empty_or_partial_success(run, vendor, events):
    with pytest.raises(ProviderError, match="refus|block"):
        run(vendor, sse(*events))


def test_a_length_limited_reply_still_ends_normally(run):
    assert run("openrouter", sse({"choices": [{"delta": {"content": "yes"}, "finish_reason": "length"}]}, done=True)) == "yes"
    assert run("gemini", sse({"candidates": [{"content": {"parts": [{"text": "yes"}]}, "finishReason": "MAX_TOKENS"}]})) == "yes"


@pytest.mark.parametrize("answer", [
    httpx.Response(200, json={"error": "Unexpected endpoint or method. (POST /chat/completions)"}),
    httpx.Response(200, html="<html>sign in</html>"),
    httpx.Response(302, headers={"location": "https://example.invalid/login"}),
])
def test_an_answer_that_is_no_stream_is_an_error(run, answer):
    with pytest.raises(ProviderError, match="base URL"):
        run("openrouter", answer)


def test_openai_asks_for_at_least_16_tokens(run):
    """The Responses API rejects max_output_tokens < 16; the cache warm-up
    asks for 1 and the hands-free yes/no judge for 8."""
    seen = []
    answer = sse({"type": "response.output_text.delta", "delta": "yes"},
                 {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}})
    assert run("openai", answer, max_tokens=8, seen=seen) == "yes"
    assert seen[0]["max_output_tokens"] == 16
    with pytest.raises(ProviderError, match="incomplete"):  # a planner reply cut short still fails closed
        run("openai", answer, max_tokens=600, seen=seen)
    assert seen[1]["max_output_tokens"] == 600


def test_realtime_without_a_key_says_what_is_missing(monkeypatch):
    from freefall.providers.openai_realtime import OpenAIRealtime

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def go():
        async for _ in OpenAIRealtime().stream(MSGS):
            pass

    with pytest.raises(ProviderError, match="no OpenAI API key"):
        asyncio.run(go())


def test_a_codex_that_exited_is_not_killed_again_at_exit():
    """Its pid may belong to another program by then."""
    import sys

    from freefall.providers import chatgpt

    async def go():
        t = chatgpt.ProcessTransport([sys.executable, "-c", "pass"], env={})
        await t.start()
        pid = t.proc.pid
        assert pid in chatgpt._LIVE_PIDS
        assert await t.recv() is None
        await t.proc.wait()
        for _ in range(100):
            if pid not in chatgpt._LIVE_PIDS:
                return True
            await asyncio.sleep(0.01)
        chatgpt._LIVE_PIDS.discard(pid)
        return False

    assert asyncio.run(go())
