"""Instant commands: matched before any model call, run through the safety
gate and the session's mode. No TCP, no model, no key, no real input."""

import asyncio
import json
import socket
import statistics
import sys
import time
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from freefall import instant
from freefall.commands import Command, Rejected, parse_line
from freefall.config import Config
from freefall.safety.gate import SafetyGate
from freefall.server import Hub
from freefall.server.session import HEADER

from ws_test_server import socket_dir, ws_connection

ZOOM = "control" if sys.platform == "win32" else "cmd"  # Win+= is the Magnifier


# ------------------------------------------------------------------ grammar
@pytest.mark.parametrize(
    "text, kind, extra",
    [
        ("scroll down", "scroll", dict(dy=360)),
        ("Scroll up 5", "scroll", dict(dy=-600)),
        ("scroll down by 2 notches", "scroll", dict(dy=240)),
        ("scroll down a bit", "scroll", dict(dy=120)),
        ("scroll up a lot", "scroll", dict(dy=-960)),
        ("please scroll down.", "scroll", dict(dy=360)),
        ("next tab", "press", dict(keys=("control", "tab"))),
        ("go to the previous tab", "press", dict(keys=("control", "shift", "tab"))),
        ("zoom in", "press", dict(keys=(ZOOM, "="))),
        ("zoom out", "press", dict(keys=(ZOOM, "-"))),
        ("press cmd+t", "press", dict(keys=("cmd", "t"))),
        ("press command shift t", "press", dict(keys=("cmd", "shift", "t"))),
        ("press return", "press", dict(keys=("return",))),
        ("click", "click", dict(count=1, button="left")),
        ("double click", "click", dict(count=2)),
        ("right-click here", "click", dict(button="right")),
        ("type hello world", "type", dict(text="hello world")),
        ('type "see you at 5, ok"', "type", dict(text="see you at 5, ok")),
        ("open Safari", "open", dict(text="Safari")),
        ("open the Downloads folder", "open", dict(text="Downloads")),
        ("open System Settings", "open", dict(text="System Settings")),
        ("open ~/Projects", "open", dict(text="~/Projects")),
    ],
)
def test_grammar_matches(text, kind, extra):
    m = instant.match(text)
    assert m is not None and m.kind == kind
    for k, v in extra.items():
        assert getattr(m, k) == v


@pytest.mark.parametrize(
    "text",
    [
        "find the cheapest flight to Lisbon",
        "open settings and turn on dark mode",
        "open a new tab",
        "open the file in Preview",
        "type a reply to Anna",
        "type thanks, see you then",
        "scroll down and click buy",
        "scroll down 500",
        "again",  # no scroll yet
        "a little more",
        "",
        "   ",
        "type",
        "open",
    ],
)
def test_everything_else_goes_to_the_model(text):
    assert instant.match(text) is None


def test_again_and_a_little_more_only_within_15_s_of_a_scroll():
    last = (100.0, 0, 360)
    again = instant.match("again", last_scroll=last, now=114.9)
    assert again.kind == "repeat" and again.scale == 1.0
    more = instant.match("a little more", last_scroll=last, now=101)
    assert more.kind == "repeat" and more.scale == 0.5
    assert instant.plan(more, 200, 100) == ["scroll 100 50 0 180"]
    assert instant.plan(again, 200, 100) == ["scroll 100 50 0 360"]
    assert instant.match("again", last_scroll=last, now=115.1) is None
    assert instant.match("keep going", last_scroll=(0, 0, -120), now=3).dy == -120
    # Half of a one-line scroll is still one line, same direction.
    assert instant.plan(instant.match("a bit more", last_scroll=(0, 0, -40), now=1), 10, 10) == ["scroll 5 5 0 -40"]


def test_plan_lines_parse_and_pass_through_the_gate():
    lines = []
    for text in ["scroll down", "next tab", "zoom in", "press cmd+t", "type hi", "open Safari"]:
        lines += instant.plan(instant.match(text), 640, 400)
    assert lines == [
        "scroll 320 200 0 360", "press control+tab", f"press {ZOOM}+=", "press cmd+t", 'type "hi"', 'open "Safari"',
    ]
    for line in lines:
        assert isinstance(parse_line(line, width=640, height=400), Command)
    # The click needs the pointer; outside the frame it is refused.
    click = instant.match("click")
    assert instant.plan(click, 640, 400, (10, 20)) == ["click 10 20"]
    assert instant.plan(instant.match("right click"), 640, 400, (10, 20)) == ["click 10 20 right"]
    assert instant.plan(instant.match("double click"), 640, 400, (10, 20)) == ["double 10 20"]
    with pytest.raises(instant.InstantError):
        instant.plan(click, 640, 400, None)
    with pytest.raises(instant.InstantError):
        instant.plan(click, 640, 400, (700, 20))
    # Scrolls land at the pointer when it is over the frame.
    assert instant.plan(instant.match("scroll up"), 640, 400, (5, 6)) == ["scroll 5 6 0 -360"]


def test_open_is_a_gated_command():
    cmd = parse_line('open "Safari"')
    assert isinstance(cmd, Command) and cmd.verb == "open" and cmd.args["text"] == "Safari"
    assert isinstance(parse_line('open ""'), Rejected)
    assert SafetyGate().needs_risk_check(cmd)
    # Scrolls and the tab and zoom combos are navigation: no risk call.
    for text in ["scroll down", "next tab", "previous tab", "zoom in", "zoom out"]:
        line = instant.plan(instant.match(text), 640, 400)[0]
        assert not SafetyGate().needs_risk_check(parse_line(line, width=640, height=400)), line
    # Dangerous text typed instantly is still denied by the gate's rules.
    deny = asyncio.run(SafetyGate().check(parse_line(instant.plan(instant.match('type "sudo rm -rf /"'), 10, 10)[0])))
    assert deny.action == "deny"


def test_pointer_maps_through_region_or_display():
    class F:
        width, height = 128, 96
        meta = {"display": 7}

    displays = {7: {"id": 7, "width_pt": 64, "height_pt": 48, "scale": 2, "origin": [100, 50]}}
    assert instant.pointer_in_frame(110, 60, F, displays) == (20, 20)
    assert instant.pointer_in_frame(99, 60, F, displays) is None
    assert instant.pointer_in_frame(110, 60, F, {}) is None
    F.meta = {"display": 7, "region": [0, 0, 256, 192]}
    assert instant.pointer_in_frame(128, 96, F, displays) == (64, 48)
    assert instant.pointer_in_frame(float("nan"), 1, F, displays) is None


# ------------------------------------------------------------- session wire
def frame(seq=17):
    buf = BytesIO()
    Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data


def _windows_loopback(address) -> bool:
    return sys.platform == "win32" and address[0] in ("127.0.0.1", "::1")


class NoNetwork:
    """Fails and counts any attempt to reach the network (unix sockets pass).

    On Windows, loopback passes too: asyncio's self-pipe there is a TCP
    socketpair on 127.0.0.1, and the test transport is a loopback port."""

    def __init__(self, monkeypatch):
        self.calls = []
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        me = self

        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6) and not _windows_loopback(address):
                me.calls.append(("connect", address))
                raise AssertionError(f"network call to {address}")
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6) and not _windows_loopback(address):
                me.calls.append(("connect_ex", address))
                raise AssertionError(f"network call to {address}")
            return real_connect_ex(sock, address)

        def getaddrinfo(*args, **kwargs):
            me.calls.append(("getaddrinfo", args[:2]))
            raise AssertionError("DNS lookup")

        def no_model(*args, **kwargs):
            me.calls.append(("model", args[:1]))
            raise AssertionError("a model was built")

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        monkeypatch.setattr("freefall.server.session.get_provider", no_model)


@asynccontextmanager
async def client(mode="dry-run", **cfg):
    # A real provider and decider spec with no key set: instant commands must
    # not need either.
    config = Config(**{"provider": "openai:gpt-6-luna", "decider": "openai:gpt-6-luna", "stt": "fake:search", **cfg})
    hub = Hub(config)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws, "session.create", mode=mode, modes=["dry-run", "background", "drive"], drive_consent=True,
                displays=[dict(id=7, width_pt=64, height_pt=48, scale=2, origin=[100, 50])],
            )
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def ack(ws, c, ok=True, error=None):
    r = dict(cmd_id=c["cmd_id"], at=1, ok=ok)
    if error:
        r["error"] = error
    await send(ws, "computer.command.results", results=[r])


def test_done_check_scroll_down_text_to_posted_event_under_50_ms_no_network(monkeypatch):
    """Done check: typed "scroll down" -> `computer.commands` posted to the
    client and acknowledged, under 50 ms, with zero network calls."""
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    net = NoNetwork(monkeypatch)
    to_command, to_ack = [], []

    async def run():
        async with client("dry-run") as (ws, s):
            for _ in range(7):
                t0 = time.perf_counter()
                await send(ws, "input.text.append", text="scroll down")
                c = (await until(ws, "computer.commands"))["cmds"][0]
                to_command.append((time.perf_counter() - t0) * 1000)
                assert c["line"] == "scroll 64 48 0 360" and c["mode"] == "dry-run"
                await ack(ws, c)
                report = await until(ws, "clock.report", cmd_id=c["cmd_id"])
                to_ack.append((time.perf_counter() - t0) * 1000)
                assert report["inf"] is not None
                await until(ws, "computer.label.updated", label="Listening")
                await asyncio.wait_for(s.job, 1)

    asyncio.run(run())
    print(f"\ninstant scroll: text->posted median {statistics.median(to_command):.1f} ms "
          f"(max {max(to_command):.1f}), text->acknowledged median {statistics.median(to_ack):.1f} ms "
          f"(max {max(to_ack):.1f}), network calls {len(net.calls)}")
    assert net.calls == []
    assert statistics.median(to_command) < 50
    assert statistics.median(to_ack) < 50


def test_instant_runs_through_gate_and_mode(monkeypatch):
    NoNetwork(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            await send(ws, "input.text.append", text="next tab")
            safety = await until(ws, "computer.safety.finished")
            assert safety["outcome"] == "allow"  # control+tab is a safe navigation combo
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press control+tab" and c["mode"] == "background"
            await ack(ws, c)
            done = await until(ws, "task.updated", state="done")
            assert done["title"] == "next tab"
            await asyncio.wait_for(s.job, 1)

            # The gate's rules apply: dangerous text is denied, nothing is sent.
            await send(ws, "input.text.append", text='type "sudo rm -rf ~"')
            assert (await until(ws, "computer.safety.finished"))["outcome"] == "block"
            err = await until(ws, "error", code="instant")
            assert "did not run" in err["message"]
            await asyncio.wait_for(s.job, 1)
            assert not any(v == "type" for _, v, _ in s.acted)

    asyncio.run(run())


def test_again_repeats_the_last_scroll_and_click_uses_the_pointer(monkeypatch):
    NoNetwork(monkeypatch)

    async def run():
        async with client("drive") as (ws, s):
            await send(ws, "input.text.append", text="scroll down 2", pointer=dict(x=110, y=60))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "scroll 20 20 0 240" and c["mode"] == "drive"
            await ack(ws, c)
            await asyncio.wait_for(s.job, 1)
            # No pointer with this request (typed): the frame centre.
            await send(ws, "input.text.append", text="a little more")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "scroll 64 48 0 120"
            await ack(ws, c)
            await asyncio.wait_for(s.job, 1)
            # A typed "click" has no pointer: nothing is clicked.
            await send(ws, "input.text.append", text="click")
            assert "pointer" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(s.job, 1)
            await send(ws, "input.text.append", text="click", pointer=dict(x=110, y=60))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 20 20" and c["target"] == dict(x=20, y=20, display=7)
            await ack(ws, c)
            await asyncio.wait_for(s.job, 1)
            # Outside the frame: no click, a plain-words error.
            await send(ws, "input.text.append", text="click", pointer=dict(x=10, y=10))
            assert "pointer" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(s.job, 1)
            # A client refusal ends the instant task with its reason.
            await send(ws, "input.text.append", text="open Nonexistent App")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "Nonexistent"'
            await ack(ws, c, ok=False, error="open_not_found")
            assert "no app or folder" in (await until(ws, "error", code="instant"))["message"]

    asyncio.run(run())


def test_spoken_click_lands_at_the_pointer_from_push_to_talk(monkeypatch):
    """Voice: synthesized PCM and a fake recognizer, never the microphone."""
    NoNetwork(monkeypatch)

    async def run():
        async with client("dry-run", stt="fake:click") as (ws, s):
            await ws.send(HEADER.pack(2, 0, 1) + bytes(4800))
            await send(ws, "input.audio.end", pointer=dict(x=132, y=74))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 64 48" and c["mode"] == "dry-run"
            await ack(ws, c)
            await until(ws, "task.updated", title="click", state="done")

    asyncio.run(run())


def test_unmatched_text_still_goes_to_the_model(monkeypatch):
    built = []

    class Planner:
        name = "fake:test"
        timing = None

        async def stream(self, *a, **kw):
            yield 'done "ok"\n'

    def provider(*args, **kwargs):
        built.append(args[0])
        return Planner()

    monkeypatch.setattr("freefall.server.session.get_provider", provider)

    async def run():
        async with client("dry-run", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="find the cheapest flight")
            await until(ws, "computer.label.updated", label="Thinking")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])  # the model's done line
            await asyncio.wait_for(s.job, 3)
            # "again" with no scroll in the last 15 s is not instant either.
            await send(ws, "input.text.append", text="again")
            await until(ws, "computer.label.updated", label="Thinking")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await asyncio.wait_for(s.job, 3)

    asyncio.run(run())
    assert built == ["openai:gpt-6-luna", "openai:gpt-6-luna"]


# ------------------------------------------------- click an element by name
from freefall.elements import parse_table

TABLE = parse_table({
    "table": "t1", "frame_seq": 1, "frame": [640, 400],
    "elements": [
        {"n": 1, "role": "AXButton", "title": "Send", "x": 10, "y": 10, "w": 60, "h": 20},
        {"n": 2, "role": "AXButton", "title": "Save…", "x": 80, "y": 10, "w": 60, "h": 20},
        {"n": 3, "role": "AXLink", "title": "Save…", "x": 80, "y": 50, "w": 60, "h": 20},
        {"n": 4, "role": "AXButton", "title": "Archive", "x": 150, "y": 10, "w": 60, "h": 20, "enabled": False},
        {"n": 5, "role": "AXStaticText", "title": "Inbox", "x": 10, "y": 90, "w": 60, "h": 20},
        {"n": 6, "role": "AXButton", "title": "Inbox", "x": 10, "y": 130, "w": 60, "h": 20},
        {"n": 7, "role": "AXButton", "title": "OK", "x": 10, "y": 170, "w": 60, "h": 20},
        {"n": 8, "role": "AXButton", "title": "OK", "x": 80, "y": 170, "w": 60, "h": 20},
    ],
})


@pytest.mark.parametrize("text,name,role", [
    ("click Send", "Send", ""),
    ("click the Send button", "Send", "button"),
    ("press the blue button", "blue", "button"),
    ('click "Add to cart"', "Add to cart", ""),
    ("tap on Sign in", "Sign in", ""),
    ("please click Save link", "Save", "link"),
])
def test_named_clicks_are_candidates(text, name, role):
    m = instant.match(text)
    assert m is not None and m.kind == "named" and m.text == name and m.role == role


@pytest.mark.parametrize("text", ["click here", "press cmd+t", "press enter", "click it"])
def test_named_never_takes_pointer_clicks_or_key_chords(text):
    assert instant.match(text).kind in {"click", "press"}


@pytest.mark.parametrize("text,element", [
    ("click Send", 1),
    ("click the save button", 2),  # case and the trailing ellipsis do not matter
    ("click the Save link", 3),
    ("click Inbox", 6),  # the button wins over static text of the same name
])
def test_named_resolves_to_exactly_one_element(text, element):
    r = instant.resolve(instant.match(text), TABLE)
    assert r is not None and r.kind == "element" and r.element == element
    assert instant.plan(r, 640, 400) == [f"press #{element}"]


@pytest.mark.parametrize("text", [
    "click Save",  # a button and a link: ambiguous
    "click OK",  # two buttons
    "click Archive",  # disabled
    "click Reply",  # not on screen
    "press the blue button",
])
def test_named_falls_back_to_the_model(text):
    assert instant.resolve(instant.match(text), TABLE) is None
    assert instant.resolve(instant.match("click Send"), None) is None  # no table


def test_clear_your_notes_is_instant_and_a_bare_clear_is_not():
    for text in ["clear your notes", "Freefall, clear your drawings", "remove all of your marks",
                 "erase all your arrows", "please hide your notes", "clear your panel", "clear your labels",
                 "close your panel", "dismiss your callout"]:
        i = instant.match(text)
        assert i is not None and i.kind == "clear", text
        assert instant.plan(i, 100, 100) == ["clear"]
    for text in ["clear", "clear the field", "clear my notes", "remove the highlights", "clear the screen",
                 "clear your notes in Bear"]:
        i = instant.match(text)
        assert i is None or i.kind != "clear", text


SHOWN = ["clear the arrows", "remove the notes", "clear the drawings", "hide the panel", "erase those circles",
         "remove all the highlights", "clear all of these marks", "clear all arrows", "clear the screen",
         "Freefall, clear the screen please", "close the panel"]


@pytest.mark.parametrize("text", SHOWN)
def test_the_arrows_are_freefalls_only_while_its_ink_is_up(text):
    assert instant.match(text, inked=True).kind == "clear"
    i = instant.match(text)
    assert i is None or i.kind != "clear"


def test_ink_up_does_not_widen_anything_else():
    # "close the notes" is the Notes app; the rest name the user's own things.
    assert instant.match("close the notes", inked=True).kind == "quit"
    for text in ["clear", "clear my notes", "remove the highlights in the report", "clear the field", "clear the table",
                 "remove the notes and save", "delete the notes"]:
        i = instant.match(text, inked=True)
        assert i is None or i.kind != "clear", text


def test_the_session_knows_whether_its_ink_is_still_up():
    from freefall.server.session import Session

    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        t = [10.0]
        s.clock.now = lambda: t[0]
        assert not s.inked
        await s.emit("ink.draw", shape="rect", params={}, ttl_ms=1200)  # an inspect cue
        assert not s.inked
        await s.emit("ink.draw", shape="callout", params={"text": "x"}, ttl_ms=12_000)
        t[0] += 5
        await s.emit("ink.draw", shape="path", params={}, ttl_ms=3000)  # a shorter one does not cut it
        t[0] += 6
        assert s.inked
        t[0] += 2
        assert not s.inked  # faded
        await s.emit("ink.draw", shape="panel", params={"text": "x", "title": "t"}, ttl_ms=3_600_000)
        assert s.inked
        await s.emit("ink.draw", shape="clear", params={})
        assert not s.inked

    asyncio.run(run())


def test_clear_the_arrows_end_to_end():
    from test_server import ack, client

    async def commands(ws):
        while True:
            ev = json.loads(await asyncio.wait_for(ws.recv(), 3))
            if ev["type"] == "computer.commands":
                return ev["data"]["cmds"][0]

    async def run():
        async with client("background") as (ws, s):
            kinds = []
            s.start_instant = lambda text, intent, *a, **k: kinds.append(intent.kind)
            for ok in (False, True):  # refused by the app: nothing is up
                work = asyncio.create_task(s.call("act", lines=["arrow 1 1 30 30"]))
                c = await commands(ws)
                await ack(ws, c, ok=ok)
                if not ok:
                    await ws.send(frame(18))
                await work
                assert s.inked is ok
            await s.start("clear the arrows")
            assert kinds == ["clear"]
            work = asyncio.create_task(s.call("act", lines=["clear"]))
            await ack(ws, await commands(ws))
            await work
            assert not s.inked
            assert instant.match("remove the highlights", inked=s.inked) is None  # a task for the planner

    asyncio.run(run())
