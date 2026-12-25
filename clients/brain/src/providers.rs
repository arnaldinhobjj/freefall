//! Model providers: request bodies, SSE decoding, per-vendor stream events
//! and a blocking streaming HTTP transport. Port of `providers/base.py`,
//! `_http.py`, `openai_compatible.py`, `openrouter.py`, `anthropic.py`,
//! `gemini.py`, `openai_responses.py`, the registry in `providers/__init__.py`
//! and the provider parts of `config.py`.
//!
//! A provider streams plain text: [`Provider::stream`] hands each text delta
//! to the caller as soon as it arrives, so the command parser can act on a
//! line while the model is still writing.
//!
//! Not ported yet: OpenAI Realtime, Gemini Live, Gemini computer use and the
//! ChatGPT (Codex CLI) provider.

use std::io::{BufRead, BufReader, Read};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use base64::Engine;
use fancy_regex::Regex;
use serde_json::{Map, Value, json};

use crate::commands::{Space, model_space};
use crate::mapping::Frame;
use crate::py::take;
use crate::redact::redact;

// ------------------------------------------------------------------ config

/// Env vars that hold each vendor's key, first set one wins.
pub use crate::redact::DEFAULT_KEY_ENVS;

pub const DEFAULT_BASE_URLS: &[(&str, &str)] = &[
    ("openai", "https://api.openai.com/v1"),
    ("anthropic", "https://api.anthropic.com/v1"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("ollama", "http://localhost:11434/v1"),
    ("lmstudio", "http://localhost:1234/v1"),
    ("vllm", "http://localhost:8000/v1"),
    ("openai-compatible", "http://localhost:8000/v1"),
];

/// `"openrouter:google/gemini-2.5-flash"` -> `("openrouter", "google/gemini-2.5-flash")`.
pub fn split_spec(spec: &str) -> (String, String) {
    match spec.split_once(':') {
        None => (crate::py::strip(spec).to_lowercase(), String::new()),
        Some((v, rest)) => (crate::py::strip(v).to_lowercase(), crate::py::strip(rest).to_string()),
    }
}

/// `localhost` or a loopback IP literal. Any other name may resolve elsewhere.
pub fn is_loopback(host: &str) -> bool {
    if host.is_empty() {
        return false;
    }
    if host.eq_ignore_ascii_case("localhost") {
        return true;
    }
    host.trim_start_matches('[').trim_end_matches(']').parse::<std::net::IpAddr>().is_ok_and(|ip| match ip {
        std::net::IpAddr::V4(v4) => v4.is_loopback(),
        // Python's is_loopback is true for ::1 and for IPv4-mapped loopback.
        std::net::IpAddr::V6(v6) => v6.is_loopback() || v6.to_ipv4_mapped().is_some_and(|v4| v4.is_loopback()),
    })
}

/// Scheme, host and port of a URL (`None` port when absent).
#[derive(Clone, Debug, PartialEq)]
pub struct UrlParts {
    pub scheme: String,
    pub netloc: String,
    pub host: String,
    pub port: Option<u16>,
}

/// A URL `split_url` cannot read (bad port or bracket).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct InvalidUrl;

/// A small `urlsplit`: enough to check a base URL and name its host.
pub fn split_url(url: &str) -> Result<UrlParts, InvalidUrl> {
    let (scheme, rest) = match url.split_once("://") {
        Some((s, r)) if !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c)) => {
            (s.to_lowercase(), r)
        }
        _ => (String::new(), url),
    };
    let netloc = if scheme.is_empty() { "" } else { rest.split(['/', '?', '#']).next().unwrap_or("") };
    let hostport = netloc.rsplit_once('@').map_or(netloc, |(_, h)| h);
    let (host, port) = if let Some(inner) = hostport.strip_prefix('[') {
        // Brackets hold an IPv6 address (maybe with a `%zone`), and only a port may follow them.
        let (h, after) = inner.split_once(']').ok_or(InvalidUrl)?;
        let addr = h.split_once('%').map_or(h, |(a, _)| a);
        if addr.parse::<std::net::Ipv6Addr>().is_err() || !(after.is_empty() || after.starts_with(':')) {
            return Err(InvalidUrl);
        }
        (h.to_string(), after.strip_prefix(':'))
    } else if hostport.contains(['[', ']']) {
        return Err(InvalidUrl);
    } else {
        match hostport.split_once(':') {
            Some((h, p)) => (h.to_string(), Some(p)),
            None => (hostport.to_string(), None),
        }
    };
    let port = match port {
        None | Some("") => None,
        Some(p) if p.bytes().all(|b| b.is_ascii_digit()) => Some(p.parse::<u16>().map_err(|_| InvalidUrl)?),
        Some(_) => return Err(InvalidUrl),
    };
    Ok(UrlParts { scheme, netloc: netloc.to_string(), host: host.to_lowercase(), port })
}

/// Refuse a provider URL that would leak keys or screenshots: credentials in
/// the URL, a non-http(s) scheme, or cleartext http to another machine. The
/// error never echoes the URL.
pub fn check_base_url(vendor: &str, url: &str, allow_cleartext: bool) -> Result<(), String> {
    let v = crate::py::repr(vendor);
    let parts = split_url(url).map_err(|_| format!("base URL for {v} is not a valid URL"))?;
    if parts.netloc.contains('@') {
        return Err(format!("base URL for {v} must not contain credentials"));
    }
    if !(parts.scheme == "http" || parts.scheme == "https") || parts.host.is_empty() {
        return Err(format!("base URL for {v} must be an http:// or https:// URL"));
    }
    if parts.scheme == "http" && !is_loopback(&parts.host) && !allow_cleartext {
        return Err(format!(
            "base URL for {v} uses cleartext http:// to {}, which would send keys and screenshots unencrypted; use https://, an SSH tunnel to a local port, or set FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1",
            crate::py::repr(&parts.host)
        ));
    }
    Ok(())
}

/// Where each vendor's key and base URL come from. `from_env` reads the
/// process environment the way `config.Config` does.
#[derive(Clone, Debug, Default)]
pub struct ProviderConfig {
    pub env: Vec<(String, String)>,
    /// Extra or reordered key env names per vendor (`--key-env`).
    pub key_envs: Vec<(String, Vec<String>)>,
    /// Base URL overrides from a config file.
    pub base_urls: Vec<(String, String)>,
}

impl ProviderConfig {
    pub fn from_env() -> Self {
        // Not `env::vars`: it panics on any variable that is not valid Unicode.
        let env = std::env::vars_os().filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?))).collect();
        ProviderConfig { env, ..Default::default() }
    }

    fn var(&self, k: &str) -> Option<&str> {
        self.env.iter().find(|(n, _)| n == k).map(|(_, v)| v.as_str())
    }

    pub fn has_key_envs(&self, vendor: &str) -> bool {
        self.key_envs.iter().any(|(v, _)| v == vendor) || DEFAULT_KEY_ENVS.iter().any(|(v, _)| *v == vendor)
    }

    pub fn api_key(&self, vendor: &str) -> Option<String> {
        let names: Vec<String> = match self.key_envs.iter().find(|(v, _)| v == vendor) {
            Some((_, n)) => {
                // Scrub its value from errors, whatever the variable is called.
                n.iter().for_each(|name| crate::redact::remember_env(name));
                n.clone()
            }
            None => DEFAULT_KEY_ENVS
                .iter()
                .find(|(v, _)| *v == vendor)
                .map(|(_, n)| n.iter().map(|s| s.to_string()).collect())
                .unwrap_or_default(),
        };
        names.iter().filter_map(|n| self.var(n)).map(crate::py::strip).find(|v| !v.is_empty()).map(String::from)
    }

    pub fn base_url(&self, vendor: &str) -> Result<String, String> {
        let env_name = format!("FREEFALL_{}_BASE_URL", vendor.to_uppercase().replace('-', "_"));
        let configured = self.base_urls.iter().find(|(v, _)| v == vendor).map(|(_, u)| u.as_str());
        let default = DEFAULT_BASE_URLS.iter().find(|(v, _)| *v == vendor).map(|(_, u)| *u);
        // A configured "" replaces the default: that vendor has no endpoint.
        let url = self
            .var(&env_name)
            .filter(|v| !v.is_empty())
            .or(configured)
            .or(default)
            .unwrap_or("")
            .trim_end_matches('/')
            .to_string();
        if !url.is_empty() {
            check_base_url(vendor, &url, self.var("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") == Some("1"))?;
        }
        Ok(url)
    }
}

// ------------------------------------------------------------------ values

/// One chat message. `content` is plain text; images travel separately.
#[derive(Clone, Debug, PartialEq)]
pub struct Message {
    /// "system", "user" or "assistant".
    pub role: String,
    pub content: String,
}

impl Message {
    pub fn new(role: &str, content: impl Into<String>) -> Self {
        Message { role: role.into(), content: content.into() }
    }
}

/// An HTTP or protocol error. The message is scrubbed of keys and token shapes.
#[derive(Clone, Debug, PartialEq)]
pub struct ProviderError(pub String);

impl ProviderError {
    pub fn new(msg: impl AsRef<str>) -> Self {
        ProviderError(redact(msg.as_ref(), &[]))
    }
}

impl std::fmt::Display for ProviderError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ProviderError {}

/// Marks for one streamed request, so the brain can split transport time
/// from inference time.
#[derive(Clone, Debug)]
pub struct StreamTiming {
    pub request_start: Instant,
    /// Response headers received (transport done).
    pub headers_at: Option<Instant>,
    /// First non-empty text delta.
    pub first_token_at: Option<Instant>,
    pub done_at: Option<Instant>,
    pub input_tokens: Option<i64>,
    pub output_tokens: Option<i64>,
    /// The reply was cut off at the token limit, so an unfinished last line
    /// is only part of what the model meant: never run it.
    pub truncated: bool,
}

impl Default for StreamTiming {
    fn default() -> Self {
        StreamTiming {
            request_start: Instant::now(),
            headers_at: None,
            first_token_at: None,
            done_at: None,
            input_tokens: None,
            output_tokens: None,
            truncated: false,
        }
    }
}

impl StreamTiming {
    pub fn mark_headers(&mut self) {
        self.headers_at.get_or_insert_with(Instant::now);
    }

    pub fn mark_token(&mut self) {
        self.first_token_at.get_or_insert_with(Instant::now);
    }

    pub fn mark_done(&mut self) {
        self.done_at = Some(Instant::now());
    }
}

pub fn b64(data: &[u8]) -> String {
    base64::engine::general_purpose::STANDARD.encode(data)
}

pub fn data_url(frame: &Frame) -> String {
    format!("data:image/jpeg;base64,{}", b64(&frame.jpeg))
}

// --------------------------------------------------------------- payloads

/// Chat Completions body (OpenAI-compatible servers, OpenRouter).
pub fn openai_compatible_payload(model: &str, messages: &[Message], images: &[&Frame], max_tokens: u32) -> Value {
    let mut out: Vec<Value> = messages.iter().map(|m| json!({"role": m.role, "content": m.content})).collect();
    if !images.is_empty() {
        if out.last().is_none_or(|m| m["role"] != "user") {
            out.push(json!({"role": "user", "content": ""}));
        }
        let last = out.last_mut().unwrap();
        let text = last["content"].as_str().unwrap_or("").to_string();
        let mut parts: Vec<Value> =
            images.iter().map(|f| json!({"type": "image_url", "image_url": {"url": data_url(f)}})).collect();
        if !text.is_empty() {
            parts.push(json!({"type": "text", "text": text}));
        }
        last["content"] = Value::Array(parts);
    }
    json!({
        "model": model,
        "messages": out,
        "stream": true,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream_options": {"include_usage": true},
    })
}

/// OpenRouter routing orders (`provider.sort`); anything else keeps its default routing.
pub const OPENROUTER_SORTS: &[&str] = &["latency", "throughput", "price"];

/// OpenRouter data retention (`openrouter_privacy`): "zdr" = only hosts with
/// zero data retention, "deny" = only hosts that do not store or train on
/// prompts; anything else = any host.
pub const OPENROUTER_PRIVACY: &[&str] = &["zdr", "deny"];

const NO_HOST_HINT: &str = " (no host for this model meets openrouter_privacy = 'zdr': pick another model, or set \
     openrouter_privacy = \"deny\" or \"\" in ~/.config/freefall/config.toml)";

/// OpenRouter: Chat Completions plus no reasoning tokens and usage in the
/// stream, with hosts tried fastest first (`openrouter_sort = "latency"`) and
/// only zero-retention hosts (`openrouter_privacy = "zdr"`).
pub fn openrouter_payload(model: &str, messages: &[Message], images: &[&Frame], max_tokens: u32) -> Value {
    openrouter_payload_with(model, messages, images, max_tokens, "latency", "zdr")
}

/// [`openrouter_payload`] with another routing order ("" = OpenRouter's default).
pub fn openrouter_payload_sorted(model: &str, messages: &[Message], images: &[&Frame], max_tokens: u32, sort: &str) -> Value {
    openrouter_payload_with(model, messages, images, max_tokens, sort, "zdr")
}

/// [`openrouter_payload`] with another routing order and privacy setting.
pub fn openrouter_payload_with(
    model: &str,
    messages: &[Message],
    images: &[&Frame],
    max_tokens: u32,
    sort: &str,
    privacy: &str,
) -> Value {
    let mut p = openai_compatible_payload(model, messages, images, max_tokens);
    p["reasoning"] = json!({"enabled": false});
    p["usage"] = json!({"include": true});
    let mut prov = Map::new();
    if OPENROUTER_SORTS.contains(&sort) {
        prov.insert("sort".into(), json!(sort));
    }
    if OPENROUTER_PRIVACY.contains(&privacy) {
        prov.insert("data_collection".into(), json!("deny"));
        if privacy == "zdr" {
            prov.insert("zdr".into(), json!(true));
        }
    }
    if !prov.is_empty() {
        p["provider"] = Value::Object(prov);
    }
    p
}

pub const ANTHROPIC_VERSION: &str = "2023-06-01";

/// Anthropic Messages body: system text apart, images before the last user text.
pub fn anthropic_payload(model: &str, messages: &[Message], images: &[&Frame], max_tokens: u32) -> Value {
    let system: Vec<&str> = messages.iter().filter(|m| m.role == "system").map(|m| m.content.as_str()).collect();
    let system = system.join("\n\n");
    let mut convo: Vec<Value> = messages
        .iter()
        .filter(|m| m.role != "system")
        .map(|m| json!({"role": m.role, "content": [{"type": "text", "text": m.content}]}))
        .collect();
    if !images.is_empty() {
        if convo.last().is_none_or(|m| m["role"] != "user") {
            convo.push(json!({"role": "user", "content": []}));
        }
        let last = convo.last_mut().unwrap();
        let mut blocks: Vec<Value> = images
            .iter()
            .map(|f| json!({"type": "image", "source": {"type": "base64", "media_type": f.mime(), "data": b64(&f.jpeg)}}))
            .collect();
        // Cache breakpoint after the screenshot: a push-to-talk warm-up and
        // the request after it share the system prompt and the image.
        if let Some(b) = blocks.last_mut() {
            b["cache_control"] = json!({"type": "ephemeral"});
        }
        blocks.extend(last["content"].as_array().cloned().unwrap_or_default());
        last["content"] = Value::Array(blocks);
    }
    let mut payload = json!({"model": model, "max_tokens": max_tokens, "messages": convo, "stream": true});
    if !system.is_empty() {
        payload["system"] = json!([{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]);
    }
    payload
}

static GEMINI_MAJOR: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"gemini-(\d+)").unwrap());

/// Lowest-latency thinking setting for a control loop: Gemini 2.x Flash
/// takes `thinkingBudget: 0`, Gemini 3+ Flash `thinkingLevel: minimal`; other
/// models keep their defaults.
pub fn default_thinking(model: &str) -> Option<Value> {
    if !model.contains("flash") {
        return None;
    }
    let major =
        GEMINI_MAJOR.captures(model).ok().flatten().and_then(|m| crate::py::ascii_digits(&m[1]).parse::<u64>().ok()).unwrap_or(2);
    Some(if major < 3 { json!({"thinkingBudget": 0}) } else { json!({"thinkingLevel": "minimal"}) })
}

/// Gemini `generateContent` body.
pub fn gemini_payload(messages: &[Message], images: &[&Frame], max_tokens: u32, thinking: Option<&Value>) -> Value {
    let system: Vec<&str> = messages.iter().filter(|m| m.role == "system").map(|m| m.content.as_str()).collect();
    let system = system.join("\n\n");
    let mut contents: Vec<Value> = messages
        .iter()
        .filter(|m| m.role != "system")
        .map(|m| json!({"role": if m.role == "assistant" { "model" } else { "user" }, "parts": [{"text": m.content}]}))
        .collect();
    if !images.is_empty() {
        if contents.last().is_none_or(|m| m["role"] != "user") {
            contents.push(json!({"role": "user", "parts": []}));
        }
        let last = contents.last_mut().unwrap();
        let mut parts: Vec<Value> =
            images.iter().map(|f| json!({"inline_data": {"mime_type": f.mime(), "data": b64(&f.jpeg)}})).collect();
        parts.extend(last["parts"].as_array().cloned().unwrap_or_default());
        last["parts"] = Value::Array(parts);
    }
    let mut generation = json!({"maxOutputTokens": max_tokens, "temperature": 0.2});
    if let Some(t) = thinking.filter(|t| t.as_object().is_some_and(|o| !o.is_empty())) {
        generation["thinkingConfig"] = t.clone();
    }
    let mut payload = json!({"contents": contents, "generationConfig": generation});
    if !system.is_empty() {
        payload["systemInstruction"] = json!({"parts": [{"text": system}]});
    }
    payload
}

/// OpenAI Responses `input` items: text first, then images, on the last user turn.
pub fn responses_inputs(messages: &[Message], images: &[&Frame]) -> Value {
    let mut items: Vec<Value> = messages.iter().map(|m| json!({"role": m.role, "content": m.content})).collect();
    if !images.is_empty() {
        if items.last().is_none_or(|m| m["role"] != "user") {
            items.push(json!({"role": "user", "content": ""}));
        }
        let last = items.last_mut().unwrap();
        let text = last["content"].as_str().unwrap_or("").to_string();
        let mut parts: Vec<Value> = if text.is_empty() { vec![] } else { vec![json!({"type": "input_text", "text": text})] };
        parts.extend(images.iter().map(|f| json!({"type": "input_image", "image_url": data_url(f)})));
        last["content"] = Value::Array(parts);
    }
    Value::Array(items)
}

/// The Responses API answers HTTP 400 to a smaller `max_output_tokens`.
pub const RESPONSES_MIN_TOKENS: u32 = 16;

pub fn responses_payload(model: &str, messages: &[Message], images: &[&Frame], max_tokens: u32) -> Value {
    json!({
        "model": model,
        "input": responses_inputs(messages, images),
        "stream": true,
        "store": false,
        "max_output_tokens": max_tokens.max(RESPONSES_MIN_TOKENS),
    })
}

// ------------------------------------------------------------ SSE decoding

/// Python's `str(x)` for a JSON value in an error message.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        other => py_repr_json(other),
    }
}

/// Python's `repr()` of a parsed JSON value (dict / list / scalar).
fn py_repr_json(v: &Value) -> String {
    match v {
        Value::String(s) => crate::py::repr(s),
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::Number(n) => {
            if let Some(f) = n.as_f64().filter(|_| !n.is_i64() && !n.is_u64()) {
                let s = format!("{f:?}");
                if s.contains('e') || s.contains('.') { s } else { format!("{s}.0") }
            } else {
                n.to_string()
            }
        }
        Value::Array(a) => format!("[{}]", a.iter().map(py_repr_json).collect::<Vec<_>>().join(", ")),
        Value::Object(o) => format!(
            "{{{}}}",
            o.iter().map(|(k, v)| format!("{}: {}", crate::py::repr(k), py_repr_json(v))).collect::<Vec<_>>().join(", ")
        ),
    }
}

fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// The error message from an error body, credentials scrubbed, at most
/// `limit` characters. Keeps the error code when the body has one.
pub fn safe_error_text(body: &[u8], limit: usize) -> String {
    let mut text = String::from_utf8_lossy(body).into_owned();
    if let Ok(data) = serde_json::from_str::<Value>(&text) {
        let mut err = match &data {
            Value::Object(o) => o.get("error").cloned().unwrap_or(data.clone()),
            _ => data.clone(),
        };
        if let Value::Array(a) = &err {
            if let Some(Value::Object(first)) = a.first() {
                err = first.get("error").cloned().unwrap_or(Value::Object(first.clone()));
            }
        }
        match &err {
            Value::Object(o) => {
                let pick = ["message", "type", "status"].iter().map(|k| o.get(*k)).find(|v| truthy(*v)).flatten();
                text = match pick {
                    Some(v) => py_str(v),
                    None => py_repr_json(&err),
                };
                let code = if truthy(o.get("code")) { o.get("code") } else { o.get("status") };
                let code = match code {
                    Some(Value::String(s)) => Some(s.clone()),
                    Some(Value::Number(n)) if n.is_i64() || n.is_u64() => Some(n.to_string()),
                    Some(Value::Bool(b)) => Some(if *b { "True" } else { "False" }.to_string()),
                    _ => None,
                };
                if let Some(c) = code.filter(|c| !text.contains(c.as_str())) {
                    text = format!("{c}: {text}");
                }
            }
            other => text = py_str(other),
        }
    }
    // Scrub before cutting, so a key is never left half-visible at the limit.
    take(&redact(&text, &[]), limit).to_string()
}

/// Turns SSE lines into JSON objects. Same rules as `_http.sse_json`: a
/// blank line ends an event, `data: [DONE]` ends the stream, a JSON object
/// split over several `data:` lines is joined, and some servers' missing
/// separators between complete objects are tolerated.
#[derive(Debug, Default)]
pub struct SseDecoder {
    pending: Vec<String>,
    done: bool,
    any: bool,
}

impl SseDecoder {
    /// True after `data: [DONE]`: ignore the rest of the body.
    pub fn done(&self) -> bool {
        self.done
    }

    /// True once any `data:` line came: the body is an event stream.
    pub fn is_stream(&self) -> bool {
        self.any
    }

    /// Feed one line (without its line break).
    pub fn line(&mut self, line: &str) -> Vec<Map<String, Value>> {
        if self.done {
            return Vec::new();
        }
        if line.is_empty() {
            return self.data(None);
        }
        let Some(rest) = line.strip_prefix("data:") else { return Vec::new() };
        self.any = true;
        let data = crate::py::strip(rest);
        if data == "[DONE]" {
            self.done = true;
            return self.data(None);
        }
        if data.is_empty() { Vec::new() } else { self.data(Some(data)) }
    }

    /// The body ended: flush a last event that had no blank line after it.
    pub fn finish(&mut self) -> Vec<Map<String, Value>> {
        let out = self.data(None);
        self.done = true;
        out
    }

    fn data(&mut self, data: Option<&str>) -> Vec<Map<String, Value>> {
        let raw = match data {
            None => {
                if self.pending.is_empty() {
                    return Vec::new();
                }
                let raw = self.pending.join("\n");
                self.pending.clear();
                raw
            }
            Some(d) if !self.pending.is_empty() => {
                self.pending.push(d.to_string());
                return Vec::new();
            }
            Some(d) => d.to_string(),
        };
        let parsed = serde_json::from_str::<Value>(&raw).or_else(|e| match replace_lone_surrogates(&raw) {
            Some(fixed) => serde_json::from_str(&fixed),
            None => Err(e),
        });
        match parsed {
            Ok(Value::Object(o)) => vec![o],
            Ok(_) => Vec::new(),
            Err(e) => {
                // Only an incomplete first line can continue after a newline.
                if let Some(d) = data {
                    if cut_between_tokens(&e, d) {
                        self.pending.push(d.to_string());
                    }
                }
                Vec::new()
            }
        }
    }
}

/// Did the JSON text end where another token could follow? Text cut inside a
/// string, number or word cannot go on after a newline.
fn cut_between_tokens(e: &serde_json::Error, text: &str) -> bool {
    if !e.is_eof() {
        return false;
    }
    let e = e.to_string();
    if e.starts_with("EOF while parsing a string") {
        return false;
    }
    !e.starts_with("EOF while parsing a value") || text.trim_end().ends_with([':', ',', '['])
}

/// `raw` with every `\uD800`-`\uDFFF` escape that is not part of a pair
/// replaced by U+FFFD, or `None` when there is none. Python's JSON parser
/// accepts them; serde_json refuses the whole text.
fn replace_lone_surrogates(raw: &str) -> Option<String> {
    let unit = |i: usize| -> Option<u16> {
        let hex = raw.get(i..i + 6)?.strip_prefix("\\u")?;
        hex.bytes().all(|b| b.is_ascii_hexdigit()).then(|| u16::from_str_radix(hex, 16).ok())?
    };
    let (mut out, mut from, mut i) = (String::new(), 0, 0);
    while let Some(n) = raw[i..].find('\\') {
        i += n;
        match unit(i) {
            Some(0xD800..=0xDBFF) if matches!(unit(i + 6), Some(0xDC00..=0xDFFF)) => i += 12,
            Some(0xD800..=0xDFFF) => {
                out.push_str(&raw[from..i]);
                out.push('\u{fffd}');
                i += 6;
                from = i;
            }
            Some(_) => i += 6,
            // Skip the escaped character, which may be a backslash itself.
            None => i += 1 + raw[i + 1..].chars().next().map_or(0, char::len_utf8),
        }
    }
    (from > 0).then(|| out + &raw[from..])
}

/// Split a byte stream into lines the way Python's `aiter_lines` does
/// (`\n`, `\r\n` or `\r`).
pub fn split_lines(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let b = text.as_bytes();
    let (mut start, mut i) = (0, 0);
    while i < b.len() {
        if b[i] == b'\n' || b[i] == b'\r' {
            out.push(&text[start..i]);
            if b[i] == b'\r' && i + 1 < b.len() && b[i + 1] == b'\n' {
                i += 1;
            }
            start = i + 1;
        }
        i += 1;
    }
    if start < b.len() {
        out.push(&text[start..]);
    }
    out
}

// --------------------------------------------------------- vendor events

/// What one stream event means for the caller.
#[derive(Clone, Debug, PartialEq)]
pub enum Step {
    Text(String),
    InputTokens(Option<i64>),
    OutputTokens(Option<i64>),
    /// The reply stopped at the token limit.
    Truncated,
    Done,
}

fn int(v: Option<&Value>) -> Option<i64> {
    v.and_then(Value::as_i64)
}

fn obj(v: Option<&Value>) -> Option<&Map<String, Value>> {
    v.and_then(Value::as_object)
}

/// Chat Completions chunk (OpenAI-compatible, OpenRouter).
pub fn chat_event(vendor: &str, ev: &Map<String, Value>) -> Result<Vec<Step>, ProviderError> {
    // Some servers send "error": null in every chunk.
    if let Some(err) = ev.get("error").filter(|e| !e.is_null()) {
        let msg = match err {
            Value::Object(o) => o.get("message").map(py_str).unwrap_or_default(),
            other => py_str(other),
        };
        return Err(ProviderError::new(format!("{vendor} error: {}", take(&redact(&msg, &[]), 200))));
    }
    let mut out = Vec::new();
    for choice in ev.get("choices").and_then(Value::as_array).into_iter().flatten() {
        if choice.get("finish_reason").and_then(Value::as_str) == Some("content_filter") {
            return Err(ProviderError::new(format!("{vendor}: the reply was blocked (content_filter)")));
        }
        if choice.get("finish_reason").and_then(Value::as_str) == Some("length") {
            out.push(Step::Truncated);
        }
        let text = obj(choice.get("delta")).and_then(|d| d.get("content")).and_then(Value::as_str);
        if let Some(t) = text.filter(|t| !t.is_empty()) {
            out.push(Step::Text(t.to_string()));
        }
    }
    if let Some(usage) = obj(ev.get("usage")).filter(|u| !u.is_empty()) {
        out.push(Step::InputTokens(int(usage.get("prompt_tokens"))));
        out.push(Step::OutputTokens(int(usage.get("completion_tokens"))));
    }
    Ok(out)
}

/// Anthropic Messages stream event.
pub fn anthropic_event(ev: &Map<String, Value>) -> Result<Vec<Step>, ProviderError> {
    Ok(match ev.get("type").and_then(Value::as_str) {
        Some("content_block_delta") => {
            let delta = obj(ev.get("delta"));
            let text = delta
                .filter(|d| d.get("type").and_then(Value::as_str) == Some("text_delta"))
                .and_then(|d| d.get("text"))
                .and_then(Value::as_str);
            text.filter(|t| !t.is_empty()).map(|t| vec![Step::Text(t.into())]).unwrap_or_default()
        }
        Some("message_start") => {
            let usage = obj(obj(ev.get("message")).and_then(|m| m.get("usage")));
            vec![Step::InputTokens(int(usage.and_then(|u| u.get("input_tokens"))))]
        }
        // The text so far must not be used: never let its cut-off last line run.
        Some("message_delta")
            if obj(ev.get("delta")).and_then(|d| d.get("stop_reason")).and_then(Value::as_str) == Some("refusal") =>
        {
            return Err(ProviderError::new("Anthropic: the model refused this request"));
        }
        Some("message_delta") => {
            let mut out = vec![Step::OutputTokens(int(obj(ev.get("usage")).and_then(|u| u.get("output_tokens"))))];
            let stop = obj(ev.get("delta")).and_then(|d| d.get("stop_reason")).and_then(Value::as_str);
            if matches!(stop, Some("max_tokens" | "model_context_window_exceeded")) {
                out.push(Step::Truncated);
            }
            out
        }
        Some("error") => {
            let kind = obj(ev.get("error")).and_then(|e| e.get("type")).map(py_str).unwrap_or_else(|| "unknown".into());
            return Err(ProviderError::new(format!("Anthropic error: {kind}")));
        }
        Some("message_stop") => vec![Step::Done],
        _ => vec![],
    })
}

/// Finish reasons that mean the reply was withheld, not that it ended.
const GEMINI_BLOCKED: &[&str] = &["SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"];

/// Why Gemini blocked the prompt or the reply, if it did. It says so in a
/// normal HTTP 200 stream, which otherwise reads as an empty answer.
fn gemini_blocked(ev: &Map<String, Value>) -> Option<&str> {
    let prompt = obj(ev.get("promptFeedback")).and_then(|f| f.get("blockReason")).and_then(Value::as_str);
    prompt.filter(|r| !r.is_empty()).or_else(|| {
        let candidates = ev.get("candidates").and_then(Value::as_array).into_iter().flatten();
        candidates.filter_map(|c| c.get("finishReason").and_then(Value::as_str)).find(|r| GEMINI_BLOCKED.contains(r))
    })
}

/// Gemini `streamGenerateContent` chunk. Thought parts are skipped.
pub fn gemini_event(ev: &Map<String, Value>) -> Result<Vec<Step>, ProviderError> {
    // Some servers send "error": null in every chunk.
    if let Some(err) = ev.get("error").filter(|e| !e.is_null()) {
        let status = obj(Some(err)).and_then(|e| e.get("status")).map(py_str).unwrap_or_else(|| "unknown".into());
        return Err(ProviderError::new(format!("Gemini error: {status}")));
    }
    if let Some(reason) = gemini_blocked(ev) {
        return Err(ProviderError::new(format!("Gemini blocked this request: {reason}")));
    }
    let mut out = Vec::new();
    for cand in ev.get("candidates").and_then(Value::as_array).into_iter().flatten() {
        if cand.get("finishReason").and_then(Value::as_str) == Some("MAX_TOKENS") {
            out.push(Step::Truncated);
        }
    }
    for cand in ev.get("candidates").and_then(Value::as_array).into_iter().flatten() {
        let parts = obj(cand.get("content")).and_then(|c| c.get("parts")).and_then(Value::as_array);
        for part in parts.into_iter().flatten() {
            let text = part.get("text").and_then(Value::as_str).filter(|t| !t.is_empty());
            if let Some(t) = text.filter(|_| !truthy(part.get("thought"))) {
                out.push(Step::Text(t.into()));
            }
        }
    }
    if let Some(usage) = obj(ev.get("usageMetadata")).filter(|u| !u.is_empty()) {
        out.push(Step::InputTokens(int(usage.get("promptTokenCount"))));
        out.push(Step::OutputTokens(int(usage.get("candidatesTokenCount"))));
    }
    Ok(out)
}

/// The reply stopped at `max_output_tokens`.
fn responses_hit_limit(ev: &Map<String, Value>) -> bool {
    let details = obj(ev.get("response")).and_then(|r| obj(r.get("incomplete_details")));
    ev.get("type").and_then(Value::as_str) == Some("response.incomplete")
        && details.and_then(|d| d.get("reason")).and_then(Value::as_str) == Some("max_output_tokens")
}

/// OpenAI Responses stream event.
pub fn responses_event(ev: &Map<String, Value>) -> Result<Vec<Step>, ProviderError> {
    let kind = ev.get("type").and_then(Value::as_str).ok_or_else(|| ProviderError::new("OpenAI Responses: bad event"))?;
    Ok(match kind {
        "response.output_text.delta" => vec![Step::Text(ev.get("delta").map(py_str).unwrap_or_default())],
        "response.completed" | "response.incomplete" if kind == "response.completed" || responses_hit_limit(ev) => {
            let usage = obj(obj(ev.get("response")).and_then(|r| r.get("usage")));
            let mut out = if kind == "response.completed" { vec![] } else { vec![Step::Truncated] };
            out.extend([
                Step::InputTokens(int(usage.and_then(|u| u.get("input_tokens")))),
                Step::OutputTokens(int(usage.and_then(|u| u.get("output_tokens")))),
                Step::Done,
            ]);
            out
        }
        "error" | "response.failed" | "response.incomplete" | "response.refusal.done" => {
            return Err(ProviderError::new(format!("OpenAI Responses: {kind}")));
        }
        _ => vec![],
    })
}

// --------------------------------------------------------------- transport

pub const USER_AGENT: &str = "freefall/0.2";
/// Idle connections are kept two minutes: voice use has pauses longer than
/// a few seconds, and a new connection would pay a new TCP and TLS handshake.
pub const KEEPALIVE: Duration = Duration::from_secs(120);

/// A pooled, blocking HTTP client. Loopback hosts never go through a proxy
/// from the environment, so a local model needs no `NO_PROXY`.
#[derive(Clone)]
pub struct Http {
    remote: ureq::Agent,
    local: ureq::Agent,
    pub read_timeout: Duration,
}

impl Default for Http {
    fn default() -> Self {
        Self::new(Duration::from_secs(60))
    }
}

fn agent(proxy: bool, read_timeout: Duration) -> ureq::Agent {
    // ring rather than aws-lc-rs: no C/cmake toolchain needed on Windows.
    // Its provider lacks post-quantum key exchange, hence the deprecation.
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let tls = ureq::tls::TlsConfig::builder()
        .provider(ureq::tls::TlsProvider::Rustls)
        .root_certs(root_certs(proxy))
        .unversioned_rustls_crypto_provider(provider)
        .build();
    let mut cfg = ureq::Agent::config_builder()
        .tls_config(tls)
        .http_status_as_error(false)
        // A redirect would send the vendor's key header and the prompt to
        // whatever host it names.
        .max_redirects(0)
        .user_agent(USER_AGENT)
        .timeout_connect(Some(Duration::from_secs(10)))
        .timeout_recv_body(None)
        .timeout_recv_response(Some(read_timeout))
        // The wait for each piece, not the whole reply: a server that goes
        // quiet mid-stream fails instead of blocking the caller for good.
        .timeout_per_read(Some(read_timeout))
        .timeout_send_body(Some(Duration::from_secs(30)))
        .max_idle_age(KEEPALIVE)
        .max_idle_connections(100)
        .max_idle_connections_per_host(20);
    if !proxy {
        cfg = cfg.proxy(None);
    }
    cfg.build().into()
}

/// Mozilla's roots, or, where the environment names a CA bundle in
/// `SSL_CERT_FILE` (as httpx honours it), that bundle instead.
fn root_certs(trust_env: bool) -> ureq::tls::RootCerts {
    let file = if trust_env { std::env::var_os("SSL_CERT_FILE") } else { None };
    let certs: Vec<ureq::tls::Certificate<'static>> = file
        .and_then(|f| std::fs::read(f).ok())
        .map(|pem| {
            ureq::tls::parse_pem(&pem)
                .filter_map(|item| match item {
                    Ok(ureq::tls::PemItem::Certificate(c)) => Some(c.to_owned()),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_default();
    if certs.is_empty() { ureq::tls::RootCerts::WebPki } else { ureq::tls::RootCerts::new_with_certs(&certs) }
}

/// Lines from a body: split on `\n`, `\r\n` or `\r` like `aiter_lines`.
struct Lines<R: Read> {
    reader: BufReader<R>,
    carry_cr: bool,
}

impl<R: Read> Lines<R> {
    fn next_line(&mut self) -> std::io::Result<Option<String>> {
        let mut buf = Vec::new();
        loop {
            let available = self.reader.fill_buf()?;
            if available.is_empty() {
                return Ok(if buf.is_empty() { None } else { Some(String::from_utf8_lossy(&buf).into_owned()) });
            }
            let mut i = 0;
            if self.carry_cr && available[0] == b'\n' {
                self.reader.consume(1);
                self.carry_cr = false;
                continue;
            }
            self.carry_cr = false;
            while i < available.len() && available[i] != b'\n' && available[i] != b'\r' {
                i += 1;
            }
            buf.extend_from_slice(&available[..i]);
            if i < available.len() {
                self.carry_cr = available[i] == b'\r';
                self.reader.consume(i + 1);
                return Ok(Some(String::from_utf8_lossy(&buf).into_owned()));
            }
            self.reader.consume(i);
        }
    }
}

/// What the caller wants after one event.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Flow {
    Continue,
    Stop,
}

impl Http {
    pub fn new(read_timeout: Duration) -> Self {
        Http { remote: agent(true, read_timeout), local: agent(false, read_timeout), read_timeout }
    }

    fn agent_for(&self, url: &str) -> &ureq::Agent {
        match split_url(url) {
            Ok(p) if is_loopback(&p.host) => &self.local,
            _ => &self.remote,
        }
    }

    fn host(url: &str) -> String {
        split_url(url).map(|p| p.host).unwrap_or_default()
    }

    fn post(
        &self,
        url: &str,
        headers: &[(&str, &str)],
        payload: &Value,
    ) -> Result<ureq::http::Response<ureq::Body>, ProviderError> {
        let mut req = self.agent_for(url).post(url);
        for (k, v) in headers {
            req = req.header(*k, *v);
        }
        let body = serde_json::to_vec(payload).map_err(|e| ProviderError::new(e.to_string()))?;
        req.content_type("application/json")
            .send(&body[..])
            .map_err(|e| ProviderError::new(format!("{} from {}: {e}", error_kind(&e), Self::host(url))))
    }

    /// POST `payload` and hand each SSE `data:` JSON object to `on_event` as
    /// it arrives. Returns whether the body ended with `data: [DONE]`.
    pub fn sse_json(
        &self,
        url: &str,
        headers: &[(&str, &str)],
        payload: &Value,
        timing: Option<&mut StreamTiming>,
        on_event: &mut dyn FnMut(Map<String, Value>) -> Result<Flow, ProviderError>,
    ) -> Result<bool, ProviderError> {
        let resp = self.post(url, headers, payload)?;
        if let Some(t) = timing {
            t.mark_headers();
        }
        let status = resp.status().as_u16();
        let mut body = resp.into_body();
        if status >= 300 {
            let bytes = body.read_to_vec().unwrap_or_default();
            return Err(ProviderError::new(format!("HTTP {status} from {}: {}", Self::host(url), safe_error_text(&bytes, 400))));
        }
        let mut lines = Lines { reader: BufReader::new(body.into_reader()), carry_cr: false };
        let mut sse = SseDecoder::default();
        loop {
            let line = lines.next_line().map_err(|e| ProviderError::new(format!("stream read failed: {e}")))?;
            let events = match &line {
                Some(l) => sse.line(l),
                None => sse.finish(),
            };
            for ev in events {
                let kind = ev.get("type").and_then(Value::as_str);
                let last = matches!(kind, Some("message_stop" | "response.completed" | "response.incomplete"));
                if on_event(ev)? == Flow::Stop {
                    if last {
                        drain_later(lines.reader);
                    }
                    return Ok(false);
                }
            }
            if sse.done() && line.is_some() {
                drain_later(lines.reader);
                return Ok(true);
            }
            if line.is_none() {
                if !sse.is_stream() {
                    // A redirect, a sign-in page, or a local server's "unknown
                    // endpoint" sent with status 200: not an empty answer.
                    return Err(ProviderError::new(format!(
                        "HTTP {status} from {}: the answer is not a model stream (check the base URL)",
                        Self::host(url)
                    )));
                }
                return Ok(false);
            }
        }
    }

    pub fn post_json(&self, url: &str, headers: &[(&str, &str)], payload: &Value) -> Result<Value, ProviderError> {
        let resp = self.post(url, headers, payload)?;
        let status = resp.status().as_u16();
        let bytes = resp.into_body().read_to_vec().map_err(|e| ProviderError::new(e.to_string()))?;
        if status >= 300 {
            return Err(ProviderError::new(format!("HTTP {status} from {}: {}", Self::host(url), safe_error_text(&bytes, 400))));
        }
        serde_json::from_slice(&bytes).map_err(|e| ProviderError::new(format!("bad JSON from {}: {e}", Self::host(url))))
    }

    /// POST raw bytes; the status and body come back whatever the status,
    /// except a redirect, which is an error: it is never followed.
    pub fn post_bytes(
        &self,
        url: &str,
        headers: &[(&str, &str)],
        content_type: &str,
        body: &[u8],
    ) -> Result<(u16, Vec<u8>), ProviderError> {
        let mut req = self.agent_for(url).post(url);
        for (k, v) in headers {
            req = req.header(*k, *v);
        }
        let resp = req
            .content_type(content_type)
            .send(body)
            .map_err(|e| ProviderError::new(format!("{} from {}: {e}", error_kind(&e), Self::host(url))))?;
        let status = resp.status().as_u16();
        let bytes = resp.into_body().read_to_vec().map_err(|e| ProviderError::new(e.to_string()))?;
        if (300..400).contains(&status) {
            return Err(ProviderError::new(format!("HTTP {status} from {}: redirect not followed", Self::host(url))));
        }
        Ok((status, bytes))
    }

    /// Open a pooled connection ahead of the first real request. Sends no
    /// credentials and no content; the answer is ignored. Gives up after 5 s.
    pub fn warm(&self, base_url: &str) -> bool {
        let head = self.agent_for(base_url).head(base_url).config().timeout_global(Some(Duration::from_secs(5))).build();
        !base_url.is_empty() && head.call().is_ok()
    }
}

/// How long the end of a finished reply may take to arrive.
const DRAIN: Duration = Duration::from_millis(500);

/// Read a reply to its end after the vendor's last event, without holding up
/// the turn. The connection can only be used again when the whole body was
/// read; otherwise the next request pays a new TCP and TLS handshake.
fn drain_later(mut rest: impl Read + Send + 'static) {
    std::thread::spawn(move || {
        let (t0, mut buf) = (Instant::now(), [0; 4096]);
        while t0.elapsed() < DRAIN && matches!(rest.read(&mut buf), Ok(n) if n > 0) {}
    });
}

fn error_kind(e: &ureq::Error) -> &'static str {
    match e {
        ureq::Error::Timeout(_) => "timeout",
        ureq::Error::Io(_) | ureq::Error::ConnectionFailed | ureq::Error::HostNotFound => "connection failed",
        _ => "request failed",
    }
}

// ---------------------------------------------------------------- provider

/// A model that streams text. `on_text` gets each delta; returning
/// [`Flow::Stop`] ends the request early (the caller was interrupted).
pub trait Provider {
    /// `"vendor:model"`.
    fn name(&self) -> &str;
    fn coordinate_space(&self) -> Space;
    fn timing(&self) -> &StreamTiming;
    fn stream(
        &mut self,
        messages: &[Message],
        images: &[&Frame],
        max_tokens: u32,
        on_text: &mut dyn FnMut(&str) -> Flow,
    ) -> Result<(), ProviderError>;
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Chat,
    OpenRouter,
    Anthropic,
    Gemini,
    Responses,
}

/// One HTTP model behind a vendor's API.
pub struct HttpProvider {
    /// OpenRouter: the same id on every request of a brain session, so its
    /// requests stay on the host whose prompt cache is warm.
    pub session_id: Option<String>,
    kind: Kind,
    vendor: String,
    pub model: String,
    name: String,
    key: Option<String>,
    pub base_url: String,
    space: Space,
    /// Gemini thinking config; dropped after an HTTP 400 that rejects it.
    pub thinking: Option<Value>,
    timing: StreamTiming,
    http: Http,
}

/// vendor alias -> adapter. Only the vendors ported so far.
pub const VENDORS: &[(&str, &str)] = &[
    ("openai", "openai_responses"),
    ("openai-responses", "openai_responses"),
    ("anthropic", "anthropic"),
    ("claude", "anthropic"),
    ("gemini", "gemini"),
    ("google", "gemini"),
    ("openrouter", "openrouter"),
    ("openai-compatible", "openai_compatible"),
    ("ollama", "openai_compatible"),
    ("lmstudio", "openai_compatible"),
    ("vllm", "openai_compatible"),
];

/// `"vendor:model"` -> a provider. Vendors not ported yet are refused.
pub fn get_provider(spec: &str, config: &ProviderConfig, http: Http) -> Result<HttpProvider, String> {
    let (vendor, model) = split_spec(spec);
    let Some((_, module)) = VENDORS.iter().find(|(v, _)| *v == vendor) else {
        return Err(format!("unknown or not yet ported provider vendor {}", crate::py::repr(&vendor)));
    };
    if model.is_empty() {
        return Err(format!("provider spec {} needs a model, e.g. {vendor}:<model>", crate::py::repr(spec)));
    }
    let mk =
        |kind, key_vendor: &str, url_vendor: &str, name_vendor: &str, model: String, space| -> Result<HttpProvider, String> {
            Ok(HttpProvider {
                kind,
                vendor: name_vendor.to_string(),
                name: format!("{name_vendor}:{model}"),
                model,
                key: config.api_key(key_vendor),
                base_url: config.base_url(url_vendor)?,
                space,
                session_id: None,
                thinking: None,
                timing: StreamTiming::default(),
                http: http.clone(),
            })
        };
    match *module {
        "openai_responses" => {
            let mut p = mk(Kind::Responses, "openai", "openai", "openai", model, Space::Pixels)?;
            if p.base_url.is_empty() {
                p.base_url = "https://api.openai.com/v1".into();
            }
            Ok(p)
        }
        "anthropic" => mk(Kind::Anthropic, "anthropic", "anthropic", "anthropic", model, Space::Pixels),
        "gemini" => {
            let model = model.strip_prefix("models/").unwrap_or(&model).to_string();
            let mut p = mk(Kind::Gemini, "gemini", "gemini", "gemini", model.clone(), Space::Norm1000)?;
            p.thinking = default_thinking(&model);
            Ok(p)
        }
        "openrouter" => {
            let space = model_space(&model);
            mk(Kind::OpenRouter, "openrouter", "openrouter", "openrouter", model, space)
        }
        _ => {
            let key_vendor = if config.has_key_envs(&vendor) { vendor.as_str() } else { "openai-compatible" };
            let space = model_space(&model);
            mk(Kind::Chat, key_vendor, &vendor, &vendor, model, space)
        }
    }
}

impl HttpProvider {
    /// The vendor's own headers; [`Http`] adds the content type.
    fn headers(&self) -> Result<Vec<(String, String)>, ProviderError> {
        let key = self.key.clone();
        Ok(match self.kind {
            Kind::Chat => {
                let mut h = Vec::new();
                if let Some(k) = key.filter(|k| !k.is_empty()) {
                    h.push(("authorization".to_string(), format!("Bearer {k}")));
                }
                h
            }
            Kind::OpenRouter => {
                let k = key
                    .filter(|k| !k.is_empty())
                    .ok_or_else(|| ProviderError::new("no OpenRouter API key (set OPENROUTER_API_KEY)"))?;
                vec![("authorization".into(), format!("Bearer {k}")), ("x-title".into(), "Freefall".into())]
            }
            Kind::Anthropic => {
                let k = key
                    .filter(|k| !k.is_empty())
                    .ok_or_else(|| ProviderError::new("no Anthropic API key (set ANTHROPIC_API_KEY)"))?;
                vec![("x-api-key".into(), k), ("anthropic-version".into(), ANTHROPIC_VERSION.into())]
            }
            Kind::Gemini => {
                let k =
                    key.filter(|k| !k.is_empty()).ok_or_else(|| ProviderError::new("no Gemini API key (set GEMINI_API_KEY)"))?;
                vec![("x-goog-api-key".into(), k)]
            }
            Kind::Responses => {
                let k =
                    key.filter(|k| !k.is_empty()).ok_or_else(|| ProviderError::new("no OpenAI API key (set OPENAI_API_KEY)"))?;
                vec![("authorization".into(), format!("Bearer {k}"))]
            }
        })
    }

    /// The request URL and body this provider would send.
    pub fn request(&self, messages: &[Message], images: &[&Frame], max_tokens: u32) -> (String, Value) {
        match self.kind {
            Kind::Chat => (
                format!("{}/chat/completions", self.base_url),
                openai_compatible_payload(&self.model, messages, images, max_tokens),
            ),
            Kind::OpenRouter => {
                let mut p = openrouter_payload(&self.model, messages, images, max_tokens);
                if let Some(id) = self.session_id.as_deref().filter(|s| !s.is_empty()) {
                    p["session_id"] = json!(take(id, 256));
                }
                (format!("{}/chat/completions", self.base_url), p)
            }
            Kind::Anthropic => {
                (format!("{}/messages", self.base_url), anthropic_payload(&self.model, messages, images, max_tokens))
            }
            Kind::Gemini => (
                format!("{}/models/{}:streamGenerateContent?alt=sse", self.base_url, self.model),
                gemini_payload(messages, images, max_tokens, self.thinking.as_ref()),
            ),
            Kind::Responses => (
                format!("{}/responses", self.base_url.trim_end_matches('/')),
                responses_payload(&self.model, messages, images, max_tokens),
            ),
        }
    }

    fn handle(&self, ev: &Map<String, Value>) -> Result<Vec<Step>, ProviderError> {
        match self.kind {
            Kind::Chat | Kind::OpenRouter => chat_event(&self.vendor, ev),
            Kind::Anthropic => anthropic_event(ev),
            Kind::Gemini => gemini_event(ev),
            Kind::Responses => responses_event(ev),
        }
    }

    fn once(
        &mut self,
        messages: &[Message],
        images: &[&Frame],
        max_tokens: u32,
        on_text: &mut dyn FnMut(&str) -> Flow,
        yielded: &mut bool,
    ) -> Result<(), ProviderError> {
        if self.kind == Kind::Chat && self.base_url.is_empty() {
            return Err(ProviderError::new(format!("no base URL for {}", self.vendor)));
        }
        let headers = self.headers()?;
        let headers: Vec<(&str, &str)> = headers.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        let (url, payload) = self.request(messages, images, max_tokens);
        self.timing = StreamTiming::default();
        let mut timing = StreamTiming::default();
        let mut done = false;
        let mut stopped = false;
        let http = self.http.clone();
        let result = {
            let timing = &mut timing;
            let mut on_event = |ev: Map<String, Value>| -> Result<Flow, ProviderError> {
                for step in self.handle(&ev)? {
                    match step {
                        Step::Text(t) => {
                            timing.mark_token();
                            *yielded = true;
                            if on_text(&t) == Flow::Stop {
                                stopped = true;
                                return Ok(Flow::Stop);
                            }
                        }
                        Step::InputTokens(n) => timing.input_tokens = n,
                        Step::OutputTokens(n) => timing.output_tokens = n,
                        Step::Truncated => timing.truncated = true,
                        Step::Done => {
                            done = true;
                            return Ok(Flow::Stop);
                        }
                    }
                }
                Ok(Flow::Continue)
            };
            // Headers are marked by the transport on a copy, then merged.
            let mut header_mark = StreamTiming::default();
            let r = http.sse_json(&url, &headers, &payload, Some(&mut header_mark), &mut on_event);
            timing.request_start = header_mark.request_start;
            timing.headers_at = header_mark.headers_at;
            r
        };
        self.timing = timing;
        let saw_done_marker = match result {
            Ok(d) => d,
            // The Responses adapter names only the status, never the body.
            Err(e) if self.kind == Kind::Responses && e.0.starts_with("HTTP ") => {
                let code = e.0[5..].split(' ').next().unwrap_or("").to_string();
                return Err(ProviderError::new(format!("OpenAI Responses: HTTP {code}")));
            }
            Err(e) => return Err(e),
        };
        if stopped {
            return Ok(());
        }
        match self.kind {
            Kind::Anthropic if !done => Err(ProviderError::new("Anthropic stream ended before message_stop")),
            Kind::Responses if !done && !saw_done_marker => Err(ProviderError::new("Responses stream ended prematurely")),
            _ => {
                self.timing.mark_done();
                Ok(())
            }
        }
    }
}

impl Provider for HttpProvider {
    fn name(&self) -> &str {
        &self.name
    }

    fn coordinate_space(&self) -> Space {
        self.space
    }

    fn timing(&self) -> &StreamTiming {
        &self.timing
    }

    fn stream(
        &mut self,
        messages: &[Message],
        images: &[&Frame],
        max_tokens: u32,
        on_text: &mut dyn FnMut(&str) -> Flow,
    ) -> Result<(), ProviderError> {
        loop {
            let mut yielded = false;
            match self.once(messages, images, max_tokens, on_text, &mut yielded) {
                // Some Gemini models reject a thinking setting with HTTP 400: drop it once and retry.
                Err(e) if self.kind == Kind::Gemini && self.thinking.is_some() && !yielded && e.0.contains("HTTP 400") => {
                    self.thinking = None;
                }
                // No host serves this model with zero retention: say which setting does that.
                Err(e) if self.kind == Kind::OpenRouter && (e.0.contains("404") || e.0.contains("No endpoints")) => {
                    return Err(ProviderError(e.0 + NO_HOST_HINT));
                }
                other => return other,
            }
        }
    }
}
