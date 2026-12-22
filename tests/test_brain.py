import asyncio

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig, timing_table
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def make(script, decider=None, delay=0.0, **cfg):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=delay)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 3, **cfg}),
        printer=lambda msg: None,
    )
    return brain, provider, backend, decider


def test_commands_dispatch_while_model_is_still_streaming():
    script = "click 10 10\n" + "x" * 200 + "\ndone \"ok\"\n"
    brain, provider, backend, _ = make(script, delay=0.005)
    result = asyncio.run(brain.run("test"))
    assert result.status == "done"
    first = result.timings[0]
    # The click was dispatched long before the provider finished streaming.
    assert first.dispatched_t is not None
    assert provider.timing.done_at is not None
    assert brain.clock.from_mono(provider.timing.done_at) - first.dispatched_t > 0.1
    assert [e.kind for e in backend.posted][:3] == ["mouse_move", "mouse_down", "mouse_up"]


def test_lines_after_done_never_run():
    brain, provider, backend, _ = make('click 10 10\ndone "ok"\nclick 20 20\ntype "late"\n')
    result = asyncio.run(brain.run("test"))
    assert result.status == "done" and result.commands == 2
    assert [t.command for t in result.timings] == ["click 10 10", 'done "ok"']
    assert [e.kind for e in backend.posted].count("mouse_down") == 1
    assert not any(e.kind == "unicode" for e in backend.posted)


def test_cancelled_run_releases_held_input():
    brain, provider, backend, _ = make("hold shift\n" + "x" * 2000 + "\n", delay=0.01)

    async def go():
        task = asyncio.create_task(brain.run("t"))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if brain.executor.held.keys:
                break
        assert brain.executor.held.keys == ["shift"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert brain.executor.held.keys == []
    assert [(e.kind, e.key) for e in backend.posted][-1] == ("key_up", "shift")


def test_context_carries_held_modifiers_and_confirmed_commands():
    scripts = ["hold shift\nclick 5 5\n", 'release shift\ndone "ok"\n']
    brain, provider, backend, _ = make(scripts)
    result = asyncio.run(brain.run("select things"))
    assert result.status == "done" and result.turns == 2
    second_ctx = provider.calls[1]["messages"][1].content
    assert "Held modifiers: shift" in second_ctx
    # Held keys no longer need a confirmation: only sends, deletes, payments, credentials do.
    assert "click 5 5 (ok, simulated" in second_ctx and "would ask user" not in second_ctx
    assert "Mode: dry-run" in second_ctx
    assert brain.executor.held.describe() == "none"


def test_rejected_lines_feed_back_and_risky_commands_are_flagged():
    scripts = ["click 99999 1\n", 'type "pay now"\ndone "x"\n']
    decider = FakeDecider({"risk": 4})
    brain, provider, backend, _ = make(scripts, decider=decider)
    result = asyncio.run(brain.run("t"))
    ctx2 = provider.calls[1]["messages"][1].content
    assert "rejected 'click 99999 1'" in ctx2
    typed = [t for t in result.timings if t.command.startswith("type")][0]
    assert typed.extra["verdict"] == "confirm" and typed.extra["risk"] == 1.0
    assert typed.extra["reason"].startswith("risk ")  # which rule fired, logged with the verdict
    assert "risk" in decider.calls[0]["questions"]


def test_live_mode_denies_unconfirmed_risky_action():
    brain, provider, backend, _ = make(['type "delete everything"\ndone "x"\n'], decider=FakeDecider({"risk": 4}))
    brain.cfg.dry_run = False
    brain.gate.live = True  # no confirm callback -> deny
    result = asyncio.run(brain.run("t"))
    assert backend.posted == []
    assert result.timings[0].extra["verdict"] == "deny"


def test_kill_switch_stops_run():
    brain, provider, backend, _ = make(["click 1 1\n" * 50], delay=0.01)

    async def go():
        async def kill():
            await asyncio.sleep(0.05)
            brain.killswitch.trigger("test")

        killer = asyncio.create_task(kill())  # keep a reference: the loop holds tasks weakly
        result = await brain.run("t")
        await killer
        return result

    result = asyncio.run(go())
    assert result.status == "stopped"
    assert len(result.timings) < 50


def test_step_done_verification_and_timing_table():
    brain, provider, backend, decider = make(['done "finished"\n'])
    result = asyncio.run(brain.run("t"))
    assert result.summary == "finished"
    assert any("step_done" in c["questions"] for c in decider.calls)
    table = timing_table(result.timings)
    assert "obs" in table and "done" in table


def test_no_commands_produces_feedback():
    brain, provider, backend, _ = make(["I think I should click.\n", 'done "ok"\n'])
    asyncio.run(brain.run("t"))
    assert "no valid command lines" in provider.calls[1]["messages"][1].content


def test_note_and_task_commands_update_store():
    brain, provider, backend, _ = make(['note "the button is blue"\ntask add "second job"\ndone "ok"\n'])
    asyncio.run(brain.run("first job"))
    titles = [t.title for t in brain.tasks.list()]
    assert titles == ["first job", "second job"]
    assert brain.tasks.notes() == ["the button is blue"]


def test_done_with_low_step_done_is_unverified_in_dry_run():
    brain, provider, backend, _ = make(['done "searched"\n'], decider=FakeDecider({"risk": 0, "step_done": 0.0}))
    result = asyncio.run(brain.run("t"))
    assert result.status == "unverified" and result.verified_p == 0.0
    assert "step_done p=0.00" in result.error and "dry-run" in result.error
    assert len(provider.calls) == 1


def clicks(backend):
    return [e for e in backend.posted if e.kind == "mouse_down"]


def test_early_step_done_ends_task_before_the_next_turn_acts():
    # The model would click again; step_done already sees the task complete.
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.9}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.verified_p == 0.9 and result.turns == 1
    assert "step_done" in result.summary
    # The second turn streamed (overlapped) but its click was held, then dropped.
    assert len(provider.calls) == 2
    assert len(clicks(backend)) == 1
    assert [t.command for t in result.timings] == ["click 10 10"]


def test_early_step_done_below_threshold_lets_the_turn_act():
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.6}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.turns == 2 and result.summary == "x"
    assert len(clicks(backend)) == 2


def test_early_step_done_is_off_in_dry_run_and_when_disabled():
    scripts = ["click 10 10\n", 'done "x"\n']
    for dry, thr in ((True, 0.8), (False, None)):
        brain, provider, backend, decider = make(scripts, app_response_timeout_s=0.05, early_done_threshold=thr)
        brain.cfg.dry_run = dry
        result = asyncio.run(brain.run("t"))
        assert result.turns == 2 and result.summary == "x"


def test_small_changes_never_trigger_needs_replan():
    brain, *_ = make(["done \"x\"\n"])
    f = Frame(b"", 1000, 500, 0.0)
    f.meta["changed_rect"] = []
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 50, 50]
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 400, 300]
    assert not brain._small_change(f)
    del f.meta["changed_rect"]
    assert not brain._small_change(f)


def test_a_new_window_is_never_a_small_change():
    brain, *_ = make(["done \"x\"\n"])
    base = Frame(b"", 1000, 500, 0.0)
    base.meta["windows"] = 1
    f = Frame(b"", 1000, 500, 1.0)
    f.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert brain._small_change(f, base)
    f.meta["windows"] = 2  # a small dialog opened
    assert not brain._small_change(f, base)
    g = Frame(b"", 1000, 560, 1.0)  # the captured area grew
    g.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert not brain._small_change(g, base)


def test_done_with_low_step_done_keeps_going_in_live_mode():
    scripts = ['done "too early"\n', 'done "really done"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=2)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert len(provider.calls) == 2
    assert "not done yet" in provider.calls[1]["messages"][1].content
    assert result.status == "unverified" and "not repeating" in result.error


def test_a_rejected_done_is_retried_once_and_the_text_is_never_typed_again():
    """Overnight Mac test: open/type/press/done ran 6 times in 12 s (the keys
    went to another app, so the verifier kept saying not done). After one
    retry the task ends instead of typing the same text again."""
    batch = 'click 10 10\ntype "12+30="\ndone "typed it"\n'
    brain, provider, backend, _ = make([batch] * 6, decider=FakeDecider({"risk": 0, "step_done": 0.1}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None)
    result = asyncio.run(brain.run("type 12 plus 30 in the calculator"))
    # The text is typed once: the second time it is refused, and the task ends unconfirmed.
    assert len(provider.calls) == 2 and typed_texts(brain) == 1
    assert result.status == "unverified"
    assert "Do not run the same lines again" in provider.calls[1]["messages"][1].content


def test_a_second_rejected_done_ends_the_task():
    turns = [f'click {10 + t} 10\ndone "typed it"\n' for t in range(6)]
    brain, provider, backend, _ = make(turns, decider=FakeDecider({"risk": 0, "step_done": 0.1}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None)
    result = asyncio.run(brain.run("type 12 plus 30"))
    assert len(provider.calls) == 2 and result.status == "unverified" and "not repeating" in result.error


def test_step_done_timeout_does_not_report_success_or_repeat_an_action():
    class TimeoutDecider(FakeDecider):
        async def decide(self, questions, **kwargs):
            if questions[0].name == "step_done":
                raise TimeoutError("offline test")
            return await super().decide(questions, **kwargs)

    brain, provider, backend, _ = make(
        'click 10 10\ndone "selected"\n', decider=TimeoutDecider({"risk": 0}),
        dry_run=False, app_response_timeout_s=0.01,
    )
    result = asyncio.run(brain.run("select the row"))
    assert result.status == "unverified" and result.verified_p is None
    assert result.summary == "selected" and "step_done" in result.error
    assert len(provider.calls) == 1 and len(clicks(backend)) == 1


def test_missing_step_done_probability_is_unverified():
    from freefall.decide.base import Answer

    class NoProbability(FakeDecider):
        async def decide(self, questions, **kwargs):
            return [Answer("step_done", "predicate")]

    brain, *_ = make('done "ready"\n', decider=NoProbability(), dry_run=False)
    result = asyncio.run(brain.run("check the label"))
    assert result.status == "unverified" and result.verified_p is None


def test_missing_verifier_preserves_dry_run_and_explicit_opt_out():
    for options in ({"dry_run": True}, {"dry_run": False, "verify_done": False}):
        brain, *_ = make('done "ready"\n', **options)
        brain.decider = None
        result = asyncio.run(brain.run("check the label"))
        assert result.status == "done" and result.verified_p is None


def test_a_question_to_the_user_ends_the_run_instead_of_asking_again():
    """#94: the prompt says "If you need the user, use say". A turn that only
    asks must hand over to the user, not start another turn on the same
    screen and ask the same question again until max_turns."""
    question = 'say "Should I search YouTube or Google?"\n'
    brain, provider, backend, _ = make(question, max_turns=6, dry_run=False, app_response_timeout_s=0.01)
    result = asyncio.run(brain.run("search for news"))
    assert result.status == "asked" and result.turns == 1
    assert result.summary == "Should I search YouTube or Google?"
    assert len(provider.calls) == 1


def test_saying_while_acting_or_waiting_is_not_a_question():
    # Narration with an action, or with a wait for the page, keeps the run going.
    for turn in ('say "Opening Chrome"\npress cmd+space\n', 'say "Waiting for the page"\nwait 100\n'):
        brain, provider, _, _ = make([turn, 'done "ok"\n'], dry_run=False, app_response_timeout_s=0.01,
                                     early_done_threshold=None)
        result = asyncio.run(brain.run("open chrome"))
        assert result.status == "done" and result.turns == 2, turn


def test_a_question_after_some_work_still_hands_over():
    scripts = ["click 10 10\n", 'note "two results"\nsay "Which of the two results do you want?"\n']
    brain, provider, _, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=6,
                                 dry_run=False, app_response_timeout_s=0.01)
    result = asyncio.run(brain.run("open the result"))
    assert result.status == "asked" and result.turns == 2 and len(provider.calls) == 2


def test_the_same_click_too_often_in_a_row_is_refused():
    script = "click 10 10\n" * 5 + 'done "ok"\n'
    brain, provider, backend, _ = make(script, max_repeats=3)
    result = asyncio.run(brain.run("test"))
    verdicts = [t.extra.get("verdict") for t in result.timings[:5]]
    assert verdicts == ["allow", "allow", "deny", "deny", "deny"]
    assert result.timings[2].extra["reason"] == "same spot 3 times on one screenshot"
    assert [e.kind for e in backend.posted].count("mouse_down") == 2
    assert any("Try another way" in f for f in brain.feedback)


def test_other_actions_reset_the_repeat_count_and_zero_turns_it_off():
    script = "click 10 10\nclick 10 10\nscroll 10 10 0 3\nclick 10 10\nclick 10 10\npress down\nclick 10 10\n" + 'done "ok"\n'
    brain, _, backend, _ = make(script, max_repeats=2)
    asyncio.run(brain.run("test"))
    assert [e.kind for e in backend.posted].count("mouse_down") == 5
    brain, _, backend, _ = make("click 10 10\n" * 6 + 'done "ok"\n', max_repeats=0)
    asyncio.run(brain.run("test"))
    assert [e.kind for e in backend.posted].count("mouse_down") == 6


def test_press_number_repeat_compares_the_element_not_the_number():
    # Each frame's table is numbered afresh: #1 on the next dialog page is
    # another button, so it does not count as the same click.
    from freefall.commands import Command
    from freefall.elements import ElementTable

    brain, _, _, _ = make('done "ok"\n', max_repeats=2)

    def table(name):
        return ElementTable("t", 1, 100, 100, {1: {"role": "AXButton", "title": name, "x": 10, "y": 10, "w": 20,
                                                   "h": 10}})

    press = Command("el_press", {"el": 1, "table": "t"}, "press #1", 0)
    for name in ("Next", "Continue", "Install", "Agree"):
        brain.table = table(name)
        assert brain._repeat_check(press) == "", name
    brain.table = table("Agree")
    assert brain._repeat_check(press) == ""
    assert brain._repeat_check(press) == "same click 3 times in a row"


def test_this_and_that_grounding_does_not_hold_up_the_first_turn():
    # The decider's pick of "this" is slow; the planner starts at once with
    # the elements under the cursor, and the pick arrives as a later hint.
    import time

    from freefall.act.ax import AXElement

    class SlowTarget(FakeDecider):
        async def decide(self, questions, **kw):
            if any(q.name == "target" for q in questions):
                await asyncio.sleep(0.2)
            return await super().decide(questions, **kw)

    decider = SlowTarget({"risk": 0, "step_done": 0.9, "target": "Button 'Send'"})
    brain, provider, _, _ = make('note "' + "x" * 100 + '"\ndone "ok"\n', decider=decider, delay=0.02)
    brain.cursor = lambda: (5.0, 5.0)
    brain.ax_chain = lambda x, y: [AXElement("AXButton", "Send", w=10, h=10), AXElement("AXGroup", "Toolbar")]
    t0 = time.monotonic()
    first_call = []
    orig = provider.stream

    def stream(messages, **kw):
        first_call.append(time.monotonic() - t0)
        return orig(messages, **kw)

    provider.stream = stream
    asyncio.run(brain.run("click this"))
    assert first_call and first_call[0] < 0.15
    prompt = provider.calls[0]["messages"][-1].content
    assert "Elements under the cursor" in prompt and "Button 'Send'" in prompt
    assert any(h.startswith("User most likely means: Button 'Send'") for h in brain.hints)


def test_focus_shift_stops_a_stale_plan_without_asking_a_model():
    brain, *_ = make(["done \"x\"\n"])
    base = Frame(b"", 1000, 500, 0.0)
    base.meta["windows"] = 1
    f = Frame(b"", 1000, 500, 1.0)
    f.meta["windows"] = 1
    assert brain._focus_shift(f, base, None) is None
    f.meta["windows"] = 2
    assert brain._focus_shift(f, base, None) == "a window opened"
    f.meta["windows"] = 1
    brain.frontmost_app = lambda: "SecurityAgent"
    assert "SecurityAgent" in brain._focus_shift(f, base, "Safari")
    assert brain._focus_shift(f, base, "SecurityAgent") is None



def test_a_dialog_opening_mid_stream_skips_the_rest_of_the_turn():
    # Planner is slow: the first click runs, then a window opens on its own
    # (more than 1 s after our click). The second click must not run.
    script = "click 10 10\n" + "      " * 30 + "click 20 20\n"
    decider = FakeDecider({"risk": 0, "step_done": 0.0, "needs_replan": 0.0})
    brain, provider, backend, _ = make([script], decider=decider, delay=0.05, app_response_timeout_s=0.05,
                                       replan_check=True, max_turns=1)
    brain.cfg.dry_run = False
    brain.ring.newest().meta["windows"] = 1

    async def go():
        async def dialog():
            await asyncio.sleep(1.3)
            f = Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), display=DISPLAY)
            f.meta["windows"] = 2
            brain.ring.push(f)
        t = asyncio.create_task(dialog())
        await brain.run("t")
        await t
    asyncio.run(go())
    assert len(clicks(backend)) == 1
    assert any("a window opened" in f for f in brain.feedback) or any(
        "a window opened" in m.content for c in provider.calls for m in c["messages"])


def test_the_same_failure_twice_tells_the_planner_to_stop_that_strategy():
    brain, *_ = make(['done "x"\n'])
    from freefall.commands import parse_line
    cmd = parse_line("click 10 10")
    assert brain._dead_end(cmd, "stale_target") == ""
    hint = brain._dead_end(cmd, "stale_target")
    assert "2 times" in hint and "do not repeat" in hint and "#N" in hint
    assert brain._dead_end(cmd, "no acknowledgement") == ""  # another reason starts its own count


def test_runaway_cap_ends_a_task_after_max_actions():
    """Mac test: "quit Calculator" went to the planner and sent about 56
    clicks and keys in 50 s. A task now ends after max_actions."""
    turns = ["".join(f"click {10 + i} {10 + t} \n" for i in range(8)) for t in range(6)]
    brain, provider, backend, _ = make(turns, decider=FakeDecider({"risk": 0, "step_done": 0.1}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None, max_actions=20)
    result = asyncio.run(brain.run("quit calculator"))
    assert result.status == "runaway" and "20 actions" in result.error
    assert len(clicks(backend)) == 20


def typed_texts(brain):
    return sum(c.startswith("type ") and "(ok" in c for c in brain.confirmed)


def test_a_turn_that_repeats_the_last_one_ends_the_task():
    batch = 'click 10 10\ntype "12+30="\npress return\n'
    brain, provider, backend, _ = make([batch] * 6, decider=FakeDecider({"risk": 0, "step_done": 0.1}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None)
    result = asyncio.run(brain.run("type 12 plus 30"))
    assert result.status == "runaway" and "same actions" in result.error
    assert len(provider.calls) == 4 and typed_texts(brain) == 1


def test_typing_the_same_again_is_refused_and_the_task_goes_on():
    """Bench: the page had not loaded yet, so the planner typed the address
    again and the task ended there."""
    batch = 'press cmd+a\ntype "play2048.co\\n"\n'
    turns = [batch, batch + "press return\n", 'click 10 10\n', 'done "x"\n']
    brain, provider, backend, _ = make(turns, decider=FakeDecider({"risk": 0, "step_done": 0.9}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None)
    result = asyncio.run(brain.run("open the game"))
    assert result.status == "done" and typed_texts(brain) == 1 and len(clicks(backend)) == 1
    assert not any(c.startswith("press return (ok") for c in brain.confirmed)  # nor the rest of that turn
    assert "did exactly this" in provider.calls[2]["messages"][1].content


def test_the_same_text_is_typed_again_when_the_user_asks_or_the_steps_differ():
    batch = 'press tab\ntype "yes"\n'
    turns = [batch, "press down\n" + batch, 'done "x"\n']
    brain, _, _, _ = make(turns, decider=FakeDecider({"risk": 0, "step_done": 0.9}), max_turns=6, dry_run=False,
                          app_response_timeout_s=0.01, early_done_threshold=None)
    assert asyncio.run(brain.run("fill it in")).status == "done" and typed_texts(brain) == 2
    brain._last_turn = ['press tab', 'type "yes"']
    brain.steer("once more")
    assert brain._last_turn == []


def test_a_retry_after_a_failed_step_is_not_a_runaway():
    """Mac test: open Safari + a click refused as stale, then the same two
    again, ended the task as "runaway" after three actions."""
    from freefall.act.executor import ExecResult

    batch = 'open "Safari"\nclick 10 10\n'
    brain, provider, backend, _ = make([batch] * 3 + ['done "x"\n'], decider=FakeDecider({"risk": 0, "step_done": 0.1}),
                                       max_turns=6, dry_run=False, app_response_timeout_s=0.01,
                                       early_done_threshold=None)
    real = brain.executor.execute
    failed = []

    async def execute(cmd, frame):
        if cmd.verb == "click" and not failed:
            failed.append(cmd)
            return ExecResult(cmd, error="stale_target")
        return await real(cmd, frame)

    brain.executor.execute = execute
    result = asyncio.run(brain.run("search the web in Safari"))
    # Turn 2 retries the failed click; turn 3 repeats a turn that worked: that one ends it.
    assert result.status == "runaway" and len(provider.calls) == 3


def test_open_is_skipped_when_that_app_is_already_in_front():
    """Mac test: the planner sent open "Safari" before every step."""
    brain, provider, backend, _ = make(['open "Safari"\nclick 10 10\ndone "x"\n'], dry_run=False,
                                       app_response_timeout_s=0.01, early_done_threshold=None)
    brain.frontmost_app = lambda: "Safari"
    sent = []
    real = brain.executor.execute

    async def execute(cmd, frame):
        sent.append(cmd.verb)
        return await real(cmd, frame)

    brain.executor.execute = execute
    asyncio.run(brain.run("search the web in Safari"))
    assert "open" not in sent and "click" in sent
    assert any("already open and in front" in c for c in brain.confirmed)


def test_open_still_runs_when_another_app_is_in_front():
    from freefall.brain.loop import Brain as B

    brain, *_ = make(['done "x"\n'])
    for front, name, skip in [("Finder", "Safari", False), ("TextEdit", "Safari", False),
                              ("Google Chrome", "Chrome", True), ("Safari", "safari.app", True), (None, "Safari", False)]:
        brain.frontmost_app = lambda f=front: f
        assert B._already_in_front(brain, name) is skip, (front, name)


@pytest.mark.parametrize("task, only", [
    ("Can you confirm like is it a under budget?", True), ("okay, what is the total?", True), ("is it saved?", True),
    ("can you open Safari?", False), ("what is the total", False), ("is it saved?\nWhile you were working the user added: x", False),
    ("rename it to what?", False)])
def test_an_answer_to_a_question_is_judged_by_its_words_not_the_screen(task, only):
    from freefall.brain.loop import ANSWERED, asks_only

    assert asks_only(task) is only
    brain, _, _, _ = make(['done "No, it is over by 5,291."\n'], dry_run=False, app_response_timeout_s=0.01)
    decide, asked = brain.decider.decide, []

    async def spy(questions, **kw):
        asked.extend(q.instructions for q in questions if q.name == "step_done")
        return await decide(questions, **kw)

    brain.decider.decide = spy
    assert asyncio.run(brain.run(task)).status == "done"
    assert (asked == [ANSWERED]) is only
