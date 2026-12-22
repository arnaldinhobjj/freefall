"""The cost shown before a purchase, the question about saved details, and
the reminder that Live still listens."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.brain.prompt import system_prompt
from freefall.commands import parse_line
from freefall.config import Config
from freefall.server.dispatch import AMOUNT, WireGate
from freefall.server.session import Session

BUY = 'click 100 200'


def session(**cfg):
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", **cfg))
    s.emit = AsyncMock()
    return s


def card(title, said):
    async def run():
        s = session()
        s.request = AsyncMock(return_value=True)
        s.cmd_id = "c1"
        s.tasks.add(title, activate=True)
        s.job_brain = SimpleNamespace(said=said)
        assert await WireGate(s, None).ask(parse_line(BUY, width=1000, height=800), None)
        return s.request.await_args.kwargs["summary"]

    return asyncio.run(run())


def test_the_approval_card_shows_the_cost_the_planner_read():
    out = card("buy the blue mug", ["Looking.", "Blue mug, $18.50 with $4 shipping, no returns."])
    assert out.endswith(". Read on screen: Blue mug, $18.50 with $4 shipping, no returns.")
    assert "pays or buys" in out


@pytest.mark.parametrize("title,said", [
    ("buy the blue mug", ["Opening the shop."]),  # no amount
    ("buy the blue mug", []),
    ("delete the $20 invoice", ["Deleting the $20 invoice."]),  # does not pay
])
def test_no_cost_line_without_an_amount_or_a_payment(title, said):
    assert "Read on screen" not in card(title, said)


def test_a_card_number_in_the_line_is_hidden():
    out = card("buy the mug", ["Total $18.50 on card 4242 4242 4242 4242."])
    assert "4242 4242 4242 4242" not in out


def test_amounts():
    for t in ["$5", "12,50 €", "EUR 40", "costs 30 dollars", "£9.99"]:
        assert AMOUNT.search(t), t
    for t in ["3 items", "room 12", "europe 2026"]:
        assert not AMOUNT.search(t), t


def test_the_planner_is_told_to_state_cost_and_ask_about_saved_details():
    p = system_prompt()
    assert "say what it costs" in p and "saved personal details" in p


def reminders(every_s, run_s, *, busy=False, live=True):
    async def run():
        s = session(live_reminder_min=every_s / 60)
        s.live = object() if live else None
        if busy:
            s.job = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        t = asyncio.create_task(s.remind_live())
        await asyncio.sleep(run_s)
        done = t.done()
        t.cancel()
        if busy:
            s.job.cancel()
        return [c.kwargs["text"] for c in s.emit.await_args_list if c.args[0] == "say"], done

    return asyncio.run(run())


def test_live_reminds_you_it_is_listening():
    said, _ = reminders(0.05, 0.18)
    assert len(said) >= 2 and all("Still listening" in x and "stop" not in x.lower() for x in said)


def test_the_reminder_waits_for_a_task_and_ends_with_live():
    assert reminders(0.05, 0.2, busy=True) == ([], False)
    assert reminders(0.05, 0.2, live=False) == ([], True)
    assert reminders(0, 0.05) == ([], True)  # 0 = never


def test_the_reminder_waits_for_the_answer_to_a_question():
    async def run():
        s = session(live_reminder_min=0.05 / 60)
        s.live = object()
        s.said = [(s.clock.now(), "Which Ana, Costa or Lima?")]
        t = asyncio.create_task(s.remind_live())
        await asyncio.sleep(0.2)
        assert s.awaiting_reply() and not s.emit.await_args_list
        s.said = [(s.clock.now() - s.REPLY_S - 1, "Which Ana, Costa or Lima?")]  # nobody answered
        await asyncio.sleep(0.2)
        t.cancel()
        assert any("Still listening" in c.kwargs.get("text", "") for c in s.emit.await_args_list)

    asyncio.run(run())


def test_the_default_is_once_an_hour():
    assert Config().live_reminder_min == 60
