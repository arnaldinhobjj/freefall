"""Property and fuzz tests for the command parser (commands.py).

- Fragmented streams: however the model's reply is cut into chunks, the
  streaming parser yields exactly what parsing the whole reply at once does.
- Fuzzing: no input makes the parser raise; every command it accepts has
  coordinates inside the frame and survives a round trip through its
  canonical line.
"""
import os

from hypothesis import HealthCheck, given, settings, strategies as st

from freefall.commands import Command, LineParser, Rejected, parse_line

PROPS = settings(max_examples=int(os.environ.get("FREEFALL_PROPERTY_EXAMPLES", "300")), deadline=None,
                 suppress_health_check=[HealthCheck.too_slow])
W, H = 1280, 800

LINES = [
    "click 10 10", "double 640 400", 'type "hello\\nworld"', "press cmd+shift+t", "scroll 100 100 0 -3",
    "drag 1 1 200 200", "move 5 5", "wait 250", 'say "Done, I think."', 'done "all good"', "hold shift",
    "release all", 'open "Safari"', "```", "- click 3 3", "`press return`", "Sure, here is the plan:",
    "click 99999 -5", 'type "unterminated', "  ", "", "press", "frobnicate 1 2", 'note "remember \\"x\\""',
    "click 1.5 2.5", "type 'single quoted'", "inspect 10 10 100 100",
]

script = st.lists(st.sampled_from(LINES) | st.text(max_size=40), max_size=12).map("\n".join)


def describe(parsed):
    return [(type(p).__name__, p.raw, getattr(p, "verb", None), getattr(p, "args", None)) for p in parsed]


def feed_all(text, cuts):
    parser = LineParser(width=W, height=H)
    out = []
    last = 0
    for c in sorted(set(cuts)):
        out += parser.feed(text[last:c])
        last = c
    out += parser.feed(text[last:])
    out += parser.flush()
    return describe(out)


@PROPS
@given(text=script, data=st.data())
def test_chunk_boundaries_never_change_what_is_parsed(text, data):
    cuts = data.draw(st.lists(st.integers(0, len(text)), max_size=20))
    assert feed_all(text, cuts) == feed_all(text, [])


@PROPS
@given(text=script)
def test_one_character_at_a_time_matches_whole(text):
    assert feed_all(text, range(len(text))) == feed_all(text, [])


@PROPS
@given(line=st.text(max_size=120) | st.sampled_from(LINES).flatmap(
    lambda base: st.text(max_size=8).map(lambda junk: base + junk)))
def test_parse_line_never_raises_and_keeps_points_in_the_frame(line):
    p = parse_line(line, width=W, height=H)
    assert p is None or isinstance(p, (Command, Rejected))
    if isinstance(p, Command):
        for kx, ky in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
            if kx in p.args and ky in p.args:
                assert 0 <= p.args[kx] < W and 0 <= p.args[ky] < H, p
        again = parse_line(p.raw, width=W, height=H)
        assert isinstance(again, Command) and again.verb == p.verb and again.args == p.args
