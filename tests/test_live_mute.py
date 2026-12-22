"""The microphone mute button while Live stays on (live.mute): a sentence cut
off by it neither hangs nor runs, and push to talk still works."""
import asyncio
import json
from unittest.mock import AsyncMock

from freefall.config import Config
from freefall.live.base import LiveEvent
from freefall.live.gemini import GeminiLiveBackend
from freefall.live.local import LocalLiveBackend
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.server.session import Session

from test_live import local_session, silence, tone
from test_live_local import ListSTT
from test_live_partial import READY, hands_free


def mic(s, pcm):
    for i in range(0, len(pcm), 1920):
        s.media(bytes([2]) + b"\0" * 12 + pcm[i:i + 1920])


async def mute(s, muted):
    await s.receive(json.dumps({"type": "live.mute", "data": {"muted": muted}}))


def test_local_live_forgets_the_half_sentence_and_hears_the_next_one():
    async def run():
        stt = ListSTT(["open Safari"])
        b = LocalLiveBackend(stt)
        await b.connect("", [])
        for i in range(20):  # 1 s of a sentence (words with gaps), then the mute: no silence follows
            await b.send_audio(tone(0.05) if i % 5 else silence(0.05), 24000)
        await b.drop_audio()
        assert b.ended == b.utt == 1
        for i in range(10):  # unmuted: half a second of a new sentence
            await b.send_audio(tone(0.05) if i % 5 else silence(0.05), 24000)
        for _ in range(20):
            await b.send_audio(silence(0.05), 24000)
        await asyncio.sleep(0.05)
        await b.close()
        return stt.calls, b

    calls, b = asyncio.run(run())
    assert len(calls) == 1 and calls[0] < 1.4  # the new sentence alone, not both joined
    kinds = []
    while not b.q.empty():
        kinds.append(b.q.get_nowait())
    assert [e.active for e in kinds if e.kind == "activity"] == [True, False, True, False]
    assert [e.args["text"] for e in kinds if e.kind == "tool_call"] == ["open Safari"]


def test_a_partial_from_before_the_mute_does_not_start_a_task(monkeypatch):
    class Slow:
        name = "fake:slow"

        async def transcribe(self, pcm, rate):
            await asyncio.sleep(0.05)
            return "Freefall open Mail and find"

    async def run():
        b = LocalLiveBackend(Slow(), partial_every_s=1.0)
        await b.connect("", [])
        for i in range(30):
            await b.send_audio(tone(0.05) if i % 5 else silence(0.05), 24000)
        assert b._partial is not None
        await b.drop_audio()
        await b._partial
        assert b.partials == 0
        await b.close()

        # Already with the session, and still being judged when the mute comes.
        s, started = hands_free(monkeypatch)
        s.live = AsyncMock()
        from freefall.decide.fake import FakeDecider

        slow = FakeDecider(json.loads(READY), delay_s=0.1)
        monkeypatch.setattr("freefall.server.session.get_decider", lambda *a, **k: slow)
        judged = asyncio.create_task(s.hear_partial("Freefall, open Mail and find the invoice"))
        await asyncio.sleep(0.02)
        await mute(s, True)
        assert (await judged)["why"] == "ended"
        assert (await s.hear_partial("Freefall, open Mail and find the invoice"))["why"] == "muted"
        assert not started

    asyncio.run(run())


def test_live_stays_on_and_push_to_talk_works_while_muted():
    async def run():
        s, _ = local_session()
        s.cfg.stt = "fake:open the report"
        s.start = AsyncMock(return_value={"task_id": 1})
        await s.live_start()
        agent = s.live
        mic(s, tone(0.6))
        await asyncio.sleep(0.02)
        await mute(s, True)
        heard = agent.metrics.audio_s
        await asyncio.sleep(0.05)
        assert s.live is agent and not s.start.await_count and not agent.backend.results
        # Push to talk: the audio goes to speech-to-text, not to Live.
        mic(s, tone(0.5))
        await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
        await asyncio.wait_for(s.transcription, 2)
        assert s.start.await_count == 1 and agent.metrics.audio_s == heard
        await mute(s, False)
        mic(s, tone(0.2))
        await asyncio.sleep(0.02)
        assert agent.metrics.audio_s > heard and not s.audio
        await s.live_stop()
        await mute(s, True)  # with Live off it is only remembered
        assert s.mic_muted

    asyncio.run(run())


def test_a_cloud_model_cannot_act_on_the_half_sentence_it_heard():
    async def run():
        s, _ = local_session()
        await s.live_start()
        a = s.live

        async def asks():
            a.backend.results.clear()
            await a._tool(LiveEvent("tool_call", call_id="c", name="say", args={"text": "hi"}))
            return a.backend.results[0][1]["ok"]

        mic(s, tone(0.3))
        await asyncio.sleep(0.02)
        await mute(s, True)
        assert not await asks()
        await a._on_event(LiveEvent("turn_complete"))
        assert await asks()
        a.last_voice_t = -1e9  # muted in silence: a request from before goes on
        await mute(s, True)
        assert await asks()
        await s.live_stop()

    asyncio.run(run())


def test_cloud_backends_drop_what_they_buffered():
    async def run():
        o = OpenAIRealtimeBackend(api_key="k")
        o._ws = AsyncMock()
        await o.drop_audio()
        assert json.loads(o._ws.send.await_args.args[0]) == {"type": "input_audio_buffer.clear"}
        g = GeminiLiveBackend(api_key="k")
        g.session = AsyncMock()
        await g.drop_audio()
        g.session.send_audio_end.assert_awaited_once()

    asyncio.run(run())


def test_no_still_listening_reminder_while_muted():
    async def run():
        s = Session(Config(provider="fake:scripted", live_reminder_min=0.02 / 60))
        s.emit, s.live, s.mic_muted = AsyncMock(), object(), True
        t = asyncio.create_task(s.remind_live())
        await asyncio.sleep(0.1)
        assert not s.emit.await_count and not t.done()
        t.cancel()

    asyncio.run(run())
