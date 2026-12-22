"""A program that acts through the control socket (freefall_act over MCP) and
goes away must not leave its remaining lines running."""
import asyncio
import json
import sys

import pytest

from test_server import ack, client, until
from ws_test_server import socket_dir

from freefall.config import Config
from freefall.server import Hub


class Writer:
    def __init__(self):
        self.sent = b""
        self.closed = False
        self.gone = False

    def write(self, data):
        self.sent += data

    async def drain(self):
        if self.gone:
            raise ConnectionResetError

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed


async def ask(s, **request):
    """One control request; returns (reader, writer, the running handler)."""
    hub = Hub(Config())
    hub.sessions = {s}
    reader, writer = asyncio.StreamReader(), Writer()
    reader.feed_data(json.dumps(request).encode() + b"\n")
    return reader, writer, asyncio.create_task(hub.control(reader, writer))


def test_an_agent_that_disconnects_during_act_stops_acting():
    async def run():
        async with client() as (ws, s):
            reader, writer, handler = await ask(s, op="act", lines=["click 10 10", "click 20 20", "click 30 30"])
            first = (await until(ws, "computer.commands"))["cmds"][0]
            writer.gone = True
            reader.feed_eof()  # the MCP call was cancelled, or its program quit
            await asyncio.sleep(0.25)
            await ack(ws, first)
            async with asyncio.timeout(3):
                await handler  # `until` fails the test on another command
                await until(ws, "computer.label.updated", label="Listening")
            assert s.job.done() and writer.closed
            s.idle()

    asyncio.run(run())


def test_an_agent_that_stays_gets_every_line_run():
    async def run():
        async with client() as (ws, s):
            _, writer, handler = await ask(s, op="act", lines=["click 10 10", "click 20 20"])
            for _ in range(2):
                await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await handler
            assert len(json.loads(writer.sent)["value"]) == 2

    asyncio.run(run())


class ActingSession:
    """`act` takes half a second and notes how it ended."""

    def __init__(self):
        self.outcome = None

    async def agent_notice(self, req):
        pass

    async def call(self, op, **args):
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            self.outcome = "cancelled"
            raise
        self.outcome = "ran"
        return ["ok"]


TRANSPORTS = ["tcp"] if sys.platform == "win32" else ["tcp", "unix"]


@pytest.mark.parametrize("kind", TRANSPORTS)
@pytest.mark.parametrize("leave", ["half-close", "close", "abort"])
def test_only_a_caller_that_is_gone_ends_its_act(kind, leave):
    """The real sockets: tcp is the Windows control channel."""
    async def run():
        s, hub = ActingSession(), Hub(Config())
        hub.sessions = {s}
        with socket_dir() as tmp:
            if kind == "unix":
                server = await asyncio.start_unix_server(hub.control, tmp + "/c")
                reader, writer = await asyncio.open_unix_connection(tmp + "/c")
            else:
                server = await asyncio.start_server(hub.control, "127.0.0.1", 0)
                reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
            async with server:
                writer.write(b'{"op": "act", "lines": ["wait 1"]}\n')
                await writer.drain()
                if leave == "half-close":
                    writer.write_eof()  # nothing more to send, still reading
                    assert json.loads(await reader.readline()) == {"value": ["ok"]}
                    assert s.outcome == "ran"
                    writer.close()
                    return
                await asyncio.sleep(0.05)
                writer.close() if leave == "close" else writer.transport.abort()
                await asyncio.sleep(0.4)
                assert s.outcome == "cancelled"

    asyncio.run(run())
