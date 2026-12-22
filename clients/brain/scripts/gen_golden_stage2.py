"""Record the Python brain's outputs for stage 2 of the Rust port
(providers, voice, server helpers): clients/brain/fixtures/golden2.json.

    .venv/bin/python clients/brain/scripts/gen_golden_stage2.py

Model HTTP is answered by an httpx mock transport, so no network or key is
needed; the Rust test serves the same bodies from a local socket.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import random
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from freefall import commands as C  # noqa: E402
from freefall import config as CFG  # noqa: E402
from freefall.audio import stt as STT  # noqa: E402
from freefall.audio.vad import EnergyVAD, rms_dbfs  # noqa: E402
from freefall.elements import parse_table  # noqa: E402
from freefall.providers import _http as H  # noqa: E402
from freefall.providers import anthropic, gemini, openai_compatible, openai_responses, openrouter  # noqa: E402
from freefall.providers.base import ProviderError  # noqa: E402
from freefall.server import brain_proof, handshake_hooks  # noqa: E402
from freefall.server import dispatch as D  # noqa: E402
from freefall.server import session as S  # noqa: E402
from freefall.types import Frame, Message  # noqa: E402

BASE = "http://127.0.0.1:9/v1"
REAL_ASYNC_CLIENT = httpx.AsyncClient
JPEG = b"\xff\xd8\xff\xe0fake-jpeg\x00\x01"

MESSAGE_SETS = [
    [("system", "You drive the computer."), ("user", "Open Safari")],
    [("system", "A"), ("system", "B"), ("user", "hi"), ("assistant", "click 1 1"), ("user", "")],
    [("user", "only user")],
    [("system", "sys only")],
    [],
    [("assistant", "last is assistant")],
]


def msgs(spec):
    return [Message(r, c) for r, c in spec]


def payload_cases():
    out = []
    frame = Frame(JPEG, 10, 10, 0.0)
    for spec in MESSAGE_SETS:
        for n_img in (0, 1, 2):
            imgs = [frame] * n_img
            m = msgs(spec)
            out.append({
                "messages": spec, "images": n_img,
                "chat": openai_compatible.build_payload("m-1", m, imgs, 300),
                "openrouter": openrouter.OpenRouterProvider("google/gemini-x", "k", BASE).payload(m, imgs, 300),
                "anthropic": anthropic.build_payload("claude-x", m, imgs, 300),
                "gemini": gemini.build_payload(m, imgs, 300, None),
                "gemini_thinking": gemini.build_payload(m, imgs, 300, {"thinkingLevel": "minimal"}),
                "responses": openai_responses.inputs(m, imgs),
            })
    return out


THINKING_MODELS = ["gemini-2.5-flash", "gemini-3-flash", "gemini-3.1-flash-lite", "gemini-2.5-pro", "flash-x",
                   "gemini-10-flash", "models/gemini-2.0-flash"]

ERROR_BODIES = [
    b'{"error": {"message": "Invalid API key sk-abcdefghijklmnop", "code": "invalid_api_key"}}',
    b'{"error": {"message": "quota", "code": 429}}',
    b'{"error": {"status": "PERMISSION_DENIED", "code": 403, "message": "denied"}}',
    b'[{"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}}]',
    b'{"error": "plain string error"}',
    b'{"message": "top-level message", "type": "x"}',
    b'{"error": {"type": "overloaded_error"}}',
    b'{"error": {"foo": 1, "bar": [true, null, 2.5]}}',
    b'{"error": {"message": "already has code 500 in it", "code": 500}}',
    b"not json at all with key=AIzaSyA1234567890abcdefghijklmnopqrstu",
    b"[1, 2]", b'"just a string"', b"", "unicode é".encode() * 100,
    b'{"error": {"message": "", "code": "", "status": ""}}',
]

URLS = [
    ("openai", "https://api.openai.com/v1"), ("ollama", "http://localhost:11434/v1"), ("x", "http://127.0.0.1:8/v1"),
    ("x", "http://[::1]:8/v1"), ("x", "http://10.0.0.5:8/v1"), ("x", "https://user:pw@host/v1"), ("x", "ftp://host/"),
    ("x", "https://host:99999/"), ("x", "https://host:abc/"), ("x", "host/v1"), ("x", "https:///v1"),
    ("x", "http://LOCALHOST/v1"), ("x", "http://evil.localhost.com/v1"),
    ("x", "http://[::1].evil.com/v1"), ("x", "http://evil[::1]/v1"), ("x", "http://[localhost]/v1"),
    ("x", "http://[[::1]]/v1"), ("x", "https://host]/v1"), ("x", "http://localhost:+80/v1"), ("x", "https://[fe80::1%eth0]/v1"),
]

STREAMS = {
    "chat": [
        (200, 'data: {"choices":[{"delta":{"content":"click 1"}}]}\n\ndata: {"choices":[{"delta":{"content":" 2\\n"}}]}\n\n'
              'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":3}}\n\ndata: [DONE]\n\n'),
        (200, 'data: {"choices":[{"delta":{"content":"a"}}]}\ndata: {"choices":[{"delta":{"content":"b"}}]}\n'),
        (200, 'data: {"choices":[{"delta":\ndata: {"content":"split"}}]}\n\n: comment\nevent: x\n\ndata: [DONE]\n'),
        (200, 'data: {"error":{"message":"model overloaded"}}\n\n'),
        (200, 'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\ndata: {"choices":[{"delta":{"content":"crlf"}}]}\r\n\r\n'),
        (401, '{"error":{"message":"bad key","code":"invalid_api_key"}}'),
        (200, 'data: not json\n\ndata: {"choices":[{"delta":{"content":"after"}}]}\n\n'),
        # Cut inside a string or number: dropped alone, the next event still counts.
        (200, 'data: {"choices":[{"delta":{"content":"cu\ndata: {"choices":[{"delta":{"content":"next"}}]}\n\n'),
        (200, 'data: {"usage":{"prompt_tokens":1.\ndata: {"choices":[{"delta":{"content":"next"}}]}\n\n'),
        (200, 'data: {"choices":[{"delta":{"content":"click 412 2"},"finish_reason":"content_filter"}]}\n\n'),
        (200, 'data: {"choices":[{"delta":{"content":"yes"},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n'),
        (200, '{"error":"Unexpected endpoint or method. (POST /chat/completions)"}'),
    ],
    "anthropic": [
        (200, 'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":25}}}\n\n'
              'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"press "}}\n\n'
              'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"cmd+c"}}\n\n'
              'data: {"type":"message_delta","usage":{"output_tokens":4}}\n\ndata: {"type":"message_stop"}\n\n'),
        (200, 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"cut"}}\n\n'),
        (200, 'data: {"type":"error","error":{"type":"overloaded_error"}}\n\n'),
        (200, 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"click 412 2"}}\n\n'
              'data: {"type":"message_delta","delta":{"stop_reason":"refusal"},"usage":{"output_tokens":3}}\n\n'
              'data: {"type":"message_stop"}\n\n'),
        (200, 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"click 412 2"}}\n\n'
              'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":3}}\n\n'
              'data: {"type":"message_stop"}\n\n'),
        (529, '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'),
    ],
    "gemini": [
        (200, 'data: {"candidates":[{"content":{"parts":[{"text":"thinking","thought":true},{"text":"move 5 5"}]}}]}\n\n'
              'data: {"candidates":[{"content":{"parts":[{"text":"\\n"}]}}],"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":2}}\n\n'),
        (200, 'data: {"error":{"status":"RESOURCE_EXHAUSTED"}}\n\n'),
        (200, 'data: {"candidates":[{"content":{"parts":[{"text":"click 412 2"}]},"finishReason":"MAX_TOKENS"}]}\n\n'),
        (200, 'data: {"promptFeedback":{"blockReason":"SAFETY"}}\n\n'),
        (200, 'data: {"candidates":[{"content":{"parts":[{"text":"click 412 2"}]},"finishReason":"PROHIBITED_CONTENT"}]}\n\n'),
        (400, '{"error":{"code":400,"message":"thinking not supported","status":"INVALID_ARGUMENT"}}'),
    ],
    "responses": [
        (200, 'event: x\ndata: {"type":"response.created"}\n\ndata: {"type":"response.output_text.delta","delta":"type \\"hi\\""}\n\n'
              'data: {"type":"response.completed","response":{"usage":{"input_tokens":7,"output_tokens":2}}}\n\n'),
        (200, 'data: {"type":"response.output_text.delta","delta":"x"}\n\ndata: [DONE]\n\n'),
        (200, 'data: {"type":"response.output_text.delta","delta":"x"}\n\n'),
        (200, 'data: {"type":"response.failed"}\n\n'),
        (200, 'data: {"type":"response.output_text.delta","delta":"click 412 2"}\n\n'
              'data: {"type":"response.incomplete","response":{"incomplete_details":{"reason":"max_output_tokens"},'
              '"usage":{"input_tokens":7,"output_tokens":2}}}\n\n'),
        (200, 'data: {"type":"response.incomplete","response":{"incomplete_details":{"reason":"content_filter"}}}\n\n'),
        (500, '{"error":{"message":"server error"}}'),
    ],
}


def mock_client(status, body):
    def handler(request):
        return httpx.Response(status, content=body.encode(), headers={"content-type": "text/event-stream"})
    return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler))


async def run_stream(kind, status, body):
    H._clients.clear()
    orig_client = H.client
    H.client = lambda base_url="": mock_client(status, body)  # noqa: E731
    orig_async = openai_responses.httpx.AsyncClient
    if kind == "responses":
        openai_responses.httpx.AsyncClient = lambda **kw: mock_client(status, body)  # type: ignore[misc]
    try:
        p = {
            "chat": lambda: openai_compatible.OpenAICompatibleProvider("m", "k", BASE, vendor="ollama"),
            "anthropic": lambda: anthropic.AnthropicProvider("claude", "k", BASE),
            "gemini": lambda: gemini.GeminiProvider("gemini-2.5-flash", "k", BASE),
            "responses": lambda: openai_responses.OpenAIResponses("gpt", api_key="k", base_url=BASE),
        }[kind]()
        deltas, error = [], None
        try:
            async for d in p.stream([Message("user", "go")], max_tokens=50):
                deltas.append(d)
        except ProviderError as exc:
            error = str(exc)
        t = p.timing
        return {"deltas": deltas, "error": error, "input": t.input_tokens, "output": t.output_tokens,
                "truncated": t.truncated,
                "thinking": getattr(p, "thinking", None)}
    finally:
        H.client = orig_client
        openai_responses.httpx.AsyncClient = orig_async


def stream_cases():
    out = []
    for kind, bodies in STREAMS.items():
        for status, body in bodies:
            out.append({"kind": kind, "status": status, "body": body, **asyncio.run(run_stream(kind, status, body))})
    return out


def pcm(samples):
    return struct.pack(f"<{len(samples)}h", *samples)


def vad_cases():
    rng = random.Random(7)
    out = []
    for name, chunks in {
        "silence-speech-silence": [0.0] * 10 + [0.3] * 15 + [0.0] * 40,
        "quiet-noise": [0.002] * 60,
        "long-speech": [0.5] * 700,
        "blips": [0.0, 0.4, 0.0, 0.4, 0.4, 0.4, 0.0] * 10,
        "ramp": [i / 200 for i in range(120)],
    }.items():
        vad = EnergyVAD()
        events = []
        for i, amp in enumerate(chunks):
            n = 320 if i % 3 else 321  # odd sizes keep fractional ms honest
            data = pcm([int(max(-32768, min(32767, amp * 32767 * math.sin(k / 3.0) + rng.uniform(-30, 30))))
                        for k in range(n)])
            for e in vad.feed(data):
                events.append([i, e.kind, len(e.pcm), round(e.t, 9)])
        for e in vad.flush():
            events.append([-1, e.kind, len(e.pcm), round(e.t, 9)])
        out.append({"name": name, "chunks": chunks, "events": events, "noise_db": vad.noise_db})
    return out


def stt_cases():
    pcm_bytes = bytes(range(256)) * 3 + b"\x01"
    gem = STT.GeminiTranscription("", "k", BASE)
    resp = {"candidates": [{"content": {"parts": [{"text": " hello", "thought": False}, {"text": "plan", "thought": True},
                                                   {"text": " world "}]}}]}
    fake = STT.FakeSTT("open the downloads folder please")
    fakes = []
    for n in (0, 100, 16000, 32000, 64000, 640000):
        fakes.append([n, asyncio.run(fake.transcribe(b"\x00" * n, 16000))])
    return {
        "wav": base64.b64encode(STT.pcm_to_wav(pcm_bytes, 16000)).decode(),
        "pcm": base64.b64encode(pcm_bytes).decode(),
        "gemini_model": gem.model,
        "rms": [[base64.b64encode(b).decode(), rms_dbfs(b)] for b in (b"", b"\x00\x00" * 5, pcm_bytes, b"\xff\x7f" * 9)],
        "gemini_text": ["".join(
            part.get("text", "") for cand in resp["candidates"] for part in cand["content"]["parts"]
            if part.get("text") and not part.get("thought")).strip()],
        "fake": fakes,
    }


YES = ["yes", "Yes, go ahead", "yeah no", "ok", "sure thing do it", "yes yes yes yes yes yes yes", "no", "nope yes",
       "Sim", "não", "yes, don't", "Yes’ please", "", "right away wait", "confirm", "go",
       "yes, no\ufe0f", "ok, don't\u200d",
       "okay, never mind", "ok nevermind", "yeah, forget it", "ok hold on", "yes, can’t do that", "yes but the other one",
       "go back", "go for it", "do it", "do the other one", "do you mean Safari?", "OK Freefall, open Notes",
       "Okay, Free fall. Scroll down.", "Freefall, yes", "Hey Freefall, go ahead", "Okay Freefall", "yes Freefall",
       "sim, espera", "oui, arrête", "go Freefall",
       "oui mais pas maintenant", "yes don\u2018t", "yes don\u02bct", "sim na\u0303o", "si\u0301", "ok send it"]


class _Req:
    def __init__(self, headers):
        self.headers = headers


class _Conn:
    def respond(self, status, body):
        return ("respond", int(status), body)


class _Resp:
    def __init__(self, code):
        self.status_code = code
        self.headers = {}


def server_cases():
    auth = []
    for token in (None, "tok-123"):
        pre, post = handshake_hooks(token)
        for header in [None, "Bearer tok-123", "bearer tok-123", "Bearer  tok-123 ", "Bearer tok-1234", "Basic tok-123",
                       "tok-123", ""]:
            headers = {} if header is None else {"Authorization": header}
            ok = True if pre is None else pre(_Conn(), _Req(headers)) is None
            for nonce, code in [(None, 101), ("abc", 101), ("abc", 401), ("x" * 257, 101), ("x" * 256, 101), ("", 101)]:
                proof = None
                if post is not None:
                    r = _Resp(code)
                    h = dict(headers)
                    if nonce is not None:
                        h["X-Freefall-Nonce"] = nonce
                    post(_Conn(), _Req(h), r)
                    proof = r.headers.get("X-Freefall-Proof")
                auth.append({"token": token, "header": header, "ok": ok, "nonce": nonce, "status": code, "proof": proof})
    table = parse_table({"table": "t", "frame_seq": 1, "frame": [100, 100],
                         "elements": [{"n": 1, "role": "AXButton", "title": "Send", "x": 10, "y": 10, "w": 7, "h": 5}]})
    targets = []
    for line in ["click 5 6", "drag 1 2 3 4", "press #1", "type \"x\"", "inspect 1 1 5 5", "point 3 4", "circle 5 5 2",
                 "wait 10", "scroll 7 8 0 3"]:
        cmd = C.parse_line(line, width=100, height=100, elements=table)
        for meta in ({}, {"display": 2}):
            f = Frame(b"", 100, 100, 0.0, meta=meta)
            targets.append({"line": line, "meta": meta, "out": D.target(cmd, f)})
    points = [[v, S._point(v)] for v in [{"x": 1, "y": 2}, {"x": 1.5, "y": -3}, {"x": True, "y": 1}, {"x": "1", "y": 2},
                                         {"x": 1}, [1, 2], None, {"x": 1e308, "y": -0.0}]]
    return {
        "auth": auth,
        "proofs": [[t, n, brain_proof(t, n)] for t, n in [("k", "n"), ("tok-123", "abc"), ("ünï", "çødé"), ("", "x")]],
        "targets": targets,
        "scripted": [[s, D.scripted(s)] for s in [None, "", "fake", "fake:demo", " FAKE :x", "openai:gpt", "fakeout:x"]],
        "points": points,
        "yes": [[t, S.is_yes(t)] for t in YES],
    }


def main() -> None:
    saved = dict(os.environ)
    golden = {
        "payloads": payload_cases(),
        "thinking": [[m, gemini.default_thinking(m.removeprefix("models/"))] for m in THINKING_MODELS],
        "errors": [[base64.b64encode(b).decode(), H._safe_error_text(b)] for b in ERROR_BODIES],
        "split_spec": [[s, list(CFG.split_spec(s))] for s in ["openrouter:google/gemini", "Ollama", " GEMINI : x:y ", ""]],
        "urls": [],
        "streams": stream_cases(),
        "vad": vad_cases(),
        "stt": stt_cases(),
        "server": server_cases(),
    }
    for allow in (False, True):
        if allow:
            os.environ["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] = "1"
        else:
            os.environ.pop("FREEFALL_ALLOW_CLEARTEXT_BASE_URL", None)
        for vendor, url in URLS:
            try:
                CFG.check_base_url(vendor, url)
                err = None
            except ValueError as e:
                err = str(e)
            golden["urls"].append([vendor, url, allow, err])
    os.environ.clear()
    os.environ.update(saved)
    path = ROOT / "clients" / "brain" / "fixtures" / "golden2.json"
    path.write_text(json.dumps(golden, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    print(f"wrote {path} ({path.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()
