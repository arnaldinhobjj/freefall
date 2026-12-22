//! Voice: energy VAD, WAV wrapping, speech-to-text requests and the spoken
//! yes/no read-back. Port of `audio/vad.py`, the batch transcribers in
//! `audio/stt.py` and `is_yes` from `server/session.py`.
//!
//! Not ported yet: the streamed (Realtime WebSocket) transcriber and live
//! voice agents.

use std::sync::LazyLock;
use std::time::Instant;

use fancy_regex::Regex;
use serde_json::{Value, json};

use crate::providers::{Http, ProviderConfig, ProviderError, b64, safe_error_text, split_spec};
use crate::redact::redact;

/// Loudness of 16-bit little-endian PCM in dBFS (-120 for silence).
pub fn rms_dbfs(pcm: &[u8]) -> f64 {
    let n = pcm.len() / 2;
    if n == 0 {
        return -120.0;
    }
    let sum: f64 = pcm.chunks_exact(2).map(|c| i16::from_le_bytes([c[0], c[1]]) as f64).map(|x| x * x).sum();
    let acc = sum / n as f64;
    if acc <= 0.0 {
        return -120.0;
    }
    20.0 * (acc.sqrt() / 32768.0).log10()
}

#[derive(Clone, Debug, PartialEq)]
pub struct VadEvent {
    /// "start", "speech" or "end".
    pub kind: &'static str,
    /// The whole utterance so far (speech) or the final one (end).
    pub pcm: Vec<u8>,
    /// Seconds since the stream started.
    pub t: f64,
}

/// Energy VAD with an adaptive noise floor and a hangover.
#[derive(Clone, Debug)]
pub struct EnergyVad {
    pub rate: u32,
    /// Speech must be this far above the noise floor.
    pub margin_db: f64,
    /// Absolute floor for speech.
    pub min_db: f64,
    /// Speech needed to open an utterance.
    pub start_ms: u64,
    /// Silence needed to close it.
    pub hangover_ms: u64,
    pub max_utterance_s: f64,
    pub noise_db: f64,
    voiced_samples: u64,
    silent_samples: u64,
    active: bool,
    buf: Vec<u8>,
    pre: Vec<Vec<u8>>,
    total_samples: u64,
}

impl Default for EnergyVad {
    fn default() -> Self {
        EnergyVad {
            rate: 16000,
            margin_db: 12.0,
            min_db: -45.0,
            start_ms: 90,
            hangover_ms: 500,
            max_utterance_s: 20.0,
            noise_db: -60.0,
            voiced_samples: 0,
            silent_samples: 0,
            active: false,
            buf: Vec::new(),
            pre: Vec::new(),
            total_samples: 0,
        }
    }
}

impl EnergyVad {
    fn t(&self) -> f64 {
        self.total_samples as f64 / self.rate as f64
    }

    pub fn active(&self) -> bool {
        self.active
    }

    pub fn feed(&mut self, pcm: &[u8]) -> Vec<VadEvent> {
        let samples = (pcm.len() / 2) as u64;
        self.total_samples += samples;
        let db = rms_dbfs(pcm);
        let voiced = db > self.min_db.max(self.noise_db + self.margin_db);
        if !voiced && !self.active {
            self.noise_db = 0.95 * self.noise_db + 0.05 * db;
        }
        let mut out = Vec::new();
        let rate = self.rate as u64;
        if !self.active {
            self.pre.push(pcm.to_vec());
            if self.pre.len() > 10 {
                self.pre.remove(0);
            }
            self.voiced_samples = if voiced { self.voiced_samples + samples } else { 0 };
            if self.voiced_samples * 1000 >= self.start_ms * rate {
                self.active = true;
                self.silent_samples = 0;
                self.buf = self.pre.concat();
                out.push(VadEvent { kind: "start", pcm: Vec::new(), t: self.t() });
            }
            return out;
        }
        self.buf.extend_from_slice(pcm);
        self.silent_samples = if voiced { 0 } else { self.silent_samples + samples };
        out.push(VadEvent { kind: "speech", pcm: self.buf.clone(), t: self.t() });
        if self.silent_samples * 1000 >= self.hangover_ms * rate
            || self.buf.len() as f64 / 2.0 / self.rate as f64 >= self.max_utterance_s
        {
            out.push(VadEvent { kind: "end", pcm: std::mem::take(&mut self.buf), t: self.t() });
            self.active = false;
            self.voiced_samples = 0;
            self.pre.clear();
        }
        out
    }

    pub fn flush(&mut self) -> Vec<VadEvent> {
        if self.active && !self.buf.is_empty() {
            self.active = false;
            self.voiced_samples = 0;
            self.pre.clear();
            return vec![VadEvent { kind: "end", pcm: std::mem::take(&mut self.buf), t: self.t() }];
        }
        Vec::new()
    }
}

/// Mono 16-bit PCM wrapped in a WAV header.
pub fn pcm_to_wav(pcm: &[u8], rate: u32) -> Vec<u8> {
    // Like Python's `wave`, an odd trailing byte is kept as is.
    let data = pcm;
    let mut out = Vec::with_capacity(44 + data.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data.len() as u32).to_le_bytes());
    out.extend_from_slice(b"WAVEfmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM
    out.extend_from_slice(&1u16.to_le_bytes()); // mono
    out.extend_from_slice(&rate.to_le_bytes());
    out.extend_from_slice(&(rate * 2).to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&(data.len() as u32).to_le_bytes());
    out.extend_from_slice(data);
    out
}

// ------------------------------------------------------------------ STT

pub const GEMINI_STT_PROMPT: &str =
    "Transcribe this audio verbatim. Return only the spoken words, or an empty string if there is no speech.";
pub const GEMINI_STT_DEFAULT: &str = "gemini-3.5-flash-lite";

/// Body for Gemini `generateContent` transcription.
pub fn gemini_stt_payload(pcm: &[u8], rate: u32) -> Value {
    json!({
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": "audio/wav", "data": b64(&pcm_to_wav(pcm, rate))}},
                {"text": GEMINI_STT_PROMPT},
            ],
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 2048},
    })
}

/// The transcript in a Gemini response: text parts, thoughts skipped.
pub fn gemini_stt_text(resp: &Value) -> String {
    let mut out = String::new();
    for cand in resp.get("candidates").and_then(Value::as_array).into_iter().flatten() {
        let parts = cand.get("content").and_then(|c| c.get("parts")).and_then(Value::as_array);
        for part in parts.into_iter().flatten() {
            let text = part.get("text").and_then(Value::as_str).unwrap_or("");
            let thought = part.get("thought").is_some_and(|t| !t.is_null() && t != &json!(false) && t != &json!(""));
            if !text.is_empty() && !thought {
                out.push_str(text);
            }
        }
    }
    crate::py::strip(&out).to_string()
}

/// A `multipart/form-data` body for OpenAI-style `/audio/transcriptions`.
pub fn transcription_form(model: &str, wav: &[u8], boundary: &str) -> Vec<u8> {
    let mut out = Vec::new();
    for (name, value) in [("model", model), ("response_format", "json")] {
        out.extend_from_slice(
            format!("--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").as_bytes(),
        );
    }
    out.extend_from_slice(
        format!("--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n").as_bytes(),
    );
    out.extend_from_slice(wav);
    out.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());
    out
}

/// A reply that is not a JSON object is an error, never "no speech".
fn stt_object(bytes: &[u8]) -> Result<Value, ProviderError> {
    let v: Value = serde_json::from_slice(bytes).map_err(|e| ProviderError::new(format!("STT bad JSON: {e}")))?;
    if v.is_object() { Ok(v) } else { Err(ProviderError::new("STT bad JSON: not an object")) }
}

/// A speech-to-text backend.
pub trait Stt {
    fn name(&self) -> &str;
    fn transcribe(&mut self, pcm: &[u8], rate: u32) -> Result<String, ProviderError>;
}

/// Partial transcripts grow with audio length, like a real recognizer.
pub struct FakeStt {
    pub text: String,
    pub calls: usize,
}

impl Stt for FakeStt {
    fn name(&self) -> &str {
        "fake"
    }

    fn transcribe(&mut self, pcm: &[u8], rate: u32) -> Result<String, ProviderError> {
        self.calls += 1;
        let words = crate::py::split_ws(&self.text);
        let secs = pcm.len() as f64 / 2.0 / rate as f64;
        let n = 1.max(words.len().min((secs * 3.0) as usize));
        Ok(words[..n.min(words.len())].join(" "))
    }
}

/// Servers that run on your own machine: the key is optional.
pub const LOCAL_STT_VENDORS: [&str; 3] = ["ollama", "vllm", "openai-compatible"];

/// OpenAI-compatible `/audio/transcriptions` (OpenAI, Groq, local servers).
pub struct OpenAiStt {
    pub name: String,
    pub model: String,
    key: Option<String>,
    pub key_required: bool,
    pub base_url: String,
    pub last_ms: f64,
    http: Http,
}

impl Stt for OpenAiStt {
    fn name(&self) -> &str {
        &self.name
    }

    fn transcribe(&mut self, pcm: &[u8], rate: u32) -> Result<String, ProviderError> {
        let key = self.key.clone().filter(|k| !k.is_empty());
        if key.is_none() && self.key_required {
            return Err(ProviderError::new(format!("no API key for STT {}", self.name)));
        }
        if self.base_url.is_empty() {
            return Err(ProviderError::new(format!("no base URL for STT {}", self.name)));
        }
        let boundary = {
            use std::hash::{BuildHasher, Hasher};
            let a = std::collections::hash_map::RandomState::new().build_hasher().finish();
            let b = std::collections::hash_map::RandomState::new().build_hasher().finish();
            format!("freefall{a:016x}{b:016x}")
        };
        let body = transcription_form(&self.model, &pcm_to_wav(pcm, rate), &boundary);
        let t0 = Instant::now();
        let auth = key.map(|k| format!("Bearer {k}"));
        let headers: Vec<(&str, &str)> = auth.as_deref().map(|a| vec![("authorization", a)]).unwrap_or_default();
        let resp = self.http.post_bytes(
            &format!("{}/audio/transcriptions", self.base_url),
            &headers,
            &format!("multipart/form-data; boundary={boundary}"),
            &body,
        )?;
        self.last_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let (status, bytes) = resp;
        if status >= 400 {
            let text = String::from_utf8_lossy(&bytes);
            // Scrub before cutting, so a key is never left half-visible at the limit.
            let text = redact(&text, &[]);
            return Err(ProviderError::new(format!("STT HTTP {status}: {}", crate::py::take(&text, 200))));
        }
        match stt_object(&bytes)?.get("text") {
            None | Some(Value::Null) => Ok(String::new()),
            Some(Value::String(t)) => Ok(crate::py::strip(t).to_string()),
            Some(_) => Err(ProviderError::new("STT bad JSON: \"text\" is not a string")),
        }
    }
}

/// Gemini `generateContent` with inline WAV audio.
pub struct GeminiStt {
    pub name: String,
    pub model: String,
    key: Option<String>,
    pub base_url: String,
    pub last_ms: f64,
    http: Http,
}

impl Stt for GeminiStt {
    fn name(&self) -> &str {
        &self.name
    }

    fn transcribe(&mut self, pcm: &[u8], rate: u32) -> Result<String, ProviderError> {
        let key = self
            .key
            .clone()
            .filter(|k| !k.is_empty())
            .ok_or_else(|| ProviderError::new(format!("no API key for STT {}", self.name)))?;
        let t0 = Instant::now();
        let body = serde_json::to_vec(&gemini_stt_payload(pcm, rate)).map_err(|e| ProviderError::new(e.to_string()))?;
        let (status, bytes) = self.http.post_bytes(
            &format!("{}/models/{}:generateContent", self.base_url, self.model),
            &[("x-goog-api-key", &key)],
            "application/json",
            &body,
        )?;
        self.last_ms = t0.elapsed().as_secs_f64() * 1000.0;
        if status >= 400 {
            return Err(ProviderError::new(format!("STT HTTP {status}: {}", safe_error_text(&bytes, 200))));
        }
        let v = stt_object(&bytes)?;
        Ok(gemini_stt_text(&v))
    }
}

/// `"openai:<model>"`, `"groq:<model>"`, `"gemini:<model>"`, `"fake:<text>"`,
/// or a local server: `"ollama:<model>"`, `"vllm:<model>"`, `"openai-compatible:<model>"`.
pub fn make_stt(spec: &str, config: &ProviderConfig, http: Http) -> Result<Box<dyn Stt + Send>, String> {
    let (vendor, model) = split_spec(spec);
    match vendor.as_str() {
        "fake" => Ok(Box::new(FakeStt { text: model, calls: 0 })),
        "openai" | "groq" | "ollama" | "vllm" | "openai-compatible" => {
            let key_vendor = if config.has_key_envs(&vendor) { vendor.as_str() } else { "openai-compatible" };
            Ok(Box::new(OpenAiStt {
                name: format!("{vendor}:{model}"),
                key: config.api_key(key_vendor),
                key_required: !LOCAL_STT_VENDORS.contains(&vendor.as_str()),
                base_url: config.base_url(&vendor)?,
                model,
                last_ms: 0.0,
                http,
            }))
        }
        "gemini" => {
            let model = if model.is_empty() { GEMINI_STT_DEFAULT.to_string() } else { model };
            let model = model.strip_prefix("models/").unwrap_or(&model).to_string();
            Ok(Box::new(GeminiStt {
                name: format!("gemini:{model}"),
                model,
                key: config.api_key("gemini"),
                base_url: config.base_url("gemini")?,
                last_ms: 0.0,
                http,
            }))
        }
        _ => Err(format!("unknown STT vendor {}", crate::py::repr(&vendor))),
    }
}

// ------------------------------------------------------------- read-back

pub const YES_WORDS: &[&str] = &[
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "correct",
    "right",
    "confirm",
    "confirmed",
    "go",
    "do",
    "proceed",
    "affirmative",
    "sim",
    "si",
    "sí",
    "oui",
    "ouais",
    "d'accord",
    "ja",
    "jawohl",
];
pub const NO_WORDS: &[&str] = &[
    "no", "nope", "not", "don't", "dont", "cancel", "stop", "wait", "never", "nah", "não", "nao", "non", "attends", "nein",
    "nicht", "warte",
];
/// After a yes word: takes it back or changes the request.
pub const TAKES_BACK: &[&str] = &[
    "nevermind",
    "forget",
    "abort",
    "halt",
    "hold",
    "enough",
    "cannot",
    "cant",
    "wont",
    "nothing",
    "wrong",
    "but",
    "instead",
    "actually",
    "rather",
    "later",
    "pare",
    "para",
    "espera",
    "cancela",
    "mas",
    "pero",
    "arrête",
    "arrete",
    "arrêtez",
    "arretez",
    "attendez",
    "mais",
    "pas",
    "jamais",
    "nunca",
    "stopp",
    "aber",
];
/// "go" and "do" are a yes alone or like this; "go back" is a request.
pub const GO_DO: &[&str] = &["ahead", "for", "on", "it", "that", "this", "so", "do", "please", "now", "right"];
/// `live/addressee.py` LEADING_WAKE: "Freefall, ..." or "OK Freefall, ...".
static LEADING_WAKE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^\W*(?:(?:hey|ok|okay|oi|olá|ola)\W+)?(?:free\s*-?\s*fall|freefall)\b[\s.,!?:;…-]*").unwrap()
});
static WORDS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\w'’]+").unwrap());
/// Words as Python's `\w` splits them: no combining marks or joiners.
static PY_WORDS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{L}\p{N}_'’]+").unwrap());

/// A short answer that starts with yes (or the like) and holds no "no",
/// "don't", "cancel", "wait"...: "Yes, go ahead" approves, "yeah no" not.
///
/// Both ways of splitting words must agree on yes: `\w` alone takes an
/// invisible joiner or variation selector into the word, so "yes, no\u{fe0f}"
/// would hold no "no" and approve.
/// A leading "Freefall" or "OK Freefall" is the name, not the answer.
pub fn is_yes(text: &str) -> bool {
    let text = crate::py::strip(text);
    let rest = match LEADING_WAKE.find(text) {
        Ok(Some(m)) => crate::py::strip(&text[m.end()..]),
        _ => text,
    };
    let low = if rest.is_empty() { text } else { rest }.to_lowercase();
    // "não" may come as n, a, combining tilde, o; "don't" with any apostrophe.
    let low: String = low.chars().filter(|c| !('\u{300}'..='\u{36f}').contains(c)).collect();
    let low = low.replace(['’', '‘', 'ʼ', '´', '`', '＇'], "'");
    [&WORDS, &PY_WORDS].into_iter().all(|re| {
        let words: Vec<&str> = re.find_iter(&low).filter_map(Result::ok).map(|m| m.as_str()).collect();
        if words.is_empty() || words.len() > 6 || !YES_WORDS.contains(&words[0]) {
            return false;
        }
        if matches!(words[0], "go" | "do") && words.len() > 1 && !GO_DO.contains(&words[1]) && words[1] != "freefall" {
            return false;
        }
        !words.iter().any(|w| NO_WORDS.contains(w) || TAKES_BACK.contains(w) || w.ends_with("n't"))
    })
}
