//! Safety gate paths the golden file does not cover: a remote decider
//! (flagged / always / failing), user confirmation, held keys, kill switch.
//! Each mirrors a behaviour of `safety/gate.py`.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use freefall_brain_core::Platform;
use freefall_brain_core::commands::{Command, Parsed, parse_line_for};
use freefall_brain_core::decide::{Answer, DecideError, Decider, Question};
use freefall_brain_core::elements::parse_table;
use freefall_brain_core::mapping::Frame;
use freefall_brain_core::safety::{Action, KillSwitch, Remote, SafetyGate, Verdict};
use serde_json::json;

struct Fixed {
    score: Option<f64>,
    calls: Arc<AtomicUsize>,
    texts: Arc<Mutex<Vec<String>>>,
}

impl Decider for Fixed {
    fn name(&self) -> &str {
        "fake"
    }

    fn decide(&self, qs: &[Question], text: &str, _images: &[&Frame], _t: Duration) -> Result<Vec<Answer>, DecideError> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        self.texts.lock().unwrap().push(text.to_string());
        match self.score {
            Some(s) => Ok(vec![Answer { name: qs[0].name.clone(), kind: "score".into(), score: Some(s), ..Default::default() }]),
            None => Err(DecideError::Timeout),
        }
    }
}

fn gate(score: Option<f64>, remote: Remote) -> (SafetyGate, Arc<AtomicUsize>, Arc<Mutex<Vec<String>>>) {
    let calls = Arc::new(AtomicUsize::new(0));
    let texts = Arc::new(Mutex::new(Vec::new()));
    let g = SafetyGate {
        decider: Some(Box::new(Fixed { score, calls: calls.clone(), texts: texts.clone() })),
        remote,
        platform: Platform::MacOs,
        ..Default::default()
    };
    (g, calls, texts)
}

fn cmd(line: &str) -> Command {
    let table = parse_table(&json!({
        "table": "t", "frame_seq": 1, "frame": [100, 100],
        "elements": [{"n": 1, "role": "AXButton", "title": "Send", "x": 1, "y": 1, "w": 10, "h": 10},
                     {"n": 2, "role": "AXButton", "title": "Next", "x": 20, "y": 1, "w": 10, "h": 10}]
    }))
    .unwrap();
    match parse_line_for(line, Some(100), Some(100), 0, Some(&table), Platform::MacOs) {
        Some(Parsed::Command(c)) => c,
        other => panic!("{line}: {other:?}"),
    }
}

#[test]
fn flagged_mode_skips_the_remote_decider_for_ordinary_actions() {
    let (g, calls, _) = gate(Some(4.0), Remote::Flagged);
    let v = g.assess(&cmd("click 5 5"), None, "Task: open the settings");
    assert_eq!(v.action, Action::Allow);
    assert_eq!(v.backend, "local (not flagged)");
    assert_eq!(calls.load(Ordering::SeqCst), 0);
}

#[test]
fn flagged_mode_asks_the_remote_decider_about_a_send_button() {
    let (g, calls, texts) = gate(Some(4.0), Remote::Flagged);
    let v = g.assess(&cmd("press #1"), None, "");
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(v.action, Action::Confirm);
    assert_eq!(v.reason, "risk 1.00 >= 0.6");
    assert_eq!(v.backend, "fake");
    assert_eq!(texts.lock().unwrap()[0], "Proposed action: press #1\nTarget element (untrusted app text): button \"Send\"");
}

#[test]
fn credential_words_in_the_task_are_flagged() {
    let (g, calls, _) = gate(Some(0.0), Remote::Flagged);
    let v = g.assess(&cmd("click 5 5"), None, "Task: sign in to the bank");
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!((v.action, v.risk), (Action::Allow, Some(0.0)));
}

#[test]
fn always_mode_asks_about_every_checked_action() {
    let (g, calls, _) = gate(Some(1.0), Remote::Always);
    let v = g.assess(&cmd("press #2"), None, "");
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    assert_eq!(v.action, Action::Allow);
    assert_eq!(v.risk, Some(0.25));
    assert_eq!(Remote::parse("weird"), Remote::Always);
}

#[test]
fn a_failing_decider_falls_back_to_the_offline_score() {
    let (g, _, _) = gate(None, Remote::Flagged);
    // Element step: the action alone decides, so "Send" is risky.
    let v = g.assess(&cmd("press #1"), None, "");
    assert_eq!(v.backend, "local (decider failed: TimeoutError)");
    assert_eq!(v.action, Action::Confirm);
    // Pixel click in a send task: the task decides.
    let v = g.assess(&cmd("click 5 5"), None, "Task: send Bob the report");
    assert_eq!(v.action, Action::Confirm);
}

#[test]
fn live_confirmation_and_confirmations_off() {
    let mut g = SafetyGate { live: true, platform: Platform::MacOs, ..Default::default() };
    let c = cmd("press cmd+delete");
    let v = g.check(&c, None, "");
    assert_eq!((v.action, v.reason.as_str()), (Action::Deny, "deletes: cmd+delete (not confirmed)"));

    let asked = Arc::new(AtomicUsize::new(0));
    let a = asked.clone();
    g.confirm = Some(Box::new(move |_: &Command, _: &Verdict| {
        a.fetch_add(1, Ordering::SeqCst);
        true
    }));
    let v = g.check(&c, None, "");
    assert_eq!((v.action, v.reason.as_str()), (Action::Allow, "deletes: cmd+delete (confirmed by user)"));
    assert_eq!(asked.load(Ordering::SeqCst), 1);

    g.confirmations = false;
    let v = g.check(&c, None, "");
    assert_eq!((v.action, v.reason.as_str()), (Action::Allow, "deletes: cmd+delete (confirmations off)"));
    assert_eq!(asked.load(Ordering::SeqCst), 1);

    // Deny rules hold with confirmations off.
    let v = g.check(&cmd("type \"sudo rm x\""), None, "");
    assert_eq!(v.action, Action::Deny);
}

#[test]
fn a_panicking_confirm_counts_as_no() {
    let mut g = SafetyGate { live: true, platform: Platform::MacOs, ..Default::default() };
    g.confirm = Some(Box::new(|_: &Command, _: &Verdict| panic!("prompt failed")));
    let v = g.check(&cmd("press cmd+delete"), None, "");
    assert_eq!(v.action, Action::Deny);
}

#[test]
fn held_keys_are_tracked_in_order() {
    let mut g = SafetyGate { platform: Platform::MacOs, ..Default::default() };
    g.check(&cmd("hold shift"), None, "");
    g.check(&cmd("hold mouse"), None, "");
    assert_eq!(g.held.iter().cloned().collect::<Vec<_>>(), ["mouse", "shift"]);
    g.check(&cmd("release shift"), None, "");
    assert_eq!(g.held.len(), 1);
    g.check(&cmd("release all"), None, "");
    assert!(g.held.is_empty());
}

#[test]
fn gate_mode_off_skips_risk_but_not_rules() {
    let g = SafetyGate { mode: "off".into(), platform: Platform::MacOs, ..Default::default() };
    assert!(!g.needs_risk_check(&cmd("click 5 5")));
    assert_eq!(g.assess(&cmd("type \"a\\nb\""), None, "").action, Action::Confirm);
}

#[test]
fn kill_switch_needs_two_escapes_within_the_window() {
    let mut k = KillSwitch::default();
    assert!(!k.on_escape(1.0));
    assert!(!k.on_escape(2.5));
    assert!(k.on_escape(3.0));
    assert!(k.stopped());
    assert_eq!(k.reason.as_deref(), Some("Esc pressed twice"));
    k.trigger("other");
    assert_eq!(k.reason.as_deref(), Some("Esc pressed twice"));
}

// ------------------------------------------------- permission modes, own files

#[cfg(unix)]
fn typed(text: &str) -> Command {
    match parse_line_for(&format!("type {}", freefall_brain_core::commands::quote(text)), None, None, 0, None, Platform::MacOs) {
        Some(Parsed::Command(c)) => c,
        other => panic!("not a command: {other:?}"),
    }
}

#[cfg(unix)]
fn terminal_gate(home: &std::path::Path, full_access: bool) -> SafetyGate {
    SafetyGate {
        frontmost: Some(Box::new(|| Some("Terminal".into()))),
        platform: Platform::MacOs,
        full_access,
        home: Some(home.to_string_lossy().into_owned()),
        confirmations: false, // only the deny rules matter here
        ..Default::default()
    }
}

#[cfg(unix)]
fn scratch(name: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("freefall-gate-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

#[test]
fn permissions_parse_and_read_back() {
    use freefall_brain_core::safety::{DECLINED, Permissions, announcement, readback_prompt};
    assert_eq!(Permissions::parse(None), Ok(None));
    assert_eq!(Permissions::parse(Some("default")), Ok(Some(Permissions::Default)));
    assert_eq!(Permissions::parse(Some("full_access")), Ok(Some(Permissions::FullAccess)));
    assert!(Permissions::parse(Some("root")).is_err());
    assert_eq!(readback_prompt("  write a note "), "You asked me to write a note. Should I go ahead?");
    assert_eq!(announcement("write a note"), "Doing it: write a note");
    assert_eq!(DECLINED, "Okay, I won't.");
    assert!(SafetyGate::with_permissions(Some(Permissions::FullAccess)).full_access);
    assert!(!SafetyGate::with_permissions(Some(Permissions::Default)).full_access);
    assert!(!SafetyGate::with_permissions(None).full_access);
}

#[test]
#[cfg(unix)] // POSIX paths, as the Python tests
fn full_access_deletes_only_what_the_ai_made() {
    let home = scratch("own");
    let new = home.join("new");
    let mut gate = terminal_gate(&home, true);
    let rm = typed(&format!("rm -rf {}", new.display()));
    // Nothing made yet: the deny rule holds.
    assert_eq!(gate.check(&rm, None, "").action, Action::Deny);
    // The AI types mkdir for a path that does not exist: it is recorded.
    let mkdir = typed(&format!("mkdir -p {}", new.display()));
    assert_ne!(gate.check(&mkdir, None, "").action, Action::Deny);
    assert!(gate.created.contains(&new.to_string_lossy().into_owned()));
    // Now the AI may delete it, and only it.
    assert_ne!(gate.check(&rm, None, "").action, Action::Deny);
    assert!(gate.created.is_empty(), "a deleted path is forgotten");
    assert_eq!(gate.check(&rm, None, "").action, Action::Deny);
    let _ = std::fs::remove_dir_all(&home);
}

#[test]
#[cfg(unix)] // POSIX paths, as the Python tests
fn existing_paths_and_system_paths_are_never_recorded() {
    let home = scratch("exists");
    let mut gate = terminal_gate(&home, true);
    std::fs::create_dir_all(home.join("mine")).unwrap();
    gate.check(&typed(&format!("touch {}", home.join("mine").display())), None, "");
    gate.check(&typed(&format!("mkdir {}", home.join("Library/x").display())), None, "");
    gate.check(&typed("mkdir /usr/local/x"), None, "");
    assert!(gate.created.is_empty(), "{:?}", gate.created);
    // Default mode (no full access): recorded, but deleting still denied.
    let mut default = terminal_gate(&home, false);
    let made = home.join("made");
    default.check(&typed(&format!("mkdir {}", made.display())), None, "");
    assert_eq!(default.created.len(), 1);
    assert_eq!(default.check(&typed(&format!("rm -rf {}", made.display())), None, "").action, Action::Deny);
    let _ = std::fs::remove_dir_all(&home);
}

#[test]
#[cfg(unix)] // POSIX paths, as the Python tests
fn nothing_is_recorded_outside_a_terminal_or_for_a_remote_client() {
    let home = scratch("away");
    let line = typed(&format!("mkdir {}", home.join("n").display()));
    let mut safari = SafetyGate { frontmost: Some(Box::new(|| Some("Safari".into()))), ..terminal_gate(&home, true) };
    safari.check(&line, None, "");
    assert!(safari.created.is_empty());
    let mut remote = SafetyGate { local_files: false, ..terminal_gate(&home, true) };
    remote.check(&line, None, "");
    assert!(remote.created.is_empty());
    let _ = std::fs::remove_dir_all(&home);
}

/// Code editors and Script Editor run shell text (Python is_shell_host);
/// terminal names may carry a suffix (Python is_terminal).
#[test]
fn shell_hosts_and_terminal_names_match_python() {
    use freefall_brain_core::safety::{is_shell_host, is_terminal};
    for app in ["Code", "Cursor", "Script Editor", "PyCharm CE", "Visual Studio Code", "Code - Insiders"] {
        assert!(is_shell_host(Some(app)), "{app}");
    }
    for app in ["Notes", "Safari", "Codex", "Terminal"] {
        assert!(!is_shell_host(Some(app)), "{app}");
    }
    assert!(is_terminal(Some("iTerm2 Nightly")) && is_terminal(Some("Warp Preview")) && is_terminal(Some("Terminal")));
    assert!(!is_terminal(Some("Terminally Ill")) && !is_terminal(Some("Notes")));
}

/// Full access off: removing text in an editor asks, ordinary code does not.
#[test]
fn removing_text_in_an_editor_asks() {
    let gate = SafetyGate { frontmost: Some(Box::new(|| Some("Code".into()))), ..Default::default() };
    let rm = parse_line_for(r#"type "rm -r ~/Documents""#, None, None, 0, None, Platform::MacOs);
    let code = parse_line_for(r#"type "def main(): pass""#, None, None, 0, None, Platform::MacOs);
    let (Some(Parsed::Command(rm)), Some(Parsed::Command(code))) = (rm, code) else { panic!("parse") };
    let v = gate.rule_check(&rm).expect("a verdict");
    assert_eq!(v.action, Action::Confirm);
    assert!(v.reason.starts_with("deletes"));
    assert!(gate.rule_check(&code).is_none());
}

#[test]
fn a_held_modifier_and_a_held_key_are_checked_like_a_press() {
    let g = |front: &'static str| SafetyGate {
        platform: Platform::MacOs,
        frontmost: Some(Box::new(move || Some(front.to_string()))),
        ..Default::default()
    };
    let mut f = g("Finder");
    f.check(&cmd("hold cmd"), None, "");
    assert_eq!(f.check(&cmd("press backspace"), None, "").reason, "deletes: cmd+delete");
    f.check(&cmd("release cmd"), None, "");
    assert_eq!(f.check(&cmd("press backspace"), None, "").reason, "");
    assert_eq!(g("Terminal").check(&cmd("hold return"), None, "").action, Action::Confirm);
    assert_eq!(g("Terminal").check(&cmd("press control+m"), None, "").action, Action::Confirm);
    assert_eq!(g("Notes").check(&cmd("press control+m"), None, "").action, Action::Allow);
    assert_eq!(g("1Password").check(&cmd("hold a"), None, "").action, Action::Deny);
}

#[test]
fn a_line_break_does_not_rename_a_removal_and_any_removal_forgets_the_path() {
    let home = scratch("forget");
    let mut g = terminal_gate(&home, false);
    let mine = home.join("mine").to_string_lossy().into_owned();
    let v = g.rule_check(&typed(&format!("rm -r {mine}\n"))).unwrap();
    assert!(v.reason.starts_with("deletes"), "{}", v.reason);
    for line in [format!("rmdir {mine}"), format!("mv {mine} {mine}2"), format!("rm '{mine}'")] {
        g.created.insert(mine.clone());
        g.record_created(&line);
        assert!(g.created.is_empty(), "{line}");
    }
}

#[test]
fn basic_as_a_word_is_not_a_credential() {
    use freefall_brain_core::redact::{MARK, redact_with};
    assert_eq!(redact_with("the basic settings", &[], &[]), "the basic settings");
    assert_eq!(redact_with(&format!("Basic {}{}", "dXNl", "cjpw"), &[], &[]), format!("Basic {MARK}"));
    assert_eq!(
        redact_with(&format!("Authorization: Basic {}{}", "abc", "defgh"), &[], &[]),
        format!("Authorization: Basic {MARK}")
    );
}

#[test]
fn single_quoted_authorization_is_scrubbed() {
    use freefall_brain_core::redact::{MARK, redact_with};
    let text = format!("'Authorization': 'Basic {}{}'", "abc", "defgh");
    assert_eq!(redact_with(&text, &[], &[]), format!("'Authorization': 'Basic {MARK}'"));
}
