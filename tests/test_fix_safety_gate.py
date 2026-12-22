"""Ways an acting step used to reach the computer without the question the
safety gate should have asked, and the state the gate keeps between steps."""
import asyncio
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
    assert run(gate("Safari"), r'type "pay the invoice\n"')[0].action == "confirm"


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


# ------------------------------------ edits inside the line, held modifiers


@posix
@pytest.mark.parametrize("lines", [
    ['type "sudp"', "press left", "press forwarddelete", 'type "o ls"', "press return"],
    ['type "sudp"', "press left", "press forwarddelete", r'type "o ls\n"'],
    ['type "do ls"', "press control+a", 'type "su"', "press control+m"],
    ['type "do ls"', "press home", "press s", "hold u", "press return"],
])
def test_an_edited_line_is_judged_as_it_stands(lines):
    for full in (True, False):
        assert run(gate(full=full), *lines)[-1].action == "deny"


@posix
def test_an_edited_line_that_removes_files_asks():
    v = run(gate(), 'type "xrm -r ~/Documents"', "press home", "press forwarddelete", "press return")
    assert deletes(v[-1])


@posix
@pytest.mark.parametrize("lines", [
    ["press up", "press return"],
    ["press up", "press left", "press backspace", 'type "x"', "press return"],
    ['type "git st"', "press right", 'type " -s"', "press return"],
    ['type "gti status"', "press home", "press right", "press forwarddelete", "press right", 'type "t"', "press return"],
    ['type "ls ~/Dcuments"', *["press left"] * 7, 'type "o"', "press return"],
])
def test_ordinary_editing_and_history_do_not_ask_in_full_access(lines):
    assert {v.action for v in run(gate(), *lines)} == {"allow"}


@posix
def test_keys_that_do_not_move_the_caret_do_not_hide_a_split_command():
    # macOS Terminal scrolls on Home: the text still goes on at the end.
    assert run(gate(), 'type "su"', "press home", 'type "do ls"')[-1].action == "deny"


@posix
def test_the_ais_own_forced_delete_still_runs_at_return(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    mine = tmp_path / "scratch"
    v = run(gate(created={str(mine)}), f'type "rm -rf {mine}"', "press left", "press right", "press return")
    assert {x.action for x in v} == {"allow"}


def test_select_all_with_a_held_modifier_counts():
    lines = ["hold control" if sys.platform == "win32" else "hold cmd", "press a", "release all", "press backspace"]
    assert "everything selected" in run(gate("Notes", full=False), *lines)[-1].reason
    assert run(gate("Notes", full=False), "hold cmd", "release all", "press a", "press backspace")[-1].action == "allow"


# ------------------------------------------------- found by the review


@posix
@pytest.mark.parametrize("line", ["cd {} && git reset --hard", "mv /tmp/dl.zip {}", "cd {} && rm x", "mv {}/a {}/b"])
def test_a_line_that_only_names_a_created_folder_keeps_it(tmp_path, monkeypatch, line):
    monkeypatch.setenv("HOME", str(tmp_path))
    mine = str(tmp_path / "scratch")
    g = gate(created={mine})
    run(g, f'type "{line.format(mine, mine)}"', "press return")
    assert g.created == {mine}
    assert run(g, f'type "rm -rf {mine}"')[0].action == "allow"


def test_the_tasks_words_do_not_make_lifted_rules_ask():
    async def go(front, line, ctx):
        return (await gate(front).check(cmd(line), None, ctx)).action

    assert asyncio.run(go("Mail", r'type "Hi,\nsee you soon"', "Task: reply to Bob about the payment")) == "allow"
    assert asyncio.run(go("System Settings", "click 10 10", "Task: remove the app from login items")) == "allow"
    # The action itself still counts.
    assert asyncio.run(go("System Settings", "press #1", "Task: tidy up")) == "confirm"
    assert asyncio.run(go("Mail", r'type "pay now\n"', "Task: tidy up")) == "confirm"


def test_suspected_injection_never_asks_less_than_without_it():
    async def go(suspicious):
        g = gate("Safari")
        g.suspicious = suspicious
        return (await g.check(cmd("click 10 10"), None, "Task: buy the shoes")).action

    assert asyncio.run(go(True)) == asyncio.run(go(False)) == "confirm"


@posix
def test_a_terminal_opened_earlier_does_not_follow_the_user_to_another_app():
    front = ["Finder"]
    g = gate(lambda: front[0])
    run(g, 'open "Terminal"')
    front[0] = "Terminal"
    run(g, 'type "ls"', "press return")
    front[0] = "Notes"
    assert run(g, "click 5 5", 'type "mv day is Monday"')[-1].action == "allow"
