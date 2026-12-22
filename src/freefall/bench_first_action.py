"""Request to first action, with SIMULATED models: where the wait goes that is
not the model.

    python -m freefall.bench_first_action [-n 5] [--ttft-ms 800] [--json]

The real session, planner loop, safety gate, HTTP adapters and voice detector
run against a local server that stands in for every model: it waits
`handshake_ms` on each new connection (TCP and TLS), then answers after a
fixed delay and streams at a fixed token rate. A stand-in client sends frames
and element tables and acknowledges commands. The numbers say how long
Freefall's own path takes around models of the given speed. They say nothing
about any real model, network or Mac.

Clock: from the last voiced audio sent (speech) or the typed request, to the
first `computer.commands` leaving the brain.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import struct
import tempfile
import time
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from . import learn
from .config import Config
from .providers import _http
from .server.session import HEADER, Session
from .telemetry import Telemetry

W, H = 1280, 800
REQUEST = "open Notes and start a new shopping list"
FIRST_TURN = 'open "Notes"\nwait 200\ndone "opened Notes"\n'
SCENARIOS = {
    "typed-idle": "typed, connections closed since the last request",
    "typed-again": "typed, 1 s after another request",
    "talk": "push to talk, connections closed before",
    "live-named": "hands free, the sentence names Freefall; connections closed before",
    "live-judged": "hands free, a model judges who was meant; connections closed before",
}
# A Gemini name: OpenRouter's default model writes on the 0-1000 grid, which
# is what allows the smaller first screenshot.
MODELS = {"openrouter": "openrouter:google/gemini-simulated", "openai": "openai:simulated"}
# Reached in this order; not every request has every stage.
STAGES = ("transcript", "judged", "started", "planner_request", "first_token", "first_line", "sent")


@dataclass
class Sim:
    """The simulated world. All delays are assumptions, not measurements."""

    ttft_ms: float = 800.0  # planner: request read -> first token
    tokens_per_s: float = 60.0
    judge_ms: float = 400.0  # a text-only request to the planner's model: first token
    decide_ms: float = 700.0
    stt_ms: float = 400.0
    handshake_ms: float = 150.0  # each new connection
    ax_ms: float = 80.0  # frame -> its element table
    frame_s: float = 1.0  # one frame this often (the client's heartbeat)
    busy_screen: bool = False  # every frame differs, 4 a second
    learned: int = 300  # finished tasks in the learning file
    speech_s: float = 1.0


class Upstream:
    """A local HTTP server that plays every model."""

    def __init__(self, sim: Sim):
        self.sim, self.connections = sim, 0
        self.open: set[asyncio.StreamWriter] = set()
        self.requests: list[tuple[str, int]] = []  # (what, body bytes)

    async def __aenter__(self) -> Upstream:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=1 << 26)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.close()
        await self.hang_up()

    async def hang_up(self) -> None:
        """Close every connection, as a server does with idle ones."""
        for w in self.open:
            w.close()
        await asyncio.sleep(0.02)

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.open.add(w)
        try:
            await asyncio.sleep(self.sim.handshake_ms / 1000)
            while head := await r.readuntil(b"\r\n\r\n"):
                method, path = head.decode("latin1").split(" ")[:2]
                size = next((int(x.split(b":")[1]) for x in head.split(b"\r\n")
                             if x.lower().startswith(b"content-length:")), 0)
                body = await r.readexactly(size)
                await self._answer(w, method, path, body)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.open.discard(w)
            w.close()

    async def _answer(self, w: asyncio.StreamWriter, method: str, path: str, body: bytes) -> None:
        sim = self.sim
        if method == "HEAD":
            w.write(b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
        elif path.endswith("/transcriptions"):
            self.requests.append(("stt", len(body)))
            await asyncio.sleep(sim.stt_ms / 1000)
            self._json(w, {"text": self.sentence})
        elif path.endswith("/decisions"):
            self.requests.append(("decide", len(body)))
            await asyncio.sleep(sim.decide_ms / 1000)
            self._json(w, {"answers": [
                {"name": q["name"], "type": q["type"], **({"score": 0} if q["type"] == "score" else {"probability": 0.0})}
                for q in json.loads(body)["questions"]]})
        else:
            planner = b"data:image/jpeg" in body
            warm = b"Warm-up request" in body
            self.requests.append(("prewarm" if warm else "planner" if planner else "judge", len(body)))
            await asyncio.sleep((sim.ttft_ms if planner else sim.judge_ms) / 1000)
            await self._stream(w, "ok" if warm else FIRST_TURN if planner else "yes", path.endswith("/responses"))
        await w.drain()

    sentence = REQUEST

    @staticmethod
    def _json(w: asyncio.StreamWriter, data: dict) -> None:
        raw = json.dumps(data).encode()
        w.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(raw) + raw)

    async def _stream(self, w: asyncio.StreamWriter, text: str, responses: bool) -> None:
        w.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")

        def event(d: dict) -> None:
            raw = b"data: " + json.dumps(d).encode() + b"\n\n"
            w.write(b"%x\r\n" % len(raw) + raw + b"\r\n")

        for i in range(0, len(text), 4):  # about four characters a token
            if i:
                await asyncio.sleep(1 / self.sim.tokens_per_s)
            part = text[i:i + 4]
            event({"type": "response.output_text.delta", "delta": part} if responses
                  else {"choices": [{"delta": {"content": part}}]})
            await w.drain()
        # As real servers end: the last event, then the end of the body in a
        # packet of its own.
        event({"type": "response.completed", "response": {}} if responses else {"choices": []})
        if not responses:
            w.write(b"e\r\ndata: [DONE]\n\n\r\n")
        await w.drain()
        await asyncio.sleep(0.001)
        w.write(b"0\r\n\r\n")


def screen(n: int = 0) -> bytes:
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    for i in range(300):
        d.text((20 + (i % 6) * 200, 10 + (i // 6) * 15), f"Row {i} some text", fill="black")
    d.rectangle((600, 0, 700, 8), fill=(n * 40 % 255, 0, 0))
    buf = BytesIO()
    im.save(buf, "JPEG", quality=70)
    return buf.getvalue()


class SimClient:
    """The `ws` of a session: acknowledges commands, notes the first one."""

    def __init__(self) -> None:
        self.session: Session | None = None
        self.sent: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    async def send(self, msg) -> None:
        ev = json.loads(msg) if isinstance(msg, str) else {}
        s = self.session
        if ev.get("type") == "computer.commands" and s is not None:
            if not self.sent.done():
                self.sent.set_result(s.clock.now())
            for c in ev["data"]["cmds"]:
                asyncio.get_running_loop().call_soon(s.resolve, c["cmd_id"], {"cmd_id": c["cmd_id"], "ok": True})


class StageLog(Telemetry):
    """Keeps the first_action event; writes nothing."""

    def __init__(self) -> None:
        self.stages: dict[str, float] = {}

    def event(self, type_: str, **fields) -> None:
        if type_ == "first_action":
            self.stages = dict(fields["stages"], sent=fields["ms"])

    def close(self) -> None:
        pass


async def push_frames(s: Session, sim: Sim) -> None:
    async def table(seq: int) -> None:
        await asyncio.sleep(sim.ax_ms / 1000)
        s.elements.receive({"table": f"t{seq}", "frame_seq": seq, "frame": [W, H], "elements": [
            {"n": i, "role": "AXButton", "title": f"Row {i}", "x": 20, "y": i * 10, "w": 100, "h": 9}
            for i in range(1, 60)]})

    seq, shots, readers = 0, [screen(i) for i in range(4)], set()
    while True:
        seq += 1
        s.media(HEADER.pack(1, s.clock.now(), seq) + shots[seq % 4 if sim.busy_screen else 0])
        t = asyncio.create_task(table(seq))
        readers.add(t)
        t.add_done_callback(readers.discard)
        await asyncio.sleep(0.25 if sim.busy_screen else sim.frame_s)


def pcm(seconds: float, voiced: bool) -> bytes:
    n = int(seconds * 24000)
    return struct.pack(f"<{n}h", *(int(8000 * math.sin(i / 8)) if voiced else (i % 3) - 1 for i in range(n)))


async def speak(s: Session, seconds: float, *, tail: float) -> float:
    """Send speech, then `tail` s of quiet, in real time. Returns when the
    speech ended (session clock)."""
    loud, quiet, end = pcm(0.04, True), pcm(0.04, False), 0.0
    t0, sent = time.monotonic(), 0
    for i in range(round((seconds + tail) / 0.04)):
        await s.receive(HEADER.pack(2, s.clock.now(), i + 1) + (loud if i * 0.04 < seconds else quiet))
        sent += 1
        await asyncio.sleep(max(0.0, t0 + sent * 0.04 - time.monotonic()))
        if (i + 1) * 0.04 <= seconds:
            end = s.clock.now()
    return end


def write_history(path: Path, n: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for i in range(n):
            steps = [learn.Step("click", "click (at a point)", app="Mail", element=["button", f"B{j}"]) for j in range(6)]
            f.write(json.dumps(asdict(learn.Experience(i, f"open Mail and find invoice {i}", "Mail", "done", 0.9, 2, 4.0,
                                                       mode="background", steps=steps))) + "\n")
    path.chmod(0o600)


async def one(name: str, sim: Sim, vendor: str) -> dict:
    """One request; {stage: ms since the user finished asking}."""
    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario {name!r}")
    async with Upstream(sim) as up:
        with tempfile.TemporaryDirectory() as tmp:
            base = {v: f"{up.url}/{v}/v1" for v in ("openai", "openrouter")}
            cfg = Config(provider=MODELS[vendor], decider="openai:gpt-6-luna", stt="openai:simulated",
                         stt_stream="", grounder="", live_provider="local", data_dir=tmp, base_urls=base)
            write_history(learn.learn_path(cfg) or Path(tmp) / "x", sim.learned)
            ws = SimClient()
            s = ws.session = Session(cfg, ws)
            log = s.telemetry = StageLog()
            await s.create({"modes": ["background"], "mode": "background", "target_app": "Notes",
                            "permissions": "full_access", "displays": []})
            s.state["frontmost_app"] = "Safari"
            for url in s.warm_urls():
                _http.client(url)  # built once per process: not part of a request's wait
            frames = asyncio.create_task(push_frames(s, sim))
            speaking = None
            try:
                await asyncio.sleep(0.5)
                extra = {}
                if name.startswith("typed"):
                    if name == "typed-again":
                        await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "find the invoice from March"}}))
                        if s.job is not None:
                            await s.job
                        ws.sent = asyncio.get_running_loop().create_future()
                        await asyncio.sleep(1.0)
                    end = s.clock.now()
                    await s.receive(json.dumps({"type": "input.text.append", "data": {"text": REQUEST}}))
                elif name == "talk":
                    end = await speak(s, sim.speech_s, tail=0)
                    end = s.clock.now()
                    await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
                else:
                    up.sentence = ("Freefall, " if name == "live-named" else "") + REQUEST
                    await s.live_start("local")
                    # Live has been on for a while: whatever it opened at the start has closed.
                    await asyncio.sleep(1.0)
                    await up.hang_up()
                    speaking = asyncio.create_task(speak(s, sim.speech_s, tail=3.0))
                    end = 0.0
                sent = await asyncio.wait_for(asyncio.shield(ws.sent), 20)
                if speaking is not None:
                    speaking_end = await speaking
                    # The request clock starts at the transcript: add what came before it.
                    lead = (sent - speaking_end) * 1000 - log.stages["sent"]
                    extra = {"transcript": round(lead, 1)}
                    stages = extra | {k: round(v + lead, 1) for k, v in log.stages.items()}
                else:
                    stages = dict(log.stages, sent=round((sent - end) * 1000, 1))
                stages["connections"] = up.connections
                stages["planner_kb"] = max((n for what, n in up.requests if what == "planner"), default=0) // 1024
                return stages
            finally:
                frames.cancel()
                await asyncio.gather(frames, return_exceptions=True)
                await s.close()
                await _http.aclose_all()


def model_ms(name: str, sim: Sim) -> float:
    """What the simulated models alone need, one after another."""
    line = math.ceil((FIRST_TURN.index("\n") + 1) / 4) - 1
    total = sim.ttft_ms + 1000 * line / sim.tokens_per_s
    return total + (0 if name.startswith("typed") else sim.stt_ms) + (sim.judge_ms if name == "live-judged" else 0)


async def bench(sim: Sim, n: int, vendor: str, names: list[str]) -> dict[str, dict]:
    out = {}
    for name in names:
        runs = []
        for _ in range(n):
            runs.append(await one(name, sim, vendor))
        keys = [k for k in (*STAGES, "connections", "planner_kb") if all(k in r for r in runs)]
        out[name] = {k: round(statistics.median(r[k] for r in runs)) for k in keys}
        out[name]["max"] = round(max(r["sent"] for r in runs))
        out[name]["models"] = round(model_ms(name, sim))
        out[name]["not_model"] = out[name]["sent"] - out[name]["models"]
    return out


def table(rows: dict[str, dict], vendor: str) -> str:
    cols = [*STAGES, "max", "models", "not_model", "connections"]
    lines = [f"SIMULATED models ({vendor} adapter), median ms since the user finished asking",
             f"{'':<13}" + "".join(f"{c.replace('_', ' '):>16}" for c in cols)]
    for name, r in rows.items():
        lines.append(f"{name:<13}" + "".join(f"{r.get(c, '-'):>16}" for c in cols))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m freefall.bench_first_action", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("-n", type=int, default=5, help="runs per scenario")
    p.add_argument("--vendor", choices=["openrouter", "openai"], default="openrouter", help="the planner's adapter")
    p.add_argument("--scenario", action="append", choices=sorted(SCENARIOS), help="only this one (repeatable)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--busy-screen", action="store_true", help="the screen changes in every frame, 4 a second")
    for name in ("ttft_ms", "tokens_per_s", "judge_ms", "decide_ms", "stt_ms", "handshake_ms", "ax_ms", "speech_s"):
        p.add_argument("--" + name.replace("_", "-"), type=float, default=getattr(Sim, name))
    p.add_argument("--learned", type=int, default=Sim.learned, help="tasks in the learning file")
    a = p.parse_args(argv)
    sim = Sim(**{k: getattr(a, k) for k in Sim.__dataclass_fields__ if hasattr(a, k)})
    for v in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ[v] = "simulated"  # this process only; every base URL is the local server
    rows = asyncio.run(bench(sim, max(1, a.n), a.vendor, a.scenario or list(SCENARIOS)))
    print(json.dumps({"simulated": asdict(sim), "vendor": a.vendor, "rows": rows}) if a.json else table(rows, a.vendor))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
