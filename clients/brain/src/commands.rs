//! Line-command grammar, incremental parser and validation. Port of
//! `commands.py`; see that module for the full grammar.
//!
//! One command per line; a line is executed as soon as its newline arrives.
//! Coordinates are screenshot pixels. The parser is lenient with what models
//! actually write: bullets, numbering, backticks, code fences, commas between
//! numbers, `click(10, 20)` and smart quotes are accepted. Prose lines that do
//! not start with a verb are ignored (kept in [`LineParser::prose`]).
//!
//! Like Python's `\d`, numbers may use any script's decimal digits.

use std::sync::LazyLock;

use fancy_regex::Regex;
use serde_json::{Map, Value, json};

use crate::Platform;
use crate::elements::ElementTable;
use crate::keys::{is_modifier, normalize_key_for, parse_combo_for, wire_combo};
use crate::py::{ascii_digits, clen, is_printable, py_round, repr, split_ws, strip, take};

pub const INK_VERBS: &[&str] = &["circle", "arrow", "highlight", "clear"];
pub const VERBS: &[&str] = &[
    "move",
    "click",
    "double",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "wait",
    "inspect",
    "say",
    "done",
    "task",
    "note",
    "point",
    "focus",
    "open",
    "ink",
    "callout",
    "draw",
    "panel",
    "circle",
    "arrow",
    "highlight",
    "clear",
];
pub const VERB_ALIASES: &[(&str, &str)] = &[
    ("doubleclick", "double"),
    ("double_click", "double"),
    ("dblclick", "double"),
    ("rightclick", "click"),
    ("right_click", "click"),
    ("mouse_move", "move"),
    ("hover", "move"),
    ("key", "press"),
    ("hotkey", "press"),
    ("keypress", "press"),
    ("sleep", "wait"),
    ("finish", "done"),
    ("write", "type"),
];
/// Element commands (internal verbs; the wire line is `press #N`, `type #N "..."`, `focus #N`).
pub const ELEMENT_VERBS: &[&str] = &["el_press", "el_type", "el_focus"];
/// Commands that change the outside world (used by safety and timing).
pub const MUTATING: &[&str] =
    &["click", "double", "drag", "type", "press", "hold", "scroll", "open", "el_press", "el_type", "el_focus"];
pub const POINTER: &[&str] = &["move", "click", "double", "drag", "scroll", "inspect"];
/// Guide mode shows, it never acts.
pub const SHOW_VERBS: &[&str] = &["point_at", "el_point", "callout", "draw", "panel", "circle", "arrow", "highlight", "clear"];
pub const ELEMENT_REF_VERBS: &[&str] = &["el_press", "el_type", "el_focus", "el_point"];
pub const COORD_VERBS: &[&str] =
    &["move", "click", "double", "drag", "scroll", "inspect", "point_at", "circle", "arrow", "highlight", "callout", "draw"];
/// Everything Guide mode lets through; anything else is refused.
pub const GUIDE_VERBS: &[&str] = &[
    "say",
    "done",
    "note",
    "task",
    "wait",
    "wait_until",
    "inspect",
    "point_at",
    "el_point",
    "callout",
    "draw",
    "panel",
    "circle",
    "arrow",
    "highlight",
    "clear",
];
/// A floating text box on the overlay (the brain draws it; the client never gets a `callout` line).
pub const CALLOUT_SIZES: &[&str] = &["small", "medium", "large"];
pub const CALLOUT_SIDES: &[&str] = &["above", "below", "left", "right"];
pub const CALLOUT_COLORS: &[(&str, &str)] = &[
    ("blue", "#4285ff"),
    ("green", "#22a06b"),
    ("orange", "#f08c2e"),
    ("red", "#e5484d"),
    ("purple", "#8e4ec6"),
    ("yellow", "#f5c518"),
];
pub const MAX_CALLOUT_CHARS: usize = 160;
/// A freehand stroke through these points, and a card at the side of the screen.
pub const MAX_DRAW_POINTS: usize = 60;
pub const MAX_PANEL_TITLE: usize = 60;
pub const MAX_PANEL_CHARS: usize = 600;
pub const STRING_VERBS: &[&str] = &["type", "say", "done", "note", "point", "open"];
pub const MAX_WAIT_MS: i64 = 10_000;
pub const MAX_TYPE_CHARS: usize = 2_000;
pub const MAX_POINT_CHARS: usize = 200;
pub const MAX_OPEN_CHARS: usize = 200;
pub const MAX_LABEL_CHARS: usize = 120;
pub const MAX_ELEMENT_ID: i64 = 100_000;

const NUM: &str = r"-?\d+(?:\.\d+)?";
// Python's `\s` also matches U+001C to U+001F, which Rust's does not.
const SP: &str = r"\s\x1C-\x1F";

fn re(p: &str) -> Regex {
    Regex::new(p).expect("valid pattern")
}

// `[^\p{L}\p{N}_]` after a word stands for Python's `\b`. Rust's `\b` counts
// combining marks as word characters but not numbers like U+00B2.
static ELEMENT: LazyLock<Regex> = LazyLock::new(|| re(r"(?s)^#(\d{1,6})((?:[^\p{L}\p{N}_].*)?)$"));
static PREFIX: LazyLock<Regex> = LazyLock::new(|| re(&format!(r"^[{SP}]*(?:[-*•>]+[{SP}]*|\d+[.)][{SP}]+)?(`*)")));
/// "press cmd+`" names the backtick key: that backtick is not markdown.
static BACKTICK_KEY: LazyLock<Regex> =
    LazyLock::new(|| re(&format!(r"(?i)^(?:press|key|hotkey|keypress)[{SP}]+(?:[^`]*\+[{SP}]*)?`$")));
static CALL: LazyLock<Regex> = LazyLock::new(|| re(&format!(r"^([A-Za-z_]+)\((.*)\)[{SP}]*;?$")));
static VERB_LINE: LazyLock<Regex> = LazyLock::new(|| re(r"^([A-Za-z_]+)((?:[^\p{L}\p{N}_\n].*)?)$"));
static NUM_PREFIX: LazyLock<Regex> = LazyLock::new(|| re(&format!("^{NUM}")));
static NUM_FULL: LazyLock<Regex> = LazyLock::new(|| re(&format!("^{NUM}$")));
static POINT_XY: LazyLock<Regex> = LazyLock::new(|| re(&format!(r"(?s)^({NUM})[{SP},]+({NUM})(.*)$")));
static SPLIT: LazyLock<Regex> = LazyLock::new(|| re(&format!("[{SP},]+")));
static HEX_COLOR: LazyLock<Regex> = LazyLock::new(|| re(r"^#[0-9a-f]{6}$"));
static CLICK_COUNT: LazyLock<Regex> = LazyLock::new(|| re(r"^x[1-3]$"));
static TASK_ID: LazyLock<Regex> = LazyLock::new(|| re(r"^[0-9]{1,18}$"));
static FENCE_TAG: LazyLock<Regex> = LazyLock::new(|| re(r"^[A-Za-z0-9_-]+$"));

fn is_match(r: &Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

fn has(list: &[&str], s: &str) -> bool {
    list.contains(&s)
}

/// Double-quoted, with the escapes `unquote` (and the Swift parser) read.
pub fn quote(text: &str) -> String {
    let s = text.replace('\\', "\\\\").replace('"', "\\\"").replace('\n', "\\n").replace('\t', "\\t");
    format!("\"{s}\"")
}

/// The element's visible name: title, label, placeholder, then id.
pub fn element_name(el: &Map<String, Value>) -> String {
    for k in ["title", "label", "placeholder", "id"] {
        if let Some(Value::String(v)) = el.get(k) {
            let v = strip(v);
            if !v.is_empty() {
                return v.to_string();
            }
        }
    }
    String::new()
}

/// `AXButton` -> `button`, `AXTextField` -> `textfield`.
pub fn element_role(el: &Map<String, Value>) -> String {
    let r = match el.get("role") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(v) if v.as_bool() == Some(false) => String::new(),
        Some(v) => v.to_string(),
    };
    let r = r.strip_prefix("AX").unwrap_or(&r).to_lowercase();
    if r.is_empty() { "element".into() } else { r }
}

/// One parsed, validated command.
#[derive(Clone, Debug, PartialEq)]
pub struct Command {
    pub verb: String,
    pub args: Map<String, Value>,
    pub raw: String,
    pub index: usize,
    /// The line as the model wrote it, when `raw` was rewritten.
    pub source: Option<String>,
}

impl Command {
    pub fn new(verb: &str, args: Value, raw: &str, index: usize) -> Self {
        let args = match args {
            Value::Object(m) => m,
            _ => Map::new(),
        };
        Command { verb: verb.into(), args, raw: raw.into(), index, source: None }
    }

    pub fn as_written(&self) -> &str {
        self.source.as_deref().unwrap_or(&self.raw)
    }

    pub fn int(&self, k: &str) -> i64 {
        self.args.get(k).and_then(Value::as_i64).unwrap_or(0)
    }

    pub fn str_arg(&self, k: &str) -> &str {
        self.args.get(k).and_then(Value::as_str).unwrap_or("")
    }

    pub fn keys(&self) -> Vec<&str> {
        match self.args.get("keys") {
            Some(Value::Array(a)) => a.iter().filter_map(Value::as_str).collect(),
            _ => Vec::new(),
        }
    }

    pub fn element(&self) -> Option<&Map<String, Value>> {
        self.args.get("element").and_then(Value::as_object)
    }
}

/// What an element id stands for: `button "Send"` (name capped at 80
/// characters), or "" for other commands. Untrusted app text.
pub fn element_text(cmd: &Command) -> String {
    if !has(ELEMENT_REF_VERBS, &cmd.verb) {
        return String::new();
    }
    let Some(el) = cmd.element().filter(|e| !e.is_empty()) else { return String::new() };
    let name = element_name(el);
    let role = element_role(el);
    if name.is_empty() { role } else { format!("{role} {}", quote(take(&name, 80))) }
}

/// The line plus what an element id stands for: `press #12 (button "Send")`.
pub fn describe_command(cmd: &Command) -> String {
    let what = element_text(cmd);
    if what.is_empty() { cmd.raw.clone() } else { format!("{} ({what})", cmd.raw) }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Rejected {
    pub raw: String,
    pub reason: String,
    pub index: usize,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Parsed {
    Command(Command),
    Rejected(Rejected),
}

impl Parsed {
    pub fn command(&self) -> Option<&Command> {
        match self {
            Parsed::Command(c) => Some(c),
            Parsed::Rejected(_) => None,
        }
    }
}

fn first_char(s: &str) -> Option<char> {
    s.chars().next()
}

fn is_quote(c: Option<char>) -> bool {
    matches!(c, Some('"') | Some('\''))
}

fn quoted(s: &str) -> bool {
    clen(s) >= 2 && is_quote(first_char(s)) && first_char(s) == s.chars().last()
}

/// Strip one pair of matching quotes and read `\n \t \" \' \\` escapes.
pub fn unquote(text: &str) -> String {
    let s = strip(text);
    if !quoted(s) {
        return s.to_string();
    }
    let inner: Vec<char> = s.chars().collect();
    let inner = &inner[1..inner.len() - 1];
    let mut out = String::with_capacity(inner.len());
    let mut i = 0;
    while i < inner.len() {
        let ch = inner[i];
        if ch == '\\' && i + 1 < inner.len() {
            match inner[i + 1] {
                'n' => out.push('\n'),
                't' => out.push('\t'),
                '"' => out.push('"'),
                '\'' => out.push('\''),
                '\\' => out.push('\\'),
                other => {
                    out.push('\\');
                    out.push(other);
                }
            }
            i += 2;
            continue;
        }
        out.push(ch);
        i += 1;
    }
    out
}

/// `wait idle|window [MS]`, `wait for "Name" [MS]`: the brain waits (never the
/// client) until the screen settles, a window opens or closes, or an element
/// with that name shows up, at most MS (default WAIT_UNTIL_MS).
pub const WAIT_UNTIL_MS: i64 = 5_000;
pub const MAX_WAIT_NAME_CHARS: usize = 100;

fn wait_kind(rest: &str) -> Option<(&'static str, String)> {
    let head = rest.split_once(' ').map_or(rest, |(h, _)| h).to_lowercase();
    let kind = match head.as_str() {
        "idle" => "idle",
        "window" => "window",
        "for" => "element",
        _ => return None,
    };
    Some((kind, head))
}

fn wait_until(rest: &str, cx: &Ctx) -> Option<Parsed> {
    let (kind, head) = wait_kind(rest)?;
    let tail = strip(rest.split_once(' ').map_or("", |(_, t)| t));
    let mut ms_txt = "";
    let mut name = None;
    if kind == "element" {
        let mut body = tail;
        if !quoted(body) {
            if let Some(i) = body.rfind(' ').filter(|i| *i > 0) {
                ms_txt = &body[i + 1..];
                body = strip(&body[..i]);
            }
        }
        if !quoted(body) {
            return cx.bad("wait for needs a quoted name: wait for \"Saved\" [MS]");
        }
        let n = unquote(body);
        if !(!strip(&n).is_empty() && clen(&n) <= MAX_WAIT_NAME_CHARS && is_printable(&n)) {
            return cx.bad(format!("wait for needs a name (1-{MAX_WAIT_NAME_CHARS} printable chars)"));
        }
        name = Some(n);
    } else {
        ms_txt = tail;
    }
    let mut ms = WAIT_UNTIL_MS;
    if !ms_txt.is_empty() {
        if !(ms_txt.len() <= 6 && ms_txt.bytes().all(|b| b.is_ascii_digit())) {
            return cx.bad(format!("wait {head}: MS must be a whole number"));
        }
        ms = ms_txt.parse().unwrap_or(0);
    }
    if ms > MAX_WAIT_MS {
        return cx.bad(format!("wait must be 0-{MAX_WAIT_MS} ms"));
    }
    let mut args = json!({"until": kind, "ms": ms});
    if let Some(n) = name {
        args["name"] = json!(n);
    }
    cx.ok("wait_until", args)
}

/// True when `text` opens a quote that never closes (a cut-off line).
fn unterminated_quote(text: &str) -> bool {
    let s: Vec<char> = strip(text).chars().collect();
    if s.is_empty() || !is_quote(Some(s[0])) {
        return false;
    }
    let mut i = 1;
    while i < s.len() {
        if s[i] == '\\' {
            i += 2;
            continue;
        }
        if s[i] == s[0] {
            return false;
        }
        i += 1;
    }
    true
}

fn smart(line: &str) -> String {
    line.chars()
        .map(|c| match c {
            '“' | '”' | '„' => '"',
            '‘' | '’' => '\'',
            c => c,
        })
        .collect()
}

fn clean(line: &str) -> String {
    let s = smart(line);
    let s = strip(&s);
    let m = PREFIX.captures(s).ok().flatten();
    let (end, ticks) = m.map_or((0, 0), |m| (m.get(0).map_or(0, |g| g.end()), m[1].len()));
    let mut s = &s[end..];
    for _ in 0..ticks {
        // Take off only the closing backticks that match the opening ones.
        s = s.strip_suffix('`').unwrap_or(s);
    }
    let s = strip(if is_match(&BACKTICK_KEY, s) { s } else { s.trim_end_matches('`') });
    CALL.replace(s, "$1 $2").into_owned()
}

fn nums(tokens: &[&str], n: usize) -> Option<Vec<i64>> {
    if tokens.len() < n {
        return None;
    }
    let mut out = Vec::with_capacity(n);
    for t in &tokens[..n] {
        if !is_match(&NUM_FULL, t) {
            return None;
        }
        let value: f64 = ascii_digits(t).parse().ok()?;
        if !(-(2f64.powi(31))..=2f64.powi(31) - 1.0).contains(&value) {
            return None;
        }
        out.push(py_round(value));
    }
    Some(out)
}

fn tokens(rest: &str) -> Vec<&str> {
    SPLIT.split(rest).filter_map(Result::ok).filter(|t| !t.is_empty()).collect()
}

fn starts_with_num(s: &str) -> bool {
    is_match(&NUM_PREFIX, s)
}

/// An optional quoted label after a point: `Some("")` when absent, `None`
/// when the tail is not one short quoted string.
fn label(tail: &str) -> Option<String> {
    let mut tail = strip(tail);
    if let Some(t) = tail.strip_prefix(':') {
        tail = strip(t);
    }
    if tail.is_empty() {
        return Some(String::new());
    }
    if !quoted(tail) {
        return None;
    }
    let text = split_ws(&unquote(tail)).join(" ");
    if clen(&text) > MAX_LABEL_CHARS || !is_printable(&text) {
        return None;
    }
    Some(text)
}

fn upper_first(word: &str) -> bool {
    first_char(word).is_some_and(char::is_uppercase)
}

struct Ctx<'a> {
    raw: &'a str,
    index: usize,
}

impl Ctx<'_> {
    fn bad(&self, reason: impl Into<String>) -> Option<Parsed> {
        Some(Parsed::Rejected(Rejected { raw: self.raw.into(), reason: reason.into(), index: self.index }))
    }

    fn ok(&self, verb: &str, args: Value) -> Option<Parsed> {
        Some(Parsed::Command(Command::new(verb, args, self.raw, self.index)))
    }
}

fn element_line(
    verb: &str,
    verb_raw: &str,
    verb_word: &str,
    rest: &str,
    cx: &Ctx,
    elements: Option<&ElementTable>,
) -> Option<Parsed> {
    let Some(m) = ELEMENT.captures(rest).ok().flatten() else {
        return if upper_first(verb_word) { None } else { cx.bad(format!("{verb} needs #N (an element id from the table)")) };
    };
    let n: i64 = ascii_digits(&m[1]).parse().unwrap_or(0);
    let tail = strip(&m[2]).to_string();
    if !(1..=MAX_ELEMENT_ID).contains(&n) {
        return cx.bad(format!("no element #{n} in the table"));
    }
    let mut text = None;
    let mut lab = None;
    let kind;
    if verb == "point" {
        match label(&tail) {
            Some(l) => lab = Some(l),
            None => return cx.bad("point #N takes an optional quoted label: point #N \"label\""),
        }
        kind = "el_point";
    } else if verb == "press" || verb == "click" {
        if verb_raw == "rightclick" || verb_raw == "right_click" || !tail.is_empty() {
            return cx.bad("press #N takes no options; use coordinates for right or multiple clicks");
        }
        kind = "el_press";
    } else if verb == "focus" {
        if !tail.is_empty() {
            return cx.bad("focus #N takes no options");
        }
        kind = "el_focus";
    } else {
        let mut t = tail.as_str();
        if let Some(r) = t.strip_prefix(':') {
            t = strip(r);
        }
        if !quoted(t) {
            return cx.bad("type #N needs quoted text: type #N \"text\"");
        }
        if unterminated_quote(t) {
            return cx.bad("unterminated quoted string");
        }
        let s = unquote(t);
        if s.is_empty() {
            return cx.bad("type needs text");
        }
        if clen(&s) > MAX_TYPE_CHARS {
            return cx.bad(format!("type text longer than {MAX_TYPE_CHARS} chars"));
        }
        text = Some(s);
        kind = "el_type";
    }
    let Some(elements) = elements else { return cx.bad("no element table this turn; use coordinates") };
    let Some(el) = elements.get(n) else { return cx.bad(format!("no element #{n} in the table")) };
    if kind != "el_focus" && kind != "el_point" && el.get("enabled") == Some(&Value::Bool(false)) {
        return cx.bad(format!("element #{n} is disabled"));
    }
    let mut args = Map::new();
    args.insert("el".into(), json!(n));
    args.insert("element".into(), Value::Object(el.clone()));
    args.insert("table".into(), json!(elements.table));
    let line;
    if kind == "el_point" {
        let l = lab.unwrap_or_default();
        let shown = if l.is_empty() { take(&element_name(el), MAX_LABEL_CHARS).to_string() } else { l.clone() };
        args.insert("label".into(), json!(shown));
        line = if l.is_empty() { format!("point #{n}") } else { format!("point #{n} {}", quote(&l)) };
    } else if let Some(t) = text {
        line = format!("type #{n} {}", quote(&t));
        args.insert("text".into(), json!(t));
    } else {
        line = format!("{} #{n}", if kind == "el_focus" { "focus" } else { "press" });
    }
    let source = if cx.raw != line { Some(cx.raw.to_string()) } else { None };
    Some(Parsed::Command(Command { verb: kind.into(), args, raw: line, index: cx.index, source }))
}

/// The quoted text `tail` starts with and what follows it.
fn quoted_head(tail: &str) -> Option<(String, String)> {
    let t: Vec<char> = strip(tail).chars().collect();
    let q = *t.first()?;
    if q != '"' && q != '\'' {
        return None;
    }
    let (mut i, mut esc) = (1, false);
    while i < t.len() {
        if esc {
            esc = false;
        } else if t[i] == '\\' {
            esc = true;
        } else if t[i] == q {
            break;
        }
        i += 1;
    }
    if i >= t.len() {
        return None;
    }
    Some((unquote(&t[..=i].iter().collect::<String>()), t[i + 1..].iter().collect()))
}

/// A colour name or #rrggbb (lowercase) as #rrggbb.
fn color(w: &str) -> Option<String> {
    if let Some((_, c)) = CALLOUT_COLORS.iter().find(|(n, _)| *n == w) {
        return Some(c.to_string());
    }
    is_match(&HEX_COLOR, w).then(|| w.to_string())
}

/// The quoted text of a callout and the options after it, or `None` when malformed.
fn callout_options(tail: &str) -> Option<(String, Map<String, Value>)> {
    let (text, after) = quoted_head(tail)?;
    let (mut size, mut side, mut colour) = ("medium".to_string(), "below".to_string(), "#4285ff".to_string());
    let after = after.replace(',', " ");
    for word in split_ws(&after) {
        let w = word.to_lowercase();
        if has(CALLOUT_SIZES, &w) {
            size = w;
        } else if has(CALLOUT_SIDES, &w) {
            side = w;
        } else {
            colour = color(&w)?;
        }
    }
    let mut opts = Map::new();
    opts.insert("size".into(), json!(size));
    opts.insert("side".into(), json!(side));
    opts.insert("color".into(), json!(colour));
    Some((text, opts))
}

fn callout_text_ok(text: &str) -> bool {
    !strip(text).is_empty() && clen(text) <= MAX_CALLOUT_CHARS && is_printable(text)
}

fn callout_command(
    x: i64,
    y: i64,
    text: String,
    opts: Map<String, Value>,
    extra: Map<String, Value>,
    cx: &Ctx,
) -> Option<Parsed> {
    let mut args = Map::new();
    args.insert("x".into(), json!(x));
    args.insert("y".into(), json!(y));
    args.insert("text".into(), json!(text));
    args.extend(opts);
    args.extend(extra);
    Some(Parsed::Command(Command { verb: "callout".into(), args, raw: cx.raw.into(), index: cx.index, source: None }))
}

/// `callout X Y "text" [small|medium|large] [above|below|left|right] [colour]`.
fn callout_line(verb_word: &str, rest: &str, cx: &Ctx, in_bounds: &dyn Fn(i64, i64) -> bool) -> Option<Parsed> {
    let Some(pm) = POINT_XY.captures(rest).ok().flatten() else {
        return if upper_first(verb_word) { None } else { cx.bad("callout needs X Y \"text\"") };
    };
    let Some(xy) = nums(&[&pm[1], &pm[2]], 2) else { return cx.bad("callout needs X Y \"text\"") };
    if !in_bounds(xy[0], xy[1]) {
        return cx.bad(format!("callout {},{} outside screenshot", xy[0], xy[1]));
    }
    let Some((text, opts)) = callout_options(&pm[3]) else {
        return cx.bad(
            "callout X Y \"text\" takes size (small, medium, large), side (above, below, left, right) \
             and a colour (blue, green, orange, red, purple, yellow or #rrggbb)",
        );
    };
    if !callout_text_ok(&text) {
        return cx.bad(format!("callout text must be 1-{MAX_CALLOUT_CHARS} printable chars"));
    }
    callout_command(xy[0], xy[1], text, opts, Map::new(), cx)
}

/// `draw X1 Y1 X2 Y2 [X3 Y3 ...] [colour]`. "Draw a circle" is prose.
fn draw_line(rest: &str, cx: &Ctx, in_bounds: &dyn Fn(i64, i64) -> bool) -> Option<Parsed> {
    let mut tokens = tokens(rest);
    if tokens.is_empty() || !starts_with_num(tokens[0]) {
        return None;
    }
    let colour = color(&tokens[tokens.len() - 1].to_lowercase());
    if colour.is_some() {
        tokens.pop();
    }
    let count = tokens.len() / 2;
    let v = nums(&tokens, tokens.len()).filter(|v| v.len() % 2 == 0 && (2..=MAX_DRAW_POINTS).contains(&count));
    let Some(v) = v else {
        return cx.bad(format!("draw needs 2 to {MAX_DRAW_POINTS} points: draw X1 Y1 X2 Y2 ... [colour]"));
    };
    let points: Vec<[i64; 2]> = v.chunks(2).map(|p| [p[0], p[1]]).collect();
    if !points.iter().all(|p| in_bounds(p[0], p[1])) {
        return cx.bad("draw point outside screenshot");
    }
    if points.iter().all(|p| *p == points[0]) {
        return cx.bad("draw needs two different points");
    }
    let colour = colour.unwrap_or_else(|| "#4285ff".into());
    cx.ok("draw", json!({"x": points[0][0], "y": points[0][1], "points": points, "color": colour}))
}

/// `panel "Title" "text" [left|right] [colour]`.
fn panel_line(rest: &str, cx: &Ctx) -> Option<Parsed> {
    if !rest.starts_with(['"', '\'']) {
        return None;
    }
    let parts = quoted_head(rest).and_then(|(title, after)| quoted_head(&after).map(|(text, tail)| (title, text, tail)));
    let Some((title, text, tail)) = parts else {
        return cx.bad("panel needs a title and a text: panel \"Title\" \"text\" [left|right] [colour]");
    };
    let (mut side, mut colour) = ("right".to_string(), "#4285ff".to_string());
    for word in split_ws(&tail.replace(',', " ")) {
        let w = word.to_lowercase();
        if w == "left" || w == "right" {
            side = w;
        } else if let Some(c) = color(&w) {
            colour = c;
        } else {
            return cx.bad("panel takes left or right and a colour (blue, green, orange, red, purple, yellow or #rrggbb)");
        }
    }
    if strip(&title).is_empty() || clen(&title) > MAX_PANEL_TITLE || !is_printable(&title) {
        return cx.bad(format!("panel title must be 1-{MAX_PANEL_TITLE} printable chars"));
    }
    if strip(&text).is_empty() || clen(&text) > MAX_PANEL_CHARS || !is_printable(&text.replace('\n', "")) {
        return cx.bad(format!("panel text must be 1-{MAX_PANEL_CHARS} printable chars"));
    }
    cx.ok("panel", json!({"title": title, "text": text, "side": side, "color": colour}))
}

/// `circle #N`, `highlight #N`, `callout #N "text" ...`: ink around an element
/// of the table, in the frame pixels of its rect. The client gets the pixel
/// line (`highlight X Y W H`), never the id.
fn element_ink(verb: &str, rest: &str, cx: &Ctx, elements: Option<&ElementTable>) -> Option<Parsed> {
    let Some(m) = ELEMENT.captures(rest).ok().flatten() else {
        return cx.bad(format!("{verb} needs #N (an element id from the table)"));
    };
    let n: i64 = ascii_digits(&m[1]).parse().unwrap_or(0);
    let tail = strip(&m[2]).to_string();
    let Some(elements) = elements else { return cx.bad("no element table this turn; use coordinates") };
    let rect = elements.get(n).and_then(|el| {
        let v: Vec<i64> = ["x", "y", "w", "h"].iter().filter_map(|k| el.get(*k).and_then(Value::as_i64)).collect();
        (v.len() == 4).then_some(v)
    });
    let Some(r) = rect else { return cx.bad(format!("no element #{n} in the table")) };
    let (x, y, w, h) = (r[0], r[1], r[2], r[3]);
    let (cxx, cyy) = (x + w.div_euclid(2), y + h.div_euclid(2));
    let source = Some(cx.raw.to_string());
    let mut px = Map::new();
    px.insert("px".into(), json!(true));
    if verb == "highlight" {
        if !tail.is_empty() {
            return cx.bad("highlight #N takes no options");
        }
        let (w, h) = (w.max(1), h.max(1));
        let mut args = px;
        args.extend([("x".into(), json!(x)), ("y".into(), json!(y)), ("w".into(), json!(w)), ("h".into(), json!(h))]);
        let raw = format!("highlight {x} {y} {w} {h}");
        return Some(Parsed::Command(Command { verb: "highlight".into(), args, raw, index: cx.index, source }));
    }
    if verb == "circle" {
        if !tail.is_empty() {
            return cx.bad("circle #N takes no options");
        }
        let r = (py_round(w.max(h) as f64 / 2.0) + 6).max(8);
        let mut args = px;
        args.extend([("x".into(), json!(cxx)), ("y".into(), json!(cyy)), ("r".into(), json!(r))]);
        let raw = format!("circle {cxx} {cyy} {r}");
        return Some(Parsed::Command(Command { verb: "circle".into(), args, raw, index: cx.index, source }));
    }
    let Some((text, opts)) = callout_options(&tail) else {
        return cx.bad("callout #N needs quoted text: callout #N \"text\" [size] [side] [colour]");
    };
    if !callout_text_ok(&text) {
        return cx.bad(format!("callout text must be 1-{MAX_CALLOUT_CHARS} printable chars"));
    }
    // Next to the element's edge on the chosen side, not on its centre.
    let (ax, ay) = match opts["side"].as_str().unwrap_or("below") {
        "above" => (cxx, y),
        "left" => (x, cyy),
        "right" => (x + w, cyy),
        _ => (cxx, y + h),
    };
    let mut extra = px;
    extra.insert("el".into(), json!(n));
    callout_command(ax, ay, text, opts, extra, cx)
}

fn ink_line(verb: &str, rest: &str, cx: &Ctx, in_bounds: &dyn Fn(i64, i64) -> bool) -> Option<Parsed> {
    if verb == "clear" {
        return if rest.is_empty() { cx.ok("clear", json!({})) } else { None };
    }
    let tokens = tokens(rest);
    if tokens.is_empty() || !starts_with_num(tokens[0]) {
        return None;
    }
    let (n, msg) = match verb {
        "circle" => (3, "circle needs X Y R"),
        "arrow" => (4, "arrow needs X1 Y1 X2 Y2"),
        _ => (4, "highlight needs X Y W H"),
    };
    let Some(v) = nums(&tokens, n).filter(|_| tokens.len() == n) else { return cx.bad(msg) };
    match verb {
        "circle" => {
            if !in_bounds(v[0], v[1]) {
                return cx.bad(format!("circle centre {},{} outside screenshot", v[0], v[1]));
            }
            if v[2] <= 0 {
                return cx.bad("circle needs a positive R");
            }
            cx.ok("circle", json!({"x": v[0], "y": v[1], "r": v[2]}))
        }
        "arrow" => {
            if !(in_bounds(v[0], v[1]) && in_bounds(v[2], v[3])) {
                return cx.bad("arrow point outside screenshot");
            }
            if (v[0], v[1]) == (v[2], v[3]) {
                return cx.bad("arrow needs two different points");
            }
            cx.ok("arrow", json!({"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}))
        }
        _ => {
            if !in_bounds(v[0], v[1]) {
                return cx.bad(format!("highlight corner {},{} outside screenshot", v[0], v[1]));
            }
            if v[2] <= 0 || v[3] <= 0 {
                return cx.bad("highlight needs positive W H");
            }
            cx.ok("highlight", json!({"x": v[0], "y": v[1], "w": v[2], "h": v[3]}))
        }
    }
}

/// Parse one line. `None` for blank lines and prose.
///
/// `elements`: the element table the model was shown this turn. Without it,
/// element lines are rejected so the model falls back to coordinates.
pub fn parse_line(
    line: &str,
    width: Option<i64>,
    height: Option<i64>,
    index: usize,
    elements: Option<&ElementTable>,
) -> Option<Parsed> {
    parse_line_for(line, width, height, index, elements, Platform::current())
}

/// [`parse_line`] with a platform's key names (on Windows `delete` is
/// forward delete).
pub fn parse_line_for(
    line: &str,
    width: Option<i64>,
    height: Option<i64>,
    index: usize,
    elements: Option<&ElementTable>,
    platform: Platform,
) -> Option<Parsed> {
    let s = clean(line);
    if s.is_empty() || s.starts_with('#') || s.starts_with("//") {
        return None;
    }
    let m = VERB_LINE.captures(s.as_str()).ok().flatten()?;
    let verb_word = m.get(1).unwrap().as_str().to_string();
    let verb_raw = verb_word.to_lowercase();
    let mut rest = strip(m.get(2).unwrap().as_str()).to_string();
    let mut verb = VERB_ALIASES.iter().find(|(a, _)| *a == verb_raw).map(|(_, v)| v.to_string()).unwrap_or(verb_raw.clone());
    if !has(VERBS, &verb) {
        return None;
    }
    let cx = Ctx { raw: &s, index };
    let in_bounds = |x: i64, y: i64| match (width, height) {
        (Some(w), Some(h)) => 0 <= x && x < w && 0 <= y && y < h,
        _ => x >= 0 && y >= 0,
    };

    if verb == "ink" {
        let sub = VERB_LINE.captures(rest.as_str()).ok().flatten();
        let sub = sub.filter(|c| has(INK_VERBS, &c[1].to_lowercase()));
        let Some(sub) = sub else {
            return if upper_first(&verb_word) { None } else { cx.bad("ink needs circle, arrow, highlight or clear") };
        };
        let (v, r) = (sub[1].to_lowercase(), strip(&sub[2]).to_string());
        verb = v;
        rest = r;
    }

    if ["circle", "highlight", "callout"].contains(&verb.as_str()) && rest.starts_with('#') {
        return element_ink(&verb, &rest, &cx, elements);
    }

    if verb == "callout" {
        return callout_line(&verb_word, &rest, &cx, &in_bounds);
    }

    if verb == "draw" {
        return draw_line(&rest, &cx, &in_bounds);
    }

    if verb == "panel" {
        return panel_line(&rest, &cx);
    }

    if verb == "focus" || (["press", "click", "type", "point"].contains(&verb.as_str()) && rest.starts_with('#')) {
        return element_line(&verb, &verb_raw, &verb_word, &rest, &cx, elements);
    }

    if verb == "point" && starts_with_num(&rest) {
        let pm = POINT_XY.captures(rest.as_str()).ok().flatten();
        let xy = pm.as_ref().and_then(|c| nums(&[&c[1], &c[2]], 2));
        let (Some(pm), Some(xy)) = (pm.as_ref(), xy) else { return cx.bad("point needs X Y: point X Y \"label\"") };
        if !in_bounds(xy[0], xy[1]) {
            return cx.bad(format!("point {},{} outside screenshot", xy[0], xy[1]));
        }
        let Some(l) = label(&pm[3]) else {
            return cx.bad("point X Y takes an optional quoted label: point X Y \"label\"");
        };
        return cx.ok("point_at", json!({"x": xy[0], "y": xy[1], "label": l}));
    }

    if has(INK_VERBS, &verb) {
        return ink_line(&verb, &rest, &cx, &in_bounds);
    }

    if has(STRING_VERBS, &verb) {
        if !quoted(&rest) && upper_first(&verb_word) {
            return None; // "Type the query into..." is prose, not a command
        }
        if let Some(r) = rest.strip_prefix(':') {
            rest = strip(r).to_string();
        }
        if unterminated_quote(&rest) {
            return cx.bad("unterminated quoted string");
        }
        let text = unquote(&rest);
        if verb == "type" && text.is_empty() {
            return cx.bad("type needs text");
        }
        if verb == "type" && clen(&text) > MAX_TYPE_CHARS {
            return cx.bad(format!("type text longer than {MAX_TYPE_CHARS} chars"));
        }
        if verb == "point" && !(!strip(&text).is_empty() && clen(&text) <= MAX_POINT_CHARS && is_printable(&text)) {
            return cx.bad(format!("point needs one short instruction (1-{MAX_POINT_CHARS} printable chars)"));
        }
        if verb == "open" && !(!strip(&text).is_empty() && clen(&text) <= MAX_OPEN_CHARS && is_printable(&text)) {
            return cx.bad(format!("open needs an app or folder name (1-{MAX_OPEN_CHARS} printable chars)"));
        }
        return cx.ok(&verb, json!({"text": text}));
    }

    let tokens = tokens(&rest);
    let first_is_num = tokens.first().is_some_and(|t| starts_with_num(t));

    match verb.as_str() {
        "move" | "double" => {
            let Some(xy) = nums(&tokens, 2) else {
                return if first_is_num { cx.bad(format!("{verb} needs X Y")) } else { None };
            };
            if !in_bounds(xy[0], xy[1]) {
                return cx.bad(format!("point {},{} outside screenshot", xy[0], xy[1]));
            }
            cx.ok(&verb, json!({"x": xy[0], "y": xy[1]}))
        }
        "click" => {
            let Some(xy) = nums(&tokens, 2) else {
                return if first_is_num { cx.bad("click needs X Y") } else { None };
            };
            if !in_bounds(xy[0], xy[1]) {
                return cx.bad(format!("point {},{} outside screenshot", xy[0], xy[1]));
            }
            let mut button = if verb_raw == "rightclick" || verb_raw == "right_click" { "right" } else { "left" }.to_string();
            let mut count = 1;
            for t in &tokens[2..] {
                let tl = t.to_lowercase();
                if ["left", "right", "middle"].contains(&tl.as_str()) {
                    button = tl;
                } else if is_match(&CLICK_COUNT, &tl) {
                    count = tl[1..].parse().unwrap_or(1);
                } else {
                    return cx.bad(format!("unknown click option {}", repr(t)));
                }
            }
            cx.ok("click", json!({"x": xy[0], "y": xy[1], "button": button, "count": count}))
        }
        "drag" => {
            let Some(v) = nums(&tokens, 4) else { return cx.bad("drag needs X1 Y1 X2 Y2") };
            if !(in_bounds(v[0], v[1]) && in_bounds(v[2], v[3])) {
                return cx.bad("drag point outside screenshot");
            }
            cx.ok("drag", json!({"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}))
        }
        "scroll" => {
            let Some(v) = nums(&tokens, 4) else { return cx.bad("scroll needs X Y DX DY") };
            if !in_bounds(v[0], v[1]) {
                return cx.bad("scroll point outside screenshot");
            }
            cx.ok("scroll", json!({"x": v[0], "y": v[1], "dx": v[2], "dy": v[3]}))
        }
        "inspect" => {
            let Some(v) = nums(&tokens, 4) else { return cx.bad("inspect needs X Y W H") };
            if v[2] <= 0 || v[3] <= 0 {
                return cx.bad("inspect needs positive W H");
            }
            cx.ok("inspect", json!({"x": v[0], "y": v[1], "w": v[2], "h": v[3]}))
        }
        "press" => {
            if tokens.is_empty() && rest != "," {
                return cx.bad("press needs KEY[+KEY]");
            }
            let combo = if rest.contains('+') {
                parse_combo_for(&rest.replace(' ', ""), platform)
            } else {
                parse_combo_for(tokens.first().copied().unwrap_or(&rest), platform)
            };
            let Some(combo) = combo else { return cx.bad(format!("unknown key in {}", repr(&rest))) };
            if !rest.contains('+') && tokens.len() > 1 {
                // "press enter key", "press down arrow", "press enter (submit)" name
                // one key; "press cmd c" does not. "Press Enter to submit" is prose.
                let extra: Vec<String> = tokens[1..].iter().map(|t| t.to_lowercase()).collect();
                let names_key = extra.iter().all(|t| ["key", "arrow", "bar"].contains(&t.as_str()))
                    || ["(", "#", "//"].iter().any(|p| extra[0].starts_with(p));
                let prose = upper_first(&verb_word) && !names_key;
                let modifier = is_modifier(combo[0]) && extra != ["key"] && !prose;
                if normalize_key_for(&extra[0], platform).is_some() || modifier {
                    return cx.bad("press takes one key or combination: press KEY+KEY");
                }
                if prose {
                    return None;
                }
                let mut cmd = Command::new("press", json!({"keys": combo}), &format!("press {}", tokens[0]), cx.index);
                cmd.source = Some(cx.raw.into());
                return Some(Parsed::Command(cmd));
            }
            if platform != Platform::Windows && (rest == "," || rest.ends_with('`')) {
                // The Mac app's parser drops a trailing backtick and a lone
                // comma: send the key by name.
                let line = format!("press {}", wire_combo(&combo, platform));
                let mut cmd = Command::new("press", json!({"keys": combo}), &line, cx.index);
                cmd.source = Some(cx.raw.into());
                return Some(Parsed::Command(cmd));
            }
            cx.ok("press", json!({"keys": combo}))
        }
        "hold" | "release" => {
            if tokens.is_empty() {
                return cx.bad(format!("{verb} needs KEY"));
            }
            if tokens[0].to_lowercase() == "mouse" {
                let button = tokens.get(1).map(|b| b.to_lowercase()).unwrap_or_else(|| "left".into());
                if !["left", "right", "middle"].contains(&button.as_str()) {
                    return cx.bad(format!("unknown mouse button {}", repr(tokens[1])));
                }
                return cx.ok(&verb, json!({"key": "mouse", "button": button, "modifier": false}));
            }
            match normalize_key_for(tokens[0], platform) {
                Some(key) => cx.ok(&verb, json!({"key": key, "modifier": is_modifier(key)})),
                None if verb == "release" && tokens[0].to_lowercase() == "all" => cx.ok("release", json!({"key": "all"})),
                None => cx.bad(format!("unknown key {}", repr(tokens[0]))),
            }
        }
        "wait" if wait_kind(&rest).is_some() => wait_until(&rest, &cx),
        "wait" => {
            let Some(v) = nums(&tokens, 1) else { return cx.bad("wait needs MS") };
            if !(0..=MAX_WAIT_MS).contains(&v[0]) {
                return cx.bad(format!("wait must be 0-{MAX_WAIT_MS} ms"));
            }
            cx.ok("wait", json!({"ms": v[0]}))
        }
        "task" => {
            let (sub, tail) = rest.split_once(' ').unwrap_or((&rest, ""));
            let sub = sub.to_lowercase();
            if sub == "add" {
                if unterminated_quote(tail) {
                    return cx.bad("unterminated quoted string");
                }
                let text = unquote(tail);
                if text.is_empty() {
                    return cx.bad("task add needs text");
                }
                return cx.ok("task", json!({"op": "add", "text": text}));
            }
            if sub == "activate" || sub == "done" {
                let tid = strip(tail).trim_matches('"');
                if !is_match(&TASK_ID, tid) {
                    return cx.bad(format!("task {sub} needs a numeric ID"));
                }
                return cx.ok("task", json!({"op": sub, "id": tid.parse::<i64>().unwrap_or(0)}));
            }
            cx.bad("task needs add|activate|done")
        }
        _ => None,
    }
}

// --------------------------------------------------------------- coordinates

/// How a model writes X and Y: screenshot pixels, or a 0-1000 grid over the
/// screenshot (Gemini models). Grid lines are validated on the grid, then
/// converted to frame pixels and rewritten.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Space {
    Pixels,
    Norm1000,
}

impl Space {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "pixels" => Some(Space::Pixels),
            "norm1000" => Some(Space::Norm1000),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Space::Pixels => "pixels",
            Space::Norm1000 => "norm1000",
        }
    }
}

pub const GRID: i64 = 1000;

/// 0-1000 grid -> `[0, size - 1]` pixels (same rule as Gemini computer use).
pub fn grid_to_px(value: i64, size: i64) -> i64 {
    let v = value.clamp(0, GRID - 1);
    ((v as f64 / GRID as f64 * size as f64) as i64).clamp(0, (size - 1).max(0)).max(0)
}

/// A width or height on the grid -> pixels, at least 1.
pub fn grid_len_to_px(value: i64, size: i64) -> i64 {
    py_round(value.clamp(0, GRID) as f64 / GRID as f64 * size as f64).max(1)
}

/// The points of a `draw` command.
fn draw_points(cmd: &Command) -> Vec<[i64; 2]> {
    let points = cmd.args.get("points").and_then(Value::as_array);
    points.map(|ps| ps.iter().map(|p| [p[0].as_i64().unwrap_or(0), p[1].as_i64().unwrap_or(0)]).collect()).unwrap_or_default()
}

/// Canonical line for a pointer command (used after a coordinate change).
pub fn format_command(cmd: &Command) -> String {
    let a = |k: &str| cmd.int(k);
    match cmd.verb.as_str() {
        "move" | "double" => format!("{} {} {}", cmd.verb, a("x"), a("y")),
        "click" => {
            let count = a("count");
            let tail = format!(" {}{}", cmd.str_arg("button"), if count > 1 { format!(" x{count}") } else { String::new() });
            format!("click {} {}{tail}", a("x"), a("y"))
        }
        "drag" => format!("drag {} {} {} {}", a("x1"), a("y1"), a("x2"), a("y2")),
        "scroll" => format!("scroll {} {} {} {}", a("x"), a("y"), a("dx"), a("dy")),
        "inspect" | "highlight" => format!("{} {} {} {} {}", cmd.verb, a("x"), a("y"), a("w"), a("h")),
        "point_at" => {
            let l = cmd.str_arg("label");
            format!("point {} {}", a("x"), a("y")) + &if l.is_empty() { String::new() } else { format!(" {}", quote(l)) }
        }
        "circle" => format!("circle {} {} {}", a("x"), a("y"), a("r")),
        "arrow" => format!("arrow {} {} {} {}", a("x1"), a("y1"), a("x2"), a("y2")),
        "callout" => format!(
            "callout {} {} {} {} {} {}",
            a("x"),
            a("y"),
            quote(cmd.str_arg("text")),
            cmd.str_arg("size"),
            cmd.str_arg("side"),
            cmd.str_arg("color")
        ),
        "draw" => {
            let points: Vec<String> = draw_points(cmd).iter().map(|p| format!("{} {}", p[0], p[1])).collect();
            format!("draw {} {}", points.join(" "), cmd.str_arg("color"))
        }
        _ => cmd.raw.clone(),
    }
}

/// Convert a command written on the 0-1000 grid to frame pixels. Scroll
/// amounts stay as they are; a circle's radius scales by the mean side.
pub fn grid_to_frame(cmd: &Command, width: i64, height: i64) -> Command {
    if !has(COORD_VERBS, &cmd.verb) || cmd.args.get("px") == Some(&Value::Bool(true)) {
        return cmd.clone(); // element ink is in frame pixels already
    }
    let mut out = cmd.clone();
    for (kx, ky) in [("x", "y"), ("x1", "y1"), ("x2", "y2")] {
        if out.args.contains_key(kx) {
            let (x, y) = (grid_to_px(cmd.int(kx), width), grid_to_px(cmd.int(ky), height));
            out.args.insert(kx.into(), json!(x));
            out.args.insert(ky.into(), json!(y));
        }
    }
    if cmd.verb == "draw" {
        let points: Vec<[i64; 2]> =
            draw_points(cmd).iter().map(|p| [grid_to_px(p[0], width), grid_to_px(p[1], height)]).collect();
        out.args.insert("points".into(), json!(points));
    }
    if cmd.verb == "inspect" || cmd.verb == "highlight" {
        out.args.insert("w".into(), json!(grid_len_to_px(cmd.int("w"), width)));
        out.args.insert("h".into(), json!(grid_len_to_px(cmd.int("h"), height)));
    }
    if cmd.verb == "circle" {
        let mean = py_round((width + height) as f64 / 2.0);
        out.args.insert("r".into(), json!(grid_len_to_px(cmd.int("r"), mean)));
    }
    out.source = Some(cmd.raw.clone());
    out.raw = format_command(&out);
    out
}

/// Feed streamed text; get complete, validated commands back immediately.
#[derive(Clone, Debug)]
pub struct LineParser<'e> {
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub buffer: String,
    pub count: usize,
    pub in_fence: bool,
    pub prose: Vec<String>,
    pub space: Space,
    pub elements: Option<&'e ElementTable>,
    pub platform: Platform,
}

impl<'e> LineParser<'e> {
    pub fn new(width: Option<i64>, height: Option<i64>) -> Self {
        LineParser {
            width,
            height,
            buffer: String::new(),
            count: 0,
            in_fence: false,
            prose: Vec::new(),
            space: Space::Pixels,
            elements: None,
            platform: Platform::current(),
        }
    }

    /// A parser for `space`. The grid needs the frame size to convert.
    pub fn with_space(
        width: Option<i64>,
        height: Option<i64>,
        space: Space,
        elements: Option<&'e ElementTable>,
    ) -> Result<Self, String> {
        if space == Space::Norm1000 && !(width.is_some_and(|w| w > 0) && height.is_some_and(|h| h > 0)) {
            let f = |v: Option<i64>| v.map_or("None".to_string(), |v| v.to_string());
            return Err(format!("norm1000 needs the frame width and height, got {}x{}", f(width), f(height)));
        }
        Ok(LineParser { space, elements, ..Self::new(width, height) })
    }

    pub fn feed(&mut self, chunk: &str) -> Vec<Parsed> {
        self.buffer.push_str(chunk);
        let mut out = Vec::new();
        while let Some(i) = self.buffer.find('\n') {
            let line: String = self.buffer[..i].to_string();
            self.buffer.drain(..=i);
            out.extend(self.line(&line));
        }
        out
    }

    pub fn flush(&mut self) -> Vec<Parsed> {
        let line = std::mem::take(&mut self.buffer);
        if strip(&line).is_empty() { Vec::new() } else { self.line(&line) }
    }

    fn line(&mut self, line: &str) -> Vec<Parsed> {
        let stripped = strip(line).to_string();
        let mut line = line.to_string();
        if stripped.starts_with("```") {
            self.in_fence = !self.in_fence;
            let rest = strip(stripped.trim_start_matches('`')).to_string();
            if rest.is_empty() || (is_match(&FENCE_TAG, &rest) && !has(VERBS, &rest.to_lowercase())) {
                return Vec::new();
            }
            line = rest;
        }
        let p = match self.space {
            Space::Norm1000 => {
                let p = parse_line_for(&line, Some(GRID + 1), Some(GRID + 1), self.count, self.elements, self.platform);
                match p {
                    Some(Parsed::Command(c)) => {
                        Some(Parsed::Command(grid_to_frame(&c, self.width.unwrap_or(1), self.height.unwrap_or(1))))
                    }
                    other => other,
                }
            }
            Space::Pixels => parse_line_for(&line, self.width, self.height, self.count, self.elements, self.platform),
        };
        match p {
            None => {
                if !stripped.is_empty() {
                    self.prose.push(stripped);
                }
                Vec::new()
            }
            Some(p) => {
                self.count += 1;
                vec![p]
            }
        }
    }
}

pub fn parse_all(
    text: &str,
    width: Option<i64>,
    height: Option<i64>,
    space: Space,
    elements: Option<&ElementTable>,
) -> Result<Vec<Parsed>, String> {
    let mut p = LineParser::with_space(width, height, space, elements)?;
    let mut out = p.feed(text);
    out.extend(p.flush());
    Ok(out)
}

/// Model families that point on a 0-1000 grid. Qwen3-VL (e.g. Ollama's
/// qwen3-vl:8b) was trained on 0-1000 coordinates; Qwen2.5-VL writes pixels.
pub const NORM1000_MODELS: [&str; 2] = ["gemini", "qwen3-vl"];

/// Convention by model id, for adapters that serve many vendors' models.
pub fn model_space(model: &str) -> Space {
    let name = model.to_lowercase();
    if NORM1000_MODELS.iter().any(|m| name.contains(m)) { Space::Norm1000 } else { Space::Pixels }
}
