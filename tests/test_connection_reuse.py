"""One connection per model host: the turn after a finished reply must not
pay a new handshake (providers/_http._drain)."""
import asyncio
import json
import time

import pytest

from freefall.decide.jev import JevDecider
from freefall.decide.base import Question
from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import Message
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.openai_responses import OpenAIResponses

CHAT = ['{"choices":[{"delta":{"content":"ok"}}]}', "[DONE]"]
RESPONSES = ['{"type":"response.output_text.delta","delta":"ok"}', '{"type":"response.completed","response":{}}']
CLAUDE = ['{"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}', '{"type":"message_stop"}']


async def serve(body_events, use, *, end=True):
    """Run `use(base_url)` against a server that sends the end of the body in
    a packet of its own, or never (`end=False`). Returns (result, connections)."""
    conns, writers = [], []

    async def handle(r, w):
        conns.append(1)
        writers.append(w)
        try:
            while head := await r.readuntil(b"\r\n\r\n"):
                n = next((int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length")), 0)
                await r.readexactly(n)
                w.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
                for e in body_events:
                    raw = f"data: {e}\n\n".encode()
                    w.write(b"%x\r\n" % len(raw) + raw + b"\r\n")
                await w.drain()
                await asyncio.sleep(0.01)
                if end:
                    w.write(b"0\r\n\r\n")
                    await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        return await use(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"), len(conns)
    finally:
        await _http.aclose_all()
        for w in writers:
            w.close()
        server.close()


@pytest.mark.parametrize("make, events", [
    (lambda url: OpenAICompatibleProvider("m", "k", url), CHAT),
    (lambda url: OpenAIResponses("m", api_key="k", base_url=url), RESPONSES),
    (lambda url: OpenAIResponses("m", api_key="k", base_url=url), [RESPONSES[0], "[DONE]"]),
    (lambda url: AnthropicProvider("m", "k", url), CLAUDE),
], ids=["chat", "responses", "responses-done", "anthropic"])
def test_three_turns_use_one_connection(make, events):
    async def use(url):
        texts = []
        for _ in range(3):
            texts.append("".join([c async for c in make(url).stream([Message("user", "go")])]))
            await asyncio.sleep(0.05)  # the end of the body is read in the background
        return texts

    texts, conns = asyncio.run(serve(events, use))
    assert texts == ["ok"] * 3 and conns == 1


def test_a_body_that_never_ends_does_not_hold_the_reply(monkeypatch):
    monkeypatch.setattr(_http, "DRAIN_S", 0.05)

    async def use(url):
        t0 = time.monotonic()
        text = "".join([c async for c in OpenAICompatibleProvider("m", "k", url).stream([Message("user", "go")])])
        return text, time.monotonic() - t0

    (text, took), _ = asyncio.run(serve(CHAT, use, end=False))
    assert text == "ok" and took < 2


def test_jev_questions_share_a_connection():
    answer = json.dumps({"answers": {"done": {"type": "noul", "noul": 0.9}}})
    conns = []

    async def handle(r, w):
        conns.append(1)
        try:
            while head := await r.readuntil(b"\r\n\r\n"):
                n = next(int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length"))
                await r.readexactly(n)
                w.write(f"HTTP/1.1 200 OK\r\ncontent-length: {len(answer)}\r\n\r\n{answer}".encode())
        except asyncio.IncompleteReadError:
            w.close()

    async def run():
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        d = JevDecider(api_key="k", base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        for _ in range(2):
            assert (await d.decide([Question("done", "predicate", "Open?")]))[0].probability == 0.9
        await _http.aclose_all()
        server.close()

    asyncio.run(run())
    assert len(conns) == 1
