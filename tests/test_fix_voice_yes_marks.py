"""A "no" written with unusual apostrophes or split accents is still a no."""
import pytest

from freefall.server.session import is_yes


@pytest.mark.parametrize("text", [
    "ok, hold on", "sure, abort", "sure, forget it", "do nothing", "go away", "go back", "ok, later", "right, wrong one",
    "yes but can't", "yes, won't", "ja, stopp", "sí, espera", "oui, arrête", "oui mais pas maintenant",
    "oui, pas maintenant", "oui, jamais", "sim, nunca",
    "yes don\u2018t", "yes don\u02bct", "yes don\u00b4t", "yes don`t", "yes don\uff07t", "sim na\u0303o",
    "oui arre\u0302te", "oui arre\u0302tez",
])
def test_not_a_yes(text):
    assert not is_yes(text)


@pytest.mark.parametrize("text", ["yes go ahead", "sure do it", "ok send it", "sí", "si\u0301", "oui, vas-y", "d\u2019accord", "d\u2018accord"])
def test_a_yes(text):
    assert is_yes(text)
