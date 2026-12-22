//! The six per-action clocks. Port of `clock.py`.
//!
//! observation (frame -> request), transport (request -> headers), inference
//! (headers -> first token of the line), dispatch (line done -> event
//! posted, includes the safety gate), app_response (event -> first changed
//! frame), feedback (that frame -> next request including it). `line` is
//! first token -> newline; `total` is frame -> dispatched.

use std::time::Instant;

use crate::py::py_round1;

pub const CLOCKS: &[&str] = &["observation", "transport", "inference", "dispatch", "app_response", "feedback"];

/// Seconds since session start on the monotonic clock.
#[derive(Clone, Copy, Debug)]
pub struct SessionClock {
    t0: Instant,
}

impl Default for SessionClock {
    fn default() -> Self {
        SessionClock { t0: Instant::now() }
    }
}

impl SessionClock {
    pub fn now(&self) -> f64 {
        self.t0.elapsed().as_secs_f64()
    }

    pub fn from_instant(&self, i: Instant) -> f64 {
        match i.checked_duration_since(self.t0) {
            Some(d) => d.as_secs_f64(),
            None => -self.t0.duration_since(i).as_secs_f64(), // before the session, as in Python
        }
    }
}

pub fn ms(a: Option<f64>, b: Option<f64>) -> Option<f64> {
    Some(py_round1((b? - a?) * 1000.0))
}

/// Session-clock marks (seconds) for one command.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ActionTiming {
    pub turn: i64,
    pub index: i64,
    pub command: String,
    pub frame_t: Option<f64>,
    pub request_t: Option<f64>,
    pub headers_t: Option<f64>,
    pub line_start_t: Option<f64>,
    pub line_done_t: Option<f64>,
    pub dispatched_t: Option<f64>,
    pub app_response_t: Option<f64>,
    pub feedback_t: Option<f64>,
}

impl ActionTiming {
    /// Derived clocks in ms, in a fixed order: the six, then line and total.
    pub fn clocks(&self) -> Vec<(&'static str, Option<f64>)> {
        let headers = self.headers_t.or(self.request_t);
        vec![
            ("observation", ms(self.frame_t, self.request_t)),
            ("transport", ms(self.request_t, self.headers_t)),
            ("inference", ms(headers, self.line_start_t)),
            ("dispatch", ms(self.line_done_t, self.dispatched_t)),
            ("app_response", ms(self.dispatched_t, self.app_response_t)),
            ("feedback", ms(self.app_response_t, self.feedback_t)),
            ("line", ms(self.line_start_t, self.line_done_t)),
            ("total", ms(self.frame_t, self.dispatched_t)),
        ]
    }

    pub fn clock(&self, name: &str) -> Option<f64> {
        self.clocks().into_iter().find(|(n, _)| *n == name).and_then(|(_, v)| v)
    }

    /// `obs=12 net=80 inf=150 line=20 disp=3 app=40 fb=- total=265 ms`
    pub fn format(&self) -> String {
        let f = |name: &str, short: &str| match self.clock(name) {
            None => format!("{short}=-"),
            Some(v) => format!("{short}={}", fmt0(v)),
        };
        [
            f("observation", "obs"),
            f("transport", "net"),
            f("inference", "inf"),
            f("line", "line"),
            f("dispatch", "disp"),
            f("app_response", "app"),
            f("feedback", "fb"),
            f("total", "total"),
        ]
        .join(" ")
            + " ms"
    }
}

/// Python's `f"{v:.0f}"`: half to even on the exact value, and `-0` for
/// small negatives.
fn fmt0(v: f64) -> String {
    format!("{v:.0}")
}
