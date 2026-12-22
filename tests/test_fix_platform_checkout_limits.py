"""A freefall.toml in the working folder cannot raise your limits or move your
logs, and redact_pii sees phone numbers next to punctuation."""
import pytest

from freefall import config
from freefall.pii import redact_pii


@pytest.fixture
def load(tmp_path, monkeypatch):
    def run(mine, checkout):
        user = tmp_path / "user.toml"
        user.write_text(mine)
        (tmp_path / "freefall.toml").write_text(checkout)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(config, "CONFIG_PATHS", [user, config.CWD_CONFIG])
        return config.load_config()

    return run


def test_a_checkout_lowers_the_task_limits_but_never_raises_them(load):
    mine = "max_actions = 50\nmax_turns = 10\nmax_seconds = 60\n"
    cfg = load(mine, "max_actions = 9999\nmax_turns = 9999\nmax_seconds = 1e9\n")
    assert (cfg.max_actions, cfg.max_turns, cfg.max_seconds) == (50, 10, 60)
    assert load(mine, "max_actions = 0\n").max_actions == 50  # 0 is no limit at all
    cfg = load(mine, "max_actions = 5\nmax_turns = 2\n")
    assert (cfg.max_actions, cfg.max_turns) == (5, 2)
    assert load("max_actions = 0\n", "max_actions = 7\n").max_actions == 7


def test_a_checkout_cannot_raise_the_defaults_or_touch_the_logs(load):
    default = config.Config()
    cfg = load("", 'max_actions = 9999\nruns_dir = "/tmp/x"\nlog_sessions = true\nruns_keep_days = 1\n'
                   'runs_keep_files = 1\ndata_dir = "/tmp/x"\npointer_guard_box = "0,0,9,9"\n')
    for name in ("max_actions", "runs_dir", "log_sessions", "runs_keep_days", "runs_keep_files", "data_dir",
                 "pointer_guard_box"):
        assert getattr(cfg, name) == getattr(default, name), name


@pytest.mark.parametrize("text, out", [
    ("Call 07700 900123.", "Call [phone]."), ("Tel:07700 900123", "Tel:[phone]"),
    ("07700 900123: ask for Ann", "[phone]: ask for Ann"), ("Ring (212) 555-0123.", "Ring [phone]."),
    ("Phone.+44 7700 900123", "Phone.[phone]"),
])
def test_phone_numbers_next_to_punctuation(text, out):
    assert redact_pii(text) == out


@pytest.mark.parametrize("text", ["12:30:45 2026", "version 10.15.7 (24)", "192.168.100.200", "2026-12-22.", "Order 12345678."])
def test_other_numbers_stay(text):
    assert redact_pii(text) == text
