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


def test_finished_partial_task_runs_only_what_was_added(monkeypatch):
    s, started = session(monkeypatch)

    async def run():
        s.early_brain, s.early_text = object(), "find the invoice"
        s.job = asyncio.create_task(asyncio.sleep(0))
        await s.job
        await s.listen(bytes(24000 * 2 * 3))

    asyncio.run(run())
    assert started == [("from March in Mail", {"ask": True})]


def test_words_after():
    from freefall.server.session import words_after

    assert words_after("open Mail", "Open Mail, and search for X") == "and search for X"
    assert words_after("open Mail", "open Mail.") == ""
    assert words_after("open Mail", "close Mail and more") == ""


def test_stop_ends_the_partial_watcher(monkeypatch):
    s, started = session(monkeypatch)

    async def run():
        s.talking = True
        s.audio.extend(bytes(24000 * 2 * 3))
        s.partial_watch = asyncio.create_task(s.watch_partial())
        await asyncio.sleep(0.05)
        await s.stop(notify=False)
        await asyncio.sleep(0.6)
        try:
            await s.close()
        except Exception:
            pass

    asyncio.run(run())
    assert started == [] and s.talking is False and s.partial_watch is None


def test_relocate_sees_a_change_behind_an_unchanged_frame():
    from freefall.capture.ring import FrameRing
    from freefall.live.resolve import Found, Resolver
    from freefall.types import Frame

    ring = FrameRing(4)
    ring.push(Frame(b"a", 10, 10, 0.0), seq=1)
    r = Resolver(None, None, ring.newest, changed_seq=lambda: ring.last_changed_seq)
    found = Found(1, 1, "OK", "ax", 1.0, 1.0, "AXButton")
    found.target, found.seq = "OK", 1
    moved = Frame(b"b", 10, 10, 0.1)
    moved.changed = True
    ring.push(moved, seq=2)
    still = Frame(b"b", 10, 10, 0.2)
    still.changed = False
    ring.push(still, seq=3)
    assert r.moved_since(found)
