# freefall-brain-core

Rust port of the Python brain, stages 1 and 2. Python still runs
the app; this crate is the base the Rust brain grows from, module by module.

| Rust module | Python source |
|---|---|
| `keys` | `act/keys.py` |
| `commands` | `commands.py` (grammar, streaming parser, 0-1000 grid) |
| `elements` | `elements.py` (table validation and prompt lines) |
| `decide` | `decide/base.py`, `decide/local.py` |
| `safety` | `safety/gate.py`, `safety/plan.py`, `safety/killswitch.py` |
| `redact` | `redact.py` |
| `instant` | `instant.py` |
| `mapping` | `act/mapping.py`, geometry in `types.py` |
| `clock` | `clock.py` |
| `providers` | `providers/` base, `_http`, OpenAI-compatible (Ollama, LM Studio, vLLM), OpenRouter, Anthropic, Gemini, OpenAI Responses; provider parts of `config.py` |
| `voice` | `audio/vad.py`, batch STT in `audio/stt.py` (OpenAI-style, Gemini, fake), `is_yes` |
| `server` | client handshake (bearer token, nonce proof), control token, command target, `scripted`, `_point` |

Not ported yet: the WebSocket hub and session with the planner loop
(`brain/loop.py`, `server/session.py`), remote deciders, streamed (Realtime)
STT and live voice agents, the ChatGPT/Codex and Gemini computer-use
providers, capture and privacy image checks, the CLI, and macOS input.

Model HTTP is blocking (`ureq` with rustls and ring), pooled with a 2-minute
keep-alive. Loopback hosts skip environment proxies; `SSL_CERT_FILE`, when
set, replaces the built-in Mozilla roots, as it does for httpx.
`cargo run -p freefall-brain-core --example live_check -- gemini:<model>`
streams one reply from a real endpoint.

## Parity with Python

`tests/golden.rs` (stage 1) and `tests/golden2.rs` (stage 2) replay cases
recorded from the Python code. Stage 1 has about 27,000 cases recorded from the Python code
(`fixtures/golden.json`) and fails on any difference: parsed commands and
rejection messages, safety verdicts on macOS and Windows rules, redaction,
instant commands, element tables, coordinate mapping and clocks. Stage 2
(`fixtures/golden2.json`) covers request bodies for every ported vendor,
whole streamed replies (served from a local socket, including errors, split
JSON, CRLF and missing `[DONE]`), error-body scrubbing, base URL checks, the
VAD on generated audio, WAV bytes, and the server handshake. Inputs are
hand-picked edge cases plus every string literal in `tests/*.py`.

After changing a ported Python module, re-record and re-test:

    make brain-golden
    cargo test --locked --manifest-path clients/Cargo.toml -p freefall-brain-core

## Differences from Python

- The safety gate is synchronous: `assess(&self)` can run on several threads
  at once, `finalize(&mut self)` runs in command order. A remote decider plugs
  in through the `Decider` trait and must honour its timeout.
- Platform rules take a `Platform` value instead of reading `sys.platform`, so
  both rule sets are tested on any machine.
- `str.isprintable()` treats unassigned code points as printable.
- Providers and STT are blocking and take an `on_text` callback instead of
  being async generators; returning `Flow::Stop` ends the request.
- `is_yes` declines a few odd inputs Python approves, such as "ok" with an
  invisible joiner attached; it never approves one Python declines.
- Any 3xx answer from a model or STT endpoint is an error.
- In Full access the gate still asks where Python lifts the question.
- `FREEFALL_OFFLINE`, `openrouter_sort` and `openrouter_privacy` are not read:
  OpenRouter requests always use `latency` and `zdr`.
- STT error messages are scrubbed of keys like provider errors (Python's
  OpenAI transcriber printed the raw body).
