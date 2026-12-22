from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import cli, config
from freefall.types import DisplayGeometry


@pytest.fixture
def desk(monkeypatch, tmp_path):
    """`freefall run` in dry-run with a drawn screen and no hooks."""
    monkeypatch.setattr(config, "CONFIG_PATHS", [])
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FREEFALL_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr("freefall.capture.displays.pick_display",
                        lambda i=0: DisplayGeometry(1, 0, 0, 64, 40, 1.0, True))
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (1.0, 1.0))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *a: SimpleNamespace(
        name="drawn", grab=lambda d, m: Image.new("RGB", (64, 40), "white")))
    return tmp_path


@pytest.mark.parametrize("spec", ["foo:bar", "openrouter"])
def test_a_bad_model_name_is_explained_without_a_traceback(desk, capsys, spec):
    assert cli.main(["run", "--provider", spec, "--text", "hi", "--no-tap"]) == 2
    assert "error:" in capsys.readouterr().out


def test_serve_explains_a_refused_base_url(monkeypatch, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [])
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "http://10.0.0.1/v1")
    assert cli.main(["serve", "--provider", "ollama:x", "--decider", "local"]) == 2
    assert "error: base URL" in capsys.readouterr().err
