"""Permission modes: Default reads each request back, Full access announces
it and acts without asking; Full access may delete only what the AI made."""

import asyncio
import os
import sys

import pytest

from freefall.commands import parse_line
from freefall.live.agent import LIVE_PROMPT, live_prompt
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, created_paths, is_system_path, own_delete
from freefall.server.session import is_yes

from test_server import DELETE, ack, client, send, until

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell rules")
HOME = os.path.expanduser("~")


def planner(monkeypatch):
    # A background task needs a non-scripted planner (fake: runs in dry-run only).
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())


# ---------------------------------------------------------------- read-back


@pytest.mark.parametrize("text", ["yes", "Yes, go ahead.", "yeah do it", "okay", "sim", "Sure!"])
def test_yes_answers(text):
    assert is_yes(text)


@pytest.mark.parametrize("text", ["no", "yeah no", "yes but wait", "don't", "open Safari",
                                  "yes please open the other file and then send it to Bob", ""])
def test_other_answers_decline(text):
    assert not is_yes(text)


def test_default_reads_back_and_acts_after_spoken_yes(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background", permissions="default") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="write a note")
            said = await until(ws, "say")
            assert said["text"] == "You asked me to write a note. Should I go ahead?"
            q = await until(ws, "confirm.request", read_back=True)
            assert q["summary"] == "write a note" and q["cmd_id"] is None
            await send(ws, "input.text.append", text="yes, go ahead")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])

    asyncio.run(run())


def test_default_does_nothing_without_a_yes(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background", permissions="default") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="write a note")
            q = await until(ws, "confirm.request", read_back=True)
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert (await until(ws, "say"))["text"] == "Okay, I won't."
            await until(ws, "task.updated", state="stopped")
            await s.job
            assert s.readback is None and not s.pending

    asyncio.run(run())


def test_default_overlay_button_approves(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background", permissions="default") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="write a note")
            q = await until(ws, "confirm.request", read_back=True)
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])

    asyncio.run(run())


def test_default_still_asks_before_risky_actions():
    async def run():
        async with client("background", permissions="default") as (ws, s):
            assert s.confirmations is True
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            assert "read_back" not in q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            await work

    asyncio.run(run())


def test_dry_run_never_reads_back():
    async def run():
        async with client("dry-run", permissions="default") as (ws, s):
            await send(ws, "input.text.append", text="test")
            await until(ws, "computer.label.updated", label="Thinking")
            await s.job
            assert s.readback is None

    asyncio.run(run())


def test_no_permissions_field_keeps_old_behaviour(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            assert s.permissions is None
            await send(ws, "input.text.append", text="write a note")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])

    asyncio.run(run())


def test_invalid_permissions_rejected():
    async def run():
        from freefall.config import Config
        from freefall.server.session import Session

        s = Session(Config(provider="fake", decider="fake"))
        with pytest.raises(ValueError):
            await s.create(dict(mode="dry-run", modes=["dry-run"], permissions="root"))

    asyncio.run(run())


# -------------------------------------------------------------- full access


def test_full_access_announces_and_never_asks(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background", permissions="full_access") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            assert s.confirmations is False
            await send(ws, "input.text.append", text="write a note")
            assert (await until(ws, "say"))["text"] == "Doing it: write a note"
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
        async with client("background", permissions="full_access") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert (await work) == [f"{DELETE} (ok)"]

    asyncio.run(run())


def type_cmd(text):
    return parse_line(f'type "{text}"', width=100, height=100)


def gate(full_access=True, created=None):
    return SafetyGate(None, live=False, full_access=full_access, created=created,
                      frontmost=lambda: "Terminal")


@posix
def test_full_access_may_delete_what_it_created(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "scratch"

    async def run():
        g = gate()
        assert (await g.check(type_cmd(f"rm -rf {target}"))).action == "deny"  # not made yet
        v = await g.check(type_cmd(f"mkdir {target}"))
        assert v.action != "deny" and str(target) in g.created
        assert (await g.check(type_cmd(f"rm -rf {target}"))).action != "deny"
        assert (await g.check(type_cmd(f"rm -rf {target}/sub"))).action != "deny"
        assert (await g.check(type_cmd("rm -rf ~/scratch"))).action != "deny"
        # Default mode keeps the hard block, created or not.
        assert (await gate(False, g.created).check(type_cmd(f"rm -rf {target}"))).action == "deny"

    asyncio.run(run())


@posix
def test_full_access_keeps_blocks_for_files_it_did_not_create(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    old = tmp_path / "old"
    old.mkdir()

    async def run():
        g = gate()
        await g.check(type_cmd(f"mkdir {old}"))  # existed already: not recorded
        assert not g.created
        assert (await g.check(type_cmd(f"rm -rf {old}"))).action == "deny"
        await g.check(type_cmd(f"mkdir {tmp_path}/new"))
        for line in (
            f"rm -rf {tmp_path}/new {old}",  # one target it did not make
            f"rm -rf {tmp_path}/new; rm -rf {old}",  # chained
            f"rm -rf {tmp_path}/new/../old",  # climbs out
            f"rm -rf {tmp_path}/*",  # glob
            "rm -rf $HOME/new",  # variable
            f"sudo rm -rf {tmp_path}/new",
            "rm -rf new",  # relative: the shell's folder is unknown
            f"find {tmp_path}/new -delete",
        ):
            assert (await g.check(type_cmd(line))).action == "deny", line

    asyncio.run(run())


@posix
def test_full_access_never_deletes_system_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert created_paths("mkdir /Library/x") == []
    assert created_paths("touch /usr/local/x") == []
    assert created_paths(f"mkdir {tmp_path}/Library/x") == []
    assert created_paths(f"touch {tmp_path}/.zshrc") == []
    assert is_system_path("/etc/hosts") and is_system_path(str(tmp_path))
    assert not is_system_path("/tmp/x") and not is_system_path(f"{tmp_path}/Documents/x")
    # Even a recorded system path is never deletable.
    assert not own_delete("rm -rf /Library/x", {"/Library/x"})
    assert not own_delete("rm -rf /", {"/"})


@posix
def test_created_paths_recorded_only_from_a_terminal_on_this_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def run():
        g = SafetyGate(None, full_access=True, frontmost=lambda: "TextEdit")
        await g.check(type_cmd(f"mkdir {tmp_path}/a"))
        assert not g.created  # typed into an editor: nothing was created
        g = SafetyGate(None, full_access=True, frontmost=lambda: "Terminal", local_files=False)
        await g.check(type_cmd(f"mkdir {tmp_path}/a"))
        assert not g.created  # remote client: this machine cannot tell

    asyncio.run(run())


def test_live_prompt_carries_the_mode():
    assert live_prompt(None) == LIVE_PROMPT
    assert "repeat the request back" in live_prompt("default")
    assert "without asking" in live_prompt("full_access")
