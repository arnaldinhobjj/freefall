# Changelog

Notable changes to Freefall, newest first. Each entry links the pull request
with the details. Versions follow [Semantic Versioning](https://semver.org/);
until 1.0, a minor version may change behaviour.

## Unreleased

### Learning
- Freefall learns from its own tasks on this computer: earlier requests that
  worked (few-shot examples), controls that worked per app, and steps that
  keep failing become hints for the planner. Never past the safety gate;
  off under zero retention; `freefall learn` shows it, `--reset` forgets it.

### Safety
- Home-folder names are compared without case (Mac disks ignore case), and
  `~/.aws`, `~/.kube`, `~/.docker`, `~/.netrc` and `~/.git-credentials` are
  never deletable.
- The run log records which safety rule fired next to each verdict.
- Full access may delete only files the AI itself created; Default mode reads
  each request back and waits for a yes, quick commands excepted (#4, #5).
- Brain token auth, a confirmation before typing into a terminal (#1).

### Speed
- The remote risk check runs only when offline checks flag an action; warm
  connections, click by name, streamed speech-to-text (#2).
- The planner is warmed while you talk, OpenRouter picks its fastest host,
  the first screenshot is smaller (#6).

### Features
- Run fully local: local speech-to-text and Qwen3-VL (#9).
- Spoken yes and no in French and German ("oui", "non", "ja", "nein").

### Rust
- The brain's core logic, providers, voice and server helpers are ported to
  Rust in `clients/brain` with parity tests against Python (#3, #7).
- The Windows and Linux client core releases held keys and buttons on every
  stop, waits when told to wait, scrolls the right way, reads command lines as
  loosely as the brain does, and in Private mode never acts outside the
  target's windows or on a process that took over its pid.
- Linux: password fields of Qt and GTK 4 apps are recognised. Windows:
  `delete` is the Delete key and a typed line break presses Return.
- The Rust safety gate has the plan and app rules it lacked. Model calls never
  follow redirects, which could have carried the API key to another host.

### Project
- Windows brain tests pass and block CI; mypy checks every module (#8).
- ruff and mypy in CI, hash-checked lock files, a CI matrix, run logs in
  `~/.freefall/runs` (#1).
- The website, README FAQ and `llms.txt` point at this repository and
  describe the Windows and Linux clients.

## 0.1.0

First release of Freefall: an open-source, model-agnostic voice and screen
agent for macOS.
