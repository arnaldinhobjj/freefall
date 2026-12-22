//! Scrub credentials from text before it is shown or logged. Port of
//! `redact.py`.
//!
//! Replaces every configured key value (the env vars the brain reads keys
//! from) and common token shapes with `[redacted]`, and keeps the rest
//! (status codes, error types, plain messages) so errors stay useful.

use std::collections::BTreeSet;
use std::sync::{LazyLock, Mutex};

use fancy_regex::{Regex, RegexBuilder};

use crate::decide::word_view;

pub const MARK: &str = "[redacted]";

/// Env vars that hold provider keys (`config.DEFAULT_KEY_ENVS`).
pub const DEFAULT_KEY_ENVS: &[(&str, &[&str])] = &[
    ("openai", &["OPENAI_API_KEY"]),
    ("anthropic", &["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"]),
    ("gemini", &["GEMINI_API_KEY", "GOOGLE_API_KEY"]),
    ("openrouter", &["OPENROUTER_API_KEY"]),
    ("openai-compatible", &["OPENAI_COMPATIBLE_API_KEY"]),
    ("deepgram", &["DEEPGRAM_API_KEY"]),
    ("typesafe", &["TYPESAFE_API_KEY"]),
    ("dashscope", &["DASHSCOPE_API_KEY"]),
    ("dexter", &["FREEFALL_DEXTER_KEY"]),
];

const SECRET_SUFFIXES: &[&str] = &["_API_KEY", "_KEY", "_TOKEN", "_SECRET"];
/// Shorter values are not keys and would scrub ordinary words.
pub const MIN_SECRET_LEN: usize = 8;

const AUTH_SCHEMES: &str =
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)";

static EXTRA_ENVS: LazyLock<Mutex<BTreeSet<String>>> = LazyLock::new(|| Mutex::new(BTreeSet::new()));

static PATTERNS: LazyLock<Vec<(Regex, String)>> = LazyLock::new(|| {
    let m = MARK;
    // Python's `re` has no backtracking limit; the default one is reached by
    // about a megabyte of ordinary text.
    let p = |s: &str| RegexBuilder::new(s).backtrack_limit(usize::MAX).build().expect("valid pattern");
    vec![
        // Authorization: Bearer <token>, Basic <token>
        (p(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}"), format!("${{1}} {m}")),
        // Authorization: <scheme> <token>: scrub the token, keep the scheme word.
        (p(&format!(r#"(?i)(authorization"?\s*[:=]\s*"?{AUTH_SCHEMES}\s+)[^\s"',;&}}]{{6,}}"#)), format!("${{1}}{m}")),
        // Authorization: a scheme not listed above: nothing of the value survives.
        (
            p(&format!(r#"(?i)(authorization"?\s*[:=]\s*"?)(?!\s*(?:(?:Bearer|Basic)|{AUTH_SCHEMES})\b)[^\r\n"']+"#)),
            format!("${{1}}{m}"),
        ),
        // ?key=... &api_key=... &access_token=...
        (p(r#"(?i)([?&;](?:key|api[_-]?key|apikey|access[_-]?token|token|secret)=)[^&\s"'<>]+"#), format!("${{1}}{m}")),
        // api-key: ..., x-api-key=..., "api_key": "...", Authorization: <raw token>
        (
            p(&format!(
                r#"(?i)((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|authorization)"?\s*[:=]\s*"?)(?!Bearer\b|Basic\b|{AUTH_SCHEMES}\b)[^\s"',;&}}]{{6,}}"#
            )),
            format!("${{1}}{m}"),
        ),
        // sk-..., sk-or-v1-..., sk-ant-...
        (p(r"\bsk-[A-Za-z0-9_\-]{8,}"), m.to_string()),
        // Google API keys
        (p(r"\bAIza[0-9A-Za-z_\-]{30,}"), m.to_string()),
        // JWTs
        (p(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), m.to_string()),
    ]
});

/// Treat env var `name` as holding a secret from now on.
pub fn remember_env(name: &str) {
    if !name.is_empty() {
        EXTRA_ENVS.lock().unwrap_or_else(|e| e.into_inner()).insert(name.to_string());
    }
}

fn secret_env_names(env: &[(String, String)]) -> BTreeSet<String> {
    let mut names: BTreeSet<String> = DEFAULT_KEY_ENVS.iter().flat_map(|(_, v)| v.iter().map(|s| s.to_string())).collect();
    names.extend(EXTRA_ENVS.lock().unwrap_or_else(|e| e.into_inner()).iter().cloned());
    names.extend(env.iter().map(|(k, _)| k).filter(|k| SECRET_SUFFIXES.iter().any(|s| k.to_uppercase().ends_with(s))).cloned());
    names
}

fn by_length_desc(values: BTreeSet<String>) -> Vec<String> {
    let mut v: Vec<String> = values.into_iter().collect();
    v.sort_by_key(|s| std::cmp::Reverse(s.chars().count()));
    v
}

/// Values of every key env var set in `env`, longest first.
pub fn configured_secrets_in(env: &[(String, String)]) -> Vec<String> {
    let names = secret_env_names(env);
    let values: BTreeSet<String> =
        env.iter().filter(|(k, v)| names.contains(k) && v.chars().count() >= MIN_SECRET_LEN).map(|(_, v)| v.clone()).collect();
    by_length_desc(values)
}

/// Values of every key env var that is set in this process, longest first.
pub fn configured_secrets() -> Vec<String> {
    // Not `vars()`: it panics when any variable is not valid Unicode.
    let env = std::env::vars_os().map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()));
    configured_secrets_in(&env.collect::<Vec<_>>())
}

/// Python's `pattern.sub(repl, text)`. If the regex engine gives up, the
/// text it did not get to is scrubbed as a whole.
fn sub(pattern: &Regex, repl: &str, text: &str) -> String {
    let view = word_view(text); // same byte offsets as `text`
    let mut out = String::with_capacity(text.len());
    let mut done = 0;
    for m in pattern.captures_iter(view.as_ref()) {
        let Ok(m) = m else { return out + MARK };
        let all = m.get(0).expect("group 0 is the match");
        out += &text[done..all.start()];
        let kept = m.get(1).map_or("", |g| &text[g.start()..g.end()]);
        out += &repl.replace("${1}", kept);
        done = all.end();
    }
    out + &text[done..]
}

/// `text` with the process's key values, `extra` values and token shapes scrubbed.
pub fn redact(text: &str, extra: &[&str]) -> String {
    redact_with(text, &configured_secrets(), extra)
}

/// `redact` with the secret values given (for tests and callers that cache them).
pub fn redact_with(text: &str, secrets: &[String], extra: &[&str]) -> String {
    if text.is_empty() {
        return String::new();
    }
    // Longest first across both sources: replacing a short prefix value
    // first would leave the tail of a longer secret visible.
    let mut all: BTreeSet<String> = secrets.iter().cloned().collect();
    all.extend(extra.iter().filter(|v| v.chars().count() >= MIN_SECRET_LEN).map(|v| v.to_string()));
    let mut out = text.to_string();
    for value in by_length_desc(all) {
        if out.contains(&value) {
            out = out.replace(&value, MARK);
        }
    }
    for (pattern, repl) in PATTERNS.iter() {
        out = sub(pattern, repl, &out);
    }
    out
}
