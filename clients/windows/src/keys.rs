//! Key names to Windows virtual-key codes, and planned events to SendInput
//! records. Pure: no Win32 calls, so it is tested on any OS.
//!
//! Ported from the Windows port in the aievolutionpl/Voice-control-agent fork
//! of Freefall, file `src/freefall/act/windows.py`, MIT licensed
//! (<https://github.com/aievolutionpl/Voice-control-agent/blob/main/LICENSE>):
//! the virtual-key table, extended keys,
//! the 65536-unit absolute pointer mapping, Unicode typing as UTF-16 units and
//! the wheel range check.
//!
//! SendInput posts system input: it moves the user's pointer and goes to the
//! foreground window. Freefall uses it only in drive mode. Background mode
//! acts through UI Automation patterns on the bound target instead.

use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;

pub const KEYEVENTF_EXTENDEDKEY: u32 = 0x0001;
pub const KEYEVENTF_KEYUP: u32 = 0x0002;
pub const KEYEVENTF_UNICODE: u32 = 0x0004;
pub const MOUSEEVENTF_MOVE: u32 = 0x0001;
pub const MOUSEEVENTF_WHEEL: u32 = 0x0800;
pub const MOUSEEVENTF_HWHEEL: u32 = 0x1000;
pub const MOUSEEVENTF_VIRTUALDESK: u32 = 0x4000;
pub const MOUSEEVENTF_ABSOLUTE: u32 = 0x8000;
pub const WHEEL_DELTA: i64 = 120;
const VK_RETURN: u16 = 0x0D;

/// Shift, Ctrl, Alt, left and right Windows keys: input must not start while
/// the user holds one, or plain input would become a different shortcut.
pub const MODIFIER_VKS: [u16; 5] = [0x10, 0x11, 0x12, 0x5B, 0x5C];

/// Key names as they arrive on the wire: the brain sends the line as the model
/// wrote it, so this holds the shared names and their aliases (`act/keys.py`).
/// As there, on Windows the literal "delete" is the Delete key (it removes the
/// next character); "backspace" is Backspace.
const NAMED: &[(&str, u16)] = &[
    ("backspace", 0x08),
    ("bksp", 0x08),
    ("tab", 0x09),
    ("return", 0x0D),
    ("enter", 0x0D),
    ("ret", 0x0D),
    ("↩", 0x0D),
    ("capslock", 0x14),
    ("escape", 0x1B),
    ("esc", 0x1B),
    ("space", 0x20),
    ("spacebar", 0x20),
    ("pageup", 0x21),
    ("page_up", 0x21),
    ("pgup", 0x21),
    ("pagedown", 0x22),
    ("page_down", 0x22),
    ("pgdn", 0x22),
    ("end", 0x23),
    ("home", 0x24),
    ("left", 0x25),
    ("arrowleft", 0x25),
    ("up", 0x26),
    ("arrowup", 0x26),
    ("right", 0x27),
    ("arrowright", 0x27),
    ("down", 0x28),
    ("arrowdown", 0x28),
    ("delete", 0x2E),
    ("del", 0x2E),
    ("forwarddelete", 0x2E),
    ("help", 0x2F),
    ("cmd", 0x5B),
    ("win", 0x5B),
    ("command", 0x5B),
    ("meta", 0x5B),
    ("super", 0x5B),
    ("⌘", 0x5B),
    ("rightcmd", 0x5C),
    ("rightwin", 0x5C),
    ("shift", 0xA0),
    ("⇧", 0xA0),
    ("rightshift", 0xA1),
    ("control", 0xA2),
    ("ctrl", 0xA2),
    ("ctl", 0xA2),
    ("⌃", 0xA2),
    ("rightcontrol", 0xA3),
    ("rightctrl", 0xA3),
    ("option", 0xA4),
    ("alt", 0xA4),
    ("opt", 0xA4),
    ("⌥", 0xA4),
    ("rightoption", 0xA5),
    ("rightalt", 0xA5),
    ("mute", 0xAD),
    ("volumedown", 0xAE),
    ("volumeup", 0xAF),
];

/// Names of punctuation keys, resolved through the target's layout.
const PUNCTUATION: &[(&str, char)] = &[
    ("minus", '-'),
    ("equal", '='),
    ("equals", '='),
    ("plus", '+'),
    ("comma", ','),
    ("period", '.'),
    ("slash", '/'),
    ("backslash", '\\'),
    ("semicolon", ';'),
    ("quote", '\''),
    ("backtick", '`'),
    ("grave", '`'),
];

/// Page keys, End, Home, arrows, Delete, the Windows keys, right Ctrl and
/// Alt, and the volume keys.
const EXTENDED: &[u16] = &[0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B, 0x5C, 0xA3, 0xA5, 0xAD, 0xAE, 0xAF];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Vk {
    Code(u16),
    /// Punctuation: the code depends on the target window's keyboard layout
    /// (VkKeyScanExW). The real backend resolves it and must refuse a key
    /// that would need extra modifiers.
    NeedsLayout(char),
}

pub fn virtual_key(key: &str) -> Result<Vk, String> {
    let k = key.to_ascii_lowercase();
    if let Some((_, vk)) = NAMED.iter().find(|(n, _)| *n == k) {
        return Ok(Vk::Code(*vk));
    }
    if let Some((_, c)) = PUNCTUATION.iter().find(|(n, _)| *n == k) {
        return Ok(Vk::NeedsLayout(*c));
    }
    if let Some(n) = (1..=12).find(|n| k == format!("f{n}")) {
        return Ok(Vk::Code(0x70 + n - 1));
    }
    let mut chars = k.chars();
    match (chars.next(), chars.next()) {
        (Some(c), None) if c.is_ascii_alphanumeric() => Ok(Vk::Code(c.to_ascii_uppercase() as u16)),
        (Some(c), None) => Ok(Vk::NeedsLayout(c)),
        _ => Err(format!("unsupported Windows key: {key}")),
    }
}

pub fn is_extended(key: &str) -> bool {
    matches!(virtual_key(key), Ok(Vk::Code(vk)) if EXTENDED.contains(&vk))
}

/// A global pixel to SendInput's 0..65535 absolute space over the virtual
/// desktop (`origin`, `size` from SM_X/YVIRTUALSCREEN, SM_CX/CYVIRTUALSCREEN),
/// aiming inside the target pixel.
pub fn absolute(point: f64, origin: i32, size: i32) -> Result<i32, String> {
    let pixel = point.floor() as i64 - origin as i64;
    if !(0 < size && size <= 65536 && 0 <= pixel && pixel < size as i64) {
        return Err("pointer outside the addressable Windows desktop".into());
    }
    Ok((((pixel as f64 + 0.5) * 65536.0 / size as f64) - 0.5).ceil() as i32)
}

pub fn utf16_units(text: &str) -> Vec<u16> {
    text.encode_utf16().collect()
}

/// One SendInput INPUT record, before it becomes the Win32 struct.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Record {
    Mouse { dx: i32, dy: i32, data: i32, flags: u32 },
    Key { vk: u16, scan: u16, flags: u32 },
    Sleep { ms: u64 },
}

/// The virtual desktop: `[x, y, width, height]` in physical pixels.
pub type VirtualScreen = [i32; 4];

fn buttons(b: Button) -> (u32, u32) {
    match b {
        Button::Left => (0x0002, 0x0004),
        Button::Right => (0x0008, 0x0010),
        Button::Middle => (0x0020, 0x0040),
    }
}

/// Planned events to SendInput records. Keys that need the target's layout
/// are refused here; the real backend resolves them first.
pub fn records(events: &[PlannedEvent], screen: VirtualScreen) -> Result<Vec<Record>, String> {
    let mut out = Vec::new();
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => out.push(Record::Mouse {
                dx: absolute(*x, screen[0], screen[2])?,
                dy: absolute(*y, screen[1], screen[3])?,
                data: 0,
                flags: MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            }),
            PlannedEvent::MouseDown { button } => out.push(Record::Mouse { dx: 0, dy: 0, data: 0, flags: buttons(*button).0 }),
            PlannedEvent::MouseUp { button } => out.push(Record::Mouse { dx: 0, dy: 0, data: 0, flags: buttons(*button).1 }),
            PlannedEvent::Scroll { dx, dy } => {
                // Positive wheel deltas scroll up or right; the value is a signed 16-bit count.
                // Checked: a huge or i64::MIN distance must be refused, not overflow.
                let reach = dx.checked_abs().zip(dy.checked_abs()).and_then(|(a, b)| a.max(b).checked_mul(WHEEL_DELTA));
                if !matches!(reach, Some(r) if r <= 32767) {
                    return Err("scroll distance exceeds the Windows wheel range".into());
                }
                for (flags, lines) in [(MOUSEEVENTF_WHEEL, *dy), (MOUSEEVENTF_HWHEEL, -*dx)] {
                    if lines != 0 {
                        out.push(Record::Mouse { dx: 0, dy: 0, data: (lines * WHEEL_DELTA) as i32, flags });
                    }
                }
            }
            PlannedEvent::KeyDown { key } | PlannedEvent::KeyUp { key } => {
                let vk = match virtual_key(key)? {
                    Vk::Code(vk) => vk,
                    Vk::NeedsLayout(c) => return Err(format!("key {c:?} needs the target's keyboard layout")),
                };
                let mut flags = if is_extended(key) { KEYEVENTF_EXTENDEDKEY } else { 0 };
                if matches!(e, PlannedEvent::KeyUp { .. }) {
                    flags |= KEYEVENTF_KEYUP;
                }
                out.push(Record::Key { vk, scan: 0, flags });
            }
            PlannedEvent::Unicode { text } => {
                // UTF-16 units straight to the window: the clipboard and the
                // user's layout stay untouched; surrogate pairs included.
                // A line break presses Return (SAFETY.md): many apps ignore a
                // bare line feed character.
                for unit in utf16_units(&text.replace("\r\n", "\n")) {
                    let (vk, scan, flags) =
                        if matches!(unit, 0x0A | 0x0D) { (VK_RETURN, 0, 0) } else { (0, unit, KEYEVENTF_UNICODE) };
                    out.push(Record::Key { vk, scan, flags });
                    out.push(Record::Key { vk, scan, flags: flags | KEYEVENTF_KEYUP });
                }
            }
            PlannedEvent::Sleep { ms } => out.push(Record::Sleep { ms: *ms }),
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_letters_function_and_layout_keys() {
        assert_eq!(virtual_key("return").unwrap(), Vk::Code(0x0D));
        assert_eq!(virtual_key("cmd").unwrap(), Vk::Code(0x5B));
        assert_eq!(virtual_key("a").unwrap(), Vk::Code(0x41));
        assert_eq!(virtual_key("7").unwrap(), Vk::Code(0x37));
        assert_eq!(virtual_key("F12").unwrap(), Vk::Code(0x7B));
        assert_eq!(virtual_key(";").unwrap(), Vk::NeedsLayout(';'));
        assert!(virtual_key("f13").is_err());
        // Only f1 to f12 are key names; Python refuses these too.
        for bad in ["f0", "f05", "f012", "f+5"] {
            assert!(virtual_key(bad).is_err(), "{bad}");
        }
        assert!(virtual_key("hyper").is_err());
        assert!(is_extended("left") && !is_extended("a"));
    }

    /// The brain sends "press Delete" and "press ctrl+pgup" as written, and has
    /// checked them as the Delete key and Ctrl+Page Up.
    #[test]
    fn names_as_the_model_writes_them() {
        for (name, vk, extended) in [
            ("Delete", 0x2E, true),
            ("del", 0x2E, true),
            ("forwarddelete", 0x2E, true),
            ("backspace", 0x08, false),
            ("bksp", 0x08, false),
            ("command", 0x5B, true),
            ("opt", 0xA4, false),
            ("rightalt", 0xA5, true),
            ("pgdn", 0x22, true),
            ("ArrowLeft", 0x25, true),
            ("spacebar", 0x20, false),
        ] {
            assert_eq!(virtual_key(name), Ok(Vk::Code(vk)), "{name}");
            assert_eq!(is_extended(name), extended, "{name}");
        }
        assert_eq!(virtual_key("minus"), Ok(Vk::NeedsLayout('-')));
        assert_eq!(virtual_key("plus"), Ok(Vk::NeedsLayout('+')));
    }

    #[test]
    fn absolute_mapping_hits_the_pixel_and_refuses_outside() {
        assert_eq!(absolute(0.0, 0, 1920).unwrap(), 17);
        assert_eq!(absolute(1919.9, 0, 1920).unwrap(), 65519);
        assert_eq!(absolute(-1920.0, -1920, 3840).unwrap(), 9);
        assert!(absolute(1920.0, 0, 1920).is_err());
        assert!(absolute(-1.0, 0, 1920).is_err());
        assert!(absolute(0.0, 0, 70000).is_err());
    }

    #[test]
    fn records_for_a_click_a_combo_text_and_scroll() {
        let screen = [0, 0, 1920, 1080];
        let ev = |e| vec![e];
        let r = records(&ev(PlannedEvent::MouseMove { x: 960.0, y: 540.0 }), screen).unwrap();
        assert_eq!(r, vec![Record::Mouse { dx: 32785, dy: 32798, data: 0, flags: 0xC001 }]);
        let r = records(&[PlannedEvent::KeyDown { key: "control".into() }, PlannedEvent::KeyUp { key: "right".into() }], screen)
            .unwrap();
        assert_eq!(r, vec![Record::Key { vk: 0xA2, scan: 0, flags: 0 }, Record::Key { vk: 0x27, scan: 0, flags: 3 }]);
        let r = records(&ev(PlannedEvent::Unicode { text: "é😀".into() }), screen).unwrap();
        assert_eq!(r.len(), 6, "one BMP unit plus a surrogate pair, down and up each");
        let typed = |t: &str| records(&ev(PlannedEvent::Unicode { text: t.into() }), screen).unwrap();
        let (down, up) = (Record::Key { vk: 0x0D, scan: 0, flags: 0 }, Record::Key { vk: 0x0D, scan: 0, flags: KEYEVENTF_KEYUP });
        for line_break in ["\n", "\r", "\r\n"] {
            assert_eq!(typed(line_break), [down.clone(), up.clone()], "a line break presses Return once");
        }
        assert_eq!(typed("a\nb").len(), 6);
        let r = records(&ev(PlannedEvent::Scroll { dx: 1, dy: -2 }), screen).unwrap();
        assert_eq!(
            r,
            vec![
                Record::Mouse { dx: 0, dy: 0, data: -240, flags: MOUSEEVENTF_WHEEL },
                Record::Mouse { dx: 0, dy: 0, data: -120, flags: MOUSEEVENTF_HWHEEL },
            ]
        );
        assert!(records(&ev(PlannedEvent::Scroll { dx: 0, dy: 300 }), screen).is_err());
        for (dx, dy) in [(i64::MAX, 0), (0, i64::MIN), (i64::MIN, i64::MIN), (i64::MAX / 100, 1)] {
            assert!(records(&ev(PlannedEvent::Scroll { dx, dy }), screen).is_err(), "{dx} {dy}");
        }
        assert_eq!(records(&ev(PlannedEvent::Scroll { dx: 0, dy: 273 }), screen).unwrap().len(), 1);
        assert!(records(&ev(PlannedEvent::KeyDown { key: ";".into() }), screen).is_err());
    }
}
