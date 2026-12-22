"""Full access, like Skydive, pauses a few seconds before a send or a delete
of its own: it says so, then goes ahead unless the user cancels in time."""
import asyncio
from types import SimpleNamespace

from freefall.commands import parse_line
from freefall.config import Config
from freefall.safety.gate import SafetyGate, Verdict
from freefall.server.dispatch import WireGate
from freefall.server.session import Session


def click():
    return parse_line("click 10 10", width=100, height=100)


def confirm(*kinds, reason="risk 0.90 >= 0.6"):
    return Verdict("confirm", reason, 0.9, kinds=tuple(kinds))


def test_full_access_marks_sends_and_own_deletes_for_review_only():
    g = SafetyGate(None, live=False, full_access=True, frontmost=lambda: "Mail")
    v = g.ordered_verdict(click(), confirm("sends a message or posts"))
    assert v.action == "allow" and v.review
    assert not g.ordered_verdict(click(), confirm("enters credentials")).review
    assert not g.ordered_verdict(click(), confirm(reason="multiline text presses Return")).review
    # Money still asks; nothing to review.
    assert g.ordered_verdict(click(), confirm("pays or buys")).action == "confirm"
    # Default mode asks, it does not pause.
    d = SafetyGate(None, live=False, frontmost=lambda: "Mail")
    v = d.ordered_verdict(click(), confirm("sends a message or posts"))
    assert v.action == "confirm" and not v.review


def test_kinds_come_from_the_action_when_a_rule_asked():
    g = SafetyGate(None, live=False, full_access=True, frontmost=lambda: "Mail")
    send = parse_line('type "reply sent from my Mac"', width=100, height=100)
    v = g.ordered_verdict(send, Verdict("confirm", "multiline text presses Return"))
    assert v.action == "allow" and v.review and "sends a message or posts" in v.kinds


def gate_with_review(answer):
    calls = []

    async def review(cmd, v):
        calls.append(cmd.verb)
        return answer

    g = SafetyGate(None, live=True, full_access=True, frontmost=lambda: "Mail", review=review)
    return g, calls


def test_settle_runs_the_review_and_a_cancel_denies():
    async def run():
        g, calls = gate_with_review(True)
        v = await g.settle(click(), Verdict("allow", "x", review=True))
        assert v.action == "allow" and calls == ["click"]
        g, calls = gate_with_review(False)
        v = await g.settle(click(), Verdict("allow", "x", review=True))
        assert v.action == "deny" and "review pause" in v.reason
        # Nothing to review: the callback is not called.
        g, calls = gate_with_review(False)
        assert (await g.settle(click(), Verdict("allow"))).action == "allow" and calls == []

    asyncio.run(run())


def test_dry_run_never_pauses():
    async def run():
        calls = []

        async def review(cmd, v):
            calls.append(1)
            return False

        g = SafetyGate(None, live=False, full_access=True, review=review)
        assert (await g.settle(click(), Verdict("allow", review=True))).action == "allow" and calls == []

    asyncio.run(run())


def session(pause=0.2):
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", review_pause_s=pause))
    events = []

    async def emit(kind, **data):
        events.append((kind, data))

    s.emit = emit
    return s, events


def sends():
    return Verdict("allow", "full access", kinds=("sends a message or posts",), review=True)


def test_wire_gate_says_it_then_goes_ahead():
    async def run():
        s, events = session(0.15)
        g = WireGate(s, None)
        t0 = asyncio.get_running_loop().time()
        assert await g.pause_for_review(click(), sends()) is True
        assert asyncio.get_running_loop().time() - t0 >= 0.14
        says = [d["text"] for k, d in events if k == "say"]
        assert says == ["Sending in 1 second."]
        labels = [d["label"] for k, d in events if k == "computer.label.updated"]
        assert labels[0] == "Sending in 1 s" and labels[-1] == "Working"
        assert s.review_cancel is None

    asyncio.run(run())


def test_the_announcement_never_says_stop():
    # Hands free, Freefall hears its own voice: a short line with "stop" in
    # it would stop the task it is announcing.
    async def run():
        for pause in (1, 3, 10):
            s, events = session(pause)
            s.cfg.review_pause_s = 0.01
            g = WireGate(s, None)
            await g.pause_for_review(click(), sends())
            for k, d in events:
                if k == "say":
                    assert not set(d["text"].lower().replace(".", "").split()) & Session.STOP_WORDS

    asyncio.run(run())


def test_wait_heard_hands_free_cancels_just_that_step():
    async def run():
        s, events = session(2.0)
        g = WireGate(s, None)
        review = asyncio.ensure_future(g.pause_for_review(click(), sends()))
        await asyncio.sleep(0.05)
        r = await s.hear("wait, no")
        assert r["heard"] == "cancel"
        assert await asyncio.wait_for(review, 1) is False
        assert ("say", {"text": "Okay, I won't."}) in events

    asyncio.run(run())


def test_stopping_the_task_cancels_the_pause_and_the_step():
    async def run():
        s, _ = session(5.0)
        g = WireGate(s, None)
        g.live = True
        g.review = g.pause_for_review
        task = asyncio.ensure_future(g.settle(click(), sends()))
        await asyncio.sleep(0.05)
        task.cancel()  # Session.stop cancels the job running the brain
        try:
            await task
            raise AssertionError("the step went ahead")
        except asyncio.CancelledError:
            pass
        assert s.review_cancel is None

    asyncio.run(run())


def test_zero_turns_the_pause_off():
    async def run():
        s, events = session(0)
        assert await WireGate(s, None).pause_for_review(click(), sends()) is True
        assert events == []

    asyncio.run(run())


def test_a_repo_config_cannot_turn_the_pause_off():
    from freefall.config import CWD_CONFIG_UNTRUSTED

    assert "review_pause_s" in CWD_CONFIG_UNTRUSTED
    assert SimpleNamespace(**{"review_pause_s": Config().review_pause_s}).review_pause_s == 3.0


def test_end_to_end_the_send_waits_for_the_pause_and_wait_cancels_it(monkeypatch):
    import json

    from test_server import ack, client

    async def risky(self, cmd, frame, context):
        return 0.9, 1.0, "test"

    monkeypatch.setattr(SafetyGate, "risk", risky)

    async def events_until_commands(ws):
        seen = []
        async with asyncio.timeout(3):
            while True:
                ev = json.loads(await ws.recv())
                seen.append((ev["type"], ev["data"]))
                if ev["type"] == "computer.commands":
                    return seen

    async def run():
        async with client("background", permissions="full_access") as (ws, s):
            s.cfg.review_pause_s = 0.3
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            work = asyncio.create_task(s.call("act", lines=['type "Sent from Freefall"']))
            seen = await events_until_commands(ws)
            assert loop.time() - t0 >= 0.29  # held for the pause
            assert ("say", {"text": "Sending in 1 second."}) in seen
            assert not any(k == "confirm.request" for k, _ in seen)  # not a question
            await ack(ws, seen[-1][1]["cmds"][0])
            assert (await work) == ['type "Sent from Freefall" (ok)']

            s.cfg.review_pause_s = 2.0
            work = asyncio.create_task(s.call("act", lines=['type "Sent again"']))
            async with asyncio.timeout(3):
                while s.review_cancel is None:
                    await asyncio.sleep(0.01)
            assert (await s.hear("wait"))["heard"] == "cancel"
            result = await asyncio.wait_for(work, 3)
            assert result == ['type "Sent again" (denied: risk 0.90 >= 0.6 (full access) (the user cancelled it in the review pause: do not try it again))']

    asyncio.run(run())


def test_the_app_sets_the_pause_through_the_environment(monkeypatch):
    # Settings > Safety > Countdown (BrainLaunch.reviewPauseEnv in the app).
    from freefall.config import load_config

    monkeypatch.setenv("FREEFALL_REVIEW_PAUSE_S", "7")
    assert load_config().review_pause_s == 7.0
