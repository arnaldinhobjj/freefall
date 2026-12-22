//! Key names -> macOS virtual key codes (ANSI layout) and modifier flags.
//! Port of `act/keys.py`: pure data, usable on every platform.

use crate::Platform;

pub const KEY_CODES: &[(&str, u16)] = &[
    // letters
    ("a", 0),
    ("s", 1),
    ("d", 2),
    ("f", 3),
    ("h", 4),
    ("g", 5),
    ("z", 6),
    ("x", 7),
    ("c", 8),
    ("v", 9),
    ("b", 11),
    ("q", 12),
    ("w", 13),
    ("e", 14),
    ("r", 15),
    ("y", 16),
    ("t", 17),
    ("o", 31),
    ("u", 32),
    ("i", 34),
    ("p", 35),
    ("l", 37),
    ("j", 38),
    ("k", 40),
    ("n", 45),
    ("m", 46),
    // digits
    ("1", 18),
    ("2", 19),
    ("3", 20),
    ("4", 21),
    ("6", 22),
    ("5", 23),
    ("9", 25),
    ("7", 26),
    ("8", 28),
    ("0", 29),
    // punctuation
    ("=", 24),
    ("+", 24),
    ("-", 27),
    ("]", 30),
    ("[", 33),
    ("'", 39),
    (";", 41),
    ("\\", 42),
    (",", 43),
    ("/", 44),
    (".", 47),
    ("`", 50),
    // named keys
    ("return", 36),
    ("tab", 48),
    ("space", 49),
    ("delete", 51),
    ("escape", 53),
    ("forwarddelete", 117),
    ("home", 115),
    ("end", 119),
    ("pageup", 116),
    ("pagedown", 121),
    ("left", 123),
    ("right", 124),
    ("down", 125),
    ("up", 126),
    ("help", 114),
    ("capslock", 57),
    ("f1", 122),
    ("f2", 120),
    ("f3", 99),
    ("f4", 118),
    ("f5", 96),
    ("f6", 97),
    ("f7", 98),
    ("f8", 100),
    ("f9", 101),
    ("f10", 109),
    ("f11", 103),
    ("f12", 111),
    ("volumeup", 72),
    ("volumedown", 73),
    ("mute", 74),
    // modifiers
    ("cmd", 55),
    ("shift", 56),
    ("option", 58),
    ("control", 59),
    ("fn", 63),
    ("rightcmd", 54),
    ("rightshift", 60),
    ("rightoption", 61),
    ("rightcontrol", 62),
];

pub const ALIASES: &[(&str, &str)] = &[
    ("command", "cmd"),
    ("meta", "cmd"),
    ("super", "cmd"),
    ("win", "cmd"),
    ("⌘", "cmd"),
    ("rightwin", "rightcmd"),
    ("rightalt", "rightoption"),
    ("rightctrl", "rightcontrol"),
    ("alt", "option"),
    ("opt", "option"),
    ("⌥", "option"),
    ("ctrl", "control"),
    ("ctl", "control"),
    ("⌃", "control"),
    ("⇧", "shift"),
    ("enter", "return"),
    ("ret", "return"),
    ("↩", "return"),
    ("esc", "escape"),
    ("backspace", "delete"),
    ("bksp", "delete"),
    ("del", "forwarddelete"),
    ("pgup", "pageup"),
    ("pgdn", "pagedown"),
    ("page_up", "pageup"),
    ("page_down", "pagedown"),
    ("arrowleft", "left"),
    ("arrowright", "right"),
    ("arrowup", "up"),
    ("arrowdown", "down"),
    ("spacebar", "space"),
    ("minus", "-"),
    ("equal", "="),
    ("equals", "="),
    ("comma", ","),
    ("period", "."),
    ("slash", "/"),
    ("backslash", "\\"),
    ("semicolon", ";"),
    ("quote", "'"),
    ("backtick", "`"),
    ("grave", "`"),
    ("plus", "+"),
];

pub const MODIFIER_FLAGS: &[(&str, u64)] = &[
    ("shift", 0x0002_0000),
    ("control", 0x0004_0000),
    ("option", 0x0008_0000),
    ("cmd", 0x0010_0000),
    ("fn", 0x0080_0000),
    ("rightshift", 0x0002_0000),
    ("rightcontrol", 0x0004_0000),
    ("rightoption", 0x0008_0000),
    ("rightcmd", 0x0010_0000),
];

pub fn key_code(name: &str) -> Option<u16> {
    KEY_CODES.iter().find(|(k, _)| *k == name).map(|(_, c)| *c)
}

pub fn is_modifier(name: &str) -> bool {
    MODIFIER_FLAGS.iter().any(|(k, _)| *k == name)
}

fn canonical(name: &str) -> Option<&'static str> {
    KEY_CODES.iter().find(|(k, _)| *k == name).map(|(k, _)| *k)
}

/// The canonical key name, or `None` if unknown (current platform).
pub fn normalize_key(name: &str) -> Option<&'static str> {
    normalize_key_for(name, Platform::current())
}

/// `normalize_key` with the platform's rules: on Windows the literal Delete
/// key is forward delete, while Backspace stays `delete`.
pub fn normalize_key_for(name: &str, platform: Platform) -> Option<&'static str> {
    let k = crate::py::strip(name).to_lowercase();
    if k.is_empty() {
        return None;
    }
    if k.chars().count() == 1 {
        if let Some(c) = canonical(&k) {
            return Some(c);
        }
    }
    if platform == Platform::Windows && k == "delete" {
        return Some("forwarddelete");
    }
    let k = ALIASES.iter().find(|(a, _)| *a == k).map(|(_, v)| *v).unwrap_or(&k);
    canonical(k)
}

/// `"cmd+shift+t"` -> `["cmd", "shift", "t"]`; `None` if any key is unknown.
pub fn parse_combo(combo: &str) -> Option<Vec<&'static str>> {
    parse_combo_for(combo, Platform::current())
}

/// The longest real shortcut: four modifiers, fn and a key.
pub const MAX_COMBO_KEYS: usize = 6;

pub fn parse_combo_for(combo: &str, platform: Platform) -> Option<Vec<&'static str>> {
    let text = crate::py::strip(combo);
    if text == "+" {
        return None;
    }
    let squeezed = text.replace(' ', "");
    let mut parts: Vec<&str> = squeezed.split('+').collect();
    // "cmd++" means cmd and "+": the empty trailing part is the plus key.
    if parts.last() == Some(&"") && text.ends_with("++") {
        parts.truncate(parts.len().saturating_sub(2));
        parts.push("+");
    }
    let mut keys = Vec::with_capacity(parts.len());
    for p in parts {
        if p.is_empty() {
            return None;
        }
        let key = normalize_key_for(p, platform)?;
        if keys.contains(&key) || keys.len() >= MAX_COMBO_KEYS {
            return None;
        }
        keys.push(key);
    }
    if keys.is_empty() { None } else { Some(keys) }
}

/// Canonical keys -> a chord every parser reads back as the same keys (this
/// one and the client's). A lone "+", a trailing backtick and a lone comma do
/// not survive as symbols, and on Windows "delete" would be read as forward delete.
pub fn wire_combo<S: AsRef<str>>(keys: &[S], platform: Platform) -> String {
    let win = platform == Platform::Windows;
    let name = |k| match k {
        "+" => "plus",
        "delete" if win => "backspace",
        "`" if !win => "backtick",
        "," if !win => "comma",
        k => k,
    };
    keys.iter().map(|k| name(k.as_ref()).to_string()).collect::<Vec<_>>().join("+")
}

pub fn flags_for<'a>(keys: impl IntoIterator<Item = &'a str>) -> u64 {
    keys.into_iter().filter_map(|k| MODIFIER_FLAGS.iter().find(|(m, _)| *m == k).map(|(_, f)| *f)).fold(0, |a, f| a | f)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn combos() {
        assert_eq!(parse_combo_for("cmd+shift+t", Platform::MacOs), Some(vec!["cmd", "shift", "t"]));
        assert_eq!(parse_combo_for("cmd++", Platform::MacOs), Some(vec!["cmd", "+"]));
        assert_eq!(parse_combo_for("+", Platform::MacOs), None);
        assert_eq!(parse_combo_for("ctrl+nope", Platform::MacOs), None);
        assert_eq!(normalize_key_for("Delete", Platform::Windows), Some("forwarddelete"));
        assert_eq!(normalize_key_for("Delete", Platform::MacOs), Some("delete"));
        assert_eq!(wire_combo(&["delete"], Platform::Windows), "backspace");
        assert_eq!(wire_combo(&["cmd", "`"], Platform::MacOs), "cmd+backtick");
        assert_eq!(wire_combo(&["cmd", "`"], Platform::Windows), "cmd+`");
        assert_eq!(flags_for(["cmd", "shift", "a"]), 0x0012_0000);
    }
}
