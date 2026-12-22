"""A speech-to-text server for one case: the simulated microphone sends noise,
and this says which words that noise stood for. It answers after a delay like
that of a fast local Whisper."""
from __future__ import annotations

import asyncio
import json


async def serve(words, delay=0.3):
    """`words()` gives what was said so far. Returns (server, base URL)."""
    async def answer(reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").lower()
            size = next((int(x.split(":")[1]) for x in head.split("\r\n") if x.startswith("content-length:")), 0)
            text = words() if head.startswith("post") else ""
            if size:
                await reader.readexactly(size)
            await asyncio.sleep(delay if head.startswith("post") else 0)
            body = json.dumps({"text": text}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nconnection: close\r\ncontent-length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
