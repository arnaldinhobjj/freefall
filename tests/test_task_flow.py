"""How a running task reacts: a correction in the pause before a send, a step
that fails, long tasks and loops, and yes or no while an approval card is up."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict

from test_brain import clicks, make
from test_server import client, frame, send

SEND = 'type "Sent to Tom"'
READ = 1.0  # a card answered sooner was not read


class App:
    """The Mac app, scripted: acknowledges every command, except the lines in
    `errors` (line -> the error it answers with) and `silent` (no answer)."""

    def __init__(self, ws, errors=None, silent=()):
        self.ws, self.errors, self.silent = ws, dict(errors or {}), set(silent)
        self.lines, self.ids, self.said, self.cards, self.codes = [], [], [], [], []
        self.seq = 17

    async def run(self):
        while True:
            try:
                ev = json.loads(await asyncio.wait_for(self.ws.recv(), 0.2))
            except TimeoutError:
                await self.beat()
                continue
            kind, d = ev["type"], ev["data"]
            if kind == "say":
                self.said.append(d["text"])
            elif kind == "error":
                self.codes.append(d["code"])
            elif kind == "confirm.request":
                self.cards.append(d["confirm_id"])
            elif kind == "computer.commands":
                c = d["cmds"][0]
                self.lines.append(c["line"])
                self.ids.append(c["cmd_id"])
                if c["line"] in self.silent:
                    continue
                error = self.errors.get(c["line"])
                await self.beat()  # the app's heartbeat: frames keep coming
                await send(self.ws, "computer.command.results",
                           results=[dict(cmd_id=c["cmd_id"], at=1, ok=error is None, error=error or "")])

    async def beat(self):
        self.seq += 1
        await self.ws.send(frame(self.seq))


@asynccontextmanager
async def task(monkeypatch, scripts, *, errors=None, silent=(), risk=0.0, permissions="full_access", **cfg):
    """A background session whose planner writes `scripts`, one per turn."""
    planner = FakeProvider(script=scripts)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def score(self, cmd, frame, context):
        return (risk if cmd.verb == "type" else 0.0), 1.0, "test"

    monkeypatch.setattr(SafetyGate, "risk", score)
    async with client("background", permissions=permissions) as (ws, s):
        s.cfg.provider = "openrouter:test/planner"
        s.cfg.app_response_timeout_s = 0.05
        s.cfg.bg_verify = False
        for k, v in cfg.items():
            setattr(s.cfg, k, v)
        app = App(ws, errors, silent)
        pump = asyncio.create_task(app.run())
        try:
            yield ws, s, app, planner
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)


async def wait_for(check, seconds=4.0):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


async def ended(s, seconds=8):
    done, _ = await asyncio.wait({s.job}, timeout=seconds)
    assert done, "the task is still running"
    await asyncio.sleep(0.05)  # let the app read the last events


async def typed(ws, text):
    await send(ws, "input.text.append", text=text)


def told(planner, call):
    return "\n".join(str(m.content) for m in planner.calls[call]["messages"])


def live(*scripts, **cfg):
    return make(list(scripts), **{"dry_run": False, "app_response_timeout_s": 0.01, "early_done_threshold": None,
                                  **cfg})


# ------------------------------------------------- a correction in the pause


@pytest.mark.parametrize("how, text", [
    ("typed", "wait, change it to Tim"),
    ("voice", "Freefall, change it to Tim"),
    ("voice", "wait, change it to Tim"),
    ("voice", "Freefall, no, don't send it to Tom, change it to Tim"),
    ("voice", "Wait, don't send that, change it to Tim first"),
    ("voice", "Hold on, that's the wrong Tom, change it to Tim"),
    ("voice", "Actually wait, change it to Tim"),
    ("voice", "No no no don\u2019t send the message yet, change it to Tim"),
])
def test_a_correction_in_the_pause_cancels_the_send(monkeypatch, how, text):
    async def run():
        async with task(monkeypatch, [SEND + "\n", 'type "Sent to Tim"\ndone "sent"\n'], risk=0.9,
                        review_pause_s=0.6) as (ws, s, app, planner):
            await s.start("message Tom that I am late")
            await wait_for(lambda: s.review_cancel is not None)
            if how == "typed":
                await typed(ws, text)
            else:
                assert (await s.hear(text))["heard"] == "steer"
            await wait_for(lambda: app.cards)  # after a hold no send goes by the clock alone
            assert app.lines == []
            await asyncio.sleep(READ)
            await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=True)
            await ended(s)
            assert SEND not in app.lines and 'type "Sent to Tim"' in app.lines
            assert "change it to Tim" in told(planner, 1)
            assert not any("stop" in line.lower() for line in app.said)

    asyncio.run(run())


@pytest.mark.parametrize("text", ["no", "wait", "don't", "no, don't send it"])
def test_a_typed_no_in_the_pause_cancels_the_send_and_a_retry_asks(monkeypatch, text):
    async def run():
        async with task(monkeypatch, [SEND + "\n", SEND + '\ndone "x"\n'], risk=0.9,
                        review_pause_s=0.5) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await typed(ws, text)
            # The planner goes on; writing the same send again needs a yes now.
            await wait_for(lambda: app.cards)
            assert SEND not in app.lines and "Okay, I won't." in app.said and len(planner.calls) == 2
            await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=False)
            await ended(s)
            assert SEND not in app.lines

    asyncio.run(run())


def test_stop_in_the_pause_ends_the_task_and_yes_lets_it_go(monkeypatch):
    async def run(text, voice):
        async with task(monkeypatch, [SEND + '\ndone "x"\n'], risk=0.9, review_pause_s=0.4) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await (s.hear(text) if voice else typed(ws, text))
            await ended(s)
            return app.lines, 1 in s.stopped, len(planner.calls)

    for voice in (False, True):
        assert asyncio.run(run("stop", voice)) == ([], True, 1)
    lines, _, calls = asyncio.run(run("yes", False))
    assert SEND in lines and calls == 1


@pytest.mark.parametrize("when", ["risk", "settle"])
def test_a_correction_while_the_gate_decides_keeps_the_step_from_running(when):
    brain, provider, backend, _ = live("click 10 10\n", 'done "x"\n')
    assess = brain.gate.assess
    finalized = []

    async def slow(cmd, *a):
        await asyncio.sleep(0.05)
        if cmd.verb == "click" and when == "risk":
            brain.steer("no, the other one")
        return await assess(cmd, *a)

    async def finalize(cmd, v):
        finalized.append(cmd.verb)
        if cmd.verb == "click" and when == "settle":
            brain.steer("no, the other one")
        return Verdict("allow")

    brain.gate.assess, brain.gate.finalize = slow, finalize
    result = asyncio.run(brain.run("click it"))
    assert not clicks(backend) and result.status == "done"
    assert ("click" in finalized) == (when == "settle")  # no card for a step the user already changed


def test_a_step_the_user_approved_runs_even_if_the_screen_changed_meanwhile():
    brain, _, backend, _ = live("click 10 10\n", 'done "x"\n')

    async def finalize(cmd, v):
        if cmd.verb == "click":
            brain.interrupt("needs_replan")
        return Verdict("allow", "deletes (confirmed by user)")

    brain.gate.finalize = finalize
    asyncio.run(brain.run("click it"))
    assert len(clicks(backend)) == 1


# --------------------------------------------- corrections that came late


@pytest.mark.parametrize("last_turn", [False, True])
def test_a_correction_while_done_is_verified_gets_another_turn(last_turn):
    brain, provider, _, _ = live('done "x"\n', 'done "y"\n', max_turns=1 if last_turn else 3)
    verify, steered = brain._verify_done, []

    async def slow(summary):
        if not steered:
            steered.append(brain.steer("also cc Maria"))
        return await verify(summary)

    brain._verify_done = slow
    result = asyncio.run(brain.run("write to Tom"))
    assert result.summary == "y" and len(provider.calls) == 2


def test_an_answer_while_the_question_is_still_streaming_is_heard():
    brain, provider, _, _ = live('say "Red or blue?"\n' + "-" * 100, 'done "blue"\n', delay=0.02)

    async def run():
        job = asyncio.create_task(brain.run("find a mug"))
        while not brain.said:
            await asyncio.sleep(0.005)
        brain.steer("the blue one")
        return await job

    result = asyncio.run(run())
    assert result.status == "done" and "the blue one" in told(provider, 1)


def test_corrections_do_not_use_up_the_turns():
    brain, provider, _, _ = live("wait 100\n", "wait 100\n", "wait 100\n", 'done "x"\n', max_turns=2)

    async def run():
        job = asyncio.create_task(brain.run("fill the form"))
        for i in range(3):
            while len(provider.calls) <= i:
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.02)
            brain.steer(f"also {i}")
        return await job

    result = asyncio.run(run())
    assert result.status == "done" and len(provider.calls) == 4


def test_guide_coaching_answers_a_new_question_at_once():
    brain, provider, _, _ = live('point 10 10 "File"\n', 'say "Format, Font"\ndone "x"\n', guide=True, coach=True,
                                 coach_wait_s=20.0)

    async def run():
        job = asyncio.create_task(brain.run("how do I export"))
        while not provider.calls:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.1)
        brain.steer("how do I change the font?")
        return await asyncio.wait_for(job, 3)

    asyncio.run(run())
    assert len(provider.calls) == 2 and "change the font" in told(provider, 1)


@pytest.mark.parametrize("text", ["Wait, don't send that, change the title first", "Hold on, that's the wrong Andrew",
                                  "Actually wait, make it 45 minutes", "No no no don't send the invitation yet",
                                  "please don\u2019t do that one, it is the wrong file"])
@pytest.mark.parametrize("how", ["voice", "typed", "push to talk"])
def test_any_objection_holds_the_send_and_reaches_the_planner(monkeypatch, how, text):
    async def run():
        async with task(monkeypatch, [SEND + "\n", 'done "x"\n'], risk=0.9, review_pause_s=0.5) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            if how == "typed":
                await typed(ws, text)
            elif how == "voice":
                await s.hear(text)
            else:
                async def heard(pcm, stream=None):
                    return text

                s.transcribe = heard
                await s.listen(b"")
            await ended(s)
            assert SEND not in app.lines and len(planner.calls) == 2
            assert text[:9] in told(planner, 1)

    asyncio.run(run())


def test_freefalls_own_voice_does_not_cancel_the_send(monkeypatch):
    async def run():
        async with task(monkeypatch, [SEND + '\ndone "x"\n'], risk=0.9, review_pause_s=0.4) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None and app.said)
            s.speaks = True
            assert (await s.hear("sending in one second"))["heard"] in ("echo", "busy")
            await s.hear("Sending in 1 second.")
            await ended(s)
            assert SEND in app.lines

    asyncio.run(run())


@pytest.mark.parametrize("finishes", [True, False])
def test_a_correction_longer_than_the_countdown_holds_the_send_while_it_is_said(monkeypatch, finishes):
    from freefall.server.dispatch import WireGate

    monkeypatch.setattr(WireGate, "HOLD_S", 0.8)

    async def run():
        async with task(monkeypatch, [SEND + "\n", 'done "x"\n'], risk=0.9, review_pause_s=0.3) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: s.review_cancel is not None)
            await s.hear_partial("wait don't", utt=1)
            await asyncio.sleep(0.5)
            assert SEND not in app.lines
            if finishes:
                assert (await s.hear("Wait, don't send that, change the title first"))["heard"] == "steer"
            await ended(s)
            assert SEND not in app.lines

    asyncio.run(run())


# ------------------------------------------------- words while a card is up


@asynccontextmanager
async def card_up(monkeypatch, shown_s=10.0):
    """A task waiting on an approval card that was shown `shown_s` ago."""
    async with task(monkeypatch, [SEND + "\n", 'type "Sent to Tim"\ndone "x"\n', 'done "x"\n'], risk=0.9,
                    permissions=None) as (ws, s, app, planner):
        await s.start("message Tom")
        await wait_for(lambda: app.cards and s.asked_at)
        s.asked_at[s.card] -= shown_s
        yield ws, s, app, planner


@pytest.mark.parametrize("how, text, shown_s, runs", [
    ("typed", "yes", 10, True), ("typed", "Yes, go ahead.", 10, True), ("typed", "do it", 10, True),
    ("typed", "yes", 0, False),  # not read yet
    ("typed", "okay", 10, False), ("typed", "yes?", 10, False), ("typed", "go back", 10, False),
    ("typed", "yes but change it to Tim", 10, False),
    ("voice", "Freefall, yes", 10, True), ("voice", "Yes, Freefall, go ahead", 10, True),
    ("voice", "yes", 10, False), ("voice", "yes, go ahead", 10, False),  # talk in the room
    ("voice", "Freefall, yes", 0, False), ("voice", "Freefall, yes, the second one", 10, False),
    ("push to talk", "Freefall, yes", 10, True), ("push to talk", "yes", 10, False),
    ("push to talk", "Freefall, yes", 1, False),
])
def test_only_a_clear_yes_approves_the_card_and_the_task_is_kept(monkeypatch, how, text, shown_s, runs):
    async def run():
        import time

        async with card_up(monkeypatch, shown_s) as (ws, s, app, planner):
            if how == "typed":
                await typed(ws, text)
            elif how == "voice":
                await s.hear(text)
            else:
                async def heard(pcm, stream=None):
                    return text

                s.transcribe, s.talk_ended = heard, time.monotonic()
                await s.listen(b"")
            await asyncio.sleep(0.3)
            assert (SEND in app.lines) is runs
            assert not s.job.done() or runs
            assert len(s.tasks.list()) == 1  # no new task called "yes"
            assert not any({"stop", "yes", "no"} & set(line.lower().split()) for line in app.said)

    asyncio.run(run())


def test_freefalls_own_yes_heard_back_does_not_approve(monkeypatch):
    async def run():
        async with card_up(monkeypatch) as (ws, s, app, planner):
            await s.emit("say", text="Yes, Freefall can do it.")
            s.speaks = True
            await s.hear("yes Freefall")
            await asyncio.sleep(0.2)
            assert SEND not in app.lines and s.card_waiting()

    asyncio.run(run())


@pytest.mark.parametrize("how", ["typed", "voice"])
@pytest.mark.parametrize("text", ["no", "no, don't send it", "don\u2019t"])
def test_a_plain_no_declines_the_card_and_ends_the_task(monkeypatch, how, text):
    async def run():
        async with card_up(monkeypatch) as (ws, s, app, planner):
            await (typed(ws, text) if how == "typed" else s.hear(text))
            await ended(s)
            assert app.lines == [] and len(planner.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("how, text", [("typed", "send it to Tim"), ("voice", "no, change it to Tim"),
                                       ("voice", "Freefall, the message is for Tim")])
def test_a_change_at_the_card_withdraws_it_and_the_planner_goes_on(monkeypatch, how, text):
    async def run():
        async with card_up(monkeypatch) as (ws, s, app, planner):
            await (typed(ws, text) if how == "typed" else s.hear(text))
            await wait_for(lambda: len(app.cards) == 2)  # the new message asks again
            await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=True)  # too late for the old one
            await asyncio.sleep(0.1)
            assert app.lines == [] and "Tim" in told(planner, 1)
            await send(ws, "confirm.reply", confirm_id=app.cards[1], approved=True)
            await ended(s)
            assert SEND not in app.lines and 'type "Sent to Tim"' in app.lines

    asyncio.run(run())


@pytest.mark.parametrize("how", ["typed", "voice"])
def test_stop_at_the_card_ends_the_task(monkeypatch, how):
    async def run():
        async with card_up(monkeypatch) as (ws, s, app, planner):
            await (typed(ws, "stop") if how == "typed" else s.hear("stop"))
            await wait_for(lambda: 1 in s.stopped)
            assert app.lines == [] and s.job.done()

    asyncio.run(run())


# ------------------------------------------- the user takes over, with the real brain


async def nack(ws, *ids):
    await send(ws, "computer.input.nack", scope="user-input", cmd_ids=list(ids), released=[])


def test_a_takeover_that_refuses_the_command_in_flight_pauses_and_resumes(monkeypatch):
    async def run():
        async with task(monkeypatch, ["click 10 10\n", 'click 10 10\ndone "x"\n'], silent=["click 10 10"],
                        max_seconds=1.0) as (ws, s, app, planner):
            await s.start("fill in the form")
            await wait_for(lambda: app.lines)
            app.silent.clear()
            await nack(ws, app.ids[0])
            # Only client.state tells that the pointer is still moving.
            for i in range(8):
                await asyncio.sleep(0.1)
                await send(ws, "client.state", held=[], pointer={"x": 100 + i, "y": 5})
            await asyncio.sleep(1.2)
            assert len(planner.calls) == 1 and not s.job.done()
            await ended(s)
            # The pause (over 2 s) did not use up the 1 s the task has.
            assert len(planner.calls) == 2 and app.codes == [] and app.lines[:2] == ["click 10 10"] * 2
            assert 1 not in s.stopped and s.job_brain is None

    asyncio.run(run())


def test_a_takeover_that_never_ends_ends_the_task(monkeypatch):
    async def run():
        async with task(monkeypatch, ["click 10 10\n"], silent=["click 10 10"]) as (ws, s, app, planner):
            s.TAKEOVER_MAX_S = 0.3
            await s.start("fill in the form")
            await wait_for(lambda: app.lines)
            await nack(ws, app.ids[0])
            for i in range(6):
                await asyncio.sleep(0.1)
                await send(ws, "client.state", held=[], pointer={"x": 100 + i, "y": 5})
            await wait_for(lambda: 1 in s.stopped)
            assert len(planner.calls) == 1

    asyncio.run(run())


# ------------------------------------------------------- a step that fails


@pytest.mark.parametrize("error", [
    "open_not_found", "element_disabled", "stale_target", "no_target_app", "no acknowledgement",
    "bad_command: that element cannot take focus",
    "off_target_window: Mail is not in front, so keys would reach another app"])
def test_a_failed_step_is_planned_again(monkeypatch, error):
    async def run():
        async with task(monkeypatch, ['open "Notess"\npress return\n', 'open "Notes"\ndone "x"\n'],
                        errors={'open "Notess"': error}) as (ws, s, app, planner):
            await s.start("write a note about lunch")
            await ended(s)
            assert app.lines[:2] == ['open "Notess"', 'open "Notes"']  # nothing re-sent, the rest skipped
            assert app.codes == [] and "failed: " + error in told(planner, 1)
            assert ("may have run" in told(planner, 1)) is (error == "no acknowledgement")

    asyncio.run(run())


@pytest.mark.parametrize("error", ["no permission to post events (Accessibility)", "mode_unavailable",
                                   "guide_mode: Guide never acts", "bad_command: stopped by the user",
                                   "bad_command: drive needs consent"])
def test_a_lost_permission_or_mode_still_ends_the_task(monkeypatch, error):
    async def run():
        async with task(monkeypatch, ["click 1 1\n"], errors={"click 1 1": error}) as (ws, s, app, planner):
            await s.start("tick every box on the page")
            await ended(s)
            assert len(planner.calls) == 1 and app.codes == ["stopped"]

    asyncio.run(run())


def test_a_safety_denial_still_ends_the_task(monkeypatch):
    async def run():
        async with task(monkeypatch, ['type "sudo rm -rf /"\n']) as (ws, s, app, planner):
            await s.start("clean up")
            await ended(s)
            assert app.lines == [] and len(planner.calls) == 1 and app.codes == ["stopped"]

    asyncio.run(run())


@pytest.mark.parametrize("scripts", [
    ["click 1 1\n"],  # the same step
    ["click 1 1\n", "scroll 5 5 0 3\nclick 1 1\n"],  # with other steps between
    [f"click {i} 1\n" for i in range(1, 9)],  # a new one each time
])
def test_a_step_that_keeps_failing_ends_the_task(monkeypatch, scripts):
    async def run():
        errors = {f"click {i} 1": "element_disabled" for i in range(1, 9)}
        async with task(monkeypatch, (scripts * 12)[:12], errors=errors, max_turns=25) as (ws, s, app, planner):
            await s.start("tick every box on the page")
            await ended(s)
            # Four planner turns, then one question: what is left undone, and why.
            assert len(planner.calls) == 5 and app.codes == ["runaway"]
            assert "was stopped while it worked" in planner.calls[4]["messages"][0].content

    asyncio.run(run())


def test_reading_a_card_does_not_use_up_the_time(monkeypatch):
    async def run():
        async with task(monkeypatch, [SEND + '\ndone "x"\n'], risk=0.9, permissions=None,
                        max_seconds=0.6) as (ws, s, app, planner):
            await s.start("message Tom")
            await wait_for(lambda: app.cards)
            await asyncio.sleep(0.9)
            await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=True)
            await ended(s)
            assert SEND in app.lines and app.codes == []

    asyncio.run(run())


# --------------------------------------------------- long tasks and loops


def test_the_limits_leave_room_for_a_long_task():
    from freefall.brain import BrainConfig
    from freefall.config import Config

    for cfg in (Config(), BrainConfig()):
        assert (cfg.max_turns, cfg.max_actions, cfg.max_seconds) == (40, 150, 600.0)
    turns = [f"click {i} 1\nclick {i} 2\ntype \"row {i}\"\n" for i in range(20)] + ['done "x"\n']
    brain, provider, _, _ = live(*turns, max_turns=25)
    result = asyncio.run(brain.run("fill twenty rows"))
    assert result.status == "done" and len(provider.calls) == 21


@pytest.mark.parametrize("scripts, turns", [
    (["click 1 1\n"], 2),
    (["press tab\n", "press space\n"], 6),
    (["click 1 1\n", "click 2 2\n", "press escape\n"], 9),
    (["wait 1\n"], 6),
    (['note "thinking"\n'], 6),
    (["press tab\nclick 1 1\n" * 15], 2),  # all in one reply, which is cut first
])
def test_a_loop_is_ended_early(scripts, turns):
    brain, provider, backend, _ = live(*(scripts * 30)[:30], max_turns=25)
    result = asyncio.run(brain.run("tick the box"))
    assert result.status == "runaway" and len(provider.calls) == turns
    assert brain._actions <= 20


@pytest.mark.parametrize("again, times, moves, calls", [
    ("scroll 50 50 0 5", 9, True, 10), ("scroll 50 50 0 5", 9, False, 2),
    ("click 700 500\nscroll 50 50 0 5\nclick 9 9", 10, True, 11),  # the next page, ten times
    ("click 700 500", 14, True, 11),  # ... and no more
    ('click 700 500\ntype "hi"', 9, True, 4), ("press return", 9, True, 2), ("press cmd+return", 9, True, 2),
])
def test_the_same_turn_is_fine_only_while_the_screen_moves_and_nothing_is_sent(again, times, moves, calls):
    from freefall.types import Frame

    brain, provider, _, _ = live(*[again + "\n"] * times, 'done "x"\n', max_turns=25)
    run_it = brain.executor.execute

    async def execute(cmd, f):
        res = await run_it(cmd, f)
        if moves:
            await asyncio.sleep(0.002)
            brain.ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), changed=True, display=f.display))
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("read the page"))
    assert len(provider.calls) == calls
    assert result.status == ("done" if calls == times + 1 else "runaway")


@pytest.mark.parametrize("when", ["verify", "early"])
def test_an_early_done_does_not_swallow_a_correction(when):
    scripts = ['click 1 1\ndone "x"\n' if when == "verify" else "click 1 1\n"] + ['click 2 2\ndone "y"\n'] * 3
    brain, provider, backend, _ = live(*scripts, max_turns=6, early_done_threshold=0.8)
    judge, steered = brain._verify_done if when == "verify" else brain._early_done, []

    async def slow(*a):
        if not steered:
            steered.append(brain.steer("no, the second one"))
        return await judge(*a)

    setattr(brain, "_verify_done" if when == "verify" else "_early_done", slow)
    result = asyncio.run(brain.run("find the invoice"))
    assert result.status == "done" and len(clicks(backend)) == 2


@pytest.mark.parametrize("text, stops", [
    ("stop", True), ("cancel", True), ("stop it", True), ("Stop now!", True), ("please stop", True),
    ("don't stop", False), ("cancel my meeting", False), ("stop the music", False), ("stop Spotify", False)])
def test_only_a_plain_stop_typed_stops_the_task(monkeypatch, text, stops):
    async def run():
        async with task(monkeypatch, ["wait 400\n"], silent=["wait 400"]) as (ws, s, app, planner):
            await s.start("fill in the form")
            await wait_for(lambda: app.lines)
            await typed(ws, text)
            await asyncio.sleep(0.15)
            assert (1 in s.stopped) is stops

    asyncio.run(run())


def test_a_task_that_got_nowhere_says_what_is_unfinished(monkeypatch):
    async def run(title):
        async with task(monkeypatch, ["press tab\n"]) as (ws, s, app, planner):
            s.hands_free = lambda: True
            errors, emit = [], s.emit

            async def spy(kind, **data):
                if kind == "error":
                    errors.append(data["message"])
                await emit(kind, **data)

            s.emit = spy
            await s.start(title)
            await ended(s)
            return errors, app.said

    errors, said = asyncio.run(run("fill in the form"))
    assert errors == said == ["Not finished: fill in the form. It was repeating the same actions as the turn before."]
    assert "stop" not in asyncio.run(run("tick the box that says stop the emails"))[1][-1].lower()


def test_an_instant_command_has_its_own_short_limit_but_a_card_may_take_longer(monkeypatch):
    async def run(card):
        async with task(monkeypatch, [], silent=[] if card else ["press control+tab"], permissions=None) as (ws, s, app, _):
            s.INSTANT_MAX_S = 0.4
            if card:
                async def assess(self, cmd, *a):
                    return Verdict("confirm", "test")

                monkeypatch.setattr(SafetyGate, "assess", assess)
            await s.start("next tab")
            if card:
                await wait_for(lambda: app.cards)
                await asyncio.sleep(0.6)
                await send(ws, "confirm.reply", confirm_id=app.cards[0], approved=True)
            await ended(s, 2)
            assert s.deadline is None
            return app.codes, len(app.lines)

    assert asyncio.run(run(False)) == (["timeout"], 1)
    assert asyncio.run(run(True)) == ([], 1)


def test_a_long_typed_text_is_cut_in_the_history():
    from freefall.brain.prompt import build_context
    from freefall.types import Frame

    line = 'type "' + "word " * 200 + '" (denied: not confirmed)'
    text = build_context(task="t", frame=Frame(b"", 10, 10, 0), turn=1, max_turns=2, held="none",
                         confirmed=[line, "click 1 1 (ok)"], feedback=[])
    shown = next(x for x in text.splitlines() if x.startswith("Confirmed commands: "))
    assert len(shown) < 250 and "(denied: not confirmed); click 1 1 (ok)" in shown
