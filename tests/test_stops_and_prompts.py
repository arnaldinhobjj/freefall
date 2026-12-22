"""The last checks before real input: the --live prompt, the Esc monitor, the
kill switch in the middle of a drag, `purge`, and the limits on MCP clients."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import cli
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.config import Config
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

LIVE = ["run", "--live", "--provider", "openai:gpt-test", "--text", "hi"]


# ------------------------------------------------------------- freefall run --live


@pytest.mark.parametrize("answer, runs", [("live", True), (" live ", True), ("y", False), ("yes", False), ("", False)])
def test_live_starts_only_after_typing_live(monkeypatch, answer, runs):
    started = []

    async def run(args, cfg):
        started.append(args.live)
        return 0

    monkeypatch.setattr(cli, "_run_async", run)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    assert cli.main(LIVE) == (0 if runs else 2)
    assert started == ([True] if runs else [])


@pytest.fixture
def live_run(monkeypatch, tmp_path):
    """`freefall run --live` up to the first task: a blank screen, recorded
    input, a planner that only says what it would do."""
    import freefall.act.backend as act_backend
    import freefall.act.interrupt as interrupt
    import freefall.brain as brain
    import freefall.capture.backends as backends
    import freefall.capture.displays as displays

    seen = SimpleNamespace(tasks=[], gates=[], backend=DryRunBackend(), monitor_error=None, held_by_task=False)

    class Monitor:
        def __init__(self, *a, **kw):
            self.error = seen.monitor_error

        def start(self):
            return self

        def stop(self):
            pass

        def idle_for(self):
            return float("inf")

    class Brain:
        def __init__(self, *, gate, executor, **kw):
            seen.gates.append(gate)
            self.executor = executor

        async def run(self, task):
            seen.tasks.append(task)
            await self.executor.execute(parse_line("hold shift"), None)
            seen.held_by_task = self.executor.held.keys == ["shift"]
            raise RuntimeError("the task broke")

    grab = SimpleNamespace(name="blank", grab=lambda display, edge: Image.new("RGB", (64, 48)))
    monkeypatch.setattr(interrupt, "UserInputMonitor", Monitor)
    monkeypatch.setattr(brain, "Brain", Brain)
    monkeypatch.setattr(backends, "make_backend", lambda *a: grab)
    monkeypatch.setattr(displays, "pick_display", lambda d: DisplayGeometry(1, 0, 0, 64, 48, 1))
    monkeypatch.setattr(act_backend, "make_input_backend", lambda live: seen.backend)
    cfg = Config(provider="fake", decider="local", runs_dir=str(tmp_path / "runs"), data_dir=str(tmp_path),
                 blocked_apps=["Slack"], allowed_apps=["Notes"])
    seen.run = lambda: asyncio.run(cli._run_async(cli.build_parser().parse_args([*LIVE, "--yes-live"]), cfg))
    return seen


def test_live_without_the_escape_monitor_never_starts_the_task(live_run, capsys):
    live_run.monitor_error = "could not create event tap"
    assert live_run.run() == 2
    assert not live_run.tasks and not live_run.backend.posted
    assert "refusing --live" in capsys.readouterr().out


def test_live_run_uses_your_app_lists_and_releases_held_keys_when_it_breaks(live_run):
    with pytest.raises(RuntimeError, match="the task broke"):
        live_run.run()
    gate = live_run.gates[0]
    assert gate.live and gate.confirm is not None and gate.confirmations
    assert gate.blocked_apps == {"slack"} and gate.allowed_apps == {"notes"}
    assert live_run.tasks == ["hi"] and live_run.held_by_task
    assert [e.kind for e in live_run.backend.posted] == ["key_down", "key_up"]


# ------------------------------------------------------------------ kill switch


def test_stopping_in_the_middle_of_a_drag_lets_go_of_the_mouse():
    stop = KillSwitch()

    class EscWhilePressed(DryRunBackend):
        def post(self, e):
            super().post(e)
            if e.kind == "mouse_down":
                stop.trigger("Esc pressed twice")

    backend = EscWhilePressed()
    frame = Frame(b"", 100, 100, 0.0, display=DisplayGeometry(1, 0, 0, 100, 100, 1))
    executor = Executor(backend, SessionClock(), stop)
    res = asyncio.run(executor.execute(parse_line("drag 10 10 90 90"), frame))
    kinds = [e.kind for e in backend.posted]
    assert res.error == "stopped by kill switch"
    assert kinds[-2:] == ["mouse_down", "mouse_up"]  # not one move of the drag in between
    assert executor.held.button is None


def test_the_first_reason_to_stop_is_the_one_reported():
    stop = KillSwitch()
    stop.trigger("Esc pressed twice")
    stop.trigger("command failed or denied")
    assert stop.stopped and stop.reason == "Esc pressed twice"


# ------------------------------------------------------------------------ purge


def test_purge_without_a_terminal_deletes_nothing(tmp_path, monkeypatch, capsys):
    (tmp_path / "a.jsonl").write_text('{"t": 0, "type": "start"}\n')
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(tmp_path)))

    def no_tty(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_tty)
    assert cli.main(["purge"]) == 1
    assert (tmp_path / "a.jsonl").exists() and "nothing deleted" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need a privilege on Windows")
def test_purge_leaves_links_to_logs_kept_elsewhere(tmp_path, monkeypatch):
    kept = tmp_path / "archive.jsonl"
    kept.write_text('{"t": 0, "type": "start"}\n')
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "link.jsonl").symlink_to(kept)
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(runs)))
    assert cli.main(["purge", "--yes"]) == 0
    assert kept.exists() and (runs / "link.jsonl").is_symlink()


# ------------------------------------------------------------------ MCP clients


class RecordingBridge:
    def __init__(self):
        self.calls = []

    async def call(self, op, **args):
        self.calls.append((op, args))
        return {"task_id": 1}

    async def close(self):
        pass


@pytest.mark.parametrize("profile, mode", [("guide", "guide"), ("full", "drive")])
def test_the_guide_profile_runs_every_task_in_guide_mode(profile, mode):
    from freefall.mcp import build

    bridge = RecordingBridge()
    server = build(bridge, profile=profile)
    asyncio.run(server.call_tool("freefall_run_task", {"text": "where is Save?", "mode": "drive"}))
    assert [(op, args["mode"]) for op, args in bridge.calls] == [("run_task", mode)]


@pytest.mark.parametrize("address", ["0.0.0.0:8766", "192.168.1.4:8766", "localhost:8766"])
def test_mcp_http_listens_on_this_machine_only(address, monkeypatch):
    from freefall import mcp

    def serve(coro):
        coro.close()
        raise AssertionError("started a server")

    monkeypatch.setattr(mcp.asyncio, "run", serve)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", "t" * 40)
    with pytest.raises(ValueError, match="127.0.0.1"):
        mcp.run(address)


@pytest.mark.skipif(sys.platform == "win32", reason="unix control socket; test_windows_control.py covers Windows")
def test_a_refusal_by_the_app_is_not_retried_without_it(monkeypatch):
    """When the app says no, the bridge must not fall back to a session of its own."""
    import freefall.mcp as mcp
    from ws_test_server import socket_dir

    async def refuse(reader, writer):
        await reader.readline()
        writer.write(json.dumps({"error": "drive requires explicit app consent"}).encode() + b"\n")
        await writer.drain()
        writer.close()

    async def run():
        with socket_dir() as tmp:
            monkeypatch.setattr(mcp, "socket_path", lambda port: tmp + "/c.sock")
            async with await asyncio.start_unix_server(refuse, tmp + "/c.sock"):
                bridge = mcp.Bridge()
                with pytest.raises(ValueError, match="consent"):
                    await bridge.call("set_mode", mode="drive")
                assert bridge.local is None

    asyncio.run(run())
