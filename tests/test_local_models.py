"""Local models: speech-to-text on a local server with no key, the Local
planner's voice fallback, and Qwen3-VL's 0-1000 grid."""

import asyncio

import httpx
import pytest

from freefall.audio import stt as stt_mod
from freefall.audio.stt import OpenAITranscription, make_stt
from freefall.cli import LOCAL_STT, OLLAMA_STT, local_stt_note, serve_notes
from freefall.commands import NORM1000, PIXELS, model_space
from freefall.config import Config
from freefall.providers import get_provider


def _clear_keys(monkeypatch):
    for name in ("OPENAI_API_KEY", "OPENAI_COMPATIBLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "FREEFALL_OPENAI_COMPATIBLE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _mock_client(monkeypatch, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": " open mail "})

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(stt_mod, "client", lambda base_url="": c)


@pytest.mark.parametrize("spec,url", [
    ("ollama:gemma4:e2b", "http://localhost:11434/v1/audio/transcriptions"),
    ("vllm:openai/whisper-large-v3-turbo", "http://localhost:8000/v1/audio/transcriptions"),
    ("openai-compatible:Systran/faster-whisper-small", "http://localhost:8000/v1/audio/transcriptions"),
])
def test_local_stt_needs_no_key(monkeypatch, spec, url):
    _clear_keys(monkeypatch)
    seen = []
    _mock_client(monkeypatch, seen)
    stt = make_stt(spec, Config())
    assert isinstance(stt, OpenAITranscription) and stt.name == spec
    assert asyncio.run(stt.transcribe(b"\0\0" * 160, 16000)) == "open mail"
    assert str(seen[0].url) == url
    assert "authorization" not in seen[0].headers
    assert b'name="model"\r\n\r\n' + spec.split(":", 1)[1].encode() in seen[0].content


def test_local_stt_sends_an_optional_key(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "local-secret")
    seen = []
    _mock_client(monkeypatch, seen)
    asyncio.run(make_stt("vllm:whisper", Config()).transcribe(b"\0\0", 16000))
    assert seen[0].headers["authorization"] == "Bearer local-secret"


def test_cloud_stt_still_needs_a_key(monkeypatch):
    _clear_keys(monkeypatch)
    with pytest.raises(RuntimeError, match="no API key"):
        asyncio.run(make_stt("openai:gpt-4o-mini-transcribe", Config()).transcribe(b"\0\0", 16000))


def test_local_planner_gets_local_voice_without_an_openai_key(monkeypatch):
    _clear_keys(monkeypatch)
    cfg = Config(provider="ollama:qwen3-vl:8b", decider="local")
    notes = serve_notes(cfg)
    assert cfg.stt == OLLAMA_STT  # no Whisper server set up: the planner's Ollama
    assert any("gemma4:e2b" in n for n in notes)


def test_local_planner_prefers_whisper_when_its_server_is_set_up(monkeypatch):
    """Mac sound test: gemma4:e2b heard "Freefall, quit Calculator" as "three
    four could calculator"; Whisper through mlx-audio heard it right."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:8091/v1")
    cfg = Config(provider="ollama:qwen3-vl:8b", decider="local")
    notes = serve_notes(cfg)
    assert cfg.stt == LOCAL_STT == "openai-compatible:mlx-community/whisper-large-v3-turbo-asr-fp16"
    assert any("Whisper" in n and "mlx_audio.server" in n for n in notes)


def test_local_voice_fallback_leaves_working_setups_alone(monkeypatch):
    _clear_keys(monkeypatch)
    cfg = Config(provider="openrouter:x/y")  # cloud planner: keep the configured STT
    assert local_stt_note(cfg) is None and cfg.stt.startswith("openai:")
    cfg = Config(provider="ollama:qwen3-vl:8b", stt="vllm:whisper")  # already local
    assert local_stt_note(cfg) is None and cfg.stt == "vllm:whisper"
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    cfg = Config(provider="ollama:qwen3-vl:8b")  # key present: keep the cloud STT
    assert local_stt_note(cfg) is None and cfg.stt.startswith("openai:")


def test_qwen3_vl_points_on_the_grid():
    assert model_space("qwen3-vl:8b") == NORM1000
    assert model_space("Qwen/Qwen3-VL-8B-Instruct") == NORM1000
    assert model_space("qwen2.5vl:7b") == PIXELS
    assert model_space("google/gemini-3.1-flash-lite") == NORM1000
    assert get_provider("ollama:qwen3-vl:8b", Config()).coordinate_space == NORM1000
    assert get_provider("lmstudio:qwen2.5-vl-7b", Config()).coordinate_space == PIXELS
