"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from collections.abc import AsyncIterator

import httpx

from ..config import _is_loopback
from ..redact import redact
from .base import ProviderError, StreamTiming

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# Keep idle connections for two minutes, not httpx's default 5 s: voice use
# has pauses longer than 5 s, and every request after one would otherwise pay
# a new TCP and TLS handshake to the model.
KEEPALIVE_S = 120.0
LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=KEEPALIVE_S)
USER_AGENT = "freefall/0.1"

# base URL -> (event loop, pooled client). An httpx.AsyncClient belongs to
# the loop that first used it (its pool holds loop-owned sockets and locks),
# so a client from a finished loop must never be handed to the next one: the
# CLI runs several asyncio.run() blocks in one process.
_clients: dict[str, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def _origin(url: str) -> str:
    """Keep local and remote pools separate without caching paths or query strings."""
    target = httpx.URL(url)
    return f"{target.scheme}://{target.netloc.decode('ascii')}"


def client(base_url: str = "") -> httpx.AsyncClient:
    """One pooled client per base URL and event loop so TLS sessions are reused."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(base_url)
    if entry is None or entry[0] is not loop or entry[1].is_closed:
        # Match doctor: a local model should not require NO_PROXY to be reachable.
        c = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            limits=LIMITS,
            headers={"user-agent": USER_AGENT},
            trust_env=not _is_loopback(httpx.URL(base_url).host),
        )
        _clients[base_url] = (loop, c)
    else:
        c = entry[1]
    return c


async def warm(base_url: str, timeout: float = 5.0) -> bool:
    """Open a pooled connection to `base_url` ahead of the first real request,
    so that request skips the TCP and TLS handshake. Sends no credentials and
    no content: a bare HEAD whose answer (often 404) is ignored."""
    if not base_url:
        return False
    try:
        await client(base_url).head(base_url, timeout=timeout)
        return True
    except Exception:
        return False


async def aclose_all() -> None:
    """Close this loop's pooled clients. Clients from another loop cannot be
    closed safely from here; they are dropped and reclaimed by the GC."""
    loop = asyncio.get_running_loop()
    draining = [t for t in _draining if t.get_loop() is loop]
    for t in draining:
        t.cancel()
    await asyncio.gather(*draining, return_exceptions=True)
    for key in [k for k, (owner, _) in _clients.items() if owner is loop]:
        await _clients.pop(key)[1].aclose()


def _safe_error_text(body: bytes, limit: int = 400) -> str:
    """Error message only, with credentials scrubbed. Drops account ids and
    other echoed fields; keeps the error code when the body has one."""
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, list) and err and isinstance(err[0], dict):
            err = err[0].get("error", err[0])
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("type") or err.get("status") or err)
            code = err.get("code") or err.get("status")
            if isinstance(code, (str, int)) and str(code) not in text:
                text = f"{code}: {text}"
        else:
            text = str(err)
    except (ValueError, AttributeError):
        pass
    # Scrub before cutting, so a key is never left half-visible at the limit.
    return redact(text)[:limit]


_LINE_BREAK = re.compile(r"\r\n|\n|\r")


async def sse_lines(resp: httpx.Response) -> AsyncIterator[str]:
    """Lines of an event stream. Not `aiter_lines`: that also breaks at U+2028,
    U+0085 and other characters that JSON text may hold unescaped."""
    buf = ""
    async for text in resp.aiter_text():
        buf += text
        held = buf.endswith("\r")  # its "\n" may come with the next chunk
        *lines, buf = _LINE_BREAK.split(buf[:-1] if held else buf)
        if held:
            buf += "\r"
        for line in lines:
            yield line
    if buf:
        yield buf.removesuffix("\r")


DRAIN_S = 0.5  # how long the end of a finished reply may take to arrive
DRAIN_FIRST_S = 0.02  # ... of which the reply itself waits this long
_draining: set[asyncio.Task[None]] = set()


async def _drain(resp: httpx.Response, lines: AsyncIterator[str]) -> None:
    """Read a reply to its end after the vendor's last event. httpx can only
    use the connection again when the whole body was read; otherwise the next
    request pays a new TCP and TLS handshake. Too slow: just close it."""
    try:
        async with asyncio.timeout(DRAIN_S):
            async for _ in lines:
                pass
    except Exception:
        pass
    finally:
        await resp.aclose()


async def _drain_later(resp: httpx.Response, lines: AsyncIterator[str]) -> None:
    """Drain in the background, so the turn never waits for the server."""
    task = asyncio.create_task(_drain(resp, lines))
    _draining.add(task)
    task.add_done_callback(_draining.discard)
    # The end mostly comes right behind the last event. Give it a moment: a
    # request that starts at once (the planner after the "meant for Freefall?"
    # judge) would otherwise find the connection still taken and open another.
    await asyncio.wait({task}, timeout=DRAIN_FIRST_S)


async def _sse_data(resp: httpx.Response, lines: AsyncIterator[str]) -> AsyncIterator[str | None]:
    """Mark event boundaries with None, including a missing final blank line."""
    stream = False
    async for line in lines:
        if not line:
            yield None
        elif line.startswith("data:"):
            stream = True
            data = line[5:].strip()
            if data == "[DONE]":
                break
            if data:
                yield data
    if not stream:
        # A redirect, a sign-in page, or a local server's "unknown endpoint"
        # sent with status 200: not an empty answer from a model.
        raise ProviderError(f"HTTP {resp.status_code} from {resp.request.url.host}: the answer is not a model stream "
                            "(check the base URL)")
    yield None


def unsendable() -> ProviderError:
    """For httpx.LocalProtocolError: it refused our own request, in practice a
    key no header can carry. Its message quotes the whole header, key included: leave it out."""
    return ProviderError("the request could not be sent: the API key holds a line break or another character "
                         "that is not allowed in it")


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
    last: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives.
    `last`: the `type` of the vendor's final event, when it sends no `[DONE]`."""
    c = client(base_url or _origin(url))
    try:
        resp = await c.send(c.build_request("POST", url, headers=headers, json=payload), stream=True)
    except httpx.LocalProtocolError:
        raise unsendable() from None
    lines = sse_lines(resp)
    ended = False  # `_drain` closes the response
    try:
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            body = await resp.aread()
            raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(body)}")
        pending: list[str] = []
        async for data in _sse_data(resp, lines):
            if data is None:
                if not pending:
                    continue
                raw = "\n".join(pending)
                pending.clear()
            elif pending:
                pending.append(data)
                continue
            else:
                # Some compatible servers omit separators between complete objects.
                raw = data
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                # Only an incomplete first line can continue after a newline.
                if data is not None and exc.pos == len(raw):
                    pending.append(data)
                continue
            if isinstance(event, dict):
                if last is not None and event.get("type") == last:
                    ended = True
                    await _drain_later(resp, lines)
                    yield event
                    return
                yield event
        ended = True
        await _drain_later(resp, lines)
    finally:
        if not ended:
            await resp.aclose()


async def post_json(
    url: str, *, headers: dict[str, str], payload: dict[str, Any], base_url: str = "", timeout: float | None = None
) -> dict[str, Any]:
    c = client(base_url or _origin(url))
    try:
        resp = await c.post(url, headers=headers, json=payload, timeout=timeout or DEFAULT_TIMEOUT)
    except httpx.LocalProtocolError:
        raise unsendable() from None
    if resp.status_code >= 400:
        raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}")
    return resp.json()
