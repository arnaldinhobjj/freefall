//! Server helpers: the client handshake (bearer token and nonce proof), the
//! control channel's token check, and how a command is routed to the client.
//! Port of the pure parts of `server/__init__.py`, `server/dispatch.py` and
//! `server/session.py`.
//!
//! Not ported yet: the WebSocket hub and the session itself, which drive the
//! planner loop (`brain/loop.py`); they move together in the next stage.

use hmac::{Hmac, KeyInit, Mac};
use serde_json::{Map, Value, json};
use sha2::Sha256;

use crate::commands::{COORD_VERBS, Command, ELEMENT_REF_VERBS};

pub const TOKEN_ENV: &str = "FREEFALL_BRAIN_TOKEN";
pub const NONCE_HEADER: &str = "X-Freefall-Nonce";
pub const PROOF_HEADER: &str = "X-Freefall-Proof";
pub const MAX_NONCE_LEN: usize = 256;
pub const UNAUTHORIZED_BODY: &str = "This brain only accepts the app that started it.\n";

/// Hex HMAC-SHA256 of the client's nonce, keyed by the shared token.
pub fn brain_proof(token: &str, nonce: &str) -> String {
    let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(token.as_bytes()).expect("HMAC takes any key length");
    mac.update(nonce.as_bytes());
    mac.finalize().into_bytes().iter().map(|b| format!("{b:02x}")).collect()
}

/// Equal-length, constant-time byte comparison (`hmac.compare_digest`).
pub fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

/// Read the client token once and drop it from the environment, so
/// processes the brain starts never inherit it.
pub fn take_token() -> Option<String> {
    // Not `env::var`: it reads a value that is not valid Unicode as unset,
    // and no token means every client is accepted.
    let token = std::env::var_os(TOKEN_ENV).map(|t| t.to_string_lossy().into_owned());
    // SAFETY: called once at start-up, before the brain starts any thread.
    unsafe { std::env::remove_var(TOKEN_ENV) };
    token.filter(|t| !t.is_empty())
}

/// Does an `Authorization` header carry `Bearer <token>`? Without a token
/// configured every client is accepted.
pub fn authorized(authorization: Option<&str>, token: Option<&str>) -> bool {
    let Some(token) = token.filter(|t| !t.is_empty()) else { return true };
    let auth = authorization.unwrap_or("");
    let (scheme, presented) = auth.split_once(' ').unwrap_or((auth, ""));
    scheme.eq_ignore_ascii_case("bearer") && constant_time_eq(crate::py::strip(presented).as_bytes(), token.as_bytes())
}

/// The proof header to add to a successful upgrade, if the client sent a nonce.
pub fn proof_header(token: Option<&str>, nonce: Option<&str>, status: u16) -> Option<(&'static str, String)> {
    let token = token.filter(|t| !t.is_empty())?;
    let nonce = nonce.filter(|n| !n.is_empty() && n.chars().count() <= MAX_NONCE_LEN)?;
    (status == 101).then(|| (PROOF_HEADER, brain_proof(token, nonce)))
}

/// Windows control port: the request must carry the per-run token. Removes
/// the token from the request and returns the rest.
pub fn check_control_token(mut req: Value, token: Option<&str>) -> Result<Value, String> {
    if let Some(token) = token {
        let presented = req.as_object_mut().and_then(|o| o.remove("token"));
        match presented {
            Some(Value::String(p)) if constant_time_eq(p.as_bytes(), token.as_bytes()) => {}
            _ => return Err("unauthorized".into()),
        }
    }
    Ok(req)
}

/// Where a command acts, for the client: the element's centre or the
/// command's first point, with the frame's display.
pub fn target(cmd: &Command, frame_meta: &Map<String, Value>) -> Option<Value> {
    let display = frame_meta.get("display").cloned().unwrap_or(json!(0));
    if ELEMENT_REF_VERBS.contains(&cmd.verb.as_str()) {
        let el = cmd.element()?;
        let g = |k: &str| el.get(k).and_then(Value::as_i64).unwrap_or(0);
        return Some(json!({"x": g("x") + g("w").div_euclid(2), "y": g("y") + g("h").div_euclid(2), "display": display}));
    }
    if !COORD_VERBS.contains(&cmd.verb.as_str()) {
        return None;
    }
    let a = &cmd.args;
    let x = a.get("x").or(a.get("x1")).cloned().unwrap_or(Value::Null);
    let y = a.get("y").or(a.get("y1")).cloned().unwrap_or(Value::Null);
    Some(json!({"x": x, "y": y, "display": display}))
}

pub const SCRIPTED_VENDORS: &[&str] = &["fake"];
pub const DRY_RUN_ONLY: &str =
    "The Demo model is scripted and runs in dry-run only. Switch to Dry-run, or pick a real model for Background or Drive.";

/// True for providers that replay a fixed script instead of looking at the screen.
pub fn scripted(spec: Option<&str>) -> bool {
    let vendor = spec.unwrap_or("").split(':').next().unwrap_or("");
    SCRIPTED_VENDORS.contains(&crate::py::strip(vendor).to_lowercase().as_str())
}

/// A client-sent `{x, y}` in global points, or `None`.
pub fn point(value: &Value) -> Option<(f64, f64)> {
    let o = value.as_object()?;
    let num = |v: Option<&Value>| match v {
        Some(Value::Number(n)) => n.as_f64().filter(|f| f.is_finite()),
        _ => None,
    };
    Some((num(o.get("x"))?, num(o.get("y"))?))
}

/// Is the peer on this machine? `None` (a unix socket or pipe) counts as local.
pub fn loopback_peer(host: Option<&str>) -> bool {
    match host {
        None | Some("") => true,
        Some(h) => crate::providers::is_loopback(h),
    }
}
