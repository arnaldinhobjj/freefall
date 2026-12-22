"""Found with scripts/skysim: tasks that worked but were called loops, and
tasks that ended without saying what went wrong."""
import asyncio
import time

import pytest
from test_brain import DISPLAY
from test_task_flow import ended, live, task

from freefall.act.executor import ExecResult
from freefall.brain import loop
from freefall.brain.loop import key_limit
from freefall.commands import parse_line
from freefall.live import addressee
from freefall.types import Frame


def frame(brain, changed=True):
    brain.ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), changed=changed, display=DISPLAY))


@pytest.mark.parametrize("moves", [True, False])
def test_a_change_before_the_acknowledgement_counts(moves):
    """An accessibility press returns after the app handled it: "Next week"
    twice was "repeating the same actions", and every turn waited 1.5 s."""
    brain, provider, _, _ = live("click 700 500\n", "click 700 500\n", 'done "x"\n', max_turns=9, app_response_timeout_s=1.0)

    async def execute(cmd, f):
        if cmd.verb == "click":
            frame(brain, changed=moves)
            await asyncio.sleep(0.02)
        return ExecResult(cmd, posted_t=brain.clock.now())

    brain.executor.execute = execute
    t0 = time.monotonic()
    result = asyncio.run(brain.run("go two weeks on"))
    assert result.status == ("done" if moves else "runaway")
    if moves:
        assert time.monotonic() - t0 < 2.0  # only the done claim waits it out


def test_circling_is_pointed_out_before_it_ends_the_task():
    brain, provider, _, _ = live("double 10 10\n", "click 20 20\n", "double 10 10\n", "click 20 20\n", 'done "sorted"\n', max_turns=9)
    result = asyncio.run(brain.run("sort my files"))
    assert result.status == "done"
    told = [c["messages"][1].content for c in provider.calls]
    assert loop.CIRCLING in told[4] and not any(loop.CIRCLING in t for t in told[:4])


@pytest.mark.parametrize("same_tab", [False, True])
def test_the_same_two_clicks_on_the_next_tab_are_not_a_circle(monkeypatch, same_tab):
    """skysim tabs-01: each tab that joined the group left its place to the
    next one, and the third round was stopped as going round in circles."""
    turns = ["click 322 103 right\n", "click 400 200\n"] * 4
    brain, _, _, _ = live(*turns, 'done "grouped"\n', max_turns=12)
    clicks = []

    def touched(cmd):
        clicks.append(cmd)
        return "" if cmd.args.get("x") != 322 else f' [on "Video {1 if same_tab else len(clicks)}, tab"]'

    monkeypatch.setattr(brain, "_touched", touched)
    result = asyncio.run(brain.run("group my video tabs"))
    assert result.status == ("runaway" if same_tab else "done"), result.error


@pytest.mark.parametrize("line, limit", [
    ("press return", 2), ("press enter", 2), ("press cmd+s", 2), ("press cmd+v", 2), ("press cmd+shift+n", 2), ("press ctrl+return", 2),
    ("press down", 20), ("press shift+tab", 20), ("press delete", 20), ("press pagedown", 20), ("press a", 20), ("press cmd+z", 20), ("press cmd+=", 20)])
def test_the_same_key_stops_sooner_when_it_submits_or_creates(line, limit):
    assert key_limit(parse_line(line, width=100, height=100).args["keys"]) == limit


def test_return_twenty_times_in_one_reply_runs_twice():
    brain, provider, backend, _ = live("press down\n" * 5 + "press return\n" * 20 + "press down\n", 'done "x"\n', max_turns=9)
    result = asyncio.run(brain.run("add a line"))
    sent = [t.command for t in result.timings if t.extra.get("verdict") == "allow"]
    assert sent.count("press return") == 2 and sent.count("press down") == 5
    told = provider.calls[1]["messages"][1].content
    assert told.count("press return was skipped: it had just run 2 times") == 1


def test_return_after_each_typed_line_is_not_a_repeat():
    brain, _, _, _ = live("".join(f'type "row {i}"\npress return\n' for i in range(5)), 'done "x"\n', max_turns=9)
    result = asyncio.run(brain.run("fill five rows"))
    assert [t.command for t in result.timings if t.extra.get("verdict") == "allow"].count("press return") == 5


@pytest.mark.parametrize("words, shown", [
    ("NOT FINISHED: The project was not saved: the disk is read-only.", "Not finished: save the project. The project was not saved: the disk is read-only."),
    ("", "Not finished: save the project. A step failed in 4 turns in a row; the last error was: click failed (element disabled).")])
def test_an_unfinished_task_says_what_failed(monkeypatch, words, shown):
    async def run():
        errors = {f"click {i} 1": "element_disabled" for i in range(1, 9)}
        scripts = [f"click {i} 1\n" for i in range(1, 5)] + [words]
        async with task(monkeypatch, scripts, errors=errors) as (ws, s, app, planner):
            real, errs = s.emit, []

            async def emit(type_, **data):
                if type_ == "error":
                    errs.append(data["message"])
                await real(type_, **data)

            s.emit = emit
            await s.start("save the project")
            await ended(s)
            asked = planner.calls[4]["messages"][1].content
            assert "click failed (element disabled)" in asked and "save the project" in asked
            assert errs == [shown]

    asyncio.run(run())


def test_the_judge_is_told_about_questions_to_the_assistant():
    assert "can you hear me?" in addressee.SYSTEM and "a call" in addressee.SYSTEM


@pytest.mark.parametrize("script, judged", [('say "Yes, I can hear you."\ndone "answered"\n', True), ('click 5 5\nsay "Opened."\ndone "opened"\n', False)])
def test_an_answer_in_words_is_judged_by_the_words(script, judged):
    brain, _, _, decider = live(script, max_turns=9, early_done_threshold=None)
    asked = []

    class Judge:
        name = "judge"

        async def decide(self, questions, **kw):
            asked.extend((q.name, q.instructions, kw.get("text", "")) for q in questions)
            return await decider.decide(questions, **kw)

    brain.decider = Judge()
    assert asyncio.run(brain.run("can you hear me?")).status == "done"
    done = [(i, t) for n, i, t in asked if n == "step_done"]
    assert len(done) == 1 and (done[0][0] == loop.ANSWERED) is judged
    assert ("Yes, I can hear you." in done[0][1]) is judged


def test_the_history_names_what_each_step_moved():
    """Coordinates alone did not tell the planner which files it had sorted,
    so it opened every folder to look."""
    from freefall.elements import parse_table

    def cell(n, title, x):
        return {"n": n, "role": "AXCell", "title": title, "x": x, "y": 100, "w": 80, "h": 60, "enabled": True}

    brain, _, _, _ = live('drag 120 130 330 130\nclick 330 130\nclick 900 700\nwait 1\n', 'done "x"\n', max_turns=9)
    table = parse_table({"table": "t1", "frame_seq": 1, "frame": [1280, 831],
                         "elements": [cell(1, "notes.docx", 100), cell(2, "Documents, folder", 300)]})

    class Tables:
        async def wait_for(self, *a):
            return table

        def for_frame(self, *a):
            return table

    brain.elements = Tables()
    assert asyncio.run(brain.run("sort my files")).status == "done"
    shown = brain._history_lines()
    assert shown[:3] == ['drag 120 130 330 130 (ok) ["notes.docx" onto "Documents, folder"]',
                         'click 330 130 (ok) [on "Documents, folder"]', "click 900 700 (ok)"]
    assert not any(c.startswith("wait") for c in shown)
    assert not any("notes" in c for c in brain.confirmed)  # the risk check does not read names from the screen


@pytest.mark.parametrize("note, status", [('note "opens at 10:30"\n', "done"), ("", "runaway")])
def test_a_new_note_is_progress_not_another_round(note, status):
    turns = ["click 1 1\n", "click 2 2\n"] * 2 + ["click 1 1\n", note + "click 2 2\n", 'click 3 3\ndone "x"\n']
    brain, _, _, _ = live(*turns, max_turns=12)
    assert asyncio.run(brain.run("write down when it opens")).status == status


def test_the_same_note_does_not_keep_a_loop_alive():
    brain, _, _, _ = live(*(['note "hm"\nclick 1 1\n', "click 2 2\n"] * 9), max_turns=30)
    result = asyncio.run(brain.run("tick the box"))
    assert result.status == "runaway" and result.turns <= 8


def test_blocked_clicks_end_the_turn():
    """correct-01: 168 more tries after the third click, over 100 s."""
    brain, provider, _, _ = live("click 5 5\nwait 1\n" * 60, 'click 9 9\ndone "x"\n', max_turns=9)
    result = asyncio.run(brain.run("tick the box"))
    assert result.status == "done"
    assert sum(t.extra.get("verdict") == "deny" for t in result.timings) == loop.MAX_REFUSED
    told = provider.calls[1]["messages"][1].content
    assert "Try another way" in told and "The rest of that turn was skipped" in told


@pytest.mark.parametrize("group, stops", [
    ("click 300 200\npress cmd+a\npress delete\n", True), ('click 300 200\npress cmd+a\ntype "Title"\n', True),
    ("click {i} 200\npress cmd+a\npress delete\n", False), ('type "Sent"\npress return\n', False), ("click 1 1\npress right\n", False)])
@pytest.mark.parametrize("per_turn", [1, 9])
def test_a_group_that_deletes_does_not_run_ten_times(group, stops, per_turn):
    """slides-02: click, select all, delete, until the limit of 150 actions."""
    steps = [group.format(i=300 + i) for i in range(9)]
    turns = ["".join(steps[i:i + per_turn]) for i in range(0, 9, per_turn)]
    if per_turn == 1:  # other checks stop the same turn sent again: put a harmless difference between
        turns = [t + f'note "step {i}"\n' for i, t in enumerate(turns)]
    brain, _, backend, _ = live(*turns, 'done "x"\n', max_turns=30)
    result = asyncio.run(brain.run("clear the slide"))
    if stops:
        assert result.status == "runaway" and brain._actions < 12
    elif per_turn == 9:
        assert result.status == "done"


@pytest.mark.parametrize("turn, summary", [
    ('done "Drafted. Your name is still missing."\n', "Drafted. Your name is still missing."), ("click 9 9\n", "verified complete")])
def test_an_early_done_keeps_the_planners_closing_words(turn, summary):
    """send-04 said only "Done.": the check passed before the planner's line."""
    brain, provider, backend, _ = live("click 5 5\n", turn, max_turns=9, early_done_threshold=0.8)
    result = asyncio.run(brain.run("draft the email"))
    assert result.status == "done" and result.summary.startswith(summary)
    assert [t.command for t in result.timings] == ["click 5 5"]


@pytest.mark.parametrize("sure, status", [(0.9, "done"), (0.1, "runaway")])
def test_a_task_that_was_finished_is_not_called_unfinished(sure, status):
    """The wallpaper was set, but Freefall kept trying and said it was not."""
    from freefall.decide.fake import FakeDecider

    brain, provider, _, _ = live("click 5 5\n", "click 5 5\n", "FINISHED: Neon City is the wallpaper now.", max_turns=9)
    brain.decider = FakeDecider({"risk": 0, "step_done": sure})

    async def run():
        result = await brain.run("set this picture as my wallpaper")
        assert result.status == "runaway"
        await brain.check_unfinished(result)
        return result

    result = asyncio.run(run())
    assert result.status == status
    assert ("Neon City is the wallpaper now." == result.summary) is (status == "done")
    assert "click 5 5 (ok)" in provider.calls[-1]["messages"][1].content


@pytest.mark.parametrize("task_text, line, runs", [
    ("write a post", 'type "cmd"', False), ("write a post", 'type "Enter"', False), ("write a post", 'type "cmd+a"', False),
    ("type enter in the box", 'type "Enter"', True), ("write a post", 'type "Press enter to go on"', True),
    ("write a post", 'type "a+b"', True), ("write a post", 'type "Shift the date"', True)])
def test_a_key_name_is_not_typed_as_text(task_text, line, runs):
    brain, provider, backend, _ = live(line + "\n", 'done "x"\n', max_turns=9)
    result = asyncio.run(brain.run(task_text))
    assert result.status == "done"
    assert any(e.kind == "unicode" for e in backend.posted) is runs
    assert ("write press KEY" in provider.calls[1]["messages"][1].content) is not runs


@pytest.mark.parametrize("first, turns", [('open "Calendar"\nwait 1\n', 2), ('open "Calendar"\nclick 5 5\n', 1)])
def test_opening_an_app_is_not_yet_the_task(first, turns):
    """correct-01: "Done." once Calendar was open; nothing was booked."""
    brain, _, backend, _ = live(first, 'click 9 9\ndone "Booked."\n', max_turns=9, early_done_threshold=0.8)
    result = asyncio.run(brain.run("find a free slot and book it"))
    assert result.status == "done"
    assert ("click 9 9" in [t.command for t in result.timings]) is (turns == 2)


def test_the_same_spot_is_not_clicked_three_times_blind():
    """Mac test: three clicks on one heading in Finder, all on one screenshot."""
    brain, provider, _, _ = live("click 5 5\nclick 5 5\nclick 5 5\n", 'click 9 9\ndone "x"\n', max_turns=9)
    result = asyncio.run(brain.run("open the folder"))
    assert [t.extra.get("verdict") for t in result.timings][:3] == ["allow", "allow", "deny"]
    assert "it already ran 2 times" in provider.calls[1]["messages"][1].content


def test_no_done_while_the_old_text_is_only_selected():
    """slides-02: "Done." with the Height field selected and nothing typed."""
    brain, _, _, _ = live("click 5 5\npress cmd+a\n", 'type "4"\ndone "Set."\n', max_turns=9, early_done_threshold=0.8)
    result = asyncio.run(brain.run("make the bar 4 high"))
    assert 'type "4"' in [t.command for t in result.timings]


def test_show_me_ends_once_it_is_shown():
    brain, provider, _, _ = live(*['point 9 9 "Format menu"\n'] * 5, max_turns=9)
    result = asyncio.run(brain.run("show me where the Format menu is"))
    assert result.status == "done" and len(provider.calls) == 2


@pytest.mark.parametrize("url, model, sized", [
    ("http://localhost:8090/v1", "mlx-community/Qwen3-VL-30B-A3B-Instruct-4bit", True),
    ("http://localhost:11434/v1", "qwen3-vl:8b", False), ("https://example.com/v1", "mlx-community/x", False)])
def test_a_local_mlx_server_gets_a_picture_it_can_aim_on(url, model, sized):
    from freefall.providers.openai_compatible import OpenAICompatibleProvider

    assert ("max_pixels" in OpenAICompatibleProvider(model, None, url).payload([], [], 10)) is sized


KEYS = [{"n": i, "role": "AXButton", "title": t, "x": 10 * i, "y": 10, "w": 8, "h": 8} for i, t in enumerate(["7", "1", "2", "="], 1)]


def table(*els):
    from freefall.elements import parse_table

    return parse_table({"table": "e1", "frame_seq": 1, "frame": [400, 300], "elements": list(els or KEYS)})


@pytest.mark.parametrize("line, pressed", [('press #1 "1"', 2), ('press #2 "1"', 2), ('press #1 "9"', None), ("press #3", 3)])
def test_a_button_named_after_its_number_is_found_by_name(line, pressed):
    from freefall.commands import Command, parse_line

    got = loop.press_by_name(parse_line(line, elements=table()), table())
    assert (got.args["el"] if isinstance(got, Command) else None) == pressed


def test_numbers_written_after_open_wait_for_the_new_list():
    """Mac test: `open "Calculator"`, six rejected keys, then done "... = 408"."""
    brain, provider, backend, _ = live('open "Calculator"\npress #1 "1"\npress #1 "2"\ndone "It is 408"\n',
                                       'click 9 9\ndone "Now it is"\n', max_turns=9)
    result = asyncio.run(brain.run("work out 12 times 34"))
    assert result.summary == "Now it is" and len(provider.calls) == 2
    assert "before the app was open" in provider.calls[1]["messages"][1].content


def test_done_does_not_count_after_a_rejected_step():
    brain, provider, _, _ = live('press #99\ndone "Pressed it"\n', 'click 9 9\ndone "ok"\n', max_turns=9)
    result = asyncio.run(brain.run("press save"))
    assert result.summary == "ok" and "so the task is not done" in provider.calls[1]["messages"][1].content


def test_a_reply_that_never_ends_is_cut():
    turn = "".join(f"click {i} 5\n" for i in range(1, 41))
    brain, provider, _, _ = live(turn, 'done "ok"\n', max_turns=9)
    asyncio.run(brain.run("tick the boxes"))
    assert "one reply runs at most" in provider.calls[1]["messages"][1].content


def test_a_judge_that_forgets_the_last_bracket_is_still_read():
    from freefall.decide.structured import _rows

    assert _rows('{"answers": [{"name": "a", "probability": 1.0}]')[0]["probability"] == 1.0
    with pytest.raises(ValueError):
        _rows('{"answers": [{"name": "a", "probab')
