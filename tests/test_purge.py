"""`freefall purge` deletes every run log, and only run logs."""
from freefall import cli
from freefall.config import Config


def setup(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    for name in ("a.jsonl", "b.jsonl"):
        (runs / name).write_text('{"t": 0, "type": "start"}\n')
    (runs / "notes.txt").write_text("keep")
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(runs)))
    return runs


def test_purge_yes_deletes_all_logs_and_nothing_else(tmp_path, monkeypatch, capsys):
    runs = setup(tmp_path, monkeypatch)
    assert cli.main(["purge", "--yes"]) == 0
    assert sorted(p.name for p in runs.iterdir()) == ["notes.txt"]
    assert "deleted 2 run log(s)" in capsys.readouterr().out
    assert cli.main(["purge", "--yes"]) == 0  # nothing left: still fine


def test_purge_asks_and_no_keeps_everything(tmp_path, monkeypatch):
    runs = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main(["purge"]) == 1
    assert len(list(runs.glob("*.jsonl"))) == 2
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.main(["purge"]) == 0
    assert not list(runs.glob("*.jsonl"))


def test_purge_leaves_jsonl_that_freefall_did_not_write(tmp_path, monkeypatch):
    # A checkout's freefall.toml can point runs_dir anywhere: purge must only
    # take files that look like Freefall run logs.
    runs = setup(tmp_path, monkeypatch)
    (runs / "dataset.jsonl").write_text('{"prompt": "x", "answer": "y"}\n')
    (runs / "notes.jsonl").write_text("plain text\n")
    assert cli.main(["purge", "--yes"]) == 0
    assert sorted(p.name for p in runs.iterdir()) == ["dataset.jsonl", "notes.jsonl", "notes.txt"]
