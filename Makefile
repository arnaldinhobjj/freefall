# Freefall: one-word entry points. Everything stays inside this folder (.venv, app/build).
PY := .venv/bin/python
CLI := $(PY) -m freefall.cli

.PHONY: app app-debug app-stable brain-only open brain doctor demo test test-python test-swift lint lock clean help

help:
	@echo "make app         Python brain + Freefall.app in one go (scripts/install.sh)"
	@echo "make app-debug   same, with a faster debug build of the app"
	@echo "make app-stable  same, signed with a local identity so rebuilds keep macOS permissions"
	@echo "make open        open app/build/Freefall.app"
	@echo "make doctor      check permissions, keys and models, with fixes in plain words"
	@echo "make demo        safe dry run in the terminal with the scripted demo model (no key)"
	@echo "make brain       run the brain on ws://127.0.0.1:8765 (the app starts its own; to use this one, turn off Settings > Brain > Start the brain automatically)"
	@echo "make test        Python tests and Swift tests"
	@echo "make lint        ruff and mypy on the Python brain"
	@echo "make lock        rewrite requirements*.lock (with hashes) after changing a pin"
	@echo "make coverage    Python and Rust test coverage (Rust needs cargo-llvm-cov)"
	@echo "make lint-rust   cargo fmt --check and cargo clippy -D warnings on the Rust clients"
	@echo "make test-all    brain, macOS, Windows and Linux clients, protocol (clients/MONOREPO.md)"
	@echo "make clean       remove .venv and build output"

app:
	scripts/install.sh

app-debug:
	scripts/install.sh --debug

app-stable:
	FREEFALL_LOCAL_SIGN=1 scripts/install.sh

brain-only:
	scripts/install.sh --brain

open:
	open app/build/Freefall.app

$(PY):
	scripts/install.sh --brain

brain: $(PY)
	$(CLI) serve

doctor: $(PY)
	$(CLI) doctor

demo: $(PY)
	$(CLI) run --provider fake:demo --decider local --text "show me a dry run"

test: test-python test-swift

test-python: venv
	$(PY) -m pytest -p no:cacheprovider

test-swift:
	app/scripts/test.sh

lint: venv
	$(PY) -m ruff check src tests
	$(PY) -m mypy

# Needs uv. Run after changing any pin in pyproject.toml; tests/test_lockfile.py
# fails while the lock files and pyproject.toml disagree.
lock:
	uv pip compile -q pyproject.toml --universal --generate-hashes --python-version 3.11 --no-header -o requirements.lock
	uv pip compile -q pyproject.toml --extra dev --extra lint --universal --generate-hashes --python-version 3.11 --no-header -o requirements-dev.lock
	uv pip compile -q requirements-audit.in --universal --generate-hashes --python-version 3.11 --no-header -o requirements-audit.lock

clean:
	rm -rf .venv app/build app/.build clients/target

# ---------------------------------------------------------------- monorepo parts (clients/MONOREPO.md)
# These targets never write the installed app's brain path: `make venv` builds
# .venv for tests only.
CLIENTS := clients/Cargo.toml

.PHONY: brain-golden brain-golden-check coverage coverage-floor lint-rust venv test-all test-brain test-protocol test-clients test-windows test-linux test-macos build-clients

PY_OK := import sys; sys.exit(sys.version_info < (3, 11))

# The same pinned, hash-checked packages CI tests with.
venv:
	@if ! $(PY) -c '$(PY_OK)' 2>/dev/null; then \
	  rm -rf .venv; \
	  if command -v uv >/dev/null 2>&1; then uv venv --quiet --python ">=3.11" .venv; else \
	    for p in python3.13 python3.12 python3.11 python3 none; do \
	      if "$$p" -c '$(PY_OK)' 2>/dev/null; then break; fi; \
	    done; \
	    [ "$$p" != none ] || { echo "error: Python 3.11 or newer is missing (or install uv)" >&2; exit 1; }; \
	    "$$p" -m venv .venv; \
	  fi; \
	fi
	@if command -v uv >/dev/null 2>&1; then \
	  uv pip install --quiet --python $(PY) --require-hashes -r requirements-dev.lock && \
	  uv pip install --quiet --python $(PY) --no-deps -e .; \
	else \
	  { $(PY) -m pip --version >/dev/null 2>&1 || $(PY) -m ensurepip >/dev/null; } && \
	  $(PY) -m pip install --quiet --disable-pip-version-check --require-hashes -r requirements-dev.lock && \
	  $(PY) -m pip install --quiet --disable-pip-version-check --no-deps -e .; \
	fi

test-all: test-brain test-macos test-clients

test-brain: venv
	$(PY) -m pytest -p no:cacheprovider

test-protocol: venv
	$(PY) -m pytest -p no:cacheprovider tests/test_protocol_spec.py
	app/scripts/test.sh --filter ProtocolSpecTests
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-client-core --test spec

# Re-record the Python outputs the Rust brain port is checked against
# (clients/brain/fixtures/golden.json). Run after changing a ported module.
brain-golden: venv
	$(PY) clients/brain/scripts/gen_golden.py
	$(PY) clients/brain/scripts/gen_golden_stage2.py

# Rust parity against the Python brain as it is now (what CI checks):
# re-record the fixtures, then run the Rust parity tests on them.
brain-golden-check: brain-golden
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-brain-core --test golden --test golden2

lint-rust:
	cargo fmt --manifest-path $(CLIENTS) --all -- --check
	cargo clippy --locked --manifest-path $(CLIENTS) --workspace --all-targets -- -D warnings

# The floors sit a few points under today's numbers (81% and 91%), so a
# change that drops tests for the safety gate, the planner loop, the command
# parser or the pointer lane fails CI.
CORE_COVERAGE = src/freefall/safety/*,src/freefall/brain/*,src/freefall/commands.py,src/freefall/point/*,src/freefall/redact.py

coverage: venv
	$(PY) -m pytest -p no:cacheprovider --cov=freefall --cov-report=term-missing:skip-covered
	$(MAKE) coverage-floor
	FREEFALL_PYTHON="$(abspath $(PY))" cargo llvm-cov --locked --manifest-path $(CLIENTS) --workspace --summary-only

test-clients: venv
	FREEFALL_PYTHON="$(abspath $(PY))" cargo test --locked --manifest-path $(CLIENTS)

test-windows:
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-windows

test-linux:
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-linux

test-macos:
	app/scripts/test.sh

build-clients:
	cargo build --locked --release --manifest-path $(CLIENTS)


coverage-floor:
	$(PY) -m coverage report --format=total --fail-under=78
	$(PY) -m coverage report --include='$(CORE_COVERAGE)' --fail-under=88
