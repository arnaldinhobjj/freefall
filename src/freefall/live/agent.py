"""The always-on live session: one realtime model hears the user and watches
the screen; its function calls become Freefall line commands.

    mic PCM ──────────────┐
    screen frames (≤fps) ─┼─> LiveBackend (Gemini Live / OpenAI Realtime / Qwen)
                          │         │ tool calls          │ transcripts, audio
                          │         v                     v
                          │   act / find / check / say / task   -> client bubble, speaker
                          │     │      │      │            └─ delegate -> planner loop
                          │     │      │      └─ Decider (Decisions API)
                          │     │      └─ Resolver: AX tree -> grounding model
                          │     └─ Session.live_act -> safety gate -> computer.commands
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from PIL import Image, ImageChops

from .. import instructions
from ..commands import POINTER, STRING_VERBS, Rejected, parse_line
from ..decide.base import Question
from ..types import Frame, ToolSpec
from .addressee import words
from .base import LiveBackend, LiveEvent, Usage
from .resolve import Found, Resolver

live_log = logging.getLogger("freefall.live")

VIDEO_MODES = ("continuous", "changes")

LIVE_PROMPT = f"""You are Freefall, a voice and screen assistant on the user's {"Windows PC" if sys.platform == "win32" else "Mac"}. You hear the user live and see their screen as a video (about one frame per second; the newest frame is the current screen).

Act with tools as soon as the request is clear, even mid-sentence; harmless steps need no permission. Keep spoken replies to a few words and never read out coordinates.

Tools:
- act(lines): run Freefall command lines in order, one per item:
    click @"target"    double @"target"    move @"target"    scroll @"target" 0 5
    type "text"        press enter         press {"ctrl" if sys.platform == "win32" else "cmd"}+a       wait 300
  @"target" is a short description of a visible element ("search field", "Search button", "second result"); Freefall locates it. A ref from find (@t1) also works. Never write pixel coordinates.
  To fill a field: click @"the field", then type "text", then press enter if it should submit.
- find(target): check whether an element exists and where; returns a ref like t1.
- check(question): yes/no question about the current screen, answered by a fast verifier. Use it to confirm an outcome instead of guessing.
- say(text): show a short message on screen (for things the user must read).
- task(op, text): op "delegate" hands long or multi-app jobs to the planner (it works while you keep talking; you get a note when it ends; delegate again while it works to change or add to that job), "add" notes a task for later, "status" lists tasks, "stop" stops the delegated job.
  Also delegate, in the user's exact words, anything about Freefall itself: "remember that...", "forget that...", "make your notes bigger", "clear your notes", "turn Live off".

If a tool fails, fix it or tell the user in a few words. If the user corrects you, follow the correction. Spelled letters ("J E V") mean that exact word."""

# Permission modes (session.create `permissions`), added to LIVE_PROMPT.
PERMISSION_PROMPTS = {
    "default": (
        "\n\nPermission mode: Default. Before you call act or task delegate for a new request, repeat the "
        "request back in one short sentence and ask \"Should I go ahead?\". Act only after the user says yes; "
        "if they say no or change it, do not act. find, check, say and requests about Freefall itself need no "
        "confirmation."
    ),
    "full_access": (
        "\n\nPermission mode: Full access. For each request, first say in one short sentence what you are "
        "about to do, then do it at once without asking for permission."
    ),
}


def live_prompt(permissions: str | None = None, rules: str | None = None) -> str:
    """rules: the user's custom instructions (instructions.hint)."""
    return LIVE_PROMPT + PERMISSION_PROMPTS.get(permissions or "", "") + (f"\n\n{rules}" if rules else "")


TOOLS = [
    ToolSpec(
        "act",
        "Run Freefall command lines in order (click @\"target\", type \"text\", press KEY, scroll, wait). Use @\"description\" or a find ref instead of coordinates.",
        {
            "type": "object",
            "properties": {"lines": {"type": "array", "items": {"type": "string"}, "description": "One command per item."}},
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "find",
        "Locate a visible UI element by description. Returns a ref (t1, t2...) for act, or found=false.",
        {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    ToolSpec(
        "check",
        "Ask a fast verifier a yes/no question about the current screen, e.g. 'Does the result list show Jev?'.",
        {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    ),
    ToolSpec(
        "say",
        "Show a short message to the user on screen.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "task",
        "Task list and delegation. op: delegate (planner runs a long job in the background), add, status, stop.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["delegate", "add", "status", "stop"]},
                "text": {"type": "string"},
            },
            "required": ["op"],
        },
    ),
]

REF = re.compile(r'@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)\b)')
RAW_TOLERANCE_PX = 16
FAILED = re.compile(r"denied|refused|error|skipped|busy")


def failed(line: str, status: str) -> bool:
    """Did `line` fail? `status` is "<line> (<outcome>)": only the outcome
    counts, not the words of the line (type "no error found")."""
    outcome = status[len(line):] if status.startswith(line) else re.sub(r'"(?:[^"\\]|\\.)*"', "", status)
    return FAILED.search(outcome) is not None


@dataclass
class LiveMetrics:
    started_t: float = 0.0
    frames_sent: int = 0
    frames_skipped: int = 0
    relocated: int = 0  # targets found again at a new place just before acting
    crops_sent: int = 0
    audio_s: float = 0.0
    tool_calls: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    decisions: int = 0
    decision_tokens: int = 0
    interrupts: int = 0
    errors: list[str] = field(default_factory=list)
    speech_events: list[tuple[float, bool]] = field(default_factory=list)


def voiced(pcm: bytes, threshold: float = 0.01) -> bool:
    """Cheap energy check on PCM16LE (RMS over full scale)."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2][:4800])  # first 100 ms is plenty
    if not a:
        return False
    return math.sqrt(sum(x * x for x in a[::4]) / len(a[::4])) / 32768 > threshold


def diff_box(prev: Image.Image | None, cur: Image.Image, threshold: int = 24) -> tuple[float, tuple[int, int, int, int] | None]:
    """(changed fraction 0..1, bounding box in `cur` pixels) between frames."""
    if prev is None or prev.size != cur.size:
        return 1.0, (0, 0, cur.width, cur.height)
    w = 160
    h = max(1, round(cur.height * w / cur.width))
    a = prev.convert("L").resize((w, h))
    b = cur.convert("L").resize((w, h))
    d = ImageChops.difference(a, b).point(lambda v: 255 if v > threshold else 0)
    box = d.getbbox()
    if box is None:
        return 0.0, None
    sx, sy = cur.width / w, cur.height / h
    full = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx) + 1, int(box[3] * sy) + 1)
    frac = (box[2] - box[0]) * (box[3] - box[1]) / (w * h)
    return frac, full


class LiveAgent:
    def __init__(
        self,
        session,
        backend: LiveBackend,
        resolver: Resolver,
        decider,
        *,
        crop_below: float = 0.3,
        keepalive_s: float = 60.0,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        video: str = "continuous",
    ):
        self.s = session
        self.backend = backend
        self.resolver = resolver
        self.decider = decider
        self.crop_below = crop_below
        self.keepalive_s = keepalive_s
        # Frame pacing (LiveKit-style): the backend's max fps while the user
        # speaks or the agent acts, one frame per `idle_gap_s` otherwise.
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        # "continuous": a steady low-frame-rate video of the whole screen,
        # sent whether or not it changed (the model sees time pass, and an
        # animation or a slow page load as it happens). "changes": only
        # frames that changed, small changes as crops (cheaper per minute).
        self.video = video if video in VIDEO_MODES else "continuous"
        self.last_voice_t = -1e9
        self.last_tool_t = -1e9
        self.cut_off = False  # muted mid-sentence: a cloud model may still act on the half it heard
        self.trace: list[dict[str, Any]] = []
        self.metrics = LiveMetrics()
        self.refs: dict[str, Found] = {}
        self.tasks: set[asyncio.Task] = set()
        self.loops: list[asyncio.Task] = []
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self.act_lock = asyncio.Lock()
        self.last_act_t: float | None = None
        self.agent_text = ""
        self.user_text = ""
        self.user_done = False
        self.heard_text = ""  # the user's last sentences, as transcribed (_heard)
        self.closed = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        await self.backend.connect(live_prompt(self.s.permissions, self.s.standing_rules()), TOOLS)
        self.metrics.started_t = self.s.clock.now()
        self.loops = [
            asyncio.create_task(self._events()),
            asyncio.create_task(self._frames()),
            asyncio.create_task(self._audio()),
        ]

    async def close(self) -> None:
        self.closed = True
        self.cancel_tools()
        # A provider disconnect initiates shutdown from the event loop task itself.
        others = [t for t in self.loops if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        await self.backend.close()

    def cancel_tools(self) -> None:
        try:
            me = asyncio.current_task()
        except RuntimeError:
            me = None
        for t in list(self.tasks):
            if t is not me:  # a `hear` that stops the running task goes on to start the next
                t.cancel()

    def hearing(self) -> bool:
        """The user is mid-sentence, or what they said is still being
        transcribed or read (local Live only; a cloud model hears by itself)."""
        return bool(getattr(self.backend, "hearing", False)) or any(
            t.get_name() == "hear" and not t.done() for t in self.tasks)

    def drop_speech(self) -> None:
        """The user pressed or typed Stop: what was said before it must not
        run after it. Not for other stops (the mouse moved, a permission is
        missing, a new request): there the user may be saying what comes next."""
        drop = getattr(self.backend, "drop_pending", None)
        if drop is not None:
            drop()

    def feed_audio(self, pcm: bytes) -> None:
        """Client mic PCM16 24 kHz. Never blocks the receive loop."""
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            self.audio_dropped = getattr(self, "audio_dropped", 0) + 1
            if self.audio_dropped % 50 == 1:
                live_log.warning("live dropped microphone audio: the audio queue is full (%d chunks)", self.audio_dropped)

    async def mute(self) -> None:
        """The user muted the microphone: a sentence cut off by it never runs."""
        while not self.audio_q.empty():
            self.audio_q.get_nowait()
        self.cut_off = self.s.clock.now() - self.last_voice_t < self.s.cfg.live_silence_ms / 1000
        try:
            await self.backend.drop_audio()
        except Exception as exc:
            self.metrics.errors.append(f"mute: {exc}"[:200])

    # ------------------------------------------------------------------- pumps
    async def _audio(self) -> None:
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            self.metrics.audio_s += len(pcm) / 2 / 24000
            if voiced(pcm):
                self.last_voice_t = self.s.clock.now()
                self.cut_off = False
            # A dropped socket (the backend reconnects by itself, or its event
            # stream ends and closes Live) must not end this loop: the mic
            # would stay deaf for the rest of the session. Try the same chunk
            # again for a moment, so no word is lost.
            for attempt in range(20):
                try:
                    await self.backend.send_audio(pcm, 24000)
                    break
                except Exception as exc:
                    if attempt == 0:
                        self._send_failed("audio", exc)
                    await asyncio.sleep(0.1)

    def _send_failed(self, what: str, exc: Exception) -> None:
        self.metrics.errors.append(f"{what}: {type(exc).__name__}: {exc}"[:200])
        del self.metrics.errors[:-50]
        live_log.info("live could not send %s: %s", what, type(exc).__name__)

    async def _send_frame(self, frame: Frame, note: str = "") -> bool:
        """send_frame, except that a failure counts as "not sent": the next
        frame tries again (see _audio)."""
        try:
            return await self.backend.send_frame(frame, note)
        except Exception as exc:
            self._send_failed("frame", exc)
            await asyncio.sleep(0.1)
            return False

    def frame_gap(self) -> float:
        """Seconds between frames right now (see __init__)."""
        now = self.s.clock.now()
        busy = now - self.last_voice_t < 1.0 or now - self.last_tool_t < self.busy_hold_s or bool(self.tasks)
        fast = 1.0 / max(0.05, self.backend.max_fps)
        return fast if busy else max(fast, self.idle_gap_s)

    async def _frames(self) -> None:
        if self.video == "continuous":
            await self._video()
        else:
            await self._changes()

    async def _video(self) -> None:
        """Continuous video: the newest whole frame every `frame_gap()`
        seconds (the backend's fps while the user talks or the agent acts,
        one frame per `idle_gap_s` otherwise), changed or not."""
        ring = self.s.ring
        # Capture may start long after Live (Private mode waits for its app
        # to open): keep waiting until it does or Live is cancelled.
        while await ring.wait_first(timeout=30) is None:
            pass
        last_sent = -1e9
        while True:
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            if f is None:
                await asyncio.sleep(0.1)
                continue
            last_sent = time.monotonic()
            if await self._send_frame(f):
                self.metrics.frames_sent += 1

    async def _changes(self) -> None:
        """Change-gated frames at <= the backend's fps (paced by activity);
        crops of small changes for backends that bill each image separately."""
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        while True:
            f = await ring.wait_for(lambda f: f.seq > last_seq, timeout=5)  # noqa: B023 (awaited at once)
            if f is None:
                f = ring.newest()
                idle = getattr(self.backend, "idle_s", 0.0)
                if f is not None and prev is not None and idle > self.keepalive_s:
                    await self._send_frame(f)  # keeps the 120 s idle timer away
                continue
            # Wait out the gap, but wake early when the user starts talking.
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            last_seq = f.seq
            try:
                with Image.open(BytesIO(f.jpeg)) as im:
                    img = im.convert("RGB")
            except Exception:
                continue
            frac, box = diff_box(prev, img)
            if box is None:
                self.metrics.frames_skipped += 1
                continue
            send, note = f, ""
            if self.backend.prefers_crops and prev is not None and frac < self.crop_below:
                send, note = self._crop(f, img, box)
                self.metrics.crops_sent += 1
            if await self._send_frame(send, note):
                self.metrics.frames_sent += 1
                last_sent = time.monotonic()
                prev = img

    def _crop(self, f: Frame, img: Image.Image, box) -> tuple[Frame, str]:
        x0, y0, x1, y1 = box
        pad = 24
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(img.width, x1 + pad), min(img.height, y1 + pad)
        buf = BytesIO()
        img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=75)
        note = f"Screen update: only the region x={x0} y={y0} w={x1 - x0} h={y1 - y0} of the {img.width}x{img.height} screen changed; this image is that region."
        return Frame(buf.getvalue(), x1 - x0, y1 - y0, f.t, seq=f.seq, meta=dict(f.meta, crop=[x0, y0, x1 - x0, y1 - y0])), note

    async def _events(self) -> None:
        try:
            await self._pump_events()
        except Exception as exc:
            # The stream broke without a "closed": nothing would be heard any
            # more, so turn Live off instead of leaving it on and deaf.
            self.metrics.errors.append(f"events: {type(exc).__name__}: {exc}"[:200])
            live_log.warning("live event stream failed: %s", type(exc).__name__)
            if self.s.live is self:
                await self.s.live_stop(disconnected=True)

    async def _pump_events(self) -> None:
        async for ev in self.backend.events():
            try:
                await self._on_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics.errors.append(f"{type(exc).__name__}: {exc}"[:200])
            if ev.kind == "closed":
                if self.s.live is self:
                    await self.s.live_stop(disconnected=True)
                return

    async def _on_event(self, ev: LiveEvent) -> None:
        s = self.s
        if ev.kind == "tool_call":
            t = asyncio.create_task(self._tool(ev), name=ev.name)
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
        elif ev.kind == "transcript_in":
            self.user_text = ev.text if ev.final or self.user_done else self.user_text + ev.text
            self.user_done = ev.final  # the next words belong to a new sentence
            self.heard_text = (self.heard_text + (" " if ev.final else "") + ev.text)[-1000:]
            self.trace.append({"t": round(s.clock.now(), 3), "user": self.user_text[-200:]})
            await s.emit("live.transcript", role="user", text=self.user_text[-400:], final=ev.final)
        elif ev.kind == "transcript_out":
            self.agent_text += ev.text
            await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=False)
        elif ev.kind == "audio_out":
            await s.emit_media(3, ev.audio)
        elif ev.kind == "activity":
            self.metrics.speech_events.append((s.clock.now(), ev.active))
            self.trace.append({"t": round(s.clock.now(), 3), "vad": "start" if ev.active else "end"})
            if ev.active:
                self.user_text = ""
                if self.backend.name == "local":
                    s.warm_soon()  # speech-to-text, the judge and the planner come next
                self.heard_text += " "
            await s.emit("live.activity", who="user", active=ev.active)
        elif ev.kind == "interrupted":
            self.metrics.interrupts += 1
            await s.emit("live.activity", who="agent", active=False, interrupted=True)
        elif ev.kind == "turn_complete":
            if self.agent_text.strip():
                self.trace.append({"t": round(s.clock.now(), 3), "agent": self.agent_text[-200:]})
                await s.emit("live.transcript", role="agent", text=self.agent_text[-400:], final=True)
            self.agent_text = ""
            self.cut_off = False
        elif ev.kind == "usage" and ev.usage:
            self.metrics.usage.add(ev.usage)
        elif ev.kind == "error":
            self.metrics.errors.append(ev.text[:200])

    # ------------------------------------------------------------------- tools
    async def _tool(self, ev: LiveEvent) -> None:
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        # Local Live's hear and hear_partial only carry sentences that ended
        # before the mute (LocalLiveBackend.drop_audio, Session.hear_partial).
        if self.cut_off and ev.name not in ("hear", "hear_partial"):
            await self._reply(ev, {"ok": False, "error": "the user muted the microphone mid-sentence: ignore it"})
            return
        handler = {"act": self.tool_act, "find": self.tool_find, "check": self.tool_check, "say": self.tool_say,
                   "task": self.tool_task, "hear": self.tool_hear, "hear_partial": self.tool_hear_partial}.get(ev.name)
        try:
            result = await handler(**ev.args) if handler else {"ok": False, "error": f"unknown tool {ev.name}"}
        except asyncio.CancelledError:
            result = {"ok": False, "error": "stopped by the user"}
            await self._reply(ev, result)
            raise
        except TypeError as exc:
            result = {"ok": False, "error": f"bad arguments: {exc}"[:200]}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        done = self.s.clock.now()
        self.last_tool_t = done
        self.metrics.tool_calls.append({"t": t0, "done_t": done, "name": ev.name, "args": ev.args, "ok": bool(result.get("ok", True))})
        self.trace.append({"t": round(t0, 3), "ms": round((done - t0) * 1000), "tool": ev.name, "args": ev.args, "result": result})
        await self._reply(ev, result)

    async def _reply(self, ev: LiveEvent, result: dict) -> None:
        try:
            await self.backend.send_tool_result(ev.call_id, ev.name, result)
        except Exception as exc:
            self.metrics.errors.append(f"tool reply: {exc}"[:200])

    def _ref(self, found: Found) -> str:
        key = f"t{len(self.refs) + 1}"
        self.refs[key] = found
        return key

    async def tool_find(self, target: str = "") -> dict:
        f = await self.resolver.find(target, wait_s=0.6)
        if f is None:
            return {"ok": True, "found": False, "target": target}
        await self.s.emit("ink.draw", shape="circle", params={"x": f.x - 14, "y": f.y - 14, "w": 28, "h": 28}, color="#4285ff", ttl_ms=900)
        return {"ok": True, "found": True, "ref": self._ref(f), "label": f.label, "via": f.via}

    async def _resolve_line(self, line: str) -> tuple[str | None, str | None]:
        """Replace @"target" / @tN with coordinates. Returns (line, error)."""
        verb = line.split(None, 1)[0].lower() if line.split() else ""
        m = None if verb in STRING_VERBS and verb != "point" else REF.search(line)  # type "ping @t1" is text, not a target
        if m:
            desc = m.group(1) or m.group(2)
            if desc:
                f = await self.resolver.find(desc)
                if f is None:
                    return None, f"could not find {desc!r} on screen"
                self._ref(f)
            else:
                f = self.refs.get(m.group(3))
                if f is None:
                    return None, f"unknown ref {m.group(3)}"
            # Re-locate just before acting: UI that moved or animated since
            # it was found is hit where it is now, not where it was.
            again = await self.resolver.relocate(f)
            if again is None:
                return None, f"{f.target or m.group(3)!r} moved or disappeared; find it again"
            if (again.x, again.y) != (f.x, f.y):
                self.metrics.relocated += 1
            f = again
            return line[: m.start()] + f"{f.x} {f.y}" + line[m.end():], None
        frame = self.s.ring.newest()
        p = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
        if isinstance(p, Rejected):
            return None, f"bad line {line!r}: {p.reason}"
        if p is None:
            return None, f"not a command: {line!r}"
        if p.verb in POINTER:
            x, y = (p.args["x"], p.args["y"]) if "x" in p.args else (p.args["x1"], p.args["y1"])
            near = any(abs(f.x - x) <= RAW_TOLERANCE_PX and abs(f.y - y) <= RAW_TOLERANCE_PX for f in self.refs.values())
            if not near:
                return None, f"{line!r}: use @\"description\" or a find ref, not raw coordinates"
        return line, None

    async def tool_act(self, lines: list[str] | str = "") -> dict:
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        done: list[str] = []
        async with self.act_lock:
            for line in lines[:12]:
                resolved, err = await self._resolve_line(line.strip())
                if err:
                    return {"ok": False, "done": done, "error": err}
                out = await self.s.live_act([resolved])
                status = out[-1] if out else "no result"
                done.append(status)
                self.last_act_t = self.s.clock.now()
                if failed(resolved or "", status):
                    return {"ok": False, "done": done, "error": status}
        return {"ok": True, "done": done}

    async def tool_check(self, question: str = "") -> dict:
        if self.last_act_t is not None:
            # look at a frame taken after the last action
            await self.s.ring.wait_for(lambda f: f.t > self.last_act_t + 0.15, timeout=1.2)
        frame = self.s.ring.newest()
        if frame is None:
            return {"ok": False, "error": "no screen frame"}
        q = Question(name="check", kind="predicate", instructions=question or "Is the task done?")
        answers = await asyncio.wait_for(self.decider.decide([q], images=[frame]), 8)
        self.metrics.decisions += 1
        p = answers[0].probability if answers else None
        if p is None:
            return {"ok": False, "error": "no answer"}
        return {"ok": True, "answer": "yes" if p >= 0.5 else "no", "probability": round(p, 2)}

    async def tool_hear(self, text: str = "") -> dict:
        """Local Live mode only (never offered to a realtime model): an
        utterance heard hands free, for the session to judge and run."""
        hear = getattr(self.s, "hear", None)
        if hear is None:
            return {"ok": False, "error": "this session cannot take spoken requests"}
        return await hear(text)

    async def tool_hear_partial(self, text: str = "", utt: int | None = None) -> dict:
        """Local Live mode only: the words of a sentence still being spoken
        (`utt` numbers the sentence, so its partials can be told apart)."""
        hear = getattr(self.s, "hear_partial", None)
        if hear is None:
            return {"ok": False, "error": "this session cannot start on partial speech"}
        return await hear(text, utt=utt)

    async def tool_say(self, text: str = "") -> dict:
        await self.s.emit("say", text=text[:300])
        return {"ok": True}

    HEARD_WAIT_S = 2.0

    async def _heard(self, text: str) -> bool:
        """Did the user say this? The transcript can arrive after the tool call."""
        want = set(words(text))
        end = time.monotonic() + self.HEARD_WAIT_S
        while len(want & set(words(self.heard_text))) < 0.7 * len(want):
            if time.monotonic() >= end:
                return False
            await asyncio.sleep(0.05)
        return True

    async def tool_task(self, op: str = "status", text: str = "") -> dict:
        s = self.s
        if op == "delegate":
            if not text.strip():
                return {"ok": False, "error": "delegate needs text"}
            rule = instructions.parse(text)
            if rule is not None and rule.kind != "show" and not await self._heard(rule.text or text):
                # The model writes this text, and it reads the screen: a page
                # must not be able to leave an instruction behind.
                return {"ok": False, "error": "not saved: I did not hear the user say that; pass their exact words"}
            if (line := await s.own_request(text)) is not None:
                return {"ok": True, "note": line}
            if await s.steer_job(text, always=True):
                if s.job is None or s.job.done():
                    return {"ok": True, "state": "stopped"}
                return {"ok": True, "task_id": s.current, "note": "added to the job that is running"}
            try:
                t = await s.start(text)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            watcher = asyncio.create_task(self._watch_delegate(t["task_id"]))
            self.tasks.add(watcher)
            watcher.add_done_callback(self.tasks.discard)
            return {"ok": True, "task_id": t["task_id"], "state": t["state"], "note": "the planner is working; you will get a note when it ends"}
        if op == "add":
            t = s.tasks.add(text)
            await s.publish_tasks()
            return {"ok": True, "task_id": t.id}
        if op == "stop":
            await s.stop()
            return {"ok": True}
        return {"ok": True, "tasks": [s.describe(t) for t in s.tasks.list()][-8:]}

    async def _watch_delegate(self, task_id: int) -> None:
        job = self.s.job
        if job is not None:
            await asyncio.gather(job, return_exceptions=True)
        d = self.s.describe(self.s.tasks.get(task_id))
        note = (d.get("notes") or [""])[-1]
        await self.backend.send_text(f"[Freefall note] Delegated task #{task_id} ended ({d['state']}): {note}"[:500])

    # ----------------------------------------------------------------- report
    def summary(self) -> dict[str, Any]:
        m = self.metrics
        mins = max(1e-6, (self.s.clock.now() - m.started_t) / 60)
        return {
            "provider": self.backend.name,
            "frames_sent": m.frames_sent,
            "frames_per_min": round(m.frames_sent / mins, 1),
            "crops_sent": m.crops_sent,
            "audio_s": round(m.audio_s, 1),
            "tool_calls": len(m.tool_calls),
            "usage": json.loads(json.dumps(m.usage.__dict__)),
            "cost_usd": round(m.usage.cost(self.backend.model), 5),
            "resolver": dict(self.resolver.stats),
            "decisions": m.decisions,
            "interrupts": m.interrupts,
            "errors": m.errors[-5:],
        }
