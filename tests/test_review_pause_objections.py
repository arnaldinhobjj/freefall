"""During the countdown before a send ("Sending in 3 seconds"), nothing the
user says or types against it may come too late or go unnoticed."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from test_live import silence, tone
from test_live_local import SaysProvider
from test_server import send
from test_task_flow import SEND, task, typed, wait_for

from freefall.live.addressee import Addressee
from freefall.live.local import LocalLiveBackend


@asynccontextmanager
async def counting(monkeypatch, secs):
    """A task whose send is counting down."""
    async with task(monkeypatch, [SEND + "\n", 'done "x"\n'], risk=0.9, review_pause_s=secs) as (ws, s, app, _):
        await s.start("message Tom")
        await wait_for(lambda: s.review_cancel is not None)
        yield ws, s, app


SPOKEN = [
    "never mind", "nevermind", "forget it", "scratch that", "leave it", "hold off", "hold up", "pause", "undo",
    "wrong person", "that's wrong", "let me check first", "can't", "espera", "pas encore", "one second",
    "I changed my mind", "abort", "enough", "later", "okay never mind", "it should be Paulo", "no", "wait a second",
    "Freefall, never mind", "Freefall, forget it", "Freefall, hold off", "Freefall, wrong person",
    "Freefall, let me check first", "Freefall, one second", "Freefall, leave it", "Freefall, I changed my mind",
    "Freefall, it should be Paulo",
]


@pytest.mark.parametrize("text", SPOKEN)
def test_anything_said_against_it_holds_the_send(monkeypatch, text):
    async def run():
        async with counting(monkeypatch, 0.4) as (_, s, app):
            r = await s.hear(text)
            await asyncio.wait({s.job}, timeout=3)
            assert SEND not in app.lines, r

    asyncio.run(run())


@pytest.mark.parametrize("text", ["um", "okay"])
def test_a_filler_lets_the_countdown_run_on(monkeypatch, text):
    async def run():
        async with counting(monkeypatch, 0.3) as (_, s, app):
            await s.hear(text)
            await wait_for(lambda: SEND in app.lines)

    asyncio.run(run())


@pytest.mark.parametrize("text", ["never mind", "forget it", "yes?", "ok?", "right?", "ok", "yes"])
def test_only_a_clear_yes_after_reading_time_sends_early(monkeypatch, text):
    async def run():
        async with counting(monkeypatch, 1.0) as (ws, s, app):
            await typed(ws, text)
            await asyncio.sleep(0.4)
            assert SEND not in app.lines

    asyncio.run(run())


def test_a_clear_yes_sends_early(monkeypatch):
    async def run():
        async with counting(monkeypatch, 30.0) as (ws, s, app):
            s.CARD_READ_S = 0.1
            await asyncio.sleep(0.2)
            await typed(ws, "yes")
            await wait_for(lambda: SEND in app.lines)

    asyncio.run(run())


@pytest.mark.parametrize("words", ["wait, don't send it", ""])
def test_the_send_waits_for_push_to_talk(monkeypatch, words):
    async def run():
        async with counting(monkeypatch, 0.6) as (ws, s, app):
            async def slow(pcm, stream=None):
                await asyncio.sleep(0.8)
                return words

            s.transcribe = slow
            s.talking = True
            s.audio.extend(b"\0" * 48000)
            await asyncio.sleep(0.2)
            await send(ws, "input.audio.end")
            await asyncio.sleep(1.5)
            assert SEND not in app.lines

    asyncio.run(run())


def test_the_send_waits_for_an_open_sentence_in_live(monkeypatch):
    class Live:
        open = True

        def hearing(self):
            return self.open

        async def close(self):
            pass

    async def run():
        async with counting(monkeypatch, 0.2) as (_, s, app):
            s.live = Live()
            await asyncio.sleep(0.5)
            assert SEND not in app.lines
            s.live.open = False  # it was a cough
            await wait_for(lambda: SEND in app.lines)
            s.live = None

    asyncio.run(run())


def test_the_backend_knows_when_a_sentence_is_open():
    class STT:
        async def transcribe(self, pcm, rate):
            await asyncio.sleep(0.05)
            return "wait"

    async def run():
        b = LocalLiveBackend(STT(), silence_ms=200)
        await b.connect("", [])
        assert not b.hearing
        for _ in range(12):
            await b.send_audio(tone(0.05), 24000)
        assert b.hearing
        for _ in range(20):
            await b.send_audio(silence(0.05), 24000)
        while True:  # until the words were taken, without a gap
            assert b.hearing
            ev = await asyncio.wait_for(b.q.get(), 2)
            if ev.kind == "turn_complete":
                break
        assert not b.hearing
        await b.close()

    asyncio.run(run())


def test_a_held_stop_never_loses_to_the_countdown(monkeypatch):
    async def run():
        async with counting(monkeypatch, 0.3) as (_, s, app):
            await s.hear_partial("stop", utt=1)
            await asyncio.sleep(0.5)
            assert SEND not in app.lines
            real = s.emit

            async def slow(kind, **d):
                if kind == "live.activity":
                    await asyncio.sleep(0.12)
                return await real(kind, **d)

            s.emit = slow
            await s.hear("stop")
            await asyncio.sleep(0.3)
            assert SEND not in app.lines

    asyncio.run(run())


@pytest.mark.parametrize("final", ["Weight, let me check the address", "um", ""])
def test_an_objection_heard_early_counts_when_the_final_words_are_unclear(monkeypatch, final):
    async def run():
        async with counting(monkeypatch, 0.3) as (_, s, app):
            await s.hear_partial("wait let me", utt=1)
            await asyncio.sleep(0.5)
            await s.hear(final)
            await asyncio.sleep(0.4)
            assert SEND not in app.lines

    asyncio.run(run())


@pytest.mark.parametrize("text", ["yes, send it", "go ahead and send it.", "send it", "Yeah, go ahead.", "perfect, send it now"])
def test_a_clear_spoken_yes_needs_no_name(monkeypatch, text):
    async def run():
        async with counting(monkeypatch, 30.0) as (_, s, app):
            s.CARD_READ_S = 0.1
            await asyncio.sleep(0.2)
            assert (await s.hear(text))["heard"] == "answer"
            await wait_for(lambda: SEND in app.lines)

    asyncio.run(run())


@pytest.mark.parametrize("text", ["yes, send it to Paulo", "yes, but send it later", "send it?", "did you send it",
                                  "go ahead and send it tomorrow", "yes send it and then delete it all", "she said send it"])
def test_a_mixed_yes_holds(monkeypatch, text):
    async def run():
        async with counting(monkeypatch, 0.4) as (_, s, app):
            await s.hear(text)
            await asyncio.wait({s.job}, timeout=3)
            assert SEND not in app.lines

    asyncio.run(run())


def test_words_shared_with_freefalls_line_are_no_echo_when_it_is_silent(monkeypatch):
    async def run():
        async with task(monkeypatch, ['done "x"\n']) as (_, s, app, _p):
            await s.emit("say", text="Click Rows. Say done when you are done, and I will show what's next.")
            assert not s.speaks and not s.echo_of_said("Done, what's next?")
            s.speaks = True
            assert s.echo_of_said("Done, what's next?")

    asyncio.run(run())


def test_a_change_said_over_the_countdown_holds_it_and_reaches_the_planner(monkeypatch):
    async def run():
        async with task(monkeypatch, [SEND + "\n", 'done "x"\n'], risk=0.9, review_pause_s=0.4) as (_, s, app, planner):
            s.addressee = Addressee(SaysProvider("change"))
            await s.start("reply to this post")
            await wait_for(lambda: s.review_cancel is not None)
            change = "This sounds written by AI. Can you redo it and make it sound more human?"
            assert (await s.hear(change))["heard"] == "steer"
            await asyncio.wait({s.job}, timeout=3)
            assert SEND not in app.lines
            assert "more human" in str(planner.calls[-1]["messages"])

    asyncio.run(run())
