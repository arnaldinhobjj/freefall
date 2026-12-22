"""Claude plan provider: plans through the user's own Claude Code CLI.

`claude-code:` runs the `claude` program the user already installed and signed
in to, in print mode with JSON lines on stdin and stdout. People with a Claude
plan can then run Freefall without an API key. It is the twin of `chatgpt:`
(chatgpt.py) and shares its rules for finding and trusting the program.

What Freefall does and does not do here:

- It never installs or updates the CLI, and never reads, copies or forwards
  its credentials. The CLI signs in by itself (`claude auth login`).
- It is not an agent here: no built-in tools, no MCP servers, no user or
  project settings, hooks, plugins, skills or CLAUDE.md, no saved session, an
  empty working folder, and Freefall's system prompt instead of its own. The
  CLI reports its tools and MCP servers before it answers; if it has any, or
  tries to use one, the turn is killed and the step fails closed. (Policy
  settings an administrator installed on the computer still apply.)
- The CLI adds a short note of its own to each request (about 450 tokens: the
  date, the working folder, the operating system, and the account's email
  address when it knows it). There is no flag to leave that out.
- Its reply is yielded as plain text, so it goes through the same LineParser,
  safety gate and mode as every other provider's.

Each `stream()` call is one process with one turn, so nothing from one turn
can reach another. Starting the CLI takes about as long as the model's first
words, so a spare is started ahead: when the user begins to talk (`prewarm`)
and once a turn has begun to answer. A spare has been sent nothing but the
fixed system prompt. It ends when unused for SPARE_IDLE_S, when the event loop
closes, at exit, and, because its stdin closes, when the brain dies.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import signal
import subprocess
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .base import Frame, Message, ModelRefused, ProviderError, StreamTiming, ToolSpec
from .chatgpt import _ENV_KEEP as _CODEX_ENV
from .chatgpt import child_env as cli_env
from .chatgpt import find_cli, ownership_issue

# Time from a warm process to the first command, and clicks that hit a 17-pixel
# link in a dense table at 1280x831 (2026-12, effort low): opus 0.76 s, 44 of
# 44; sonnet 0.73 s, 52 of 58; haiku 0.61 s, 41 of 58. A miss costs a whole
# turn, or hits the wrong row.
DEFAULT_MODEL = "opus"
EFFORT = "low"
SPARE_IDLE_S = 300.0  # an idle CLI holds about 130 MB
MAX_SPARES = 3  # the planner's prompt with and without an element table, and a decider's
MAX_RETRIES = 3  # of the CLI's own retries, before the user hears about it
CLI_MAX_EDGE = 2000  # pixels; the CLI scales longer images down itself (measured)
SCALED_EDGE = 1568
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*$")

SIGN_IN_HINT = "Run `claude auth login` in Terminal and sign in with your Claude account."
UPDATE_HINT = "Update it with `claude update` and try again."


def install_hint() -> str:
    if ownership_issue():
        return ("Freefall could not find a trusted Claude Code because file ownership checks are unavailable on this "
                "platform. Choose another provider.")
    return ("Freefall could not find a trusted Claude Code program. Install it yourself (see claude.com/claude-code), "
            "run `claude auth login`, or set claude_bin / FREEFALL_CLAUDE_BIN to its absolute path.")


# ------------------------------------------------------------------ finding the CLI
# What the CLI gets from the environment, by name. HOME and USER find its own
# stored sign-in (USER names the macOS Keychain entry); CLAUDE_CONFIG_DIR is
# where it lives when the user moved it. The rest is locale, proxy and
# certificate settings. No API key and no token: ANTHROPIC_API_KEY would
# silently bill the API account instead of the plan.
ENV_KEEP = frozenset(_CODEX_ENV - {"CODEX_HOME"} | {"CLAUDE_CONFIG_DIR", "NODE_EXTRA_CA_CERTS"})
# No self-update, telemetry or other side traffic from a process that lives for one turn.
_ENV_SET = {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}


def find_claude(config: Any = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> str | None:
    """The user's Claude Code program (`find_cli`), or what `claude_bin` /
    FREEFALL_CLAUDE_BIN names."""
    env = os.environ if env is None else env
    explicit = (getattr(config, "claude_bin", "") or env.get("FREEFALL_CLAUDE_BIN") or "").strip()
    return find_cli("claude", explicit, env, home, [str((home or Path.home()) / ".claude/local")])


def child_env(claude: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    return cli_env(claude, env, keep=ENV_KEEP) | _ENV_SET


def _run(argv: list[str], timeout: float = 15) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=child_env(argv[0]), cwd=str(Path.home()))
    except (OSError, subprocess.SubprocessError):
        return None


def login_status(claude: str, run: Callable[..., Any] = _run) -> str:
    """"signed-in", "signed-out" or "unknown". Runs `claude auth status` and
    keeps one yes or no from it; the output itself (it can name the account)
    is never returned or printed."""
    r = run([claude, "auth", "status"])
    if r is None:
        return "unknown"
    try:
        logged_in = json.loads(r.stdout).get("loggedIn")
    except (TypeError, ValueError, AttributeError):
        return "unknown"
    return {True: "signed-in", False: "signed-out"}.get(logged_in, "unknown") if isinstance(logged_in, bool) else "unknown"


def launch_argv(claude: str, model: str, system: str) -> list[str]:
    """The locked-down command line. The system prompt is Freefall's fixed text;
    the task and the screenshot go through stdin, never through arguments."""
    return [
        claude, "--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--include-partial-messages",
        "--tools", "",  # no built-in tools
        "--strict-mcp-config",  # and no --mcp-config: no MCP servers
        "--setting-sources", "",  # no user, project or local settings, so no hooks
        "--safe-mode",  # no CLAUDE.md, skills, plugins, hooks or custom agents
        "--disable-slash-commands", "--no-chrome", "--no-session-persistence",
        "--permission-mode", "dontAsk",  # anything that would ask is refused
        "--model", model, "--effort", EFFORT,
        "--system-prompt", system,
    ]


# ------------------------------------------------------------------------- process
_LIVE: set[int] = set()  # process groups that may still run


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (OSError, AttributeError):
        pass


@atexit.register
def _kill_leftovers() -> None:
    for pid in list(_LIVE):
        _kill_group(pid)


class ClaudeProcess:
    """One CLI process for one turn, in its own process group."""

    def __init__(self, argv: Sequence[str], cwd: str):
        self.argv, self.cwd = list(argv), cwd
        self.loop = asyncio.get_running_loop()
        self.proc: asyncio.subprocess.Process | None = None
        self._err: deque[str] = deque(maxlen=20)
        self._watch: asyncio.Task | None = None

    async def start(self) -> None:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv, cwd=self.cwd, env=child_env(self.argv[0]), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=32 * 1024 * 1024,
                start_new_session=True,
            )
        except OSError as exc:
            raise ProviderError(f"could not start Claude Code ({exc.strerror or exc})") from exc
        _LIVE.add(self.proc.pid)
        self._watch = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while line := await self.proc.stderr.readline():
                self._err.append(line.decode("utf-8", "replace").strip())
        except ValueError:
            pass  # an endless line: only the tail matters
        await self.proc.wait()
        _LIVE.discard(self.proc.pid)  # the number can belong to another program now

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def send(self, msg: dict) -> None:
        assert self.proc and self.proc.stdin
        try:
            self.proc.stdin.write((json.dumps(msg, separators=(",", ":")) + "\n").encode())
            await self.proc.stdin.drain()
        except (OSError, RuntimeError):
            pass  # it has gone: recv() sees the end and says why

    async def recv(self) -> dict | None:
        """The next message, or None when the process has closed its output."""
        assert self.proc and self.proc.stdout
        while True:
            try:
                line = await self.proc.stdout.readline()
            except ValueError as exc:
                raise ProviderError("Claude Code sent a message Freefall could not read") from exc
            if not line:
                return None
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                return msg

    async def why_gone(self) -> str:
        """One sentence for a CLI that ended before it answered."""
        if self._watch:
            await asyncio.wait({self._watch}, timeout=1)
        tail = " | ".join([x for x in self._err if x][-3:])[-300:]
        if "unknown option" in tail or "unknown argument" in tail:
            return f"this Claude Code is too old for Freefall. {UPDATE_HINT}"
        return "Claude Code stopped before it finished" + (f": {tail}" if tail else ". Try again.")

    def kill(self) -> None:
        """End it and anything it started, now. Safe to call twice."""
        if self.proc is not None and self.alive:
            _kill_group(self.proc.pid)

    async def finish(self) -> None:
        """Let it exit by itself (it may be saving a renewed sign-in), then make sure."""
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), 2)
        except (TimeoutError, OSError):
            pass
        finally:
            self.kill()
        await self.proc.wait()


# -------------------------------------------------------------------------- spares
_Key = tuple[str, ...]  # working folder, then the command line
_SPARES: dict[_Key, tuple[ClaudeProcess, asyncio.Task]] = {}
_TASKS: set[asyncio.Task] = set()


def _background(coro: Any) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return task


async def _expire(key: _Key, proc: ClaudeProcess) -> None:
    """End an unused spare; also when the event loop shuts down and cancels this."""
    try:
        await asyncio.sleep(SPARE_IDLE_S)
    finally:
        if _SPARES.get(key, (None,))[0] is proc:
            del _SPARES[key]
            proc.kill()
            assert proc.proc
            await proc.proc.wait()


def _take_spare(key: _Key) -> ClaudeProcess | None:
    proc, timer = _SPARES.pop(key, (None, None))
    if proc is None or timer is None:
        return None
    if proc.loop is not asyncio.get_running_loop():
        proc.kill()
        return None
    timer.cancel()
    return proc if proc.alive else None


async def _keep_spare(key: _Key) -> None:
    held = _SPARES.get(key)
    if held and held[0].alive and held[0].loop is asyncio.get_running_loop():
        return
    if held:
        _SPARES.pop(key)[0].kill()
    proc = ClaudeProcess(key[1:], key[0])
    await proc.start()
    if key in _SPARES:  # another turn was quicker
        proc.kill()
        return
    while len(_SPARES) >= MAX_SPARES:
        _SPARES.pop(next(iter(_SPARES)))[0].kill()
    _SPARES[key] = (proc, _background(_expire(key, proc)))


async def close_all() -> None:
    """Stop every spare and wait for finished turns to leave (tests, shutdown)."""
    while _TASKS:
        for _, timer in list(_SPARES.values()):
            timer.cancel()
        await asyncio.gather(*_TASKS, return_exceptions=True)


# ------------------------------------------------------------------------ provider
def fit_images(images: Sequence[Frame]) -> tuple[list[Frame], str]:
    """Frames the CLI passes on as they are, and a note about those that had to
    shrink. It scales a longer image down by itself without telling the model
    the new size, and clicks then land short. Freefall's own frames are at most
    1280 pixels, so this is for a larger `max_edge`."""
    from ..brain.images import for_model

    out, note = [], ""
    for i, f in enumerate(images, 1):
        small = for_model(f, SCALED_EDGE) if max(f.width, f.height) > CLI_MAX_EDGE else f
        out.append(small)
        if small is not f:
            note += (f"\n\nImage {i} was scaled down to {small.width}x{small.height} for you, but the screen is "
                     f"{f.width}x{f.height}. Write every X Y in the {f.width}x{f.height} space: multiply what you "
                     f"measure in the image by {f.width / small.width:.4f}.")
    return out, note


def build_input(messages: Sequence[Message], images: Sequence[Frame]) -> tuple[str, dict]:
    """(system prompt, stdin message). Images go inline, never to disk."""
    images, note = fit_images(images)
    system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
    convo = [m for m in messages if m.role != "system" and m.content]
    text = convo[0].content if len(convo) == 1 else "\n\n".join(f"[{m.role}]\n{m.content}" for m in convo)
    blocks: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": f.mime, "data": f.b64()}}
                          for f in images]
    blocks.append({"type": "text", "text": text or "Look at the screen and choose the next commands."})
    blocks[-1]["text"] += note
    return system, {"type": "user", "message": {"role": "user", "content": blocks}}


def error_sentence(kind: str, detail: str) -> str:
    """What the CLI said went wrong -> one plain sentence with what to do."""
    low = detail.lower()
    if kind in ("authentication_failed", "oauth_org_not_allowed") or "/login" in low or "not logged in" in low:
        return f"Claude Code is not signed in. {SIGN_IN_HINT}"
    if kind in ("rate_limit", "billing_error") or "limit reached" in low or "hit your" in low:
        said = f" (Claude says: {detail[:160]})" if detail else ""
        return f"Your Claude plan's usage limit is reached{said}. Wait for it to reset or pick another model in Settings."
    if kind == "model_not_found":
        return "Claude Code does not offer this model. Pick another, for example claude-code:sonnet."
    if kind in ("overloaded", "server_error"):
        return "Claude is overloaded or has a problem right now. Try again in a minute."
    return f"Claude Code could not answer: {detail[:200] or kind or 'unknown error'}"


def _fail_closed(what: str) -> ProviderError:
    return ProviderError(f"Claude Code {what}, which Freefall does not allow; the step was stopped")


class ClaudeCodeProvider:
    """Plans with the user's Claude plan through their own Claude Code."""

    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(self, model: str = "", *, claude_bin: str | None = None, workdir: str,
                 turn_timeout_s: float = 90.0):
        self.model = DEFAULT_MODEL if model in ("", "default") else model
        if not _MODEL.match(self.model):
            raise ValueError(f"not a Claude model name: {self.model!r}")
        self.name = f"claude-code:{self.model}"
        self.claude_bin = claude_bin
        self.workdir = workdir
        self.turn_timeout_s = turn_timeout_s
        self.timing = StreamTiming()

    def _key(self, system: str) -> _Key:
        if not self.claude_bin:
            raise ProviderError(install_hint())
        Path(self.workdir).mkdir(mode=0o700, parents=True, exist_ok=True)
        return (self.workdir, *launch_argv(self.claude_bin, self.model, system))

    async def prewarm(self, messages: Sequence[Message]) -> None:
        """Start the program for a request that is coming. Sends nothing."""
        await _keep_spare(self._key(build_input(messages, ())[0]))

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        system, request = build_input(messages, images)
        key = self._key(system)
        # A deadline per read, not asyncio.timeout(): that would span the
        # yields below and could cancel the brain's own task.
        deadline = asyncio.get_running_loop().time() + self.turn_timeout_s

        async def within(awaitable: Any) -> Any:
            return await asyncio.wait_for(awaitable, max(0.01, deadline - asyncio.get_running_loop().time()))

        proc = _take_spare(key)
        spare = proc is not None
        if proc is None:
            proc = ClaudeProcess(key[1:], key[0])
        finished = False
        try:
            if not spare:
                await proc.start()
            await within(proc.send(request))
            msg = await within(proc.recv())
            if msg is None and spare:  # the spare died while it waited: once more with a new one
                proc.kill()
                proc = ClaudeProcess(key[1:], key[0])
                await proc.start()
                await within(proc.send(request))
                msg = await within(proc.recv())
            checked = False  # the CLI has shown that it has no tools
            sent = False
            while True:
                if msg is None:
                    raise ProviderError(await proc.why_gone())
                kind = msg.get("type")
                if kind == "system" and msg.get("subtype") == "init":
                    if msg.get("tools") != [] or msg.get("mcp_servers") != []:
                        raise _fail_closed("started with tools or MCP servers on")
                    checked = True
                elif kind == "system" and msg.get("subtype") == "api_retry":
                    if (msg.get("attempt") or 0) >= MAX_RETRIES:
                        raise ProviderError(error_sentence(
                            str(msg.get("error") or ""), "it cannot reach Claude. Check the internet connection."))
                elif kind == "stream_event":
                    text = self._event(msg.get("event") or {}, sent)
                    if text:
                        if not checked:
                            raise _fail_closed("answered before it listed its tools")
                        self.timing.mark_token()
                        if not sent:
                            sent = True
                            _background(_keep_spare(key))  # for the next turn, while this one is carried out
                        yield text
                    if (msg.get("event") or {}).get("type") == "message_stop":
                        finished = True
                        return
                elif kind == "assistant":
                    text = self._whole_message(msg)
                    if text and not sent and self.timing.headers_at is None:
                        # Not streamed (the CLI fell back to a plain request).
                        if not checked:
                            raise _fail_closed("answered before it listed its tools")
                        self.timing.mark_token()
                        sent = True
                        yield text
                elif kind == "result":
                    if msg.get("is_error"):
                        raise ProviderError(error_sentence("", str(msg.get("result") or msg.get("subtype") or "")))
                    finished = True
                    return
                elif kind in ("user", "control_request"):  # a tool result, or a question about using a tool
                    raise _fail_closed("tried to use a tool")
                msg = await within(proc.recv())
        except TimeoutError as exc:
            raise ProviderError(f"Claude Code took longer than {self.turn_timeout_s:.0f} s. Try again.") from exc
        finally:
            if finished:
                _background(proc.finish())
            else:
                proc.kill()  # stopped (Esc twice, a new request) or failed: at once
            self.timing.mark_done()

    def _event(self, ev: dict, sent: bool) -> str:
        """One API stream event -> its text, if any."""
        kind = ev.get("type")
        if kind == "message_start":
            if sent:  # a retry would run the same commands twice
                raise ProviderError("Claude Code started its answer over; the step was stopped. Try again.")
            self.timing.mark_headers()
            usage = (ev.get("message") or {}).get("usage") or {}
            self.timing.input_tokens = sum(usage.get(k) or 0 for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        elif kind == "content_block_start":
            block = (ev.get("content_block") or {}).get("type")
            if block not in ("text", "thinking", "redacted_thinking"):
                raise _fail_closed(f"started a {block} step")
        elif kind == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "text_delta":
                return str(delta.get("text") or "")
        elif kind == "message_delta":
            stop = (ev.get("delta") or {}).get("stop_reason")
            self.timing.output_tokens = (ev.get("usage") or {}).get("output_tokens")
            if stop == "refusal":
                raise ModelRefused("Claude refused this request.")
            if stop not in (None, "end_turn", "stop_sequence"):
                self.timing.truncated = True
        return ""

    @staticmethod
    def _whole_message(msg: dict) -> str:
        message = msg.get("message") or {}
        blocks = [b for b in message.get("content") or [] if isinstance(b, dict)]
        text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
        if msg.get("error") or message.get("model") == "<synthetic>":  # the CLI's words, not the model's
            raise ProviderError(error_sentence(str(msg.get("error") or ""), text))
        for b in blocks:
            if b.get("type") not in ("text", "thinking", "redacted_thinking"):
                raise _fail_closed(f"started a {b.get('type')} step")
        return text


def create(model: str, config: Any) -> ClaudeCodeProvider:
    data_dir = Path(getattr(config, "data_dir", "") or Path.home() / ".freefall").expanduser()
    return ClaudeCodeProvider(model, claude_bin=find_claude(config), workdir=str(data_dir / "claude-workdir"))
