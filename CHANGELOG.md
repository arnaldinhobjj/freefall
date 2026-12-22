# Changelog

Notable changes to Freefall, newest first. Each entry links the pull request
with the details. Versions follow [Semantic Versioning](https://semver.org/);
until 1.0, a minor version may change behaviour.

## Unreleased

### Closer to a real assistant (#51)
- "Wait, don't send that, change the title first" holds the send, with or
  without the name, typed or spoken, and the task goes on with the change.
- Answer an approval card by typing or saying it: a plain no declines; only a
  clear yes approves, and by voice it must also say Freefall's name or name the
  send ("yes, post it").
- After "don't post it yet" or a held send, nothing is sent by any route (button,
  click, Return, line break) until you ask for it or approve the card, also in
  the next tasks.
- "Is that under budget?" right after a task, "write that in red" and a question
  for an assistant in the middle of a task are understood without the name.
- The same text is never typed or sent twice because a page loads slowly.
- A "yes" to the saved-address question at a checkout still gets the payment
  card. The card quotes the cost Freefall read.
- Take the mouse and Freefall pauses, then carries on. A failed step is
  planned again instead of ending the task, and long tasks have more room.
- Notes and marks stay until you clear them, close them with the X, or scroll,
  move or cover their window (`notes_stay`). New: freehand lines and panels.
- "How do I export?" is shown on screen in every mode, not done for you.
- The microphone has a mute button and ⌘D while Live stays on; "turn Live off"
  works by voice; Live says once an hour that it still listens.
- Live never plays the cloud model's voice; its words show in the bubble.
- Approval cards show the real time left. The overlay never takes the keyboard:
  Return and Esc no longer answer a card.
- Settings: edit your custom instructions; Countdown and Careful now work.

### Bug fixes in the brain (#53)
- Commands: a reply cut off by the token limit no longer runs its half-written
  last line; "close all tabs" and "open google.com" are no longer taken for
  app names; fields and buttons without a name work on Windows and Linux.
- Voice: "ok, hold on" or "yes, but the other one" no longer counts as a yes;
  "stop" also stops a request still being judged; a failed send no longer
  leaves Live on but deaf.
- Session: text typed during an instant command is no longer lost; turning
  Live off stops the task it started; an agent that disconnects mid-act no
  longer leaves its other lines running.
- Safety: more ways around the delete and payment questions are closed (held
  keys, edited lines, a background terminal). A project's `freefall.toml` can
  only tighten your app and privacy limits, and its `data_dir` is ignored.
- Settings: a mistyped on/off value is now an error instead of silently off.
- Providers: refused, blocked or non-model answers are clear errors; the
  connection is reused between turns; an API key never shows in an error.
- Learning and instructions: "delete my instructions.docx" no longer wipes
  your saved instructions; a damaged file no longer stops lessons.

### Hands free and the app
- Freefall is silent by default and never speaks while Live listens, so it
  cannot hear itself and repeat a step; its words show in the bubble (#32, #38).
- Hands free starts acting while you are still talking, says how each task
  ended, and never starts a task on its name alone (#25, #30, #36, #44).
- Live starts with any model as the decider; the log says how each step ran (#39).
- "Make your notes bigger" or "use green" restyles the overlay and is kept (#29, #41).
- The app is a cloud pinned to the top centre of the screen; ⌃⌥Space starts
  or ends a session, Esc twice stops (#26, #33, #40).
- Freefall's pointer no longer follows your mouse; a pointer speed setting
  picks slow, normal, fast or instant flights (#31, #35).
- Background mode: an opened app comes forward, a field is replaced rather
  than typed into twice, and retrying a failed step is not a runaway (#37, #42, #43).

### Learning
- Freefall learns from its own tasks on this computer: earlier requests that
  worked (few-shot examples), controls that worked per app, and steps that
  keep failing become hints for the planner. Never past the safety gate;
  off under zero retention; `freefall learn` shows it, `--reset` forgets it.

### Safety
- Full access asks before typed shell text deletes or moves files (`rm -r`,
  `find -exec rm`, `mv`, `git clean -f`, AppleScript delete), also in code
  editors' built-in terminals and Script Editor, and when one command is
  typed in pieces. Only `rm -rf` used to be stopped.
- Logs and what Freefall says or shows hide GitHub, GitLab, Hugging Face,
  Slack, AWS and Stripe keys, private key blocks, and codes read out as
  "your code is 482917".
- `freefall serve` refuses a host other computers can reach unless
  `FREEFALL_BRAIN_TOKEN` is set.
- What Freefall says and shows is checked for keys, passwords and injected
  orders (#27). Full access pauses a few seconds before a send or delete (#28).
- The uninstall test never touches the real Keychain, preferences or privacy
  grants (#34).
- Home-folder names are compared without case (Mac disks ignore case), and
  `~/.aws`, `~/.kube`, `~/.docker`, `~/.netrc` and `~/.git-credentials` are
  never deletable.
- The run log records which safety rule fired next to each verdict.
- Full access may delete only files the AI itself created; Default mode reads
  each request back and waits for a yes, quick commands excepted (#4, #5).
- Brain token auth, a confirmation before typing into a terminal (#1).

### Speed
- Quicker first action: planner turns reuse one connection per model host,
  hands free the sentence is transcribed during the pause that ends it, and
  speech opens the connections. `python -m freefall.bench_first_action`
  measures the path against simulated models; the run log's `first_action`
  event says which stage the wait was in.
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
