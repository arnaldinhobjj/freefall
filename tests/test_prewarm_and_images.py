"""Smaller first-turn screenshots and the push-to-talk planner warm-up."""
import asyncio
from io import BytesIO

from PIL import Image, ImageDraw

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain import images
from freefall.brain.images import for_model
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore, parse_table
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import Session
from freefall.types import Frame

W, H = 1280, 800


def jpeg(w=W, h=H):
    im = Image.new("RGB", (w, h), "white")
    ImageDraw.Draw(im).rectangle((100, 100, 300, 140), fill="blue")
    buf = BytesIO()
    im.save(buf, "JPEG", quality=70)
    return buf.getvalue()


JPEG = jpeg()


def table(seq=1):
    return parse_table({"table": "t1", "frame_seq": seq, "frame": [W, H], "elements": [
        {"n": 1, "role": "AXButton", "title": "Search", "x": 100, "y": 100, "w": 200, "h": 40}]})


def test_for_model_caps_the_long_edge_and_reuses_the_result():
    images._CACHE.clear()  # another test may have scaled the same picture already
    f = Frame(JPEG, W, H, 1.0, seq=3)
    small = for_model(f, 768)
    assert (small.width, small.height) == (768, 480) and small.seq == 3 and small.t == 1.0
    assert Image.open(BytesIO(small.jpeg)).size == (768, 480)
    assert len(small.jpeg) < len(f.jpeg)
    assert for_model(f, 768) is small  # same bytes: no second encode, identical request bytes
    assert for_model(f, 0) is f and for_model(f, 2000) is f


def brain(space="norm1000", script="click 500 500\n", elements=True):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(JPEG, W, H, clock.now()))
    store = None
    if elements:
        store = ElementStore()
        store.put(table(seq=ring.newest().seq))
    ks = KillSwitch()
    provider = FakeProvider(script=script)
    b = Brain(provider=provider, decider=FakeDecider({"risk": 0, "step_done": 0.9}), ring=ring,
              executor=Executor(DryRunBackend(), clock, ks), gate=SafetyGate(None), clock=clock, killswitch=ks,
              config=BrainConfig(max_turns=1, verify_done=False, coordinate_space=space),
              printer=lambda m: None, elements=store)
    return b, provider, ring


def test_first_turn_image_is_smaller_only_with_grid_and_table():
    b, _, ring = brain()
    f = ring.newest()
    t = table(seq=f.seq)
    assert b.model_images(1, [f], t)[0].width == 768
    assert b.model_images(2, [f], t)[0] is f  # later turns: full size
    assert b.model_images(1, [f], None)[0] is f  # no element table
    pb, _, _ = brain(space="pixels")
    assert pb.model_images(1, [f], t)[0] is f  # pixel coordinates depend on the image size


def test_grid_click_still_lands_in_frame_pixels_with_a_smaller_image():
    b, provider, _ = brain(script='click 500 500\ndone "ok"\n')
    seen = []
    real = provider.stream

    def spy(messages, *, images=(), **kw):
        seen.append([(i.width, i.height) for i in images])
        return real(messages, images=images, **kw)

    provider.stream = spy
    r = asyncio.run(b.run("click the middle"))
    assert seen == [[(768, 480)]]
    assert b.timings[0].command.startswith(f"click {W // 2} {H // 2}")  # grid 500 500 -> centre of the full frame
    assert r.commands >= 1


def test_request_prefix_matches_the_first_turn_request():
    b, _, ring = brain()
    f = ring.newest()
    t = table(seq=f.seq)
    b.task = "click Search"
    messages, images = b.request_prefix(f, t)
    _, real_messages, real_images = b._turn_request(1, [f], f, t)
    assert messages[0].content == real_messages[0].content  # same system prompt
    assert [i.jpeg for i in images] == [i.jpeg for i in real_images]  # same screenshot bytes


def test_push_to_talk_sends_the_planner_a_one_token_warm_up(monkeypatch):
    from freefall.server import session as session_mod

    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    calls = []

    class Recorder(FakeProvider):
        session_id = None

        def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            calls.append((messages, images, max_tokens, self.session_id))
            return super().stream(messages, images=images, max_tokens=max_tokens)

    monkeypatch.setattr(session_mod, "get_provider", lambda spec, cfg: Recorder(script="x\n"))
    s = Session(Config(provider="openrouter:google/gemini-3.1-flash-lite", decider="fake", stt="fake:x"))
    s.ring.push(Frame(JPEG, W, H, s.clock.now()))

    async def run():
        await s.prewarm()

    try:
        asyncio.run(run())
    finally:
        s.tasks.close()
    (messages, images, max_tokens, session_id), = calls
    assert max_tokens == 1 and messages[0].role == "system" and len(images) == 1
    assert session_id == s.id


def test_push_to_talk_starts_claude_code_ahead_and_sends_it_nothing(monkeypatch):
    from freefall.server import session as session_mod

    started = []

    class Cli(FakeProvider):
        async def prewarm(self, messages):
            started.append(messages[0].role)

        def stream(self, *a, **kw):
            raise AssertionError("no request before the user has finished talking")

    monkeypatch.setattr(session_mod, "get_provider", lambda spec, cfg: Cli(script="x\n"))
    s = Session(Config(provider="claude-code:", decider="fake", stt="fake:x"))
    s.ring.push(Frame(JPEG, W, H, s.clock.now()))
    try:
        asyncio.run(s.prewarm())
    finally:
        s.tasks.close()
    assert started == ["system"] and not s.last_error


def test_no_warm_up_without_a_key_or_with_a_scripted_model(monkeypatch):
    from freefall.server import session as session_mod

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(session_mod, "get_provider", lambda spec, cfg: (_ for _ in ()).throw(AssertionError))
    for spec in ("openrouter:x", "fake:demo"):
        s = Session(Config(provider=spec, decider="fake", stt="fake:x"))
        s.ring.push(Frame(JPEG, W, H, s.clock.now()))
        try:
            asyncio.run(s.prewarm())
        finally:
            s.tasks.close()
