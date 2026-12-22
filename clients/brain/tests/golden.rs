//! Parity with the Python brain: replays `fixtures/golden.json` (recorded by
//! `scripts/gen_golden.py` from the Python code) through the Rust port.
//! Each section collects every mismatch and reports the first few.

use std::collections::BTreeSet;
use std::sync::LazyLock;

use freefall_brain_core::commands::{self, LineParser, Parsed, Space};
use freefall_brain_core::decide::{self, LocalDecider};
use freefall_brain_core::elements::{ElementTable, MAX_ELEMENTS, parse_table};
use freefall_brain_core::keys::parse_combo_for;
use freefall_brain_core::mapping::{DisplayGeometry, Frame, Mapping};
use freefall_brain_core::safety::{self, SafetyGate};
use freefall_brain_core::{Platform, clock, instant, redact};
use serde_json::{Value, json};

static GOLDEN: LazyLock<Value> = LazyLock::new(|| {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/fixtures/golden.json");
    serde_json::from_str(&std::fs::read_to_string(path).expect("golden.json; run scripts/gen_golden.py")).unwrap()
});

fn cases(name: &str) -> &'static Vec<Value> {
    GOLDEN[name].as_array().unwrap_or_else(|| panic!("no {name} cases"))
}

fn table() -> ElementTable {
    parse_table(&GOLDEN["element_table"]).unwrap()
}

fn platform(v: &Value) -> Platform {
    match v.as_str() {
        Some("windows") => Platform::Windows,
        _ => Platform::MacOs,
    }
}

/// Numbers compare by value (Python writes 1.0 where Rust has 1).
fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => (x.as_f64().unwrap() - y.as_f64().unwrap()).abs() < 1e-9,
        (Value::Array(x), Value::Array(y)) => x.len() == y.len() && x.iter().zip(y).all(|(a, b)| same(a, b)),
        (Value::Object(x), Value::Object(y)) => x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| same(v, w))),
        _ => a == b,
    }
}

fn report(section: &str, total: usize, bad: Vec<String>) {
    assert!(total > 0, "{section}: no cases");
    if !bad.is_empty() {
        let shown: Vec<_> = bad.iter().take(8).cloned().collect();
        panic!("{section}: {} of {total} cases differ from Python:\n{}", bad.len(), shown.join("\n"));
    }
}

fn parsed_json(p: Option<Parsed>) -> Value {
    match p {
        None => Value::Null,
        Some(Parsed::Rejected(r)) => json!({"rejected": r.reason, "raw": r.raw, "index": r.index}),
        Some(Parsed::Command(c)) => json!({"verb": c.verb, "args": c.args, "raw": c.raw, "index": c.index, "source": c.source}),
    }
}

#[test]
fn parse_line_matches_python() {
    let t = table();
    let mut bad = Vec::new();
    for c in cases("parse") {
        let els = if c["elements"].as_bool().unwrap() { Some(&t) } else { None };
        let got = parsed_json(commands::parse_line_for(
            c["line"].as_str().unwrap(),
            c["width"].as_i64(),
            c["height"].as_i64(),
            3,
            els,
            platform(&c["platform"]),
        ));
        if !same(&got, &c["out"]) {
            bad.push(format!("{:?}\n  python: {}\n  rust:   {}", c["line"], c["out"], got));
        }
    }
    report("parse_line", cases("parse").len(), bad);
}

/// Python's `\s` includes U+001C-001F, and its `\b` ends a word at a combining
/// mark but not at a superscript or fraction. Rust's differ on both.
/// `(line, verb or rejection)` as Python answers; `""` means prose.
#[test]
fn word_edges_and_separators_match_python() {
    let t = table();
    let els = "press needs #N (an element id from the table)";
    let options = "press #N takes no options; use coordinates for right or multiple clicks";
    for (line, want) in [
        ("click 1\u{1c}2", "click"),
        ("circle 10\u{1f}10\u{1d}5", "circle"),
        ("point 10\u{1e}20 \"x\"", "point_at"),
        ("1.\u{1c}click 1 2", "click"),
        ("click(1, 2)\u{1c};", "click"),
        ("type\u{b2}\"hello\"", ""),
        ("scroll\u{bd} 10 10", ""),
        ("ink circle\u{bd}10 10 5", "ink needs circle, arrow, highlight or clear"),
        ("wait\u{301} 10", "wait needs MS"),
        ("press #1\u{b2}", els),
        ("press #1\u{fe0f}\u{20e3}", options),
        ("press #1\u{e9}", els),
    ] {
        let got = match commands::parse_line_for(line, Some(800), Some(600), 0, Some(&t), Platform::MacOs) {
            None => String::new(),
            Some(Parsed::Command(c)) => c.verb,
            Some(Parsed::Rejected(r)) => r.reason,
        };
        assert_eq!(got, want, "{line:?}");
    }
}

#[test]
fn line_parser_streams_match_python() {
    let t = table();
    let mut bad = Vec::new();
    for c in cases("streams") {
        let space = Space::parse(c["space"].as_str().unwrap()).unwrap();
        let mut p = LineParser::with_space(Some(1280), Some(800), space, Some(&t)).unwrap();
        let text = c["text"].as_str().unwrap();
        let mut got: Vec<Value> = p.feed(text).into_iter().map(|x| parsed_json(Some(x))).collect();
        got.extend(p.flush().into_iter().map(|x| parsed_json(Some(x))));
        let got = Value::Array(got);
        if !same(&got, &c["out"]) || json!(p.prose) != c["prose"] {
            bad.push(format!("{text:?} ({space:?})\n  python: {} {}\n  rust:   {} {:?}", c["out"], c["prose"], got, p.prose));
        }
    }
    report("LineParser", cases("streams").len(), bad);
}

#[test]
fn safety_gate_matches_python() {
    let t = table();
    let mut bad = Vec::new();
    for c in cases("safety") {
        let line = c["line"].as_str().unwrap();
        let Some(Parsed::Command(cmd)) =
            commands::parse_line_for(line, Some(1280), Some(800), 0, Some(&t), platform(&c["platform"]))
        else {
            bad.push(format!("{line:?}: Rust did not parse a command"));
            continue;
        };
        let front = c["frontmost"].as_str().map(String::from);
        let gate = SafetyGate {
            frontmost: Some(Box::new(move || front.clone())),
            platform: platform(&c["platform"]),
            ..Default::default()
        };
        let ctx = c["context"].as_str().unwrap();
        let rule = gate.rule_check(&cmd).map(|v| json!([v.action.as_str(), v.reason])).unwrap_or(Value::Null);
        let q = format!("Proposed action: {}\n{ctx}", cmd.raw);
        let q = q.trim();
        let v = gate.assess(&cmd, None, ctx);
        let assess = json!([v.action.as_str(), v.reason, v.risk, v.backend]);
        let got = json!({"rule": rule, "needs": gate.needs_risk_check(&cmd), "flagged": gate.flagged(&cmd, q), "assess": assess});
        let want = json!({"rule": c["rule"], "needs": c["needs"], "flagged": c["flagged"], "assess": c["assess"]});
        if !same(&got, &want) {
            bad.push(format!(
                "{line:?} front={:?} ctx={ctx:?} {:?}\n  python: {want}\n  rust:   {got}",
                c["frontmost"], c["platform"]
            ));
        }
    }
    report("SafetyGate", cases("safety").len(), bad);
}

#[test]
fn redact_matches_python() {
    let mut bad = Vec::new();
    for c in cases("redact") {
        let env: Vec<(String, String)> =
            c["env"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.as_str().unwrap().to_string())).collect();
        let extra: Vec<&str> = c["extra"].as_array().unwrap().iter().map(|v| v.as_str().unwrap()).collect();
        let text = c["text"].as_str().unwrap();
        let got = redact::redact_with(text, &redact::configured_secrets_in(&env), &extra);
        if got != c["out"].as_str().unwrap() {
            bad.push(format!("{text:?} env={}\n  python: {:?}\n  rust:   {got:?}", c["env"], c["out"]));
        }
    }
    report("redact", cases("redact").len(), bad);
}

#[test]
fn instant_matches_python() {
    let tbl = table();
    let mut bad = Vec::new();
    for c in cases("instant") {
        let text = c["text"].as_str().unwrap();
        let last = c["last"].as_array().map(|a| (a[0].as_f64().unwrap(), a[1].as_i64().unwrap(), a[2].as_i64().unwrap()));
        let it = instant::match_text(text, last, c["now"].as_f64(), Platform::Linux);
        let intent = it.as_ref().map(|i| {
            json!({"kind": i.kind, "text": i.text, "keys": i.keys, "dx": i.dx, "dy": i.dy, "button": i.button,
                   "count": i.count, "scale": i.scale, "role": i.role, "element": i.element})
        });
        let resolved = it.as_ref().map(|i| json!(instant::resolve(i, Some(&tbl)).map(|r| r.element)));
        let mut plans = Vec::new();
        if let Some(i) = &it {
            for p in c["plans"].as_array().unwrap() {
                let ptr = p["pointer"].as_array().map(|a| (a[0].as_i64().unwrap(), a[1].as_i64().unwrap()));
                let (w, h) = (p["w"].as_i64().unwrap(), p["h"].as_i64().unwrap());
                plans.push(match instant::plan(i, w, h, ptr) {
                    Ok(lines) => json!({"w": w, "h": h, "pointer": p["pointer"], "lines": lines}),
                    Err(e) => json!({"w": w, "h": h, "pointer": p["pointer"], "error": e.0}),
                });
            }
        }
        let got = json!({"intent": intent, "plans": plans, "resolved": resolved});
        let want = json!({"intent": c["intent"], "plans": c["plans"], "resolved": c.get("resolved")});
        if !same(&got, &want) {
            bad.push(format!("{text:?} last={} now={}\n  python: {want}\n  rust:   {got}", c["last"], c["now"]));
        }
    }
    report("instant", cases("instant").len(), bad);
}

#[test]
fn offline_decider_matches_python() {
    let mut bad = Vec::new();
    for c in cases("risk") {
        let got = decide::risk_level(c["text"].as_str().unwrap(), c["levels"].as_u64().unwrap() as u32);
        if got != c["out"].as_f64().unwrap() {
            bad.push(format!("risk {:?} levels={}: python {} rust {got}", c["text"], c["levels"], c["out"]));
        }
    }
    let opts: Vec<String> = ["Send button", "Cancel", "Save draft", "Cancel"].map(String::from).to_vec();
    for c in cases("choice") {
        let text = c["text"].as_str().unwrap();
        let a = LocalDecider.answer(&[decide::target(opts.clone()), decide::addressed_to_agent()], text);
        let probs: serde_json::Map<String, Value> =
            a[0].probabilities.clone().unwrap().into_iter().map(|(k, v)| (k, json!(v))).collect();
        let got = json!({"choice": a[0].choice, "probs": probs, "addressed": a[1].probability});
        let want = json!({"choice": c["choice"], "probs": c["probs"], "addressed": c["addressed"]});
        if !same(&got, &want) {
            bad.push(format!("choice {text:?}\n  python: {want}\n  rust:   {got}"));
        }
    }
    report("LocalDecider", cases("risk").len() + cases("choice").len(), bad);
}

#[test]
fn deny_rules_match_python() {
    let mut bad = Vec::new();
    for c in cases("deny") {
        let text = c["text"].as_str().unwrap();
        let norm = safety::normalize_for_deny(text);
        let unix = safety::DENY_TEXT.is_match(&norm).unwrap();
        let win = safety::WINDOWS_DENY_TEXT.is_match(text).unwrap();
        let removes = safety::shell_removes(text);
        let got = json!({"norm": norm, "unix": unix, "win": win, "removes": removes});
        let want = json!({"norm": c["norm"], "unix": c["unix"], "win": c["win"], "removes": c["removes"]});
        if got != want {
            bad.push(format!("{text:?}\n  python: {want}\n  rust:   {got}"));
        }
    }
    report("deny rules", cases("deny").len(), bad);
}

#[test]
fn key_combos_match_python() {
    let mut bad = Vec::new();
    for c in cases("combos") {
        let text = c["text"].as_str().unwrap();
        let got = json!(parse_combo_for(text, platform(&c["platform"])));
        if got != c["out"] {
            bad.push(format!("{text:?} {}: python {} rust {got}", c["platform"], c["out"]));
        }
    }
    report("parse_combo", cases("combos").len(), bad);
}

#[test]
fn element_tables_match_python() {
    let mut bad = Vec::new();
    for c in cases("elements") {
        let got = match parse_table(&c["in"]) {
            Err(e) => json!({"error": e}),
            Ok(t) => json!({
                "table": t.table, "seq": t.frame_seq, "size": [t.width, t.height],
                "elements": t.elements.iter().map(|(n, e)| json!([n, e])).collect::<Vec<_>>(),
                "truncated": t.truncated, "lines": t.lines(Space::Pixels, MAX_ELEMENTS),
                "lines_grid": t.lines(Space::Norm1000, MAX_ELEMENTS), "state": t.state_text(40),
            }),
        };
        let mut want = c.clone();
        want.as_object_mut().unwrap().remove("in");
        if !same(&got, &want) {
            bad.push(format!("{}\n  python: {want}\n  rust:   {got}", c["in"]));
        }
    }
    report("element tables", cases("elements").len(), bad);
}

#[test]
fn mapping_matches_python() {
    let mut bad = Vec::new();
    for c in cases("mapping") {
        let display = c["display"].as_array().map(|d| DisplayGeometry {
            display_id: d[0].as_i64().unwrap(),
            x: d[1].as_f64().unwrap(),
            y: d[2].as_f64().unwrap(),
            width_pt: d[3].as_f64().unwrap(),
            height_pt: d[4].as_f64().unwrap(),
            scale: 1.0,
            is_main: true,
        });
        let m = Mapping::for_frame(&Frame { width: 1280, height: 800, display, ..Default::default() });
        for g in c["global"].as_array().unwrap() {
            let (gx, gy) = m.to_global(g[0].as_f64().unwrap(), g[1].as_f64().unwrap());
            if !same(&json!([gx, gy]), &json!([g[2], g[3]])) {
                bad.push(format!("to_global {g}: rust {gx},{gy}"));
            }
        }
        for s in c["shot"].as_array().unwrap() {
            let got = json!(m.to_shot(s[0].as_f64().unwrap(), s[1].as_f64().unwrap()));
            if got != s[2] {
                bad.push(format!("to_shot {s}: rust {got}"));
            }
        }
        let (dx, dy) = m.scale_delta(10.0, -20.0);
        if !same(&json!([[dx, dy]]), &c["delta"]) {
            bad.push(format!("scale_delta: python {} rust {dx},{dy}", c["delta"]));
        }
    }
    report("mapping", cases("mapping").len(), bad);
}

#[test]
fn clocks_match_python() {
    let mut bad = Vec::new();
    for c in cases("clock") {
        let m = &c["marks"];
        let f = |k: &str| m.get(k).and_then(Value::as_f64);
        let t = clock::ActionTiming {
            command: "click 1 1".into(),
            frame_t: f("frame_t"),
            request_t: f("request_t"),
            headers_t: f("headers_t"),
            line_start_t: f("line_start_t"),
            line_done_t: f("line_done_t"),
            dispatched_t: f("dispatched_t"),
            app_response_t: f("app_response_t"),
            feedback_t: f("feedback_t"),
            ..Default::default()
        };
        let clocks: serde_json::Map<String, Value> = t.clocks().into_iter().map(|(k, v)| (k.to_string(), json!(v))).collect();
        let got = json!({"clocks": clocks, "format": t.format()});
        let want = json!({"clocks": c["clocks"], "format": c["format"]});
        if !same(&got, &want) {
            bad.push(format!("{m}\n  python: {want}\n  rust:   {got}"));
        }
    }
    report("clock", cases("clock").len(), bad);
}

#[test]
fn full_access_own_files_match_python() {
    let own = &GOLDEN["own"];
    let home = own["home"].as_str().unwrap();
    let created: BTreeSet<String> = own["created"].as_array().unwrap().iter().map(|v| v.as_str().unwrap().into()).collect();
    let mut bad = Vec::new();
    let paths = own["paths"].as_array().unwrap();
    for c in paths {
        let p = c["path"].as_str().unwrap();
        if safety::is_system_path_in(p, home) != c["system"].as_bool().unwrap() {
            bad.push(format!("is_system_path {p:?}: python {}", c["system"]));
        }
    }
    let lines = own["lines"].as_array().unwrap();
    for c in lines {
        let t = c["text"].as_str().unwrap();
        let got = json!({
            "words": safety::plain_words_in(t, home),
            "created": safety::created_paths_in(t, home),
            "targets": safety::own_delete_targets_in(t, &created, home),
            "own": safety::own_delete_in(t, &created, home),
            "own_empty": safety::own_delete_in(t, &BTreeSet::new(), home),
        });
        let want = json!({"words": c["words"], "created": c["created"], "targets": c["targets"], "own": c["own"],
                          "own_empty": c["own_empty"]});
        if got != want {
            bad.push(format!("{t:?}\n  python: {want}\n  rust:   {got}"));
        }
    }
    let gate = own["gate"].as_array().unwrap();
    for c in gate {
        let t = c["text"].as_str().unwrap();
        let line = format!("type {}", commands::quote(t));
        let Some(Parsed::Command(cmd)) = commands::parse_line_for(&line, None, None, 0, None, platform(&c["platform"])) else {
            bad.push(format!("{line:?}: Rust did not parse a command"));
            continue;
        };
        let g = SafetyGate {
            frontmost: Some(Box::new(|| Some("Terminal".into()))),
            platform: platform(&c["platform"]),
            full_access: c["full_access"].as_bool().unwrap(),
            created: created.clone(),
            home: Some(home.into()),
            ..Default::default()
        };
        let rule = g.rule_check(&cmd).map(|v| json!([v.action.as_str(), v.reason])).unwrap_or(Value::Null);
        if rule != c["rule"] {
            bad.push(format!(
                "gate {t:?} full={} {:?}\n  python: {}\n  rust:   {rule}",
                c["full_access"], c["platform"], c["rule"]
            ));
        }
    }
    report("own files", paths.len() + lines.len() + gate.len(), bad);
}

/// Not in the fixture: GitHub's push protection refuses a file that holds this shape.
#[test]
fn a_stripe_key_is_redacted() {
    for prefix in ["sk_", "rk_"] {
        let key = format!("{prefix}live_{}", "z".repeat(24));
        let shown = redact::redact(&format!("key {key} end"), &[]);
        assert!(!shown.contains(&key) && shown.starts_with("key ") && shown.ends_with(" end"), "{shown}");
    }
}
