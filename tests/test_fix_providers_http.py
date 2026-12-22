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
