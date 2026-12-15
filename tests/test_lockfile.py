"""requirements*.lock must match the exact pins in pyproject.toml (run `make lock`)."""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)")


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(lines) -> dict[str, str]:
    out = {}
    for line in lines:
        m = PIN.match(line.strip())
        if m:
            out[norm(m.group(1))] = m.group(2)
    return out


def lock(name: str) -> tuple[dict[str, str], str]:
    text = (ROOT / name).read_text()
    return pins(text.splitlines()), text


def test_lock_files_match_pyproject_and_carry_hashes():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    extras = project["optional-dependencies"]
    for name, wanted in (
        ("requirements.lock", project["dependencies"]),
        ("requirements-dev.lock", project["dependencies"] + extras["dev"] + extras["lint"]),
    ):
        locked, text = lock(name)
        for spec in wanted:
            m = PIN.match(spec)
            assert m, f"{spec!r} in pyproject.toml is not an exact pin"
            assert locked.get(norm(m.group(1))) == m.group(2), f"{name} is out of date for {spec}: run make lock"
        entries = [e for e in re.split(r"\n(?=\S)", text) if PIN.match(e)]
        assert entries and all("--hash=sha256:" in e for e in entries), f"{name} has an entry without a hash"
