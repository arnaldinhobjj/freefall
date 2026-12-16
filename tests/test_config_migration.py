"""Config files carry config_version; older files are migrated in memory."""
import logging

import pytest

from freefall import config as C


def load(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text)
    return C.load_config(p)


def test_unversioned_and_current_files_load_the_same(tmp_path):
    a = load(tmp_path, "max_turns = 4\n")
    b = load(tmp_path, f"config_version = {C.CONFIG_VERSION}\nmax_turns = 4\n")
    assert a.max_turns == b.max_turns == 4


def test_each_migration_runs_in_order(monkeypatch):
    monkeypatch.setattr(C, "CONFIG_VERSION", 3)
    monkeypatch.setattr(C, "MIGRATIONS", {
        0: lambda d: d,
        1: lambda d: {("max_turns" if k == "turns" else k): v for k, v in d.items()},
        2: lambda d: {**d, "max_turns": d["max_turns"] + 1},
    })
    assert C.migrate({"config_version": 1, "turns": 5}) == {"max_turns": 6}
    assert C.migrate({"config_version": 2, "max_turns": 5}) == {"max_turns": 6}


def test_newer_and_bad_versions(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        cfg = load(tmp_path, f"config_version = {C.CONFIG_VERSION + 1}\nmax_turns = 4\n")
    assert cfg.max_turns == 4 and "newer than this Freefall" in caplog.text
    with pytest.raises(C.ConfigError, match="config_version"):
        load(tmp_path, 'config_version = "two"\n')


def test_unknown_settings_are_named_in_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        load(tmp_path, 'max_turn = 4\nkeys = { openai = "MY_KEY" }\n')
    assert "unknown setting(s) ignored: max_turn" in caplog.text and "keys" not in caplog.text.split("ignored:")[1]
