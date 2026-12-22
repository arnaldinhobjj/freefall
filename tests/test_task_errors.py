"""correct-03 on the bench: the model refused a turn half way, the user was
told nothing, and the correction that followed knew nothing of the task."""
import asyncio

import pytest
from test_task_flow import ended, live, task

from freefall import steer
from freefall.providers.base import ModelRefused, ProviderError

ASK = "create five 30 minute meetings tomorrow at 2 pm and name them 1 2 3 4 5"
FIX = "Oh, wait, they should happen back to back. Can you move them around?"


def refuse(planner, at, *, after="", exc=None):
    """The calls numbered in `at` (from 0) write `after`, then fail."""
    real, seen = planner.stream, []

    async def stream(messages, *, images=(), **kw):
        n = len(seen)
        seen.append((messages, images))
        if n in at:
            if after:
                yield after
                await asyncio.sleep(0.05)
            raise exc or ModelRefused("Claude refused this request.")
        async for chunk in real(messages, images=images, **kw):
            yield chunk

    planner.stream = stream
    return seen


def test_a_refused_turn_is_asked_once_more_unchanged():
    brain, provider, _, _ = live("click 5 5\n", 'done "x"\n', max_turns=9)
    seen = refuse(provider, {1})
    result = asyncio.run(brain.run(ASK))
    assert result.status == "done" and result.turns == 2 and len(seen) == 3
    assert seen[1] == seen[2]  # word for word


def test_a_second_refusal_ends_the_task():
    brain, provider, _, _ = live("click 5 5\n", max_turns=9)
    seen = refuse(provider, {1, 2})
    result = asyncio.run(brain.run(ASK))
    assert result.status == "error" and "refused" in result.summary and len(seen) == 3


@pytest.mark.parametrize("line", ["click 7 7\n", 'say "Working on it."\n'])
def test_no_second_try_once_a_line_of_that_turn_ran(line):
    brain, provider, _, _ = live('done "x"\n', max_turns=9)
    seen = refuse(provider, {0}, after=line)
    result = asyncio.run(brain.run(ASK))
    assert result.status == "error" and len(seen) == 1


def test_other_errors_are_not_tried_again():
    brain, provider, _, _ = live('done "x"\n', max_turns=9)
    seen = refuse(provider, {0}, exc=ProviderError("HTTP 500 secret-body"))
    result = asyncio.run(brain.run(ASK))
    assert result.status == "error" and len(seen) == 1 and result.summary and "secret-body" not in result.summary


async def failed(s, planner, *, exc=None, turns=(1, 2)):
    """Run ASK: one click, then the model refuses for good. The lines shown."""
    shown, real = [], s.emit

    async def emit(type_, **data):
        if type_ == "error":
            shown.append(data["message"])
        await real(type_, **data)

    s.emit = emit
    seen = refuse(planner, set(turns), exc=exc)
    await s.start(ASK, ask=True)
    await ended(s)
    return shown, seen


@pytest.mark.parametrize("exc", [None, RuntimeError("private detail")])
def test_the_user_is_told_that_it_stopped_and_why(monkeypatch, exc):
    async def run():
        async with task(monkeypatch, ["click 5 5\n"]) as (ws, s, app, planner):
            shown, _ = await failed(s, planner, exc=exc)
            [line] = shown
            assert line.startswith("Not finished: create five") and "private detail" not in line
            assert ("refused" in line) is (exc is None)

    asyncio.run(run())


def test_a_correction_after_an_error_carries_the_task_on(monkeypatch):
    async def run():
        async with task(monkeypatch, ["click 5 5\n", 'done "moved"\n']) as (ws, s, app, planner):
            _, seen = await failed(s, planner)
            assert not s.early_start_allowed()  # the whole sentence decides whether it is a correction
            await s.start(FIX, ask=True)
            await ended(s)
            asked = seen[3][0][1].content
            assert ASK in asked and FIX in asked and "click 5 5 (ok)" in asked
            assert s.left_undone is None

    asyncio.run(run())


@pytest.mark.parametrize("text", ["open Safari", "never mind", "no", "no, don't send it", "oh, forget it", "stop"])
def test_other_words_do_not_bring_it_back(monkeypatch, text):
    async def run():
        async with task(monkeypatch, ["click 5 5\n", 'done "x"\n']) as (ws, s, app, planner):
            _, seen = await failed(s, planner)
            assert s.carry_on(text) is None
            assert s.left_undone is None and s.carry_on(FIX) is None  # gone for good

    asyncio.run(run())


@pytest.mark.parametrize("how", ["stop after", "withdrawn", "card refused", "too late"])
def test_a_stopped_task_or_a_held_send_stays_down(monkeypatch, how):
    async def run():
        async with task(monkeypatch, ["click 5 5\n", 'done "x"\n']) as (ws, s, app, planner):
            if how in ("withdrawn", "card refused"):
                real = s.fresh

                async def fresh():
                    if how == "withdrawn":
                        s.withdrawn = "c_held"
                    else:
                        s.job_brain.gate.refused = True
                    await real()

                s.fresh = fresh
            await failed(s, planner)
            if how == "stop after":
                assert s.left_undone is not None
                await s.stop()
            if how == "too late":
                s.left_undone["t"] -= 1000
            assert s.carry_on(FIX) is None

    asyncio.run(run())


def test_a_task_stopped_while_it_runs_is_not_kept(monkeypatch):
    async def run():
        async with task(monkeypatch, ["click 5 5\n"]) as (ws, s, app, planner):
            planner.delay_s = 5
            await s.start(ASK, ask=True)
            await asyncio.sleep(0.05)
            await s.stop()
            assert s.left_undone is None and s.carry_on(FIX) is None

    asyncio.run(run())


@pytest.mark.parametrize("text, yes", [
    (FIX, True), ("no, the second one", True), ("actually make it 3 pm", True), ("try again", True), ("continue", True),
    ("open Safari", False), ("what time is it?", False), ("never mind", False), ("oh forget about them", False)])
def test_which_words_continue_a_task(text, yes):
    assert steer.continues(text) is yes


def test_lines_that_were_written_but_held_do_not_block_the_second_try():
    """The next turn overlaps the done check, which holds its lines back."""
    from freefall.decide.fake import FakeDecider

    brain, provider, backend, _ = live("click 5 5\n", 'click 9 9\ndone "x"\n', max_turns=9, early_done_threshold=0.8)
    brain.decider = FakeDecider({"risk": 0, "step_done": 0.6})
    judge = brain._early_done

    async def slow():
        await asyncio.sleep(0.2)
        return await judge()

    brain._early_done = slow
    seen = refuse(provider, {1}, after="click 7 7\n")
    result = asyncio.run(brain.run(ASK))
    assert result.status == "done" and len(seen) >= 3
    assert not any(t.command == "click 7 7" for t in result.timings if t.dispatched_t is not None)
