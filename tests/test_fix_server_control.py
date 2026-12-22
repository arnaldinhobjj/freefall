"""A program that acts through the control socket (freefall_act over MCP) and
goes away must not leave its remaining lines running."""
import asyncio
import json

from test_server import ack, client, until

from freefall.config import Config
from freefall.server import Hub


class Writer:
    def __init__(self):
        self.sent = b""
        self.closed = False

    def write(self, data):
        self.sent += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True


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
            reader.feed_eof()  # the MCP call was cancelled, or its program quit
            await asyncio.sleep(0.05)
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
