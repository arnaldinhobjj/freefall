"""The user's words must reach a running task whenever they come."""
import asyncio

import pytest

from freefall.decide.fake import FakeDecider

from test_brain import make

LIVE = {"dry_run": False, "app_response_timeout_s": 0.01, "early_done_threshold": None}


class SteersWhileJudging(FakeDecider):
    """The user speaks while step_done is being answered."""

    def __init__(self):
        super().__init__({"risk": 0, "step_done": 0.95}, delay_s=0.02)
        self.brain, self.said = None, False

    async def decide(self, questions, **kw):
        if questions[0].name == "step_done" and not self.said:
            self.said = True
            self.brain.steer("also cc Maria")
        return await super().decide(questions, **kw)


@pytest.mark.parametrize("early", [None, 0.8])
def test_words_said_while_the_result_is_checked_are_not_lost(early):
    decider = SteersWhileJudging()
    first = 'click 10 10\ndone "sent"\n' if early is None else "click 10 10\n"
    brain, provider, _, _ = make([first, 'click 20 20\ndone "x"\n'], decider=decider,
                                 **{**LIVE, "early_done_threshold": early, "max_turns": 5})
    decider.brain = brain
    result = asyncio.run(brain.run("write to Paulo"))
    assert result.status == "done"
    assert any("click 20 20 (ok" in c for c in brain.confirmed)  # it went on with the user's words
    assert "also cc Maria" in str(provider.calls[-1]["messages"][-1].content)


def test_a_say_line_before_a_cut_plan_is_not_a_question():
    script = 'say "Clicking the first one"\n' + "click 10 10\n" * 2
    brain, provider, _, _ = make([script, 'done "x"\n'], delay=0.02, **LIVE)

    async def run():
        job = asyncio.create_task(brain.run("open the invoice"))
        while not brain.said:
            await asyncio.sleep(0.002)
        brain.steer("no, the second one")
        return await job

    result = asyncio.run(run())
    assert result.status == "done" and len(provider.calls) == 2


def test_a_say_line_with_a_malformed_action_is_not_a_question():
    brain, provider, _, _ = make(['say "Clicking search"\nclick 10\n', 'done "x"\n'], **LIVE)
    result = asyncio.run(brain.run("search"))
    assert result.status == "done" and len(provider.calls) == 2
    assert "rejected" in str(provider.calls[1]["messages"][-1].content)


def test_a_follow_up_during_coaching_is_answered_at_once():
    brain, provider, _, _ = make(['say "Press File"\npoint 10 10 "File"\n', 'say "At the top"\ndone "x"\n'],
                                 **{**LIVE, "guide": True, "coach": True, "coach_wait_s": 3.0})

    async def run():
        job = asyncio.create_task(brain.run("how do I export"))
        while not brain.said:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.1)  # now it waits for the user to do the step
        brain.steer("where is that?")
        return await asyncio.wait_for(job, 1.5)

    result = asyncio.run(run())
    assert result.status == "done" and len(provider.calls) == 2
    prompt = str(provider.calls[1]["messages"][-1].content)
    assert "where is that?" in prompt and "the user did something" not in prompt
