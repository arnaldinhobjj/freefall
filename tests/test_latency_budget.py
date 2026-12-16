"""The latency budget setting (Fast / Balanced / Accurate)."""
import pytest

from freefall.config import Config, ConfigError, load_config


def load(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text)
    return load_config(p)


def test_balanced_is_the_default_and_changes_nothing(tmp_path):
    cfg = load(tmp_path, "")
    d = Config()
    assert cfg.latency == "balanced"
    assert (cfg.max_edge, cfg.first_turn_max_edge, cfg.jpeg_quality) == (d.max_edge, d.first_turn_max_edge,
                                                                         d.jpeg_quality)


def test_fast_and_accurate_change_frame_size_and_quality(tmp_path):
    fast = load(tmp_path, 'latency = "fast"')
    accurate = load(tmp_path, 'latency = "Accurate"')
    assert fast.max_edge < Config().max_edge < accurate.max_edge
    assert fast.jpeg_quality < Config().jpeg_quality < accurate.jpeg_quality
    assert accurate.first_turn_max_edge == 0 and accurate.latency == "accurate"


def test_explicit_settings_win_over_the_preset(tmp_path):
    cfg = load(tmp_path, 'latency = "fast"\nmax_edge = 1440')
    assert cfg.max_edge == 1440 and cfg.jpeg_quality == 60


def test_explicit_settings_equal_to_the_default_still_win(tmp_path, monkeypatch):
    d = Config()
    cfg = load(tmp_path, f'latency = "fast"\nmax_edge = {d.max_edge}')
    assert cfg.max_edge == d.max_edge and cfg.jpeg_quality == 60
    monkeypatch.setenv("FREEFALL_JPEG_QUALITY", str(d.jpeg_quality))
    assert load(tmp_path, 'latency = "fast"').jpeg_quality == d.jpeg_quality


def test_env_var_and_bad_values(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEFALL_LATENCY", "fast")
    assert load(tmp_path, "").max_edge == 1024
    monkeypatch.setenv("FREEFALL_LATENCY", "ludicrous")
    with pytest.raises(ConfigError, match="latency must be one of"):
        load(tmp_path, "")
