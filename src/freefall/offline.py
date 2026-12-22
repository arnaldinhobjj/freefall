"""Offline mode: this process may reach only its own computer.

With `offline = true` in the config (or FREEFALL_OFFLINE=1), every socket
connect and DNS lookup to anything but loopback fails, whichever library
makes it (httpx, websockets, the MCP SDK), and proxy settings are dropped
(a proxy on localhost would relay requests out), so no frame, sound or text can
reach a cloud model. Local models (`ollama:`, `lmstudio:`, `vllm:` on
localhost) keep working. Programs Freefall starts are separate processes,
so the providers that run one (`chatgpt:`, which runs the Codex CLI, and
`claude-code:`, which runs Claude Code) are refused instead.
"""
from __future__ import annotations

import ipaddress
import os
import socket
from typing import Any

_orig: dict[str, Any] = {}
REFUSED_VENDORS = {"chatgpt", "codex", "claude-code"}
PROXY_VARS = {"http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"}


class OfflineError(ConnectionRefusedError):
    pass


def _local_host(host: Any) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).strip("[]")
    if host.lower() in ("localhost", "localhost.", ""):
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _local_address(address: Any) -> bool:
    if isinstance(address, (str, bytes)):
        return True  # AF_UNIX path
    if isinstance(address, tuple) and address:
        return _local_host(address[0])
    return False


def enabled() -> bool:
    return bool(_orig)


def enable() -> None:
    """Refuse non-loopback connects and lookups in this process. Idempotent."""
    if _orig:
        return
    # A proxy on localhost would pass the loopback check and relay requests
    # out: drop the proxy settings this process would otherwise follow.
    # With none in the environment, Python falls back to the system proxy of
    # macOS and Windows: NO_PROXY=* turns that off as well.
    _orig["proxies"] = {k: os.environ.pop(k) for k in list(os.environ) if k.lower() in PROXY_VARS | {"no_proxy"}}
    os.environ["no_proxy"] = "*"
    _orig.update(connect=socket.socket.connect, connect_ex=socket.socket.connect_ex,
                 getaddrinfo=socket.getaddrinfo, create_connection=socket.create_connection,
                 sendto=socket.socket.sendto, gethostbyname=socket.gethostbyname,
                 gethostbyname_ex=socket.gethostbyname_ex)

    def connect(self, address):
        if not _local_address(address):
            raise OfflineError(f"offline mode: no connection to {address!r}")
        return _orig["connect"](self, address)

    def connect_ex(self, address):
        if not _local_address(address):
            raise OfflineError(f"offline mode: no connection to {address!r}")
        return _orig["connect_ex"](self, address)

    def getaddrinfo(host, *a, **kw):
        if not _local_host(host):
            raise OfflineError(f"offline mode: no lookup of {host!r}")
        return _orig["getaddrinfo"](host, *a, **kw)

    def sendto(self, data, *args):
        if args and not _local_address(args[-1]):
            raise OfflineError(f"offline mode: nothing sent to {args[-1]!r}")
        return _orig["sendto"](self, data, *args)

    def lookup(name):
        def fn(host):
            if not _local_host(host):
                raise OfflineError(f"offline mode: no lookup of {host!r}")
            return _orig[name](host)
        return fn

    socket.socket.sendto = sendto  # type: ignore[method-assign]
    socket.gethostbyname = lookup("gethostbyname")
    socket.gethostbyname_ex = lookup("gethostbyname_ex")
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = getaddrinfo


def disable() -> None:
    """Undo `enable` (tests only: a user's offline run never turns it off)."""
    if not _orig:
        return
    socket.socket.connect = _orig["connect"]  # type: ignore[method-assign]
    socket.socket.connect_ex = _orig["connect_ex"]  # type: ignore[method-assign]
    socket.getaddrinfo = _orig["getaddrinfo"]
    socket.socket.sendto = _orig["sendto"]  # type: ignore[method-assign]
    socket.gethostbyname = _orig["gethostbyname"]
    socket.gethostbyname_ex = _orig["gethostbyname_ex"]
    os.environ.pop("no_proxy", None)
    os.environ.update(_orig["proxies"])
    _orig.clear()


def check_provider(spec: str) -> None:
    """Refuse a provider that would reach the network from outside this process."""
    vendor = spec.split(":", 1)[0].strip().lower()
    if enabled() and vendor in REFUSED_VENDORS:
        raise ValueError(f"offline mode: {vendor}: runs a separate program that uses the network; "
                         "pick a local model (ollama:, lmstudio:, vllm:)")
