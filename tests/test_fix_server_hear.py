"""Hands free: sentences that arrive while the one before is being judged,
short answers to a question, and Live ending during a delegated task."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.live.addressee import Verdict, rule
from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.server.session import Session
from freefall.types import Frame

from test_live import jpeg


class SlowJudge:
    """Decides on every sentence once `go` is set."""

    def __init__(self):
        self.go = asyncio.Event()

    async def judge(self, text, **kw):
        await self.go.wait()
        return rule(text) or Verdict(True, "model")


class Backend:
    name = "local"
    max_fps = 1.0

    def __init__(self):
        self.send_tool_result = AsyncMock()
        self.send_text = AsyncMock()
        self.close = AsyncMock()


def session():
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="local"))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    s.addressee = SlowJudge()
    s.live = LiveAgent(s, Backend(), None, None)
    s.planned = []

    async def plan(b, t, ask=False, request=None):
        s.planned.append(t.title)
        await asyncio.sleep(30)

    s.plan = plan
    return s


async def said(s, text):
    """The microphone heard `text`, as the live agent hands it over."""
    await s.live._on_event(LiveEvent("tool_call", call_id="h", name="hear", args={"text": text}))
    await asyncio.sleep(0.01)


@pytest.mark.parametrize("stop", ["Stop.", "Freefall, stop"])
def test_stop_drops_the_request_still_being_judged(stop):
    async def run():
        s = session()
        await said(s, "open the invoice from March")
        await said(s, stop)
        s.addressee.go.set()
        await asyncio.sleep(0.02)
        assert s.planned == [] and s.job is None
        await said(s, "find the letter from Ana")  # the next request runs as usual
        assert s.planned == ["find the letter from Ana"]
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("permissions", ["full_access", "default"])
def test_a_request_heard_twice_while_judging_starts_once(permissions):
    async def run():
        s = session()
        s.permissions = permissions
        await said(s, "open the invoice from March")
        await said(s, "Open the invoice from March.")
        s.addressee.go.set()
        await asyncio.sleep(0.02)
        assert s.planned == ["open the invoice from March"]
        assert len(s.tasks.list()) == 1 and not s.job.done()
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["Yeah.", "okay", "right", "yes"])
def test_a_short_yes_answers_the_question_freefall_asked(answer):
    async def run():
        s = session()
        s.addressee.go.set()
        await said(s, answer)
        assert s.planned == ([] if answer != "yes" else ["yes"])  # nothing was asked: a filler stays one
        if s.job:
            await s.stop(False)
        s.planned.clear()
        s.said = [(s.clock.now(), "Do you want the March one?")]
        s.last_heard_request = None
        await said(s, answer)
        assert s.planned == [answer]
        await s.stop(False)
        s.said = [(s.clock.now(), "Do you want the March one?")]
        await said(s, "uh, um")
        assert s.planned == [answer]
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("disconnected", [False, True])
def test_live_ending_during_a_delegated_task_stops_the_task(disconnected):
    async def run():
        s = session()
        r = await s.live.tool_task("delegate", "open the invoice from March")
        await asyncio.sleep(0.01)
        assert s.planned and not s.job.done()
        await s.live_stop(disconnected=disconnected)
        assert s.job.done() and s.current is None
        assert s.describe(s.tasks.get(r["task_id"]))["state"] == "stopped"
        told = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "task.updated"]
        assert told[-1]["state"] == "stopped"
        s.idle()

    asyncio.run(run())


def test_live_ending_leaves_a_task_it_did_not_start():
    async def run():
        s = session()
        await s.start("open the invoice from March")
        await asyncio.sleep(0.01)
        await s.live_stop()
        assert not s.job.done() and s.current is not None
        await s.close()

    asyncio.run(run())


def test_closing_a_session_with_a_delegated_task_sends_nothing():
    async def run():
        s = session()
        await s.live.tool_task("delegate", "open the invoice from March")
        await asyncio.sleep(0.01)
        s.emit = AsyncMock()
        s.ws = SimpleNamespace(send=AsyncMock())
        await s.live_stop(notify=False)
        assert s.job.done()
        s.emit.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("line, filler", [
    ("Yes?", "Okay."), ("Done. Anything else?", "Right."), ("Is there anything else?", "yeah"),
    ("Can I help with something else?", "Okay."), ("Which invoice do you mean?", "Right."),
])
def test_a_filler_after_an_open_question_is_still_a_filler(line, filler):
    async def run():
        s = session()
        s.addressee.go.set()
        s.said = [(s.clock.now(), line)]
        await said(s, filler)
        assert s.planned == []
        await said(s, "open the invoice from March")  # the real request is not turned away as busy
        assert s.planned == ["open the invoice from March"]
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("line", ["I found two. Do you want the March one?", "Should I send it now?"])
def test_a_filler_after_a_yes_or_no_question_is_the_answer(line):
    async def run():
        s = session()
        s.addressee.go.set()
        s.said = [(s.clock.now(), line)]
        await said(s, "Okay.")
        assert s.planned == ["Okay."]
        await s.close()

    asyncio.run(run())
