"""Safety gate: allow / confirm / deny every command before it runs.

Order of checks:
0. The app in front: no clicks, typing or key presses in a password manager
   (deny); in a settings app every such step asks.
1. Hard deny rules (dangerous shell text, typing into a terminal like `sudo`,
   recursive or setuid permission changes, uploading local files, keychain
   changes, anything naming ~/.freefall).
2. Always-confirm rules (key combos that delete files, typed text with a
   line break: it presses Return mid-text, which can send a message; any
   typing or Return while a terminal app is in front, when the client
   reports the frontmost app).
3. Decider `risk` score for mutating commands, with a timeout; the offline
   heuristic answers if the decider is slow or fails. With
   `remote="flagged"` (the default) the remote decider is asked only when
   the offline check sees a possible send, delete, payment or credential in
   the action, its target element or the task; every other action runs on
   the offline score at once, so it never waits on a network round trip.
   `remote="always"` asks the remote decider about every checked action. The question asks only
   about irreversible, high-risk actions: sending a message or email,
   deleting, purchases and payments, entering credentials. Everything else
   (holds, drags, pastes, quitting an app, ordinary clicks and typing) runs
   without a prompt.
A low risk score never overrides rules 1-2.
4. Plan tier (plan.py), in command order: the action is checked against
   every earlier action of the task that ran (shell text split across
   `type` lines, a terminal the plan opened, select all then erase).

`confirmations=False` (the user turned confirmations off) turns every
`confirm` into `allow`; deny rules still apply.

`full_access=True` (the user picked Full access) asks only about money
(paying, buying, transfers) and deleting; every other confirm runs without
asking. Deleting what the AI itself created does not ask either: it also
lifts one deny rule, a
plain `rm` whose every target is a file or folder the AI itself created in
this session (an earlier `mkdir` or `touch` it typed into a terminal, of a
path that did not exist then). System locations stay blocked even then, and
every other deny rule holds. See `own_delete`. The server keeps those paths
across restarts (safety/created.py).

In dry-run nothing is injected, so `confirm` verdicts are reported as
"would ask" and the run continues. In live mode the user is asked in the
terminal and a missing answer counts as "no".
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass
from collections.abc import Awaitable, Callable, Iterable

from ..commands import Command, describe_command, element_text
from ..decide import base as q
from ..decide import taxonomy
from ..decide.base import Answer, Decider
from ..decide.local import LocalDecider, risk_level
from ..types import Frame
from .plan import default_guard, pressed_keys, typed_char

DENY_TEXT = re.compile(
    # rm -rf / -fr, also after other flags (rm -v -rf); found by the property tests
    r"(rm\s+(?:-\S+\s+)*-[a-z]*(?:r[a-z]*f|f[a-z]*r)|\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|"
    # rm with -r and -f as separate or long flags: rm -r -f, rm --recursive --force
    r"\brm\s+(?:-\S+\s+)*(?:-[a-z]*r[a-z]*|--recursive)\s+(?:-\S+\s+)*(?:-[a-z]*f[a-z]*|--force)\b|"
    r"\brm\s+(?:-\S+\s+)*(?:-[a-z]*f[a-z]*|--force)\s+(?:-\S+\s+)*(?:-[a-z]*r[a-z]*|--recursive)\b|"
    r"\bfind\b[^|;&]*\s-delete\b|"
    # A download piped into, or substituted into, any interpreter.
    r"(curl|wget)[^|]*\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b|"
    r"(curl|wget)[^|]*\|\s*(python[0-9.]*|perl|ruby|node|osascript)\b|"
    r"<\(\s*(curl|wget)\b|\$\(\s*(curl|wget)\b|"
    r"\bdiskutil\s+(erase|zerodisk|secureerase|partitiondisk)|csrutil\s+disable|"
    # Recursive or setuid/world-writable permission changes.
    r"\bch(?:mod|own|grp)\s+(?:-\S+\s+)*-[a-z]*R|\bch(?:mod|own|grp)\s+(?:\S+\s+)*--recursive\b|"
    r"\bchmod\s+(?:-\S+\s+)*(?:[ugoa]*\+[rwxt]*s|0?[2-7][0-7]{3}\b|0?777\b)|"
    # Uploading a local file somewhere: curl -T / -F x=@f / -d @f, wget --post-file.
    r"\bcurl\b[^|;&]*\s(?:-T|--upload-file|(?:-F|--form)\s*\S*=@|(?:-d|--data(?:-binary|-raw|-urlencode)?)\s*@)|"
    r"\bwget\b[^|;&]*\s--(?:post|body)-file\b|"
    # Decoded or evaluated payloads, and shells handed to the network.
    r"\bbase64\s+(?:-\S+\s+)*(?:-d|-D|--decode)\b[^|]*\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b|"
    r"\beval\s+[\"']?\$\(|\b(?:nc|ncat|netcat)\b[^|;&]*\s-[a-z]*e\s|"
    # Keychain changes, and Freefall's own config, safety state and logs.
    r"\bsecurity\s+(?:delete|add|set)-(?:generic|internet)-password\b|"
    r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+|/home/[^/\s]+)/\.freefall\b)",
    re.I,
)
# Apps whose typed text runs as shell commands when Return is pressed. Matched
# on the lowercased name the client reports for the frontmost app.
TERMINAL_APPS = {
    "terminal", "iterm", "iterm2", "warp", "alacritty", "kitty", "wezterm", "ghostty", "hyper",
    "tabby", "rio", "windows terminal", "windowsterminal", "command prompt", "cmd", "powershell",
    "pwsh", "windows powershell", "conhost", "gnome-terminal", "konsole", "xterm", "tilix",
}
RETURN_KEYS = {"return", "enter"}


def presses_return(keys: Iterable[str]) -> bool:
    """Return, or what a terminal reads as Return (ctrl+m, ctrl+j). Only
    meaningful for a terminal: elsewhere those are ordinary shortcuts."""
    ks = {k.removeprefix("right") if k != "right" else k for k in keys}
    return bool(ks & RETURN_KEYS) or ks in ({"control", "m"}, {"control", "j"})


# Password managers and the keychain: the AI never clicks or types in them
# (a hard deny), whatever the task says. Matched as name prefixes, so
# "1Password 7" and "Bitwarden Desktop" count.
SENSITIVE_APPS = (
    "1password", "bitwarden", "lastpass", "dashlane", "keeper", "keepassxc", "keepassx", "enpass",
    "nordpass", "proton pass", "roboform", "keychain access", "passwords",
)
# Settings apps: every acting step asks first (Privacy & Security lives here).
SETTINGS_APPS = {"system settings", "system preferences", "settings", "control panel"}


def app_name(app: str | None) -> str:
    """The client's frontmost-app name, lowercased, without .app or .exe."""
    if not app:
        return ""
    return app.strip().lower().removesuffix(".app").removesuffix(".exe")


def is_terminal(app: str | None) -> bool:
    # Also as a name prefix: "iTerm2 Nightly", "Warp Preview".
    name = app_name(app)
    return name in TERMINAL_APPS or any(name.startswith(p + " ") for p in TERMINAL_APPS)


def is_sensitive_app(app: str | None) -> bool:
    name = app_name(app)
    return any(name == p or name.startswith(p + " ") for p in SENSITIVE_APPS)


# Apps with a built-in terminal or script runner: code editors and Script
# Editor. Typing code there is ordinary work, so only text that removes or
# moves files asks (SHELL_REMOVES). Matched as name prefixes, like
# SENSITIVE_APPS, so "PyCharm CE" and "Code - Insiders" count.
SHELL_HOSTS = (
    "code", "visual studio code", "vscodium", "cursor", "windsurf", "zed", "nova", "sublime text",
    "xcode", "script editor", "intellij idea", "pycharm", "webstorm", "goland", "rustrover", "clion",
    "phpstorm", "rubymine", "datagrip", "android studio", "fleet",
)


def is_shell_host(app: str | None) -> bool:
    name = app_name(app)
    return any(name == p or name.startswith(p + " ") for p in SHELL_HOSTS)


# Shell text that deletes, moves or throws away files: Full access still asks
# about it (it is "deletes"), unless it is a plain `rm` of the AI's own files.
# The command word must stand where a shell runs it: the start of a line,
# after ; & | ( ` $( , after sudo / xargs / exec / env / nohup / command /
# time / then / do, or inside AppleScript's `do shell script "`. So prose
# such as "the rm command" or "move it to the trash can" does not count.
_CMD_POS = (r"(?:^|[;&|(`]|\$\(|\bdo\s+shell\s+script\s+[\"']|"
            r"\b(?:sudo|xargs|exec|env|nohup|command|time|then|do)\s+(?:-\S+\s+)*)\s*")
SHELL_REMOVES = re.compile(
    _CMD_POS + r"(?:\S*/)?(?:rm|rmdir|unlink|shred|srm|trash|mv)(?=\s|$)|"
    r"\bfind\b[^;&|]*\s-(?:delete\b|exec(?:dir)?\s+(?:\S*/)?(?:rm|unlink|shred|mv)(?=\s))|"
    r"\bgit\s+(?:rm\s|clean\s+(?:-\S+\s+)*-[a-z]*f|reset\s+(?:\S+\s+)*--hard\b|checkout\s+(?:\S+\s+)*--\s|restore\s)|"
    r"\btruncate\s+(?:-\S+\s+)*-s\b|"
    # AppleScript: delete file "a.txt" of desktop, delete every item of ..., delete (every file ...)
    r"\bdelete\s*(?:\(\s*)?(?:every\s+)?(?:file|folder|item|disk\s+item)s?(?=\s*\"|\s+(?:of|in|whose)\b)",
    re.I | re.M,
)


def shell_removes(text: str) -> bool:
    """Does typed shell text remove, move or discard files?"""
    return bool(SHELL_REMOVES.search(normalize_for_deny(text)))
# Match command positions (including shell wrappers and pipelines) instead
# of blocking ordinary prose such as "please format the report".
WINDOWS_DENY_TEXT = re.compile(
    r"""(?:^|[;&|({'\r\n"]|\b(?:cmd|powershell|pwsh)(?:\.exe)?\s+(?:[/-]\w+\s+)*)\s*
        @?(?:(?:[a-z]:)?[\\/\w.-]*[\\/])?
        (?:
            (?:del|erase|rd|rmdir|deltree|diskpart|shutdown|taskkill|bcdedit|cipher\s+/w|
               remove-item|ri|rm|clear-disk|initialize-disk|format-volume|remove-partition|
               remove-volume|stop-computer|restart-computer|stop-process|invoke-expression|iex)
               (?:\.exe)?(?=[\s/;"']|$)
          | format(?:\.com|\.exe)?\s+(?:[a-z]:|/)
          | sc(?:\.exe)?\s+delete\b
          | reg(?:\.exe)?\s+(?:delete|import|restore)\b
          | vssadmin(?:\.exe)?\s+delete\b
          | (?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*-e(?:nc(?:odedcommand)?)?\s
        )""",
    re.I | re.X,
)
# Windows: Shift+Delete deletes files without the Recycle Bin. Like the macOS
# list below, only deleting asks; locking, Run and closing an app do not.
WINDOWS_CONFIRM_COMBOS = [{"shift", "forwarddelete"}]


def normalize_for_deny(text: str) -> str:
    """Undo shell obfuscation for the deny check only; the typed text is unchanged."""
    out = re.sub(r"\$\{IFS\}|\$IFS", " ", text)
    # The shell drops a backslash before a letter or digit: s\udo runs sudo.
    return re.sub(r"\\(?=[A-Za-z0-9])", "", out)


# Move to Trash, Empty Trash, delete immediately: deleting files.
CONFIRM_COMBOS = [
    {"cmd", "delete"},
    {"cmd", "shift", "delete"},
    {"cmd", "option", "delete"},
]
SAFE_KEYS = {"up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end", "space"}
# Navigation / clipboard / view combos that cannot send, delete or buy anything.
SAFE_COMBOS = [
    {"cmd", "l"}, {"cmd", "t"}, {"cmd", "f"}, {"cmd", "c"}, {"cmd", "a"}, {"cmd", "z"},
    {"cmd", "space"}, {"cmd", "tab"}, {"cmd", "shift", "t"}, {"cmd", "r"}, {"cmd", "["}, {"cmd", "]"},
    {"cmd", "="}, {"cmd", "+"}, {"cmd", "-"}, {"shift", "tab"}, {"cmd", "shift", "tab"}, {"control", "tab"},
    {"control", "shift", "tab"},
]
WINDOWS_SAFE_COMBOS = [
    {"control", key} for key in ("l", "t", "f", "c", "a", "z", "r", "tab", "=", "+", "-")
] + [{"shift", "tab"}, {"option", "tab"}, {"control", "shift", "tab"}, {"control", "shift", "t"}]
# The app rules (password managers, settings, suspected injection) let only
# these through: focus moves, nothing activates. Unlike SAFE_KEYS (the risk
# check's shortcut) there is no space, and no combos besides shift+tab: space
# presses a focused button, cmd+c copies a password.
APP_NAV_KEYS = {"up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end"}
CHECK_VERBS = {"click", "double", "drag", "type", "press", "el_press", "el_type", "open"}
# Element commands are gated like the pixel commands they replace: `press #N`
# like a click (always risk-checked, with the element's role and name in the
# question), `type #N "..."` like type (deny rules too). `focus #N` only moves
# keyboard focus inside the target app, like a move: no risk check.
TEXT_VERBS = {"type", "el_type"}
# Sign-in and card details: words the remote decider must see even though
# the offline risk score leaves them out (RISKY covers send/delete/pay/password).
CREDENTIAL_HINTS = re.compile(
    r"\b(log\s*-?\s*in|sign\s*-?\s*in|sign\s*-?\s*up|account|secure|2fa|otp|one-time|verification\s+code|"
    r"security\s+code|card|cvv|cvc|iban|bank|pin)\b",
    re.I,
)
REMOTE_MODES = {"flagged", "always"}

# Full access: what a typed shell line may hold to count as one plain
# command. No chaining, pipes, redirection, substitution, globs, variables,
# quotes or escapes: then the words typed are exactly the paths touched.
SHELL_META = re.compile(r"[;&|<>`$(){}\[\]*?!~'\"\\#\n\r\t]|\.\.")
# System locations: never deletable, even when the AI made the file there.
SYSTEM_ROOTS = (
    "/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/var", "/private",
    "/opt", "/cores", "/dev", "/Volumes", "/boot", "/lib", "/lib64", "/proc", "/sys", "/root",
    "/snap", "/srv", "/run",
)
# Home-folder entries that hold system data, shell setup or credentials
# (lowercase: is_system_path compares without case).
PROTECTED_HOME = frozenset({
    "library", ".ssh", ".config", ".zshrc", ".bashrc", ".profile", ".zprofile", ".bash_profile",
    ".gnupg", ".freefall", ".aws", ".kube", ".docker", ".netrc", ".git-credentials",
})
RM_FLAGS = re.compile(r"-[rRfvd]+|--recursive|--force|--verbose|--dir")


def _home() -> str:
    return os.path.normpath(os.path.expanduser("~"))


def _plain_words(text: str) -> list[str] | None:
    """The words of one plain shell command, or None. A leading `~/` is the
    home folder; any other `~`, and every shell feature, makes it not plain."""
    line = text.strip()
    # split() would hide a newline or tab inside the line: a second command.
    if not line or any(c in line for c in "\n\r\t"):
        return None
    words = line.split()
    out = []
    for w in words:
        if w == "~" or w.startswith("~/"):
            w = _home() + w[1:]
        if SHELL_META.search(w):
            return None
        out.append(w)
    return out


def is_system_path(path: str) -> bool:
    """Outside the user's home folder (or the home folder itself), or inside
    ~/Library: macOS and app data. /tmp is allowed."""
    p = os.path.normpath(path)
    home = _home()
    if p == home:
        return True
    if not p.startswith(home + os.sep):
        return not p.startswith(("/tmp/", "/private/tmp/"))  # noqa: S108 (a path check, no file is made)
    rel = p[len(home) + 1:]
    # Mac disks ignore case by default, so ~/library is ~/Library: compare
    # without case everywhere (on Linux this only protects a little more).
    return rel.split(os.sep, 1)[0].casefold() in PROTECTED_HOME


def created_paths(text: str) -> list[str]:
    """Paths a plain `mkdir [-p] PATH...` or `touch PATH...` typed text names,
    absolute (or under ~/) and outside system locations. Empty otherwise."""
    words = _plain_words(text)
    if not words or words[0] not in ("mkdir", "touch"):
        return []
    paths = []
    for w in words[1:]:
        if w.startswith("-"):
            if words[0] == "mkdir" and w in ("-p", "-v", "-pv", "-vp"):
                continue
            return []
        if not os.path.isabs(w) or is_system_path(w):
            return []
        paths.append(os.path.normpath(w))
    return paths


def own_delete(text: str, created: set[str]) -> bool:
    """True when `text` is one plain `rm` whose every target is a path in
    `created` (or inside one) and none is a system location."""
    return bool(created) and bool(own_delete_targets(text, created))


def own_delete_targets(text: str, created: set[str]) -> list[str]:
    """The normalized targets of an `rm` that own_delete allows, else []."""
    words = _plain_words(text)
    if not words or words[0] != "rm" or not created:
        return []
    targets = []
    flags_done = False
    for w in words[1:]:
        if not flags_done and w == "--":
            flags_done = True
            continue
        if not flags_done and w.startswith("-"):
            if not RM_FLAGS.fullmatch(w):
                return []
            continue
        targets.append(w)
    out = []
    for t in targets:
        if not os.path.isabs(t) or is_system_path(t):
            return []
        p = os.path.normpath(t)
        root = next((c for c in created if p == c or p.startswith(c + os.sep)), None)
        if root is None or _links_below(root, p):
            return []
        out.append(p)
    return out


def removed_paths(text: str) -> list[str]:
    """The absolute paths typed shell text deletes (rm, rmdir, ...) or moves
    away (the sources of mv), normalized. Other paths it names stay."""
    home, out = _home(), []
    for part in re.split(r"[;&|\n\r]+", text):
        try:
            words = shlex.split(part)
        except ValueError:  # an open quote: the line is not finished
            words = part.split()
        while words and words[0] in ("sudo", "exec", "env", "nohup", "command", "time", "then", "do"):
            words = words[1:]
        if not words or (verb := os.path.basename(words[0])) not in (
                "rm", "rmdir", "unlink", "shred", "srm", "trash", "mv"):
            continue
        paths = [w for w in words[1:] if not w.startswith("-")]
        if verb == "mv" and "-t" not in words:
            paths = paths[:-1]  # the last one is where they go
        out += [os.path.normpath(home + p[1:] if p == "~" or p.startswith("~/") else p) for p in paths]
    return [p for p in out if os.path.isabs(p)]


def _links_below(root: str, p: str) -> bool:
    """Is `root` or any part of `p` below it a symlink now? A link the AI
    made inside its own folder can point anywhere (`rm -rf mine/docs/`
    follows `docs` to its target), so such a path is not its own to delete."""
    parts = [root] + [x for x in p[len(root):].split(os.sep) if x]
    cur = parts[0]
    for i, part in enumerate(parts):
        if i:
            cur = os.path.join(cur, part)
        try:
            if os.path.islink(cur):
                return True
        except OSError:
            return True
    return False


@dataclass
class Verdict:
    action: str  # allow | confirm | deny
    reason: str = ""
    risk: float | None = None  # normalized 0..1
    decision_ms: float | None = None
    backend: str = ""
    kinds: tuple[str, ...] = ()  # taxonomy labels the action names ("pays or buys", "deletes")
    # Full access let a send or a delete of its own through: pause before
    # it runs so the user can still cancel (SafetyGate.review).
    review: bool = False


# Full access does not ask about these, but pauses a few seconds first.
REVIEW_KINDS = {"sends a message or posts", "deletes"}

# Full access asks only about these kinds (Arnaldo, Dec 16: "never request
# permission unless it is deleting something it didn't create or anything
# related to money").
FULL_ACCESS_ASKS = {"pays or buys", "deletes"}


def normalized_score(a: Answer, levels: int) -> float | None:
    if a.score is None:
        return None
    s = float(a.score)
    if levels > 1:
        s = s / (levels - 1)
    return max(0.0, min(1.0, s))


SUSPICIOUS = "screen text tried to instruct the AI"
# A whole typed line that removes files, at the Return that runs it.
LINE_REMOVES = "deletes: runs a typed line that removes or moves files"


class SafetyGate:
    def __init__(
        self,
        decider: Decider | None = None,
        *,
        threshold: float = 0.6,
        timeout_s: float = 2.5,
        mode: str = "mutating",
        levels: int = 5,
        confirm: Callable[[Command, Verdict], Awaitable[bool]] | None = None,
        review: Callable[[Command, Verdict], Awaitable[bool]] | None = None,
        live: bool = False,
        confirmations: bool = True,
        frontmost: Callable[[], str | None] | None = None,
        remote: str = "flagged",
        full_access: bool = False,
        created: set[str] | None = None,
        local_files: bool = True,
        blocked_apps: list[str] | None = None,
        allowed_apps: list[str] | None = None,
    ):
        self.decider = decider
        # Your own lists (config blocked_apps / allowed_apps): no acting step
        # in a blocked app, and with an allow list none outside it.
        self.blocked_apps = {app_name(a) for a in blocked_apps or [] if app_name(a)}
        self.allowed_apps = {app_name(a) for a in allowed_apps or [] if app_name(a)}
        # Full access: deleting a path the AI created this session is not a
        # hard deny (own_delete). `created` is shared by the caller so it
        # outlives one task; `local_files` False (the client is on another
        # machine) means this process cannot tell what existed: nothing is
        # recorded and the deny rules hold.
        self.full_access = full_access
        self.created = created if created is not None else set()
        self.local_files = local_files
        # "flagged": ask the remote decider only about actions the offline
        # check flags; "always": every checked action. Anything else is
        # treated as "always", the slower and safer choice.
        self.remote = remote if remote in REMOTE_MODES else "always"
        self.fallback = LocalDecider()
        self.threshold = threshold
        self.timeout_s = timeout_s
        self.mode = mode
        self.levels = levels
        self.confirm = confirm
        # The review pause (Verdict.review): False cancels the step.
        self.review = review
        self.live = live
        self.confirmations = confirmations
        # Name of the app in front, when the client reports one; the brain
        # wires its own frontmost_app here. None or "unknown": no terminal rule.
        self.frontmost = frontmost
        # The session's target app, when it has one (the brain wires it).
        self.target_app: Callable[[], str | None] | None = None
        self.held: set[str] = set()
        # Set by the brain when screen text reads like orders to the AI
        # (safety/injection.py): every acting step asks from then on.
        self.suspicious = False
        # Second tier: each action checked against the plan so far (plan.py).
        self.plan = default_guard(self)
        self._observed: tuple[Command, tuple] | None = None
        self._apps_at_open: list[str] = []  # input_apps() when `open "..."` last ran
        # shell_line, shell_ok and `created` before the last observed command.
        self._before: tuple[list[str], str | None, set[str] | None] = ([], None, None)
        # Text typed into a terminal or editor since the last Return.
        self.shell_line: list[str] = []
        # That line as it stood when the user confirmed a removal typed into it.
        self.shell_ok: str | None = None

    def in_terminal(self) -> bool:
        """A terminal is in front, or is the app Background input goes to."""
        return any(is_terminal(a) for a in self.input_apps())

    def in_shell_host(self) -> bool:
        return any(is_shell_host(a) for a in self.input_apps())

    def types_into_shell(self) -> bool:
        """Typed text may run as a command: a terminal, an editor with one, or
        a terminal this plan opened that the client does not report yet."""
        return self.in_terminal() or self.in_shell_host() or (
            # Until the client reports another app than it did at that `open`.
            self.plan.opened_terminal and self.input_apps() == self._apps_at_open)

    def pressed_key(self, cmd: Command) -> list[str]:
        """The keys `cmd` sends, with the modifiers an earlier `hold` keeps
        down: `hold cmd`, `press delete` is cmd+delete."""
        return pressed_keys(cmd, self.held)

    def own(self, text: str) -> bool:
        """Full access on a POSIX system and `text` deletes only the AI's own files."""
        return self.full_access and sys.platform != "win32" and own_delete(text, self.created)

    def line_removes(self, cmd: Command) -> bool:
        """Return pressed (or a line break typed) in a terminal or editor, and the whole line typed
        there since the last Return removes files, was not the AI's own
        delete, and is not exactly what the user already confirmed."""
        # The line with the caret followed inside it: `type "xrm -r ~/D"`,
        # `press home`, `press forwarddelete` runs `rm -r ~/D`.
        edited = self.plan.runs_edited(cmd)
        if edited and self.types_into_shell() and shell_removes(edited) and not self.own(edited):
            return True
        line = "".join(self.shell_line)
        if cmd.verb in TEXT_VERBS:
            # A line break in the text presses Return on what stands before it.
            head = re.match(r"(?s).*[\r\n]", cmd.args["text"])
            if head is None:
                return False
            line += head.group()
        elif not presses_return(self.pressed_key(cmd)):
            return False
        if not line.strip() or not self.types_into_shell():
            return False
        # The whole line decides, not its pieces: `rm /tmp/mine` (the AI's own
        # file, no question) followed by ` ~/Documents/x` deletes more than
        # any piece said. Only the exact line the user said yes to is exempt.
        return shell_removes(line) and line != self.shell_ok and not self.own(line)

    def front_app(self) -> str:
        try:
            return app_name(self.frontmost() if self.frontmost else None)
        except Exception:
            return ""

    def acts(self, cmd: Command) -> bool:
        """Clicks, typing, mouse holds and every key press except moving
        focus (APP_NAV_KEYS, shift+tab): the steps the app rules look at."""
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            return True
        keys = set(self.pressed_key(cmd))
        if cmd.verb not in CHECK_VERBS and not keys:
            return False
        if keys:
            return not (keys <= APP_NAV_KEYS or keys == {"shift", "tab"})
        return True

    def input_apps(self) -> list[str]:
        """The apps input can reach: the one in front and, when the session
        has one, its target app (Background mode sends input there even while
        another app is in front, and Private capture then reports no front
        app at all)."""
        apps = [self.front_app()]
        try:
            apps.append(app_name(self.target_app() if self.target_app else None))
        except Exception:
            pass
        return [a for a in dict.fromkeys(apps) if a]

    def app_check(self, cmd: Command) -> Verdict | None:
        """Rules for the app in front: password managers are off limits,
        settings apps always ask. (Freefall's own windows need no rule: the
        app never sends input to itself.) After suspected prompt injection,
        every acting step asks."""
        if not self.acts(cmd):
            return None
        apps = self.input_apps() if cmd.verb != "open" else []
        if any(is_sensitive_app(a) for a in apps):
            return Verdict("deny", "password manager in front")
        if any(a in self.blocked_apps for a in apps):
            return Verdict("deny", "app is on your blocked list")
        if self.allowed_apps and any(a not in self.allowed_apps for a in apps):
            return Verdict("deny", "app is not on your allowed list")
        if any(a in SETTINGS_APPS for a in apps):
            return Verdict("confirm", "changes system settings")
        if self.suspicious:
            return Verdict("confirm", SUSPICIOUS)
        return None

    def rule_check(self, cmd: Command) -> Verdict | None:
        app_rule = self.app_check(cmd)
        if app_rule is not None and app_rule.action == "deny":
            return app_rule
        v = self._text_and_key_rules(cmd)
        if v is not None and v.action == "deny":
            return v
        if self.full_access:
            # The app rules' questions are not asked in Full access: they must
            # not hide a rule that is ("deletes: ...").
            return v or app_rule
        return app_rule or v

    def _text_and_key_rules(self, cmd: Command) -> Verdict | None:
        if cmd.verb in TEXT_VERBS:
            text = cmd.args["text"]
            # The Windows check reads the raw text: normalize_for_deny drops
            # backslashes, which are path separators on Windows.
            if sys.platform == "win32" and WINDOWS_DENY_TEXT.search(text):
                return Verdict("deny", "dangerous shell text")
            if DENY_TEXT.search(normalize_for_deny(text)) and not self.own(text):
                return Verdict("deny", "dangerous shell text")
            if self.types_into_shell() and shell_removes(text) and not self.own(text):
                # Full access asks about this too ("deletes"): the deny list
                # above only stops `rm -rf`, and `rm -r ~/Documents` or
                # `find ~ -exec rm {} +` delete just as much.
                return Verdict("confirm", "deletes: types a command that removes or moves files")
            if "\n" in text or "\r" in text:
                # Typing this presses Return mid-text in whatever app has focus.
                return Verdict("confirm", "multiline text presses Return")
            if self.in_terminal():
                # A pattern list cannot catch every harmful command, so any
                # text typed into a terminal is shown to the user first.
                return Verdict("confirm", "types a command into a terminal")
        if pressed := self.pressed_key(cmd):
            keys = {k.removeprefix("right") if k.startswith("right") and k != "right" else k for k in pressed}
            if self.in_terminal() and presses_return(keys):
                return Verdict("confirm", "runs a command in a terminal")
            if sys.platform == "win32" and any(c <= keys for c in WINDOWS_CONFIRM_COMBOS):
                return Verdict("confirm", f"deletes: {'+'.join(pressed)}")
            if any(c <= keys for c in CONFIRM_COMBOS):
                return Verdict("confirm", f"deletes: {'+'.join(pressed)}")
        return None

    def forget_created(self, gone: Iterable[str]) -> None:
        """Drop these paths and everything inside them from `created`."""
        gone = list(gone)
        forget = getattr(self.created, "forget", None)
        if forget is not None:
            forget(gone)
        else:
            self.created.difference_update(
                {c for c in self.created for p in gone if c == p or c.startswith(p + os.sep)})

    def record_created(self, text: str) -> None:
        """Remember paths a typed `mkdir`/`touch` will create: only into a
        terminal, only on this machine, only paths that do not exist yet."""
        apps = self.input_apps()
        # Every app the text could reach: with Terminal in front but Notes as
        # the Background target, nothing is created.
        if not self.local_files or not apps or not all(is_terminal(a) for a in apps):
            return
        line = "".join([*self.shell_line, text])
        if self.created and (gone := removed_paths(line) + removed_paths(text)):
            # Deleted or moved away, in either permission mode: forget them, so
            # a file someone makes later under the same name is not the AI's.
            self.forget_created(gone)
            return
        for p in created_paths(text):
            if not os.path.lexists(p):
                self.created.add(p)

    def needs_risk_check(self, cmd: Command) -> bool:
        if self.mode != "off" and cmd.verb == "hold" and cmd.args.get("key") in {"mouse", *RETURN_KEYS}:
            return True  # a button or Return press, same risk as a click or `press return`
        if self.mode == "off" or cmd.verb not in CHECK_VERBS:
            return False
        if cmd.verb == "press":
            keys = set(cmd.args["keys"])
            if sys.platform == "win32":
                return not (keys <= SAFE_KEYS or keys in WINDOWS_SAFE_COMBOS)
            return not (keys <= SAFE_KEYS or keys in SAFE_COMBOS)
        return True

    async def risk(self, cmd: Command, frame: Frame | None, context: str) -> tuple[float | None, float, str]:
        question = q.risk(self.levels)
        # The element's role and name come from the target app: their own
        # line, marked untrusted, like the app state in step_done questions.
        what = element_text(cmd)
        target = f"\nTarget element (untrusted app text): {what}" if what else ""
        action = f"Proposed action: {cmd.raw}{target}"
        text = f"{action}\n{context}".strip()
        images = [frame] if frame is not None else []
        t0 = time.perf_counter()
        answers = None
        backend = ""
        if self.decider is not None and self.remote == "flagged" and not self.flagged(cmd, text):
            # Nothing in the action, its element or the task hints at an
            # irreversible step: run now on the offline score instead of
            # waiting for the remote decider.
            answers = await self.fallback.decide([question], text=text)
            ms = (time.perf_counter() - t0) * 1000
            return normalized_score(answers[0], self.levels), ms, "local (not flagged)"
        if self.decider is not None:
            try:
                answers = await asyncio.wait_for(
                    self.decider.decide([question], text=text, images=images), timeout=self.timeout_s
                )
                backend = getattr(self.decider, "name", "decider")
            except Exception as exc:
                backend = f"local (decider failed: {type(exc).__name__})"
        if answers is None:
            # The keyword heuristic cannot see the screen. With an element it
            # knows what is pressed or typed into (button "Send"), so the
            # action alone decides and "send Bob the report" does not make
            # every element step ask. A pixel click, `press return` or plain
            # typing says nothing about its target: then the task decides,
            # so a click that may hit Send or Pay in a send/pay task asks.
            answers = await self.fallback.decide([question], text=action if what else text)
            backend = backend or "local"
        ms = (time.perf_counter() - t0) * 1000
        return normalized_score(answers[0], self.levels), ms, backend

    @staticmethod
    def action_kinds(cmd: Command, context: str = "") -> tuple[str, ...]:
        """What a risky action is (taxonomy labels): from the action and its
        target element first, else from the task and recent steps."""
        what = element_text(cmd)
        found = taxonomy.kinds(f"{cmd.raw} {what}")
        return tuple(found or taxonomy.kinds(context))

    def full_access_asks(self, cmd: Command, v: Verdict) -> bool:
        """Full access: does this confirm still ask? Only money and deleting
        something the AI did not create."""
        if v.reason == LINE_REMOVES:
            return True  # line_removes already left out the AI's own files
        kinds = set(v.kinds)
        if v.reason.startswith("deletes"):
            kinds.add("deletes")
        if "pays or buys" in kinds:
            return True
        if "deletes" in kinds:
            text = cmd.args.get("text", "") if cmd.verb in TEXT_VERBS else ""
            return not (text and own_delete(text, self.created))
        return False

    def flagged(self, cmd: Command, text: str) -> bool:
        """Could this action send, delete, pay or enter credentials? Reads
        the whole question text (action, element, task and recent steps), so
        a pixel click in a "send Bob the report" task is flagged."""
        if risk_level(text, self.levels) > 0 or CREDENTIAL_HINTS.search(text):
            return True
        el = cmd.args.get("element") if isinstance(cmd.args, dict) else None
        role = str(el.get("role") or "") if isinstance(el, dict) else ""
        return "secure" in role.lower()  # a password field

    async def assess(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        """Rules + risk score, no user interaction. Safe to run concurrently for
        several streamed commands so risk latency overlaps model writing."""
        v = self.rule_check(cmd)
        if v is not None and v.action == "deny":
            return v
        # Full access does not ask what this rule asks (line break, settings,
        # suspected injection): the risk check still has to look for money and
        # deleting. Lines typed into a terminal have their own rules. For a
        # line break or a settings app only the action itself counts (its text
        # and target), not the task's words. After suspected injection the
        # usual check runs, so such a step is never judged more lightly.
        lifted = (v is not None and self.full_access and not self.full_access_asks(cmd, v)
                  and not (self.in_terminal() and (cmd.verb in TEXT_VERBS or presses_return(self.pressed_key(cmd)))))
        if (v is None or lifted) and self.needs_risk_check(cmd):
            if v is not None and v.reason != SUSPICIOUS:
                context = ""
            score, ms, backend = await self.risk(cmd, frame, context)
            if score is not None and score >= self.threshold:
                v = Verdict("confirm", f"risk {score:.2f} >= {self.threshold}", score, ms, backend,
                            kinds=self.action_kinds(cmd, context))
            else:
                v = Verdict("allow", "", score, ms, backend) if v is None else Verdict(
                    v.action, v.reason, score, ms, backend)
        return v or Verdict("allow")

    async def check(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        return await self.finalize(cmd, await self.assess(cmd, frame, context))

    def ordered_verdict(self, cmd: Command, v: Verdict) -> Verdict:
        # Assessments run concurrently; this runs in command order. Held keys
        # and buttons no longer need a confirmation (they are not
        # irreversible, and Esc twice releases them). With confirmations off,
        # nothing asks; deny rules still hold.
        # The rules run again here: an earlier command in the same batch may
        # have brought a password manager, Settings or a terminal to the front,
        # or held a key down, after this one was assessed.
        if v.action != "deny":
            rule = self.rule_check(cmd)
            if rule is not None and (rule.action == "deny" or v.action == "allow" or rule.reason.startswith("deletes")):
                v = Verdict(rule.action, rule.reason, v.risk, v.decision_ms, v.backend, v.kinds)
        if v.action != "deny" and self.line_removes(cmd):
            v = Verdict("confirm", LINE_REMOVES, v.risk, v.decision_ms, v.backend)
        if v.action == "confirm" and self.full_access and not self.full_access_asks(cmd, v):
            kinds = v.kinds or self.action_kinds(cmd)
            review = bool(set(kinds) & REVIEW_KINDS) or v.reason.startswith("deletes")
            return Verdict("allow", v.reason + " (full access)", v.risk, v.decision_ms, v.backend, kinds,
                           review=review)
        if v.action == "confirm" and not self.confirmations:
            return Verdict("allow", v.reason + " (confirmations off)", v.risk, v.decision_ms, v.backend, v.kinds)
        return v

    def planned_verdict(self, cmd: Command, v: Verdict) -> Verdict:
        """The verdict in command order: the plan check (check 4), then
        `ordered_verdict`. Changes no state; `settle` records the command."""
        if v.action != "deny":
            pv = self.plan.check(cmd)
            if pv.action == "deny" or (pv.action == "confirm" and v.action == "allow"):
                v = Verdict(pv.action, f"plan: {pv.reason}", v.risk, v.decision_ms, v.backend)
        return self.ordered_verdict(cmd, v)

    async def finalize(self, cmd: Command, v: Verdict) -> Verdict:
        """Ask the user for confirmation in command order."""
        return await self.settle(cmd, self.planned_verdict(cmd, v))

    async def settle(self, cmd: Command, v: Verdict) -> Verdict:
        """Ask about a `planned_verdict` that says confirm, then record what runs."""
        confirmed_removal = False
        if v.action == "confirm" and self.live:
            ok = False
            if self.confirm is not None:
                try:
                    ok = await self.confirm(cmd, v)
                except Exception:
                    ok = False
            if ok:
                confirmed_removal = cmd.verb in TEXT_VERBS and v.reason.startswith("deletes")
                v.action, v.reason = "allow", v.reason + " (confirmed by user)"
            else:
                v.action, v.reason = "deny", v.reason + " (not confirmed)"
        elif v.action == "allow" and v.review and self.live and self.review is not None:
            # Not a question: the step runs unless the user cancels in time.
            try:
                go = await self.review(cmd, v)
            except asyncio.CancelledError:
                raise
            except Exception:
                go = True
            if not go:
                v.action, v.reason = "deny", v.reason + " (the user cancelled it in the review pause: do not try it again)"
        if v.action != "deny":
            self._observed = (cmd, self.plan.snapshot())
            self._before = (list(self.shell_line), self.shell_ok,
                            set(self.created) if cmd.verb in TEXT_VERBS else None)
            self.plan.observe(cmd)
            if cmd.verb == "open":
                self._apps_at_open = self.input_apps()
            if cmd.verb in TEXT_VERBS:
                # Before record_created forgets the paths this line deletes:
                # a line that removes only the AI's own files needs no question
                # at Return either.
                if self.own("".join([*self.shell_line, cmd.args["text"]])):
                    confirmed_removal = True
                self.record_created(cmd.args["text"])
                if self.types_into_shell():
                    text = cmd.args["text"]
                    if "\n" in text or "\r" in text:
                        # Its newlines pressed Return: only the last line is still open.
                        self.shell_line, self.shell_ok = [re.split(r"[\r\n]", text)[-1]], None
                    else:
                        # Never drop the start of the line: that is where `rm` stands.
                        self.shell_line = [*self.shell_line, text] if len(self.shell_line) < 50 else [
                            "".join(self.shell_line), text]
                        if confirmed_removal:
                            self.shell_ok = "".join(self.shell_line)
            else:
                self.track_shell_key(cmd)
            if cmd.verb == "hold":
                self.held.add(cmd.args["key"])
            elif cmd.verb == "release":
                if cmd.args["key"] == "all":
                    self.held.clear()
                else:
                    self.held.discard(cmd.args["key"])
        return v

    def track_shell_key(self, cmd: Command) -> None:
        """Keep `shell_line` the line as it stands in the shell after a key."""
        keys = self.pressed_key(cmd)
        if presses_return(keys) or set(keys) == {"control", "c"}:
            self.shell_line, self.shell_ok = [], None
        elif not keys or not self.types_into_shell():
            return
        elif ch := typed_char(keys):
            self.shell_line = ["".join(self.shell_line), ch]
        elif keys == ["delete"] and self.shell_line:  # backspace
            self.shell_line = ["".join(self.shell_line)[:-1]]

    def not_run(self, cmd: Command) -> None:
        """The executor rejected `cmd` (stale target, ...): nothing was typed
        or pressed, so the plan forgets it, unless a later command was
        observed since."""
        if self._observed is not None and self._observed[0] is cmd:
            self.plan.restore(self._observed[1])
            self.shell_line, self.shell_ok, created = self._before
            if created is not None:
                # Nothing was made or deleted either.
                self.forget_created(self.created - created)
                for p in created - self.created:
                    self.created.add(p)
            self._observed = None


async def terminal_confirm(cmd: Command, verdict: Verdict) -> bool:
    prompt = f"\n[confirm] {describe_command(cmd)}  ({verdict.reason}). Run it? [y/N] "
    try:
        answer = await asyncio.wait_for(asyncio.to_thread(input, prompt), timeout=60)
    except Exception:
        return False
    return answer.strip().lower() in {"y", "yes"}
