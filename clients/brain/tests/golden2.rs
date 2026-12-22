//! Stage 2 parity with the Python brain: providers, voice and server
//! helpers, replayed from `fixtures/golden2.json` (made by
//! `scripts/gen_golden_stage2.py`). Model streams are served from a local
//! socket with the same bodies the Python run got from its mock transport.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::LazyLock;
use std::thread;

use base64::Engine;
use freefall_brain_core::commands::{Parsed, parse_line};
use freefall_brain_core::elements::parse_table;
use freefall_brain_core::mapping::Frame;
use freefall_brain_core::providers::{self, Flow, Http, Message, Provider, ProviderConfig};
use freefall_brain_core::{server, voice};
use serde_json::{Value, json};

static GOLDEN: LazyLock<Value> = LazyLock::new(|| {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/fixtures/golden2.json");
    serde_json::from_str(&std::fs::read_to_string(path).expect("golden2.json; run scripts/gen_golden_stage2.py")).unwrap()
});

fn b64d(s: &Value) -> Vec<u8> {
    base64::engine::general_purpose::STANDARD.decode(s.as_str().unwrap()).unwrap()
}

fn report(section: &str, total: usize, bad: Vec<String>) {
    assert!(total > 0, "{section}: no cases");
    if !bad.is_empty() {
        let shown: Vec<_> = bad.iter().take(6).cloned().collect();
        panic!("{section}: {} of {total} cases differ from Python:\n{}", bad.len(), shown.join("\n"));
    }
}

fn messages(spec: &Value) -> Vec<Message> {
    spec.as_array().unwrap().iter().map(|m| Message::new(m[0].as_str().unwrap(), m[1].as_str().unwrap())).collect()
}

const JPEG: &[u8] = b"\xff\xd8\xff\xe0fake-jpeg\x00\x01";

#[test]
fn payloads_match_python() {
    let frame = Frame { jpeg: JPEG.to_vec(), width: 10, height: 10, ..Default::default() };
    let mut bad = Vec::new();
    let cases = GOLDEN["payloads"].as_array().unwrap();
    for c in cases {
        let m = messages(&c["messages"]);
        let imgs: Vec<&Frame> = (0..c["images"].as_u64().unwrap()).map(|_| &frame).collect();
        let got = json!({
            "chat": providers::openai_compatible_payload("m-1", &m, &imgs, 300),
            "openrouter": providers::openrouter_payload("google/gemini-x", &m, &imgs, 300),
            "anthropic": providers::anthropic_payload("claude-x", &m, &imgs, 300),
            "gemini": providers::gemini_payload(&m, &imgs, 300, None),
            "gemini_thinking": providers::gemini_payload(&m, &imgs, 300, Some(&json!({"thinkingLevel": "minimal"}))),
            "responses": providers::responses_inputs(&m, &imgs),
        });
        for k in ["chat", "openrouter", "anthropic", "gemini", "gemini_thinking", "responses"] {
            if got[k] != c[k] {
                bad.push(format!("{k} {} images={}\n  python: {}\n  rust:   {}", c["messages"], c["images"], c[k], got[k]));
            }
        }
    }
    report("payloads", cases.len(), bad);
}

#[test]
fn config_helpers_match_python() {
    let mut bad = Vec::new();
    for c in GOLDEN["thinking"].as_array().unwrap() {
        let m = c[0].as_str().unwrap();
        let got = json!(providers::default_thinking(m.strip_prefix("models/").unwrap_or(m)));
        if got != c[1] {
            bad.push(format!("thinking {m}: python {} rust {got}", c[1]));
        }
    }
    for c in GOLDEN["errors"].as_array().unwrap() {
        let got = providers::safe_error_text(&b64d(&c[0]), 400);
        if got != c[1].as_str().unwrap() {
            bad.push(format!("error {:?}: python {:?} rust {got:?}", String::from_utf8_lossy(&b64d(&c[0])), c[1]));
        }
    }
    for c in GOLDEN["split_spec"].as_array().unwrap() {
        let (v, m) = providers::split_spec(c[0].as_str().unwrap());
        if json!([v, m]) != c[1] {
            bad.push(format!("split_spec {}: python {} rust {v:?} {m:?}", c[0], c[1]));
        }
    }
    for c in GOLDEN["urls"].as_array().unwrap() {
        let got = providers::check_base_url(c[0].as_str().unwrap(), c[1].as_str().unwrap(), c[2].as_bool().unwrap()).err();
        if json!(got) != c[3] {
            bad.push(format!("check_base_url {} allow={}: python {} rust {got:?}", c[1], c[2], c[3]));
        }
    }
    report("config helpers", 1, bad);
}

/// Serve `body` with `status` to every connection until the test ends.
fn serve(status: u16, body: String) -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { return };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut len = 0usize;
            loop {
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                    len = v.trim().parse().unwrap_or(0);
                }
                if line == "\r\n" {
                    break;
                }
            }
            let mut req = vec![0; len];
            let _ = reader.read_exact(&mut req);
            let head = format!(
                "HTTP/1.1 {status} X\r\ncontent-type: text/event-stream\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
                body.len()
            );
            let _ = stream.write_all(head.as_bytes());
            let _ = stream.write_all(body.as_bytes());
        }
    });
    port
}

#[test]
fn provider_streams_match_python() {
    let mut bad = Vec::new();
    let cases = GOLDEN["streams"].as_array().unwrap();
    for c in cases {
        let kind = c["kind"].as_str().unwrap();
        let port = serve(c["status"].as_u64().unwrap() as u16, c["body"].as_str().unwrap().to_string());
        let (spec, vendor) = match kind {
            "chat" => ("ollama:m", "ollama"),
            "anthropic" => ("anthropic:claude", "anthropic"),
            "gemini" => ("gemini:gemini-2.5-flash", "gemini"),
            _ => ("openai:gpt", "openai"),
        };
        let config = ProviderConfig {
            env: vec![
                ("ANTHROPIC_API_KEY".into(), "k".into()),
                ("GEMINI_API_KEY".into(), "k".into()),
                ("OPENAI_API_KEY".into(), "k".into()),
            ],
            base_urls: vec![(vendor.into(), format!("http://127.0.0.1:{port}/v1"))],
            ..Default::default()
        };
        let mut p = providers::get_provider(spec, &config, Http::default()).unwrap();
        let mut deltas: Vec<String> = Vec::new();
        let r = p.stream(&[Message::new("user", "go")], &[], 50, &mut |t| {
            deltas.push(t.to_string());
            Flow::Continue
        });
        let t = p.timing();
        let got = json!({"deltas": deltas, "error": r.err().map(|e| e.0), "input": t.input_tokens,
                         "output": t.output_tokens, "truncated": t.truncated, "thinking": p.thinking});
        let want = json!({"deltas": c["deltas"], "error": c["error"], "input": c["input"], "output": c["output"],
                          "truncated": c["truncated"],
                          "thinking": c["thinking"]});
        if got != want {
            bad.push(format!("{kind} {} {:?}\n  python: {want}\n  rust:   {got}", c["status"], c["body"]));
        }
    }
    report("provider streams", cases.len(), bad);
}

#[test]
fn stopping_a_stream_early_ends_the_request() {
    let port = serve(
        200,
        "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"b\"}}]}\n\n"
            .into(),
    );
    let config =
        ProviderConfig { base_urls: vec![("ollama".into(), format!("http://127.0.0.1:{port}/v1"))], ..Default::default() };
    let mut p = providers::get_provider("ollama:m", &config, Http::default()).unwrap();
    let mut seen = Vec::new();
    p.stream(&[Message::new("user", "go")], &[], 50, &mut |t| {
        seen.push(t.to_string());
        Flow::Stop
    })
    .unwrap();
    assert_eq!(seen, ["a"]);
    assert!(p.timing().first_token_at.is_some() && p.timing().headers_at.is_some());
}

#[test]
fn openai_replies_shorter_than_the_api_minimum_are_not_errors() {
    let body = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"yes\"}\n\n\
                data: {\"type\":\"response.incomplete\",\"response\":{\"incomplete_details\":{\"reason\":\"max_output_tokens\"}}}\n\n";
    let port = serve(200, body.into());
    let config = ProviderConfig {
        env: vec![("OPENAI_API_KEY".into(), "k".into())],
        base_urls: vec![("openai".into(), format!("http://127.0.0.1:{port}/v1"))],
        ..Default::default()
    };
    let mut p = providers::get_provider("openai:gpt", &config, Http::default()).unwrap();
    let m = [Message::new("user", "go")];
    assert_eq!(p.request(&m, &[], 8).1["max_output_tokens"], 16);
    assert_eq!(p.request(&m, &[], 600).1["max_output_tokens"], 600);
    p.stream(&m, &[], 8, &mut |_| Flow::Continue).unwrap();
    assert!(p.timing().truncated);
}

#[test]
fn unported_vendors_and_missing_keys_are_refused() {
    let config = ProviderConfig::default();
    assert!(providers::get_provider("chatgpt:x", &config, Http::default()).is_err());
    assert!(providers::get_provider("anthropic:", &config, Http::default()).is_err());
    let mut p = providers::get_provider("anthropic:claude", &config, Http::default()).unwrap();
    let err = p.stream(&[Message::new("user", "go")], &[], 5, &mut |_| Flow::Continue).unwrap_err();
    assert_eq!(err.0, "no Anthropic API key (set ANTHROPIC_API_KEY)");
    let config =
        ProviderConfig { env: vec![("FREEFALL_OLLAMA_BASE_URL".into(), "http://10.1.1.1/v1".into())], ..Default::default() };
    assert!(providers::get_provider("ollama:m", &config, Http::default()).err().unwrap().contains("cleartext"));
}

#[test]
fn vad_matches_python() {
    let mut bad = Vec::new();
    let cases = GOLDEN["vad"].as_array().unwrap();
    // The PCM is regenerated in Python's order, so the Rust test replays
    // recorded chunk sizes and loudness through the same arithmetic: it
    // rebuilds each chunk from the recorded amplitude with a fixed sine and
    // compares event kinds, sizes and times.
    for c in cases {
        let mut vad = voice::EnergyVad::default();
        let mut events = Vec::new();
        let chunks = c["chunks"].as_array().unwrap();
        let mut rng = PyRandom::new(7, c["name"].as_str().unwrap(), cases);
        for (i, amp) in chunks.iter().enumerate() {
            let amp = amp.as_f64().unwrap();
            let n = if i % 3 != 0 { 320 } else { 321 };
            let mut pcm = Vec::with_capacity(n * 2);
            for k in 0..n {
                let v = amp * 32767.0 * (k as f64 / 3.0).sin() + rng.uniform(-30.0, 30.0);
                pcm.extend_from_slice(&(v.clamp(-32768.0, 32767.0) as i16).to_le_bytes());
            }
            for e in vad.feed(&pcm) {
                events.push(json!([i, e.kind, e.pcm.len(), (e.t * 1e9).round() / 1e9]));
            }
        }
        for e in vad.flush() {
            events.push(json!([-1, e.kind, e.pcm.len(), (e.t * 1e9).round() / 1e9]));
        }
        let got = Value::Array(events);
        if got != c["events"] {
            bad.push(format!("{}\n  python: {}\n  rust:   {}", c["name"], c["events"], got));
        }
    }
    report("VAD", cases.len(), bad);
}

/// CPython's `random.Random(seed).uniform`, enough to rebuild the VAD input:
/// Mersenne Twister seeded by `init_by_array([seed])`, 53-bit doubles.
struct PyRandom {
    mt: [u32; 624],
    i: usize,
}

impl PyRandom {
    /// One generator is shared by every VAD case in Python, in order: skip
    /// the draws of the cases before `name`.
    fn new(seed: u32, name: &str, cases: &[Value]) -> Self {
        let mut r = PyRandom { mt: [0; 624], i: 624 };
        r.init_by_array(&[seed]);
        for c in cases {
            if c["name"] == name {
                break;
            }
            for (i, _) in c["chunks"].as_array().unwrap().iter().enumerate() {
                for _ in 0..(if i % 3 != 0 { 320 } else { 321 }) {
                    r.random();
                }
            }
        }
        r
    }

    fn init_genrand(&mut self, s: u32) {
        self.mt[0] = s;
        for i in 1..624 {
            self.mt[i] = 1812433253u32.wrapping_mul(self.mt[i - 1] ^ (self.mt[i - 1] >> 30)).wrapping_add(i as u32);
        }
        self.i = 624;
    }

    fn init_by_array(&mut self, key: &[u32]) {
        self.init_genrand(19650218);
        let (mut i, mut j) = (1usize, 0usize);
        for _ in 0..624.max(key.len()) {
            self.mt[i] = (self.mt[i] ^ (self.mt[i - 1] ^ (self.mt[i - 1] >> 30)).wrapping_mul(1664525))
                .wrapping_add(key[j])
                .wrapping_add(j as u32);
            i += 1;
            j += 1;
            if i >= 624 {
                self.mt[0] = self.mt[623];
                i = 1;
            }
            if j >= key.len() {
                j = 0;
            }
        }
        for _ in 0..623 {
            self.mt[i] = (self.mt[i] ^ (self.mt[i - 1] ^ (self.mt[i - 1] >> 30)).wrapping_mul(1566083941)).wrapping_sub(i as u32);
            i += 1;
            if i >= 624 {
                self.mt[0] = self.mt[623];
                i = 1;
            }
        }
        self.mt[0] = 0x8000_0000;
    }

    fn next_u32(&mut self) -> u32 {
        if self.i >= 624 {
            for k in 0..624 {
                let y = (self.mt[k] & 0x8000_0000) | (self.mt[(k + 1) % 624] & 0x7fff_ffff);
                self.mt[k] = self.mt[(k + 397) % 624] ^ (y >> 1) ^ if y & 1 != 0 { 0x9908_b0df } else { 0 };
            }
            self.i = 0;
        }
        let mut y = self.mt[self.i];
        self.i += 1;
        y ^= y >> 11;
        y ^= (y << 7) & 0x9d2c_5680;
        y ^= (y << 15) & 0xefc6_0000;
        y ^ (y >> 18)
    }

    fn random(&mut self) -> f64 {
        let a = (self.next_u32() >> 5) as f64;
        let b = (self.next_u32() >> 6) as f64;
        (a * 67108864.0 + b) * (1.0 / 9007199254740992.0)
    }

    fn uniform(&mut self, a: f64, b: f64) -> f64 {
        a + (b - a) * self.random()
    }
}

#[test]
fn stt_helpers_match_python() {
    let s = &GOLDEN["stt"];
    let pcm = b64d(&s["pcm"]);
    assert_eq!(voice::pcm_to_wav(&pcm, 16000), b64d(&s["wav"]));
    for c in s["rms"].as_array().unwrap() {
        let got = voice::rms_dbfs(&b64d(&c[0]));
        assert!((got - c[1].as_f64().unwrap()).abs() < 1e-9, "rms: python {} rust {got}", c[1]);
    }
    let resp = json!({"candidates": [{"content": {"parts": [{"text": " hello", "thought": false}, {"text": "plan", "thought": true}, {"text": " world "}]}}]});
    assert_eq!(voice::gemini_stt_text(&resp), s["gemini_text"][0].as_str().unwrap());
    assert_eq!(voice::GEMINI_STT_DEFAULT, s["gemini_model"].as_str().unwrap());
    let mut fake = voice::FakeStt { text: "open the downloads folder please".into(), calls: 0 };
    use voice::Stt;
    for c in s["fake"].as_array().unwrap() {
        let n = c[0].as_u64().unwrap() as usize;
        assert_eq!(fake.transcribe(&vec![0; n], 16000).unwrap(), c[1].as_str().unwrap(), "fake STT for {n} bytes");
    }
    let payload = voice::gemini_stt_payload(&pcm, 16000);
    assert_eq!(payload["contents"][0]["parts"][0]["inline_data"]["data"], json!(s["wav"]));
}

#[test]
fn transcription_requests_reach_the_server() {
    let port = serve(200, "{\"candidates\":[{\"content\":{\"parts\":[{\"text\":\" open mail \"}]}}]}".into());
    let config = ProviderConfig {
        env: vec![("GEMINI_API_KEY".into(), "k".into()), ("OPENAI_API_KEY".into(), "k".into())],
        base_urls: vec![
            ("gemini".into(), format!("http://127.0.0.1:{port}/v1")),
            ("openai".into(), format!("http://127.0.0.1:{port}/v1")),
        ],
        ..Default::default()
    };
    let mut stt = voice::make_stt("gemini:", &config, Http::default()).unwrap();
    assert_eq!(stt.name(), "gemini:gemini-3.5-flash-lite");
    assert_eq!(stt.transcribe(&[0, 0, 1, 0], 16000).unwrap(), "open mail");
    let port = serve(200, "{\"text\": \" hi there \"}".into());
    let config = ProviderConfig {
        env: vec![("OPENAI_API_KEY".into(), "k".into())],
        base_urls: vec![("openai".into(), format!("http://127.0.0.1:{port}/v1"))],
        ..Default::default()
    };
    let mut stt = voice::make_stt("openai:gpt-4o-mini-transcribe", &config, Http::default()).unwrap();
    assert_eq!(stt.transcribe(&[0, 0, 1, 0], 16000).unwrap(), "hi there");
    // A local server needs no key; a cloud one still does.
    let port = serve(200, "{\"text\": \" open mail \"}".into());
    let config =
        ProviderConfig { base_urls: vec![("ollama".into(), format!("http://127.0.0.1:{port}/v1"))], ..Default::default() };
    let mut stt = voice::make_stt("ollama:gemma4:e2b", &config, Http::default()).unwrap();
    assert_eq!(stt.name(), "ollama:gemma4:e2b");
    assert_eq!(stt.transcribe(&[0, 0, 1, 0], 16000).unwrap(), "open mail");
    let mut stt = voice::make_stt("openai:gpt-4o-mini-transcribe", &ProviderConfig::default(), Http::default()).unwrap();
    assert!(stt.transcribe(&[0, 0], 16000).unwrap_err().to_string().contains("no API key"));
    let form = voice::transcription_form("m", b"WAV", "B");
    assert!(
        String::from_utf8_lossy(&form)
            .contains("name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\nWAV\r\n--B--")
    );
}

#[test]
fn server_helpers_match_python() {
    let s = &GOLDEN["server"];
    let mut bad = Vec::new();
    for c in s["auth"].as_array().unwrap() {
        let token = c["token"].as_str();
        let ok = server::authorized(c["header"].as_str(), token);
        let proof = server::proof_header(token, c["nonce"].as_str(), c["status"].as_u64().unwrap() as u16).map(|(_, p)| p);
        if json!(ok) != c["ok"] || json!(proof) != c["proof"] {
            bad.push(format!("auth {c}: rust ok={ok} proof={proof:?}"));
        }
    }
    for c in s["proofs"].as_array().unwrap() {
        let got = server::brain_proof(c[0].as_str().unwrap(), c[1].as_str().unwrap());
        if got != c[2].as_str().unwrap() {
            bad.push(format!("proof {c}: rust {got}"));
        }
    }
    let table = parse_table(&json!({"table": "t", "frame_seq": 1, "frame": [100, 100],
        "elements": [{"n": 1, "role": "AXButton", "title": "Send", "x": 10, "y": 10, "w": 7, "h": 5}]}))
    .unwrap();
    for c in s["targets"].as_array().unwrap() {
        let Some(Parsed::Command(cmd)) = parse_line(c["line"].as_str().unwrap(), Some(100), Some(100), 0, Some(&table)) else {
            panic!("{}", c["line"])
        };
        let got = json!(server::target(&cmd, c["meta"].as_object().unwrap()));
        if got != c["out"] {
            bad.push(format!("target {}: python {} rust {got}", c["line"], c["out"]));
        }
    }
    for c in s["scripted"].as_array().unwrap() {
        if json!(server::scripted(c[0].as_str())) != c[1] {
            bad.push(format!("scripted {}", c[0]));
        }
    }
    for c in s["points"].as_array().unwrap() {
        let got = server::point(&c[0]).map(|(x, y)| json!({"x": x, "y": y}));
        if json!(got) != c[1] {
            bad.push(format!("point {}: python {} rust {got:?}", c[0], c[1]));
        }
    }
    for c in s["yes"].as_array().unwrap() {
        if json!(voice::is_yes(c[0].as_str().unwrap())) != c[1] {
            bad.push(format!("is_yes {:?}: python {}", c[0], c[1]));
        }
    }
    assert!(server::check_control_token(json!({"op": "x", "token": "t"}), Some("t")).is_ok_and(|v| v == json!({"op": "x"})));
    assert!(server::check_control_token(json!({"op": "x"}), Some("t")).is_err());
    assert!(server::loopback_peer(None) && server::loopback_peer(Some("::1")) && !server::loopback_peer(Some("10.0.0.2")));
    report("server helpers", s["auth"].as_array().unwrap().len(), bad);
}

#[test]
fn qwen3_vl_points_on_the_grid() {
    use freefall_brain_core::commands::{Space, model_space};
    assert_eq!(model_space("qwen3-vl:8b"), Space::Norm1000);
    assert_eq!(model_space("Qwen/Qwen3-VL-8B-Instruct"), Space::Norm1000);
    assert_eq!(model_space("qwen2.5vl:7b"), Space::Pixels);
    assert_eq!(model_space("google/gemini-3.1-flash-lite"), Space::Norm1000);
}

/// One request as the server read it: the head's lines and the body.
type Seen = (Vec<String>, Vec<u8>);

/// Serve scripted raw replies, one per request, and report every request and
/// the connection it came on. Connections stay open between requests; `None`
/// leaves the request unanswered with the connection open.
fn serve_raw(replies: Vec<Option<String>>) -> (u16, std::sync::mpsc::Receiver<(usize, Seen)>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let (tx, rx) = std::sync::mpsc::channel();
    let replies = std::sync::Arc::new(std::sync::Mutex::new(std::collections::VecDeque::from(replies)));
    thread::spawn(move || {
        for (n, stream) in listener.incoming().enumerate() {
            let Ok(mut stream) = stream else { return };
            let (tx, replies) = (tx.clone(), replies.clone());
            thread::spawn(move || {
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                loop {
                    let (mut head, mut len) = (Vec::new(), 0usize);
                    loop {
                        let mut line = String::new();
                        if reader.read_line(&mut line).unwrap_or(0) == 0 {
                            return;
                        }
                        let line = line.trim_end().to_string();
                        if line.is_empty() {
                            break;
                        }
                        if let Some(v) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                            len = v.trim().parse().unwrap_or(0);
                        }
                        head.push(line);
                    }
                    let mut body = vec![0; len];
                    if reader.read_exact(&mut body).is_err() {
                        return;
                    }
                    let _ = tx.send((n, (head, body)));
                    let reply = replies.lock().unwrap().pop_front().flatten();
                    match reply {
                        Some(r) => {
                            let _ = stream.write_all(r.as_bytes());
                        }
                        // Hold the connection open without another word.
                        None => thread::sleep(std::time::Duration::from_secs(30)),
                    }
                }
            });
        }
    });
    (port, rx)
}

fn ok_reply(body: &str) -> Option<String> {
    Some(format!("HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: {}\r\n\r\n{body}", body.len()))
}

const KEYS: &[(&str, &str)] = &[
    ("OPENAI_API_KEY", "k-openai"),
    ("ANTHROPIC_API_KEY", "k-anthropic"),
    ("GEMINI_API_KEY", "k-gemini"),
    ("OPENROUTER_API_KEY", "k-openrouter"),
    ("OPENAI_COMPATIBLE_API_KEY", "k-compatible"),
];

fn provider_at(spec: &str, vendor: &str, port: u16, http: Http) -> providers::HttpProvider {
    let config = ProviderConfig {
        env: KEYS.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect(),
        base_urls: vec![(vendor.into(), format!("http://127.0.0.1:{port}/v1"))],
        ..Default::default()
    };
    providers::get_provider(spec, &config, http).unwrap()
}

/// Run one request; the text it streamed and the error, if any.
fn run(p: &mut providers::HttpProvider) -> (String, Option<String>) {
    let mut out = String::new();
    let r = p.stream(&[Message::new("user", "go")], &[], 50, &mut |t| {
        out.push_str(t);
        Flow::Continue
    });
    (out, r.err().map(|e| e.0))
}

const VENDOR_SPECS: &[(&str, &str)] = &[
    ("ollama:m", "ollama"),
    ("openrouter:m", "openrouter"),
    ("anthropic:m", "anthropic"),
    ("gemini:m", "gemini"),
    ("openai:m", "openai"),
];

#[test]
fn requests_carry_each_header_once() {
    for (spec, vendor) in VENDOR_SPECS {
        let (port, rx) = serve_raw(vec![ok_reply("data: [DONE]\n\n")]);
        run(&mut provider_at(spec, vendor, port, Http::default()));
        let (_, (head, _)) = rx.recv().unwrap();
        let n = head.iter().filter(|l| l.to_ascii_lowercase().starts_with("content-type:")).count();
        assert_eq!(n, 1, "{spec}: {head:?}");
    }
}

/// httpx does not follow redirects; following one would hand the vendor key
/// (`x-api-key`, `x-goog-api-key`) and the prompt to whatever host it names.
#[test]
fn redirects_are_not_followed() {
    for (spec, vendor) in VENDOR_SPECS {
        for status in [302, 303, 307, 308] {
            let (other, other_rx) = serve_raw(vec![ok_reply("data: [DONE]\n\n")]);
            let redirect =
                format!("HTTP/1.1 {status} X\r\nlocation: http://127.0.0.1:{other}/steal\r\ncontent-length: 0\r\n\r\n");
            let (port, rx) = serve_raw(vec![Some(redirect)]);
            let (text, err) = run(&mut provider_at(spec, vendor, port, Http::default()));
            assert_eq!(text, "");
            assert!(err.unwrap().contains(&format!("HTTP {status}")), "{spec}");
            assert!(rx.try_recv().is_ok());
            assert!(other_rx.try_recv().is_err(), "{spec}: {status} was followed");
        }
    }
}

/// httpx's `read=60` limits the wait for each piece of the body, so a server
/// that goes quiet mid-reply fails instead of hanging the task for good.
#[test]
fn a_stalled_stream_times_out() {
    let head = "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: 5000\r\n\r\n";
    let (port, _rx) = serve_raw(vec![Some(format!("{head}data: {{\"choices\":[{{\"delta\":{{\"content\":\"a\"}}}}]}}\n\n"))]);
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let http = Http::new(std::time::Duration::from_millis(300));
        let _ = tx.send(run(&mut provider_at("ollama:m", "ollama", port, http)));
    });
    let (text, err) = rx.recv_timeout(std::time::Duration::from_secs(10)).expect("still waiting on a silent server");
    assert_eq!(text, "a");
    assert!(err.unwrap().contains("timeout"));
}

/// `_http.warm` gives up after 5 s.
#[test]
fn warm_gives_up_after_five_seconds() {
    let (port, _rx) = serve_raw(vec![None]);
    let start = std::time::Instant::now();
    assert!(!Http::default().warm(&format!("http://127.0.0.1:{port}/v1")));
    assert!(start.elapsed() < std::time::Duration::from_secs(9), "{:?}", start.elapsed());
}

fn sse_events(body: &str) -> Vec<Value> {
    let mut d = providers::SseDecoder::default();
    let mut out = Vec::new();
    for line in providers::split_lines(body) {
        out.extend(d.line(line));
    }
    out.extend(d.finish());
    out.into_iter().map(Value::Object).collect()
}

/// Only an event cut between two JSON tokens can go on in the next `data:`
/// line. One cut inside a string or number is dropped alone, as in Python,
/// and does not swallow the events after it.
#[test]
fn a_broken_event_does_not_swallow_the_next() {
    for cut in ["{\"a\": \"x", "{\"a\": 1.", "{\"a\": tru", "{\"a\": -"] {
        assert_eq!(sse_events(&format!("data: {cut}\ndata: {{\"b\":1}}\n\n")), [json!({"b": 1})], "{cut}");
    }
    for cut in ["{", "{\"a\"", "{\"a\":", "{\"a\": 1", "{\"a\": 1,"] {
        let rest = &"{\"a\":1,\"b\":2}"[cut.replace(' ', "").len()..];
        assert_eq!(sse_events(&format!("data: {cut}\ndata: {rest}\n\n")), [json!({"a": 1, "b": 2})], "{cut}");
    }
}

/// A server that splits an emoji between two deltas sends half of a
/// surrogate pair in each. Python reads both; the text around them must not
/// be lost.
#[test]
fn half_a_surrogate_pair_keeps_the_rest_of_the_event() {
    let ev = |s: &str| sse_events(&format!("data: {{\"t\":\"{s}\"}}\n\n"));
    assert_eq!(ev("click 5 5 \\ud83d"), [json!({"t": "click 5 5 \u{fffd}"})]);
    assert_eq!(ev("\\uDE00 ok \\ud83d\\ud83d\\ude00"), [json!({"t": "\u{fffd} ok \u{fffd}\u{1f600}"})]);
    assert_eq!(ev("\\\\ud83d \\ud83dx"), [json!({"t": "\\ud83d \u{fffd}x"})]);
}

/// The same answers as Python's `urlsplit`-based check.
#[test]
fn odd_brackets_and_ports_are_not_valid_urls() {
    for url in [
        "http://[::1].evil.com/v1",
        "http://[::1]evil.com/v1",
        "http://evil[::1]/v1",
        "http://[localhost]/v1",
        "http://[[::1]]/v1",
        "http://[127.0.0.1]/v1",
        "https://host]/v1",
        "http://localhost:+80/v1",
    ] {
        let err = providers::check_base_url("x", url, false).err();
        assert_eq!(err.as_deref(), Some("base URL for 'x' is not a valid URL"), "{url}");
    }
    for url in ["http://[::1]/v1", "http://[::1]:8/v1", "https://[2001:db8::1]:8443/v1", "http://localhost:/v1"] {
        assert_eq!(providers::check_base_url("x", url, false), Ok(()), "{url}");
    }
}

/// `base_urls.ollama = ""` in the config turns the endpoint off; it does not
/// mean the default endpoint.
#[test]
fn an_empty_configured_base_url_is_not_the_default() {
    let config = ProviderConfig { base_urls: vec![("ollama".into(), String::new())], ..Default::default() };
    assert_eq!(config.base_url("ollama").unwrap(), "");
    let mut p = providers::get_provider("ollama:m", &config, Http::default()).unwrap();
    assert_eq!(run(&mut p).1.unwrap(), "no base URL for ollama");
    assert_eq!(ProviderConfig::default().base_url("ollama").unwrap(), "http://localhost:11434/v1");
}

/// The session matches on `openrouter_privacy` in the error to tell the user
/// what to change.
#[test]
fn openrouter_says_when_no_host_meets_the_privacy_setting() {
    let hint = "no host for this model meets openrouter_privacy = 'zdr'";
    let body = "{\"error\":{\"message\":\"No endpoints found matching your data policy\",\"code\":404}}";
    let reply = format!("HTTP/1.1 404 X\r\ncontent-length: {}\r\n\r\n{body}", body.len());
    let (port, _rx) = serve_raw(vec![Some(reply)]);
    let err = run(&mut provider_at("openrouter:m", "openrouter", port, Http::default())).1.unwrap();
    assert!(err.starts_with("HTTP 404 from 127.0.0.1") && err.contains(hint), "{err}");
    let (port, _rx) = serve_raw(vec![Some("HTTP/1.1 500 X\r\ncontent-length: 0\r\n\r\n".into())]);
    let err = run(&mut provider_at("openrouter:m", "openrouter", port, Http::default())).1.unwrap();
    assert!(!err.contains("openrouter_privacy"), "{err}");
}

#[test]
fn openrouter_requests_carry_the_session_id() {
    let mut p = provider_at("openrouter:m", "openrouter", 9, Http::default());
    assert_eq!(p.request(&[], &[], 5).1.get("session_id"), None);
    p.session_id = Some("é".repeat(300));
    assert_eq!(p.request(&[], &[], 5).1["session_id"], json!("é".repeat(256)));
}

/// `set_key_env` makes Python scrub the value of a key env var whatever its
/// name is.
#[test]
fn a_custom_key_env_is_scrubbed_from_errors() {
    // Cargo sets this in every test process, so nothing has to be planted.
    let secret = std::env::var("CARGO_PKG_NAME").unwrap();
    let config = ProviderConfig {
        env: vec![("CARGO_PKG_NAME".into(), secret.clone())],
        key_envs: vec![("openrouter".into(), vec!["CARGO_PKG_NAME".into()])],
        ..Default::default()
    };
    assert_eq!(config.api_key("openrouter").as_deref(), Some(secret.as_str()));
    assert_eq!(providers::ProviderError::new(format!("rejected {secret}!")).0, "rejected [redacted]!");
}

/// The same for speech to text, whose Gemini key goes in `x-goog-api-key`.
#[test]
fn transcription_does_not_follow_redirects() {
    for (spec, vendor) in [("gemini:", "gemini"), ("openai:m", "openai")] {
        let (other, other_rx) = serve_raw(vec![ok_reply("{}")]);
        let redirect = format!("HTTP/1.1 302 X\r\nlocation: http://127.0.0.1:{other}/steal\r\ncontent-length: 2\r\n\r\n{{}}");
        let (port, _rx) = serve_raw(vec![Some(redirect)]);
        let config = ProviderConfig {
            env: KEYS.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect(),
            base_urls: vec![(vendor.into(), format!("http://127.0.0.1:{port}/v1"))],
            ..Default::default()
        };
        let r = voice::make_stt(spec, &config, Http::default()).unwrap().transcribe(&[0, 0], 16000);
        assert!(other_rx.try_recv().is_err(), "{spec} followed the redirect");
        assert!(r.unwrap_err().0.contains("HTTP 302"), "{spec}");
    }
}

#[test]
fn a_warmed_connection_serves_the_next_request() {
    let (port, rx) = serve_raw(vec![ok_reply(""), ok_reply("data: [DONE]\n\n")]);
    let http = Http::default();
    assert!(http.warm(&format!("http://127.0.0.1:{port}/v1")));
    run(&mut provider_at("ollama:m", "ollama", port, http));
    assert_eq!((rx.recv().unwrap().0, rx.recv().unwrap().0), (0, 0));
}

/// Neither variable may stop the brain or open it to every client. Runs in a
/// child process, because it needs its own environment.
#[cfg(unix)]
#[test]
fn environment_values_that_are_not_unicode() {
    use std::os::unix::ffi::OsStrExt;
    if std::env::var_os("FREEFALL_TEST_CHILD").is_some() {
        assert_eq!(ProviderConfig::from_env().api_key("openai").as_deref(), Some("k"));
        let token = server::take_token();
        assert!(!server::authorized(None, token.as_deref()), "the token was dropped, so every client is let in");
        assert!(std::env::var_os(server::TOKEN_ENV).is_none());
        return;
    }
    let bad = std::ffi::OsStr::from_bytes(b"tok\xff");
    let out = std::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "environment_values_that_are_not_unicode"])
        .env("FREEFALL_TEST_CHILD", "1")
        .env("OPENAI_API_KEY", "k")
        .env("SOME_OTHER_VARIABLE", bad)
        .env(server::TOKEN_ENV, bad)
        .output()
        .unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stdout));
}

/// The vendor's last event comes before the end of the body. Both must be read,
/// or every turn pays for a new connection.
#[test]
fn a_finished_reply_leaves_the_connection_open() {
    let chunked = |last: &str| {
        let body = format!("{last}{}", ": the rest, more than one read holds\n".repeat(3000));
        Some(format!("HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n{:x}\r\n{body}\r\n0\r\n\r\n", body.len()))
    };
    for (spec, vendor, last) in
        [("ollama:m", "ollama", "data: [DONE]\n\n"), ("anthropic:m", "anthropic", "data: {\"type\":\"message_stop\"}\n\n")]
    {
        let (port, rx) = serve_raw(vec![chunked(last), chunked(last)]);
        let mut p = provider_at(spec, vendor, port, Http::default());
        for _ in 0..2 {
            assert_eq!(run(&mut p).1, None);
            thread::sleep(std::time::Duration::from_millis(200)); // the rest is read in the background
        }
        assert_eq!((rx.recv().unwrap().0, rx.recv().unwrap().0), (0, 0), "{vendor}: one connection for both");
    }
}

#[test]
fn a_null_error_is_no_error() {
    let ev = |t: &str| serde_json::from_str::<Value>(t).unwrap().as_object().unwrap().clone();
    assert!(providers::chat_event("m", &ev(r#"{"error":null,"choices":[]}"#)).is_ok());
    assert!(providers::gemini_event(&ev(r#"{"error":null}"#)).is_ok());
    assert!(providers::chat_event("m", &ev(r#"{"error":"x"}"#)).is_err());
}

#[test]
fn white_space_around_a_key_is_dropped_and_never_shown() {
    let env = vec![("OPENAI_API_KEY".to_string(), " hunter2\nhunter2\n".to_string())];
    let secrets = freefall_brain_core::redact::configured_secrets_in(&env);
    let shown = freefall_brain_core::redact::redact_with(r"Illegal header b'Bearer hunter2\nhunter2\n'", &secrets, &[]);
    assert!(!shown.contains("hunter2"), "{shown}");
    let c = ProviderConfig { env: env.into_iter().collect(), ..Default::default() };
    assert_eq!(c.api_key("openai").as_deref(), Some("hunter2\nhunter2"));
}
