"""Freefall MCP tools. The app is the only live input backend."""

import asyncio
import hmac
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent
from starlette.responses import Response
from pydantic import BaseModel, Field

from .. import __version__
from ..commands import GUIDE_VERBS, Command, parse_line
from ..config import ConfigError, load_config
from ..server import Session, socket_path

Mode = Literal["dry-run", "background", "drive", "guide"]
# What an MCP client may do (`freefall mcp --profile`, FREEFALL_MCP_PROFILE):
# "read-only" sees the screen and answers questions, never acts or starts a
# task; "guide" may also run tasks, always in Guide mode (it points and
# draws, never clicks or types); "full" is every tool.
PROFILES = ("read-only", "guide", "full")
READ_ONLY_TOOLS = {"freefall_observe", "freefall_task_status", "freefall_tasks", "freefall_decide", "freefall_stop"}
# The tool API's version: bump it when a tool is removed or a parameter
# changes meaning (adding a tool or an optional parameter does not). HTTP
# replies carry it with the Freefall version, and MCP's serverInfo.version
# is the Freefall version, so clients can check what they talk to.
API_VERSION = "1"
VERSION_HEADERS = [(b"x-freefall-version", __version__.encode()), (b"x-freefall-api", API_VERSION.encode())]


class LocalHTTP(FastMCP):
    def streamable_http_app(self):
        token = os.environ.get("FREEFALL_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise ConfigError("Set FREEFALL_MCP_TOKEN to a random token (32+ printable ASCII characters, no spaces)")
        expected = ("Bearer " + token).encode()
        app = super().streamable_http_app()

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] != "http":
                    return await next_app(scope, receive, send)

                async def versioned(message):
                    if message["type"] == "http.response.start":
                        message = {**message, "headers": [*message.get("headers", []), *VERSION_HEADERS]}
                    await send(message)

                values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                if len(values) != 1 or not hmac.compare_digest(values[0], expected):
                    return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                        scope, receive, versioned)
                await next_app(scope, receive, versioned)
            return handle

        app.add_middleware(authenticate)
        return app


class Decision(BaseModel):
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = Field(None, ge=2, le=10)


class _AnyElement:
    """Stands in for the app's element table, which only the brain has, so
    `press #4` is read as the acting line it is instead of as unparsable."""

    table = None

    def get(self, n):
        return dict(x=0, y=0, w=1, h=1)


class Bridge:
    def __init__(self):
        self.local = None

    async def close(self):
        if self.local:
            await self.local.close()
            self.local = None

    @staticmethod
    async def _open_windows(path):
        """(reader, writer, token) for the brain's loopback control port, or
        None when no brain is running (missing, stale or malformed endpoint)."""
        try:
            endpoint = json.loads(Path(path).read_text(encoding="utf-8"))
            port, token = int(endpoint["port"]), endpoint["token"]
            if not isinstance(token, str):
                return None
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=16 << 20), 5
            )
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            return None
        return reader, writer, token

    async def call(self, op, **args):
        path = socket_path(int(os.getenv("FREEFALL_PORT", "8765")))
        conn = None
        if sys.platform == "win32":
            conn = await self._open_windows(path)
        else:
            try:
                reader, writer = await asyncio.open_unix_connection(path, limit=16 << 20)
                conn = reader, writer, None
            except (FileNotFoundError, ConnectionRefusedError):
                pass
        if conn is not None:
            reader, writer, token = conn
            request = dict(op=op, **args)
            if token is not None:
                request["token"] = token
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
            if token is not None and response.get("error") == "unauthorized":
                response = {}  # endpoint file from an older run: use the local session
            if "error" in response:
                raise ValueError(response["error"])
            if "value" in response:
                await self.close()
                return response["value"]
        if not self.local:
            self.local = Session(load_config())
        return await self.local.call(op, **args)


def build(bridge=None, host="127.0.0.1", port=8766, *, http=False, profile: str | None = None):
    bridge = bridge or Bridge()
    profile = profile or os.environ.get("FREEFALL_MCP_PROFILE", "") or "full"
    if profile not in PROFILES:
        raise ConfigError(f"MCP profile must be one of {', '.join(PROFILES)}, got {profile!r}")
    guide_only = profile == "guide"

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            await bridge.close()

    # Resolve the SDK lifespan forward reference before settings validation.
    Settings.model_rebuild()
    server = LocalHTTP if http else FastMCP
    m = server(
        "freefall",
        host=host,
        port=port,
        stateless_http=http,
        lifespan=None if http else lifespan,
    )
    m._mcp_server.version = __version__  # serverInfo.version (FastMCP has no public setter)

    @m.tool()
    async def freefall_observe():
        """Return the latest JPEG, frame sequence, mode, label and task states."""
        data = await bridge.call("observe")
        jpeg = data.pop("jpeg")
        return [
            TextContent(type="text", text=json.dumps(data)),
            ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
        ]

    @m.tool()
    async def freefall_run_task(
        text: str,
        mode: Mode | None = None,
        provider: str | None = None,
        decider: str | None = None,
    ) -> dict:
        """Start a task in `mode`, or in the app's current mode (Background by default; dry-run
        without the app). Poll freefall_task_status with task_id. Drive needs explicit app consent."""
        if guide_only:
            mode = "guide"  # profile "guide": tasks point and draw, never act
        return await bridge.call(
            "run_task", text=text, mode=mode, provider=provider, decider=decider
        )

    @m.tool()
    async def freefall_task_status(id: int) -> dict:
        """Look up one task by numeric ID, including notes and completion state."""
        return await bridge.call("task_status", id=id)

    @m.tool()
    async def freefall_tasks() -> list[dict]:
        """List this session's active, queued, done and stopped tasks."""
        return await bridge.call("tasks")

    @m.tool()
    async def freefall_act(lines: list[str]) -> list[str]:
        """Run validated command lines in order through safety in the current mode. Coordinates are JPEG pixels."""
        if guide_only:
            for line in lines:
                cmd = parse_line(line, elements=_AnyElement())
                if isinstance(cmd, Command) and cmd.verb not in GUIDE_VERBS:
                    raise ValueError(f'this MCP server runs with profile "guide": {cmd.verb} acts, only showing '
                                     "lines are allowed (point, circle, arrow, highlight, callout, draw, panel, clear, say)")
        return await bridge.call("act", lines=lines)

    @m.tool()
    async def freefall_point(instruction: str) -> list[str]:
        """Hand one short mouse step, e.g. 'Click the "Apply" button', to the pointer lane (Dexter).
        Its clicks, moves and scrolls run through safety in the current mode. Needs FREEFALL_POINTER
        and a client capturing one target app."""
        quoted = instruction.replace("\\", "\\\\").replace('"', '\\"')
        return await bridge.call("act", lines=[f'point "{quoted}"'])

    @m.tool()
    async def freefall_decide(questions: list[Decision]) -> list[dict]:
        """Ask predicate, choice (options) or score (levels) questions about the screen without acting."""
        return await bridge.call(
            "decide", questions=[q.model_dump() for q in questions]
        )

    @m.tool()
    async def freefall_stop() -> dict:
        """Cancel the current task and pending commands. A fresh frame is required to resume."""
        return await bridge.call("stop")

    @m.tool()
    async def freefall_set_mode(mode: Mode) -> dict:
        """Select a supported input mode while idle. Only the app can grant drive consent."""
        if guide_only and mode != "guide":
            raise ValueError('this MCP server runs with profile "guide": only mode "guide" is allowed')
        return await bridge.call("set_mode", mode=mode)

    if profile == "read-only":
        for name in [t.name for t in m._tool_manager.list_tools()]:
            if name not in READ_ONLY_TOOLS:
                m.remove_tool(name)
    elif guide_only:
        m.remove_tool("freefall_point")  # the pointer lane clicks
    return m


def ensure_token() -> str | None:
    """Make up a random bearer token for this run when FREEFALL_MCP_TOKEN is
    unset. Returns the new token (to show once), or None when one was set."""
    if os.environ.get("FREEFALL_MCP_TOKEN"):
        return None
    token = secrets.token_hex(32)
    os.environ["FREEFALL_MCP_TOKEN"] = token
    return token


def run(http, profile: str | None = None):
    if not http:
        return build(profile=profile).run()
    host, _, port = http.rpartition(":")
    if host != "127.0.0.1" or not (port.isascii() and port.isdigit() and int(port) <= 65535):
        raise ConfigError(f"MCP HTTP requires 127.0.0.1:PORT (for example 127.0.0.1:8766), got {http!r}")
    if (made := ensure_token()) is not None:
        print("FREEFALL_MCP_TOKEN is not set, so this run uses a new random token. Send it as\n"
              f"  Authorization: Bearer {made}\n"
              "Set FREEFALL_MCP_TOKEN yourself to keep one token across restarts.", file=sys.stderr, flush=True)

    async def serve_http():
        # A shared local brain must survive individual stateless HTTP requests.
        bridge = Bridge()
        try:
            await build(bridge, host, int(port), http=True, profile=profile).run_streamable_http_async()
        finally:
            await bridge.close()

    asyncio.run(serve_http())
