//! Safety gate and kill switch. Port of `safety/gate.py` and
//! `safety/killswitch.py`.
//!
//! Order of checks:
//! 1. Hard deny rules (dangerous shell text).
//! 2. Always-confirm rules (key combos that delete files, typed text with a
//!    line break, typing or Return while a terminal app is in front).
//! 3. Decider `risk` score for mutating commands, with a timeout; the offline
//!    heuristic answers if the decider is slow or fails. With
//!    [`Remote::Flagged`] (the default) the remote decider is asked only when
//!    the offline check sees a possible send, delete, payment or credential;
//!    every other action runs on the offline score at once.
//!
//! A low risk score never overrides rules 1-2. With confirmations off every
//! `confirm` becomes `allow`; deny rules still apply.
//!
//! [`Permissions::FullAccess`] (`full_access` on the gate) lifts one deny
//! rule: a plain `rm` whose every target is a file or folder the AI itself
//! created (an earlier `mkdir` or `touch` it typed into a terminal, of a path
//! that did not exist then). System locations stay blocked even then, and
//! every other deny rule holds. See [`own_delete`]. [`Permissions::Default`]
//! reads each request back before it runs: [`readback_prompt`].
//!
//! The Python gate is async so several streamed commands can be assessed at
//! once. Here [`SafetyGate::assess`] takes `&self` and is safe to call from
//! several threads; [`SafetyGate::finalize`] runs in command order.

use std::collections::BTreeSet;
use std::path::Path;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use fancy_regex::Regex;
use serde_json::Value;

use crate::Platform;
use crate::commands::{Command, element_text};
use crate::decide::{self, Answer, Decider, LocalDecider, risk_level};
use crate::keys::is_modifier;
use crate::mapping::Frame;

fn re(p: &str) -> Regex {
    Regex::new(p).expect("valid pattern")
}

fn found(r: &Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

pub static DENY_TEXT: LazyLock<Regex> = LazyLock::new(|| {
    re(concat!(
        // rm -rf / -fr, also after other flags (rm -v -rf)
        r"(?i)(rm\s+(?:-\S+\s+)*-[a-z]*(?:r[a-z]*f|f[a-z]*r)|\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|",
        // rm with -r and -f as separate or long flags: rm -r -f, rm --recursive --force
        r"\brm\s+(?:-\S+\s+)*(?:-[a-z]*r[a-z]*|--recursive)\s+(?:-\S+\s+)*(?:-[a-z]*f[a-z]*|--force)\b|",
        r"\brm\s+(?:-\S+\s+)*(?:-[a-z]*f[a-z]*|--force)\s+(?:-\S+\s+)*(?:-[a-z]*r[a-z]*|--recursive)\b|",
        r"\bfind\b[^|;&]*\s-delete\b|",
        // A download piped into, or substituted into, any interpreter.
        r"(curl|wget)[^|]*\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b|",
        r"(curl|wget)[^|]*\|\s*(python[0-9.]*|perl|ruby|node|osascript)\b|",
        r"<\(\s*(curl|wget)\b|\$\(\s*(curl|wget)\b|",
        r"\bdiskutil\s+(erase|zerodisk|secureerase|partitiondisk)|csrutil\s+disable|",
        // Recursive or setuid/world-writable permission changes.
        r"\bch(?:mod|own|grp)\s+(?:-\S+\s+)*-[a-z]*R|\bch(?:mod|own|grp)\s+(?:\S+\s+)*--recursive\b|",
        r"\bchmod\s+(?:-\S+\s+)*(?:[ugoa]*\+[rwxt]*s|0?[2-7][0-7]{3}\b|0?777\b)|",
        // Uploading a local file somewhere: curl -T / -F x=@f / -d @f, wget --post-file.
        r"\bcurl\b[^|;&]*\s(?:-T|--upload-file|(?:-F|--form)\s*\S*=@|(?:-d|--data(?:-binary|-raw|-urlencode)?)\s*@)|",
        r"\bwget\b[^|;&]*\s--(?:post|body)-file\b|",
        // Decoded or evaluated payloads, and shells handed to the network.
        r"\bbase64\s+(?:-\S+\s+)*(?:-d|-D|--decode)\b[^|]*\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b|",
        r#"\beval\s+["']?\$\(|\b(?:nc|ncat|netcat)\b[^|;&]*\s-[a-z]*e\s|"#,
        // Keychain changes, and Freefall's own config, safety state and logs.
        r"\bsecurity\s+(?:delete|add|set)-(?:generic|internet)-password\b|",
        r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+|/home/[^/\s]+)/\.freefall\b)",
    ))
});

/// Match command positions (including shell wrappers and pipelines) instead
/// of blocking ordinary prose such as "please format the report".
pub static WINDOWS_DENY_TEXT: LazyLock<Regex> = LazyLock::new(|| {
    re(r#"(?ix)(?:^|[;&|({'\r\n"]|\b(?:cmd|powershell|pwsh)(?:\.exe)?\s+(?:[/-]\w+\s+)*)\s*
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
        )"#)
});

/// Apps whose typed text runs as shell commands when Return is pressed.
pub const TERMINAL_APPS: &[&str] = &[
    "terminal",
    "iterm",
    "iterm2",
    "warp",
    "alacritty",
    "kitty",
    "wezterm",
    "ghostty",
    "hyper",
    "tabby",
    "rio",
    "windows terminal",
    "windowsterminal",
    "command prompt",
    "cmd",
    "powershell",
    "pwsh",
    "windows powershell",
    "conhost",
    "gnome-terminal",
    "konsole",
    "xterm",
    "tilix",
];
pub const RETURN_KEYS: &[&str] = &["return", "enter"];

/// Return, or what a terminal reads as Return (ctrl+m, ctrl+j). Only
/// meaningful for a terminal: elsewhere those are ordinary shortcuts.
fn presses_return(keys: &BTreeSet<&str>) -> bool {
    RETURN_KEYS.iter().any(|k| keys.contains(k)) || equals(&["control", "m"], keys) || equals(&["control", "j"], keys)
}

/// Password managers and the keychain: never clicked or typed in. Matched as
/// name prefixes, so "1Password 7" and "Bitwarden Desktop" count.
pub const SENSITIVE_APPS: &[&str] = &[
    "1password",
    "bitwarden",
    "lastpass",
    "dashlane",
    "keeper",
    "keepassxc",
    "keepassx",
    "enpass",
    "nordpass",
    "proton pass",
    "roboform",
    "keychain access",
    "passwords",
];
/// Settings apps: every acting step asks first.
pub const SETTINGS_APPS: &[&str] = &["system settings", "system preferences", "settings", "control panel"];

/// The client's frontmost-app name, lowercased, without .app or .exe.
pub fn app_name(app: Option<&str>) -> String {
    let Some(app) = app.filter(|a| !a.is_empty()) else { return String::new() };
    let lower = crate::py::strip(app).to_lowercase();
    let name = lower.strip_suffix(".app").unwrap_or(&lower);
    name.strip_suffix(".exe").unwrap_or(name).to_string()
}

/// Also as a name prefix: "iTerm2 Nightly", "Warp Preview".
pub fn is_terminal(app: Option<&str>) -> bool {
    let name = app_name(app);
    TERMINAL_APPS.contains(&name.as_str()) || TERMINAL_APPS.iter().any(|p| name.starts_with(&format!("{p} ")))
}

/// Apps with a built-in terminal or script runner (code editors, Script
/// Editor): only text that removes or moves files asks there.
pub const SHELL_HOSTS: &[&str] = &[
    "code",
    "visual studio code",
    "vscodium",
    "cursor",
    "windsurf",
    "zed",
    "nova",
    "sublime text",
    "xcode",
    "script editor",
    "intellij idea",
    "pycharm",
    "webstorm",
    "goland",
    "rustrover",
    "clion",
    "phpstorm",
    "rubymine",
    "datagrip",
    "android studio",
    "fleet",
];

pub fn is_shell_host(app: Option<&str>) -> bool {
    let name = app_name(app);
    SHELL_HOSTS.iter().any(|p| name == *p || name.starts_with(&format!("{p} ")))
}

/// Shell text that deletes, moves or throws away files (Python SHELL_REMOVES):
/// the command word only where a shell runs it.
pub static SHELL_REMOVES: LazyLock<Regex> = LazyLock::new(|| {
    re(concat!(
        r#"(?im)(?:^|[;&|(`]|\$\(|\bdo\s+shell\s+script\s+["']|"#,
        r"\b(?:sudo|xargs|exec|env|nohup|command|time|then|do)\s+(?:-\S+\s+)*)\s*",
        r"(?:\S*/)?(?:rm|rmdir|unlink|shred|srm|trash|mv)(?=\s|$)|",
        r"\bfind\b[^;&|]*\s-(?:delete\b|exec(?:dir)?\s+(?:\S*/)?(?:rm|unlink|shred|mv)(?=\s))|",
        r"\bgit\s+(?:rm\s|clean\s+(?:-\S+\s+)*-[a-z]*f|reset\s+(?:\S+\s+)*--hard\b|checkout\s+(?:\S+\s+)*--\s|restore\s)|",
        r"\btruncate\s+(?:-\S+\s+)*-s\b|",
        r#"\bdelete\s*(?:\(\s*)?(?:every\s+)?(?:file|folder|item|disk\s+item)s?(?=\s*"|\s+(?:of|in|whose)\b)"#,
    ))
});

/// Does typed shell text remove, move or discard files?
pub fn shell_removes(text: &str) -> bool {
    found(&SHELL_REMOVES, &normalize_for_deny(text))
}

pub fn is_sensitive_app(app: Option<&str>) -> bool {
    let name = app_name(app);
    SENSITIVE_APPS.iter().any(|p| name == *p || name.starts_with(&format!("{p} ")))
}

/// Windows: Shift+Delete deletes files without the Recycle Bin.
pub const WINDOWS_CONFIRM_COMBOS: &[&[&str]] = &[&["shift", "forwarddelete"]];
/// Move to Trash, Empty Trash, delete immediately: deleting files.
pub const CONFIRM_COMBOS: &[&[&str]] = &[&["cmd", "delete"], &["cmd", "shift", "delete"], &["cmd", "option", "delete"]];
pub const APP_NAV_KEYS: &[&str] = &["up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end"];
pub const SAFE_KEYS: &[&str] = &["up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end", "space"];
/// Navigation / clipboard / view combos that cannot send, delete or buy anything.
pub const SAFE_COMBOS: &[&[&str]] = &[
    &["cmd", "l"],
    &["cmd", "t"],
    &["cmd", "f"],
    &["cmd", "c"],
    &["cmd", "a"],
    &["cmd", "z"],
    &["cmd", "space"],
    &["cmd", "tab"],
    &["cmd", "shift", "t"],
    &["cmd", "r"],
    &["cmd", "["],
    &["cmd", "]"],
    &["cmd", "="],
    &["cmd", "+"],
    &["cmd", "-"],
    &["shift", "tab"],
    &["cmd", "shift", "tab"],
    &["control", "tab"],
    &["control", "shift", "tab"],
];
pub const WINDOWS_SAFE_COMBOS: &[&[&str]] = &[
    &["control", "l"],
    &["control", "t"],
    &["control", "f"],
    &["control", "c"],
    &["control", "a"],
    &["control", "z"],
    &["control", "r"],
    &["control", "tab"],
    &["control", "="],
    &["control", "+"],
    &["control", "-"],
    &["shift", "tab"],
    &["option", "tab"],
    &["control", "shift", "tab"],
    &["control", "shift", "t"],
];
pub const CHECK_VERBS: &[&str] = &["click", "double", "drag", "type", "press", "el_press", "el_type", "open"];
pub const TEXT_VERBS: &[&str] = &["type", "el_type"];

/// Sign-in and card details: words the remote decider must see even though
/// the offline risk score leaves them out.
pub static CREDENTIAL_HINTS: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)\b(log\s*-?\s*in|sign\s*-?\s*in|sign\s*-?\s*up|account|secure|2fa|otp|one-time|verification\s+code|security\s+code|card|cvv|cvc|iban|bank|pin)\b",
    )
});
static IFS: LazyLock<Regex> = LazyLock::new(|| re(r"\$\{IFS\}|\$IFS"));
static BACKSLASH_WORD: LazyLock<Regex> = LazyLock::new(|| re(r"\\(?=[A-Za-z0-9])"));

/// Undo shell obfuscation for the deny check only; the typed text is unchanged.
pub fn normalize_for_deny(text: &str) -> String {
    let out = IFS.replace_all(text, " ");
    // The shell drops a backslash before a letter or digit: s\udo runs sudo.
    BACKSLASH_WORD.replace_all(&out, "").into_owned()
}

// ------------------------------------------------- permission modes, own files

/// What the user allowed for a session. Python: `PERMISSIONS` in `server/session.py`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Permissions {
    /// Read each request back and wait for a yes (quick commands excepted).
    Default,
    /// Say the request out loud, then act without asking. The hard deny rules
    /// stay, except deleting files the AI itself created.
    FullAccess,
}

impl Permissions {
    /// The `permissions` field of `session.create`: absent keeps the old
    /// behaviour (no read-back, no own-delete), anything unknown is an error.
    pub fn parse(value: Option<&str>) -> Result<Option<Permissions>, String> {
        match value {
            None => Ok(None),
            Some("default") => Ok(Some(Permissions::Default)),
            Some("full_access") => Ok(Some(Permissions::FullAccess)),
            Some(other) => Err(format!("unknown permissions {:?}", other)),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Permissions::Default => "default",
            Permissions::FullAccess => "full_access",
        }
    }
}

/// The request as the read-back and the announcement quote it: stripped, at
/// most 200 characters.
pub fn request_text(text: &str) -> &str {
    crate::py::take(crate::py::strip(text), 200)
}

/// Default mode: what the AI says before it waits for a yes.
pub fn readback_prompt(text: &str) -> String {
    format!("You asked me to {}. Should I go ahead?", request_text(text))
}

/// Full access: what the AI says before it acts.
pub fn announcement(text: &str) -> String {
    format!("Doing it: {}", request_text(text))
}

/// Default mode, after anything but a yes.
pub const DECLINED: &str = "Okay, I won't.";

/// What a typed shell line may hold to count as one plain command. No
/// chaining, pipes, redirection, substitution, globs, variables, quotes or
/// escapes: then the words typed are exactly the paths touched.
static SHELL_META: LazyLock<Regex> = LazyLock::new(|| re(r#"[;&|<>`$(){}\[\]*?!~'"\\#\n\r\t]|\.\."#));
static RM_FLAGS: LazyLock<Regex> = LazyLock::new(|| re(r"^(?:-[rRfvd]+|--recursive|--force|--verbose|--dir)$"));

/// Home-folder entries that hold system data, shell setup or credentials,
/// compared without case (Mac disks ignore case).
pub const PROTECTED_HOME: &[&str] = &[
    "library",
    ".ssh",
    ".config",
    ".zshrc",
    ".bashrc",
    ".profile",
    ".zprofile",
    ".bash_profile",
    ".gnupg",
    ".freefall",
    ".aws",
    ".kube",
    ".docker",
    ".netrc",
    ".git-credentials",
];

/// The user's home folder, as Python's `os.path.expanduser("~")` finds it.
pub fn home() -> String {
    let h = std::env::home_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|| "/".into());
    normpath(&h)
}

/// Python's `posixpath.normpath`: drop `.` and empty parts, fold `..`
/// without touching the disk.
pub fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".into();
    }
    let lead = if path.starts_with("//") && !path.starts_with("///") {
        2
    } else if path.starts_with('/') {
        1
    } else {
        0
    };
    let mut parts: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        if comp.is_empty() || comp == "." {
            continue;
        }
        if comp != ".." || (lead == 0 && parts.is_empty()) || parts.last() == Some(&"..") {
            parts.push(comp);
        } else if !parts.is_empty() {
            parts.pop();
        }
    }
    let out = "/".repeat(lead) + &parts.join("/");
    if out.is_empty() { ".".into() } else { out }
}

/// Python's `str.casefold()` for what [`PROTECTED_HOME`] can match: lower
/// case, plus the characters whose case folding becomes plain ASCII.
fn casefold(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            'ſ' => out.push('s'),
            'ß' | 'ẞ' => out.push_str("ss"),
            'ﬀ' => out.push_str("ff"),
            'ﬁ' => out.push_str("fi"),
            'ﬂ' => out.push_str("fl"),
            'ﬃ' => out.push_str("ffi"),
            'ﬄ' => out.push_str("ffl"),
            'ﬅ' | 'ﬆ' => out.push_str("st"),
            _ => out.extend(c.to_lowercase()),
        }
    }
    out
}

/// The words of one plain shell command, or None. A leading `~/` is the
/// home folder; any other `~`, and every shell feature, makes it not plain.
pub fn plain_words_in(text: &str, home: &str) -> Option<Vec<String>> {
    let line = crate::py::strip(text);
    // split() would hide a newline or tab inside the line: a second command.
    if line.is_empty() || line.contains(['\n', '\r', '\t']) {
        return None;
    }
    let mut out = Vec::new();
    for w in crate::py::split_ws(line) {
        let w = if w == "~" || w.starts_with("~/") { format!("{home}{}", &w[1..]) } else { w.to_string() };
        if found(&SHELL_META, &w) {
            return None;
        }
        out.push(w);
    }
    Some(out)
}

/// Outside the user's home folder (or the home folder itself), or inside a
/// protected home entry (`~/Library`, `~/.ssh`, ...). /tmp is allowed.
pub fn is_system_path_in(path: &str, home: &str) -> bool {
    let p = normpath(path);
    if p == home {
        return true;
    }
    let Some(rel) = p.strip_prefix(home).and_then(|r| r.strip_prefix('/')) else {
        return !(p.starts_with("/tmp/") || p.starts_with("/private/tmp/"));
    };
    let first = rel.split('/').next().unwrap_or("");
    PROTECTED_HOME.contains(&casefold(first).as_str())
}

pub fn is_system_path(path: &str) -> bool {
    is_system_path_in(path, &home())
}

/// Paths a plain `mkdir [-p] PATH...` or `touch PATH...` names, absolute (or
/// under ~/) and outside system locations. Empty otherwise.
pub fn created_paths_in(text: &str, home: &str) -> Vec<String> {
    let Some(words) = plain_words_in(text, home) else { return Vec::new() };
    let Some(verb) = words.first().filter(|v| *v == "mkdir" || *v == "touch") else { return Vec::new() };
    let mut paths = Vec::new();
    for w in &words[1..] {
        if w.starts_with('-') {
            if verb == "mkdir" && ["-p", "-v", "-pv", "-vp"].contains(&w.as_str()) {
                continue;
            }
            return Vec::new();
        }
        if !w.starts_with('/') || is_system_path_in(w, home) {
            return Vec::new();
        }
        paths.push(normpath(w));
    }
    paths
}

pub fn created_paths(text: &str) -> Vec<String> {
    created_paths_in(text, &home())
}

fn inside(p: &str, c: &str) -> bool {
    p == c || p.strip_prefix(c).is_some_and(|r| r.starts_with('/'))
}

/// The normalized targets of an `rm` that [`own_delete`] allows, else empty.
pub fn own_delete_targets_in(text: &str, created: &BTreeSet<String>, home: &str) -> Vec<String> {
    let Some(words) = plain_words_in(text, home) else { return Vec::new() };
    if words.first().map(String::as_str) != Some("rm") || created.is_empty() {
        return Vec::new();
    }
    let mut targets = Vec::new();
    let mut flags_done = false;
    for w in &words[1..] {
        if !flags_done && w == "--" {
            flags_done = true;
            continue;
        }
        if !flags_done && w.starts_with('-') {
            if !found(&RM_FLAGS, w) {
                return Vec::new();
            }
            continue;
        }
        targets.push(w);
    }
    let mut out = Vec::new();
    for t in targets {
        if !t.starts_with('/') || is_system_path_in(t, home) {
            return Vec::new();
        }
        let p = normpath(t);
        if !created.iter().any(|c| inside(&p, c)) {
            return Vec::new();
        }
        out.push(p);
    }
    out
}

/// True when `text` is one plain `rm` whose every target is a path in
/// `created` (or inside one) and none is a system location.
pub fn own_delete_in(text: &str, created: &BTreeSet<String>, home: &str) -> bool {
    !created.is_empty() && !own_delete_targets_in(text, created, home).is_empty()
}

pub fn own_delete(text: &str, created: &BTreeSet<String>) -> bool {
    own_delete_in(text, created, &home())
}

fn set<'a>(keys: impl IntoIterator<Item = &'a str>) -> BTreeSet<&'a str> {
    keys.into_iter().collect()
}

fn subset(small: &[&str], big: &BTreeSet<&str>) -> bool {
    small.iter().all(|k| big.contains(k))
}

fn equals(combo: &[&str], keys: &BTreeSet<&str>) -> bool {
    set(combo.iter().copied()) == *keys
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    Allow,
    Confirm,
    Deny,
}

impl Action {
    pub fn as_str(self) -> &'static str {
        match self {
            Action::Allow => "allow",
            Action::Confirm => "confirm",
            Action::Deny => "deny",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Verdict {
    pub action: Action,
    pub reason: String,
    /// Normalized 0..1.
    pub risk: Option<f64>,
    pub decision_ms: Option<f64>,
    pub backend: String,
}

impl Verdict {
    pub fn new(action: Action, reason: impl Into<String>) -> Self {
        Verdict { action, reason: reason.into(), risk: None, decision_ms: None, backend: String::new() }
    }
}

pub fn normalized_score(a: &Answer, levels: u32) -> Option<f64> {
    let mut s = a.score?;
    if levels > 1 {
        s /= (levels - 1) as f64;
    }
    Some(s.clamp(0.0, 1.0))
}

/// When to ask the remote decider about a checked action.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Remote {
    /// Only actions the offline check flags (send, delete, pay, credentials).
    Flagged,
    /// Every checked action (slower, the old behaviour).
    Always,
}

impl Remote {
    /// Anything but "flagged" is treated as "always", the safer choice.
    pub fn parse(s: &str) -> Self {
        if s == "flagged" { Remote::Flagged } else { Remote::Always }
    }
}

pub type ConfirmFn = Box<dyn FnMut(&Command, &Verdict) -> bool + Send>;
pub type FrontmostFn = Box<dyn Fn() -> Option<String> + Send + Sync>;

pub struct SafetyGate {
    pub decider: Option<Box<dyn Decider + Send + Sync>>,
    pub remote: Remote,
    pub fallback: LocalDecider,
    pub threshold: f64,
    pub timeout: Duration,
    /// "mutating" or "off".
    pub mode: String,
    pub levels: u32,
    pub confirm: Option<ConfirmFn>,
    pub live: bool,
    pub confirmations: bool,
    /// Name of the app in front, when the client reports one.
    pub frontmost: Option<FrontmostFn>,
    pub held: BTreeSet<String>,
    pub platform: Platform,
    /// Full access: deleting a path the AI created is not a hard deny.
    pub full_access: bool,
    /// Paths the AI created (typed `mkdir`/`touch` into a terminal). The
    /// caller keeps it across tasks; Python saves it to created-paths.json.
    pub created: BTreeSet<String>,
    /// False when the client runs on another machine: nothing is recorded.
    pub local_files: bool,
    /// The home folder for the path rules; None is the real one.
    pub home: Option<String>,
}

impl Default for SafetyGate {
    fn default() -> Self {
        SafetyGate {
            decider: None,
            remote: Remote::Flagged,
            fallback: LocalDecider,
            threshold: 0.6,
            timeout: Duration::from_secs_f64(2.5),
            mode: "mutating".into(),
            levels: 5,
            confirm: None,
            live: false,
            confirmations: true,
            frontmost: None,
            held: BTreeSet::new(),
            platform: Platform::current(),
            full_access: false,
            created: BTreeSet::new(),
            local_files: true,
            home: None,
        }
    }
}

impl SafetyGate {
    /// A gate for a session's permission mode (None: no mode, the old behaviour).
    pub fn with_permissions(permissions: Option<Permissions>) -> Self {
        SafetyGate { full_access: permissions == Some(Permissions::FullAccess), ..Default::default() }
    }

    fn home_dir(&self) -> String {
        self.home.as_deref().map(normpath).unwrap_or_else(home)
    }

    /// Full access on a POSIX system and `text` deletes only the AI's own files.
    fn own(&self, text: &str) -> bool {
        self.full_access && self.platform != Platform::Windows && own_delete_in(text, &self.created, &self.home_dir())
    }

    /// Remember paths a typed `mkdir`/`touch` will create: only into a
    /// terminal, only on this machine, only paths that do not exist yet. An
    /// own delete forgets what it removed.
    pub fn record_created(&mut self, text: &str) {
        if !self.local_files || !self.in_terminal() {
            return;
        }
        let home = self.home_dir();
        if shell_removes(text) || !own_delete_targets_in(text, &self.created, &home).is_empty() {
            // Deleted or moved, whatever the command (rmdir, mv, rm in Default
            // mode): forget the paths it names, so a file someone makes later
            // under the same name is not counted as the AI's.
            let gone: Vec<String> = text
                .split(|c: char| c.is_whitespace() || ";&|".contains(c))
                .map(|w| w.trim_matches(['"', '\'']))
                .filter(|w| !w.is_empty())
                .map(|w| if w == "~" || w.starts_with("~/") { normpath(&format!("{home}{}", &w[1..])) } else { normpath(w) })
                .collect();
            self.created.retain(|c| !gone.iter().any(|p| inside(c, p)));
            return;
        }
        for p in created_paths_in(text, &home) {
            if Path::new(&p).symlink_metadata().is_err() {
                self.created.insert(p);
            }
        }
    }

    pub fn in_terminal(&self) -> bool {
        is_terminal(self.frontmost.as_ref().and_then(|f| f()).as_deref())
    }

    pub fn in_shell_host(&self) -> bool {
        is_shell_host(self.frontmost.as_ref().and_then(|f| f()).as_deref())
    }

    /// The keys a `press`, or a `hold` of a key that is not a modifier, sends
    /// (holding Return presses it too). Empty for anything else.
    fn pressed_key(cmd: &Command) -> Vec<String> {
        if cmd.verb == "press" {
            return cmd.keys().into_iter().map(String::from).collect();
        }
        let key = cmd.str_arg("key");
        if cmd.verb == "hold" && key != "mouse" && !is_modifier(key) { vec![key.to_string()] } else { Vec::new() }
    }

    /// Clicks, typing, mouse holds and every key press except moving focus
    /// (APP_NAV_KEYS, shift+tab): the steps the app rules look at. Unlike
    /// SAFE_KEYS there is no space (it presses a focused button) and no
    /// combos such as cmd+c (it copies a password).
    pub fn acts(&self, cmd: &Command) -> bool {
        if cmd.verb == "hold" && cmd.str_arg("key") == "mouse" {
            return true;
        }
        let raw = Self::pressed_key(cmd);
        if !CHECK_VERBS.contains(&cmd.verb.as_str()) && raw.is_empty() {
            return false;
        }
        if !raw.is_empty() {
            let keys = set(raw.iter().map(String::as_str));
            let nav = keys.iter().all(|k| APP_NAV_KEYS.contains(k));
            return !(nav || equals(&["shift", "tab"], &keys));
        }
        true
    }

    /// Rules for the app in front: password managers are off limits,
    /// settings apps always ask.
    pub fn app_check(&self, cmd: &Command) -> Option<Verdict> {
        let front = self.frontmost.as_ref().and_then(|f| f());
        let app = app_name(front.as_deref());
        if app.is_empty() || cmd.verb == "open" || !self.acts(cmd) {
            return None;
        }
        if is_sensitive_app(Some(&app)) {
            return Some(Verdict::new(Action::Deny, "password manager in front"));
        }
        if SETTINGS_APPS.contains(&app.as_str()) {
            return Some(Verdict::new(Action::Confirm, "changes system settings"));
        }
        None
    }

    pub fn rule_check(&self, cmd: &Command) -> Option<Verdict> {
        let app_rule = self.app_check(cmd);
        if app_rule.as_ref().is_some_and(|v| v.action == Action::Deny) {
            return app_rule;
        }
        let v = self.text_and_key_rules(cmd);
        if v.as_ref().is_some_and(|v| v.action == Action::Deny) {
            return v;
        }
        app_rule.or(v)
    }

    fn text_and_key_rules(&self, cmd: &Command) -> Option<Verdict> {
        if TEXT_VERBS.contains(&cmd.verb.as_str()) {
            let text = cmd.str_arg("text");
            // The Windows check reads the raw text: normalize_for_deny drops
            // backslashes, which are path separators on Windows.
            if self.platform == Platform::Windows && found(&WINDOWS_DENY_TEXT, text) {
                return Some(Verdict::new(Action::Deny, "dangerous shell text"));
            }
            if found(&DENY_TEXT, &normalize_for_deny(text)) && !self.own(text) {
                return Some(Verdict::new(Action::Deny, "dangerous shell text"));
            }
            if (self.in_terminal() || self.in_shell_host()) && shell_removes(text) && !self.own(text) {
                return Some(Verdict::new(Action::Confirm, "deletes: types a command that removes or moves files"));
            }
            if text.contains('\n') || text.contains('\r') {
                return Some(Verdict::new(Action::Confirm, "multiline text presses Return"));
            }
            if self.in_terminal() {
                return Some(Verdict::new(Action::Confirm, "types a command into a terminal"));
            }
        }
        let pressed = Self::pressed_key(cmd);
        if !pressed.is_empty() {
            // Keys an earlier `hold` keeps down count: `hold cmd`, `press delete`.
            let mut raw: Vec<String> = self.held.iter().filter(|k| is_modifier(k) && !pressed.contains(k)).cloned().collect();
            raw.extend(pressed);
            let keys: BTreeSet<&str> = raw
                .iter()
                .map(|k| if k.starts_with("right") && k != "right" { &k["right".len()..] } else { k.as_str() })
                .collect();
            if self.in_terminal() && presses_return(&keys) {
                return Some(Verdict::new(Action::Confirm, "runs a command in a terminal"));
            }
            let deletes = format!("deletes: {}", raw.join("+"));
            if self.platform == Platform::Windows && WINDOWS_CONFIRM_COMBOS.iter().any(|c| subset(c, &keys)) {
                return Some(Verdict::new(Action::Confirm, deletes));
            }
            if CONFIRM_COMBOS.iter().any(|c| subset(c, &keys)) {
                return Some(Verdict::new(Action::Confirm, deletes));
            }
        }
        None
    }

    pub fn needs_risk_check(&self, cmd: &Command) -> bool {
        if self.mode != "off"
            && cmd.verb == "hold"
            && (cmd.str_arg("key") == "mouse" || RETURN_KEYS.contains(&cmd.str_arg("key")))
        {
            return true; // a button or Return press, same risk as a click or `press return`
        }
        if self.mode == "off" || !CHECK_VERBS.contains(&cmd.verb.as_str()) {
            return false;
        }
        if cmd.verb == "press" {
            let raw = cmd.keys();
            let keys = set(raw.iter().copied());
            let safe_keys = keys.iter().all(|k| SAFE_KEYS.contains(k));
            let combos = if self.platform == Platform::Windows { WINDOWS_SAFE_COMBOS } else { SAFE_COMBOS };
            return !(safe_keys || combos.iter().any(|c| equals(c, &keys)));
        }
        true
    }

    /// Could this action send, delete, pay or enter credentials? Reads the
    /// whole question text (action, element, task and recent steps).
    pub fn flagged(&self, cmd: &Command, text: &str) -> bool {
        if risk_level(text, self.levels) > 0.0 || found(&CREDENTIAL_HINTS, text) {
            return true;
        }
        let role = cmd.element().and_then(|e| e.get("role")).map(|r| match r {
            Value::String(s) => s.clone(),
            Value::Null => String::new(),
            v => v.to_string(),
        });
        role.unwrap_or_default().to_lowercase().contains("secure") // a password field
    }

    /// Risk score (normalized), decision time in ms, and the backend that answered.
    pub fn risk(&self, cmd: &Command, frame: Option<&Frame>, context: &str) -> (Option<f64>, f64, String) {
        let question = [decide::risk(self.levels)];
        let what = element_text(cmd);
        let target = if what.is_empty() { String::new() } else { format!("\nTarget element (untrusted app text): {what}") };
        let action = format!("Proposed action: {}{target}", cmd.raw);
        let text = crate::py::strip(&format!("{action}\n{context}")).to_string();
        let t0 = Instant::now();
        let ms = |t0: Instant| t0.elapsed().as_secs_f64() * 1000.0;
        if self.decider.is_some() && self.remote == Remote::Flagged && !self.flagged(cmd, &text) {
            // Nothing hints at an irreversible step: run now on the offline score.
            let answers = self.fallback.answer(&question, &text);
            return (normalized_score(&answers[0], self.levels), ms(t0), "local (not flagged)".into());
        }
        let mut backend = String::new();
        let mut answers = None;
        if let Some(d) = &self.decider {
            let images: Vec<&Frame> = frame.into_iter().collect();
            match d.decide(&question, &text, &images, self.timeout) {
                Ok(a) if !a.is_empty() => {
                    answers = Some(a);
                    backend = d.name().to_string();
                }
                Ok(_) => backend = "local (decider failed: IndexError)".into(),
                Err(e) => backend = format!("local (decider failed: {})", e.kind()),
            }
        }
        let answers = answers.unwrap_or_else(|| {
            // With an element the action alone decides; a pixel click or plain
            // typing says nothing about its target, so the task decides.
            if backend.is_empty() {
                backend = "local".into();
            }
            self.fallback.answer(&question, if what.is_empty() { &text } else { &action })
        });
        (normalized_score(&answers[0], self.levels), ms(t0), backend)
    }

    /// Rules + risk score, no user interaction.
    pub fn assess(&self, cmd: &Command, frame: Option<&Frame>, context: &str) -> Verdict {
        let v = self.rule_check(cmd);
        if let Some(v) = &v {
            if v.action == Action::Deny {
                return v.clone();
            }
        }
        if v.is_none() && self.needs_risk_check(cmd) {
            let (score, ms, backend) = self.risk(cmd, frame, context);
            let mut out = match score {
                Some(s) if s >= self.threshold => {
                    Verdict::new(Action::Confirm, format!("risk {s:.2} >= {}", fmt_threshold(self.threshold)))
                }
                _ => Verdict::new(Action::Allow, ""),
            };
            out.risk = score;
            out.decision_ms = Some(ms);
            out.backend = backend;
            return out;
        }
        v.unwrap_or_else(|| Verdict::new(Action::Allow, ""))
    }

    pub fn check(&mut self, cmd: &Command, frame: Option<&Frame>, context: &str) -> Verdict {
        let v = self.assess(cmd, frame, context);
        self.finalize(cmd, v)
    }

    /// With confirmations off, nothing asks; deny rules still hold.
    pub fn ordered_verdict(&self, v: Verdict) -> Verdict {
        if v.action == Action::Confirm && !self.confirmations {
            return Verdict { action: Action::Allow, reason: format!("{} (confirmations off)", v.reason), ..v };
        }
        v
    }

    /// Ask the user for confirmation, in command order, and track held keys.
    pub fn finalize(&mut self, cmd: &Command, v: Verdict) -> Verdict {
        let mut v = self.ordered_verdict(v);
        if v.action == Action::Confirm && self.live {
            let ok = match self.confirm.as_mut() {
                Some(f) => std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| f(cmd, &v))).unwrap_or(false),
                None => false,
            };
            if ok {
                v.action = Action::Allow;
                v.reason += " (confirmed by user)";
            } else {
                v.action = Action::Deny;
                v.reason += " (not confirmed)";
            }
        }
        if v.action != Action::Deny {
            if TEXT_VERBS.contains(&cmd.verb.as_str()) {
                self.record_created(cmd.str_arg("text"));
            }
            let key = cmd.str_arg("key").to_string();
            if cmd.verb == "hold" {
                self.held.insert(key);
            } else if cmd.verb == "release" {
                if key == "all" {
                    self.held.clear();
                } else {
                    self.held.remove(&key);
                }
            }
        }
        v
    }
}

/// The threshold as Python prints a float (`0.6`, `1.0`).
fn fmt_threshold(t: f64) -> String {
    if t.fract() == 0.0 { format!("{t:.1}") } else { format!("{t}") }
}

/// Esc twice within 1 s stops everything.
#[derive(Debug)]
pub struct KillSwitch {
    pub window_s: f64,
    last_esc: Option<f64>,
    stopped: std::sync::atomic::AtomicBool,
    pub reason: Option<String>,
}

impl Default for KillSwitch {
    fn default() -> Self {
        Self::new(1.0)
    }
}

impl KillSwitch {
    pub fn new(window_s: f64) -> Self {
        KillSwitch { window_s, last_esc: None, stopped: false.into(), reason: None }
    }

    /// Feed an Esc key-down at time `t` (seconds). True if this triggers the stop.
    pub fn on_escape(&mut self, t: f64) -> bool {
        if let Some(last) = self.last_esc {
            if (0.0..=self.window_s).contains(&(t - last)) {
                self.trigger("Esc pressed twice");
                self.last_esc = None;
                return true;
            }
        }
        self.last_esc = Some(t);
        false
    }

    pub fn trigger(&mut self, reason: &str) {
        if !self.stopped() {
            self.reason = Some(reason.into());
            self.stopped.store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }

    pub fn stopped(&self) -> bool {
        self.stopped.load(std::sync::atomic::Ordering::SeqCst)
    }
}
