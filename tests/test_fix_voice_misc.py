"""Targets named "first/last ...", long dictation, quiet stream teardown."""
import asyncio
import gc

from freefall.audio import stt
from freefall.audio.stt import GeminiTranscription, RealtimeTranscriptionStream
from freefall.live.resolve import match_ax


def field(name, y):
    return dict(role="AXTextField", title=name, x=10, y=y, w=100, h=20)


def test_first_and_last_name_fields_are_names_not_positions():
    form = [field("User name", 10), field("First name", 40), field("Last name", 70), field("Company name", 100)]
    assert match_ax("first name field", form)[0]["title"] == "First name"
    assert match_ax("the last name field", form)[0]["title"] == "Last name"
    assert match_ax("second name field", form)[0]["title"] == "First name"  # still a position
    assert match_ax("last name field", form[:2])[0]["title"] == "First name"


def test_gemini_transcribes_two_minutes_of_speech_whole(monkeypatch):
    """Push to talk takes up to 120 s: about 400 words, more than 256 tokens."""
    said = [f"word{i}" for i in range(400)] + ["don't", "send", "it"]

    class Resp:
        status_code = 200

        def __init__(self, limit):
            self.text = " ".join(said[:limit])  # a token a word at the very best

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": self.text}]}}]}

    class Http:
        async def post(self, url, *, json, **kw):
            return Resp(json["generationConfig"]["maxOutputTokens"])

    monkeypatch.setattr(stt, "client", lambda url: Http())
    text = asyncio.run(GeminiTranscription("", "k", "http://x").transcribe(b"\0\0", 24000))
    assert text.endswith("don't send it")


def test_a_dropped_stream_leaves_no_error_behind():
    seen = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: seen.append(ctx["message"]))
        s = RealtimeTranscriptionStream("m", "k", "http://127.0.0.1:9", connect_timeout=1).start()
        await asyncio.sleep(0.2)
        await s.close()  # let go of without a transcript (Stop)
        del s
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert seen == []
