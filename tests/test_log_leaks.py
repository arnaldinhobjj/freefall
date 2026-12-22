"""No secret reaches a run log or the debug log, in any execution mode.

A configured API key, typed text and a password typed into an element must
not appear in runs/*.jsonl, whether the brain runs in dry run, Background,
Drive or Guide mode, with or without zero retention."""
import asyncio
import logging

import pytest

from freefall.clock import SessionClock
from freefall.telemetry import Telemetry
from test_brain import make

KEY = "fake-value-for-log-leak-test-41"
TYPED = "my-typed-secret-note"
SCRIPT = (f'type "{TYPED}"\n'
          f'say "here is the key {KEY}"\n'
          f'note "remember {KEY}"\n'
          'done "ok"\n')
MODES = {
    "dry-run": {"dry_run": True},
    "background": {"dry_run": False, "background": True},
    "drive": {"dry_run": False},
    "guide": {"guide": True},
}


@pytest.mark.parametrize("zero_retention", [False, True])
@pytest.mark.parametrize("mode", list(MODES))
def test_no_secret_in_run_logs(tmp_path, monkeypatch, caplog, mode, zero_retention):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    brain, _, _, _ = make(SCRIPT, app_response_timeout_s=0.01, **MODES[mode])
    brain.telemetry = Telemetry(tmp_path, SessionClock(), session_id="s", zero_retention=zero_retention)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(brain.run(f"type {TYPED} and tell me the key"))
    brain.telemetry.close()
    log = (tmp_path / "s.jsonl").read_text()
    assert log, "the run wrote nothing"
    assert KEY not in log
    assert TYPED not in log
    assert KEY not in caplog.text


def test_debug_log_of_the_handshake_hides_the_app_token(caplog):
    from freefall import server

    log = server.ws_logger()
    with caplog.at_level(logging.DEBUG, logger=log.name):
        log.debug("< %s: %s", "Authorization", "Bearer s3cret-token")
    assert "s3cret-token" not in caplog.text and "Bearer [hidden]" in caplog.text
