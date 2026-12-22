"""Work that no longer waits its turn between a request and its first action."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.live import local as local_mod
from freefall.live.local import LocalLiveBackend
from freefall.server.session import Session

from test_live import silence, tone


class SlowSTT:
    name = "fake:slow"

    def __init__(self, *texts, fail=0):
        self.texts, self.fail = list(texts), fail
        self.calls = []

    async def transcribe(self, pcm, rate):
        self.calls.append(round(len(pcm) / 2 / rate, 2))
        if self.fail:
            self.fail -= 1
            raise RuntimeError("busy")
        text = self.texts.pop(0) if self.texts else "whole sentence"
        await asyncio.sleep(0.01)
        return text


async def feed(b, pcm):
    await b.send_audio(pcm, 24000)
    await asyncio.sleep(0.002)


def heard(b):
    out = []
    while not b.q.empty():
        ev = b.q.get_nowait()
        if ev.kind == "tool_call":
            out.append(ev.args["text"])
    return out


def run_live(stt, chunks, before_end=None):
    async def run():
        b = LocalLiveBackend(stt)
        await b.connect("", [])
        for c in chunks:
            await feed(b, c)
        if before_end is not None:
            before_end(b)
        for _ in range(16):
            await feed(b, silence(0.05))
        await asyncio.sleep(0.05)
        await b.close()
        return heard(b)

    return asyncio.run(run())


SPEECH = [tone(0.05)] * 10


def test_the_transcript_is_made_during_the_closing_pause_and_handed_over_after_it():
    stt = SlowSTT("open Safari")
    seen = []

    def before_end(b):  # 0.45 s of quiet: transcribed, but the sentence is not over
        seen.append((list(stt.calls), heard(b)))

    texts = run_live(stt, SPEECH + [silence(0.05)] * 9, before_end)
    assert len(seen[0][0]) == 1 and seen[0][1] == []
    assert texts == ["open Safari"] and len(stt.calls) == 1


def test_going_on_after_a_pause_drops_the_early_transcript():
    stt = SlowSTT("open", "open Safari and Mail")
    texts = run_live(stt, SPEECH + [silence(0.05)] * 9 + SPEECH)
    assert texts == ["open Safari and Mail"] and stt.calls[-1] > stt.calls[0]


def test_a_soft_ending_is_transcribed_whole(monkeypatch):
    soft = LocalLiveBackend._still
    n = []

    def still(self):  # the third quiet chunk after the early cut is nearly speech
        n.append(1)
        return len(n) != 3 and soft(self)

    monkeypatch.setattr(LocalLiveBackend, "_still", still)
    stt = SlowSTT("cut off")
    assert run_live(stt, SPEECH) == ["whole sentence"] and len(stt.calls) == 2


def test_a_failed_early_transcript_is_made_again():
    assert run_live(SlowSTT(fail=1), SPEECH) == ["whole sentence"]


def test_a_blip_is_never_transcribed():
    stt = SlowSTT()
    assert run_live(stt, [tone(0.1)]) == [] and stt.calls == []
    assert local_mod.EARLY_STT_MS < local_mod.MIN_SILENCE_MS


@pytest.mark.parametrize("how", ["stop", "mute"])
def test_stop_and_mute_drop_the_early_transcript(how):
    async def run():
        b = LocalLiveBackend(SlowSTT("send it"))
        await b.connect("", [])
        for c in SPEECH + [silence(0.05)] * 6:
            await b.send_audio(c, 24000)
        early = b._early
        assert early is not None
        if how == "stop":
            b.drop_pending()
        else:
            await b.drop_audio()
        for _ in range(16):
            await feed(b, silence(0.05))
        await asyncio.sleep(0.03)
        await b.close()
        return early.cancelled(), heard(b)

    assert asyncio.run(run()) == (True, [])


def test_stop_drops_a_finished_sentence_still_being_transcribed():
    async def run():
        b = LocalLiveBackend(SlowSTT("send it"))
        await b.connect("", [])
        for c in SPEECH + [silence(0.05)] * 14:
            await b.send_audio(c, 24000)
        await asyncio.sleep(0.002)  # the worker took it, with its early transcription
        assert b.utterances.empty()
        b.drop_pending()
        await asyncio.sleep(0.03)
        await b.close()
        return heard(b)

    assert asyncio.run(run()) == []


def test_hands_free_speech_opens_the_model_connections(monkeypatch):
    from freefall.server import session as session_mod

    for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(k, "k")
    warmed = []

    async def fake_warm(url, timeout=5.0):
        warmed.append(url)

    monkeypatch.setattr(session_mod, "http_warm", fake_warm)

    async def run():
        s = Session(Config(provider="openrouter:x", decider="openai:gpt-6-luna", stt="openai:x", grounder=""))
        s.judge().provider = None  # its own warm-up is not what this is about
        await s.live_start("local")
        s.live.backend.stt.transcribe = AsyncMock(return_value="")  # no network
        await asyncio.sleep(0)
        assert warmed == []  # silence contacts nobody
        for _ in range(2):  # two sentences within a minute: once
            for c in [tone(0.05)] * 6 + [silence(0.05)] * 16:
                s.live.feed_audio(c)
            await asyncio.sleep(0.05)
        await s.close()

    asyncio.run(run())
    assert warmed == ["https://openrouter.ai/api/v1", "https://api.openai.com/v1"]
