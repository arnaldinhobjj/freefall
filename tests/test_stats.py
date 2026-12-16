"""`freefall stats`: latency percentiles and token totals from run logs."""
import asyncio

from freefall import cli
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.stats import collect, percentile, report, run_files
from freefall.telemetry import Telemetry

from test_brain import make


def test_percentile_is_nearest_rank():
    v = [float(x) for x in range(1, 101)]
    assert (percentile(v, 50), percentile(v, 95), percentile(v, 99)) == (50, 95, 99)
    assert percentile([7.0], 99) == 7


def record_runs(d, n=2):
    for _ in range(n):
        brain, _, _, _ = make('click 10 10\ntype "hi"\ndone "ok"\n')
        brain.telemetry = Telemetry(d, SessionClock())
        asyncio.run(brain.run("test"))
        brain.telemetry.close()


def test_stats_over_recorded_runs(tmp_path):
    d = tmp_path / "runs"
    record_runs(d)
    (d / "broken.jsonl").write_text('{"type": "timing"}\nnot json\n{"type": "x"}\n')
    spans, counts, notes = collect(run_files(d))
    assert counts["runs"] == 2 and counts["commands"] == 6 and counts["turns"] == 2
    assert len(spans["dispatch"]) == 6 and all(v >= 0 for v in spans["dispatch"])
    assert notes and "broken.jsonl" in notes[0]
    text = report(spans, counts)
    assert "dispatch" in text and "p95" in text and "2 run(s)" in text
    assert len(run_files(d, last=1)) == 1


def test_stats_cli(tmp_path, monkeypatch, capsys):
    d = tmp_path / "runs"
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(d)))
    assert cli.main(["stats"]) == 1  # nothing yet
    record_runs(d, 1)
    assert cli.main(["stats", "--last", "5"]) == 0
    out = capsys.readouterr().out
    assert "1 run(s)" in out and "total" in out


def test_stats_skips_a_file_with_bad_timing_fields(tmp_path):
    # Valid JSON, right event type, wrong field types: skip that file only.
    d = tmp_path / "runs"
    record_runs(d, 1)
    (d / "odd.jsonl").write_text('{"t": 0, "type": "timing", "frame_t": "soon", "dispatched_t": 1.0}\n'
                                 '{"t": 0, "type": "turn_done", "input_tokens": 5}\n')
    spans, counts, notes = collect(run_files(d))
    assert counts["runs"] == 1 and counts["input_tokens"] != 5
    assert any("odd.jsonl" in n for n in notes)
