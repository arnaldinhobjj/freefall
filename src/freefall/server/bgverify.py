"""Background mode reliability: did the accessibility action do anything?

In background mode the Mac client presses buttons through the accessibility
API first (`via` = "ax-press" in the command result). Some apps accept the
AXPress action and then ignore it, so the result says ok while nothing
happened. The brain checks: after an ax-press it waits up to `bg_verify_s`
for a changed frame. When none comes, a low-risk press is sent once more with
`events_only`, which makes the client skip the AX action and post a click to
the app's process instead. A press that could send, delete, pay or enter
credentials is never repeated: the model gets feedback and decides.

`BackgroundStats` counts how each app's background actions went (counts and
error codes only, no text) in `data_dir/background-stats.json`, so the
README's list of supported apps can come from real use. `freefall bg-stats`
prints it. Nothing is counted under zero retention.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..commands import Command, describe_command

STATS_FILE = "background-stats.json"
# session.create capability: the client honours `events_only` (skips the AX
# action). Older clients ignore the key, so they never get a retry.
EVENTS_ONLY = "events_only"
# Results worth checking: the client says the AX action ran, but an app can
# accept AXPress and do nothing. Focus changes and typed text are not checked
# (often invisible, and typing twice is never safe).
VERIFY_VIA = frozenset({"ax-press"})
OUTCOMES = ("ok", "retried_ok", "no_change", "error")
# Client error codes (protocol x-client-errors) plus the brain's own; any
# other text becomes "other" so no app text lands in the stats file.
ERROR_CODES = frozenset({
    "stale_target", "no_frame_mapping", "no_target_app", "off_target_window", "off_target_element",
    "element_disabled", "bad_command", "target_changed", "no acknowledgement", "dry_run_only",
})
MAX_APPS = 200


def via_of(reply: Any) -> str:
    obs = reply.get("observed") if isinstance(reply, dict) else None
    v = obs.get("via") if isinstance(obs, dict) else None
    return v if isinstance(v, str) else ""


def opened_behind(reply: Any) -> bool:
    """The Mac client opened an app that was to come forward, and it did not."""
    obs = reply.get("observed") if isinstance(reply, dict) else None
    return isinstance(obs, dict) and obs.get("front") == "no"


def observed_text(reply: Any) -> str:
    """The pressed element's role and names from the result, for the risk check."""
    obs = reply.get("observed") if isinstance(reply, dict) else None
    if not isinstance(obs, dict):
        return ""
    # The Mac client sends the AX identifier as "id".
    keys = ("role", "title", "label", "description", "help", "id", "identifier", "value")
    return " ".join(str(obs[k]) for k in keys if isinstance(obs.get(k), str) and obs[k])


def retry_allowed(verdict: Any, gate: Any, cmd: Command, reply: Any) -> bool:
    """Only a plain allow (no confirmation asked or skipped) whose line,
    element and pressed control say nothing about sending, deleting, paying
    or credentials."""
    if verdict is None or getattr(verdict, "action", None) != "allow" or getattr(verdict, "reason", ""):
        return False
    if gate is None:
        return False
    text = f"{describe_command(cmd)} {observed_text(reply)}".strip()
    return not gate.flagged(cmd, text)


def error_code(error: Any) -> str:
    text = str(error or "").strip()
    code = text.split(":", 1)[0].strip()
    return code if code in ERROR_CODES else "other"


def _trusted(p: Path) -> bool:
    if sys.platform == "win32":
        return True
    try:
        st = p.lstat()
    except OSError:
        return False
    import stat

    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


class BackgroundStats:
    """Per-app counts of background actions: {app: {total, ok, retried_ok,
    no_change, error, via: {...}, errors: {...}, last}}."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self.data: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        """The counts on disk now (another session may have written, or
        `bg-stats --reset` deleted them)."""
        self.data = {}
        if self.path is not None and self.path.exists() and _trusted(self.path):
            try:
                raw = json.loads(self.path.read_text())
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                self.data = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}

    def record(self, app: str | None, outcome: str, via: str = "", error: str | None = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        if not app or not app.strip():
            return  # unknown app: not counted under a guess
        if self.path is not None:
            self.load()  # read, update and write the current file, not a stale snapshot
        name = app.strip()[:80]
        if name not in self.data and len(self.data) >= MAX_APPS:
            return
        row = self.data.setdefault(name, {})
        row["total"] = int(row.get("total", 0)) + 1
        row[outcome] = int(row.get(outcome, 0)) + 1
        if via:
            vias = row.setdefault("via", {})
            vias[via[:20]] = int(vias.get(via[:20], 0)) + 1
        if outcome == "error":
            errs = row.setdefault("errors", {})
            code = error_code(error)
            errs[code] = int(errs.get(code, 0)) + 1
        row["last"] = time.strftime("%Y-%m-%d")
        self.save()

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".bgstats-")
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError:
            pass  # stats are best effort; never fail an action over them


def success_rate(row: dict) -> float | None:
    total = int(row.get("total", 0))
    if not total:
        return None
    return (int(row.get("ok", 0)) + int(row.get("retried_ok", 0))) / total


def table(data: dict[str, dict], min_actions: int = 1) -> str:
    """Plain text table, best success rate first."""
    rows = [(app, row) for app, row in data.items() if int(row.get("total", 0)) >= min_actions]
    if not rows:
        return "No background actions recorded yet."
    rows.sort(key=lambda r: (-(success_rate(r[1]) or 0), -int(r[1].get("total", 0)), r[0].lower()))
    out = [f"{'app':<28} {'actions':>7} {'success':>8} {'retried':>7} {'no change':>9} {'errors':>6}  top error"]
    for app, row in rows:
        errs = row.get("errors") or {}
        top = max(errs, key=lambda k: errs[k]) if errs else ""
        rate = success_rate(row)
        out.append(
            f"{app[:28]:<28} {int(row.get('total', 0)):>7} {f'{rate:.0%}' if rate is not None else '-':>8} "
            f"{int(row.get('retried_ok', 0)):>7} {int(row.get('no_change', 0)):>9} {int(row.get('error', 0)):>6}  {top}"
        )
    return "\n".join(out)


def stats_path(cfg: Any) -> Path | None:
    """Where this session counts, or None: stats off, zero retention, or no data folder."""
    if not getattr(cfg, "bg_stats", True) or getattr(cfg, "zero_retention", False):
        return None
    d = getattr(cfg, "data_dir", "")
    return Path(d) / STATS_FILE if d else None
