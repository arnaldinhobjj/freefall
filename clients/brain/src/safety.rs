//! Safety gate and kill switch. Port of `safety/gate.py`,
//! `safety/plan.py` and `safety/killswitch.py`.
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
//! 4. The plan so far, in command order: [`SafetyGate::plan_check`].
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
use crate::decide::{self, Answer, Decider, LocalDecider, icase_view, risk_level};
use crate::keys::is_modifier;
use crate::mapping::Frame;

fn re(p: &str) -> Regex {
    Regex::new(p).expect("valid pattern")
}

fn found(r: &Regex, s: &str) -> bool {
    // An error (the engine gave up on the text) counts as a match: every
    // pattern here that can fail looks for something to refuse or ask about.
    r.is_match(s).unwrap_or(true)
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
///
/// Python looks ahead for the end of the command word. Nothing follows that
/// part, so taking the character finds the same texts, and without a look
/// ahead there is no backtracking limit that a long text could run into.
pub static WINDOWS_DENY_TEXT: LazyLock<Regex> = LazyLock::new(|| {
    re(r#"(?ix)(?:^|[;&|({'\r\n"]|\b(?:cmd|powershell|pwsh)(?:\.exe)?\s+(?:[/-]\w+\s+)*)\s*
        @?(?:(?:[a-z]:)?[\\/\w.-]*[\\/])?
        (?:
            (?:del|erase|rd|rmdir|deltree|diskpart|shutdown|taskkill|bcdedit|cipher\s+/w|
               remove-item|ri|rm|clear-disk|initialize-disk|format-volume|remove-partition|
               remove-volume|stop-computer|restart-computer|stop-process|invoke-expression|iex)
               (?:\.exe)?(?:[\s/;"']|$)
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
    found(&SHELL_REMOVES, &icase_view(&normalize_for_deny(text)))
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

/// Does typed text match a deny rule of this platform, as Python's `re` reads it?
fn denied(platform: Platform, text: &str) -> bool {
    // The Windows check reads the raw text: normalize_for_deny drops
    // backslashes, which are path separators on Windows.
    (platform == Platform::Windows && found(&WINDOWS_DENY_TEXT, &icase_view(text)))
        || found(&DENY_TEXT, &icase_view(&normalize_for_deny(text)))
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

/// Python's `shlex.split`; `None` when a quote is still open.
fn shell_words(s: &str) -> Option<Vec<String>> {
    let (mut out, mut word, mut quote) = (Vec::new(), None::<String>, None::<char>);
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        match (quote, c) {
            (Some(q), _) if c == q => quote = None,
            (Some('"'), '\\') => {
                let next = chars.next()?;
                let w = word.get_or_insert_default();
                if !matches!(next, '"' | '\\') {
                    w.push('\\');
                }
                w.push(next);
            }
            (Some(_), _) => word.get_or_insert_default().push(c),
            (None, '"' | '\'') => {
                quote = Some(c);
                word.get_or_insert_default();
            }
            (None, '\\') => word.get_or_insert_default().push(chars.next()?),
            (None, ' ' | '\t' | '\r' | '\n') => out.extend(word.take()),
            (None, _) => word.get_or_insert_default().push(c),
        }
    }
    out.extend(word);
    if quote.is_some() { None } else { Some(out) }
}

/// The absolute paths typed shell text deletes (rm, rmdir, ...) or moves away
/// (the sources of mv), normalized. Other paths it names stay.
pub fn removed_paths_in(text: &str, home: &str) -> Vec<String> {
    let mut out = Vec::new();
    for part in text.split([';', '&', '|', '\n', '\r']) {
        let words = shell_words(part).unwrap_or_else(|| crate::py::split_ws(part).into_iter().map(String::from).collect());
        let mut words = words.iter().map(String::as_str);
        let first = words.find(|w| !["sudo", "exec", "env", "nohup", "command", "time", "then", "do"].contains(w));
        let verb = first.map_or("", |w| w.rsplit('/').next().unwrap_or(w));
        if !["rm", "rmdir", "unlink", "shred", "srm", "trash", "mv"].contains(&verb) {
            continue;
        }
        let args: Vec<&str> = words.collect();
        let mut paths: Vec<&str> = args.iter().filter(|w| !w.starts_with('-')).copied().collect();
        if verb == "mv" && !args.contains(&"-t") {
            paths.pop(); // the last one is where they go
        }
        out.extend(
            paths
                .iter()
                .map(|p| if *p == "~" || p.starts_with("~/") { normpath(&format!("{home}{}", &p[1..])) } else { normpath(p) }),
        );
    }
    out.retain(|p| p.starts_with('/'));
    out
}

/// Is `root` or any part of `p` below it a symlink now? A link the AI made
/// inside its own folder can point anywhere (`rm -rf mine/docs/` follows
/// `docs` to its target), so such a path is not its own to delete.
fn links_below(root: &str, p: &str) -> bool {
    let mut cur = Path::new(root).to_path_buf();
    if cur.is_symlink() {
        return true;
    }
    p[root.len()..].split('/').filter(|x| !x.is_empty()).any(|part| {
        cur.push(part);
        cur.is_symlink()
    })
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
        // Sorted, so the outermost created folder comes first.
        if created.iter().find(|c| inside(&p, c)).is_none_or(|root| links_below(root, &p)) {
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
    if s.is_nan() {
        return Some(1.0); // as Python's min(1.0, nan): a score that is no number asks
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

/// A whole typed line that removes files, at the Return that runs it.
pub const LINE_REMOVES: &str = "deletes: runs a typed line that removes or moves files";

const SELECT_ALL: &[&[&str]] = &[&["cmd", "a"], &["control", "a"]];
const ERASE_KEYS: &[&str] = &["delete", "backspace", "forwarddelete"];
const BREAK_KEYS: &[&str] = &["return", "enter", "escape", "tab"];
/// Commands that move focus away from the line being typed.
const FOCUS_VERBS: &[&str] = &["click", "double", "drag", "el_press", "el_focus", "open"];

/// The keys a `press`, or a `hold` of a key that is not a modifier, sends:
/// `held` modifiers (an earlier `hold cmd`) first. Empty for anything else.
fn pressed_keys(cmd: &Command, held: &BTreeSet<String>) -> Vec<String> {
    let key = cmd.str_arg("key");
    let keys: Vec<String> = match cmd.verb.as_str() {
        "press" => cmd.keys().into_iter().map(String::from).collect(),
        "hold" if key != "mouse" && !is_modifier(key) => vec![key.to_string()],
        _ => return Vec::new(),
    };
    held.iter().filter(|k| is_modifier(k) && !keys.contains(k)).cloned().chain(keys.iter().cloned()).collect()
}

/// The character these keys type (space, r, shift+r); `None` for a shortcut
/// or a key that types nothing.
fn typed_char(keys: &BTreeSet<&str>) -> Option<char> {
    let mut main = keys.iter().filter(|k| **k != "shift");
    let (Some(key), None) = (main.next(), main.next()) else { return None };
    if *key == "space" {
        return Some(' ');
    }
    let mut chars = key.chars();
    let (Some(c), None) = (chars.next(), chars.next()) else { return None };
    Some(if keys.contains("shift") { c.to_ascii_uppercase() } else { c })
}

fn last_line(text: &str) -> &str {
    text.rsplit(['\n', '\r']).next().unwrap_or("")
}

/// What the commands of this task that ran so far add up to. Port of the
/// state in `safety/plan.py`; [`SafetyGate::plan_check`] holds its rules.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct PlanState {
    /// Text typed since the last line break or focus change.
    pub typed: String,
    pub opened_terminal: bool,
    pub selected_all: bool,
    /// Modifiers an earlier `hold` keeps down.
    pub held: BTreeSet<String>,
    /// The same line with the caret followed inside it. `typed` stays as it
    /// is: some apps ignore those keys.
    pub line: LineEdit,
}

/// A line being typed, with the caret followed through left, right, home,
/// end and ctrl+a/e/b/f/d.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct LineEdit {
    pub text: Vec<char>,
    pub caret: usize,
    /// Changed somewhere before its end.
    pub edited: bool,
}

impl PlanState {
    /// What Return runs, and the line after `cmd`. The first is empty unless
    /// `cmd` presses Return on a line edited in the middle: any other line is
    /// judged as it is typed.
    fn edit(&self, cmd: &Command) -> (String, LineEdit) {
        let LineEdit { text: line, caret: at, edited } = &self.line;
        let (at, edited, end) = (*at, *edited, line.len());
        let moved = |caret: usize| (String::new(), LineEdit { caret, ..self.line.clone() });
        let pressed = pressed_keys(cmd, &self.held);
        let keys = plain_keys(&pressed);
        let text: Vec<char> =
            if cmd.verb == "type" { cmd.str_arg("text").chars().collect() } else { typed_char(&keys).into_iter().collect() };
        if !text.is_empty() {
            let edited = edited || at < end;
            let (before, after) = ([&line[..at], &text].concat(), &line[at..]);
            let cut = before.iter().rposition(|c| matches!(c, '\n' | '\r')).map_or(0, |i| i + 1);
            if cut > 0 {
                // The line break pressed Return on the whole line.
                let ran = if edited { before[..cut].iter().chain(after).collect() } else { String::new() };
                return (ran, LineEdit { text: before[cut..].to_vec(), caret: before.len() - cut, edited: false });
            }
            return (String::new(), LineEdit { caret: before.len(), text: [&before, after].concat(), edited });
        }
        let is = |some: &[&[&str]]| some.iter().any(|k| equals(k, &keys));
        if keys.is_empty() {
            return match cmd.verb.as_str() {
                "el_type" => {
                    let text: Vec<char> = last_line(cmd.str_arg("text")).chars().collect();
                    (String::new(), LineEdit { caret: text.len(), text, edited: false })
                }
                v if FOCUS_VERBS.contains(&v) => Default::default(),
                _ => moved(at),
            };
        }
        if presses_return(&keys) {
            return (if edited { line.iter().collect() } else { String::new() }, LineEdit::default());
        }
        let without = |i: usize, caret: usize| {
            let mut text = line.clone();
            if i < end {
                text.remove(i);
            }
            (String::new(), LineEdit { text, caret, edited: edited || at < end })
        };
        if is(&[&["left"], &["control", "b"]]) {
            moved(at.saturating_sub(1))
        } else if is(&[&["right"], &["control", "f"]]) {
            moved(end.min(at + 1))
        } else if is(&[&["home"], &["control", "a"]]) {
            moved(0)
        } else if is(&[&["end"], &["control", "e"]]) {
            moved(end)
        } else if is(&[&["delete"]]) {
            if at == 0 { without(end, 0) } else { without(at - 1, at - 1) }
        } else if is(&[&["forwarddelete"], &["control", "d"]]) {
            without(at, at)
        } else {
            Default::default() // history, completion, another shortcut: no longer known
        }
    }

    /// The line `cmd` runs with Return, when it was edited in the middle.
    fn runs_edited(&self, cmd: &Command) -> String {
        self.edit(cmd).0
    }

    /// Take in a command that runs, in command order.
    pub fn observe(&mut self, cmd: &Command) {
        self.line = self.edit(cmd).1;
        let pressed = pressed_keys(cmd, &self.held);
        let key = cmd.str_arg("key");
        match cmd.verb.as_str() {
            "open" => {
                self.opened_terminal = is_terminal(Some(cmd.str_arg("text")));
                self.typed.clear();
                self.selected_all = false;
            }
            "type" => {
                self.typed = last_line(&format!("{}{}", self.typed, cmd.str_arg("text"))).to_string();
                self.selected_all = false;
            }
            _ if !pressed.is_empty() => {
                let keys = plain_keys(&pressed);
                self.selected_all = SELECT_ALL.iter().any(|c| equals(c, &keys));
                if self.selected_all {
                    self.typed.clear();
                } else if let Some(c) = typed_char(&keys) {
                    self.typed.push(c);
                } else if overlaps(BREAK_KEYS, &keys) {
                    self.typed.clear();
                } else if overlaps(&["backspace", "delete"], &keys) && !self.typed.is_empty() {
                    self.typed.pop();
                } else if keys.len() > 1 {
                    self.typed.clear(); // a shortcut: the line may have changed
                }
            }
            "hold" if is_modifier(key) => {
                self.held.insert(key.to_string());
            }
            "release" if key == "all" => self.held.clear(),
            "release" => {
                self.held.remove(key);
            }
            "el_type" => {
                // Into another field, but a `type` after it goes on in the same one.
                self.typed = last_line(cmd.str_arg("text")).to_string();
                self.selected_all = false;
            }
            v if FOCUS_VERBS.contains(&v) => {
                self.typed.clear();
                self.selected_all = false;
            }
            _ => {}
        }
    }
}

/// The line typed into a terminal or editor since the last Return.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ShellLine {
    pub text: String,
    /// That line as it stood when the user confirmed a removal typed into it.
    pub confirmed: Option<String>,
}

/// The last command observed and the state before it ([`SafetyGate::not_run`]).
#[derive(Clone, Debug)]
pub struct Observed {
    cmd: Command,
    plan: PlanState,
    shell: ShellLine,
    /// Only for a command that types text.
    created: Option<BTreeSet<String>>,
}

/// Key names with the right-hand modifiers read as the plain ones.
fn plain_keys(keys: &[String]) -> BTreeSet<&str> {
    keys.iter().map(|k| k.strip_prefix("right").filter(|rest| !rest.is_empty()).unwrap_or(k)).collect()
}

fn overlaps(some: &[&str], keys: &BTreeSet<&str>) -> bool {
    some.iter().any(|k| keys.contains(k))
}

/// Python's `str.splitlines()`, up to empty lines.
fn split_lines(s: &str) -> impl Iterator<Item = &str> {
    s.split(['\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}'])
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
    /// The session's target app, when it has one: Background mode sends
    /// input there even while another app is in front.
    pub target_app: Option<FrontmostFn>,
    /// The user's own lists: no acting step in a blocked app, and with an
    /// allow list none outside it.
    pub blocked_apps: Vec<String>,
    pub allowed_apps: Vec<String>,
    /// Set by the caller when screen text reads like orders to the AI: every
    /// acting step asks from then on.
    pub suspicious: bool,
    /// The commands of this task so far, for [`SafetyGate::plan_check`].
    pub plan: PlanState,
    pub observed: Option<Observed>,
    /// Text typed into a terminal or editor since the last Return.
    pub shell: ShellLine,
    /// The apps input could reach when `open "..."` last ran.
    pub apps_at_open: Vec<String>,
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
            target_app: None,
            blocked_apps: Vec::new(),
            allowed_apps: Vec::new(),
            suspicious: false,
            plan: PlanState::default(),
            observed: None,
            shell: ShellLine::default(),
            apps_at_open: Vec::new(),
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
        // Every app the text could reach: with Terminal in front but Notes as
        // the Background target, nothing is created.
        let apps = self.input_apps();
        if !self.local_files || apps.is_empty() || !apps.iter().all(|a| is_terminal(Some(a))) {
            return;
        }
        let home = self.home_dir();
        let mut gone = removed_paths_in(&format!("{}{text}", self.shell.text), &home);
        gone.extend(removed_paths_in(text, &home));
        if !self.created.is_empty() && !gone.is_empty() {
            // Deleted or moved away, in either permission mode: forget them, so
            // a file someone makes later under the same name is not the AI's.
            self.created.retain(|c| !gone.iter().any(|p| inside(c, p)));
            return;
        }
        for p in created_paths_in(text, &home) {
            if Path::new(&p).symlink_metadata().is_err() {
                self.created.insert(p);
            }
        }
    }

    /// A terminal is in front, or is the app Background input goes to.
    pub fn in_terminal(&self) -> bool {
        self.input_apps().iter().any(|a| is_terminal(Some(a)))
    }

    pub fn in_shell_host(&self) -> bool {
        self.input_apps().iter().any(|a| is_shell_host(Some(a)))
    }

    /// Typed text may run as a command: a terminal, an editor with one, or a
    /// terminal this plan opened that the client does not report yet.
    fn types_into_shell(&self) -> bool {
        self.in_terminal()
            || self.in_shell_host()
            // Until the client reports another app than it did at that `open`.
            || (self.plan.opened_terminal && self.input_apps() == self.apps_at_open)
    }

    /// Return pressed (or a line break typed) in a terminal or editor, and the
    /// whole line typed there since the last Return removes files, was not the
    /// AI's own delete, and is not exactly what the user already confirmed.
    fn line_removes(&self, cmd: &Command) -> bool {
        // The line with the caret followed inside it: `type "xrm -r ~/D"`,
        // `press home`, `press forwarddelete` runs `rm -r ~/D`.
        let edited = self.plan.runs_edited(cmd);
        if !edited.is_empty() && self.types_into_shell() && shell_removes(&edited) && !self.own(&edited) {
            return true;
        }
        let mut line = self.shell.text.clone();
        if TEXT_VERBS.contains(&cmd.verb.as_str()) {
            // A line break in the text presses Return on what stands before it.
            let text = cmd.str_arg("text");
            let Some(end) = text.rfind(['\n', '\r']) else { return false };
            line.push_str(&text[..=end]);
        } else if !presses_return(&plain_keys(&pressed_keys(cmd, &self.held))) {
            return false;
        }
        // The whole line decides, not its pieces. Only the exact line the user
        // said yes to is exempt.
        !crate::py::strip(&line).is_empty()
            && self.types_into_shell()
            && shell_removes(&line)
            && self.shell.confirmed.as_deref() != Some(&line)
            && !self.own(&line)
    }

    /// Keep [`Self::shell`] the line as it stands in the shell after `cmd` ran.
    fn track_shell(&mut self, cmd: &Command, confirmed_removal: bool) {
        if TEXT_VERBS.contains(&cmd.verb.as_str()) {
            if !self.types_into_shell() {
                return;
            }
            let text = cmd.str_arg("text");
            if text.contains(['\n', '\r']) {
                // Its newlines pressed Return: only the last line is still open.
                self.shell = ShellLine { text: last_line(text).to_string(), confirmed: None };
                return;
            }
            self.shell.text.push_str(text);
            if confirmed_removal {
                self.shell.confirmed = Some(self.shell.text.clone());
            }
            return;
        }
        let raw = pressed_keys(cmd, &self.held);
        let keys = plain_keys(&raw);
        if presses_return(&keys) || (raw.len() == 2 && raw.iter().any(|k| k == "control") && raw.iter().any(|k| k == "c")) {
            self.shell = ShellLine::default();
        } else if !raw.is_empty() && self.types_into_shell() {
            if let Some(c) = typed_char(&keys) {
                self.shell.text.push(c);
            } else if raw == ["delete"] {
                self.shell.text.pop();
            }
        }
    }

    /// Clicks, typing, mouse holds and every key press except moving focus
    /// (APP_NAV_KEYS, shift+tab): the steps the app rules look at. Unlike
    /// SAFE_KEYS there is no space (it presses a focused button) and no
    /// combos such as cmd+c (it copies a password).
    pub fn acts(&self, cmd: &Command) -> bool {
        if cmd.verb == "hold" && cmd.str_arg("key") == "mouse" {
            return true;
        }
        let raw = pressed_keys(cmd, &self.held);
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

    /// The apps input can reach: the one in front and the target app.
    fn input_apps(&self) -> Vec<String> {
        let mut apps: Vec<String> = [&self.frontmost, &self.target_app]
            .into_iter()
            .map(|f| app_name(f.as_ref().and_then(|f| f()).as_deref()))
            .filter(|a| !a.is_empty())
            .collect();
        apps.dedup();
        apps
    }

    /// Rules for the app in front: password managers and the user's blocked
    /// apps are off limits, settings apps always ask. After suspected prompt
    /// injection every acting step asks.
    pub fn app_check(&self, cmd: &Command) -> Option<Verdict> {
        if !self.acts(cmd) {
            return None;
        }
        let apps = if cmd.verb == "open" { Vec::new() } else { self.input_apps() };
        let names =
            |list: &[String]| -> BTreeSet<String> { list.iter().map(|a| app_name(Some(a))).filter(|a| !a.is_empty()).collect() };
        let (blocked, allowed) = (names(&self.blocked_apps), names(&self.allowed_apps));
        if apps.iter().any(|a| is_sensitive_app(Some(a))) {
            return Some(Verdict::new(Action::Deny, "password manager in front"));
        }
        if apps.iter().any(|a| blocked.contains(a)) {
            return Some(Verdict::new(Action::Deny, "app is on your blocked list"));
        }
        if !allowed.is_empty() && apps.iter().any(|a| !allowed.contains(a)) {
            return Some(Verdict::new(Action::Deny, "app is not on your allowed list"));
        }
        if apps.iter().any(|a| SETTINGS_APPS.contains(&a.as_str())) {
            return Some(Verdict::new(Action::Confirm, "changes system settings"));
        }
        if self.suspicious {
            return Some(Verdict::new(Action::Confirm, "screen text tried to instruct the AI"));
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
        // In Full access the app rules' questions must not hide "deletes: ...".
        if self.full_access { v.or(app_rule) } else { app_rule.or(v) }
    }

    fn text_and_key_rules(&self, cmd: &Command) -> Option<Verdict> {
        if TEXT_VERBS.contains(&cmd.verb.as_str()) {
            let text = cmd.str_arg("text");
            if denied(self.platform, text) && !self.own(text) {
                return Some(Verdict::new(Action::Deny, "dangerous shell text"));
            }
            if self.types_into_shell() && shell_removes(text) && !self.own(text) {
                return Some(Verdict::new(Action::Confirm, "deletes: types a command that removes or moves files"));
            }
            if text.contains('\n') || text.contains('\r') {
                return Some(Verdict::new(Action::Confirm, "multiline text presses Return"));
            }
            if self.in_terminal() {
                return Some(Verdict::new(Action::Confirm, "types a command into a terminal"));
            }
        }
        let pressed = pressed_keys(cmd, &self.held);
        if !pressed.is_empty() {
            let keys = plain_keys(&pressed);
            if self.in_terminal() && presses_return(&keys) {
                return Some(Verdict::new(Action::Confirm, "runs a command in a terminal"));
            }
            let deletes = format!("deletes: {}", pressed.join("+"));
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
        if risk_level(text, self.levels) > 0.0 || found(&CREDENTIAL_HINTS, &icase_view(text)) {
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

    /// Check `cmd` against every earlier command of the task that ran. Port
    /// of `safety/plan.py`:
    /// 1. shell text split over several `type` lines: the deny rules run on
    ///    the joined line, characters typed with `press` included, and on a
    ///    line edited in the middle when Return runs it;
    /// 2. typing or Return in a terminal the plan opened, which the client
    ///    may not report as the app in front yet: asks;
    /// 3. select all, then erase or type over it: asks.
    pub fn plan_check(&self, cmd: &Command) -> Option<Verdict> {
        let ask = |reason: &str| Some(Verdict::new(Action::Confirm, format!("plan: {reason}")));
        let refused = |line: &str| !line.is_empty() && denied(self.platform, line) && !self.own(line);
        let ran = self.plan.runs_edited(cmd);
        if refused(&ran) || split_lines(&ran).any(refused) {
            return Some(Verdict::new(Action::Deny, "plan: dangerous shell text in an edited line"));
        }
        if TEXT_VERBS.contains(&cmd.verb.as_str()) {
            let text = cmd.str_arg("text");
            let plain = cmd.verb == "type";
            let joined = format!("{}{text}", if plain { &self.plan.typed } else { "" });
            // Text that matches a deny rule on its own was already judged.
            // Otherwise check the joined line, and each physical line of it.
            if !denied(self.platform, text)
                && std::iter::once(joined.as_str()).chain(split_lines(&joined)).any(|line| line != text && refused(line))
            {
                return Some(Verdict::new(Action::Deny, "plan: dangerous shell text across typed lines"));
            }
            if self.plan.opened_terminal && plain {
                return ask("types into a terminal this plan opened");
            }
            if self.plan.selected_all && plain {
                return ask("replaces everything selected");
            }
        }
        let pressed = pressed_keys(cmd, &self.plan.held);
        let keys = plain_keys(&pressed);
        if let Some(c) = typed_char(&keys) {
            // `type "rm"`, `press space`, `type "-rf ~"`
            if refused(&format!("{}{c}", self.plan.typed)) {
                return Some(Verdict::new(Action::Deny, "plan: dangerous shell text across typed lines"));
            }
        }
        if !keys.is_empty() {
            if overlaps(RETURN_KEYS, &keys) && self.plan.opened_terminal && !self.plan.typed.is_empty() {
                return ask("runs a command in a terminal this plan opened");
            }
            if self.plan.selected_all && overlaps(ERASE_KEYS, &keys) {
                return ask("erases everything selected");
            }
        }
        None
    }

    /// The verdict in command order: the plan check, then
    /// [`Self::ordered_verdict`]. Changes no state.
    pub fn planned_verdict(&self, cmd: &Command, mut v: Verdict) -> Verdict {
        if v.action != Action::Deny {
            if let Some(p) = self.plan_check(cmd) {
                if p.action == Action::Deny || v.action == Action::Allow {
                    v = Verdict { action: p.action, reason: p.reason, ..v };
                }
            }
        }
        self.ordered_verdict(cmd, v)
    }

    /// With confirmations off, nothing asks; deny rules still hold. The rules
    /// run again here: an earlier command in the same batch may have brought a
    /// password manager, Settings or a terminal to the front, or held a key
    /// down, after this one was assessed.
    pub fn ordered_verdict(&self, cmd: &Command, mut v: Verdict) -> Verdict {
        if v.action != Action::Deny {
            if let Some(r) = self.rule_check(cmd) {
                if r.action == Action::Deny || v.action == Action::Allow || r.reason.starts_with("deletes") {
                    v = Verdict { action: r.action, reason: r.reason, ..v };
                }
            }
        }
        if v.action != Action::Deny && self.line_removes(cmd) {
            v = Verdict { action: Action::Confirm, reason: LINE_REMOVES.into(), ..v };
        }
        if v.action == Action::Confirm && !self.confirmations {
            return Verdict { action: Action::Allow, reason: format!("{} (confirmations off)", v.reason), ..v };
        }
        v
    }

    /// Ask the user for confirmation, in command order, and track held keys.
    pub fn finalize(&mut self, cmd: &Command, v: Verdict) -> Verdict {
        let mut v = self.planned_verdict(cmd, v);
        let types = TEXT_VERBS.contains(&cmd.verb.as_str());
        let mut confirmed_removal = false;
        if v.action == Action::Confirm && self.live {
            let ok = match self.confirm.as_mut() {
                Some(f) => std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| f(cmd, &v))).unwrap_or(false),
                None => false,
            };
            if ok {
                confirmed_removal = types && v.reason.starts_with("deletes");
                v.action = Action::Allow;
                v.reason += " (confirmed by user)";
            } else {
                v.action = Action::Deny;
                v.reason += " (not confirmed)";
            }
        }
        if v.action != Action::Deny {
            self.observed = Some(Observed {
                cmd: cmd.clone(),
                plan: self.plan.clone(),
                shell: self.shell.clone(),
                created: types.then(|| self.created.clone()),
            });
            self.plan.observe(cmd);
            if cmd.verb == "open" {
                self.apps_at_open = self.input_apps();
            }
            if types {
                let text = cmd.str_arg("text");
                // Before record_created forgets the paths this line deletes: a
                // line that removes only the AI's own files needs no question
                // at Return either.
                confirmed_removal |= self.own(&format!("{}{text}", self.shell.text));
                self.record_created(text);
            }
            self.track_shell(cmd, confirmed_removal);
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

    /// The executor refused `cmd` before it ran (stale target, ...): nothing
    /// was typed or pressed, so the plan forgets it, unless a later command
    /// was observed since.
    pub fn not_run(&mut self, cmd: &Command) {
        if let Some(before) = self.observed.take_if(|o| o.cmd.index == cmd.index && o.cmd.raw == cmd.raw) {
            self.plan = before.plan;
            self.shell = before.shell;
            if let Some(created) = before.created {
                self.created = created; // nothing was made or deleted either
            }
        }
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
