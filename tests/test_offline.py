"""Offline mode: the process reaches only its own computer."""
import asyncio
import socket

import pytest

from freefall import offline
from freefall.config import load_config


@pytest.fixture(autouse=True)
def restore():
    yield
    offline.disable()


def test_offline_config_blocks_remote_hosts_and_keeps_loopback(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("offline = true\n")
    assert load_config(p).offline and offline.enabled()
    with pytest.raises(offline.OfflineError):
        socket.getaddrinfo("api.openai.com", 443)
    with pytest.raises(offline.OfflineError):
        socket.create_connection(("203.0.113.5", 443), timeout=1)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        c = socket.create_connection(server.getsockname(), timeout=1)
        c.close()
        assert socket.getaddrinfo("localhost", 80)
    finally:
        server.close()


def test_offline_refuses_cloud_requests_through_httpx():
    import httpx

    offline.enable()

    async def go():
        async with httpx.AsyncClient() as c:
            await c.get("https://api.openai.com/v1/models")

    with pytest.raises(httpx.ConnectError):  # also through a proxy on localhost: its settings are dropped
        asyncio.run(go())


def test_offline_refuses_providers_that_run_another_program():
    from freefall.providers import get_provider

    offline.enable()
    with pytest.raises(ValueError, match="offline mode"):
        get_provider("chatgpt:")
    assert get_provider("ollama:qwen3-vl:8b").name == "ollama:qwen3-vl:8b"


def test_offline_is_off_by_default(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("")
    assert not load_config(p).offline and not offline.enabled()
