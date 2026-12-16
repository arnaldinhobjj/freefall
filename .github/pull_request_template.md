## What and why

<!-- What changes, and why. Link the issue if there is one. -->

## How it was tested

<!-- Commands you ran and what they printed, or why a check could not run. -->

- [ ] `make test-python`
- [ ] `make lint` (ruff, mypy)
- [ ] `make test-clients` and `cargo clippy` / `cargo fmt` (if `clients/` or `protocol/` changed)
- [ ] `make brain-golden` re-run (if a Python module ported to Rust changed)
- [ ] `make test-swift` on a Mac (if `app/` changed)

## Safety

- [ ] Tests stay offline: no network, no real screen capture or input.
- [ ] Anything that acts still goes through the safety gate and the kill switch.
- [ ] No keys, tokens or personal data in code, tests, fixtures or logs.
- [ ] New dependencies are pinned exactly, with a reason, and `make lock` was run.
