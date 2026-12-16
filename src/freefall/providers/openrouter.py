"""OpenRouter: one key, most models. Any model id OpenRouter lists works,
e.g. openrouter:google/gemini-3.1-flash-lite or openrouter:qwen/qwen2.5-vl-72b-instruct."""
from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

from .base import Frame, Message, ProviderError, ToolSpec
from .openai_compatible import OpenAICompatibleProvider


SORTS = {"latency", "throughput", "price"}
# Data retention (openrouter_privacy): "zdr" routes only to hosts with zero
# data retention, "deny" only to hosts that do not store or train on
# prompts, "" = any host. See docs/PROVIDERS-DATA.md.
PRIVACY = {"zdr", "deny"}
_NO_HOST_HINT = (" (no host for this model meets openrouter_privacy = {!r}: pick another model, or set "
                 "openrouter_privacy = \"deny\" or \"\" in ~/.config/freefall/config.toml)")


class OpenRouterProvider(OpenAICompatibleProvider):
    vendor = "openrouter"
    # "latency": OpenRouter tries the model's hosts fastest first instead of
    # spreading requests by weight; "" keeps its default routing.
    sort = "latency"
    # Same id on every request of a brain session, so OpenRouter keeps a
    # session on the host whose prompt cache is warm (a warm-up request and
    # the task that follows share a prefix but not their first user message).
    session_id: str | None = None
    privacy = "zdr"

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no OpenRouter API key (set OPENROUTER_API_KEY)")
        h = super().headers()
        h["x-title"] = "Freefall"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = super().payload(messages, images, max_tokens)
        # Keep latency low: no reasoning tokens unless the model requires them.
        p["reasoning"] = {"enabled": False}
        p["usage"] = {"include": True}
        prov: dict = {}
        if self.sort in SORTS:
            prov["sort"] = self.sort
        if self.privacy in PRIVACY:
            prov["data_collection"] = "deny"
            if self.privacy == "zdr":
                prov["zdr"] = True
        if prov:
            p["provider"] = prov
        if self.session_id:
            p["session_id"] = self.session_id[:256]
        return p


    async def stream(self, messages: list[Message], *, images: Sequence[Frame] = (),
                     tools: Sequence[ToolSpec] = (), max_tokens: int = 800) -> AsyncIterator[str]:
        try:
            async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield text
        except ProviderError as exc:
            if self.privacy in PRIVACY and ("404" in str(exc) or "No endpoints" in str(exc)):
                raise ProviderError(str(exc) + _NO_HOST_HINT.format(self.privacy)) from exc
            raise


async def list_models(base_url: str = "https://openrouter.ai/api/v1") -> list[dict]:
    """Public model list (no key needed)."""
    from ._http import client

    resp = await client(base_url).get(f"{base_url}/models")
    resp.raise_for_status()
    return resp.json().get("data", [])


def create(model: str, config) -> OpenRouterProvider:
    p = OpenRouterProvider(model, config.api_key("openrouter"), config.base_url("openrouter"))
    p.sort = getattr(config, "openrouter_sort", "latency") or ""
    p.privacy = getattr(config, "openrouter_privacy", "zdr") or ""
    return p
