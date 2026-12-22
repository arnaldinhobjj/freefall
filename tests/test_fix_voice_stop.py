"""Local Live: Stop also drops what was said before it and not yet run."""
import asyncio

import pytest

from freefall.audio.vad import EnergyVAD
from freefall.live import LiveAgent, Resolver
from freefall.live.local import LocalLiveBackend

from test_live import silence, tone
from test_live_local import hands_free_session


class SlowSTT:
    name = "slow"

    def __init__(self):
        self.go = asyncio.Event()
        self.calls = 0

    async def transcribe(self, pcm, rate):
        self.calls += 1
        await self.go.wait()
        return f"open Mail {self.calls}"


async def spin(n=30):
    for _ in range(n):
        await asyncio.sleep(0.005)


@pytest.mark.parametrize("quiet", [0.2, 1.0])  # still in the closing pause, or already being transcribed
def test_stop_drops_sentences_said_before_it(quiet):
    async def run():
        s = hands_free_session("yes")
        stt = SlowSTT()
        backend = LocalLiveBackend(stt)
        agent = LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)
        await agent.start()
        s.live = agent
        try:
            agent.feed_audio(tone(0.6))
            agent.feed_audio(silence(quiet))
            await spin()
            assert stt.calls == (quiet == 1.0)
            await s.stop()  # the Stop button, Esc twice
            stt.go.set()
            agent.feed_audio(silence(1.0))
            await spin()
            s.start.assert_not_awaited()
            # What is said after the stop still counts.
            agent.feed_audio(tone(0.6))
            agent.feed_audio(silence(1.0))
            await spin()
            s.start.assert_awaited_once()
        finally:
            await agent.close()

    asyncio.run(run())


def test_a_new_request_keeps_the_sentences_queued_behind_it():
    """`hear` stops the old task itself: that is not the user saying stop."""
    async def run():
        s = hands_free_session("yes")
        stt = SlowSTT()
        stt.go.set()
        backend = LocalLiveBackend(stt)
        agent = LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)
        s.live = agent
        backend.utterances.put_nowait(tone(0.5))

        async def tool():
            agent.cancel_tools()

        t = asyncio.create_task(tool())
        agent.tasks.add(t)
        await t
        assert backend.utterances.qsize() == 1

    asyncio.run(run())


def test_flush_closes_the_utterance_completely():
    v = EnergyVAD(rate=24000)
    v.feed(tone(0.2))
    v.feed(tone(0.2))
    assert [e.kind for e in v.flush()] == ["end"]
    assert v.last_voiced_s == pytest.approx(0.4)
    assert v.feed(tone(0.02)) == []  # a click after it does not open a new one
