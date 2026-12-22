"""Plan tier (safety/plan.py) and run-log scrubbing (telemetry.scrub)."""
import asyncio
import json
import sys

import pytest

from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate
from freefall.safety.plan import check_plan, default_guard
from freefall.telemetry import Telemetry, read_run, scrub

SELECT_ALL = "press control+a" if sys.platform == "win32" else "press cmd+a"


def run_lines(gate, lines):
    out = []
    for line in lines:
        out.append(asyncio.run(gate.check(parse_line(line))))
    return out


def gate(**kw):
    return SafetyGate(FakeDecider({"risk": 0}), **kw)


def test_split_shell_text_is_denied():
    # Neither half matches a deny rule on its own (Windows denies a bare
    # "rm" too), but together they type "rm -rf ~".
    verdicts = run_lines(gate(), ['type "r"', 'type "m -rf ~"'])
    assert verdicts[0].action == "allow"
    assert verdicts[1].action == "deny"
    assert "plan" in verdicts[1].reason


def test_split_sudo_is_denied():
    assert run_lines(gate(), ['type "su"', 'type "do reboot"'])[1].action == "deny"


def test_return_starts_a_new_line():
    verdicts = run_lines(gate(), ['type "rm -r"', "press return", 'type "f ~"'])
    assert verdicts[2].action == "allow"


def test_click_elsewhere_starts_a_new_line():
    verdicts = run_lines(gate(), ['type "rm -r"', "click 10 10", 'type "f ~"'])
    assert verdicts[2].action == "allow"


def test_terminal_opened_by_plan_asks_before_typing():
    verdicts = run_lines(gate(), ['open "Terminal"', 'type "ls"'])
    assert verdicts[1].action == "confirm"
    assert "terminal this plan opened" in verdicts[1].reason


def test_terminal_rule_follows_confirmations_off():
    verdicts = run_lines(gate(confirmations=False), ['open "Terminal"', 'type "ls"'])
    assert verdicts[1].action == "allow"


def test_other_app_opened_does_not_ask():
    assert run_lines(gate(), ['open "Notes"', 'type "hello"'])[1].action == "allow"


def test_select_all_then_erase_asks():
    verdicts = run_lines(gate(), [SELECT_ALL, "press backspace"])
    assert verdicts[1].action == "confirm"
    assert "everything selected" in verdicts[1].reason


def test_select_all_then_type_asks():
    assert run_lines(gate(), [SELECT_ALL, 'type "x"'])[1].action == "confirm"


def test_erase_without_select_all_is_fine():
    assert run_lines(gate(), ['type "abc"', "press backspace"])[1].action == "allow"


def test_denied_line_is_not_remembered():
    g = gate()
    verdicts = run_lines(g, ['type "sudo"', 'type " ls"'])
    assert verdicts[0].action == "deny"
    assert g.plan.typed == " ls"  # the denied "sudo" did not run, so it is not part of the line


def test_check_plan_whole_list():
    g = SafetyGate(None)
    plan = [parse_line(x) for x in ['click 5 5', 'type "rm -"', 'type "rf /"', "press return"]]
    hit = check_plan(plan, default_guard(g))
    assert hit is not None and hit[0] == 2 and hit[1].action == "deny"
    assert check_plan([parse_line('type "hello"')], default_guard(g)) is None


# --------------------------------------------------------------- run logs


def test_scrub_typed_text_and_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-testsecretvalue123456")
    rec = scrub({
        "raw": 'type "hunter2"',
        "commands": ['type #3 "my password"', "click 1 2"],
        "context": 'Confirmed commands: type "secret" (ok)',
        "error": "401 for key sk-testsecretvalue123456",
        "n": 3,
    })
    assert rec["raw"] == 'type "[typed 7 chars]"'
    assert rec["commands"] == ['type #3 "[typed 11 chars]"', "click 1 2"]
    assert "secret" not in rec["context"]
    assert "sk-test" not in rec["error"]
    assert rec["n"] == 3


def test_scrub_escaped_quotes():
    assert scrub({"raw": r'type "a \"b\" c"'})["raw"] == 'type "[typed 9 chars]"'


def test_zero_retention_drops_free_text():
    rec = scrub({"type": "turn", "status": "ok", "summary": "Sent Bob the report", "context": "Task: x",
                 "timing": {"clocks": {"total": 120.0}, "verdict": "allow"}}, zero_retention=True)
    assert rec["summary"] == "[omitted]" and rec["context"] == "[omitted]"
    assert rec["status"] == "ok" and rec["timing"] == {"clocks": {"total": 120.0}, "verdict": "allow"}


def test_telemetry_writes_scrubbed(tmp_path):
    t = Telemetry(tmp_path, SessionClock(), session_id="s1")
    t.event("rejected", raw='type "letmein"')
    t.close()
    text = (tmp_path / "s1.jsonl").read_text()
    assert "letmein" not in text
    assert read_run(tmp_path / "s1.jsonl")[0]["raw"] == 'type "[typed 7 chars]"'


def test_telemetry_zero_retention(tmp_path):
    t = Telemetry(tmp_path, SessionClock(), session_id="s2", zero_retention=True)
    t.event("run_done", status="done", summary="Paid the invoice", turns=2)
    t.close()
    rec = json.loads((tmp_path / "s2.jsonl").read_text())
    assert rec["summary"] == "[omitted]" and rec["turns"] == 2 and rec["status"] == "done"


def test_zero_retention_config_from_env(monkeypatch):
    from freefall.config import load_config

    monkeypatch.setenv("FREEFALL_ZERO_RETENTION", "1")
    assert load_config(path=None).zero_retention is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths")
def test_zero_retention_keeps_created_paths_in_memory(tmp_path):
    from freefall.config import Config
    from freefall.server.session import Session

    cfg = Config(data_dir=str(tmp_path), zero_retention=True)
    s = Session(cfg)
    assert s.created_paths.path is None


def test_scrub_other_typed_forms():
    # Single quotes, bare text, `write` and an element number are scrubbed too,
    # and scrubbing twice changes nothing.
    assert scrub({"raw": "type 'x y'"})["raw"] == 'type "[typed 3 chars]"'
    assert scrub({"raw": "write hello there"})["raw"] == 'write "[typed 11 chars]"'
    once = scrub({"raw": "type #2 hello"})["raw"]
    assert once == 'type #2 "[typed 5 chars]"'
    assert scrub({"raw": once})["raw"] == once


def test_wire_gate_reports_plan_block():
    # The safety event the app sees carries the plan block, not the earlier allow.
    from types import SimpleNamespace

    from freefall.server.dispatch import WireGate

    events = []

    async def emit(kind, **data):
        events.append((kind, data))

    cfg = SimpleNamespace(risk_threshold=0.7, risk_timeout_s=1.0, risk_check="mutating", risk_remote="flagged")
    s = SimpleNamespace(cfg=cfg, mode="dry-run", held=set(), cmd_id="c1", emit=emit, send_hold=False, finding=False)
    g = WireGate(s, FakeDecider({"risk": 0}))
    for line in ('type "r"', 'type "m -rf ~"'):
        asyncio.run(g.check(parse_line(line)))
    outcomes = [d["outcome"] for k, d in events if k == "computer.safety.finished"]
    assert outcomes == ["allow", "block"]
    assert "plan" in events[-1][1]["reason"]


def test_command_that_did_not_run_leaves_plan_state():
    g = gate()
    first = parse_line('type "r"')
    asyncio.run(g.check(first))
    g.not_run(first)  # e.g. stale_target: nothing was typed
    assert g.plan.typed == ""
    # A later command was observed: the earlier one is not undone.
    a, b = parse_line('type "a"'), parse_line('type "b"')
    asyncio.run(g.check(a))
    asyncio.run(g.check(b))
    g.not_run(a)
    assert g.plan.typed == "ab"
