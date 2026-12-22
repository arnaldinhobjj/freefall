"""A stand-in for the Claude Code CLI, for tests only. No model, no network.

Speaks what Freefall uses: `auth status` and print mode with JSON lines on
stdin and stdout. Like the real CLI it prints nothing until it has a message.
It refuses to run unless Freefall's lockdown is on the command line.

Environment:
  CLAUDE_STUB_LOG   JSONL file: argv, environment names and every message received
  CLAUDE_STUB_MODE  text (default) | tool | tools-on | mcp-on | permission | hang | hang-first | child |
                    signed-out | limit | refusal | cut | restart | plain | old | offline | no-tool-list | crash
"""
import json
import os
import subprocess
import sys
import time

MODE = os.environ.get("CLAUDE_STUB_MODE", "text")
LOG = os.environ.get("CLAUDE_STUB_LOG")


def log(entry):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), **entry}) + "\n")


def out(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def event(**ev):
    out({"type": "stream_event", "event": ev})


def start():
    event(type="message_start", message={"usage": {"input_tokens": 2, "cache_read_input_tokens": 1000}})
    event(type="content_block_start", index=0, content_block={"type": "text", "text": ""})


def say(text):
    event(type="content_block_delta", index=0, delta={"type": "text_delta", "text": text})


def stop(reason="end_turn"):
    event(type="message_delta", delta={"stop_reason": reason}, usage={"output_tokens": 12})
    event(type="message_stop")


def failed(kind, text):
    out({"type": "assistant", "error": kind, "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}})
    out({"type": "result", "subtype": "success", "is_error": True, "result": text})


def locked_down(args):
    pairs = dict(zip(args, args[1:], strict=False))
    return (pairs.get("--tools") == "" and pairs.get("--setting-sources") == "" and "--system-prompt" in pairs
            and pairs.get("--input-format") == pairs.get("--output-format") == "stream-json"
            and {"--print", "--strict-mcp-config", "--safe-mode", "--no-session-persistence"} <= set(args)
            and "--mcp-config" not in args and os.listdir(".") == [])


def main():
    args = sys.argv[1:]
    log({"argv": args, "env": sorted(os.environ), "cwd": os.getcwd()})
    if args[:2] == ["auth", "status"]:
        print(json.dumps({"loggedIn": MODE != "signed-out", "email": "someone@example.com"}))
        return 0
    if MODE == "old":
        print("error: unknown option '--safe-mode'", file=sys.stderr)
        return 1
    if not locked_down(args):
        print("stub: not locked down", file=sys.stderr)
        return 3
    if MODE == "crash":
        return 1
    line = sys.stdin.readline()
    if not line:
        return 0
    log({"in": json.loads(line)})
    if MODE == "hang-first":
        time.sleep(60)
    if MODE != "no-tool-list":
        out({"type": "system", "subtype": "init", "tools": ["Bash"] if MODE == "tools-on" else [],
             "mcp_servers": [{"name": "x", "status": "connected"}] if MODE == "mcp-on" else []})
    if MODE == "signed-out":
        failed("authentication_failed", "Not logged in · Please run /login")
    elif MODE == "limit":
        failed("rate_limit", "You've hit your session limit · resets 3pm")
    elif MODE == "offline":
        for n in range(1, 4):
            out({"type": "system", "subtype": "api_retry", "attempt": n, "error": "unknown", "error_status": None})
        time.sleep(60)
    elif MODE == "permission":
        out({"type": "control_request", "request_id": "1", "request": {"subtype": "can_use_tool", "tool_name": "Bash"}})
    elif MODE == "plain":
        out({"type": "assistant", "message": {"model": "m", "content": [{"type": "text", "text": "press cmd+t"}]}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "press cmd+t"})
    else:
        start()
        say("press cmd")
        if MODE == "tool":
            event(type="content_block_start", index=1, content_block={"type": "tool_use", "name": "Bash"})
        if MODE == "child":
            child = subprocess.Popen(["sleep", "60"])
            log({"child": child.pid})
        say("+t\n")
        if MODE in ("hang", "child"):
            time.sleep(60)
        if MODE == "restart":
            start()
        say('done "opened')
        if MODE == "cut":
            stop("max_tokens")
        elif MODE == "refusal":
            stop("refusal")
        else:
            say(' a tab"')
            stop()
        out({"type": "result", "subtype": "success", "is_error": False, "result": ""})
    sys.stdin.read()  # like the real CLI: stay until stdin closes
    return 0


if __name__ == "__main__":
    sys.exit(main())
