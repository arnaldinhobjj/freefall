"""Hands free, a correction reaches the running task without the name
"Freefall"; talk in the room does not."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.live.addressee import Addressee, rule
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.server.session import Session

from test_live_local import SaysProvider
from test_server import ack, client
from test_steer import busy_session

CORRECTIONS = ["Left. Down. Left. Up.", "go ahead and send it", "Or can you invite Sam?", "no, the second one", "actually use Safari", "also cc Maria", "not that one", "wait", "hold on"]
ROOM = ["no, I told her Tuesday", "and then she just left", "wait, is that the doorbell", "actually I think he is right",
        "the last time we went it rained", "sorry, can you pass the salt", "don't worry about it", "no way",
        "more coffee?", "did you see the game last night", "I'll call you back", "open the window please"]


def hear(text, reply=None, setup=lambda s: None):
    """One sentence heard while a planned task runs. reply None: no judge."""
    async def run():
        s = busy_session()
        judge = SaysProvider(reply) if reply is not None else None
        s.addressee = Addressee(judge)
        setup(s)
        r = await s.hear(text)
        s.start.assert_not_awaited()
        s.stop.assert_not_awaited()
        s.job.cancel()
        return r["heard"], s.job_brain.steered if s.job_brain else [], judge.prompts if judge else []

    return asyncio.run(run())


@pytest.mark.parametrize("said", CORRECTIONS)
def test_a_correction_without_the_name_steers_when_the_judge_says_so(said):
    heard, steered, asked = hear(said, "change")
    assert (heard, steered) == ("steer", [said])
    assert "open the invoice from March" in asked[0]  # judged against the running task


@pytest.mark.parametrize("said", ROOM)
def test_room_talk_is_dropped(said):
    assert rule(said) is None or not rule(said).addressed
    assert hear(said) == ("busy", [], [])  # the offline rules alone: never a clear yes
    heard, steered, asked = hear(said, "no")
    assert (heard, steered) == ("busy", [])
    assert len(asked) == 1  # one short model call, no more


def test_a_side_question_is_answered_and_the_task_goes_on():
    heard, steered, _ = hear("Can you confirm like is it a under budget?", "question")
    assert (heard, steered) == ("question", ["Can you confirm like is it a under budget?"])
    from freefall import steer
    told = steer.note("is it under budget?", question=True)
    assert "Answer first" in told and "The task has not changed" in told


def test_the_judge_can_end_the_task():
    async def run():
        s = busy_session()
        s.addressee = Addressee(SaysProvider("stop"))
        assert (await s.hear("alright, let us leave it right there for today"))["heard"] == "stop"
        s.stop.assert_awaited_once()
        lines = [c.kwargs["text"] for c in s.emit.await_args_list if c.args[0] == "say"]
        assert lines and "stop" not in " ".join(lines).lower()  # shown, and never heard back as a stop
        s.job.cancel()

    asyncio.run(run())


def test_a_follow_up_is_judged_with_the_task_that_just_ended():
    from freefall.live.addressee import prompt
    from freefall.server.session import JUST_DID_S

    s = Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="local"))
    now = [100.0]
    s.clock = SimpleNamespace(now=lambda: now[0])
    assert s.just_did() is None
    s.remember_turn("plan the offsite", "Three hotels, 4,200 in total")
    now[0] += JUST_DID_S - 1
    text = prompt("is it under budget?", just_did=s.just_did())
    assert "plan the offsite" in text and "4,200" in text
    now[0] += 2
    assert s.just_did() is None


def test_fillers_cost_no_model_call():
    assert hear("um, okay", "change") == ("busy", [], [])


@pytest.mark.parametrize("reply", ["maybe", "", "I am not sure"])
def test_no_clear_verdict_drops_it(reply):
    assert hear("no, the second one", reply)[:2] == ("busy", [])


def test_a_plain_command_needs_a_clear_verdict_too():
    # judge() lets "scroll down" through when its model is unclear; not here.
    assert hear("scroll down", "hm")[:2] == ("busy", [])


def test_no_planner_running_means_nothing_to_judge():
    heard, _, asked = hear("no, the second one", "change", lambda s: setattr(s, "job_brain", None))
    assert heard == "busy" and asked == []  # an instant command is running


def test_a_task_that_ended_while_the_judge_thought_is_not_restarted():
    async def run():
        s = busy_session()
        s.addressee = Addressee(SaysProvider("change", delay=0.05))
        heard = asyncio.create_task(s.hear("no, the second one"))
        await asyncio.sleep(0.01)
        s.job.cancel()
        assert (await heard)["heard"] == "busy" and s.job_brain.steered == []
        s.start.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("said,heard", [("hold on", "cancel"), ("Freefall, hang on", "cancel"), ("wait", "cancel"),
                                        ("Freefall, no, send it to Paulo instead", "steer")])
def test_a_pending_send_is_dropped_by_hold_on_or_a_correction(said, heard):
    async def run():
        s = busy_session()
        s.review_cancel = asyncio.get_running_loop().create_future()
        assert (await s.hear(said))["heard"] == heard
        assert not s.review_cancel.result()
        s.job.cancel()

    asyncio.run(run())


def test_room_talk_holds_a_pending_send_but_never_reaches_the_planner():
    def pending(s):
        s.review_cancel = asyncio.get_running_loop().create_future()
        s.check = s.review_cancel

    async def run():
        s = busy_session()
        pending(s)
        # It may have been "that is the wrong Ana": when unsure, do not send.
        assert (await s.hear("she left an hour ago"))["heard"] == "cancel"
        assert s.check.result() is False and not s.job_brain.steered
        pending(s)
        for filler in ("um", "thank you"):  # speech-to-text hears these in noise
            await s.hear(filler)
        assert not s.check.done()
        s.job.cancel()

    asyncio.run(run())


def test_end_to_end_a_correction_in_the_review_pause_replans_instead_of_ending(monkeypatch):
    turns = ['type "Dear Ana"\n', 'click 5 5\ndone "ok"\n']
    planner = FakeProvider(script=turns)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def risky(self, cmd, frame, context):
        return (0.9 if cmd.verb == "type" else 0.0), 1.0, "test"

    monkeypatch.setattr(SafetyGate, "risk", risky)

    async def run():
        async with client("background", permissions="full_access") as (ws, s):
            s.cfg.review_pause_s = 5.0
            await s.start("send Ana the contract", provider="openai:x", ask=True)
            while s.review_cancel is None:
                await asyncio.sleep(0.01)
            r = await s.hear("Freefall, no, send it to Paulo instead")
            assert r["heard"] == "steer"
            async with asyncio.timeout(8):
                while True:
                    ev = json.loads(await ws.recv())
                    if ev["type"] == "computer.commands":
                        line = ev["data"]["cmds"][0]["line"]
                        assert not line.startswith("type")  # the first message never went out
                        if line.startswith("click"):
                            break
                        await ack(ws, ev["data"]["cmds"][0])
            assert "send it to Paulo instead" in planner.calls[1]["messages"][1].content
            await s.stop()

    asyncio.run(run())


@pytest.mark.parametrize("reply, heard, started", [("question", "request", 1), ("change", "request", 1), ("no", "busy", 0), ("stop", "busy", 0)])
def test_a_sentence_judged_while_the_task_ended_is_the_next_request(reply, heard, started):
    """Bench: a question right after the last step was dropped."""
    async def run():
        s = busy_session()

        class Slow(SaysProvider):
            async def stream(self, *a, **k):
                s.job.cancel()  # the task ends while the judge thinks
                s.job_brain = None
                async for chunk in super().stream(*a, **k):
                    yield chunk

        s.addressee = Addressee(Slow(reply))
        r = await s.hear("is that under our budget?")
        assert r["heard"] == heard and s.start.await_count == started

    asyncio.run(run())


def test_a_sentence_over_the_last_steps_of_a_task_is_judged_after_it():
    async def run():
        s = busy_session()
        s.job.cancel()
        s.job, s.job_brain = asyncio.create_task(asyncio.sleep(0.05)), None
        s.addressee = Addressee(SaysProvider("yes"))
        assert (await s.hear("can you write that in red"))["heard"] == "request"
        s.start.assert_awaited_once()

    asyncio.run(run())


def test_a_long_answer_is_shown_from_its_start_not_as_done():
    short = Session.short_result
    assert short("No, it is over budget. " + "word " * 70 + ".") == "No, it is over budget."
    assert short("word " * 70) == "" == short("verified complete by step_done") == short("")
    assert short("Booked for 3 p.m. on Monday.") == "Booked for 3 p.m. on Monday."


def test_the_next_request_knows_what_freefall_said_and_drew():
    b = SimpleNamespace(said=["Yes, I can hear you."], marks=['callout 640 400 "Yes" large red'])
    text = Session.shown_by(b, "answered")
    assert "Yes, I can hear you." in text and "callout 640 400" in text
    assert Session.shown_by(SimpleNamespace(said=["Which one?"], marks=[]), "you asked the user: Which one?") == ""


def test_a_long_result_keeps_what_is_not_done():
    text = "Drafted it. " + "word " * 58 + "end. More about it. It is in the reply box and not posted."
    assert Session.short_result(text) == "Drafted it. It is in the reply box and not posted."
