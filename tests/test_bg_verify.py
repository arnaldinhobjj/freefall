"""Background mode reliability: an AX press that changed nothing is retried
once as events (low risk only), and per-app outcomes are counted.

No TCP, models or OS input: the server runs on a unix socket and the test
plays the Mac client.
"""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from freefall.cli import main as cli_main
from freefall.commands import parse_line
from freefall.config import Config
from freefall.server import Hub
from freefall.server import bgverify
from freefall.server.bgverify import BackgroundStats, error_code, stats_path, success_rate, table
from freefall.server.dispatch import WireSink

from test_server import HEADER, send, until
from ws_test_server import socket_dir, ws_connection

W, H = 128, 96
FIELD = dict(n=1, role="AXTextField", placeholder="Search", id="search-field", x=4, y=10, w=80, h=16)
SEARCH = dict(n=2, role="AXButton", title="Search", id="search-button", x=90, y=10, w=30, h=16)
SEND = dict(n=3, role="AXButton", title="Send", id="send-button", x=4, y=60, w=30, h=16)


def frame(seq, color):
    buf = BytesIO()
    Image.new("RGB", (W, H), color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


def ack(c, via="ax-press", ok=True, **obs):
    return dict(cmd_id=c["cmd_id"], at=1, ok=ok, observed=dict(via=via, **obs))


@asynccontextmanager
async def client(tmp_path, mode="background", capabilities=("events_only",), **cfg):
    cfg.setdefault("bg_verify_s", 0.3)
    hub = Hub(Config(provider="fake", decider="local", stt="fake:search", data_dir=str(tmp_path), **cfg))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode=mode, modes=["dry-run", "background", "drive"], target_app="FixtureApp",
                       capabilities=list(capabilities))
            await until(ws, "session.created")
            await ws.send(frame(17, "white"))
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[W, H],
                       elements=[dict(e) for e in (FIELD, SEARCH, SEND)])
            await asyncio.sleep(0.05)
            yield ws, s


def counts(tmp_path):
    return json.loads((tmp_path / bgverify.STATS_FILE).read_text())["FixtureApp"]


def test_press_that_changed_the_screen_is_not_repeated(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert "events_only" not in c
            await send(ws, "computer.command.results", results=[ack(c, title="Search")])
            await asyncio.sleep(0.05)
            await ws.send(frame(18, "red"))  # the app reacted
            assert "ok" in (await work)[-1]
        row = counts(tmp_path)
        assert row["ok"] == 1 and row["total"] == 1 and row["via"] == {"ax-press": 1}

    asyncio.run(run())


def test_silent_ax_press_is_retried_once_as_events(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, title="Search")])
            # Nothing changes on screen: the brain sends it again without AX.
            r = (await until(ws, "computer.commands"))["cmds"][0]
            assert r["events_only"] is True and r["line"] == "press #2" and r["cmd_id"] != c["cmd_id"]
            assert r["element"] == dict(table="t1", n=2)
            await send(ws, "computer.command.results", results=[ack(r, via="pid-events")])
            await asyncio.sleep(0.05)
            await ws.send(frame(18, "red"))
            assert "ok" in (await work)[-1]
        row = counts(tmp_path)
        assert row["retried_ok"] == 1 and row["total"] == 1 and success_rate(row) == 1.0

    asyncio.run(run())


def test_risky_press_is_never_repeated(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #3"]))
            q = await until(ws, "confirm.request")  # Send asks first
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, title="Send")])
            assert "ok" in (await work)[-1]  # no second command: until() would have failed on one
        assert counts(tmp_path)["no_change"] == 1

    asyncio.run(run())


def test_pixel_click_on_a_send_button_is_not_repeated(tmp_path):
    async def run():
        async with client(tmp_path, confirmations=False) as (ws, s):
            s.confirmations = False
            work = asyncio.create_task(s.call("act", lines=["click 19 68"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            # The client reports what it pressed: a Send button.
            await send(ws, "computer.command.results", results=[ack(c, role="AXButton", title="Send")])
            assert "ok" in (await work)[-1]
        assert counts(tmp_path)["no_change"] == 1

    asyncio.run(run())


def test_no_check_without_ax_or_outside_background(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, via="pid-events")])
            assert "ok" in (await work)[-1]
        assert counts(tmp_path)["ok"] == 1

        async with client(tmp_path / "dry", mode="dry-run") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c)])
            assert "ok" in (await work)[-1]
        assert not (tmp_path / "dry" / bgverify.STATS_FILE).exists()

    asyncio.run(run())


def test_client_errors_are_counted_by_code_only(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results",
                       results=[dict(cmd_id=c["cmd_id"], at=1, ok=False, error="stale_target", observed=dict(via="none"))])
            await ws.send(frame(18, "white"))  # after a stale target the brain waits for a newer frame
            await work
        row = counts(tmp_path)
        assert row["error"] == 1 and row["errors"] == {"stale_target": 1}

    asyncio.run(run())


def test_verify_can_be_turned_off(tmp_path):
    async def run():
        async with client(tmp_path, bg_verify=False) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c)])
            assert "ok" in (await work)[-1]

    asyncio.run(run())


def test_stats_off_under_zero_retention(tmp_path):
    assert stats_path(Config(data_dir=str(tmp_path))) == tmp_path / bgverify.STATS_FILE
    assert stats_path(Config(data_dir=str(tmp_path), bg_stats=False)) is None
    cfg = Config(data_dir=str(tmp_path))
    cfg.zero_retention = True  # type: ignore[attr-defined]  # PR 11 adds the field
    assert stats_path(cfg) is None


def test_stats_file_and_table(tmp_path):
    path = tmp_path / "s.json"
    st = BackgroundStats(path)
    st.record("Mail", "ok", via="ax-press")
    st.record("Mail", "error", via="none", error="off_target_element: the window is gone (Draft to Bob)")
    st.record("Notes", "retried_ok", via="pid-events")
    with pytest.raises(ValueError):
        st.record("Notes", "weird")
    again = BackgroundStats(path)
    assert again.data["Mail"]["errors"] == {"off_target_element": 1}
    assert "Bob" not in path.read_text()  # error detail is never kept
    if sys.platform != "win32":  # POSIX permissions only
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    out = table(again.data)
    assert out.splitlines()[1].startswith("Notes") and "50%" in out
    assert error_code("something new") == "other"


def test_bg_stats_cli(tmp_path, capsys, monkeypatch):
    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(f"data_dir = '{tmp_path}'\n")  # literal string: Windows backslashes stay
    BackgroundStats(tmp_path / bgverify.STATS_FILE).record("Finder", "ok", via="ax-press")
    assert cli_main(["bg-stats", "--config", str(cfgfile)]) == 0
    assert "Finder" in capsys.readouterr().out
    assert cli_main(["bg-stats", "--config", str(cfgfile), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["Finder"]["ok"] == 1
    assert cli_main(["bg-stats", "--config", str(cfgfile), "--reset"]) == 0
    assert not (tmp_path / bgverify.STATS_FILE).exists()


def test_icon_button_with_only_a_send_identifier_is_not_repeated(tmp_path):
    async def run():
        async with client(tmp_path, confirmations=False) as (ws, s):
            s.confirmations = False
            work = asyncio.create_task(s.call("act", lines=["click 19 68"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            # No title or label: only the Mac client's AX identifier ("id").
            await send(ws, "computer.command.results", results=[ack(c, role="AXButton", id="send-button")])
            assert "ok" in (await work)[-1]
        assert counts(tmp_path)["no_change"] == 1

    asyncio.run(run())


def test_older_client_gets_no_retry_and_the_planner_is_told(tmp_path):
    async def run():
        async with client(tmp_path, capabilities=()) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, title="Search")])
            out = await work
            assert "ok" in out[-1]  # no second command: until() would have failed on one
        assert counts(tmp_path)["no_change"] == 1

    asyncio.run(run())


def test_change_before_the_acknowledgement_counts(tmp_path):
    async def run():
        async with client(tmp_path) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))  # the app reacted before the client acknowledged
            await asyncio.sleep(0.1)
            await send(ws, "computer.command.results", results=[ack(c, title="Search")])
            assert "ok" in (await work)[-1]
        row = counts(tmp_path)
        assert row["ok"] == 1 and "no_change" not in row

    asyncio.run(run())


def test_stats_follow_the_file_and_skip_unknown_apps(tmp_path):
    path = tmp_path / "s.json"
    a, b = BackgroundStats(path), BackgroundStats(path)
    a.record("Mail", "ok", via="ax-press")
    b.record("Mail", "ok", via="ax-press")  # a second session does not erase the first's count
    assert BackgroundStats(path).data["Mail"]["total"] == 2
    path.unlink()  # bg-stats --reset
    a.record("Notes", "ok", via="ax-press")
    assert set(BackgroundStats(path).data) == {"Notes"}
    a.record(None, "ok", via="ax-press")
    assert set(BackgroundStats(path).data) == {"Notes"}


def exec_records(tmp_path):
    out = []
    for p in sorted(tmp_path.rglob("*.jsonl")):
        for line in p.read_text().splitlines():
            rec = json.loads(line)
            ex = (rec.get("extra") or {}).get("exec")
            if ex:
                out.append(ex)
    return out


def test_each_step_logs_how_it_ran(tmp_path):
    async def run():
        async with client(tmp_path, log_sessions=True, runs_dir=str(tmp_path / "runs")) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, title="Search")])
            r = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(r, via="pid-events")])
            await asyncio.sleep(0.05)
            await ws.send(frame(18, "red"))
            await work
    asyncio.run(run())
    ex = exec_records(tmp_path)
    assert ex, "no exec record in the run log"
    e = ex[-1]
    assert e["tier"] == "ax-press" and e["outcome"] == "retried_ok" and e["verified"] is True
    assert "retried as events" in e["fallback"] and e["latency_ms"] >= 0


@pytest.mark.parametrize("front,told", [("no", True), ("yes", False)])
def test_open_that_stayed_behind_is_told_to_the_planner(tmp_path, front, told):
    """macOS may refuse to bring an opened app forward; the next keys would
    go to the app still in front."""

    async def run():
        async with client(tmp_path) as (ws, s):
            sink = WireSink(s)
            s.cmd_id = "c_000000000001"
            cmd = parse_line('open "FixtureApp"')
            work = asyncio.create_task(sink.execute(cmd, s.ring.newest()))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[ack(c, via="workspace", open="app", front=front)])
            res = await work
            assert res.error is None
            assert ("did not bring it to the front" in (res.note or "")) is told

    asyncio.run(run())
