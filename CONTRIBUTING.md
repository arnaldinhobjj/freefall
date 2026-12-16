# Contributing

Thanks for helping. A few rules keep this project safe to run on people's machines.

## Setup

Dependencies come from the lock files, pinned with hashes. Install with
`--require-hashes`, then the brain itself without dependencies:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --require-hashes -r requirements-dev.lock
uv pip install --python .venv/bin/python --no-deps -e .
.venv/bin/python -m pytest -p no:cacheprovider
```

`make test-python` does the same in an existing `.venv`.

### Windows development

From the checkout in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements-dev.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider
```

Keep Win32 calls behind platform checks. Test event encoding with a fake dispatcher, use synthetic frames, and bind local test servers to loopback only. The Swift app builds on macOS only.

## Rules

1. **Tests stay offline.** No network, no real screen injection. Use `providers/fake.py`, `decide/fake.py`, `httpx.MockTransport` and synthetic frames.
2. **Dry-run stays the default.** Anything that injects input must go through `act/executor.py`, the safety gate and the kill switch.
3. **No vendor SDKs.** Provider adapters use httpx directly and follow `providers/base.py` (`create(model, config)`, set `self.timing`, never put keys in errors).
4. **No remote telemetry or analytics,** ever. Local JSONL only.
5. **Pin exact versions** for any new dependency and explain why it is needed.
6. **No secrets in code, tests, fixtures or git history.**

## Adding a provider

1. Add `src/freefall/providers/<vendor>.py` with `create(model, config) -> Provider`.
2. Register the vendor alias in `providers/__init__.py` (`VENDORS`).
3. Add a key env var default in `config.py` (`DEFAULT_KEY_ENVS`) and a base URL if needed.
4. Add a mocked streaming test in `tests/test_providers.py`.

## Adding a decider

Implement `decide/base.py`'s `Decider` protocol in `decide/<name>.py` with `create(spec_rest, config)`, register it in `decide/__init__.py`, and test it with a mocked transport.

## Windows and Linux clients

The Windows and Linux clients are Rust, in `clients/` (shared core plus one
crate per OS); every test runs on any OS with fake backends:
`make test-clients`. The wire protocol is `protocol/freefall-protocol.v1.json`;
change it first, then the brain and the clients (`make test-protocol`). Layout,
technology choice and the first tasks per OS: `clients/MONOREPO.md`.

## Before you send a change

| Command | When |
|---|---|
| `make test-python` | always: the brain's tests |
| `make lint` | always: `ruff` and `mypy`, the same checks CI runs |
| `make lock` | after changing any pin in `pyproject.toml` (needs `uv`); `tests/test_lockfile.py` fails until the lock files match |
| `make brain-golden` | after changing a Python module that is ported to Rust (`clients/brain`); it re-records the fixtures the Rust parity tests compare against. CI re-records them and fails when Rust no longer matches Python (`make brain-golden-check`) |
| `make test-clients` | after changing anything under `clients/` or `protocol/`; also run `cargo fmt` and `cargo clippy --all-targets -- -D warnings` in `clients/` |
| `make test-swift` | after changing the app (macOS only) |
| `make coverage` | before a large change: CI fails if the brain drops under 78% line coverage, or the safety gate, planner loop, command parser and pointer lane together under 88% (`make coverage-floor`) |

Optional: `.pre-commit-config.yaml` runs ruff, mypy, `cargo fmt --check`, a JSON parse check and the protocol spec test on each commit, using the tools already in `.venv`. Install it with `uvx pre-commit install` (or `pipx run pre-commit install`).

## Style

Python 3.11+, type hints, small modules, plain docstrings that say why.
