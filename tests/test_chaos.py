"""Chaos tests: the provider fails mid-reply (429, 503, a dropped
connection), writes garbage, or the screen stops sending frames. The run
must end cleanly: no command after the failure, held input released, the
error reported without keys."""
import asyncio

import pytest

from freefall.providers.base import ProviderError
from freefall.providers.fake import FakeProvider

from test_brain import make


class FailingProvider(FakeProvider):
    """Streams `script`, then raises `exc` (a 429, a 503, a reset)."""

    def __init__(self, script, exc):
        super().__init__(script=script, chunk=4)
        self.exc = exc

    async def stream(self, messages, **kw):
        async for chunk in super().stream(messages, **kw):
            yield chunk
        raise self.exc


ERRORS = [
    ProviderError("HTTP 429: rate limited, retry after 20 s"),
    ProviderError("HTTP 503: Service Unavailable"),
    ConnectionResetError("connection reset by peer"),
    TimeoutError("read timed out"),
]


@pytest.mark.parametrize("exc", ERRORS, ids=lambda e: type(e).__name__ + ":" + str(e)[:8])
def test_provider_failure_mid_reply_ends_the_run_cleanly(exc):
    brain, _, backend, _ = make("x")
    brain.provider = FailingProvider("hold shift\nclick 10 10\n", exc)
    result = asyncio.run(brain.run("test"))
    assert result.status == "error" and type(exc).__name__ in result.error
    downs = [e for e in backend.posted if e.kind == "mouse_down"]
    assert len(downs) <= 1  # nothing after the failure
    assert brain.executor.held.keys == []  # shift released


def test_error_text_never_carries_a_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fake-value-for-chaos-test-9")
    brain, _, _, _ = make("x")
    printed = []
    brain.print = printed.append
    brain.provider = FailingProvider("", ProviderError("401 bad key fake-value-for-chaos-test-9"))
    result = asyncio.run(brain.run("test"))
    assert result.status == "error"
    assert all("fake-value-for-chaos-test-9" not in line for line in printed), printed


@pytest.mark.parametrize("garbage", [
    "\x00\x01\x02 click\n", "{\"tool\": \"click\", \"x\": 5}\n", "click NaN NaN\n", "type \"" + chr(0xDCFF) + "\"\n",
    "press " + "a+" * 200 + "b\n", "```json\n{}\n```\n", "\n" * 500, "click 1 1 1 1 1 1 1\n",
])
def test_malformed_model_output_is_rejected_not_run(garbage):
    brain, _, backend, _ = make(garbage + 'done "ok"\n', max_turns=1)
    result = asyncio.run(brain.run("test"))
    assert result.status in ("done", "unverified", "max_turns")
    assert not [e for e in backend.posted if e.kind in ("mouse_down", "unicode", "key_down")]


def test_no_frames_is_an_error_not_a_hang(monkeypatch):
    brain, _, _, _ = make('click 1 1\ndone "ok"\n')
    ring = brain.ring = type(brain.ring)()  # an empty ring: capture never started
    waits = []

    async def wait_first(timeout=5.0):
        waits.append(timeout)
        return await type(ring).wait_first(ring, timeout=0.05)

    monkeypatch.setattr(ring, "wait_first", wait_first)
    result = asyncio.run(asyncio.wait_for(brain.run("test"), 10))
    assert waits and max(waits) <= 5  # it gives capture a few seconds, not forever
    assert result.status == "error" and "no frames" in result.error


def test_combos_with_repeated_or_too_many_keys_are_rejected():
    from freefall.act.keys import parse_combo

    assert parse_combo("cmd+shift+option+control+fn+k") is not None
    assert parse_combo("cmd+cmd") is None
    assert parse_combo("cmd+shift+option+control+fn+k+j") is None
