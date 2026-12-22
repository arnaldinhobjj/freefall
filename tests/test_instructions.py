"""Custom instructions kept between sessions (instructions.py), as Skydive has."""
import asyncio
import os
import stat
from unittest.mock import AsyncMock

import pytest

from freefall import instructions as I
from freefall.config import Config
from freefall.server.session import Session


@pytest.mark.parametrize("said, kind, text", [
    ("remember that I prefer Apple Mail over Gmail", "add", "I prefer Apple Mail over Gmail"),
    ("From now on, save exports to the Reports folder on my Desktop.", "add",
     "Save exports to the Reports folder on my Desktop"),
    ("always reply in Portuguese", "add", "Always reply in Portuguese"),
    ("never close my tabs", "add", "Never close my tabs"),
    ("what are your instructions", "show", ""),
    ("show me my rules", "show", ""),
    ("forget your instructions", "clear", ""),
    ("clear all of your custom instructions", "clear", ""),
    ("forget that I prefer Apple Mail", "remove", "I prefer Apple Mail"),
])
def test_requests_about_the_instructions(said, kind, text):
    c = I.parse(said)
    assert c is not None and (c.kind, c.text) == (kind, text)


@pytest.mark.parametrize("said", [
    "open Mail", "never mind", "remember", "send the instructions to Maria", "remember the milk",
    "forget it", "show me the rules of chess in Safari", "always", "delete the file about taxes from Downloads",
])
def test_tasks_are_not_instructions(said):
    assert I.parse(said) is None


def test_apply_adds_once_removes_by_words_and_caps():
    lines, said = I.apply([], I.Change("add", "I prefer Apple Mail over Gmail"))
    assert lines == ["I prefer Apple Mail over Gmail"] and "remember" in said
    assert I.apply(lines, I.Change("add", "i prefer apple mail over gmail"))[1] == "I already have that one."
    lines, _ = I.apply(lines, I.Change("add", "Save exports to the Reports folder"))
    assert "Apple Mail" in I.apply(lines, I.Change("show"))[1]
    kept, said = I.apply(lines, I.Change("remove", "I prefer Apple Mail"))
    assert kept == ["Save exports to the Reports folder"] and said == "Okay, I forgot that."
    assert I.apply(lines, I.Change("remove", "the weather in Lisbon"))[1] == "I have no instruction like that."
    assert I.apply(lines, I.Change("clear"))[0] == []
    full = [f"Rule number {i} applies" for i in range(I.MAX_LINES)]
    assert I.apply(full, I.Change("add", "One more rule here"))[0] == full


def test_saved_privately_and_read_back(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    I.save(cfg, ["I prefer Apple Mail over Gmail", "x" * 500])
    p = tmp_path / I.FILE
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    got = I.load(cfg)
    assert got[0] == "I prefer Apple Mail over Gmail" and len(got[1]) == I.MAX_CHARS
    p.write_text("# comment\n\n- Use dark mode\nPlain line too\n", encoding="utf-8")  # edited by hand
    assert I.load(cfg) == ["Use dark mode", "Plain line too"]
    # Zero retention: nothing is written.
    other = Config(data_dir=str(tmp_path / "z"), zero_retention=True)
    I.save(other, ["a rule here"])
    assert not (tmp_path / "z").exists()


def session(tmp_path):
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", data_dir=str(tmp_path)))
    s.emit = AsyncMock()
    return s


def said(s):
    return [c.kwargs.get("text", "") for c in s.emit.await_args_list if c.args[0] == "say"]


def test_asking_keeps_an_instruction_and_the_planner_gets_it(tmp_path):
    async def run():
        s = session(tmp_path)
        await s.start("Freefall, remember that I prefer Apple Mail over Gmail")
        await s.job
        assert s.instructions == ["I prefer Apple Mail over Gmail"]
        assert said(s)[-1] == "Okay, I'll remember: I prefer Apple Mail over Gmail."
        # A new session (the next launch) still has it, and the planner is told.
        s2 = session(tmp_path)
        assert s2.instructions == ["I prefer Apple Mail over Gmail"]
        b = s2.brain(planning=True)
        hint = [h for h in b.hints if "standing instructions" in h]
        assert hint and "- I prefer Apple Mail over Gmail" in hint[0] and "never override the safety rules" in hint[0]
        # Not for raw commands (no planning), where no request is being planned.
        assert not [h for h in s2.brain().hints if "standing instructions" in h]
        # Edited in the file (Settings, an editor): the next task uses the new text.
        (tmp_path / I.FILE).write_text("- Reply in Portuguese\n", encoding="utf-8")
        assert any("Reply in Portuguese" in h for h in s2.brain(planning=True).hints)
        await s2.start("forget your instructions")
        await s2.job
        assert s2.instructions == [] and I.load(s2.cfg) == []
        assert not [h for h in s2.brain(planning=True).hints if "standing instructions" in h]

    asyncio.run(run())


def test_remembering_keeps_what_settings_saved_meanwhile(tmp_path):
    async def run():
        s = session(tmp_path)
        (tmp_path / I.FILE).write_text("- Rule typed in Settings\n", encoding="utf-8")
        await s.start("remember that I prefer Apple Mail")
        await s.job
        assert I.load(s.cfg) == ["Rule typed in Settings", "I prefer Apple Mail"]

    asyncio.run(run())
