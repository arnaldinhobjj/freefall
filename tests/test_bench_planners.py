"""bench planners and the grounder pointer lane, offline."""
import asyncio

from freefall.bench_planners import ModelResult, Trial, make_scene, pick, run_trial, table
from freefall.point.grounder import GrounderPointer, split_instruction


class Stub:
    """A planner that answers with a click at a fixed spot (or the target)."""

    name = "stub"
    coordinate_space = "pixels"

    def __init__(self, scene=None, at=(1, 1), delay=0.0):
        self.scene, self.at, self.delay = scene, at, delay

    async def stream(self, messages, images=(), max_tokens=200):
        await asyncio.sleep(self.delay)
        if self.scene is not None:
            x0, y0, x1, y1 = self.scene.box
            yield f"click {(x0 + x1) // 2} "
            yield f"{(y0 + y1) // 2}\nwait 100\n"
        else:
            yield f"click {self.at[0]} {self.at[1]}\n"


def test_scenes_are_deterministic_and_inside_the_screen():
    a, b = make_scene(3), make_scene(3)
    assert a.image == b.image and a.target == b.target and a.task == f"Click the {a.target} button"
    x0, y0, x1, y1 = a.box
    assert 0 <= x0 < x1 <= 1280 and 0 <= y0 < y1 <= 800
    assert make_scene(4).image != a.image


def test_trial_hit_and_miss():
    s = make_scene(7)
    hit = asyncio.run(run_trial(Stub(scene=s), s, 0))
    assert hit.hit and hit.first_line_ms is not None and hit.line.startswith("click")
    miss = asyncio.run(run_trial(Stub(at=(2, 2)), s, 0))
    assert not miss.hit and miss.error == ""


def test_pick_is_fastest_accurate():
    def result(name, hits, ms):
        r = ModelResult(name)
        r.trials = [Trial(name, i, first_line_ms=m, hit=h) for i, (h, m) in enumerate(zip(hits, ms))]
        return r

    fast_wrong = result("fast", [True, False, False], [100, 100, 100])
    slow_right = result("slow", [True, True, True], [900, 800, 1000])
    mid_right = result("mid", [True, True, True], [400, 500, 450])
    assert pick([fast_wrong, slow_right, mid_right], 0.9).model == "mid"
    assert pick([fast_wrong], 0.9) is None
    assert "mid" in table([fast_wrong, mid_right])


def test_bench_planners_end_to_end(tmp_path, monkeypatch):
    import json

    from freefall import bench_planners
    from freefall.config import Config

    monkeypatch.setattr("freefall.providers.get_provider", lambda spec, cfg: Stub(at=(5, 5)))
    out = tmp_path / "r.json"
    code = asyncio.run(bench_planners.bench_planners(["stub:a"], Config(), n=2, out=out, printer=lambda *_: None))
    data = json.loads(out.read_text())
    assert code == 1 and data["pick"] is None and data["results"][0]["model"] == "stub:a"


def test_split_instruction():
    assert split_instruction("Click the Apply button") == ("click", "the Apply button")
    assert split_instruction("double click the file report.pdf") == ("double", "the file report.pdf")
    assert split_instruction("Right-click the photo") == ("right", "the photo")
    assert split_instruction("hover over the Share menu") == ("move", "the Share menu")
    assert split_instruction("the Send button") == ("click", "the Send button")
    assert split_instruction("drag the file to the trash") is None
    assert split_instruction("scroll down the list") is None


def test_grounder_pointer_dispatches_one_line():
    class G:
        name = "g"

        async def locate(self, target, frame):
            assert target == "the Apply button"
            return (40, 60)

    class Frames:
        def newest(self):
            return object()

    sent, sources = [], []

    async def dispatch(line, source=None):
        sent.append(line)
        sources.append(source)
        return True

    frames = Frames()
    r = asyncio.run(GrounderPointer(G()).point("Right click the Apply button", frames=frames, dispatch=dispatch))
    assert r.status == "done" and sent == ["click 40 60 right"] and r.lines == sent
    assert sources[0] is not None  # the frame the coordinates came from, for the stale check


def test_grounder_pointer_not_found_and_unsupported():
    class G:
        name = "g"

        async def locate(self, target, frame):
            return None

    class Frames:
        def newest(self):
            return object()

    async def dispatch(line, source=None):  # pragma: no cover - must not be called
        raise AssertionError(line)

    p = GrounderPointer(G())
    assert asyncio.run(p.point("Click Apply", frames=Frames(), dispatch=dispatch)).status == "impossible"
    assert asyncio.run(p.point("scroll down", frames=Frames(), dispatch=dispatch)).status == "impossible"


def test_get_pointer_grounder(monkeypatch):
    from freefall.config import Config
    from freefall.point import get_pointer

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    p = get_pointer("grounder", Config())
    assert p.name.startswith("grounder:gemini-computer-use")
    assert get_pointer("grounder:fake:x", Config()).name == "grounder:fake:x"


def test_only_a_left_click_on_the_target_is_a_hit():
    from freefall.bench_planners import is_hit
    from freefall.commands import parse_line

    box = (10, 10, 50, 30)
    assert is_hit(parse_line("click 20 20"), box)
    assert not is_hit(parse_line("move 20 20"), box)
    assert not is_hit(parse_line("click 20 20 right"), box)
    assert not is_hit(parse_line("click 90 90"), box)


def test_grounder_pointer_applies_the_frame_guard():
    class G:
        name = "g"

        async def locate(self, target, frame):  # pragma: no cover - must not be called
            raise AssertionError("frame uploaded despite the guard")

    class Frames:
        def newest(self):
            class F:
                jpeg = b"x"
            return F()

    def guard(jpeg):
        raise ValueError("lit outside the box")

    async def dispatch(line, source=None):  # pragma: no cover - must not be called
        raise AssertionError(line)

    r = asyncio.run(GrounderPointer(G(), guard=guard).point("Click Apply", frames=Frames(), dispatch=dispatch))
    assert r.status == "error" and "pointer_guard_box" in r.detail


def test_grounder_lane_starts_and_gets_its_own_prompt(monkeypatch):
    from freefall.brain.prompt import system_prompt
    from freefall.cli import pointer_check
    from freefall.config import Config
    from freefall.point import pointer_where

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert pointer_where("grounder:fake:x", Config()) == "grounder model fake:x"
    status, fix = pointer_check(Config(pointer="grounder:fake:x"))
    assert status.startswith("ok") and fix is None
    lane = system_prompt(pointer="grounder")
    assert "Write drag and scroll lines yourself" in lane and "drag or scroll" not in lane


def test_first_command_latency_counts_a_say_before_the_click():
    scene = make_scene(3)

    class SayFirst(Stub):
        async def stream(self, messages, images=(), max_tokens=200):
            yield 'say "On it."\n'
            await asyncio.sleep(0.05)
            x0, y0, x1, y1 = scene.box
            yield f"click {(x0 + x1) // 2} {(y0 + y1) // 2}\n"

    t = asyncio.run(run_trial(SayFirst(), scene, 0))
    assert t.hit and t.first_line_ms is not None and t.first_line_ms < 40
