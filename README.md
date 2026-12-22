<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-logo-light.png">
    <img src="assets/freefall-logo-light.png" alt="Freefall" width="320">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/arnaldinhobjj/freefall/actions/workflows/ci.yml"><img src="https://github.com/arnaldinhobjj/freefall/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/macOS-14%2B-black?logo=apple" alt="macOS 14 or later">
</p>

<p align="center"><b>The #1 open-source alternative to OpenAI Skydive. Talk, it clicks.</b></p>

<p align="center">
  <img src="assets/freefall-hook-talk-small.gif" alt="Freefall in motion: you say what you want, and the Freefall companion flies to the right spot on screen and does it." width="420">
</p>

Freefall is a voice and screen agent for macOS that works with any model: OpenAI, Anthropic, Google Gemini, OpenRouter or a model running on your own machine. It streams your screen and your voice, starts acting while you are still talking, and hands quick judgments to a fast decision model so the big model only plans.

## Try it in 60 seconds

You need macOS 14 or later, the Command Line Tools (`xcode-select --install`, no Xcode) and Python 3.11+ or [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/arnaldinhobjj/freefall && cd freefall
make app                      # Python brain in .venv + Freefall.app, one command
open app/build/Freefall.app
```

The app starts its own brain. Onboarding asks for three permissions, lets you pick a model and paste its key (saved in your login Keychain), tells you plainly what it will send and to whom (see [What leaves your computer](#what-leaves-your-computer)), then runs a **dry run**: Freefall plans steps on your real screen and shows where it would act, and clicks nothing. No key yet? Pick **Demo**, a scripted model that needs no key and no network.

**Download instead of building** (from the first tagged release on): a signed and notarized `Freefall-<version>.dmg` on the [Releases](https://github.com/arnaldinhobjj/freefall/releases) page, or `brew install --cask arnaldinhobjj/freefall/freefall`. That app carries its own Python brain, so it needs no clone, Command Line Tools or Python, and it updates itself (Sparkle, signed updates). How releases are built: [app/RELEASING.md](app/RELEASING.md).

Terminal only, no app:

```bash
make demo                     # scripted dry run, no key needed
make doctor                   # what is missing, and how to fix it, in plain words
```

## How it works

<p align="center">
  <img src="assets/freefall-feature-how-it-works.png" alt="How Freefall works: the screen stream and voice feed a planner model that writes one command per line, a fast decision model answers quick questions, each line passes a safety gate and goes to the executor on your Mac, and fresh frames flow back. Esc twice stops everything; touching the mouse or keyboard pauses it.">
</p>

```mermaid
flowchart LR
    S[Screen stream<br/>change-gated, timestamped] --> P
    V[Voice<br/>partial transcripts] --> D
    D{Decision model<br/>for me? done? risky?} --> P
    P[Planner model<br/>one command per line] -->|each line as it is written| G
    D --> G
    G[Safety gate<br/>rules, risk, confirmation] --> E[Executor<br/>mouse and keyboard]
    E --> M[Your Mac]
    M -->|fresh frames| S
    U[You: Esc twice,<br/>mouse or keyboard] -.->|stop or pause| E
```

### How the parts fit

One Python brain plans and checks every action; each client captures the screen, reads accessibility and acts on its own OS. They all speak one WebSocket protocol ([`protocol/`](protocol/README.md)).

```mermaid
flowchart LR
    subgraph Clients
        A[macOS app<br/>Swift, app/]
        W[Windows client<br/>Rust, clients/windows]
        L[Linux client<br/>Rust, clients/linux]
    end
    A <-->|ws://127.0.0.1:8765/v1/session| B
    W <-->|same protocol| B
    L <-->|same protocol| B
    B[Brain<br/>Python, src/freefall<br/>planner, safety gate, voice] <-->|HTTPS| M[Model providers<br/>or a local model]
    X[Other agents<br/>Claude Code, Codex, Cursor] -->|MCP, stdio or HTTP| C[freefall mcp<br/>brain tools; the app acts] --> B
```

## Features

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-readme-hero-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-readme-hero-light.png">
    <img src="assets/freefall-readme-hero-light.png" alt="Talk, it clicks. A spoken request, &quot;Find Jev in Directory&quot;, and the Freefall cursor moving to the search field of a contacts app on a Mac.">
  </picture>
</p>

- **Native macOS app.** It lives in the MacBook notch (no Dock icon, no menu bar item, no floating window) with push to talk (hold ⌃Space), an on-screen companion that shows where it is about to act, and four input modes: Dry-run, Background (works inside another app while your pointer stays put), Drive, and Guide (explains, points and draws, never acts). See [The macOS app](#the-macos-app).
- **Spoken replies (off by default).** Replies show in Freefall's bubble. Turn on Settings > Voice > Speak replies to hear them too, on your Mac with no key and no network (an OpenAI voice is optional; ⌃Space or Esc stops it at once). Even then Freefall stays quiet while Live listens, so the microphone never takes its voice for a new request.
- **Any model.** One `vendor:model` string picks the planner: OpenAI, Anthropic, Gemini, OpenRouter, Ollama, LM Studio, vLLM or any OpenAI-compatible server. Or your ChatGPT plan, with no API key, through the Codex CLI you already signed in with, or your Claude plan through Claude Code. No vendor SDKs; every adapter is a thin HTTP client.
- **Continuous screen.** ScreenCaptureKit capture that only sends changed frames, downscaled and timestamped. Retina and multi-display aware. Hide any app from capture with `--exclude-app <bundle id>`.
- **Voice in.** Live microphone or a WAV file. Partial transcripts are checked while you speak, and the agent starts as soon as the request is complete. In the app, push-to-talk audio streams to OpenAI realtime transcription while you hold ⌃Space (`stt_stream`, needs an OpenAI key), so the request is ready right after you let go; if that fails, the whole clip goes to `stt` as before.
- **Steer it while it works.** Say or type a change during a task ("no, the second one", "also cc Maria", "use Safari instead") and the running task takes it, keeping what it has done so far. Typed or push-to-talk input during a task is always a follow-up; hands free, a sentence that reads as a new request still replaces the task. "Stop" stops.
- **Custom instructions.** Tell it once how you like things done and it keeps that for every later request: "remember that I prefer Apple Mail over Gmail", "from now on save exports to the Reports folder", "always reply in Portuguese". "What are your instructions" shows them, "forget that…" or "forget your instructions" removes them. They live in `~/.freefall/instructions.md`, one per line, which you can also edit by hand. They never loosen the safety checks. A cloud live model gets them too.
- **Instant commands, no model.** "Scroll down", "next tab", "zoom in", "press cmd+t", "click", "type hello", "open Safari", and "again" or "a little more" after a scroll run in about a millisecond with no model call and no key, through the same safety gate and mode as everything else. Anything else goes to the model. See [Command grammar](#command-grammar).
- **Commands run as they stream.** The planner writes one command per line (`click`, `type`, `press`, `drag`, `scroll`, ...) and each line runs the moment it is complete.
- **Fast decision model.** Bounded questions (is this speech for me, is the step done, is this action risky, is the plan stale) go to a typed decision backend: OpenAI Decisions, structured output from any provider, TypeSafe, or an offline heuristic.
- **Realtime and computer-use models.** OpenAI Realtime, Gemini Live and Gemini Computer Use are supported providers.
- **Live mode (preview).** An always-on voice and screen session: one realtime model hears you, watches the screen and acts through tools while you talk. See [Live mode](#live-mode-preview).
- **Six clocks.** Every action logs observation, transport, inference, dispatch, app response and feedback time to local JSONL. `freefall replay` prints the table; `freefall stats` gives p50, p95 and p99 for each clock across all your runs, plus token totals; `freefall bench` measures capture and provider latency. `latency = "fast"` in the config sends smaller screenshots for a quicker first action, `"accurate"` larger, sharper ones (`"balanced"` is the default).
- **MCP server.** `freefall mcp` lets other agents (Claude Code, Codex, Cursor) watch the screen, start tasks and send commands through the same safety gate. See [Use it from other agents](#use-it-from-other-agents-mcp).
- **Brain server.** `freefall serve` runs the planner, decision model, safety gate and task list behind a local WebSocket. The macOS app streams frames and audio to it.
- **Out of your way.** The app acts in Background mode by default and, in Full access (its default), asks only before paying or deleting something it did not create. Choose Default permissions to be asked before sending and entering passwords too. Esc twice stops everything. The command line stays dry-run unless you pass `--live`. See [Safety](#safety).

## Command line

`make app` (or `make brain-only` to skip the app) puts the `freefall` command in `.venv`. To install by hand instead:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock   # pinned and hash-checked
pip install --no-deps -e .                              # the brain itself
pip install sounddevice==0.5.6                          # optional: the microphone
```

Grant Screen Recording, Accessibility and Input Monitoring to the terminal you run it from, then check your setup. `doctor` shows permissions, which API keys it can see (names only, never values), the selected model and whether its key is available (here, and in the app), and which models answer, then lists what to fix in plain words, with the exact System Settings page to open:

```bash
freefall doctor
```

Dry run on your real screen. It prints the commands and the OS events they would cause, and injects nothing:

```bash
export OPENROUTER_API_KEY=...       # and OPENAI_API_KEY for the decision model
freefall run --dry-run --text "search for Jev in the browser" \
  --provider openrouter:anthropic/claude-haiku-5.5 --decider openai:gpt-6-luna
```

When the dry run looks right, go live. Freefall asks you to confirm first. Press **Esc twice** within one second to stop everything; touching the mouse or keyboard pauses the agent.

```bash
freefall run --live --text "search for Jev in the browser" \
  --provider openrouter:anthropic/claude-haiku-5.5 --decider openai:gpt-6-luna
```

Talk instead of typing:

```bash
freefall run --voice --provider gemini:gemini-3.1-flash-lite           # microphone
freefall run --voice-file hello.wav --provider gemini:gemini-3.1-flash-lite
freefall replay                                                        # timing table of the last run
```

## Live mode (preview)

Live mode is hands free: you turn it on once and then just talk. It is separate from the `--live` flag, which only turns off dry-run. There are two kinds. After an hour, and every hour after that, it reminds you that it is still listening (`live_reminder_min`, 0 turns that off).

**Local Live (default).** `live_provider = "local"`. The microphone stays open and a detector on the Mac listens. What it hears as speech goes to your speech-to-text and your planner, which are cloud services by default; nothing leaves the Mac for listening only if both are local:

1. a voice detector on the Mac cuts what it hears into sentences (it waits about 0.7 s of quiet, so a breath mid-sentence does not cut you off);
2. each sentence goes to your speech-to-text (`stt`: OpenAI by default, which needs a key; on the Mac with for example `ollama:gemma4:e2b` or `openai-compatible:gemma4:e2b`);
3. a short yes/no question to a text model decides whether you were talking to Freefall or to someone else (a call, a person in the room, a video). By default that model is the planner itself, so no second large model is loaded; set `live_listen_model` to use another one. Saying "Freefall" in the sentence always counts as talking to it;
4. a request meant for Freefall runs exactly like push to talk: read back or announced per the permission mode, instant commands, then the planner on the newest screen frame.

While a task runs, "stop" or "cancel" stops it, and a sentence that says "Freefall" changes it or, if it reads as a new request, replaces it. Anything else you say is ignored until the task ends. "Yes" or "no" answers a read-back. Freefall does not speak while Live listens: what it would say (the read-back, the announcement, how a task ended) shows in its bubble, so the microphone never hears Freefall and takes it for a new request. With no model to judge (a scripted planner), everything heard counts, as with push to talk.

**Cloud Live.** `gemini-live:<model>` or `openai-realtime:<model>` keeps one realtime multimodal model connected: it hears your raw microphone audio (no transcription step in between), sees the screen as a continuous low-frame-rate video (about one frame per second while you talk or it acts, one every 3 s when idle) and acts through tool calls while you are still speaking. These need the provider's key. The points below are about cloud Live, except the safety ones, which hold for both.

- **Video.** `live_video = "continuous"` (default) sends the whole screen at that steady rate, changed or not, so the model sees animations and slow page loads as they happen. `"changes"` sends only frames that changed, and small changes as crops, for fewer tokens.
- **Moving targets.** Just before each click on a target `find` returned, Freefall looks for it again if the screen changed since, so a button that moved or animated is hit where it is now. If it is gone, the click is refused and the model is told to find it again.
- **On by default.** The app starts in Live mode once you have turned it on yourself at least once, when the live model is local or its key is saved, and you already agreed to where your screen and voice go. Turning Live off in the Freefall bar (or Settings > Voice > Start in Live mode) keeps it off. Say "turn Live off" to end it for now. Settings > Voice > Live model picks Local, Gemini Live or OpenAI Realtime. If Live cannot start (for example a cloud model without its key), the app says why and turns Live off, so push to talk keeps working.

- **Tools.** `act` runs command lines, `find` resolves a described target from the target app's accessibility tree first and falls back to a grounding model, `check` asks the decision model whether something is done, `say` shows text in the speech bubble, and `task` hands longer multi-step work to the regular planner.
- **Same safety.** Every action goes through the same gate as the rest of Freefall: the same confirmations for your permission mode, the Dry-run, Background and Drive modes, and Esc twice. Raw coordinates are only accepted near something `find` returned.
- **Privacy.** Live streams your voice and the whole screen to the Live model while it is on. In Private mode only the app you pick is captured and read: accessibility lookups read that app only and anything outside its windows is masked out of the frames. Password field values are never read in either mode.
- **Providers.** `live_provider` in `freefall.toml`: `local` (default), `gemini-live:<model>` or `openai-realtime:<model>`. `qwen:<model>` (Qwen Omni realtime) is experimental and untested: the CLI can use it, the app never offers it. `fake:fixture` runs offline for tests.

**Mute.** While Live is on, the microphone button beside the bar's text field mutes it: Live stays on and hears nothing until you click again, a sentence cut off by the mute is dropped, and holding ⌃Space still talks. **⌘D** in the bar switches between voice and typing.

Turn it on with **Live** in the Freefall bar (click the notch), or headless with `app/build/freefall-client connect --target-app FixtureApp --mode background --live`. `freefall bench live` compares Live mode with the planner loop on `FixtureApp`.

Live mode is a preview. Results with real models are still being measured, and the OpenAI Realtime backend has not been run against the live API yet.

## The macOS app

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-app-popover-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-app-popover-light.png">
    <img src="assets/freefall-app-popover-light.png" alt="The Freefall menu-bar popover (older design): a field to ask Freefall to do something with a Control-Space hint, the Dry-run, Background and Drive mode switch, and a running task, Search for Jev, with its finished steps, a Press Search step waiting 3 seconds, and a Stop button." width="360">
  </picture>
  <img src="assets/freefall-app-onboarding-light.png" alt="Freefall onboarding, step 4 of 6: Pick a model, with a provider menu, the model name, a field to paste the key into the Keychain, and a link to use the Demo model instead." width="440">
</p>

Freefall for Mac lives in `app/` (Swift, macOS 14 or later). On screen it lives in the notch, with no Dock icon and no menu bar item: the notch is a little wider, with a small cloud on its left and a status dot on its right. Click the notch to open the bar out of it, where you type or talk, see what Freefall is doing now in plain words, turn Live on or off, and stop it. The bar folds back into the notch when Freefall gets to work, on Esc, or when you click elsewhere. While Freefall works the cloud changes colour and breathes; hover the notch for Stop (Esc twice stops it from anywhere). On a screen without a notch, Freefall is a black tab of the same shape at the top centre. It captures the screen, streams it with your voice to the Freefall brain, and runs the brain's commands. Build it with the Command Line Tools; Xcode is not needed.

```bash
make app                             # .venv brain + app/build/Freefall.app, ad-hoc signed
make app-debug                       # same with a faster debug build
```

Every ad-hoc build has a new signature, and macOS ties Screen Recording, Accessibility, Input Monitoring and Microphone to it, so after a rebuild those permissions quietly stop working (System Settings still shows them on, for the old build). If you rebuild often, use `make app-stable`: it creates a self-signed signing identity in its own keychain on the first run (`app/scripts/local-identity.sh`) and signs every later build with it, so the permissions you grant once are kept. The identity stays on your Mac and is not a Developer ID. Switching an existing install from ad-hoc to `make app-stable` needs one last round of granting.

When nothing answers at the brain URL (`ws://127.0.0.1:8765/v1/session` by default), the app starts the brain from this folder's `.venv` (or with `uv run`) using the model you picked, and stops it when you quit. The key you paste in onboarding or Settings is stored in your login Keychain and handed only to that brain process, as its environment: never over the network, never to files or logs. Saving a key or picking another model restarts that brain, so a pasted key works right away. If something is missing, the Freefall bar says what to run. The brain's log is `~/Library/Logs/Freefall/brain.log`; set `FREEFALL_LOG_LEVEL=DEBUG` in the brain's environment to add its step-by-step trace (keys are redacted, but the trace holds the text the AI types).

To run the brain yourself (another port, a remote machine, your own keys from the environment), start it first and turn off "Start the brain automatically" in Settings > Brain. With that setting on, the app connects only to the brain it started itself, so a program already listening on the brain port is refused rather than trusted. Keys saved in the app are not sent to a brain you started; export them before `freefall serve`:

```bash
freefall serve --provider openrouter:anthropic/claude-haiku-5.5 --decider openai:gpt-6-luna
```

**Start and stop like Skydive.** Pressing **⌃⌥Space** starts a session: Live comes on if you have used it before, otherwise the bar opens out of the notch. **Esc twice**, the Stop on the notch, or ⌃⌥Space again stops and exits: the task stops, Live goes off and the bar folds back into the notch.

**Talk: hold ⌃Space** (Control and Space) from any app, and let go when you are done. Or type in the Freefall bar (click the notch). The shortcut is shown on the last onboarding screen, in the bar's ask field and in Settings > Shortcuts. Before you have a model key, try an instant command such as "scroll down" from the onboarding dry run.

**Permissions.** Onboarding walks you through each one and opens the right System Settings page.

| Permission | Why |
|---|---|
| Screen Recording | frames for the model |
| Accessibility | pressing buttons, focusing fields and inserting text; posting input; noticing when you touch the mouse or keyboard |
| Microphone | your voice: open while ⌃Space is held, and all the time while Live is on |
| Input Monitoring | only if macOS refuses the listen-only input tap without it |

**Four modes.** Pick one in Settings.

<p align="center">
  <img src="assets/freefall-feature-modes.png" alt="Three modes. Dry-run shows what it would do and clicks nothing. Background works inside the target app and your pointer never moves. Drive uses your real mouse and keyboard, and you move to take over. Esc twice stops everything.">
</p>

| Mode | What it does | Your pointer | When you touch the mouse or keyboard |
|---|---|---|---|
| Dry-run | Plans the input and shows the companion at the target. Posts nothing. | untouched | the current command stops |
| Background (app default) | Acts in the app it is working on through Accessibility (press, focus, insert text), else sends input to that app only. Another app can stay in front. | never moves | nothing: keep working in other apps |
| Drive | Uses the real mouse and keyboard, like a person. Needs "Allow Drive mode" in Settings. | moves | you take over: the command stops and held keys and buttons are released |
| Guide | Answers "how do I...?" out loud, then flies the companion to the right spot with a label and can circle, highlight, draw an arrow, sketch freehand, float a text callout that explains the step, or keep a list in a panel at the side of the screen. For a task with several steps it coaches: it shows one step, waits for you to do it, then shows the next (`guide_coach`, on by default). Never clicks or types: the app refuses every acting command in this mode. | never moves | nothing: you are meant to follow along |

In every mode, **Esc twice** within one second stops everything. Actions that need your confirmation show a countdown pill with Cancel and Now:

<p align="center">
  <img src="assets/freefall-app-confirm-light.png" alt="A confirmation pill over a Directory window: Press Search in 30 seconds, with Cancel and Now buttons, while the paused Freefall companion waits on the Search button." width="600">
</p>

The companion shows what Freefall is doing at a glance:

<p align="center">
  <img src="assets/freefall-app-states-dark.png" alt="The Freefall companion in seven states: Idle waits on its own away from your cursor, Listening shows rings that follow your voice, Thinking shimmers, Working flies and leaves a trail, Paused is amber and still, Error shakes once with a plain message, Done has landed and verified.">
</p>

Background mode is tested end to end against `FixtureApp`, a small test app in the package: Freefall typed into its search field and pressed Search, the result label read back "Results for Jev" through Accessibility, and the frontmost app stayed the same.

**Did the press work?** Some apps accept an Accessibility press and then ignore it. After each Accessibility press in Background mode, Freefall waits up to 0.8 s for the screen to change. If nothing changed, it presses once more as a click sent to that app only (your pointer still stays put). It never repeats a press that could send, delete, pay or enter a password: the model sees the screen and decides. Turn the check off with `bg_verify = false`, or change the wait with `bg_verify_s`.

**Which apps work.** Freefall counts how each app's Background actions went (counts and error codes only, never text) in `~/.freefall/background-stats.json`. Nothing is counted with zero retention on, or with `bg_stats = false`. See the numbers with:

```bash
freefall bg-stats              # success per app, best first
freefall bg-stats --reset      # forget them
```

Supported apps: not measured yet. The list will come from `freefall bg-stats` after the real-app test pass in [app/BACKGROUND-TEST-PLAN.md](app/BACKGROUND-TEST-PLAN.md).

For scripts and CI there is a headless client with the same stack and no UI:

```bash
app/build/freefall-client doctor           # permissions, displays, keyboard layout
app/build/freefall-client connect --brain ws://127.0.0.1:8765 --mode background --target-app FixtureApp
```

Swift tests run offline (no capture, no microphone, no posted input; one test starts the brain from `.venv` on a free local port when it exists):

```bash
cd app && ./scripts/test.sh                # use this rather than plain `swift test` with only the Command Line Tools
```

## Use it from other agents (MCP)

`freefall mcp` serves MCP over stdio. For HTTP, start `freefall mcp --http 127.0.0.1:8766` and send `Authorization: Bearer <token>` on every request to `http://127.0.0.1:8766/mcp`. Without `FREEFALL_MCP_TOKEN`, each run makes up a random token and prints it once; set it yourself (`openssl rand -hex 32`) to keep one token across restarts. Requests whose Host or Origin is not 127.0.0.1 or localhost are refused, so a web page cannot reach the server through DNS rebinding. Put your provider keys in the environment the server starts in. If a client cannot find `freefall`, run `freefall mcp-config`: it prints the snippets below with the full path filled in. HTTP replies carry `X-Freefall-Version` and `X-Freefall-API` (the tool API version, bumped only when a tool or parameter changes incompatibly), and MCP's `serverInfo.version` is the Freefall version.

Claude Code:

```bash
claude mcp add freefall -- freefall mcp
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.freefall]
command = "freefall"
args = ["mcp"]
```

Cursor (`.cursor/mcp.json`):

```json
{ "mcpServers": { "freefall": { "command": "freefall", "args": ["mcp"] } } }
```

Tools:

| Tool | What it does |
|---|---|
| `freefall_observe` | Latest screen frame plus label, mode and tasks |
| `freefall_run_task` | Start a task (`text`, `mode`, optional `provider` and `decider`); returns a task id |
| `freefall_task_status`, `freefall_tasks` | Follow one task or list them |
| `freefall_act` | Send command lines, validated and passed through the safety gate |
| `freefall_decide` | Ask the decision model typed questions about the current frame |
| `freefall_point` | Hand one mouse step (`Click the "Apply" button`) to the optional pointer lane |
| `freefall_stop` | Stop the planner and cancel pending commands |
| `freefall_set_mode` | Switch between `dry-run`, `background`, `drive` and `guide` while idle |

Run `freefall serve` with the app connected and the MCP server drives the app through the same brain. With no app connected, it captures the screen itself and runs in dry-run only.

Limit what a client may do with `freefall mcp --profile` (or `FREEFALL_MCP_PROFILE`): `read-only` keeps only observe, task status, decide and stop; `guide` runs every task in Guide mode and lets `freefall_act` only show things (point, circle, arrow, highlight, callout, say); `full`, the default, is every tool. When a client starts a task, or acts after a quiet minute, the app shows a system notification naming it.

## Use any model

| Provider string | Uses |
|---|---|
| `openai:<model>` | OpenAI Responses API, streamed |
| `openai-realtime:<model>` | OpenAI Realtime over WebSocket |
| `anthropic:<model>` | Anthropic Messages API, streamed |
| `gemini:<model>` | Google Gemini, streamed |
| `gemini-live:<model>` | Gemini Live API (audio and frames in) |
| `gemini-computer-use:<model>` | Gemini Computer Use, actions converted to commands |
| `openrouter:<model id>` | any model on OpenRouter, e.g. `openrouter:anthropic/claude-haiku-5.5` |
| `ollama:<model>`, `lmstudio:<model>`, `vllm:<model>`, `openai-compatible:<model>` | local or self-hosted servers |
| `chatgpt:` or `chatgpt:<model>` | your ChatGPT plan, no API key: runs the Codex CLI you installed and signed in with (`codex login`), locked down (no shell, apps, web search or MCP servers, read-only, ephemeral) to one tool that returns command lines. In the app: Settings > Models > Use my ChatGPT plan |
| `claude-code:` or `claude-code:<model>` | your Claude plan, no API key: runs the Claude Code CLI you installed and signed in with (`claude auth login`), locked down (no tools, MCP servers, settings, hooks or plugins, nothing saved). `<model>` is an alias (`sonnet`, `opus`, `haiku`) or a full model name. In the app: Settings > Models > Use my Claude plan |

`claude-code:` starts one short-lived `claude` process per step and keeps the next one ready, which saves about 0.3 s a step; an unused one ends after five minutes. It uses your Claude plan's normal limits. The default is `opus`, which missed no small target in our tests and was within 0.05 s of `sonnet`; pick `sonnet` to make the limits last longer. Freefall looks for `claude` in the usual install folders; set `claude_bin` in your own config (or `FREEFALL_CLAUDE_BIN`) to an absolute path to choose another. macOS and Linux only. `freefall doctor` shows whether it is found and signed in.

Decision models (`--decider`): `openai:gpt-6-luna` (OpenAI Decisions API), `structured:<provider string>` (JSON answers from any provider above), `jev` (TypeSafe), `jev:openrouter:typesafe/jev-1.14` (Jev through OpenRouter's Decisions API, same OpenRouter key as the planner), `local` (offline heuristics, used when no key is set).

Config files (`~/.config/freefall/config.toml`, `./freefall.toml`) may start with `config_version = 1`. A file from an older Freefall loads as it is: settings that later versions rename are moved over in memory, and unknown settings are named in a warning instead of being ignored silently. `./freefall.toml` can come with a cloned repo, so it cannot set `data_dir`, `runs_dir`, keys, server URLs or safety checks, and it can only tighten your own `allowed_apps`, `blocked_apps`, `exclude_bundle_ids`, `offline`, `redact_pii` and `learn`, and lower how much one task may do (`max_turns`, `max_seconds`, `max_actions`).

### Run it fully local

Everything the default setup sends to a cloud service has a local stand-in:

| Part | Config key | Local option |
|---|---|---|
| Planner (sees the screen, writes commands) | `provider` | `ollama:<model>`, `lmstudio:<model>`, `vllm:<model>`, `openai-compatible:<model>` |
| Safety checker | `decider` | `local` (offline rules, the default without an OpenAI key), or `structured:ollama:<model>` for a model's judgment |
| Speech-to-text (push to talk and hands-free Live) | `stt` | Whisper through mlx-audio on a Mac (`openai-compatible:mlx-community/whisper-large-v3-turbo-asr-fp16`, below), `vllm:<whisper model>`, any Whisper server that speaks `/v1/audio/transcriptions` through `openai-compatible:<model>`, or `ollama:gemma4:e2b` |
| Streamed speech-to-text | `stt_stream` | none local; without an OpenAI key it is skipped and the whole clip goes to `stt` |
| Spoken replies (off by default) | app setting | the on-device macOS voice |
| Live mode (hands free) | `live_provider`, `live_listen_model` | `local` (the default): voice detection on the Mac, then `stt` and the planner. Gemini Live, OpenAI Realtime and Qwen Omni are cloud services |

```toml
# ~/.config/freefall/config.toml
provider = "ollama:qwen3-vl:8b"
decider = "local"
stt = "openai-compatible:mlx-community/whisper-large-v3-turbo-asr-fp16"

[base_urls]
openai-compatible = "http://127.0.0.1:8091/v1"   # mlx-audio, below
```

Speech-to-text on a Mac with Apple silicon: run Whisper with [mlx-audio](https://blaizzy.github.io/mlx-audio/guides/web-ui-api-server/). Hands free, Freefall hears every sentence through it, so it must get short commands and names right: Whisper large-v3 turbo does (about 400 ms a sentence on an M3 Max), while `ollama:gemma4:e2b` turned "Freefall, quit Calculator" into "three four could calculator".

```sh
pip install "mlx-audio[server]"
mlx_audio.server --host 127.0.0.1 --port 8091
# check it: any short WAV file
curl -s http://127.0.0.1:8091/v1/audio/transcriptions -F file=@hello.wav -F model=mlx-community/whisper-large-v3-turbo-asr-fp16
```

The model downloads on the first request. mlx-audio only serves Whisper models that ship a Hugging Face processor: `mlx-community/whisper-large-v3-turbo-asr-fp16` works, `whisper-small-mlx` fails. Keep it running across restarts with a LaunchAgent, as for the planner server.

Add `offline = true` (or set `FREEFALL_OFFLINE=1`) to make sure nothing leaves your computer: the brain then refuses every connection and DNS lookup that is not to localhost, ignores proxy settings, and refuses `chatgpt:` and `claude-code:` (they run another program). Cloud providers fail with an offline-mode error.

Local servers need no key. If yours wants one, set `OPENAI_COMPATIBLE_API_KEY`. Change where a server runs with `FREEFALL_OLLAMA_BASE_URL`, `FREEFALL_VLLM_BASE_URL` or `FREEFALL_OPENAI_COMPATIBLE_BASE_URL` (or `[base_urls]` in the user config). With an `ollama:` planner and no OpenAI key, `freefall serve` switches speech-to-text to a local one by itself and says so: Whisper (`openai-compatible:mlx-community/whisper-large-v3-turbo-asr-fp16`) when an `openai-compatible` server address is set, else `ollama:gemma4:e2b` on the planner's Ollama server (run `ollama pull gemma4:e2b` once). The app's **Local** model uses the same Ollama server.

Which local models work: the planner must take images (a vision-language model) and must point at things on screen. Text-only models (Llama 3 text, Qwen3 text, DeepSeek R1 and so on) cannot see the screen and will not work as the planner, though they can be a `structured:` safety checker. Models trained for screen grounding do best: Qwen3-VL and Qwen2.5-VL (7B and up) are the safest picks. Small general vision models (Gemma, Llama 3.2 Vision, LLaVA, Moondream) can describe a screen but often click in the wrong place or drift from the command format. Freefall reads Qwen3-VL coordinates on its 0-1000 grid and other local models in screenshot pixels; if clicks land in a scaled or shifted place, set `coordinate_space = "norm1000"` or `"pixels"`. Each turn sends a screenshot plus about 700 tokens of instructions, so give the server a context of at least 8,192 tokens (Ollama: `OLLAMA_CONTEXT_LENGTH=8192`), or long tasks can lose the start of the conversation. Speed depends on your hardware: on a laptop a 7B-8B vision model usually takes seconds per step, not the sub-second steps of a fast cloud model.

Keys are read from environment variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, ...) at call time and never written to disk. Use another variable name with `--key-env anthropic=MY_CLAUDE_KEY`. See `.env.example`.

Pointer lane (optional): with `FREEFALL_POINTER=dexter` and `FREEFALL_DEXTER_URL=ws://host:port/ws` pointing at a running Dexter-1 server, the planner can write `point "Click the \"Apply\" button"` and a small pointer model finds the target. The clicks, scrolls and drags it returns go through the same safety gate and modes. It only sees frames of the one app the client targets. On an M1 Pro (MLX) a step takes about 0.95 s; a 4090-class GPU is built for about 0.13 s. `freefall doctor` checks the connection. The instruction text and the app's frames go to that server: for a remote one use `wss://` or an SSH tunnel and set `DEXTER_SERVER_KEY` (server) and `FREEFALL_DEXTER_KEY` (Freefall); `ws://` to another host is refused unless `FREEFALL_DEXTER_ALLOW_CLEARTEXT=1`.

Grounder pointer lane: `pointer = "grounder"` splits the work without a separate server. The planner (a larger model) plans and writes `point "Click the Export button"`; the small, fast `grounder` model (`gemini-computer-use:gemini-3.5-flash-lite` by default, or `pointer = "grounder:<provider string>"`, including a local one) finds the target on the newest frame and Freefall clicks, double clicks, right clicks or hovers there, through the same safety gate. Drags and scrolls stay with the planner. Like Dexter, it is used only when the app shares one target app (Private mode), and the frames of that app go to the grounder's provider.

### It learns from its own tasks

Freefall gets better the more you use it, on your computer only. After each
task it records how it went in `~/.freefall/learning/experience.jsonl`
(never what you typed). Before the next request the planner gets short
lessons from that record: earlier requests like this one that the verifier
confirmed done, with the steps that did it; the buttons and fields that did
the job in this app; steps that keep failing in this app and what to try
instead; and a nudge to try another way when the same request already failed
twice. Lessons are hints only: the safety gate checks every step as always,
and tasks it asked about or stopped are never used as examples (SAFETY.md).

```sh
freefall learn                                     # what it learned, success rate over time
freefall learn --task "reply to Bob" --app Mail    # the lessons that request would get
freefall learn --reset                             # forget everything
```

Turn it off with `learn = false` (or `FREEFALL_LEARN=0`, or the app's
Settings > Privacy > Learn from my tasks). Zero retention turns it off too.

### Find the fastest model that still clicks the right thing

```sh
freefall bench planners -n 10                                   # a hosted set, keys from your environment
freefall bench planners --models ollama:qwen3-vl:8b,ollama:qwen2.5vl:7b,openrouter:google/gemini-3.1-flash-lite --json planners.json
```

Every model gets the same planner prompt and the same drawn windows (toolbar, sidebar and dialog buttons at known places, seeded), and is asked to click one named button. The bench reports how long each model takes to write its first command line, and how often that click lands on the right button, then names the fastest model that hits at least 90% (`--min-hit`). It changes nothing; put the model it names in `provider`. A warm-up request per model is not counted.

## Why it feels fast

- **Continuous screen, not screenshot turns.** Frames stream in as the screen changes, so the planner always sees a recent picture without waiting for a capture step.
- **Commands dispatched line by line.** The first click runs while the model is still writing the second line.
- **Planning starts before you stop talking.** In Full access, Guide and Dry-run, the audio so far is transcribed every second while you hold ⌃Space; once the decision model judges it a complete request, planning and acting start, and the full transcript updates the task when you let go (`start_on_partial`). Hands free (local Live) works the same way: while a sentence that names Freefall ("Freefall, open Mail and find...") is still being spoken, the words so far are transcribed every `partial_every_s` and the task starts once the decision model calls them complete; a decision model on your Mac (`ollama:`, `lmstudio:`, `vllm:`, `openai-compatible:`) needs no key. Default mode waits for the whole request, because it reads it back first.
- **Quick judgments on a decision model.** Yes/no and pick-one questions go to a model built for them instead of the planner. On one screenshot, five typed judgments took 736 ms on the OpenAI Decisions API versus 2,619 ms to first text on the Responses API (single run, not a benchmark).
- **Risk checks overlap with streaming.** Each command is assessed as soon as its line arrives, so safety does not wait for the whole reply.
- **The decision model judges only flagged actions.** An offline check reads the action, its target and the task first. Only a possible send, delete, payment or sign-in goes to the decision model with a screenshot; every other action runs at once. Set `risk_remote = "always"` in your config to have every click and keystroke judged by the decision model.

## Freefall compared

<p align="center">
  <img src="assets/freefall-feature-compare.png" alt="Freefall compared with the two products in the table below on open source, models, platforms and price. Freefall: MIT, any model, macOS, free apart from your model usage.">
</p>

| | Freefall | OpenAI Skydive | HeyClicky |
|---|---|---|---|
| Open source | Yes, MIT | No | No (an old MIT snapshot exists) |
| Models | Any: OpenAI, Anthropic, Gemini, OpenRouter, local | OpenAI only | Chosen by the vendor |
| Platforms | macOS (early Windows and Linux command-line clients) | macOS | macOS and Windows |
| Price | Free, you pay your model usage | ChatGPT Pro, from $100 a month | Free tier, $20 and $100 plans |

Details for other products as of December 2026.

## Command grammar

```
move X Y            click X Y [left|right|middle] [xN]     double X Y
drag X1 Y1 X2 Y2    scroll X Y DX DY                        type "text"
press KEY[+KEY]     hold KEY | release KEY                  wait MS
wait idle [MS]      wait window [MS]      wait for "Name" [MS]   (until the screen settles, a window opens or closes, an element appears)
hold mouse [left|right|middle] | release mouse
inspect X Y W H     say "short spoken reply"                done "summary"
task add "..." | task activate ID | task done ID | note "..."
point "Click the \"Apply\" button"   (pointer lane, when configured)
press #N            type #N "text"      focus #N             (accessibility element N)
open "Safari"       open "Downloads"                        (open an app or a folder)
point X Y ["label"] | point #N ["label"]                     (show a place, never act)
circle X Y R        arrow X1 Y1 X2 Y2   highlight X Y W H    clear   (ink on the overlay)
circle #N           highlight #N                             (ink around element N)
callout X Y "text" [small|medium|large] [above|below|left|right] [blue|green|orange|red|purple|yellow|#rrggbb]
callout #N "text" [...]                                      (a floating text box)
draw X1 Y1 X2 Y2 [X3 Y3 ...] [colour]                        (a freehand line, up to 60 points)
panel "Title" "text" [left|right] [colour]                   (a card at the side of the screen; \n starts a new line)
```

**Instant commands.** These requests skip the model: the brain matches them first and sends the lines above through the same safety gate and mode.

| Say or type | Runs |
|---|---|
| scroll up / down [N], scroll down a bit | `scroll` at the pointer (push to talk) or the screen centre |
| next tab, previous tab | `press control+tab`, `press control+shift+tab` |
| zoom in, zoom out | `press cmd+=`, `press cmd+-` |
| make your notes bigger, use green for your notes, your labels are too small, reset your notes | changes how callouts look from now on (size and colour, kept in `~/.freefall/overlay.json`); a callout line that names its own size or colour keeps it |
| clear your notes, hide your drawings, close your panel; while something Freefall drew is up also clear the arrows, remove those notes, clear the screen | `clear`: wipes every note and mark Freefall drew. They stay until you do: ask, press Esc once, or move the pointer onto one and click the X at its top-left corner (set `notes_stay = false` to have them fade after a few seconds instead). A mark that points at something also fades when its window is scrolled, moved, resized or closed, or when another window comes to the front; panels stay. A new Guide question clears the last answer's marks |
| press cmd+t, press return | `press ...` |
| click, double click, right click | at the pointer when you release ⌃Space |
| click Send, press the Save button | `press #N` when exactly one element of the target app has that name; otherwise the model plans it |
| type hello, type "see you at 5, ok" | `type "..."` (quote text that reads like a task) |
| open Safari, open the Downloads folder | `open "..."`: Background and Drive bring it forward (Background with a target app opens it behind your work), Dry-run only checks the name |
| again, a little more | repeats the last scroll (or half of it) within 15 seconds |

Coordinates are screenshot pixels; the executor maps them to screen points. When the app limits itself to one target app, each turn also lists that app's accessibility elements as `#N`, and the model can act on an element by its number instead of guessing pixels. The app checks the element again right before acting and refuses if it changed.

## What leaves your computer

While Freefall runs, it streams your screen to the model you pick, like other screen agents. The first time, one screen says so before any frame is sent: "Freefall sends your screen, your voice and the text of the app you are using to <provider>, while it is running." You accept it once. While it is connected, the Freefall bar shows what goes where: "Screen → OpenAI" while it works for you, "Shared with OpenAI when you ask" while idle, and "OpenRouter (Google model)" when a router passes your request on.

| What | Whole screen (default) | Private mode (one app) |
|---|---|---|
| Screen frames | Every window on the display you use | That app's windows only, the rest black |
| Voice | While you hold ⌃Space, or while Live is on (local Live: only what sounds like speech) | Same |
| Accessibility text | The app being acted on; never password fields | That app only; never password fields |

| Who gets it | What | How often |
|---|---|---|
| Your model (OpenRouter, OpenAI, Anthropic, Google) | Newest frame, task, accessibility text, your last few requests, custom instructions, lessons from earlier tasks, the name of the app in front (not in Private mode) | Once per planning turn |
| Your model, while local Live is on | The text of what it heard, to judge if you meant Freefall | Per sentence |
| Cloud Live model, if you pick one (Google or OpenAI) | Voice and screen | While Live is on: about 1 frame a second while you talk |
| OpenAI, if its key is saved | Push-to-talk and local Live audio; the action and frame for the safety check; the request and frame to check a task is done | Per push to talk or sentence; per step the offline check flags; at the end of a task |

A local model keeps it all on your Mac if speech-to-text (`stt`) and the decision model (`decider`) are local too. Settings > Privacy switches between the whole screen and Private mode. Planner requests through OpenRouter go only to hosts with zero data retention by default (`openrouter_privacy`); [DATA-RETENTION.md](DATA-RETENTION.md) lists what each provider keeps.

Set `redact_pii = true` to replace email addresses, phone, card, social security and IBAN numbers in the accessibility text with tags such as `[email]` before it goes to a model. Screenshots are sent unchanged, so pair it with Private mode or a local model. It is off by default because the planner sometimes needs that text, such as a recipient's address, to pick the right element.

## Safety

Freefall acts for you and stays out of your way, and you can always stop it:

- **Background by default in the app.** It acts in your apps while your pointer stays put. Dry-run (plans, posts nothing) and Drive (real mouse and keyboard, its own opt-in in Settings) are one click away. The command line stays dry-run unless you pass `--live` and confirm.
- **Permissions: Default or Full access** (Settings > Safety). Default shows each spoken or typed request back to you ("You asked me to ... Should I go ahead?") and acts only after you say yes, type yes, or press the button. Quick commands ("scroll down", "next tab", "click Send") skip the read-back; the send/delete/pay/password confirmation below still applies to them. Full access (the app's default) shows what it is about to do and acts at once. It asks only before paying or buying and before deleting something it did not create; sends, typing into a terminal and every other step run without asking. Full access keeps every hard block (`sudo`, `curl | sh`, disk erase and the rest) except one: it may `rm` a file or folder it created itself with a plain `mkdir` or `touch` in a terminal. It remembers those paths across restarts in `~/.freefall/created-paths.json` (owner-only), forgets a path once it is deleted or gone, and ignores the file if anyone else could write to it. System files (anything outside your home folder or `/tmp`, and `~/Library`, `~/.ssh` and shell profiles) stay blocked even then. Dry-run and Guide never ask, because they never act.
- **Asks only before what you cannot undo.** On the command line and in Default permissions, sending a message or email, deleting, purchases and payments, and entering credentials ask first. Typing into a terminal app (Terminal, iTerm2, Warp, Ghostty and others) and pressing Return there also ask, because a typed command can do anything. Everything else runs without a prompt. In Default, Settings > Safety turns confirmations off entirely. Full access, the app's default, skips most of these asks (see above).
- **Off limits and extra care.** Clicks, typing and key presses are refused while a password manager or Keychain Access is in front, and, except in Full access, every one asks first in System Settings. Screen text that reads like orders to the AI ("ignore previous instructions") makes every later step in that run ask; in Full access the model is only warned. The same click more than 3 times in a row is refused, and a confirmation answered within half a second counts as no. Add your own lists in the config: `blocked_apps = ["Slack"]` keeps Freefall from acting in those apps, and `allowed_apps = ["Mail", "Notes"]` keeps it to those. See [THREAT-MODEL.md](THREAT-MODEL.md).
- **Esc twice stops everything.** Press it twice within one second; held keys are released. `--live` refuses to start if it cannot listen for this.
- **Your input wins.** In the CLI with `--live` and in the app's Drive and Dry-run modes, moving the mouse or typing pauses the agent at once; a task carries on when you have been still for a moment, looking at the screen again first (in the app, set `resume_after_takeover = false` to end it instead, and it always ends if you take over during the pause before a send or a delete). In Background mode you keep working in other apps while it acts, and Esc twice still stops it. With a gamepad, head pointer or other assistive pointer, set Settings > Safety > Pointer tolerance to Assistive: pointer drift no longer counts as taking over, while a deliberate move, a click or a key still does.
- **Passwords stay out.** Password and secure field values are never read or sent.
- **Checks the whole plan, not only each step.** Shell text split across several typed lines is blocked like the whole command, and typing into a terminal the plan just opened, or select all followed by delete or typing, asks first (not in Full access).
- **No telemetry.** Timing logs stay on your machine under `~/.freefall/runs`, owner-only, and are deleted after 30 days (`runs_keep_days`, `runs_keep_files`); `freefall purge` deletes them all now. Typed text in them is replaced by its length. Settings > Privacy > Zero retention (or `zero_retention = true`) keeps new requests, transcripts and typed text off the disk; [DATA-RETENTION.md](DATA-RETENTION.md) says what to delete from before. Frames go only to the model providers you choose; use a local model if that is not acceptable.
- **The brain answers only its app.** The brain the app starts accepts only that app's connection, and proves to the app that it is that brain. With Settings > Brain > Start the brain automatically on, the app never streams to a brain it did not start.
- **MCP stays local.** HTTP binds to `127.0.0.1` and requires a bearer token. Anyone with the token can use the same brain and see screen images. Share it only with trusted clients.

What is checked, what is blocked and the known limits: [SAFETY.md](SAFETY.md). What each provider keeps: [DATA-RETENTION.md](DATA-RETENTION.md). Report vulnerabilities privately; see [SECURITY.md](SECURITY.md).

## FAQ

**Do I need an API key?** Not to try it: the Demo model is scripted and runs offline, and a local model through Ollama needs no key. For real work, one OpenRouter key gives you most models; OpenAI, Anthropic and Gemini keys work directly.

**Where do my keys go?** The app keeps them in your login Keychain and passes the ones the brain needs (your model's key, the Live model's key, and OpenAI's for voice) to the brain it starts, as environment variables of that one process. A brain you start yourself, and the command line, read your environment instead. Keys are never written to files or logs, and provider errors that echo a key back are scrubbed before they are shown or logged.

**What leaves my Mac?** Your whole screen while Freefall runs (or one app's windows in Private mode), your voice while you hold ⌃Space or while Live is on, and the text of the app you are using, sent to the providers you picked. See [What leaves your computer](#what-leaves-your-computer). There is no telemetry. If nothing should leave the machine, pick a local model, a local `stt` and `decider = "local"` ([Run it fully local](#run-it-fully-local)).

**Will it take over my mouse?** Only in Drive mode, which you have to allow in Settings. Dry-run posts nothing, and Background acts in your apps while your pointer stays put. Esc twice stops everything in every mode.

**Do I need Xcode?** No. The Command Line Tools build and test everything.

**The app says it cannot find its brain.** Run `make app` in the Freefall folder (it records where the brain lives), then click Retry. `make doctor` explains anything else that is missing. To report a bug, attach the zip from `freefall diagnostics` (doctor report, versions, settings and latency stats; never key values, screenshots or run contents).

**How do I remove it?** `scripts/uninstall.sh` quits the app and removes it, its support files, caches, preferences, Keychain items, privacy permissions and CLI links, after one question (`--dry-run` lists them first, `--keep-data` keeps `~/.freefall`). `freefall purge` deletes only the run logs.

**Windows or Linux?** Early. The app is macOS 14 or later. Command-line clients for Windows and Linux, written in Rust, are in [`clients/`](clients/README.md): they use the same brain and safety checks, and their tests run on Windows and Linux in CI, but they have no app or installer yet.

## Roadmap

- Signed and notarized app downloads, so you do not need to build the app yourself.
- MCP server: more tools and remote brains.
- More providers and decision backends.
- Published latency benchmarks across models.

## Contributing

Pull requests are welcome. Tests run offline with no network and no real input. Read [CONTRIBUTING.md](CONTRIBUTING.md) for setup and the rules that keep this safe to run on people's machines.

```bash
make test                     # Python tests, then Swift tests (CI runs the same on macOS)
```

## License

MIT. See [LICENSE](LICENSE).

The optional pointer lane talks to [Dexter-1 0.8B](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B) by Steelman Labs, whose model and [server code](https://github.com/Steelman-Labs/dexter) are licensed under Apache 2.0. Neither is bundled; you run the server yourself.
