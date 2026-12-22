"""Requests about Freefall itself (Live off, its marks, its look, standing
instructions) beside a running task, and spoken answers to its questions."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall.live.addressee import Addressee
from freefall.server.session import Session

from test_live_local import SaysProvider, hands_free_session
from test_steer import busy_session


def says(s):
    return [c.kwargs["text"] for c in s.emit.await_args_list if c.args[0] == "say"]


def after(line, said, *, reply="no"):
    """What `said` counts as, heard right after Freefall's own `line`."""
    async def run():
        s = hands_free_session(reply)
        s.said = [(s.clock.now(), line)]
        s.live_stop = AsyncMock()
        return (await s.hear(said))["heard"], s

    return asyncio.run(run())


ASKED = "Use the saved address for this order?"
REMINDER = "Still listening after 60 minutes. Turn Live off if you're done."


# --------------------------------------------------------------- spoken answers
@pytest.mark.parametrize("said", ["Okay.", "Yeah.", "Yes", "Yes, use the saved address.", "no",
                                  "Yes, please use the saved address for this order."])
def test_an_answer_to_freefalls_question_is_neither_filler_nor_echo(said):
    assert after(ASKED, said)[0] == "request"


@pytest.mark.parametrize("line,said,heard", [
    (ASKED, "use the saved address for this order", "echo"),
    ("Okay, which one do you want?", "okay which one do you want", "echo"),
    ("Yes?", "yes", "echo"),
    (ASKED, "thank you", "not for Freefall"),
    ("Done.", "okay", "not for Freefall"),  # no question open
])
def test_echo_and_filler_are_still_dropped(line, said, heard):
    assert after(line, said)[0] == heard


def test_the_same_answer_to_two_questions_counts_twice():
    async def run():
        s = hands_free_session("no")
        for q in (ASKED, "Use the saved card?"):
            s.said = [(s.clock.now(), q)]
            assert (await s.hear("yes"))["heard"] == "request"
        assert s.start.await_count == 2

    asyncio.run(run())


def test_a_sentence_that_begins_with_the_name_is_never_an_echo():
    line = "Paused while you use the mouse. I'll carry on when you're done."
    assert after(line, "Freefall, carry on")[0] == "request"
    assert after(line, "carry on when you're done")[0] == "echo"


# --------------------------------------------------------------------- Live off
@pytest.mark.parametrize("said", ["Freefall, turn Live off", "turn Live off", "Turn off live, please.",
                                  "switch hands-free off", "Freefall, stop listening."])
def test_live_can_be_turned_off_by_voice(said):
    _, s = after(REMINDER, said)
    s.live_stop.assert_awaited_once()
    s.start.assert_not_awaited()


@pytest.mark.parametrize("said", [REMINDER, "turn Live off if you're done", "turn the live stream off",
                                  "stop listening to that man", "turn off the lights"])
def test_nothing_else_turns_live_off(said):
    _, s = after(REMINDER, said)
    s.live_stop.assert_not_awaited()


def test_stop_listening_still_ends_the_running_task():
    async def run():
        s = busy_session()
        s.live_stop = AsyncMock()
        assert (await s.hear("stop listening"))["heard"] == "stop"
        s.stop.assert_awaited_once()
        s.live_stop.assert_not_awaited()  # not named: only the task ends
        assert (await s.hear("Freefall, stop listening"))["heard"] == "stop"
        assert s.stop.await_count == 2
        s.live_stop.assert_awaited_once()
        s.job.cancel()

    asyncio.run(run())


# ----------------------------------------------------------- beside a running task
def test_own_requests_do_not_end_or_reach_the_running_task(tmp_path):
    async def run():
        s = busy_session()
        s.cfg.data_dir = str(tmp_path)
        assert (await s.hear("Freefall, clear your notes"))["heard"] == "own"
        s.emit.assert_any_await("ink.draw", shape="clear", params={})
        assert (await s.hear("Freefall, make your notes bigger"))["heard"] == "own"
        assert s.overlay_style.size == "large" and s.job_brain.steered == []
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "clear your notes"}}))
        assert s.job_brain.steered == []
        # An instruction is kept, and holds for the task at hand too.
        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "remember that I prefer Safari"}}))
        assert s.instructions == ["I prefer Safari"] and s.job_brain.steered == ["remember that I prefer Safari"]
        s.stop.assert_not_awaited()
        s.start.assert_not_awaited()
        s.job.cancel()

    asyncio.run(run())


def test_freefalls_own_lines_never_say_stop():
    async def run():
        s = busy_session()
        s.live, s.live_stop = object(), AsyncMock()
        for text in ("turn Live off", "clear your notes", "make your notes bigger"):
            assert await s.own_request(text)
        s.live = None
        await s.own_request("turn Live off")
        assert len(says(s)) == 3
        assert not any(Session.STOP_WORDS & set(x.lower().replace(".", "").replace(",", "").split()) for x in says(s))
        s.job.cancel()

    asyncio.run(run())


def test_the_judge_is_not_asked_about_live_off():
    async def run():
        s = hands_free_session()
        s.addressee, s.live_stop = Addressee(judge := SaysProvider("no")), AsyncMock()
        assert (await s.hear("turn Live off"))["heard"] == "live off" and judge.prompts == []

    asyncio.run(run())


# ------------------------------------------------- a new request replaces a task
@pytest.mark.parametrize("title,line", [
    ("open the invoice from March", "Left unfinished: open the invoice from March."),
    ("stop the music and close Spotify", "Left unfinished: the last task."),
    ("where is " + "x" * 80 + "?", "Left unfinished: where is " + "x" * 50 + "…"),
])
def test_a_replaced_task_is_named_in_one_line(title, line):
    async def run():
        s = busy_session()
        s.current = s.tasks.add(title, activate=True).id
        assert (await s.hear("Freefall, open Notes"))["heard"] == "request"
        assert says(s) == [line] and not s.awaiting_reply()
        s.start.assert_awaited_once_with("open Notes", ask=True)
        assert s.recent_conversation()[-1] == (title, "left unfinished: the user asked for something else")
        s.job.cancel()

    asyncio.run(run())


def test_an_instant_command_that_is_replaced_is_not_worth_a_line():
    async def run():
        s = busy_session()
        s.job_brain = None
        await s.hear("Freefall, open Notes")
        assert says(s) == []
        s.job.cancel()

    asyncio.run(run())


def test_the_spoken_outcome_keeps_what_was_not_done():
    async def run():
        s = hands_free_session()
        s.hands_free = lambda: True
        summary = "The reply to Ana is written but not sent, and I named the attachment Contract March because it had no name."
        await s.speak_outcome("done", summary)
        assert says(s) == [summary]

    asyncio.run(run())
