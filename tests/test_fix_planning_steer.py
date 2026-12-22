"""The user's words, and lines that announce a click, are not mistaken for a question."""
import asyncio

from test_brain import make

LIVE = {"dry_run": False, "app_response_timeout_s": 0.01, "early_done_threshold": None}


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


def test_the_same_words_again_with_nothing_run_end_the_turn():
    brain, provider, _, _ = make(['say "Pressing Enter"\nclick 10\n'], **{**LIVE, "max_turns": 6})
    result = asyncio.run(brain.run("search"))
    assert result.status == "asked" and len(provider.calls) == 2
    # Other words, or a step that ran in between, are not a repeat.
    brain, provider, _, _ = make(['say "One"\nclick 10\n', 'say "Two"\nclick 10\n', 'say "Two"\nclick 10 10\n',
                                  'say "Two"\nclick 10\n', 'done "x"\n'], **{**LIVE, "max_turns": 6})
    result = asyncio.run(brain.run("search"))
    assert result.status == "done" and len(provider.calls) == 5
