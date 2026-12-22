"""Regression tests: state left over between requests, and races between a
running turn and a new message, in the brain's session."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.server.session import HEADER, Session
from freefall.types import Frame

from test_live import jpeg


def session(**cfg):
    s = Session(Config(provider="fake:scripted", decider="local", stt="fake:search", stt_stream="", grounder="",
                       live_provider="local", **cfg))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    return s


def event(kind, **data):
    return json.dumps({"type": kind, "data": data})


class OldPlanner:
    """The planner of an earlier task, which has ended."""

    def __init__(self):
        self.heard = []

    def steer(self, text):
        self.heard.append(text)

    def interrupt(self, reason=""):
        self.heard.append(reason)


async def forever(*args, **kwargs):
    await asyncio.sleep(30)


async def start_instant(s):
    s.run_instant = forever
    await s.start("scroll down")


async def start_restyle(s):
    s.run_restyle = forever
    await s.start("make your notes bigger")


async def start_mcp_act(s):
    s.local = False  # a connected app, not the capture on this machine
    s.fresh = forever
    s.acting = asyncio.create_task(s.call("act", lines=["wait 1"]))
    await asyncio.sleep(0)


@pytest.mark.parametrize("begin", [start_instant, start_restyle, start_mcp_act])
def test_an_earlier_tasks_planner_does_not_take_over_a_later_command(begin):
    async def run():
        s = session()
        s.job_brain = old = OldPlanner()
        await begin(s)
        # What is typed now must not vanish into the planner that has ended.
        with pytest.raises(ValueError, match="busy"):
            await s.receive(event("input.text.append", text="open the invoice from Paulo"))
        assert old.heard == [] and not s.job.done()
        # The user takes the mouse: no planner can pause, so the turn ends.
        await s.receive(event("computer.input.nack", scope="user-input", cmd_ids=[], released=[]))
        assert old.heard == [] and s.job.done()
        if hasattr(s, "acting"):
            await asyncio.gather(s.acting, return_exceptions=True)

    asyncio.run(run())


def test_typed_stop_ends_an_instant_command():
    async def run():
        s = session()
        await start_instant(s)
        await s.receive(event("input.text.append", text="stop"))
        assert s.job.done() and s.current is None

    asyncio.run(run())


def pcm(byte, seq=1):
    return HEADER.pack(2, 0.5, seq) + byte * 4800


def test_speech_refused_while_the_last_is_transcribed_is_not_kept_for_the_next():
    async def run():
        s = session()
        s.mode = "background"  # no early start on partials
        clips, gate = [], asyncio.Event()

        async def listen(clip, stream=None):
            clips.append(clip)
            await gate.wait()

        s.listen = listen
        await s.receive(pcm(b"a"))
        await s.receive(event("input.audio.end"))
        await asyncio.sleep(0)
        await s.receive(pcm(b"b"))
        with pytest.raises(ValueError, match="busy"):
            await s.receive(event("input.audio.end"))
        assert not s.talking
        gate.set()
        await s.transcription
        await s.receive(pcm(b"c"))
        await s.receive(event("input.audio.end"))
        await asyncio.sleep(0)
        assert clips == [b"a" * 4800, b"c" * 4800]

    asyncio.run(run())


def test_the_rest_of_a_sentence_that_names_freefall_runs_after_an_early_start():
    async def run():
        s = session()
        s.start = AsyncMock()
        s.early_brain, s.early_text = object(), "open Mail"  # start() dropped the name
        s.transcribe = AsyncMock(return_value="Freefall, open Mail and search for the invoice")
        await s.listen(b"")
        s.start.assert_awaited_once_with("and search for the invoice", ask=True)

    asyncio.run(run())


def test_an_early_start_whose_final_never_came_does_not_swallow_the_next_request():
    """Speech-to-text failed on the end of a sentence a task had started on;
    that task is over. The same request a minute later is a new request."""
    async def run():
        s = session()
        s.live = SimpleNamespace(backend=SimpleNamespace(name="local"), cancel_tools=lambda: None)
        s.addressee = SimpleNamespace(judge=AsyncMock(
            return_value=SimpleNamespace(addressed=True, why="named", ms=0.0)))
        s.plan = AsyncMock()
        await s.start("find the invoice in Mail", ask=True, partial=True)
        await s.job
        # Seconds later it may still be the end of that same sentence.
        assert s.finish_early("find the invoice in Mail") and s.early_brain is None
        await s.start("find the invoice in Mail", ask=True, partial=True)
        await s.job
        s.early_t -= 90
        s.start = AsyncMock(return_value={"task_id": 2})
        r = await s.hear("Freefall, find the invoice in Mail")
        assert r["heard"] == "request" and "early" not in r
        s.start.assert_awaited_once()

    asyncio.run(run())


def test_a_stop_that_is_cancelled_does_not_leave_the_session_busy():
    """Live turned off while "stop" was still ending a task."""
    async def run():
        s = session()
        release = asyncio.Event()

        async def slow_to_end():
            try:
                await asyncio.sleep(30)
            finally:
                await release.wait()

        s.current = task = s.tasks.add("open Mail", activate=True).id
        s.job = asyncio.create_task(slow_to_end())
        await asyncio.sleep(0)
        stopping = asyncio.create_task(s.stop())
        await asyncio.sleep(0.02)  # the task is ending
        stopping.cancel()
        await asyncio.gather(stopping, return_exceptions=True)
        release.set()
        await asyncio.gather(s.job, return_exceptions=True)
        s.idle()  # raises "busy" when the stop never finished
        assert s.current is None and s.describe(s.tasks.get(task))["state"] == "stopped"

    asyncio.run(run())


def test_a_live_action_and_a_task_never_act_at_the_same_time():
    async def run():
        s = session()
        s.live = SimpleNamespace(backend=SimpleNamespace(name="cloud"), cancel_tools=lambda: None)
        gate = asyncio.Event()

        class Brain:
            async def raw(self, lines):
                await gate.wait()
                return ["ok"]

        s.brain = lambda *a, **k: Brain()
        acting = asyncio.create_task(s.live_act(["click 10 10"]))
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match="busy"):
            await s.start("open the invoice from Paulo")
        gate.set()
        assert await acting == ["ok"]
        s.idle()  # free again

    asyncio.run(run())


def test_turning_live_on_during_a_task_does_not_drop_the_command_in_flight():
    """The app drops its queued commands on the label "Listening"."""
    async def run():
        s = session()
        s.status = "Working"
        s.job = asyncio.create_task(asyncio.sleep(30))
        await s.live_start("local")
        labels = [c.kwargs["label"] for c in s.emit.await_args_list if c.args[0] == "computer.label.updated"]
        assert s.live is not None and labels == []
        s.job.cancel()
        await s.close()

    asyncio.run(run())
