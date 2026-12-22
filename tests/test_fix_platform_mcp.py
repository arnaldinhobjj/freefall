import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freefall.cli import main
from freefall.mcp import build


class FakeBridge:
    def __init__(self):
        self.lines = []

    async def call(self, op, **args):
        self.lines += args["lines"]
        return args["lines"]

    async def close(self):
        pass


@pytest.mark.parametrize("line", ["press #4", "click #4", 'type #4 "hi"', "focus #4", "click 5 5"])
def test_guide_profile_refuses_lines_that_act_on_an_element(line):
    import asyncio

    bridge = FakeBridge()

    async def go():
        async with create_connected_server_and_client_session(build(bridge, profile="guide")) as c:
            return await c.call_tool("freefall_act", {"lines": ['say "hi"', line]})
    result = asyncio.run(go())
    assert result.isError and "guide" in result.content[0].text
    assert bridge.lines == []


def test_guide_profile_still_shows_things():
    import asyncio

    bridge = FakeBridge()
    lines = ['say "hi"', 'point #4 "here"', "highlight #4", 'callout #4 "this one"', "circle 10 10 5"]

    async def go():
        async with create_connected_server_and_client_session(build(bridge, profile="guide")) as c:
            return await c.call_tool("freefall_act", {"lines": lines})
    result = asyncio.run(go())
    assert not result.isError, json.dumps([c.text for c in result.content])
    assert bridge.lines == lines


@pytest.mark.parametrize("argv,env,match", [
    (["mcp", "--http", "8766"], {}, "127.0.0.1:PORT"),
    (["mcp", "--http", "127.0.0.1:x"], {}, "127.0.0.1:PORT"),
    (["mcp", "--http", "0.0.0.0:8766"], {}, "127.0.0.1"),
    (["mcp"], {"FREEFALL_MCP_PROFILE": "readonly"}, "read-only"),
    (["mcp", "--http", "127.0.0.1:0"], {"FREEFALL_MCP_TOKEN": "short"}, "FREEFALL_MCP_TOKEN"),
])
def test_a_bad_mcp_setting_is_one_line_not_a_traceback(argv, env, match, monkeypatch, capsys):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert match in err and err.startswith("error:")
