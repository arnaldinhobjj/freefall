//! Accessibility element tables from the client (`ax.elements`). Port of
//! `elements.py` (the table and its validation; the async store stays in
//! Python until the server moves).
//!
//! Elements whose centre is outside the frame are dropped, so nothing the
//! screenshot does not show reaches a model through the table.

use serde_json::{Map, Value};

use crate::commands::{Space, element_name, element_role, quote};
use crate::py::{is_printable, is_printable_char, py_round, split_ws, take};

pub const MAX_ELEMENTS: usize = 150;
pub const MAX_WIRE_ELEMENTS: usize = 300;
pub const MAX_TEXT: usize = 200;
pub const PROMPT_VALUE_CHARS: usize = 60;
/// Pixels: a thinner element is collapsed or hidden.
pub const MIN_SIDE: i64 = 2;
pub const TEXT_KEYS: &[&str] = &["title", "label", "placeholder", "id", "value"];
pub const ACTIONABLE: &[&str] = &[
    "AXButton",
    "AXCheckBox",
    "AXRadioButton",
    "AXMenuItem",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXDisclosureTriangle",
    "AXTab",
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXCell",
    "AXRow",
    "AXSlider",
    "AXIncrementor",
    "AXColorWell",
    // The Windows and Linux clients send plain role names (clients/core/src/privacy.rs).
    "button",
    "field",
    "link",
    "tab",
    "menuitem",
    "cell",
    "row",
    "checkbox",
    "radio",
    "combobox",
    "slider",
];

/// One line of printable text, capped; `None` when empty or not a string.
fn clean_text(v: Option<&Value>) -> Option<String> {
    let s = v?.as_str()?;
    let spaced: String = s.chars().map(|c| if is_printable_char(c) { c } else { ' ' }).collect();
    let joined = split_ws(&spaced).join(" ");
    let out = take(&joined, MAX_TEXT).to_string();
    if out.is_empty() { None } else { Some(out) }
}

fn int(v: Option<&Value>) -> Option<i64> {
    let n = v?.as_i64()?;
    if (-(1i64 << 31)..(1i64 << 31)).contains(&n) { Some(n) } else { None }
}

#[derive(Clone, Debug, PartialEq)]
pub struct ElementTable {
    /// The client's id for this table; element commands carry it back.
    pub table: String,
    pub frame_seq: i64,
    /// The frame size the rects are in.
    pub width: i64,
    pub height: i64,
    /// In the client's order (actionable and enabled first).
    pub elements: Vec<(i64, Map<String, Value>)>,
    pub truncated: bool,
}

impl ElementTable {
    pub fn get(&self, n: i64) -> Option<&Map<String, Value>> {
        self.elements.iter().find(|(k, _)| *k == n).map(|(_, e)| e)
    }

    pub fn len(&self) -> usize {
        self.elements.len()
    }

    pub fn is_empty(&self) -> bool {
        self.elements.is_empty()
    }

    pub fn fits(&self, width: i64, height: i64) -> bool {
        (self.width, self.height) == (width, height)
    }

    /// Compact prompt lines: `#2 button "Search" @734,144`, with the centre
    /// in the space the model writes.
    pub fn lines(&self, space: Space, limit: usize) -> Vec<String> {
        let mut out = Vec::new();
        for (n, el) in self.elements.iter().take(limit) {
            let g = |k: &str| el.get(k).and_then(Value::as_i64).unwrap_or(0);
            let (mut cx, mut cy) = (g("x") + g("w").div_euclid(2), g("y") + g("h").div_euclid(2));
            if space == Space::Norm1000 {
                cx = py_round(cx as f64 * 1000.0 / self.width.max(1) as f64);
                cy = py_round(cy as f64 * 1000.0 / self.height.max(1) as f64);
            }
            let name = element_name(el);
            let mut line = format!("#{n} {}", element_role(el));
            if !name.is_empty() {
                line += &format!(" {}", quote(take(&name, PROMPT_VALUE_CHARS)));
            }
            if let Some(v) = el.get("value").and_then(Value::as_str).filter(|v| !v.is_empty() && *v != name) {
                line += &format!(" = {}", quote(take(v, PROMPT_VALUE_CHARS)));
            }
            if el.get("enabled") == Some(&Value::Bool(false)) {
                line += " (disabled)";
            }
            out.push(format!("{line} @{cx},{cy}"));
        }
        out
    }

    /// Names and values for a decision question ("App state ...").
    pub fn state_text(&self, limit: usize) -> String {
        let mut parts = Vec::new();
        for (_, el) in self.elements.iter().take(limit) {
            let name = element_name(el);
            let value = el.get("value").and_then(Value::as_str).filter(|v| !v.is_empty());
            if name.is_empty() && value.is_none() {
                continue;
            }
            let mut s =
                if name.is_empty() { element_role(el) } else { format!("{} {}", element_role(el), quote(take(&name, 40))) };
            if let Some(v) = value.filter(|v| *v != name) {
                s += &format!(" = {}", quote(take(v, PROMPT_VALUE_CHARS)));
            }
            parts.push(s);
        }
        parts.join("; ")
    }
}

/// Validate an `ax.elements` payload. Keeps elements whose centre lies
/// inside the frame and caps the table at [`MAX_ELEMENTS`].
pub fn parse_table(data: &Value) -> Result<ElementTable, String> {
    let get = |k: &str| data.get(k);
    let table = get("table").and_then(Value::as_str);
    let Some(table) = table.filter(|t| !t.is_empty() && t.chars().count() <= 64 && is_printable(t)) else {
        return Err("invalid element table id".into());
    };
    let Some(seq) = int(get("frame_seq")).filter(|s| *s >= 0) else {
        return Err("invalid element table frame_seq".into());
    };
    let frame = get("frame").and_then(Value::as_array);
    let size: Option<Vec<i64>> =
        frame.filter(|f| f.len() == 2).and_then(|f| f.iter().map(|v| int(Some(v)).filter(|n| *n > 0)).collect());
    let Some(size) = size else { return Err("invalid element table frame size".into()) };
    let Some(els) = get("elements").and_then(Value::as_array).filter(|e| e.len() <= MAX_WIRE_ELEMENTS) else {
        return Err("invalid or oversized element list".into());
    };
    let (w, h) = (size[0], size[1]);
    let mut out: Vec<(i64, Map<String, Value>)> = Vec::new();
    for e in els {
        let Some(e) = e.as_object() else { return Err("invalid element".into()) };
        let n = int(e.get("n"));
        let role = clean_text(e.get("role"));
        let boxed: Option<Vec<i64>> = ["x", "y", "w", "h"].iter().map(|k| int(e.get(*k))).collect();
        let (Some(n), Some(role), Some(b)) = (n, role, boxed) else { return Err("invalid element".into()) };
        if n < 1 || out.iter().any(|(k, _)| *k == n) {
            return Err("invalid element".into());
        }
        let (x, y, ew, eh) = (b[0], b[1], b[2], b[3]);
        let (cx, cy) = (x + ew.div_euclid(2), y + eh.div_euclid(2));
        if ew <= 0 || eh <= 0 || !(0 <= cx && cx < w && 0 <= cy && cy < h) {
            continue; // not on the frame: the model cannot see it
        }
        let mut el = Map::new();
        el.insert("role".into(), Value::String(take(&role, 64).to_string()));
        for (k, v) in [("x", x), ("y", y), ("w", ew), ("h", eh)] {
            el.insert(k.into(), v.into());
        }
        for k in TEXT_KEYS {
            if let Some(v) = clean_text(e.get(*k)) {
                el.insert((*k).into(), Value::String(v));
            }
        }
        if ew < MIN_SIDE || eh < MIN_SIDE || (!ACTIONABLE.contains(&role.as_str()) && el.len() == 5) {
            continue; // a sliver, or a layout node with no text: nothing to act on
        }
        if e.get("enabled") == Some(&Value::Bool(false)) {
            el.insert("enabled".into(), Value::Bool(false));
        }
        out.push((n, el));
        if out.len() >= MAX_ELEMENTS {
            break;
        }
    }
    let capped = out.len() >= MAX_ELEMENTS && els.len() > out.len();
    let truncated = get("truncated") == Some(&Value::Bool(true)) || capped;
    Ok(ElementTable { table: table.into(), frame_seq: seq, width: w, height: h, elements: out, truncated })
}
