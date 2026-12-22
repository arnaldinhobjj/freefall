//! Frame pixels to global points, and a parsed line to the OS-neutral events
//! an input backend posts. Dry-run reports these as `observed.planned`.

use std::fmt;

use crate::lines::{Button, Line, canonical_key};

/// How the pixels of one frame map to global points.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Mapping {
    /// Area the frame shows, `[x, y, w, h]` in global points.
    pub region: [f64; 4],
    /// `[width, height]` of the frame in pixels.
    pub frame: [u32; 2],
}

impl Mapping {
    pub fn to_global(&self, px: i64, py: i64) -> Result<(f64, f64), String> {
        let [w, h] = self.frame;
        if px < 0 || py < 0 || px >= w as i64 || py >= h as i64 {
            return Err("bad_command: point outside the frame".into());
        }
        let sx = self.region[2] / w as f64;
        let sy = self.region[3] / h as f64;
        Ok((self.region[0] + (px as f64 + 0.5) * sx, self.region[1] + (py as f64 + 0.5) * sy))
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum PlannedEvent {
    MouseMove {
        x: f64,
        y: f64,
    },
    MouseDown {
        button: Button,
    },
    MouseUp {
        button: Button,
    },
    /// Wheel lines as in the Python and Swift planners: negative `dy` scrolls
    /// down, negative `dx` scrolls right.
    Scroll {
        dx: i64,
        dy: i64,
    },
    KeyDown {
        key: String,
    },
    KeyUp {
        key: String,
    },
    /// Text typed as Unicode (no clipboard, no layout dependence).
    Unicode {
        text: String,
    },
    Sleep {
        ms: u64,
    },
}

impl fmt::Display for PlannedEvent {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let b = |b: &Button| match b {
            Button::Left => "left",
            Button::Right => "right",
            Button::Middle => "middle",
        };
        match self {
            PlannedEvent::MouseMove { x, y } => write!(f, "mouse_move {x:.1} {y:.1}"),
            PlannedEvent::MouseDown { button } => write!(f, "mouse_down {}", b(button)),
            PlannedEvent::MouseUp { button } => write!(f, "mouse_up {}", b(button)),
            PlannedEvent::Scroll { dx, dy } => write!(f, "scroll {dx} {dy}"),
            PlannedEvent::KeyDown { key } => write!(f, "key_down {key}"),
            PlannedEvent::KeyUp { key } => write!(f, "key_up {key}"),
            PlannedEvent::Unicode { text } => write!(f, "unicode {} chars", text.chars().count()),
            PlannedEvent::Sleep { ms } => write!(f, "sleep {ms}"),
        }
    }
}

/// Screenshot pixels per wheel line (`SCROLL_PX_PER_LINE` in `act/events.py`).
const SCROLL_PX_PER_LINE: f64 = 40.0;
/// How a drag moves: apps drop a drag that jumps to its end at once.
const DRAG_STEPS: u32 = 8;
const DRAG_HOLD_MS: u64 = 50;
const DRAG_STEP_MS: u64 = 12;

/// The model's scroll distance (pixels, positive = down or right) in wheel
/// lines: at least one line for any distance, halves to even like Python.
fn wheel_lines(px: i64) -> i64 {
    match -(px as f64 / SCROLL_PX_PER_LINE).round_ties_even() as i64 {
        0 => -px.signum(),
        lines => lines,
    }
}

/// `MODIFIERS` in `act/keys.py`, under any of their names.
fn is_modifier(key: &str) -> bool {
    let key = canonical_key(key);
    matches!(key.strip_prefix("right").unwrap_or(key), "shift" | "control" | "option" | "cmd" | "fn")
}

/// Events for a pixel line. Element lines go through accessibility instead.
pub fn plan(line: &Line, map: &Mapping) -> Result<Vec<PlannedEvent>, String> {
    use PlannedEvent::*;
    let at = |x, y| map.to_global(x, y).map(|(x, y)| MouseMove { x, y });
    let click = |button: Button, n: u32| (0..n).flat_map(move |_| [MouseDown { button }, MouseUp { button }]);
    Ok(match line {
        Line::Move { x, y } => vec![at(*x, *y)?],
        Line::Click { x, y, button, count } => std::iter::once(at(*x, *y)?).chain(click(*button, *count)).collect(),
        Line::Double { x, y } => std::iter::once(at(*x, *y)?).chain(click(Button::Left, 2)).collect(),
        Line::Drag { x1, y1, x2, y2 } => {
            let (ax, ay) = map.to_global(*x1, *y1)?;
            let (bx, by) = map.to_global(*x2, *y2)?;
            let mut evs = vec![MouseMove { x: ax, y: ay }, MouseDown { button: Button::Left }, Sleep { ms: DRAG_HOLD_MS }];
            for i in 1..=DRAG_STEPS {
                let t = i as f64 / DRAG_STEPS as f64;
                evs.push(MouseMove { x: ax + (bx - ax) * t, y: ay + (by - ay) * t });
                evs.push(Sleep { ms: DRAG_STEP_MS });
            }
            evs.push(MouseUp { button: Button::Left });
            evs
        }
        Line::Scroll { x, y, dx, dy } => vec![at(*x, *y)?, Scroll { dx: wheel_lines(*dx), dy: wheel_lines(*dy) }],
        Line::Type { text } => vec![Unicode { text: text.clone() }],
        Line::Press { keys } => {
            // Modifiers go down first, whatever the order in the line; then each key is tapped.
            let (mods, mains): (Vec<&String>, Vec<&String>) = keys.iter().partition(|k| is_modifier(k));
            let down = |k: &String| KeyDown { key: k.clone() };
            let up = |k: &String| KeyUp { key: k.clone() };
            let mut evs: Vec<PlannedEvent> = mods.iter().map(|k| down(k)).collect();
            evs.extend(mains.iter().flat_map(|k| [down(k), up(k)]));
            evs.extend(mods.iter().rev().map(|k| up(k)));
            evs
        }
        Line::Hold { key } => vec![KeyDown { key: key.clone() }],
        Line::Release { key } => vec![KeyUp { key: key.clone() }],
        Line::Wait { ms } => vec![Sleep { ms: *ms }],
        Line::PressElement { .. } | Line::TypeElement { .. } | Line::FocusElement { .. } | Line::NoInput { .. } => {
            vec![]
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lines::parse;

    const MAP: Mapping = Mapping { region: [100.0, 50.0, 640.0, 400.0], frame: [1280, 800] };

    #[test]
    fn maps_frame_pixels_into_the_region() {
        assert_eq!(MAP.to_global(0, 0).unwrap(), (100.25, 50.25));
        assert_eq!(MAP.to_global(1279, 799).unwrap(), (739.75, 449.75));
        assert!(MAP.to_global(1280, 0).is_err());
        assert!(MAP.to_global(-1, 0).is_err());
    }

    #[test]
    fn plans_clicks_combos_and_text() {
        let click = plan(&parse("click 640 360").unwrap(), &MAP).unwrap();
        assert_eq!(
            click.iter().map(ToString::to_string).collect::<Vec<_>>(),
            ["mouse_move 420.2 230.2", "mouse_down left", "mouse_up left"]
        );
        let combo = plan(&parse("press cmd+shift+t").unwrap(), &MAP).unwrap();
        assert_eq!(
            combo.iter().map(ToString::to_string).collect::<Vec<_>>(),
            ["key_down cmd", "key_down shift", "key_down t", "key_up t", "key_up shift", "key_up cmd"]
        );
        // The plan never carries typed text into logs, only its length.
        let typed = plan(&parse(r#"type "secret words""#).unwrap(), &MAP).unwrap();
        assert_eq!(typed[0].to_string(), "unicode 12 chars");
        assert!(plan(&parse("click 5000 5").unwrap(), &MAP).is_err());
    }

    fn shown(line: &str) -> Vec<String> {
        plan(&parse(line).unwrap(), &MAP).unwrap().iter().map(ToString::to_string).collect()
    }

    /// Expected values: `lines_x, lines_y` of `plan_events` in src/freefall/act/events.py.
    #[test]
    fn scroll_pixels_become_wheel_lines_with_the_python_sign() {
        for (px, lines) in [
            (400, -10),
            (-400, 10),
            (1, -1),
            (-1, 1),
            (0, 0),
            (20, -1),
            (60, -2),
            (100, -2),
            (140, -4),
            (-60, 2),
            (-100, 2),
            (119, -3),
        ] {
            assert_eq!(shown(&format!("scroll 640 360 0 {px}"))[1], format!("scroll 0 {lines}"), "{px}");
            assert_eq!(shown(&format!("scroll 640 360 {px} 0"))[1], format!("scroll {lines} 0"), "{px}");
        }
    }

    #[test]
    fn a_combo_holds_its_modifiers_around_each_key_in_any_order() {
        assert_eq!(shown("press t+cmd"), ["key_down cmd", "key_down t", "key_up t", "key_up cmd"]);
        assert_eq!(
            shown("press shift+a+rightcmd+b"),
            [
                "key_down shift",
                "key_down rightcmd",
                "key_down a",
                "key_up a",
                "key_down b",
                "key_up b",
                "key_up rightcmd",
                "key_up shift"
            ]
        );
    }

    #[test]
    fn a_modifier_under_another_name_is_still_held() {
        assert_eq!(shown("press t+command"), ["key_down command", "key_down t", "key_up t", "key_up command"]);
    }

    #[test]
    fn a_drag_moves_in_steps_with_the_button_down() {
        let d = shown("drag 0 0 160 80");
        assert_eq!(d[..3], ["mouse_move 100.2 50.2", "mouse_down left", "sleep 50"]);
        assert_eq!(d[3..5], ["mouse_move 110.2 55.2", "sleep 12"]);
        assert_eq!(d[d.len() - 3..], ["mouse_move 180.2 90.2", "sleep 12", "mouse_up left"]);
        assert_eq!(d.iter().filter(|e| e.starts_with("mouse_move")).count(), 9);
    }
}
