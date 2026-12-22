"""Callouts, element ink and the Guide coaching flow."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.brain import BrainConfig
from freefall.brain.loop import Brain
from freefall.brain.prompt import build_context, system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import GUIDE_VERBS, MUTATING, NORM1000, Command, LineParser, Rejected, parse_line
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import CALLOUT_STAY_MS, CALLOUT_TTL_MS, WireSink, callout_ttl_ms
from freefall.server.session import Session
from freefall.types import Frame

from test_guide import Recorder
from test_elements import FIELD, SEARCH, W, H, table
from test_server import frame


def test_callout_defaults_and_options():
    c = parse_line('callout 10 20 "Click Save to keep it"', width=W, height=H)
    assert isinstance(c, Command) and c.verb == "callout"
    assert c.args == dict(x=10, y=20, text="Click Save to keep it", size="medium", side="below", color="#4285ff")
    c = parse_line('callout 10 20 "Big" large above red', width=W, height=H)
    assert (c.args["size"], c.args["side"], c.args["color"]) == ("large", "above", "#e5484d")
    assert parse_line('callout 10 20 "x" #00ff00', width=W, height=H).args["color"] == "#00ff00"


@pytest.mark.parametrize("line", ['callout 10 20 "x" huge', "callout 10 20 unquoted", 'callout 9999 1 "x"',
                                  'callout 1 1 ""', 'callout 1 1 "' + "x" * 200 + '"'])
def test_bad_callouts_are_rejected(line):
    assert isinstance(parse_line(line, width=W, height=H), Rejected)


def test_callout_prose_is_ignored():
    assert parse_line("Callout the total in the report", width=W, height=H) is None


def test_element_ink_becomes_pixels():
    t = table(FIELD, SEARCH)
    h = parse_line("highlight #1", width=W, height=H, elements=t)
    assert h.raw == f"highlight {FIELD['x']} {FIELD['y']} {FIELD['w']} {FIELD['h']}" and h.source == "highlight #1"
    c = parse_line("circle #2", width=W, height=H, elements=t)
    assert c.verb == "circle" and c.args["x"] == SEARCH["x"] + SEARCH["w"] // 2
    co = parse_line('callout #1 "Type here" right', width=W, height=H, elements=t)
    assert co.verb == "callout" and (co.args["x"], co.args["side"]) == (FIELD["x"] + FIELD["w"], "right")
    assert isinstance(parse_line("highlight #9", width=W, height=H, elements=t), Rejected)
    assert isinstance(parse_line("circle #1", width=W, height=H), Rejected)  # no table


def test_element_ink_skips_grid_conversion():
    t = table(FIELD)
    lp = LineParser(width=W, height=H, space=NORM1000, elements=t)
    (h,) = lp.feed("highlight #1\n")
    assert (h.args["x"], h.args["w"]) == (FIELD["x"], FIELD["w"])


def test_callouts_show_and_never_act():
    assert "callout" in GUIDE_VERBS and "callout" not in MUTATING
    assert "callout X Y" in system_prompt(guide=True)
    assert "callout #N" in system_prompt(guide=True, elements=True)


def test_wire_sink_draws_callout_without_a_client_command():
    sent = []

    class S:
        mode, local = "guide", False

        class clock:
            @staticmethod
            def now():
                return 1.0

        def scripted_ok(self, mode):
            return True

        async def emit(self, kind, **data):
            sent.append((kind, data))

        async def request(self, *a, **k):  # pragma: no cover - must not be called
            raise AssertionError("callout reached the client as a command")

    sink = WireSink.__new__(WireSink)
    sink.s, sink.scripted = S(), False
    cmd = parse_line('callout 10 20 "Open Settings" small left green', width=W, height=H)
    res = asyncio.run(sink.execute(cmd, None))
    assert res.error is None
    kind, data = sent[0]
    assert kind == "ink.draw" and data["shape"] == "callout" and data["ttl_ms"] == CALLOUT_STAY_MS
    assert data["params"]["text"] == "Open Settings" and data["params"]["size"] == "small"
    assert data["params"]["side"] == "left" and data["color"] == "#22a06b"


# ------------------------------------------------------------- coaching


def coach_brain(script, *, wait_s=0.3):
    ring = FrameRing(8)
    ring.push(Frame(frame()[13:], W, H, 0.0), seq=1)
    rec = Recorder()
    brain = Brain(
        provider=FakeProvider(script=script), decider=None, ring=ring, executor=rec, gate=SafetyGate(None),
        clock=SessionClock(), printer=lambda _: None,
        config=BrainConfig(guide=True, coach=True, coach_wait_s=wait_s, dry_run=False, max_turns=2),
    )
    return brain, ring, rec


def test_coach_shows_next_step_after_the_user_acts():
    brain, ring, rec = coach_brain([
        'say "First open the File menu."\npoint 10 5 "File"\n',
        'say "Now pick Export."\ncallout 30 40 "Export saves a copy"\n',
        'done "exported"\n',
    ], wait_s=2.0)

    async def run():
        task = asyncio.create_task(brain.run("how do I export"))
        for seq in (2, 3):  # the user does each step: the screen changes
            while len(brain.provider.calls) < seq - 1:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            f = Frame(frame()[13:], W, H, brain.clock.now())
            f.changed = True
            ring.push(f, seq=seq)
        return await task

    result = asyncio.run(run())
    assert result.status == "done" and result.summary == "exported" and result.turns == 3
    assert 'callout 30 40 "Export saves a copy"' in rec.seen
    ctx = brain.provider.calls[1]["messages"][1].content
    assert "Coaching:" in ctx and "the user did something" in ctx


def test_coach_stops_when_the_user_does_nothing():
    brain, ring, rec = coach_brain(['say "Click File."\npoint 10 5\n'], wait_s=0.2)
    result = asyncio.run(brain.run("how do I export"))
    assert result.status == "done" and result.turns == 1 and result.summary == "Click File."


def test_coach_note_only_in_coaching():
    f = Frame(b"", W, H, 0)
    base = dict(task="x", frame=f, turn=1, max_turns=3, held="none", confirmed=[], feedback=[], guide=True)
    assert "Coaching:" in build_context(**base, coach=True)
    assert "Coaching:" not in build_context(**base)


def test_coach_sees_a_step_done_before_the_turn_ends():
    # The user acts while the turn is still streaming (right after the point
    # line): that change counts, with no further change needed.
    brain, ring, rec = coach_brain([
        'say "Open the File menu."\npoint 10 5 "File"\n',
        'done "shown"\n',
    ], wait_s=0.5)
    execute = rec.execute

    async def acting(cmd, fr):
        res = await execute(cmd, fr)
        if cmd.verb == "point_at":
            # Just after the step was shown (Windows' clock can tick in 15 ms
            # steps, so the time is set rather than read).
            f = Frame(frame()[13:], W, H, brain._shown_t + 0.001)
            f.changed = True
            ring.push(f, seq=2)
        return res

    rec.execute = acting
    result = asyncio.run(brain.run("how do I export"))
    assert result.status == "done" and result.summary == "shown" and result.turns == 2


def test_stale_callout_is_not_drawn(monkeypatch):
    import freefall.server.dispatch as dispatch

    sent = []

    class S:
        mode, local = "guide", False
        ring = FrameRing(2)

        class clock:
            @staticmethod
            def now():
                return 9.0

        def scripted_ok(self, mode):
            return True

        async def emit(self, kind, **data):
            sent.append((kind, data))

    monkeypatch.setattr(dispatch, "stale", lambda *a: True)
    sink = WireSink.__new__(WireSink)
    sink.s, sink.scripted = S(), False
    cmd = parse_line('callout 10 20 "Open Settings"', width=W, height=H)
    res = asyncio.run(sink.execute(cmd, Frame(frame()[13:], W, H, 0.0)))
    assert res.error == "stale_target" and sent == []


def test_callout_stays_until_cleared_unless_turned_off():
    class Cfg:
        notes_stay = True

    assert callout_ttl_ms(Cfg()) == CALLOUT_STAY_MS >= 3_600_000
    assert callout_ttl_ms(None) == CALLOUT_STAY_MS  # the default
    Cfg.notes_stay = False
    assert callout_ttl_ms(Cfg()) == CALLOUT_TTL_MS
    assert Config().notes_stay is True


@pytest.mark.parametrize("mode,stay,cleared", [("guide", True, 1), ("guide", False, 0), ("background", True, 0)])
def test_a_new_guide_question_clears_the_last_marks(mode, stay, cleared):
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder="", notes_stay=stay))
        s.mode = mode
        s.emit = AsyncMock()

        class Broken:  # the clear comes before the planner is asked anything
            cfg = None

            def __getattr__(self, name):
                raise RuntimeError("planner reached")

        t = s.tasks.add("where is the search box", activate=True)
        try:
            await s.plan(Broken(), t)
        except RuntimeError:
            pass
        return [c for c in s.emit.await_args_list if c.args[0] == "ink.draw"]

    sent = asyncio.run(run())
    assert len(sent) == cleared
    if cleared:
        assert sent[0].kwargs == {"shape": "clear", "params": {}}


@pytest.mark.parametrize("stay", [True, False])
def test_the_app_is_told_whether_notes_stay(stay):
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder="", notes_stay=stay))
        s.emit = AsyncMock()
        await s.create({})
        return s.emit.await_args_list

    created = [c for c in asyncio.run(run()) if c.args[0] == "session.created"]
    assert created and created[0].kwargs["notes_stay"] is stay
