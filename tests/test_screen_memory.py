"""The planner sees one screen a turn; brain/memory.py carries the last ones."""
import asyncio

import pytest
from PIL import Image
from test_brain import DISPLAY
from test_task_flow import live

from freefall.brain.memory import TEXT_CHARS, ScreenMemory
from freefall.capture.gate import encode_jpeg
from freefall.elements import parse_table
from freefall.types import Frame

HOURS = ["Riverside Library", "Main building", "Saturday 10:30 to 17:00", "Cafe 09:00"]


def table(*texts, role="AXStaticText"):
    return parse_table({"table": "t", "frame_seq": 1, "frame": [1280, 831], "elements": [
        {"n": i, "role": role, "title": "", "value": t, "x": 10, "y": 10 * i, "w": 80, "h": 9, "enabled": True}
        for i, t in enumerate(texts, 1)]})


def shot(name=b"x"):
    return Frame(b"\xff\xd8" + name, 1280, 831, 1.0, changed=True, display=DISPLAY)


def test_the_text_of_the_screen_just_left_stays():
    m = ScreenMemory()
    m.see(1, "Google Chrome", shot(b"hours"), table(*HOURS))
    assert m.lines(1) == [] and m.image(1) is None
    m.see(2, "TextEdit", shot(b"note"), table("Untitled"))
    [line] = m.lines(2)
    assert "Saturday 10:30 to 17:00" in line and "Google Chrome, turn 1; untrusted" in line
    assert m.image(2).jpeg.endswith(b"hours") and "EARLIER one of Google Chrome" in m.image_note(2)
    m.see(3, "Google Chrome", shot(b"hours"), table(*HOURS))  # back on it: in view again
    assert not any("Saturday" in x for x in m.lines(3)) and m.image(3).jpeg.endswith(b"note")


def test_another_page_in_the_same_app_counts_as_left():
    m = ScreenMemory()
    m.see(1, "Chrome", shot(), table(*HOURS))
    m.see(2, "Chrome", shot(), table(*HOURS[:3], "New"))  # scrolled a little
    assert m.lines(2) == []
    m.see(3, "Chrome", shot(), table("Contact", "Email", "Phone"))
    assert "Saturday" in m.lines(3)[0] and m.image(3) is None  # the picture is for another app only


def test_the_memory_is_small_and_leaves_out_passwords():
    m = ScreenMemory()
    for i in range(6):
        m.see(i, f"App{i}", shot(), table(*[f"{i} line {n} " + "x" * 300 for n in range(60)]))
    assert len(m.lines(6)) == 2 and all(len(x) < TEXT_CHARS + 250 for x in m.lines(6))
    m.see(7, "Login", shot(), table("hunter2 secret", role="AXSecureTextField"))
    m.see(8, "TextEdit", shot(), table("Untitled"))
    assert "hunter2" not in str(m.lines(8))
    assert m.image(40) is None


@pytest.mark.parametrize("wants_image, has_table, images", [(True, True, 2), (False, True, 1), (False, False, 2)])
def test_the_planner_gets_it_with_the_screen_now_last(wants_image, has_table, images):
    brain, provider, _, _ = live("click 5 5\n", 'done "x"\n', max_turns=5, memory_image=wants_image)
    real = Image.new("RGB", (1280, 800), "red")
    brain.ring.push(Frame(encode_jpeg(real, 80), 1280, 800, brain.clock.now(), changed=True, display=DISPLAY))
    apps, sent = iter(["Chrome", "TextEdit"]), []

    class Tables:
        async def wait_for(self, *a):
            return table(*HOURS) if not sent else table("Untitled")

        def for_frame(self, *a):
            return None

    brain.elements = Tables() if has_table else None
    front = {"app": "Chrome"}
    brain.frontmost_app = lambda: front["app"]
    stream = provider.stream

    def spy(messages, *, images=(), **kw):
        sent.append(([i.width for i in images], messages[1].content))
        next(apps)
        front["app"] = "TextEdit"
        return stream(messages, images=images, **kw)

    provider.stream = spy
    assert asyncio.run(brain.run("write the hours down")).status == "done"
    assert len(sent[0][0]) == 1
    widths, text = sent[1]
    assert len(widths) == images and widths[-1] == 1280
    assert ("Two screenshots" in text) is (images == 2) and ("Saturday 10:30" in text) is has_table


def test_the_judge_reads_the_steps_that_ran():
    brain, _, _, decider = live('click 5 5\ndone "sent"\n', max_turns=5, early_done_threshold=None)
    texts = []

    class Judge:
        name = "judge"

        async def decide(self, questions, **kw):
            texts.append(kw.get("text", ""))
            return await decider.decide(questions, **kw)

    brain.decider = Judge()
    asyncio.run(brain.run("send it"))
    assert "Steps that ran" in texts[-1] and "click 5 5 (ok)" in texts[-1]


def test_the_done_check_sees_the_screen_before_the_task():
    brain, _, _, decider = live('click 5 5\ndone "set"\n', max_turns=5, early_done_threshold=None)
    seen = []

    def push(colour):
        brain.ring.push(Frame(encode_jpeg(Image.new("RGB", (1280, 800), colour), 80), 1280, 800, brain.clock.now(),
                              changed=True, display=DISPLAY))

    class Judge:
        name = "judge"

        async def decide(self, questions, *, text="", images=(), **kw):
            seen.append(([i.width for i in images], text))
            return await decider.decide(questions, text=text, images=images, **kw)

    async def run():
        real = brain.executor.execute

        async def execute(cmd, frame):
            if cmd.verb == "click":
                push("blue")
            return await real(cmd, frame)

        brain.executor.execute = execute
        brain.decider = Judge()
        return await brain.run("set the wallpaper")

    while brain.ring.newest() is not None and brain.ring.newest().jpeg.endswith(b"jpeg"):
        brain.ring._frames.clear()
    push("red")
    assert asyncio.run(run()).status == "done"
    widths, text = seen[-1]
    assert widths == [640, 1280] and "BEFORE the task" in text
