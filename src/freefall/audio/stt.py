"""Pluggable speech-to-text. Specs:

  openai:<model>      OpenAI /v1/audio/transcriptions (e.g. gpt-4o-mini-transcribe)
  groq:<model>        any OpenAI-compatible transcription endpoint via base_urls
  ollama:<model>      a local server's /v1/audio/transcriptions, no key needed
  vllm:<model>        (e.g. ollama:gemma4:e2b, vllm:openai/whisper-large-v3-turbo,
  openai-compatible:<model>  or a Whisper server through openai-compatible:)
  gemini:<model>      Google Gemini generateContent with inline WAV audio
  fake:<text>         returns fixed text (tests)
"""
from __future__ import annotations

import asyncio
import base64
import json
import io
import time
import wave
from typing import Protocol

import httpx

from ..config import Config, split_spec
from ..providers._http import _safe_error_text, client


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# Servers that run on your own machine: the key is optional.
LOCAL_STT_VENDORS = frozenset({"ollama", "vllm", "openai-compatible"})


class OpenAITranscription:
    def __init__(self, model: str, api_key: str | None, base_url: str, vendor: str = "openai"):
        self.model = model
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.key_required = vendor not in LOCAL_STT_VENDORS
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key and self.key_required:
            raise RuntimeError(f"no API key for STT {self.name}")
        if not self.base_url:
            raise RuntimeError(f"no base URL for STT {self.name}")
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/audio/transcriptions",
            headers={"authorization": f"Bearer {self._key}"} if self._key else {},
            data={"model": self.model, "response_format": "json"},
            files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {resp.text[:200]}")
        return (resp.json().get("text") or "").strip()


class GeminiTranscription:
    _PROMPT = (
        "Transcribe this audio verbatim. Return only the spoken words, "
        "or an empty string if there is no speech."
    )

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = (model or "gemini-3.5-flash-lite").removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        audio_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                        {"text": self._PROMPT},
                    ],
                }
            ],
            # Push to talk takes 120 s (about 400 words): a lower limit cuts the end off.
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 2048},
        }
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self._key, "content-type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        parts = [
            part.get("text", "")
            for cand in resp.json().get("candidates", [])
            for part in cand.get("content", {}).get("parts", [])
            if part.get("text") and not part.get("thought")
        ]
        return "".join(parts).strip()


class FakeSTT:
    def __init__(self, text: str = ""):
        self.text = text
        self.name = "fake"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        # Partial transcripts grow with audio length, like a real recognizer.
        words = self.text.split()
        secs = len(pcm) / 2 / rate
        n = max(1, min(len(words), int(secs * 3)))
        return " ".join(words[:n])


def make_stt(spec: str, config: Config) -> STT:
    vendor, model = split_spec(spec)
    if vendor == "fake":
        return FakeSTT(model)
    if vendor in {"openai", "groq"} | LOCAL_STT_VENDORS:
        key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
        return OpenAITranscription(model, config.api_key(key_vendor), config.base_url(vendor), vendor)
    if vendor == "gemini":
        return GeminiTranscription(model, config.api_key("gemini"), config.base_url("gemini"))
    raise ValueError(f"unknown STT {spec!r}")


class RealtimeTranscriptionStream:
    """One push-to-talk utterance streamed to OpenAI realtime transcription
    while the talk keys are held, so the transcript is ready moments after
    they are released instead of after a whole-clip upload.

    Audio is raw mono PCM16LE at 24 kHz, as the client sends it. `feed` never
    blocks: chunks queue until the socket is open. `final` commits the buffer
    and returns the transcript; it raises on any failure so the caller can
    fall back to whole-clip transcription of the same audio.
    """

    RATE = 24000

    def __init__(self, model: str, api_key: str | None, base_url: str, *, connect_timeout: float = 3.0):
        self.model = model
        self.name = f"openai-realtime-stt:{model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.connect_timeout = connect_timeout
        self._out: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._done: asyncio.Future[str] | None = None
        self._task: asyncio.Task | None = None
        self.deltas: list[str] = []  # partial text as it arrives
        self.last_ms = 0.0

    def url(self) -> str:
        base = self.base_url
        for http, ws in (("https://", "wss://"), ("http://", "ws://")):
            if base.startswith(http):
                base = ws + base[len(http):]
        return base + "/realtime?intent=transcription"

    def start(self) -> RealtimeTranscriptionStream:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        loop = asyncio.get_running_loop()
        self._done = loop.create_future()
        # A stream dropped before final() may have failed: nobody reads that error.
        self._done.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._task = loop.create_task(self._run())
        return self

    def feed(self, pcm: bytes) -> None:
        if pcm and self._done is not None and not self._done.done():
            self._out.put_nowait(bytes(pcm))

    async def final(self, timeout: float = 2.5) -> str:
        """Commit what was fed and wait (bounded) for the transcript."""
        if self._done is None:
            raise RuntimeError("stream not started")
        t0 = time.perf_counter()
        self._out.put_nowait(None)
        try:
            return await asyncio.wait_for(asyncio.shield(self._done), timeout)
        finally:
            self.last_ms = (time.perf_counter() - t0) * 1000

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._done is not None and not self._done.done():
            self._done.cancel()

    def _fail(self, exc: BaseException) -> None:
        if self._done is not None and not self._done.done():
            self._done.set_exception(exc if isinstance(exc, Exception) else RuntimeError(str(exc)))

    async def _run(self) -> None:
        import ssl

        import certifi
        from websockets.asyncio.client import connect

        ssl_ctx = ssl.create_default_context(cafile=certifi.where()) if self.url().startswith("wss://") else None
        try:
            async with asyncio.timeout(self.connect_timeout):
                ws = await connect(self.url(), ssl=ssl_ctx,
                                   additional_headers={"Authorization": f"Bearer {self._key}"})
        except BaseException as exc:
            self._fail(RuntimeError(f"STT stream connect failed: {type(exc).__name__}"))
            if isinstance(exc, asyncio.CancelledError):
                raise
            return
        try:
            async with ws:
                await ws.send(json.dumps({
                    "type": "session.update",
                    "session": {
                        "type": "transcription",
                        "audio": {"input": {
                            "format": {"type": "audio/pcm", "rate": self.RATE},
                            "transcription": {"model": self.model},
                            "turn_detection": None,  # the talk keys mark the end of speech
                        }},
                    },
                }))
                reader = asyncio.create_task(self._read(ws))
                try:
                    while True:
                        chunk = await self._out.get()
                        if chunk is None:
                            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                            break
                        await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                                  "audio": base64.b64encode(chunk).decode("ascii")}))
                    await reader
                finally:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
        except asyncio.CancelledError:
            self._fail(RuntimeError("STT stream closed"))
            raise
        except Exception as exc:
            self._fail(RuntimeError(f"STT stream failed: {type(exc).__name__}"))

    async def _read(self, ws) -> None:
        item = None
        async for raw in ws:
            try:
                ev = json.loads(raw)
            except (TypeError, ValueError):
                continue
            kind = ev.get("type") if isinstance(ev, dict) else None
            if kind == "input_audio_buffer.committed":
                item = ev.get("item_id")
            elif kind == "conversation.item.input_audio_transcription.delta":
                if isinstance(ev.get("delta"), str):
                    self.deltas.append(ev["delta"])
            elif kind == "conversation.item.input_audio_transcription.completed":
                if item is None or ev.get("item_id") == item:
                    text = ev.get("transcript")
                    if self._done is not None and not self._done.done():
                        self._done.set_result(text.strip() if isinstance(text, str) else "")
                    return
            elif kind in ("conversation.item.input_audio_transcription.failed", "error"):
                self._fail(RuntimeError(f"STT stream error: {kind}"))
                return
        self._fail(RuntimeError("STT stream ended without a transcript"))


def make_stt_stream(spec: str, config: Config) -> RealtimeTranscriptionStream | None:
    """`openai-realtime:<model>` -> a stream, or None: "" (off), another
    vendor, or no OpenAI key here."""
    vendor, model = split_spec(spec or "")
    if vendor != "openai-realtime" or not model:
        return None
    key = config.api_key("openai")
    if not key:
        return None
    return RealtimeTranscriptionStream(model, key, config.base_url("openai"))
