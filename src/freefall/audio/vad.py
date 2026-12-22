"""Energy VAD with adaptive noise floor and hangover. Pure Python."""
from __future__ import annotations

import array
import math
from dataclasses import dataclass, field


def rms_dbfs(pcm: bytes) -> float:
    s = array.array("h")
    s.frombytes(pcm[: len(pcm) // 2 * 2])
    if not s:
        return -120.0
    acc = sum(x * x for x in s) / len(s)
    if acc <= 0:
        return -120.0
    return 20 * math.log10(math.sqrt(acc) / 32768.0)


@dataclass
class VADEvent:
    kind: str  # start | speech | end
    pcm: bytes = b""  # whole utterance so far (speech) or final (end)
    t: float = 0.0  # seconds since stream start


@dataclass
class EnergyVAD:
    rate: int = 16000
    margin_db: float = 12.0  # above the noise floor
    min_db: float = -45.0  # absolute floor for speech
    start_ms: int = 90  # speech needed to open
    hangover_ms: int = 500  # silence needed to close
    max_utterance_s: float = 20.0
    noise_db: float = -60.0
    # >0: the noise floor is also the quietest chunk of the last floor_window_s
    # seconds, so steady room noise louder than min_db (a fan, an AC) cannot
    # hold the detector open for good. 0 keeps the floor learned only while
    # quiet (push to talk).
    floor_window_s: float = 0.0
    _recent: list = field(default_factory=list)  # (samples, dB) per chunk, newest last
    _utt_voiced: int = 0  # voiced samples in the open utterance
    last_voiced_s: float = 0.0  # voiced seconds of the utterance that just ended
    _voiced_samples: int = 0
    _silent_samples: int = 0
    _active: bool = False
    _buf: bytearray = field(default_factory=bytearray)
    _pre: list[bytes] = field(default_factory=list)
    _total_samples: int = 0

    @property
    def _t(self) -> float:
        return self._total_samples / self.rate

    def feed(self, pcm: bytes) -> list[VADEvent]:
        # Count PCM16 samples so fractional milliseconds survive across chunks.
        samples = len(pcm) // 2
        self._total_samples += samples
        db = rms_dbfs(pcm)
        total = 0
        if self.floor_window_s > 0:
            self._recent.append((samples, db))
            keep, total = [], 0
            for n, d in reversed(self._recent):
                keep.append((n, d))
                total += n
                if total >= self.floor_window_s * self.rate:
                    break
            self._recent = keep[::-1]
        floor = self.noise_db
        if self.floor_window_s > 0 and total >= min(1.0, self.floor_window_s) * self.rate:
            # Speech has gaps between words: the quietest chunk of the window
            # is the room. Until a second is heard, the learned floor rules
            # (speech right at the start must still open the detector).
            floor = max(floor, min(d for _, d in self._recent))
        voiced = db > max(self.min_db, floor + self.margin_db)
        if not voiced and not self._active:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        out: list[VADEvent] = []
        if not self._active:
            self._pre = (self._pre + [pcm])[-10:]
            self._voiced_samples = self._voiced_samples + samples if voiced else 0
            if self._voiced_samples * 1000 >= self.start_ms * self.rate:
                self._active = True
                self._utt_voiced = self._voiced_samples
                self._silent_samples = 0
                self._buf = bytearray(b"".join(self._pre))
                out.append(VADEvent("start", t=self._t))
            return out
        self._buf.extend(pcm)
        self._silent_samples = 0 if voiced else self._silent_samples + samples
        if voiced:
            self._utt_voiced += samples
        out.append(VADEvent("speech", bytes(self._buf), self._t))
        if (
            self._silent_samples * 1000 >= self.hangover_ms * self.rate
            or len(self._buf) / 2 / self.rate >= self.max_utterance_s
        ):
            out.append(VADEvent("end", bytes(self._buf), self._t))
            self.last_voiced_s = self._utt_voiced / self.rate
            self._active = False
            self._voiced_samples = 0
            self._buf = bytearray()
            self._pre = []
        return out

    def drop(self) -> None:
        """Forget the open utterance and its lead-in; the noise floor stays."""
        self._active = False
        self._voiced_samples = 0
        self._buf = bytearray()
        self._pre = []

    def flush(self) -> list[VADEvent]:
        if self._active and self._buf:
            self._active = False
            pcm, self._buf = bytes(self._buf), bytearray()
            return [VADEvent("end", pcm, self._t)]
        return []
