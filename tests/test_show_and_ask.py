"""Showing and asking outside Guide mode: "where is..." and "how do I..." are
answered with marks on the screen, and a costly guess becomes a question."""
import asyncio
import json

import pytest

from freefall.brain.prompt import system_prompt
from freefall.commands import NORM1000, Command, LineParser
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import Session

from test_brain import make
from test_server import ack, client


# ------------------------------------------------- the planner knows it can draw
def test_the_normal_prompt_offers_the_marks_and_when_to_use_them():
    p = system_prompt(elements=True)
    for form in ('point X Y "label"', "circle X Y R", "arrow X1 Y1", "highlight X Y W H", 'callout X Y "text"',
                 "draw X1 Y1", "\nclear ", 'point #N "label"', "circle #N", 'callout #N "text"'):
        assert form in p, form
    assert "how to do something or where something is, show it and do not act" in p
    assert "circle #N" not in system_prompt()  # no table this turn
    assert "only shows a place" in system_prompt(pointer=True) and "only shows a place" not in system_prompt()


def test_a_client_without_an_overlay_is_not_offered_marks():
    p = system_prompt(elements=True, pointer=True, marks=False)
    assert "circle" not in p and "callout" not in p and "mark the place" not in p
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""), ws=object())
    assert not s.brain(planning=True).cfg.marks  # the Windows and Linux clients
    s.capabilities = {"ax.query", "live", "voice.out"}  # the app
    b = s.brain(planning=True)
    assert b.cfg.marks and "circle X Y R" in b.planner_prompt(None)


@pytest.mark.parametrize("mode", ["dry-run", "background", "drive"])
def test_every_mark_reaches_the_client_in_every_mode(mode):
    on_client = ['point 10 10 "Export"', "circle 20 20 5", "arrow 1 1 30 30", "highlight 5 5 20 10", "clear"]
    from_brain = ['callout 10 10 "Click here"', "draw 1 1 5 5 9 1 red", 'panel "Steps" "one"']

    async def run():
        async with client(mode, drive_consent=True) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=on_client + from_brain))
            lines, shapes = [], []
            while not work.done() or len(shapes) < 3:
                ev = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if ev["type"] == "computer.commands":
                    lines.append(ev["data"]["cmds"][0]["line"])
                    assert ev["data"]["cmds"][0]["mode"] == mode
                    await ack(ws, ev["data"]["cmds"][0])
                elif ev["type"] == "ink.draw":
                    shapes.append(ev["data"]["shape"])
            assert lines == on_client and shapes == ["callout", "path", "panel"]
            assert all("(ok)" in c for c in await work)

    asyncio.run(run())


def test_the_new_forms_parse_on_the_grid_and_around_elements():
    class Table(dict):
        table = 1

    export = Table({3: dict(role="AXButton", title="Export", x=100, y=40, w=60, h=20)})
    p = LineParser(width=2000, height=1000, space=NORM1000, elements=export)
    out = p.feed('point 500 500 "Here"\ncircle 500 500 100\narrow 0 0 500 500\nhighlight 0 0 500 500\n'
                 'callout 500 500 "x"\ndraw 0 0 500 500\n'
                 'point #3 "Export"\ncircle #3\nhighlight #3\ncallout #3 "x" right\n')
    assert all(isinstance(c, Command) for c in out)
    assert [c.raw for c in out[:4]] == ['point 1000 500 "Here"', "circle 1000 500 150", "arrow 0 0 1000 500",
                                        "highlight 0 0 1000 500"]
    assert (out[4].args["x"], out[4].args["y"]) == (1000, 500) and out[5].args["points"][1] == [1000, 500]
    # Around an element: its own pixels, never converted a second time.
    assert out[6].verb == "el_point"
    assert [c.raw for c in out[7:9]] == ["circle 130 50 36", "highlight 100 40 60 20"]
    assert (out[9].args["x"], out[9].args["y"]) == (160, 50)


def test_a_task_that_only_showed_something_is_done_without_a_screen_check():
    # The marks are not in the frames, so step_done could only say no.
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, _, _ = make(['say "Under File."\ncircle 10 10 5\ndone "showed Export"\n'] * 3, decider=decider,
                          dry_run=False, app_response_timeout_s=0.01)
    result = asyncio.run(brain.run("where is Export"))
    assert result.status == "done" and result.turns == 1
    assert not any("step_done" in c["questions"] for c in decider.calls)


def test_a_task_that_acted_is_still_checked_when_it_also_drew():
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, _, _ = make(['click 10 10\ncircle 10 10 5\ndone "opened it"\n', 'done "opened it"\n'],
                          decider=decider, dry_run=False, app_response_timeout_s=0.01)
    assert asyncio.run(brain.run("open Export")).status == "unverified"


# --------------------------------------------- a question when a guess would cost
def test_the_planner_is_told_when_to_ask_and_never_for_permission():
    for p in (system_prompt(), system_prompt(marks=False)):
        assert "wrong one would be costly" in p and 'nothing but say "Which ...?"' in p
        assert "Never ask for permission to act" in p


def test_a_question_waits_and_its_answer_comes_with_the_question():
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        brain, _, backend, _ = make(['say "Which Ana, Costa or Lima?"\n', "click 10 10\n"], dry_run=False)
        result = await brain.run("send Ana the contract")
        assert result.status == "asked" and result.turns == 1 and backend.posted == []
        s.remember_turn("send Ana the contract", f"you asked the user: {result.summary}")
        hints = "\n".join(s.brain(planning=True).hints)
        assert "Which Ana, Costa or Lima?" in hints and "send Ana the contract" in hints
        # Hands free, the next sentence is the answer, without the name.
        await s.emit("say", text=result.summary)
        assert s.awaiting_reply()

    asyncio.run(run())


def test_the_planner_hands_over_captchas_and_consent_and_names_what_is_unfinished():
    p = system_prompt()
    assert "CAPTCHA" in p and "never solve or accept it" in p
    assert "name anything not sent, saved or finished" in p and "any choice you made for the user" in p
    assert "several matches, open them on screen first" in p
    # Every line is sent every turn: keep the whole prompt in check.
    assert len(p) < 5700
