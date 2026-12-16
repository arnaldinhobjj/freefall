"""`freefall diagnostics`: a zip for bug reports without keys or run contents."""
import zipfile

from freefall import cli
from freefall.config import Config


def test_diagnostics_zip_has_the_report_and_no_secrets(tmp_path, monkeypatch, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "s1.jsonl").write_text('{"t": 0, "type": "timing", "command": "type \\"my secret note\\""}\n')
    monkeypatch.setenv("OPENAI_API_KEY", "fake-value-for-diagnostics-test-7")
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(runs)))
    monkeypatch.setattr(cli, "cmd_doctor", lambda args: print("doctor ran, key fake-value-for-diagnostics-test-7"))
    out = tmp_path / "d.zip"
    assert cli.main(["diagnostics", "-o", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        blob = "".join(z.read(n).decode() for n in names)
    assert {"versions.txt", "config.json", "doctor.txt", "runs.txt", "stats.txt"} <= names
    assert "doctor ran" in blob and "s1.jsonl" in blob and "freefall " in blob
    assert "fake-value-for-diagnostics-test-7" not in blob and "my secret note" not in blob
    assert "wrote" in capsys.readouterr().out


def test_a_failing_section_does_not_stop_the_report(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: Config(runs_dir=str(tmp_path / "none")))

    def boom(args):
        raise RuntimeError("no displays")
    monkeypatch.setattr(cli, "cmd_doctor", boom)
    out = tmp_path / "d.zip"
    assert cli.main(["diagnostics", "-o", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        assert "RuntimeError: no displays" in z.read("doctor.txt").decode()
        assert z.read("runs.txt").decode() == "no run logs\n"


def test_diagnostics_drops_credentials_in_base_urls(tmp_path, monkeypatch):
    cfg = Config(runs_dir=str(tmp_path / "none"))
    cfg.base_urls["openai"] = "https://someone:fake-value-for-url-test@proxy.example.invalid/v1"
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "cmd_doctor", lambda args: print("ok"))
    out = tmp_path / "d.zip"
    assert cli.main(["diagnostics", "-o", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        text = z.read("config.json").decode()
    assert "fake-value-for-url-test" not in text and "someone" not in text
    assert "[credentials removed]@proxy.example.invalid/v1" in text
