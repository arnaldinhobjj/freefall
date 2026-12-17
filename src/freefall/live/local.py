"""Local Live mode: hands-free listening with no cloud model and no key.

The microphone stays open. A voice detector on this Mac cuts the stream
into utterances; each one is transcribed by the configured speech-to-text
(`stt`, e.g. a local Gemma through Ollama) and handed to the session as a
`hear` call. The session then decides whether the user was talking to
Freefall or to someone else (live/addressee.py, the local planner model),
and runs it like a push-to-talk request: read-back or announce per the
permission mode, instant commands, then the planner loop.

    mic PCM -> EnergyVAD -> stt.transcribe -> hear(text) -> Session.hear
                                                    addressed? -> start / answer / stop

Screen frames are not streamed anywhere: the planner takes the newest frame
from the ring when a request starts, as with push to talk.

Spec: `local` (or `local:` with anything after it, ignored).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence

from ..audio.stt import make_stt
from ..audio.vad import EnergyVAD
from ..types import Frame, ToolSpec
from .base import LiveEvent

RATE = 24_000  # what the client sends
MIN_UTTERANCE_S = 0.12  # less voice than this (a click, a tap) is not transcribed; a quick "stop" has ~0.2 s
MIN_SILENCE_MS = 700
FLOOR_WINDOW_S = 3.0  # always listening: a fan or AC must not keep the detector open
log = logging.getLogger("freefall.live")  # hands free in a room: allow a breath mid-sentence


class LocalLiveBackend:
    max_fps = 1.0  # frames are only kept by the session's ring, never sent
    audio_rate = RATE
    prefers_crops = False

    def __init__(self, stt, *, silence_ms: int | None = None, max_utterance_s: float = 30.0):
        self.model = "local"
        self.name = "local"
        self.stt_name = getattr(stt, "name", "")
        self.stt = stt
        self.vad = EnergyVAD(rate=RATE, hangover_ms=max(MIN_SILENCE_MS, int(silence_ms or 0)),
                             max_utterance_s=max_utterance_s, floor_window_s=FLOOR_WINDOW_S)
        self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self.utterances: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=8)
        self.worker: asyncio.Task | None = None
        self.frames_sent = 0
        self.reconnects = 0
        self.calls = 0
        self.dropped = 0
        self.closed = False

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        self.worker = asyncio.get_running_loop().create_task(self._transcribe_loop())

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        if rate != RATE:
            from .base import resample_pcm16

            pcm = resample_pcm16(pcm, rate, RATE)
        for ev in self.vad.feed(pcm):
            if ev.kind == "start":
                await self.q.put(LiveEvent("activity", active=True))
            elif ev.kind == "end":
                await self.q.put(LiveEvent("activity", active=False))
                # Voiced time, not the cut: the cut also holds the pause
                # that ended it and the lead-in before it.
                seconds = self.vad.last_voiced_s
                if seconds < MIN_UTTERANCE_S:
                    log.info("live dropped a sound: too short (%.2f s of voice)", seconds)
                    continue
                try:
                    self.utterances.put_nowait(ev.pcm)
                except asyncio.QueueFull:
                    self.dropped += 1  # transcription far behind: keep the mic loop moving
                    log.warning("live dropped a sentence: speech-to-text is %d sentences behind", self.utterances.qsize())

    async def _transcribe_loop(self) -> None:
        """One utterance at a time, in the order spoken."""
        while True:
            pcm = await self.utterances.get()
            if pcm is None:
                return
            try:
                text = (await self.stt.transcribe(pcm, RATE)).strip()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("live speech-to-text %s failed: %s", self.stt_name, type(exc).__name__)
                await self.q.put(LiveEvent("error", text=f"speech-to-text: {type(exc).__name__}: {exc}"[:200]))
                continue
            if not text:
                log.info("live dropped a sentence: speech-to-text heard no words (%.1f s of audio)", len(pcm) / 2 / RATE)
                continue
            self.calls += 1
            await self.q.put(LiveEvent("transcript_in", text=text, final=True))
            await self.q.put(LiveEvent("tool_call", call_id=f"hear_{self.calls}", name="hear", args={"text": text}))
            await self.q.put(LiveEvent("turn_complete"))

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        return False  # nothing to send: the planner reads the ring itself

    async def send_text(self, text: str) -> None:
        return None  # notes for a realtime model; the planner reports by itself

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        return None

    async def events(self) -> AsyncIterator[LiveEvent]:
        while True:
            ev = await self.q.get()
            yield ev
            if ev.kind == "closed":
                return

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.worker is not None and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await self.q.put(LiveEvent("closed"))


def create(model: str, config, silence_ms: int | None = None, stt=None, **kw) -> LocalLiveBackend:
    """`stt` overrides the configured speech-to-text (tests)."""
    if stt is not None:
        return LocalLiveBackend(stt, silence_ms=silence_ms, **kw)
    if not config.stt:
        raise ValueError("local Live mode needs a speech-to-text model (set stt)")
    backend = LocalLiveBackend(make_stt(config.stt, config), silence_ms=silence_ms, **kw)
    backend.stt_name = config.stt  # the spec, for brain.log
    return backend
