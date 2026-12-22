"""WebSocket sessions and an owner-only local control channel.

POSIX uses a unix socket in ~/.freefall (0700). Windows has no asyncio unix
server, so there the control channel is a loopback TCP port; its port and a
random per-run token go to ~/.freefall/control-<port>.json, protected by the
user profile's ACLs, and every request must carry that token.

The WebSocket can be locked to one client: when FREEFALL_BRAIN_TOKEN is set
(the macOS app sets it for the brain it starts), every handshake must carry
`Authorization: Bearer <token>`, and the brain proves it knows the token by
answering the client's `X-Freefall-Nonce` with `X-Freefall-Proof`, the
HMAC-SHA256 of the nonce keyed by the token. So another local program can
neither use this brain nor pose as it.
"""

import asyncio
import hashlib
import hmac
import http
import json
import logging
import os
import re
import secrets
import struct
import sys
import tempfile
from pathlib import Path

from websockets.asyncio.server import serve as listen
from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidUpgrade

from .dispatch import DryRunOnly
from .session import Session


def socket_path(port):
    directory = Path.home() / ".freefall"
    if sys.platform == "win32":
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"control-{port}.json"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid == os.getuid() and info.st_mode & 0o077 and not info.st_mode & 0o022:
        # Made earlier under the default umask: others could read it but never
        # write to it, so nothing can have been planted and tightening is safe.
        directory.chmod(0o700)
        info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("~/.freefall must be private (0700)")
    return directory / f"control-{port}.sock"


class Hub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.sessions = set()

    async def websocket(self, ws):
        if ws.request.path != "/v1/session":
            await ws.close(1008, "expected /v1/session")
            return
        s = Session(self.cfg, ws)
        try:
            raw = await asyncio.wait_for(ws.recv(), 10)
            if not isinstance(raw, str):
                raise ValueError
            first = json.loads(raw)
            if not isinstance(first["data"], dict):
                raise ValueError
            if first["type"] != "session.create":
                raise ValueError
            await s.create(first["data"])
            self.sessions.add(s)
            async for msg in ws:
                try:
                    await s.receive(msg)
                except DryRunOnly as exc:
                    await s.emit("error", code="dry_run_only", message=str(exc))
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    RecursionError,
                    OverflowError,
                    SyntaxError,
                    struct.error,
                    OSError,
                ):
                    await s.emit(
                        "error",
                        code="bad_event",
                        message="Invalid event or busy session",
                    )
        except (ValueError, TypeError, KeyError, IndexError, RecursionError, TimeoutError):
            await ws.close(1008, "invalid session.create or missing consent")
        except ConnectionClosed:
            pass
        finally:
            self.sessions.discard(s)
            await s.close()

    @staticmethod
    async def hung_up(reader, writer):
        """Return once the caller has closed its connection. End of file alone
        may only mean that it has nothing more to send and still reads; after
        a full close, writing fails too (on the first write or the next one).
        Spaces in front of the JSON answer change nothing for a reader."""
        await reader.read()
        try:
            while not writer.is_closing():
                writer.write(b" ")
                await writer.drain()
                await asyncio.sleep(0.1)
        except OSError:
            pass

    async def while_connected(self, reader, writer, call):
        """Run `call` until it ends or its caller hangs up: an agent whose act
        was cancelled, or that quit, must not go on clicking."""
        work = asyncio.create_task(call)
        gone = asyncio.create_task(self.hung_up(reader, writer))
        try:
            await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                raise ValueError("the caller disconnected")
            return work.result()
        finally:
            for task in (work, gone):
                task.cancel()
            await asyncio.gather(work, gone, return_exceptions=True)

    async def control(self, reader, writer, *, token=None):
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if token is not None:  # Windows loopback port: anyone local can connect
                presented = req.pop("token", None) if isinstance(req, dict) else None
                if not isinstance(presented, str) or not hmac.compare_digest(presented, token):
                    raise ValueError("unauthorized")
            result: dict[str, object]
            if not self.sessions:
                result = {"offline": True}
            elif len(self.sessions) > 1:
                raise ValueError("connect only one app for MCP control")
            else:
                s = next(iter(self.sessions))
                await s.agent_notice(req)
                call = s.call(**req)
                result = {"value": await (self.while_connected(reader, writer, call) if req.get("op") == "act" else call)}
        except ValueError as exc:
            result = {"error": str(exc)}
        except Exception:
            result = {"error": "control request failed"}
        try:
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except OSError:
            pass  # the caller is gone: nobody to answer
        finally:
            writer.close()


class _WindowsControl:
    """Loopback control server plus its endpoint file, removed on exit."""

    def __init__(self, server, path):
        self.server = server
        self.path = path

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.path.unlink(missing_ok=True)
        self.server.close()
        await self.server.wait_closed()
        return False


async def _start_windows_control(hub, path):
    token = secrets.token_hex(32)
    server = await asyncio.start_server(
        lambda r, w: hub.control(r, w, token=token), "127.0.0.1", 0, limit=256 << 10
    )
    path = Path(path)
    tmp = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        tmp = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"port": server.sockets[0].getsockname()[1], "token": token}))
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        server.close()
        await server.wait_closed()
        raise
    return _WindowsControl(server, path)


class _ProbeFilter(logging.Filter):
    """Drop websockets' "opening handshake failed" traceback when the peer was
    only checking the port: the macOS app connects and closes to see whether a
    brain is listening, and plain HTTP clients send `Connection: close`. Any
    other handshake failure keeps its traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() != "opening handshake failed" or not record.exc_info:
            return True
        exc = record.exc_info[1]
        probe = isinstance(exc, InvalidUpgrade) or (
            isinstance(exc, InvalidMessage) and isinstance(exc.__cause__, EOFError)
        )
        return not probe


class _TokenFilter(logging.Filter):
    """At debug level websockets logs every handshake header, the token too."""
    def filter(self, record):
        text = record.getMessage()
        if "bearer " in text.lower():
            record.msg, record.args = re.sub(r"(?i)(bearer\s+)\S+", r"\1[hidden]", text), None
        return True


def ws_logger() -> logging.Logger:
    log = logging.getLogger("freefall.server.ws")
    if not any(isinstance(f, _ProbeFilter) for f in log.filters):
        log.addFilter(_ProbeFilter())
        log.addFilter(_TokenFilter())
    return log


TOKEN_ENV = "FREEFALL_BRAIN_TOKEN"  # noqa: S105 (an env var name)
NONCE_HEADER = "X-Freefall-Nonce"
PROOF_HEADER = "X-Freefall-Proof"


def brain_proof(token: str, nonce: str) -> str:
    """Hex HMAC-SHA256 of the client's nonce, keyed by the shared token."""
    return hmac.new(token.encode(), nonce.encode(), hashlib.sha256).hexdigest()


def take_token(env=os.environ) -> str | None:
    """Read the client token once and drop it from the environment, so
    processes the brain starts (model CLIs, helpers) never inherit it."""
    token = env.pop(TOKEN_ENV, None)
    return token or None


def handshake_hooks(token: str | None):
    """process_request / process_response for `listen`: no-ops without a token."""
    if not token:
        return None, None

    def process_request(connection, request):
        auth = request.headers.get("Authorization", "")
        scheme, _, presented = auth.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.strip().encode(), token.encode()):
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "This brain only accepts the app that started it.\n")
        return None

    def process_response(connection, request, response):
        nonce = request.headers.get(NONCE_HEADER)
        if nonce and len(nonce) <= 256 and response.status_code == http.HTTPStatus.SWITCHING_PROTOCOLS:
            response.headers[PROOF_HEADER] = brain_proof(token, nonce)
        return None

    return process_request, process_response


async def serve(host, port, cfg, token=None):
    hub = Hub(cfg)
    path = socket_path(port)
    if token is None:
        token = take_token()
    process_request, process_response = handshake_hooks(token)
    async with listen(hub.websocket, host, port, max_size=8 << 20, origins=[None], logger=ws_logger(),
                      process_request=process_request, process_response=process_response):
        if sys.platform == "win32":
            control = await _start_windows_control(hub, path)
        else:
            control = await asyncio.start_unix_server(hub.control, path)
        async with control:
            await asyncio.Future()
