"""Local Live: Stop also drops what was said before it and not yet run."""
import asyncio
import json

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


async def nack(s, scope):
    await s.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": scope, "cmd_ids": [], "released": []}}))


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
            await nack(s, "escape")  # the Stop button, Esc twice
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


@pytest.mark.parametrize("quiet", [0.0, 1.0])
@pytest.mark.parametrize("why", ["user-input", "permission", "consent"])
def test_other_stops_keep_what_the_user_is_saying(quiet, why):
    """Moving the mouse while saying "open Mail" ends the running task; the
    sentence still counts."""
    async def run():
        s = hands_free_session("yes")
        stt = SlowSTT()
        agent = LiveAgent(s, LocalLiveBackend(stt), Resolver(None, None, s.ring.newest), None)
        await agent.start()
        s.live = agent
        s.job = asyncio.create_task(asyncio.sleep(10))
        try:
            agent.feed_audio(tone(0.6))
            if quiet:
                agent.feed_audio(silence(quiet))
            await spin()
            if why == "consent":
                s.mode = "drive"
                await s.receive(json.dumps({"type": "client.state", "data": {"drive_consent": False}}))
            else:
                await nack(s, why)
            assert s.job.cancelled()
            stt.go.set()
            agent.feed_audio(silence(1.0))
            await spin()
            s.start.assert_awaited_once()
        finally:
            await agent.close()

    asyncio.run(run())


def test_a_typed_stop_drops_speech_too():
    async def run():
        s = hands_free_session("yes")
        backend = LocalLiveBackend(SlowSTT())
        s.live = LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)
        backend.utterances.put_nowait((tone(0.5), None))
        s.job = asyncio.create_task(asyncio.sleep(10))
        assert await s.steer_job("stop", always=True)
        assert backend.utterances.empty()

    asyncio.run(run())


def test_flush_closes_the_utterance_completely():
    v = EnergyVAD(rate=24000)
    v.feed(tone(0.2))
    v.feed(tone(0.2))
    assert [e.kind for e in v.flush()] == ["end"]
    assert v.last_voiced_s == pytest.approx(0.4)
    assert v.feed(tone(0.02)) == []  # a click after it does not open a new one
