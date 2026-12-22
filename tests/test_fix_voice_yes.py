"""The spoken yes to a read-back: a refusal, a change or a new request that
happens to start with a yes word must not approve what is waiting."""
import pytest

from freefall.server.session import is_yes


@pytest.mark.parametrize("text", [
    "okay, never mind", "ok nevermind", "yeah, forget it", "ok hold on", "okay, abort", "yes, can't do that",
    "right, wrong one", "sure, but not that", "yes but the other one", "okay, open Notes instead",
    "do nothing", "do you mean Safari?", "do the other one", "go back", "go to Gmail", "go away",
    "OK Freefall, open Notes", "Okay, Free fall. Scroll down.",
    "sim, espera", "sim, cancela", "ja, stopp", "oui, arrête", "oui attendez",
])
def test_refusals_and_changes_are_not_a_yes(text):
    assert not is_yes(text)


@pytest.mark.parametrize("text", [
    "Freefall, yes", "Hey Freefall, go ahead", "Okay Freefall", "yes Freefall", "go", "go for it", "go ahead please",
    "go on", "do it", "do that", "do so", "do", "yes, open it", "OK Freefall, yes please",
])
def test_a_yes_still_counts_with_or_without_the_name(text):
    assert is_yes(text)
