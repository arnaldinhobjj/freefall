"""freefall run | doctor | replay | bench"""
from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import re
import shlex
import shutil
import sys
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any

from . import __version__
from .config import DEFAULT_BASE_URLS, Config, ConfigError, load_config, split_spec

DEFAULT_PING_MODELS = {
    "openai": "openai:gpt-6-luna",
    "anthropic": "anthropic:claude-haiku-5-5",
    "gemini": "gemini:gemini-3.1-flash-lite",
    "openrouter": "openrouter:google/gemini-3.1-flash-lite",
}


# --------------------------------------------------------------------- helpers
def _apply_key_envs(cfg: Config, pairs: list[str] | None) -> None:
    for pair in pairs or []:
        vendor, sep, env = pair.partition("=")
        if not sep or not env:
            raise SystemExit(f"--key-env expects VENDOR=ENV_NAME, got {pair!r}")
        cfg.set_key_env(vendor.strip().lower(), env.strip())


def _config_from_args(args) -> Config:
    overrides = {
        "provider": getattr(args, "provider", None),
        "decider": getattr(args, "decider", None),
        "max_turns": getattr(args, "max_turns", None),
        "fps": getattr(args, "fps", None),
        "display": getattr(args, "display", None),
        "stt": getattr(args, "stt", None),
        "runs_dir": getattr(args, "runs_dir", None),
        "pointer": getattr(args, "pointer", None),
    }
    cfg = load_config(getattr(args, "config", None), overrides)
    if getattr(args, "exclude_app", None):
        cfg.exclude_bundle_ids = list(cfg.exclude_bundle_ids) + list(args.exclude_app)
    _apply_key_envs(cfg, getattr(args, "key_env", None))
    return cfg


def _key_vendor(spec: str) -> str | None:
    """The vendor whose key a spec needs (None = no key needed)."""
    vendor, rest = split_spec(spec)
    if vendor in {"local", "heuristic", "none", "fake", "ollama", "lmstudio", "vllm", "openai-compatible",
                  "chatgpt", "codex", "claude-code"}:
        return None
    if vendor == "structured":
        return _key_vendor(rest)
    if vendor in {"jev", "typesafe"} and rest.startswith("openrouter:"):
        return "openrouter"
    return {
        "openai-decisions": "openai", "decisions": "openai", "jev": "typesafe",
        "claude": "anthropic", "google": "gemini", "gemini-live": "gemini", "gemini-computer-use": "gemini",
        "openai-realtime": "openai", "realtime": "openai",
    }.get(vendor, vendor)


def _vendor_has_key(cfg: Config, spec: str) -> bool:
    key_vendor = _key_vendor(spec)
    return key_vendor is None or cfg.api_key(key_vendor) is not None


# ---------------------------------------------------------------------- doctor
def _perm_checks_windows() -> list[tuple[str, str, str]]:
    """Windows has no TCC-style permission prompts; report what applies."""
    rows = []
    try:
        from ._win32 import win_ctypes

        elevated = bool(win_ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        elevated = False
    rows.append(("Screen capture", "ok", "capture (no permission prompt on Windows)"))
    rows.append(
        (
            "Input injection",
            "ok" if elevated else "limited",
            "--live" + ("" if elevated else " (elevated targets need running as administrator)"),
        )
    )
    try:
        import sounddevice  # noqa: F401

        rows.append(("Microphone", "ok", "--voice (optional extra installed)"))
    except Exception:
        rows.append(("Microphone", "not checked", "--voice needs pip install 'freefall[voice]'"))
    return rows


def _perm_checks_macos() -> list[tuple[str, str, str]]:
    rows = []
    try:
        import Quartz as Q

        rows.append(("Screen Recording", "ok" if Q.CGPreflightScreenCaptureAccess() else "MISSING", "capture"))
        rows.append(("Input Monitoring", "ok" if Q.CGPreflightListenEventAccess() else "MISSING", "user-input interrupt, Esc x2"))
        rows.append(("Post events", "ok" if Q.CGPreflightPostEventAccess() else "MISSING", "--live injection"))
    except Exception as exc:
        rows.append(("Quartz", f"ERROR {exc}", ""))
    from .act.ax import is_trusted

    rows.append(("Accessibility", "ok" if is_trusted() else "MISSING", "AX inspect, --live injection"))
    try:
        import AVFoundation as AV

        status = AV.AVCaptureDevice.authorizationStatusForMediaType_(AV.AVMediaTypeAudio)
        names = {0: "not asked yet", 1: "restricted", 2: "DENIED", 3: "ok"}
        rows.append(("Microphone", names.get(int(status), str(status)), "--voice"))
    except Exception as exc:
        rows.append(("Microphone", f"unknown ({type(exc).__name__})", "--voice"))
    return rows


def _perm_checks() -> list[tuple[str, str, str]]:
    if sys.platform == "win32":
        return _perm_checks_windows()
    return _perm_checks_macos()


async def _ping(spec: str, cfg: Config) -> str:
    from .providers import get_provider
    from .providers.base import Message

    try:
        p = get_provider(spec, cfg)
        t0 = time.perf_counter()
        first = None
        text = ""
        async for chunk in p.stream([Message("user", "Reply with the single word: ok")], max_tokens=20):
            if first is None:
                first = (time.perf_counter() - t0) * 1000
            text += chunk
        total = (time.perf_counter() - t0) * 1000
        return f"ok  first token {first or 0:.0f} ms, total {total:.0f} ms, reply {text.strip()[:20]!r}"
    except Exception as exc:
        return f"FAIL {type(exc).__name__}: {str(exc)[:160]}"


def _is_loopback(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "::1"} or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_server_status(r, url: str) -> str:
    if r.status_code != 200:
        return f"HTTP {r.status_code} ({url})"
    try:
        payload = r.json()
    except Exception:
        return f"unexpected response ({url})"
    if not isinstance(payload, dict) or "data" not in payload:
        return f"unexpected response ({url})"
    data = payload["data"]
    if data is None:
        return f"reachable at {url} (0 models)"
    if not isinstance(data, list):
        return f"unexpected response ({url})"
    return f"reachable at {url} ({len(data)} models)"


async def _local_servers(cfg: Config, transport=None) -> list[tuple[str, str]]:
    import httpx

    out = []
    # Loopback servers skip HTTP(S)_PROXY: a proxy cannot reach this Mac's localhost.
    async with (
        httpx.AsyncClient(timeout=0.5, trust_env=False, transport=transport) as local_c,
        httpx.AsyncClient(timeout=0.5, transport=transport) as remote_c,
    ):
        for vendor in ("ollama", "lmstudio", "vllm"):
            try:
                url = cfg.base_url(vendor)
            except ValueError as exc:
                out.append((vendor, f"misconfigured: {exc}"))
                continue
            c = local_c if _is_loopback(url) else remote_c
            try:
                r = await c.get(f"{url}/models")
                out.append((vendor, _local_server_status(r, url)))
            except Exception:
                out.append((vendor, f"not running ({url})"))
    return out


KEY_ENV_FOR = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY",
               "openrouter": "OPENROUTER_API_KEY"}

# Freefall.app: provider names in Settings -> brain vendor. Keys live in the
# login Keychain (service ai.freefall.app, account = env var name) and reach
# only the brain the app starts, as that process's environment.
APP_ID = "ai.freefall.app"
APP_PROVIDERS = {"openrouter": "openrouter", "openai": "openai", "anthropic": "anthropic", "gemini": "gemini",
                 "local": "ollama", "demo": "fake"}
# Set by Freefall.app on the brain it starts: the key env var names it supplied
# from the Keychain (names only, never values). Present = the app started us.
APP_KEYS_ENV = "FREEFALL_APP_KEYS"


def app_keychain_service() -> str:
    return os.environ.get("FREEFALL_KEYCHAIN_SERVICE") or APP_ID


def _run_quiet(argv: list[str]):
    import subprocess

    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None


def app_selection(run=_run_quiet) -> tuple[str | None, bool | None]:
    """(provider picked in Freefall.app, is its key saved in the Keychain).

    Reads the app's settings and asks the Keychain whether an item exists
    (`security find-generic-password` without -g/-w: attributes only, the key
    is never read or printed, and there is no prompt)."""
    r = run(["/usr/bin/defaults", "read", APP_ID, "provider"])
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None, None
    name = r.stdout.strip()
    account = KEY_ENV_FOR.get(APP_PROVIDERS.get(name.lower(), ""))
    if account is None:
        return name, None
    k = run(["/usr/bin/security", "find-generic-password", "-s", app_keychain_service(), "-a", account])
    return name, (None if k is None else k.returncode == 0)


def selected_key_report(cfg: Config, app_provider: str | None, app_key_saved: bool | None) -> list[str]:
    """Plain words: the selected model, and whether its key is available. Never a key value."""
    lines = []
    key_vendor = _key_vendor(cfg.provider)
    if key_vendor is None:
        lines.append(f"Selected model: {cfg.provider} (needs no key)")
    else:
        env = " or ".join(cfg.key_envs.get(key_vendor, [])) or f"a {key_vendor} key"
        src = cfg.api_key_source(key_vendor)
        lines.append(f"Selected model: {cfg.provider}. Its key {env} is "
                     + (f"available here (from ${src})." if src else "NOT set in this terminal."))
    if app_provider:
        account = KEY_ENV_FOR.get(APP_PROVIDERS.get(app_provider.lower(), ""))
        if account is None:
            lines.append(f"Freefall.app uses {app_provider}, which needs no key.")
        elif app_key_saved:
            lines.append(f"Freefall.app uses {app_provider}. Its key {account} is saved in the Keychain and goes "
                         "only to the brain the app starts. A brain you start here reads this terminal instead.")
        elif app_key_saved is False:
            lines.append(f"Freefall.app uses {app_provider}, but no {account} is saved in the app yet. "
                         "Paste it in Freefall > Settings > Models.")
        else:
            lines.append(f"Freefall.app uses {app_provider}; could not check the Keychain for {account}.")
    return lines
PERM_PANES = {
    "Screen Recording": ("Privacy_ScreenCapture", "Screen & System Audio Recording",
                         "Freefall cannot see the screen, so the model gets no frames."),
    "Accessibility": ("Privacy_Accessibility", "Accessibility",
                      "Freefall cannot press buttons or type in live mode."),
    "Input Monitoring": ("Privacy_ListenEvent", "Input Monitoring",
                         "Esc twice (the stop key) and stop-on-touch do not work."),
    "Post events": ("Privacy_Accessibility", "Accessibility",
                    "live mode cannot post clicks or keys."),
}


def _host_app() -> str:
    """Plain name of the app that owns this terminal's permissions."""
    term = os.environ.get("TERM_PROGRAM", "")
    return {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code (or Cursor)",
            "WezTerm": "WezTerm", "ghostty": "Ghostty", "WarpTerminal": "Warp"}.get(term, term or "your terminal app")


def doctor_fixes(perms: list[tuple[str, str, str]], key_vendors: set[str], local_up: set[str], cfg: Config,
                 host_app: str = "your terminal app") -> list[str]:
    """Plain-word fixes for what `doctor` found. Empty list = nothing to fix."""
    fixes: list[str] = []
    for name, status, _why in perms:
        if name == "Microphone":
            if status == "DENIED":
                fixes.append(f"Microphone is blocked for {host_app}. Only needed for --voice. Turn it on in "
                             "System Settings > Privacy & Security > Microphone, then restart the app.")
            continue
        if status == "ok" or name not in PERM_PANES:
            continue
        pane, label, effect = PERM_PANES[name]
        fixes.append(f"{name} is off, so {effect} Open System Settings > Privacy & Security > {label}, turn on "
                     f"{host_app}, then quit and reopen it. Shortcut: "
                     f"open 'x-apple.systempreferences:com.apple.preference.security?{pane}'")
    vendor, _ = split_spec(cfg.provider)
    usable = bool(key_vendors) or bool(local_up)
    if not usable and sys.platform == "win32":
        fixes.append("No model is reachable. Set $env:OPENROUTER_API_KEY in PowerShell or start Ollama. "
                     "For an offline demo run freefall run --provider fake:demo --text hi")
    elif not usable:
        fixes.append("No model is reachable: no API key in the environment and no local server running. Pick one: "
                     "export OPENROUTER_API_KEY=... (one key, many models), start Ollama (ollama serve), or "
                     "use your ChatGPT plan: install the Codex CLI, run codex login, then --provider chatgpt:, or "
                     "use your Claude plan: install Claude Code, run claude auth login, then --provider claude-code:. "
                     "Using the app instead? Paste the key in Freefall.app > Settings > Models; the app hands it "
                     "only to the brain it starts, not to this terminal. To try it with no model at all: "
                     "freefall run --provider fake:demo --text hi")
    elif not _vendor_has_key(cfg, cfg.provider):
        env = KEY_ENV_FOR.get(_key_vendor(cfg.provider) or "", f"the {vendor} key")
        alt = next((DEFAULT_PING_MODELS[v] for v in DEFAULT_PING_MODELS if v in key_vendors), None)
        hint = f", or use a model you have a key for: --provider {alt}" if alt else ""
        fixes.append(f"The configured model {cfg.provider} needs {env}, which is not set. "
                     f"Set {env} in your environment{hint}.")
    elif vendor in ("ollama", "lmstudio", "vllm") and vendor not in local_up:
        fixes.append(f"The configured model {cfg.provider} runs on a local {vendor} server, which does not answer. "
                     "Start it, or pick another model with --provider.")
    return fixes


def doctor_notes(cfg: Config) -> list[str]:
    """Things that work but could be better. Not problems."""
    notes = []
    if not _vendor_has_key(cfg, cfg.decider):
        notes.append(f"The safety checker {cfg.decider} has no key, so Freefall uses the offline 'local' checker. "
                     "That works; set OPENAI_API_KEY for a smarter one.")
    return notes


def pointer_check(cfg: Config, probe=None) -> tuple[str, str | None]:
    """(status line, fix or None) for the pointer lane. Sends no frames."""
    if not cfg.pointer or cfg.pointer.strip().lower() in ("off", "none"):
        return "off (optional: FREEFALL_POINTER=dexter and FREEFALL_DEXTER_URL=ws://host:port/ws)", None
    from .point import PointerError, is_grounder, pointer_url, pointer_where
    from .point.dexter import cleartext_remote
    from .point.dexter import probe as dexter_probe

    try:
        if is_grounder(cfg.pointer):
            # Its model is checked like any provider (keys above); nothing to probe.
            return f"ok: {pointer_where(cfg.pointer, cfg)}", None
        url = pointer_url(cfg.pointer, cfg)
    except PointerError as exc:
        return f"MISCONFIGURED: {exc}", f"The pointer lane is on but {exc}."
    try:
        status = asyncio.run((probe or dexter_probe)(url, cfg.api_key("dexter")))
    except PointerError as exc:
        return f"NOT REACHABLE: {exc}", (
            f"The pointer lane is on but no dexter-server answers at {url}. Start one (on a Mac: "
            "dexter-server serve --host 127.0.0.1 --port 8770 --device mlx), fix FREEFALL_DEXTER_URL, "
            "or unset FREEFALL_POINTER.")
    line = f"{url} ok, {status}"
    if cleartext_remote(url):
        line += " (WARNING: ws:// to another host sends app frames unencrypted; use wss:// or an SSH tunnel)"
    return line + ". Frames flow only from a client with a target app.", None


def chatgpt_plan_check(cfg: Config, find=None, status=None) -> tuple[str, str | None]:
    """(status line, fix or None) for "Use my ChatGPT plan". Runs only
    `codex login status` and reports its category: never a token, never the
    CLI's own output, and Codex's credential files are never opened."""
    from .providers import chatgpt

    codex = (find or chatgpt.find_codex)(cfg)
    selected = split_spec(cfg.provider)[0] in ("chatgpt", "codex")
    if not codex:
        if issue := chatgpt.ownership_issue():
            return "Codex CLI not found (ownership checks unavailable)", issue if selected else None
        return ("Codex CLI not found (optional: lets Freefall use your ChatGPT plan, provider chatgpt:)",
                chatgpt.INSTALL_HINT if selected else None)
    state = (status or chatgpt.login_status)(codex)
    words = {"chatgpt": "signed in with ChatGPT", "api-key": "signed in with an API key (not a ChatGPT plan)",
             "signed-out": "not signed in", "unknown": "sign-in state unknown"}[state]
    line = f"Codex CLI at {codex}, {words}" + ("; selected" if selected else "; use it with --provider chatgpt:")
    fix = None
    if selected and state in ("signed-out", "unknown"):
        fix = f"The ChatGPT plan is selected but the Codex CLI is {words}. {chatgpt.SIGN_IN_HINT}"
    return line, fix


def claude_plan_check(cfg: Config, find=None, status=None) -> tuple[str, str | None]:
    """(status line, fix or None) for planning through Claude Code. Runs only
    `claude auth status` and reports its category, never the CLI's own output."""
    from .providers import claude_code

    claude = (find or claude_code.find_claude)(cfg)
    selected = split_spec(cfg.provider)[0] == "claude-code"
    if not claude:
        return ("Claude Code not found (optional: lets Freefall use your Claude plan, provider claude-code:)",
                claude_code.install_hint() if selected else None)
    state = (status or claude_code.login_status)(claude)
    words = {"signed-in": "signed in", "signed-out": "not signed in", "unknown": "sign-in state unknown"}[state]
    line = f"Claude Code at {claude}, {words}" + ("; selected" if selected else "; use it with --provider claude-code:")
    fix = None
    if selected and state != "signed-in":
        fix = f"The Claude plan is selected but Claude Code is {words}. {claude_code.SIGN_IN_HINT}"
    return line, fix


def _port_open(host: str, port: int) -> bool:
    import socket

    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def cmd_doctor(args) -> int:
    cfg = _config_from_args(args)
    print(f"freefall {__version__} doctor\n")
    print("Permissions (granted to the app that runs this terminal):")
    perms = _perm_checks()
    for name, status, why in perms:
        print(f"  {name:<17} {status:<14} {why}")
    try:
        from .capture.displays import cursor_position, list_displays

        print("\nDisplays:")
        unit = "px" if sys.platform == "win32" else "pt"
        for d in list_displays():
            main = " main" if d.is_main else ""
            print(f"  id {d.display_id}{main}: origin ({d.x:.0f},{d.y:.0f}) {d.width_pt:.0f}x{d.height_pt:.0f} {unit} @{d.scale:g}x")
        cx, cy = cursor_position()
        print(f"  cursor at ({cx:.0f},{cy:.0f})")
    except Exception as exc:
        print(f"\nDisplays: error {exc}")
    print("\nProvider keys (env var names only, values never printed):")
    for vendor in ("openai", "anthropic", "gemini", "openrouter", "openai-compatible", "typesafe", "deepgram"):
        src = cfg.api_key_source(vendor)
        status = f"found in ${src}" if src else "missing (" + " | ".join(cfg.key_envs.get(vendor, [])) + ")"
        print(f"  {vendor:<18} {status}")
    print("\nLocal OpenAI-compatible servers:")
    local = asyncio.run(_local_servers(cfg))
    for vendor, status in local:
        print(f"  {vendor:<18} {status}")
    print(f"\nConfigured: provider={cfg.provider} decider={cfg.decider} stt={cfg.stt}")
    selection = (None, None) if sys.platform == "win32" else app_selection()
    for line in selected_key_report(cfg, *selection):
        print(line)
    brain_up = _port_open("127.0.0.1", 8765)
    how = "start with freefall serve" if sys.platform == "win32" else "Freefall.app starts one by itself; by hand: freefall serve"
    print("Brain on 127.0.0.1:8765: " + ("running" if brain_up else f"not running ({how})"))
    if args.ping:
        print("\nPing (tiny text request, a fraction of a cent each):")
        specs = args.ping_spec or [s for v, s in DEFAULT_PING_MODELS.items() if cfg.api_key(v)]
        for spec in specs:
            print(f"  {spec:<40} {asyncio.run(_ping(spec, cfg))}")
    point_line, point_fix = pointer_check(cfg)
    print(f"Pointer lane: {point_line}")
    plan_line, plan_fix = chatgpt_plan_check(cfg)
    print(f"ChatGPT plan: {plan_line}")
    claude_line, claude_fix = claude_plan_check(cfg)
    print(f"Claude plan: {claude_line}")
    keys = {v for v in KEY_ENV_FOR if cfg.api_key(v)}
    up = {v for v, s in local if s.startswith("reachable")}
    if "signed in with ChatGPT" in plan_line:
        up.add("chatgpt")  # the user's ChatGPT plan is a usable model with no key
    if ", signed in" in claude_line:
        up.add("claude-code")
    fixes = doctor_fixes(perms, keys, up, cfg, _host_app())
    if point_fix:
        fixes.append(point_fix)
    if plan_fix:
        fixes.append(plan_fix)
    if claude_fix:
        fixes.append(claude_fix)
    for note in doctor_notes(cfg):
        print(f"\nNote: {note}")
    if not fixes:
        print("\nAll good. Try a safe dry run: freefall run --text \"open the Downloads folder\"")
    else:
        print(f"\nTo fix ({len(fixes)}):")
        for i, fix in enumerate(fixes, 1):
            print(f"  {i}. {fix}")
    return 0


# ------------------------------------------------------------------------- run
async def _run_async(args, cfg: Config) -> int:
    from .act.backend import make_input_backend
    from .act.executor import Executor
    from .brain import Brain, BrainConfig, Printer, timing_table
    from .capture.backends import make_backend
    from .capture.capturer import Capturer
    from .capture.displays import cursor_position, pick_display
    from .capture.gate import ChangeGate
    from .capture.ring import FrameRing
    from .clock import SessionClock
    from .decide import get_decider
    from .providers import ProviderError, get_provider
    from .providers._http import aclose_all
    from .safety import KillSwitch, SafetyGate, terminal_confirm
    from .tasks import TaskStore
    from .telemetry import Telemetry

    live = bool(args.live)
    clock = SessionClock()
    out = Printer(clock)
    tele = Telemetry(cfg.runs_dir, clock, keep_days=cfg.runs_keep_days, keep_files=cfg.runs_keep_files,
                     zero_retention=cfg.zero_retention)
    out(f"freefall {__version__} | mode={'LIVE' if live else 'dry-run (nothing is injected)'} | session {tele.session_id}")

    try:
        provider = get_provider(cfg.provider, cfg)
        decider_spec = cfg.decider
        if not _vendor_has_key(cfg, decider_spec):
            out(f"decider {decider_spec}: key missing, using offline 'local' decider")
            decider_spec = "local"
        decider = get_decider(decider_spec, cfg)
        stt_note = local_stt_note(cfg)
    except (ValueError, ProviderError) as exc:  # unknown vendor, no model, refused base URL
        out(f"error: {exc}")
        tele.close()
        return 2
    if stt_note:
        out(stt_note)
    out(f"provider={provider.name} decider={getattr(decider, 'name', decider_spec)}")
    tele.event("session", version=__version__, live=live, provider=provider.name, decider=decider_spec,
               config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}})

    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        out(f"capture unavailable: {exc}")
        tele.close()
        return 2
    ring = FrameRing(cfg.ring_size)
    capturer = Capturer(
        backend, display, clock, ring, fps=cfg.fps, max_edge=cfg.max_edge, jpeg_quality=cfg.jpeg_quality,
        gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
    )
    unit = "px" if sys.platform == "win32" else "pt"
    out(f"capture: {backend.name} display {display.display_id} {display.width_pt:.0f}x{display.height_pt:.0f} {unit} "
        f"@{display.scale:g}x, <= {cfg.max_edge} px, {cfg.fps:g} fps max, change-gated")
    capturer.start()

    killswitch = KillSwitch()
    exec_backend = make_input_backend(live)
    executor = Executor(exec_backend, clock, killswitch, live=live)
    gate = SafetyGate(decider, threshold=cfg.risk_threshold, timeout_s=cfg.risk_timeout_s, mode=cfg.risk_check,
                      remote=cfg.risk_remote,
                      confirm=terminal_confirm, live=live,
                      confirmations=cfg.confirmations and not getattr(args, "no_confirm", False),
                      blocked_apps=cfg.blocked_apps, allowed_apps=cfg.allowed_apps)
    tasks = TaskStore(":memory:" if cfg.zero_retention else Path(cfg.data_dir) / "tasks.sqlite",
                      session=tele.session_id)
    from .act.ax import element_chain

    brain = Brain(
        provider=provider, decider=decider, ring=ring, executor=executor, gate=gate, clock=clock,
        telemetry=tele, tasks=tasks, killswitch=killswitch, printer=out, cursor=cursor_position,
        ax_chain=None if sys.platform == "win32" else element_chain,
        learner=_learner(cfg),
        config=BrainConfig(max_turns=cfg.max_turns, max_seconds=cfg.max_seconds, max_actions=cfg.max_actions, max_tokens=cfg.max_tokens,
                           frames_per_turn=cfg.frames_per_turn, app_response_timeout_s=cfg.app_response_timeout_s,
                           first_turn_max_edge=cfg.first_turn_max_edge,
                           coordinate_space=cfg.coordinate_space,
                           dry_run=not live, show_events=not args.quiet),
    )

    monitor = None
    if not args.no_tap:
        from .act.interrupt import UserInputMonitor

        loop = asyncio.get_running_loop()
        monitor = UserInputMonitor(
            killswitch,
            on_user_input=(lambda kind: loop.call_soon_threadsafe(brain.interrupt, f"user {kind}")) if live else None,
            on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
        ).start()
        brain.user_idle = monitor.idle_for
        if monitor.error:
            out(f"warning: {monitor.error}; Esc x2 and user-input interruption are OFF")
            if live:
                out("refusing --live without the input monitor")
                monitor.stop()
                tasks.close()
                tele.close()
                await aclose_all()
                capturer.stop()
                return 2
        else:
            out("input tap on: Esc twice within 1 s stops everything" + ("; your input pauses the agent" if live else ""))

    task_text = args.text
    voice_task = None
    own_task = None
    try:
        if args.voice or args.voice_file:
            try:
                task_text = await _voice_start(args, cfg, decider, brain, out)
            except Exception as exc:
                out(f"voice input unavailable: {exc}")
                return 2
            if task_text is None:
                out("no utterance addressed to the agent; nothing to do")
                return 1
            voice_task = brain._voice_task  # type: ignore[attr-defined]
        if not task_text:
            out("nothing to do: pass --text or --voice/--voice-file")
            return 2
        out(f"task: {task_text}")
        # The store is kept between runs: without a task of its own this run
        # would carry on under the first request ever made.
        own_task = tasks.add(task_text, activate=True)
        result = await brain.run(task_text)
    except KeyboardInterrupt:
        killswitch.trigger("Ctrl+C")
        raise
    finally:
        executor.release_all()
        if own_task:
            tasks.done(own_task.id)  # a run is one request: nothing resumes it
        capturer.stop()
        if monitor:
            monitor.stop()
        if voice_task:
            voice_task.cancel()
        await aclose_all()

    if result.status == "unverified":
        out(f"result: unverified after {result.turns} turn(s), {result.commands} command(s); "
            f"model claimed: {result.summary}")
        out(f"  why: {result.error}")
    else:
        out(f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
            + (f": {result.summary}" if result.summary else "") + (f" [{result.error}]" if result.error else ""))
    print("\nPer-action clocks (ms): obs=observation net=transport inf=inference line=writing the line "
          "disp=dispatch app=app response fb=feedback")
    print(timing_table(result.timings))
    cs = capturer.stats
    print(f"\ncapture: {cs['grabs']} grabs, {cs['kept']} kept by change gate, last grab {cs['grab_ms']} ms, "
          f"encode {cs['encode_ms']} ms" + (f", errors {cs['errors']} ({capturer.last_error})" if cs["errors"] else ""))
    print(f"log: {tele.path}")
    tele.close()
    tasks.close()
    ok = {"done", "asked", "max_turns"} | ({"unverified"} if not live else set())  # dry-run cannot verify
    return 0 if result.status in ok else 1


async def _voice_start(args, cfg: Config, decider, brain, out):
    """Start the voice pipeline; return the first utterance addressed to us
    (possibly a partial, before the user finished speaking)."""
    from .audio import VoicePipeline, make_stt, mic_chunks, wav_chunks

    stt = make_stt(cfg.stt, cfg)
    first: asyncio.Future = asyncio.get_running_loop().create_future()

    def on_intent(text: str) -> None:
        out(f"voice intent: {text!r}")
        brain.task_from_partial = True
        if not first.done():
            first.set_result(text)

    def on_final(text: str) -> None:
        out(f"voice final: {text!r}")
        brain.add_utterance(text)

    pipe = VoicePipeline(stt, decider, partial_every_s=cfg.partial_every_s, on_intent=on_intent, on_final=on_final)
    source = wav_chunks(args.voice_file, realtime=True) if args.voice_file else mic_chunks()
    out(f"voice: {'file ' + args.voice_file if args.voice_file else 'microphone'} -> VAD -> {stt.name}")

    async def run_pipe() -> None:
        try:
            async with aclosing(source):
                await pipe.run(source)
        except asyncio.CancelledError:
            first.cancel()
            raise
        except Exception as exc:
            if not first.done():
                first.set_exception(exc)
            elif not first.cancelled():
                out(f"voice input stopped: {exc}")
        else:
            if not first.done():
                first.set_result(None)

    worker = asyncio.create_task(run_pipe())
    brain._voice_task = worker
    try:
        return await first
    except asyncio.CancelledError:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        raise


def cmd_run(args) -> int:
    cfg = _config_from_args(args)
    if args.live:
        if split_spec(cfg.provider)[0] == "fake":
            print(f"refusing --live: {cfg.provider} is a scripted model that does not look at the screen, "
                  "so it runs in dry-run only. Pick a real model for --live.")
            return 2
        if sys.platform == "win32" and args.no_tap:
            print("Windows live input requires the Esc and user-input hooks. Remove --no-tap.")
            return 2
        cfg.dry_run = False
        if not args.yes_live:
            print("LIVE mode moves your mouse and types on this computer. Esc twice stops it.")
            try:
                answer = input("Type 'live' to continue: ")
            except EOFError:
                print("aborted: no terminal to type the confirmation in; use --yes-live to skip it")
                return 2
            if answer.strip() != "live":
                print("aborted")
                return 2
    try:
        return asyncio.run(_run_async(args, cfg))
    except KeyboardInterrupt:
        print("\nstopped (Ctrl+C); held keys released")
        return 130


# ---------------------------------------------------------------------- replay
def _captured(fn, *a) -> str:
    """What fn(*a) prints (stdout and stderr), or the error it raised."""
    import contextlib
    import io

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            fn(*a)
    except BaseException as exc:  # a report must not die on one broken section
        buf.write(f"\n[{type(exc).__name__}: {exc}]")
    return buf.getvalue()


def _no_url_userinfo(value):
    """Copy of `value` with any user:password@ taken out of URL strings.
    redact() only knows configured key values, and a base URL can carry
    its own credentials (load_config keeps them; providers refuse them)."""
    from urllib.parse import urlsplit

    if isinstance(value, dict):
        return {k: _no_url_userinfo(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_no_url_userinfo(v) for v in value]
    if isinstance(value, str) and "@" in value and "://" in value:
        try:
            urlsplit(value)
        except ValueError:
            return "[unparsable URL removed]"
        # Anywhere in the string: a pointer spec holds its URL after "dexter:".
        return re.sub(r"(://)[^/?#]*@", r"\1[credentials removed]@", value)
    return value


def cmd_diagnostics(args) -> int:
    """Zip what a maintainer needs to reproduce a problem. Every file is run
    through redact(); run logs are listed by name and size, never copied."""
    import dataclasses
    import platform
    import zipfile

    from .redact import redact

    try:
        cfg = load_config()
        cfg_note = ""
    except ConfigError as exc:
        cfg, cfg_note = Config(), f"config error: {exc}\n"
    runs = Path(cfg.runs_dir).expanduser()
    logs = sorted(runs.glob("*.jsonl")) if runs.is_dir() else []
    versions = [f"freefall {__version__}", f"python {sys.version.split()[0]} ({sys.executable})",
                f"platform {platform.platform()}", f"machine {platform.machine()}"]
    for pkg in ("mcp", "httpx", "numpy", "pillow", "websockets"):
        try:
            from importlib.metadata import version
            versions.append(f"{pkg} {version(pkg)}")
        except Exception:
            versions.append(f"{pkg} not installed")
    files = {
        "versions.txt": "\n".join(versions) + "\n",
        "config.json": cfg_note + json.dumps(_no_url_userinfo(dataclasses.asdict(cfg)), indent=2, default=str),
        "doctor.txt": _captured(cmd_doctor, build_parser().parse_args(["doctor"])),
        "runs.txt": "".join(f"{p.name}\t{p.stat().st_size} bytes\n" for p in logs) or "no run logs\n",
    }
    if logs:
        from .stats import collect, report

        spans, counts, notes = collect(logs[-50:])
        files["stats.txt"] = report(spans, counts) + "\n" + "".join(n + "\n" for n in notes)
    out = Path(args.output or f"freefall-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, redact(text))
    print(f"wrote {out} ({', '.join(files)}). Look it over before you share it: it holds your settings and the "
          "doctor report, never key values, screenshots or what you typed.")
    return 0


def cmd_stats(args) -> int:
    from .stats import collect, report, run_files

    try:
        cfg = load_config()
    except ConfigError:
        cfg = Config()
    path = Path(args.runs) if args.runs else Path(cfg.runs_dir).expanduser()
    files = run_files(path, args.last) if path.exists() else []
    if not files:
        print(f"no runs in {path}")
        return 1
    spans, counts, notes = collect(files)
    for note in notes:
        print(note, file=sys.stderr)
    print(report(spans, counts, cfg.prices or None))
    return 0


def cmd_purge(args) -> int:
    """Delete all run logs (Freefall's *.jsonl directly in runs_dir); nothing else."""
    from .telemetry import prune_runs, run_logs

    try:
        d = Path(load_config().runs_dir).expanduser()
    except ConfigError:
        d = Path(Config().runs_dir)
    logs = run_logs(d) if d.is_dir() else []
    if not logs:
        print(f"no run logs in {d}")
        return 0
    if not args.yes:
        try:
            answer = input(f"Delete {len(logs)} run log(s) in {d}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            print("nothing deleted")
            return 1
    deleted = prune_runs(d, keep_days=0, keep_files=0, now=None, everything=True)
    print(f"deleted {len(deleted)} run log(s) from {d}")
    return 0 if len(deleted) == len(logs) else 1


def _learner(cfg):
    from .learn import Learner, learn_path

    path = learn_path(cfg)
    return Learner(path, examples=cfg.learn_examples) if path else None


def cmd_learn(args) -> int:
    """What Freefall learned from its own tasks (learn.py), or forget it."""
    import json

    from .learn import DIR, FILE, Learner, report

    try:
        cfg = load_config(args.config)
    except ConfigError:
        cfg = Config()
    learner = Learner(Path(cfg.data_dir).expanduser() / DIR / FILE, examples=cfg.learn_examples)
    if args.reset:
        forgot = learner.reset()
        print(f"forgot everything learned ({learner.path})" if forgot else "nothing learned yet")
        return 0
    summary = learner.summary()
    if args.json:
        print(json.dumps(summary, indent=1, sort_keys=True))
        return 0
    lessons = learner.lessons(args.task, args.app) if args.task else []
    print(report(summary, lessons))
    if args.task and not lessons:
        print("\n(no lessons for that request yet)")
    if not getattr(cfg, "learn", True) or getattr(cfg, "zero_retention", False):
        print("(learning is off: learn = false or zero retention; nothing new is recorded)")
    return 0


def cmd_bg_stats(args) -> int:
    """Background mode success per app, from data_dir/background-stats.json."""
    import json

    from .server.bgverify import STATS_FILE, BackgroundStats, table

    try:
        cfg = load_config(args.config)
    except ConfigError:
        cfg = Config()
    path = Path(cfg.data_dir).expanduser() / STATS_FILE
    stats = BackgroundStats(path)
    if args.reset:
        path.unlink(missing_ok=True)
        print(f"cleared {path}")
        return 0
    if args.json:
        print(json.dumps(stats.data, indent=1, sort_keys=True))
        return 0
    print(table(stats.data, min_actions=args.min_actions))
    if getattr(cfg, "zero_retention", False):
        print("(zero retention is on: nothing new is counted)")
    return 0


def cmd_replay(args) -> int:
    from .brain import timing_table
    from .clock import ActionTiming
    from .telemetry import RunRecordError, iter_run

    if args.run:
        path = Path(args.run)
    else:
        try:
            path = Path(load_config().runs_dir).expanduser()
        except ConfigError:
            path = Path(Config().runs_dir)
    if path.is_dir():
        latest = max(
            (entry for entry in path.glob("*.jsonl") if entry.is_file()),
            key=lambda entry: (entry.stat().st_mtime_ns, entry.name),
            default=None,
        )
        if latest is None:
            print(f"no runs in {path}")
            return 1
        path = latest
    events = []
    incomplete = False
    try:
        for event in iter_run(path):
            events.append(event)
    except RunRecordError as exc:
        if not exc.unterminated or not events:
            print(f"cannot replay {path}: {exc}", file=sys.stderr)
            return 1
        incomplete = True
        print(
            f"warning: {path}: {exc} at the end of the log; showing complete records only",
            file=sys.stderr,
        )
    except OSError as exc:
        print(f"cannot replay {path}: {exc.strerror}", file=sys.stderr)
        return 1
    timings = []
    print(f"replay {path}")
    for ev in events:
        kind = ev["type"]
        if kind == "session":
            print(f"session: provider={ev.get('provider')} decider={ev.get('decider')} live={ev.get('live')}")
        elif kind == "turn":
            print(f"[{ev['t']:7.3f}] turn {ev['turn']} frame #{ev['frame_seq']}")
        elif kind == "turn_done":
            for line in (ev.get("text") or "").splitlines():
                if line.strip():
                    print(f"           | {line}")
        elif kind == "timing":
            fields: dict[str, Any] = {k: ev.get(k) for k in ActionTiming.__dataclass_fields__}
            timings.append(ActionTiming(**fields))
        elif kind == "run_done":
            print(f"[{ev['t']:7.3f}] {ev['status']}: {ev.get('summary', '')}")
    if timings:
        print()
        print(timing_table(timings))
    return 1 if incomplete else 0


# ----------------------------------------------------------------------- bench
def cmd_bench(args) -> int:
    if args.target == "live" and sys.platform == "win32":
        print("bench live requires the macOS app", file=sys.stderr)
        return 2
    if args.target == "planners":
        from .bench_planners import DEFAULT_MODELS, bench_planners

        cfg = _config_from_args(args)
        models = [m.strip() for m in (args.models or ",".join(DEFAULT_MODELS)).split(",") if m.strip()]
        try:
            return asyncio.run(bench_planners(models, cfg, n=args.n, seed=args.seed, min_hit=args.min_hit,
                                              out=Path(args.json) if args.json else None))
        except KeyboardInterrupt:
            return 130
    if args.target == "live":
        from .bench_live import bench_live

        cfg = _config_from_args(args)
        try:
            return asyncio.run(bench_live(args, cfg))
        except KeyboardInterrupt:
            return 130
    from .capture.backends import make_backend
    from .capture.displays import pick_display
    from .capture.gate import encode_jpeg

    cfg = _config_from_args(args)
    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        print(f"capture unavailable: {exc}", file=sys.stderr)
        return 2
    grabs, encs, sizes = [], [], []
    for _ in range(args.n):
        t0 = time.perf_counter()
        img = backend.grab(display, cfg.max_edge)
        t1 = time.perf_counter()
        jpeg = encode_jpeg(img, cfg.jpeg_quality)
        t2 = time.perf_counter()
        grabs.append((t1 - t0) * 1000)
        encs.append((t2 - t1) * 1000)
        sizes.append(len(jpeg))
    med = lambda xs: sorted(xs)[len(xs) // 2]
    print(f"capture {backend.name}: {img.width}x{img.height}, grab median {med(grabs):.1f} ms, "
          f"jpeg q{cfg.jpeg_quality} median {med(encs):.1f} ms, {med(sizes) // 1024} KB")
    if args.provider:
        for _ in range(args.provider_n):
            print(f"{args.provider}: {asyncio.run(_ping(args.provider, cfg))}")
    return 0


# ------------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="freefall", description="Voice-and-screen computer-use agent for macOS and Windows")
    p.add_argument("--version", action="version", version=f"freefall {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--config", help="TOML config path")
        sp.add_argument("--key-env", action="append", metavar="VENDOR=ENV",
                        help="read VENDOR's key from env var ENV (e.g. anthropic=MY_CLAUDE_KEY)")
        sp.add_argument("--display", type=int, help="0 = display under cursor (default), N = Nth display")
        sp.add_argument("--exclude-app", action="append", metavar="BUNDLE_ID", help="hide an app from capture (macOS only)")
        sp.add_argument("--capture-backend", default="auto", choices=["auto", "sck", "mss"])

    r = sub.add_parser("run", help="run the agent loop")
    common(r)
    r.add_argument("--provider", help="vendor:model, e.g. openrouter:google/gemini-3.1-flash-lite")
    r.add_argument("--decider", help="local | openai:gpt-6-luna | structured:<provider> | jev")
    r.add_argument("--text", help="task text")
    r.add_argument("--voice", action="store_true", help="listen on the microphone")
    r.add_argument("--voice-file", help="use a 16-bit WAV file as the microphone")
    r.add_argument("--stt", help="speech-to-text spec, e.g. openai:gpt-4o-mini-transcribe")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="print commands, inject nothing (default)")
    mode.add_argument("--live", action="store_true", help="inject real input")
    r.add_argument("--yes-live", action="store_true", help="skip the interactive live-mode confirmation")
    r.add_argument("--max-turns", type=int)
    r.add_argument("--fps", type=float)
    r.add_argument("--runs-dir")
    r.add_argument("--no-tap", action="store_true", help="disable the input monitor (dry-run only on Windows)")
    r.add_argument("--no-confirm", action="store_true",
                   help="never ask before sending, deleting, paying or entering credentials")
    r.add_argument("--quiet", action="store_true", help="hide mapped OS events")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("doctor", help="check permissions, keys and providers")
    common(d)
    d.add_argument("--ping", action="store_true", help="send a tiny request to each provider with a key")
    d.add_argument("--ping-spec", action="append", help="provider spec to ping (repeatable)")
    d.set_defaults(func=cmd_doctor)

    rp = sub.add_parser("replay", help="print a recorded run (JSONL) with its timing table")
    rp.add_argument("run", nargs="?", default=None,
                    help="run file or runs directory (latest); default: runs_dir (~/.freefall/runs)")
    rp.set_defaults(func=cmd_replay)

    dg = sub.add_parser("diagnostics", help="zip a report to attach to a bug: doctor, versions, config, latency stats "
                                             "(no screenshots, run contents or key values)")
    dg.add_argument("-o", "--output", default=None, help="zip file to write (default: ./freefall-diagnostics-TIME.zip)")
    dg.set_defaults(func=cmd_diagnostics)

    st = sub.add_parser("stats", help="latency percentiles (p50/p95/p99) and token totals across recorded runs")
    st.add_argument("runs", nargs="?", default=None, help="run file or runs directory; default: runs_dir")
    st.add_argument("--last", type=int, default=0, metavar="N", help="only the N newest runs")
    st.set_defaults(func=cmd_stats)

    pg = sub.add_parser("purge", help="delete every recorded run log in runs_dir (~/.freefall/runs)")
    pg.add_argument("--yes", action="store_true", help="do not ask first")
    pg.set_defaults(func=cmd_purge)

    bg = sub.add_parser("bg-stats", help="background mode success per app (counts only)")
    bg.add_argument("--config", help="TOML config path")
    bg.add_argument("--min-actions", type=int, default=1, help="hide apps with fewer actions")
    bg.add_argument("--json", action="store_true", help="print the raw counts")
    bg.add_argument("--reset", action="store_true", help="delete the counts")
    bg.set_defaults(func=cmd_bg_stats)

    ln = sub.add_parser("learn", help="what Freefall learned from its own tasks, or forget it (--reset)")
    ln.add_argument("--config", help="TOML config path")
    ln.add_argument("--task", help="show the lessons the planner would get for this request")
    ln.add_argument("--app", help="with --task: the app in front")
    ln.add_argument("--json", action="store_true", help="print the summary as JSON")
    ln.add_argument("--reset", action="store_true", help="forget everything learned")
    ln.set_defaults(func=cmd_learn)

    b = sub.add_parser("bench", help="measure capture and provider latency, compare planner models (bench planners), "
                                     "or Live mode vs the planner (bench live)")
    common(b)
    b.add_argument("target", nargs="?", default="capture", choices=["capture", "planners", "live"])
    b.add_argument("-n", type=int, default=10)
    b.add_argument("--provider", help="also ping this provider")
    b.add_argument("--provider-n", type=int, default=3)
    pb = b.add_argument_group("bench planners (drawn scenes, same prompt for every model; -n scenes per model)")
    pb.add_argument("--models", help="comma list of provider specs (default: a hosted set; add ollama:... for local)")
    pb.add_argument("--min-hit", type=float, default=0.9, help="hit rate a model needs to be picked")
    pb.add_argument("--seed", type=int, default=1)
    lb = b.add_argument_group("bench live (FixtureApp, background mode, scripted WAV request)")
    lb.add_argument("--runs", type=int, default=10)
    lb.add_argument("--modes", default="live,planner", help="comma list: live, planner")
    lb.add_argument("--live-provider", default="gemini-live:gemini-4-live")
    lb.add_argument("--planner", default="gemini-computer-use:gemini-3.5-flash-lite", help="provider for the planner loop")
    lb.add_argument("--decider", help="decider for the safety gate and check (default from config)")
    lb.add_argument("--stt", help="speech-to-text for the planner path")
    lb.add_argument("--freefall", help="path to the native client (default app/build/freefall-client)")
    lb.add_argument("--fixture", help="path to FixtureApp.app (default app/build/FixtureApp.app)")
    lb.add_argument("--wav", help="request WAV (16-bit mono); default: generated with `say`")
    lb.add_argument("--timeout", type=float, default=40.0, help="seconds per run")
    lb.add_argument("--pause", type=float, default=2.0, help="seconds between runs")
    lb.add_argument("--out-dir", help="logs and results.json (default: a temp dir)")
    lb.add_argument("--json", help="also copy results.json here")
    b.set_defaults(func=cmd_bench)
    serve = sub.add_parser("serve", help="listen for v1 app sessions")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    for key in ("provider", "decider", "stt", "config"):
        serve.add_argument("--" + key)
    serve.add_argument("--runs-dir", help="write a JSONL timing log per app session here (local only)")
    serve.add_argument("--pointer", help="pointer lane for `point` lines: dexter or dexter:ws://host:port/ws")
    serve.set_defaults(func=cmd_serve)
    mc = sub.add_parser("mcp-config", help="print ready-to-paste MCP setup for Claude Code, Codex and Cursor")
    mc.add_argument("client", nargs="?", choices=["claude", "codex", "cursor", "all"], default="all")
    mc.set_defaults(func=cmd_mcp_config)

    mcp = sub.add_parser("mcp", help="expose local brain tools over stdio or HTTP")
    mcp.add_argument("--http", metavar="127.0.0.1:8766")
    mcp.add_argument("--profile", choices=["read-only", "guide", "full"], default=None,
                     help="what clients may do: read-only (see and ask), guide (show, never act) or full "
                          "(default; also FREEFALL_MCP_PROFILE)")
    mcp.set_defaults(func=cmd_mcp)
    return p


# Speech-to-text for a local planner when the configured speech-to-text has
# no key. Whisper (mlx-audio on a Mac, any /v1/audio/transcriptions server)
# when an openai-compatible server is set up for it: on an M3 Max it takes
# about 400 ms and hears names and commands right. Otherwise the Ollama
# server the planner already uses (gemma4:e2b mishears short commands:
# "Freefall, quit Calculator" came back as "three four could calculator").
LOCAL_STT = "openai-compatible:mlx-community/whisper-large-v3-turbo-asr-fp16"
OLLAMA_STT = "ollama:gemma4:e2b"


def local_stt_note(cfg: Config) -> str | None:
    """With a local Ollama planner and no key for the cloud speech-to-text,
    switch push to talk and hands-free Live to a local one. Returns what changed."""
    if split_spec(cfg.provider)[0] != "ollama" or not cfg.stt or _vendor_has_key(cfg, cfg.stt):
        return None
    whisper = cfg.base_url("openai-compatible") != DEFAULT_BASE_URLS["openai-compatible"]
    old, cfg.stt = cfg.stt, LOCAL_STT if whisper else OLLAMA_STT
    if whisper:
        return (f"speech-to-text {old} has no key, using Whisper ({LOCAL_STT}) on the openai-compatible "
                "server (start it with `mlx_audio.server --port 8091`, see README \"Run it fully local\")")
    return (f"speech-to-text {old} has no key, using {OLLAMA_STT} on the local Ollama server "
            "(run `ollama pull gemma4:e2b` once; Whisper through mlx-audio hears commands better, "
            "see README \"Run it fully local\")")


def serve_notes(cfg: Config) -> list[str]:
    """Adjust cfg for an unattended brain and say what changed, in plain words."""
    notes = []
    if not _vendor_has_key(cfg, cfg.decider):
        notes.append(f"safety checker {cfg.decider} has no key, using the offline 'local' checker")
        cfg.decider = "local"
    stt_note = local_stt_note(cfg)
    if stt_note:
        notes.append(stt_note)
    from_app = os.environ.get(APP_KEYS_ENV)
    key_vendor = _key_vendor(cfg.provider)
    if not _vendor_has_key(cfg, cfg.provider):
        env = KEY_ENV_FOR.get(key_vendor or "", f"a {key_vendor} key")
        if from_app is not None:
            notes.append(f"model {cfg.provider} needs {env}, which is not saved in Freefall.app: tasks will fail "
                         "until you paste it in Settings > Models or pick another model")
        else:
            notes.append(f"model {cfg.provider} needs {env}, which is not set: tasks will fail until you export "
                         f"{env}=... before starting this brain, or pick another model. Keys saved in "
                         "Freefall.app reach only the brain the app starts")
    elif key_vendor is not None:
        src = cfg.api_key_source(key_vendor)
        supplied = set(filter(None, (from_app or "").split(",")))
        where = "from Freefall.app (Keychain)" if src in supplied else "from this environment"
        notes.append(f"model {cfg.provider} uses {src}, {where}")
    return notes


def exit_with_app(stdin=None) -> None:
    """Freefall.app keeps our stdin open; when the app goes away (even a crash
    or force quit) stdin closes and the brain it started exits with it, so a
    stale brain with old keys never outlives the app."""
    import signal
    import threading

    stream = stdin or sys.stdin.buffer

    def watch():
        try:
            while stream.read(4096):
                pass
        except (OSError, ValueError):
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, name="exit-with-app", daemon=True).start()


def setup_logging() -> None:
    """Log lines go to stderr (the app keeps them in brain.log). Level from
    FREEFALL_LOG_LEVEL (DEBUG, INFO, WARNING (default), ERROR); DEBUG adds
    the brain's step-by-step trace, which holds the text the AI types."""
    import logging

    name = os.environ.get("FREEFALL_LOG_LEVEL", "WARNING").strip().upper()
    level = logging.getLevelNamesMapping().get(name, logging.WARNING)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Live mode's state lines (start, stop, each sentence heard: addressed or
    # not and why, never the words) show by default, so brain.log says
    # whether hands-free listening is on.
    if "FREEFALL_LOG_LEVEL" not in os.environ:
        logging.getLogger("freefall.live").setLevel(logging.INFO)
    # The websockets library logs whole handshakes at DEBUG, including the
    # app's Authorization token: never below INFO.
    logging.getLogger("websockets").setLevel(max(level, logging.INFO))


def cmd_serve(args):
    from .server import TOKEN_ENV, serve, take_token

    setup_logging()

    token = take_token()  # before anything can start a child process that would inherit it
    host_url = f"ws://[{args.host}]" if ":" in args.host else f"ws://{args.host}"
    if not token and not _is_loopback(host_url):
        # Without a token anyone who can reach the port could drive this
        # computer: only this machine may connect then.
        print(f"error: --host {args.host} is reachable from other computers. Set {TOKEN_ENV} to a long "
              "random value (clients must send it) or keep the default 127.0.0.1.", file=sys.stderr)
        return 2
    cfg = _config_from_args(args)
    if getattr(args, "runs_dir", None):
        cfg.log_sessions = True
    try:
        notes = serve_notes(cfg)
    except ValueError as exc:  # a refused base URL
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(f"note: {note}", flush=True)
    if os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        exit_with_app()
    if cfg.pointer and cfg.pointer.strip().lower() not in ("off", "none"):
        from .point import PointerError, pointer_where

        try:
            print(f"pointer lane: {cfg.pointer} at {pointer_where(cfg.pointer, cfg)} "
                  "(used only by clients with a target app)", flush=True)
        except PointerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    print(f"brain listening on ws://{args.host}:{args.port}/v1/session "
          f"(provider={cfg.provider} decider={cfg.decider})"
          + (", clients must present the launching app's token" if token else ""), flush=True)
    try:
        asyncio.run(serve(args.host, args.port, cfg, token=token or ""))
    except OSError as exc:
        # 48 on macOS, 98 on Linux; Windows sockets report WSAEADDRINUSE (10048).
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None)):
            check = f"netstat -ano | findstr :{args.port}" if sys.platform == "win32" else f"lsof -i :{args.port}"
            print(f"error: port {args.port} is already in use. Another brain may be running "
                  f"(check with: {check}), or pass --port.", file=sys.stderr)
            return 2
        raise
    except KeyboardInterrupt:
        return 0


def mcp_command() -> list[str]:
    """How to start this `freefall` by absolute path, for MCP client configs
    (agents often start servers without your shell's PATH). The Mac app's
    bundled brain has no `freefall` script, only its own Python."""
    found = shutil.which("freefall")
    if found:
        return [str(Path(found).resolve())]
    argv0 = Path(sys.argv[0])
    if argv0.name.startswith("freefall") and argv0.exists():
        return [str(argv0.resolve())]
    return [sys.executable, "-m", "freefall.cli"] if sys.executable else ["freefall"]


def mcp_configs(command: str, *before: str) -> dict[str, str]:
    q = json.dumps(command)
    args = [*before, "mcp"]
    return {
        "claude": f"claude mcp add freefall -- {shlex.join([command, *args])}",
        "codex": f"# ~/.codex/config.toml\n[mcp_servers.freefall]\ncommand = {q}\nargs = {json.dumps(args)}",
        "cursor": "// .cursor/mcp.json\n" + json.dumps(
            {"mcpServers": {"freefall": {"command": command, "args": args}}}, indent=2),
    }


def cmd_mcp_config(args) -> int:
    configs = mcp_configs(*mcp_command())
    names = list(configs) if args.client == "all" else [args.client]
    for i, name in enumerate(names):
        if len(names) > 1:
            print(("\n" if i else "") + {"claude": "Claude Code:", "codex": "Codex:", "cursor": "Cursor:"}[name])
        print(configs[name])
    return 0


def cmd_mcp(args):
    from .mcp import run
    run(args.http, args.profile)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
