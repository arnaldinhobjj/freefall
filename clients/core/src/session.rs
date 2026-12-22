//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends};
use crate::lines::{self, Button, Line, canonical_key};
use crate::media::{self, MediaKind};
use crate::plan::{self, Mapping, PlannedEvent};
use crate::privacy::{self, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.1".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
        }
    }
}

/// At one frame a second, a planner may take this many seconds over a turn
/// before its frame is forgotten (the Swift client keeps as many).
const KEEP_FRAMES: usize = 64;
const KEEP_TABLES: usize = 8;

/// One `computer.commands` message being run.
struct Batch {
    cmds: VecDeque<WireCommand>,
    results: Vec<CommandResult>,
    /// The first command is a wait that ends then.
    wait_until: Option<Instant>,
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    last_table: Option<(Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    batches: VecDeque<Batch>,
    /// The down events of keys and buttons the agent holds, in press order.
    held: Vec<PlannedEvent>,
    /// Where the agent last put the pointer, in global points.
    pointer: Option<(f64, f64)>,
    stopped: bool,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            batches: VecDeque::new(),
            held: Vec::new(),
            pointer: None,
            stopped: false,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        let create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays: self.b.capture.displays(),
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode == Mode::DryRun { "dry-run".into() } else { self.b.input.name().into() },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Some(BrainEvent::SessionCreated(c)) = self.pump(deadline - Instant::now())? {
                return Ok(c);
            }
        }
        Err("no session.created from the brain".into())
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        let frame = match self.b.capture.grab(display, &plan) {
            Ok(f) => f,
            Err(why) => {
                self.log.push(format!("no frame: {why}"));
                return Ok(false);
            }
        };
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log.push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t.send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((seq, Mapping { region: plan.region, frame: size }));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        }
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = match self.b.ax.tree(target, region, size) {
            Ok(t) => t,
            Err(why) => {
                self.log.push(format!("no element table: {why}"));
                return Ok(()); // the brain works from the frame alone
            }
        };
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        if self.last_table.as_ref() == Some(&(elements.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements { table, frame_seq: seq, frame: size, elements: None, truncated: None, unchanged: Some(true) },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), size));
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Receive and handle at most one message, and finish a `wait` that is
    /// due. Err means the connection is over; an event this client cannot
    /// read is logged and skipped (a newer brain may send more kinds).
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let due = self.batches.front().and_then(|b| b.wait_until);
        let timeout = due.map_or(timeout, |t| timeout.min(t.saturating_duration_since(Instant::now())));
        let event = match self.t.recv(timeout)? {
            None | Some(Incoming::Binary(_)) => None, // agent voice: not in this skeleton
            Some(Incoming::Closed) => return Err("brain closed the session".into()),
            Some(Incoming::Text(t)) => match BrainEvent::parse(&t) {
                Ok(event) => {
                    self.handle(&event)?;
                    Some(event)
                }
                Err(why) => {
                    self.log.push(format!("event skipped: {why}"));
                    None
                }
            },
        };
        self.run_batches()?;
        Ok(event)
    }

    /// Run queued commands up to a wait that is not over yet. A wait never
    /// blocks, so Esc and new events still get through during it.
    fn run_batches(&mut self) -> Result<(), String> {
        while let Some(mut b) = self.batches.pop_front() {
            while let Some(c) = b.cmds.front() {
                if b.wait_until.is_none()
                    && let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                {
                    b.wait_until = Some(Instant::now() + Duration::from_millis(ms));
                }
                if !self.stopped && b.wait_until.is_some_and(|t| Instant::now() < t) {
                    self.batches.push_front(b);
                    return Ok(());
                }
                b.wait_until = None;
                let result = self.execute(c);
                b.results.push(result);
                b.cmds.pop_front();
            }
            self.results.extend(b.results.iter().cloned());
            self.send(ev::COMMAND_RESULTS, &CommandResults { results: b.results })?;
        }
        Ok(())
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if l.label == "Paused" || l.label == "Listening" {
                    // No task is running any more: drop its commands, let go of its keys.
                    self.halt();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self.log.push(format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                self.batches.push_back(Batch { cmds: c.cmds.clone().into(), results: Vec::new(), wait_until: None });
            }
            BrainEvent::ConfirmRequest(r) => {
                let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                self.log.push(format!("confirm {:?}: {}", approved, r.summary));
                self.send(ev::CONFIRM_REPLY, &ConfirmReply { confirm_id: r.confirm_id.clone(), approved })?;
            }
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements; without one, nothing (no other app is read).
                let target = self.binding().filter(|t| self.target_alive(*t));
                let (elements, frame) = match (target, self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => match self.b.ax.tree(target, m.region, m.frame) {
                        Ok(tree) => (privacy::element_table(&tree, target, m.frame).0, Some(m.frame)),
                        Err(why) => {
                            self.log.push(format!("no elements: {why}"));
                            (Vec::new(), None)
                        }
                    },
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(ev::AX_RESULT, &AxResult { query_id: q.query_id.clone(), app, elements, frame })?;
            }
            BrainEvent::TaskUpdated(_) | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        let outcome = self.run(c);
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult { cmd_id: c.cmd_id.clone(), ok: true, at, error: None, observed: Some(observed) },
            Err(error) => CommandResult { cmd_id: c.cmd_id.clone(), ok: false, at, error: Some(error), observed: None },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if target.is_some_and(|t| !self.target_alive(t)) {
            return Err("no_target_app".into());
        }
        if line.is_element() {
            return self.run_element(c, &line);
        }
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self.frames.iter().find(|(s, _)| *s == seq).map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        if line.point().is_some()
            && let Some((_, now)) = self.frames.back()
            && now.frame == mapping.frame
            && now.region != mapping.region
        {
            // The target's window moved since. Its picture is the same, so the brain cannot tell.
            return Err("stale_target".into());
        }
        let events = match &line {
            Line::Hold { key } => self.hold_events(key),
            Line::Release { key } => self.release_events(key),
            _ => plan::plan(&line, &mapping)?,
        };
        if self.cfg.mode == Mode::DryRun {
            self.track(&events, true);
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        if events.is_empty() {
            return Ok(json!({ "via": "noop" })); // already held, or nothing held to release
        }
        let events = self.keep_on_target(events)?;
        let via = self.post(&events)?;
        Ok(json!({ "via": via }))
    }

    /// Is the bound app instance still the one the user picked? False for
    /// good once the frame guard tripped.
    fn target_alive(&self, t: TargetBinding) -> bool {
        self.guard.tripped().is_none() && self.b.probe.start_time(t.pid) == Some(t.start_time)
    }

    /// Drive mode with a bound target: system input lands on whatever is
    /// under the pointer, so refuse a press or scroll outside the target's
    /// windows (the frame's padding, a gap between two windows).
    fn keep_on_target(&self, mut events: Vec<PlannedEvent>) -> Result<Vec<PlannedEvent>, String> {
        let Some(target) = self.binding().filter(|_| self.cfg.mode == Mode::Drive) else { return Ok(events) };
        const REFUSED: &str = "off_target_window: that point is not on the target app's windows";
        if matches!(events[0], PlannedEvent::MouseDown { .. }) {
            // `hold mouse` presses where the pointer is: put it where the agent left it.
            let (x, y) = self.pointer.ok_or(REFUSED)?;
            events.insert(0, PlannedEvent::MouseMove { x, y });
        }
        let windows = self.b.capture.windows();
        let mut at = None;
        for e in &events {
            match e {
                PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
                PlannedEvent::MouseDown { .. } | PlannedEvent::MouseUp { .. } | PlannedEvent::Scroll { .. } => {
                    let Some((x, y)) = at else { continue }; // a release alone always goes through
                    let on = |r: [f64; 4]| x >= r[0] && x < r[0] + r[2] && y >= r[1] && y < r[1] + r[3];
                    if !windows.iter().any(|w| w.owner == target && w.on_screen && on(w.rect)) {
                        return Err(REFUSED.into());
                    }
                }
                _ => {}
            }
        }
        Ok(events)
    }

    /// Post input and keep track of what stays pressed.
    fn post(&mut self, events: &[PlannedEvent]) -> Result<&'static str, String> {
        let posted = self.b.input.post(events, self.cfg.mode, self.binding());
        self.track(events, posted.is_ok());
        if posted.is_err() {
            self.release_all();
        }
        posted
    }

    fn track(&mut self, events: &[PlannedEvent], posted: bool) {
        for e in events {
            match e {
                PlannedEvent::KeyDown { .. } | PlannedEvent::MouseDown { .. } => self.held.push(e.clone()),
                // After an error, how far it got is unknown: count everything pressed as held.
                PlannedEvent::KeyUp { .. } | PlannedEvent::MouseUp { .. } if posted => {
                    if let Some(i) = self.held.iter().rposition(|d| release_of(d) == *e) {
                        self.held.remove(i);
                    }
                }
                PlannedEvent::MouseMove { x, y } => self.pointer = Some((*x, *y)),
                _ => {}
            }
        }
    }

    fn hold_events(&self, key: &str) -> Vec<PlannedEvent> {
        let down = match key {
            "mouse_left" => PlannedEvent::MouseDown { button: Button::Left },
            "mouse_right" => PlannedEvent::MouseDown { button: Button::Right },
            "mouse_middle" => PlannedEvent::MouseDown { button: Button::Middle },
            _ => PlannedEvent::KeyDown { key: key.into() },
        };
        let already = self.held.iter().any(|h| match (h, &down) {
            (PlannedEvent::KeyDown { key: a }, PlannedEvent::KeyDown { key: b }) => canonical_key(a) == canonical_key(b),
            (PlannedEvent::MouseDown { .. }, PlannedEvent::MouseDown { .. }) => true, // one button at a time
            _ => false,
        });
        if already { Vec::new() } else { vec![down] }
    }

    fn release_events(&self, key: &str) -> Vec<PlannedEvent> {
        let wanted = |e: &&PlannedEvent| match e {
            PlannedEvent::MouseDown { .. } => matches!(key, "mouse" | "all"),
            PlannedEvent::KeyDown { key: k } => key == "all" || canonical_key(k) == canonical_key(key),
            _ => false,
        };
        self.held.iter().rev().filter(wanted).map(release_of).collect()
    }

    /// Release what the agent holds down; returns the names for the NACK.
    fn release_all(&mut self) -> Vec<String> {
        let held = std::mem::take(&mut self.held);
        if self.cfg.mode == Mode::DryRun {
            return Vec::new(); // only planned, never pressed
        }
        // One at a time, so that one that fails does not keep the others down.
        for down in held.iter().rev() {
            if let Err(why) = self.b.input.post(&[release_of(down)], self.cfg.mode, self.binding()) {
                self.log.push(format!("release failed: {why}"));
            }
        }
        held.iter()
            .map(|e| match e {
                PlannedEvent::MouseDown { button: Button::Left } => "mouse_left".into(),
                PlannedEvent::MouseDown { button: Button::Right } => "mouse_right".into(),
                PlannedEvent::MouseDown { button: Button::Middle } => "mouse_middle".into(),
                PlannedEvent::KeyDown { key } => key.clone(),
                other => other.to_string(),
            })
            .collect()
    }

    /// Drop commands still waiting and release held input. Returns the ids
    /// that will get no result, and what was released.
    fn halt(&mut self) -> (Vec<String>, Vec<String>) {
        let mut ids = Vec::new();
        for b in self.batches.drain(..) {
            ids.extend(b.results.into_iter().map(|r| r.cmd_id));
            ids.extend(b.cmds.into_iter().map(|c| c.cmd_id));
        }
        (ids, self.release_all())
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (e.title.as_ref(), e.label.as_ref(), e.placeholder.as_ref(), e.id.as_ref())
                    == (el.title.as_ref(), el.label.as_ref(), el.placeholder.as_ref(), el.id.as_ref())
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        let via = self.b.ax.act(target, &current, &action)?;
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight. Both
    /// release every key and button the agent holds down.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        // In background mode the user keeps working in other apps: only Esc twice stops the agent.
        let busy = match self.cfg.mode {
            Mode::Background => false,
            Mode::DryRun => !self.batches.is_empty(),
            Mode::Drive => !self.batches.is_empty() || !self.held.is_empty(),
        };
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        let (cmd_ids, released) = self.halt();
        self.send(ev::INPUT_NACK, &InputNack { scope, cmd_ids, released })?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(&mut self, held: Vec<String>, pointer: Point, frontmost: Option<TargetBinding>) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::CLIENT_STATE, &state)
    }
}

/// The event that lets go of a held key or button.
fn release_of(down: &PlannedEvent) -> PlannedEvent {
    match down {
        PlannedEvent::MouseDown { button } => PlannedEvent::MouseUp { button: *button },
        PlannedEvent::KeyDown { key } => PlannedEvent::KeyUp { key: key.clone() },
        other => other.clone(),
    }
}

/// However the session ends (brain gone, error, quit), nothing stays pressed.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        self.release_all();
    }
}
