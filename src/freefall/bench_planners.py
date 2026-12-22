"""`freefall bench planners`: which planner model is fastest while still
clicking the right thing.

Each scene is a drawn window (title bar, toolbar, a sidebar list and a
dialog) with labelled buttons at known places. Every model gets the same
planner prompt Freefall uses and a task like "Click the Export button", and
the bench records:

- first line: request sent -> first command line parsed (what the user waits
  for before anything happens),
- hit: whether that first pointer command lands inside the asked-for button,
- output tokens and errors.

It needs only API keys (or local servers), no Mac and no app, so it runs the
same on any machine. Models are compared on identical, seeded scenes. The
pick is the fastest model (median first line) whose hit rate is at least
`--min-hit` (90% by default); it is a suggestion for `provider`, not a
change to your config.
"""
from __future__ import annotations

import asyncio
import json
import random
import statistics
import time
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .brain import BrainConfig
from .brain.prompt import build_context, system_prompt
from .commands import POINTER, Command, LineParser, coordinate_space
from .providers.base import Message
from .types import Frame

W, H = 1280, 800
LABELS = [
    "Export", "Share", "Archive", "Delete", "Reply", "Forward", "Settings", "Search", "New Note", "Print",
    "Download", "Upload", "Rename", "Duplicate", "Sort", "Filter", "Refresh", "Help", "Save", "Cancel",
]
DEFAULT_MODELS = [
    "openrouter:google/gemini-3.1-flash-lite",
    "gemini:gemini-3.5-flash-lite",
    "openai:gpt-6-luna",
    "anthropic:claude-haiku-5-5",
]


@dataclass
class Scene:
    image: bytes
    target: str
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 of the target button
    task: str


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def make_scene(seed: int) -> Scene:
    """A window with buttons in a toolbar, a sidebar and a dialog; one of
    them is the target. Deterministic for a seed."""
    rnd = random.Random(seed)  # noqa: S311 (test images, not secrets)
    img = Image.new("RGB", (W, H), (236, 238, 242))
    d = ImageDraw.Draw(img)
    f, small = _font(18), _font(15)
    d.rectangle((0, 0, W, 36), fill=(222, 224, 228))
    d.text((W // 2 - 60, 9), "Documents", fill=(40, 40, 40), font=f)
    for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse((14 + i * 22, 12, 26 + i * 22, 24), fill=c)
    labels = rnd.sample(LABELS, 14)
    boxes: list[tuple[str, tuple[int, int, int, int]]] = []
    x = 20
    for name in labels[:6]:  # toolbar
        w = 24 + 10 * len(name)
        boxes.append((name, (x, 48, x + w, 80)))
        x += w + 14
    for i, name in enumerate(labels[6:10]):  # sidebar
        boxes.append((name, (20, 120 + i * 46, 220, 154 + i * 46)))
    dx, dy = rnd.randint(420, 700), rnd.randint(300, 480)  # dialog
    d.rounded_rectangle((dx, dy, dx + 460, dy + 220), 12, fill=(250, 250, 252), outline=(190, 190, 196))
    d.text((dx + 20, dy + 20), "Do you want to keep these changes?", fill=(30, 30, 30), font=f)
    for i, name in enumerate(labels[10:14]):
        bx = dx + 20 + i * 108
        boxes.append((name, (bx, dy + 160, bx + 96, dy + 196)))
    for name, (x0, y0, x1, y1) in boxes:
        d.rounded_rectangle((x0, y0, x1, y1), 7, fill=(255, 255, 255), outline=(170, 172, 180))
        d.text((x0 + 10, y0 + (y1 - y0) // 2 - 8), name, fill=(20, 20, 20), font=small)
    target, box = boxes[rnd.randrange(len(boxes))]
    buf = BytesIO()
    img.save(buf, "JPEG", quality=85)
    return Scene(buf.getvalue(), target, box, f"Click the {target} button")


@dataclass
class Trial:
    model: str
    scene: int
    first_line_ms: float | None = None
    hit: bool = False
    line: str = ""
    output_tokens: int | None = None
    error: str = ""


@dataclass
class ModelResult:
    model: str
    trials: list[Trial] = field(default_factory=list)

    @property
    def ok(self) -> list[Trial]:
        return [t for t in self.trials if not t.error]

    def hit_rate(self) -> float:
        return sum(t.hit for t in self.trials) / len(self.trials) if self.trials else 0.0

    def median_ms(self) -> float | None:
        v = [t.first_line_ms for t in self.ok if t.first_line_ms is not None]
        return statistics.median(v) if v else None

    def p90_ms(self) -> float | None:
        v = sorted(t.first_line_ms for t in self.ok if t.first_line_ms is not None)
        return v[min(len(v) - 1, int(len(v) * 0.9))] if v else None

    def as_dict(self) -> dict:
        return {"model": self.model, "hit_rate": round(self.hit_rate(), 3), "median_first_line_ms": self.median_ms(),
                "p90_first_line_ms": self.p90_ms(), "errors": sum(1 for t in self.trials if t.error),
                "trials": [t.__dict__ for t in self.trials]}


def is_hit(cmd: Command, box: tuple[int, int, int, int]) -> bool:
    """The scene asks for a click: only a single left click inside the target
    counts (a move, scroll or right click there does not)."""
    if cmd.verb != "click" or cmd.args.get("button", "left") != "left" or cmd.args.get("count", 1) != 1:
        return False
    x0, y0, x1, y1 = box
    return x0 <= cmd.args["x"] <= x1 and y0 <= cmd.args["y"] <= y1


async def run_trial(provider, scene: Scene, index: int, max_tokens: int = 200) -> Trial:
    """One planner request; stops reading at the first pointer command."""
    trial = Trial(getattr(provider, "name", "?"), index)
    frame = Frame(scene.image, W, H, 0.0)
    space = coordinate_space(provider)
    context = build_context(task=scene.task, frame=frame, turn=1, max_turns=BrainConfig().max_turns, held="none",
                            confirmed=[], feedback=[], space=space)
    messages = [Message("system", system_prompt(space)), Message("user", context)]
    parser = LineParser(width=W, height=H, space=space)
    t0 = time.perf_counter()
    try:
        async with asyncio.timeout(60):
            async for chunk in provider.stream(messages, images=[frame], max_tokens=max_tokens):
                for p in parser.feed(chunk):
                    if isinstance(p, Command) and trial.first_line_ms is None:
                        # The loop runs the first command as soon as it parses
                        # (a say or wait too): that is the latency ranked on.
                        trial.first_line_ms = (time.perf_counter() - t0) * 1000
                    if isinstance(p, Command) and p.verb in POINTER and "x" in p.args:
                        trial.line = p.raw
                        trial.hit = is_hit(p, scene.box)
                        break
                if trial.line:
                    break
            cut = getattr(getattr(provider, "timing", None), "truncated", False)
            if not trial.line and not cut:  # the loop does not run a cut-off last line either
                for p in parser.flush():
                    if isinstance(p, Command) and trial.first_line_ms is None:
                        trial.first_line_ms = (time.perf_counter() - t0) * 1000
                    if isinstance(p, Command) and p.verb in POINTER and "x" in p.args:
                        trial.line = p.raw
                        trial.hit = is_hit(p, scene.box)
        if not trial.line:
            trial.error = "reply cut off at the token limit" if cut else "no pointer command"
    except Exception as exc:
        trial.error = f"{type(exc).__name__}: {str(exc)[:160]}"
    timing = getattr(provider, "timing", None)
    trial.output_tokens = getattr(timing, "output_tokens", None)
    return trial


def pick(results: list[ModelResult], min_hit: float) -> ModelResult | None:
    """The fastest model (median first line) with hit rate >= min_hit."""
    good = [r for r in results if r.hit_rate() >= min_hit and r.median_ms() is not None]
    return min(good, key=lambda r: r.median_ms() or 0.0) if good else None


def table(results: list[ModelResult]) -> str:
    rows = [f"{'model':48} {'hit':>6} {'median':>9} {'p90':>9} {'errors':>6}"]
    for r in sorted(results, key=lambda r: (r.median_ms() is None, r.median_ms() or 0)):
        med, p90 = r.median_ms(), r.p90_ms()
        rows.append(f"{r.model[:48]:48} {r.hit_rate():6.0%} {('-' if med is None else f'{med:.0f} ms'):>9} "
                    f"{('-' if p90 is None else f'{p90:.0f} ms'):>9} {sum(1 for t in r.trials if t.error):6d}")
    return "\n".join(rows)


async def bench_planners(models: list[str], cfg, *, n: int = 10, seed: int = 1, min_hit: float = 0.9,
                         out: Path | None = None, printer=print) -> int:
    from .providers import get_provider

    scenes = [make_scene(seed + i) for i in range(n)]
    results = []
    for spec in models:
        r = ModelResult(spec)
        try:
            provider = get_provider(spec, cfg)
        except Exception as exc:
            r.trials = [Trial(spec, i, error=f"{type(exc).__name__}: {str(exc)[:160]}") for i in range(n)]
            results.append(r)
            printer(f"{spec}: cannot start ({exc})")
            continue
        await run_trial(provider, scenes[0], -1)  # warm-up: connection and prompt cache, not counted
        for i, scene in enumerate(scenes):
            r.trials.append(await run_trial(provider, scene, i))
        printer(f"{spec}: hit {r.hit_rate():.0%}, median first line "
                f"{'-' if r.median_ms() is None else f'{r.median_ms():.0f} ms'}")
        errors = [t.error for t in r.trials if t.error]
        if errors:
            printer(f"  {len(errors)} errors, first: {errors[0]}")
        results.append(r)
    printer("")
    printer(table(results))
    best = pick(results, min_hit)
    printer("")
    if best is None:
        printer(f"No model hit the target in at least {min_hit:.0%} of {n} scenes.")
    else:
        printer(f"Fastest accurate model: {best.model} (median first line {best.median_ms():.0f} ms, "
                f"hit {best.hit_rate():.0%}). To use it: provider = \"{best.model}\" in ~/.config/freefall/config.toml")
    if out is not None:
        out.write_text(json.dumps({"n": n, "seed": seed, "min_hit": min_hit,
                                   "pick": best.model if best else None,
                                   "results": [r.as_dict() for r in results]}, indent=1), encoding="utf-8")
        printer(f"results: {out}")
    return 0 if best is not None else 1
