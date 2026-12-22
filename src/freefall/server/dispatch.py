"""Per-run bridge from the streaming planner to an acknowledging client."""

import asyncio
import logging
import math
import re
import uuid
from io import BytesIO

from PIL import Image
from ..act.quartz import DryRunBackend
from ..act.executor import Executor, ExecResult
from ..brain.loop import Brain
from ..clock import ActionTiming
from ..decide import taxonomy
from ..commands import COORD_VERBS, ELEMENT_REF_VERBS, GUIDE_VERBS, MUTATING, SHOW_VERBS, Command, describe_command, parse_line
from ..safety import send_hold, speech
from ..safety.gate import SafetyGate, Verdict
from . import bgverify
from .. import overlay_style


# An amount of money: $12.99, 12,50 €, EUR 40, 1200 yen.
_CUR = r"(?:[$€£¥₹]|\b(?:usd|eur|gbp|chf|jpy|inr|cad|aud|dollars?|euros?|pounds?|yen)\b)"
AMOUNT = re.compile(rf"{_CUR}\s*\d[\d.,]*|\d[\d.,]*\s*{_CUR}", re.I)


def target(cmd, frame):
    if cmd.verb in ELEMENT_REF_VERBS:
        el = cmd.args["element"]
        return dict(x=el["x"] + el["w"] // 2, y=el["y"] + el["h"] // 2, display=frame.meta.get("display", 0))
    if cmd.verb not in COORD_VERBS:
        return None
    a = cmd.args
    return dict(
        x=a.get("x", a.get("x1")),
        y=a.get("y", a.get("y1")),
        display=frame.meta.get("display", 0),
    )


def stale(cmd, frame, latest, now):
    if cmd.verb in ELEMENT_REF_VERBS:
        return False  # the client re-reads the element itself before acting
    point = target(cmd, frame)
    if not point or latest is frame or now - frame.t <= 1.5:
        return False
    if (frame.width, frame.height, frame.meta.get("display")) != (
        latest.width,
        latest.height,
        latest.meta.get("display"),
    ):
        return True
    if frame.jpeg == latest.jpeg:
        return False
    x, y = point["x"], point["y"]
    u, v = cmd.args.get("x2", x), cmd.args.get("y2", y)
    box = (min(x, u) - 8, min(y, v) - 8, max(x, u) + 9, max(y, v) + 9)

    def pixels(f):
        # Decode at 1/4 scale (JPEG DCT scaling, 16x fewer pixels) and
        # compare the box there: enough to see the target move or change.
        with Image.open(BytesIO(f.jpeg)) as im:
            im.draft("RGB", (max(1, f.width // 4), max(1, f.height // 4)))
            sx, sy = im.size[0] / f.width, im.size[1] / f.height
            return im.crop((int(box[0] * sx), int(box[1] * sy), math.ceil(box[2] * sx), math.ceil(box[3] * sy))).tobytes()

    return pixels(frame) != pixels(latest)


async def changed_after_seq(ring, seq, timeout):
    """A changed frame newer than frame `seq`, or None after `timeout` s."""
    return await ring.wait_for(lambda f: f.changed and f.seq > seq, timeout)


# Client errors that end the task: a mode or permission it does not have, or a
# stop. Everything else (no such app, an element that is gone or takes no
# focus, another window in the way, no answer in time) goes back to the
# planner, which looks again and picks another step; nothing is re-sent here.
FATAL_ERRORS = re.compile(
    r"dry_run_only|guide_mode|mode_unavailable|stopped by|no permission|not permitted"
    r"|bad_command: (?:stopped|drive needs consent|mode )", re.I)


ack_log = logging.getLogger("freefall.live")

HELD_SEND = "you asked not to send yet"


class WireGate(SafetyGate):
    def __init__(self, session, decider):
        self.s = session
        cfg = session.cfg
        live = session.mode != "dry-run"
        super().__init__(
            decider,
            live=live,
            confirm=self.ask,
            review=self.pause_for_review,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            # risk_check = "off" only applies to dry runs. In background and
            # drive mode, sends, deletes, purchases, payments and credentials
            # are always risk-checked, whatever the config file says; they ask
            # first unless the user turned confirmations off in the app.
            mode=cfg.risk_check if not live else "mutating",
            remote=getattr(cfg, "risk_remote", "flagged"),
            confirmations=getattr(session, "confirmations", True),
            # Full access: deleting a file the AI made this session is not
            # a hard deny (SafetyGate.full_access). Only a client on this
            # machine: otherwise this process cannot see what existed.
            full_access=getattr(session, "permissions", None) == "full_access",
            created=getattr(session, "created_paths", None),
            local_files=getattr(session, "same_machine", False),
            blocked_apps=getattr(cfg, "blocked_apps", None),
            allowed_apps=getattr(cfg, "allowed_apps", None),
        )

        self.held = session.held
        self.cancelled = False  # the user cancelled a step in the review pause

    def target_name(self) -> str:
        """The app the input goes to, as the client named it ("" if unknown)."""
        s = self.s
        for name in (s.target_app if not s.local else None, s.state.get("frontmost_app")):
            if isinstance(name, str) and name.strip() and name.strip().lower() != "unknown":
                return name.strip()
        return ""

    def kinds(self, cmd) -> list[str]:
        """What kind of irreversible step this may be (decide/taxonomy.py),
        from the line, its element and the task."""
        task = self.s.tasks.active() if getattr(self.s, "tasks", None) else None
        b = getattr(self.s, "job_brain", None)  # knows what was added to the task since
        return taxonomy.kinds(" ".join([describe_command(cmd), getattr(task, "title", "") or "",
                                        str(getattr(b, "task", "") or ""), str(getattr(b, "gate_extra", "") or "")]))

    def summary(self, cmd) -> str:
        """`click 400 300 in Mail (sends a message or posts; held: shift)`:
        the step, the app it reaches and why it asks."""
        app = self.target_name()
        notes = self.kinds(cmd) + (["held: " + ", ".join(sorted(self.held))] if self.held else [])
        return describe_command(cmd) + (f" in {app}" if app else "") + (f" ({'; '.join(notes)})" if notes else "")

    COST_CHARS = 200

    def cost_said(self, cmd) -> str:
        """The planner's latest line that names an amount, when this step
        pays: the card then shows the cost next to the step. The planner read
        it off the screen, so it is quoted, on one line, and the card says to
        check it. A long line keeps every amount in it."""
        if "pays or buys" not in self.kinds(cmd):
            return ""
        for said in reversed(getattr(getattr(self.s, "job_brain", None), "said", None) or []):
            line = " ".join(speech.check(str(said)).text.split()).replace('"', "'")
            if not (found := [m.group(0).strip() for m in AMOUNT.finditer(line)]):
                continue
            if len(line) > self.COST_CHARS:
                line = line[:self.COST_CHARS // 2].rstrip() + "… Amounts: " + ", ".join(dict.fromkeys(found))
            return f'. Freefall read (check the page): "{line[:2 * self.COST_CHARS]}"'
        return ""

    CARD_S = 180  # an approval card waits this long; unanswered, the step does not run

    async def ask(self, cmd, verdict):
        s = self.s
        key = uuid.uuid4().hex
        await s.label("Waiting for you")
        t0 = s.clock.now()
        s.extend_deadline(self.CARD_S)  # reading the card is not the task's time
        s.card_sends = set(self.kinds(cmd)) == {"sends a message or posts"} or (
            verdict is not None and set(verdict.kinds) == {"sends a message or posts"})
        s.card = key  # a typed or spoken answer finds it here (Session.answer_card)
        try:
            approved = await s.request(
                key,
                "confirm.request",
                self.CARD_S,
                confirm_id=key,
                cmd_id=s.cmd_id,
                summary=self.summary(cmd) + self.cost_said(cmd),
                app=self.target_name(),
                kinds=self.kinds(cmd),
                countdown_s=self.CARD_S,
            )
        except asyncio.CancelledError:
            s.hold_sends()  # "stop" while it asked
            raise
        finally:
            s.card = None
            s.extend_deadline(-self.CARD_S)
            waited = s.clock.now() - t0
            if hasattr(s.job_brain, "pause_waited"):
                s.job_brain.pause_waited(waited)
            else:
                s.extend_deadline(waited)  # an instant command: no planner keeps its time
        await s.label("Working")
        if "sends a message or posts" in self.kinds(cmd) or (verdict is not None and verdict.reason == HELD_SEND):
            if approved is True:
                s.send_released = True  # this yes was for this step: the next task starts without the hold
            elif getattr(s, "withdrawn", "") != s.cmd_id:  # else withdraw() did, and "send it" may have ended it since
                s.hold_sends()
        return approved is True

    def acts_on(self, cmd) -> dict | None:
        """The element a step acts on, None when that is not known."""
        if (el := cmd.args.get("element")) is not None:
            return el
        if cmd.verb not in ("click", "double"):
            return None
        frame = self.s.ring.newest()
        table = self.s.elements.for_frame(frame.width, frame.height) if frame is not None else None
        return None if table is None else send_hold.element_at(list(table.elements.values()), cmd.args["x"], cmd.args["y"])

    def held_send(self, cmd) -> bool:
        """The user held a send and this step could send it some other way."""
        s = self.s
        if not self.live or not s.send_hold:
            return False
        app = self.target_name()
        if s.send_hold_app and app and app != s.send_hold_app:
            return False  # a known send elsewhere still asks (pause_for_review)
        table = s.elements.latest
        mail = table is not None and send_hold.composes_mail(list(table.elements.values()))
        return send_hold.could_send(cmd, self.acts_on(cmd), finding=s.finding, mail=mail)

    def advice(self, cmd) -> str:
        """While a send is held, text with a line break is not worth a card:
        the planner writes it without one."""
        if cmd.verb not in ("type", "el_type") or not self.held_send(cmd):
            return ""
        return ("the user asked not to send yet, and in many apps a line break sends. Write the text without line breaks "
                "(one paragraph, none at the end), or type each paragraph and write press shift+return between them.")

    HOLD_S = 8.0  # a correction still being said holds the step this long at most

    async def pause_for_review(self, cmd, verdict):
        """Full access, a send or a delete of its own: say it, then wait a
        few seconds before it runs (Skydive's review pause). Not a question:
        it goes ahead unless the user cancels. Stop, Esc twice and moving the
        mouse stop the task (the step never runs); "wait", "no" or a correction,
        typed or spoken, cancels just this step and the task goes on. The line
        never says "stop": hands free, Freefall would hear its own voice."""
        s = self.s
        if s.send_hold:
            return await self.ask(cmd, verdict)
        secs = float(getattr(s.cfg, "review_pause_s", 0) or 0)
        if secs <= 0:
            return True
        what = "Sending" if "sends a message or posts" in verdict.kinds else "Deleting"
        n = max(1, round(secs))
        cancel = asyncio.get_running_loop().create_future()
        s.review_cancel = cancel
        s.review_t = s.clock.now()
        try:
            await s.label(f"{what} in {n} s")
            await s.emit("say", text=f"{what} in {n} second{'s' if n != 1 else ''}.")
            wait, over = secs, None
            while True:
                try:
                    go = await asyncio.wait_for(asyncio.shield(cancel), wait)
                    break
                except TimeoutError:
                    if cancel.done() or (s.held_t is None and not s.user_talking()):
                        go = cancel.result() if cancel.done() else True
                        break
                    over = s.clock.now() if over is None else over
                    if s.clock.now() - over > self.HOLD_S:
                        go = False  # the sentence never ended: when unsure, do not send
                        break
                    wait = 0.05
        except asyncio.CancelledError:
            s.hold_sends()  # "stop" while it counted down
            raise
        finally:
            s.review_cancel = s.held_t = None
            if not cancel.done():
                cancel.cancel()
        s.sent = go is True and what == "Sending"
        if not go:
            s.withdrawn = s.cmd_id
            if go is False:  # None: corrected, and steer_job says so
                self.cancelled = True
                s.hold_sends()
                await s.emit("say", text="Okay, I won't.")
        await s.label("Working")
        return bool(go)

    async def finalize(self, cmd, v):
        # The plan check runs before the event, so the app shows a plan block.
        v = self.planned_verdict(cmd, v)
        s = self.s
        if v.review and set(v.kinds) <= {"sends a message or posts"} and send_hold.only_fills(cmd, self.acts_on(cmd)):
            v.review = False  # writing the post is not posting it
        if v.action == "allow" and not v.review and self.held_send(cmd):
            v = Verdict("confirm", HELD_SEND, v.risk, v.decision_ms, v.backend, ("sends a message or posts",))
        await s.emit(
            "computer.safety.finished",
            cmd_id=s.cmd_id,
            outcome="block" if v.action == "deny" else v.action,
            risk=v.risk,
            reason=v.reason,
        )
        v = await self.settle(cmd, v)
        if v.action == "deny" and getattr(s, "withdrawn", "") == s.cmd_id and not self.cancelled:
            v.reason = "not run: the user changed the task first"
        # The sink may repeat a press that changed nothing (bgverify): only
        # one this verdict allowed outright.
        self.s.last_verdict = v
        if v.action != "deny":
            s.finding = send_hold.finds(cmd, self.acts_on(cmd), s.finding)
        self.s.last_gate = self
        return v


# How long a callout stays up (the client fades it at the end). With
# `notes_stay` (the default) it stays until it is cleared: by asking, by Esc,
# or by the X on the note, or until the app sees that the window under it
# scrolled, moved or went behind another (MarkWatch). The hour is only a
# backstop for a forgotten note.
# Otherwise: long enough to read a sentence while doing the step.
CALLOUT_STAY_MS = 3_600_000
CALLOUT_TTL_MS = 12_000
MARK_TTL_MS = 6_000  # points and shapes the app draws itself (BuddyModel.guideInkSeconds)


def callout_ttl_ms(cfg) -> int:
    return CALLOUT_STAY_MS if getattr(cfg, "notes_stay", True) else CALLOUT_TTL_MS


class DryRunOnly(ValueError):
    """A scripted (fake:) planner asked to act outside dry-run."""

    MESSAGE = ("The Demo model is scripted and runs in dry-run only. "
               "Switch to Dry-run, or pick a real model for Background or Drive.")

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)


SCRIPTED_VENDORS = {"fake"}


def scripted(spec: str | None) -> bool:
    """True for providers that replay a fixed script instead of looking at the screen."""
    return (spec or "").partition(":")[0].strip().lower() in SCRIPTED_VENDORS


class WireSink(Executor):
    def __init__(self, session, scripted=False):
        super().__init__(DryRunBackend(), session.clock)
        self.s = session
        # Set when a scripted planner drives this sink: its lines never leave dry-run.
        self.scripted = scripted

    async def execute(self, cmd, frame):
        s = self.s
        if self.scripted and not s.scripted_ok(s.mode):
            return ExecResult(cmd, error="dry_run_only")
        if s.mode == "guide" and cmd.verb not in GUIDE_VERBS:
            # The brain refuses these first; this holds even if a caller skips it.
            return ExecResult(cmd, error="guide_mode: Guide never acts")
        if cmd.verb == "say":
            await s.emit("say", text=cmd.args["text"])
        if cmd.verb in ("task", "note"):
            await s.publish_tasks()
        if cmd.verb == "callout":
            # Drawn by the brain, not run by the client: a text box next to
            # X Y on the overlay (ClientSession.ink, shape "callout").
            if frame is not None and stale(cmd, frame, s.ring.newest(), s.clock.now()):
                return ExecResult(cmd, error="stale_target")  # the screen moved under it
            a = cmd.args
            # The user's style ("make your notes bigger") unless the line names its own.
            look = overlay_style.callout_options(cmd.raw, a, s.overlay_style) \
                if getattr(s, "overlay_style", None) else {"size": a["size"], "color": a["color"]}
            await s.emit("ink.draw", shape="callout",
                         params={"x": a["x"], "y": a["y"], "w": 1, "h": 1, "text": a["text"],
                                 "size": look["size"], "side": a["side"]},
                         color=look["color"], ttl_ms=callout_ttl_ms(getattr(s, "cfg", None)))
            return ExecResult(cmd, posted_t=s.clock.now())
        if cmd.verb in ("draw", "panel"):
            # Drawn by the brain, like a callout.
            if cmd.verb == "draw" and frame is not None and stale(cmd, frame, s.ring.newest(), s.clock.now()):
                return ExecResult(cmd, error="stale_target")
            keys, shape = (("x", "y", "points"), "path") if cmd.verb == "draw" else (("title", "text", "side"), "panel")
            await s.emit("ink.draw", shape=shape, params={k: cmd.args[k] for k in keys},
                         color=cmd.args["color"], ttl_ms=callout_ttl_ms(getattr(s, "cfg", None)))
            return ExecResult(cmd, posted_t=s.clock.now())
        if s.local:
            res = await super().execute(cmd, frame)
            if cmd.verb == "scroll" and res.error is None:
                s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
            return res
        s.validate_mode(s.mode)
        if stale(cmd, frame, s.ring.newest(), s.clock.now()):
            return ExecResult(cmd, error="stale_target")
        if cmd.verb == "inspect":
            await s.emit(
                "ink.draw", shape="rect", params=cmd.args, color="#4285ff", ttl_ms=1200
            )
        item = dict(
            cmd_id=s.cmd_id,
            line=cmd.raw,
            seq=frame.seq,
            frame_seq=frame.seq,
            mode=s.mode,
        )
        if point := target(cmd, frame):
            item["target"] = point
        if cmd.verb in ELEMENT_REF_VERBS:
            if cmd.args.get("table") is None:
                return ExecResult(cmd, error="no element table")
            # The client resolves #N in this table and re-reads the element.
            item["element"] = dict(table=cmd.args["table"], n=cmd.args["el"])
        await s.label("Working")
        sent = s.ring.seq  # a change from the action can arrive before its acknowledgement
        t0 = s.clock.now()
        reply = await s.request(s.cmd_id, "computer.commands", 30, cmds=[item])
        latency_ms = round((s.clock.now() - t0) * 1000, 1)
        via = bgverify.via_of(reply)
        info = {"tier": via or "client", "latency_ms": latency_ms}
        if not reply or reply.get("ok") is not True:
            error = (reply or {}).get("error") or "no acknowledgement"
            ack_log.info("task %s: %s via %s failed: %s (%.0f ms)", s.current, cmd.verb, via or "client",
                         str(error).split(":")[0][:60], latency_ms)
            self.count("error", via=via, error=error)
            return ExecResult(cmd, error=error, exec=dict(info, outcome="error", verified=False))
        outcome, error = await self.verify(cmd, item, reply, via, sent, frame)
        # The verb and how the client acted, never the typed text or target.
        ack_log.info("task %s: %s via %s -> %s (%.0f ms)", s.current, cmd.verb, via or "client", outcome, latency_ms)
        self.count(outcome, via=via, error=error)
        info.update(outcome=outcome, verified=(True if outcome in ("ok", "retried_ok") and self.verifies(via) else
                                               False if outcome in ("no_change", "error") else None))
        if outcome in ("retried_ok", "error") and self.verifies(via):
            info["fallback"] = "the accessibility press changed nothing; retried as events"
        if error:
            return ExecResult(cmd, error=error, exec=info)
        if cmd.verb in MUTATING:
            s.acted.append((s.clock.now(), cmd.verb, cmd.raw))
        if cmd.verb in SHOW_VERBS:  # drawn by the client: no ink.draw event to see
            s.track_ink(cmd.verb, CALLOUT_STAY_MS if getattr(s.cfg, "notes_stay", True) else MARK_TTL_MS)
        if cmd.verb == "scroll":  # "again" / "a little more" repeat it (instant.py)
            s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
        # no_change is not a failure (it may have worked invisibly), but the
        # planner should look before relying on it.
        note = "acknowledged, but the screen did not change; check that it worked" if outcome == "no_change" else None
        if cmd.verb == "open" and bgverify.opened_behind(reply):
            note = ("opened, but macOS did not bring it to the front: another app still is. Do not type yet; "
                    "click its window or open it again")
        return ExecResult(cmd, posted_t=s.clock.now(), note=note, exec=info)

    def verifies(self, via) -> bool:
        """Whether verify() checks this result for a screen change."""
        s = self.s
        return (s.mode == "background" and via in bgverify.VERIFY_VIA and getattr(s.cfg, "bg_verify", True)
                and s.ring.newest() is not None)

    async def verify(self, cmd, item, reply, via, sent=None, frame=None):
        """Background mode: after an AX press, wait for the screen to change.
        Returns (stats outcome, error for the model or None)."""
        s = self.s
        cfg = s.cfg
        if not self.verifies(via):
            return "ok", None
        # By frame sequence, not clock time (Windows' clock ticks in ~15 ms steps).
        since = s.ring.seq if sent is None else sent
        wait = float(getattr(cfg, "bg_verify_s", 0.8))
        if await changed_after_seq(s.ring, since, wait):
            return "ok", None
        if not bgverify.retry_allowed(getattr(s, "last_verdict", None), getattr(s, "last_gate", None), cmd, reply):
            # Never repeated: it may have worked without a visible change.
            return "no_change", None
        if bgverify.EVENTS_ONLY not in getattr(s, "capabilities", set()):
            return "no_change", None  # an older client would run the AX press again
        if frame is not None and stale(cmd, frame, s.ring.newest(), s.clock.now()):
            return "no_change", None  # the target moved: the same point may be another control
        # Once more as events to the app's process, under a new command id.
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        await s.emit("computer.safety.started", cmd_id=s.cmd_id)
        await s.emit("computer.safety.finished", cmd_id=s.cmd_id, outcome="allow", risk=None,
                     reason="retry as a click: the accessibility press changed nothing")
        # The original frame binding stays: the client maps the point with it
        # and refuses the retry as stale when the app moved since.
        retry = dict(item, cmd_id=s.cmd_id, events_only=True)
        resent = s.ring.seq
        again = await s.request(s.cmd_id, "computer.commands", 30, cmds=[retry])
        if not again or again.get("ok") is not True:
            return "error", (again or {}).get("error") or "no acknowledgement"
        if await changed_after_seq(s.ring, resent, wait):
            return "retried_ok", None
        return "no_change", None

    def count(self, outcome, via="", error=None):
        """Per-app background stats (bgverify.BackgroundStats): background
        mode, and only results that say how the client acted (`via`)."""
        s = self.s
        stats = getattr(s, "bg_stats", None)
        if stats is None or s.mode != "background" or not via:
            return
        # Only under the app the client acted on: without a target app (whole
        # screen) the click may reach another window than the frontmost app's.
        stats.record(s.target_app or None, outcome, via=via, error=error)


class SessionBrain(Brain):
    executor: WireSink  # always a WireSink here: it carries the session (.s)

    def pause_waited(self, seconds):
        super().pause_waited(seconds)
        self.executor.s.extend_deadline(seconds)

    def frontmost_app(self):
        """The client's last report (client.state); None in Private mode when
        another app is in front, or before the first report."""
        name = self.executor.s.state.get("frontmost_app")
        return name if isinstance(name, str) else None

    def target_app(self):
        s = self.executor.s
        return s.target_app if isinstance(s.target_app, str) and not s.local else None

    async def _dispatch(self, cmd, timing, frame, assessment=None):
        if cmd.verb == "point" or self.refuses(cmd):
            # Not sent to the client: the pointer lane returns lines, and each
            # one comes back through this method (cmd id, gate, client ack).
            # Guide mode refuses acting lines before they get a command id.
            return await Brain._dispatch(self, cmd, timing, frame, assessment)
        s = self.executor.s
        if self.interrupted.is_set() or self.killswitch.stopped:
            if assessment:
                assessment.cancel()
            return
        if not s.local:
            self.executor.held.keys = list(s.state.get("held", []))
        if timing.line_start_t is not None and timing.line_done_t is not None:
            s.mark("first_token", at=timing.line_start_t)
            s.mark("first_line", at=timing.line_done_t)
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        await s.emit("computer.safety.started", cmd_id=s.cmd_id)
        await super()._dispatch(cmd, timing, frame, assessment)
        timing.extra["cmd_id"] = s.cmd_id
        await self.report(timing)
        error = timing.extra.get("error")
        verdict = timing.extra.get("verdict")
        if verdict == "skip" or (verdict == "deny" and s.withdrawn == s.cmd_id):
            # The user corrected the task or cancelled just this step: the
            # rest of the turn was planned with it, so look again and go on.
            await s.emit("computer.safety.finished", cmd_id=s.cmd_id, outcome="block", risk=None,
                         reason=timing.extra.get("reason", "the user changed the task"))
            self._done_summary = None
            if not self.interrupted.is_set():
                self.feedback.append(f"The user cancelled {cmd.as_written} before it ran. Do not do it another way; go "
                                     "on with the rest of the task, or ask what they want.")
            self.interrupt("step withdrawn")
            return
        if timing.extra.get("recoverable") and not error:
            # The repeat breaker: refused without the gate, so close the
            # safety step the client saw start, and keep the run going.
            await s.emit("computer.safety.finished", cmd_id=s.cmd_id, outcome="block", risk=None,
                         reason=timing.extra.get("reason", ""))
            return
        if error or timing.extra.get("verdict") == "deny":
            self._done_summary = None
            self.interrupt("command rejected")
            if error == "no acknowledgement":
                self.feedback.append(f"{cmd.as_written} may have run anyway: look before doing it again.")
            if error and error != "stale_target" and not FATAL_ERRORS.match(error):
                return
            if error == "stale_target":
                if not await s.ring.wait_for(lambda f: f.seq > frame.seq, 5):
                    self.killswitch.trigger("no fresh frame")
            else:
                self.killswitch.trigger("command failed or denied")

    async def report(self, timing):
        c = timing.clocks()
        await self.executor.s.emit(
            "clock.report",
            cmd_id=timing.extra["cmd_id"],
            obs=c["observation"],
            net=c["transport"],
            inf=c["inference"],
            line=c["line"],
            disp=c["dispatch"],
            app=c["app_response"],
            fb=c["feedback"],
        )

    async def report_updates(self):
        """Re-send clocks that gained app response or feedback since."""
        for t in self.timings:
            if t.app_response_t is not None and t.extra.get("reported") != (
                t.app_response_t,
                t.feedback_t,
            ):
                await self.report(t)
                t.extra["reported"] = (t.app_response_t, t.feedback_t)

    def _turn_request(self, turn, frames, frame, table):
        request = super()._turn_request(turn, frames, frame, table)
        self.executor.s.mark("planner_request")
        return request

    async def _turn(self, turn):
        result = await super()._turn(turn)
        await self.report_updates()
        return result

    async def run(self, task):
        result = await super().run(task)
        await self.report_updates()
        return result

    async def raw(self, lines):
        frame = self.ring.newest()
        if not frame or not lines:
            raise ValueError("need a frame and at least one command")
        table = self.elements.for_frame(frame.width, frame.height) if self.elements else None
        parsed = [
            parse_line(line, width=frame.width, height=frame.height, elements=table)
            for line in lines
        ]
        if any(
            not isinstance(c, Command) or "\n" in line or "\r" in line
            for c, line in zip(parsed, lines)
        ):
            raise ValueError("invalid command batch")
        commands = [c for c in parsed if isinstance(c, Command)]  # all of them, checked above
        self.task = "Direct commands"
        for i, cmd in enumerate(commands, 1):
            t = self.clock.now()
            await self._dispatch(
                cmd, ActionTiming(1, i, cmd.raw, frame.t, t, t, t, t), frame
            )
            if self.timings:
                self._log("timing", **self.timings[-1].to_dict())  # direct steps get a run-log line too
            if self.interrupted.is_set() or self.timings[-1].extra["verdict"] == "deny":
                break
        return self.confirmed
