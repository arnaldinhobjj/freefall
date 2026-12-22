//! A whole client session against a scripted brain in memory, with the fake
//! OS backends. Nothing on this machine is captured or touched.

use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction, Capture, Frame, Input};
use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::media;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{AxNode, CapturePlan, CaptureScope, TargetBinding, WindowInfo};
use freefall_client_core::protocol::*;
use freefall_client_core::safety::{ConfirmPolicy, Decision, UserEvent, UserEventKind};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const APP: TargetBinding = TargetBinding { pid: 4242, start_time: 1 };
const T: Duration = Duration::from_millis(200);

struct Brain(MemTransport);

impl Brain {
    fn say(&mut self, kind: &str, data: Value) {
        let env = json!({"type": kind, "id": "evt_b", "session": "s_1", "ts": 1.0, "data": data});
        self.0.send_text(env.to_string()).unwrap();
    }
    /// The next text event from the client (binary frames are returned as `media`).
    fn next(&mut self) -> (String, Value) {
        match self.0.recv(T).unwrap().expect("client sent nothing") {
            Incoming::Text(t) => {
                let v: Value = serde_json::from_str(&t).unwrap();
                (v["type"].as_str().unwrap().to_string(), v["data"].clone())
            }
            Incoming::Binary(b) => {
                let (kind, _, seq, _) = media::decode(&b).unwrap();
                ("media".into(), json!({"kind": kind as u8, "seq": seq}))
            }
            Incoming::Closed => panic!("closed"),
        }
    }
    fn expect(&mut self, kind: &str) -> Value {
        let (k, d) = self.next();
        assert_eq!(k, kind, "{d}");
        d
    }
    fn idle(&mut self) -> bool {
        self.0.recv(Duration::from_millis(20)).unwrap().is_none()
    }
}

fn session(mode: Mode, private: bool) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (backends, handles) = fakes::backends(private.then_some(APP));
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = mode;
    if private {
        cfg.scope = CaptureScope::Private { display: 1, binding: APP, name: "FixtureApp".into() };
    }
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    let create = brain.expect("session.create");
    assert_eq!(create["mode"], json!(mode.as_str()));
    (c, brain, handles)
}

fn command(brain: &mut Brain, c: &mut Client<MemTransport>, cmds: Value) -> Vec<Value> {
    brain.say("computer.commands", json!({ "cmds": cmds }));
    c.pump(T).unwrap();
    brain.expect("computer.command.results")["results"].as_array().unwrap().clone()
}

fn button(title: &str, rect: [i64; 4], enabled: bool) -> AxNode {
    AxNode { role: "button".into(), title: Some(title.into()), enabled, owner: Some(APP), rect, ..Default::default() }
}

#[test]
fn full_screen_dry_run_plans_and_posts_nothing() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], json!(1));
    let meta = brain.expect("media.frame.meta");
    assert_eq!((meta["width"].clone(), meta.get("region")), (json!(1280), None));
    assert!(brain.idle(), "no element table without a bound target");
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c2", "line": "type \"hello\"", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c3", "line": "say \"hi\"", "frame_seq": 1, "mode": "dry-run"},
            {"cmd_id": "c4", "line": "click 640 360", "frame_seq": 99, "mode": "dry-run"},
            {"cmd_id": "c5", "line": "click 640 360", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c6", "line": "press #1", "frame_seq": 1, "mode": "dry-run", "element": {"table": "t1", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("dry-run"));
    assert_eq!(r[0]["observed"]["planned"], json!(["mouse_move 640.5 360.5", "mouse_down left", "mouse_up left"]));
    assert_eq!(r[1]["observed"]["planned"], json!(["unicode 5 chars"]));
    assert_eq!(r[2]["observed"]["via"], json!("noop"));
    assert_eq!(r[3]["error"], json!("no_frame_mapping"));
    assert!(r[4]["error"].as_str().unwrap().starts_with("bad_command: mode drive"));
    assert_eq!(r[5]["error"], json!("no_target_app"));
    assert!(h.posted.borrow().is_empty(), "dry-run never posts");
    assert!(h.ax_reads.borrow().is_empty(), "no app is read without a target");
}

#[test]
fn confirmations_are_denied_and_queries_never_read_other_apps() {
    let (mut c, mut brain, h) = session(Mode::DryRun, false);
    assert_eq!(c.cfg.confirm, ConfirmPolicy::Deny);
    brain
        .say("confirm.request", json!({"confirm_id": "k1", "cmd_id": "c1", "summary": "press return (send)", "countdown_s": 60}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("confirm.reply"), json!({"confirm_id": "k1", "approved": false}));
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result"), json!({"query_id": "q1", "app": null, "elements": []}));
    assert!(h.ax_reads.borrow().is_empty());
}

#[test]
fn private_background_session_acts_on_the_target_without_the_pointer() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().extend([button("Search", [600, 300, 80, 30], true), button("Later", [100, 100, 80, 30], false)]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["region"], json!([92.0, 92.0, 816.0, 516.0]));
    assert_eq!(meta["windows"], json!(1));
    let table = brain.expect("ax.elements");
    assert_eq!(table["table"], json!("t1"));
    assert_eq!(table["elements"][0]["title"], json!("Search"));
    assert_eq!(table["elements"][1]["enabled"], json!(false));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    assert_eq!(brain.expect("ax.elements")["unchanged"], json!(true));

    let el = |n| json!({"table": "t1", "n": n});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c2", "line": "type #1 \"Jev\"", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c3", "line": "press #2", "frame_seq": 2, "mode": "background", "element": el(2)},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 2, "mode": "background", "element": {"table": "t9", "n": 1}},
            {"cmd_id": "c5", "line": "click 10 10", "frame_seq": 2, "mode": "background"},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("ax-press"));
    assert_eq!(r[1]["observed"]["via"], json!("ax-insert"));
    assert_eq!(r[2]["error"], json!("element_disabled"));
    assert_eq!(r[3]["error"], json!("stale_target"));
    assert_eq!(r[4]["observed"]["via"], json!("pid-events"));
    assert_eq!(h.acted.borrow().len(), 2);
    assert!(h.posted.borrow().iter().all(|(m, _)| *m == Mode::Background));

    // The element moved: the old table no longer holds.
    h.tree.borrow_mut()[0].rect = [10, 10, 80, 30];
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c6", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)}]),
    );
    assert_eq!(r[0]["error"], json!("stale_target"));
    // Queries answer with the target's elements only.
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    let res = brain.expect("ax.result");
    assert_eq!(res["app"], json!("FixtureApp"));
    assert_eq!(res["elements"].as_array().unwrap().len(), 2);
    assert!(h.ax_reads.borrow().iter().all(|b| *b == APP));
}

#[test]
fn private_capture_stops_for_good_when_the_pid_is_reused() {
    let (mut c, mut brain, h) = session(Mode::DryRun, true);
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    h.alive.borrow_mut().insert(APP.pid, 999); // same pid, another process
    assert!(!c.capture_once().unwrap());
    h.alive.borrow_mut().insert(APP.pid, APP.start_time);
    assert!(!c.capture_once().unwrap(), "latched");
    assert!(brain.idle(), "nothing sent after the guard tripped");
    assert_eq!(*h.grabs.borrow(), 2);
    assert!(c.log.iter().any(|l| l.contains("pid was reused")));
}

#[test]
fn escape_twice_nacks_and_stops_every_later_command() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    let esc = |t| UserEvent { kind: UserEventKind::KeyDown { escape: true }, tag: 0, t };
    assert_eq!(c.on_user_event(esc(1.0)).unwrap(), Decision::Ignore);
    assert_eq!(c.on_user_event(esc(1.4)).unwrap(), Decision::KillAll);
    assert_eq!(brain.expect("computer.input.nack"), json!({"scope": "escape", "cmd_ids": [], "released": []}));
    assert!(c.stopped());
    let r = command(&mut brain, &mut c, json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1, "mode": "background"}]));
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.posted.borrow().is_empty());
    assert!(!c.capture_once().unwrap());
}

#[test]
fn client_state_never_names_another_app() {
    let (mut c, mut brain, _) = session(Mode::DryRun, true);
    let other = TargetBinding { pid: 7, start_time: 7 };
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(other)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(APP)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], json!("FixtureApp"));
}

fn drive(private: bool) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (mut c, brain, h) = session(Mode::Drive, private);
    c.cfg.drive_consent = true;
    (c, brain, h)
}

fn drain(brain: &mut Brain) {
    while !brain.idle() {}
}

/// Run one line against the newest frame and return its result.
fn run(brain: &mut Brain, c: &mut Client<MemTransport>, line: &str) -> Value {
    command(brain, c, json!([{"cmd_id": "c1", "line": line, "frame_seq": 1}]))[0].clone()
}

fn posted(h: &FakeHandles) -> Vec<String> {
    h.posted.borrow_mut().drain(..).map(|(_, e)| e.to_string()).collect()
}

fn user(kind: UserEventKind, t: f64) -> UserEvent {
    UserEvent { kind, tag: 0, t }
}

const ESC: UserEventKind = UserEventKind::KeyDown { escape: true };

#[test]
fn held_input_is_released_on_every_way_out() {
    // Esc twice.
    let (mut c, mut brain, h) = drive(false);
    c.capture_once().unwrap();
    drain(&mut brain);
    run(&mut brain, &mut c, "hold Shift");
    run(&mut brain, &mut c, "hold mouse right");
    assert_eq!(run(&mut brain, &mut c, "hold shift")["observed"]["via"], json!("noop"), "already held");
    assert_eq!(posted(&h), ["key_down shift", "mouse_down right"]);
    c.on_user_event(user(ESC, 1.0)).unwrap();
    assert_eq!(brain.expect("computer.input.nack")["released"], json!(["shift", "mouse_right"]), "one Esc is a takeover");
    assert_eq!(posted(&h), ["mouse_up right", "key_up shift"]);
    run(&mut brain, &mut c, "hold cmd");
    assert_eq!(c.on_user_event(user(ESC, 1.5)).unwrap(), Decision::KillAll);
    assert_eq!(brain.expect("computer.input.nack"), json!({"scope": "escape", "cmd_ids": [], "released": ["cmd"]}));
    assert_eq!(posted(&h), ["key_down cmd", "key_up cmd"]);

    // The task ends, or the connection does.
    for end in ["label", "drop"] {
        let (mut c, mut brain, h) = drive(false);
        c.capture_once().unwrap();
        drain(&mut brain);
        run(&mut brain, &mut c, "hold ctrl");
        if end == "label" {
            brain.say("computer.label.updated", json!({"label": "Listening"}));
            c.pump(T).unwrap();
        } else {
            drop(c);
        }
        assert_eq!(posted(&h), ["key_down ctrl", "key_up ctrl"], "{end}");
    }
}

#[test]
fn release_lets_go_of_exactly_what_is_held() {
    let (mut c, mut brain, h) = drive(false);
    c.capture_once().unwrap();
    drain(&mut brain);
    for line in ["hold ctrl", "release control", "hold mouse", "move 10 10", "release mouse", "release shift", "release mouse"] {
        assert_eq!(run(&mut brain, &mut c, line)["ok"], json!(true), "{line}");
    }
    assert_eq!(posted(&h), ["key_down ctrl", "key_up ctrl", "mouse_down left", "mouse_move 10.5 10.5", "mouse_up left"]);
    for line in ["hold cmd", "hold shift", "hold mouse", "release all"] {
        run(&mut brain, &mut c, line);
    }
    assert_eq!(posted(&h)[3..], ["mouse_up left", "key_up shift", "key_up cmd"]);
    // A dry run plans the same, posts nothing and reports nothing released.
    let (mut c, mut brain, _h) = session(Mode::DryRun, false);
    c.capture_once().unwrap();
    drain(&mut brain);
    assert_eq!(run(&mut brain, &mut c, "hold mouse")["observed"]["planned"], json!(["mouse_down left"]));
    assert_eq!(run(&mut brain, &mut c, "release mouse")["observed"]["planned"], json!(["mouse_up left"]));
}

#[test]
fn input_that_fails_halfway_leaves_nothing_pressed() {
    struct Failing(std::rc::Rc<std::cell::RefCell<Vec<String>>>);
    impl Input for Failing {
        fn name(&self) -> &'static str {
            "failing"
        }
        fn post(&mut self, events: &[PlannedEvent], _: Mode, _: Option<TargetBinding>) -> Result<&'static str, String> {
            self.0.borrow_mut().extend(events.iter().map(ToString::to_string));
            if events.len() > 1 { Err("blocked".into()) } else { Ok("hid-events") }
        }
    }
    let seen = std::rc::Rc::default();
    let (client_end, brain_end) = mem_pair();
    let (mut backends, _h) = fakes::backends(None);
    backends.input = Box::new(Failing(std::rc::Rc::clone(&seen)));
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    (cfg.mode, cfg.drive_consent) = (Mode::Drive, true);
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    c.capture_once().unwrap();
    drain(&mut brain);
    assert_eq!(run(&mut brain, &mut c, "press cmd+t")["error"], json!("blocked"));
    assert_eq!(seen.borrow()[4..], ["key_up t", "key_up cmd"]);
}

#[test]
fn a_wait_waits_and_can_be_stopped() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    drain(&mut brain);
    let batch = json!({"cmds": [
        {"cmd_id": "c1", "line": "wait 150", "frame_seq": 1},
        {"cmd_id": "c2", "line": "press tab", "frame_seq": 1},
    ]});
    brain.say("computer.commands", batch.clone());
    let t0 = Instant::now();
    c.pump(T).unwrap();
    assert!(brain.idle(), "acknowledged before the wait was over");
    // The connection is serviced meanwhile, and the user working elsewhere does not stop it.
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    brain.expect("ax.result");
    assert_eq!(c.on_user_event(user(UserEventKind::MouseDown, 0.0)).unwrap(), Decision::Ignore);
    c.pump(Duration::from_secs(5)).unwrap();
    assert!((150..1000).contains(&t0.elapsed().as_millis()), "{:?}", t0.elapsed());
    let r = brain.expect("computer.command.results")["results"].clone();
    assert_eq!((r[0]["ok"].clone(), r[1]["observed"]["via"].clone()), (json!(true), json!("pid-events")));
    // Esc twice during a wait: the rest never runs.
    posted(&h);
    brain.say("computer.commands", batch);
    c.pump(T).unwrap();
    c.on_user_event(user(ESC, 1.0)).unwrap();
    c.on_user_event(user(ESC, 1.2)).unwrap();
    assert_eq!(brain.expect("computer.input.nack")["cmd_ids"], json!(["c1", "c2"]));
    std::thread::sleep(T);
    c.pump(T).unwrap();
    assert!(brain.idle() && posted(&h).is_empty());
}

#[test]
fn drive_input_stays_on_the_private_targets_windows() {
    let (mut c, mut brain, h) = drive(true); // window at 100,100 800x500; the frame shows 8 points around it
    c.capture_once().unwrap();
    drain(&mut brain);
    for line in ["click 1 1", "scroll 1 1 0 100", "drag 640 400 1 1", "hold mouse"] {
        let r = run(&mut brain, &mut c, line);
        assert!(r["error"].as_str().is_some_and(|e| e.starts_with("off_target_window")), "{line}: {r}");
    }
    assert!(posted(&h).is_empty());
    for line in ["click 640 400", "hold mouse", "move 700 400", "release mouse", "type \"x\""] {
        assert_eq!(run(&mut brain, &mut c, line)["ok"], json!(true), "{line}");
    }
    let p = posted(&h);
    assert_eq!((&p[3], p[4].as_str()), (&p[0], "mouse_down left"), "hold presses where the agent left the pointer");
}

#[test]
fn nothing_acts_on_or_reads_a_process_that_took_over_the_pid() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(button("Search", [600, 300, 80, 30], true));
    c.capture_once().unwrap();
    drain(&mut brain);
    h.alive.borrow_mut().insert(APP.pid, 999);
    let reads = h.ax_reads.borrow().len();
    let el = json!([{"cmd_id": "c1", "line": "press #1", "frame_seq": 1, "element": {"table": "t1", "n": 1}}]);
    assert_eq!(command(&mut brain, &mut c, el)[0]["error"], json!("no_target_app"));
    assert_eq!(run(&mut brain, &mut c, "click 640 400")["error"], json!("no_target_app"));
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["elements"], json!([]));
    assert!(h.acted.borrow().is_empty() && posted(&h).is_empty());
    assert_eq!(h.ax_reads.borrow().len(), reads);
}

/// Where the window is, and whether capture fails.
type Shared = std::rc::Rc<std::cell::RefCell<(f64, bool)>>;

/// A capture whose window list the test changes, and an accessibility reader that fails.
fn flaky() -> (Client<MemTransport>, Brain, FakeHandles, Shared) {
    struct Moving(fakes::FakeCapture, Shared);
    impl Capture for Moving {
        fn displays(&self) -> Vec<DisplayInfo> {
            self.0.displays()
        }
        fn display_bounds(&self, d: u32) -> Option<[f64; 4]> {
            self.0.display_bounds(d)
        }
        fn windows(&self) -> Vec<WindowInfo> {
            vec![WindowInfo { owner: APP, rect: [self.1.borrow().0, 100.0, 400.0, 300.0], on_screen: true }]
        }
        fn grab(&mut self, d: u32, plan: &CapturePlan) -> Result<Frame, String> {
            if self.1.borrow().1 { Err("display asleep".into()) } else { self.0.grab(d, plan) }
        }
    }
    struct NoAx;
    impl Accessibility for NoAx {
        fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Err("app is busy".into())
        }
        fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
            unreachable!()
        }
    }
    let state = std::rc::Rc::new(std::cell::RefCell::new((100.0, false)));
    let (client_end, brain_end) = mem_pair();
    let (mut backends, h) = fakes::backends(Some(APP));
    let capture = fakes::FakeCapture { owner: Some(APP), ..Default::default() };
    backends.capture = Box::new(Moving(capture, state.clone()));
    backends.ax = Box::new(NoAx);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private { display: 1, binding: APP, name: "FixtureApp".into() };
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    (c, brain, h, state)
}

#[test]
fn a_failed_read_or_an_unknown_event_does_not_end_the_session() {
    let (mut c, mut brain, _h, state) = flaky();
    assert!(c.capture_once().unwrap(), "the frame goes out without a table");
    drain(&mut brain);
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect("ax.result")["elements"], json!([]));
    state.borrow_mut().1 = true;
    assert!(!c.capture_once().unwrap());
    state.borrow_mut().1 = false;
    assert!(c.capture_once().unwrap());
    brain.say("computer.mood", json!({}));
    assert_eq!(c.pump(T).unwrap(), None);
    brain.say("say", json!({"text": "hi"}));
    c.pump(T).unwrap();
    assert_eq!(c.said, ["hi"]);
}

#[test]
fn a_click_planned_before_the_window_moved_is_stale() {
    let (mut c, mut brain, h, state) = flaky();
    c.capture_once().unwrap();
    state.borrow_mut().0 = 600.0;
    c.capture_once().unwrap();
    drain(&mut brain);
    assert_eq!(run(&mut brain, &mut c, "click 640 400")["error"], json!("stale_target"));
    assert_eq!(run(&mut brain, &mut c, "press tab")["ok"], json!(true), "keys have no point");
    assert_eq!(posted(&h), ["key_down tab", "key_up tab"]);
}

#[test]
fn a_slow_turn_still_finds_its_frame() {
    let (mut c, mut brain, _h) = session(Mode::DryRun, false);
    for _ in 0..60 {
        c.capture_once().unwrap();
    }
    drain(&mut brain);
    assert_eq!(run(&mut brain, &mut c, "click 640 360")["ok"], json!(true));
}
