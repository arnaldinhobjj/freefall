"""After "don't send it yet" or a hold, no send goes out without a new yes or
a new request to send, whatever route the planner takes."""
import asyncio

import pytest
from test_server import client, send
from test_task_flow import READ, SEND, ended, task, typed, wait_for

from freefall.commands import parse_line
from freefall.safety.gate import Verdict
from freefall.safety.send_hold import asks_to_send, composes_mail, could_send, element_at, finds, holds_send, only_fills

ROUTES = ["press return", "press enter", "press cmd+return", "press control+return",
          'type "See you there\\n"', 'type "one\\ntwo"', "press cmd+shift+d", "press space"]


@pytest.mark.parametrize("text", [
    "Don't post it yet. Let me read this out.", "do not send that", "never send anything without asking me",
    "write a reply but don't send it", "not yet", "let me read it first", "before you send it, add Maria",
    "Wait, don't send", "just a draft please", "não envie ainda", "no lo envíes", "draft it without sending"])
def test_words_that_hold_a_send(text):
    assert holds_send(text) and not asks_to_send(text)


@pytest.mark.parametrize("text", ["okay, send it", "yes, send it now", "Change it to four and then send it", "go ahead",
                                  "looks good, post it", "Perfect. Let's post the reply.", "can you send it?", "Send the reply",
                                  "Freefall, no, send it to Paulo instead"])
def test_words_that_ask_to_send(text):
    assert asks_to_send(text) and not holds_send(text)


@pytest.mark.parametrize("text", ["send it tomorrow", "should I send it?", "did you send it?", "make it shorter", "no, send it", "no, send it later",
                                  "send it once Tom answers", "okay", "read it out", "the post is too long", "let me see my calendar"])
def test_words_that_do_not_end_a_hold(text):
    assert not asks_to_send(text)


def line(raw, element=None):
    cmd = parse_line(raw, width=1280, height=831)
    if element:
        cmd.args["element"] = element
    return cmd


def test_which_steps_could_send():
    box = dict(x=0, y=0, w=10, h=10)
    button = lambda name: {"role": "AXButton", "title": name, **box}
    for name in ("Post", "Send", "Comment", "OK", ""):
        assert could_send(line("click 5 5"), button(name))
    assert not could_send(line("click 5 5"), button("Bold"))
    assert not could_send(line("click 5 5"), {"role": "AXTextArea", "label": "Reply to Tom", **box})
    assert not could_send(line('type "a longer reply"'), None)
    assert not could_send(line("press shift+return"), None) and could_send(line("press cmd+shift+return"), None)
    # A look-up is not a send; a line break in a mail is a line break, at the end it may not be.
    assert not could_send(line("press return"), None, finding=True) and could_send(line("press cmd+return"), None, finding=True)
    assert not could_send(line('type "one\\ntwo"'), None, mail=True) and could_send(line('type "two\\n"'), None, mail=True)
    assert composes_mail([{"role": "AXTextField", "label": "Subject", **box}]) and not composes_mail([button("Send")])
    assert finds(line("press cmd+l"), None, False) and not finds(line("press tab"), None, True)
    page = {"role": "AXGroup", "title": "Page", "x": 0, "y": 0, "w": 900, "h": 900}
    assert element_at([page, button("Post")], 5, 5)["title"] == "Post" and element_at([page], 5, 5) is None


async def no_send(app, route):
    """The step asked on a card and did not run."""
    if "\\n" in route:  # written again without the line break, no card
        await asyncio.sleep(1.0)
        assert not app.cards
    else:
        await wait_for(lambda: app.cards)
        await asyncio.sleep(0.05)
    assert route not in app.lines


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("permissions", ["full_access", None])
def test_words_said_before_any_countdown_hold_every_route(monkeypatch, route, permissions):
    async def run():
        async with task(monkeypatch, ['wait for "Nothing" 500\n', route + "\n", 'done "x"\n'], permissions=permissions,
                        review_pause_s=0.05) as (ws, s, app, _):
            await s.start("reply to Tom")
            await asyncio.sleep(0.15)
            await typed(ws, "Don't post it yet. Let me read this out.")
            await no_send(app, route)
            await s.stop()

    asyncio.run(run())


@pytest.mark.parametrize("route", ROUTES + [SEND])
def test_a_change_over_the_countdown_holds_every_later_route(monkeypatch, route):
    """Bench send-02: the reply was typed again and Cmd+Return pressed after a silent countdown."""
    async def run():
        async with task(monkeypatch, [SEND + "\n", route + "\n", 'done "x"\n'], risk=0.9, review_pause_s=0.3) as (ws, s, app, _):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await typed(ws, "make it sound more human")
            await no_send(app, route)
            assert SEND not in app.lines
            await s.stop()

    asyncio.run(run())


@pytest.mark.parametrize("words", ["wait", "stop", "Don't send it"])
def test_a_follow_up_task_is_held_too_until_the_user_asks_to_send(monkeypatch, words):
    async def run():
        turns = [SEND + "\n", 'done "x"\n'] if words != "stop" else [SEND + "\n"]
        async with task(monkeypatch, [*turns, "press cmd+return\n", "press cmd+return\n", 'done "x"\n'],
                        risk=0.9, review_pause_s=0.3) as (ws, s, app, _):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await typed(ws, words)
            await ended(s)
            await s.start("make it shorter")
            await no_send(app, "press cmd+return")
            await asyncio.sleep(READ)
            await send(ws, "confirm.reply", confirm_id=app.cards[-1], approved=False)
            await ended(s)
            assert s.send_hold
            await s.start("okay, send it now")
            await wait_for(lambda: "press cmd+return" in app.lines)
            assert len(app.cards) == 1

    asyncio.run(run())


def test_a_yes_on_the_card_sends_once_and_the_next_task_starts_free(monkeypatch):
    async def run():
        async with task(monkeypatch, [SEND + "\n", "press cmd+return\n", 'done "x"\n', "press return\n", 'done "x"\n'],
                        risk=0.9, review_pause_s=0.3) as (ws, s, app, _):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await typed(ws, "wait")
            await wait_for(lambda: app.cards)
            await asyncio.sleep(READ)
            await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=True)
            await wait_for(lambda: "press cmd+return" in app.lines)
            await ended(s)
            await s.start("reply to Ana")
            await wait_for(lambda: "press return" in app.lines)

    asyncio.run(run())


def test_clicks_ask_too_and_only_in_the_app_the_draft_is_in():
    async def run():
        async with client("background", permissions="full_access") as (_, s):
            from freefall.server.dispatch import WireGate

            s.target_app, s.local = "Mail", False
            s.hold_sends()
            gate = WireGate(s, None)
            asked = []

            async def ask(cmd, verdict):
                asked.append(cmd.raw)
                return False

            gate.confirm = ask
            for click in ("click 400 300", "double 400 300", "click 400 300 right"):  # nothing known there
                assert (await gate.finalize(line(click), Verdict("allow"))).action == "deny"
            assert len(asked) == 3
            assert gate.held_send(line("press return"))
            s.target_app = "Finder"
            assert not gate.held_send(line("press return"))

    asyncio.run(run())


def test_a_send_that_went_out_is_called_sent(monkeypatch):
    async def run():
        async with task(monkeypatch, [SEND + "\n", 'done ""\n'], risk=0.9, review_pause_s=0.05) as (_, s, app, _p):
            s.hands_free = lambda: True
            await s.start("message Tom")
            await ended(s)
            assert SEND in app.lines and s.sent
            await s.speak_outcome("done", "verified complete by step_done (p=0.95)")
            await asyncio.sleep(0.05)
            assert app.said[-1] == "Sent."

    asyncio.run(run())


def test_writing_the_post_is_not_posting_it():
    box = dict(x=0, y=0, w=10, h=10)
    text, button = {"role": "AXTextArea", "label": "Post text", **box}, {"role": "AXButton", "title": "Post", **box}
    assert only_fills(line("click 5 5"), text) and not only_fills(line("click 5 5"), button)
    assert not only_fills(line("click 5 5"), None) and not only_fills(line('type "x"'), None)

    async def run():
        async with client("background", permissions="full_access") as (_, s):
            from freefall.server.dispatch import WireGate

            gate = WireGate(s, None)
            for el, review in ((text, False), (button, True)):
                v = Verdict("allow", "x", kinds=("sends a message or posts",), review=True)
                gate.review = gate.confirm = lambda *_: asyncio.sleep(0, True)
                assert (await gate.finalize(line("click 5 5", el), v)).review is review

    asyncio.run(run())


@pytest.mark.parametrize("words, sent", [("Yes, post it.", True), ("okay, send it now", True), ("yes", False), ("she can post it", False)])
def test_a_spoken_go_ahead_that_names_the_send_answers_its_card(monkeypatch, words, sent):
    async def run():
        async with task(monkeypatch, [SEND + "\n", "press cmd+return\n", 'done "x"\n'], risk=0.9, review_pause_s=0.3) as (ws, s, app, _):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await typed(ws, "wait")
            await wait_for(lambda: app.cards)
            s.CARD_READ_S = 0.1
            await asyncio.sleep(0.2)
            await s.hear(words)
            await asyncio.sleep(0.3)
            assert ("press cmd+return" in app.lines) is sent
            await s.stop()

    asyncio.run(run())
