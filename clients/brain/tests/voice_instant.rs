//! Regressions in voice, instant commands and the clock, each checked
//! against what the Python code does with the same input.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::thread;
use std::time::{Duration, Instant};

use freefall_brain_core::Platform;
use freefall_brain_core::clock::SessionClock;
use freefall_brain_core::elements::parse_table;
use freefall_brain_core::instant::{match_text, plan, resolve};
use freefall_brain_core::providers::{Http, ProviderConfig, ProviderError};
use freefall_brain_core::voice::{is_yes, make_stt};
use serde_json::json;

/// One reply from a local STT server.
fn transcribe(vendor: &str, status: u16, body: String) -> Result<String, ProviderError> {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut len = 0usize;
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                len = v.trim().parse().unwrap();
            }
            if line.trim().is_empty() {
                break;
            }
        }
        reader.read_exact(&mut vec![0; len]).unwrap();
        let n = body.len();
        write!(stream, "HTTP/1.1 {status} X\r\ncontent-length: {n}\r\nconnection: close\r\n\r\n{body}").unwrap();
    });
    let config = ProviderConfig {
        env: vec![("OPENAI_API_KEY".into(), "k".into()), ("GEMINI_API_KEY".into(), "k".into())],
        base_urls: vec![(vendor.into(), format!("http://127.0.0.1:{port}/v1"))],
        ..Default::default()
    };
    let out = make_stt(&format!("{vendor}:m"), &config, Http::default()).unwrap().transcribe(&[0, 0, 1, 0], 16000);
    server.join().unwrap();
    out
}

#[test]
fn an_invisible_mark_does_not_hide_a_no() {
    for text in ["yes, no\u{fe0f}", "yes no\u{200d}", "ok, \u{200d}don't", "sure, stop\u{20e3}", "sim não\u{fe0f}"] {
        assert!(!is_yes(text), "{text:?}");
    }
    assert!(is_yes("Yes, go ahead"));
    assert!(is_yes("Sí 👍️"));
}

#[test]
fn a_key_cut_at_the_error_limit_is_scrubbed() {
    let key = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789";
    for pad in 150..200 {
        let e = transcribe("openai", 401, format!("{} {key}", "x".repeat(pad))).unwrap_err().to_string();
        assert!(!e.contains("sk-proj-a"), "pad {pad}: {e}");
    }
}

#[test]
fn a_reply_that_is_not_a_transcript_is_an_error_not_silence() {
    for body in ["\"open mail\"", "[]", "null", "{\"text\": [\"open mail\"]}"] {
        assert!(transcribe("openai", 200, body.into()).is_err(), "{body}");
    }
    assert!(transcribe("gemini", 200, "[]".into()).is_err());
    for body in ["{}", "{\"text\": null}", "{\"text\": \"\"}"] {
        assert_eq!(transcribe("openai", 200, body.into()).unwrap(), "", "{body}");
    }
    assert_eq!(transcribe("gemini", 200, "{}".into()).unwrap(), "");
}

#[test]
fn press_delete_follows_the_given_platform() {
    let lines = |p| plan(&match_text("press delete", None, None, p).unwrap(), 100, 100, None).unwrap();
    assert_eq!(lines(Platform::Windows), ["press forwarddelete"]);
    assert_eq!(lines(Platform::MacOs), ["press delete"]);
}

#[test]
fn names_match_by_casefold() {
    let table = parse_table(&json!({"table": "t", "frame_seq": 1, "frame": [100, 100], "elements": [
        {"n": 1, "role": "AXButton", "title": "Größe", "x": 5, "y": 5, "w": 20, "h": 20},
        {"n": 2, "role": "AXButton", "title": "Kapı", "x": 5, "y": 50, "w": 20, "h": 20},
        {"n": 3, "role": "AXButton", "title": "Maße", "x": 50, "y": 5, "w": 20, "h": 20},
        {"n": 4, "role": "AXButton", "title": "Masse", "x": 50, "y": 50, "w": 20, "h": 20},
    ]}))
    .unwrap();
    let hit = |text: &str| {
        let named = match_text(text, None, None, Platform::MacOs).unwrap();
        resolve(&named, Some(&table)).map(|i| i.element)
    };
    assert_eq!(hit("click GRÖSSE"), Some(1));
    assert_eq!(hit("click kapı"), Some(2));
    assert_eq!(hit("click kapi"), None);
    // Python sees two of these: ambiguous, so the model decides.
    assert_eq!(hit("click Masse"), None);
}

#[test]
fn open_names_take_the_letters_python_takes() {
    let open = |t: &str| match_text(t, None, None, Platform::MacOs).map(|i| i.text);
    assert_eq!(open("open H²O"), Some("H²O".into()));
    assert_eq!(open("open Safari\u{200d}"), None);
    assert_eq!(open("open Cafe\u{301}"), None);
}

#[test]
fn a_mark_before_the_session_is_negative() {
    let before = Instant::now();
    thread::sleep(Duration::from_millis(5));
    let clock = SessionClock::default();
    assert!(clock.from_instant(before) <= -0.005);
    assert!(clock.from_instant(Instant::now()) >= 0.0);
}
