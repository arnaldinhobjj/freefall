"""The Mac app's build and release scripts, run with stub tools.

swift, codesign, security, xcrun and gh exist only on a Mac or reach real
services, so stubs that record their arguments stand in for them, first on
PATH, and the scripts run in a copy of app/ in a temp folder.
"""

import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "app" / "scripts"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="shell scripts")


def tool(folder, name, body):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return p


def sh(argv, tmp, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith("FREEFALL_")}
    return subprocess.run(
        [str(a) for a in argv], capture_output=True, text=True, timeout=60, cwd=tmp,
        env={**base, "HOME": str(tmp), "PATH": f"{tmp / 'stub-bin'}:/usr/bin:/bin", "LOG": str(tmp / "calls.log"), **env},
    )


def calls(tmp, start=""):
    log = tmp / "calls.log"
    return [line for line in log.read_text().splitlines() if line.startswith(start)] if log.exists() else []


def bundle_tree(tmp):
    """app/ with stub Swift products, two keychains on the search list."""
    app = tmp / "app"
    shutil.copytree(SCRIPTS, app / "scripts")
    shutil.copytree(ROOT / "app" / "Resources", app / "Resources")
    built = tmp / "built"
    for exe in ("FreefallApp", "FixtureApp", "freefall-client"):
        tool(built, exe, "exit 0\n")
    b = tmp / "stub-bin"
    tool(b, "swift", f'case "$*" in *--show-bin-path*) echo "{built}" ;; esac\n')
    tool(b, "codesign", 'echo "codesign $*" >> "$LOG"\n')
    tool(b, "plutil", "exit 0\n")
    tool(b, "security", 'if [ $# = 3 ]; then printf \'    "/k/login.keychain-db"\\n    "/k/my work.keychain-db"\\n\'\n'
                        'else shift 4; printf "security-set" >> "$LOG"; printf " [%s]" "$@" >> "$LOG"; echo >> "$LOG"; fi\n')
    tool(app / "scripts", "local-identity.sh", "echo 0123ABCD\n")
    tool(app / "scripts", "bundle-brain.sh", 'echo "brain sign=[${FREEFALL_SIGN_ID:-}] $1" >> "$LOG"\n')
    return app


def test_local_signing_keeps_every_keychain_on_the_search_list(tmp_path):
    app = bundle_tree(tmp_path)
    r = sh([app / "scripts" / "bundle.sh"], tmp_path, FREEFALL_LOCAL_SIGN="1")
    assert r.returncode == 0, r.stderr
    ours = f"{tmp_path}/Library/Keychains/freefall-signing.keychain-db"
    assert calls(tmp_path, "security-set") == [
        f"security-set [/k/login.keychain-db] [/k/my work.keychain-db] [{ours}]",
        "security-set [/k/login.keychain-db] [/k/my work.keychain-db]",
    ]


@pytest.mark.parametrize(("env", "brain"), [
    ({"FREEFALL_LOCAL_SIGN": "1"}, ""),  # no Team ID: a hardened Python could not load its libraries
    ({"FREEFALL_SIGN_ID": "Developer ID Application: X (T)"}, "Developer ID Application: X (T)"),
    ({}, ""),
])
def test_only_a_developer_id_signs_the_bundled_brain(tmp_path, env, brain):
    app = bundle_tree(tmp_path)
    r = sh([app / "scripts" / "bundle.sh"], tmp_path, FREEFALL_BUNDLE_BRAIN="1", **env)
    assert r.returncode == 0, r.stderr
    assert calls(tmp_path, "brain") == [f"brain sign=[{brain}] build/Freefall.app"]


def test_the_bundled_freefall_command_runs_after_the_app_moves(tmp_path):
    app = tmp_path / "app"
    shutil.copytree(SCRIPTS, app / "scripts")
    (app / "build" / "Freefall.app" / "Contents" / "Resources").mkdir(parents=True)
    stale = tmp_path / "build" / "lib" / "freefall" / "deleted_module.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("")
    script = (SCRIPTS / "bundle-brain.sh").read_text()
    pins = dict(line.split("=", 1) for line in script.splitlines() if line.startswith(("PBS_RELEASE=", "PY_VERSION=", "SHA_")))
    pins = {k: v.strip('"') for k, v in pins.items()}
    # A stub runtime: installing the brain writes a pip-style command whose
    # first line names the build folder.
    python = tmp_path / "python"
    tool(python / "bin", "python3", f"""here="$(cd "$(dirname "$0")" && pwd)"
case "$*" in
  *"--no-deps"*) [ -e "{stale}" ] && echo packed-stale >> "$LOG"
    printf '#!%s/python3\\nboom\\n' "$here" > "$here/freefall"; chmod +x "$here/freefall" ;;
  *sysconfig*) echo "$here/../lib/python3.12/site-packages" ;;
  *"-m freefall.cli"*) echo "ran $*" ;;
esac
""")
    (python / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    name = f"cpython-{pins['PY_VERSION']}+{pins['PBS_RELEASE']}-aarch64-apple-darwin-install_only.tar.gz"
    with tarfile.open(cache / name, "w:gz") as t:
        t.add(python, "python")
    tool(tmp_path / "stub-bin", "shasum", f'echo "{pins["SHA_arm64"]}  x"\n')
    r = sh([app / "scripts" / "bundle-brain.sh"], tmp_path, FREEFALL_BRAIN_ARCH="arm64", FREEFALL_CACHE=str(cache))
    assert r.returncode == 0, r.stderr
    assert calls(tmp_path, "packed-stale") == []  # setuptools would ship what an old build left there
    moved = tmp_path / "My Apps"
    moved.mkdir()
    shutil.move(app / "build" / "Freefall.app", moved)
    r = sh([moved / "Freefall.app/Contents/Resources/brain/bin/freefall", "mcp", "a b"], tmp_path)
    assert (r.returncode, r.stdout.strip()) == (0, "ran -I -m freefall.cli mcp a b"), r.stderr
    # Also through a link on the PATH, the way people reach a command in an app.
    (tmp_path / "link").symlink_to(moved / "Freefall.app/Contents/Resources/brain/bin/freefall")
    r = sh([tmp_path / "link", "doctor"], tmp_path)
    assert (r.returncode, r.stdout.strip()) == (0, "ran -I -m freefall.cli doctor"), r.stderr


@pytest.mark.parametrize(("body", "code", "ok", "log", "shown"), [
    ('{"id": "sub-1", "status": "Accepted"}', 0, True, False, "Accepted"),
    ('{"id": "sub-1", "status": "Invalid"}', 0, False, True, "notarization Invalid"),
    ('{"id": "sub-1", "status": "Invalid"}', 65, False, True, "notarization Invalid"),
    ("no network", 69, False, False, "no network"),
])
@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="the script uses the system Python")
def test_notarize_shows_why_it_failed(tmp_path, body, code, ok, log, shown):
    b = tmp_path / "stub-bin"
    tool(b, "xcrun", f"""echo "$*" >> "$LOG"
case "$2" in submit) echo '{body}'; exit {code} ;; esac
""")
    tool(b, "spctl", "exit 0\n")
    r = sh([SCRIPTS / "notarize.sh", "x.dmg"], tmp_path, NOTARY_KEY_PATH="k.p8", NOTARY_KEY_ID="K", NOTARY_ISSUER="I")
    assert (r.returncode == 0) is ok
    assert shown in r.stdout + r.stderr
    assert bool(calls(tmp_path, "notarytool log sub-1")) is log
    assert bool(calls(tmp_path, "stapler staple x.dmg")) is ok


def workflow_step(name, values):
    """The shell script of one release.yml step, expressions filled in."""
    lines = (ROOT / ".github" / "workflows" / "release.yml").read_text().splitlines()
    i = lines.index(f"      - name: {name}")
    i = next(n for n in range(i, len(lines)) if lines[n] == "        run: |") + 1
    body = []
    while i < len(lines) and (not lines[i].strip() or lines[i].startswith(" " * 10)):
        body.append(lines[i][10:])
        i += 1
    text = "\n".join(body) + "\n"
    for k, v in values.items():
        text = text.replace("${{ " + k + " }}", v)
    assert "${{" not in text
    return text


DMG = "Freefall-0.3.0.dmg"


@pytest.mark.parametrize(("assets", "stable", "expected"), [
    (None, "1", ["create"]),
    ([DMG, "appcast.xml"], "1", ["edit --draft=false"]),  # rerun: what users downloaded stays
    ([], "1", ["upload", "edit --draft=false"]),  # made by hand on github.com
    ([DMG], "1", ["upload", "edit --draft=false"]),  # cut off between the two files
    ([], "0", ["upload", "edit --draft=false --prerelease"]),
])
def test_publish_fills_a_release_that_has_no_files(tmp_path, assets, stable, expected):
    view = "exit 1" if assets is None else "".join(f"echo {a}; " for a in assets) + "exit 0"
    tool(tmp_path / "stub-bin", "gh", f'case "$2" in view) {view} ;; esac\necho "$*" >> "$LOG"\n')
    script = workflow_step("Publish the GitHub release", {
        "steps.v.outputs.version": "0.3.0", "steps.v.outputs.stable": stable, "github.repository": "o/r"})
    r = sh(["bash", "-e", "-c", script], tmp_path)
    assert r.returncode == 0, r.stderr
    got = calls(tmp_path, "release")
    assert len(got) == len(expected), got
    for call, want in zip(got, expected):
        verb, _, rest = want.partition(" ")
        assert call.startswith(f"release {verb} v0.3.0") and call.endswith(rest)
        if verb in ("create", "upload"):
            assert f"app/build/{DMG} app/build/appcast.xml" in call


def test_end_to_end_scripts_run_and_guard_with_frame_coordinates():
    """Every script is executable with a shebang, and the frame guard's box
    is built only from positions in the cropped frame the brain gets."""
    for p in SCRIPTS.glob("*.sh"):
        assert p.stat().st_mode & 0o111 and p.read_text().startswith("#!"), p.name
    lines = (SCRIPTS / "e2e_background.sh").read_text().splitlines()
    guard = next(line for line in lines if "frame_guard.py" in line)
    for var in ("FIELD", "BUTTON", "SEND"):
        assert f'"${var}"' in guard
        assert "--in-app-frame" in next(line for line in lines if line.startswith(f"{var}="))
