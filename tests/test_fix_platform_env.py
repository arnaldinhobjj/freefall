"""FREEFALL_* values that are empty or mistyped must not switch a safety setting."""
import pytest

from freefall import config
from freefall.cli import main


@pytest.fixture(autouse=True)
def no_files(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml"])


@pytest.mark.parametrize("name", ["FREEFALL_CONFIRMATIONS", "FREEFALL_MAX_TURNS", "FREEFALL_RISK_THRESHOLD"])
def test_an_empty_variable_is_the_same_as_unset(monkeypatch, name):
    monkeypatch.setenv(name, "")
    cfg, default = config.load_config(), config.Config()
    assert (cfg.confirmations, cfg.max_turns, cfg.risk_threshold) == (
        default.confirmations, default.max_turns, default.risk_threshold)


def test_an_empty_variable_still_clears_a_text_setting(monkeypatch):
    monkeypatch.setenv("FREEFALL_GROUNDER", "")  # documented: "" = accessibility only
    assert config.load_config().grounder == ""


@pytest.mark.parametrize("name,value", [
    ("FREEFALL_CONFIRMATIONS", "ture"), ("FREEFALL_ZERO_RETENTION", "enabled"), ("FREEFALL_MAX_TURNS", "abc"),
    ("FREEFALL_FPS", "fast"), ("FREEFALL_RISK_THRESHOLD", "nan"),
])
def test_a_mistyped_value_is_an_error_that_names_the_variable(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(config.ConfigError, match=name):
        config.load_config()
    assert main(["doctor"]) == 2  # one line, not a traceback
    assert name in capsys.readouterr().err


def test_spaces_around_values_are_ignored(monkeypatch):
    monkeypatch.setenv("FREEFALL_ZERO_RETENTION", "1 ")
    monkeypatch.setenv("FREEFALL_EXCLUDE_BUNDLE_IDS", "com.a.One, com.b.Two")
    cfg = config.load_config()
    assert cfg.zero_retention is True and cfg.exclude_bundle_ids == ["com.a.One", "com.b.Two"]


def test_nan_in_a_file_is_refused(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("risk_threshold = nan\n")  # risk >= nan is never true: the gate would never ask
    with pytest.raises(config.ConfigError, match="risk_threshold"):
        config.load_config(p)


@pytest.mark.parametrize("value,expected", [("y", True), ("Y", True), ("n", False), ("N", False)])
def test_y_and_n_are_accepted(monkeypatch, value, expected):
    monkeypatch.setenv("FREEFALL_LEARN", value)
    assert config.load_config().learn is expected
