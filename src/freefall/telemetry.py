"""Local-only JSONL log of timings and events. Nothing ever leaves the machine.

One file per session under the runs directory (~/.freefall/runs by default).
Each line is a JSON object with `t` (session seconds), `type` and fields.
Frames are not stored, only their sizes and timestamps. Every event is
scrubbed before it is written (`scrub`): the text of `type` lines becomes
`[typed N chars]` and API keys and tokens become `[redacted]`. With
zero retention (`zero_retention = true` in the config) every free-text value
is dropped as well, so prompts, transcripts, spoken replies and error text
never reach the disk; only timings, counts and fixed labels stay. The
directory and every log are owner-only, and old logs are deleted when a new
one starts (`runs_keep_days`, `runs_keep_files`).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .clock import SessionClock
from .redact import redact

# Typing lines anywhere in a logged string (raw lines, confirmed-command
# lists, feedback), in every form the parser accepts (commands.py): `type`
# or `write` (also `type: "..."` and `type("...")`), an optional `#N`, then double-quoted, single-quoted or bare
# text up to the end of the line.
_TYPED = re.compile(
    r"""((?:^[\W\d]*(?:type|write)\s*[:(]|\b(?:type|write)\s*[:(](?=\s*["'\#])|\b(?:type|write)\s)
         \s*+(?:\#\d+[\s:]++)?+)
        (?!"\[typed\ \d+\ chars\]")          # already scrubbed
        (?:"((?:[^"\\\n]|\\.)*)(?:"|$)      # "text"
          |'((?:[^'\\\n]|\\.)*)(?:'|$)      # 'text'
          |([^\n]+))                           # bare text to the end of the line
    """,
    re.I | re.X | re.M,
)
# Zero retention keeps a string only under these keys: fixed labels and ids,
# never text from the user, the model, the screen or a provider error.
SAFE_KEYS = frozenset({
    "type", "status", "mode", "verb", "verdict", "backend", "risk_backend", "provider", "decider", "model",
    "version", "session", "session_id", "task_id", "instant", "kind", "lane", "phase", "space", "source",
    "coordinate_space", "action", "result", "state", "stt", "live",
})
_OMITTED = "[omitted]"
log = logging.getLogger("freefall.telemetry")


def _typed(m: re.Match) -> str:
    text = next(g for g in (m.group(2), m.group(3), m.group(4), "") if g is not None)
    return f'{m.group(1)}"[typed {len(text)} chars]"'


def scrub(value: Any, *, zero_retention: bool = False, key: str = "") -> Any:
    """`value` safe to write to a run log. Typed text and keys are always
    scrubbed; with `zero_retention` every free-text string is dropped."""
    if isinstance(value, dict):
        if key == "probabilities":
            # A choice's options are the keys: often on-screen names ("button Pay Bob").
            return {(f"option {i}" if zero_retention else scrub(str(k))): scrub(v, zero_retention=zero_retention)
                    for i, (k, v) in enumerate(value.items(), 1)}
        return {k: scrub(v, zero_retention=zero_retention, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, zero_retention=zero_retention, key=key) for v in value]
    if isinstance(value, str):
        if zero_retention and key not in SAFE_KEYS:
            return _OMITTED if value else value
        return redact(_TYPED.sub(_typed, value))
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return scrub(str(value), zero_retention=zero_retention, key=key)


def private_dirs(d: Path) -> None:
    """Create `d` and any missing parent owner-only (mkdir's mode covers only the leaf)."""
    missing = []
    p = d
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for p in reversed(missing):
        p.mkdir(mode=0o700, exist_ok=True)


def is_run_log(p: Path) -> bool:
    """True when `p` looks like a log Freefall wrote: empty (a run that
    ended before its first event) or a first line that is a JSON object with
    "t" and "type". Pruning and `freefall purge` delete only these, so a
    runs_dir pointed at other data (say by a checkout's freefall.toml)
    loses nothing else."""
    try:
        with p.open("rb") as fh:
            first = fh.readline(65536)
    except OSError:
        return False
    if not first.strip():
        return True
    try:
        rec = json.loads(first)
    except ValueError:
        return False
    return isinstance(rec, dict) and "t" in rec and "type" in rec


def run_logs(d: Path) -> list[Path]:
    """Run logs directly in `d` (regular files, no symlinks), newest first."""
    logs = []
    for entry in d.glob("*.jsonl"):
        try:
            if entry.is_file() and not entry.is_symlink() and is_run_log(entry):
                logs.append((entry.stat().st_mtime, entry))
        except OSError:
            continue
    logs.sort(reverse=True)
    return [p for _, p in logs]


def prune_runs(d: Path, keep_days: float, keep_files: int, now: float | None = None, *,
               everything: bool = False) -> list[Path]:
    """Delete run logs older than `keep_days`, then the oldest beyond
    `keep_files` (0 turns either rule off); `everything` deletes them all
    (`freefall purge`). Only run logs (`is_run_log`) directly in `d` are
    touched. Returns what was deleted."""
    now = time.time() if now is None else now
    doomed = []
    for i, p in enumerate(run_logs(d)):  # newest first
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if everything or (keep_days > 0 and now - mtime > keep_days * 86400) or (keep_files > 0 and i >= keep_files):
            doomed.append(p)
    deleted = []
    for p in doomed:
        try:
            p.unlink()
            deleted.append(p)
        except OSError:
            pass  # in use or already gone: the next run tries again
    return deleted


class Telemetry:
    def __init__(self, runs_dir: str | Path, clock: SessionClock, session_id: str | None = None, enabled: bool = True,
                 keep_days: float = 0, keep_files: int = 0, zero_retention: bool = False):
        self.clock = clock
        self.zero_retention = zero_retention
        self.session_id = session_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.enabled = enabled
        self.path: Path | None = None
        self._fh = None
        if enabled:
            d = Path(runs_dir).expanduser()
            # Typed text lands here: a new runs dir (and new parents) and every
            # log are owner-only. An existing dir keeps the mode its owner gave it.
            private_dirs(d)
            prune_runs(d, keep_days, keep_files)
            self.path = d / f"{self.session_id}.jsonl"
            fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            self._fh = os.fdopen(fd, "a", encoding="utf-8")

    def event(self, type_: str, **fields: Any) -> None:
        if not self._fh:
            return
        rec = {"t": round(self.clock.now(), 4), "type": type_,
               **scrub(fields, zero_retention=self.zero_retention)}
        try:
            self._fh.write(json.dumps(rec, default=str) + "\n")
            self._fh.flush()
        except OSError as exc:
            # Disk full, volume gone: the log stops, the user's task goes on.
            log.warning("run log stopped: %s", exc.strerror or type(exc).__name__)
            self.close()

    def close(self) -> None:
        fh, self._fh = self._fh, None
        if fh:
            try:
                fh.close()
            except OSError:
                pass  # what could not be written above cannot be written now either


class RunRecordError(ValueError):
    def __init__(self, line: int, message: str, *, unterminated: bool = False) -> None:
        super().__init__(f"line {line}: {message}")
        self.unterminated = unterminated


def iter_run(path: str | Path) -> Iterator[dict[str, Any]]:
    """Read events in order, identifying a possibly interrupted final write."""
    with Path(path).open("rb") as fh:
        for lineno, row in enumerate(fh, 1):
            if not row.strip():
                continue
            unterminated = not row.endswith(b"\n")
            # Decode each record separately so a partial UTF-8 sequence at EOF
            # does not prevent earlier records from being read.
            try:
                line = row.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RunRecordError(
                    lineno, "invalid UTF-8",
                    unterminated=unterminated and exc.reason == "unexpected end of data",
                ) from None
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                raise RunRecordError(lineno, "invalid JSON record", unterminated=unterminated) from None
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise RunRecordError(lineno, "expected an event object with a string type")
            yield record


def read_run(path: str | Path) -> list[dict[str, Any]]:
    return list(iter_run(path))
