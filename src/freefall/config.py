"""Typed configuration from TOML + environment + CLI overrides.

Lookup order (later wins): defaults, ~/.config/freefall/config.toml,
./freefall.toml, environment (FREEFALL_*), CLI flags. The
working-directory file may not set keys, endpoints or safety settings
(CWD_CONFIG_UNTRUSTED).

API keys are never stored in config. Config only names the environment
variable that holds each key, so `secret-run exec --use NAME` style injection
works without the key touching disk.
"""
from __future__ import annotations

import ipaddress
import logging
import math
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# vendor -> env var names tried in order
DEFAULT_KEY_ENVS: dict[str, list[str]] = {
    "openai": ["OPENAI_API_KEY"],
    "anthropic": ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "openrouter": ["OPENROUTER_API_KEY"],
    "openai-compatible": ["OPENAI_COMPATIBLE_API_KEY"],
    "deepgram": ["DEEPGRAM_API_KEY"],
    "typesafe": ["TYPESAFE_API_KEY"],
    "dashscope": ["DASHSCOPE_API_KEY"],
    # Bearer key of a dexter-server started with DEXTER_SERVER_KEY (optional).
    "dexter": ["FREEFALL_DEXTER_KEY"],
}

DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
    "vllm": "http://localhost:8000/v1",
    "openai-compatible": "http://localhost:8000/v1",
}

FREEFALL_ENVS = {
    "FREEFALL_POINTER": "pointer",
    "FREEFALL_DEXTER_URL": "dexter_url",
    "FREEFALL_POINTER_GUARD_BOX": "pointer_guard_box",
    "FREEFALL_DEXTER_ALLOW_CLEARTEXT": "dexter_allow_cleartext",
}

CWD_CONFIG = Path("freefall.toml")
CONFIG_PATHS = [
    Path.home() / ".config" / "freefall" / "config.toml",
    CWD_CONFIG,
]
# A config file in the working directory can ride along with a cloned repo.
# It may not reroute API traffic or screen frames, pick which env vars are
# read as keys, weaken the safety check, or choose a program to run (codex_bin, claude_bin).
# The user config and an explicit --config path keep full trust; environment
# variables still apply.
CWD_CONFIG_UNTRUSTED = frozenset({
    "zero_retention", "openrouter_privacy", "base_urls", "keys", "key_envs", "decider", "risk_check", "risk_threshold", "risk_timeout_s", "risk_remote",
    "confirmations", "review_pause_s",
    # data_dir holds your standing instructions; the others are how Freefall
    # behaves around you, not a project's business.
    # data_dir holds your standing instructions and the list of files Full access
    # may delete without asking: a checkout must not supply its own.
    "data_dir", "resume_after_takeover", "live_reminder_min", "notes_stay",
    "pointer", "pointer_guard_box", "dexter_url", "dexter_allow_cleartext", "codex_bin", "claude_bin",
    # Where run logs go, whether there are any, and which old ones are deleted.
    "runs_dir", "log_sessions", "runs_keep_days", "runs_keep_files",
})
# It may turn these on (or off, for learn) but never undo your choice.
CWD_CONFIG_KEEP = {"offline": True, "redact_pii": True, "learn": False}
# How much one task may do: a checkout may lower these, never raise them.
CWD_CONFIG_CAPS = ("max_turns", "max_seconds", "max_actions", "pointer_max_presses", "pointer_max_seconds")


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # any other name may resolve off this Mac


def check_base_url(vendor: str, url: str) -> None:
    """Raise ValueError for a provider URL that would leak keys or screenshots.

    Keys and frames go to this URL. Credentials in the URL end up in logs, and
    cleartext http to another host sends both over the network unencrypted.
    The error never echoes the URL, which may hold a credential.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises on a malformed port
    except ValueError:
        raise ValueError(f"base URL for {vendor!r} is not a valid URL") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"base URL for {vendor!r} must not contain credentials")
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"base URL for {vendor!r} must be an http:// or https:// URL")
    if parts.scheme == "http" and not _is_loopback(host) and os.environ.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") != "1":
        raise ValueError(
            f"base URL for {vendor!r} uses cleartext http:// to {host!r}, which would send keys and screenshots "
            "unencrypted; use https://, an SSH tunnel to a local port, or set FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1"
        )


@dataclass
class Config:
    provider: str = "openrouter:google/gemini-3.1-flash-lite"
    decider: str = "openai:gpt-6-luna"
    dry_run: bool = True

    # Latency budget: "fast" sends smaller, lower-quality screenshots (less
    # upload, fewer image tokens, quicker first line), "accurate" larger and
    # sharper ones, "balanced" the defaults below. It changes only the
    # settings you left at their defaults (LATENCY_PRESETS).
    latency: str = "balanced"

    # capture
    max_edge: int = 1280
    fps: float = 4.0
    jpeg_quality: int = 70
    change_threshold: float = 1.5  # mean abs diff (0..255) on a small gray thumbnail
    heartbeat_s: float = 2.0  # keep a frame at least this often even if unchanged
    ring_size: int = 8
    display: int = 0  # 0 = display under the cursor, else CGDirectDisplayID index (1-based)
    exclude_bundle_ids: list[str] = field(default_factory=list)
    # Apps by name ("Mail", "Slack"): Freefall never clicks, types or presses
    # keys in a blocked app, and with allowed_apps set, in no other app.
    blocked_apps: list[str] = field(default_factory=list)
    allowed_apps: list[str] = field(default_factory=list)

    # brain
    # Room for a long task. Loops end much sooner (Brain._loop, _failed_turns).
    max_turns: int = 40
    max_seconds: float = 600.0
    max_actions: int = 150  # runaway cap: actions one task may send (0 = no cap)
    max_tokens: int = 600
    frames_per_turn: int = 1
    # First planner turn: cap the screenshot's long edge here when the model
    # writes on the 0-1000 grid and has an element table (0 = off).
    first_turn_max_edge: int = 768
    # Push to talk: send the planner the start of its next request (system
    # prompt and screenshot) while the user speaks, so the provider can cache
    # it. Costs one extra small request per push to talk.
    prewarm_planner: bool = True
    # OpenRouter: try the model's hosts fastest first ("latency"), or
    # "throughput", "price"; "" = OpenRouter's default routing.
    openrouter_sort: str = "latency"
    # Guide mode coaching: show one step, wait for the user to do it (up to
    # guide_coach_wait_s), then show the next. False: answer once and stop.
    guide_coach: bool = True
    guide_coach_wait_s: float = 90.0
    # OpenRouter data retention: "zdr" = only hosts with zero data retention,
    # "deny" = only hosts that neither store prompts nor train on them,
    # "" = any host. DATA-RETENTION.md lists what each provider keeps.
    openrouter_privacy: str = "zdr"
    app_response_timeout_s: float = 1.5
    coordinate_space: str = "auto"  # how the planner writes X Y: auto (per provider) | pixels | norm1000

    # safety
    risk_threshold: float = 0.6  # normalized 0..1; at or above needs confirmation
    risk_timeout_s: float = 2.5
    risk_check: str = "mutating"  # "mutating" | "off"
    # "flagged": the remote decider judges only actions the offline check
    # flags (send, delete, pay, credentials); the rest run at once.
    # "always": every checked action waits for the remote decider.
    risk_remote: str = "flagged"
    # Ask before irreversible, high-risk actions (send, delete, pay,
    # credentials). False: never ask; deny rules still apply. A client can
    # turn it off per session (session.create `confirmations: false`).
    confirmations: bool = True
    # Full access: before a step that sends a message or posts, or deletes
    # something Freefall made, it says "Sending in 3 seconds" and waits this
    # long so Stop, Esc twice, moving the mouse or "stop"/"wait" can still
    # cancel it (as Skydive pauses before sends and deletes). 0 = no pause.
    review_pause_s: float = 3.0
    # Drive mode: when you move the mouse or type during a task, Freefall
    # pauses and carries on once you stop (as Skydive does). False: the task
    # ends, as before. Esc twice always ends it.
    resume_after_takeover: bool = True

    # Notes and marks Freefall draws (callouts, circles, arrows, highlights,
    # labels) stay on screen until you clear them: ask ("clear"), press Esc,
    # or click the X that shows when the pointer is over one (as Skydive
    # does). False: they fade after a few seconds, as before.
    notes_stay: bool = True

    # pointer lane: the planner writes `point "Click the Apply button"` and a
    # pointer model does the mouse work. Off unless set. FREEFALL_POINTER and
    # FREEFALL_DEXTER_URL set these from the environment.
    pointer: str = ""  # "" | "dexter" | "dexter:ws://host:port/ws" | "grounder" | "grounder:<provider spec>"
    dexter_url: str = ""
    pointer_max_seconds: float = 20.0
    # When the screen does not show the effect, Dexter presses again. Cap it.
    pointer_max_presses: int = 2
    # "x0,y0,x1,y1" in frame pixels (with a target app the frame is the app
    # crop, so these are crop-relative): refuse any frame lit outside this box
    # (privacy.check). For benches and tests against one fixture app.
    pointer_guard_box: str = ""
    # ws:// to a host that is not this Mac is refused unless this is set.
    dexter_allow_cleartext: bool = False

    # voice
    stt: str = "openai:gpt-4o-mini-transcribe"
    # Push to talk: stream audio to this realtime transcriber while the talk
    # keys are held ("" = off). Any failure falls back to `stt` on the same audio.
    stt_stream: str = "openai-realtime:gpt-live-transcribe"
    stt_stream_timeout_s: float = 2.5
    # Push to talk in Full access, Guide and Dry-run: transcribe the audio so
    # far every partial_every_s and start planning and acting as soon as the
    # decider judges it a complete request (p >= partial_threshold). The
    # final transcript then updates the running task. Needs a decider key.
    start_on_partial: bool = True
    partial_threshold: float = 0.7
    partial_every_s: float = 1.0

    # live mode (README: Live mode)
    # "local" (default): hands free with no key; a voice detector on this
    # machine, `stt` for each utterance, and a check that it was meant for
    # Freefall before the planner runs it. Cloud: "gemini-live:gemini-4-live",
    # "openai-realtime:gpt-realtime-2.1".
    live_provider: str = "local"
    # Local Live: the text model that judges "was that meant for Freefall?".
    # "" = the planner (already loaded: no second large model in memory).
    live_listen_model: str = ""
    grounder: str = "gemini-computer-use:gemini-3.5-flash-lite"  # "" = AX only
    live_silence_ms: int = 300  # end-of-speech silence before the live model answers
    # "continuous": a steady low-frame-rate video of the whole screen (about 1
    # fps while you talk or it acts, one frame every 3 s when idle);
    # "changes": only changed frames, small changes as crops (fewer tokens).
    live_video: str = "continuous"

    # Live keeps the microphone on: remind you every so many minutes. 0 = never.
    live_reminder_min: float = 60.0

    # ChatGPT plan (provider "chatgpt:"): runs the user's own Codex CLI. Off
    # unless that provider is picked. "" = find a trusted `codex` in the usual
    # install folders, then absolute PATH folders; else an absolute path. Never
    # installed or downloaded by Freefall, and never set by ./freefall.toml.
    codex_bin: str = ""
    codex_effort: str = "low"  # reasoning effort per planner turn; "" = the model's default
    # Claude plan (provider "claude-code:"): runs the user's own Claude Code
    # CLI, with the same rules as codex_bin ("" = find a trusted `claude`).
    claude_bin: str = ""

    # storage
    # Run logs hold typed text and prompts: owner-only, under ~/.freefall by
    # default (not the working directory), and pruned when a new log starts.
    runs_dir: str = str(Path.home() / ".freefall" / "runs")
    runs_keep_days: int = 30  # delete logs older than this; 0 = keep forever
    runs_keep_files: int = 500  # keep at most this many logs; 0 = no limit
    log_sessions: bool = False  # serve: write one JSONL timing log per app session to runs_dir
    # Zero retention: nothing the user said or typed, no prompt and no model
    # reply is written to disk. Run logs keep only timings, counts and fixed
    # labels; the task list lives in memory; Full access forgets the files
    # it created when the brain stops. Typed text and keys are scrubbed from
    # run logs either way (telemetry.scrub).
    zero_retention: bool = False
    data_dir: str = str(Path.home() / ".freefall")

    # Background mode reliability (server/bgverify.py). After an
    # accessibility press, wait up to bg_verify_s for the screen to change;
    # when it did not, a low-risk press is sent once more as events to the
    # app's process. bg_stats counts how each app's actions went in
    # data_dir/background-stats.json (counts only; off under zero retention).
    bg_verify: bool = True
    bg_verify_s: float = 0.8
    bg_stats: bool = True

    # Self-improvement (learn.py): record how each task went in
    # data_dir/learning/experience.jsonl (no typed text, PII redacted) and
    # give the planner lessons from it: requests like this one that worked,
    # controls that worked per app, and known dead ends. Lessons are hints
    # only; the safety gate checks every step as always. Off under zero
    # retention. `freefall learn --reset` forgets everything learned.
    learn: bool = True
    learn_examples: int = 2  # earlier successful tasks shown per request (0 = none)

    key_envs: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_KEY_ENVS.items()})
    base_urls: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_BASE_URLS))
    # Offline: this process reaches only localhost (offline.py). Local models
    # only; cloud providers fail with an offline-mode error.
    offline: bool = False
    # Replace emails, phone, card, SSN and IBAN numbers in the accessibility
    # text sent to models. Screenshots are not changed (pii.py).
    redact_pii: bool = False
    # `freefall stats` cost: provider string -> [USD per million input
    # tokens, USD per million output tokens]. Prices change, so none are built in.
    prices: dict[str, list[float]] = field(default_factory=dict)

    # ---- secrets (never stored, read from env at call time) ----
    def api_key(self, vendor: str) -> str | None:
        for name in self.key_envs.get(vendor, []):
            # A line break or space pasted with the key is not part of it, and
            # an HTTP header cannot carry it.
            value = os.environ.get(name, "").strip()
            if value:
                return value
        return None

    def api_key_source(self, vendor: str) -> str | None:
        """Name of the env var that supplies the key (never the value)."""
        for name in self.key_envs.get(vendor, []):
            if os.environ.get(name, "").strip():
                return name
        return None

    def base_url(self, vendor: str) -> str:
        env = os.environ.get(f"FREEFALL_{vendor.upper().replace('-', '_')}_BASE_URL")
        url = (env or self.base_urls.get(vendor) or "").rstrip("/")
        if url:
            check_base_url(vendor, url)
        return url

    def set_key_env(self, vendor: str, env_name: str) -> None:
        from .redact import remember_env

        remember_env(env_name)  # its value is scrubbed from provider errors
        envs = self.key_envs.setdefault(vendor, [])
        if env_name in envs:
            envs.remove(env_name)
        envs.insert(0, env_name)

    def public_dict(self) -> dict[str, Any]:
        """Config for logs. Contains env var names only, never values."""
        return {f.name: getattr(self, f.name) for f in fields(self)}


def _checked(key: str, current: Any, value: Any) -> Any:
    """Validate one TOML value against the field it sets.

    tomllib keeps strings, numbers and booleans apart, so without this a
    quoted number is stored as a str and only crashes where it is used
    (range(max_turns + 1), deque(maxlen=...), asyncio.timeout(...),
    risk >= threshold). Ints are allowed for float fields: TOML users write
    fps = 4, not 4.0.
    """
    if isinstance(current, bool):
        expected, ok = "a boolean", isinstance(value, bool)
    elif isinstance(current, int):
        expected, ok = "an integer", isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(current, float):
        expected, ok = "a number", isinstance(value, (int, float)) and not isinstance(value, bool)
        ok = ok and not math.isnan(value)
        if ok:
            value = float(value)
    elif isinstance(current, str):
        expected, ok = "a string", isinstance(value, str)
    elif isinstance(current, list):
        expected, ok = (
            "a list of strings",
            isinstance(value, list) and all(isinstance(item, str) for item in value),
        )
    elif isinstance(current, dict):
        expected, ok = "a table", isinstance(value, dict)
    else:
        return value
    if not ok:
        raise ValueError(f"config {key!r} must be {expected}, got {value!r}")
    return value


# Config files carry `config_version`; files written before it existed are
# version 0. Each MIGRATIONS[n] turns a version-n table into version n+1
# (renamed or reshaped keys) in memory, so an old file keeps working after an
# upgrade without Freefall rewriting it.
CONFIG_VERSION = 1
MIGRATIONS: dict[int, Any] = {
    0: lambda data: data,  # version 0 -> 1: no key changed; only the version is new
}


def migrate(data: dict[str, Any], source: str = "config") -> dict[str, Any]:
    """`data` (one config file's table) brought to CONFIG_VERSION."""
    data = dict(data)
    raw = data.pop("config_version", 0)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise ValueError(f"config_version must be a whole number, got {raw!r}")
    if raw > CONFIG_VERSION:
        log.warning("%s has config_version %d, newer than this Freefall (%d): unknown settings are ignored",
                    source, raw, CONFIG_VERSION)
        return data
    for v in range(raw, CONFIG_VERSION):
        data = MIGRATIONS[v](data)
    return data


def _apply(cfg: Config, data: dict[str, Any], explicit: set[str] | None = None, source: str = "") -> None:
    names = {f.name for f in fields(cfg)}
    unknown = sorted(k for k in data if k.replace("-", "_") not in names | {"keys", "config_version"})
    if unknown and source:
        log.warning("%s: unknown setting(s) ignored: %s", source, ", ".join(unknown))
    for key, value in data.items():
        key = key.replace("-", "_")
        if explicit is not None:
            explicit.add(key)
        if key == "keys" and isinstance(value, dict):
            for vendor, env_name in value.items():
                cfg.set_key_env(vendor, str(env_name))
        elif key == "key_envs" and isinstance(value, dict):
            from .redact import remember_env

            for vendor, env_names in value.items():
                listed = [env_names] if isinstance(env_names, str) else env_names
                if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
                    raise ValueError(f"key_envs.{vendor} must be an env var name or a list of names, got {env_names!r}")
                for n in listed:
                    remember_env(n)  # its value is scrubbed from provider errors
                cfg.key_envs[vendor] = list(listed)
        elif key == "base_urls" and isinstance(value, dict):
            cfg.base_urls.update({k: str(v) for k, v in value.items()})
        elif key == "prices":
            if not isinstance(value, dict) or not all(
                isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                            and x >= 0 for x in v)
                for v in value.values()
            ):
                raise ValueError('prices must map provider strings to [input, output] USD per million tokens')
            cfg.prices.update({str(k): [float(v[0]), float(v[1])] for k, v in value.items()})
        elif key in names:
            setattr(cfg, key, _checked(key, getattr(cfg, key), value))


def _coerce(current: Any, raw: str) -> Any:
    if isinstance(current, bool):
        word = raw.strip().lower()
        if word in {"1", "true", "yes", "y", "on"}:
            return True
        if word in {"0", "false", "no", "n", "off"}:
            return False
        # Never guess: "ture" read as off would turn the confirmations off.
        raise ValueError("must be 1/true/yes/y/on or 0/false/no/n/off")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError:
            raise ValueError("must be a whole number") from None
    if isinstance(current, float):
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if math.isnan(value):  # compares false with everything, so a nan threshold never asks
            raise ValueError("must be a number")
        return value
    if isinstance(current, list):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw


def _set_from_env(cfg: Config, name: str, env: str, explicit: set[str]) -> None:
    """Set `name` from env var `env` when it is set. An empty value counts as
    unset, except for text settings and lists, where it means "none"."""
    raw, current = os.environ.get(env), getattr(cfg, name)
    if raw is None or isinstance(current, dict) or (isinstance(current, (int, float)) and not raw.strip()):
        return
    try:
        setattr(cfg, name, _coerce(current, raw))
    except ValueError as exc:
        raise ConfigError(f"{env} {exc}, got {raw!r}") from None
    explicit.add(name)


class ConfigError(ValueError):
    """A config file or FREEFALL_* variable could not be read or parsed."""


def _untrusted(data: dict[str, Any]) -> dict[str, Any]:
    """Drop keys a working-directory config may not set, and say which."""
    dropped = [k for k in data if str(k).replace("-", "_") in CWD_CONFIG_UNTRUSTED]
    if dropped:
        log.warning("ignoring %s from ./freefall.toml (a working-directory config may not change keys, "
                    "endpoints or safety checks; use the user config or --config)", ", ".join(dropped))
    return {k: v for k, v in data.items() if k not in dropped}


def _only_tighten(cfg: Config, data: dict[str, Any]) -> dict[str, Any]:
    """A working-directory config may add privacy and app limits to the ones
    in `cfg` (your own config), never lift them."""
    out, kept = {}, []
    for key, value in data.items():
        name = key.replace("-", "_")
        current = getattr(cfg, name, None)
        if name in CWD_CONFIG_KEEP and current is CWD_CONFIG_KEEP[name] and value is (not current):
            kept.append(key)
            continue
        if name in CWD_CONFIG_CAPS and isinstance(value, (int, float)) and isinstance(current, (int, float)):
            no_cap = name == "max_actions"  # there, 0 means no limit
            if (value > current and not (no_cap and current == 0)) or (no_cap and value <= 0 < current):
                kept.append(key)
                continue
        if name == "allowed_apps" and current and isinstance(value, list) and all(isinstance(v, str) for v in value):
            if not value:  # an empty list means no limit
                kept.append(key)
                continue
            from .safety.gate import app_name

            wanted = {app_name(v) for v in value}
            value = [a for a in current if app_name(a) in wanted]
            if not value:
                raise ValueError("allowed_apps shares no app with the allowed_apps in your own config, "
                                 "so Freefall could act in none; change one of the two lists")
        if name in ("blocked_apps", "exclude_bundle_ids") and isinstance(value, list) and current:
            value = [*current, *(v for v in value if v not in current)]
        out[key] = value
    if kept:
        log.warning("ignoring %s from ./freefall.toml (it would lift a limit set in your own config)", ", ".join(kept))
    return out


# Settings each latency budget changes, when they are still at the default.
LATENCY_PRESETS: dict[str, dict[str, Any]] = {
    "fast": {"max_edge": 1024, "first_turn_max_edge": 640, "jpeg_quality": 60},
    "balanced": {},
    "accurate": {"max_edge": 1600, "first_turn_max_edge": 0, "jpeg_quality": 82},
}


def apply_latency(cfg: Config, explicit: set[str] | None = None) -> Config:
    """Apply cfg.latency's preset to the settings nobody set. `explicit`
    names the settings a file, the environment or a flag gave (even when
    the value equals the default); without it, a setting counts as unset
    while it still holds its default."""
    preset = LATENCY_PRESETS.get(cfg.latency.strip().lower())
    if preset is None:
        raise ConfigError(f"latency must be one of {', '.join(LATENCY_PRESETS)}, got {cfg.latency!r}")
    cfg.latency = cfg.latency.strip().lower()
    defaults = Config()
    for key, value in preset.items():
        unset = key not in explicit if explicit is not None else getattr(cfg, key) == getattr(defaults, key)
        if unset:
            setattr(cfg, key, value)
    return cfg


def load_config(path: str | Path | None = None, overrides: dict[str, Any] | None = None) -> Config:
    cfg = Config()
    explicit: set[str] = set()
    paths = [Path(path).expanduser()] if path is not None else CONFIG_PATHS
    for p in paths:
        if path is None and not p.is_file():
            continue
        try:
            with p.open("rb") as fh:
                data = tomllib.load(fh)
            data = migrate(data, str(p))
            if path is None and p == CWD_CONFIG:
                data = _only_tighten(cfg, _untrusted(data))
            _apply(cfg, data, explicit, source=str(p))
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) else str(exc)
            raise ConfigError(f"cannot read config {p}: {detail}") from exc
    for f in fields(cfg):
        _set_from_env(cfg, f.name, f"FREEFALL_{f.name.upper()}", explicit)
    for env, name in FREEFALL_ENVS.items():
        if os.environ.get(env):
            _set_from_env(cfg, name, env, explicit)
    if overrides:
        _apply(cfg, {k: v for k, v in overrides.items() if v is not None}, explicit)
    cfg.data_dir = os.path.expanduser(cfg.data_dir)  # "~/x" is not a folder called "~"
    cfg = apply_latency(cfg, explicit)
    if cfg.offline:
        from . import offline

        offline.enable()
    return cfg


def split_spec(spec: str) -> tuple[str, str]:
    """"openrouter:google/gemini-2.5-flash" -> ("openrouter", "google/gemini-2.5-flash")."""
    vendor, sep, rest = spec.partition(":")
    if not sep:
        return vendor.strip().lower(), ""
    return vendor.strip().lower(), rest.strip()
