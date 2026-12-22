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

from ..commands import Command

SELECT_ALL = ({"cmd", "a"}, {"control", "a"})
ERASE_KEYS = {"delete", "backspace", "forwarddelete"}
BREAK_KEYS = {"return", "enter", "escape", "tab"}
# Commands that move focus away from the line being typed.
FOCUS_VERBS = {"click", "double", "drag", "el_press", "el_focus", "open"}


def typed_char(cmd: Command) -> str:
    """The character a `press` types (`press space`, `press r`,
    `press shift+r`), or "" for a shortcut or a key that types nothing."""
    if cmd.verb != "press":
        return ""
    keys = _keys(cmd)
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

    def check(self, cmd: Command) -> PlanVerdict:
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
        if ch := typed_char(cmd):
            line = self.typed + ch  # `type "rm"`, `press space`, `type "-rf ~"`
            if self.deny_text(line) and not self.own_delete(line):
                return PlanVerdict("deny", "dangerous shell text across typed lines")
        if cmd.verb == "press":
            keys = _keys(cmd)
            if keys & {"return", "enter"} and self.opened_terminal and self.typed:
                return PlanVerdict("confirm", "runs a command in a terminal this plan opened")
            if self.selected_all and keys & ERASE_KEYS:
                return PlanVerdict("confirm", "erases everything selected")
        return PlanVerdict("allow")

    def snapshot(self) -> tuple[str, bool, bool, int]:
        return self.typed, self.opened_terminal, self.selected_all, len(self.history)

    def restore(self, snap: tuple[str, bool, bool, int]) -> None:
        """Undo `observe` calls made since `snapshot` (a command that did not run)."""
        self.typed, self.opened_terminal, self.selected_all, n = snap
        del self.history[n:]

    def observe(self, cmd: Command) -> None:
        self.history.append(cmd.raw)
        verb = cmd.verb
        if verb == "open":
            self.opened_terminal = self.is_terminal(cmd.args.get("text"))
            self.typed, self.selected_all = "", False
        elif verb == "type":
            text = cmd.args.get("text", "")
            self.typed = (self.typed + text).rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]
            self.selected_all = False
        elif verb == "press":
            keys = _keys(cmd)
            if any(combo == keys for combo in SELECT_ALL):
                self.selected_all = True
                self.typed = ""
                return
            self.selected_all = False
            if ch := typed_char(cmd):
                self.typed += ch
            elif keys & BREAK_KEYS:
                self.typed = ""
            elif keys & {"backspace", "delete"} and self.typed:
                self.typed = self.typed[:-1]
            elif len(keys) > 1:
                self.typed = ""  # a shortcut: the line may have changed
        elif verb == "el_type":
            # Into another field, but a `type` after it goes on in the same one.
            self.typed = cmd.args.get("text", "").rsplit("\n", 1)[-1].rsplit("\r", 1)[-1]
            self.selected_all = False
        elif verb in FOCUS_VERBS:
            self.typed, self.selected_all = "", False


def _keys(cmd: Command) -> set[str]:
    return {k.removeprefix("right") if k.startswith("right") and k != "right" else k
            for k in cmd.args.get("keys", [])}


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
