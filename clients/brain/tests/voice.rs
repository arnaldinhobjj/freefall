//! Same cases as tests/test_fix_voice_yes.py.
use freefall_brain_core::voice::is_yes;

#[test]
fn refusals_and_changes_are_not_a_yes() {
    for t in [
        "okay, never mind",
        "ok nevermind",
        "yeah, forget it",
        "ok hold on",
        "yes, can’t do that",
        "yes but the other one",
        "go back",
        "do the other one",
        "do you mean Safari?",
        "OK Freefall, open Notes",
        "Okay, Free fall. Scroll down.",
        "sim, espera",
        "oui, arrête",
    ] {
        assert!(!is_yes(t), "{t}");
    }
}

#[test]
fn a_yes_counts_with_or_without_the_name() {
    for t in
        ["Freefall, yes", "Hey Freefall, go ahead", "Okay Freefall", "yes Freefall", "go", "go for it", "do it", "yes, open it"]
    {
        assert!(is_yes(t), "{t}");
    }
}
