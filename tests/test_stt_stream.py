"""Push-to-talk audio streamed to a realtime transcriber, with whole-clip fallback."""
import asyncio
import base64
import json

from websockets.asyncio.server import serve

from freefall.audio.stt import RealtimeTranscriptionStream, make_stt_stream
from freefall.config import Config
from freefall.server.session import HEADER, Session


async def fake_server(transcript="click Send", fail=False):
    """A transcription endpoint that answers like OpenAI's realtime API."""
    seen = {"events": [], "audio": b"", "path": None, "auth": None}

    async def handler(ws):
        seen["path"] = ws.request.path
        seen["auth"] = ws.request.headers.get("Authorization")
        async for raw in ws:
            ev = json.loads(raw)
            seen["events"].append(ev["type"])
            if ev["type"] == "input_audio_buffer.append":
                seen["audio"] += base64.b64decode(ev["audio"])
            elif ev["type"] == "session.update":
                seen["session"] = ev["session"]
            elif ev["type"] == "input_audio_buffer.commit":
                if fail:
                    await ws.send(json.dumps({"type": "error", "error": {"message": "nope"}}))
                    continue
                await ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "it_1"}))
                await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.delta",
                                          "item_id": "it_1", "delta": "click"}))
                await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                                          "item_id": "it_1", "transcript": f" {transcript} "}))

    server = await serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/v1", seen


def test_stream_sends_audio_while_held_and_returns_the_transcript():
    async def run():
        server, base, seen = await fake_server()
        async with server:
            s = RealtimeTranscriptionStream("gpt-live-transcribe", "k", base).start()
            s.feed(b"\x01\x00" * 100)  # queued before the socket is open
            s.feed(b"\x02\x00" * 100)
            text = await s.final(2)
            await s.close()
        assert text == "click Send" and s.deltas == ["click"]
        assert seen["path"] == "/v1/realtime?intent=transcription" and seen["auth"] == "Bearer k"
        assert seen["events"][0] == "session.update" and seen["events"][-1] == "input_audio_buffer.commit"
        assert seen["session"]["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
        assert seen["session"]["audio"]["input"]["turn_detection"] is None
        assert seen["session"]["audio"]["input"]["transcription"]["model"] == "gpt-live-transcribe"
        assert seen["audio"] == b"\x01\x00" * 100 + b"\x02\x00" * 100

    asyncio.run(run())


def test_stream_errors_raise_so_the_caller_falls_back():
    async def run():
        server, base, _ = await fake_server(fail=True)
        async with server:
            s = RealtimeTranscriptionStream("m", "k", base).start()
            s.feed(b"\x00\x00" * 10)
            try:
                await s.final(2)
            except RuntimeError as exc:
                return str(exc)
            finally:
                await s.close()

    assert "error" in asyncio.run(run())


def test_unreachable_stream_fails_fast():
    async def run():
        s = RealtimeTranscriptionStream("m", "k", "http://127.0.0.1:9/v1", connect_timeout=1).start()
        try:
            await s.final(2)
        except RuntimeError as exc:
            return str(exc)
        finally:
            await s.close()

    assert "connect failed" in asyncio.run(run())


def test_stream_needs_the_realtime_spec_and_an_openai_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert make_stt_stream("openai-realtime:gpt-live-transcribe", Config()) is None
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert make_stt_stream("", Config()) is None
    assert make_stt_stream("openai:gpt-4o-mini-transcribe", Config()) is None
    assert make_stt_stream("openai-realtime:gpt-live-transcribe", Config()).model == "gpt-live-transcribe"


class FakeStream:
    def __init__(self, text=None):
        self.text, self.fed, self.closed = text, b"", False

    def start(self):
        return self

    def feed(self, pcm):
        self.fed += pcm

    async def final(self, timeout):
        if self.text is None:
            raise RuntimeError("STT stream failed")
        return self.text

    async def close(self):
        self.closed = True


def _session_with(monkeypatch, stream):
    from freefall.server import session as session_mod

    monkeypatch.setattr(session_mod, "make_stt_stream", lambda spec, cfg: stream)
    s = Session(Config(provider="fake", decider="fake", stt="fake:typed by the batch fallback"))
    started = []

    async def start(text, **kw):
        started.append(text)

    s.start = start
    return s, started


def test_push_to_talk_uses_the_streamed_transcript(monkeypatch):
    stream = FakeStream("scroll down")
    s, started = _session_with(monkeypatch, stream)

    async def run():
        s.media(HEADER.pack(2, 0, 1) + bytes(4800))
        s.media(HEADER.pack(2, 0, 2) + bytes(4800))
        await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
        await s.transcription

    try:
        asyncio.run(run())
    finally:
        s.tasks.close()
    assert started == ["scroll down"] and stream.fed == bytes(9600) and stream.closed
    assert s.stt_stream is None


def test_failed_stream_falls_back_to_whole_clip_stt(monkeypatch):
    stream = FakeStream(None)
    s, started = _session_with(monkeypatch, stream)

    async def run():
        s.media(HEADER.pack(2, 0, 1) + bytes(48000))
        await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
        await s.transcription

    try:
        asyncio.run(run())
    finally:
        s.tasks.close()
    assert started and started[0].startswith("typed") and stream.closed
    assert "stt stream" in s.last_error
