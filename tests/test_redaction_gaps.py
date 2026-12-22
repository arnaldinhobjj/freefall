"""Secrets and personal numbers in forms the other redaction tests leave out:
a key in a URL, a key in an env var Freefall was never told about, numbers in
a spoken line, and odd values in a zero-retention log."""
from pathlib import PurePosixPath

import pytest

from freefall import config
from freefall.config import Config, load_config
from freefall.redact import MARK, redact
from freefall.safety.speech import HIDDEN, check
from freefall.telemetry import scrub

# Not key-shaped on purpose: secret scanners read this file too.
VALUE = "-".join(["not", "a", "real", "value"])


@pytest.mark.parametrize("name", ["key", "token", "secret", "api_key", "access_token"])
def test_a_key_in_a_url_is_hidden_and_the_rest_stays(name):
    text = redact(f"404 for https://example.com/v1/models?{name}={VALUE}&alt=sse")
    assert text == f"404 for https://example.com/v1/models?{name}={MARK}&alt=sse"


def test_a_key_in_any_env_var_named_like_one_is_hidden(monkeypatch):
    monkeypatch.setenv("ACME_GATEWAY_TOKEN", VALUE)
    assert redact(f"refused: {VALUE}") == f"refused: {MARK}"
    monkeypatch.delenv("ACME_GATEWAY_TOKEN")
    monkeypatch.setenv("ACME_GATEWAY_NAME", VALUE)
    assert redact(f"refused: {VALUE}") == f"refused: {VALUE}"


@pytest.mark.parametrize("number, reason", [("123-45-6789", "ssn"), ("GB82 WEST 1234 5698 7654 32", "iban")])
def test_identity_and_account_numbers_are_not_spoken(number, reason):
    c = check(f"The form you have open now shows {number} in the second row.")
    assert number not in c.text and HIDDEN in c.text and c.reasons == [reason]


def test_zero_retention_drops_values_that_are_not_plain_text():
    rec = scrub({"where": PurePosixPath("/home/someone/letter.txt"), "seen": {"names": ["Bob"]}, "n": 2},
                zero_retention=True)
    assert rec == {"where": "[omitted]", "seen": {"names": ["[omitted]"]}, "n": 2}


def test_a_cloned_repo_cannot_spell_a_safety_setting_with_a_dash(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "freefall.toml").write_text('risk-check = "off"\nrisk-threshold = 1.1\nmax-turns = 3\n')
    cfg = load_config()
    assert cfg.max_turns == 3  # the file was read, dashes and all
    assert (cfg.risk_check, cfg.risk_threshold) == (Config().risk_check, Config().risk_threshold)
