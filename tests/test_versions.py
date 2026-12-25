"""The brain, the Rust clients and the Mac app carry one version number."""
import plistlib
import re
import tomllib
from pathlib import Path

import freefall

ROOT = Path(__file__).resolve().parent.parent


def test_every_part_has_the_same_version():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    cargo = tomllib.loads((ROOT / "clients/Cargo.toml").read_text())
    lock = tomllib.loads((ROOT / "clients/Cargo.lock").read_text())
    swift = (ROOT / "app/Sources/FreefallCore/Protocol.swift").read_text()
    found = {
        "src/freefall/__init__.py": freefall.__version__,
        "clients/Cargo.toml": cargo["workspace"]["package"]["version"],
        "Protocol.swift": re.search(r'static let version = "([^"]+)"', swift)[1],
    }
    # The workspace's own crates have no source in Cargo.lock.
    for crate in (p for p in lock["package"] if "source" not in p):
        found[f"Cargo.lock {crate['name']}"] = crate["version"]
    for name in ("Freefall-Info.plist", "FixtureApp-Info.plist"):
        with (ROOT / "app/Resources" / name).open("rb") as f:
            found[name] = plistlib.load(f)["CFBundleShortVersionString"]
    assert {k: v for k, v in found.items() if v != version} == {}
