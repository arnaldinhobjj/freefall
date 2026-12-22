"""A key pasted with a line break or a space: it works, and is never shown."""
import asyncio
import json
import socket

import pytest
from test_brain import make

from freefall.config import Config
from freefall.providers import get_provider
from freefall.providers.base import Message
from freefall.redact import redact
from freefall.telemetry import Telemetry

SECRET = "zq7" + "Nw4kPd82LmXv"  # no known key shape, so only its value can be matched
VENDORS = {"anthropic:m": "ANTHROPIC", "openrouter:a/b": "OPENROUTER", "openai:m": "OPENAI", "gemini:m": "GEMINI"}


@pytest.mark.parametrize("extra", ["\n", " ", "\r\n", "\t"])
def test_a_key_is_read_without_the_white_space_around_it(monkeypatch, extra):
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET + extra)
    assert Config().api_key("anthropic") == SECRET
    monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", extra)
    assert Config().api_key("anthropic") is None and Config().api_key_source("anthropic") is None


def test_redact_knows_a_key_with_white_space_in_every_form(monkeypatch):
    raw = f"{SECRET}\nsecond-half\n"
    monkeypatch.setenv("ANTHROPIC_API_KEY", raw)
    for text in (raw, raw.strip(), repr(raw.encode()), json.dumps(raw)):
        assert "second-half" not in redact(f"bad value {text}!") and SECRET not in redact(f"bad value {text}!")


@pytest.mark.parametrize("spec", VENDORS)
def test_a_key_that_cannot_be_sent_shows_up_nowhere(monkeypatch, tmp_path, spec):
    """A line break inside the key: h11 refuses it and quotes the header."""
    name = VENDORS[spec]
    monkeypatch.setenv(f"{name}_API_KEY", f"{SECRET}\nsecond-half")
    with socket.create_server(("127.0.0.1", 0)) as srv:
        monkeypatch.setenv(f"FREEFALL_{name}_BASE_URL", f"http://127.0.0.1:{srv.getsockname()[1]}/v1")
        provider = get_provider(spec, Config())

        async def go():
            async for _ in provider.stream([Message("user", "hi")]):
                pass

        with pytest.raises(Exception, match="key") as raised:
            asyncio.run(go())
        brain, *_ = make("")
        brain.provider, printed = provider, []
        brain.print = printed.append
        brain.telemetry = Telemetry(tmp_path, brain.clock)
        result = asyncio.run(brain.run("test"))
        brain.telemetry.close()
    log = brain.telemetry.path.read_text(encoding="utf-8")
    assert result.status == "error" and "provider_error" in log
    for text in (str(raised.value), str(result.error), "\n".join(map(str, printed)), log):
        assert SECRET not in text and "second-half" not in text


def test_the_loop_scrubs_any_error_it_shows(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)

    class Broken:
        name = "broken"

        async def stream(self, *a, **k):
            raise RuntimeError(f"refused: {SECRET}")
            yield ""

    brain, *_ = make("")
    brain.provider, printed = Broken(), []
    brain.print = printed.append
    result = asyncio.run(brain.run("test"))
    assert "refused" in result.error and SECRET not in result.error + "\n".join(map(str, printed))
