"""After `data: [DONE]` the connection is kept for the next request."""
import asyncio
import time

import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import Message
from freefall.providers.openai_compatible import OpenAICompatibleProvider

DONE = b"data: [DONE]\n\n"
CHAT = b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n' + DONE
CLAUDE = (b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}\n\n'
          b'data: {"type":"message_stop"}\n\n')


def ask(body, end_after, provider=OpenAICompatibleProvider, *, times=3, gap=0.15):
    """(connections opened, slowest reply in seconds, tasks left at the end).
    The server sends the end of the body `end_after` s after it (None: never)."""
    opened = 0

    async def serve(reader, writer):
        nonlocal opened
        opened += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                size = int(next(x for x in head.lower().split(b"\r\n") if x.startswith(b"content-length:")).split(b":")[1])
                await reader.readexactly(size)
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
                             + b"%x\r\n%s\r\n" % (len(body), body))
                await writer.drain()
                if end_after is None:
                    await reader.read()  # until the client gives up
                    return
                await asyncio.sleep(end_after)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def go():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        p = provider("m", "k", f"http://127.0.0.1:{port}/v1")
        slowest = 0.0
        for _ in range(times):
            t0 = time.perf_counter()
            assert [x async for x in p.stream([Message("user", "hi")])] == ["ok"]
            slowest = max(slowest, time.perf_counter() - t0)
            await asyncio.sleep(gap)
        await asyncio.sleep(0)
        left = len(_http._draining)
        await _http.aclose_all()
        server.close()
        return opened, slowest, left

    return asyncio.run(go())


@pytest.mark.parametrize(("body", "provider"), [(CHAT, OpenAICompatibleProvider), (CLAUDE, AnthropicProvider)])
def test_the_next_request_reuses_the_connection(body, provider):
    assert ask(body, 0.05, provider)[0] == 1


def test_back_to_back_requests_reuse_the_connection_when_the_body_ended():
    assert ask(CHAT, 0.0, gap=0.02)[0] == 1


def test_a_server_that_never_ends_the_body_delays_nothing(monkeypatch):
    monkeypatch.setattr(_http, "DRAIN_S", 0.5)
    opened, slowest, left = ask(CHAT, None, gap=0.9)
    assert (opened, left) == (3, 0)  # given up on, closed, and nothing left running
    assert slowest < 0.45  # waiting for the body would take DRAIN_S; a busy machine takes far less
