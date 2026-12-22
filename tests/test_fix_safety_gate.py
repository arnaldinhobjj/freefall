"""Ways an acting step used to reach the computer without the question the
safety gate should have asked, and the state the gate keeps between steps."""
import asyncio
import json
import sys

import pytest

from freefall.commands import parse_line
from freefall.safety.gate import SafetyGate

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell rules")
BUY = {1: {"n": 1, "role": "AXButton", "title": "Buy now", "x": 1, "y": 1, "w": 5, "h": 5},
       2: {"n": 2, "role": "AXTextField", "title": "Command", "x": 1, "y": 9, "w": 5, "h": 5}}


def cmd(line):
    return parse_line(line, width=100, height=100, elements=BUY)


def gate(front="Terminal", target=None, full=True, **kw):
    g = SafetyGate(None, live=False, full_access=full, frontmost=front if callable(front) else lambda: front, **kw)
    g.target_app = lambda: target
    return g


def run(g, *lines):
    async def go():
        return [await g.check(cmd(line), None, "tidy up") for line in lines]

    return asyncio.run(go())


def deletes(v):
    return v.action == "confirm" and v.reason.startswith("deletes")


@posix
def test_a_background_terminal_is_a_terminal():
    # Background input goes to the target while another app is in front.
    first, ret = run(gate("Safari", "Terminal"), 'type "rm -r ~/Documents"', "press return")
    assert deletes(first) and deletes(ret)
    first, ret = run(gate("Safari", "Terminal", full=False), 'type "python x.py"', "press return")
    assert first.action == ret.action == "confirm"
    assert deletes(run(gate("Safari", "Code"), 'type "rm -r ~/Documents"')[0])


@posix
def test_a_terminal_the_plan_opened_counts_before_the_client_reports_it():
    _, v = run(gate("Finder"), 'open "Terminal"', 'type "rm -r ~/Documents"')
    assert deletes(v)


@posix
@pytest.mark.parametrize("lines", [
    [r'type "rm -r ~/Documents\n"'],
    [r'type "ls\nrm -r ~/Documents\nls"'],
    ['type "r"', r'type "m -r ~/Documents\n"'],
])
def test_a_typed_line_break_does_not_hide_a_removal_in_full_access(lines):
    assert deletes(run(gate(), *lines)[-1])


@posix
def test_the_ais_own_delete_with_a_line_break_still_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    mine = tmp_path / "scratch"
    v, = run(gate(created={str(mine)}), rf'type "rm {mine}\n"')
    assert v.action == "allow"


def test_suspected_injection_does_not_lift_the_money_and_delete_questions():
    for front in ("Safari", "System Settings"):
        g = gate(front)
        g.suspicious = True
        assert run(g, "press #1")[0].action == "confirm"
        assert run(g, "press cmd+delete")[0].reason == "deletes: cmd+delete"
        assert run(g, 'type "hello"')[0].action == "allow"
    g = gate()
    g.suspicious = True
    if sys.platform != "win32":
        assert deletes(run(g, 'type "rm -r ~/Documents"')[0])


def test_a_line_break_does_not_hide_paying_in_full_access():
    async def go(text):
        return await gate("Safari").check(cmd(text), None, "Task: pay the invoice")

    assert asyncio.run(go(r'type "4 July\n"')).action == "confirm"


def test_a_held_modifier_completes_a_delete_shortcut():
    for full in (True, False):
        v = run(gate("Finder", full=full), "hold cmd", "press backspace")[1]
        assert deletes(v)
    assert run(gate("Finder"), "hold cmd", "release cmd", "press backspace")[2].action == "allow"


def test_holding_a_key_is_checked_like_pressing_it():
    assert run(gate(full=False), "hold return")[0].action == "confirm"
    assert run(gate("1Password"), "hold a")[0].action == "deny"
    assert run(gate("Safari", full=False), "hold w", "hold shift")[1].action == "allow"


def test_control_m_and_j_are_return_in_a_terminal_only():
    for combo in ("press control+m", "press control+j"):
        assert run(gate(full=False), combo)[0].action == "confirm"
        assert run(gate("Notes", full=False), combo)[0].action == "allow"


def test_the_terminal_rule_runs_again_in_command_order():
    # Both lines assessed while Finder was in front, run after Terminal came up.
    front = ["Finder"]
    g = gate(lambda: front[0], full=False)

    async def go():
        lines = [cmd('type "python x.py"'), cmd("press return")]
        early = [await g.assess(c) for c in lines]
        front[0] = "Terminal"
        return [await g.finalize(c, v) for c, v in zip(lines, early)]

    assert [v.action for v in asyncio.run(go())] == ["confirm", "confirm"]


# ------------------------------------------------------ keys that type text


@posix
def test_text_typed_partly_with_key_presses_is_checked_as_one_line():
    v = run(gate(), 'type "rm"', "press space", 'type "-rf ~"')
    assert v[-1].action == "deny"
    v = run(gate(), 'type "rm -r -"', "press f")
    assert v[-1].action == "deny"
    v = run(gate(), "press r", "press m", "press space", 'type "-r ~/Documents"', "press return")
    assert deletes(v[-1])


@posix
def test_typing_on_after_an_element_was_typed_into_is_one_line():
    v = run(gate("Safari"), 'type #2 "rm -r"', 'type "f ~"')
    assert v[-1].action == "deny"


def live_gate(asked, **kw):
    async def confirm(c, v):
        asked.append(c.raw)
        return True

    return SafetyGate(None, live=True, full_access=True, confirm=confirm, frontmost=lambda: "Terminal", **kw)


@posix
def test_a_yes_does_not_cover_a_line_shortened_with_backspace():
    asked = []
    run(live_gate(asked), 'type "rm -r ~/Documents/x"', "press backspace", "press return")
    assert asked == ['type "rm -r ~/Documents/x"', "press return"]


@posix
def test_control_c_drops_the_line():
    asked = []
    run(live_gate(asked), 'type "rm -r ~/Old"', "press control+c", 'type "ls"', "press return")
    assert asked == ['type "rm -r ~/Old"']


# --------------------------------------------------- the AI's own files


@posix
@pytest.mark.parametrize("line", ["rmdir {}", "mv {} {}2", "rm {}", "rm -r '{}'"])
@pytest.mark.parametrize("full", [True, False])
def test_any_removal_forgets_the_path(tmp_path, monkeypatch, line, full):
    # The user may make their own folder there later: not the AI's to delete.
    monkeypatch.setenv("HOME", str(tmp_path))
    mine = tmp_path / "scratch"
    g = gate(full=full, created={str(mine), str(mine / "in"), str(tmp_path / "other")})
    run(g, f'type "{line.format(mine, mine)}"')
    assert g.created == {str(tmp_path / "other")}


@posix
def test_text_for_a_background_notes_window_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    g = gate("Terminal", "Notes")
    run(g, f'type "mkdir {tmp_path}/reports"')
    assert not g.created


@posix
def test_a_refused_step_leaves_no_trace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    mine = str(tmp_path / "scratch")
    g = gate(created={mine})
    for line in (f"mkdir {tmp_path}/new", f"rm {mine}"):
        c = cmd(f'type "{line}"')
        asyncio.run(g.check(c))
        g.not_run(c)
        assert g.created == {mine} and g.shell_line == []
