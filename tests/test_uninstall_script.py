"""scripts/uninstall.sh on a fake home folder.

`security`, `defaults` and `tccutil` are not scoped by HOME: on a Mac they
reach the real login Keychain, the app's real preferences and its real
privacy grants. A run of this suite used to wipe all three (API keys,
onboarding, Live opt-in, Screen Recording and Accessibility). Stubs that
record their arguments stand in for them, first on PATH.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "uninstall.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="bash script")


SYSTEM_TOOLS = ("security", "defaults", "tccutil")


def stubs(home):
    """A bin folder whose system tools only log their arguments (and
    `security` reports nothing left, so the script's delete loop ends)."""
    d = home / "stub-bin"
    if not d.exists():
        d.mkdir()
        for tool in SYSTEM_TOOLS:
            p = d / tool
            code = "exit 1" if tool == "security" else "exit 0"
            p.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{home}/system-calls.log"\n{code}\n')
            p.chmod(0o755)
    return d


def system_calls(home):
    log = home / "system-calls.log"
    return log.read_text().splitlines() if log.exists() else []


def run(home, *args, input=None):
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{stubs(home)}:/usr/bin:/bin",
        "FREEFALL_KEYCHAIN_SERVICE": "ai.freefall.app",
    }
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, input=input, capture_output=True, text=True, timeout=30
    )


def fake_home(tmp_path):
    support = tmp_path / "Library" / "Application Support" / "Freefall"
    support.mkdir(parents=True)
    (support / "brain.json").write_text("{}")
    (tmp_path / ".freefall" / "runs").mkdir(parents=True)
    (tmp_path / "Documents").mkdir()
    return support


def test_dry_run_removes_nothing(tmp_path):
    support = fake_home(tmp_path)
    r = run(tmp_path, "--dry-run")
    assert r.returncode == 0 and "dry run: nothing removed" in r.stdout
    assert support.exists() and (tmp_path / ".freefall").exists()


def test_yes_removes_freefall_files_only(tmp_path):
    support = fake_home(tmp_path)
    r = run(tmp_path, "--yes", "--keep-data")
    assert r.returncode == 0, r.stderr
    assert not support.exists() and (tmp_path / ".freefall").exists() and (tmp_path / "Documents").exists()
    r = run(tmp_path, "--yes")
    assert r.returncode == 0 and not (tmp_path / ".freefall").exists() and (tmp_path / "Documents").exists()
    # The system steps ran against the stubs, never the real tools.
    calls = system_calls(tmp_path)
    assert "defaults delete ai.freefall.app" in calls
    assert any(c.startswith("security delete-generic-password -s ai.freefall.app") for c in calls)
    assert "tccutil reset ScreenCapture ai.freefall.app" in calls


def test_no_answer_keeps_everything(tmp_path):
    support = fake_home(tmp_path)
    r = run(tmp_path, input="n\n")
    assert r.returncode == 1 and support.exists() and system_calls(tmp_path) == []


def test_dry_run_touches_no_system_tool(tmp_path):
    fake_home(tmp_path)
    assert run(tmp_path, "--dry-run").returncode == 0 and system_calls(tmp_path) == []
