"""Latency percentiles and token totals across recorded runs (`freefall stats`).

Reads the JSONL run logs (~/.freefall/runs by default) and reports, per
span, how many commands had it and its p50, p95, p99 and max in ms:

- the action clocks of every command (observation, transport, inference,
  line, dispatch, app response, feedback, total; see clock.ActionTiming),
- the safety gate's risk check (`risk_ms`),
- the planner's time to first token per turn (`ttft_ms`),

plus input and output tokens summed over all turns. Logs that cannot be
read are skipped with a note, so one broken file never hides the rest.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .clock import ActionTiming
from .telemetry import RunRecordError, iter_run

SPANS = ["observation", "transport", "inference", "line", "dispatch", "app_response", "feedback", "total"]
EXTRA = ["risk_check", "ttft"]


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile of `values` (not empty)."""
    s = sorted(values)
    k = max(0, math.ceil(p / 100 * len(s)) - 1)
    return s[k]


def collect(paths: Iterable[Path]) -> tuple[dict[str, list[float]], dict[str, int], list[str]]:
    """(span -> values in ms, counters, notes about skipped files)."""
    spans: dict[str, list[float]] = {k: [] for k in SPANS + EXTRA}
    counts = {"runs": 0, "commands": 0, "turns": 0, "input_tokens": 0, "output_tokens": 0}
    notes = []
    fields = ActionTiming.__dataclass_fields__
    for path in paths:
        try:
            events = list(_events(path))
        except (OSError, RunRecordError) as exc:
            notes.append(f"skipped {path.name}: {exc}")
            continue
        # Tally each file on its own, so a record with odd field types
        # skips that file (with a note) instead of the whole report.
        f_spans: dict[str, list[float]] = {k: [] for k in spans}
        f_counts = dict.fromkeys(counts, 0)
        try:
            for ev in events:
                _tally(ev, fields, f_spans, f_counts)
        except (TypeError, ValueError, ArithmeticError, AttributeError) as exc:
            notes.append(f"skipped {path.name}: bad record ({type(exc).__name__}: {exc})")
            continue
        counts["runs"] += 1
        for k, v in f_counts.items():
            counts[k] += v
        for k, vals in f_spans.items():
            spans[k].extend(vals)
    return spans, counts, notes


def _tally(ev: dict[str, Any], fields: Any, spans: dict[str, list[float]], counts: dict[str, int]) -> None:
    kind = ev.get("type")
    if kind == "timing":
        counts["commands"] += 1
        kw: dict[str, Any] = {k: ev[k] for k in fields if k in ev and k not in ("turn", "index", "command")}
        t = ActionTiming(int(ev.get("turn") or 0), int(ev.get("index") or 0), str(ev.get("command") or ""), **kw)
        for name, v in t.clocks().items():
            if v is not None and name in spans:
                spans[name].append(float(v))
        risk = (ev.get("extra") or {}).get("risk_ms")
        if isinstance(risk, (int, float)):
            spans["risk_check"].append(float(risk))
    elif kind == "turn_done":
        counts["turns"] += 1
        if isinstance(ev.get("ttft_ms"), (int, float)):
            spans["ttft"].append(float(ev["ttft_ms"]))
        for k in ("input_tokens", "output_tokens"):
            if isinstance(ev.get(k), int):
                counts[k] += ev[k]


def _events(path: Path) -> Iterable[dict[str, Any]]:
    try:
        yield from iter_run(path)
    except RunRecordError as exc:
        if not exc.unterminated:
            raise  # an interrupted last line still counts; a broken middle does not


def report(spans: dict[str, list[float]], counts: dict[str, int]) -> str:
    head = f"{'span':<14}{'n':>7}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}"
    rows = [head, "-" * len(head)]
    for name in SPANS + EXTRA:
        v = spans[name]
        if not v:
            rows.append(f"{name:<14}{0:>7}{'-':>9}{'-':>9}{'-':>9}{'-':>9}")
            continue
        cells = "".join(f"{percentile(v, p):>9.0f}" for p in (50, 95, 99)) + f"{max(v):>9.0f}"
        rows.append(f"{name:<14}{len(v):>7}{cells}")
    rows.append("")
    rows.append(f"{counts['runs']} run(s), {counts['turns']} planner turn(s), {counts['commands']} command(s); "
                f"tokens in {counts['input_tokens']}, out {counts['output_tokens']}")
    return "\n".join(rows)


def run_files(path: Path, last: int = 0) -> list[Path]:
    """The logs under `path` (a file or a runs directory), newest last;
    `last` > 0 keeps only that many of the newest."""
    if path.is_file():
        return [path]
    files = sorted((p for p in path.glob("*.jsonl") if p.is_file() and not p.is_symlink()),
                   key=lambda p: (p.stat().st_mtime_ns, p.name))
    return files[-last:] if last > 0 else files
