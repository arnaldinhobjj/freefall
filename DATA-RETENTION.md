# What each provider keeps

Freefall sends your screen, your voice and the text of the app you use to the
providers you pick. This page says what each of them keeps, what Freefall asks
for on your behalf, and what stays on your own disk. It was checked against
the providers' own pages on 2026-12-15; their terms change, so check the links
before you rely on a line here.

## What Freefall asks for

| Provider | Used for | What Freefall sends with each request | What the provider keeps |
|---|---|---|---|
| OpenRouter (default planner) | Planner turns | `provider.zdr: true` and `provider.data_collection: "deny"` (`openrouter_privacy = "zdr"`) | Only hosts with zero data retention get the request. [Provider routing][or-routing], [ZDR][or-zdr] |
| OpenAI Responses (`openai:` planner, Decisions) | Planner, safety checks | `store: false` | No application state. Abuse-monitoring logs up to 30 days unless your organization has Zero Data Retention. [Your data][oai] |
| OpenAI transcription and Realtime | Push-to-talk speech, live mode | (no option) | Abuse-monitoring logs up to 30 days; Realtime is eligible for Zero Data Retention. [Your data][oai] |
| Google Gemini API (`gemini:`, live mode, grounder) | Planner, live mode, finding click targets | (no per-request option) | Paid projects: logs kept up to 55 days by default, settable to 7, 14 or 28 days, and logging can be turned off in AI Studio. Not used for training on paid projects. No self-serve zero retention; Google points to Vertex AI for that. [Logs policy][g-logs], [ZDR][g-zdr] |
| Gemini Live session resumption | Live sessions longer than about 10 minutes | `sessionResumption` | Google keeps the session state for up to 2 hours so a dropped connection can resume. [ZDR][g-zdr] |
| Anthropic (`anthropic:`) | Planner | Prompt caching (`cache_control`) | Cached prompt prefix for minutes; see Anthropic's commercial terms for log retention. |
| Local servers (`ollama:`, `lmstudio:`, `vllm:`) | Anything | Nothing leaves your Mac | Nothing |

### OpenRouter settings

`openrouter_privacy` in `~/.config/freefall/config.toml`:

- `"zdr"` (default): only hosts with zero data retention. If a model has no
  such host, the request fails and the error says so.
- `"deny"`: only hosts that neither store your prompts nor train on them.
- `""`: any host, OpenRouter's normal routing.

A `./freefall.toml` in a working folder cannot change this setting.

### Getting zero retention elsewhere

- **OpenAI**: ask OpenAI sales for Zero Data Retention; once approved, an admin
  turns it on under Settings > Organization > Data controls. Freefall needs no
  change.
- **Google**: the Gemini Developer API offers none; use Vertex AI, or pick
  OpenRouter with `openrouter_privacy = "zdr"` for planner turns.
- **Fully local**: see "Run it fully local" in the README.

## What stays on your Mac

| File | Holds | Default | With zero retention |
|---|---|---|---|
| `~/.freefall/runs/*.jsonl` | Timings and events, one file per run | Typed text is replaced by `[typed N chars]`, keys by `[redacted]`. Prompts, transcripts and model replies are kept. Owner-only, deleted after 30 days. | Only timings, counts and fixed labels. Every other text is `[omitted]`. |
| `~/.freefall/tasks.sqlite` | The command line's task list and notes | Kept | In memory only |
| `~/.freefall/created-paths.json` | Files Full access created | Kept | In memory only |
| `~/.freefall/learning/experience.jsonl` | What Freefall learned from its own tasks: each request (emails, phone and card numbers replaced), the app, each step with typed text replaced by `"…"` and no screen coordinates, and how it ended | Last 1,000 tasks, owner-only. Forget it with `freefall learn --reset` or Settings > Privacy > Forget what Freefall learned | Not written, and not read |
| `~/Library/Application Support/Freefall/history.json` | The app's History | Last 200 tasks | Not written, and deleted when you turn it on |

Turn zero retention on with Settings > Privacy > Zero retention in the app,
`zero_retention = true` in the config file, or `FREEFALL_ZERO_RETENTION=1`.

[or-routing]: https://openrouter.ai/docs/guides/routing/provider-selection
[or-zdr]: https://openrouter.ai/docs/features/zdr
[oai]: https://developers.openai.com/api/docs/guides/your-data
[g-logs]: https://ai.google.dev/gemini-api/docs/logs-policy
[g-zdr]: https://ai.google.dev/gemini-api/docs/zdr
