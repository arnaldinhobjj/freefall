"""`"error": null` in a stream chunk means there is no error."""
import asyncio
import json

import pytest

from freefall.providers import _http
from freefall.providers.base import Message
from freefall.providers.openai_compatible import OpenAICompatibleProvider


@pytest.mark.parametrize("vendor", ["chat", "gemini", "gemini-cu", "gemini-live"])
def test_a_null_error_field_is_not_an_error(monkeypatch, vendor):
    import httpx

    from freefall.providers.gemini import GeminiProvider
    from freefall.providers.gemini_computer_use import GeminiComputerUseProvider

    gem = {"error": None, "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}
    if vendor == "gemini-live":
        from unittest.mock import AsyncMock, patch

        from freefall.providers.gemini_live import GeminiLiveProvider

        ws = AsyncMock()
        ws.recv.side_effect = [json.dumps(m) for m in (
            {"setupComplete": {}, "error": None},
            {"error": None, "serverContent": {"outputTranscription": {"text": "ok"}, "turnComplete": True}})]
        p = GeminiLiveProvider(api_key="k")
        event = {}
    else:
        p, event = {
            "chat": (OpenAICompatibleProvider("m", "k", "https://x.invalid"),
                     {"error": None, "choices": [{"delta": {"content": "ok"}}]}),
            "gemini": (GeminiProvider("m", "k", "https://x.invalid"), gem),
            "gemini-cu": (GeminiComputerUseProvider("m", "k", "https://x.invalid"), gem),
        }[vendor]
    http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")))
    monkeypatch.setattr(_http, "client", lambda base_url="": http)

    async def go():
        if vendor == "gemini-live":
            with patch("freefall.providers.gemini_live.connect") as connect:
                connect.return_value.__aenter__.return_value = ws
                return [x async for x in p.stream([Message("user", "hi")])]
        return [x async for x in p.stream([Message("user", "hi")])]

    assert "ok" in "".join(asyncio.run(go()))


def test_live_gemini_ignores_a_null_error_field():
    from freefall.live.gemini import GeminiLiveBackend
    from freefall.providers.base import ProviderError

    b = GeminiLiveBackend(api_key="k")

    class Stub:
        msgs = [{"error": None, "serverContent": {"turnComplete": True}}]

        async def recv_message(self):
            if not self.msgs:
                raise ProviderError("closed")
            return self.msgs.pop(0)

    b.session = Stub()

    async def go():
        return [e.kind async for e in b.events()]

    assert asyncio.run(go()) == ["turn_complete", "error", "closed"]
