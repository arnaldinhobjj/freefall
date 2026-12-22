"""Plans that were cut although the screen did what they asked for."""
import asyncio

from freefall.act.executor import ExecResult
from freefall.types import Frame

from test_brain import DISPLAY, make

LIVE = {"dry_run": False, "app_response_timeout_s": 0.01, "early_done_threshold": None}


def push(brain, windows):
    brain.ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), display=DISPLAY, meta={"windows": windows}))


def test_the_window_a_plan_waits_for_does_not_cut_the_plan():
    brain, provider, _, _ = make('click 5 5\nwait window 4000\nclick 10 10\ndone "x"\n', **LIVE)
    push(brain, 1)
    real = brain._dispatch

    async def slow(cmd, *a, **k):  # the gate and the client take a moment
        if cmd.raw == "click 10 10":
            await asyncio.sleep(0.3)
        return await real(cmd, *a, **k)

    brain._dispatch = slow

    async def run():
        job = asyncio.create_task(brain.run("open the dialog"))
        await asyncio.sleep(1.3)  # a slow app: more than a second after the click
        for _ in range(3):  # it draws for a moment
            push(brain, 2)
            await asyncio.sleep(0.12)
        return await job

    result = asyncio.run(run())
    assert result.status == "done" and len(provider.calls) == 1, brain.confirmed


def test_the_app_the_plan_opened_does_not_cut_the_plan():
    """open "Mail" from cold: Mail comes to the front more than a second later."""
    brain, provider, _, _ = make('open "Mail"\nwait 1500\nclick 10 10\ndone "x"\n', **LIVE)
    front = {"app": "Safari"}
    brain.frontmost_app = lambda: front["app"]
    real = brain.executor.execute

    async def execute(cmd, frame):
        if cmd.verb == "open":
            return ExecResult(cmd, posted_t=brain.clock.now())
        return await real(cmd, frame)

    brain.executor.execute = execute

    async def run():
        job = asyncio.create_task(brain.run("mail"))
        await asyncio.sleep(1.15)
        front["app"] = "Mail"
        push(brain, 1)
        return await job

    result = asyncio.run(run())
    assert result.status == "done" and len(provider.calls) == 1, brain.confirmed


def test_an_app_whose_name_only_contains_the_other_is_not_already_in_front():
    brain, *_ = make("")
    for name, front, skip in [("Code", "Xcode", False), ("Word", "1Password", False), ("Mail", "Gmail", False),
                              ("Chrome", "Google Chrome", True), ("Code", "Visual Studio Code", True)]:
        brain.frontmost_app = lambda front=front: front
        assert brain._already_in_front(name) is skip, (name, front)


def test_a_version_number_after_the_name_is_the_same_app():
    brain, *_ = make("")
    for name, front, skip in [("iTerm", "iTerm2", True), ("Code", "Xcode", False), ("Word", "Wordle", False)]:
        brain.frontmost_app = lambda front=front: front
        assert brain._already_in_front(name) is skip, (name, front)
