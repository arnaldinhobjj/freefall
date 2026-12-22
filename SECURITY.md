# Security

Freefall can see your screen and, in `--live` mode, control your mouse and keyboard. Treat it like any tool with those powers.

## Reporting a vulnerability

Please report privately to the maintainers (open a private security advisory on the repository once it is public). Do not open a public issue for vulnerabilities. We aim to reply within 7 days.

## What the project guarantees

- **Disclosure first.** The app streams the whole screen to the model you pick by default and says so on one screen, accepted once, before any frame is sent; the Freefall bar shows what is sent and to whom while it runs. Private mode sends one app only. The command line injects nothing unless you pass `--live` and confirm at the prompt.
- **Kill switch.** Esc twice within 1 s stops the run and releases held keys. Real mouse or keyboard input pauses the agent, except in Background mode, where you keep working in other apps. `--live` and the app's Drive mode refuse to start if the listen-only input tap cannot be installed.
- **Confirmation for irreversible actions.** Sending a message or email, deleting, purchases and payments, and entering credentials ask first on the command line and in the app's Default permissions (the user can turn confirmations off). In Full access, the app's default, only paying or buying and deleting something Freefall did not create ask; before a send it only waits 3 seconds so you can cancel. See [SAFETY.md](SAFETY.md#permission-modes).
- **Passwords stay out.** Password and secure text field values are never read or sent.
- **No remote telemetry.** Timing logs are local JSONL files under `~/.freefall/runs` (owner-only, deleted after 30 days by default). Nothing is sent anywhere except the model and decision providers you configure.
- **No keys in files.** Keys are read from environment variables at call time; the app keeps the ones you paste in your login Keychain. Config files only name the variable. Logs record variable names, never values. Provider error messages are reduced to the error text.
- **Pinned, hash-checked dependencies.** Exact versions in `pyproject.toml`; `requirements.lock` (used by `make app`) and `requirements-dev.lock` (CI) add the sha256 of every file, so a swapped package fails the install. `make lock` rewrites them, and a test fails when they disagree with `pyproject.toml`.

## What you should know

- Screenshots of your screen are sent to the model provider you choose, and to the decision provider for risk and verification checks. Use a local server (`ollama:`, `lmstudio:`) if that is not acceptable.
- `~/.freefall/runs/*.jsonl` contains the prompts and model output; typed text is replaced by its length and keys by `[redacted]`. Keep it private, or turn on zero retention (see [DATA-RETENTION.md](DATA-RETENTION.md)). Logs from older versions may still be in a `runs/` folder wherever you ran Freefall.
- Exclude apps from capture with `--exclude-app <bundle id>` (for example a password manager).
- Grant Screen Recording, Accessibility and Input Monitoring only to Freefall.app, or to the terminal you run it from.

See [THREAT-MODEL.md](THREAT-MODEL.md) for the trust boundaries and what stops each threat.
