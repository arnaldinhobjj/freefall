"""Second safety tier: check each action against the whole plan so far.

The gate (gate.py) judges one command at a time. Some harm only shows in a
sequence, so this tier keeps the commands of one task that already passed
the gate and checks the next one against all of them, in command order:

1. Split shell text. `type "rm -r"` then `type "f ~"` types `rm -rf ~`,
   though neither line matches a deny rule. Text typed since the last
   Return (or a click or focus change elsewhere) is joined and the deny
   rules run on the whole line.
2. A terminal opened by the plan. After `open "Terminal"` the client may
   still report the previous app in front for a moment, so the gate's
   terminal rule would not fire. Typing and Return after the plan opened a
   terminal ask first, as they do when the client reports it.
3. Select all, then erase. `press cmd+a` (ctrl+a on Windows) followed by
   delete, backspace or typed text replaces everything selected, which in a
   file list or a document can wipe the lot. It asks first.
`check_plan` runs the same rules over a whole list of commands before any
of them runs, for callers that have the full plan up front (dry runs,
`freefall check`), and returns the first verdict that is not allow.

Deny verdicts here are hard denies, like the gate's. Confirm verdicts
follow the user's confirmations setting, like the gate's. Full access lifts
none of these rules; rule 1 still allows the own-delete case the gate
allows (`own_delete`).
"""
from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ..act.keys import MODIFIERS
from ..commands import Command

SELECT_ALL = ({"cmd", "a"}, {"control", "a"})
ERASE_KEYS = {"delete", "backspace", "forwarddelete"}
BREAK_KEYS = {"return", "enter", "escape", "tab"}
# Commands that move focus away from the line being typed.
FOCUS_VERBS = {"click", "double", "drag", "el_press", "el_focus", "open"}


def pressed_keys(cmd: Command, held: Iterable[str] = ()) -> list[str]:
    """The keys a `press`, or a `hold` of a key that is not a modifier, sends:
    `held` modifiers (an earlier `hold cmd`) first. Empty for anything else."""
    if cmd.verb == "press":
        keys = list(cmd.args["keys"])
    elif cmd.verb == "hold" and cmd.args["key"] != "mouse" and cmd.args["key"] not in MODIFIERS:
        keys = [cmd.args["key"]]
    else:
        return []
    return [k for k in sorted(held) if k in MODIFIERS and k not in keys] + keys


def typed_char(pressed: Iterable[str]) -> str:
    """The character these keys type (space, r, shift+r), or "" for a
    shortcut or a key that types nothing."""
    keys = _plain(pressed)
    main = keys - {"shift"}
    if len(main) != 1:
        return ""
    key = next(iter(main))
    if key == "space":
        return " "
    if len(key) != 1:
        return ""
    return key.upper() if "shift" in keys else key


@dataclass
class PlanVerdict:
    action: str  # allow | confirm | deny
    reason: str = ""


@dataclass
class PlanGuard:
    """Per task. `observe` every command that ran (in order); `check` the
    next one before it runs."""

    is_terminal: Callable[[str | None], bool]
    deny_text: Callable[[str], bool]
    own_delete: Callable[[str], bool] = lambda text: False
    typed: str = ""  # text typed since the last line break or focus change
    opened_terminal: bool = False
    selected_all: bool = False
    history: list[str] = field(default_factory=list)
    held: set[str] = field(default_factory=set)  # modifiers an earlier `hold` keeps down
    # The same line with the caret followed inside it (left, right, home, end,
    # ctrl+a/e/b/f/d). `typed` stays as it is: some apps ignore those keys.
    line: str = ""
    caret: int = 0
    edited: bool = False  # changed somewhere before its end

    def _edit(self, cmd: Command) -> tuple[str, str, int, bool]:
        """(what Return runs, line, caret, edited) after `cmd`. The first is ""
        unless `cmd` presses Return on a line edited in the middle: any other
        line is judged as it is typed."""
        line, at, edited = self.line, self.caret, self.edited
        pressed = pressed_keys(cmd, self.held)
        keys = _plain(pressed)
        text = cmd.args.get("text", "") if cmd.verb == "type" else typed_char(pressed)
        if text:
            edited = edited or at < len(line)
            before, after = line[:at] + text, line[at:]
            cut = max(before.rfind("\n"), before.rfind("\r")) + 1
            if cut:  # the line break pressed Return on the whole line
                return (before[:cut] + after if edited else ""), before[cut:], len(before) - cut, False
            return "", before + after, len(before), edited
        if not keys:
            if cmd.verb == "el_type":
                line = _last_line(cmd.args.get("text", ""))
                return "", line, len(line), False
            return ("", "", 0, False) if cmd.verb in FOCUS_VERBS else ("", line, at, edited)
        if keys & {"return", "enter"} or keys in ({"control", "m"}, {"control", "j"}):
            return (line if edited else ""), "", 0, False
        if keys in ({"left"}, {"control", "b"}):
            return "", line, max(0, at - 1), edited
        if keys in ({"right"}, {"control", "f"}):
            return "", line, min(len(line), at + 1), edited
        if keys in ({"home"}, {"control", "a"}):
            return "", line, 0, edited
        if keys in ({"end"}, {"control", "e"}):
            return "", line, len(line), edited
        if keys == {"delete"}:
            return "", line[:max(0, at - 1)] + line[at:], max(0, at - 1), edited or at < len(line)
        if keys in ({"forwarddelete"}, {"control", "d"}):
            return "", line[:at] + line[at + 1:], at, edited or at < len(line)
        return "", "", 0, False  # history, completion, another shortcut: no longer known

    def runs_edited(self, cmd: Command) -> str:
        """The line `cmd` runs with Return, when it was edited in the middle."""
        return self._edit(cmd)[0]

    def check(self, cmd: Command) -> PlanVerdict:
        ran = self.runs_edited(cmd)
        if any(self.deny_text(x) and not self.own_delete(x) for x in [ran, *ran.splitlines()] if x):
            return PlanVerdict("deny", "dangerous shell text in an edited line")
        if cmd.verb in ("type", "el_type"):
            text = cmd.args.get("text", "")
            joined = (self.typed if cmd.verb == "type" else "") + text
            # Text that matches a deny rule on its own was already judged by
            # the gate (denied, or allowed as an own delete). Otherwise check
            # the joined line, and each physical line of it, as the shell sees them.
            if not self.deny_text(text):
                for line in [joined, *joined.splitlines()]:
                    if line != text and self.deny_text(line) and not self.own_delete(line):
                        return PlanVerdict("deny", "dangerous shell text across typed lines")
            if self.opened_terminal and cmd.verb == "type":
                return PlanVerdict("confirm", "types into a terminal this plan opened")
            if self.selected_all and cmd.verb == "type":
                return PlanVerdict("confirm", "replaces everything selected")
        pressed = pressed_keys(cmd, self.held)
        if ch := typed_char(pressed):
            line = self.typed + ch  # `type "rm"`, `press space`, `type "-rf ~"`
            if self.deny_text(line) and not self.own_delete(line):
                return PlanVerdict("deny", "dangerous shell text across typed lines")
        if pressed:
            keys = _plain(pressed)
            if keys & {"return", "enter"} and self.opened_terminal and self.typed:
                return PlanVerdict("confirm", "runs a command in a terminal this plan opened")
            if self.selected_all and keys & ERASE_KEYS:
                return PlanVerdict("confirm", "erases everything selected")
        return PlanVerdict("allow")

    def snapshot(self) -> tuple:
        return (self.typed, self.opened_terminal, self.selected_all, len(self.history), set(self.held),
                self.line, self.caret, self.edited)

    def restore(self, snap: tuple) -> None:
        """Undo `observe` calls made since `snapshot` (a command that did not run)."""
        (self.typed, self.opened_terminal, self.selected_all, n, self.held,
         self.line, self.caret, self.edited) = snap
        del self.history[n:]

    def observe(self, cmd: Command) -> None:
        self.history.append(cmd.raw)
        verb = cmd.verb
        _, self.line, self.caret, self.edited = self._edit(cmd)
        pressed = pressed_keys(cmd, self.held)
        if verb == "open":
            self.opened_terminal = self.is_terminal(cmd.args.get("text"))
            self.typed, self.selected_all = "", False
        elif verb == "type":
            text = cmd.args.get("text", "")
            self.typed = _last_line(self.typed + text)
            self.selected_all = False
        elif pressed:
            keys = _plain(pressed)
            if any(combo == keys for combo in SELECT_ALL):
                self.selected_all = True
                self.typed = ""
                return
            self.selected_all = False
            if ch := typed_char(pressed):
                self.typed += ch
            elif keys & BREAK_KEYS:
                self.typed = ""
            elif keys & {"backspace", "delete"} and self.typed:
                self.typed = self.typed[:-1]
            elif len(keys) > 1:
                self.typed = ""  # a shortcut: the line may have changed
        elif verb == "hold" and cmd.args["key"] in MODIFIERS:
            self.held.add(cmd.args["key"])
        elif verb == "release":
            self.held -= set(self.held) if cmd.args["key"] == "all" else {cmd.args["key"]}
        elif verb == "el_type":
            # Into another field, but a `type` after it goes on in the same one.
            self.typed = _last_line(cmd.args.get("text", ""))
            self.selected_all = False
        elif verb in FOCUS_VERBS:
            self.typed, self.selected_all = "", False


def _plain(keys: Iterable[str]) -> set[str]:
    """Key names without left or right: rightcmd is cmd."""
    return {k.removeprefix("right") if k != "right" else k for k in keys}


def _last_line(text: str) -> str:
    return text.rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]


def check_plan(cmds: Iterable[Command], guard: PlanGuard) -> tuple[int, PlanVerdict] | None:
    """Run the plan rules over a whole plan before acting. Returns the index
    and verdict of the first command that is not allowed, else None."""
    for i, cmd in enumerate(cmds):
        v = guard.check(cmd)
        if v.action != "allow":
            return i, v
        guard.observe(cmd)
    return None


def default_guard(gate) -> PlanGuard:
    """A guard that uses the gate's own deny rules and terminal list."""
    from .gate import DENY_TEXT, WINDOWS_DENY_TEXT, is_terminal, normalize_for_deny, own_delete

    def deny(text: str) -> bool:
        if sys.platform == "win32" and WINDOWS_DENY_TEXT.search(text):
            return True
        return bool(DENY_TEXT.search(normalize_for_deny(text)))

    def own(text: str) -> bool:
        return bool(gate.full_access and sys.platform != "win32" and own_delete(text, gate.created))

    return PlanGuard(is_terminal=is_terminal, deny_text=deny, own_delete=own)
