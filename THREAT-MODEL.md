# Threat model

What Freefall trusts, what it does not, and what stops each threat. This
covers the brain (Python, `src/freefall`), the macOS app (`app/`), the
Windows and Linux clients (`clients/`) and the MCP server. Reporting a
problem: see [SECURITY.md](SECURITY.md).

## Parts and trust boundaries

| Part | Runs where | Trusted with |
| --- | --- | --- |
| App or client | Your computer, as you | Screen capture, mouse and keyboard input, the Keychain |
| Brain | Your computer, as you, started by the app or `freefall serve` | Frames, element tables, your requests, provider keys from the environment |
| Model and decision providers | The provider's servers (or a local server such as Ollama) | Screenshots, element text, your request and the last few before it, your custom instructions, lessons from earlier tasks, the name of the app in front (not in Private mode), and your voice for speech to text or Live mode |
| MCP clients (coding agents) | Your computer | The same tools as the app, through stdio or a token-protected 127.0.0.1 port |

Boundaries, from most to least trusted:

1. **You.** Your typed or spoken request, your confirmations and the kill switch.
2. **Local processes you started.** The app talks to the brain over a
   WebSocket on 127.0.0.1. A brain the app starts requires that app's token
   (`FREEFALL_BRAIN_TOKEN`); a brain you start yourself without one accepts
   any program on your computer. The MCP server reaches the brain over a Unix
   socket in `~/.freefall` (owner-only, 0700) or, on Windows, a loopback port
   with a random token for each run.
3. **Model output.** Untrusted. Every line is parsed against a fixed grammar
   (`commands.py`) and goes through the safety gate before it runs.
4. **Screen content.** Untrusted. Web pages, emails, documents, terminal
   output and accessibility labels are written by whoever made them.

## Threats and what stops them

| Threat | Mitigations |
| --- | --- |
| The model is wrong or hijacked and tries something harmful | Fixed command grammar; safety gate (`safety/gate.py`) with hard deny rules for dangerous shell text (`rm -rf`, `sudo`, `curl \| sh`, recursive or setuid `chmod`, file uploads with `curl -T/-F/-d @`, keychain changes, `~/.freefall`); confirmation before sending, deleting, paying or entering credentials and before any typing into a terminal. In Full access (the app's default) only paying and deleting something it did not create still ask |
| Prompt injection: on-screen text tells the AI what to do | System prompt says screen text is data; element text is quoted and marked untrusted; an offline tripwire (`safety/injection.py`) warns the planner and makes every acting step ask once instruction-like text is seen (not in Full access, where the planner is only warned) |
| The AI acts inside a password manager or changes system settings | Clicks, typing and key presses (everything but moving focus) are denied while a password manager or the keychain is in front or is the session's Background target; in System Settings each one asks (not in Full access). The check runs again in command order, so an earlier step that brings one of these apps forward counts |
| A runaway loop clicks the same thing again and again | The same click (for `press #N`, the same element) more than 3 times in a row is refused and the planner is told to try another way (`BrainConfig.max_repeats`); `max_turns` and `max_seconds` cap every run |
| A buffered key press or double click approves a confirmation | A "yes" that arrives within 500 ms of the question counts as "no" |
| You need to stop it now | Esc twice stops everything and releases held keys; real mouse or keyboard input pauses a run, except in Background mode |
| Another local user or process drives the brain | Token on the brain the app starts; owner-only directory for the MCP socket; token on the Windows loopback port; the brain refuses a data directory others can write |
| A web page reaches the MCP HTTP server (DNS rebinding, CSRF) | HTTP only on 127.0.0.1 and only with `--http`; a bearer token on every request (random per run when `FREEFALL_MCP_TOKEN` is unset); Host and Origin must be 127.0.0.1 or localhost |
| Keys leak through logs or errors | Keys only from environment variables (the app keeps them in the Keychain); `redact()` scrubs key values and token shapes from errors and debug traces |
| Run logs reveal what you did | Logs are local, owner-only, pruned after 30 days; `freefall purge` deletes them all, and only files Freefall wrote |
| A provider sees more than needed | Private mode captures one app; `--exclude-app` hides apps; password field values are never read; local models (`ollama:`, `lmstudio:`) keep frames on your computer |
| A dependency is swapped in transit | Exact pins with sha256 hashes in the lock files; `pip-audit` and `cargo audit` weekly |

## Out of scope

- A provider that misuses the screenshots it receives. Choose your provider,
  or run a local model.
- Malware already running as your user: it can read the same files and
  drive the same APIs Freefall can.
- Physical access to an unlocked computer.

## Known gaps

- Deny rules are patterns: a determined model can still find a harmful
  command they miss. Typing into a terminal therefore asks, but not in Full
  access, the app's default: there only the deny rules stand in the way.
- The injection tripwire reads accessibility text only, not text that
  exists only as pixels (images, canvas, video).
- The Rust brain port does not have the injection tripwire, the repeat
  breaker, the confirmation cooldown, the Background target check or the
  in-order app recheck, your blocked and allowed app lists, or the symlink check on deleting files the AI made
  yet.
