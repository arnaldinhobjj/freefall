//! Instant commands: a small English grammar matched before any model call.
//! Port of `instant.py`.
//!
//! ```text
//! open <app or folder>       -> open "<name>"
//! scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
//! next tab | previous tab    -> press control+tab | press control+shift+tab
//! zoom in | zoom out         -> press cmd+= | press cmd+-  (control on Windows)
//! press <key chord>          -> press <chord>
//! click | double click | right click   -> at the pointer
//! click|press|tap <name> [button]      -> press #N, when exactly one element
//!                              of the app's accessibility table has that
//!                              name; otherwise the model plans it
//! type <text>                -> type "<text>"
//! again | a little more      -> within 15 s of a scroll: the same scroll
//! ```
//!
//! A match becomes ordinary command lines that go through the safety gate
//! like lines a model wrote. Anything else returns `None` and goes to the model.

use std::sync::LazyLock;

use fancy_regex::Regex;
use serde_json::{Map, Value};

use crate::Platform;
use crate::commands::{MAX_TYPE_CHARS, element_name, quote};
use crate::elements::{ACTIONABLE, ElementTable};
use crate::keys::{parse_combo_for, wire_combo};
use crate::py::{clen, is_printable, py_round, split_ws, strip};

pub const REPEAT_WINDOW_S: f64 = 15.0;
/// One scroll notch: 3 lines of 40 px in screenshot space.
pub const NOTCH_PX: i64 = 120;
pub const DEFAULT_NOTCHES: i64 = 3;
pub const MAX_NOTCHES: i64 = 30;
pub const MAX_OPEN_CHARS: usize = 60;

fn re(p: &str) -> Regex {
    Regex::new(p).expect("valid pattern")
}

/// Words that make a phrase a task for the model rather than an instant command.
static TASKY: LazyLock<Regex> = LazyLock::new(|| {
    re(r"(?i)\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]")
});
static ARTICLE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(a|an|the|my|some|this|that|new)\b"));
/// Python's `\w` is letters, numbers and `_`; the regex crate's also takes
/// combining marks and joiners, and lacks numbers like "²".
static OPEN_NAME: LazyLock<Regex> = LazyLock::new(|| re(r"^[\p{L}\p{N}_ .'&+~/-]+$"));
/// "close all tabs", "exit full screen": a part of an app, not an app to
/// quit ("no app or folder by that name").
static PART_OF_APP: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)^(?:all|every|other|current)\b|^browser$|\b(?:tabs?|windows?|dialog|pop-?up|modal|sidebar|(?<!control )panel|menu|document|file|page|full\s*screen)$",
    )
});
/// "open up Safari", "open the file": not the name of an app or folder.
static NOT_APP: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^up\s|^(?:browser|file|document|page|link|menu)$"));
/// "open google.com", "open report.pdf": a site or a file, not an app or a folder.
/// Only common endings: apps have dots too (Paint.NET, Battle.net, notepad.exe).
static ADDRESS: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)^(?!(?:paint|battle)\.net$)[^~/].*\w\.(?:com|org|net|edu|gov|html?|pdf|docx?|xlsx?|pptx?|csv|txt|png|jpe?g|gif|mp[34]|mov|zip)$",
    )
});
static POLITE: LazyLock<Regex> =
    LazyLock::new(|| re(r"(?i)^(?:please\s+|hey\s+freefall[,\s]+|freefall[,\s]+|can you\s+|could you\s+)+"));
static PLEASE_END: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)\s+please$"));
static SCROLL: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    )
});
static TAB: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$"));
static ZOOM: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^zoom\s+(in|out)$"));
/// "clear your notes": wipe what Freefall drew. Python also takes "the arrows"
/// while Freefall's ink is up; that needs the session's state, not ported.
static CLEAR_INK: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)^(?:clear|remove|hide|erase|close|dismiss)\s+(?:all\s+(?:of\s+)?)?your\s+(?:notes?|marks?|drawings?|annotations?|callouts?|arrows?|circles?|highlights?|panels?|labels?)$",
    )
});
static CLICK: LazyLock<Regex> =
    LazyLock::new(|| re(r"(?i)^(double[\s-]?click|right[\s-]?click|click)(?:\s+(?:here|there|it|that))?$"));
static NAMED: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(?:click|press|tap|hit)\s+(?:on\s+)?(.+)$"));
/// A role word after the name: "click the Save button".
static ROLE_WORD: LazyLock<Regex> =
    LazyLock::new(|| re(r"(?i)\s+(button|link|tab|checkbox|check\s+box|menu\s+item|menu|item|icon|field|switch|toggle)$"));
static NAME_ARTICLE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(the|a|an)\s+"));
static NAME_PUNCT: LazyLock<Regex> = LazyLock::new(|| re(r"[,;!?\n]"));
/// Roles as the Mac app sends them (AX...) and as the Windows and Linux clients do.
pub const ROLE_HINTS: &[(&str, &[&str])] = &[
    ("button", &["AXButton", "AXMenuButton", "AXPopUpButton", "button"]),
    ("link", &["AXLink", "link"]),
    ("tab", &["AXTab", "AXRadioButton", "tab"]),
    ("checkbox", &["AXCheckBox", "checkbox"]),
    ("check box", &["AXCheckBox", "checkbox"]),
    ("switch", &["AXCheckBox", "checkbox"]),
    ("toggle", &["AXCheckBox", "checkbox"]),
    ("menu item", &["AXMenuItem", "menuitem"]),
    ("menu", &["AXMenuButton", "AXPopUpButton", "AXMenuItem", "menuitem"]),
    ("field", &["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "field", "combobox"]),
];
pub const MAX_NAME_WORDS: usize = 6;
static REPEAT: LazyLock<Regex> = LazyLock::new(|| {
    re(
        r"(?i)^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    )
});
static OPEN_THE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(the|my)\s+"));
static OPEN_APP: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)\s+(app|application)$"));
static OPEN_FOLDER: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)\s+folder$"));
static APOSTROPHE_END: LazyLock<Regex> = LazyLock::new(|| re(r"'\s"));
static PRESS_THE: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)^(the\s+)"));
static PRESS_KEY: LazyLock<Regex> = LazyLock::new(|| re(r"(?i)\s+(key|keys)$"));

fn found(r: &Regex, s: &str) -> bool {
    r.is_match(s).unwrap_or(false)
}

fn sub(r: &Regex, s: &str) -> String {
    r.replace(s, "").into_owned()
}

/// A matched command that cannot run here; the message is for the user.
#[derive(Clone, Debug, PartialEq)]
pub struct InstantError(pub String);

#[derive(Clone, Debug, PartialEq)]
pub struct Intent {
    /// open | quit | scroll | press | click | type | repeat | named | element | clear
    pub kind: String,
    /// open: the name; type: the text; named: the element's name.
    pub text: String,
    /// named: a role word the user said ("button"), or "".
    pub role: String,
    /// element: the table id it resolved to.
    pub element: i64,
    pub keys: Vec<String>,
    pub dx: i64,
    pub dy: i64,
    pub button: String,
    pub count: i64,
    /// repeat: 1 = again, 0.5 = a little more.
    pub scale: f64,
}

impl Intent {
    fn new(kind: &str) -> Self {
        Intent {
            kind: kind.into(),
            text: String::new(),
            role: String::new(),
            element: 0,
            keys: Vec::new(),
            dx: 0,
            dy: 0,
            button: "left".into(),
            count: 1,
            scale: 1.0,
        }
    }
}

fn clean(text: &str) -> String {
    let s = strip(text).replace('’', "'");
    let s = sub(&POLITE, &s);
    let s = sub(&PLEASE_END, &s);
    strip(s.trim_end_matches([' ', '.', '!'])).to_string()
}

fn quoted(s: &str) -> Option<String> {
    let s = strip(s);
    let c: Vec<char> = s.chars().collect();
    if c.len() >= 2 && c[0] == c[c.len() - 1] && ['"', '\'', '“'].contains(&c[0]) {
        return Some(c[1..c.len() - 1].iter().collect());
    }
    if c.len() >= 2 && c[0] == '“' && c[c.len() - 1] == '”' {
        return Some(c[1..c.len() - 1].iter().collect());
    }
    None
}

/// The instant command `text` asks for, or `None` (send it to the model).
///
/// `last_scroll` is (time, dx, dy) of the last scroll that ran in this
/// session; "again" and "a little more" match only within 15 s of it.
pub fn match_text(text: &str, last_scroll: Option<(f64, i64, i64)>, now: Option<f64>, platform: Platform) -> Option<Intent> {
    if strip(text).contains('\n') || clen(text) > MAX_TYPE_CHARS + 16 {
        return None;
    }
    let s = clean(text);
    if s.is_empty() {
        return None;
    }
    let low = s.to_lowercase();
    let (verb, rest) = s.split_once(' ').unwrap_or((&s, ""));
    let verb = verb.to_lowercase();
    let rest = strip(rest);

    if verb == "type" && !rest.is_empty() {
        let first_quote = rest.chars().next();
        let body = match quoted(rest) {
            Some(q) => {
                // type "hello" and press "enter": two steps, not one text.
                let more = match first_quote {
                    Some('"') => q.contains('"'),
                    Some('“') => q.contains(['“', '”']),
                    _ => found(&APOSTROPHE_END, &q), // 'don't stop' is one text
                };
                if more {
                    return None;
                }
                q
            }
            None => {
                // Unquoted: literal text only when it does not read like a task.
                if found(&ARTICLE, rest) || found(&TASKY, rest) {
                    return None;
                }
                rest.to_string()
            }
        };
        if body.is_empty() || clen(&body) > MAX_TYPE_CHARS || body.contains('\n') || !is_printable(&body) {
            return None;
        }
        return Some(Intent { text: body, ..Intent::new("type") });
    }

    // Before "close X" quits an app: "close your panel" is no app.
    if found(&CLEAR_INK, &low) {
        return Some(Intent::new("clear"));
    }

    if (verb == "quit" || verb == "close" || verb == "exit") && !rest.is_empty() {
        // "quit Spotify": bring it to the front, then its own Quit shortcut.
        let name = strip(&sub(&OPEN_THE, rest)).to_string();
        let name = strip(&sub(&OPEN_APP, &name)).to_string();
        if name.is_empty()
            || clen(&name) > MAX_OPEN_CHARS
            || split_ws(&name).len() > 3
            || !found(&OPEN_NAME, &name)
            || found(&ARTICLE, &name)
            || found(&TASKY, &name)
            || found(&PART_OF_APP, &name)
            || found(&ADDRESS, &name)
            || [
                "tab",
                "window",
                "it",
                "this",
                "that",
                "all",
                "everything",
                "freefall",
                "this tab",
                "this window",
                "the window",
                "tabs",
                "windows",
                "app",
                "the app",
            ]
            .contains(&name.to_lowercase().as_str())
        {
            return None;
        }
        let k: Vec<String> =
            if platform == Platform::Windows { vec!["alt".into(), "f4".into()] } else { vec!["cmd".into(), "q".into()] };
        return Some(Intent { text: name, keys: k, ..Intent::new("quit") });
    }

    if verb == "open" && !rest.is_empty() {
        let name = strip(&sub(&OPEN_THE, rest)).to_string();
        let name = strip(&sub(&OPEN_APP, &name)).to_string();
        let name = strip(&sub(&OPEN_FOLDER, &name)).to_string();
        if name.is_empty()
            || clen(&name) > MAX_OPEN_CHARS
            || split_ws(&name).len() > 4
            || !found(&OPEN_NAME, &name)
            || found(&ARTICLE, &name)
            || found(&TASKY, &name)
            || found(&NOT_APP, &name)
            || found(&ADDRESS, &name)
            || ["tab", "window", "it", "this", "that", "up", "a new tab", "new tab"].contains(&name.to_lowercase().as_str())
        {
            return None;
        }
        return Some(Intent { text: name, ..Intent::new("open") });
    }

    if let Some(m) = SCROLL.captures(low.as_str()).ok().flatten() {
        let sign = if &m[1] == "down" { 1 } else { -1 };
        let mut notches = DEFAULT_NOTCHES;
        if let Some(n) = m.get(2) {
            notches = crate::py::ascii_digits(n.as_str()).parse().unwrap_or(0);
            if !(1..=MAX_NOTCHES).contains(&notches) {
                return None;
            }
        } else if let Some(w) = m.get(3) {
            let w = w.as_str();
            notches = if w.contains("lot") {
                8
            } else if w == "more" {
                DEFAULT_NOTCHES
            } else {
                1
            };
        }
        return Some(Intent { dy: sign * notches * NOTCH_PX, ..Intent::new("scroll") });
    }

    let keys = |k: &[&str]| k.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    if let Some(m) = TAB.captures(low.as_str()).ok().flatten() {
        let k = if &m[1] == "next" { keys(&["control", "tab"]) } else { keys(&["control", "shift", "tab"]) };
        return Some(Intent { keys: k, ..Intent::new("press") });
    }

    if let Some(m) = ZOOM.captures(low.as_str()).ok().flatten() {
        // Win+= / Win+- would drive the Windows Magnifier, not the app.
        let modifier = if platform == Platform::Windows { "control" } else { "cmd" };
        let k = if &m[1] == "in" { keys(&[modifier, "="]) } else { keys(&[modifier, "-"]) };
        return Some(Intent { keys: k, ..Intent::new("press") });
    }

    if verb == "press" && !rest.is_empty() {
        let chord = sub(&PRESS_THE, rest);
        let chord = strip(&sub(&PRESS_KEY, &chord)).to_string();
        let replaced = chord.replace('+', " ");
        let words = split_ws(&replaced);
        if words.is_empty() || words.len() > 5 {
            return None;
        }
        if let Some(k) = parse_combo_for(&words.join("+"), platform) {
            return Some(Intent { keys: keys(&k), ..Intent::new("press") });
        }
    }

    if let Some(m) = CLICK.captures(low.as_str()).ok().flatten() {
        let word: String = m[1].chars().filter(|c| *c != '-' && *c != ' ').collect();
        return Some(match word.as_str() {
            "doubleclick" => Intent { count: 2, ..Intent::new("click") },
            "rightclick" => Intent { button: "right".into(), ..Intent::new("click") },
            _ => Intent::new("click"),
        });
    }

    if let Some(m) = NAMED.captures(s.as_str()).ok().flatten() {
        if let Some(named) = named(&m[1]) {
            return Some(named);
        }
    }

    if let (Some(m), Some((t, dx, dy)), Some(now)) = (REPEAT.captures(low.as_str()).ok().flatten(), last_scroll, now) {
        if (0.0..=REPEAT_WINDOW_S).contains(&(now - t)) && (dx != 0 || dy != 0) {
            let scale = if m.get(2).is_some() { 0.5 } else { 1.0 };
            return Some(Intent { dx, dy, scale, ..Intent::new("repeat") });
        }
    }
    None
}

/// "the Save button" -> `named` intent "Save" with role "button", or `None`
/// when it does not look like an on-screen name.
fn named(rest: &str) -> Option<Intent> {
    let q = quoted(rest);
    let mut role = String::new();
    let name = match q {
        Some(q) => q,
        None => {
            let mut name = strip(&sub(&NAME_ARTICLE, rest)).to_string();
            if let Some(m) = ROLE_WORD.captures(name.as_str()).ok().flatten() {
                let whole = m.get(0).unwrap();
                if whole.start() > 0 {
                    role = split_ws(&m[1].to_lowercase()).join(" ");
                    let head = strip(&name[..whole.start()]).to_string();
                    name = quoted(&head).unwrap_or(head);
                }
            }
            name
        }
    };
    if name.is_empty()
        || clen(&name) > MAX_OPEN_CHARS
        || split_ws(&name).len() > MAX_NAME_WORDS
        || !is_printable(&name)
        || found(&NAME_PUNCT, &name)
        || ["it", "this", "that", "here", "there", "all", "enter", "return"].contains(&name.to_lowercase().as_str())
    {
        return None;
    }
    Some(Intent { text: name, role, ..Intent::new("named") })
}

/// Python's `str.casefold()`, up to a consistent choice of case: equal for
/// the same pairs of names ("Straße" and "STRASSE").
fn casefold(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            'ı' => out.push(c), // uppercases to "I", but does not fold to "i"
            _ => out.extend(c.to_uppercase().flat_map(char::to_lowercase)),
        }
    }
    out
}

fn norm(s: &str) -> String {
    let s = casefold(s).replace('…', " ").replace("...", " ");
    split_ws(&s).join(" ").trim_matches([' ', '.', ':']).to_string()
}

/// A `named` intent -> an `element` intent when exactly one enabled element
/// of `table` has that name, else `None`: missing, ambiguous or disabled
/// names go to the model.
pub fn resolve(intent: &Intent, table: Option<&ElementTable>) -> Option<Intent> {
    let table = table?;
    if intent.kind != "named" {
        return None;
    }
    let want = norm(&intent.text);
    if want.is_empty() {
        return None; // "click …": no name left, and every untitled element has none either
    }
    let roles = ROLE_HINTS.iter().find(|(r, _)| *r == intent.role).map(|(_, v)| *v);
    let role_of = |el: &Map<String, Value>| el.get("role").and_then(Value::as_str).unwrap_or("").to_string();
    let mut hits: Vec<i64> = table
        .elements
        .iter()
        .filter(|(_, el)| {
            norm(&element_name(el)) == want
                && el.get("enabled") != Some(&Value::Bool(false))
                && roles.is_none_or(|r| r.contains(&role_of(el).as_str()))
        })
        .map(|(n, _)| *n)
        .collect();
    if hits.len() > 1 {
        hits.retain(|n| table.get(*n).is_some_and(|el| ACTIONABLE.contains(&role_of(el).as_str())));
    }
    if hits.len() != 1 {
        return None;
    }
    Some(Intent { text: intent.text.clone(), element: hits[0], ..Intent::new("element") })
}

/// `v` times `k`, at least one 40 px line, same direction.
fn scaled(v: i64, k: f64) -> i64 {
    if v == 0 {
        return 0;
    }
    40.max(py_round(v.abs() as f64 * k)) * v.signum()
}

/// Command lines for `intent` on a frame of `width` x `height` pixels.
/// Scrolls land at the pointer when known, else at the frame centre. A click
/// needs the pointer.
pub fn plan(intent: &Intent, width: i64, height: i64, pointer: Option<(i64, i64)>) -> Result<Vec<String>, InstantError> {
    if width <= 0 || height <= 0 {
        return Err(InstantError("no screen frame yet".into()));
    }
    let pointer = pointer.filter(|(x, y)| (0..width).contains(x) && (0..height).contains(y));
    let (x, y) = pointer.unwrap_or((width / 2, height / 2));
    Ok(match intent.kind.as_str() {
        "scroll" => vec![format!("scroll {x} {y} {} {}", intent.dx, intent.dy)],
        "repeat" => vec![format!("scroll {x} {y} {} {}", scaled(intent.dx, intent.scale), scaled(intent.dy, intent.scale))],
        "press" => vec![format!("press {}", wire_combo(&intent.keys, Platform::current()))],
        "clear" => vec!["clear".to_string()],
        "type" => vec![format!("type {}", quote(&intent.text))],
        "open" => vec![format!("open {}", quote(&intent.text))],
        "quit" => {
            vec![format!("open {}", quote(&intent.text)), "wait 300".to_string(), format!("press {}", intent.keys.join("+"))]
        }
        "element" => vec![format!("press #{}", intent.element)],
        "click" => {
            if pointer.is_none() {
                return Err(InstantError(
                    "Point at what to click, then hold the talk keys and say “click”: the pointer is not over the screen Freefall sees."
                        .into(),
                ));
            }
            if intent.count == 2 {
                vec![format!("double {x} {y}")]
            } else {
                vec![format!("click {x} {y}{}", if intent.button == "right" { " right" } else { "" })]
            }
        }
        k => return Err(InstantError(format!("unknown instant command {}", crate::py::repr(k)))),
    })
}

/// Global point -> pixels of `frame`, or `None` when outside it.
///
/// A cropped frame carries `region` [x, y, w, h] in global points in its
/// meta; a whole-display frame maps through its display (from
/// `session.create`: `origin`, `width_pt`, `height_pt`) found by `meta.display`.
pub fn pointer_in_frame(
    gx: f64,
    gy: f64,
    width: i64,
    height: i64,
    meta: &Map<String, Value>,
    displays: &Map<String, Value>,
) -> Option<(i64, i64)> {
    if !(gx.is_finite() && gy.is_finite()) {
        return None;
    }
    let num = |v: &Value| if v.is_boolean() { None } else { v.as_f64() };
    let region = meta.get("region").and_then(Value::as_array).filter(|r| r.len() == 4);
    let region: Option<Vec<f64>> = region.and_then(|r| r.iter().map(num).collect());
    let (ox, oy, w_pt, h_pt) = match region {
        Some(r) => (r[0], r[1], r[2], r[3]),
        None => {
            let key = match meta.get("display")? {
                Value::String(s) => s.clone(),
                v => v.to_string(),
            };
            let d = displays.get(&key)?.as_object().filter(|d| !d.is_empty())?;
            let origin = d.get("origin")?.as_array()?;
            (num(origin.first()?)?, num(origin.get(1)?)?, num(d.get("width_pt")?)?, num(d.get("height_pt")?)?)
        }
    };
    if !(w_pt > 0.0 && h_pt > 0.0) {
        return None;
    }
    let (lx, ly) = (gx - ox, gy - oy);
    if !(0.0 <= lx && lx < w_pt && 0.0 <= ly && ly < h_pt) {
        return None;
    }
    Some(((lx * width as f64 / w_pt) as i64, (ly * height as f64 / h_pt) as i64))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn table(role: &str, title: &str) -> ElementTable {
        let els = serde_json::json!([
            {"n": 1, "role": "text", "title": title, "x": 5, "y": 5, "w": 40, "h": 20},
            {"n": 2, "role": role, "title": title, "x": 5, "y": 50, "w": 40, "h": 20},
            {"n": 3, "role": "AXButton", "x": 5, "y": 90, "w": 40, "h": 20},
        ]);
        let t = serde_json::json!({"table": "t", "frame_seq": 1, "frame": [100, 200], "elements": els});
        crate::elements::parse_table(&t).unwrap()
    }

    fn hit(text: &str, role: &str) -> Option<i64> {
        let intent = match_text(text, None, None, Platform::Windows).unwrap();
        resolve(&intent, Some(&table(role, "Save"))).map(|i| i.element)
    }

    #[test]
    fn apps_with_a_dot_or_browser_in_the_name() {
        let kind = |t: &str| match_text(t, None, None, Platform::Windows).map(|i| i.kind);
        for name in ["Paint.NET", "notepad.exe", "Battle.net", "draw.io", "Tor Browser", "Control Panel"] {
            assert_eq!(kind(&format!("open {name}")).as_deref(), Some("open"), "{name}");
            assert_eq!(kind(&format!("quit {name}")).as_deref(), Some("quit"), "{name}");
        }
        for t in ["open google.com", "open report.pdf", "close the browser", "close all tabs", "close side panel"] {
            assert_eq!(kind(t), None, "{t}");
        }
    }

    #[test]
    fn press_line_with_a_word_about_the_key() {
        let keys = |t: &str| {
            let p = crate::commands::parse_line_for(t, None, None, 0, None, Platform::Windows);
            p.map(|p| p.command().map(|c| c.raw.clone()))
        };
        assert_eq!(keys("Press Enter key"), Some(Some("press Enter".into())));
        assert_eq!(keys("press down arrow"), Some(Some("press down".into())));
        assert_eq!(keys("press enter (submit)"), Some(Some("press enter".into())));
        assert_eq!(keys("press cmd c"), Some(None));
        assert_eq!(keys("Press Enter to submit the form"), None);
    }

    #[test]
    fn a_name_with_no_text_presses_nothing() {
        assert_eq!(hit("click …", "AXButton"), None);
        assert_eq!(hit("click \":\"", "AXButton"), None);
        assert_eq!(hit("click Save", "AXButton"), Some(2));
    }

    #[test]
    fn windows_and_linux_roles_are_controls() {
        assert_eq!(hit("click Save", "button"), Some(2));
        assert_eq!(hit("click the Save field", "field"), Some(2));
        assert_eq!(hit("click the Save menu item", "menuitem"), Some(2));
        let t = serde_json::json!({"table": "t", "frame_seq": 1, "frame": [100, 100], "elements": [
            {"n": 1, "role": "field", "x": 5, "y": 5, "w": 40, "h": 20},
            {"n": 2, "role": "group", "x": 5, "y": 5, "w": 40, "h": 20}]});
        assert_eq!(crate::elements::parse_table(&t).unwrap().len(), 1);
    }

    #[test]
    fn zoom_uses_control_on_windows() {
        let keys = |p| match_text("zoom in", None, None, p).unwrap().keys;
        assert_eq!(keys(Platform::Windows), ["control", "="]);
        assert_eq!(keys(Platform::MacOs), ["cmd", "="]);
        let out = match_text("Zoom out", None, None, Platform::Windows).unwrap().keys;
        assert_eq!(out, ["control", "-"]);
    }
}
