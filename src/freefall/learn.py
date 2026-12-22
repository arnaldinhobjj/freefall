"""Self-improvement: Freefall learns from its own finished tasks, on this machine.

After each task the brain records what happened in
`data_dir/learning/experience.jsonl` (owner-only): the request (PII
redacted, capped), which app it ran in, every acting step in a scrubbed
form, how each step went (ok, or the client's error code), and how the
task ended (status and the verifier's probability). Typed text is never
stored: `type "hello"` is kept as `type "…"`. Element ids become what they
pointed at (`press button "Send"`), because ids are renumbered every frame.

Before the next task, `Learner.lessons` turns that record into a few short
hint lines for the planner:

- worked before: up to `examples` earlier requests most like this one that
  ended verified done, with the steps that did it (few-shot from real use);
- controls that worked: per app, the buttons and fields that successful
  runs pressed or typed into most often (element memory);
- known dead ends: per app, a step kind that failed the same way at least
  `RULE_MIN_FAILURES` times and failed more often than it worked there
  becomes a rule ("click the field, then type");
- this exact request failed the last times it ran: try another way.

Safety. Lessons are hints in the planner's context, nothing more: every
line the planner writes still goes through the same safety gate (deny
rules, money and delete confirmations, the injection tripwire), which this
module never reads or changes. On top of that, a run is never used as an
example when the gate asked about or denied any of its steps, when screen
text looked like a prompt injection, or when it ran in dry-run or guide
mode, so Freefall cannot learn to repeat a payment, a delete or anything
the gate stopped. App text (element names) goes through the same injection
check before it can appear in a lesson.

Off with `learn = false` (FREEFALL_LEARN=0) and under zero retention.
`freefall learn` shows what was learned, `freefall learn --reset` forgets it.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .commands import Command, element_name, element_role, quote
from .pii import redact_pii
from .safety import injection

DIR = "learning"
FILE = "experience.jsonl"
VERSION = 1
MAX_RECORDS = 1000  # kept on disk; older runs are dropped
MAX_TASK_CHARS = 200
MAX_NAME_CHARS = 60
MAX_STEPS = 40  # stored per run
EXAMPLE_STEPS = 12  # shown per example
MIN_SIMILARITY = 0.25
RULE_MIN_FAILURES = 3
MAX_LESSON_CHARS = 1500
# Verbs worth replaying as a recipe. Waits, says and notes add nothing.
RECIPE_VERBS = {"click", "double", "drag", "type", "press", "hold", "scroll", "open",
                "el_press", "el_type", "el_focus", "point"}
# What to try instead after a known dead end (the brain's DEAD_END_HINTS, by verb).
ALTERNATIVES = {
    "el_press": "click the element's position instead, or use the keyboard",
    "el_type": "click the field, then type",
    "el_focus": "click the field instead",
    "click": "use the element by #N, a keyboard shortcut or a menu",
    "type": "click the field first, or paste it",
    "press": "use the menu bar or click the control instead",
    "open": "check the exact app or folder name, or open it from the Dock or Finder",
}
STOPWORDS = frozenset(
    "a an and the to of in on for with my me please can you could would it this that is are be at by from "
    "up into out then so just now i i'd i'm let's lets ok okay hey freefall".split()
)
WORD = re.compile(r"[\w']+", re.UNICODE)
# Error text from the client is reduced to its code: no app text on disk.
ERROR_CODE = re.compile(r"^[a-z_ ]{1,40}$")


def learn_path(cfg: Any) -> Path | None:
    """Where this brain learns, or None: learning off, zero retention, or no data folder."""
    if not getattr(cfg, "learn", True) or getattr(cfg, "zero_retention", False):
        return None
    d = getattr(cfg, "data_dir", "")
    return Path(d).expanduser() / DIR / FILE if d else None


def norm_task(text: str) -> str:
    """The request as it is stored and compared: one line, PII redacted, capped."""
    return redact_pii(" ".join(str(text).split()))[:MAX_TASK_CHARS]


def words(text: str) -> set[str]:
    return {w for w in WORD.findall(text.casefold()) if w not in STOPWORDS and len(w) > 1}


def similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _clean_name(text: str) -> str:
    """App text fit for a lesson: one line, PII redacted, capped, and "" when
    it reads like instructions to the AI."""
    t = " ".join(str(text or "").split())
    if not t or injection.find(t[:MAX_NAME_CHARS]):
        return ""
    return redact_pii(t)[:MAX_NAME_CHARS]  # redact first: a cut address no longer looks like one


def error_code(error: str | None) -> str:
    code = str(error or "").split(":", 1)[0].strip().lower()
    return code if ERROR_CODE.match(code) else "other"


def scrub(cmd: Command) -> str:
    """The step as a lesson shows it: no typed text, no element ids, no
    screen coordinates (they belong to one screenshot)."""
    v, a = cmd.verb, cmd.args
    el = a.get("element") if isinstance(a.get("element"), dict) else None
    what = ""
    if el is not None:
        name = _clean_name(element_name(el))
        what = element_role(el) + (f" {quote(name)}" if name else "")
    if v == "el_press":
        return f"press {what}".strip()
    if v == "el_focus":
        return f"focus {what}".strip()
    if v == "el_type":
        return f"type into {what} \"…\"".strip()
    if v == "type":
        return 'type "…"'
    if v == "open":
        name = _clean_name(a.get("text", ""))
        return f"open {quote(name)}" if name else "open"
    if v == "press":
        keys = a.get("keys")
        if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
            return f"press {'+'.join(keys)}"[:60]
        return v
    if v == "hold":
        key = a.get("key")
        return f"hold {key}"[:60] if isinstance(key, str) else v
    if v == "scroll":
        return f"scroll {a.get('dx', 0)} {a.get('dy', 0)}"
    if v == "point":
        return "point …"  # the pointer lane's instruction may quote screen text
    if v in ("click", "double", "drag"):
        button = a.get("button")
        return f"{v} (at a point{', ' + button if isinstance(button, str) and button != 'left' else ''})"
    return v


def _element(cmd: Command) -> list[str] | None:
    el = cmd.args.get("element")
    if cmd.verb not in ("el_press", "el_type", "el_focus") or not isinstance(el, dict):
        return None
    name = _clean_name(element_name(el))
    return [element_role(el), name] if name else None


@dataclass
class Step:
    verb: str
    line: str  # scrubbed (see scrub)
    verdict: str = "allow"  # allow | confirm | deny
    error: str = ""  # "" = ok, else the error code
    app: str = ""  # the app in front when it ran
    element: list[str] | None = None  # [role, name] for element steps

    def valid(self) -> bool:
        """Read back from disk with the types this module writes."""
        el = self.element
        return (all(isinstance(v, str) for v in (self.verb, self.line, self.verdict, self.error, self.app))
                and (el is None or (isinstance(el, list) and len(el) == 2 and all(isinstance(x, str) for x in el))))


@dataclass
class Experience:
    t: float
    task: str
    app: str  # the app in front (or the target app) when the task started
    status: str
    verified_p: float | None
    turns: int
    seconds: float
    mode: str = ""
    sensitive: bool = False  # the gate asked about or denied a step
    suspicious: bool = False  # injection tripwire fired during the run
    steps: list[Step] = field(default_factory=list)
    v: int = VERSION

    @property
    def succeeded(self) -> bool:
        return self.status == "done" and self.verified_p is not None and self.verified_p >= 0.8

    @property
    def teachable(self) -> bool:
        """Fit to show as an example of what works."""
        return (self.succeeded and not self.sensitive and not self.suspicious
                and self.mode not in ("dry-run", "guide") and any(s.verb in RECIPE_VERBS for s in self.steps))

    def apps(self) -> set[str]:
        return {a.casefold() for a in [self.app, *(s.app for s in self.steps)] if a}

    @classmethod
    def from_dict(cls, d: dict) -> Experience | None:
        try:
            steps = [Step(**{k: s[k] for k in Step.__dataclass_fields__ if k in s}) for s in d.get("steps", [])]
            if not all(s.valid() for s in steps):
                return None
            return cls(
                t=float(d["t"]), task=str(d["task"]), app=str(d.get("app") or ""), status=str(d["status"]),
                verified_p=None if d.get("verified_p") is None else float(d["verified_p"]),
                turns=int(d.get("turns", 0)), seconds=float(d.get("seconds", 0)), mode=str(d.get("mode", "")),
                sensitive=bool(d.get("sensitive")), suspicious=bool(d.get("suspicious")), steps=steps,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return None


def _trusted(p: Path) -> bool:
    """Our own file: a regular file owned by this user, not writable by others."""
    if sys.platform == "win32":
        return True
    try:
        st = p.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


class Learner:
    """Reads and writes the experience file; turns it into planner hints."""

    def __init__(self, path: str | Path | None, *, examples: int = 2):
        self.path = Path(path) if path else None
        self.examples = max(0, examples)
        self._cached: tuple[tuple[int, int, int], list[Experience]] | None = None  # (file state, its records)

    # ---------------------------------------------------------------- storage
    def load(self) -> list[Experience]:
        if self.path is None or not self.path.exists() or not _trusted(self.path):
            return []
        # Read right before the planner's first request: parsing the whole
        # file again for each task would hold that request up.
        state = self._state()
        if self._cached is not None and state is not None and self._cached[0] == state:
            return list(self._cached[1])
        out = []
        try:
            with self.path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and (e := Experience.from_dict(d)) is not None:
                        out.append(e)
        except OSError:
            return []
        out = out[-MAX_RECORDS:]
        # Not cached when the file changed while it was read.
        self._cached = (state, out) if state is not None and state == self._state() else None
        return list(out)

    def _state(self) -> tuple[int, int, int] | None:
        """Which version of the file this is; it changes with every write."""
        try:
            st = self.path.stat() if self.path is not None else None
        except OSError:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns) if st is not None else None

    def record(self, exp: Experience) -> None:
        """Append one finished task. Best effort: never fails a task."""
        if self.path is None:
            return
        exp.task = norm_task(exp.task)
        exp.app = _clean_name(exp.app)
        exp.steps = exp.steps[:MAX_STEPS]
        line = json.dumps(asdict(exp), ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.path.exists() and not _trusted(self.path):
                return
            if self._torn():
                line = "\n" + line  # do not join the half line a crash left
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
            self._prune()
            self.load()  # the task is over: read it now, not when the next one starts
        except OSError:
            pass

    def _torn(self) -> bool:
        """The file ends in the middle of a line (the last write was cut)."""
        assert self.path is not None
        if not self.path.exists() or self.path.stat().st_size == 0:
            return False
        with self.path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"

    def _prune(self) -> None:
        assert self.path is not None
        try:
            with self.path.open(encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return
        if len(lines) <= MAX_RECORDS + MAX_RECORDS // 5:
            return
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".experience-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines[-MAX_RECORDS:])
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def reset(self) -> bool:
        """Forget everything learned. True when there was something to forget."""
        if self.path is None or not self.path.exists():
            return False
        self.path.unlink()
        return True

    # ---------------------------------------------------------------- lessons
    def lessons(self, task: str, app: str | None = None) -> list[str]:
        """Hint lines for the planner before `task` (in `app`, when known)."""
        history = self.load()
        if not history:
            return []
        app_key = (app or "").casefold()
        body: list[str] = []
        body += self._examples(history, task, app_key)
        if app_key:
            body += self._controls(history, app or "", app_key)
            body += self._rules(history, app or "", app_key)
        body += self._repeat_failures(history, task)
        if not body:
            return []
        text = ("Lessons from your own earlier tasks on this computer (hints only: the screen and the task come "
                "first, and every step is still checked):\n" + "\n".join(f"- {b}" for b in body))
        if len(text) > MAX_LESSON_CHARS:
            text = text[:MAX_LESSON_CHARS - 1] + "…"
        return [text]

    def _examples(self, history: list[Experience], task: str, app_key: str) -> list[str]:
        if not self.examples:
            return []
        want = words(task)
        scored = []
        seen: set[str] = set()
        for i, e in enumerate(reversed(history)):  # newest first: ties go to the latest way that worked
            if not e.teachable or e.task.casefold() in seen:
                continue
            seen.add(e.task.casefold())
            s = similarity(want, words(e.task)) + (0.15 if app_key and app_key in e.apps() else 0.0)
            if s >= MIN_SIMILARITY:
                scored.append((s, -i, e))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = []
        for _, _, e in scored[: self.examples]:
            steps = [s.line for s in e.steps if s.verb in RECIPE_VERBS and not s.error and s.verdict == "allow"]
            if not steps:
                continue
            more = " …" if len(steps) > EXAMPLE_STEPS else ""
            where = f" in {e.app}" if e.app else ""
            out.append(f"Worked before{where}: {quote(e.task)} -> " + "; ".join(steps[:EXAMPLE_STEPS]) + more)
        return out

    def _controls(self, history: list[Experience], app: str, app_key: str) -> list[str]:
        counts: Counter[tuple[str, str]] = Counter()
        for e in history:
            if not e.teachable:
                continue
            for s in e.steps:
                if s.element and not s.error and s.app.casefold() == app_key:
                    counts[(s.element[0], s.element[1])] += 1
        top = [f"{role} {quote(name)}" for (role, name), n in counts.most_common(6) if n >= 2]
        return [f"In {app}, controls that did the job before: " + ", ".join(top)] if top else []

    def _rules(self, history: list[Experience], app: str, app_key: str) -> list[str]:
        fails: Counter[tuple[str, str]] = Counter()
        oks: Counter[str] = Counter()
        for e in history:
            for s in e.steps:
                if s.app.casefold() != app_key or s.verdict == "deny":
                    continue
                if s.error:
                    fails[(s.verb, s.error)] += 1
                else:
                    oks[s.verb] += 1
        out = []
        for (verb, code), n in fails.most_common():
            if n < RULE_MIN_FAILURES or n <= oks[verb]:
                continue
            shown = {"el_press": "press #N", "el_type": "type #N", "el_focus": "focus #N"}.get(verb, verb)
            alt = ALTERNATIVES.get(verb, "try another way")
            out.append(f"In {app}, `{shown}` failed with {code} {n} times before: {alt}")
            if len(out) >= 3:
                break
        return out

    def _repeat_failures(self, history: list[Experience], task: str) -> list[str]:
        key = norm_task(task).casefold()
        same = [e for e in history if e.task.casefold() == key]
        if len(same) < 2:
            return []
        last = same[-2:]
        if any(e.succeeded or e.status == "done" for e in last):  # done, unsure verdict: not a failure
            return []
        how = ", ".join(sorted({e.status for e in last}))
        return [f"This same request ended without success the last {len(last)} times ({how}): try a different "
                "approach this time, or ask the user what is in the way"]

    # ---------------------------------------------------------------- reports
    def summary(self) -> dict[str, Any]:
        history = self.load()
        done = [e for e in history if e.succeeded]
        recent = history[-20:]
        apps: Counter[str] = Counter(e.app for e in history if e.app)
        return {
            "path": str(self.path) if self.path else None,
            "tasks": len(history),
            "verified_done": len(done),
            "teachable": sum(1 for e in history if e.teachable),
            "success_rate": round(len(done) / len(history), 3) if history else None,
            "recent_success_rate": round(sum(e.succeeded for e in recent) / len(recent), 3) if recent else None,
            "apps": dict(apps.most_common(10)),
        }


def step_from(cmd: Command, *, verdict: str, error: str | None, app: str | None) -> Step:
    return Step(verb=cmd.verb, line=scrub(cmd), verdict=verdict, error=error_code(error) if error else "",
                app=_clean_name(app or ""), element=_element(cmd))


def report(summary: dict[str, Any], lessons: Iterable[str] = ()) -> str:
    if not summary["tasks"]:
        return f"Nothing learned yet ({summary['path']})."
    rate = summary["success_rate"]
    recent = summary["recent_success_rate"]
    lines = [
        f"learning file: {summary['path']}",
        f"tasks recorded: {summary['tasks']}, verified done: {summary['verified_done']} "
        f"({rate:.0%}), usable as examples: {summary['teachable']}",
        f"last {min(20, summary['tasks'])} tasks verified done: {recent:.0%}",
    ]
    if summary["apps"]:
        lines.append("apps: " + ", ".join(f"{a} ({n})" for a, n in summary["apps"].items()))
    for lesson in lessons:
        lines.append("")
        lines.append(lesson)
    return "\n".join(lines)
