"""Change how Freefall's notes on screen look by asking (overlay_style.py),
as Skydive lets you restyle its overlay."""
import asyncio
import json
import os
import sys

import pytest

from freefall import overlay_style as o
from freefall.commands import CALLOUT_COLORS
from freefall.config import Config
from freefall.server.session import Session

from test_server import client, send, until


@pytest.mark.parametrize("text, size, color, reset", [
    ("make your notes bigger", "+1", None, False),
    ("Freefall, make your text larger please", "+1", None, False),
    ("your labels are too small", "+1", None, False),
    ("your notes are way too big", "-1", None, False),
    ("use green for your notes", None, "green", False),
    ("make the callouts small and red", "small", "red", False),
    ("make the overlay text purple", None, "purple", False),
    ("make the text you show bigger", "+1", None, False),
    ("reset your notes", None, None, True),
])
def test_style_requests(text, size, color, reset):
    c = o.parse(text)
    assert c is not None and (c.size, c.color, c.reset) == (size, color, reset)


@pytest.mark.parametrize("text", [
    "make the text bigger",  # zoom the app: the planner's job
    "zoom in",
    "the notes app is too small",
    "make the notes window bigger",
    "what colour are your notes",
    "send the notes to Bob in red",
    "make your notes",  # no change named
    "",
])
def test_not_style_requests(text):
    assert o.parse(text) is None


def test_changes_step_and_clamp():
    s = o.Style()
    assert o.Change("+1").apply(s).size == "large"
    assert o.Change("+1").apply(o.Style("large")).size == "large"
    assert o.Change("-1").apply(o.Style("small")).size == "small"
    assert o.Change(color="red").apply(o.Style("large")) == o.Style("large", "red")
    assert o.Change(reset=True).apply(o.Style("large", "red")) == o.Style()
    assert o.Style("large", "green").words() == "large and green"


def test_saved_owner_only_and_loaded(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    assert o.load(cfg) == o.Style()
    o.save(cfg, o.Style("large", "green"))
    assert o.load(cfg) == o.Style("large", "green")
    if sys.platform != "win32":
        assert os.stat(tmp_path / o.FILE).st_mode & 0o077 == 0
    (tmp_path / o.FILE).write_text('{"size": "enormous", "color": "#000"}')
    assert o.load(cfg) == o.Style()  # unknown values fall back
    (tmp_path / o.FILE).write_text("not json")
    assert o.load(cfg) == o.Style()


def test_zero_retention_keeps_it_for_this_run_only(tmp_path):
    cfg = Config(data_dir=str(tmp_path), zero_retention=True)
    o.save(cfg, o.Style("large"))
    assert not (tmp_path / o.FILE).exists()


def test_a_line_that_names_its_own_look_keeps_it():
    style = o.Style("large", "green")
    named = o.callout_options('callout 10 10 "Careful" small red', {"size": "small", "color": CALLOUT_COLORS["red"]},
                              style)
    assert named == {"size": "small", "color": CALLOUT_COLORS["red"]}
    plain = o.callout_options('callout 10 10 "Click here"', {"size": "medium", "color": CALLOUT_COLORS["blue"]},
                              style)
    assert plain == {"size": "large", "color": CALLOUT_COLORS["green"]}
    # Words inside the quoted text are not options.
    quoted = o.callout_options('callout 10 10 "small red button" below', {"size": "medium", "color": "#4285ff"},
                               style)
    assert quoted == {"size": "large", "color": CALLOUT_COLORS["green"]}


def test_asking_restyles_without_a_model_and_callouts_follow(tmp_path, monkeypatch):
    async def run():
        async with client("dry-run") as (ws, s):
            s.cfg.data_dir = str(tmp_path)
            await send(ws, "input.text.append", text="Freefall, make your notes bigger and green")
            assert (await until(ws, "say"))["text"] == "Okay, my notes will be large and green."
            await until(ws, "task.updated", state="done")
            assert json.loads((tmp_path / o.FILE).read_text()) == {"size": "large", "color": "green"}
            # A callout the planner writes with no look of its own uses it.
            work = asyncio.create_task(s.call("act", lines=['callout 20 20 "Click Save"']))
            ink = await until(ws, "ink.draw", shape="callout")
            assert ink["params"]["size"] == "large" and ink["color"] == CALLOUT_COLORS["green"]
            await work
        # Next session: still large and green.
        assert Session(Config(data_dir=str(tmp_path))).overlay_style == o.Style("large", "green")

    asyncio.run(run())
