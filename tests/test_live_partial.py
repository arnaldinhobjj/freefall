"""Hands free (local Live): start on a request while the user is still
saying it, as Skydive does, and hand the running task the whole sentence
when it ends."""
import asyncio
import json
from unittest.mock import AsyncMock

from freefall.config import Config
from freefall.live.local import LocalLiveBackend, create
from freefall.server.session import Session
from freefall.types import Frame

from test_live import jpeg, silence, tone

READY = json.dumps({"addressed_to_agent": 0.9, "intent_complete": 0.9})
NOT_YET = json.dumps({"addressed_to_agent": 0.9, "intent_complete": 0.2})


class GrowingSTT:
    """Transcribes by length: longer audio, more of the sentence."""

    name = "fake:growing"

    def __init__(self, sentence):
        self.words = sentence.split()
        self.calls = []

    async def transcribe(self, pcm, rate):
        secs = len(pcm) / 2 / rate
        self.calls.append(round(secs, 1))
        n = max(1, min(len(self.words), int(secs * 2)))
        return " ".join(self.words[:n])


async def collect(b, until_kind="turn_complete", timeout=3.0):
    out = []

    async def take():
        async for ev in b.events():
            out.append(ev)
            if ev.kind == until_kind:
                return

    await asyncio.wait_for(take(), timeout)
    return out


def test_backend_hands_over_partials_while_speaking_then_the_final():
    async def run():
        stt = GrowingSTT("Freefall open Mail and find the invoice from March")
        b = LocalLiveBackend(stt, partial_every_s=1.0)
        await b.connect("", [])
        for i in range(60):  # 3 s of speech (words with gaps), in 50 ms chunks
            await b.send_audio(tone(0.05) if i % 5 else silence(0.05), 24000)
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        for _ in range(20):
            await b.send_audio(silence(0.05), 24000)
        evs = await collect(b)
        await b.close()
        return evs

    evs = asyncio.run(run())
    calls = [(e.name, e.args["text"]) for e in evs if e.kind == "tool_call"]
    partials = [t for n, t in calls if n == "hear_partial"]
    assert partials and calls[-1][0] == "hear"
    assert all(len(p.split()) < len(calls[-1][1].split()) for p in partials)
    assert calls[-1][1].startswith("Freefall open Mail and find")


def test_backend_partials_are_off_by_default_and_skip_short_sentences():
    async def run(every, seconds):
        stt = GrowingSTT("Freefall open Mail and find the invoice")
        b = LocalLiveBackend(stt, partial_every_s=every)
        await b.connect("", [])
        for i in range(int(seconds / 0.05)):
            await b.send_audio(tone(0.05) if i % 5 else silence(0.05), 24000)
            await asyncio.sleep(0)
        for _ in range(20):
            await b.send_audio(silence(0.05), 24000)
        evs = await collect(b)
        await b.close()
        return [e.name for e in evs if e.kind == "tool_call"]

    assert asyncio.run(run(0, 3.0)) == ["hear"]
    assert asyncio.run(run(1.0, 1.0)) == ["hear"]  # under 1.2 s: no partial


def test_config_turns_it_on_for_local_live():
    stt = GrowingSTT("x")
    assert create("local", Config(), stt=stt).partial_every_s == 0  # tests and callers pick
    assert create("local", Config(stt="ollama:gemma4:e2b")).partial_every_s == 1.0
    assert create("local", Config(stt="ollama:gemma4:e2b", start_on_partial=False)).partial_every_s == 0


def hands_free(monkeypatch, answers=READY, permissions="full_access", decider="fake"):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", answers)
    s = Session(Config(provider="fake:scripted", decider=decider, grounder="", live_provider="local"))
    s.permissions, s.mode = permissions, "background"
    s.live = object()  # Live is on
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    started = []

    async def start(text, **kw):
        started.append((text, kw))
        s.early_brain, s.early_text = object(), text
        s.job = asyncio.get_running_loop().create_future()  # running
        return {"task_id": 3}

    s.start = start
    return s, started


def test_starts_early_on_a_named_complete_request(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        r = await s.hear_partial("Freefall, open Mail and find the invoice")
        assert r["started"] and started == [("open Mail and find the invoice", {"ask": True, "partial": True})]
        s.emit.assert_any_await("live.activity", who="user", active=False, addressed=True)

    asyncio.run(run())


def test_does_not_start_early_when_it_should_not(monkeypatch):
    async def run():
        cases = [
            (dict(), "open Mail and find the invoice", "not named"),  # talk in the room
            (dict(), "Freefall, scroll down", "short"),
            (dict(), "Freefall, scroll down a bit please", "instant"),
            # Mac test: "make your notes" started the planner before "bigger".
            (dict(), "Freefall, make your notes", "style"),
            (dict(answers=NOT_YET), "Freefall, open Mail and find the", "incomplete"),
            (dict(permissions="default"), "Freefall, open Mail and find the invoice", "off"),  # read-back first
            (dict(decider="local"), "Freefall, open Mail and find the invoice", "off"),  # no model to judge
        ]
        for kw, text, why in cases:
            s, started = hands_free(monkeypatch, **kw)
            r = await s.hear_partial(text)
            assert (r["started"], r.get("why"), started) == (False, why, []), (text, r)
        s, started = hands_free(monkeypatch)
        s.job = asyncio.get_running_loop().create_future()  # a task is running
        assert (await s.hear_partial("Freefall, open Mail and find the invoice"))["why"] == "busy"

    asyncio.run(run())


def test_keyless_local_decider_is_allowed(monkeypatch):
    s, _ = hands_free(monkeypatch, decider="ollama:qwen3")
    assert s.live_early_start_allowed()
    s.live = None
    assert not s.live_early_start_allowed()


def test_the_final_sentence_upgrades_the_running_task(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open Mail and find the invoice")

        class Early:
            got = []

            def add_utterance(self, text):
                self.got.append(text)

        s.early_brain = early = Early()
        r = await s.hear("Freefall, open Mail and find the invoice from March and forward it to Ana")
        assert r == {"ok": True, "heard": "request", "early": True}
        assert early.got == ["open Mail and find the invoice from March and forward it to Ana"]
        assert len(started) == 1 and s.early_brain is None  # not started twice

    asyncio.run(run())


def test_a_finished_early_task_runs_only_what_was_added(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open Mail and find the invoice")
        s.job.set_result(None)  # it already finished
        await s.hear("Freefall, open Mail and find the invoice and then print it")
        await asyncio.sleep(0)
        assert started[-1] == ("and then print it", {"ask": True})

    asyncio.run(run())


def test_another_sentence_is_not_taken_for_the_end_of_the_early_one(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open Mail and find the invoice")
        assert not s.finish_early("did you see the game last night")
        assert s.early_brain is not None

    asyncio.run(run())


def test_a_partial_judged_after_its_sentence_ended_does_not_start(monkeypatch):
    # Codex review: a slow decider let a stale partial run the request again
    # after the final transcript had started and finished it.
    async def run():
        s, started = hands_free(monkeypatch)
        from freefall.decide.fake import FakeDecider

        slow = FakeDecider({"addressed_to_agent": 0.9, "intent_complete": 0.9}, delay_s=0.2)
        monkeypatch.setattr("freefall.server.session.get_decider", lambda *a, **k: slow)
        partial = asyncio.create_task(s.hear_partial("Freefall, open Mail and find the invoice"))
        await asyncio.sleep(0.05)
        s.finals_heard += 1  # the final arrived (and may have finished) meanwhile
        r = await partial
        assert (r["started"], r["why"], started) == (False, "ended", [])

    asyncio.run(run())


def test_revised_words_still_find_what_was_added(monkeypatch):
    # Codex review: "find invoice" -> "find the invoice" used to drop "and print it".
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open Mail and find invoice")
        s.job.set_result(None)
        await s.hear("Freefall, open Mail and find the invoice and print it")
        await asyncio.sleep(0)
        assert started[-1] == ("and print it", {"ask": True})

    asyncio.run(run())


def test_a_final_that_cannot_be_lined_up_says_so_instead_of_rerunning(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open Mail and find the invoice from March")
        s.job.set_result(None)
        await s.hear("Freefall, open Mail, no wait, open Notes and write a shopping list")
        await asyncio.sleep(0)
        assert len(started) == 1
        s.emit.assert_any_await("say", text="I did the first part. Tell me the rest again.")

    asyncio.run(run())


def test_added_words():
    from freefall.server.session import added_words

    assert added_words("open Mail and find invoice", "open Mail and find the invoice and print it") == \
        ("and print it", True)
    assert added_words("open Mail", "open Mail") == ("", True)
    assert added_words("open Mail and find the invoice", "open Messages and text Ana")[1] is False


def test_a_partial_that_lost_the_name_counts_once_the_sentence_named_freefall(monkeypatch):
    """Mac test: speech-to-text dropped "Freefall" from one partial of a
    sentence that began with it ("not named")."""
    async def run():
        s, started = hands_free(monkeypatch)
        assert (await s.hear_partial("Freefall, open", utt=4))["why"] == "short"
        r = await s.hear_partial("open Mail and find the invoice", utt=4)
        assert r["started"] and started[0][0] == "open Mail and find the invoice"

    asyncio.run(run())


def test_a_name_in_another_sentence_does_not_count(monkeypatch):
    async def run():
        s, started = hands_free(monkeypatch)
        await s.hear_partial("Freefall, open", utt=4)
        assert (await s.hear_partial("open Mail and find the invoice", utt=5))["why"] == "not named"
        assert (await s.hear_partial("open Mail and find the invoice"))["why"] == "not named"  # no sentence number
        assert not started

    asyncio.run(run())


def test_background_work_is_kept_until_it_ends_and_failures_are_logged(caplog):
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))

        async def boom():
            await asyncio.sleep(0)
            raise RuntimeError("no luck")

        task = s.spawn(boom(), "early-start rest")
        assert task in s.background
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert task not in s.background
        assert s.last_error.startswith("early-start rest: RuntimeError")
        await s.close()

    with caplog.at_level("WARNING", logger="freefall.server.session"):
        asyncio.run(run())
    assert "early-start rest failed" in caplog.text
