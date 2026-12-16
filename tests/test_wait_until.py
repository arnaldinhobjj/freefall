"""`wait idle|window|for "Name"`: the brain waits on what the client sends."""
import asyncio

from freefall.commands import Command, Rejected, parse_line
from freefall.elements import ElementStore
from freefall.types import Frame

from test_brain import DISPLAY, make


def test_parse_wait_until_lines():
    assert parse_line("wait idle").args == {"until": "idle", "ms": 5000}
    assert parse_line("wait window 2000").args == {"until": "window", "ms": 2000}
    c = parse_line('wait for "Saved" 3000')
    assert isinstance(c, Command) and c.verb == "wait_until" and c.args == {"until": "element", "ms": 3000, "name": "Saved"}
    assert parse_line('wait for "Export done"').args["name"] == "Export done"
    assert parse_line("wait 500").args == {"ms": 500}
    for bad in ("wait idle soon", "wait idle 20000", "wait for Saved", 'wait for "" 100', "wait window -5"):
        assert isinstance(parse_line(bad), Rejected), bad


def run_wait(brain, line, during=None):
    async def go():
        task = asyncio.create_task(during()) if during else None
        out = await brain._wait_until(parse_line(line))
        if task:
            await task
        return out
    return asyncio.run(go())


def test_wait_idle_returns_once_frames_stop():
    brain, *_ = make(['done "x"\n'])
    assert run_wait(brain, "wait idle 2000") == "screen idle"


def test_wait_window_sees_a_new_window():
    brain, *_ = make(['done "x"\n'])
    brain.ring.newest().meta["windows"] = 1

    async def dialog():
        await asyncio.sleep(0.15)
        f = Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), display=DISPLAY)
        f.meta["windows"] = 2
        brain.ring.push(f)
    assert run_wait(brain, "wait window 2000", dialog) == "a window opened"
    assert run_wait(brain, "wait window 100") == "timed out"


def test_wait_for_finds_an_element_by_name():
    brain, *_ = make(['done "x"\n'])
    brain.elements = ElementStore()

    async def appear():
        await asyncio.sleep(0.15)
        brain.elements.receive({"table": "e1", "frame_seq": 1, "frame": [1280, 831], "elements": [
            {"n": 1, "role": "AXStaticText", "value": "All changes saved", "x": 10, "y": 10, "w": 200, "h": 20}]})
    assert run_wait(brain, 'wait for "changes SAVED" 2000', appear) == "found"
    assert run_wait(brain, 'wait for "Missing" 100') == "timed out"


def test_wait_until_runs_in_the_brain_and_reaches_the_history():
    brain, provider, backend, _ = make(['wait idle 1000\ndone "x"\n'])
    asyncio.run(brain.run("t"))
    assert any(c.startswith("wait idle 1000 (screen idle") for c in brain.confirmed) or any(
        "wait idle 1000 (screen idle)" in m.content for call in provider.calls for m in call["messages"])
    assert not [e for e in backend.posted if getattr(e, "kind", "") == "wait"]
