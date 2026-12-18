"""Local Live mode (hands free, no key): voice detection, transcription,
"was that meant for Freefall?" and the session's handling of what it heard.
Offline: fake speech-to-text and fake models."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.live import DEFAULT_LIVE, make_backend
from freefall.live.addressee import Addressee, parse, rule
from freefall.live.local import LocalLiveBackend
from freefall.server.session import Session
from freefall.types import Frame

from test_live import jpeg, silence, tone


class ListSTT:
    name = "fake:list"

    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = []

    async def transcribe(self, pcm, rate):
        self.calls.append(len(pcm) / 2 / rate)
        return self.texts.pop(0) if self.texts else ""


class SaysProvider:
    """A text model that always answers `reply`; records the prompts."""

    name = "fake:says"
    supports_images = False
    supports_audio_in = False

    def __init__(self, reply="yes", delay=0.0):
        self.reply = reply
        self.delay = delay
        self.prompts = []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.prompts.append(messages[-1].content)
        if self.delay:
            await asyncio.sleep(self.delay)
        yield self.reply


async def drain(backend, n, timeout=2.0):
    out = []

    async def take():
        async for ev in backend.events():
            out.append(ev)
            if len(out) >= n:
                return

    await asyncio.wait_for(take(), timeout)
    return out


def test_local_is_the_default_and_needs_no_key():
    assert DEFAULT_LIVE == "local"
    assert Config().live_provider == "local"
    b = make_backend("local", Config(stt="openai-compatible:gemma4:e2b"))
    assert isinstance(b, LocalLiveBackend) and b.name == "local" and b.stt_name == "openai-compatible:gemma4:e2b"


def test_local_backend_cuts_utterances_and_hands_them_over():
    async def run():
        stt = ListSTT(["open Safari"])
        b = LocalLiveBackend(stt, silence_ms=300)
        await b.connect("", [])
        for _ in range(10):
            await b.send_audio(tone(0.05), 24000)
        for _ in range(20):  # 1 s of quiet: the 0.7 s floor ends the utterance
            await b.send_audio(silence(0.05), 24000)
        evs = await drain(b, 5)
        await b.close()
        return stt, evs

    stt, evs = asyncio.run(run())
    kinds = [e.kind for e in evs]
    assert kinds == ["activity", "activity", "transcript_in", "tool_call", "turn_complete"]
    assert evs[0].active and not evs[1].active
    call = evs[3]
    assert call.name == "hear" and call.args == {"text": "open Safari"}
    assert len(stt.calls) == 1 and stt.calls[0] >= 0.4


def test_local_backend_skips_blips_and_survives_stt_errors():
    class Broken:
        name = "x"

        async def transcribe(self, pcm, rate):
            raise RuntimeError("server down")

    async def run():
        b = LocalLiveBackend(Broken())
        await b.connect("", [])
        # A 0.1 s click: opens and closes the detector, but is not transcribed.
        await b.send_audio(tone(0.1), 24000)
        await b.send_audio(silence(1.0), 24000)
        await b.send_audio(tone(0.6), 24000)
        await b.send_audio(silence(1.0), 24000)
        evs = await drain(b, 5)
        await b.close()
        return evs

    evs = asyncio.run(run())
    assert [e.kind for e in evs] == ["activity", "activity", "activity", "activity", "error"]
    assert "speech-to-text" in evs[-1].text


def test_rules_parse_and_judge():
    assert rule("Freefall, open Mail").addressed
    assert rule("hey free fall scroll down").why == "wake"
    assert rule("Thank you.").addressed is False
    assert rule("um uh").why == "filler"
    assert rule("send the report to Ana") is None
    assert parse("Yes.") is True and parse("no") is False and parse("<think>yes?</think>No") is False
    assert parse("maybe") is None

    async def run():
        yes = Addressee(SaysProvider("yes"))
        no = Addressee(SaysProvider(" No."))
        junk = Addressee(SaysProvider("I am not sure"))
        slow = Addressee(SaysProvider("yes", delay=1.0), timeout=0.05)
        none = Addressee(None)
        v = await yes.judge("open the downloads folder", last_said="Okay, I won't.", busy=True, recent=["hi"])
        assert v.addressed and v.why == "model"
        p = yes.provider.prompts[-1]
        assert "Freefall last said" in p and "working on a task" in p and "- hi" in p
        assert not (await no.judge("are you coming to lunch")).addressed
        assert (await junk.judge("hmm what was that song")).why == "model-error"
        assert not (await slow.judge("we could book the flights tomorrow")).addressed  # slow judge: "no"
        assert (await none.judge("open mail")).why == "no-model"

    asyncio.run(run())


def hands_free_session(reply="yes"):
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="local"))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    s.start = AsyncMock(return_value={"task_id": 7, "state": "running"})
    from freefall.live.addressee import Addressee

    s.addressee = Addressee(SaysProvider(reply))
    return s


def test_hear_runs_requests_meant_for_freefall_only():
    async def run():
        s = hands_free_session("yes")
        r = await s.hear("open the downloads folder")
        assert r == {"ok": True, "heard": "request", "task_id": 7}
        s.start.assert_awaited_once_with("open the downloads folder", ask=True)

        s = hands_free_session("no")
        r = await s.hear("did you see the game last night")
        assert r["heard"] == "not for Freefall"
        s.start.assert_not_awaited()

        s = hands_free_session("no")
        r = await s.hear("thank you")  # filler: no model call at all
        assert r["why"] == "filler" and s.addressee.provider.prompts == []

    asyncio.run(run())


def test_hear_drops_freefalls_own_voice():
    async def run():
        s = hands_free_session("yes")
        await Session.emit(s, "say", text="You asked me to open the downloads folder. Should I go ahead?")
        r = await s.hear("you asked me to open the downloads folder should I go ahead")
        assert r["heard"] == "echo"
        s.start.assert_not_awaited()

    asyncio.run(run())


def test_session_emit_remembers_what_was_said():
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        await s.emit("say", text="Doing it: open Mail")
        await s.emit("live.state", on=True)
        assert [t for _, t in s.said] == ["Doing it: open Mail"]

    asyncio.run(run())


def test_hear_answers_a_waiting_readback_and_stops_on_stop():
    async def run():
        s = hands_free_session("no")
        loop = asyncio.get_running_loop()
        s.readback = "rb_1"
        s.pending["rb_1"] = loop.create_future()
        r = await s.hear("yes go ahead")
        assert r["heard"] == "answer" and s.pending["rb_1"].result() is True

        s = hands_free_session("no")
        s.job = loop.create_task(asyncio.sleep(10))
        s.stop = AsyncMock()
        r = await s.hear("stop")
        assert r["heard"] == "stop"
        s.stop.assert_awaited_once()
        s.job.cancel()

    asyncio.run(run())


def test_running_task_is_replaced_only_by_name_or_stopped():
    async def run():
        s = hands_free_session("yes")
        s.job = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        s.stop = AsyncMock()
        r = await s.hear("actually open Notes instead")
        assert r["heard"] == "busy"  # talk while it works cannot restart it
        s.stop.assert_not_awaited()
        r = await s.hear("Freefall, open Notes instead")
        assert r["heard"] == "request"
        s.stop.assert_awaited_once_with(False)
        s.job.cancel()

    asyncio.run(run())


def test_the_same_request_twice_runs_once():
    async def run():
        s = hands_free_session("yes")
        assert (await s.hear("close Spotify"))["heard"] == "request"
        assert (await s.hear("close Spotify please"))["heard"] == "repeat"
        s.clock.now = lambda: 1e6  # much later: it may run again
        assert (await s.hear("close Spotify"))["heard"] == "request"
        assert s.start.await_count == 2

    asyncio.run(run())


def test_quit_app_is_an_instant_command():
    from freefall import instant

    i = instant.match("Freefall, close Spotify")
    assert i is not None and i.kind == "quit" and i.text == "Spotify"
    assert instant.plan(i, 100, 100)[0] == 'open "Spotify"'
    assert instant.plan(i, 100, 100)[-1].startswith("press ")
    for not_an_app in ("close the window", "close this tab", "quit", "close Spotify and Mail", "exit the app"):
        assert instant.match(not_an_app) is None, not_an_app


def test_sent_commands_are_logged_by_verb_only(caplog):
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.current = 3
        await s.emit("computer.commands", cmds=[{"line": 'type "my secret"'}, {"line": "press enter"}])

    caplog.set_level("INFO", logger="freefall.live")
    asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "freefall.live")
    assert "task 3: sent type press" in text and "secret" not in text


def test_live_start_without_a_cloud_key_turns_live_off_and_says_why():
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.emit = AsyncMock()
        s.cfg.api_key = lambda vendor: None
        await s.live_start("gemini-live:gemini-4-live")
        assert s.live is None
        state = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "live.state"][-1]
        assert state["on"] is False and "Gemini" in state["error"]

    asyncio.run(run())


@pytest.mark.parametrize("speech", ["open Safari"])
def test_local_live_end_to_end_through_the_agent(speech):
    """Mic audio in, a planner task out: LiveAgent + LocalLiveBackend + Session."""

    async def run():
        s = hands_free_session("yes")
        stt = ListSTT([speech])
        backend = LocalLiveBackend(stt)
        from freefall.live import LiveAgent, Resolver

        agent = LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)
        await agent.start()
        s.live = agent
        try:
            agent.feed_audio(tone(0.6))
            agent.feed_audio(silence(1.0))
            for _ in range(100):
                if s.start.await_count:
                    break
                await asyncio.sleep(0.02)
        finally:
            await agent.close()
        return s, agent

    s, agent = asyncio.run(run())
    s.start.assert_awaited_once_with(speech, ask=True)
    assert [c["name"] for c in agent.metrics.tool_calls] == ["hear"]
    transcripts = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "live.transcript"]
    assert transcripts and transcripts[0]["text"] == speech


def test_brain_log_says_live_state_and_verdicts_but_never_the_words(caplog):
    async def run():
        s = hands_free_session("no")
        s.addressee = None
        s.judge().provider = SaysProvider("no")
        s.cfg.stt = "fake:x"
        await s.live_start("local")
        await s.hear("tell Maria the secret plan")
        await s.live_stop()

    caplog.set_level("INFO", logger="freefall.live")
    asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "freefall.live")
    assert "live started: provider=local stt=fake:x" in text
    assert "addressed=no why=model" in text
    assert "live stopped: provider=local" in text
    assert "Maria" not in text and "secret" not in text


def test_hear_never_plans_blind_without_screen_frames():
    async def run():
        s = hands_free_session("yes")
        s.ring = type(s.ring)()
        r = await s.hear("open the downloads folder")
        assert r == {"ok": False, "error": "no screen frames"}
        s.start.assert_not_awaited()
        said = [c.kwargs.get("text", "") for c in s.emit.await_args_list if c.args[0] == "say"]
        assert said and "Screen Recording" in said[0]

    asyncio.run(run())


def test_readback_yes_is_not_taken_for_an_echo():
    async def run():
        s = hands_free_session("no")
        await Session.emit(s, "say", text="You asked me to open Mail. Should I go ahead?")
        s.readback = "rb_1"
        s.pending["rb_1"] = asyncio.get_running_loop().create_future()
        r = await s.hear("yes go ahead")
        assert r["heard"] == "answer" and s.pending["rb_1"].result() is True

    asyncio.run(run())


def test_slow_judge_still_takes_plain_commands_and_warms_up():
    async def run():
        slow = SaysProvider("yes", delay=1.0)
        a = Addressee(slow, timeout=0.05)
        v = await a.judge("scroll down")
        assert v.addressed and v.why == "command"
        assert not (await a.judge("I think we should order pizza")).addressed
        warm = SaysProvider("yes")
        await Addressee(warm).warm()
        assert warm.prompts  # the model was loaded before the first sentence
        assert Addressee(None).provider is None
        await Addressee(None).warm()  # nothing to warm, no error

    asyncio.run(run())


def test_websockets_never_logs_the_token(monkeypatch):
    import logging

    from freefall.cli import setup_logging

    monkeypatch.setenv("FREEFALL_LOG_LEVEL", "DEBUG")
    setup_logging()
    assert logging.getLogger("websockets").getEffectiveLevel() >= logging.INFO


def test_brain_log_follows_each_task_without_its_text(caplog):
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.emit = AsyncMock()
        await s.create(dict(mode="dry-run", modes=["dry-run"]))
        s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
        await s.start("summarize the quarterly report")
        await asyncio.wait_for(s.job, 10)

    caplog.set_level("INFO", logger="freefall.live")
    asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "freefall.live")
    assert "task 1 started: mode=dry-run" in text and "task 1 ended:" in text
    assert "quarterly" not in text


def test_an_answer_to_freefalls_question_needs_no_judge_and_silences_it():
    async def run():
        s = hands_free_session("no")  # the judge would say no: the reply window decides
        await Session.emit(s, "say", text="Which playlist, Chill or Focus?")
        s.emit.reset_mock()
        r = await s.hear("the chill one")
        assert r["heard"] == "request" and s.addressee.provider.prompts == []
        s.start.assert_awaited_once_with("the chill one", ask=True)
        # Freefall may still be talking: the client is told to stop its voice.
        s.emit.assert_any_await("live.activity", who="agent", active=False, interrupted=True)

        s = hands_free_session("no")
        await Session.emit(s, "say", text="Which playlist?")
        s.clock.now = lambda: 1e6  # long after the question: the judge decides again
        assert (await s.hear("the chill one"))["heard"] == "not for Freefall"

        s = hands_free_session("no")
        await Session.emit(s, "say", text="You asked me to open Mail. Should I go ahead?")
        assert not s.awaiting_reply()  # the read-back takes yes or no only

    asyncio.run(run())


def test_hush_only_when_freefall_spoke_lately():
    async def run():
        s = hands_free_session("yes")
        await s.hear("open the downloads folder")
        sent = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "live.activity"]
        assert sent == [{"who": "user", "active": False, "addressed": True}]  # no hush: Freefall was quiet

    asyncio.run(run())


def test_follow_up_requests_see_the_earlier_conversation():
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    s.mode = "dry-run"
    s.remember_turn("open Spotify", "Spotify is open")
    s.remember_turn("play something", "you asked the user: Which playlist, Chill or Focus?")
    b = s.brain(planning=True)
    hint = [h for h in b.hints if h.startswith("Earlier in this conversation")]
    assert hint and "'play something'" in hint[0] and "Which playlist" in hint[0]
    assert not [h for h in s.brain().hints if h.startswith("Earlier")]  # owner `act` lines: no history
    s.clock.now = lambda: 1e9  # much later: a new conversation
    assert not [h for h in s.brain(planning=True).hints if h.startswith("Earlier")]


def test_steady_room_noise_does_not_keep_the_microphone_open():
    """A fan or AC louder than the detector's absolute floor (-45 dBFS) used
    to count as speech forever: nothing was ever transcribed."""
    import array
    import random

    rnd = random.Random(3)

    def fan(seconds, db=-38.0):
        sd = 32768 * 10 ** (db / 20)
        return array.array("h", (int(rnd.gauss(0, sd)) for _ in range(int(seconds * 24000)))).tobytes()

    def mix(a, b):
        x, y = array.array("h", a), array.array("h", b)
        return array.array("h", (max(-32768, min(32767, p + q)) for p, q in zip(x, y))).tobytes()

    async def run():
        # The first second, before the floor is known, may cut one stretch
        # of fan noise; speech-to-text hears nothing in it.
        stt = ListSTT(["", "open Safari", "close Spotify"])
        b = LocalLiveBackend(stt)
        await b.connect("", [])
        stream = fan(2.0) + mix(tone(0.8), fan(0.8)) + fan(1.5) + mix(tone(0.6), fan(0.6)) + fan(1.5)
        for i in range(0, len(stream), 960):
            await b.send_audio(stream[i:i + 960], 24000)
        evs = await drain(b, 12)  # 2 for the noise cut, 5 per sentence
        await b.close()
        assert [e.args["text"] for e in evs if e.kind == "tool_call"] == ["open Safari", "close Spotify"]
        assert len(stt.calls) == 3 and all(s < 2.5 for s in stt.calls)  # sentences, not the whole stream

    asyncio.run(run())


def test_the_wake_word_is_not_part_of_the_request():
    """Mac test: "Freefall. Quit calculator." went to the planner (56 clicks
    in 50 s) instead of the instant quit."""
    from freefall.live.addressee import strip_wake

    assert strip_wake("Freefall. Quit calculator.") == "Quit calculator."
    assert strip_wake("Hey free fall, open Notes") == "open Notes"
    assert strip_wake("open Freefall settings") == "open Freefall settings"

    async def run():
        s = hands_free_session("no")
        r = await s.hear("Freefall. Quit calculator.")
        assert r["heard"] == "request"
        s.start.assert_awaited_once_with("Quit calculator.", ask=True)
        # The name alone: Freefall answers, and the next sentence is the request.
        s = hands_free_session("no")
        assert (await s.hear("Freefall?"))["heard"] == "name"
        s.emit.assert_any_await("say", text="Yes?")
        await Session.emit(s, "say", text="Yes?")
        assert (await s.hear("quit Calculator"))["heard"] == "request"
        # start() strips it too (push to talk, typed): the instant quit runs.
        real = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        real.emit = AsyncMock()
        real.start_instant = lambda text, intent, *a, **k: intent
        intent = await real.start("Freefall, quit Calculator")
        assert intent.kind == "quit" and intent.text.lower() == "calculator"

    asyncio.run(run())


@pytest.mark.parametrize("said", ["Freefall. Freefall.", "Freefall —", "Um, Freefall?", "Hey, free fall!",
                                  "Freefall. Thank you."])
def test_the_name_said_alone_never_starts_a_task(said):
    """Mac test: a bare "Freefall," heard as its own sentence started a
    planner task that opened things three times."""
    from freefall.live.addressee import name_only

    assert name_only(said)

    async def run():
        s = hands_free_session("no")
        assert (await s.hear(said))["heard"] == "name"
        s.emit.assert_any_await("say", text="Yes?")
        s.start.assert_not_awaited()

    asyncio.run(run())


def test_a_request_with_the_name_is_not_the_name_alone():
    from freefall.live.addressee import name_only

    assert not name_only("Freefall, open Notes")
    assert not name_only("Um, Freefall, thanks, quit Safari")
    assert not name_only("open Safari")  # no name at all


@pytest.mark.parametrize("said", ["Stop.", "stop!", "Stop it.", "Freefall, stop", "STOP"])
def test_stop_while_busy_in_every_spelling(said):
    async def run():
        s = hands_free_session("no")
        await Session.emit(s, "say", text="I will stop at the next song.")  # not taken for an echo
        s.job = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        s.stop = AsyncMock()
        assert (await s.hear(said))["heard"] == "stop"
        s.stop.assert_awaited_once()
        s.job.cancel()

    asyncio.run(run())


def test_every_dropped_sound_is_logged(caplog):
    async def run():
        b = LocalLiveBackend(ListSTT([""]))
        await b.connect("", [])
        await b.send_audio(silence(0.3), 24000)
        await b.send_audio(tone(0.1), 24000)  # a click
        await b.send_audio(silence(1.0), 24000)
        await b.send_audio(tone(0.6), 24000)  # speech-to-text hears nothing in it
        await b.send_audio(silence(1.0), 24000)
        for _ in range(50):
            if b.stt.texts == []:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        await b.close()

    with caplog.at_level("INFO", logger="freefall.live"):
        asyncio.run(run())
    text = caplog.text
    assert "too short" in text and "heard no words" in text


def test_hands_free_tasks_say_how_they_ended():
    """No screen to glance at: Live says how a task ended unless the planner
    already spoke, asked something, or the user stopped it."""
    from types import SimpleNamespace

    async def run():
        s = hands_free_session("yes")
        s.live = SimpleNamespace(backend=SimpleNamespace(name="local"))
        await s.speak_outcome("done", "Spotify is closed")
        await s.speak_outcome("done", "verified complete by step_done (p=0.93) without another planner turn")
        await s.speak_outcome("runaway")
        await s.speak_outcome("done", "x", said=True)
        await s.speak_outcome("asked", "Which one?")
        await s.speak_outcome("stopped")
        said = [c.kwargs["text"] for c in s.emit.await_args_list if c.args[0] == "say"]
        assert said == ["Spotify is closed", "Done.", Session.OUTCOME_LINES["runaway"]]
        s.emit.reset_mock()
        s.live = SimpleNamespace(backend=SimpleNamespace(name="gemini-live"))  # a cloud model speaks itself
        await s.speak_outcome("done", "ok")
        s.live = None  # push to talk: the screen shows it
        await s.speak_outcome("error")
        s.emit.assert_not_awaited()

    asyncio.run(run())


def test_stop_while_freefall_talks_is_not_an_echo():
    """Mac test: "Stop" said over Freefall's own speech (no task running) was
    logged addressed=no why=echo. It now silences the voice."""
    async def run():
        s = hands_free_session("no")
        await Session.emit(s, "say", text="I stopped: that took too many steps.")
        s.emit.reset_mock()
        assert (await s.hear("Stop."))["heard"] == "stop"
        s.emit.assert_any_await("live.activity", who="agent", active=False, interrupted=True)
        s.start.assert_not_awaited()

    asyncio.run(run())


def test_a_provider_spec_works_as_a_decider():
    """Mac test: decider = "ollama:<model>" kept Live off with nothing in the
    log, because only structured:ollama:<model> was a known decider."""
    from freefall.decide import get_decider

    d = get_decider("ollama:qwen3", Config())
    assert d.name.startswith("structured:")
    assert get_decider("local", Config()).__class__.__name__ != d.__class__.__name__
    with pytest.raises(ValueError):
        get_decider("nonsense:x", Config())


@pytest.mark.parametrize("decider", ["ollama:qwen3", "structured:ollama:qwen3", "lmstudio:x"])
def test_a_local_model_decider_allows_the_early_start(decider):
    s = hands_free_session("yes")
    s.cfg.decider = decider
    s.live = object()
    s.permissions = "full_access"
    assert s.live_early_start_allowed()


def test_an_unusable_decider_never_keeps_live_off(caplog):
    async def run():
        s = hands_free_session("no")
        s.cfg.stt = "fake:x"
        s.cfg.decider = "nonsense:model"
        await s.live_start("local")
        on = s.live is not None
        await s.live_stop()
        return s, on

    caplog.set_level("INFO", logger="freefall.live")
    s, on = asyncio.run(run())
    assert on
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "freefall.live")
    assert "decider 'nonsense:model' unusable" in text and "live started" in text
    assert any(c.args[0] == "error" and c.kwargs.get("code") == "decider" for c in s.emit.await_args_list)
