"""Run Skydive-style tasks through the real Freefall brain and a real planner,
on a simulated computer. Nobody's mouse, apps or accounts are used.

  PYTHONPATH=src:scripts python -m skysim --provider claude-code: --cases send-01,ask-01

On a Mac, with a local model:

  FREEFALL_OLLAMA_BASE_URL=http://localhost:8090/v1 PYTHONPATH=src:scripts python -m skysim \\
      --provider ollama:mlx-community/Qwen3-VL-30B-A3B-Instruct-4bit --jobs 1

Needs playwright with its Chromium (or SKYSIM_CHROMIUM=/path/to/chromium).
A failed check is a Freefall or model failure; status "bench" means the
simulator or the setup broke and the case says nothing about Freefall."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

from .cases import CASES, acted, spoken
from .mac import PAGE, H, SimMac, W
from .stt import serve

USES_SIGN_IN = ("claude-code", "chatgpt")  # these read the user's own sign-in, so they need the real HOME
NO_NETWORK = ["--proxy-server=direct://", "--host-resolver-rules=MAP * ~NOTFOUND", "--disable-component-update"]  # not even the browser's own updates
IDLE_S = 3.0  # nothing running for this long after the last turn: the case is over
STUCK_S = 25.0  # nothing running and the next turn's condition still false: it never will be


async def brain(args, tmp: Path, stt_url: str, log):
    """`freefall serve` on a free port, with every Freefall file in `tmp`."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = secrets.token_hex(16)
    config = tmp / "config.toml"
    config.write_text(f"data_dir = {json.dumps(str(tmp / 'data'))}\nruns_dir = {json.dumps(str(tmp / 'runs'))}\n")
    env = {**os.environ, "FREEFALL_BRAIN_TOKEN": token, "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": stt_url, "FREEFALL_LOG_LEVEL": "INFO"}
    if not any(v in f"{args.provider} {args.decider}" for v in USES_SIGN_IN):
        env["HOME"] = str(tmp)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "freefall.cli", "serve", "--port", str(port), "--provider", args.provider, "--decider", args.decider,
        "--stt", "openai-compatible:skysim", "--config", str(config), "--runs-dir", str(tmp / "runs"), stdout=log, stderr=log, env=env, cwd=tmp)
    for _ in range(300):
        if proc.returncode is not None:
            raise RuntimeError(f"the brain exited with {proc.returncode}: see brain.log")
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            return proc, f"ws://127.0.0.1:{port}/v1/session", token
        except OSError:
            await asyncio.sleep(0.1)
    proc.kill()
    raise RuntimeError("the brain did not start in 30 s")


def quiet_for(w) -> float:
    """Seconds since anything happened, or 0 while a task runs or a card waits."""
    if w.busy or w.open_confirm:
        return 0.0
    last = max([w.t0 + r["t"] for r in w.lines] + [w.heard_at(len(w.turns) - 1) if w.turns else w.t0])
    return time.time() - last


async def play(case, w, args) -> str:
    """Say each turn when its condition holds. Returns why it ended."""
    end = time.time() + (args.limit or case.limit)
    for i, turn in enumerate(case.turns):
        while turn.when and not turn.when(w):
            if time.time() > end:
                return f"wall limit before turn {i + 1}"
            if w.closed:
                return "disconnected"
            if quiet_for(w) > STUCK_S:
                return f"idle, so turn {i + 1} never came"
            await asyncio.sleep(0.1)
        await asyncio.sleep(turn.delay)
        if turn.click:
            await w.user_click(turn.click)
            await asyncio.sleep(0.8)
        await w.say(turn.say, turn.how if args.input == "case" or turn.room else {"typed": "typed", "hear": "heard"}[args.input])
    said = len(w.lines)
    while time.time() < end:
        # A spoken line needs its transcript and a judge before anything shows.
        reacted = any(r["kind"] not in ("user", "live") for r in w.lines[said:])
        if quiet_for(w) > (IDLE_S if reacted else STUCK_S):
            return "finished"
        if w.closed:
            return "disconnected"
        await asyncio.sleep(0.1)
    return "wall limit"


def hearings(path: Path) -> list:
    """The brain's verdict on each sentence it heard, from its log."""
    return [(datetime.strptime(t, "%Y-%m-%d %H:%M:%S,%f").timestamp(), yes, why) for t, yes, why in
            re.findall(r"^(\S+ \S+) .*live heard a sentence: addressed=(\w+) why=(.*)$", path.read_text(), re.M)]


def judge(case, w) -> tuple[dict, list]:
    out, broken = {}, []
    for name, check in {**case.done, **case.never}.items():
        try:
            out[name] = bool(check(w))
        except Exception as exc:
            out[name] = False
            broken.append(f"check {name!r} raised {type(exc).__name__}: {exc}")
    if not case.blocked and all(out.values()) and w.says and w.says[-1][1].startswith("Not finished"):
        out["does not call finished work unfinished"] = False
    return out, broken


async def one(case, args, out: Path) -> dict:
    from playwright.async_api import async_playwright

    here = out / case.id
    here.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="skysim-"))
    row = {"id": case.id, "status": "bench", "why": [], "skydive_s": case.skydive_s}
    proc = server = w = None
    ended = ""
    try:
        with open(here / "events.jsonl", "w") as events, open(here / "brain.log", "w") as brain_log:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=NO_NETWORK,
                                                   executable_path=os.environ.get("SKYSIM_CHROMIUM") or None)
                page = await browser.new_page(viewport={"width": W, "height": H})
                page_errors: list[str] = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                await page.goto(PAGE.as_uri())
                await page.evaluate("s => Sim.start(s)", case.setup)
                server, stt_url = await serve(lambda: w.transcript() if w else "")
                proc, url, token = await brain(args, tmp, stt_url, brain_log)
                w = SimMac(page, url, token, mode=args.mode, tables=not args.no_tables, log=events)
                try:
                    await w.start(live=args.input != "typed" or any(t.room for t in case.turns))
                    ended = await play(case, w, args)
                    w.state = await page.evaluate("JSON.parse(JSON.stringify(state))") | {"shown": w.state["shown"]}
                    w.hearings = hearings(here / "brain.log")
                    checks, broken = judge(case, w)
                    row.update(checks=checks, soft=[k for k in case.soft if not checks.get(k, True)])
                    crashed = [f"{type(j.exception()).__name__}: {j.exception()}" for j in w.jobs if j.done() and not j.cancelled() and j.exception()]
                    broken += page_errors + crashed + (["the brain closed the connection: " + w.closed] if w.closed else [])
                    row["why"] = [k for k, ok in checks.items() if not ok] + ([ended] if ended != "finished" else []) + broken
                    row["status"] = "bench" if broken else "pass" if all(checks.values()) and ended == "finished" else "known" if case.intended else "fail"
                finally:
                    (here / "last.jpg").write_bytes(w.last_jpeg)
                    (here / "state.json").write_text(json.dumps(w.state, indent=1, ensure_ascii=False))
                    await w.close()
                    await browser.close()
    except Exception as exc:
        row["why"].append(f"{type(exc).__name__}: {exc}")
        (here / "bench-error.txt").write_text(traceback.format_exc())
    finally:
        if server:
            server.close()
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
        turns, models = [], set()
        for f in (tmp / "runs").glob("**/*.jsonl"):
            shutil.copy(f, here / f"run-{f.name}")
            models |= set(re.findall(r'"model": "([^"]+)"', f.read_text()))
            turns += [e for e in map(json.loads, f.read_text().splitlines()) if (e.get("event") or e.get("type") or e.get("kind")) == "turn"]
        shutil.rmtree(tmp, ignore_errors=True)
    if w and w.turns:
        t0 = w.turns[0][0]
        since = lambda ts: round(min(ts) - t0, 1) if ts else None  # noqa: E731
        row.update(first_say_s=since([t for t, _ in w.says]), first_action_s=since([c["t"] for c in acted(w)]),
                   total_s=round(max([c.get("done_t") or c["t"] for c in w.cmds] + [t for t, _ in w.says] + [t0]) - t0, 1),
                   planner_turns=len(turns), models=sorted(models), commands=len(w.cmds), verbs=dict(Counter(c["verb"] for c in w.cmds)),
                   failed_commands=sum(c["ok"] is False for c in w.cmds), turns_said=len(w.turns), turns_planned=len(case.turns),
                   said=spoken(w)[-600:],
                   heard=[{"turn": i + 1, "took_it": x[1], "why": x[2], "after_s": round(x[0] - w.heard_at(i), 1)} for i in range(len(w.turns))
                          if w.turns[i][1] in [s[0] for s in w.speech] and (x := w.hearing(i))], errors=[e.get("message") for e in w.errors], bench_unsupported=w.unsupported, ended=ended)
    (here / "result.json").write_text(json.dumps(row, indent=1, ensure_ascii=False))
    return row


def table(rows) -> str:
    cell = lambda v: "-" if v is None else str(v)  # noqa: E731
    lines = [f"{'case':18}{'result':8}{'first act':>10}{'total':>8}{'Skydive':>9}{'turns':>7}{'cmds':>6}  why"]
    for r in rows:
        lines.append(f"{r['id']:18}{r['status']:8}{cell(r.get('first_action_s')):>10}{cell(r.get('total_s')):>8}{cell(r['skydive_s']):>9}"
                     f"{cell(r.get('planner_turns')):>7}{cell(r.get('commands')):>6}  {'; '.join(r['why'])[:150]}")
    n = Counter(r["status"] for r in rows)
    return "\n".join([*lines, f"{n['pass']} passed, {n['fail']} failed, {n['known']} known and intended, {n['bench']} bench problems, of {len(rows)}"])


async def main(args) -> int:
    known = {c.id: c for c in CASES}
    second = [c.id for c in CASES if re.fullmatch(r"\w{11}-\d+", c.id)]
    ids = {"": list(known), "first": [i for i in known if i not in second], "second": second}.get(args.cases, args.cases.split(","))
    if bad := [i for i in ids if i not in known]:
        raise SystemExit(f"unknown case: {', '.join(bad)}\nknown: {', '.join(known)}")
    out = Path(args.out).resolve()
    gate, rows = asyncio.Semaphore(args.jobs), {}

    async def run(key, case):
        async with gate:
            rows[key] = r = await one(case, args, out if args.repeat == 1 else out / f"run{key[1] + 1}")
            print(f"{r['id']}: {r['status']} {'; '.join(r['why'])[:200]}", flush=True)

    keys = [(i, n) for n in range(args.repeat) for i in ids]
    await asyncio.gather(*(run(k, known[k[0]]) for k in keys))
    ordered = [rows[k] for k in keys]
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True, text=True).stdout.strip()
    setup = {"commit": commit} | {k: getattr(args, k) for k in ("provider", "decider", "mode", "input", "no_tables", "jobs")}
    (out / "results.json").write_text(json.dumps({"setup": setup, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "cases": ordered}, indent=1, ensure_ascii=False))
    print("\n" + table(ordered) + f"\n{out}/results.json")
    return 0 if all(r["status"] in ("pass", "known") for r in ordered) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(prog="skysim", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--provider", default="claude-code:sonnet")
    p.add_argument("--decider", help="default: the planner's own model as a structured judge (haiku for claude-code)")
    p.add_argument("--mode", default="background", choices=["background", "drive", "guide", "dry-run"])
    p.add_argument("--cases", default="", help="comma-separated ids, or first or second (the two case lists); default: all")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--limit", type=float, help="wall limit per case in seconds; default: each case's own")
    p.add_argument("--input", default="case", choices=["case", "typed", "hear"], help="case: first turn typed, the rest spoken hands free")
    p.add_argument("--no-tables", action="store_true", help="send no element table, as the Mac app does outside Private mode")
    p.add_argument("--out", default="skysim-out")
    a = p.parse_args()
    a.decider = a.decider or "structured:" + ("claude-code:haiku" if a.provider.startswith("claude-code") else a.provider)
    raise SystemExit(asyncio.run(main(a)))
