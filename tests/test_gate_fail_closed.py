"""The safety gate, the plan check and the created-paths store answer "no" (or
ask) whenever they are unsure: a broken prompt, a file they cannot trust, a
line built up key by key."""
import asyncio
import json
import sys

import pytest

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety.created import CreatedPaths
from freefall.safety.gate import SafetyGate, Verdict, created_paths, own_delete, terminal_confirm

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell rules and file modes")


def check(gate, *lines):
    """The verdict of the last line, after the earlier ones ran."""
    async def run():
        for line in lines:
            v = await gate.check(parse_line(line))
        return v

    return asyncio.run(run())


# ---------------------------------------------------------------- the prompt


def test_a_confirmation_that_breaks_counts_as_no():
    async def broken(cmd, verdict):
        raise RuntimeError("the client went away")

    v = check(SafetyGate(None, live=True, confirm=broken), "press cmd+delete")
    assert v.action == "deny" and "not confirmed" in v.reason


@pytest.mark.parametrize("answer, runs", [("y", True), (" YES ", True), ("", False), ("n", False),
                                          ("yep", False), ("yes but wait", False)])
def test_terminal_prompt_runs_only_on_a_plain_yes(monkeypatch, answer, runs):
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or answer)
    ok = asyncio.run(terminal_confirm(parse_line("press cmd+delete"), Verdict("confirm", "deletes: cmd+delete")))
    assert ok is runs
    assert "cmd+delete" in asked[0] and "[y/N]" in asked[0]


def test_terminal_prompt_without_a_terminal_counts_as_no(monkeypatch):
    def no_tty(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_tty)
    assert asyncio.run(terminal_confirm(parse_line("press cmd+delete"), Verdict("confirm"))) is False


# ----------------------------------------------------------------- the rules


def test_a_risk_score_on_the_threshold_asks():
    # Level 3 of 0..4 is exactly 0.75.
    decider = FakeDecider({"risk": 3})
    assert check(SafetyGate(decider, threshold=0.75, remote="always"), "click 10 10").action == "confirm"
    assert check(SafetyGate(decider, threshold=0.76, remote="always"), "click 10 10").action == "allow"


@pytest.mark.parametrize("combo", ["cmd+delete", "cmd+shift+delete", "cmd+option+delete", "rightcmd+option+delete"])
def test_every_file_deleting_combo_asks_even_with_full_access(combo):
    # A decider that sees no risk: the rule alone must ask.
    for full_access in (False, True):
        v = check(SafetyGate(FakeDecider({"risk": 0}), full_access=full_access), f"press {combo}")
        assert v.action == "confirm" and v.reason.startswith("deletes"), full_access


# ------------------------------------------------------------- the plan check


def quiet_gate():
    """A decider that sees no risk and a client that names no front app."""
    return SafetyGate(FakeDecider({"risk": 0}))


def test_return_in_a_terminal_the_plan_opened_asks_when_the_client_names_no_app():
    v = check(quiet_gate(), 'open "Terminal"', 'type "ls"', "press return")
    assert v.action == "confirm" and "terminal this plan opened" in v.reason


def test_backspace_does_not_hide_a_command_built_across_lines():
    # On screen: sux, su, sudo reboot.
    assert check(quiet_gate(), 'type "sux"', "press backspace", 'type "do reboot"').action == "deny"


def test_select_all_then_forward_delete_asks():
    combo = "control+a" if sys.platform == "win32" else "cmd+a"
    v = check(quiet_gate(), f"press {combo}", "press forwarddelete")
    assert v.action == "confirm" and "everything selected" in v.reason


# ------------------------------------------------ files the AI made (full access)


@posix
def test_another_users_home_is_never_the_ais_own(tmp_path, monkeypatch):
    # The shell expands ~bob to bob's home; only ~/ is this user's.
    monkeypatch.setenv("HOME", str(tmp_path))
    assert created_paths("mkdir ~/notes") == [f"{tmp_path}/notes"]
    assert created_paths("mkdir ~bob/notes") == []
    assert not own_delete("rm -rf ~bob/notes", {f"{tmp_path}bob/notes", f"{tmp_path}/bob/notes"})


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A created-paths file naming a folder that exists: loaded when trusted."""
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".freefall" / "created-paths.json"
    path.parent.mkdir(mode=0o700)
    made = tmp_path / "made"
    made.mkdir()
    path.write_text(json.dumps([str(made)]))
    path.chmod(0o600)
    if sys.platform != "win32":
        assert set(CreatedPaths(path)) == {str(made)}
    return path


@posix
def test_a_store_that_is_a_symlink_is_ignored(store):
    real = store.with_name("elsewhere.json")
    store.rename(real)
    store.symlink_to(real)
    assert not CreatedPaths(store)


@posix
def test_a_store_in_a_folder_others_can_write_is_ignored(store):
    store.parent.chmod(0o770)
    assert not CreatedPaths(store)


@posix
@pytest.mark.parametrize("damage", ["not json", "null", "object"])
def test_a_damaged_store_grants_nothing(store, damage):
    made = json.loads(store.read_text())[0]
    store.write_text(json.dumps({made: True}) if damage == "object" else damage)
    assert not CreatedPaths(store)
