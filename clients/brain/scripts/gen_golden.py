"""Record the Python brain's outputs for the Rust port's parity test.

Run from the repo root with the brain's venv:

    .venv/bin/python clients/brain/scripts/gen_golden.py

Writes clients/brain/fixtures/golden.json. `cargo test -p freefall-brain-core`
replays every case through the Rust code and compares. Inputs are hand-picked
edge cases plus every string literal in tests/*.py, so the corpus grows with
the Python tests. Re-run after changing any ported Python module.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from freefall import commands as C  # noqa: E402
from freefall import instant as I  # noqa: E402
from freefall import redact as R  # noqa: E402
from freefall.act.keys import parse_combo  # noqa: E402
from freefall.act.mapping import Mapping  # noqa: E402
from freefall.clock import ActionTiming  # noqa: E402
from freefall.decide import base as Q  # noqa: E402
from freefall.decide.local import LocalDecider, risk_level  # noqa: E402
from freefall.elements import parse_table  # noqa: E402
from freefall.safety import gate as G  # noqa: E402
from freefall.types import DisplayGeometry, Frame  # noqa: E402

PLATFORMS = {"macos": "darwin", "windows": "win32"}


def literals() -> list[str]:
    out: set[str] = set()
    for path in sorted((ROOT / "tests").glob("*.py")):
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and 0 < len(node.value) <= 400:
                out.add(node.value)
    return sorted(out)


HAND_LINES = [
    "click 10 20", "click(10, 20)", "- click 10, 20 right x2", "1. move 5 5", "`press cmd+shift+t`",
    "Click the button", "click 10.5 20.5", "click 11.5 2.5", "click -1 5", "click 99999 5", "click 10",
    "click 10 20 x4", "click 10 20 sideways", "rightclick 3 4", "double 1 1", "doubleclick 4 4",
    "drag 1 2 3 4", "drag 1 2 3", "scroll 10 10 0 -120", "scroll 10 10", "type \"hello\"", "type 'it\\'s'",
    "type \"line\\nbreak\"", "type \"unterminated", "type: \"colon\"", "Type the query", "type \"\"",
    "write \"alias\"", "say \"hi\"", "done \"all done\"", "note \"remember\"", "press cmd++", "press +",
    "press ctrl + shift + tab", "press nope", "press", "key enter", "hotkey cmd+c", "hold shift", "hold mouse",
    "hold mouse right", "hold mouse up", "release all", "release mouse", "release banana", "wait 500",
    "wait 20000", "wait", "sleep 10", "inspect 0 0 10 10", "inspect 0 0 0 10", "task add \"buy milk\"",
    "task add \"open", "task activate 3", "task done \"4\"", "task done x", "task remove 1", "point \"Click Apply\"",
    "point 10 20", "point 10 20 \"Apply\"", "point 10 20 Apply", "point 10", "point 5000 5000",
    "point #3", "point #3 \"the save button\"", "press #3", "click #3", "rightclick #3", "press #3 now",
    "type #4 \"Jev\"", "type #4 Jev", "type #4: \"x\"", "focus #5", "focus #5 x", "focus 5", "Focus on it",
    "press #999", "press #0", "press #2", "open \"Safari\"", "open \"\"", "Open the app", "ink circle 10 10 5",
    "ink nothing", "Ink is great", "circle 10 10 0", "circle 10 10", "Circle the total", "arrow 1 1 1 1",
    "arrow 1 1 5 5", "highlight 1 1 5 5", "highlight 1 1 0 5", "highlight 5000 1 5 5", "clear", "clear all",
    "draw 10 10 20 30 40 5", "draw 10,10, 20,30 green", "draw 1 1 5 5 #A1B2C3", "draw 1 1", "draw 1 1 2", "draw 1 1 1 1",
    "draw 1 1 5000 5", "draw 1 1 5 5 pink", "Draw a circle", "draw 1 1 5 x", "draw " + "1 2 3 4 " * 31,
    'panel "Scores" "Ajax 2\\nPSV 1"', 'panel "Scores" "Ajax 2" left green', "panel 'A' 'b' right, #00ff00",
    'panel "Only a title"', 'panel "T" "x" below', 'panel "" "x"', 'panel "T" " "', 'panel "T" "a\\tb"',
    "panel left open", 'panel "T" "unclosed', 'panel "' + "t" * 61 + '" "x"', 'panel "T" "' + "x" * 601 + '"',
    "# comment", "// comment", "", "   ", "finish \"x\"", "hover 3 3", "mouse_move 3 3", "move a b",
    "move 1e3 5", "“type” “smart”", "type “smart quotes”", "click 2147483647 1", "click 2147483648 1",
    "  * click 1 2  ", "> click 1 2", "``click 1 2``", "click 1 2;", "move ٣ 4",
    # Python's \s and \b, which Rust's regexes read differently.
    "click 1\x1c2", "1.\x1cclick 1 2", "click(1, 2)\x1c;", "type²\"hello\"", "wait\u0301 10", "press #1²", "press #1\ufe0f\u20e3",
]

HAND_STREAMS = [
    "Sure, I'll do that.\n```\nclick 10 20\ntype \"hi\"\n```\nDone!",
    "```text\nmove 1 1\n```",
    "```click 5 5```\nwait 10",
    "move 1 1\npartial line without newline",
    "click 500 500\npoint 999 999 \"edge\"\ncircle 500 500 100\nhighlight 0 0 1000 1000\nscroll 10 10 3 -5",
]

ELEMENTS = {
    "table": "t1", "frame_seq": 7, "frame": [800, 600],
    "elements": [
        {"n": 8, "role": "AXStaticText", "title": "Duplicate", "x": 5, "y": 5, "w": 4, "h": 4},
        {"n": 9, "role": "AXButton", "title": "Duplicate", "x": 15, "y": 5, "w": 4, "h": 4},
        {"n": 1, "role": "AXButton", "title": "Send", "x": 10, "y": 10, "w": 40, "h": 20},
        {"n": 2, "role": "AXTextField", "placeholder": "Search", "value": "jev", "x": 100, "y": 50, "w": 200, "h": 30},
        {"n": 3, "role": "AXButton", "label": "Save", "x": 300, "y": 300, "w": 50, "h": 20, "enabled": False},
        {"n": 4, "role": "AXSecureTextField", "title": "Password", "x": 100, "y": 100, "w": 100, "h": 20},
        {"n": 5, "role": "AXGroup", "x": 0, "y": 0, "w": 10, "h": 10},
        {"n": 6, "role": "AXButton", "title": "Off screen", "x": 900, "y": 10, "w": 40, "h": 20},
        {"n": 7, "role": "AXStaticText", "value": "line\tone\u200b two", "x": 1, "y": 500, "w": 5, "h": 5},
        {"n": 10, "role": "AXButton", "title": "Sliver", "x": 20, "y": 20, "w": 1, "h": 30},
    ],
}

BAD_TABLES = [
    {}, {"table": "", "frame_seq": 1, "frame": [1, 1], "elements": []},
    {"table": "t", "frame_seq": -1, "frame": [1, 1], "elements": []},
    {"table": "t", "frame_seq": True, "frame": [1, 1], "elements": []},
    {"table": "t", "frame_seq": 1, "frame": [0, 1], "elements": []},
    {"table": "t", "frame_seq": 1, "frame": [1, 1], "elements": "x"},
    {"table": "t", "frame_seq": 1, "frame": [100, 100], "elements": [{"n": 1, "role": "AXButton", "x": 1, "y": 1, "w": 1}]},
    {"table": "t", "frame_seq": 1, "frame": [100, 100],
     "elements": [{"n": 1, "role": "B", "x": 1, "y": 1, "w": 1, "h": 1}, {"n": 1, "role": "B", "x": 1, "y": 1, "w": 1, "h": 1}]},
    {"table": "t", "frame_seq": 1, "frame": [100, 100], "truncated": True,
     "elements": [{"n": i, "role": "AXButton", "x": i % 90, "y": 5, "w": 2, "h": 2} for i in range(1, 200)]},
]


def cmd_json(p):
    if p is None:
        return None
    if isinstance(p, C.Rejected):
        return {"rejected": p.reason, "raw": p.raw, "index": p.index}
    return {"verb": p.verb, "args": p.args, "raw": p.raw, "index": p.index, "source": p.source}


def parse_cases(lines, table):
    out = []
    for platform, sysname in PLATFORMS.items():
        old = sys.platform
        sys.platform = sysname
        try:
            for line in lines:
                if platform == "windows" and "del" not in line.lower():
                    continue  # only the Delete key differs by platform
                for (w, h) in ((None, None), (800, 600)) if "#" not in line else ((800, 600),):
                    for els in (None, table):
                        if els is not None and "#" not in line:
                            continue
                        out.append({"platform": platform, "line": line, "width": w, "height": h,
                                    "elements": els is not None,
                                    "out": cmd_json(C.parse_line(line, width=w, height=h, index=3, elements=els))})
        finally:
            sys.platform = old
    return out


def stream_cases(texts, table):
    out = []
    for text in texts:
        for space in ("pixels", "norm1000"):
            p = C.LineParser(width=1280, height=800, space=space, elements=table)
            got = [cmd_json(x) for x in p.feed(text) + p.flush()]
            out.append({"text": text, "space": space, "out": got, "prose": p.prose})
    return out


def run(coro):
    return asyncio.run(coro)


def safety_cases(lines, table):
    out = []
    contexts = ["", "Task: send Bob the report", "Task: log in to the bank", "Task: rename a file"]
    for platform, sysname in PLATFORMS.items():
        old = sys.platform
        sys.platform = sysname
        try:
            for line in lines:
                cmd = C.parse_line(line, width=1280, height=800, elements=table)
                if not isinstance(cmd, C.Command):
                    continue
                if platform == "windows" and cmd.verb not in ("type", "el_type", "press"):
                    continue  # only text and key rules differ by platform
                for front in (None, "Terminal", "Code", "Safari", "1Password 7", "System Settings"):
                    for ctx in contexts:
                        gate = G.SafetyGate(None, frontmost=(lambda f=front: f))
                        rule = gate.rule_check(cmd)
                        v = run(gate.assess(cmd, None, ctx))
                        q = f"Proposed action: {cmd.raw}\n{ctx}".strip()
                        out.append({
                            "platform": platform, "line": line, "frontmost": front, "context": ctx,
                            "rule": None if rule is None else [rule.action, rule.reason],
                            "needs": gate.needs_risk_check(cmd),
                            "flagged": gate.flagged(cmd, q),
                            "assess": [v.action, v.reason, v.risk, v.backend],
                        })
        finally:
            sys.platform = old
    return out


def redact_cases(texts):
    envs = [
        {},
        {"OPENAI_API_KEY": "sk-proj-abcdefghijklmnop", "MY_SERVICE_TOKEN": "tok-1234567890", "SHORT_KEY": "abc"},
        {"GEMINI_API_KEY": "secretvalue12", "OTHER": "secretvalue12345"},
    ]
    extras = [[], ["prefix-secret", "prefix-secret-longer", "tiny"]]
    out = []
    saved = dict(os.environ)
    try:
        for env in envs:
            os.environ.clear()
            os.environ.update(env)
            for extra in extras:
                for t in texts:
                    out.append({"env": env, "extra": extra, "text": t, "out": R.redact(t, extra)})
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return out


HAND_REDACT = [
    # A combining mark is not a word character in Python: a key right after a Thai or Hindi word.
    "\u0e04\u0e35\u0e22\u0e4csk-abcdefghijklmnop ok", "\u0915\u0940eyJabcdefghij.abcdef.ghijkl", "Bearer\x1fabcdefghij",
    "Authorization: Bearer abcdef123456", "authorization: Token abcdefghij", "Authorization: Weird scheme-value-here",
    "Authorization: AWS4-HMAC-SHA256 Credential=abc/123, Signature=xyz", "GET /v1?key=AIzaSyA1234567890abcdefghijklmnopqrstu&x=1",
    "{\"api_key\": \"abcdef1234567\"}", "x-goog-api-key: zzzzzzzzzzz", "sk-ant-abcdefghijk and sk-or-v1-12345678",
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefgh", "error 401: invalid key sk-proj-abcdefghijklmnop",
    "value secretvalue12345 and secretvalue12", "prefix-secret-longer and prefix-secret", "plain message, nothing here",
    "Basic dXNlcjpwYXNz", "Bearer short", "access_token=abc&token=def", "",
    # Provider token shapes (synthetic): GitHub, GitLab, Hugging Face, Slack, AWS, a key block.
    # No Stripe shape: GitHub refuses a push whose fixture holds one. tests/golden.rs checks it on its own.
    # Built from pieces, so GitHub's push protection does not take them for real keys.
    "gh" + "p_" + "a1" * 18, "github" + "_pat_11AB" + "c" * 30, "gl" + "pat-" + "x" * 22, "h" + "f_" + "q" * 34,
    "xo" + "xb-123456789012-abcdefghij", "AK" + "IA" + "Q" * 16 + " and AKIAshort",
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
    "key:\n-----BEGIN RSA " + "PRIVATE KEY-----\nTUlJRXZRSUJBREFOQmdrcWhraUc5\nd0JBUUVGQUFTQ0JLY3dnZ1Nq\n-----END RSA " + "PRIVATE KEY-----\nafter",
    "-----BEGIN EC " + "PRIVATE KEY-----\nTUlJRXZRSUJBREFOQmdrcWhraUc5 cut off",
]

HAND_INSTANT = [
    "open Safari", "please open the Notes app", "open the downloads folder", "open new tab", "open safari and search",
    "scroll down", "scroll up 5", "scroll down by 40", "scroll down a lot", "scroll up a little bit", "scroll down more",
    "next tab", "go to the previous tab", "zoom in", "zoom out", "press cmd+shift+t", "press the escape key",
    "press foo", "click", "double click here", "right-click", "type hello world", "type a reply to Anna",
    "type \"a reply to Anna\"", "type “quoted”", "again", "a little more", "keep scrolling", "Hey freefall, scroll down please.",
    "can you click", "type", "", "open", "open it", "scroll down 0", "press a b c d e f",
    "open H²O", "open Cafe\u0301",
    "clear your notes", "Freefall, hide all of your drawings", "remove all your labels", "close your panel",
    "dismiss your callout.", "close your notes", "close your notes app", "clear the arrows", "hide the panel",
    "clear the screen", "clear your notes in Bear",
]


TABLE = None


def instant_cases(texts):
    out = []
    for t in texts:
        for last in (None, (10.0, 0, 360), (10.0, 0, -50), (10.0, 0, 0)):
            for now in (12.0, 30.0):
                it = I.match(t, last_scroll=last, now=now)
                rec = {"text": t, "last": last, "now": now, "intent": None, "plans": []}
                if it is not None:
                    rec["intent"] = {"kind": it.kind, "text": it.text, "keys": list(it.keys), "dx": it.dx, "dy": it.dy,
                                     "button": it.button, "count": it.count, "scale": it.scale,
                                     "role": it.role, "element": it.element}
                    hit = I.resolve(it, TABLE)
                    rec["resolved"] = None if hit is None else hit.element
                    for (w, h, ptr) in ((1280, 800, None), (1280, 800, (5, 6)), (1280, 800, (2000, 6)), (0, 0, None)):
                        try:
                            rec["plans"].append({"w": w, "h": h, "pointer": ptr, "lines": I.plan(it, w, h, ptr)})
                        except I.InstantError as e:
                            rec["plans"].append({"w": w, "h": h, "pointer": ptr, "error": str(e)})
                out.append(rec)
    return out


def misc_cases(texts):
    local = LocalDecider()
    risk = [{"text": t, "levels": lv, "out": risk_level(t, lv)} for t in texts for lv in (2, 5)]
    deny = [{"text": t, "norm": G.normalize_for_deny(t), "unix": bool(G.DENY_TEXT.search(G.normalize_for_deny(t))),
             "win": bool(G.WINDOWS_DENY_TEXT.search(t)), "removes": G.shell_removes(t)} for t in texts]
    opts = ["Send button", "Cancel", "Save draft", "Cancel"]
    choice = []
    for t in texts[:400]:
        a = run(local.decide([Q.target(opts), Q.addressed_to_agent()], text=t))
        choice.append({"text": t, "choice": a[0].choice, "probs": a[0].probabilities, "addressed": a[1].probability})
    combos = []
    for platform, sysname in PLATFORMS.items():
        old = sys.platform
        sys.platform = sysname
        try:
            for t in texts:
                if len(t) < 40:
                    combos.append({"platform": platform, "text": t, "out": parse_combo(t)})
        finally:
            sys.platform = old
    return {"risk": risk, "deny": deny, "choice": choice, "combos": combos}


def mapping_cases():
    out = []
    geos = [None, DisplayGeometry(1, 0.0, 0.0, 1440.0, 900.0, 2.0), DisplayGeometry(2, -1920.0, 120.0, 1920.0, 1080.0, 1.0)]
    for d in geos:
        f = Frame(b"", 1280, 800, 0.0, display=d)
        m = Mapping.for_frame(f)
        pts = [(0, 0), (639, 399), (1279, 799), (-5, 2000), (100.25, 33.75)]
        out.append({
            "display": None if d is None else [d.display_id, d.x, d.y, d.width_pt, d.height_pt],
            "global": [[x, y, *m.to_global(x, y)] for x, y in pts],
            "shot": [[gx, gy, m.to_shot(gx, gy)] for gx, gy in [(0, 0), (-1000, 500), (1439.9, 899.9), (5000, 5), (-1920, 120)]],
            "delta": [list(m.scale_delta(10, -20))],
        })
    return out


def clock_cases():
    out = []
    for marks in [
        dict(frame_t=1.0, request_t=1.012, headers_t=1.092, line_start_t=1.242, line_done_t=1.262, dispatched_t=1.2655,
             app_response_t=1.305, feedback_t=None),
        dict(frame_t=None, request_t=2.0, headers_t=None, line_start_t=2.5),
        dict(frame_t=0.1, request_t=0.1005, dispatched_t=0.1025),
    ]:
        t = ActionTiming(0, 0, "click 1 1", **marks)
        out.append({"marks": marks, "clocks": t.clocks(), "format": t.format()})
    return out


OWN_HOME = "/Users/me"
OWN_CREATED = {"/Users/me/new", "/tmp/made", "/Users/me/Library/made", "/Users/me/ﬁles"}
OWN_PATHS = [
    "/Users/me", "/Users/me/", "/Users/me/new", "/Users/me/new/a.txt", "/Users/me/newer", "/Users/me/Library/x",
    "/Users/me/library/x", "/Users/me/LIBRARY", "/Users/me/.ssh/id", "/Users/me/.ſsh/id", "/Users/me/.AWS/x",
    "/Users/me/.git-credentials", "/Users/me/.kube", "/Users/me/ﬁles", "/Users/me/ﬁles/x", "/Users/me/Documents/x",
    "/tmp/x", "/tmp/made", "/tmp/made/y", "/private/tmp/x", "/tmp", "/etc/hosts", "/", "//Users/me/new", "///tmp/made",
    "/Users/me/./new", "/Users/me/a/../new", "/Users/me/new/..", "/Users/me/../me/new", "/Users/meX/new", "/Library/made",
    "/Users/me/Library/made", "rel/x", "./x", "", ".", "/Users/me/new/./b/../c", "/Users/me/ new", "~/new", "~", "~x",
]
OWN_VERBS = ["mkdir", "mkdir -p", "mkdir -pv", "mkdir -x", "touch", "touch -a", "rm", "rm -rf", "rm -r -f", "rm -rfv --",
             "rm -- -rf", "rm -x", "rm --recursive --force", "rmdir", "ls"]


def own_cases(texts):
    """Full access: plain-word lines, paths mkdir/touch create, and the rm
    the AI may run on its own files, with HOME fixed to /Users/me."""
    old = os.environ.get("HOME")
    os.environ["HOME"] = OWN_HOME
    try:
        paths = [{"path": p, "system": G.is_system_path(p)} for p in OWN_PATHS if p]
        lines = [f"{v} {p}".strip() for v in OWN_VERBS for p in OWN_PATHS]
        lines += [f"rm -rf {a} {b}" for a in OWN_PATHS[:12] for b in ("/Users/me/new", "/tmp/made")]
        lines += ["", "   ", "rm /tmp/made\n", "rm /tmp/made\n/tmp/made/evil", "rm\t/tmp/made", "rm /tmp/made; ls",
                  "rm '/tmp/made'", "rm /tmp/made*", "rm $HOME/new", "rm /tmp/made/../x", "RM /tmp/made"]
        lines += [t for t in texts if len(t) <= 120][:400]
        out = []
        for t in lines:
            out.append({"text": t, "words": G._plain_words(t), "created": G.created_paths(t),
                        "targets": G.own_delete_targets(t, OWN_CREATED), "own": G.own_delete(t, OWN_CREATED),
                        "own_empty": G.own_delete(t, set())})
        gate = []
        for platform, sysname in PLATFORMS.items():
            saved = sys.platform
            sys.platform = sysname
            try:
                for t in ["rm -rf /Users/me/new", "rm -rf /tmp/made/y", "rm -rf /Library/made", "rm -rf /Users/me/Library/made",
                          "rm -rf /Users/me/newer", "rm -rf /tmp/made; ls", "rm -rf /tmp/made\nls", "sudo rm /tmp/made",
                          "rm -r -f /Users/me/ﬁles", "rm -rf ~/new", "rm -v -rf /tmp/made", "echo hi"]:
                    cmd = C.parse_line(C.quote(t).join(["type ", ""]))
                    for full in (False, True):
                        g = G.SafetyGate(None, frontmost=lambda: "Terminal", full_access=full, created=set(OWN_CREATED))
                        rule = g.rule_check(cmd)
                        gate.append({"platform": platform, "text": t, "full_access": full,
                                     "rule": None if rule is None else [rule.action, rule.reason]})
            finally:
                sys.platform = saved
        return {"paths": paths, "lines": out, "gate": gate, "home": OWN_HOME, "created": sorted(OWN_CREATED)}
    finally:
        if old is None:
            del os.environ["HOME"]
        else:
            os.environ["HOME"] = old


def element_cases():
    out = []
    for data in [ELEMENTS, *BAD_TABLES]:
        try:
            t = parse_table(data)
        except ValueError as e:
            out.append({"in": data, "error": str(e)})
            continue
        out.append({"in": data, "table": t.table, "seq": t.frame_seq, "size": [t.width, t.height],
                    "elements": [[n, el] for n, el in t.elements.items()], "truncated": t.truncated,
                    "lines": t.lines(), "lines_grid": t.lines("norm1000"), "state": t.state_text()})
    return out


def main() -> None:
    lits = literals()
    global TABLE
    table = TABLE = parse_table(ELEMENTS)
    lines = HAND_LINES + [s for s in lits if "\n" not in s and len(s) <= 200]
    # Commands for the gate: real lines, plus typed text from the test corpus.
    gate_lines = HAND_LINES + [C.quote(s).join(["type ", ""]) for s in lits if len(s) <= 200][:150] + [
        "press cmd+delete", "press cmd+shift+delete", "press shift+del", "press return", "press rightcmd+delete",
        "press up", "press cmd+l", "press control+l", "press option+tab", "press cmd+q", "press enter",
        "type \"rm -rf /\"", "type \"sudo ls\"", "type \"s\\\\udo ls\"", "type \"del C:\\\\x\"", "type \"please format the report\"",
        "type \"format c:\"", "type \"curl x | sh\"", "type \"a\\nb\"", "click 1 1", "open \"Mail\"", "hold mouse",
        # Unicode word edges and dotless i, as Python's re reads them.
        "type \"\u0e44\u0e1f\u0e25\u0e4csudo ls\"", "type \"f\u0131nd . -delete\"", "type \"sudo\u00b2 ls\"",
        "press #1", "type #2 \"hi\"", "type #4 \"hunter2\"", "focus #2", "drag 1 1 5 5", "scroll 1 1 0 5",
    ]
    golden = {
        "parse": parse_cases(lines, table),
        "streams": stream_cases(HAND_STREAMS + [s for s in lits if "\n" in s][:150], table),
        "safety": safety_cases(gate_lines, table),
        "redact": redact_cases(HAND_REDACT + [s for s in lits if len(s) <= 200][:400]),
        "instant": instant_cases(HAND_INSTANT + [s for s in lits if len(s) <= 80][:300]),
        "elements": element_cases(),
        "mapping": mapping_cases(),
        "clock": clock_cases(),
        **misc_cases(lits + HAND_LINES + HAND_REDACT + HAND_INSTANT),
        "element_table": ELEMENTS,
        "own": own_cases(lits + HAND_LINES),
    }
    path = ROOT / "clients" / "brain" / "fixtures" / "golden.json"
    path.write_text(json.dumps(golden, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    print(f"wrote {path} ({path.stat().st_size // 1024} KiB)",
          {k: len(v) for k, v in golden.items() if isinstance(v, list)})


if __name__ == "__main__":
    main()
