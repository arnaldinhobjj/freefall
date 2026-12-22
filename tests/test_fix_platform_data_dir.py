from freefall import config


def test_data_dir_expands_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(config, "CONFIG_PATHS", [])
    monkeypatch.setenv("FREEFALL_DATA_DIR", "~/ff")
    assert config.load_config().data_dir == str(tmp_path / "ff")
