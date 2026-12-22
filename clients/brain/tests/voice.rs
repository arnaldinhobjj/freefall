//! Same cases as tests/test_fix_voice_yes.py.
use freefall_brain_core::voice::{EnergyVad, is_yes};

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
        "oui mais pas maintenant",
        "yes don\u{2018}t",
        "yes don\u{02bc}t",
        "sim na\u{0303}o",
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

#[test]
fn flush_closes_the_utterance_completely() {
    let loud = [0u8, 64].repeat(1600); // 0.1 s at 16 kHz
    let mut v = EnergyVad::default();
    v.feed(&loud);
    v.feed(&loud);
    assert_eq!(v.flush().len(), 1);
    assert!(v.feed(&loud[..320]).is_empty(), "10 ms after a flush opened a new utterance");
}
