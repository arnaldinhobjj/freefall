"""Typed shell text that deletes or moves files asks first, in Full access
too, in a terminal or in an editor's built-in terminal (Dec 21 review: only
`rm -rf` was stopped, `rm -r ~/Documents` ran without a question)."""

import asyncio
import sys

import pytest

from freefall.commands import parse_line
from freefall.safety.gate import SafetyGate, is_shell_host, is_terminal, shell_removes

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell rules")

REMOVES = [
    "rm -r ~/Documents",
    "rm ~/Desktop/report.pdf",
    "/bin/rm -r ~/Pictures",
    "rmdir ~/Old",
    "unlink ~/notes.txt",
    "mv ~/Documents /tmp/gone",
    "find ~/Documents -exec rm {} +",
    "find ~/Downloads -name '*.zip' -delete",
    "ls ~/Downloads | xargs rm",
    "git clean -fdx",
    "git reset --hard HEAD~3",
    "git checkout -- .",
    "truncate -s 0 ~/log.txt",
    "trash ~/Desktop/old",
    "osascript -e 'tell application \"Finder\" to delete every file of desktop'",
]
KEEPS = [
    "ls -la ~/Documents",
    "cd ~/Projects && git status",
    "mkdir -p ~/Projects/new",
    "echo hello world",
    "def remove(path): return path",
    "npm run format",
    "the farm is warm",
]


@pytest.mark.parametrize("text", REMOVES)
def test_removing_text_is_recognised(text):
    assert shell_removes(text)


@pytest.mark.parametrize("text", KEEPS)
def test_ordinary_text_is_not(text):
    assert not shell_removes(text)


def check(app, line, full_access=True, ctx="tidy up"):
    g = SafetyGate(None, live=False, full_access=full_access, frontmost=lambda: app)
    return asyncio.run(g.check(parse_line(line, width=100, height=100), None, ctx))


@posix
@pytest.mark.parametrize("text", ["rm -r ~/Documents", "find ~/Documents -exec rm {} +", "mv ~/Documents /tmp/x"])
def test_full_access_asks_before_a_terminal_removes_files(text):
    v = check("Terminal", f'type "{text}"')
    assert v.action == "confirm" and v.reason.startswith("deletes")


@posix
def test_full_access_still_types_ordinary_commands_without_asking():
    assert check("Terminal", 'type "ls -la"').action == "allow"


@pytest.mark.parametrize("app", ["Code", "Cursor", "Script Editor", "PyCharm CE", "Visual Studio Code"])
def test_editor_terminals_ask_before_removing_files(app):
    assert is_shell_host(app)
    v = check(app, 'type "rm -r ~/Documents"', full_access=False)
    assert v.action == "confirm" and v.reason.startswith("deletes")


def test_typing_code_in_an_editor_does_not_ask():
    assert check("Code", 'type "def main(): pass"', full_access=False).action == "allow"


def test_rm_typed_into_a_note_is_just_text():
    assert check("Notes", 'type "rm -r ~/Documents"', full_access=False).action == "allow"


def test_terminal_names_with_a_suffix_count():
    assert is_terminal("iTerm2 Nightly") and is_terminal("Warp Preview") and not is_terminal("Terminally Ill")


@posix
def test_a_removal_split_over_two_typed_steps_asks_at_return():
    async def run():
        g = SafetyGate(None, live=False, full_access=True, frontmost=lambda: "Terminal")
        for line in ('type "r"', 'type "m -r ~/Documents"'):
            assert (await g.check(parse_line(line, width=100, height=100))).action == "allow"
        v = await g.check(parse_line("press return", width=100, height=100))
        assert v.action == "confirm" and v.reason.startswith("deletes")
        # The line is gone after Return: the next Return runs nothing new.
        assert g.shell_line == []

    asyncio.run(run())


@posix
def test_return_after_an_answered_removal_does_not_ask_twice():
    async def run():
        g = SafetyGate(None, live=False, full_access=True, frontmost=lambda: "Terminal")
        g.shell_line = ["rm -r ~/Documents"]  # typed and confirmed already
        v = await g.check(parse_line("press return", width=100, height=100))
        assert v.action == "allow"

    asyncio.run(run())
