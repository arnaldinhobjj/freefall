"""Local-only JSONL log of timings and events. Nothing ever leaves the machine.

One file per session under the runs directory (~/.freefall/runs by default).
Each line is a JSON object with `t` (session seconds), `type` and fields.
Frames are not stored, only their sizes and timestamps. Typed text is stored,
so the directory and every log are owner-only, and old logs are deleted when
a new one starts (`runs_keep_days`, `runs_keep_files`).
"""
from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .clock import SessionClock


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


def prune_runs(d: Path, keep_days: float, keep_files: int, now: float | None = None, *,
               everything: bool = False) -> list[Path]:
    """Delete run logs older than `keep_days`, then the oldest beyond
    `keep_files` (0 turns either rule off); `everything` deletes them all
    (`freefall purge`). Only `*.jsonl` files directly in `d` are touched.
    Returns what was deleted."""
    now = time.time() if now is None else now
    logs = []
    for entry in d.glob("*.jsonl"):
        try:
            if entry.is_file() and not entry.is_symlink():
                logs.append((entry.stat().st_mtime, entry))
        except OSError:
            continue
    logs.sort(reverse=True)  # newest first
    doomed = [p for i, (mtime, p) in enumerate(logs)
              if everything or (keep_days > 0 and now - mtime > keep_days * 86400) or (keep_files > 0 and i >= keep_files)]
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
                 keep_days: float = 0, keep_files: int = 0):
        self.clock = clock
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
        rec = {"t": round(self.clock.now(), 4), "type": type_, **fields}
        self._fh.write(json.dumps(rec, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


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
