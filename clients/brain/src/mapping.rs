//! Screenshot pixels <-> global display points, and the frame value types.
//! Port of `act/mapping.py` and the geometry part of `types.py`.
//!
//! The model sees a downscaled screenshot of one display. Input events want
//! global points: origin at the main display's top-left, Y down, secondary
//! displays offset by their origin (which can be negative). Retina is handled
//! by mapping to points, never backing pixels.

use serde_json::{Map, Value};

use crate::py::py_round1;

/// Where a captured display sits in global screen space.
#[derive(Clone, Debug, PartialEq)]
pub struct DisplayGeometry {
    pub display_id: i64,
    pub x: f64,
    pub y: f64,
    pub width_pt: f64,
    pub height_pt: f64,
    /// Backing pixels per point (Retina = 2).
    pub scale: f64,
    pub is_main: bool,
}

/// One captured, downscaled, JPEG-encoded screen frame.
#[derive(Clone, Debug, PartialEq, Default)]
pub struct Frame {
    pub jpeg: Vec<u8>,
    /// Screenshot pixel space the model sees.
    pub width: i64,
    pub height: i64,
    /// Session clock seconds at capture.
    pub t: f64,
    pub seq: i64,
    pub display: Option<DisplayGeometry>,
    pub changed: bool,
    pub diff: f64,
    pub label: String,
    pub meta: Map<String, Value>,
}

impl Frame {
    pub fn mime(&self) -> &'static str {
        "image/jpeg"
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Mapping {
    pub shot_w: i64,
    pub shot_h: i64,
    pub origin_x: f64,
    pub origin_y: f64,
    pub width_pt: f64,
    pub height_pt: f64,
    pub display_id: i64,
}

impl Mapping {
    pub fn for_frame(frame: &Frame) -> Self {
        match &frame.display {
            Some(d) => Mapping {
                shot_w: frame.width,
                shot_h: frame.height,
                origin_x: d.x,
                origin_y: d.y,
                width_pt: d.width_pt,
                height_pt: d.height_pt,
                display_id: d.display_id,
            },
            None => Mapping {
                shot_w: frame.width,
                shot_h: frame.height,
                origin_x: 0.0,
                origin_y: 0.0,
                width_pt: frame.width as f64,
                height_pt: frame.height as f64,
                display_id: 0,
            },
        }
    }

    /// Screenshot pixel -> global point (pixel centre), rounded to 0.1.
    pub fn to_global(&self, x: f64, y: f64) -> (f64, f64) {
        let x = x.max(0.0).min((self.shot_w - 1) as f64);
        let y = y.max(0.0).min((self.shot_h - 1) as f64);
        let gx = self.origin_x + (x + 0.5) * self.width_pt / self.shot_w as f64;
        let gy = self.origin_y + (y + 0.5) * self.height_pt / self.shot_h as f64;
        (py_round1(gx), py_round1(gy))
    }

    /// Global point -> screenshot pixel, or `None` if not on this display.
    pub fn to_shot(&self, gx: f64, gy: f64) -> Option<(i64, i64)> {
        let (lx, ly) = (gx - self.origin_x, gy - self.origin_y);
        if !(0.0 <= lx && lx < self.width_pt && 0.0 <= ly && ly < self.height_pt) {
            return None;
        }
        Some(((lx * self.shot_w as f64 / self.width_pt) as i64, (ly * self.shot_h as f64 / self.height_pt) as i64))
    }

    pub fn scale_delta(&self, dx: f64, dy: f64) -> (f64, f64) {
        (dx * self.width_pt / self.shot_w as f64, dy * self.height_pt / self.shot_h as f64)
    }
}
