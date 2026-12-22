"""Command lines and instant phrases that were dropped or did the wrong thing."""
import asyncio
import sys

import pytest

from freefall import instant
from freefall.act.events import HeldState, plan_events
from freefall.act.executor import Executor
from freefall.act.keys import parse_combo
from freefall.act.quartz import DryRunBackend
from freefall.clock import SessionClock
from freefall.commands import Command, Rejected, parse_line
from freefall.safety.killswitch import KillSwitch

ELEMENTS = {3: {"role": "AXTextField", "title": "Name"}}
LONE = chr(0xD83D)  # half an emoji


@pytest.fixture(params=["darwin", "win32"])
def platform(request, monkeypatch):
    monkeypatch.setattr(sys, "platform", request.param)
    return request.param


@pytest.mark.parametrize("line, raw", [
    ("- `click 10 20`", "click 10 20"),
    ("1. `press cmd+l`", "press cmd+l"),
    ("* ``move 3 4``", "move 3 4"),
])
def test_bullet_and_backticks_together_still_run(line, raw):
    cmd = parse_line(line)
    assert isinstance(cmd, Command) and cmd.raw == raw


@pytest.mark.parametrize("line, keys", [
    ("press cmd+`", ["cmd", "`"]), ("`press cmd+``", ["cmd", "`"]), ("press `", ["`"]), ("press ,", [","]),
    ("- `press cmd + ``", ["cmd", "`"]),
])
def test_backtick_and_comma_keys(line, keys, platform):
    cmd = parse_line(line)
    assert isinstance(cmd, Command) and cmd.args["keys"] == keys
    if platform == "darwin":  # the Mac app strips a trailing backtick, so the key goes by name
        assert cmd.raw[-1] not in "`," and cmd.as_written[-1] in "`,"


@pytest.mark.parametrize("text", [
    "press command backtick", "press comma", "press plus", "press backspace", "press delete", "press command comma"])
def test_instant_key_line_presses_the_key_that_was_said(text, platform):
    intent = instant.match(text)
    assert intent is not None and intent.kind == "press"
    (line,) = instant.plan(intent, 100, 100)
    cmd = parse_line(line)
    assert isinstance(cmd, Command), line
    assert tuple(cmd.args["keys"]) == intent.keys == tuple(parse_combo(text.removeprefix("press ").replace(" ", "+")))


@pytest.mark.parametrize("line", ["press cmd c", "press cmd k now", "press down 3", "press escape escape", "Press Cmd c"])
def test_press_with_extra_words_is_rejected_not_half_done(line):
    assert isinstance(parse_line(line), Rejected)


@pytest.mark.parametrize("line, key", [
    ("press enter key", "return"), ("Press Enter key", "return"), ("press down arrow", "down"), ("press space bar", "space"),
    ("press enter (submit)", "return"), ("press Return # submit", "return"), ("press shift key", "shift"),
    ("Press Escape // close", "escape"), ("press enter to submit", "return"), ("press tab x3", "tab"),
])
def test_press_with_a_word_about_the_key_still_presses_it(line, key):
    cmd = parse_line(line)
    assert isinstance(cmd, Command) and cmd.args["keys"] == [key]
    assert len(cmd.raw.split()) == 2 and cmd.as_written == line  # clients take one key


def test_a_sentence_about_a_key_does_not_press_it():
    assert parse_line("Press Enter to submit the form") is None


def test_cut_off_or_broken_element_text_is_rejected():
    assert isinstance(parse_line('type #3 "say \\"', elements=ELEMENTS), Rejected)
    assert isinstance(parse_line(f'type #3 "{LONE}"', elements=ELEMENTS), Rejected)
    assert isinstance(parse_line(f'task add "{LONE}"'), Rejected)
    assert parse_line('type #3 "say \\"hi\\""', elements=ELEMENTS).args["text"] == 'say "hi"'


@pytest.mark.parametrize("text", [
    'type "hello" and press "enter"', "type “Ann” and click “Send”", "type 'hello' then click 'Send'",
    "close all tabs", "close other tabs", "close current tab", "close the dialog", "close settings window",
    "close the document", "close the browser", "exit full screen", "exit fullscreen",
    "open up Safari", "open google.com", "open report.pdf", "open the file", "open my browser",
])
def test_these_phrases_go_to_the_model(text):
    assert instant.match(text) is None


@pytest.mark.parametrize("text, kind, body", [
    ('type "a, b and c"', "type", "a, b and c"), ("type 'don't stop'", "type", "don't stop"),
    ('type “she said "hi"”', "type", 'she said "hi"'),
    ("quit Pages", "quit", "Pages"), ("close Windows Media Player", "quit", "Windows Media Player"),
    ("open Safari.app", "open", "Safari.app"), ("open ~/site.old", "open", "~/site.old"),
])
def test_ordinary_phrases_still_match(text, kind, body):
    intent = instant.match(text)
    assert intent is not None and (intent.kind, intent.text) == (kind, body)


def test_typing_emoji_keeps_every_character():
    """One keyboard event carries at most 20 UTF-16 units; an emoji is two."""
    text = "a" + "\U0001f600" * 25
    evs = plan_events(Command("type", {"text": text}, ""), None, HeldState())
    assert "".join(e.text for e in evs) == text
    assert max(len(e.text.encode("utf-16-le")) // 2 for e in evs) <= 20


def test_shortcut_does_not_let_go_of_a_held_modifier():
    async def go():
        backend = DryRunBackend()
        ex = Executor(backend, SessionClock())
        await ex.execute(parse_line("hold shift"), None)
        await ex.execute(parse_line("press shift+down"), None)
        assert ex.held.keys == ["shift"]
        assert [(e.kind, e.key) for e in backend.posted] == [("key_down", "shift"), ("key_down", "down"), ("key_up", "down")]
        await ex.execute(parse_line("release shift"), None)
        assert backend.posted[-1].kind == "key_up" and not ex.held.keys
    asyncio.run(go())


def test_kill_switch_during_a_wait_releases_held_input_at_once():
    async def go():
        backend, ks = DryRunBackend(), KillSwitch()
        ex = Executor(backend, SessionClock(), ks)
        await ex.execute(parse_line("hold mouse"), None)
        run = asyncio.create_task(ex.execute(parse_line("wait 5000"), None))
        await asyncio.sleep(0.05)
        ks.trigger("Esc pressed twice")
        async with asyncio.timeout(1):
            res = await run
        assert res.error == "stopped by kill switch"
        assert backend.posted[-1].kind == "mouse_up"
    asyncio.run(go())


@pytest.mark.parametrize("name", [
    "Paint.NET", "notepad.exe", "Battle.net", "draw.io", "Obsidian.md", "Tor Browser", "DuckDuckGo Browser", "Control Panel"])
def test_apps_with_a_dot_or_browser_in_the_name_open_and_quit(name):
    for verb, kind in (("open", "open"), ("quit", "quit"), ("close", "quit")):
        intent = instant.match(f"{verb} {name}")
        assert intent is not None and (intent.kind, intent.text) == (kind, name)
