"""scripts/uninstall.sh on a fake home folder (no Keychain or TCC here)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "uninstall.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="bash script")


def run(home, *args):
    env = {**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)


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


def test_no_answer_keeps_everything(tmp_path):
    support = fake_home(tmp_path)
    env = {**os.environ, "HOME": str(tmp_path)}
    r = subprocess.run(["bash", str(SCRIPT)], env=env, input="n\n", capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and support.exists()
