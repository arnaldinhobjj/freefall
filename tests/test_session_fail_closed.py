"""What a client sends is checked strictly: only a real `true` grants consent
or approves a step, only the right answer to the right question counts, and a
stop, a revoked consent or a tripped guard leaves nothing running."""
import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from freefall.commands import parse_line
from freefall.config import Config
from freefall.privacy import FrameGuard
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.dispatch import WireGate, WireSink
from freefall.server.session import HEADER, Session

from test_server import DELETE, ack, client, frame, send, until
from ws_test_server import socket_dir, ws_endpoint

NOT_TRUE = ["true", "yes", 1, [True], None]


class Wire:
    """A client connection that only records what the brain sends."""

    def __init__(self, address=None):
        self.remote_address = address
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def kinds(self):
        return [e["type"] for e in self.sent]


@asynccontextmanager
async def wired(address=None, **cfg):
    s = Session(Config(provider="fake", decider="fake", stt="fake:x", **cfg), Wire(address))
    try:
        yield s
    finally:
        await s.close()


# --------------------------------------------------------- consent and modes


@pytest.mark.parametrize("value", NOT_TRUE)
def test_only_true_grants_drive_consent(value):
    modes = ["dry-run", "background", "drive"]

    async def run():
        async with wired() as s:
            with pytest.raises(ValueError, match="consent"):
                await s.create({"mode": "drive", "modes": modes, "drive_consent": value})
        async with wired() as s:
            await s.create({"mode": "dry-run", "modes": modes})
            await s.receive(json.dumps({"type": "client.state", "data": {"drive_consent": value}}))
            with pytest.raises(ValueError, match="consent"):
                await s.call("set_mode", mode="drive")
            # The real thing works, so the refusals above are about the value.
            await s.receive(json.dumps({"type": "client.state", "data": {"drive_consent": True}}))
            assert (await s.call("set_mode", mode="drive")) == {"mode": "drive"}

    asyncio.run(run())


def test_a_command_is_not_sent_once_drive_consent_is_gone():
    async def run():
        async with wired() as s:
            await s.create({"mode": "drive", "modes": ["drive"], "drive_consent": True})
            s.media(frame())
            s.consent, s.cmd_id = False, "c_1"
            before = s.ws.kinds()
            with pytest.raises(ValueError, match="consent"):
                await WireSink(s).execute(parse_line("click 5 5"), s.ring.newest())
            assert s.ws.kinds() == before

    asyncio.run(run())


@pytest.mark.parametrize("value", [None, 0, "", "false", []])
def test_only_false_turns_confirmations_off(value):
    async def run():
        async with wired() as s:
            await s.create({"mode": "background", "modes": ["background"], "confirmations": value})
            assert s.confirmations is True

    asyncio.run(run())


# ------------------------------------------------------------- confirmations


@pytest.mark.parametrize("value", NOT_TRUE)
def test_only_true_approves_a_step(value):
    async def run():
        async with client("background") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=value)
            assert "denied" in (await asyncio.wait_for(work, 3))[-1]

    asyncio.run(run())


def unanswered(monkeypatch):
    """Questions to the user time out at once instead of after 30 or 60 s."""
    ask = Session.request

    async def request(self, key, kind, timeout, **data):
        return await ask(self, key, kind, 0.05 if kind == "confirm.request" else timeout, **data)

    monkeypatch.setattr(Session, "request", request)


def test_a_confirmation_nobody_answers_counts_as_no(monkeypatch):
    unanswered(monkeypatch)

    async def run():
        async with client("background") as (ws, s):
            assert "denied" in (await asyncio.wait_for(s.call("act", lines=[DELETE]), 3))[-1]
            assert not s.pending and not s.asked_at

    asyncio.run(run())


def test_a_read_back_nobody_answers_never_starts_the_task(monkeypatch):
    unanswered(monkeypatch)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())

    async def run():
        async with client("background", permissions="default") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="write a note")
            await until(ws, "confirm.request", read_back=True)
            assert (await until(ws, "say"))["text"] == "Okay, I won't."
            await until(ws, "task.updated", state="stopped")  # until() fails on any command sent

    asyncio.run(run())


def test_a_result_cannot_answer_a_confirmation_nor_a_reply_a_command():
    async def run():
        async with client("background") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            # A command result that names the question leaves it open...
            await send(ws, "computer.command.results", results=[dict(cmd_id=q["confirm_id"], at=1, ok=True)])
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            command = (await until(ws, "computer.commands"))["cmds"][0]
            # ...and an approval that names the command does not acknowledge it.
            await send(ws, "confirm.reply", confirm_id=command["cmd_id"], approved=True)
            await send(ws, "bad")
            await until(ws, "error", code="bad_event")  # both were handled
            assert command["cmd_id"] in s.pending and not work.done()
            await ack(ws, command)
            assert (await asyncio.wait_for(work, 3)) == [f"{DELETE} (ok)"]

    asyncio.run(run())


@pytest.mark.parametrize("ok", ["true", 1, None])
def test_only_true_acknowledges_a_command(ok):
    async def run():
        async with client("background") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press space", "press tab"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=ok)])
            result = await asyncio.wait_for(work, 3)  # the batch ends: "press tab" is never sent
            assert len(result) == 1 and "(ok)" not in result[0]
            assert not s.acted

    asyncio.run(run())


# ------------------------------------------------------------ the gate's inputs


@pytest.mark.parametrize("address, same", [(None, True), (("127.0.0.1", 9), True), (("::1", 9, 0, 0), True),
                                           (("192.168.1.9", 9), False), (("not an address", 9), False)])
def test_full_access_never_counts_files_of_a_client_on_another_machine(tmp_path, address, same):
    """This brain cannot see what existed over there, so nothing the AI makes
    there may later be deleted without asking."""
    async def run():
        async with wired(address, data_dir=str(tmp_path)) as s:
            await s.create({"mode": "background", "modes": ["background"], "permissions": "full_access"})
            gate = WireGate(s, None)
            assert gate.full_access
            assert gate.local_files is same
            assert (s.created_paths.path is not None) is same

    asyncio.run(run())


def test_blocked_apps_from_the_config_reach_a_session():
    async def run():
        async with client("background") as (ws, s):
            s.cfg.blocked_apps = ["Slack"]
            await send(ws, "client.state", frontmost_app="Slack")
            await send(ws, "bad")
            await until(ws, "error", code="bad_event")  # the state above has arrived
            out = await asyncio.wait_for(s.call("act", lines=["click 10 10"]), 3)
            assert "denied" in out[0] and "blocked list" in out[0]
            assert not s.acted

    asyncio.run(run())


def test_a_task_ends_at_its_first_denied_line(monkeypatch):
    """The planner gets no second try after a hard deny."""
    planner = FakeProvider(script=['type "sudo reboot"\nclick 5 5\n', "click 6 6\n", 'done "ok"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="restart it")
            blocked = await until(ws, "computer.safety.finished")  # until() fails on any command sent
            assert blocked["outcome"] == "block"
            await until(ws, "task.updated", state="stopped")
            await asyncio.wait_for(s.job, 3)
            assert not s.acted

    asyncio.run(run())


# ----------------------------------------------------- audio, frames and stop


def test_stop_throws_away_what_was_said_so_far():
    async def run():
        async with client("background") as (ws, s):
            await ws.send(HEADER.pack(2, 0.5, 1) + b"\0\1" * 24000)
            await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
            await until(ws, "computer.label.updated", label="Paused")
            assert not s.audio and not s.talking
            # Letting go of the talk keys afterwards has nothing to transcribe.
            await send(ws, "input.audio.end")
            await until(ws, "error", code="bad_event")
            assert s.transcription is None and s.job is None

    asyncio.run(run())


def test_speech_after_the_frame_guard_tripped_starts_nothing(monkeypatch):
    async def said(self, pcm, stream=None):
        return "write a note"

    monkeypatch.setattr(Session, "transcribe", said)

    async def run():
        async with wired() as s:
            s.frame_guard = FrameGuard([[0, 0, 10, 10]])
            s.media(frame(color="black"))
            s.frame_guard.tripped = "another app was in the frame"
            await s.listen(b"")
            assert s.job is None and not s.tasks.list()
            s.frame_guard = None
            await s.listen(b"")
            assert s.job is not None  # the same words do start a task otherwise

    asyncio.run(run())


def test_frames_reach_the_ring_without_metadata():
    exif = Image.Exif()
    exif[0x010E] = "taken at home"
    buf = BytesIO()
    Image.new("RGB", (64, 48), "teal").save(buf, "JPEG", exif=exif.tobytes())
    assert b"taken at home" in buf.getvalue()
    s = Session(Config())
    s.media(HEADER.pack(1, 0.0, 1) + buf.getvalue())
    assert b"taken at home" not in s.ring.newest().jpeg


def test_oversized_media_is_refused_and_dropped():
    s = Session(Config())
    buf = BytesIO()
    Image.new("L", (4001, 4000)).save(buf, "JPEG")
    with pytest.raises(ValueError, match="too large"):
        s.media(HEADER.pack(1, 0.0, 1) + buf.getvalue())
    assert s.ring.newest() is None
    minute = b"\0" * (24000 * 2 * 60)
    s.media(HEADER.pack(2, 0.0, 1) + minute)
    s.media(HEADER.pack(2, 0.0, 2) + minute)
    with pytest.raises(ValueError, match="oversized"):
        s.media(HEADER.pack(2, 0.0, 3) + b"\0\0")  # over two minutes
    assert not s.audio


# -------------------------------------------------- the socket and the control channel


def test_only_the_session_path_opens_a_session():
    async def run():
        hub = Hub(Config())
        with socket_dir() as tmp:
            async with ws_endpoint(hub.websocket, tmp + "/ws") as connect_to:
                async with connect_to("ws://localhost/other") as ws:
                    await asyncio.wait_for(ws.wait_closed(), 3)
                    assert ws.close_code == 1008 and not hub.sessions

    asyncio.run(run())


class Writer:
    def __init__(self):
        self.data, self.closed = b"", False

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True


async def control(hub, request):
    reader, writer = asyncio.StreamReader(), Writer()
    reader.feed_data(json.dumps(request).encode() + b"\n")
    reader.feed_eof()
    await hub.control(reader, writer)
    assert writer.closed
    return json.loads(writer.data)


class FakeSession:
    """What Hub.control uses of a Session, recording the order of calls."""

    def __init__(self, calls):
        self.calls = calls

    async def agent_notice(self, req):
        self.calls.append(("notice", req["op"]))

    async def call(self, op, **args):
        if op == "observe":
            raise RuntimeError("open /home/someone/private.txt")
        self.calls.append((op, args))
        return "ran"


def test_control_tells_the_user_before_an_agent_acts():
    async def run():
        hub, calls = Hub(Config()), []
        assert await control(hub, {"op": "act", "lines": ["click 1 1"]}) == {"offline": True}
        hub.sessions = {FakeSession(calls)}
        assert await control(hub, {"op": "act", "lines": ["click 1 1"]}) == {"value": "ran"}
        assert calls == [("notice", "act"), ("act", {"lines": ["click 1 1"]})]

    asyncio.run(run())


def test_control_refuses_to_guess_between_two_apps():
    async def run():
        hub, calls = Hub(Config()), []
        hub.sessions = {FakeSession(calls), FakeSession(calls)}
        reply = await control(hub, {"op": "act", "lines": ["click 1 1"]})
        assert "only one app" in reply["error"] and not calls

    asyncio.run(run())


def test_control_errors_never_carry_internals():
    async def run():
        hub = Hub(Config())
        hub.sessions = {FakeSession([])}
        assert await control(hub, {"op": "observe"}) == {"error": "control request failed"}
        assert "error" in await control(hub, ["not", "an", "object"])

    asyncio.run(run())
