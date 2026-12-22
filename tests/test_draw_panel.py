"""Freehand strokes and side panels: parsed by the brain, drawn by the app."""
import asyncio
from types import SimpleNamespace

import pytest

from freefall.commands import GUIDE_VERBS, MUTATING, Command, Rejected, grid_to_frame, parse_line
from freefall.config import Config
from freefall.server.dispatch import CALLOUT_STAY_MS, WireSink
from freefall.server.session import Session


def parse(line):
    return parse_line(line, width=1000, height=800)


def test_draw_takes_points_and_a_colour():
    c = parse("draw 10 20 30 40, 50 60 green")
    assert isinstance(c, Command) and c.verb == "draw"
    assert c.args == {"x": 10, "y": 20, "points": [[10, 20], [30, 40], [50, 60]], "color": "#22a06b"}


def test_draw_on_the_grid_scales_every_point():
    c = parse_line("draw 0 0 500 500 250 750", width=1000, height=1000)
    out = grid_to_frame(c, 2000, 1000)
    assert out.args["points"] == [[0, 0], [1000, 500], [500, 750]] and (out.args["x"], out.args["y"]) == (0, 0)
    assert parse_line(out.raw, width=2000, height=1000).args == out.args


@pytest.mark.parametrize("line", ["draw 1 1", "draw 1 1 2", "draw 1 1 1 1", "draw 1 1 5000 5", "draw 1 1 5 5 pink",
                                  "draw " + "1 2 3 4 " * 31, 'panel "Only a title"', 'panel "T" "x" below',
                                  'panel "" "x"', 'panel "T" "' + "x" * 601 + '"'])
def test_bad_lines_are_refused_with_a_reason(line):
    assert isinstance(parse(line), Rejected)


@pytest.mark.parametrize("line", ["Draw a circle around it", "draw the owl", "Panel discussion at 5", "panel left"])
def test_prose_is_not_a_command(line):
    assert parse(line) is None


def test_panel_keeps_its_lines():
    c = parse(r'panel "Scores" "Ajax 2\nPSV 1" left red')
    assert c.args == {"title": "Scores", "text": "Ajax 2\nPSV 1", "side": "left", "color": "#e5484d"}


def test_both_only_show():
    assert {"draw", "panel"} <= GUIDE_VERBS and not {"draw", "panel"} & MUTATING


@pytest.mark.parametrize("mode", ["guide", "background"])
def test_the_app_is_sent_drawings_that_stay(mode):
    sent = []

    async def emit(kind, **data):
        sent.append((kind, data))

    s = SimpleNamespace(mode=mode, emit=emit, clock=SimpleNamespace(now=lambda: 0.0), cfg=Config())
    sink = WireSink.__new__(WireSink)
    sink.s, sink.scripted = s, False
    for line in ["draw 1 2 3 4", 'panel "T" "a"']:
        assert asyncio.run(sink.execute(parse(line), None)).error is None
    path, panel = (d for _, d in sent)
    assert path == {"shape": "path", "params": {"x": 1, "y": 2, "points": [[1, 2], [3, 4]]}, "color": "#4285ff",
                    "ttl_ms": CALLOUT_STAY_MS}
    assert panel["shape"] == "panel" and panel["params"] == {"title": "T", "text": "a", "side": "right"}


def test_a_panels_title_and_text_are_checked_before_they_show():
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    number = "4242 4242 4242 4242"
    out = s.checked_words("ink.draw", {"shape": "panel", "params": {
        "title": f"Card {number}", "text": f"pay with {number}", "side": "left"}})
    assert number not in str(out) and out["params"]["side"] == "left"
    assert "won't read that out" in out["params"]["title"] and "won't read that out" in out["params"]["text"]
    plain = {"shape": "panel", "params": {"title": "Scores", "text": "Ajax 2\nPSV 1", "side": "left"}}
    assert s.checked_words("ink.draw", plain) == plain  # line breaks stay
