"""Realtime session bugs, against a local WebSocket server or a stub socket."""
import asyncio
import json

import pytest
from websockets.asyncio.server import serve

from freefall.live.gemini import GeminiLiveBackend
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.live.qwen import QwenOmniBackend
from freefall.providers.base import Message
from freefall.providers.gemini_live import GeminiLiveProvider
from freefall.types import Frame, ToolSpec

FRAME = Frame(b"jpg", 4, 2, 0.0)


def test_gemini_microphone_survives_a_dropped_socket():
    """The server drops the socket: the session resumes, and audio sent
    meanwhile waits for the new socket instead of ending the sender."""
    got: list[list[dict]] = []

    async def server(ws):
        mine: list[dict] = []
        got.append(mine)
        mine.append(json.loads(await ws.recv()))
        if len(got) == 1:
            await ws.send(json.dumps({"setupComplete": {}}))
            await ws.send(json.dumps({"sessionResumptionUpdate": {"newHandle": "h1", "resumable": True}}))
            mine.append(json.loads(await ws.recv()))
            await ws.close(1011)
            return
        # Anything sent before setupComplete breaks the Live API's rules.
        try:
            early = await asyncio.wait_for(ws.recv(), 0.4)
        except TimeoutError:
            early = None
        mine.append({"early": early})
        await ws.send(json.dumps({"setupComplete": {}}))
        async for raw in ws:
            mine.append(json.loads(raw))

    async def go():
        async with serve(server, "127.0.0.1", 0) as srv:
            port = next(iter(srv.sockets)).getsockname()[1]
            b = GeminiLiveBackend(api_key="k", base_url=f"http://127.0.0.1:{port}/v1beta")
            await b.connect("sys", [])

            async def mic():
                while True:  # like LiveAgent._audio: one failed send ends the microphone
                    await b.send_audio(b"\1\0" * 160, 16000)
                    await asyncio.sleep(0.02)

            async def pump():
                async for _ in b.events():
                    pass

            tasks = [asyncio.create_task(mic()), asyncio.create_task(pump())]
            for _ in range(150):
                await asyncio.sleep(0.02)
                if tasks[0].done() or (len(got) == 2 and len(got[1]) > 4):
                    break
            failed = tasks[0].exception() if tasks[0].done() else None
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await b.close()
            return failed

    assert asyncio.run(go()) is None
    assert got[1][0]["setup"]["sessionResumption"] == {"handle": "h1"}
    assert got[1][1] == {"early": None}
    assert "audio" in got[1][2]["realtimeInput"]


def test_stopping_a_gemini_live_turn_leaves_no_tasks():
    async def server(ws):
        await ws.recv()
        await ws.send(json.dumps({"setupComplete": {}}))
        await ws.wait_closed()

    async def go():
        async with serve(server, "127.0.0.1", 0) as srv:
            port = next(iter(srv.sockets)).getsockname()[1]
            p = GeminiLiveProvider(api_key="k", base_url=f"http://127.0.0.1:{port}/v1beta")

            async def turn():
                async for _ in p.stream([Message("user", "hi")]):
                    pass

            t = asyncio.create_task(turn())
            await asyncio.sleep(0.3)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            names = [x.get_coro().__qualname__ for x in asyncio.all_tasks()]
            return [n for n in names if n in ("Event.wait", "Connection.recv")]

    assert asyncio.run(go()) == []


class StubSocket:
    def __init__(self):
        self.sent: list[dict] = []
        self.q: asyncio.Queue = asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        return json.dumps(await self.q.get())

    def creates(self):
        return sum(m["type"] == "response.create" for m in self.sent)


async def attach(backend):
    ws = backend._ws = StubSocket()
    seen = []

    async def pump():
        async for ev in backend.events():
            seen.append(ev)

    task = asyncio.create_task(pump())

    async def feed(*events):
        for e in events:
            ws.q.put_nowait(e)
        for _ in range(10):
            await asyncio.sleep(0)

    return ws, seen, feed, task


def test_openai_waits_for_the_running_response_before_asking_for_the_next():
    """A quick tool answers while the response that called it is still open;
    the server refuses a second response then, and the model went silent."""
    async def go():
        b = OpenAIRealtimeBackend(api_key="k")
        ws, _, feed, task = await attach(b)
        await feed({"type": "response.created", "response": {}},
                   {"type": "response.function_call_arguments.done", "call_id": "c1", "name": "say", "arguments": "{}"})
        await b.send_tool_result("c1", "say", {"ok": True})
        await b.send_tool_result("c2", "say", {"ok": True})
        early = ws.creates()
        await feed({"type": "response.done", "response": {"status": "completed"}})
        after = ws.creates()
        await feed({"type": "response.created"}, {"type": "response.done", "response": {"status": "completed"}})
        idle = ws.creates()
        await b.send_text("next")
        task.cancel()
        return early, after, idle, ws.creates()

    assert asyncio.run(go()) == (0, 1, 1, 2)


def test_openai_asks_again_when_the_server_was_already_answering():
    async def go():
        b = OpenAIRealtimeBackend(api_key="k")
        ws, _, feed, task = await attach(b)
        await b.send_tool_result("c1", "say", {"ok": True})
        await feed({"type": "error", "error": {"code": "conversation_already_has_active_response"}})
        early = ws.creates()
        await feed({"type": "response.done", "response": {"status": "completed"}})
        late = ws.creates()
        # Another refused request must not block every later one.
        await feed({"type": "error", "error": {"code": "invalid_value"}})
        await b.send_text("next")
        task.cancel()
        return early, late, ws.creates()

    assert asyncio.run(go()) == (1, 2, 3)


def test_openai_a_barge_in_drops_the_waiting_request():
    """The server answers the user's new words by itself (server VAD)."""
    async def go():
        b = OpenAIRealtimeBackend(api_key="k")
        ws, _, feed, task = await attach(b)
        await feed({"type": "response.created"})
        await b.send_tool_result("c1", "say", {"ok": True})
        await feed({"type": "response.done", "response": {"status": "cancelled"}})
        task.cancel()
        return ws.creates()

    assert asyncio.run(go()) == 0


@pytest.mark.parametrize(("response", "text"), [
    ({"status": "failed", "status_details": {"type": "failed", "error": {"code": "rate_limit_exceeded"}}}, "rate_limit_exceeded"),
    ({"status": "incomplete", "status_details": {"reason": "content_filter"}}, "content_filter"),
])
def test_openai_failed_response_is_reported(response, text):
    async def go():
        _, seen, feed, task = await attach(OpenAIRealtimeBackend(api_key="k"))
        await feed({"type": "response.done", "response": response})
        task.cancel()
        return [(e.kind, e.text) for e in seen]

    assert asyncio.run(go()) == [("error", f"response {response['status']}: {text}"), ("turn_complete", "")]


def test_openai_live_reaches_a_loopback_http_base_url():
    async def server(ws):
        await ws.wait_closed()

    async def go(cls):
        async with serve(server, "127.0.0.1", 0) as srv:
            port = next(iter(srv.sockets)).getsockname()[1]
            b = cls(model="m", api_key="k", base_url=f"http://127.0.0.1:{port}/v1")
            await b.connect("sys", [])
            await b.close()

    asyncio.run(go(OpenAIRealtimeBackend))
    asyncio.run(go(QwenOmniBackend))


def test_qwen_speaks_the_documented_dialect():
    async def go():
        b = QwenOmniBackend(model="m", api_key="k")
        ws, seen, feed, task = await attach(b)
        before = await b.send_frame(FRAME)
        await b.send_audio(b"\0\0" * 160, 16000)
        after = await b.send_frame(FRAME)
        await feed({"type": "response.text.delta", "delta": "a"}, {"type": "response.audio_transcript.delta", "delta": "b"},
                   {"type": "response.audio.delta", "delta": "AAA="})
        task.cancel()
        return before, after, [m["type"] for m in ws.sent], [(e.kind, e.text or e.audio) for e in seen]

    before, after, sent, seen = asyncio.run(go())
    assert (before, after) == (False, True)
    assert sent == ["input_audio_buffer.append", "input_image_buffer.append"]
    assert seen == [("transcript_out", "a"), ("transcript_out", "b"), ("audio_out", b"\0\0")]
    b = QwenOmniBackend(model="m", api_key="k")
    tool = b.session_update("s", [ToolSpec("act", "Act", {"type": "object"})])["session"]["tools"][0]
    assert tool == {"type": "function", "function": {"name": "act", "description": "Act", "parameters": {"type": "object"}}}
