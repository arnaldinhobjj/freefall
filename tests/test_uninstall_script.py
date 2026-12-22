"""scripts/uninstall.sh on a fake home folder.

`security`, `defaults` and `tccutil` are not scoped by HOME: on a Mac they
reach the real login Keychain, the app's real preferences and its real
privacy grants. A run of this suite used to wipe all three (API keys,
onboarding, Live opt-in, Screen Recording and Accessibility). Stubs that
record their arguments stand in for them, first on PATH. The same goes for
`osascript` and `pkill`, which would quit the developer's running Freefall,
and for `rm`, which would delete the one in /Applications.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "uninstall.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="bash script")


SYSTEM_TOOLS = ("security", "defaults", "tccutil", "osascript", "pkill", "pgrep")
RM = """#!/bin/sh
for p in "$@"; do
  case "$p" in
    -*|"$HOME"/*) ;;
    *) echo "rm $p" >> "$HOME/system-calls.log"; exit 0 ;;
  esac
done
exec /bin/rm "$@"
"""


def stubs(home):
    """A bin folder whose system tools only log their arguments (and
    `security` reports nothing left, so the script's delete loop ends, and
    `pgrep` finds no running app)."""
    d = home / "stub-bin"
    if not d.exists():
        d.mkdir()
        for tool in SYSTEM_TOOLS:
            p = d / tool
            code = "exit 1" if tool in ("security", "pgrep") else "exit 0"
            p.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{home}/system-calls.log"\n{code}\n')
            p.chmod(0o755)
        (d / "rm").write_text(RM)
        (d / "rm").chmod(0o755)
    return d


def stub(home, tool, code):
    (stubs(home) / tool).write_text(f"#!/bin/sh\n{code}\n")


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


def test_permissions_are_reset_while_the_app_still_exists(tmp_path):
    """tccutil fails for a bundle ID that no installed app has."""
    fake_home(tmp_path)
    app = tmp_path / "Applications" / "Freefall.app"
    app.mkdir(parents=True)
    stub(tmp_path, "tccutil", f'[ -d "{app}" ] || exit 1\necho "tccutil $*" >> "{tmp_path}/system-calls.log"')
    r = run(tmp_path, "--yes")
    assert r.returncode == 0 and not app.exists()
    assert len([c for c in system_calls(tmp_path) if c.startswith("tccutil reset")]) == 4
    r = run(tmp_path, "--yes")  # no app any more: say so instead of claiming a reset
    assert "could not reset the ScreenCapture permission" in r.stderr


def test_waits_for_the_app_to_exit_before_deleting(tmp_path):
    support = fake_home(tmp_path)
    # Alive for two checks; its last act is to write the history file.
    stub(tmp_path, "pgrep", f"""n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/n"
[ "$n" -ge 2 ] || exit 0
mkdir -p "{support}"; echo "[]" > "{support}/history.json"; exit 1""")
    r = run(tmp_path, "--yes")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "n").exists() and not support.exists()


def test_one_undeletable_path_does_not_stop_the_rest(tmp_path):
    support = fake_home(tmp_path)
    app = tmp_path / "Applications" / "Freefall.app"
    app.mkdir(parents=True)
    stub(tmp_path, "rm", f'case "$*" in *"{app}"*) echo "Permission denied" >&2; exit 1 ;; esac\n' + RM)
    r = run(tmp_path, "--yes")
    assert r.returncode == 1 and str(app) in r.stderr and "done." not in r.stdout
    assert not support.exists()
    assert any(c.startswith("security delete-generic-password") for c in system_calls(tmp_path))
