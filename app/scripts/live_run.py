"""One short live run: real tasks for the running Freefall app, sent through
its control socket (like brain_ctl.py), each with a time limit.

    python3 app/scripts/live_run.py                 # every step, about 4 minutes at most
    python3 app/scripts/live_run.py calc files      # only these
    python3 app/scripts/live_run.py --list

It uses a test folder it makes itself, blank documents and public pages; it
sends, buys and deletes nothing. For each step it saves the last screen frame
and prints how the task ended and how long it took. A person (or Claude) still
has to look at the frames: only the folder step is checked by code.
Everything stops when the time is up, on Ctrl+C, and at the end.
"""
import base64
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from brain_ctl import call

TOTAL_S = 240
FOLDER = Path.home() / "Freefall live test"
FILES = ["budget.xlsx", "notes.txt", "letter.docx", "report.pdf", "beach.jpg", "cat.png",
         "clip.mov", "song.mp3", "screenshot 1.png", "todo.txt"]

# name, seconds, what the user says, what the last frame should show
STEPS = [
    ("calc", 30, "Open Calculator and work out 12 times 34.", "Calculator shows 408"),
    ("note", 45, "Open TextEdit, make a new document and write a two-sentence thank you note to my yoga teacher. "
                 "Don't save it.", "a short note in a new, unsaved document"),
    ("wiki", 45, "Open Safari in a new tab, go to wikipedia.org and look up skydiving.", "Wikipedia's Skydiving or Parachuting page"),
    # After wiki, so that it scrolls the page this run opened.
    ("scroll", 5, "scroll down", "the Wikipedia page moved (instant, no model)"),
    ("point", 20, "Show me where the Format menu is. Don't click it.", "a mark on the menu, nothing opened"),
    ("files", 80, f'Open the folder "{FOLDER.name}" in my home folder and sort its files into folders by type.',
     "every file in a sensible folder"),
]


def frame(out: Path):
    got = call("observe").get("value") or {}
    if got.get("jpeg"):
        out.write_bytes(base64.b64decode(got["jpeg"]))


def make_folder():
    """Only ever adds the missing test files, so a second run harms nothing."""
    FOLDER.mkdir(exist_ok=True)
    have = {p.name for p in FOLDER.rglob("*")}
    for name in FILES:
        if name not in have:
            (FOLDER / name).write_text("Freefall test file\n")


def run(name, limit, text, want, out: Path, mode):
    t0 = time.monotonic()
    started = call("run_task", text=text, mode=mode)
    if "error" in started or started.get("offline"):
        return {"step": name, "ended": f"not started: {started}"}
    task, ended = (started.get("value") or {}).get("task_id"), "time limit"
    while time.monotonic() - t0 < limit:
        time.sleep(0.25)
        state = call("task_status", id=task).get("value") or {}
        if state.get("state") != "active":
            ended = state.get("state", "?")
            break
    else:
        call("stop")
    took = time.monotonic() - t0
    time.sleep(1)  # let the last frame arrive
    frame(out / f"{name}.jpg")
    row = {"step": name, "ended": ended, "seconds": round(took, 1), "look_for": want, "task": state}
    if name == "files":
        left = [p.name for p in FOLDER.iterdir() if p.is_file() and not p.name.startswith(".")]
        there = sorted(p.name for p in FOLDER.rglob("*") if p.is_file() and not p.name.startswith("."))
        row["check"] = {"still loose": left, "lost": sorted(set(FILES) - set(there))}
    return row


def main(argv):
    if "--list" in argv:
        for name, limit, text, want in STEPS:
            print(f"{name:8} {limit:3} s  {text}\n              -> {want}")
        return 0
    mode = "drive"
    if "--mode" in argv:
        i = argv.index("--mode")
        mode = argv[i + 1]
        del argv[i:i + 2]
    steps = [s for s in STEPS if not argv or s[0] in argv]
    if any(s[0] == "files" for s in steps):
        make_folder()
    out = Path("runs/live") / time.strftime("%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    rows, t0 = [], time.monotonic()
    try:
        for name, limit, text, want in steps:
            left = TOTAL_S - (time.monotonic() - t0)
            if left < 5:
                rows.append({"step": name, "ended": "skipped: out of time"})
                continue
            rows.append(run(name, min(limit, left), text, want, out, mode))
            print(json.dumps(rows[-1], default=str), flush=True)
    finally:
        call("stop")
        (out / "results.json").write_text(json.dumps(rows, indent=1, default=str))
        print("frames and results:", out.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
