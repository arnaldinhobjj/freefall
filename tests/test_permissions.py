"""Permission modes: Default reads each request back, Full access announces
it and acts without asking; Full access may delete only what the AI made."""

import asyncio
import os
import sys

import pytest

from freefall.commands import parse_line
from freefall.live.agent import LIVE_PROMPT, live_prompt
from freefall.providers.fake import FakeProvider
import json

from freefall.safety.created import CreatedPaths
from freefall.safety.gate import SafetyGate, created_paths, is_system_path, own_delete
from freefall.server.session import is_yes

from test_server import DELETE, ack, client, send, until

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell rules")
HOME = os.path.expanduser("~")


def planner(monkeypatch):
    # A background task needs a non-scripted planner (fake: runs in dry-run only).
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())


# ---------------------------------------------------------------- read-back


@pytest.mark.parametrize("text", ["yes", "Yes, go ahead.", "yeah do it", "okay", "sim", "Sure!",
                                  "Oui", "oui, vas-y", "d'accord", "Ja", "ja, mach das"])
def test_yes_answers(text):
    assert is_yes(text)


@pytest.mark.parametrize("text", ["no", "yeah no", "yes but wait", "don't", "open Safari",
                                  "yes please open the other file and then send it to Bob", "",
                                  "non", "oui non", "nein", "ja, nicht jetzt", "oui attends"])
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


def test_a_yes_faster_than_the_cooldown_counts_as_no(monkeypatch):
    from freefall.server.session import Session

    planner(monkeypatch)
    monkeypatch.setattr(Session, "CONFIRM_COOLDOWN_S", 0.5)

    async def run(wait):
        async with client("background", permissions="default") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="write a note")
            q = await until(ws, "confirm.request", read_back=True)
            await asyncio.sleep(wait)
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            if wait:
                await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            else:
                assert (await until(ws, "say"))["text"] == "Okay, I won't."
                await until(ws, "task.updated", state="stopped")
                await s.job
            assert not s.asked_at

    asyncio.run(run(0))
    asyncio.run(run(0.6))


def test_default_runs_quick_commands_without_a_read_back():
    async def run():
        async with client("background", permissions="default") as (ws, s):
            await send(ws, "input.text.append", text="scroll down")
            async with asyncio.timeout(3):
                while True:
                    event = json.loads(await ws.recv())
                    assert event["type"] != "confirm.request", event
                    if event["type"] == "computer.commands":
                        assert event["data"]["cmds"][0]["line"].startswith("scroll")
                        break
            assert s.readback is None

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
            # Dry run still sends each simulated command to the app and waits
            # for its acknowledgement (30 s), so play the app and ack them.
            async with asyncio.timeout(3):
                while not s.job or not s.job.done():
                    try:
                        event = json.loads(await asyncio.wait_for(ws.recv(), 0.2))
                    except TimeoutError:
                        continue
                    assert not event["data"].get("read_back"), event
                    if event["type"] == "computer.commands":
                        await ack(ws, event["data"]["cmds"][0])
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


def test_full_access_announces_and_asks_only_about_money_and_deleting(monkeypatch):
    planner(monkeypatch)

    async def run():
        async with client("background", permissions="full_access", confirmations=False) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            assert s.confirmations is True  # the toggle cannot turn these asks off
            await send(ws, "input.text.append", text="write a note")
            assert (await until(ws, "say"))["text"] == "Doing it: write a note"
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
        async with client("background", permissions="full_access") as (ws, s):
            # Deleting in Finder: Freefall cannot know it made the file, so it asks.
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            assert "read_back" not in q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            await work

    asyncio.run(run())


def kinds_verdict(*kinds, reason="risk 0.90 >= 0.6"):
    from freefall.safety.gate import Verdict

    return Verdict("confirm", reason, 0.9, kinds=tuple(kinds))


def test_full_access_skips_every_other_confirmation():
    g = SafetyGate(None, live=False, full_access=True, frontmost=lambda: "Mail")
    click = parse_line("click 10 10", width=100, height=100)
    assert g.ordered_verdict(click, kinds_verdict("sends a message or posts")).action == "allow"
    assert g.ordered_verdict(click, kinds_verdict("enters credentials")).action == "allow"
    assert g.ordered_verdict(click, kinds_verdict(reason="multiline text presses Return")).action == "allow"
    assert g.ordered_verdict(click, kinds_verdict("pays or buys")).action == "confirm"
    assert g.ordered_verdict(click, kinds_verdict("deletes")).action == "confirm"
    assert g.ordered_verdict(click, kinds_verdict(reason="deletes: cmd+delete")).action == "confirm"
    # Default mode keeps every confirmation.
    d = SafetyGate(None, live=False, frontmost=lambda: "Mail")
    assert d.ordered_verdict(click, kinds_verdict("sends a message or posts")).action == "confirm"


def test_action_kinds_prefer_the_action_over_the_task():
    btn = parse_line('type "checkout"', width=100, height=100)
    assert SafetyGate.action_kinds(btn, "Task: send Bob the receipt") == ("pays or buys",)
    plain = parse_line("press return", width=100, height=100)
    assert SafetyGate.action_kinds(plain, "Task: pay the invoice") == ("pays or buys",)


@posix
def test_full_access_deleting_its_own_files_does_not_ask(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "scratch"
    g = SafetyGate(None, live=False, full_access=True, created={str(target)}, frontmost=lambda: "Terminal")
    rm = type_cmd(f"rm -r {target}")
    assert g.ordered_verdict(rm, kinds_verdict("deletes")).action == "allow"
    other = type_cmd(f"rm -r {tmp_path / 'theirs'}")
    assert g.ordered_verdict(other, kinds_verdict("deletes")).action == "confirm"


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
        assert (await g.check(type_cmd(f"rm -rf {target}/sub"))).action != "deny"
        # Default mode keeps the hard block, created or not.
        assert (await gate(False, g.created).check(type_cmd(f"rm -rf {target}"))).action == "deny"
        assert (await g.check(type_cmd("rm -rf ~/scratch"))).action != "deny"
        # Deleted, so forgotten: the same name later is not the AI's.
        assert not g.created
        assert (await g.check(type_cmd(f"rm -rf {target}"))).action == "deny"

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
@pytest.mark.parametrize("name", ["library", "LIBRARY", "Library", ".SSH", ".aws", ".kube", ".docker",
                                  ".netrc", ".git-credentials", ".AWS"])
def test_protected_home_entries_ignore_case(tmp_path, monkeypatch, name):
    # Mac disks ignore case: ~/library/x is ~/Library/x.
    monkeypatch.setenv("HOME", str(tmp_path))
    assert is_system_path(f"{tmp_path}/{name}") and is_system_path(f"{tmp_path}/{name}/x")
    assert created_paths(f"touch {tmp_path}/{name}/x") == []
    assert not own_delete(f"rm -rf {tmp_path}/{name}", {f"{tmp_path}/{name}"})
    assert not is_system_path(f"{tmp_path}/{name}-notes/x")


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


# ------------------------------------------------- created paths, persisted


@posix
def test_created_paths_survive_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = tmp_path / ".freefall" / "created-paths.json"
    made = tmp_path / "scratch"

    async def run():
        g = gate(created=CreatedPaths(store))
        await g.check(type_cmd(f"mkdir {made}"))
        assert store.exists() and oct(store.stat().st_mode & 0o777) == "0o600"
        made.mkdir()  # the terminal ran it
        # A restart: a new store from the same file still knows it.
        g = gate(created=CreatedPaths(store))
        assert str(made) in g.created
        assert (await g.check(type_cmd(f"rm -rf {made}"))).action != "deny"
        # Once deleted it is forgotten, on disk too.
        assert str(made) not in g.created and json.loads(store.read_text()) == []

    asyncio.run(run())


@posix
def test_a_restart_forgets_paths_that_are_gone(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = tmp_path / ".freefall" / "created-paths.json"
    store.parent.mkdir(mode=0o700)
    kept, gone = tmp_path / "kept", tmp_path / "gone"
    kept.mkdir()
    store.write_text(json.dumps([str(kept), str(gone), "/etc/hosts", "relative"]))
    store.chmod(0o600)
    assert set(CreatedPaths(store)) == {str(kept)}
    assert json.loads(store.read_text()) == [str(kept)]


@posix
def test_a_store_others_could_write_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = tmp_path / ".freefall" / "created-paths.json"
    store.parent.mkdir(mode=0o700)
    (tmp_path / "x").mkdir()
    store.write_text(json.dumps([str(tmp_path / "x")]))
    store.chmod(0o666)
    assert not CreatedPaths(store)


@posix
def test_session_keeps_created_paths_in_the_data_folder(tmp_path):
    from freefall.config import Config
    from freefall.server.session import Session

    s = Session(Config(provider="fake", decider="fake", data_dir=str(tmp_path)))
    assert s.created_paths.path == tmp_path / "created-paths.json"


@posix
def test_own_delete_refuses_paths_through_a_symlink(tmp_path, monkeypatch):
    # The AI made ~/mine, then a link inside it to ~/Documents:
    # `rm -rf ~/mine/docs/` would empty Documents, so it is not its own.
    monkeypatch.setenv("HOME", str(tmp_path))
    mine, docs = tmp_path / "mine", tmp_path / "Documents"
    mine.mkdir()
    docs.mkdir()
    (mine / "notes.txt").write_text("x")
    (mine / "docs").symlink_to(docs)
    created = {str(mine)}
    assert own_delete(f"rm {mine}/notes.txt", created)
    assert not own_delete(f"rm -rf {mine}/docs/", created)
    assert not own_delete(f"rm -rf {mine}/docs/report.txt", created)
    # A recorded folder that is now itself a link is not deletable either.
    other = tmp_path / "other"
    other.symlink_to(docs)
    assert not own_delete(f"rm -rf {other}", {str(other)})
