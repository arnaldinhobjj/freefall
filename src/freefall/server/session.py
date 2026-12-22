"""One app, one task store and at most one acting turn at a time."""

import asyncio
import json
import logging
import math
import re
import struct
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import asdict
from io import BytesIO
from pathlib import Path

from PIL import Image

from .. import instant, instructions, learn, overlay_style, steer
from . import bgverify
from ..audio.stt import make_stt, make_stt_stream
from ..audio.voice import intent_ready
from ..brain import BrainConfig
from ..commands import PIXELS
from ..capture.jpeg import strip_metadata
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..config import split_spec
from ..providers._http import warm as http_warm
from ..decide import Question, get_decider
from ..live.addressee import Verdict
from ..live.addressee import rule as addressee_rule
from ..live.addressee import LEADING_WAKE, name_only, strip_wake
from ..live.addressee import words as addressee_words
from ..providers import get_provider
from ..redact import redact
from ..safety import send_hold, speech
from ..safety.created import FILENAME as CREATED_FILE, CreatedPaths
from ..tasks import TaskStore
from ..elements import ElementStore
from ..types import Frame
from .dispatch import DryRunOnly, SessionBrain, WireGate, WireSink, scripted

HEADER = struct.Struct(">BdI")
# The brain's step-by-step trace (commands, gate verdicts, provider errors),
# with keys redacted. Off unless FREEFALL_LOG_LEVEL=DEBUG: it holds the text
# the AI types.
BRAIN_TRACE = logging.getLogger("freefall.brain")
log = logging.getLogger(__name__)
# Live start/stop and one line per heard sentence (addressed or not, and why,
# never what was said). On at INFO by default (cli.setup_logging).
live_log = logging.getLogger("freefall.live")


def _trace(line: str) -> None:
    if BRAIN_TRACE.isEnabledFor(logging.DEBUG):
        BRAIN_TRACE.debug("%s", redact(str(line)))
MODES = {"dry-run", "background", "drive", "guide"}
GUIDE_HISTORY = 6  # earlier question/answer pairs a Guide follow-up sees
CONVERSATION = 4  # earlier requests and outcomes a new request sees (all modes)
JUST_DID_S = 60.0  # a follow-up this soon after a task is likely about it
CONVERSATION_S = 300.0  # ... when they are this recent: older talk is a new conversation
# Connections stay open for providers._http.KEEPALIVE_S; warming more often
# than this only re-sends a HEAD on a connection that is already open.
WARM_EVERY_S = 60.0
# Permission modes a client picks in session.create (README: Permissions).
# "default": read each request back and wait for a yes before acting.
# "full_access": say the request out loud, then act without asking.
PERMISSIONS = {"default", "full_access"}
READBACK_S = 30  # how long a read-back waits for the user's answer
YES_WORDS = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "correct", "right", "confirm",
             "confirmed", "go", "do", "proceed", "affirmative", "sim", "si", "sí", "oui", "ouais", "d'accord", "ja", "jawohl"}
NO_WORDS = {"no", "nope", "not", "don't", "dont", "cancel", "stop", "wait", "never", "nah", "não", "nao",
             "non", "attends", "nein", "nicht", "warte"}
# After a yes word: takes it back ("okay, never mind") or changes the request
# ("yes but the other one"). Only is_yes reads these.
TAKES_BACK = {"nevermind", "forget", "abort", "halt", "hold", "enough", "cannot", "cant", "wont", "nothing", "wrong",
              "but", "instead", "actually", "rather", "later", "pare", "para", "espera", "cancela", "mas", "pero",
              "arrête", "arrete", "arrêtez", "arretez", "attendez", "mais", "pas", "jamais", "nunca", "stopp", "aber"}
# "go" and "do" are a yes alone or like this; "go back", "do the other one" are requests.
GO_DO = {"ahead", "for", "on", "it", "that", "this", "so", "do", "please", "now", "right"}
# How an answer to Freefall's own question begins.
ANSWER_WORDS = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "no", "nope", "nah",
                "sim", "si", "sí", "oui", "non", "não", "nao", "ja", "nein"}
LIVE_OFF = re.compile(
    r"^\W*(?:please\s+)?(?:(?:turn|switch)\s+(?:live|hands[- ]?free)(?:\s+mode)?\s+off"
    r"|(?:turn|switch)\s+off\s+(?:live|hands[- ]?free)(?:\s+mode)?|stop\s+listening(?:\s+to\s+me)?)"
    r"(?:[\s,]+(?:please|now))*\W*$", re.I)
QUESTION = re.compile(r"^\W*(?:how|where|what|which|who|when|why)(?:'s|’s)?\b", re.I)
HOLD_ON = re.compile(r"\b(?:hold|hang) on\b|\bhold it\b", re.I)  # "wait", in two words


def is_yes(text):
    """A short answer that starts with yes (or the like) and holds no "no",
    "don't", "cancel", "wait"...: "Yes, go ahead" approves, "yeah no" not.
    A leading "Freefall" or "OK Freefall" is the name, not the answer."""
    text = re.sub("[\u0300-\u036f]", "", (strip_wake(text) or text).lower())  # "não" typed as n, a, tilde, o
    words = re.findall(r"[\w']+", re.sub("[’‘ʼ´`＇]", "'", text))
    if not words or len(words) > 6 or words[0] not in YES_WORDS:
        return False
    if words[0] in ("go", "do") and len(words) > 1 and words[1] not in GO_DO and words[1] != "freefall":
        return False
    return not any(w in NO_WORDS or w in TAKES_BACK or w.endswith("n't") for w in words)


STOP_WORDS = {"stop", "cancel", "abort", "halt", "enough", "pare", "para", "arrête", "stopp"}
# Words that may come with a plain stop, no or yes without changing what it means.
SMALL_WORDS = {"it", "that", "this", "now", "please", "thanks", "thank", "you", "everything", "freefall", "free", "fall"}
NO_EXTRA = SMALL_WORDS | {"do", "send", "delete", "buy", "pay", "go", "ahead", "yet", "ok", "okay"}


def plain_words(text):
    return re.findall(r"[\w']+", text.lower().replace("’", "'"))


def is_stop(text):
    """The whole text is a stop: "stop", "cancel it", "stop now". Not "don't
    stop", "stop the music" or "cancel my meeting"."""
    words = set(plain_words(text))
    return bool(words & STOP_WORDS) and words <= STOP_WORDS | SMALL_WORDS | {"the", "task"}


def objects(text):
    """Any word against going on, wherever it stands: "wait", "hold on",
    "please don't send that yet". While a step waits to run, one is enough to
    hold it: a wrong hold costs a moment, a wrong send cannot be undone."""
    return bool(NO_WORDS.intersection(plain_words(text)) or HOLD_ON.search(text))


def is_no(text):
    """A plain no with nothing else in it: "no", "wait", "no, don't send it".
    "No, the second one" is a correction, not this."""
    words = set(plain_words(HOLD_ON.sub("wait", text)))
    return bool(words & NO_WORDS) and words <= NO_WORDS | NO_EXTRA


def is_plain_yes(text):
    """`is_yes` with nothing else in it: not "go back" or "do the other one"."""
    return is_yes(text) and set(plain_words(text)) <= YES_WORDS | SMALL_WORDS | {"ahead", "send"}


CONFIRM = re.compile(
    r"^\W*(?:(?:yes|yeah|yep|yup|sure|perfect|great|good|ok|okay|looks good|sounds good|that's (?:good|great|fine))\W+){0,2}"
    r"(?:please\W+|just\W+)?(?:go ahead(?:\W+and)?\W*)?(?:(?:send|post|delete|submit) (?:it|that|this|them)\W*)?"
    r"(?:now\W*|please\W*|then\W*)*$", re.I)


def confirms(text):
    """A clear, complete go-ahead for a step that counts down: "yes, send it",
    "go ahead and post it". Nothing else may be in it. Not enough for a card
    (`approves`): there the user was not told the step runs by itself."""
    words = set(plain_words(text))
    return "?" not in text and (approves(text) or (
        CONFIRM.match(text.replace("’", "'")) is not None and bool(words & {"send", "post", "delete", "submit", "ahead"})))


def approves(text):
    """A yes that may approve a send, a payment or a delete: stricter than
    `is_yes`. "Yes", "yes, go ahead" and "do it", not "okay", "right" or "yes?"."""
    words = plain_words(text)
    return is_plain_yes(text) and "?" not in text and bool(
        set(words) - {"ok", "okay", "right", "go", "do"} - SMALL_WORDS - {"send"} - {"ahead"}
        or " ".join(words[:2]) in ("go ahead", "do it"))


def _loopback(ws):
    """True when the client is on this machine (a loopback peer or a pipe)."""
    import ipaddress

    addr = getattr(ws, "remote_address", None)
    if not addr:
        return True  # unix socket or pipe: same machine
    host = addr[0] if isinstance(addr, (tuple, list)) else addr
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return str(host).lower() == "localhost"


class NoModel:
    """The planner stand-in for instant commands: they never call a model."""

    name = "instant"
    coordinate_space = PIXELS
    timing = None

    def stream(self, *args, **kwargs):
        raise RuntimeError("instant commands never call a model")


def _point(value):
    """A client-sent {x, y} in global points, or None."""
    if not isinstance(value, dict):
        return None
    x, y = value.get("x"), value.get("y")
    # int or float, not bool (a bool is an int to isinstance)
    if not isinstance(x, (int, float)) or isinstance(x, bool) or not isinstance(y, (int, float)) or isinstance(y, bool):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return {"x": float(x), "y": float(y)}



def added_words(partial: str, final: str, min_words: int = 2) -> tuple[str, bool]:
    """What `final` says after the part `partial` already covered, allowing
    for speech-to-text revising a few words in between ("find invoice" ->
    "find the invoice"). (rest, aligned): aligned is False when too little of
    `partial` is found in `final` to tell where the new words start."""
    import difflib

    def norm(w: str) -> str:
        return "".join(ch for ch in w.lower() if ch.isalnum())

    head = [w for w in (norm(x) for x in partial.split()) if w]
    words = final.split()
    got = [norm(w) for w in words]
    if not head:
        return "", False
    blocks = [b for b in difflib.SequenceMatcher(None, head, got, autojunk=False).get_matching_blocks() if b.size]
    matched = sum(b.size for b in blocks)
    # The partial's last word must be found too, or the end of what ran is unknown.
    if matched < 0.6 * len(head) or not blocks or blocks[-1].a + blocks[-1].size != len(head):
        return "", False
    rest = words[blocks[-1].b + blocks[-1].size:]
    return (" ".join(rest) if sum(1 for w in rest if norm(w)) >= min_words else ""), True


def words_after(partial: str, final: str, min_words: int = 2) -> str:
    """The words `final` adds after `partial` when it starts with the same
    words (case and punctuation aside); "" when it does not or adds fewer
    than `min_words`."""
    def norm(w: str) -> str:
        return "".join(ch for ch in w.lower() if ch.isalnum())

    head = [norm(w) for w in partial.split()]
    words = final.split()
    head = [w for w in head if w]
    got = [norm(w) for w in words]
    i = j = 0
    while i < len(head) and j < len(got):
        if not got[j]:
            j += 1
            continue
        if got[j] != head[i]:
            return ""
        i, j = i + 1, j + 1
    if i < len(head):
        return ""
    rest = words[j:]
    return " ".join(rest) if sum(1 for w in rest if norm(w)) >= min_words else ""

class Session:
    # A "yes" that comes back sooner than this after a confirmation was asked
    # counts as "no": a buffered key press or a double click must not approve
    # something the user has not had time to read.
    CONFIRM_COOLDOWN_S = 0.5
    # A typed or spoken yes to an approval card counts only this long after the
    # card was shown: time to read it, and for speech also the time it takes to
    # say and transcribe, so words from before the card never approve it.
    CARD_READ_S = 1.5
    CARD_HEARD_S = 2.5

    def __init__(self, cfg, ws=None):
        self.ws = ws
        self.local = ws is None
        self.cfg = cfg
        self.id = "s_" + uuid.uuid4().hex
        self.clock = SessionClock()
        self.ring = FrameRing(cfg.ring_size)
        self.tasks = TaskStore()
        # Fire-and-forget work (spawn): held here so the event loop cannot
        # garbage-collect a task before it ends.
        self.background: set[asyncio.Task] = set()
        self.mode = "dry-run"
        self.modes = {"dry-run"}
        self.consent = False
        self.serial = 0
        self.pending = {}
        self.asked_at: dict[str, float] = {}  # confirm id -> when it was asked (monotonic)
        self.audio = bytearray()
        self.job = None
        self.current = None
        self.stopping = False
        self.live_acting = False  # a Live `act` is running: no task may start beside it
        self.stopped = set()
        self.state = {}
        self.held = set()
        self.status = "Listening"
        self.fresh_after = None
        self.capture = None
        self.transcription = None
        self.display = 0
        self.live = None
        # Set from session.create: the app the client aims input at, if any.
        self.target_app = None
        # What the client's frames show: "screen" (the whole display, the
        # default) or "app" (Private mode: only target_app's windows, masked
        # and cropped). The pointer lane needs "app": it never sees the whole
        # display.
        self.capture_mode = "screen"
        self.confirmations = getattr(cfg, "confirmations", True)
        # session.create `permissions`; None (a client that does not send
        # it): no read-back and no full-access exceptions, as before.
        self.permissions = None
        self.readback = None  # key of the read-back waiting for a yes or no
        self.card = None  # key of the approval card waiting (WireGate.ask)
        self.talk_ended = 0.0  # when the talk keys were last released (monotonic)
        # How the user asked the overlay's notes to look (overlay_style.py).
        self.overlay_style = overlay_style.load(cfg)
        # How the user wants Freefall to work, kept between sessions (instructions.py).
        self.instructions = instructions.load(cfg)
        self.instructions_unsaved = False  # changed by asking, but not written (zero retention, a full disk)
        # Drive mode: when the user took over (first input, last input); see pause_for_user.
        self.takeover: tuple[float | None, float] = (None, 0.0)
        self.takeover_told = None
        self.deadline: asyncio.Timeout | None = None  # the running task's time limit
        self.job_brain = None
        # Set during a review pause (WireGate.pause_for_review): False cancels
        # the step, None drops it for a correction, True lets it go now.
        self.review_cancel = None
        self.judging = 0  # sentences being judged right now (hear)
        self.spoken_stops = 0  # "stop" heard: what was still being judged then never runs
        # The client plays `say` lines aloud while the microphone is open, so
        # they can come back through it. None of ours does (the app is silent
        # in Live): one that does says so with the capability `live.speaks`.
        self.speaks = True
        self.review_t = 0.0  # when that countdown began
        self.card_sends = False  # the approval card is about a send, and nothing that pays or deletes
        self.send_hold = False  # the user held a send: sending asks on a card (safety/send_hold.py)
        self.send_hold_app = ""  # where the draft is; "" while not known
        self.send_released = False  # the held send was approved: the next task starts without the hold
        self.sent = False  # this task's last send ran its countdown and went out
        self.finding = False  # typing goes into an address or search field
        self.held_t: float | None = None  # when a sentence that may cancel it began (hear_partial)
        self.cmd_id: str | None = None  # the command being judged or run
        self.withdrawn = ""  # cmd id of a step the user cancelled or corrected before it ran
        self.finals_heard = 0  # final transcripts heard hands free (hear_partial checks it)
        self.same_machine = ws is None or _loopback(ws)
        # Full access: paths the AI created (SafetyGate), kept across
        # restarts in the data folder. Only for a client on this machine:
        # those paths are this machine's files.
        # Zero retention: kept in memory only, forgotten when the brain stops.
        keep = self.same_machine and getattr(cfg, "data_dir", "") and not getattr(cfg, "zero_retention", False)
        self.created_paths = CreatedPaths(Path(cfg.data_dir) / CREATED_FILE if keep else None)
        # Background mode: per-app success counts (bgverify), and the gate's
        # last verdict, which decides whether a silent AX press may be retried.
        path = bgverify.stats_path(cfg)
        self.bg_stats = bgverify.BackgroundStats(path) if path else None
        # Self-improvement: lessons from earlier tasks, and a record of each
        # one (learn.py). None: learning off or zero retention.
        path = learn.learn_path(cfg)
        self.learner = learn.Learner(path, examples=getattr(cfg, "learn_examples", 2)) if path else None
        self.last_verdict = None
        self.last_gate = None
        self.last_error = None
        self.capabilities = set()
        self.acted = []  # (t, verb, line) for every acknowledged mutating command
        self.media_seq = 0
        self.frame_guard = None  # optional per-frame privacy check (privacy.FrameGuard)
        self.ax_windows = []  # target window rects from the last ax.result, frame px
        self.ax_frame = None  # [w, h] of the frame those rects belong to
        self.elements = ElementStore()  # accessibility element tables (ax.elements)
        self.guide_history = []  # Guide mode: (question, what was said and shown), oldest first
        self.conversation = []  # other modes: (when, request, outcome), oldest first
        self.left_undone: dict | None = None  # the task that just ended in an error or unfinished (carry_on)
        self.last_turn: tuple[float, bool, str] | None = None  # (when, ended on a question, what it was about)
        self.guard_refresh = None
        self.guard_stopped = False
        self.displays = {}  # display id -> session.create display info (origin, size in points)
        self.last_scroll = None  # (brain clock, dx, dy) of the last scroll that ran: "again"
        self.ink_until = 0.0  # brain clock: when the last thing Freefall drew fades (0 = nothing up)
        self.request_pointer = None  # {x, y} global points sent with the current request
        self.request_t: float | None = None  # end of the latest request (speech end or typed), until its first action
        self.request_source = ""
        self.stages: dict[str, float] = {}  # stage of the current request -> when it was reached (mark)
        self.warming = None  # task opening model connections at push to talk
        self.warmed_at = None  # brain clock of the last warm-up
        self.stt_stream = None  # realtime transcription of the current push to talk
        self.talking = False  # push to talk: audio is arriving
        self.mic_muted = False  # live.mute: Live hears nothing; audio that still comes is push to talk
        self.partial_watch = None  # task transcribing the audio so far (start_on_partial)
        self.early_brain = None  # the brain started from a partial transcript
        self.early_text = ""  # the partial transcript it started from
        self.early_t: float | None = None  # when it started (brain clock)
        self.prewarming = None  # planner cache warm-up for the current push to talk
        self.telemetry = None  # also set by the bench for planner runs
        # Local Live mode (hands free): what Freefall said lately (the mic
        # hears the speaker too), what the mic heard lately, and the judge
        # of "was that meant for Freefall?".
        self.said: list[tuple[float, str]] = []
        self.heard: list[str] = []
        self.addressee = None
        self.live_watch: list = []  # local Live start-up tasks (frame check, judge warm-up)
        if getattr(cfg, "log_sessions", False):
            from ..telemetry import Telemetry

            self.telemetry = Telemetry(cfg.runs_dir, self.clock, session_id=self.id,
                                       keep_days=cfg.runs_keep_days, keep_files=cfg.runs_keep_files,
                                       zero_retention=getattr(cfg, "zero_retention", False))

    def mark_request(self, source: str, at: float | None = None) -> None:
        """The user just finished asking (speech end or typed request; `at`:
        that was a moment ago): the next action sent closes the
        request-to-first-action clock."""
        self.request_t, self.request_source = self.clock.now() if at is None else at, source
        self.stages = {}

    def mark(self, stage: str, at: float | None = None) -> None:
        """The request that is waiting for its first action reached `stage`
        (first time only): the run log shows where the wait went."""
        if self.request_t is not None and stage not in self.stages:
            self.stages[stage] = self.clock.now() if at is None else at

    async def emit(self, kind, **data):
        if kind == "computer.commands" and live_log.isEnabledFor(logging.INFO):
            # The verbs only: typed text and targets stay out of the log.
            verbs = [str(c.get("line") or "?").split(" ", 1)[0] for c in data.get("cmds") or [] if isinstance(c, dict)]
            live_log.info("task %s: sent %s", self.current, " ".join(verbs[:12]) or "nothing")
        data = self.checked_words(kind, data)
        if kind == "say" and isinstance(data.get("text"), str):
            self.said = (self.said + [(self.clock.now(), data["text"])])[-6:]
        if kind == "ink.draw":
            self.track_ink(data.get("shape"), data.get("ttl_ms") or 0)
        request_t = getattr(self, "request_t", None)
        if kind == "computer.commands" and request_t is not None:
            # The one number behind the 200 ms goal: from the end of the
            # request to the first action on its way to the app.
            first_ms = round((self.clock.now() - request_t) * 1000, 1)
            stages = {k: round((t - request_t) * 1000, 1) for k, t in self.stages.items()}
            self.request_t = None
            live_log.info("task %s: first command %.0f ms after the request (%s)",
                          self.current, first_ms, self.request_source)
            log.debug("request to first action: %.1f ms (%s)", first_ms, self.request_source)
            if self.telemetry:
                self.telemetry.event("first_action", ms=first_ms, source=self.request_source, stages=stages)
        if self.ws is not None:
            await self.ws.send(
                json.dumps(
                    dict(
                        type=kind,
                        id="evt_" + uuid.uuid4().hex,
                        session=self.id,
                        ts=self.clock.now(),
                        data=data,
                    ),
                    allow_nan=False,
                )
            )

    CUE_MS = 2000  # shorter ink is a cue (inspect, find), not something to clear

    def track_ink(self, shape, ttl_ms):
        """Whether anything Freefall drew is up, so "clear the arrows" can be
        told from a request about the user's document. The app does not report
        a mark closed with its X or with Esc."""
        if shape == "clear":
            self.ink_until = 0.0
        elif ttl_ms >= self.CUE_MS:
            self.ink_until = max(self.ink_until, self.clock.now() + ttl_ms / 1000)

    @property
    def inked(self):
        return self.clock.now() < self.ink_until

    def checked_words(self, kind, data):
        """What Freefall is about to say or show, checked before it leaves
        (safety/speech.py): keys, passwords and card numbers are hidden and
        orders copied from the screen are not repeated. Only the reasons are
        logged, never the words."""
        if kind == "say" and isinstance(data.get("text"), str):
            c = speech.check(data["text"])
            if c.changed:
                live_log.info("speech check: changed a spoken line (%s)", ", ".join(sorted(set(c.reasons))))
                data = {**data, "text": c.text}
        elif kind == "ink.draw" and isinstance(data.get("params"), dict):
            for key in ("text", "title"):  # a callout's or panel's words
                if not isinstance(data["params"].get(key), str):
                    continue
                c = speech.check(data["params"][key])
                if c.changed:
                    live_log.info("speech check: changed a callout (%s)", ", ".join(sorted(set(c.reasons))))
                    data = {**data, "params": {**data["params"], key: c.text}}
            p = data["params"]
            if isinstance(p.get("title"), str) and isinstance(p.get("text"), str) \
                    and speech.check(f"{p['title']}: {p['text']}").text != f"{p['title']}: {p['text']}" \
                    and speech.check(p["title"]).text == p["title"] and speech.check(p["text"]).text == p["text"]:
                # A panel titled "Password" with the password under it.
                live_log.info("speech check: hid a panel's text")
                data = {**data, "params": {**p, "text": speech.HIDDEN}}
        elif kind == "task.updated" and isinstance(data.get("notes"), list):
            notes = [speech.check(n).text if isinstance(n, str) else n for n in data["notes"]]
            if notes != data["notes"]:
                live_log.info("speech check: changed a task note")
                data = {**data, "notes": notes}
        return data

    async def emit_media(self, kind, payload):
        """Binary frame to the client (kind 3 = agent voice, PCM16 24 kHz)."""
        if self.ws is not None and payload:
            self.media_seq += 1
            await self.ws.send(HEADER.pack(kind, self.clock.now(), self.media_seq) + payload)

    async def label(self, value):
        if value in ("Paused", "Listening"):
            self.held.clear()
        if value != self.status:
            self.status = value
            await self.emit("computer.label.updated", label=value)

    async def request(self, key, kind, timeout, **data):
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            await self.emit(kind, **data)
            if kind == "confirm.request":
                self.asked_at[key] = time.monotonic()
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return None
        finally:
            self.pending.pop(key, None)
            self.asked_at.pop(key, None)

    def too_soon(self, key) -> bool:
        """Did the answer to confirmation `key` come before the cooldown?"""
        asked = self.asked_at.get(key)
        if asked is None or time.monotonic() - asked >= self.CONFIRM_COOLDOWN_S:
            return False
        log.warning("confirmation %s answered after %.0f ms: counted as no", key,
                    (time.monotonic() - asked) * 1000)
        return True

    def resolve(self, key, value):
        future = self.pending.get(key)
        if future and not future.done():
            future.set_result(value)

    def validate_mode(self, mode):
        if mode not in MODES or mode not in self.modes:
            raise ValueError("mode unavailable on this client")
        if mode == "drive" and not self.consent:
            raise ValueError("drive requires explicit app consent")

    def scripted_ok(self, mode):
        """May a scripted model (fake:) send input in `mode`? Dry-run and
        Guide always (Guide never sends input). Otherwise only background
        mode for a client that limits capture and input to one declared app
        (`target_app`, e.g. FixtureApp in tests and benches): events then go
        to that app's pid and nowhere else."""
        return mode in ("dry-run", "guide") or (mode == "background" and bool(self.target_app) and not self.local)

    async def create(self, data):
        modes = data.get("modes", [])
        displays = data.get("displays", [])
        if not isinstance(modes, list) or not isinstance(displays, list):
            raise ValueError("invalid session capabilities")
        if displays and (type(displays[0]["id"]) is not int or not 0 <= displays[0]["id"] <= 0xFFFFFFFF):
            raise ValueError("invalid display")
        self.modes = MODES.intersection(modes) | {"dry-run"}
        self.consent = data.get("drive_consent") is True
        self.mode = data.get("mode", "dry-run")
        self.validate_mode(self.mode)
        if data.get("displays"):
            self.display = data["displays"][0]["id"]
        self.displays = {
            d["id"]: d for d in displays if isinstance(d, dict) and type(d.get("id")) is int
        }
        self.capabilities = {c for c in data.get("capabilities", []) if isinstance(c, str)}
        self.speaks = "live.speaks" in self.capabilities
        target = data.get("target_app")
        if target is not None and not (isinstance(target, str) and len(target) <= 256 and target.isprintable()):
            raise ValueError("invalid target_app")
        self.target_app = target if isinstance(target, str) and target.strip() else None
        capture = data.get("capture")
        if capture is not None and capture not in ("screen", "app"):
            raise ValueError("invalid capture")
        # Clients from before capture modes limited capture to the target app.
        # ("app" without a target app: the client captures nothing.)
        self.capture_mode = capture or ("app" if self.target_app else "screen")
        if data.get("confirmations") is False:
            self.confirmations = False
        permissions = data.get("permissions")
        if permissions is not None and permissions not in PERMISSIONS:
            raise ValueError("invalid permissions")
        self.permissions = permissions
        if permissions == "full_access":
            # Asks only about money and deleting what the AI did not create
            # (SafetyGate.full_access), even with the confirmations toggle off.
            self.confirmations = True
        await self.emit(
            "session.created",
            session=self.id,
            brain="freefall/0.2",
            provider=self.cfg.provider,
            decider=self.cfg.decider,
            notes_stay=bool(getattr(self.cfg, "notes_stay", True)),
        )
        await self.emit("computer.label.updated", label=self.status)

    def media(self, msg):
        kind, ts, seq = HEADER.unpack_from(msg)
        if not math.isfinite(ts) or ts < 0:
            raise ValueError('invalid timestamp')
        payload = msg[HEADER.size :]
        if kind == 2 and self.live is not None and not self.mic_muted:
            if len(payload) % 2:
                raise ValueError("invalid PCM16")
            self.live.feed_audio(payload)
            return
        if kind == 2:
            if not self.audio:
                self.talk_started()
            if len(payload) % 2 or len(self.audio) + len(payload) > 24000 * 2 * 120:
                self.audio.clear()
                self.drop_stt_stream()
                raise ValueError("invalid or oversized PCM16")
            self.audio.extend(payload)
            if self.stt_stream is not None:
                self.stt_stream.feed(payload)
            return
        if kind != 1 or (self.ring.newest() and seq <= self.ring.seq):
            raise ValueError("invalid frame kind or sequence")
        try:
            image = Image.open(BytesIO(payload), formats=["JPEG"])
        except Image.DecompressionBombError as exc:
            raise ValueError("frame too large") from exc
        with image as im:
            if im.width * im.height > 16000000:
                raise ValueError("frame too large")
            w, h = im.size
            # Validate the whole entropy stream, but decode at 1/8 scale
            # (JPEG DCT scaling): a fraction of the cost of a full decode.
            im.draft("L", (max(1, w // 8), max(1, h // 8)))
            im.load()
        if self.frame_guard is not None and not self.frame_guard(payload):
            # Dropped before the ring, so no model ever sees it. A tripped
            # guard ends Live and any task at once; a frame of a new size
            # (the capture region changed) needs fresh window rects.
            g = self.frame_guard
            work = None
            if g.tripped and not self.guard_stopped:
                self.guard_stopped = True
                work = self.stop_for_guard()
            elif not g.tripped and g.unknown and (self.guard_refresh is None or self.guard_refresh.done()):
                work = self.refresh_guard()
            if work is not None:
                try:
                    self.guard_refresh = asyncio.get_running_loop().create_task(work)
                except RuntimeError:
                    work.close()  # no event loop (unit tests)
            return
        # No EXIF, XMP, ICC or comments reach a model (or the run's frames).
        payload = strip_metadata(payload)
        prev = self.ring.newest()
        self.ring.push(
            Frame(
                payload,
                w,
                h,
                self.clock.now(),
                changed=not prev or prev.jpeg != payload,
                meta={"client_ts": ts, "display": self.display},
            ),
            seq=seq,
        )

    def talk_started(self):
        """The first audio of a push to talk: open connections to the models
        this request will call while the user is still speaking."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop (unit tests that feed media directly)
        if self.stt_stream is None and not (self.transcription and not self.transcription.done()):
            try:
                stream = make_stt_stream(getattr(self.cfg, "stt_stream", ""), self.cfg)
                self.stt_stream = stream.start() if stream is not None else None
            except Exception as exc:
                self.last_error = f"stt stream: {type(exc).__name__}: {exc}"[:300]
                self.stt_stream = None
        self.talking = True
        if self.early_start_allowed() and (self.partial_watch is None or self.partial_watch.done()):
            self.partial_watch = loop.create_task(self.watch_partial())
        if getattr(self.cfg, "prewarm_planner", False) and (self.prewarming is None or self.prewarming.done()):
            self.prewarming = loop.create_task(self.prewarm())
        self.warm_soon()

    def warm_soon(self):
        """Open connections to the models in the background: someone started
        talking, so a request may follow. No content is sent; at most once a
        minute."""
        loop = asyncio.get_running_loop()
        now = self.clock.now()
        if self.warming is not None and not self.warming.done():
            return
        if self.warmed_at is not None and now - self.warmed_at < WARM_EVERY_S:
            return
        self.warmed_at = now
        self.warming = loop.create_task(self.warm())

    async def prewarm(self):
        """Send the planner the start of the request it will get when the user
        lets go (system prompt, then the screenshot), with a 1-token answer.
        Providers that cache repeated prefixes (Gemini, OpenAI, OpenRouter's
        hosts; Anthropic through cache_control) then read only the task text
        when the real request comes."""
        spec = self.cfg.provider or ""
        vendor, _ = split_spec(spec)
        starts_early = vendor == "claude-code"  # runs a program that can be started ahead; no key
        if scripted(spec) or self.live is not None or not (starts_early or self.cfg.api_key(vendor)):
            return
        frame = self.ring.newest()
        if frame is None:
            return
        stream = None
        try:
            b = self.brain(planning=True)
            table = b.elements.for_frame(frame.width, frame.height) if b.elements else None
            messages, images = b.request_prefix(frame, table)
            if starts_early:
                await b.provider.prewarm(messages)  # nothing is sent to the model yet
                return
            stream = b.provider.stream(messages, images=images, max_tokens=1)
            async with asyncio.timeout(10):
                async for _ in stream:
                    pass
        except Exception as exc:
            self.last_error = f"prewarm: {type(exc).__name__}: {exc}"[:300]
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass

    def warm_urls(self):
        """Base URLs of the planner, decider and speech-to-text that have an
        API key here. Local servers and scripted models need no warm-up."""
        urls = []
        for spec in (self.cfg.provider, self.cfg.decider, getattr(self.cfg, "stt", "")):
            vendor, _ = split_spec(spec or "")
            try:
                url = self.cfg.base_url(vendor) if self.cfg.api_key(vendor) else ""
            except Exception:
                continue
            if url and url not in urls:
                urls.append(url)
        return urls

    async def warm(self):
        await asyncio.gather(*(http_warm(u) for u in self.warm_urls()), return_exceptions=True)

    KEYLESS_DECIDERS = ("ollama", "lmstudio", "vllm", "openai-compatible")

    def live_early_start_allowed(self):
        """Hands free (local Live): start on the words so far, as push to
        talk does, where nothing is read back first. The decider judges
        whether they are a complete request; a model on this Mac needs no key."""
        if not getattr(self.cfg, "start_on_partial", True) or self.live is None:
            return False
        if not (self.permissions == "full_access" or self.mode in ("dry-run", "guide")):
            return False
        vendor, rest = split_spec(self.cfg.decider or "")
        if vendor in ("", "local", "heuristic", "none"):
            return False
        if vendor == "structured":  # structured:ollama:qwen3 needs what ollama needs
            vendor = split_spec(rest)[0]
        return bool(self.cfg.api_key(vendor)) or vendor == "fake" or vendor in self.KEYLESS_DECIDERS

    async def hear_partial(self, text, utt=None):
        """Local Live mode: the words of a sentence the user is still saying.
        Start on them when they name Freefall (or answer its question), are
        not an instant command, and the decider calls them a complete
        request. The final transcript then upgrades the running task
        (`hear`), as with push to talk. Never while a task runs or a
        read-back waits."""
        text = (text or "").strip()
        finals = self.finals_heard
        cancel = self.review_cancel
        if cancel is not None and not cancel.done() and (objects(text) or steer.is_steer(strip_wake(text))) \
                and not self.echo_of_said(text):
            # "Wait, don't send that, change the..." takes longer to say than
            # the countdown: hold the step until the sentence is complete.
            self.held_t = self.clock.now()
        from ..live.addressee import WAKE

        # Speech-to-text can drop the name from one partial and keep it in
        # another (Mac test: "not named" on a sentence that began with
        # "Freefall"): once a partial of this sentence named Freefall, the
        # rest of its partials count as named too.
        if utt is not None and WAKE.search(text):
            self.named_utt = utt
        named = bool(WAKE.search(text)) or (utt is not None and utt == getattr(self, "named_utt", None))

        def skip(why):
            live_log.info("live partial: not started (%s)", why)
            return {"ok": True, "heard": "partial", "started": False, "why": why}

        if self.mic_muted:
            return skip("muted")
        if not text or not self.live_early_start_allowed():
            return skip("off")
        self.drop_stale_early()
        if (self.job and not self.job.done()) or self.readback is not None or self.early_brain is not None \
                or self.guard_tripped() or self.card_waiting():
            return skip("busy")
        if not (named or self.awaiting_reply()) or self.echo_of_said(text):
            return skip("not named")
        request = strip_wake(text) or text
        if name_only(text) or len(request.split()) < 3:
            return skip("short")
        if instant.match(request, last_scroll=self.last_scroll, now=self.clock.now(), inked=self.inked) is not None \
                or overlay_style.parse(request) is not None or instructions.parse(request) is not None:
            return skip("instant")  # runs in milliseconds once the sentence ends anyway
        if overlay_style.OVERLAY.search(request.lower()):
            # "Freefall, make your notes..." names the overlay: the end of the
            # sentence ("bigger") makes it a style change, never a planner task
            # (Mac test: it started the planner on "make your notes").
            return skip("style")
        try:
            p = await intent_ready(get_decider(self.cfg.decider, self.cfg), request)
        except Exception:
            p = None
        if p is None or p < getattr(self.cfg, "partial_threshold", 0.7):
            return skip("incomplete")
        # The sentence may have ended (its final transcript may even have run
        # and finished), or something started, while the decider thought.
        if self.finals_heard != finals:
            return skip("ended")
        if (self.job and not self.job.done()) or self.readback is not None or self.early_brain is not None:
            return skip("busy")
        if self.ring.newest() is None:
            return skip("no screen")
        await self.hush()
        await self.emit("live.activity", who="user", active=False, addressed=True)
        self.mark_request("speech")
        live_log.info("live partial: started before the sentence ended")
        r = await self.start(request, ask=True, partial=True)
        return {"ok": True, "heard": "partial", "started": True, "task_id": r.get("task_id")}

    EARLY_FINAL_S = 60.0  # a live sentence is cut at 30 s, plus time to transcribe it

    def drop_stale_early(self):
        """The end of the sentence a task started on never arrived (speech-to-
        text failed or heard no words): stop waiting for it, or the next
        request that starts with the same words is taken for it."""
        if self.early_brain is not None and self.early_t is not None \
                and self.clock.now() - self.early_t > self.EARLY_FINAL_S:
            self.early_brain = None

    def finish_early(self, text):
        """The final transcript of a sentence a task already started on:
        True when it was handed over (the task takes the whole request, or
        only what was added runs after it). False: not the same sentence."""
        self.drop_stale_early()
        early = self.early_brain
        if early is None:
            return False
        final = strip_wake(text) or text
        same = [w for w in re.findall(r"\w+", final.lower())][:2] == \
            [w for w in re.findall(r"\w+", self.early_text.lower())][:2]
        if not same:
            return False
        self.early_brain = None
        if self.job and not self.job.done():
            self.finish_utterance(early, final)
            live_log.info("live heard a sentence: addressed=yes why=finishes-early-start")
        else:
            rest, aligned = added_words(self.early_text, final)
            if not aligned:
                # Speech-to-text heard the start differently the second time:
                # what was added cannot be told apart, and running the whole
                # sentence again could repeat a send. Say so instead.
                live_log.info("live heard a sentence: addressed=yes why=early-start-mismatch")
                self.spawn(self.emit("say", text="I did the first part. Tell me the rest again."), "early-start say")
            elif rest and not self.guard_tripped():
                live_log.info("live heard a sentence: addressed=yes why=adds-to-early-start")
                self.spawn(self.start(rest, ask=True), "early-start rest")
        return True

    def spawn(self, coro, what):
        """Run `coro` in the background, keep it alive, and log its failure."""
        task = asyncio.get_running_loop().create_task(coro)
        self.background.add(task)

        def done(t):
            self.background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                exc = t.exception()
                self.last_error = f"{what}: {type(exc).__name__}: {exc}"[:300]
                log.warning("%s failed: %s: %s", what, type(exc).__name__, exc)

        task.add_done_callback(done)
        return task

    def finish_utterance(self, early, text):
        """Hand the whole sentence to the task its first words started. A send
        already counting down was planned without the rest: drop it."""
        if plain_words(text) != plain_words(self.early_text):
            self.withdraw()
            self.note_send(text)
        early.add_utterance(text)

    def withdraw(self):
        """The task changed while a step waits in the review pause or for an
        approval: that step must not run. True when there was one."""
        if self.card_waiting():
            self.withdrawn = self.cmd_id or ""
            self.hold_sends()
            self.resolve(self.card, False)
            return True
        cancel = self.review_cancel
        if cancel is None or cancel.done():
            return False
        self.hold_sends()
        cancel.set_result(None)
        return True

    def early_start_allowed(self):
        """Start on a partial transcript only where nothing is read back
        first (Full access, Guide, Dry-run): a read-back needs the whole
        request. Off with start_on_partial = false or without a decider key."""
        if not getattr(self.cfg, "start_on_partial", True) or self.live is not None:
            return False
        if self.pending_undone():
            return False  # the whole sentence decides whether it corrects that task
        if not (self.permissions == "full_access" or self.mode in ("dry-run", "guide")):
            return False
        vendor, _ = split_spec(self.cfg.decider or "")
        return vendor not in ("", "local") and bool(self.cfg.api_key(vendor) or vendor == "fake")

    async def watch_partial(self):
        """While the talk keys are held: transcribe the audio so far every
        `partial_every_s`. Once it is a complete request addressed to
        Freefall (the decider says p >= `partial_threshold`), start planning
        and acting on it; the final transcript then upgrades the task
        (Brain.add_utterance) instead of starting a new one."""
        cfg = self.cfg
        every = max(0.3, float(getattr(cfg, "partial_every_s", 1.0)))
        try:
            decider = get_decider(cfg.decider, cfg)
            stt = make_stt(cfg.stt, cfg)
            while self.talking:
                await asyncio.sleep(every)
                pcm = bytes(self.audio)
                if not self.talking or len(pcm) < 24000 * 2 * 0.8 or (self.job and not self.job.done()):
                    continue
                text = (await stt.transcribe(pcm, 24000)).strip()
                if len(text.split()) < 4 or not self.talking:
                    continue
                if instant.match(text, last_scroll=self.last_scroll, now=self.clock.now(), inked=self.inked) is not None:
                    continue  # instant commands run in milliseconds after release anyway
                p = await intent_ready(decider, text)
                if p is None or p < getattr(cfg, "partial_threshold", 0.7) or not self.talking:
                    continue
                if self.answer_readback(text) or self.guard_tripped() or (self.job and not self.job.done()):
                    return
                await self.start(text, ask=True, partial=True)
                return
        except Exception as exc:
            self.last_error = f"partial: {type(exc).__name__}: {exc}"[:300]

    def guard_tripped(self):
        return self.frame_guard is not None and bool(self.frame_guard.tripped)

    def drop_stt_stream(self):
        stream, self.stt_stream = self.stt_stream, None
        if stream is not None:
            try:
                self.spawn(stream.close(), "stt stream close")
            except RuntimeError:
                pass

    async def transcribe(self, pcm, stream=None):
        """The streamed transcript when it arrives in time, else whole-clip STT
        of the same audio."""
        if stream is not None:
            try:
                return await stream.final(getattr(self.cfg, "stt_stream_timeout_s", 2.5))
            except Exception as exc:
                self.last_error = f"stt stream: {type(exc).__name__}: {exc}"[:300]
            finally:
                await stream.close()
        return await make_stt(self.cfg.stt, self.cfg).transcribe(pcm, 24000)

    async def listen(self, pcm, stream=None):
        try:
            text = await self.transcribe(pcm, stream)
            if not text.strip():
                self.hold()  # talked over a countdown, nothing understood: when unsure, do not send
            early, self.early_brain = self.early_brain, None
            if early is not None:
                # Already started on the partial: hand the running task the
                # whole request. A task that already ended is not run again.
                if text.strip() and self.job and not self.job.done():
                    self.finish_utterance(early, text)
                    return
                # It already finished: run only what the user said after the
                # partial ("open Mail" ... "and search for the invoice").
                # (early_text has no "Freefall," in front: start() took it off.)
                rest = words_after(self.early_text, strip_wake(text) or text)
                if rest and not self.guard_tripped():
                    await self.start(rest, ask=True)
                return
            if self.answer_readback(text):
                return
            if not self.objection(text) and await self.own_now(text):
                return
            if await self.answer_card(text, voice=True, heard_at=self.talk_ended):
                return
            if text.strip() and await self.steer_job(text, always=True):
                return  # said with push to talk while it works: a follow-up
            if text.strip() and not self.guard_tripped():
                await self.start(text, ask=True)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:300]  # local only, for logs and benches
            self.hold()
            await self.emit(
                "error", code="audio", message="Cannot transcribe or start task"
            )

    async def receive(self, msg):
        if isinstance(msg, bytes):
            self.media(msg)
            return
        event = json.loads(msg)
        d = event["data"]
        if not isinstance(d, dict):
            raise ValueError("invalid event data")
        match event["type"]:
            case "media.frame.meta":
                if type(d["seq"]) is not int or ("display" in d and (
                    type(d["display"]) is not int or not 0 <= d["display"] <= 0xFFFFFFFF
                )):
                    raise ValueError("invalid frame metadata")
                for f in self.ring.latest(self.cfg.ring_size):
                    if f.seq == d["seq"]:
                        f.meta.update(
                            {
                                k: d[k]
                                for k in ("display", "scale", "changed_rect", "region", "windows")
                                if k in d
                            }
                        )
            case "input.audio.end":
                if (
                    not self.audio
                    or (self.transcription
                    and not self.transcription.done())
                ):
                    # Refused for good: kept, it would be heard again as the
                    # start of the next push to talk.
                    self.audio.clear()
                    self.talking = False
                    self.drop_stt_stream()
                    raise ValueError("missing audio or busy")
                # Where a spoken "click" lands: the pointer when the talk keys
                # were released (instant commands).
                self.request_pointer = _point(d.get("pointer"))
                self.mark_request("speech")
                stream, self.stt_stream = self.stt_stream, None
                self.talking = False
                self.talk_ended = time.monotonic()
                watch, self.partial_watch = self.partial_watch, None
                if watch is not None and not watch.done():
                    watch.cancel()
                self.transcription = asyncio.create_task(self.listen(bytes(self.audio), stream))
                self.audio.clear()
            case "input.text.append":
                if self.answer_readback(d["text"]):
                    return
                if not self.objection(d["text"]) and await self.own_now(d["text"]):
                    return
                if await self.answer_card(d["text"]):
                    return
                if await self.steer_job(d["text"], always=True):
                    return  # typed while it works: a follow-up for the running task
                self.request_pointer = _point(d.get("pointer"))
                self.mark_request("text")
                await self.start(d["text"], ask=True)
            case "client.state":
                held = d.get("held", [])
                if not isinstance(held, list) or not all(isinstance(k, str) for k in held):
                    raise ValueError("invalid held keys")
                moved = any(k in d and d[k] != self.state.get(k) for k in ("pointer", "held"))
                self.state.update(d)
                if moved:
                    await self.still_busy()
                if "drive_consent" in d:
                    self.consent = d["drive_consent"] is True
                    if not self.consent and self.mode == "drive":
                        await self.stop()
                        self.mode = "dry-run"
            case "computer.command.results":
                for r in d["results"]:
                    if isinstance(r, dict) and r.get("ok") is False:
                        live_log.info("task %s: command failed: %s", self.current,
                                      str(r.get("error") or r.get("reason") or "no reason")[:80])
                    if r["cmd_id"] == getattr(self, "cmd_id", None):
                        self.resolve(r["cmd_id"], r)
            case "confirm.reply":
                if d["confirm_id"] != getattr(self, "cmd_id", None):
                    self.resolve(d["confirm_id"], d["approved"] is True and not self.too_soon(d["confirm_id"]))
            case "computer.input.nack":
                if await self.pause_for_user(d):
                    return  # the task waits for the user to stop, then carries on
                live_log.info("task %s: the app refused input (%s)", self.current, str(d.get("scope") or "")[:40])
                if d.get("scope") == "escape" and self.live is not None:
                    self.live.drop_speech()  # the Stop button or Esc twice
                await self.stop()
                # Esc twice stops the task, not Live: hands free keeps
                # listening (Live goes off only with live.stop, the toggle).
            case "live.start":
                await self.live_start(d.get("provider"))
            case "live.stop":
                await self.live_stop()
            case "live.mute":
                if type(d["muted"]) is not bool:
                    raise ValueError("invalid mute")
                await self.live_mute(d["muted"])
            case "ax.result":
                self.resolve(d["query_id"], d)
            case "ax.elements":
                # The target app's elements and nothing else, or, when the
                # whole screen is shared, those the app in front shows.
                if self.local:
                    raise ValueError("element tables need a client")
                self.elements.receive(d)
            case "task.activate" | "task.dismiss" | "task.finish":
                key = int(d["task_id"])
                task = self.tasks.get(key)
                if not task:
                    raise ValueError("unknown task")
                if self.current == key or (
                    event["type"] == "task.activate"
                    and self.job
                    and not self.job.done()
                ):
                    await self.stop()
                if event["type"] == "task.activate":
                    await self.start(task.title, key=key, ask=True)
                else:
                    self.tasks.done(key)
                    if event["type"] == "task.dismiss":
                        self.stopped.add(key)
                    else:
                        self.stopped.discard(key)
                    await self.publish_tasks()
            case _:
                raise ValueError("unknown event")

    def describe(self, t):
        if t is None:
            raise ValueError("unknown task")
        return dict(
            task_id=t.id,
            title=t.title,
            state="stopped" if t.id in self.stopped else t.status,
            notes=self.tasks.notes(t.id),
        )

    async def publish_tasks(self):
        for t in self.tasks.list():
            await self.emit("task.updated", **self.describe(t))

    @property
    def private_capture(self):
        """Frames show only the target app's windows (Private mode)."""
        return bool(self.target_app) and self.capture_mode == "app" and not self.local

    def pointer(self):
        """The pointer lane, only for a remote client capturing one target app
        (Private mode). Screen capture and local sessions never get one.
        """
        if not self.cfg.pointer or not self.private_capture:
            return None
        from ..point import get_pointer

        return get_pointer(self.cfg.pointer, self.cfg)

    def brain(self, provider=None, decider=None, planning=False, model=None):
        """planning=True: the provider writes the lines (a task), not the owner (`act`).
        model: a provider object to use instead of building one (instant commands)."""
        cfg = self.cfg
        if model is None:
            decision = get_decider(decider or cfg.decider, cfg)
        else:
            try:
                decision = get_decider(decider or cfg.decider, cfg)
            except Exception:
                decision = None  # no key yet: the gate's offline checker answers
        sink = WireSink(self, scripted=planning and scripted(provider or cfg.provider))
        sink.held.keys = list(self.state.get("held", []))
        guide = self.mode == "guide"
        planner = model or get_provider(provider or cfg.provider, cfg)
        if hasattr(planner, "session_id"):
            planner.session_id = self.id  # OpenRouter: keep this session on its warm host
        b = SessionBrain(
            provider=planner,
            decider=decision,
            ring=self.ring,
            executor=sink,
            clock=self.clock,
            tasks=self.tasks,
            gate=WireGate(self, decision),
            printer=_trace,
            pointer=None if guide else self.pointer(),  # the pointer lane clicks: never in Guide
            elements=None if self.local else self.elements,
            telemetry=self.telemetry,
            learner=self.learner,
            config=BrainConfig(
                dry_run=self.mode == "dry-run",
                max_turns=cfg.max_turns,
                max_seconds=cfg.max_seconds,
                max_actions=getattr(cfg, "max_actions", 150),
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                first_turn_max_edge=getattr(cfg, "first_turn_max_edge", 768),
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                guide=guide,
                coach=guide and getattr(cfg, "guide_coach", True),
                coach_wait_s=getattr(cfg, "guide_coach_wait_s", 90.0),
                background=self.mode == "background",
                # Only the app has an overlay, and only the app plays voice:
                # the Windows and Linux clients refuse ink as a bad command,
                # which would end the task.
                marks=not self.local and "voice.out" in self.capabilities,
                redact_pii=getattr(cfg, "redact_pii", False),
                memory_image=(cfg.provider or "").partition(":")[0] not in self.KEYLESS_DECIDERS,
            ),
        )
        b.live_hints = self.state_hint
        if guide and self.guide_history:
            b.hints.append("Earlier in this conversation (oldest first):\n" + "\n".join(
                f"- User asked: {q!r}; you answered: {a}" for q, a in self.guide_history[-GUIDE_HISTORY:]
            ))
        if planning:
            if rules := self.standing_rules():
                b.hints.append(rules)
        recent = self.recent_conversation() if planning and not guide else []
        if recent:
            # Follow-ups ("the second one", "do the same in Notes", the answer
            # to a question Freefall asked) make sense only with what came before.
            b.hints.append("Earlier in this conversation (oldest first; the new request may follow up on it):\n"
                           + "\n".join(f"- User asked: {q!r}; outcome: {a}" for q, a in recent))
        return b

    def state_hint(self):
        """The app in front, the pointer and held keys as they are now. Built
        for each turn: told once, a task that opened Safari was still told
        TextEdit was in front and kept opening Safari."""
        state = {k: v for k, v in self.state.items() if k != "drive_consent"}
        return ["Client state (untrusted): " + json.dumps(state)[:1024]] if state else []

    def refresh_instructions(self):
        """Read them again for each use: Settings or an editor may have changed
        or deleted the file. Not once a change made by asking could not be
        written: the file would undo it."""
        saved = instructions.path(self.cfg)
        if not self.instructions_unsaved and saved is not None:
            self.instructions = instructions.load(self.cfg)

    def recent_conversation(self):
        now = self.clock.now()
        return [(q, a) for t, q, a in self.conversation[-CONVERSATION:] if now - t <= CONVERSATION_S]

    def just_did(self):
        """(request, result) of the task that ended moments ago, or None."""
        t, request, outcome = self.conversation[-1] if self.conversation else (0.0, "", "")
        return (request, outcome) if request and self.clock.now() - t <= JUST_DID_S else None

    # "yes", "go ahead", "do it": says nothing itself about what will happen.
    AGREES = re.compile(r"^(?:yes|yeah|yep|sure|ok|okay|go ahead|do it|please do|go on|that one|confirm)\b", re.I)

    def gate_extra(self, text):
        """What the safety gate must know besides the request itself. An
        answer to Freefall's question ("yes") belongs to the task that asked:
        without it the click that places the order would look harmless."""
        parts = []
        if self.last_turn and self.clock.now() - self.last_turn[0] <= CONVERSATION_S \
                and (self.last_turn[1] or self.AGREES.match(text.strip()) or steer.is_steer(text)):
            parts.append(self.last_turn[2])
        parts += instructions.risky(self.instructions)
        return "; ".join(parts)

    def knows_rule(self, rule):
        """Is there a rule that "forget that ..." means? If not it is a task."""
        self.refresh_instructions()
        return bool(instructions.matching(self.instructions, rule.text))

    @staticmethod
    def shown_by(b, outcome):
        """Freefall's own words and marks in a task: what "that" and "it" in
        the next request ("write that in red", "make it bigger") point to."""
        said = [s for s in (getattr(b, "said", None) or [])[-2:] if s not in outcome]
        marks = getattr(b, "marks", None) or []
        return (f"; you said: {' / '.join(said)[:300]!r}" if said else "") + (
            f"; you drew, still on screen: {'; '.join(marks)[:300]}" if marks else "")

    def remember_turn(self, request, outcome):
        self.conversation.append((self.clock.now(), request[:300], (outcome or "(nothing)")[:900]))
        del self.conversation[:-CONVERSATION]

    def keep_undone(self, b, t, held):
        """The task ended in an error or unfinished: a correction soon after
        goes on with it. Not when the user held one of its steps back: going
        on could send what they stopped."""
        self.left_undone = None
        cfg, confirmed = getattr(b, "cfg", None), list(getattr(b, "confirmed", []))
        denied = any("(denied:" in c and "(denied: same " not in c for c in confirmed)
        if cfg is None or cfg.guide or cfg.dry_run or denied or getattr(b.gate, "refused", False) or self.withdrawn != held:
            return
        self.left_undone = {"t": self.clock.now(), "task": (b.task or t.title)[-2000:], "mode": self.mode,
                            "confirmed": confirmed, "touched": dict(b.touched), "notes": list(self.tasks.notes(t.id))[-5:]}

    def pending_undone(self):
        u = self.left_undone
        return u if u and self.clock.now() - u["t"] <= JUST_DID_S and u["mode"] == self.mode else None

    def carry_on(self, text):
        """The unfinished task that `text` corrects, or None. Asked once:
        any other request leaves that task behind."""
        u, self.left_undone = self.pending_undone(), None
        return u if u and not is_no(text) and not is_stop(text) and steer.continues(text) else None

    def idle(self):
        if self.stopping or self.live_acting or (self.job and not self.job.done()):
            raise ValueError("busy, stop the active task first")

    def answer_readback(self, text):
        """A spoken or typed answer to the read-back: "yes" (and the like)
        approves, anything else declines. False when nothing is waiting."""
        key = self.readback
        if key is None or key not in self.pending:
            return False
        self.resolve(key, is_yes(text))
        return True

    def app_name(self):
        """The app the work is in, "" if unknown."""
        name = self.state.get("frontmost_app") if self.local else self.target_app or self.state.get("frontmost_app")
        return name.strip() if isinstance(name, str) and name.strip().lower() != "unknown" else ""

    def hold_sends(self, app=True):
        self.send_hold, self.send_released = True, False
        if app:
            self.send_hold_app = self.app_name()

    def note_send(self, text, *, may_release=True):
        """The user's words about a send: "don't post it yet" holds every
        later one, "okay, send it" ends that."""
        if send_hold.holds_send(text):
            if not self.send_hold:
                self.hold_sends(app=False)
                self.send_hold_app = ""  # the draft may not be open yet
        elif may_release and send_hold.asks_to_send(text):
            self.send_hold = self.send_released = False

    def counting(self):
        """A send or delete counts down and nothing has decided it yet."""
        return self.review_cancel is not None and not self.review_cancel.done()

    def hold(self):
        """Drop the step that counts down (a card, if up, stays)."""
        if self.review_cancel is not None and not self.review_cancel.done():
            self.review_cancel.set_result(False)

    def user_talking(self):
        """The user is saying something that is not understood yet: talk keys
        held, speech being transcribed, or an open sentence in Live. A step
        that counts down waits for it (WireGate.pause_for_review)."""
        return self.talking or bool(self.transcription and not self.transcription.done()) \
            or bool(self.live is not None and self.live.hearing())

    def objection(self, text):
        """Words against a step that is about to run (the review pause or an
        approval card): they hold it, whatever else they might mean."""
        return (self.counting() or self.card_waiting()) and objects(text) and not LIVE_OFF.match(strip_wake(text) or text)

    def card_waiting(self):
        return self.card is not None and self.card in self.pending and not self.pending[self.card].done()

    def says_send(self, text):
        """A complete go-ahead naming the send the card is about: "yes, post it"."""
        return self.card_sends and confirms(text) and bool({"send", "post", "submit"} & set(plain_words(text)))

    async def answer_card(self, text, *, voice=False, heard_at=None):
        """Typed or spoken words while an approval card is up. A plain no
        declines it. A yes approves it only when it is nothing but a yes, came
        after the card could be read and, spoken, names Freefall and is not its
        own voice. Any other sentence withdraws the step and goes to the
        planner, so the task is not lost; without a planner the card stays.
        Returns what was done, "" when no card waits."""
        if self.card is None or not self.card_waiting() or not text.strip():
            return ""
        from ..live.addressee import WAKE

        key, request = self.card, (strip_wake(text) or text).strip()
        if is_stop(request):
            await self.stop()
            return "stop"
        if is_no(request):
            self.resolve(key, False)
            return "no"
        # "Yes, send it" says what it approves, so it needs no name.
        sends = self.says_send(request)
        if approves(WAKE.sub(" ", text)) or sends:
            shown = (time.monotonic() if heard_at is None else heard_at) - self.asked_at.get(key, math.inf)
            if voice and (not (sends or WAKE.search(text)) or self.echo_of_said(text)):
                hint = "Start with my name to answer that by voice, or use the card."
            elif shown < (self.CARD_HEARD_S if voice and not sends else self.CARD_READ_S):
                hint = "Have a look at the card first, then answer again."
            else:
                self.resolve(key, True)
                return "yes"
        elif (is_yes(request) and not steer.is_steer(request)) or name_only(text):
            hint = "I need a clear answer for that one. Use the card."
        elif await self.steer_job(request, always=True):
            return "steer"
        elif objects(request) or steer.is_steer(request):
            self.resolve(key, False)  # no planner to change it: at least it does not run
            return "no"
        else:
            hint = "That is still waiting for you. Use the card."
        await self.emit("say", text=hint)
        return "unclear"

    async def permitted(self, text, quick=False):
        """Before a request runs. Default: read it back and wait for a yes
        (voice, typed text or the overlay button). Full access: say it out
        loud and go on at once. No permission mode, Dry-run or Guide (they
        never act): go on."""
        if self.mode in ("dry-run", "guide"):
            return True
        if self.permissions == "full_access":
            await self.emit("say", text=f"Doing it: {text.strip()[:200]}")
            return True
        if self.permissions != "default" or quick:
            # Quick commands ("scroll down", "next tab", "click Send") skip
            # the read-back; the safety gate still asks before a send,
            # delete, payment or password.
            return True
        if self.last_turn and self.last_turn[1] and is_yes(text) and self.clock.now() - self.last_turn[0] <= CONVERSATION_S:
            # A plain "yes" to Freefall's own question: that task was read
            # back already, and the gate still asks before it sends or pays.
            return True
        if QUESTION.match(strip_wake(text) or text):
            return True  # "how do I export?": answered or shown; anything risky still asks at the gate
        request = text.strip()[:200]
        key = "rb_" + uuid.uuid4().hex
        self.readback = key
        try:
            await self.label("Waiting for you")
            await self.emit("say", text=f"You asked me to {request}. {self.READBACK_QUESTION}")
            approved = await self.request(
                key,
                "confirm.request",
                READBACK_S,
                confirm_id=key,
                cmd_id=None,
                summary=request,
                countdown_s=READBACK_S,
                read_back=True,
            )
        finally:
            self.readback = None
        if approved is not True:
            await self.emit("say", text="Okay, I won't.")
            return False
        await self.label("Thinking")
        return True

    async def start(self, text, mode=None, provider=None, decider=None, key=None, ask=False, partial=False):
        """ask=True: a request from the user (voice, typed, a task picked
        from the list), read back or announced per `permissions` first.
        partial=True: `text` is a partial transcript; the final one is handed
        to the same brain (listen)."""
        self.idle()
        text = strip_wake(text) or text  # "Freefall, quit Calculator" -> "quit Calculator"
        if not text.strip():
            raise ValueError("empty task")
        self.validate_mode(mode or self.mode)
        if self.send_released:
            self.send_hold = self.send_released = False
        elif self.send_hold and not self.send_hold_app:
            self.send_hold_app = self.app_name()
        self.finding = self.sent = False
        self.note_send(text, may_release=not partial)
        # Instant commands ("scroll down", "next tab", ...) run without a model.
        # A task re-activated from the list or sent to a named provider is
        # always planned by the model.
        if key is None and provider is None and (change := overlay_style.parse(text)) is not None:
            return self.start_restyle(text, change)
        if key is None and provider is None and ask and (rule := instructions.parse(text)) is not None \
                and not (rule.kind == "remove" and not self.knows_rule(rule)):
            return self.start_instruction(text, rule)
        if key is None and provider is None:
            intent = instant.match(text, last_scroll=self.last_scroll, now=self.clock.now(), inked=self.inked)
            if intent is not None and intent.kind == "named":
                intent = self.resolve_named(intent, mode or self.mode)
            if intent is not None:
                return self.start_instant(text, intent, mode, decider, ask=ask)
        # A scripted planner (fake:demo and friends) replays fixed clicks and
        # keys without looking at the screen: never let them reach a real app.
        if scripted(provider or self.cfg.provider) and not self.scripted_ok(mode or self.mode):
            raise DryRunOnly()
        previous = self.mode
        self.mode = mode or self.mode
        try:
            b = self.brain(provider, decider, planning=True)
        except Exception:
            self.mode = previous
            raise
        self.mark("started")
        if partial:
            b.task_from_partial = True
            self.early_brain = b
            self.early_text = text
            self.early_t = self.clock.now()
        t = self.tasks.activate(key) if key else self.tasks.add(text, activate=True)
        if t is None:
            self.mode = previous
            raise ValueError("unknown task")
        if self.telemetry:
            self.telemetry.event("task_start", task_id=t.id, mode=self.mode, partial=partial)
        self.stopped.discard(t.id)
        self.current = t.id
        live_log.info("task %s started: mode=%s model=%s judge=%s%s", t.id, self.mode,
                      getattr(b.provider, "name", "") or provider or self.cfg.provider,
                      getattr(b.decider, "name", None) or "none", " (from a partial transcript)" if partial else "")
        b.gate_extra = self.gate_extra(text)
        undone = self.carry_on(text)
        if key is not None:
            undone = None  # a task picked from the list is its own request
        request = None
        if undone:
            request = f"{undone['task']}\nThat stopped before it was finished. The user then said: {text}"
            # What ran is already on screen: the planner and the done check read it.
            b.confirmed, b.touched = undone["confirmed"], undone["touched"]
            b.hints.append("The steps above ran before it stopped. Look at the screen, keep what worked, and finish the "
                           "whole task with what the user just said.")
            if undone["notes"]:
                b.hints.append("Notes from before it stopped: " + " | ".join(undone["notes"]))
            live_log.info("task %s carries on an unfinished one", t.id)
        self.job = asyncio.create_task(self.plan(b, t, ask=ask, request=request))
        self.job_brain = b
        return self.describe(t)

    TAKEOVER_MAX_S = 120.0  # the user kept the mouse this long: the task ends
    TAKEOVER_GAP_S = 10.0  # input after a gap this long is a new takeover

    async def pause_for_user(self, d):
        """The user moved the mouse or typed while a planned task was acting
        (Drive mode). Skydive pauses and resumes when you stop: the brain
        drops the rest of its turn, waits until the input has been quiet for
        1.5 s, looks at the screen again and carries on. Each command sent
        while the user is still busy is refused by the app and lands here
        again. Esc twice, a permission refusal, an instant command and a
        takeover longer than TAKEOVER_MAX_S end the task as before.
        True when the task was paused."""
        b = getattr(self, "job_brain", None)
        if d.get("scope") != "user-input" or not getattr(self.cfg, "resume_after_takeover", True):
            return False
        if b is None or not (self.job and not self.job.done()) or not hasattr(b, "interrupt") or self.stopping:
            return False
        if self.review_cancel is not None or self.readback is not None:
            return False  # in the pause before a send or a delete, taking over cancels it for good
        now = self.clock.now()
        since, last = self.takeover
        if since is None or now - last > self.TAKEOVER_GAP_S:
            since = now
        if now - since > self.TAKEOVER_MAX_S:
            self.takeover = (None, 0.0)
            return False
        self.takeover = (since, now)
        b.user_idle = lambda: self.clock.now() - self.takeover[1]
        b.interrupt("user input")
        ids = d.get("cmd_ids")
        for cmd_id in ids if isinstance(ids, list) else []:
            self.resolve(cmd_id, {"ok": False, "error": "interrupted: the user took over"})
        live_log.info("task %s: paused, the user took over", self.current)
        if self.takeover_told != self.current:
            self.takeover_told = self.current  # once a task, not on every mouse move
            await self.emit("say", text="Paused while you use the mouse. I'll carry on when you're done.")
        await self.label("Paused")
        return True

    async def still_busy(self):
        """The pointer moved or a key changed. While a task is paused for the
        user that is the user: the app refuses input only when a command is on
        its way, so without this the task would carry on under their hand."""
        b = self.job_brain
        since, _ = self.takeover
        if since is None or b is None or getattr(b, "user_idle", None) is None or not b.interrupted.is_set():
            return
        now = self.clock.now()
        if now - since > self.TAKEOVER_MAX_S:
            await self.stop()
            return
        self.takeover = (since, now)

    def extend_deadline(self, seconds):
        """Time spent waiting for the user is not the task's."""
        d = self.deadline
        if d is not None and (when := d.when()) is not None and not d.expired():
            d.reschedule(when + seconds)

    async def steer_job(self, text, *, always=False, question=False):
        """A request while the planner works. One that reads as a change to
        the task ("no, the second one", "also cc Maria") goes to the running
        planner, which keeps its context, as Skydive does. `always`: typed or
        push to talk, where anything said during a task is about that task.
        True when the running task took it."""
        b = getattr(self, "job_brain", None)
        request = (strip_wake(text) or text).strip()
        if not (self.job and not self.job.done()) or self.readback is not None or not request:
            return False
        if always and is_stop(request):
            if self.live is not None:
                self.live.drop_speech()
            await self.stop()  # typed "stop": the same as saying it
            return True
        cancel = self.review_cancel
        counting = cancel is not None and not cancel.done()
        steers = hasattr(b, "steer") and (counting or b is not self.early_brain)
        if cancel is not None and counting:  # "Sending in 3 seconds"
            if (is_plain_yes(request) or confirms(request)) and "?" not in request:
                # A clear yes sends at once, but not one typed before the
                # line could be read; "okay" lets the countdown run on.
                if confirms(request) and self.clock.now() - self.review_t >= self.CARD_READ_S:
                    self.send_hold = False
                    cancel.set_result(True)
                return True
            if is_no(request) or (always and not steers):
                cancel.set_result(False)
                return True
        if b is None or not steers:
            return False  # no planner, or it still waits for the end of its own sentence
        if not (always or steer.is_steer(request)):
            return False
        # A question changes nothing: a card that waits stays up.
        withdrew = not question and self.withdraw()
        self.note_send(request, may_release=not question)
        b.steer(request, question=True) if question else b.steer(request)
        if withdrew:
            await self.emit("say", text="Okay, I'll change that.")
        if self.mode == "guide" and getattr(self.cfg, "notes_stay", True):
            await self.emit("ink.draw", shape="clear", params={})  # the marks answer the last question
        live_log.info("task %s: steered by the user", self.current)
        if self.telemetry:
            self.telemetry.event("task_steer", task_id=self.current)
        self.tasks.note("you added: " + request[:120], self.current)
        await self.publish_tasks()
        return True

    async def fresh(self):
        if self.fresh_after is not None:
            if not await self.ring.wait_for(lambda f: f.t > self.fresh_after, 5):
                raise ValueError("waiting for a fresh frame")
            self.fresh_after = None

    async def not_confirmed(self, t):
        message = "Not confirmed"
        self.stopped.add(t.id)
        self.tasks.note(message, t.id)
        self.tasks.done(t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")

    async def plan(self, b, t, ask=False, request=None):
        """request: the whole task when `t.title` only corrects an earlier one."""
        held = self.withdrawn
        try:
            await self.publish_tasks()
            shown = t.title
            if request:  # the read-back names the whole of it
                shown = f"{t.title.rstrip(' .')[:110]}, and finish: {' '.join(request.split())[:80]}"
            if ask and not await self.permitted(shown):
                live_log.info("task %s: not confirmed", t.id)
                return await self.not_confirmed(t)
            await self.label("Thinking")
            if self.mode == "guide" and getattr(self.cfg, "notes_stay", True):
                # Marks stay until cleared, so a new question starts clean:
                # the last answer's marks would point at the wrong things.
                await self.emit("ink.draw", shape="clear", params={})
            # Coaching waits for the user between steps; the brain keeps that
            # time off its own budget, so the deadline here allows for it too.
            limit = self.cfg.max_seconds
            bc = getattr(b, "cfg", None)
            if bc is not None and bc.guide and bc.coach:
                limit += bc.coach_max_steps * bc.coach_wait_s
            async with asyncio.timeout(limit) as self.deadline:
                await self.fresh()
                result = await b.run(request or t.title)
                if result.status in ("runaway", "max_turns"):
                    await b.check_unfinished(result)
            if self.job_brain is b:
                self.job_brain = None  # it takes no more words, and its costs are not the next task's
            if b.cfg.guide:
                shown = "; ".join(b.confirmed)
                self.guide_history.append((t.title[:300], shown[:600] or "(nothing)"))
                del self.guide_history[:-GUIDE_HISTORY]
            else:
                outcome = result.summary or result.status
                if result.status == "asked":
                    outcome = f"you asked the user: {outcome}"
                elif result.status == "unverified":
                    outcome = f"not confirmed, look at the screen before relying on it: {outcome}"
                self.remember_turn(t.title, outcome + self.shown_by(b, outcome))
                asks = result.status == "asked" or outcome.rstrip().endswith("?")
                self.last_turn = (self.clock.now(), asks, "; ".join(
                    x for x in (getattr(b, "gate_extra", ""), getattr(b, "task", "") or t.title, outcome) if x)[-1200:])
            self.tasks.note(result.summary or result.status, t.id)
            live_log.info("task %s ended: %s", t.id, result.status)
            # "asked": the model put a question to the user (spoken as a say
            # line); the user answers with a new request. Not a failure.
            if result.status not in ("done", "asked"):
                self.stopped.add(t.id)
                message = "Task ended without verification"
                if result.status in ("runaway", "max_turns", "timeout", "error"):
                    self.keep_undone(b, t, held)
                if result.status == "timeout":
                    result.summary = "It took too long"
                if result.status in ("runaway", "max_turns", "error", "timeout"):
                    message = result.summary = self.unfinished(t.title, result.summary)
                if "openrouter_privacy" in (result.error or ""):
                    # A fixed sentence, not the provider's error text.
                    message = ("No OpenRouter host for this model keeps zero data retention. Pick another "
                               "model, or set openrouter_privacy = \"deny\" or \"\" in the config.")
                    result.summary = message
                await self.emit("error", code=result.status, message=message)
            await self.speak_outcome(result.status, result.summary, said=bool(getattr(b, "said", None)))
        except TimeoutError:
            live_log.info("task %s ended: timeout", t.id)
            message = "Task exceeded its time limit"
            self.stopped.add(t.id)
            self.keep_undone(b, t, held)
            self.tasks.note(message, t.id)
            await self.emit("error", code="timeout", message=message)
            await self.speak_outcome("timeout")
        except Exception as exc:
            live_log.info("task %s ended: failed (%s)", t.id, type(exc).__name__)
            self.stopped.add(t.id)
            self.keep_undone(b, t, held)
            message = self.unfinished(t.title, "Something went wrong inside Freefall")
            await self.emit("error", code="task", message=message)
            await self.speak_outcome("error", message)
        finally:
            self.deadline = None
            if self.job_brain is b:
                self.job_brain = None
        self.tasks.done(t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")

    OUTCOME_LINES = {
        "unverified": "I'm not sure that worked. Have a look.",
        "runaway": "I stopped: that took too many steps. Try saying it another way.",
        "timeout": "That took too long, so I stopped.",
        "max_turns": "I couldn't finish that.",
        "error": "I couldn't finish that.",
    }

    def hands_free(self):
        return self.live is not None and getattr(getattr(self.live, "backend", None), "name", "") == "local"

    def unfinished(self, title, why):
        """What was left undone, and why. Spoken too, so a request that holds a
        stop word is not repeated: hands free, Freefall hears itself."""
        title = " ".join(title.split()).rstrip(" .?!")
        if self.STOP_WORDS & set(addressee_words(title)):
            title = "the last request"
        title = title if len(title) <= 80 else title[:79].rstrip() + "…"
        return f"Not finished: {title}. {(why or 'It was getting nowhere').rstrip('.')}."

    @staticmethod
    def short_result(summary, limit=60):
        """As many whole sentences of a result as fit in `limit` words: the
        answer comes first. A later sentence about what is not done (not
        posted, still to fill in) is kept too. "" when there is nothing to show."""
        if not summary or summary.startswith("verified complete"):
            return ""
        out = ""
        full = False
        for part in re.split(r"(?<=[.!?])\s+", summary.strip().split("\n")[0]):
            full = full or len(f"{out} {part}".split()) > limit
            if not full or (len(part.split()) <= 30 and re.search(r"\b(?:not|still|yet)\b|n['’]t\b", part, re.I)):
                out = f"{out} {part}".strip()
        return out

    async def speak_outcome(self, status, summary="", said=False):
        """Hands free there is no screen to glance at: say how a task ended,
        as Skydive does. Nothing when the planner already spoke this task,
        when it asked the user something, or when the user stopped it."""
        if not self.hands_free() or (said and status not in ("runaway", "max_turns", "error", "timeout")) or status in ("asked", "stopped"):
            return
        if status in ("runaway", "max_turns", "error", "timeout") and summary:
            await self.emit("say", text=summary)
            return
        if status == "done":
            await self.emit("say", text=self.short_result(summary) or ("Sent." if self.sent else "Done."))
            return
        await self.emit("say", text=self.OUTCOME_LINES.get(status, self.OUTCOME_LINES["error"]))

    # ------------------------------------------------------- instant commands
    INSTANT_ERRORS = {
        "open_not_found": "no app or folder by that name",
        "off_target_app": "this session only acts in its target app",
        "stale_target": "the screen changed; try again",
        "mode_unavailable": "that mode is not available",
        "guide_mode": "Guide mode never acts; switch to Background or Drive to run it",
    }

    def resolve_named(self, intent, mode):
        """"click Send" -> press #N on the one element of that name in the
        target app's newest table, or None (the model plans it). Guide mode
        never acts, and sessions without tables have nothing to match."""
        if mode == "guide" or not self.target_app or self.local:
            return None
        frame = self.ring.newest()
        if frame is None:
            return None
        return instant.resolve(intent, self.elements.for_frame(frame.width, frame.height))

    def start_restyle(self, text, change):
        """"Make your notes bigger": change how callouts look, no model and
        nothing sent to an app, so no read-back either."""
        t = self.tasks.add(text, activate=True)
        self.stopped.discard(t.id)
        self.current = t.id
        live_log.info("task %s started: overlay style", t.id)
        self.job = asyncio.create_task(self.run_restyle(t, change))
        self.job_brain = None
        return self.describe(t)

    async def apply_restyle(self, change):
        style = change.apply(self.overlay_style)
        self.overlay_style = style
        try:
            overlay_style.save(self.cfg, style)
        except OSError as exc:
            live_log.warning("could not save the overlay style: %s", type(exc).__name__)
        line = "Okay, back to normal." if change.reset and not (change.size or change.color) else \
            f"Okay, my notes will be {style.words()}."
        await self.emit("say", text=line)
        return line

    async def run_restyle(self, t, change):
        self.tasks.note(await self.apply_restyle(change), t.id)
        self.tasks.done(t.id)
        live_log.info("task %s ended: done", t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")

    def start_instruction(self, text, change):
        """"Remember that I prefer Apple Mail": a custom instruction, kept for
        every later request. No model, and nothing is sent to an app."""
        t = self.tasks.add(text, activate=True)
        self.stopped.discard(t.id)
        self.current = t.id
        live_log.info("task %s started: instructions (%s)", t.id, change.kind)
        self.job = asyncio.create_task(self.run_instruction(t, change))
        self.job_brain = None
        return self.describe(t)

    def standing_rules(self):
        """The user's custom instructions as the planner and Live see them, or None."""
        self.refresh_instructions()
        return instructions.hint(self.instructions)

    async def apply_instruction(self, change):
        self.refresh_instructions()  # else a rule saved in Settings would be overwritten
        self.instructions, line = instructions.apply(self.instructions, change)
        if change.kind != "show":
            try:
                instructions.save(self.cfg, self.instructions)
                self.instructions_unsaved = bool(getattr(self.cfg, "zero_retention", False))
            except OSError as exc:
                self.instructions_unsaved = True
                live_log.warning("could not save the instructions: %s", type(exc).__name__)
        await self.emit("say", text=line[:300])
        return line

    async def run_instruction(self, t, change):
        self.tasks.note((await self.apply_instruction(change))[:200], t.id)
        self.tasks.done(t.id)
        live_log.info("task %s ended: done", t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")

    async def own_request(self, text):
        """A request about Freefall itself: turn Live off, clear its marks,
        restyle its notes, keep an instruction. Done at once, beside a running
        task, which goes on. What was done, or None (a request like any other)."""
        request = (strip_wake(text) or text).strip()
        if LIVE_OFF.match(request):
            was_on = self.live is not None
            await self.live_stop()
            line = "Okay, Live is off." if was_on else "Live is off already."
            await self.emit("say", text=line)
            return line
        if (change := overlay_style.parse(request)) is not None:
            return await self.apply_restyle(change)
        if (rule := instructions.parse(request)) is not None and not (rule.kind == "remove" and not self.knows_rule(rule)):
            line = await self.apply_instruction(rule)
            if rule.kind == "add":
                await self.steer_job(request, always=True)  # it holds for the task at hand too
            return line
        intent = instant.match(request, inked=self.inked)
        if intent is not None and intent.kind == "clear":
            await self.emit("ink.draw", shape="clear", params={})
            return "Cleared."
        return None

    async def own_now(self, text):
        """own_request for typed text and push to talk: only while a planner
        task runs, which start() could not run beside, and Live off always."""
        planning = bool(self.job and not self.job.done()) and self.job_brain is not None and self.readback is None
        if not (planning or LIVE_OFF.match((strip_wake(text) or text).strip())):
            return False
        # "stop listening" typed at a task ends the task first, as "stop" does.
        if planning and LIVE_OFF.match((strip_wake(text) or text).strip()) and self.STOP_WORDS & set(addressee_words(text)):
            await self.stop()
        return await self.own_request(text) is not None

    def start_instant(self, text, intent, mode=None, decider=None, ask=False):
        """Run an instant command as a task of its own (src/freefall/instant.py)."""
        self.mode = mode or self.mode
        t = self.tasks.add(text, activate=True)
        if self.telemetry:
            self.telemetry.event("task_start", task_id=t.id, mode=self.mode, instant=intent.kind)
        self.stopped.discard(t.id)
        self.current = t.id
        live_log.info("task %s started: instant %s, mode=%s", t.id, intent.kind, self.mode)
        self.job = asyncio.create_task(self.run_instant(t, intent, decider, ask=ask))
        self.job_brain = None  # no planner to steer or to pause: an earlier task's must not stand in
        return self.describe(t)

    def pointer_px(self, frame):
        """The pointer sent with this request (push to talk), in `frame`
        pixels, or None: typed text carries none, so its scrolls land at the
        frame centre and a typed "click" asks the user to point and say it."""
        p = self.request_pointer
        return instant.pointer_in_frame(p["x"], p["y"], frame, self.displays) if p else None

    INSTANT_MAX_S = 20.0  # a line or two; waiting for an approval comes on top

    async def run_instant(self, t, intent, decider=None, ask=False):
        """The matched lines go through the same safety gate, mode checks and
        client acknowledgements as a model's lines; no model is called."""
        if ask and not await self.permitted(t.title, quick=True):
            return await self.not_confirmed(t)
        try:
            async with asyncio.timeout(min(self.cfg.max_seconds, self.INSTANT_MAX_S)) as self.deadline:
                await self.fresh()
                frame = self.ring.newest() or await self.ring.wait_first()
                if frame is None:
                    raise instant.InstantError("No screen frame yet: Freefall needs Screen Recording to act.")
                lines = instant.plan(intent, frame.width, frame.height, self.pointer_px(frame))
                b = self.brain(decider=decider, model=NoModel())
                await self.publish_tasks()
                await b.raw(lines)
            failed = [m for m in b.timings if m.extra.get("error") or m.extra.get("verdict") == "deny"]
            self.tasks.note("instant: " + "; ".join(b.confirmed), t.id)
            if failed or len(b.timings) < len(lines):
                self.stopped.add(t.id)
                why = failed[0].extra.get("error") if failed and failed[0].extra.get("error") else (
                    "guide_mode" if failed and b.cfg.guide else "blocked by the safety gate" if failed else "stopped")
                why = self.INSTANT_ERRORS.get(why.split(":")[0], why)
                await self.emit("error", code="instant", message=f"“{t.title[:80]}” did not run: {why}"[:300])
        except instant.InstantError as exc:
            self.stopped.add(t.id)
            self.tasks.note(str(exc), t.id)
            await self.emit("error", code="instant", message=str(exc))
        except TimeoutError:
            message = "Task exceeded its time limit"
            self.stopped.add(t.id)
            self.tasks.note(message, t.id)
            await self.emit("error", code="timeout", message=message)
        except Exception:
            self.stopped.add(t.id)
            await self.emit("error", code="task", message="Task failed")
        finally:
            self.deadline = None
        self.tasks.done(t.id)
        self.current = None
        await self.publish_tasks()
        await self.label("Listening")

    # ------------------------------------------------------------- live mode
    async def live_start(self, provider=None):
        from ..live import LiveAgent, ProviderGrounder, Resolver, make_backend

        if self.live is not None or self.guard_tripped():
            return
        cfg = self.cfg
        spec = provider or cfg.live_provider
        try:
            backend = make_backend(spec, cfg, silence_ms=cfg.live_silence_ms)
        except Exception as exc:
            # No key for a cloud live model, no speech-to-text...: say so and
            # turn Live off in the app, so push to talk keeps working.
            self.last_error = f"live: {type(exc).__name__}: {exc}"[:300]
            live_log.info("live not started: provider=%s: %s", spec, type(exc).__name__)
            await self.emit("live.state", on=False, provider=str(spec), error=str(exc)[:200] or "cannot start Live")
            return
        local = split_spec(str(spec))[0] == "local"
        grounder = None
        if cfg.grounder and not local:  # local Live never asks a cloud grounder
            try:
                grounder = ProviderGrounder(cfg.grounder, cfg)
            except Exception:
                grounder = None
        ax = self.ax_query if "ax.query" in self.capabilities else None
        try:
            decider = get_decider(cfg.decider, cfg)
        except Exception as exc:
            # A decider this build cannot make must not keep Live off with
            # nothing in the log: say so, and judge with the offline rules.
            live_log.warning("live: decider %r unusable (%s); using the offline rules", cfg.decider,
                             type(exc).__name__)
            await self.emit("error", code="decider",
                            message=f"The decider “{str(cfg.decider)[:80]}” can't be used: {str(exc)[:120]}"[:300])
            decider = get_decider("local", cfg)
        resolver = Resolver(ax, grounder, self.ring.newest, chooser=decider,
                            changed_seq=lambda: self.ring.last_changed_seq)
        agent = LiveAgent(self, backend, resolver, decider, video=getattr(cfg, "live_video", "continuous"))
        try:
            await agent.start()
        except Exception as exc:
            await backend.close()
            await self.emit("live.state", on=False, provider=backend.name, error="cannot start the live session")
            raise ValueError("live session failed to start") from exc
        self.live = agent
        self.audio.clear()
        live_log.info("live started: provider=%s%s", backend.name,
                 f" stt={getattr(backend, 'stt_name', '')}" if local else "")
        if local:
            loop = asyncio.get_running_loop()
            self.live_watch = [loop.create_task(self.watch_first_frame()),
                               loop.create_task(self.judge().warm())]
        self.live_watch.append(asyncio.get_running_loop().create_task(self.remind_live()))
        await self.emit("live.state", on=True, provider=backend.name, fps=backend.max_fps, audio_rate=24000)
        if not (self.job and not self.job.done()):
            await self.label("Listening")  # the app drops its queued commands on this label

    async def live_mute(self, muted):
        """The mute button: Live stays on and hears nothing. What was being
        said is dropped, so half a request never runs and is never joined to
        the first words after unmuting."""
        self.mic_muted = muted
        if muted and self.live is not None:
            self.finals_heard += 1  # a partial still being judged is stale
            self.early_brain = None  # a task it already started gets no final transcript
            await self.live.mute()

    async def live_stop(self, notify=True, *, disconnected=False):
        agent, self.live = self.live, None
        watch, self.live_watch = getattr(self, "live_watch", []), []
        for t in watch:
            if not t.done():
                t.cancel()
        if agent is None:
            return
        name = getattr(getattr(agent, "backend", None), "name", "?")
        live_log.info("live stopped: provider=%s%s", name, " (disconnected)" if disconnected else "")
        job, key = self.job, self.current
        try:
            await agent.close()
            if job is not None and key is not None and job.cancelling() and self.current == key and not self.stopping:
                # Closing Live cancels the task it delegated: end it like any
                # stop, or it stays "active" in the list with nobody working on it.
                await self.stop(notify)
        finally:
            # A replacement may have started while the old backend was closing.
            if notify and self.live is None:
                detail = {"error": "live session closed"} if disconnected else {}
                await self.emit("live.state", on=False, provider=agent.backend.name, **detail)

    # ------------------------------------------------ local Live (hands free)
    ECHO_S = 20.0  # Freefall's own voice, heard back by the mic, for this long
    STOP_WORDS = STOP_WORDS

    def echo_of_said(self, text):
        """True when `text` is mostly words Freefall itself said lately (its
        read-back or announcement coming back through the microphone). None of
        its lines begin with its name: that is the user talking to it."""
        heard = set(addressee_words(text))
        if not self.speaks or not heard or LEADING_WAKE.match(text):
            return False
        now = self.clock.now()
        for t, said in self.said:
            if now - t > self.ECHO_S:
                continue
            words = set(addressee_words(said))
            if words and len(heard & words) / len(heard) >= 0.6:
                return True
        return False

    REPLY_S = 20.0
    READBACK_QUESTION = "Should I go ahead?"

    def awaiting_reply(self):
        """Freefall's last spoken line was a question (not the read-back,
        which is answered with yes/no) and was said within REPLY_S."""
        if not self.said or self.readback is not None:
            return False
        t, said = self.said[-1]
        said = said.rstrip()
        return (said.endswith("?") and not said.endswith(self.READBACK_QUESTION)
                and self.clock.now() - t <= self.REPLY_S)

    # "Do you want the March one?", not "Yes?", "Which one?" or "Anything else?".
    YES_NO = re.compile(r"(?:do|does|did|is|are|was|were|should|shall|can|could|may|would|will|have|has)\b"
                        r"(?!.*\b(?:anything|something else|help)\b)", re.I)

    def asked_yes_no(self):
        """Freefall's last line ends with a question that yes or no answers."""
        last = re.split(r"[.!?:;]\s+", self.said[-1][1].strip())[-1] if self.said else ""
        return last.endswith("?") and self.YES_NO.match(last) is not None
    OPEN_QUESTION = re.compile(r"^\W*(?:yes|which|what|who|whose|where|when|why|how)\b|\b(?:anything|something else|help)\b", re.I)

    def answers_question(self, text):
        """Freefall just asked something and this begins like an answer
        ("okay", "yes, use the saved address"): neither filler nor an echo,
        though it repeats words of the question."""
        ws = addressee_words(text)
        if not ws or ws[0] not in ANSWER_WORDS or not self.awaiting_reply():
            return False
        last = re.split(r"[.!?:;]\s+", self.said[-1][1].strip())[-1]
        if is_yes(text) and self.OPEN_QUESTION.search(last):
            return False  # "okay" after "Which one?" or "Anything else?" is a filler
        asked = addressee_words(self.said[-1][1])
        # "Okay, which one?" heard back begins with one of these words too.
        return ws[0] not in asked or (len(ws) <= 2 < len(asked))

    HUSH_S = 30.0

    async def hush(self):
        """The user is talking to Freefall: silence its voice if it may still
        be speaking (barge-in). The client stops its speech on this event."""
        if self.said and self.clock.now() - self.said[-1][0] <= self.HUSH_S:
            await self.emit("live.activity", who="agent", active=False, interrupted=True)

    REPEAT_S = 15.0

    def repeat_of_last_request(self, words):
        """The same request again within REPEAT_S (said twice, or heard twice)."""
        last = getattr(self, "last_heard_request", None)
        if not last or not words or self.clock.now() - last[0] > self.REPEAT_S:
            return False
        prev = last[1]
        return len(words & prev) / max(1, len(words | prev)) >= 0.6

    def judge(self):
        """The "meant for Freefall?" judge: `live_listen_model`, else the
        planner (already loaded, so no extra model in memory). A scripted
        planner has no judge: everything heard counts, as with push to talk."""
        if self.addressee is None:
            from ..live.addressee import Addressee

            spec = getattr(self.cfg, "live_listen_model", "") or self.cfg.provider
            judge = None
            if spec and not scripted(spec):
                try:
                    judge = get_provider(spec, self.cfg)
                except Exception as exc:
                    self.last_error = f"listen model: {type(exc).__name__}: {exc}"[:300]
                    live_log.warning("live listen model %s unavailable (%s): every sentence counts", spec, type(exc).__name__)
            self.addressee = Addressee(judge)
        return self.addressee

    NO_SCREEN = ("I can't see your screen. Turn on Screen Recording for Freefall in System Settings, "
                 "Privacy and Security. If it is already on, remove Freefall from the list and add it again.")

    async def no_screen(self):
        await self.emit("say", text=self.NO_SCREEN)
        await self.emit("error", code="capture", message="Screen Recording is off")

    async def watch_first_frame(self, wait_s=6.0):
        """Live just started: say so once when no screen frame arrives."""
        if await self.ring.wait_first(timeout=wait_s) is None and self.live is not None:
            live_log.warning("live: no screen frame %.0f s after start: Screen Recording is off?", wait_s)
            await self.no_screen()

    async def remind_live(self):
        """Every `live_reminder_min` minutes: the microphone is still on. A
        running task or an open question is not interrupted; the line waits."""
        every = float(getattr(self.cfg, "live_reminder_min", 0) or 0) * 60
        if not (math.isfinite(every) and every > 0):
            return
        began = self.clock.now()
        while True:
            await asyncio.sleep(every)
            # Nor said over a question of Freefall's: the reminder would become
            # the last line, and the answer would need the name.
            while (self.job is not None and not self.job.done()) or self.awaiting_reply():
                await asyncio.sleep(min(5.0, every))
            if self.live is None:
                return
            if self.mic_muted:
                continue
            mins = max(1, round((self.clock.now() - began) / 60))
            span = f"{mins} minute{'s' if mins != 1 else ''}" if mins < 120 else f"{mins // 60} hours"
            live_log.info("live: reminder after %d min", mins)
            # Never the word "stop": hands free it would hear itself.
            await self.emit("say", text=f"Still listening after {span}. Turn Live off if you're done.")

    async def hear(self, text):
        held = self.held_t
        try:
            return await self._hear(text, held is not None)
        finally:
            # Only now: a countdown held by the first words of this sentence
            # must not run out while the sentence is being handled.
            if self.held_t == held:
                self.held_t = None

    async def _hear(self, text, held=False):
        """Local Live mode: one utterance the microphone heard, transcribed.
        Freefall's own voice is dropped; a yes or no answers a waiting
        read-back; "stop" stops a running task; anything else runs only when
        the judge says it was meant for Freefall (a new request replaces a
        running one)."""
        from ..live.addressee import WAKE

        text = text.strip()
        heard_t = self.clock.now()
        # A final transcript arrived: a partial still being judged is stale.
        self.finals_heard += 1
        if not text or self.guard_tripped():
            if held:
                self.hold()
            live_log.info("live heard a sentence: addressed=no why=%s", "guard" if text else "empty")
            return {"ok": True, "heard": "nothing"}
        if self.live is not None and self.finish_early(text):
            return {"ok": True, "heard": "request", "early": True}
        words = set(addressee_words(text.replace("’", "'")))
        short = len(words) <= 4
        judging = self.judging > 0
        if short and self.STOP_WORDS & words:
            self.spoken_stops += 1
        stops = self.spoken_stops
        if not self.echo_of_said(text):
            self.note_send(text, may_release=False)  # whoever it was for: a wrong hold costs one card
        busy = bool(self.job and not self.job.done())
        # Before the echo check: "yes, go ahead" shares words with "Should I
        # go ahead?" and must not be taken for Freefall's own voice.
        if self.readback is not None and (is_yes(text) or (short and NO_WORDS & words)):
            self.answer_readback(text)
            live_log.info("live heard a sentence: addressed=yes why=readback-answer")
            return {"ok": True, "heard": "answer"}
        cancel = self.review_cancel
        said = strip_wake(text)
        # "Yes, send it to Paulo" begins like a yes and is a change.
        plain_yes = is_plain_yes(said) or confirms(said)
        if self.counting() and confirms(said) and not self.echo_of_said(text):
            # "Yes, send it": Freefall just asked, so no name is needed.
            await self.steer_job(said, always=True)
            live_log.info("live heard a sentence: addressed=yes why=review-yes")
            return {"ok": True, "heard": "answer"}
        if cancel is not None and not cancel.done() and not (busy and short and self.STOP_WORDS & words) and (
                (short and objects(text)) or ((objects(text) or steer.is_steer(said) or (
                    WAKE.search(text) and not name_only(text) and not plain_yes)) and not self.echo_of_said(text))):
            # "wait", "hold on", "no", "don't": the step about to send or
            # delete is dropped and the task goes on. "Wait, change it to Tim"
            # (no name needed: Freefall just spoke) also reaches the planner.
            # So does anything said to Freefall by name.
            await self.steer_job(said, always=True)
            if not cancel.done():
                cancel.set_result(False)
            steered = cancel.result() is None
            live_log.info("live heard a sentence: addressed=yes why=%s", "review-steer" if steered else "review-cancel")
            return {"ok": True, "heard": "steer" if steered else "cancel"}
        if self.counting() and not (busy and short and self.STOP_WORDS & words) and not plain_yes and (
                held or not (addressee_rule(text) or self.echo_of_said(text))):
            # Anything else said over the countdown ("never mind", "wrong
            # person", "one second"), whoever it was for: do not send. Only a
            # yes, a filler ("um") or Freefall's own voice lets it run on. The
            # next send then asks on a card.
            self.hold()
            live_log.info("live heard a sentence: addressed=no why=review-unsure")
            # "Make it sound more human" is also the next instruction.
            recent, self.heard = list(self.heard), (self.heard + [text])[-4:]
            r = await self.hear_correction(text, recent) if busy and not self.echo_of_said(text) else {"heard": "busy"}
            return {"ok": True, "heard": "cancel"} if r["heard"] in ("busy", "ended") else r
        # "Turn Live off" needs no name: nobody says that to anyone else. The
        # reminder's own words go on after it. "Stop listening" does.
        off = bool(LIVE_OFF.match(strip_wake(text))) and ("stop" not in words or LEADING_WAKE.match(text) is not None)
        if short and self.STOP_WORDS & words:
            self.left_undone = None
        # Before the echo check: a one-word "Stop." is all echo of any line
        # of Freefall's that said "stop".
        if (busy or self.card_waiting()) and short and self.STOP_WORDS & words:
            live_log.info("live heard a sentence: addressed=yes why=stop")
            self.withdraw()  # before any await: the countdown must not end first
            await self.hush()
            await self.stop()
            if off:
                await self.own_request(text)
            return {"ok": True, "heard": "stop"}
        if judging and short and self.STOP_WORDS & words:
            # The request before it had not started yet: now it never does.
            live_log.info("live heard a sentence: addressed=yes why=stop-judging")
            await self.hush()
            return {"ok": True, "heard": "stop"}
        if off:
            live_log.info("live heard a sentence: addressed=yes why=live-off")
            await self.hush()
            await self.own_request(text)
            return {"ok": True, "heard": "live off"}
        if short and self.STOP_WORDS & words and self.said and self.clock.now() - self.said[-1][0] <= self.HUSH_S:
            # No task, but Freefall may still be talking (Mac test: a spoken
            # "Stop" during its own speech was dropped as an echo).
            live_log.info("live heard a sentence: addressed=yes why=stop-speech")
            await self.hush()
            return {"ok": True, "heard": "stop"}
        if self.card_waiting():
            # An approval card is up: a no, a change or a sentence with the
            # name is about it. Unnamed talk never approves it.
            if is_no(said) or (not self.echo_of_said(text) and (
                    WAKE.search(text) or objects(text) or steer.is_steer(said) or self.says_send(said))):
                did = await self.answer_card(text, voice=True)
                live_log.info("live heard a sentence: addressed=yes why=card-%s", did)
                return {"ok": True, "heard": {"yes": "answer", "no": "answer"}.get(did, did or "busy")}
            if not busy:
                return {"ok": True, "heard": "busy"}
        answer = self.answers_question(text)
        if not answer and self.echo_of_said(text):
            live_log.info("live heard a sentence: addressed=no why=echo")
            return {"ok": True, "heard": "echo"}
        recent, self.heard = list(self.heard), (self.heard + [text])[-4:]
        named = bool(WAKE.search(text))
        meant = None
        if busy and self.job_brain is None:
            busy = not await self.job_ended()  # its last steps, or an instant command: judged as said after it
        if busy and self.readback is None and not named:
            # A task is running: "stop", a sentence that names Freefall or a
            # clear correction reaches it; talk around the Mac cannot.
            r = await self.hear_correction(text, recent)
            if r["heard"] != "ended":
                return r
            # For Freefall, but the task ended meanwhile: the next request.
            meant, busy = Verdict(True, "model"), not await self.job_ended()
            if busy or self.spoken_stops != stops:
                return {"ok": True, "heard": "busy" if busy else "stopped"}
        if not answer and self.repeat_of_last_request(words):
            live_log.info("live heard a sentence: addressed=no why=repeat")
            return {"ok": True, "heard": "repeat"}
        last_said = self.said[-1][1] if self.said and self.clock.now() - self.said[-1][0] < 60 else ""
        if meant is not None:
            verdict = meant
        elif self.awaiting_reply() and (answer or addressee_rule(text) is None or (self.asked_yes_no() and is_yes(text))):
            # Freefall just asked the user something: the next real sentence
            # is the answer, as in a conversation. No model call needed.
            # "Yeah" and "okay" are fillers, except after a yes or no question.
            verdict = Verdict(True, "reply")
        else:
            self.judging += 1
            try:
                verdict = await self.judge().judge(text, last_said=last_said, busy=busy, recent=recent,
                                                     just_did=None if busy else self.just_did())
            finally:
                self.judging -= 1
        live_log.info("live heard a sentence: addressed=%s why=%s judge_ms=%.0f",
                 "yes" if verdict.addressed else "no", verdict.why, verdict.ms)
        if self.telemetry:
            self.telemetry.event("live_heard", addressed=verdict.addressed, why=verdict.why, ms=round(verdict.ms, 1))
        if not verdict.addressed:
            return {"ok": True, "heard": "not for Freefall", "why": verdict.why}
        if self.spoken_stops != stops:
            live_log.info("live request dropped: the user said stop while it was being judged")
            return {"ok": True, "heard": "stopped"}
        await self.hush()
        # The client resumes frames and commands after a stop, as it does for
        # push to talk.
        await self.emit("live.activity", who="user", active=False, addressed=True)
        if not answer and self.repeat_of_last_request(words):
            # Heard twice while the first was being judged. Before the read-back:
            # the same request again is no answer to it.
            live_log.info("live request dropped: a repeat of the one just started")
            return {"ok": True, "heard": "repeat"}
        if self.answer_readback(text):
            return {"ok": True, "heard": "answer"}
        request = strip_wake(text)
        if not request or name_only(text):
            # Only the name ("Freefall?", "Freefall. Freefall."): answer, and the next sentence is
            # the request (the reply window). A running task keeps going.
            await self.emit("say", text="Yes?")
            return {"ok": True, "heard": "name"}
        if await self.own_now(request):
            return {"ok": True, "heard": "own"}
        if await self.steer_job(request):
            return {"ok": True, "heard": "steer"}
        if self.job and not self.job.done():
            await self.drop_for_new_request()  # the user moved on: the new request wins
        if self.ring.newest() is None:
            # No frame has arrived (Screen Recording off): never plan blind.
            live_log.warning("live heard a request but no screen frame has arrived: Screen Recording is off?")
            await self.no_screen()
            return {"ok": False, "error": "no screen frames"}
        self.request_pointer = None
        # From the transcript, not from the end of the judging: the wait for
        # "was that meant for Freefall?" is part of what the user feels.
        self.mark_request("speech", at=heard_t)
        self.mark("judged")
        self.last_heard_request = (self.clock.now(), words)
        try:
            t = await self.start(request, ask=True)
        except Exception as exc:
            live_log.info("live request did not start: %s", type(exc).__name__)
            self.last_error = f"hear: {type(exc).__name__}: {exc}"[:300]
            return {"ok": False, "error": str(exc)[:200]}
        return {"ok": True, "heard": "request", "task_id": t.get("task_id") if isinstance(t, dict) else None}

    async def drop_for_new_request(self):
        """End the running task for a new one, and say in one line what was
        left; the new task sees it too, so "go back to that" makes sense."""
        task = self.tasks.get(self.current) if self.current and self.job_brain is not None else None
        await self.stop(False)
        if task is None:
            return
        title = " ".join(task.title.split()).rstrip(" .?!")
        self.remember_turn(task.title, "left unfinished: the user asked for something else")
        if self.STOP_WORDS & set(addressee_words(title)):
            title = "the last task"  # hands free, "stop" heard back would end the new one
        await self.emit("say", text=f"Left unfinished: {title + '.' if len(title) <= 60 else title[:59].rstrip() + '…'}")

    async def job_ended(self, wait_s=2.0):
        """Wait a moment for a task that is ending; True once none runs."""
        if self.job and not self.job.done():
            await asyncio.wait({self.job}, timeout=wait_s)
        return not (self.job and not self.job.done())

    async def hear_correction(self, text, recent):
        """Hands free, a sentence without the name while a task runs. The
        judge says whether it changes the task ("the second one"), asks
        something about it, ends it, or was not for Freefall. No judge, no
        answer or a doubt drops it, as room talk. It never starts a task."""
        job = self.job
        b = self.job_brain
        kind, verdict = "no", Verdict(False, "busy")
        if b is not None and hasattr(b, "steer") and b is not self.early_brain:
            task = self.tasks.get(self.current) if self.current else None
            last_said = self.said[-1][1] if self.said and self.clock.now() - self.said[-1][0] < 60 else ""
            kind, verdict = await self.judge().route(
                text, task=getattr(b, "task", "") or getattr(task, "title", "") or "", last_said=last_said, recent=recent)
            if self.telemetry:
                self.telemetry.event("live_heard", addressed=verdict.addressed, why=verdict.why, ms=round(verdict.ms, 1))
        if self.job is not job:
            kind = "no"  # another task began while the judge thought
        elif self.job_brain is not b and kind != "no":
            return {"ok": True, "heard": "busy" if kind == "stop" else "ended"}
        if kind == "stop":
            live_log.info("live heard a sentence: addressed=yes why=stop judge_ms=%.0f", verdict.ms)
            self.withdraw()
            await self.hush()
            await self.stop()
            # A judged sentence, not a plain "stop": show that it was taken as one.
            await self.emit("say", text="Okay, leaving it there.")
            return {"ok": True, "heard": "stop"}
        if kind == "no" or not await self.steer_job(text, always=True, question=kind == "question"):
            live_log.info("live heard a sentence: addressed=no why=busy judge=%s", verdict.why)
            return {"ok": True, "heard": "busy"}
        live_log.info("live heard a sentence: addressed=yes why=%s judge_ms=%.0f",
                      "side-question" if kind == "question" else "correction", verdict.ms)
        await self.hush()
        await self.emit("live.activity", who="user", active=False, addressed=True)
        return {"ok": True, "heard": "question" if kind == "question" else "steer"}

    async def ax_query(self):
        """Actionable elements of the session's target app (only that app when
        one is set; the frontmost app only without a target), in frame px."""
        key = "ax_" + uuid.uuid4().hex
        reply = await self.request(key, "ax.query", 2.0, query_id=key)
        if not reply:
            return None
        wins = reply.get("windows")
        self.ax_windows = [r for r in wins if isinstance(r, list)] if isinstance(wins, list) else []
        self.ax_frame = reply.get("frame")
        if self.frame_guard is not None:
            self.frame_guard.learn(self.ax_frame, self.ax_windows)
        return [e for e in reply.get("elements", []) if isinstance(e, dict)]

    async def refresh_guard(self):
        """Fetch window rects for the client's newest frame size; the guard
        keeps dropping frames until they arrive."""
        try:
            await self.ax_query()
        except Exception as exc:
            self.last_error = f"guard refresh: {type(exc).__name__}: {exc}"[:300]

    async def stop_for_guard(self):
        """The frame guard tripped: end Live and any running task now, so no
        further model call happens in this session."""
        tripped = self.frame_guard.tripped if self.frame_guard else None
        self.last_error = f"frame guard tripped: {tripped}"
        await self.live_stop()
        await self.stop(False)

    async def live_act(self, lines):
        """Live tool `act`: the same path as MCP act (safety gate, modes)."""
        if self.job and not self.job.done():
            return ["busy: a delegated task is running (task stop to cancel it)"]
        self.validate_mode(self.mode)
        if self.live is not None and scripted(self.live.backend.name) and not self.scripted_ok(self.mode):
            return ["denied: " + DryRunOnly.MESSAGE]
        self.live_acting = True
        try:
            await self.fresh()
            b = self.brain()
            b.gate_extra = self.gate_extra("")  # Live follows the standing instructions too
            return await b.raw(lines)
        finally:
            self.live_acting = False
            await self.label("Listening")

    async def stop(self, notify=True):
        self.stopping = True
        self.left_undone = None  # stopped: no later sentence brings it back
        try:
            self.audio.clear()
            # A partial-transcript watcher holds its own copy of the audio: end
            # the utterance so it cannot start the cancelled request afterwards.
            self.talking = False
            self.early_brain = None
            watch, self.partial_watch = self.partial_watch, None
            if watch is not None and not watch.done() and watch != asyncio.current_task():
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
            if self.live is not None:
                self.live.cancel_tools()
            self.fresh_after = self.clock.now()
            for task in (self.warming, self.prewarming):
                if task is not None and not task.done():
                    task.cancel()
            self.drop_stt_stream()
            for job in (self.transcription, self.job):
                if job and not job.done() and job != asyncio.current_task():
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
        finally:
            # Also when this stop is itself cancelled (Live turned off meanwhile):
            # left set, `stopping` would refuse every later request as busy.
            if self.current:
                live_log.info("task %s stopped", self.current)
                self.stopped.add(self.current)
                self.tasks.done(self.current)
                self.current = None
            self.stopping = False
        if notify:
            await self.label("Paused")
            await self.publish_tasks()

    async def close(self):
        for task in list(self.background):
            task.cancel()
        async with AsyncExitStack() as cleanup:
            if self.telemetry:
                cleanup.callback(self.telemetry.close)
            cleanup.callback(self.tasks.close)
            if self.capture:
                cleanup.callback(self.capture.stop)
            cleanup.push_async_callback(self.live_stop, notify=False)
            await self.stop(False)

    AGENT_NOTICE_QUIET_S = 60.0

    async def agent_notice(self, req) -> None:
        """Another program asked to act through the control socket (MCP):
        tell the user. Every task it starts; acts once per quiet minute."""
        op = req.get("op") if isinstance(req, dict) else None
        if op not in ("run_task", "act"):
            return
        now = self.clock.now()
        last = getattr(self, "_agent_notice_t", None)
        self._agent_notice_t = now
        if op == "act" and last is not None and now - last < self.AGENT_NOTICE_QUIET_S:
            return
        if op == "run_task":
            text = str(req.get("text") or "")[:200]
        else:
            lines = req.get("lines") if isinstance(req.get("lines"), list) else []
            text = "; ".join(str(x) for x in lines[:3])[:200]
        await self.emit("agent.notice", op=op, text=text)

    async def call(self, op, **args):
        if self.local and op == "run_task":
            self.validate_mode(args.get("mode") or self.mode)
        if (
            self.local
            and op in ("observe", "run_task", "act", "decide")
            and not self.capture
        ):
            from ..capture.backends import make_backend
            from ..capture.capturer import Capturer
            from ..capture.displays import pick_display
            from ..capture.gate import ChangeGate

            self.capture = Capturer(
                make_backend("auto", self.cfg.exclude_bundle_ids),
                pick_display(self.cfg.display),
                self.clock,
                self.ring,
                fps=self.cfg.fps,
                max_edge=self.cfg.max_edge,
                jpeg_quality=self.cfg.jpeg_quality,
                gate=ChangeGate(self.cfg.change_threshold, self.cfg.heartbeat_s),
            ).start()
        if self.local and op in ("act", "decide") and not await self.ring.wait_first():
            raise ValueError("no screen frame")
        match op:
            case "observe":
                if not await self.ring.wait_first():
                    raise ValueError("no screen frame")
                f = self.ring.newest()
                if f is None:
                    raise ValueError("no screen frame")
                return dict(
                    jpeg=f.b64(),
                    seq=f.seq,
                    label=self.status,
                    mode=self.mode,
                    tasks=await self.call("tasks"),
                )
            case "tasks":
                return [self.describe(t) for t in self.tasks.list()]
            case "task_status":
                return self.describe(self.tasks.get(args["id"]))
            case "set_mode":
                self.idle()
                self.validate_mode(args["mode"])
                self.mode = args["mode"]
                return dict(mode=self.mode)
            case "stop":
                await self.stop()
                return dict(stopped=True)
            case "run_task":
                return await self.start(**args)
            case "act":
                self.idle()
                self.validate_mode(self.mode)

                async def act():
                    await self.fresh()
                    return await self.brain().raw(args["lines"])

                self.job = asyncio.create_task(act())
                self.job_brain = None
                try:
                    return await self.job
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                    raise ValueError("interrupted") from None
                finally:
                    await self.label("Listening")
            case "decide":
                answers = await get_decider(self.cfg.decider, self.cfg).decide(
                    [Question(**q) for q in args["questions"]],
                    images=self.ring.latest(),
                )
                return [asdict(a) for a in answers]
            case _:
                raise ValueError("unknown operation")
