"""scripts/install.sh, app/scripts/local-identity.sh and the Makefile's venv
targets, on a copy in a temporary folder with stub tools first on PATH."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("make"), reason="POSIX scripts")

# Stands in for .venv/bin/python: logs its arguments, has pip only after ensurepip.
VENV_PYTHON = """#!/bin/sh
echo "$*" >> "$LOG"
case "$*" in
  "-m ensurepip"*) touch "$LOG.pip" ;;
  "-m pip"*)
    [ -e "$LOG.pip" ] || { echo "No module named pip" >&2; exit 1; }
    case "$*" in *install*) [ -z "${PIP_FAILS:-}" ] || { echo "HASHES DO NOT MATCH" >&2; exit 1; } ;; esac ;;
esac
"""


def script(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def repo(tmp_path):
    """A checkout in a folder with a space; no uv; python3.12 is the only usable Python."""
    root = tmp_path / "my repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "install.sh", root / "scripts")
    shutil.copy(ROOT / "Makefile", root)
    stub = tmp_path / "stub"
    script(stub / "uname", "#!/bin/sh\necho Darwin\n")
    script(stub / "sw_vers", "#!/bin/sh\necho 15.1\n")
    for old in ("python3.13", "python3.11", "python3"):
        script(stub / old, "#!/bin/sh\nexit 1\n")
    script(tmp_path / "venv-python", VENV_PYTHON)
    script(
        stub / "python3.12",
        '#!/bin/sh\n[ "$1" = -m ] || exit 0\necho "3.12 $*" >> "$LOG"\n'
        f'mkdir -p "$3/bin" && cp "{tmp_path}/venv-python" "$3/bin/python"\n',
    )
    return root


def run(root, argv, cwd=None, **extra):
    tmp = root.parent
    env = {"HOME": str(tmp / "home"), "PATH": f"{tmp}/stub:/usr/bin:/bin", "LOG": str(tmp / "log"), **extra}
    if shutil.which("uv", path=env["PATH"]):
        pytest.skip("uv is in a system folder; these cover the path without it")
    return subprocess.run(argv, cwd=cwd or root, env=env, capture_output=True, text=True, timeout=60)


def log(root):
    return (root.parent / "log").read_text()


def test_install_without_uv_repairs_a_venv_that_has_no_pip(repo):
    script(repo / ".venv" / "bin" / "python", VENV_PYTHON)
    r = run(repo, ["sh", "scripts/install.sh", "--brain"])
    assert r.returncode == 0, r.stderr
    assert "-m pip install --quiet --disable-pip-version-check --require-hashes -r" in log(repo)


def test_install_with_an_exported_cdpath(repo):
    r = run(repo, ["sh", "scripts/install.sh", "--brain"], CDPATH=".")
    assert r.returncode == 0, r.stderr
    assert (repo / ".venv" / "bin" / "python").exists()


def test_install_help_from_another_folder(repo):
    r = run(repo, ["sh", "install.sh", "--help"], cwd=repo / "scripts")
    assert r.returncode == 0 and "scripts/install.sh --brain" in r.stdout, r.stderr


def test_make_venv_picks_a_supported_python_and_checks_hashes(repo):
    r = run(repo, ["make", "venv"])
    assert r.returncode == 0, r.stderr
    assert "3.12 -m venv .venv" in log(repo)
    assert "--require-hashes -r requirements-dev.lock" in log(repo) and "[dev]" not in log(repo)


def test_make_venv_replaces_a_venv_with_an_old_python(repo):
    script(repo / ".venv" / "bin" / "python", "#!/bin/sh\nexit 1\n")
    r = run(repo, ["make", "venv"])
    assert r.returncode == 0 and "3.12 -m venv .venv" in log(repo), r.stderr


def test_make_venv_says_when_no_python_is_new_enough(repo):
    script(repo.parent / "stub" / "python3.12", "#!/bin/sh\nexit 1\n")
    r = run(repo, ["make", "venv"])
    assert r.returncode != 0 and "Python 3.11 or newer is missing" in r.stderr


@pytest.mark.parametrize("target", ["test-python", "lint"])
def test_make_dev_targets_leave_the_apps_brain_path_and_show_pip_errors(repo, target):
    r = run(repo, ["make", target])
    assert r.returncode == 0, r.stderr
    assert not (repo.parent / "home").exists()  # brain.json belongs to `make app`
    r = run(repo, ["make", target], PIP_FAILS="1")
    assert r.returncode != 0 and "HASHES DO NOT MATCH" in r.stderr


def test_make_test_clients_in_a_folder_with_a_space(repo):
    script(repo.parent / "stub" / "cargo", '#!/bin/sh\necho "cargo with $FREEFALL_PYTHON"\n')
    r = run(repo, ["make", "test-clients"])
    assert r.returncode == 0 and f"cargo with {repo}/.venv/bin/python" in r.stdout, r.stderr


def test_make_coverage_floor_says_why_it_failed(repo):
    script(repo / ".venv" / "bin" / "python", '#!/bin/sh\necho "Coverage failure"\nexit 2\n')
    r = run(repo, ["make", "coverage-floor"])
    assert r.returncode != 0 and "Coverage failure" in r.stdout.splitlines()


# ---------------------------------------------------------------- local-identity.sh

SECURITY = """#!/bin/sh
case "$1" in
  create-keychain) touch "$4" ;;
  delete-keychain) rm "$2" ;;
  import) [ -z "${IMPORT_FAILS:-}" ] || { echo "import failed" >&2; exit 1; }; echo ok > "$4" ;;
  find-certificate) [ -n "${NO_CERT:-}" ] || ! [ -s "$5" ] || echo "SHA-1 hash: ABC123" ;;
esac
"""


@pytest.fixture
def identity(tmp_path):
    if not shutil.which("openssl", path="/usr/bin:/bin"):
        pytest.skip("needs openssl")
    script(tmp_path / "stub" / "security", SECURITY)
    keychains = tmp_path / "my home" / "Library" / "Keychains"
    keychains.mkdir(parents=True)

    def go(**extra):
        env = {"HOME": str(tmp_path / "my home"), "PATH": f"{tmp_path}/stub:/usr/bin:/bin", **extra}
        return subprocess.run(
            ["sh", str(ROOT / "app" / "scripts" / "local-identity.sh")],
            env=env, capture_output=True, text=True, timeout=60,
        )

    return go, keychains / "freefall-signing.keychain-db"


def test_local_identity_is_created_once_and_reused(identity):
    go, _ = identity
    first, second = go(), go()
    assert (first.returncode, first.stdout) == (0, "ABC123\n"), first.stderr
    assert (second.returncode, second.stdout, second.stderr) == (0, "ABC123\n", "")


@pytest.mark.parametrize("failure", ["IMPORT_FAILS", "NO_CERT"])
def test_local_identity_failure_is_reported_and_can_be_retried(identity, failure):
    go, keychain = identity
    r = go(**{failure: "1"})
    assert r.returncode != 0 and r.stdout == "" and r.stderr
    assert not keychain.exists()
    assert go().stdout == "ABC123\n"


def test_local_identity_says_when_openssl_fails(identity, tmp_path):
    script(tmp_path / "stub" / "openssl", "#!/bin/sh\necho 'req: bad config' >&2\nexit 1\n")
    r = identity[0]()
    assert r.returncode != 0 and "bad config" in r.stderr
