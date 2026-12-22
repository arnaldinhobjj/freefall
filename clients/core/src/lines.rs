//! The command lines the brain sends in `computer.commands` (the same grammar
//! as the Python and Swift parsers, aliases and loose spelling included):
//!
//! ```text
//! move X Y            click X Y [left|right|middle] [xN]    double X Y
//! drag X1 Y1 X2 Y2    scroll X Y DX DY                       type "text"
//! press KEY[+KEY]     hold KEY | release KEY | release all    wait MS
//! hold mouse [left|right|middle] | release mouse
//! press #N            type #N "text"                         focus #N
//! inspect/say/done/note/task/point, circle/arrow/highlight/clear
//!                                      (no input: acknowledged as noop)
//! ```

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Button {
    Left,
    Right,
    Middle,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Line {
    Move {
        x: i64,
        y: i64,
    },
    Click {
        x: i64,
        y: i64,
        button: Button,
        count: u32,
    },
    Double {
        x: i64,
        y: i64,
    },
    Drag {
        x1: i64,
        y1: i64,
        x2: i64,
        y2: i64,
    },
    Scroll {
        x: i64,
        y: i64,
        dx: i64,
        dy: i64,
    },
    Type {
        text: String,
    },
    Press {
        keys: Vec<String>,
    },
    /// A key, or `mouse_left`, `mouse_right`, `mouse_middle`.
    Hold {
        key: String,
    },
    /// A key, `mouse` (whichever button is held) or `all`.
    Release {
        key: String,
    },
    Wait {
        ms: u64,
    },
    PressElement {
        n: u32,
    },
    TypeElement {
        n: u32,
        text: String,
    },
    FocusElement {
        n: u32,
    },
    /// say, done, note, task, inspect, point and ink: nothing is posted.
    NoInput {
        verb: String,
    },
}

pub const MAX_TYPE_CHARS: usize = 2_000;
pub const MAX_WAIT_MS: u64 = 10_000;

impl Line {
    pub fn is_element(&self) -> bool {
        matches!(self, Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. })
    }
    /// The frame-pixel point a pointer line acts on (first point for drag).
    pub fn point(&self) -> Option<(i64, i64)> {
        match *self {
            Line::Move { x, y } | Line::Click { x, y, .. } | Line::Double { x, y } | Line::Scroll { x, y, .. } => Some((x, y)),
            Line::Drag { x1, y1, .. } => Some((x1, y1)),
            _ => None,
        }
    }
    pub fn posts_input(&self) -> bool {
        !matches!(self, Line::NoInput { .. } | Line::Wait { .. })
    }
}

/// Other names for a key (the same table as `act/keys.py` and `Keys.swift`).
#[rustfmt::skip]
const KEY_ALIASES: &[(&str, &str)] = &[
    ("command", "cmd"), ("meta", "cmd"), ("super", "cmd"), ("win", "cmd"), ("⌘", "cmd"),
    ("rightwin", "rightcmd"), ("rightalt", "rightoption"), ("rightctrl", "rightcontrol"),
    ("alt", "option"), ("opt", "option"), ("⌥", "option"),
    ("ctrl", "control"), ("ctl", "control"), ("⌃", "control"), ("⇧", "shift"),
    ("enter", "return"), ("ret", "return"), ("↩", "return"), ("esc", "escape"),
    ("backspace", "delete"), ("bksp", "delete"), ("del", "forwarddelete"),
    ("pgup", "pageup"), ("pgdn", "pagedown"), ("page_up", "pageup"), ("page_down", "pagedown"),
    ("arrowleft", "left"), ("arrowright", "right"), ("arrowup", "up"), ("arrowdown", "down"),
    ("spacebar", "space"), ("minus", "-"), ("equal", "="), ("equals", "="), ("comma", ","),
    ("period", "."), ("slash", "/"), ("backslash", "\\"), ("semicolon", ";"), ("quote", "'"),
    ("backtick", "`"), ("grave", "`"), ("plus", "+"),
];

/// One name per key, to compare keys. Lines and planned events keep the name
/// as written: what "delete" means depends on the OS, so the backend decides.
pub fn canonical_key(name: &str) -> &str {
    KEY_ALIASES.iter().find(|(alias, _)| *alias == name).map_or(name, |(_, key)| key)
}

fn combo(text: &str) -> Result<Vec<String>, String> {
    let text: String = text.split_whitespace().collect();
    let mut parts: Vec<&str> = text.split('+').collect();
    if text != "+" && text.ends_with("++") {
        parts.truncate(parts.len() - 2); // "cmd++" is cmd and "+"
        parts.push("+");
    }
    if parts.iter().any(|p| p.is_empty()) {
        return Err("empty key in combo".into());
    }
    Ok(parts.into_iter().map(str::to_lowercase).collect())
}

/// A decimal number as the brain reads it: rounded, halves to even.
fn int(tok: Option<&&str>) -> Result<i64, String> {
    let tok = tok.ok_or("missing number")?;
    let (whole, fraction) = tok.strip_prefix('-').unwrap_or(tok).split_once('.').unwrap_or((tok.trim_start_matches('-'), "0"));
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    if !digits(whole) || !digits(fraction) {
        return Err("not a number".into());
    }
    let v: f64 = tok.parse().map_err(|_| "not a number")?;
    if !(i32::MIN as f64..=i32::MAX as f64).contains(&v) {
        return Err("number out of range".into());
    }
    Ok(v.round_ties_even() as i64)
}

fn element_id(tok: &str) -> Option<Result<u32, String>> {
    let digits = tok.strip_prefix('#')?;
    Some(match digits.parse::<u32>() {
        Ok(n) if (1..=100_000).contains(&n) => Ok(n),
        _ => Err("bad element id".into()),
    })
}

fn quoted(s: &str) -> bool {
    s.len() >= 2 && s.starts_with(['"', '\'']) && s.chars().next() == s.chars().last()
}

/// The text of a string argument, as the brain reads it: quotes around the
/// whole argument are dropped and `\\ \" \' \n \t` unescaped; without quotes the
/// argument is the text itself. A quote that never closes is an error.
pub fn unquote(s: &str) -> Result<String, String> {
    let s = s.trim();
    let mut chars = s.chars();
    if let Some(q @ ('"' | '\'')) = chars.next() {
        let mut closed = false;
        while let Some(c) = chars.next() {
            match c {
                '\\' => _ = chars.next(),
                c if c == q => {
                    closed = true;
                    break;
                }
                _ => {}
            }
        }
        if !closed {
            return Err("unterminated string".into());
        }
    }
    if !quoted(s) {
        return Ok(s.to_string());
    }
    let mut out = String::new();
    let mut chars = s[1..s.len() - 1].chars();
    while let Some(c) = chars.next() {
        match (c, if c == '\\' { chars.next() } else { None }) {
            ('\\', Some('n')) => out.push('\n'),
            ('\\', Some('t')) => out.push('\t'),
            ('\\', Some(e @ ('"' | '\'' | '\\'))) => out.push(e),
            ('\\', Some(e)) => out.extend(['\\', e]),
            _ => out.push(c),
        }
    }
    Ok(out)
}

/// Parse one line. The brain sends each line as the model wrote it (only
/// bullets, code marks and call parentheses are cleaned off), so this accepts
/// what the brain's parser accepts and reads it the same way.
pub fn parse(line: &str) -> Result<Line, String> {
    let line = line.trim();
    let end = line.find(|c: char| !(c.is_ascii_alphabetic() || c == '_')).unwrap_or(line.len());
    let written = line[..end].to_ascii_lowercase();
    let mut rest = line[end..].trim();
    let verb = match written.as_str() {
        "doubleclick" | "double_click" | "dblclick" => "double",
        "rightclick" | "right_click" => "click",
        "mouse_move" | "hover" => "move",
        "key" | "hotkey" | "keypress" => "press",
        "sleep" => "wait",
        "finish" => "done",
        "write" => "type",
        v => v,
    };
    let toks: Vec<&str> = rest.split(|c: char| c.is_whitespace() || c == ',').filter(|t| !t.is_empty()).collect();
    let num = |i: usize| int(toks.get(i));
    if rest.starts_with('#') && matches!(verb, "press" | "click" | "type" | "focus") {
        let digits = rest[1..].find(|c: char| !c.is_ascii_digit()).map_or(rest.len(), |i| i + 1);
        let n = element_id(&rest[..digits]).ok_or("bad element id")??;
        let tail = rest[digits..].trim();
        if verb == "type" {
            let tail = tail.strip_prefix(':').unwrap_or(tail).trim();
            if !quoted(tail) {
                return Err("type #N needs quoted text".into());
            }
            return check_text(Line::TypeElement { n, text: unquote(tail)? });
        }
        if !tail.is_empty() || written.starts_with("right") {
            return Err("an element line takes no options".into());
        }
        return Ok(if verb == "focus" { Line::FocusElement { n } } else { Line::PressElement { n } });
    }
    Ok(match verb {
        "move" => Line::Move { x: num(0)?, y: num(1)? },
        "click" => {
            let (x, y) = (num(0)?, num(1)?);
            let mut button = if written.starts_with("right") { Button::Right } else { Button::Left };
            let mut count = 1;
            for t in &toks[2..] {
                match t.to_ascii_lowercase().as_str() {
                    "left" => button = Button::Left,
                    "right" => button = Button::Right,
                    "middle" => button = Button::Middle,
                    "x1" => count = 1,
                    "x2" => count = 2,
                    "x3" => count = 3,
                    _ => return Err(format!("unknown click option {t}")),
                }
            }
            Line::Click { x, y, button, count }
        }
        "double" => Line::Double { x: num(0)?, y: num(1)? },
        "drag" => Line::Drag { x1: num(0)?, y1: num(1)?, x2: num(2)?, y2: num(3)? },
        "scroll" => Line::Scroll { x: num(0)?, y: num(1)?, dx: num(2)?, dy: num(3)? },
        "type" => {
            rest = rest.strip_prefix(':').unwrap_or(rest);
            return check_text(Line::Type { text: unquote(rest)? });
        }
        "press" => Line::Press { keys: combo(if rest.contains('+') { rest } else { toks.first().ok_or("missing key")? })? },
        "focus" => return Err("focus needs #N".into()),
        "hold" | "release" => {
            let key = toks.first().ok_or("missing key")?.to_lowercase();
            match (verb, key.as_str()) {
                ("hold", "mouse") => {
                    let button = toks.get(1).map_or("left".into(), |b| b.to_ascii_lowercase());
                    if !matches!(button.as_str(), "left" | "right" | "middle") {
                        return Err(format!("unknown mouse button {button}"));
                    }
                    Line::Hold { key: format!("mouse_{button}") }
                }
                ("hold", _) => Line::Hold { key },
                _ => Line::Release { key },
            }
        }
        "wait" => {
            let ms = num(0)?;
            if !(0..=MAX_WAIT_MS as i64).contains(&ms) {
                return Err("wait out of range".into());
            }
            Line::Wait { ms: ms as u64 }
        }
        "inspect" | "say" | "done" | "note" | "task" | "point" | "ink" | "circle" | "arrow" | "highlight" | "clear" => {
            Line::NoInput { verb: verb.into() }
        }
        "" => return Err("empty line".into()),
        other => return Err(format!("unknown verb {other}")),
    })
}

fn check_text(line: Line) -> Result<Line, String> {
    match &line {
        Line::Type { text } | Line::TypeElement { text, .. } if text.is_empty() => Err("type needs text".into()),
        Line::Type { text } | Line::TypeElement { text, .. } if text.chars().count() > MAX_TYPE_CHARS => {
            Err("text too long".into())
        }
        _ => Ok(line),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_demo_script_and_elements() {
        assert_eq!(parse("move 640 360").unwrap(), Line::Move { x: 640, y: 360 });
        assert_eq!(parse("click 640 360 right x2").unwrap(), Line::Click { x: 640, y: 360, button: Button::Right, count: 2 });
        assert_eq!(parse(r#"type "hello \"you\"\n""#).unwrap(), Line::Type { text: "hello \"you\"\n".into() });
        assert_eq!(parse("press cmd+Space").unwrap(), Line::Press { keys: vec!["cmd".into(), "space".into()] });
        assert_eq!(parse("press #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(parse("click #3").unwrap(), Line::PressElement { n: 3 });
        assert_eq!(parse(r#"type #2 "Jev""#).unwrap(), Line::TypeElement { n: 2, text: "Jev".into() });
        assert_eq!(parse("focus #9").unwrap(), Line::FocusElement { n: 9 });
        assert_eq!(parse(r#"say "This is a dry run.""#).unwrap(), Line::NoInput { verb: "say".into() });
        assert_eq!(parse("drag 1 2 3 4").unwrap().point(), Some((1, 2)));
    }

    #[test]
    fn reads_loose_lines_as_the_brain_does() {
        // The brain accepts these and sends them on as written.
        let click = |x, y, button, count| Line::Click { x, y, button, count };
        let press = |keys: &[&str]| Line::Press { keys: keys.iter().map(|k| k.to_string()).collect() };
        let text = |t: &str| Line::Type { text: t.into() };
        for (line, want) in [
            ("click 10, 20", click(10, 20, Button::Left, 1)),
            ("Click 10.5 11.5 Right X2", click(10, 12, Button::Right, 2)),
            ("rightclick 10 20", click(10, 20, Button::Right, 1)),
            ("double_click 1 2", Line::Double { x: 1, y: 2 }),
            ("move 1 2 3", Line::Move { x: 1, y: 2 }),
            ("press cmd + T", press(&["cmd", "t"])),
            ("press Ctrl+Enter", press(&["ctrl", "enter"])),
            ("press cmd++", press(&["cmd", "+"])),
            ("type hello world", text("hello world")),
            ("type: 'it\\'s'", text("it's")),
            (r#"type "a" and "b""#, text(r#"a" and "b"#)),
            (r#"type "C:\Users""#, text(r"C:\Users")),
            ("hold mouse", Line::Hold { key: "mouse_left".into() }),
            ("release mouse", Line::Release { key: "mouse".into() }),
            ("release all", Line::Release { key: "all".into() }),
            ("sleep 200", Line::Wait { ms: 200 }),
            ("circle 10 10 5", Line::NoInput { verb: "circle".into() }),
        ] {
            assert_eq!(parse(line), Ok(want), "{line}");
        }
    }

    #[test]
    fn rejects_malformed_lines() {
        for bad in [
            "",
            "click",
            "click 1",
            "click 1 2 sideways",
            "click 1 2 x9",
            "press",
            "press a++b",
            "focus 3",
            "press #0",
            "wait 99999",
            "rm -rf /",
            "hold mouse sideways",
            r#"type "cut off"#,
            r#"type """#,
            "press #3 x",
        ] {
            assert!(parse(bad).is_err(), "{bad}");
        }
        let long = format!("type \"{}\"", "a".repeat(MAX_TYPE_CHARS + 1));
        assert!(parse(&long).is_err());
    }
}
