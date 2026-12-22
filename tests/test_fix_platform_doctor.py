from freefall import cli
from freefall.config import Config


def test_doctor_says_when_the_selected_local_server_is_down():
    ok = [("Accessibility", "ok", "")]
    cfg = Config(provider="ollama:qwen3")
    fixes = cli.doctor_fixes(ok, {"openrouter"}, set(), cfg)
    assert len(fixes) == 1 and "ollama:qwen3" in fixes[0]
    assert cli.doctor_fixes(ok, {"openrouter"}, {"ollama"}, cfg) == []


def test_doctor_names_the_variable_for_an_alias(monkeypatch):
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    fix = cli.doctor_fixes([], {"openrouter"}, set(), Config(provider="google:gemini-3"))[0]
    assert "GEMINI_API_KEY" in fix and "the google key" not in fix
