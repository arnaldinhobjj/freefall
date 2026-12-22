"""Stream text commands from the OpenAI Responses SSE endpoint."""

import base64
import json
import os
from dataclasses import asdict

import httpx

from . import _http
from ._http import _drain_later, sse_lines, unsendable
from .base import Frame, Message, ProviderError, StreamTiming


MIN_OUTPUT_TOKENS = 16  # the API answers HTTP 400 to a smaller max_output_tokens


def image_part(frame: Frame):
    data = base64.b64encode(frame.jpeg).decode("ascii")
    return {"type": "input_image", "image_url": "data:image/jpeg;base64," + data}


def inputs(messages, images):
    items = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not items or items[-1]["role"] != "user":
            items.append({"role": "user", "content": ""})
        text = items[-1]["content"]
        parts = [{"type": "input_text", "text": text}] if text else []
        items[-1]["content"] = parts + [image_part(f) for f in images]
    return items


class OpenAIResponses:
    supports_images = True
    supports_audio_in = False

    def __init__(
        self, model="gpt-6-luna", *, api_key=None, base_url="https://api.openai.com/v1"
    ):
        self.model = model
        self.name = f"openai:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def stream(
        self, messages: list[Message], *, images=(), tools=(), max_tokens=800
    ):
        self.timing = StreamTiming()
        body = {
            "model": self.model,
            "input": inputs(messages, images),
            "stream": True,
            "store": False,
            "max_output_tokens": max(MIN_OUTPUT_TOKENS, max_tokens),
        }
        if tools:
            body["tools"] = [{"type": "function", **asdict(t)} for t in tools]
        key = self.api_key or os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise ProviderError("no OpenAI API key (set OPENAI_API_KEY)")
        # Pooled per base URL, like the other adapters: a new client per call
        # paid a TCP and TLS handshake on every planner turn.
        c = _http.client(self.base_url)
        request = c.build_request("POST", f"{self.base_url}/responses", headers={"Authorization": f"Bearer {key}"},
                                  json=body, timeout=60)
        try:
            response = await c.send(request, stream=True)
        except httpx.LocalProtocolError:
            raise unsendable() from None
        lines = sse_lines(response)
        ended = False  # `_drain_later` closes the response
        try:
            self.timing.mark_headers()
            if not response.is_success:
                raise ProviderError(f"OpenAI Responses: HTTP {response.status_code}")
            async for line in lines:
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    self.timing.mark_done()
                    ended = True
                    await _drain_later(response, lines)
                    return
                event = json.loads(data)
                kind = event["type"]
                if kind == "response.output_text.delta":
                    self.timing.mark_token()
                    yield event["delta"]
                elif kind == "response.completed" or (
                    kind == "response.incomplete"
                    and ((event.get("response") or {}).get("incomplete_details") or {}).get("reason")
                    == "max_output_tokens"
                ):
                    self.timing.truncated = kind == "response.incomplete"
                    self.timing.mark_done()
                    usage = event["response"].get("usage") or {}
                    self.timing.input_tokens = usage.get("input_tokens")
                    self.timing.output_tokens = usage.get("output_tokens")
                    ended = True
                    await _drain_later(response, lines)
                    return
                elif kind in (
                    "error",
                    "response.failed",
                    "response.incomplete",
                    "response.refusal.done",
                ):
                    raise ProviderError(f"OpenAI Responses: {kind}")
            raise ProviderError("Responses stream ended prematurely")
        finally:
            if not ended:
                await response.aclose()


def create(model, config):
    return OpenAIResponses(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
