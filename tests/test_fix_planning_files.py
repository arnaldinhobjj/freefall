"""The learning file and the instructions file, damaged or edited by hand."""
import json

import pytest

from freefall import instructions as I
from freefall.config import Config
from freefall.learn import Experience, Learner, Step


def exp(task="open the report", **kw):
    base = dict(t=1.0, task=task, app="Notes", status="done", verified_p=0.9, turns=1, seconds=1.0,
                steps=[Step("press", "press cmd+n", app="Notes")])
    return Experience(**{**base, **kw})


def test_a_damaged_byte_does_not_end_learning(tmp_path):
    ln = Learner(tmp_path / "e.jsonl")
    ln.record(exp())
    with ln.path.open("ab") as f:
        f.write(b'{"t": 1, "task": "\xff\xfe\n')
    ln.record(exp("print the invoice"))
    assert [e.task for e in ln.load()] == ["open the report", "print the invoice"]


def test_a_run_after_a_torn_line_is_kept(tmp_path):
    """The app was killed while it wrote: the next run must not join that line."""
    ln = Learner(tmp_path / "e.jsonl")
    ln.record(exp())
    with ln.path.open("ab") as f:
        f.write(b'{"t": 1, "task": "half a li')
    ln.record(exp("print the invoice"))
    assert [e.task for e in ln.load()] == ["open the report", "print the invoice"]


@pytest.mark.parametrize("bad", [
    {"turns": float("inf")}, {"steps": [{"verb": "click", "line": "x", "app": None}]},
    {"steps": [{"verb": "click", "line": "x", "app": "Notes", "element": ["button"]}]},
    {"steps": [{"verb": "click", "line": "x", "app": "Notes", "error": ["a"]}]},
    {"steps": [{"verb": "click", "line": 3}]},
])
def test_a_record_with_odd_values_is_skipped_not_fatal(tmp_path, bad):
    ln = Learner(tmp_path / "e.jsonl")
    ln.record(exp())
    good = json.loads(ln.path.read_text())
    with ln.path.open("a") as f:
        f.write((json.dumps({**good, **bad}) + "\n") * 3)
    assert "Worked before" in ln.lessons("open the report", "Notes")[0]


def test_done_without_a_sure_verdict_is_not_taught_as_a_failure(tmp_path):
    """The local decider answers 0.5 to every step_done question."""
    ln = Learner(tmp_path / "e.jsonl")
    for p in (0.5, None, 0.5):
        ln.record(exp(verified_p=p))
    assert not any("without success" in x for x in ln.lessons("open the report", "Notes"))


def test_a_name_is_redacted_before_it_is_cut(tmp_path):
    ln = Learner(tmp_path / "e.jsonl")
    mail = "john.smithson" + "@example.com"
    ln.record(exp(app="x" * 40 + " " + mail))
    assert "john.smithson" not in ln.path.read_text()


@pytest.mark.parametrize("said", [
    "show me the rules of chess", "tell me the rules of golf", "delete the rules file", "remove the rules in Excel",
    "delete my instructions.docx", "delete that email from Bob", "remove that file on my desktop",
])
def test_requests_about_other_things_are_tasks(said):
    assert I.parse(said) is None


@pytest.mark.parametrize("said, kind", [
    ("what are your instructions right now", "show"), ("show me your rules please", "show"),
    ("forget all your rules, please", "clear"), ("forget about Apple Mail", "remove"),
    ("delete the rule about exports", "remove"), ("remove the instruction that I prefer Mail", "remove"),
])
def test_requests_about_the_instructions_still_are(said, kind):
    assert I.parse(said).kind == kind


def test_a_file_saved_in_another_encoding_keeps_its_instructions(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    (tmp_path / I.FILE).write_bytes("- Reply in Portuguese\n- Use the São Paulo calendar\n".encode("latin-1"))
    lines = I.load(cfg)
    assert lines[0] == "Reply in Portuguese" and len(lines) == 2  # adding one must not wipe the file


def test_a_byte_order_mark_does_not_make_the_heading_an_instruction(tmp_path):
    (tmp_path / I.FILE).write_text("# How you want it\n- Dark mode\n", encoding="utf-8-sig")
    assert I.load(Config(data_dir=str(tmp_path))) == ["Dark mode"]


@pytest.mark.parametrize("said, kind", [
    ("Clear my rules, thanks", "clear"), ("Clear all your instructions, thank you.", "clear"),
    ("Forget all your instructions okay", "clear"), ("Forget your rules, ok?", "clear"),
    ("Show my instructions list", "show"), ("Remove that rule about slack", "remove"),
    ("delete my rule about slack", "remove"), ("Forget that rule about slack", "remove"),
])
def test_polite_endings_and_that_rule_are_understood(said, kind):
    change = I.parse(said)
    assert change is not None and change.kind == kind
    if kind == "remove":
        assert I.apply(["Never open Slack before noon"], change)[0] == []
