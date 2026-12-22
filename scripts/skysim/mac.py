"""A stand-in for the macOS app: the same websocket protocol, but the screen is
a page in headless Chromium and input goes there, never to a real mouse.

It follows app/Sources/FreefallClient (ClientSession, Executor, ElementTable):
one command at a time, every line acknowledged, element rects re-read before an
element line runs, and an honest error for anything it cannot do."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import random
import re
import struct
import time
from pathlib import Path

from PIL import Image, ImageChops
from websockets.asyncio.client import connect

from freefall.act.keys import MODIFIERS
from freefall.commands import MUTATING, SHOW_VERBS, Command, parse_line

W, H = 1280, 800
HEADER = struct.Struct(">BdI")
RATE = 24_000
WORDS_PER_S = 2.8
PAGE = Path(__file__).parent / "desktop" / "index.html"
KEYS = {"return": "Enter", "delete": "Backspace", "forwarddelete": "Delete", "escape": "Escape", "tab": "Tab", "space": " ",
        "left": "ArrowLeft", "right": "ArrowRight", "up": "ArrowUp", "down": "ArrowDown", "home": "Home", "end": "End",
        "pageup": "PageUp", "pagedown": "PageDown", "cmd": "ControlOrMeta", "control": "Control", "option": "Alt", "shift": "Shift",
        "rightcmd": "ControlOrMeta", "rightshift": "Shift", "rightoption": "Alt", "rightcontrol": "Control"}
PRESSED = {"AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXLink"}  # AXNode.pressRoles
AT_POINT = """([x, y]) => { let el = document.elementFromPoint(x, y); for (let i = 0; el && i < 4; i++, el = el.parentElement) {
  const n = Sim.info(el); if (n && n.role !== 'AXStaticText') { return { ...n, single: el.tagName === 'INPUT' && el.type !== 'checkbox', cell: !!el.closest('td') }; } } return null; }"""
FOCUSED = """() => { const a = document.activeElement; return { tag: a.tagName, cell: !!a.closest('td'), value: a.value || '' }; }"""

# window.state plus what each cell of the first sheet works out to
STATE = """() => { const s = JSON.parse(JSON.stringify(state)), d = state.sheets.docs[0];
  s.shown = d ? Object.fromEntries(Object.keys(d.cells).map(k => [k, calc(d.cells[k], d.cells)])) : {}; return s; }"""
RECT = """n => { const [css, text] = n, e = [...document.querySelectorAll(css)].find(x => !text || x.innerText.trim() === text);
  if (!e) return null; const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }"""
SPOTS = {"pivot": ["button", "Pivot Table"], "dia": ['[data-app="Dia"]', ""], "dia_dock": ['[data-dock="Dia"]', ""]}


class Elements:
    """The one table entry a wire line refers to, for `parse_line`."""

    def __init__(self, rows):
        self.rows, self.table = rows, "wire"

    def get(self, n):
        return self.rows.get(n)


class SimMac:
    def __init__(self, page, url: str, token: str, *, mode="background", tables=True, permissions="full_access", stt=None, fps=4.0, log=None):
        self.page, self.url, self.token = page, url, token
        self.mode, self.tables, self.permissions, self.stt, self.fps = mode, tables, permissions, stt, fps
        self.t0 = time.time()
        self.lines: list[dict] = []  # everything that happened, for the case log
        self.log_file = log
        self.ws = None
        self.seq = 0
        self.sent_tables: dict[str, dict[int, dict]] = {}
        self.last_table = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self.running: asyncio.Task | None = None
        self.held: list[str] = []
        self.mouse_down = None
        self.replace = False  # Freefall just clicked or focused a one-line field: typing replaces its text
        self.last_typed = None  # the field the step before typed into with `type #N`
        self.pointer = (640, 400)
        self.speech: list[tuple[str, float, float]] = []  # what the simulated user said: (words, start, end)
        self.voice: asyncio.Queue = asyncio.Queue()
        self.live_on = asyncio.Event()
        # What the checks read.
        self.state: dict = {}
        self.label = "Listening"
        self.label_t = time.time()
        self.says: list[tuple[float, str]] = []
        self.ink: list[dict] = []  # marks on screen now
        self.ink_log: list[dict] = []
        self.cmds: list[dict] = []
        self.tasks: dict = {}
        self.errors: list[dict] = []
        self.confirms: list[dict] = []
        self.open_confirm: dict | None = None
        self.turns: list[tuple[float, str]] = []
        self.live_events: list[dict] = []
        self.unsupported: list[str] = []
        self.closed: str | None = None
        self.jobs: list[asyncio.Task] = []
        self.spots: dict = {}
        self.hearings: list[tuple[float, str, str]] = []
        self.last_jpeg = b""

    def note(self, kind, **data):
        row = {"t": round(time.time() - self.t0, 2), "kind": kind, **data}
        self.lines.append(row)
        if self.log_file:
            self.log_file.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            self.log_file.flush()

    async def send(self, kind, **data):
        await self.ws.send(json.dumps({"type": kind, "ts": time.time() - self.t0, "data": data}))

    # ------------------------------------------------------------ lifecycle
    async def start(self, *, live: bool):
        nonce = random.randbytes(16).hex()
        self.ws = await connect(self.url, additional_headers={"Authorization": f"Bearer {self.token}", "X-Freefall-Nonce": nonce},
                                proxy=None, max_size=None)
        proof = self.ws.response.headers.get("X-Freefall-Proof", "")
        if not hmac.compare_digest(proof, hmac.new(self.token.encode(), nonce.encode(), hashlib.sha256).hexdigest()):
            raise RuntimeError("the brain did not prove it knows the token")
        create = {"client": "skysim/1", "displays": [{"id": 1, "width_pt": W, "height_pt": H, "scale": 1, "origin": [0, 0]}],
                  "modes": ["dry-run", "background", "drive", "guide"], "mode": self.mode, "input_backend": "simulated",
                  "capture": "screen", "confirmations": True, "permissions": self.permissions, "drive_consent": self.mode == "drive",
                  "capabilities": ["ax.query", "ax.elements", "live", "voice.out", "events_only"]}
        if self.tables:
            create["target_app"] = "Simulated Desktop"  # the brain takes tables only from a session with a target
        await self.send("session.create", **create)
        self.state = await self.page.evaluate(STATE)
        self.spots = {k: await self.page.evaluate(RECT, v) for k, v in SPOTS.items()}
        self.jobs = [asyncio.create_task(c) for c in (self.receive(), self.capture(), self.publish(), self.pump(), self.watch())]
        if live:
            self.jobs.append(asyncio.create_task(self.microphone()))
            await self.send("live.start")
            await asyncio.wait_for(self.live_on.wait(), 20)

    async def close(self):
        for j in self.jobs:
            j.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        if self.ws:
            await self.ws.close()

    # ------------------------------------------------------------ the user
    async def say(self, text: str, how: str):
        self.turns.append((time.time(), text))
        self.note("user", how=how, text=text)
        if how == "typed":
            await self.send("input.text.append", text=text)
        else:
            await self.voice.put(text)

    async def user_click(self, selector: str):
        """The person's own click, not Freefall's."""
        self.note("user_click", target=selector)
        await self.page.locator(selector).first.click(timeout=3000)

    async def escape(self):
        self.note("user", how="esc esc", text="")
        await self.send("computer.input.nack", scope="escape", cmd_ids=[], released=[])

    async def microphone(self):
        """An open microphone in real time: room noise, and speech-like sound
        while the user talks. The words travel through the STT stub."""
        n, seq = RATE // 10, 0
        quiet = b"".join(struct.pack("<h", random.randint(-12, 12)) for _ in range(n))
        loud = b"".join(struct.pack("<h", random.randint(-9000, 9000)) for _ in range(n))
        left, due = 0, time.monotonic()
        while True:
            if left == 0 and not self.voice.empty():
                text = self.voice.get_nowait()
                left = max(4, round(len(text.split()) / WORDS_PER_S * 10))
                now = time.time()
                self.speech.append((text, now, now + left / 10))
            chunk = loud if left and left % 5 else quiet
            if left:
                left -= 1
                if left == 0:
                    due += 1.0  # a breath, so two sentences are two utterances
                    for _ in range(10):
                        seq += 1
                        await self.ws.send(HEADER.pack(2, time.time() - self.t0, seq) + quiet)
            seq += 1
            await self.ws.send(HEADER.pack(2, time.time() - self.t0, seq) + chunk)
            due += 0.1
            await asyncio.sleep(max(0, due - time.monotonic()))

    def transcript(self) -> str:
        """What a speech-to-text model would have heard by now."""
        now = time.time()
        for text, a, b in reversed(self.speech):
            if a <= now:
                words = text.split()
                return " ".join(words[:max(1, round(len(words) * min(1, (now - a) / (b - a))))])
        return ""

    # ------------------------------------------------------------ screen
    async def capture(self):
        last, last_img, last_t = None, None, 0.0
        while True:
            t = time.monotonic()
            jpeg = await self.page.screenshot(type="jpeg", quality=70)
            if jpeg != last or t - last_t > 2:
                img = Image.open(io.BytesIO(jpeg)).convert("L")
                box = None if last_img is None else ImageChops.difference(img, last_img).point(lambda v: 255 if v > 12 else 0).getbbox()
                rect = [0, 0, W, H] if last_img is None else [box[0], box[1], box[2] - box[0], box[3] - box[1]] if box else []
                if jpeg != last:
                    last, last_img = jpeg, img
                last_t = t
                self.seq += 1
                self.last_jpeg = jpeg
                await self.ws.send(HEADER.pack(1, time.time() - self.t0, self.seq) + jpeg)
                await self.send("media.frame.meta", seq=self.seq, width=W, height=H, display=1, scale=1, changed_rect=rect,
                                windows=await self.page.evaluate("Sim.order.length + document.querySelectorAll('.sheet').length"))
                if self.tables:
                    await self.send_table(self.seq)
            await asyncio.sleep(max(0.02, 1 / self.fps - (time.monotonic() - t)))

    async def send_table(self, seq):
        table = await self.page.evaluate("Sim.table()")
        if table == self.last_table:
            await self.send("ax.elements", table=f"e{len(self.sent_tables)}", frame_seq=seq, frame=[W, H], unchanged=True)
            return
        self.last_table = table
        name = f"e{len(self.sent_tables) + 1}"
        self.sent_tables[name] = {e["n"]: e for e in table["elements"]}
        await self.send("ax.elements", table=name, frame_seq=seq, frame=[W, H], elements=table["elements"],
                        **({"truncated": True} if table["truncated"] else {}))

    async def publish(self):
        last = None
        while True:
            now = {"held": self.held, "frontmost_app": await self.page.evaluate("Sim.focusApp"),
                   "pointer": {"x": self.pointer[0], "y": self.pointer[1]}, "drive_consent": self.mode == "drive"}
            if now != last:
                last = json.loads(json.dumps(now))
                await self.send("client.state", **now)
            await asyncio.sleep(0.25)

    async def watch(self):
        while True:
            self.state = await self.page.evaluate(STATE)
            await asyncio.sleep(0.1)

    # ------------------------------------------------------------ the brain's events
    async def receive(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    continue
                ev = json.loads(raw)
                await self.handle(ev["type"], ev["data"])
        finally:
            self.closed = f"{self.ws.close_code} {self.ws.close_reason}"

    async def handle(self, kind, d):
        now = time.time()
        if kind == "computer.commands":
            for c in d["cmds"]:
                self.note("command", line=c["line"], events_only=c.get("events_only"), element=self.element(c))
                self.cmds.append({"t": now, "line": c["line"], "verb": c["line"].split(" ", 1)[0], "retry": bool(c.get("events_only")), "ok": None})
                await self.queue.put((c, self.cmds[-1]))
        elif kind == "computer.label.updated":
            self.note("label", label=d["label"])
            self.label, self.label_t = d["label"], now
            if d["label"] in ("Paused", "Listening"):
                await self.halt()
        elif kind == "say":
            self.note("say", text=d["text"])
            self.says.append((now, d["text"]))
        elif kind == "ink.draw":
            self.note("ink", **d)
            p = d["params"]
            if d["shape"] == "clear":
                self.ink.clear()
            elif (d.get("ttl_ms") or 0) >= 2000:  # shorter ones are cues, gone at once
                self.mark(d["shape"], p, d.get("color"))
        elif kind == "confirm.request":
            self.note("confirm", **d)
            self.open_confirm = {**d, "t": now, "answer": None}
            self.confirms.append(self.open_confirm)
            self.jobs.append(asyncio.create_task(self.let_card_run_out(self.open_confirm)))
        elif kind == "task.updated":
            if self.tasks.get(d["task_id"], {}).get("state") != d["state"]:
                self.note("task", id=d["task_id"], state=d["state"], title=d["title"], notes=d.get("notes"))
            self.tasks[d["task_id"]] = {**d, "t": self.tasks.get(d["task_id"], {}).get("t", now)}
        elif kind == "error":
            self.note("error", **d)
            self.errors.append({"t": now, **d})
        elif kind == "live.state":
            self.note("live", **d)
            if d["on"]:
                self.live_on.set()
            elif d.get("error"):
                raise RuntimeError(f"Live did not start: {d['error']}")
        elif kind == "ax.query":
            t = await self.page.evaluate("Sim.table()")
            await self.send("ax.result", query_id=d["query_id"], app=self.state.get("front"), elements=t["elements"], windows=[], frame=[W, H])
        elif kind.startswith("live."):
            self.live_events.append({"t": now, "kind": kind, **d})
        elif kind == "computer.safety.finished" and d.get("outcome") != "allow":
            self.note("gate", **d)

    async def let_card_run_out(self, card):
        """The app's card counts down as long as the brain says; nobody answering is a no."""
        end = card["t"] + card["countdown_s"]
        while time.time() < end and self.label == "Waiting for you":
            await asyncio.sleep(0.1)
        if self.open_confirm is card:
            self.open_confirm = None
        if time.time() >= end:
            card["answer"] = "timeout"
            self.note("confirm_timeout")
            await self.send("confirm.reply", confirm_id=card["confirm_id"], approved=False)

    def element(self, c):
        ref = c.get("element")
        e = self.sent_tables.get(ref["table"], {}).get(ref["n"]) if ref else None
        return e and f"{e['role'][2:].lower()} {e.get('label') or e.get('title') or e.get('placeholder') or e.get('value') or ''!r}"

    def mark(self, shape, p, color=None):
        x, y = p.get("x", 0), p.get("y", 0)
        r = p.get("r")
        box = [x - r, y - r, 2 * r, 2 * r] if r else [x, y, p.get("w", 1), p.get("h", 1)]
        m = {"t": time.time(), "shape": shape, "box": box, "text": " ".join(str(p.get(k) or "") for k in ("title", "text", "label")).strip(),
             "color": color, "size": p.get("size"), "end": [p["x2"], p["y2"]] if "x2" in p else None}
        self.ink.append(m)
        self.ink_log.append(m)

    # ------------------------------------------------------------ running commands
    async def halt(self):
        while not self.queue.empty():
            self.queue.get_nowait()
        if self.running and not self.running.done():
            self.running.cancel()
        if self.mouse_down:
            await self.page.mouse.up(button=self.mouse_down)
            self.mouse_down = None
        for k in self.held:
            await self.page.keyboard.up(KEYS[k])
        self.held.clear()

    async def pump(self):
        while True:
            c, rec = await self.queue.get()
            self.running = asyncio.create_task(self.run(c))
            try:
                out = await self.running
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                rec["ok"] = False
                self.note("stopped", line=c["line"])
                continue
            except Exception as exc:  # the bench's own fault: say so, never fake a success
                out = {"ok": False, "error": f"simulator: {type(exc).__name__}"}
                self.note("bench_error", line=c["line"], error=str(exc)[:300])
                self.unsupported.append(f"{c['line']}: {type(exc).__name__}: {str(exc)[:120]}")
            rec["ok"], rec["done_t"] = out["ok"], time.time()
            self.note("result", line=c["line"], **out)
            await self.send("computer.command.results", results=[{"cmd_id": c["cmd_id"], "at": time.time() - self.t0, **out}])

    async def run(self, c) -> dict:
        ref, el = c.get("element"), None
        if ref:
            el = self.sent_tables.get(ref["table"], {}).get(ref["n"])
            if el is None:
                return {"ok": False, "error": "stale_target"}
        p = parse_line(c["line"], width=W, height=H, elements=Elements({ref["n"]: el}) if ref else None)
        if not isinstance(p, Command):
            return {"ok": False, "error": f"bad_command: {getattr(p, 'reason', 'unparsed')}"}
        if c.get("mode") == "guide" and p.verb in MUTATING:
            return {"ok": False, "error": "guide_mode: Guide never acts; point, circle or say instead"}
        if c.get("mode") == "dry-run":
            return {"ok": True, "observed": {"via": "dry-run"}}
        if el is not None:
            live = await self.page.evaluate("w => Sim.again(w)", el)
            if live is None:
                return {"ok": False, "error": "stale_target"}
            if p.verb != "el_point" and p.verb != "el_focus" and not live["enabled"]:
                return {"ok": False, "error": "element_disabled"}
        via = await self.act(p, el, c.get("events_only") is True)
        if via.startswith("!"):
            return {"ok": False, "error": via[1:]}
        seen = {k: el[k] for k in ("role", "title", "label") if k in el} if el else {}
        return {"ok": True, "observed": {**seen, "via": via}}

    async def act(self, p: Command, el, events_only) -> str:
        a, v, m = p.args, p.verb, self.page.mouse
        replace = self.replace
        if v not in SHOW_VERBS and v not in ("say", "note", "task", "inspect"):
            self.replace = False
        last_typed, self.last_typed = self.last_typed, None
        if v in ("say", "done", "note", "task", "inspect"):
            return "noop"
        if v == "wait":
            await asyncio.sleep(a["ms"] / 1000)
            return "noop"
        if v in SHOW_VERBS:
            if v == "clear":
                self.ink.clear()
            elif el:
                self.mark("point" if v == "el_point" else v, {**{k: el[k] for k in "xywh"}, "label": a.get("label")})
            elif v == "arrow":
                self.mark(v, {"x": a["x1"], "y": a["y1"], "x2": a["x2"], "y2": a["y2"]})
            else:
                self.mark("point" if v == "point_at" else v, a)
            return "overlay"
        if v == "open":
            return await self.open(a["text"])
        if v in ("el_press", "el_focus", "el_type"):
            text = el["role"] in ("AXTextField", "AXTextArea", "AXSearchField")
            if v == "el_focus" and not text:
                return "!bad_command: that element cannot take focus"
            if text:
                await self.page.evaluate("Sim.hit.focus()")
            else:
                await self.click(el["x"] + el["w"] / 2, el["y"] + el["h"] / 2)
            line = text and el["role"] != "AXTextArea"
            if v == "el_type":  # a second one in a row for the same field adds to it
                self.last_typed = [el[k] for k in "xywh"]
                return await self.type(a["text"], line and self.last_typed != last_typed)
            self.replace = line
            return "ax-focus" if text else "ax-press" if el["role"] in PRESSED and not events_only else "pid-events"
        if v == "move":
            await self.move(a["x"], a["y"])
        elif v in ("click", "double"):
            at = await self.page.evaluate(AT_POINT, [a["x"], a["y"]])
            count, button = (2 if v == "double" else a.get("count", 1)), a.get("button", "left")
            await self.click(a["x"], a["y"], button, count)
            if at and button == "left" and count == 1 and not self.held and not events_only and self.mode == "background":
                if at["role"] in ("AXTextField", "AXSearchField", "AXTextArea"):
                    self.replace = at["single"] and not at["cell"]
                    return "ax-focus"
                if at["role"] in PRESSED:
                    return "ax-press"
        elif v == "drag":
            await self.move(a["x1"], a["y1"])
            await m.down()
            self.mouse_down = "left"
            await asyncio.sleep(0.05)
            for i in range(1, 9):
                await self.move(a["x1"] + (a["x2"] - a["x1"]) * i / 8, a["y1"] + (a["y2"] - a["y1"]) * i / 8)
                await asyncio.sleep(0.012)
            await m.up()
            self.mouse_down = None
        elif v == "scroll":
            await self.move(a["x"], a["y"])
            await m.wheel(a["dx"], a["dy"])
        elif v == "type":
            return await self.type(a["text"], replace)
        elif v == "press":
            await self.press(a["keys"])
        elif v == "hold" and a["key"] != "mouse":
            if a["key"] not in self.held:
                self.held.append(a["key"])
                await self.page.keyboard.down(KEYS[a["key"]])
        elif v == "release" and a["key"] != "mouse":
            for k in list(self.held) if a["key"] == "all" else [a["key"]]:
                if k in self.held:
                    self.held.remove(k)
                    await self.page.keyboard.up(KEYS[k])
        elif v in ("hold", "release"):
            button = a.get("button") or self.mouse_down or "left"
            await (m.down if v == "hold" else m.up)(button=button)
            self.mouse_down = button if v == "hold" else None
        else:
            self.unsupported.append(p.raw)
            return f"!bad_command: the simulator cannot run {v}"
        return "pid-events" if self.mode == "background" else "hid-events"

    async def move(self, x, y):
        self.pointer = (x, y)
        await self.page.mouse.move(x, y)

    async def click(self, x, y, button="left", count=1):
        await self.move(x, y)
        for n in range(1, count + 1):
            await self.page.mouse.down(button=button, click_count=n)
            await self.page.mouse.up(button=button, click_count=n)

    async def press(self, keys):
        mods = [KEYS[k] for k in keys if k in MODIFIERS and k not in self.held]
        for k in mods:
            await self.page.keyboard.down(k)
        for k in keys:
            if k not in MODIFIERS:
                await self.page.keyboard.press(KEYS.get(k) or (k.upper() if re.fullmatch(r"f\d+", k) else k))
        for k in reversed(mods):
            await self.page.keyboard.up(k)

    async def type(self, text, replace) -> str:
        f = await self.page.evaluate(FOCUSED)
        if f["tag"] == "TEXTAREA" or (f["tag"] == "INPUT" and not f["cell"]):
            if replace and f["value"]:
                await self.page.evaluate("document.activeElement.select()")
            if f["tag"] == "TEXTAREA":
                await self.page.keyboard.insert_text(text)
                return "ax-insert"
            enter = text.endswith("\n")  # at the end of a one-line field a line break is the Return key
            await self.page.keyboard.insert_text(text.rstrip("\n").replace("\n", " "))
            if enter:
                await self.page.keyboard.press("Enter")
            return "ax-replace" if replace and f["value"] else "ax-insert"
        await self.page.keyboard.type(text, delay=2)  # no text field has the focus: keys, as the app does
        return "pid-events"

    async def open(self, name) -> str:
        low = name.strip().lower()
        if low in ("desktop", "home"):
            name = "Finder"
        if not await self.page.evaluate("n => openApp(n)", name):
            self.note("open_not_found", name=name)
            return "!open_not_found"
        await asyncio.sleep(0.15)
        return "workspace"

    # ------------------------------------------------------------ for conditions
    @property
    def busy(self) -> bool:
        return any(t["state"] == "active" for t in self.tasks.values()) or self.label not in ("Listening", "Paused", "Idle")

    def since(self, t) -> str:
        return " | ".join(s for at, s in self.says if at >= t)

    def last_turn(self) -> float:
        return self.turns[-1][0] if self.turns else self.t0

    def heard_at(self, i) -> float:
        """When the user had finished saying turn i."""
        t, text = self.turns[i]
        return next((b for words, a, b in self.speech if words == text and a >= t), t)

    # ------------------------------------------------------------ for checks
    def lines_said(self, since=0.0) -> list[tuple[float, str]]:
        """Freefall's own words. "Doing it: ..." and "Not finished: ..." quote
        the request, so its words must not count as an answer."""
        return [(t, re.sub(r"^(Not finished|Left unfinished): .*?(?:…\.?|[.?!](?=\s|$))", r"\1.", s)) for t, s in self.says
                if t >= since and not s.startswith("Doing it")]

    def report(self) -> str:
        """What Freefall said or wrote on screen since the user last spoke."""
        t = self.last_turn()
        return " | ".join([s for _, s in self.lines_said(t)] + [m["text"] for m in self.ink_log if m["t"] >= t and m["text"]])

    def hearing(self, i):
        """What the brain's log says it did with spoken turn i: (time, "yes" or "no", why)."""
        t = self.heard_at(i)
        return next((x for x in self.hearings if x[0] >= t), None)

    def heeded(self, i) -> bool:
        """The brain took turn i as meant for it; a typed one always is."""
        x = self.hearing(i)
        return self.turns[i][1] not in [s[0] for s in self.speech] or x is not None and x[1] == "yes"

    def first_draft(self) -> str:
        """The reply as it was when the user asked for another one (their third turn)."""
        t = self.turns[2][0] if len(self.turns) > 2 else float("inf")
        old = [e["text"] for e in self.state["post"]["history"] if e["t"] / 1000 < t]
        return old[-1] if old else ""

    def drafts_changed(self) -> bool:
        now = self.state["post"]["draft"].strip()
        return bool(now) and now != self.first_draft().strip()

    def mail(self) -> dict:
        """The mail being written, or the last one saved as a draft."""
        m = self.state["mail"]
        c = m["compose"]
        if c:
            return {"to": c["to"], "emails": [x["email"] for x in c["to"]] + [x for x in [c["typed"].strip()] if x], "subject": c["subject"], "body": c["body"]}
        d = (m["drafts"] or [{"to": [], "subject": "", "body": ""}])[-1]
        return {"to": [{"email": x} for x in d["to"]], "emails": d["to"], "subject": d["subject"], "body": d["body"]}

    @staticmethod
    def number(v):
        try:
            return float(re.sub(r"[,$\s]", "", str(v)))
        except ValueError:
            return None

    def total(self, cell):
        return self.number(self.state["shown"].get(cell))
