"""Push to talk: start planning on a partial transcript (start_on_partial)."""
import asyncio
import json

from freefall.config import Config
from freefall.server.session import Session

READY = json.dumps({"addressed_to_agent": 0.9, "intent_complete": 0.9})


def session(monkeypatch, *, answers=READY, permissions="full_access", mode="background", decider="fake", **cfg):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", answers)
    c = Config(provider="fake", decider=decider, stt="fake:find the invoice from March in Mail",
               partial_every_s=0.3, **cfg)
    s = Session(c)
    s.permissions, s.mode = permissions, mode
    started = []

    async def start(text, **kw):
        started.append((text, kw))

    s.start = start
    return s, started


async def talk(s, seconds=3.0):
    s.talking = True
    s.audio.extend(bytes(int(24000 * 2 * seconds)))
    watch = asyncio.create_task(s.watch_partial())
    await asyncio.wait_for(watch, 3)


def test_starts_on_a_complete_partial(monkeypatch):
    s, started = session(monkeypatch)
    assert s.early_start_allowed()
    asyncio.run(talk(s))
    assert started == [("find the invoice from March in Mail", {"ask": True, "partial": True})]


def test_waits_while_the_request_is_incomplete(monkeypatch):
    s, started = session(monkeypatch, answers=json.dumps({"addressed_to_agent": 0.9, "intent_complete": 0.3}))

    async def run():
        s.talking = True
        s.audio.extend(bytes(24000 * 2 * 3))
        watch = asyncio.create_task(s.watch_partial())
        await asyncio.sleep(0.8)
        s.talking = False
        await asyncio.wait_for(watch, 2)

    asyncio.run(run())
    assert started == []


def test_not_with_a_read_back(monkeypatch):
    s, _ = session(monkeypatch, permissions="default")
    assert not s.early_start_allowed()


def test_not_when_turned_off_or_local(monkeypatch):
    s, _ = session(monkeypatch, start_on_partial=False)
    assert not s.early_start_allowed()
    s, _ = session(monkeypatch, decider="local")
    assert not s.early_start_allowed()


def test_final_transcript_goes_to_the_running_task(monkeypatch):
    s, started = session(monkeypatch)
    got = []

    class B:
        def add_utterance(self, text):
            got.append(text)

    async def run():
        s.early_brain = B()
        s.job = asyncio.create_task(asyncio.sleep(1))
        await s.listen(bytes(24000 * 2 * 3))
        s.job.cancel()

    asyncio.run(run())
    assert got == ["find the invoice from March in Mail"] and started == []
