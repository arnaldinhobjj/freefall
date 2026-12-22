"""`freefall mcp-config` prints a command that starts, also from the Mac app's bundled Python."""
import json
import sys

from freefall import cli


def test_without_a_freefall_script_the_config_uses_this_python(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["/Applications/Freefall.app/x/freefall_brain/cli.py"])
    assert cli.main(["mcp-config", "cursor"]) == 0
    out = capsys.readouterr().out
    server = json.loads(out.split("\n", 1)[1])["mcpServers"]["freefall"]
    assert server == {"command": sys.executable, "args": ["-m", "freefall.cli", "mcp"]}
