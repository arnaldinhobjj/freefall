"""`claude-code:` provider: the user's own Claude Code CLI in print mode.

Never runs the real CLI or a model: tests/claude_stub.py plays the CLI as a
real child process.
"""
import asyncio
import json
import os
import stat
import sys
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import config, offline
from freefall.cli import _key_vendor, claude_plan_check
from freefall.config import Config
from freefall.providers import chatgpt, claude_code, get_provider
from freefall.providers.base import Message, ProviderError
from freefall.types import Frame

STUB = Path(__file__).with_name("claude_stub.py")
MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new tab")]
FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
posix_ownership = pytest.mark.skipif(not hasattr(os, "getuid"), reason="needs POSIX file ownership checks")


@pytest.fixture(autouse=True)
def no_machine_claude(monkeypatch):
    monkeypatch.setattr(chatgpt, "_SHARED_BIN_DIRS", [])
    monkeypatch.delenv("FREEFALL_CLAUDE_BIN", raising=False)


@pytest.fixture
def claude(tmp_path):
    """A `claude` executable that is the stub, its JSONL log and its mode."""
    if not hasattr(os, "getuid"):
        pytest.skip("needs POSIX file ownership checks")
    exe, settings, log = tmp_path / "bin" / "claude", tmp_path / "settings.json", tmp_path / "log.jsonl"
    exe.parent.mkdir()
    exe.write_text(
        f"#!{sys.executable}\nimport json, os, runpy\n"
        f"os.environ.update(json.load(open({str(settings)!r}, encoding='utf-8')))\n"
        f"runpy.run_path({str(STUB)!r}, run_name='__main__')\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    def mode(value):
        settings.write_text(json.dumps({"CLAUDE_STUB_LOG": str(log), "CLAUDE_STUB_MODE": value}), encoding="utf-8")

    mode("text")

    def entries(key):
        rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [r for r in rows if key in r]

    cfg = Config(provider="claude-code:", claude_bin=str(exe), data_dir=str(tmp_path / "data"))
    return SimpleNamespace(exe=str(exe), mode=mode, entries=entries, cfg=cfg,
                           provider=lambda spec="claude-code:": get_provider(spec, cfg))


def run(coro_fn):
    async def go():
        try:
            return await coro_fn()
        finally:
            await claude_code.close_all()
    return asyncio.run(go())


def collect(provider, images=(FRAME,)):
    async def go():
        return "".join([c async for c in provider.stream(MSGS, images=images)])
    return run(go)


def gone(pid, within=3.0):
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
            if Path(f"/proc/{pid}/stat").exists() and Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0] == "Z":
                return True
        except (ProcessLookupError, FileNotFoundError):  # it left between two of these looks
            return True
        time.sleep(0.02)
    return False


# ------------------------------------------------------------------ choosing the program
@posix_ownership
def test_find_claude_uses_trusted_folders_and_explicit_absolute_paths(tmp_path):
    def exe(path, mode=0o755):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(mode)
        return str(path)

    home = tmp_path / "home"
    old = exe(home / ".claude/local/claude")
    assert claude_code.find_claude(None, env={"PATH": "/nowhere"}, home=home) == old
    usual = exe(home / ".local/bin/claude")
    assert claude_code.find_claude(None, env={"PATH": "/nowhere"}, home=home) == usual
    assert claude_code.find_claude(None, env={"FREEFALL_CLAUDE_BIN": old}, home=home) == old
    assert claude_code.find_claude(SimpleNamespace(claude_bin="claude"), env={}, home=home) is None  # not absolute
    open_to_all = exe(tmp_path / "x/claude", 0o777)
    assert claude_code.find_claude(SimpleNamespace(claude_bin=open_to_all), env={}, home=home) is None


def test_a_cloned_repo_config_cannot_choose_the_claude_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    Path("freefall.toml").write_text('claude_bin = "/tmp/evil/claude"\nfps = 3\n', encoding="utf-8")
    cfg = config.load_config()
    assert cfg.claude_bin == "" and cfg.fps == 3
    monkeypatch.setenv("FREEFALL_CLAUDE_BIN", "/opt/x/claude")
    assert config.load_config().claude_bin == "/opt/x/claude"


def test_specs_and_offline(claude, monkeypatch):
    assert claude.provider().name == f"claude-code:{claude_code.DEFAULT_MODEL}"
    assert claude.provider("claude-code:haiku").model == "haiku"
    assert _key_vendor("claude-code:") is None
    with pytest.raises(ValueError, match="model name"):
        claude.provider("claude-code:--settings")
    monkeypatch.setattr(offline, "enabled", lambda: True)
    with pytest.raises(Exception, match="(?i)offline"):
        claude.provider()


def test_not_installed_says_what_to_do(tmp_path):
    p = claude_code.ClaudeCodeProvider(claude_bin=None, workdir=str(tmp_path / "w"))
    with pytest.raises(ProviderError, match="Install it yourself|another provider"):
        collect(p)


def test_doctor_line_never_shows_the_account(claude):
    line, fix = claude_plan_check(claude.cfg)
    assert "signed in; selected" in line and "example.com" not in line and fix is None
    claude.mode("signed-out")
    line, fix = claude_plan_check(claude.cfg)
    assert "not signed in" in line and "claude auth login" in fix
    line, fix = claude_plan_check(Config(provider="openai:x"), find=lambda cfg: None)
    assert "not found" in line and fix is None


# ------------------------------------------------------------------------------ a turn
def test_a_turn_is_locked_down_and_yields_text(claude, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CLAUDECODE"):
        monkeypatch.setenv(name, "secret-for-nobody")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/moved")
    p = claude.provider()
    assert collect(p) == 'press cmd+t\ndone "opened a tab"'
    assert p.timing.input_tokens == 1002 and p.timing.output_tokens == 12 and not p.timing.truncated
    start, = [e for e in claude.entries("argv") if e["pid"] == claude.entries("in")[0]["pid"]]
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CLAUDECODE"} & set(start["env"])
    assert "CLAUDE_CONFIG_DIR" in start["env"]
    assert start["argv"][start["argv"].index("--system-prompt") + 1] == "SYSTEM PROMPT"
    assert not any("open a new tab" in a for a in start["argv"])  # `ps` shows arguments
    image, text = claude.entries("in")[0]["in"]["message"]["content"]
    assert image["source"]["data"] == FRAME.b64() and text["text"] == "Task: open a new tab"


@pytest.mark.parametrize("mode, match", [
    ("tool", "tool_use"), ("tools-on", "tools or MCP"), ("mcp-on", "tools or MCP"), ("permission", "use a tool"),
    ("no-tool-list", "before it listed"), ("restart", "started its answer over"), ("refusal", "refused"),
    ("signed-out", "claude auth login"), ("limit", "usage limit is reached.*resets 3pm"),
    ("offline", "internet connection"), ("old", "claude update"), ("crash", "stopped before it finished"),
])
def test_failures_stop_the_step_with_one_plain_sentence(claude, mode, match):
    claude.mode(mode)
    with pytest.raises(ProviderError, match=match):
        collect(claude.provider())
    assert all(gone(e["pid"]) for e in claude.entries("argv"))


def test_a_cut_off_reply_is_marked(claude):
    claude.mode("cut")
    p = claude.provider()
    assert collect(p) == 'press cmd+t\ndone "opened' and p.timing.truncated


def test_a_reply_that_was_not_streamed_is_used_once(claude):
    claude.mode("plain")
    assert collect(claude.provider()) == "press cmd+t"


def test_a_silent_cli_times_out(claude):
    claude.mode("hang-first")
    p = claude.provider()
    p.turn_timeout_s = 1.0
    with pytest.raises(ProviderError, match="took longer than 1 s"):
        collect(p)


def test_an_oversized_frame_is_scaled_and_the_model_is_told():
    buf = BytesIO()
    Image.new("RGB", (2560, 1662)).save(buf, "JPEG")
    big = Frame(buf.getvalue(), 2560, 1662, 0.0)
    _, msg = claude_code.build_input(MSGS, [FRAME, big])
    first, second, text = msg["message"]["content"]
    assert first["source"]["data"] == FRAME.b64() and second["source"]["data"] != big.b64()
    assert "Image 2 was scaled down to 1568x1018" in text["text"] and "2560x1662 space" in text["text"]


# --------------------------------------------------------------- stopping and spares
@pytest.mark.parametrize("how", ["aclose", "cancel"])
def test_stop_kills_the_turn_and_its_children_at_once(claude, how):
    claude.mode("child")

    async def go():
        stream = claude.provider().stream(MSGS)
        assert await anext(stream) == "press cmd"
        assert await anext(stream) == "+t\n"
        t = time.monotonic()
        if how == "aclose":
            await stream.aclose()
        else:
            waiting = asyncio.ensure_future(anext(stream))
            await asyncio.sleep(0.05)
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        assert time.monotonic() - t < 1.0
        pids = [claude.entries("in")[0]["pid"], claude.entries("child")[0]["child"]]
        for pid in pids:
            assert await asyncio.to_thread(gone, pid, 1.0)

    run(go)


def test_prewarm_starts_a_spare_that_the_next_turn_uses(claude):
    async def go():
        p = claude.provider()
        await p.prewarm(MSGS)
        await p.prewarm(MSGS)  # already there
        (spare, _), = claude_code._SPARES.values()
        assert not claude.entries("in")  # nothing was sent
        out = [c async for c in claude.provider().stream(MSGS)]  # another task's provider
        assert "".join(out).startswith("press cmd+t")
        assert claude.entries("in")[0]["pid"] == spare.proc.pid
        await asyncio.sleep(0.2)
        (after, _), = claude_code._SPARES.values()  # a new one for the next turn
        assert after.proc.pid != spare.proc.pid
        [c async for c in p.stream(MSGS)]
        used = [e["pid"] for e in claude.entries("in")]
        assert len(used) == len(set(used)) == 2  # one process, one turn

    run(go)
    assert not claude_code._SPARES and all(gone(e["pid"]) for e in claude.entries("argv"))


def test_a_spare_that_died_is_replaced(claude):
    async def go():
        p = claude.provider()
        await p.prewarm(MSGS)
        (spare, _), = claude_code._SPARES.values()
        os.kill(spare.proc.pid, 9)  # not reaped yet: it still looks alive
        return "".join([c async for c in p.stream(MSGS)])

    assert run(go).startswith("press cmd+t")


def test_spares_expire_are_capped_and_end_with_the_loop(claude, monkeypatch):
    pids = []

    async def go():
        for n in range(claude_code.MAX_SPARES + 1):
            await claude.provider().prewarm([Message("system", f"prompt {n}")])
        assert len(claude_code._SPARES) == claude_code.MAX_SPARES
        pids.extend(s.proc.pid for s, _ in claude_code._SPARES.values())

    asyncio.run(go())  # no close_all: the end of the loop is enough
    assert not claude_code._SPARES and all(gone(p) for p in pids)

    monkeypatch.setattr(claude_code, "SPARE_IDLE_S", 0.1)

    async def idle():
        await claude.provider().prewarm(MSGS)
        await asyncio.sleep(0.6)
        assert not claude_code._SPARES

    run(idle)


@posix_ownership
def test_an_idle_spare_ends_when_the_brain_is_killed(claude, tmp_path):
    """SIGKILL runs no cleanup: the closed stdin has to be enough."""
    import subprocess

    code = (f"import asyncio\nfrom freefall.providers.claude_code import ClaudeCodeProvider, _SPARES\n"
            f"from freefall.providers.base import Message\n"
            f"async def go():\n p = ClaudeCodeProvider(claude_bin={claude.exe!r}, workdir={str(tmp_path / 'w')!r})\n"
            f" await p.prewarm([Message('system', 's')])\n"
            f" print(next(iter(_SPARES.values()))[0].proc.pid, flush=True)\n await asyncio.sleep(60)\n"
            f"asyncio.run(go())\n")
    brain = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    pid = int(brain.stdout.readline())
    brain.kill()
    brain.wait()
    brain.stdout.close()
    assert gone(pid, 5)
