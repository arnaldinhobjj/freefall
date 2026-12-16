"""Replay recorded accessibility tables (tests/fixtures/ax) through the brain.

Each fixture is one app's `ax.elements` payload plus cases: spoken requests
that must become an element line without a model, lines that must reach the
client unchanged, lines that must ask first, and lines the brain must refuse.
The test plays the Mac client over a unix socket: no Mac, model or OS input.
See tests/fixtures/ax/README.md for recording real ones.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from freefall.commands import Rejected, parse_line
from freefall.config import Config
from freefall.elements import parse_table
from freefall.server import Hub

from test_server import HEADER, send, until
from ws_test_server import socket_dir, ws_connection

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "ax").glob("*.json"))


def load(path):
    fx = json.loads(path.read_text())
    assert isinstance(fx.get("app"), str) and isinstance(fx.get("synthetic"), bool), path.name
    assert isinstance(fx.get("payload"), dict) and isinstance(fx.get("cases"), list), path.name
    return fx


def frame(w, h, seq=17):
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


@asynccontextmanager
async def client(fx, tmp_path):
    w, h = fx["payload"]["frame"]
    hub = Hub(Config(provider="fake", decider="local", stt="fake:search", data_dir=str(tmp_path)))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode="background", modes=["dry-run", "background"], target_app=fx["app"])
            await until(ws, "session.created")
            await ws.send(frame(w, h))
            await send(ws, "media.frame.meta", seq=17, display=1)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            await send(ws, "ax.elements", **dict(fx["payload"], frame_seq=17))
            await asyncio.sleep(0.05)
            assert s.elements.latest is not None, "the brain refused the table"
            yield ws, s


def test_there_is_at_least_one_fixture():
    assert FIXTURES


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_fixture_table_parses_and_renders(path):
    fx = load(path)
    t = parse_table(fx["payload"])
    assert len(t) > 0
    lines = t.lines()
    assert all(line.startswith("#") for line in lines)


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_fixture_cases(path, tmp_path):
    fx = load(path)

    async def case(c):
        async with client(fx, tmp_path) as (ws, s):
            if "say" in c:
                s.cfg.provider = "unknown-vendor:none"  # any model call would fail
                await send(ws, "input.text.append", text=c["say"])
                cmd = (await until(ws, "computer.commands"))["cmds"][0]
                assert cmd["line"] == c["expect"], (path.name, c)
                await send(ws, "computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=True)])
                await asyncio.wait_for(s.job, 3)
                return
            if "rejected" in c:
                p = parse_line(c["act"], elements=s.elements.latest)
                assert isinstance(p, Rejected) and c["rejected"] in p.reason, (path.name, c, p)
                with pytest.raises(ValueError):  # and nothing reaches the client
                    await s.call("act", lines=[c["act"]])
                return
            work = asyncio.create_task(s.call("act", lines=[c["act"]]))
            if c.get("confirm"):
                q = await until(ws, "confirm.request")
                await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
                assert "denied" in (await work)[-1], (path.name, c)
                return
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["line"] == c["expect"] and cmd["element"]["table"] == fx["payload"]["table"], (path.name, c)
            await send(ws, "computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=True)])
            assert "ok" in (await work)[-1], (path.name, c)

    async def run():
        for c in fx["cases"]:
            await case(c)

    asyncio.run(run())
