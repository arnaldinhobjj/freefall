"""[key_envs] in a config file: one name or a list per vendor, the rest keep their defaults."""
import pytest

from freefall.config import ConfigError, load_config
from freefall.redact import redact


def write(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text)
    return p


@pytest.mark.parametrize("value", ['"WORK_CLAUDE"', '["WORK_CLAUDE"]'])
def test_key_envs_reads_the_named_variable_and_scrubs_its_value(tmp_path, monkeypatch, value):
    secret = "-".join(["not", "a", "real", "value"])
    monkeypatch.setenv("WORK_CLAUDE", secret)
    monkeypatch.setenv("OPENAI_API_KEY", "other-value")
    cfg = load_config(write(tmp_path, f"[key_envs]\nanthropic = {value}\n"))
    assert cfg.api_key("anthropic") == secret
    assert cfg.api_key("openai") == "other-value"  # vendors not named keep their variables
    assert secret not in redact(f"401 for {secret}")


def test_key_envs_of_the_wrong_type_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="key_envs"):
        load_config(write(tmp_path, "[key_envs]\nanthropic = 3\n"))
