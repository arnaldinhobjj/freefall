"""Steering a running task (steer.py): Skydive lets you interrupt any action
by talking and say what to change. The running task keeps its context."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall import steer
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import Session
from freefall.types import Frame

from test_brain import make
from test_live import jpeg


@pytest.mark.parametrize("said", [
    "the blue one", "send it to Paulo", "change the date to Friday", "add Maria too", "use the blue one",
    "don't send it to Maria", "no, the second one", "No. The other tab.", "actually use Safari", "also cc Maria", "and make it bold",
    "wait, not that file", "use the work account instead", "I meant the March invoice", "the last one",
    "send it to Paulo instead", "— not that one", "make it shorter", "go back", "wrong window",
])
def test_a_change_to_the_running_task_is_a_steer(said):
    assert steer.is_steer(said)


@pytest.mark.parametrize("said", [
    "open Notes", "search the web for weather in Lisbon", "quit Calculator", "what is on my calendar today",
    "use Safari to find flights to Lisbon", "use the calculator to add 5 and 7", "do not disturb on",
    "the next meeting, when is it", "more info about this app", "pick a restaurant for tonight",
    "don't let my screen sleep",
    "scroll down", "", "close the window", "notify me when the build ends",
])
def test_a_new_request_is_not_a_steer(said):
    assert not steer.is_steer(said)


def test_the_brain_replans_with_the_users_words_and_keeps_the_task():
    scripts = ["click 10 10\nclick 20 20\nclick 30 30\n", 'click 40 40\ndone "x"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.9}), delay=0.02,
                                       dry_run=False, app_response_timeout_s=0.01, early_done_threshold=None)

    async def run():
        job = asyncio.create_task(brain.run("open the invoice from March"))
        while not backend.posted:  # the first click went out
            await asyncio.sleep(0.005)
        brain.steer("no, the second one")
        return await job

    result = asyncio.run(run())
    assert result.status == "done"
    assert "open the invoice from March" in brain.task and "no, the second one" in brain.task
    second = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "no, the second one" in second and "do not redo" in second
    assert not any("click 30 30" in c and "(ok)" in c for c in brain.confirmed)  # the rest of that turn was dropped


class RunningBrain:
    def __init__(self):
        self.steered = []

    def steer(self, text, question=False):
        self.steered.append(text)


def busy_session():
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="local"))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    s.start = AsyncMock(return_value={"task_id": 8, "state": "running"})
    s.stop = AsyncMock()
    from freefall.live.addressee import Addressee

    s.addressee = Addressee(None)
    s.job = asyncio.get_running_loop().create_task(asyncio.sleep(10))
    s.job_brain = RunningBrain()
    s.current = s.tasks.add("open the invoice from March", activate=True).id
    return s


def test_hands_free_a_correction_steers_and_a_new_request_replaces():
    async def run():
        s = busy_session()
        r = await s.hear("Freefall, no, the second one")
        assert r == {"ok": True, "heard": "steer"}
        assert s.job_brain.steered == ["no, the second one"]
        s.stop.assert_not_awaited()
        s.start.assert_not_awaited()
        assert any("you added" in n for n in s.tasks.notes(s.current))
        # A new request still replaces the running task, as before.
        r = await s.hear("Freefall, open Notes")
        assert r["heard"] == "request" and s.job_brain.steered == ["no, the second one"]
        s.stop.assert_awaited_once_with(False)
        s.job.cancel()

    asyncio.run(run())


def test_typed_while_it_works_is_a_follow_up_and_typed_stop_stops():
    async def run():
        s = busy_session()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "open the one from Paulo"}}))
        assert s.job_brain.steered == ["open the one from Paulo"]  # typed during a task: about that task
        s.start.assert_not_awaited()
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "stop"}}))
        s.stop.assert_awaited_once_with()
        assert s.job_brain.steered == ["open the one from Paulo"]
        s.job.cancel()

    asyncio.run(run())


def test_nothing_running_means_nothing_to_steer():
    async def run():
        s = busy_session()
        s.job.cancel()
        await asyncio.gather(s.job, return_exceptions=True)
        assert not await s.steer_job("no, the second one")
        assert s.job_brain.steered == []

    asyncio.run(run())
