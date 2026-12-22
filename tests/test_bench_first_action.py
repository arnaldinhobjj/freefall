"""The simulated request-to-first-action bench (bench_first_action.py), with
tiny delays, and what it is there to catch."""
import asyncio

import pytest

from freefall import bench_first_action as bench

FAST = bench.Sim(ttft_ms=20, tokens_per_s=2000, judge_ms=10, decide_ms=10, stt_ms=10, handshake_ms=5, ax_ms=5,
                 frame_s=0.2, learned=3, speech_s=0.6)


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "simulated")


@pytest.mark.parametrize("name", ["typed-idle", "talk", "live-judged"])
def test_every_stage_is_measured_in_order(name):
    r = asyncio.run(bench.one(name, FAST, "openrouter"))
    stages = [r[k] for k in bench.STAGES if k in r]
    assert stages == sorted(stages) and r["sent"] >= FAST.ttft_ms
    assert ("judged" in r) == (name == "live-judged")


def test_the_table_says_the_numbers_are_simulated():
    rows = asyncio.run(bench.bench(FAST, 1, "openai", ["typed-idle"]))
    out = bench.table(rows, "openai")
    assert out.startswith("SIMULATED") and "typed-idle" in out
