"""A reply cut off at the token limit: its unfinished last line never runs."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from test_brain import make

from freefall import bench_planners
from freefall.config import Config
from freefall.live.addressee import Addressee
from freefall.live.resolve import ProviderGrounder
from freefall.providers import _http, get_provider
from freefall.providers.base import Message, StreamTiming
from freefall.types import Frame

MSGS = [Message("system", "sys"), Message("user", "do it")]
CUT = "click 10 10\nclick 412 2"  # was going to be "click 412 230"


class Cut:
    """Plays replies; a pair (text, True) was cut off by the token limit."""

    name, coordinate_space = "cut", "pixels"

    def __init__(self, *replies):
        self.replies, self.requests, self.timing = list(replies), [], StreamTiming()

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        self.timing = StreamTiming()
        self.requests.append(messages[-1].content)
        text, cut = self.replies[min(len(self.requests), len(self.replies)) - 1]
        for i in range(0, len(text), 5):
            yield text[i:i + 5]
        self.timing.truncated = cut


def play(*replies, **cfg):
    brain, _, backend, _ = make("", **cfg)
    brain.provider = provider = Cut(*replies)
    return asyncio.run(brain.run("test")), provider, backend


def test_a_cut_click_does_not_run_and_the_task_goes_on():
    result, provider, _ = play((CUT, True), ('click 412 230\ndone "ok"\n', False))
    assert [t.command for t in result.timings] == ["click 10 10", "click 412 230", 'done "ok"']
    assert result.status == "done" and result.turns == 2
    assert "cut off" in provider.requests[1] and "click 412 2" in provider.requests[1]


@pytest.mark.parametrize("line", ['type "hello wor', "type hello wor", 'type "hello world"', "press cmd", 'done "o"'])
def test_other_cut_lines_do_not_run(line):
    result, provider, backend = play(("click 10 10\n" + line, True), ('done "ok"\n', False))
    assert [t.command for t in result.timings] == ["click 10 10", 'done "ok"']
    assert not any(e.kind == "unicode" for e in backend.posted)
    assert "cut off" in provider.requests[1]


def test_a_reply_cut_after_a_message_is_not_a_question_to_the_user():
    for reply in ('say "Opening it"\nclick 412 2', 'say "Opening it"\n'):
        result, provider, _ = play((reply, True), ('done "ok"\n', False))
        assert result.status == "done" and len(provider.requests) == 2


def test_a_reply_cut_before_any_full_line_is_not_called_invalid():
    _, provider, _ = play(('type "a very long tex', True), ('done "ok"\n', False))
    assert "cut off" in provider.requests[1] and "no valid command lines" not in provider.requests[1]


def test_a_cut_after_done_changes_nothing():
    result, provider, _ = play(('done "ok"\nclick 412 2', True))
    assert result.status == "done" and len(provider.requests) == 1


def test_a_finished_reply_without_a_last_line_break_still_runs():
    result, _, _ = play(('click 412 230\ndone "ok"', False))
    assert [t.command for t in result.timings] == ["click 412 230", 'done "ok"']


# ------------------------------------------------------- each provider's marker
def body(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


CASES = {
    "openrouter:a/b": lambda text, cut: body(
        {"choices": [{"delta": {"content": text}, "finish_reason": "length" if cut else "stop"}]}),
    "ollama:m": lambda text, cut: body(
        {"choices": [{"delta": {"content": text}}]}, {"choices": [{"delta": {}, "finish_reason": "length" if cut else "stop"}]}),
    "anthropic:m": lambda text, cut: body(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens" if cut else "end_turn"}}, {"type": "message_stop"}),
    "gemini:gemini-3.1-flash-lite": lambda text, cut: body(
        {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "MAX_TOKENS" if cut else "STOP"}]}),
    "openai:m": lambda text, cut: body(
        {"type": "response.output_text.delta", "delta": text},
        {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"},
                                                     "usage": {"input_tokens": 9, "output_tokens": 50}}} if cut
        else {"type": "response.completed", "response": {}}),
}


@pytest.fixture
def serve(monkeypatch):
    for name in ("OPENROUTER", "ANTHROPIC", "GEMINI", "OPENAI"):
        monkeypatch.setenv(f"{name}_API_KEY", "k")

    def install(text):
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=text)))
        monkeypatch.setattr(_http, "client", lambda base_url="": http)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http)

    return install


async def read(provider, max_tokens=50):
    return "".join([t async for t in provider.stream(MSGS, max_tokens=max_tokens)])


@pytest.mark.parametrize("cut", [True, False])
@pytest.mark.parametrize("spec", CASES)
def test_http_providers_say_when_the_reply_was_cut(serve, spec, cut):
    serve(CASES[spec](CUT, cut))
    p = get_provider(spec, Config())
    assert asyncio.run(read(p)) == CUT
    assert p.timing.truncated is cut and p.timing.done_at is not None


def test_gemini_computer_use_says_when_the_reply_was_cut(serve):
    serve(body({"candidates": [{"content": {"parts": [{"functionCall": {"name": "click_at", "args": {"x": 1, "y": 2}}}]},
                                "finishReason": "MAX_TOKENS"}]}))
    p = get_provider("gemini-computer-use:gemini-4-neon", Config())
    assert asyncio.run(read(p)).startswith("click ") and p.timing.truncated


def socket_reply(module, provider, *messages, max_tokens=50):
    ws = AsyncMock()
    ws.recv.side_effect = [json.dumps(m) for m in messages]

    async def go():
        with patch(f"freefall.providers.{module}.connect") as connect:
            connect.return_value.__aenter__.return_value = ws
            return await read(provider, max_tokens)

    return asyncio.run(go())


def test_openai_realtime_says_when_the_reply_was_cut():
    from freefall.providers.openai_realtime import OpenAIRealtime

    p = OpenAIRealtime(api_key="k")
    assert socket_reply("openai_realtime", p, {"type": "response.output_text.delta", "delta": CUT}, {
        "type": "response.done",
        "response": {"status": "incomplete", "status_details": {"reason": "max_output_tokens"}}}) == CUT
    assert p.timing.truncated


@pytest.mark.parametrize(("end", "cut"), [
    ({"serverContent": {"turnComplete": True}, "usageMetadata": {"responseTokenCount": 50}}, True),  # used all it had
    ({"serverContent": {"turnComplete": True}, "usageMetadata": {"responseTokenCount": 12}}, False),
    ({"serverContent": {"interrupted": True}}, True),
])
def test_gemini_live_says_when_the_reply_was_cut(end, cut):
    from freefall.providers.gemini_live import GeminiLiveProvider

    p = GeminiLiveProvider(api_key="k")
    text = {"serverContent": {"outputTranscription": {"text": CUT}}}
    assert socket_reply("gemini_live", p, {"setupComplete": {}}, text, end) == CUT
    assert p.timing.truncated is cut


def test_an_interrupted_codex_turn_counts_as_cut():
    from freefall.providers.chatgpt import ChatGPTProvider, Transport

    class Peer(Transport):
        def __init__(self):
            self.q: asyncio.Queue = asyncio.Queue()

        async def send(self, msg):
            method = msg.get("method")
            result = {"account/read": {"account": {"type": "chatgpt"}}, "mcpServerStatus/list": {"data": []},
                      "thread/start": {"thread": {"id": "t"}}, "turn/start": {"turn": {"id": "u"}}}.get(method, {})
            if "id" in msg:
                self.q.put_nowait({"id": msg["id"], "result": result})
            if method == "turn/start":
                self.q.put_nowait({"method": "item/agentMessage/delta", "params": {"threadId": "t", "delta": CUT}})
                self.q.put_nowait({"method": "turn/completed", "params": {"threadId": "t", "turn": {"status": "interrupted"}}})

        async def recv(self):
            return await self.q.get()

        async def close(self):
            pass

    async def go():
        from freefall.providers.chatgpt import close_all

        p = ChatGPTProvider(argv=["codex-test-cut"], transport_factory=lambda *_: Peer())
        text = await read(p)
        await close_all()
        return text, p.timing.truncated

    assert asyncio.run(go()) == (CUT, True)


# --------------------------------------------------------------- other readers
def test_a_short_yes_or_no_that_hits_the_limit_still_counts():
    for text, said in (("Yes, this is meant for", True), ("No, they are talking", False)):
        verdict = asyncio.run(Addressee(Cut((text, True))).judge("so what do you think about it"))
        assert (verdict.addressed, verdict.why) == (said, "model")


def test_the_grounder_does_not_click_a_cut_point(monkeypatch):
    for reply, cut, want in (("click 412 2", True, None), ("click 412 230\nIt is the", True, (412, 230)),
                             ("click 412 230", False, (412, 230))):
        model = Cut((reply, cut))
        monkeypatch.setattr("freefall.providers.get_provider", lambda *_, model=model: model)
        assert asyncio.run(ProviderGrounder("x:y", Config()).locate("ok", Frame(b"", 1280, 800, 0.0))) == want


def test_the_planner_bench_does_not_score_a_cut_line():
    scene = bench_planners.make_scene(1)
    x0, y0, x1, y1 = scene.box
    line = f"click {(x0 + x1) // 2} {(y0 + y1) // 2}"
    assert asyncio.run(bench_planners.run_trial(Cut((line, False)), scene, 0)).hit
    trial = asyncio.run(bench_planners.run_trial(Cut((line, True)), scene, 0))
    assert not trial.hit and "cut off" in trial.error
