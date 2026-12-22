"""Live agent: connection drops, act results, typed text that looks like a ref."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.live import LiveAgent, Resolver
from freefall.live.base import LiveEvent
from freefall.live.fake import FakeLiveBackend
from freefall.server.session import Session
from freefall.types import Frame

from test_live import jpeg, tone


def agent_with(backend=None):
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    backend = backend or FakeLiveBackend(script=[])
    return s, LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)


async def until(cond, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


class Flaky(FakeLiveBackend):
    """A socket that drops for a moment and then works again, as Gemini Live
    does every ten minutes when it rotates."""

    max_fps = 50.0

    def __init__(self):
        super().__init__(script=[])
        self.fail = {"audio": 2, "frame": 1}
        self.heard = []
        self.seen = 0

    async def send_audio(self, pcm, rate):
        if self.fail["audio"]:
            self.fail["audio"] -= 1
            raise RuntimeError("socket closed")
        self.heard.append(pcm)

    async def send_frame(self, frame, note=""):
        if self.fail["frame"]:
            self.fail["frame"] -= 1
            raise RuntimeError("socket closed")
        self.seen += 1
        return True


@pytest.mark.parametrize("video", ["continuous", "changes"])
def test_microphone_and_screen_survive_a_dropped_socket(video):
    async def run():
        b = Flaky()
        s, agent = agent_with(b)
        agent.video, agent.idle_gap_s = video, 0.02
        await agent.start()
        try:
            chunks = [tone(0.04), tone(0.04, amp=0.2), tone(0.04, amp=0.1)]
            for c in chunks:
                agent.feed_audio(c)
            await until(lambda: len(b.heard) == 3)
            assert b.heard == chunks  # nothing the user said is lost, order kept
            await until(lambda: b.fail["frame"] == 0)
            s.ring.push(Frame(jpeg(640, 400), 640, 400, s.clock.now(), changed=True))
            await until(lambda: b.seen)
        finally:
            await agent.close()

    asyncio.run(run())


def test_a_broken_event_stream_turns_live_off():
    class Broken(FakeLiveBackend):
        async def events(self):
            yield LiveEvent("turn_complete")
            raise ValueError("not JSON")

    async def run():
        s, agent = agent_with(Broken(script=[]))
        s.live = agent
        await agent.start()
        await until(lambda: s.live is None)
        state = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "live.state"]
        assert state and state[-1]["on"] is False

    asyncio.run(run())


@pytest.mark.parametrize("line, status, ok", [
    ('type "no error found"', 'type "no error found" (ok)', True),
    ('type "I am busy, access denied"', 'type "I am busy, access denied" (ok)', True),
    ("press enter", "press enter (refused: guide mode never acts)", False),
    ("press enter", "press enter (denied: sends)", False),
    ("press enter", "press enter (error: stale_target)", False),
    ("press enter", "busy: a delegated task is running", False),
])
def test_act_reads_the_outcome_not_the_typed_words(line, status, ok):
    async def run():
        s, agent = agent_with()
        s.live_act = AsyncMock(return_value=[status])
        return await agent.tool_act([line])

    assert asyncio.run(run())["ok"] is ok


def test_typed_text_that_looks_like_a_ref_is_typed_as_is():
    async def run():
        s, agent = agent_with()
        s.live_act = AsyncMock(side_effect=lambda lines: [f"{lines[0]} (ok)"])
        for line in ('type "ping @t1 and @t2"', "type \"see @'the button'\""):
            r = await agent.tool_act([line])
            assert r["ok"], r
            assert s.live_act.await_args.args[0] == [line]

    asyncio.run(run())


def test_a_new_sentence_does_not_run_into_the_last_one():
    async def run():
        s, agent = agent_with()
        await agent._on_event(LiveEvent("transcript_in", text="open Mail", final=True))
        await agent._on_event(LiveEvent("transcript_in", text="scroll"))
        await agent._on_event(LiveEvent("transcript_in", text=" down"))
        return [c.kwargs["text"] for c in s.emit.await_args_list]

    assert asyncio.run(run()) == ["open Mail", "scroll", "scroll down"]
