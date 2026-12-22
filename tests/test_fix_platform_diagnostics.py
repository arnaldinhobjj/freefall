import zipfile

from freefall import cli
from freefall.config import Config


def test_diagnostics_drops_credentials_in_a_pointer_spec(tmp_path, monkeypatch):
    pw = "-".join(["pointer", "url", "word"])
    cfg = Config(runs_dir=str(tmp_path / "none"), pointer=f"dexter:ws://bob:{pw}@host:1/ws")
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "cmd_doctor", lambda args: print("ok"))
    out = tmp_path / "d.zip"
    assert cli.main(["diagnostics", "-o", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        text = z.read("config.json").decode()
    assert pw not in text and "bob" not in text and "host:1/ws" in text
