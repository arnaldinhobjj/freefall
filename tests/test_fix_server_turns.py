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
