"""No TCP, external services or real OS input. Exercise actual WebSocket frames."""

import asyncio
import os
import json
import sys
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image
from mcp.shared.memory import create_connected_server_and_client_session

from ws_test_server import socket_dir, ws_connection

from freefall.config import Config
from freefall.mcp import build
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER, Session
from freefall.server.dispatch import WireGate, stale
from freefall.commands import parse_line

# Use a shortcut that triggers the real platform's confirmation rule.
DELETE = "press shift+delete" if sys.platform == "win32" else "press cmd+delete"


def frame(seq=17, color="white"):
    buf = BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            assert event["session"] and event["id"] and event["ts"] >= 0
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data
            assert event["type"] != "computer.commands", event


@asynccontextmanager
async def client(mode="dry-run", **create):
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", "drive"],
                **create,
            )
            await until(ws, "session.created", brain="freefall/0.2")
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def ack(ws, c, ok=True):
    await send(
        ws,
        "computer.command.results",
        results=[
            dict(cmd_id=c["cmd_id"], at=1, ok=ok, error="" if ok else "stale_target")
        ],
    )


def test_streaming_and_audio(monkeypatch):
    ready = asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield "click 4"
            yield " 6\n"
            await ready.wait()
            yield 'done "ok"'

    monkeypatch.setattr(
        "freefall.server.session.get_provider", lambda *_: Planner()
    )

    async def run():
        async with client() as (ws, s):
            await ws.send(HEADER.pack(2, 0, 1) + bytes(160))
            await send(ws, "input.audio.end")
            await until(ws, "task.updated", title="search")
            await until(ws, "computer.safety.started")
            await until(ws, "computer.safety.finished", outcome="allow")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 17 and c["target"] == dict(x=4, y=6, display=7)
            await ack(ws, c)
            assert (await until(ws, "clock.report"))["disp"] >= 0
            ready.set()
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_nack_stops_pending_and_requires_fresh_frame():
    async def run():
        async with client() as (ws, s):
            s.cfg.resume_after_takeover = False  # the task ends (test_takeover_resume.py covers the pause)
            await send(ws, "input.text.append", text="test")
            await until(ws, "computer.commands")
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[])
            await until(ws, "computer.label.updated", label="Paused")
            await until(ws, "task.updated", state="stopped")
            assert not s.pending and s.job.done()
            await send(ws, "input.text.append", text="retry")
            await until(ws, "computer.label.updated", label="Thinking")
            # The ring stamps frames with SessionClock.now(), which on Windows
            # only ticks every ~15.6 ms: wait one tick so this frame is newer.
            await asyncio.sleep(0.02)
            await ws.send(frame(18))
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_held_modifier_runs_without_confirmation_but_delete_asks():
    async def run():
        async with client("background") as (ws, s):
            # Holding keys is not irreversible: no prompt (a prompt would
            # stall here until the 3 s timeout).
            lines = ["hold cmd", "press q", "release cmd"]
            work = asyncio.create_task(s.call("act", lines=lines))
            for line in lines:
                command = (await until(ws, "computer.commands"))["cmds"][0]
                assert command["line"] == line
                await ack(ws, command)
            assert all("denied" not in r for r in await work)
            assert not s.held
            # Deleting still asks, and a no is a no.
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[-1]

    asyncio.run(run())


def test_confirmations_off_never_asks():
    async def run():
        async with client("background", confirmations=False) as (ws, s):
            assert s.confirmations is False and s.capture_mode == "screen"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == DELETE
            await ack(ws, command)
            assert (await work) == [f"{DELETE} (ok)"]

    asyncio.run(run())


def test_consent_confirmation_and_revocation():
    async def run():
        async with client() as (ws, s):
            with pytest.raises(ValueError):
                await s.call("set_mode", mode="drive")
            await send(ws, "client.state", drive_consent=True)
            await send(ws, "bad")
            await until(ws, "error")
            await s.call("set_mode", mode="drive")
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            await until(ws, "confirm.request")
            await send(ws, "client.state", drive_consent=False)
            with pytest.raises(ValueError):
                await work
            await until(ws, "computer.label.updated", label="Paused")
            assert not s.pending

    asyncio.run(run())


def test_drive_consent_omitted_from_planner_hints():
    async def run():
        async with client() as (ws, s):
            await send(ws, "client.state", drive_consent=False, frontmost_app="Notes")
            await asyncio.sleep(0.05)
            hints = "\n".join(s.brain(planning=False).live_hints())
            assert "drive_consent" not in hints
            assert "Notes" in hints

    asyncio.run(run())


def test_stale_replans(monkeypatch):
    planner = FakeProvider(script=["click 2 3\npress space\n", 'done "new"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))
            await ack(ws, c, False)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 18 and c["line"] == 'done "new"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_wire_gate_honors_risk_check_off_in_dry_run_only():
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        assert s.mode == "dry-run"
        gate = WireGate(s, decider)
        assert gate.mode == "off"
        verdict = asyncio.run(gate.check(parse_line('type "hello"')))
        assert verdict.action == "allow" and decider.calls == []
    finally:
        s.tasks.close()


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_wire_gate_still_asks_in_live_modes_with_risk_check_off(mode):
    # A config file must not turn off the send/delete/pay confirmation when input is real.
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        s.mode = mode
        gate = WireGate(s, decider)
        assert gate.mode == "mutating" and gate.live
        asked = []

        async def confirm(cmd, verdict):
            asked.append(cmd.raw)
            return False

        gate.confirm = confirm
        verdict = asyncio.run(gate.check(parse_line('click 10 10'), None, "Task: send the report to Bob"))
        assert decider.calls and asked == ["click 10 10"]
        assert verdict.action == "deny" and "not confirmed" in verdict.reason
    finally:
        s.tasks.close()


def test_region_freshness():
    s = Session(Config())
    s.media(frame())
    old = s.ring.newest()
    cmd = parse_line("click 5 5")
    s.media(frame(18))
    assert not stale(cmd, old, s.ring.newest(), old.t + 2)
    s.media(frame(19, "red"))
    assert not stale(cmd, old, s.ring.newest(), old.t + 1)
    assert stale(cmd, old, s.ring.newest(), old.t + 2)
    s.tasks.close()


def test_brain_rejects_browser_origins_and_bad_handshakes(monkeypatch):
    from pathlib import Path
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve as listen
    from websockets.exceptions import InvalidStatus, ConnectionClosedError
    from freefall import server

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            uri = f"ws://127.0.0.1:{await asyncio.wait_for(ready, 5)}/v1/session"
            with pytest.raises(InvalidStatus) as error:
                await connect(uri, origin="https://example.invalid", proxy=None)
            assert error.value.response.status_code == 403
            for bad in (b"{}", '{"type":"session.create","data":null}', "[" * 2000):
                async with connect(uri, proxy=None) as ws:
                    await ws.send(bad)
                    with pytest.raises(ConnectionClosedError):
                        await ws.recv()
                    assert ws.close_code == 1008
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run())


def test_brain_token_locks_the_websocket_and_proves_the_brain(monkeypatch):
    from pathlib import Path
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve as listen
    from websockets.exceptions import InvalidStatus
    from freefall import server

    token = "t" * 64
    monkeypatch.setenv(server.TOKEN_ENV, token)

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            uri = f"ws://127.0.0.1:{await asyncio.wait_for(ready, 5)}/v1/session"
            assert server.TOKEN_ENV not in __import__("os").environ  # children never inherit it
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {token}"}):
                with pytest.raises(InvalidStatus) as error:
                    await connect(uri, additional_headers=headers, proxy=None)
                assert error.value.response.status_code == 401
            headers = {"Authorization": f"Bearer {token}", server.NONCE_HEADER: "abc123"}
            async with connect(uri, additional_headers=headers, proxy=None) as ws:
                proof = ws.response.headers.get(server.PROOF_HEADER)
                assert proof == server.brain_proof(token, "abc123")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run())


def test_brain_proof_matches_the_app():
    # The same vector is checked in app/Tests/FreefallCoreTests/BrainLaunchTests.swift.
    from freefall.server import brain_proof

    assert brain_proof("key", "The quick brown fox jumps over the lazy dog") == (
        "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8")


def test_http_auth(monkeypatch):
    import httpx
    import secrets

    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    with pytest.raises(ValueError, match="FREEFALL_MCP_TOKEN"):
        build(http=True).streamable_http_app()
    token = secrets.token_hex(32)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)
    async def run():
        app = build(http=True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as c,
        ):
            auth = ("Authorization", "Bearer " + token)
            for headers in ([], [("Authorization", "Bearer wrong")], [auth, auth]):
                assert (await c.post("/mcp", headers=headers)).status_code == 401
            response = await c.post("/mcp", headers=[auth, ("Accept", "application/json, text/event-stream")],
                                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert response.status_code == 200 and "freefall_observe" in response.text

    asyncio.run(run())


def test_sdk_tools():
    async def run():
        async with (
            client() as (ws, s),
            create_connected_server_and_client_session(build(s)) as c,
        ):
            from freefall import __version__
            assert build(s)._mcp_server.create_initialization_options().server_version == __version__
            tools = (await c.list_tools()).tools
            assert len(tools) == 9 and all(
                t.description and t.inputSchema for t in tools
            )
            assert (await c.call_tool("freefall_observe", {})).content[
                1
            ].mimeType == "image/jpeg"
            assert (await c.call_tool("freefall_set_mode", {"mode": "drive"})).isError
            q = dict(name="ok", kind="predicate", instructions="Ready?")
            assert (
                "probability"
                in (await c.call_tool("freefall_decide", {"questions": [q]})).content[0].text
            )
            assert (
                "denied"
                in (await c.call_tool("freefall_act", {"lines": ['type "sudo test"']}))
                .content[0]
                .text
            )
            assert (await c.call_tool("freefall_act", {"lines": ["click 500 500"]})).isError
            result = await c.call_tool("freefall_run_task", {"text": "hello"})
            key = json.loads(result.content[0].text)["task_id"]
            await until(ws, "computer.commands")
            assert not (await c.call_tool("freefall_stop", {})).isError
            assert (
                "stopped"
                in (await c.call_tool("freefall_task_status", {"id": key})).content[0].text
            )
            assert "hello" in (await c.call_tool("freefall_tasks", {})).content[0].text

    asyncio.run(run())


def test_local_observe_uses_capture_settings(monkeypatch):
    from base64 import b64decode

    from freefall.capture.capturer import Capturer
    from freefall.capture.gate import downscale
    from freefall.types import DisplayGeometry

    screen = Image.new("RGB", (128, 96), "white")
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)

    class Backend:
        name = "synthetic"

        def grab(self, display, max_edge):
            return downscale(screen, max_edge)

    def capture_one(self):
        self.capture_once()
        return self

    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: Backend())
    monkeypatch.setattr(Capturer, "start", capture_one)

    async def run():
        cfg = Config(
            fps=1.0, max_edge=64, jpeg_quality=50, change_threshold=4.0, heartbeat_s=5.0,
        )
        session = Session(cfg)
        async with create_connected_server_and_client_session(build(session)) as client:
            result = await client.call_tool("freefall_observe", {})
        assert not result.isError
        with Image.open(BytesIO(b64decode(result.content[1].data))) as image:
            assert image.size == (64, 48)
        assert session.capture.fps == cfg.fps
        assert session.capture.jpeg_quality == cfg.jpeg_quality
        assert session.capture.gate.threshold == cfg.change_threshold
        assert session.capture.gate.heartbeat_s == cfg.heartbeat_s

    asyncio.run(run())


def test_fallback_starts_capture_and_simulates(monkeypatch, tmp_path):
    from freefall.mcp import Bridge
    from freefall.capture.capturer import Capturer
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("freefall.mcp.socket_path", lambda _: "unused")
    monkeypatch.setattr(
        "freefall.mcp.load_config", lambda: Config(provider="fake", decider="fake")
    )
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: None)

    def fake_start(self):
        self.ring.push(Frame(frame()[13:], 128, 96, 0, display=display))
        return self

    monkeypatch.setattr(Capturer, "start", fake_start)

    async def run():
        bridge = Bridge()
        try:
            assert (await bridge.call("observe"))["mode"] == "dry-run"
            assert "simulated" in (await bridge.call("act", lines=["click 2 3"]))[0]
            for mode in ("background", "drive"):
                with pytest.raises(ValueError):
                    await bridge.call("set_mode", mode=mode)
        finally:
            await bridge.close()

    asyncio.run(run())


def test_confirmation_approval_and_task_events(monkeypatch):
    # A background task needs a non-scripted planner (fake: runs in dry-run only),
    # so stand one in under a real-looking spec.
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["mode"] == "background" and c["frame_seq"] == 17
            await ack(ws, c)
            assert (await work) == [f"{DELETE} (ok)"]
            task = s.tasks.add("one")
            await send(ws, "task.dismiss", task_id=task.id)
            await until(ws, "task.updated", state="stopped")
            await send(ws, "task.activate", task_id=task.id)
            await until(ws, "task.updated", state="active")
            await until(ws, "computer.commands")
            await send(ws, "task.finish", task_id=task.id)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_malformed_media_does_not_end_session():
    async def run():
        async with client() as (ws, s):
            for bad in (
                b"bad",
                HEADER.pack(1, float("nan"), 18) + frame(18)[HEADER.size:],
                '{"type":"client.state","data":{"held":null}}',
                '{"type":"client.state","data":[]}',
                "[" * 2000 + "]" * 2000,
                frame(16),
                HEADER.pack(2, 1, 2) + b"x",
                HEADER.pack(1, 1, 18) + b"bad",
            ):
                await ws.send(bad)
                await until(ws, "error", code="bad_event")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="continue")
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_inspect_overlay_and_say():
    async def run():
        async with client() as (ws, s):
            result = asyncio.create_task(
                s.call("act", lines=["inspect 1 2 30 40", 'say "look"'])
            )
            ink = await until(ws, "ink.draw", shape="rect")
            assert ink["params"]["w"] == 30
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "say", text="look")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert len(await result) == 2

    asyncio.run(run())


def test_port_probes_do_not_log_handshake_tracebacks(monkeypatch):
    """The app checks the port with a bare connect-and-close; plain HTTP
    clients send Connection: close. Neither is worth a traceback in
    brain.log. A malformed request still is."""
    import logging
    from pathlib import Path
    from websockets.asyncio.server import serve as listen
    from freefall import server

    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Keep()
    log = server.ws_logger()
    log.addHandler(handler)

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            port = await asyncio.wait_for(ready, 5)

            async def send(data: bytes) -> None:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                if data:
                    writer.write(data)
                    await writer.drain()
                    await reader.read(100)
                writer.close()
                await writer.wait_closed()

            await send(b"")  # BrainProcess.listening: connect, close
            await send(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await asyncio.sleep(0.2)
            assert [r.getMessage() for r in records] == []
            await send(b"NOT HTTP\r\n\r\n")  # a broken client, not a probe
            for _ in range(50):
                if records:
                    break
                await asyncio.sleep(0.02)
            assert [r.getMessage() for r in records] == ["opening handshake failed"]
            assert records[0].exc_info is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        with socket_dir() as directory:
            asyncio.run(run())
    finally:
        log.removeHandler(handler)


def test_push_to_talk_warms_model_connections_once(monkeypatch):
    from freefall.providers import _http
    from freefall.server import session as session_mod

    assert _http.LIMITS.keepalive_expiry == _http.KEEPALIVE_S >= 60
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    warmed = []

    async def fake_warm(url, timeout=5.0):
        warmed.append(url)
        return True

    monkeypatch.setattr(session_mod, "http_warm", fake_warm)
    s = Session(Config(provider="openrouter:google/gemini-3.1-flash-lite", decider="openai:gpt-6-luna",
                       stt="openai:gpt-4o-mini-transcribe", stt_stream=""))  # no realtime socket to a real host

    async def run():
        s.media(HEADER.pack(2, 0, 1) + bytes(160))  # first audio of a push to talk
        s.media(HEADER.pack(2, 0, 2) + bytes(160))  # more audio: no second warm-up
        await s.warming
        s.audio.clear()
        s.media(HEADER.pack(2, 0, 3) + bytes(160))  # next push to talk within a minute
        await asyncio.sleep(0)

    try:
        asyncio.run(run())
    finally:
        s.tasks.close()
    assert warmed == ["https://openrouter.ai/api/v1", "https://api.openai.com/v1"]


def test_warm_up_skips_vendors_without_a_key(monkeypatch):
    for name in ("OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    s = Session(Config(provider="openrouter:x", decider="fake", stt="fake:hello"))
    try:
        assert s.warm_urls() == []
    finally:
        s.tasks.close()


def test_mcp_http_makes_up_a_token_when_none_is_set(monkeypatch):
    from freefall.mcp import ensure_token

    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    made = ensure_token()
    assert made and len(made) == 64 and os.environ["FREEFALL_MCP_TOKEN"] == made
    assert ensure_token() is None  # set now: kept
    build(http=True).streamable_http_app()  # the new token passes the length check


def test_mcp_http_refuses_other_hosts_and_origins(monkeypatch):
    """DNS rebinding: a web page that points its own name at 127.0.0.1 sends
    its own Host and Origin, and is refused even with the right token."""
    import httpx
    import secrets

    token = secrets.token_hex(32)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)

    async def run():
        app = build(http=True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as c,
        ):
            base = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json"}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            ok = await c.post("/mcp", headers=base, json=body)
            assert ok.status_code == 200
            from freefall import __version__
            assert ok.headers["x-freefall-version"] == __version__ and ok.headers["x-freefall-api"] == "1"
            denied = await c.post("/mcp", json=body)
            assert denied.status_code == 401 and denied.headers["x-freefall-api"] == "1"
            evil_host = await c.post("/mcp", headers={**base, "Host": "evil.example:8766"}, json=body)
            assert evil_host.status_code in (403, 421)
            evil_origin = await c.post("/mcp", headers={**base, "Origin": "http://evil.example"}, json=body)
            assert evil_origin.status_code == 403
            local_origin = await c.post("/mcp", headers={**base, "Origin": "http://localhost:3000"}, json=body)
            assert local_origin.status_code == 200

    asyncio.run(run())


def test_concurrent_mcp_calls_run_one_task_at_a_time():
    """Two agents call at once: one task starts, the other is told the
    session is busy; read-only calls keep working while it runs."""
    async def run():
        async with (
            client() as (ws, s),
            create_connected_server_and_client_session(build(s)) as c,
        ):
            results = await asyncio.gather(
                *(c.call_tool("freefall_run_task", {"text": f"task {i}"}) for i in range(4)))
            ok = [r for r in results if not r.isError]
            busy = [r for r in results if r.isError]
            assert len(ok) == 1 and len(busy) == 3
            assert all("busy" in r.content[0].text for r in busy)
            reads = await asyncio.gather(c.call_tool("freefall_tasks", {}), c.call_tool("freefall_tasks", {}))
            assert not any(r.isError for r in reads)
            await until(ws, "computer.commands")
            assert not (await c.call_tool("freefall_stop", {})).isError

    asyncio.run(run())


def test_mcp_config_prints_working_snippets(capsys):
    import tomllib
    from freefall import cli

    configs = cli.mcp_configs("/Users/me/my apps/freefall")
    assert configs["claude"] == "claude mcp add freefall -- '/Users/me/my apps/freefall' mcp"
    assert tomllib.loads(configs["codex"])["mcp_servers"]["freefall"] == {
        "command": "/Users/me/my apps/freefall", "args": ["mcp"]}
    cursor = json.loads(configs["cursor"].split("\n", 1)[1])
    assert cursor["mcpServers"]["freefall"]["args"] == ["mcp"]
    assert cli.main(["mcp-config", "codex"]) == 0
    assert "[mcp_servers.freefall]" in capsys.readouterr().out


def test_repeat_refusal_does_not_stop_the_session(monkeypatch):
    # The repeat breaker hands the planner feedback; in an app session it must
    # not trip the kill switch the way a safety denial does.
    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield "click 4 6\n" * 3 + 'done "ok"\n'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            for _ in range(2):
                await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            blocked = await until(ws, "computer.safety.finished", outcome="block")
            assert blocked["reason"] == "same spot 3 times on one screenshot"
            # The run goes on: the done line after the refusal still reaches the app.
            nxt = (await until(ws, "computer.commands"))["cmds"][0]
            assert nxt["line"] == 'done "ok"'
            await ack(ws, nxt)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_stale_check_sees_a_change_at_the_target_only():
    # stale() decodes at reduced scale: a change at the click point still
    # counts, a change elsewhere does not.
    from io import BytesIO

    from PIL import Image, ImageDraw

    from freefall.capture.ring import Frame
    from freefall.server.dispatch import stale

    def jpeg(box=None):
        im = Image.new("RGB", (640, 400), "white")
        if box:
            ImageDraw.Draw(im).rectangle(box, fill="black")
        buf = BytesIO()
        im.save(buf, "JPEG", quality=90)
        return buf.getvalue()

    old = Frame(jpeg(), 640, 400, 0.0, display=1)
    at_target = Frame(jpeg((95, 95, 110, 110)), 640, 400, 5.0, display=1)
    elsewhere = Frame(jpeg((500, 300, 560, 360)), 640, 400, 5.0, display=1)
    click = parse_line("click 100 100", width=640, height=400)
    assert stale(click, old, at_target, now=5.0)
    assert not stale(click, old, elsewhere, now=5.0)


def test_request_to_first_action_is_logged(monkeypatch, tmp_path):
    planner = FakeProvider(script=["click 2 3\n", 'done "ok"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            events = []
            s.telemetry = type("T", (), {"event": lambda self, kind, **kw: events.append((kind, kw))})()
            await send(ws, "input.text.append", text="test")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            firsts = [kw for kind, kw in events if kind == "first_action"]
            assert len(firsts) == 1 and firsts[0]["source"] == "text" and firsts[0]["ms"] >= 0
            # Where the wait went, in order, each in ms since the request.
            stages = firsts[0]["stages"]
            assert list(stages) == ["started", "planner_request", "first_token", "first_line"]
            assert sorted(stages.values()) == list(stages.values()) and stages["first_line"] <= firsts[0]["ms"]

    asyncio.run(run())


def test_confirmation_names_the_app_and_why_it_asks(monkeypatch):
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "client.state", held=[], frontmost_app="Mail")
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            assert q["app"] == "Mail" and "deletes" in q["kinds"]
            assert " in Mail (" in q["summary"] and "deletes" in q["summary"]
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            await work

    asyncio.run(run())


def test_mcp_profiles_limit_what_clients_may_do(monkeypatch):
    async def run():
        async with client() as (ws, s):
            async with create_connected_server_and_client_session(build(s, profile="read-only")) as c:
                names = {t.name for t in (await c.list_tools()).tools}
                assert names == {"freefall_observe", "freefall_task_status", "freefall_tasks",
                                 "freefall_decide", "freefall_stop"}
            async with create_connected_server_and_client_session(build(s, profile="guide")) as c:
                names = {t.name for t in (await c.list_tools()).tools}
                assert "freefall_point" not in names and "freefall_act" in names
                refused = await c.call_tool("freefall_act", {"lines": ["click 10 10"]})
                assert refused.isError and "profile" in refused.content[0].text
                assert (await c.call_tool("freefall_set_mode", {"mode": "background"})).isError
            monkeypatch.setenv("FREEFALL_MCP_PROFILE", "nope")
            with pytest.raises(ValueError, match="profile"):
                build(s)

    asyncio.run(run())


def test_an_agent_acting_through_mcp_is_announced(monkeypatch):
    async def run():
        async with client() as (ws, s):
            await s.agent_notice({"op": "run_task", "text": "open Safari"})
            n = await until(ws, "agent.notice")
            assert n == {"op": "run_task", "text": "open Safari"}
            await s.agent_notice({"op": "act", "lines": ["click 1 1"]})  # within the quiet minute: no notice
            await s.agent_notice({"op": "observe"})  # looking is not acting
            s._agent_notice_t -= s.AGENT_NOTICE_QUIET_S + 1
            await s.agent_notice({"op": "act", "lines": ["click 1 1", "wait 1"]})
            assert (await until(ws, "agent.notice")) == {"op": "act", "text": "click 1 1; wait 1"}

    asyncio.run(run())


def test_each_turn_is_told_the_app_in_front_now_not_the_one_at_the_start():
    s = Session(Config(provider="fake:scripted", decider="local"))
    s.state = {"frontmost_app": "TextEdit", "pointer": {"x": 1, "y": 2}, "drive_consent": True}
    b = s.brain(planning=True)
    s.state.update(frontmost_app="Safari")
    assert "Safari" in b.live_hints()[0] and "TextEdit" not in "".join(b.live_hints() + b.hints)
    assert "drive_consent" not in b.live_hints()[0]
