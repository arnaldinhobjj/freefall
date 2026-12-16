"""Latency percentiles and token totals across recorded runs (`freefall stats`).

Reads the JSONL run logs (~/.freefall/runs by default) and reports, per
span, how many commands had it and its p50, p95, p99 and max in ms:

- the action clocks of every command (observation, transport, inference,
  line, dispatch, app response, feedback, total; see clock.ActionTiming),
- the safety gate's risk check (`risk_ms`),
- the planner's time to first token per turn (`ttft_ms`),
- the end of each request (speech end or typed) to its first action sent
  (`first_action`): the one number behind the 200 ms goal,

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
EXTRA = ["risk_check", "ttft", "request_to_action"]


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
            counts[k] = counts.get(k, 0) + v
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
    elif kind == "first_action":
        if isinstance(ev.get("ms"), (int, float)):
            spans["request_to_action"].append(float(ev["ms"]))
    elif kind == "turn_done":
        counts["turns"] += 1
        if isinstance(ev.get("ttft_ms"), (int, float)):
            spans["ttft"].append(float(ev["ttft_ms"]))
        model = ev.get("model") if isinstance(ev.get("model"), str) else "unknown model"
        for k, short in (("input_tokens", "in"), ("output_tokens", "out")):
            if isinstance(ev.get(k), int):
                counts[k] += ev[k]
                counts[f"{short}:{model}"] = counts.get(f"{short}:{model}", 0) + ev[k]


def _events(path: Path) -> Iterable[dict[str, Any]]:
    try:
        yield from iter_run(path)
    except RunRecordError as exc:
        if not exc.unterminated:
            raise  # an interrupted last line still counts; a broken middle does not


def cost(counts: dict[str, int], prices: dict[str, list[float]]) -> tuple[float, list[str]]:
    """Dollar cost of the counted tokens, from `prices` (provider string ->
    [USD per million input tokens, USD per million output tokens]), and the
    models that had tokens but no price."""
    total, unpriced = 0.0, []
    models = sorted({k.split(":", 1)[1] for k in counts if k.startswith(("in:", "out:"))})
    for m in models:
        p = prices.get(m)
        if not p:
            unpriced.append(m)
            continue
        total += counts.get(f"in:{m}", 0) * p[0] / 1e6 + counts.get(f"out:{m}", 0) * p[1] / 1e6
    return total, unpriced


def report(spans: dict[str, list[float]], counts: dict[str, int], prices: dict[str, list[float]] | None = None) -> str:
    head = f"{'span':<18}{'n':>7}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}"
    rows = [head, "-" * len(head)]
    for name in SPANS + EXTRA:
        v = spans[name]
        if not v:
            rows.append(f"{name:<18}{0:>7}{'-':>9}{'-':>9}{'-':>9}{'-':>9}")
            continue
        cells = "".join(f"{percentile(v, p):>9.0f}" for p in (50, 95, 99)) + f"{max(v):>9.0f}"
        rows.append(f"{name:<18}{len(v):>7}{cells}")
    rows.append("")
    rows.append(f"{counts['runs']} run(s), {counts['turns']} planner turn(s), {counts['commands']} command(s); "
                f"tokens in {counts['input_tokens']}, out {counts['output_tokens']}")
    for m in sorted({k.split(":", 1)[1] for k in counts if k.startswith(("in:", "out:"))}):
        rows.append(f"  {m}: in {counts.get(f'in:{m}', 0)}, out {counts.get(f'out:{m}', 0)}")
    if prices is not None:
        total, unpriced = cost(counts, prices)
        per_task = f", ${total / counts['runs']:.4f} per run" if counts["runs"] else ""
        rows.append(f"cost ${total:.4f}{per_task}" + (f" (no price set for: {', '.join(unpriced)})" if unpriced else ""))
    return "\n".join(rows)


def run_files(path: Path, last: int = 0) -> list[Path]:
    """The logs under `path` (a file or a runs directory), newest last;
    `last` > 0 keeps only that many of the newest."""
    if path.is_file():
        return [path]
    files = sorted((p for p in path.glob("*.jsonl") if p.is_file() and not p.is_symlink()),
                   key=lambda p: (p.stat().st_mtime_ns, p.name))
    return files[-last:] if last > 0 else files
