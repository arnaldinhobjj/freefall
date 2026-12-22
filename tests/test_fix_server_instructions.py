"""Custom instructions asked for in a session: kept as long as promised."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall import instructions
from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame

from test_live import jpeg


def session(tmp_path, **cfg):
    (tmp_path / instructions.FILE).write_text("- Prefer Apple Mail over Gmail\n", encoding="utf-8")
    s = Session(Config(provider="fake:scripted", decider="local", data_dir=str(tmp_path), **cfg))
    s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
    s.emit = AsyncMock()
    return s


def told(s):
    """What the next task's planner reads about the user's instructions."""
    return "\n".join(s.brain(planning=True).hints)


async def ask(s, text):
    await s.start(text, ask=True)
    await s.job


@pytest.mark.parametrize("why", ["zero retention", "disk full"])
def test_a_change_that_cannot_be_saved_still_lasts_this_session(tmp_path, monkeypatch, why):
    async def run():
        s = session(tmp_path, zero_retention=why == "zero retention")
        if why == "disk full":
            monkeypatch.setattr(instructions, "save", lambda *a: (_ for _ in ()).throw(OSError("full")))
        await ask(s, "remember that I like short replies")
        assert "short replies" in told(s) and "Apple Mail" in told(s)
        await ask(s, "forget your instructions")
        assert "Apple Mail" not in told(s) and "short replies" not in told(s)
        assert "Apple Mail" in (tmp_path / instructions.FILE).read_text(encoding="utf-8")  # nothing was written

    asyncio.run(run())


def test_adding_one_by_voice_keeps_what_settings_added_meanwhile(tmp_path):
    async def run():
        s = session(tmp_path)
        (tmp_path / instructions.FILE).write_text("- Save exports to Reports\n", encoding="utf-8")
        await ask(s, "remember that I like short replies")
        saved = (tmp_path / instructions.FILE).read_text(encoding="utf-8")
        assert "Save exports to Reports" in saved and "short replies" in saved
        assert "Save exports to Reports" in told(s)

    asyncio.run(run())
