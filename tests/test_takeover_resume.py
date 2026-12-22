"""Drive mode: the user moves the mouse during a task. Skydive pauses and
resumes when you stop; Freefall used to end the task."""
import asyncio
import json
from unittest.mock import AsyncMock

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import Session

from test_brain import make


class PlannerBrain:
    def __init__(self):
        self.reasons = []
        self.user_idle = None

    def interrupt(self, reason="user input"):
        self.reasons.append(reason)


def running(**cfg):
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", **cfg))
    s.emit = AsyncMock()
    s.stop = AsyncMock()
    s.job = asyncio.get_running_loop().create_task(asyncio.sleep(10))
    s.job_brain = PlannerBrain()
    s.current = s.tasks.add("fill in the form", activate=True).id
    return s


def nack(scope, ids=()):
    return json.dumps({"type": "computer.input.nack", "data": {"scope": scope, "cmd_ids": list(ids), "released": []}})


def test_a_mouse_move_pauses_the_task_and_the_refused_command_is_answered():
    async def run():
        s = running()
        waiting = asyncio.create_task(s.request("c7", "computer.commands", 5, cmds=[]))
        await asyncio.sleep(0)
        await s.receive(nack("user-input", ["c7"]))
        s.stop.assert_not_awaited()
        assert s.job_brain.reasons == ["user input"]
        assert (await waiting) == {"ok": False, "error": "interrupted: the user took over"}
        assert s.status == "Paused"
        said = [c.kwargs["text"] for c in s.emit.await_args_list if c.args[0] == "say"]
        assert said == ["Paused while you use the mouse. I'll carry on when you're done."]
        assert "stop" not in said[0].lower()  # hands free it must never hear itself say stop
        # Idle time counts from the last refused command; a second one says nothing more.
        assert s.job_brain.user_idle() < 0.5
        await s.receive(nack("user-input"))
        assert len([c for c in s.emit.await_args_list if c.args[0] == "say"]) == 1
        assert s.job_brain.reasons == ["user input"] * 2
        s.job.cancel()

    asyncio.run(run())


def test_escape_permission_the_setting_and_a_long_takeover_still_end_the_task():
    async def run():
        for scope in ("escape", "permission"):
            s = running()
            await s.receive(nack(scope))
            s.stop.assert_awaited_once()
            assert s.job_brain.reasons == []
            s.job.cancel()
        s = running(resume_after_takeover=False)
        await s.receive(nack("user-input"))
        s.stop.assert_awaited_once()
        s.job.cancel()
        # The user kept the mouse for two minutes: the task ends.
        s = running()
        await s.receive(nack("user-input"))
        since, last = s.takeover
        s.takeover = (since - s.TAKEOVER_MAX_S - 1, last)
        await s.receive(nack("user-input"))
        s.stop.assert_awaited_once()
        s.job.cancel()
        # In the pause before a send or a delete, taking over cancels for good.
        s = running()
        s.review_cancel = asyncio.Event()
        await s.receive(nack("user-input"))
        s.stop.assert_awaited_once()
        s.job.cancel()
        # No planned task running (an instant command): as before.
        s = running()
        s.job_brain = None
        await s.receive(nack("user-input"))
        s.stop.assert_awaited_once()
        s.job.cancel()

    asyncio.run(run())


def test_the_brain_waits_for_the_user_and_then_finishes_the_task():
    scripts = ["click 10 10\nclick 20 20\n", 'click 30 30\ndone "x"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.9}), delay=0.02,
                                       dry_run=False, app_response_timeout_s=0.01, early_done_threshold=None)
    idle = {"t": 0.0}
    brain.user_idle = lambda: idle["t"]

    async def run():
        job = asyncio.create_task(brain.run("fill in the form"))
        while not backend.posted:
            await asyncio.sleep(0.005)
        brain.interrupt("user input")
        await asyncio.sleep(0.3)
        calls_while_busy = len(provider.calls)
        assert not job.done()  # still waiting: the user is moving the mouse
        idle["t"] = 2.0  # quiet for 2 s
        result = await job
        return result, calls_while_busy

    result, calls_while_busy = asyncio.run(run())
    assert result.status == "done" and calls_while_busy == 1 and len(provider.calls) == 2
    assert any("re-check the screen" in str(m.content) for m in provider.calls[1]["messages"])
