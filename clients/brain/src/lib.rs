//! Rust port of the Freefall brain's platform-free logic.
//!
//! Each module mirrors one Python module under `src/freefall/` and keeps its
//! behaviour, messages and limits, so the two can be swapped piece by piece:
//!
//! | Rust            | Python                      |
//! |-----------------|-----------------------------|
//! | [`keys`]        | `act/keys.py`               |
//! | [`commands`]    | `commands.py`               |
//! | [`elements`]    | `elements.py`               |
//! | [`decide`]      | `decide/base.py`, `decide/local.py` |
//! | [`safety`]      | `safety/gate.py`, `safety/plan.py`, `safety/killswitch.py` |
//! | [`redact`]      | `redact.py`                 |
//! | [`instant`]     | `instant.py`                |
//! | [`mapping`]     | `act/mapping.py`, `types.py` (geometry) |
//! | [`clock`]       | `clock.py`                  |
//! | [`voice`]       | `audio/vad.py`, batch STT in `audio/stt.py`, `is_yes` |
//! | [`server`]      | handshake and routing helpers from `server/` |
//! | [`providers`]   | `providers/` (HTTP text models), provider parts of `config.py` |
//!
//! `tests/golden.rs` checks every module against outputs recorded from the
//! Python code (`fixtures/golden.json`, made by `scripts/gen_golden.py`).

// Nested `if let` predates let chains (Rust 1.88); either form is fine here.
#![allow(clippy::collapsible_if)]

pub mod clock;
pub mod commands;
pub mod decide;
pub mod elements;
pub mod instant;
pub mod keys;
pub mod mapping;
pub mod providers;
pub mod py;
pub mod redact;
pub mod safety;
pub mod server;
pub mod voice;

/// Which platform's rules apply. Python reads `sys.platform`; here it is a
/// value so both rule sets can be tested anywhere.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Platform {
    MacOs,
    Windows,
    Linux,
}

impl Platform {
    pub fn current() -> Self {
        if cfg!(windows) {
            Platform::Windows
        } else if cfg!(target_os = "macos") {
            Platform::MacOs
        } else {
            Platform::Linux
        }
    }
}
