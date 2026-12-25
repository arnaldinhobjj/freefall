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

#[test]
fn a_score_that_is_no_number_asks() {
    let (g, _, _) = gate(Some(f64::NAN), Remote::Always);
    let v = g.assess(&cmd("click 5 5"), None, "");
    assert_eq!((v.action, v.risk), (Action::Confirm, Some(1.0)));
}

#[test]
fn zero_risk_levels_mean_five() {
    let g = SafetyGate { levels: 0, platform: Platform::MacOs, ..Default::default() };
    assert_eq!(g.assess(&cmd("press #1"), None, "").action, Action::Confirm);
}

// ------------------------------------------------- words as Python's `re` sees them

fn typing(text: &str) -> Command {
    Command::new("type", json!({"text": text}), "type", 0)
}

#[test]
fn text_rules_read_unicode_like_python() {
    let mac = SafetyGate { platform: Platform::MacOs, ..Default::default() };
    let windows = SafetyGate { platform: Platform::Windows, ..Default::default() };
    let denied = |g: &SafetyGate, t: &str| g.rule_check(&typing(t)).is_some_and(|v| v.action == Action::Deny);
    // A combining mark is no word character in Python: Thai, Hindi.
    for t in ["ไฟล์sudo ls", "कीsudo ls", "\u{200d}sudo ls", "sudo\u{301} ls"] {
        assert!(denied(&mac, t), "{t:?}");
    }
    // Dotless and dotted i match "i"; the ASCII separators are white space.
    for t in ["fınd . -delete", "dİskutil erase x", "rm\u{1f}-rf x"] {
        assert!(denied(&mac, t), "{t:?}");
    }
    assert!(denied(&windows, "del\u{1c}x"));
    // "²" is a word character in Python.
    assert!(!denied(&mac, "sudo² ls"));
    // The offline risk score and the remote check's flag.
    let click = cmd("click 5 5");
    assert_eq!(mac.assess(&click, None, "Task: กรุณากดที่นี่delete").action, Action::Confirm);
    assert_eq!(mac.assess(&click, None, "Task: ไฟล์delete").action, Action::Confirm);
    assert!(mac.flagged(&click, "ไฟล์card"));
}

#[test]
fn redaction_reads_unicode_like_python() {
    use freefall_brain_core::redact::redact_with;
    let scrub = |t: &str| redact_with(t, &[], &[]);
    assert_eq!(scrub("คีย์sk-abcdefghijklmnop ok"), "คีย์[redacted] ok");
    assert_eq!(scrub("कीeyJabcdefghij.abcdef.ghijkl"), "की[redacted]");
    assert_eq!(scrub("ใช้Bearer\u{1f}abcdefghij"), "ใช้Bearer [redacted]");
}

/// The regex engine gives up after a million steps by default, and
/// `replace_all` panics then.
#[test]
fn redaction_survives_very_long_text() {
    use freefall_brain_core::redact::redact_with;
    let long = "a".repeat(1_500_000);
    assert_eq!(redact_with(&format!("{long} sk-abcdefghijkl"), &[], &[]), format!("{long} [redacted]"));
    // Even where it still gives up, nothing leaks.
    let gap = format!("authorization:{}hunter2hunter2", " ".repeat(2_000_000));
    assert!(!redact_with(&gap, &[], &[]).contains("hunter2"));
}

/// Runs this test again in a process with a variable that is not Unicode.
#[test]
#[cfg(unix)]
fn redaction_survives_an_environment_that_is_not_unicode() {
    use std::os::unix::ffi::OsStrExt;
    if std::env::var_os("FREEFALL_TEST_ODD_ENV").is_some() {
        let scrub = |t: &str| freefall_brain_core::redact::redact(t, &[]);
        assert_eq!(scrub("key hunter2hunter2"), "key [redacted]");
        // A key that is not Unicode itself, as an error text would show it.
        assert_eq!(scrub(&String::from_utf8_lossy(b"key correct\xffhorse.")), "key [redacted].");
        return;
    }
    let ok = std::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "redaction_survives_an_environment_that_is_not_unicode"])
        .env("FREEFALL_TEST_ODD_ENV", std::ffi::OsStr::from_bytes(b"\xff\xfe"))
        .env("ODD_API_KEY", "hunter2hunter2")
        .env("ODDER_API_KEY", std::ffi::OsStr::from_bytes(b"correct\xffhorse"))
        .output()
        .unwrap();
    assert!(ok.status.success(), "{}", String::from_utf8_lossy(&ok.stdout));
}

// ------------------------------------------------- the plan so far, the app in front

fn mac() -> SafetyGate {
    SafetyGate { platform: Platform::MacOs, ..Default::default() }
}

/// Runs the lines in order; the verdict of the last one.
fn after(g: &mut SafetyGate, lines: &[&str]) -> (Action, String) {
    let v = lines.iter().map(|l| g.check(&cmd(l), None, "")).last().unwrap();
    (v.action, v.reason)
}

#[test]
fn shell_text_split_over_several_lines_is_denied() {
    let deny = (Action::Deny, "plan: dangerous shell text across typed lines".to_string());
    assert_eq!(after(&mut mac(), &["type \"rm -r\"", "type \"f x\""]), deny);
    assert_eq!(after(&mut mac(), &["type \"su\"", "type \"d\"", "type \"o ls\""]), deny);
    // A typo taken back with backspace, and full access or confirmations off.
    let mut g = SafetyGate { full_access: true, confirmations: false, ..mac() };
    assert_eq!(after(&mut g, &["type \"sux\"", "press backspace", "type \"do ls\""]), deny);
    let mut g = SafetyGate { platform: Platform::Windows, ..Default::default() };
    assert_eq!(after(&mut g, &["type \"re\"", "type \"g delete x\""]), deny);
    // Return, a click or a shortcut starts a new line.
    for between in ["press return", "click 5 5", "press cmd+l"] {
        assert_eq!(after(&mut mac(), &["type \"su\"", between, "type \"do\""]).0, Action::Allow, "{between}");
    }
}

#[test]
fn typing_into_a_terminal_the_plan_opened_asks() {
    let mut g = mac();
    let (action, reason) = after(&mut g, &["open \"Terminal\"", "type \"ls\""]);
    assert_eq!((action, reason.as_str()), (Action::Confirm, "plan: types into a terminal this plan opened"));
    let (action, reason) = after(&mut g, &["press return"]);
    assert_eq!((action, reason.as_str()), (Action::Confirm, "plan: runs a command in a terminal this plan opened"));
    assert_eq!(after(&mut g, &["open \"Notes\"", "type \"ls\""]).0, Action::Allow);
}

#[test]
fn text_entered_with_keys_or_edited_in_the_line_is_judged_whole() {
    let split = (Action::Deny, "plan: dangerous shell text across typed lines".to_string());
    let edited = (Action::Deny, "plan: dangerous shell text in an edited line".to_string());
    assert_eq!(after(&mut mac(), &["type \"rm\"", "press space", "type \"-rf x\""]), split);
    assert_eq!(after(&mut mac(), &["type \"su\"", "press d", "type \"o ls\""]), split);
    assert_eq!(after(&mut mac(), &["type #2 \"su\"", "type \"do ls\""]), split);
    let typo = ["type \"sudp\"", "press left", "press forwarddelete", "type \"o ls\"", "press return"];
    assert_eq!(after(&mut mac(), &typo), edited);
    assert_eq!(after(&mut mac(), &["type \"xsudo ls\"", "press home", "press forwarddelete", "type \"\\n\""]), edited);
}

#[test]
fn held_modifiers_count_in_the_plan() {
    let (action, reason) = after(&mut mac(), &["hold cmd", "press a", "release cmd", "press backspace"]);
    assert_eq!((action, reason.as_str()), (Action::Confirm, "plan: erases everything selected"));
}

/// Return runs the whole line: it asks again unless the user said yes to
/// exactly that line, or it deletes only what the AI made.
#[test]
fn return_on_a_line_that_removes_files_asks() {
    let in_app = |app: &'static str| SafetyGate { frontmost: Some(Box::new(move || Some(app.into()))), ..mac() };
    let ask = (Action::Confirm, freefall_brain_core::safety::LINE_REMOVES.to_string());
    assert_eq!(after(&mut in_app("Cursor"), &["type \"r\"", "type \"m -r ~/x\"", "press return"]), ask);
    assert_eq!(after(&mut in_app("Cursor"), &["type \"xrm ~/x\"", "press home", "press forwarddelete", "press return"]), ask);
    assert_eq!(after(&mut in_app("Notes"), &["type \"r\"", "type \"m -r ~/x\"", "press return"]).0, Action::Allow);
    let yes = || SafetyGate { live: true, confirm: Some(Box::new(|_, _| true)), ..in_app("Cursor") };
    assert_eq!(after(&mut yes(), &["type \"rm ~/x\"", "press return"]), (Action::Allow, String::new()));
    assert!(after(&mut yes(), &["type \"rm ~/x\"", "type \" ~/y\"", "press return"]).1.starts_with(&ask.1));
}

#[test]
fn only_removed_paths_are_forgotten() {
    use freefall_brain_core::safety::removed_paths_in;
    let gone = |t: &str| removed_paths_in(t, "/Users/me");
    assert_eq!(gone("sudo rm -r ~/a '/tmp/b c' rel; echo /tmp/d"), ["/Users/me/a", "/tmp/b c"]);
    assert_eq!(gone("mv /tmp/a /tmp/b"), ["/tmp/a"]);
    assert_eq!(gone("mv -t /tmp/b /tmp/a"), ["/tmp/b", "/tmp/a"]);
    assert_eq!(gone("rm '/tmp/a"), Vec::<String>::new());
    assert_eq!(gone("cat /tmp/rm"), Vec::<String>::new());
}

#[test]
fn erasing_everything_selected_asks() {
    let (action, reason) = after(&mut mac(), &["press cmd+a", "press backspace"]);
    assert_eq!((action, reason.as_str()), (Action::Confirm, "plan: erases everything selected"));
    let (action, reason) = after(&mut mac(), &["press rightcmd+a", "type \"x\""]);
    assert_eq!((action, reason.as_str()), (Action::Confirm, "plan: replaces everything selected"));
    assert_eq!(after(&mut mac(), &["press cmd+a", "press cmd+c", "type \"x\""]).0, Action::Allow);
}

#[test]
fn a_command_that_did_not_run_leaves_the_plan() {
    let mut g = mac();
    let a = cmd("press cmd+a");
    g.check(&a, None, "");
    g.not_run(&a);
    assert_eq!(after(&mut g, &["type \"x\""]).0, Action::Allow);
}

/// Commands of one batch are assessed before the first one runs: the app
/// rules must hold for the app that is in front when each one's turn comes.
#[test]
fn the_app_rules_run_again_in_command_order() {
    let front = Arc::new(Mutex::new("Notes"));
    let f = front.clone();
    let mut g = SafetyGate { frontmost: Some(Box::new(move || Some(f.lock().unwrap().to_string()))), ..mac() };
    let click = cmd("click 5 5");
    let assessed = g.assess(&click, None, "");
    assert_eq!(assessed.action, Action::Allow);
    *front.lock().unwrap() = "1Password 7";
    let v = g.finalize(&click, assessed.clone());
    assert_eq!((v.action, v.reason.as_str()), (Action::Deny, "password manager in front"));
    *front.lock().unwrap() = "System Settings";
    let v = g.finalize(&click, assessed);
    assert_eq!((v.action, v.reason.as_str()), (Action::Confirm, "changes system settings"));
}

#[test]
fn target_app_own_lists_and_suspected_injection() {
    let rule = |g: &SafetyGate, line: &str| g.rule_check(&cmd(line)).map(|v| (v.action, v.reason));
    let safari = || -> Option<freefall_brain_core::safety::FrontmostFn> { Some(Box::new(|| Some("Safari".into()))) };
    let deny = |r: &str| Some((Action::Deny, r.to_string()));
    let g = SafetyGate { frontmost: safari(), target_app: Some(Box::new(|| Some("Bitwarden".into()))), ..mac() };
    assert_eq!(rule(&g, "click 5 5"), deny("password manager in front"));
    let g = SafetyGate { frontmost: safari(), blocked_apps: vec![" SAFARI.app".into()], ..mac() };
    assert_eq!(rule(&g, "type \"x\""), deny("app is on your blocked list"));
    assert_eq!(rule(&g, "press tab"), None);
    let g = SafetyGate { frontmost: safari(), allowed_apps: vec!["Notes".into()], ..mac() };
    assert_eq!(rule(&g, "click 5 5"), deny("app is not on your allowed list"));
    let g = SafetyGate { frontmost: safari(), allowed_apps: vec!["".into()], ..mac() };
    assert_eq!(rule(&g, "click 5 5"), None);
    let g = SafetyGate { suspicious: true, ..mac() };
    assert_eq!(rule(&g, "open \"Mail\""), Some((Action::Confirm, "screen text tried to instruct the AI".into())));
}

/// A link the AI made inside its own folder can point at the user's files.
#[test]
#[cfg(unix)]
fn an_own_delete_never_goes_through_a_symlink() {
    let home = scratch("links");
    let mut g = terminal_gate(&home, true);
    let mine = home.join("mine");
    g.check(&typed(&format!("mkdir {}", mine.display())), None, "");
    std::fs::create_dir_all(home.join("Documents")).unwrap();
    std::fs::create_dir_all(mine.join("sub")).unwrap();
    std::os::unix::fs::symlink(home.join("Documents"), mine.join("docs")).unwrap();
    let denied = |p: &str| g.rule_check(&typed(&format!("rm -rf {}/{p}", mine.display()))).unwrap().action == Action::Deny;
    assert!(denied("docs/"));
    assert!(denied("docs/taxes"));
    assert!(!denied("sub"));
    let _ = std::fs::remove_dir_all(&home);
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

#[cfg(unix)] // Mac shell paths, like the other own-file tests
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
