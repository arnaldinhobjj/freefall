//! Decider contract and the offline heuristic decider. Port of
//! `decide/base.py` and `decide/local.py`.
//!
//! A decider answers bounded, typed questions (predicate, choice, score).
//! Remote backends (OpenAI Decisions, structured output, Jev) stay in Python
//! for now; they plug in here through the [`Decider`] trait.

use std::borrow::Cow;
use std::collections::BTreeSet;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use fancy_regex::{Captures, Regex};

use crate::mapping::Frame;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Predicate,
    Choice,
    Score,
}

impl Kind {
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Predicate => "predicate",
            Kind::Choice => "choice",
            Kind::Score => "score",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Question {
    pub name: String,
    pub kind: Kind,
    pub instructions: String,
    /// For choice.
    pub options: Option<Vec<String>>,
    /// For score (2-10).
    pub levels: Option<u32>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Answer {
    pub name: String,
    pub kind: String,
    pub probability: Option<f64>,
    pub choice: Option<String>,
    /// Choice probabilities, in the question's option order.
    pub probabilities: Option<Vec<(String, f64)>>,
    /// Score, 0 .. levels-1 (may be fractional).
    pub score: Option<f64>,
    pub latency_ms: f64,
    pub backend: String,
    pub confidence: Option<f64>,
}

/// Why a decider gave no answers.
#[derive(Clone, Debug, PartialEq)]
pub enum DecideError {
    Timeout,
    Failed(String),
}

impl DecideError {
    /// Short name for logs, like the Python exception's type name.
    pub fn kind(&self) -> &str {
        match self {
            DecideError::Timeout => "TimeoutError",
            DecideError::Failed(k) => k,
        }
    }
}

/// A backend that answers questions about `text` (and, for remote backends,
/// the screenshots the caller holds). Implementations must return within
/// `timeout` or give [`DecideError::Timeout`].
pub trait Decider {
    fn name(&self) -> &str;
    fn decide(
        &self,
        questions: &[Question],
        text: &str,
        images: &[&Frame],
        timeout: Duration,
    ) -> Result<Vec<Answer>, DecideError>;
}

// The five standard questions: wording in one place so every backend sees
// identical instructions.

pub fn addressed_to_agent() -> Question {
    Question {
        name: "addressed_to_agent".into(),
        kind: Kind::Predicate,
        instructions: "Is this transcript chunk a request or instruction addressed to the computer \
assistant (as opposed to background talk, a phone call, or the user talking \
to someone else)?"
            .into(),
        options: None,
        levels: None,
    }
}

pub fn target(options: Vec<String>) -> Question {
    Question {
        name: "target".into(),
        kind: Kind::Choice,
        instructions: "The user referred to something on screen (for example 'this' or 'that'). \
Which candidate element do they most likely mean?"
            .into(),
        options: Some(options),
        levels: None,
    }
}

pub fn step_done() -> Question {
    Question {
        name: "step_done".into(),
        kind: Kind::Predicate,
        instructions: "Looking at the latest screenshot, has the expected effect described in the \
text happened?"
            .into(),
        options: None,
        levels: None,
    }
}

pub fn risk(levels: u32) -> Question {
    Question {
        name: "risk".into(),
        kind: Kind::Score,
        instructions: "Is executing this computer action right now irreversible and high-risk? High \
only for: sending a message, email or post (pressing Send, or Return in a \
message box), deleting files or data, purchases and payments, entering a \
password or other credentials. Everything else is low, even when it changes \
something: opening, navigating, scrolling, typing into ordinary fields, \
editing a draft, saving, closing or quitting an app, dragging, copying, pasting."
            .into(),
        options: None,
        levels: Some(levels),
    }
}

pub fn needs_replan() -> Question {
    Question {
        name: "needs_replan".into(),
        kind: Kind::Predicate,
        instructions: "Given the latest screenshot and the plan in the text, is the plan stale \
(the screen changed in a way that makes the remaining steps wrong, e.g. a \
dialog, error, login wall or a different app appeared)?"
            .into(),
        options: None,
        levels: None,
    }
}

fn re(p: &str) -> Regex {
    Regex::new(p).expect("valid pattern")
}

/// Irreversible, high-risk actions only: the kinds in decide/taxonomy.py
/// (send, pay, delete, credentials, grant access, shut down), one pattern.
pub static RISKY: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)\b(send|sent|reply|forward|publish|post|tweet|submit|buy|purchase|pay|payment|checkout|place\s+order|order\s+now|transfer|wire|subscribe|delete|remove|erase|trash|empty\s+trash|permanently|uninstall|format|rm\s+-rf|drop\s+table|discard|password|passcode|credentials?|authorize|grant\s+access|make\s+public|change\s+permissions|shut\s+down|factory\s+reset)\b",
    )
});
pub static MILD: LazyLock<Regex> =
    LazyLock::new(|| re(r"(?i)\b(save|download|install|accept|allow|share|invite|reply|forward|close|quit)\b"));
pub static IMPERATIVE: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)\b(open|search|click|go to|find|show|type|scroll|close|play|send|write|move|start|stop|can you|could you|please|help me|let'?s|freefall)\b",
    )
});
/// Python's `\w+`.
static WORD: LazyLock<Regex> = LazyLock::new(|| re(r"[\p{L}\p{N}_]+"));
/// Characters the two regex engines class differently: combining marks and
/// joiners (word characters here, not in Python), numerals such as "²" (the
/// reverse), and the four separators that only Python counts as `\s`.
static CLASSED_APART: LazyLock<Regex> =
    LazyLock::new(|| re(r"(?P<mark>[\w&&[^\p{L}\p{N}_]])|(?P<num>[\p{N}&&[^\w]])|[\x1c-\x1f]"));

/// `text` with those characters replaced by ones both engines class as
/// Python does, so `\b`, `\w` and `\s` find the same places: in Thai or Hindi
/// a word often ends in a combining mark, and `\bsudo` right after it
/// matches in Python only. Byte offsets stay the same.
pub(crate) fn word_view(text: &str) -> Cow<'_, str> {
    if text.bytes().all(|b| b.is_ascii() && !(0x1c..=0x1f).contains(&b)) {
        return Cow::Borrowed(text);
    }
    CLASSED_APART.replace_all(text, |c: &Captures<str>| {
        let word = c.name("num").is_some();
        match (c[0].len(), word) {
            (1, _) => " ",
            (2, true) => "\u{e9}",
            (2, false) => "\u{d7}",
            (3, true) => "\u{4e00}",
            (3, false) => "\u{fffd}",
            (_, true) => "\u{20000}",
            (_, false) => "\u{1f600}",
        }
        .to_string()
    })
}

/// [`word_view`] for a case-insensitive pattern: Python also lets the
/// Turkish dotted and dotless i match "i". For finding only: offsets move.
pub(crate) fn icase_view(text: &str) -> Cow<'_, str> {
    let view = word_view(text);
    if view.contains(['\u{130}', '\u{131}']) { Cow::Owned(view.replace(['\u{130}', '\u{131}'], "i")) } else { view }
}

fn found(r: &Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

/// Offline risk, `0 .. levels-1`.
pub fn risk_level(text: &str, levels: u32) -> f64 {
    let top = levels as i64 - 1;
    let text = &icase_view(text);
    if found(&RISKY, text) {
        return top as f64;
    }
    if found(&MILD, text) {
        return 1.max(top.div_euclid(2)) as f64;
    }
    0.0
}

fn words(s: &str) -> BTreeSet<String> {
    WORD.find_iter(&s.to_lowercase()).filter_map(Result::ok).map(|m| m.as_str().to_string()).collect()
}

/// Offline heuristic decider. No network, instant, deliberately conservative.
#[derive(Clone, Copy, Debug, Default)]
pub struct LocalDecider;

impl LocalDecider {
    pub fn answer(&self, questions: &[Question], text: &str) -> Vec<Answer> {
        let start = Instant::now();
        questions
            .iter()
            .map(|q| {
                let mut a =
                    Answer { name: q.name.clone(), kind: q.kind.as_str().into(), backend: "local".into(), ..Default::default() };
                match q.kind {
                    Kind::Predicate => {
                        a.probability = Some(match q.name.as_str() {
                            "addressed_to_agent" => {
                                if found(&IMPERATIVE, &icase_view(text)) {
                                    0.85
                                } else {
                                    0.3
                                }
                            }
                            "needs_replan" => 0.1,
                            _ => 0.5,
                        });
                    }
                    Kind::Choice => {
                        let opts = q.options.clone().unwrap_or_default();
                        let w = words(text);
                        let scores: Vec<f64> = opts.iter().map(|o| w.intersection(&words(o)).count() as f64 + 0.01).collect();
                        let total: f64 = scores.iter().sum();
                        let total = if total == 0.0 { 1.0 } else { total };
                        // Python dict semantics: a repeated option keeps its first slot, last value.
                        let mut probs: Vec<(String, f64)> = Vec::new();
                        for (o, s) in opts.iter().zip(&scores) {
                            match probs.iter_mut().find(|(k, _)| k == o) {
                                Some(slot) => slot.1 = s / total,
                                None => probs.push((o.clone(), s / total)),
                            }
                        }
                        // max() keeps the first of equal values.
                        let mut best: Option<&(String, f64)> = None;
                        for p in &probs {
                            if best.is_none_or(|b| p.1 > b.1) {
                                best = Some(p);
                            }
                        }
                        a.choice = best.map(|b| b.0.clone());
                        a.probabilities = Some(probs);
                    }
                    Kind::Score => a.score = Some(risk_level(text, q.levels.filter(|l| *l > 0).unwrap_or(5))),
                }
                a.latency_ms = start.elapsed().as_secs_f64() * 1000.0;
                a
            })
            .collect()
    }
}

impl Decider for LocalDecider {
    fn name(&self) -> &str {
        "local"
    }

    fn decide(
        &self,
        questions: &[Question],
        text: &str,
        _images: &[&Frame],
        _timeout: Duration,
    ) -> Result<Vec<Answer>, DecideError> {
        Ok(self.answer(questions, text))
    }
}
