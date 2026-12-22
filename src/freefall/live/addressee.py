"""Hands-free listening: is this sentence meant for Freefall?

Local Live mode hears everything said near the Mac: requests, but also a
call, a chat with someone in the room, a TV. Each transcribed utterance is
judged here before anything runs.

Cheapest first:
1. rules: the wake name ("Freefall", "free fall") means yes; fillers and
   very short noise transcripts ("uh", "thank you.") mean no;
2. a one-word yes/no from a text model (by default the planner, which is
   already loaded: no extra model in memory), told what Freefall said last
   and whether a task is running, so follow-ups and corrections count.

A failure of the model counts as "not for Freefall": hands free, a missed
request costs a repeat, a wrong action costs more.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from .. import instant
from ..providers.base import Message

WAKE = re.compile(r"\b(free\s*-?\s*fall|freefall)\b", re.I)
FILLERS = {
    "uh", "um", "hmm", "mm", "ah", "oh", "huh", "okay", "ok", "thanks", "thank", "you", "bye",
    "yeah", "right", "so", "well", "hm", "mhm", "uh-huh",
}
WORD = re.compile(r"[\w'’-]+")

SYSTEM = (
    "You sort what a microphone near a computer picked up. The computer has a voice assistant "
    "called Freefall that can operate the computer (open or quit apps, click, type, search, scroll, send). "
    "Reply with exactly one word: yes or no. When unsure, answer no.\n"
    "yes only when the speaker gives the computer a direct instruction (an imperative such as "
    "\"open Safari\", \"scroll down\", \"search for flights to Lisbon\"), asks Freefall something "
    "about the screen or about what it just did, answers a question Freefall just asked, names Freefall, or checks "
    "whether the assistant itself is there or what it can do (\"can you hear me?\", \"are you listening?\", "
    "\"what can you do?\"), unless what was heard before shows a call or a chat with a person. "
    "When Freefall finished a request moments ago, a question or a change about that same thing is for Freefall, "
    "even without its name. A question that asks an assistant for a fact, an idea or advice (\"do you have any "
    "suggestions for dinner tonight?\") is for Freefall too, unless what was heard before shows a call or a chat with a "
    "person; a question about a person's own day, plans or wishes (\"did you call her?\", \"do you want coffee?\") is not.\n"
    "no for everything else: talking to another person, a call, a question to someone in the room, "
    "reading aloud, thinking aloud, describing what they are doing, comments about Freefall, "
    "background speech (TV, video, music), or a sentence that is not a request."
)


ROUTE_SYSTEM = (
    "A microphone near a computer is always on. An assistant called Freefall is working on a task for the user on "
    "that computer. You sort each sentence the microphone picks up. Reply with exactly one word:\n"
    "change: it corrects, adds to, calls off one step of, answers a question about, or gives the next step, choice or go-ahead for the task "
    "(\"the blue one\", \"make it 45 minutes\", \"no, don't send it, cancel\", \"can you invite Sam too?\", \"go ahead and send it\", or, in a game "
    "Freefall is playing, \"left, up\").\n"
    "question: it asks Freefall about the task or what is on the screen, and changes nothing "
    "(\"is that under budget?\", \"how many are left?\"), or it asks an assistant for a fact, an idea or advice "
    "(\"do you have any suggestions for dinner tonight?\", \"what's the capital of Peru?\"), unless what was heard "
    "before shows a call or a chat with a person. A question about a person's own day, plans or wishes "
    "(\"did you call her?\", \"do you want coffee?\") is no.\n"
    "stop: it tells Freefall to end the whole task, not only one step (such as a message, a call or a dialog) (\"okay, that's enough\", \"leave it there\").\n"
    "no: anything else: people talking to each other or on a call, plans and remarks about their own work "
    "(\"let's look at the numbers later\", \"we should call her\"), thinking or reading aloud, TV, music. "
    "Words like \"we\", \"let's\" or \"I just noticed\" about something that is not the task mean no.\n"
    "When unsure, answer no."
)
ROUTES = ("change", "question", "stop", "no")


@dataclass
class Verdict:
    addressed: bool
    why: str  # "wake" | "filler" | "model" | "model-error" | "no-model"
    ms: float = 0.0


def words(text: str) -> list[str]:
    return [w.lower().strip("'’-") for w in WORD.findall(text)]


LEADING_WAKE = re.compile(r"^\W*(?:(?:hey|ok|okay|oi|olá|ola)\W+)?(?:free\s*-?\s*fall|freefall)\b[\s.,!?:;…-]*", re.I)


def strip_wake(text: str) -> str:
    """The request without a leading "Freefall," ("Hey Freefall. Quit
    Calculator." -> "Quit Calculator."): instant commands and the planner
    get the request alone."""
    return LEADING_WAKE.sub("", text.strip(), count=1).strip()


GREETINGS = {"hey", "hi", "hello", "oi", "ola", "olá"}


def name_only(text: str) -> bool:
    """True when the sentence holds nothing but the name, said once or more,
    with greetings, fillers or punctuation ("Freefall. Freefall.", "Um,
    Freefall —", "Hey Freefall?"): no request to plan."""
    if not WAKE.search(text):
        return False
    rest = [w for w in words(WAKE.sub(" ", text)) if w]
    return all(w in FILLERS or w in GREETINGS for w in rest)


def rule(text: str) -> Verdict | None:
    """A verdict without a model, or None."""
    if WAKE.search(text):
        return Verdict(True, "wake")
    ws = [w for w in words(text) if w]
    if not ws or all(w in FILLERS for w in ws):
        return Verdict(False, "filler")
    return None


def prompt(text: str, *, last_said: str = "", busy: bool = False, recent: list[str] | None = None,
           just_did: tuple[str, str] | None = None) -> str:
    """just_did: the request Freefall finished moments ago, and its result."""
    parts = []
    if just_did:
        parts.append(f"Freefall just finished this request: {just_did[0][:200]!r}\nResult: {just_did[1][:200]!r}")
    if recent:
        parts.append("Earlier, the microphone heard:\n" + "\n".join(f"- {r[:160]}" for r in recent[-3:]))
    if last_said:
        parts.append(f"Freefall last said: {last_said[:200]!r}")
    parts.append("Freefall is working on a task right now." if busy else "Freefall is idle.")
    parts.append(f"Just heard: {text[:400]!r}\nIs this meant for Freefall? Answer yes or no.")
    return "\n\n".join(parts)


def parse(reply: str) -> bool | None:
    reply = re.sub(r"<think>.*?(</think>|$)", "", reply, flags=re.S | re.I)
    m = re.search(r"\b(yes|no)\b", reply.lower())
    return None if m is None else m.group(1) == "yes"


def parse_route(reply: str) -> str | None:
    reply = re.sub(r"<think>.*?(</think>|$)", "", reply, flags=re.S | re.I)
    m = re.search(r"\b(" + "|".join(ROUTES) + r")\b", reply.lower())
    return None if m is None else m.group(1)


class Addressee:
    """Judges transcripts with `provider` (any Freefall text provider)."""

    def __init__(self, provider, *, timeout: float = 8.0):
        self.provider = provider
        self.timeout = timeout
        self.stats = {"wake": 0, "filler": 0, "model": 0, "model-error": 0, "no-model": 0, "command": 0}

    async def warm(self) -> None:
        """Load the judge's model before the first sentence (a cold MLX model
        takes seconds). Errors are ignored: judge() handles them."""
        if self.provider is None:
            return
        try:
            async with asyncio.timeout(60):
                async for _ in self.provider.stream(
                        [Message("system", SYSTEM), Message("user", prompt("hello"))], max_tokens=1):
                    pass
        except Exception:
            pass

    async def route(self, text: str, *, task: str, last_said: str = "",
                    recent: list[str] | None = None) -> tuple[str, Verdict]:
        """While a task runs, a sentence without the name: one of ROUTES. No
        judge, an error or an unclear reply is "no"."""
        import time

        ws = [w for w in words(text) if w]
        if self.provider is None or not ws or all(w in FILLERS for w in ws):
            return "no", Verdict(False, "filler" if self.provider is not None else "no-model")
        parts = [f"The task: {task[:300]!r}"]
        if recent:
            parts.append("Earlier, the microphone heard:\n" + "\n".join(f"- {r[:160]}" for r in recent[-3:]))
        if last_said:
            parts.append(f"Freefall last said: {last_said[:200]!r}")
        parts.append(f"Just heard: {text[:400]!r}\nAnswer change, question, stop or no.")
        t0 = time.perf_counter()
        out = ""
        try:
            async with asyncio.timeout(self.timeout):
                async for chunk in self.provider.stream(
                        [Message("system", ROUTE_SYSTEM), Message("user", "\n\n".join(parts))], max_tokens=8):
                    out += chunk
        except asyncio.CancelledError:
            raise
        except Exception:
            out = ""
        kind = parse_route(out)
        why = "model" if kind else "model-error"
        self.stats[why] += 1
        return kind or "no", Verdict(kind not in (None, "no"), why, (time.perf_counter() - t0) * 1000)

    async def judge(self, text: str, *, last_said: str = "", busy: bool = False,
                    recent: list[str] | None = None, just_did: tuple[str, str] | None = None) -> Verdict:
        import time

        v = rule(text)
        if v is None and self.provider is None:
            v = Verdict(True, "no-model")  # nothing to ask: behave like push to talk
        if v is not None:
            self.stats[v.why] += 1
            return v
        t0 = time.perf_counter()
        msgs = [Message("system", SYSTEM),
                Message("user", prompt(text, last_said=last_said, busy=busy, recent=recent, just_did=just_did))]
        out = ""
        try:
            async with asyncio.timeout(self.timeout):
                async for chunk in self.provider.stream(msgs, max_tokens=8):
                    out += chunk
        except asyncio.CancelledError:
            raise
        except Exception:
            out = ""
        ms = (time.perf_counter() - t0) * 1000
        yes = parse(out)
        why = "model" if yes is not None else "model-error"
        if yes is None and instant.match(text) is not None:
            # The judge was slow or unclear, but this is a plain command
            # ("scroll down", "next tab"): people say those to the computer.
            yes, why = True, "command"
        self.stats[why] += 1
        return Verdict(bool(yes), why, ms)
