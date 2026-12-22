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
             (speaking) -> stt of the words so far -> hear_partial(text)
                           named and a complete request? -> start early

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
# After this much quiet, transcribe what was said while the rest of the pause
# that ends a sentence (MIN_SILENCE_MS) is still running: the transcript is
# then ready, or nearly, when the sentence is over. Nothing is handed over
# before that, and it is dropped when the user goes on talking.
EARLY_STT_MS = 300
FLOOR_WINDOW_S = 3.0  # always listening: a fan or AC must not keep the detector open
log = logging.getLogger("freefall.live")  # hands free in a room: allow a breath mid-sentence


class LocalLiveBackend:
    max_fps = 1.0  # frames are only kept by the session's ring, never sent
    audio_rate = RATE
    prefers_crops = False

    def __init__(self, stt, *, silence_ms: int | None = None, max_utterance_s: float = 30.0,
                 partial_every_s: float = 0.0):
        self.model = "local"
        self.name = "local"
        self.stt_name = getattr(stt, "name", "")
        self.stt = stt
        self.vad = EnergyVAD(rate=RATE, hangover_ms=max(MIN_SILENCE_MS, int(silence_ms or 0)),
                             max_utterance_s=max_utterance_s, floor_window_s=FLOOR_WINDOW_S)
        self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()
        # (audio, its transcription when one was started during the closing pause)
        self.utterances: asyncio.Queue[tuple[bytes, asyncio.Task | None] | None] = asyncio.Queue(maxsize=8)
        self._early: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None
        self.frames_sent = 0
        self.reconnects = 0
        self.calls = 0
        self.dropped = 0
        self.closed = False
        self.epoch = 0  # goes up at a Stop: transcripts of older speech are dropped
        # While a long sentence is still being spoken: transcribe what was
        # said so far every partial_every_s seconds and hand it over as a
        # `hear_partial` call, so the session can start on a request before
        # the user stops talking (as Skydive does). 0 = off.
        self.partial_every_s = max(0.0, float(partial_every_s or 0))
        self.utt = 0  # utterances begun
        self.ended = 0  # utterances ended
        self.transcribing = False
        self.partials = 0
        self._partial_at = 0.0  # seconds of the open utterance at its last partial
        self._partial: asyncio.Task | None = None

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        self.worker = asyncio.get_running_loop().create_task(self._transcribe_loop())

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        if rate != RATE:
            from .base import resample_pcm16

            pcm = resample_pcm16(pcm, rate, RATE)
        for ev in self.vad.feed(pcm):
            if ev.kind == "start":
                self.utt += 1
                self._partial_at = 0.0
                await self.q.put(LiveEvent("activity", active=True))
            elif ev.kind == "speech":
                self._maybe_partial(ev.pcm)
                self._maybe_early(ev.pcm)
            elif ev.kind == "end":
                self.ended = self.utt
                await self.q.put(LiveEvent("activity", active=False))
                # Voiced time, not the cut: the cut also holds the pause
                # that ended it and the lead-in before it.
                seconds = self.vad.last_voiced_s
                early, self._early = self._early, None
                if seconds < MIN_UTTERANCE_S:
                    self._drop(early)
                    log.info("live dropped a sound: too short (%.2f s of voice)", seconds)
                    continue
                try:
                    self.utterances.put_nowait((ev.pcm, early))
                except asyncio.QueueFull:
                    self._drop(early)
                    self.dropped += 1  # transcription far behind: keep the mic loop moving
                    log.warning("live dropped a sentence: speech-to-text is %d sentences behind", self.utterances.qsize())

    @staticmethod
    def _drop(task: asyncio.Task | None) -> None:
        if task is not None:
            task.cancel()

    def _forget_early(self) -> None:
        self._drop(self._early)
        self._early = None

    def _maybe_early(self, pcm: bytes) -> None:
        """Start (or drop) the transcription that overlaps the closing pause."""
        vad = self.vad
        quiet_ms = vad._silent_samples * 1000 / vad.rate
        if quiet_ms < EARLY_STT_MS:
            if self._early is not None and quiet_ms == 0:
                self._forget_early()  # still talking
            return
        if self._early is None:
            # A short sound is not transcribed at all; a sentence behind
            # another one waits its turn.
            if vad._utt_voiced / vad.rate >= MIN_UTTERANCE_S and self.utterances.empty():
                self._early = asyncio.get_running_loop().create_task(self.stt.transcribe(pcm, RATE))
                self._early.add_done_callback(lambda t: t.cancelled() or t.exception())  # _text_of tries again
        elif not self._still():
            # Too soft to count as speech, too loud for silence: perhaps the
            # end of the sentence. Transcribe all of it when it is over.
            self._drop(self._early)

    def _still(self) -> bool:
        """The newest chunk is well below what counts as speech here."""
        vad = self.vad
        floor = max(vad.noise_db, min(db for _, db in vad._recent))
        return vad._recent[-1][1] <= max(vad.min_db, floor + vad.margin_db) - 6

    async def _text_of(self, pcm: bytes, early: asyncio.Task | None) -> str:
        if early is not None:
            await asyncio.wait({early})
            if not early.cancelled() and early.exception() is None:
                return early.result().strip()
        return (await self.stt.transcribe(pcm, RATE)).strip()

    @property
    def hearing(self) -> bool:
        """A sentence is being said, waits, or is being transcribed."""
        return self.ended < self.utt or self.transcribing or not self.utterances.empty() or not self.q.empty()

    def drop_pending(self) -> None:
        """The user pressed Stop: forget speech that has not become a request
        yet (still open, waiting, or being transcribed), as push to talk does."""
        self.epoch += 1
        self._forget_early()
        while not self.utterances.empty():
            item = self.utterances.get_nowait()
            if item is not None:
                self._drop(item[1])
        if self.vad.flush():
            self.q.put_nowait(LiveEvent("activity", active=False))
        self.ended = self.utt  # a partial still being transcribed is too late

    async def drop_audio(self) -> None:
        self.vad.drop()
        self._forget_early()
        if self.ended < self.utt:  # mid-sentence; a partial still being transcribed is now too late
            self.ended = self.utt
            log.info("live dropped a sentence: muted before it ended")
            await self.q.put(LiveEvent("activity", active=False))

    def _maybe_partial(self, pcm: bytes) -> None:
        """One partial transcription at a time, at most every partial_every_s
        of audio, from 1.2 s in (a short request needs none)."""
        if not self.partial_every_s:
            return
        secs = len(pcm) / 2 / RATE
        if secs < 1.2 or secs - self._partial_at < self.partial_every_s:
            return
        if self._partial is not None and not self._partial.done():
            return
        self._partial_at = secs
        self._partial = asyncio.get_running_loop().create_task(self._transcribe_partial(pcm, self.utt))

    async def _transcribe_partial(self, pcm: bytes, utt: int) -> None:
        try:
            text = (await self.stt.transcribe(pcm, RATE)).strip()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("live partial speech-to-text failed: %s", type(exc).__name__)
            return
        # Too late: the sentence ended (its final transcript is on the way)
        # or another one began.
        if not text or utt != self.utt or self.ended >= utt or self.closed:
            if text and not self.closed:
                # Speech-to-text was slower than the sentence: say so, or the
                # log shows no partial at all (Mac test with a busy GPU).
                log.info("live partial: too late (the sentence had ended)")
            return
        self.partials += 1
        await self.q.put(LiveEvent("tool_call", call_id=f"partial_{utt}_{self.partials}", name="hear_partial",
                                   args={"text": text, "utt": utt}))

    async def _transcribe_loop(self) -> None:
        """One utterance at a time, in the order spoken."""
        while True:
            item = await self.utterances.get()
            if item is None:
                return
            pcm, early = item
            epoch = self.epoch
            self.transcribing = True
            try:
                text = await self._text_of(pcm, early)
            except asyncio.CancelledError:
                self._drop(early)
                raise
            except Exception as exc:
                log.warning("live speech-to-text %s failed: %s", self.stt_name, type(exc).__name__)
                await self.q.put(LiveEvent("error", text=f"speech-to-text: {type(exc).__name__}: {exc}"[:200]))
                continue
            finally:
                self.transcribing = False  # nothing is awaited before the words are queued
            if epoch != self.epoch:
                log.info("live dropped a sentence: said before Stop")
                continue
            if not text:
                log.info("live dropped a sentence: speech-to-text heard no words (%.1f s of audio)", len(pcm) / 2 / RATE)
                continue
            self.calls += 1
            self.q.put_nowait(LiveEvent("transcript_in", text=text, final=True))
            self.q.put_nowait(LiveEvent("tool_call", call_id=f"hear_{self.calls}", name="hear", args={"text": text}))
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
        self._drop(self._early)
        if self._partial is not None and not self._partial.done():
            self._partial.cancel()
            await asyncio.gather(self._partial, return_exceptions=True)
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
    if getattr(config, "start_on_partial", True):
        kw.setdefault("partial_every_s", float(getattr(config, "partial_every_s", 1.0) or 0))
    backend = LocalLiveBackend(make_stt(config.stt, config), silence_ms=silence_ms, **kw)
    backend.stt_name = config.stt  # the spec, for brain.log
    return backend
