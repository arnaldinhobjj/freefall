"""Common provider token shapes are hidden in logs and in what Freefall says
(Dec 21 review: GitHub, Slack and AWS keys went through unchanged). The
samples are built at run time so the secret scan never sees a key shape."""

import pytest

from freefall.redact import MARK, redact
from freefall.safety.speech import check


def shape(prefix, body):
    return prefix + body


SAMPLES = [
    shape("gh" + "p_", "a1" * 18),
    shape("github" + "_pat_", "11AB" + "c" * 30),
    shape("gl" + "pat-", "x" * 22),
    shape("h" + "f_", "q" * 34),
    shape("xo" + "xb-", "123456789012-abcdefghij"),
    shape("AK" + "IA", "Q" * 16),
    shape("sk" + "_live_", "z" * 24),
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
]


@pytest.mark.parametrize("token", SAMPLES)
def test_token_shapes_are_redacted(token):
    assert MARK in redact(f"the key is {token} ok")
    assert check(f"Here it is: {token}").changed


@pytest.mark.parametrize("line", ["Your code is 482917", "The code is 4 8 2 9 1 7", "your code: four eight two nine"])
def test_a_plain_code_with_digits_is_hidden(line):
    out = check(line)
    assert out.changed and "4" not in out.text and "four" not in out.text


@pytest.mark.parametrize("line", ["the code is broken", "error code 404", "I fixed the code: it builds now"])
def test_talk_about_code_stays(line):
    assert not check(line).changed


def test_a_whole_private_key_block_is_hidden_not_only_its_header():
    body = "TUlJRXZRSUJBREFOQmdrcWhraUc5\nd0JBUUVGQUFTQ0JLY3dnZ1Nq"
    block = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + body + "\n-----END RSA " + "PRIVATE KEY-----"
    out = redact(f"here:\n{block}\nthanks")
    assert "TUlJ" not in out and "d0JB" not in out and "END RSA" not in out and out.endswith("thanks")
    cut = redact("-----BEGIN EC " + "PRIVATE KEY-----\n" + body)
    assert "TUlJ" not in cut
    said = check(f"Your key is\n{block}")
    assert said.changed and "TUlJ" not in said.text
