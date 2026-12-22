"""Checks on the CI definitions in .github/workflows."""
import re

from test_lockfile import ROOT, lock, pins


def test_audit_lock_matches_its_input():
    # audit.yml installs the lock file, so a bump of requirements-audit.in
    # alone would pass CI and change nothing.
    wanted = pins((ROOT / "requirements-audit.in").read_text().splitlines())
    locked, _ = lock("requirements-audit.lock")
    assert wanted and wanted.items() <= locked.items(), "requirements-audit.lock is out of date: run make lock"


def test_piped_steps_use_pipefail():
    # Without "shell: bash" GitHub runs "bash -e", where "failing | tee" passes.
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for step in re.split(r"\n(?= +- (?:name|uses|run):)", path.read_text(encoding="utf-8")):
            if re.search(r"\| tee\b", step):
                assert "shell: bash" in step, f"{path.name}: a step pipes to tee without shell: bash:\n{step}"
