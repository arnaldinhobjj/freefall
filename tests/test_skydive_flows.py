"""Whole flows over the real websocket with a scripted planner: Guide marks,
drawings on the 0-1000 grid, and a checkout from the question about saved
details to the approval card. The test plays the app."""

import asyncio

import pytest

from freefall.commands import NORM1000
from freefall.providers.fake import FakeProvider
from freefall.server.dispatch import CALLOUT_STAY_MS

from test_elements import SEND, client, payload
from test_server import ack, send, until

PLACE_ORDER = dict(SEND, title="Place order", id="place-order")  # element #3
COST = "Blue mug, $18.50 with $4 shipping, no returns."
ASK = "Use the saved address for this order?"
PAY = f'say "{COST}"\npress #3\ndone "ordered"\n'


@pytest.fixture
def planner(monkeypatch):
    def use(*scripts, grid=False):
        p = FakeProvider(script=list(scripts))
        if grid:
            p.coordinate_space = NORM1000
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: p)
        return p

    return use


async def ask(ws, text):
    await send(ws, "input.text.append", text=text)


async def sent(ws, line):
    """The next command the app gets must be `line` (not answered yet)."""
    c = (await until(ws, "computer.commands"))["cmds"][0]
    assert c["line"] == line
    return c


async def run_line(ws, line):
    await ack(ws, await sent(ws, line))


def test_the_next_guide_question_clears_the_last_marks_first(planner):
    planner('callout 250 500 "The menu"\ndone "a"\n', 'callout 750 500 "Export"\ndone "b"\n', grid=True)

    async def run():
        async with client("guide") as (ws, s):
            for question, text, x, summary in [("where is the menu", "The menu", 32, "a"),
                                               ("how do I export", "Export", 96, "b")]:
                await ask(ws, question)
                assert (await until(ws, "ink.draw"))["shape"] == "clear"
                mark = await until(ws, "ink.draw")
                assert mark["shape"] == "callout" and mark["params"]["text"] == text
                assert (mark["params"]["x"], mark["params"]["y"]) == (x, 48)
                assert mark["ttl_ms"] == CALLOUT_STAY_MS
                await run_line(ws, f'done "{summary}"')
                await until(ws, "task.updated", title=question, state="done")
                await s.job
            assert s.acted == []

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["guide", "background"])
def test_a_line_and_a_panel_reach_the_app_in_frame_pixels(planner, mode):
    # The frame is 128 x 96; the planner writes on the 0-1000 grid.
    planner('draw 0 0 500 500 1000 1000 250 750 red\npanel "Scores" "Ajax 2\\nPSV 1" left green\ndone "x"\n', grid=True)

    async def run():
        async with client(mode) as (ws, _):
            await ask(ws, "show me the scores")
            line = await until(ws, "ink.draw", shape="path")
            assert line["params"] == {"x": 0, "y": 0, "points": [[0, 0], [64, 48], [127, 95], [32, 72]]}
            assert line["color"] == "#e5484d"
            panel = await until(ws, "ink.draw")
            assert panel["shape"] == "panel" and panel["color"] == "#22a06b"
            assert panel["params"] == {"title": "Scores", "text": "Ajax 2\nPSV 1", "side": "left"}
            assert line["ttl_ms"] == panel["ttl_ms"] == CALLOUT_STAY_MS
            await run_line(ws, 'done "x"')
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_clear_your_notes_needs_no_planner(planner):
    p = planner('done "x"\n')

    async def run():
        async with client() as (ws, _):
            await ask(ws, "clear your notes")
            await run_line(ws, "clear")
            await until(ws, "task.updated", state="done")
            assert p.calls == []

    asyncio.run(run())


async def to_the_card(ws):
    """The planner states the cost, then the app is asked before the press."""
    await until(ws, "say", text=COST)
    await run_line(ws, f'say "{COST}"')
    card = await until(ws, "confirm.request")  # fails if the press is sent first
    assert card["summary"].endswith(f'in Shop (pays or buys). Freefall read (check the page): "{COST}"')
    assert 'button "Place order"' in card["summary"] and card["kinds"] == ["pays or buys"]
    return card["confirm_id"]


@pytest.mark.parametrize("approved", [True, False])
def test_checkout_asks_about_the_saved_address_then_shows_the_cost(planner, approved):
    p = planner(f'say "{ASK}"\n', PAY)

    async def run():
        async with client(target="Shop") as (ws, s):
            s.cfg.app_response_timeout_s = 0.05  # no new frame follows a press here
            await send(ws, "ax.elements", **payload(PLACE_ORDER))
            await ask(ws, "buy the blue mug")
            await until(ws, "say", text=ASK)
            await run_line(ws, f'say "{ASK}"')
            await until(ws, "task.updated", state="done")
            await s.job

            await ask(ws, "yes")
            card = await to_the_card(ws)
            told = p.calls[1]["messages"][1].content
            assert "buy the blue mug" in told and ASK in told  # "yes" makes sense to the planner
            await send(ws, "confirm.reply", confirm_id=card, approved=approved)
            if approved:
                await run_line(ws, "press #3")
                await run_line(ws, 'done "ordered"')
            await until(ws, "task.updated", title="yes", state="done" if approved else "stopped")
            assert [line for _, _, line in s.acted] == (["press #3"] if approved else [])
            assert len(p.calls) == 2  # a declined payment is not planned again

    asyncio.run(run())


def test_takeover_in_a_checkout_drops_the_turn_and_asks_again(planner):
    """The user takes the mouse between two steps: the payment planned before
    is dropped, and after the pause the card is shown for the new plan."""
    p = planner("wait 5\npress #3\n", PAY)

    async def run():
        async with client(target="Shop") as (ws, s):
            s.cfg.app_response_timeout_s = 0.05  # no new frame follows a press here
            await send(ws, "ax.elements", **payload(PLACE_ORDER))
            await ask(ws, "buy the blue mug")
            wait = await sent(ws, "wait 5")
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[], released=["shift"])
            await until(ws, "computer.label.updated", label="Paused")
            await ack(ws, wait)
            await asyncio.sleep(0.15)
            assert len(p.calls) == 1 and not s.job.done()  # waits while the user is busy
            s.takeover = (s.takeover[0], s.takeover[1] - 2)  # quiet for 2 s
            card = await to_the_card(ws)
            assert "The user interrupted" in p.calls[1]["messages"][1].content
            await send(ws, "confirm.reply", confirm_id=card, approved=True)
            await run_line(ws, "press #3")
            await run_line(ws, 'done "ordered"')
            await until(ws, "task.updated", title="buy the blue mug", state="done")

    asyncio.run(run())


def test_typed_stop_at_the_approval_card_ends_the_checkout(planner):
    planner(PAY)

    async def run():
        async with client(target="Shop") as (ws, s):
            s.cfg.app_response_timeout_s = 0.05  # no new frame follows a press here
            await send(ws, "ax.elements", **payload(PLACE_ORDER))
            await ask(ws, "buy the blue mug")
            card = await to_the_card(ws)
            await ask(ws, "stop")
            await until(ws, "task.updated", state="stopped")
            assert card not in s.pending and s.job.done()
            await send(ws, "confirm.reply", confirm_id=card, approved=True)  # too late
            await send(ws, "input.text.append", text="")  # answered with an error, after the reply was read
            await until(ws, "error")  # fails on any computer.commands first
            assert s.acted == []

    asyncio.run(run())


def test_yes_to_freefalls_question_is_not_read_back(planner):
    planner(f'say "{ASK}"\n', 'done "ok"\n')

    async def run():
        async with client(target="Shop") as (ws, s):
            await ask(ws, "buy the blue mug")
            await run_line(ws, f'say "{ASK}"')
            await s.job
            s.permissions = "default"
            await ask(ws, "yes")
            await run_line(ws, 'done "ok"')  # `sent` fails on any other command; a read-back would hold this one
            await s.job
            await ask(ws, "how do I export this?")  # nor is a question
            await run_line(ws, 'done "ok"')
            await s.job
            await ask(ws, "write a poem in Notes")  # a new request still is
            assert (await until(ws, "say"))["text"].startswith("You asked me to write a poem in Notes")

    asyncio.run(run())
