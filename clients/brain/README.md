# freefall-brain-core

Rust port of the Python brain's platform-free logic, stage 1. Python still runs
the app; this crate is the base the Rust brain grows from, module by module.

| Rust module | Python source |
|---|---|
| `keys` | `act/keys.py` |
| `commands` | `commands.py` (grammar, streaming parser, 0-1000 grid) |
| `elements` | `elements.py` (table validation and prompt lines) |
| `decide` | `decide/base.py`, `decide/local.py` |
| `safety` | `safety/gate.py`, `safety/killswitch.py` |
| `redact` | `redact.py` |
| `instant` | `instant.py` |
| `mapping` | `act/mapping.py`, geometry in `types.py` |
| `clock` | `clock.py` |

Not ported yet: the server and session, providers and remote deciders, live
voice, capture and privacy image checks, the CLI, and macOS input.

## Parity with Python

`tests/golden.rs` replays about 27,000 cases recorded from the Python code
(`fixtures/golden.json`) and fails on any difference: parsed commands and
rejection messages, safety verdicts on macOS and Windows rules, redaction,
instant commands, element tables, coordinate mapping and clocks. Inputs are
hand-picked edge cases plus every string literal in `tests/*.py`.

After changing a ported Python module, re-record and re-test:

    make brain-golden
    cargo test --locked --manifest-path clients/Cargo.toml -p freefall-brain-core

## Differences from Python

- The safety gate is synchronous: `assess(&self)` can run on several threads
  at once, `finalize(&mut self)` runs in command order. A remote decider plugs
  in through the `Decider` trait and must honour its timeout.
- Platform rules take a `Platform` value instead of reading `sys.platform`, so
  both rule sets are tested on any machine.
- `str.isprintable()` treats unassigned code points as printable.
