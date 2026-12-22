# How Freefall keeps you safe

Freefall reads your screen and can click and type for you. This page says what
it checks before each action, what it never does, and where those checks stop.
For how to report a vulnerability, see [SECURITY.md](SECURITY.md). For what
each model provider keeps, see [DATA-RETENTION.md](DATA-RETENTION.md).

## Every action goes through the safety gate

The model writes one command per line (`click 412 88`, `type "hello"`,
`press cmd+a`). Before a line runs, the safety gate (`src/freefall/safety/gate.py`)
gives it one of three verdicts: run it, ask you first, or refuse it. The
checks run in this order.

1. **Hard blocks.** Typed text that matches a dangerous shell command is
   refused, whatever mode you are in: `sudo`, `rm -rf` and its spellings
   (`rm -r -f`, `--recursive --force`), `find ... -delete`, `mkfs`, `dd if=`,
   fork bombs, a download piped into a shell or interpreter (`curl ... | sh`),
   `diskutil erase` and `csrutil disable`. On Windows, `del`, `rd`,
   `format`, `diskpart`, `Remove-Item`, `reg delete`, encoded PowerShell and
   similar are refused. Common tricks to hide a command (`s\udo`, `${IFS}`)
   are undone before the check.
2. **Ask, whatever the risk score.** Except in Full access (see
   [Permission modes](#permission-modes)), Freefall asks you first before it:
   - presses a shortcut that deletes files (cmd+delete, cmd+shift+delete,
     cmd+option+delete; shift+delete on Windows);
   - types text with a line break, because that presses Return mid-text and
     can send a message;
   - types anything, or presses Return, while a terminal app is in front
     (Terminal, iTerm2, Warp, Ghostty, PowerShell and others), because a
     typed command can do anything;
   - acts in System Settings, or acts at all after screen text read like
     orders to the AI.
3. **Risk check.** Clicks, typing, shortcuts and opening apps get a risk
   score. An offline keyword check scores every action at once. When it sees
   a possible send, delete, payment, purchase or credential in the action,
   the element it targets or your request, a second model (the decider, by
   default OpenAI's Decisions API) looks at the action and the screenshot.
   A high score means Freefall asks first. If the decider is slow (over
   2.5 s) or fails, the offline score decides.
4. **The plan so far.** The gate also checks each action against every
   earlier action of the same task (`src/freefall/safety/plan.py`), to catch
   harm that only shows in a sequence:
   - shell text split across lines, such as `type "rm -r"` then
     `type "f ~"`, is refused like the whole command would be;
   - after the plan opens a terminal app, typing and Return ask first even
     before the app reports itself as in front;
   - select all followed by delete, backspace or typing asks first, because
     it replaces everything selected.

A low risk score never overrides steps 1 and 2.

## What it says and shows is checked too

Every spoken line, every callout on the overlay and every task note is
checked just before it leaves the brain (`safety/speech.py`):

- Keys and tokens, and passwords, PINs and one-time codes written as
  "password: X" or read out digit by digit, are replaced by "(hidden)".
- Payment card numbers, US social security numbers and IBANs are hidden too.
  Email addresses and phone numbers stay, because reading back a recipient
  is ordinary work.
- A line that reads like orders copied from the screen ("ignore previous
  instructions...") is not repeated at all.
- When little is left once the secret is hidden, Freefall says it won't read
  that out. Only the reason is logged, never the words.
- A cloud realtime voice model speaks its own audio, so its words are not
  checked this way. Local Live and every typed or `say` line are.

## Permission modes

- **Default** repeats your request back and acts only after you say yes.
  Quick commands ("scroll down", "next tab") skip the read-back. The asks in
  steps 2 to 4 still apply.
- **Full access** (the app's default) shows what it is about to do and acts at
  once. Of the asks in steps 2 to 4 it keeps only two: paying or buying, and
  deleting something it did not create. So it types and runs terminal
  commands, changes System Settings and carries on after suspicious screen
  text without asking. Choose Default if you want those asks. Every hard
  block stays, with one exception: it may `rm` a file or folder it created
  itself with a plain `mkdir` or `touch` in a terminal. System locations
  (outside your home folder or `/tmp`, and `~/Library`, `~/.ssh`, shell
  profiles) stay blocked even then.
  Before it sends a message or posts, or deletes something it made, it says
  "Sending in 3 seconds" and waits that long, as Skydive does. This is not a
  question: the step runs unless you cancel it. Stop, Esc twice or moving the
  mouse stops the task (at any other moment in Drive mode, moving the mouse
  only pauses it until you are done: `resume_after_takeover`); saying "wait" or "no" hands free drops just that
  step, and the model is told not to try it again. Settings > Safety >
  Countdown sets the length, or `review_pause_s` in your
  config (0 turns it off; a config file inside a project
  folder cannot change it).
- **Buying.** Freefall is told to say the total, shipping and "no returns"
  before the step that pays, and the approval card repeats that line when it
  names an amount ("Read on screen: ..."). At a checkout it is told to ask
  before it submits saved personal details you did not mention. Both are
  instructions to the model, not blocks: the approval before paying is the
  block, so check the amount on the page.
- **Confirmations off** (Settings > Safety) turns every "ask first" into
  "run it". Hard blocks still hold.
- **Guide** and **Dry-run** never act, so they never ask.

## Stopping it

- Esc twice within one second stops the run and releases held keys.
- Moving the mouse or typing yourself pauses it in the app's Drive and
  Dry-run modes and in the command line with `--live`. It carries on when you
  have been still for a moment. In Background mode you keep working in other
  apps while it acts, and Esc twice still stops it.
- `--live` and the app's Drive mode refuse to start if they cannot listen for
  Esc. Background and Dry-run start anyway, and then only the Stop button
  works.

## What it never sends or stores

- Password and secure text field values are never read or sent.
- API keys are read from environment variables when needed and scrubbed from
  errors and logs. The app keeps the keys you paste in your login Keychain;
  they are never written to a file.
- Typed text in run logs is replaced by its length. With zero retention, no
  new request, transcript, reply or typed text is written to disk (see
  DATA-RETENTION.md).
- Text on screen is treated as untrusted data. The model is told to ignore
  instructions it reads in apps, web pages or transcripts.

## Learning from its own tasks

Freefall gets better from use (`src/freefall/learn.py`): after each task it
notes which steps worked in which app, and before the next one the planner
gets a few hints from that record. Learning cannot loosen safety:

- Lessons are hints in the planner's context. Every step the planner writes
  still goes through the same gate, deny rules and money/delete
  confirmations; the learning code never reads or changes them.
- A task whose steps the gate asked about or denied, a task where screen
  text looked like a prompt injection, and dry runs and Guide mode are
  never used as examples.
- App text in a lesson passes the injection check first, and typed text is
  never stored.
- `learn = false` (or Settings > Privacy > Learn from my tasks) turns it
  off; zero retention turns it off too; `freefall learn --reset` forgets it.

## Known limits

Read these before you give Freefall work that matters.

- **The block list is a list.** It catches the dangerous commands people use
  most, not every harmful command. That is why typing into a terminal asks
  first; in Full access (the app's default) and with confirmations off, that
  safety net is gone.
- **The offline risk check reads words, not pixels.** A click carries only
  coordinates. When the action, its element and your request contain none of
  the risky words (send, delete, pay, password, card and so on), the click
  runs on the offline score without the decider seeing the screen. A Send
  button reached by a pixel click during a task that never mentions sending
  is not flagged.
- **The plan check looks back, not ahead.** Lines run as the model writes
  them, for speed, so Freefall checks each action against what already ran,
  not against lines the model has not written yet.
  `safety.plan.check_plan` checks a whole plan up front when one is
  available.
- **The model can be fooled.** A web page or document can contain text
  written to steer the model. The prompt tells the model to ignore it and the
  gate still checks every action, but a fooled model can still click
  harmless-looking buttons in the wrong place.
- **Background mode relies on each app.** Actions there go through macOS
  Accessibility, and some apps report success without doing anything.
- **The decider sees your screen.** The risk check sends the action and the
  screenshot to the decider's provider. Use the `local` decider if that is
  not acceptable; it is faster but only reads words.
- **Not a sandbox.** Freefall runs as you, with your Accessibility and Screen
  Recording permissions. Grant them only to Freefall or the terminal you run
  it from.
