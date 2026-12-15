"""Brain trace and log level: the server keeps the brain's step-by-step
trace in logging (DEBUG, keys redacted) instead of dropping it."""

import logging

from freefall.cli import setup_logging
from freefall.redact import remember_env
from freefall.server import session


def test_trace_is_debug_only_and_redacted(caplog, monkeypatch):
    monkeypatch.setenv("FREEFALL_TEST_KEY", "sk-test-0123456789abcdef0123456789")
    remember_env("FREEFALL_TEST_KEY")
    with caplog.at_level(logging.INFO, logger="freefall.brain"):
        session._trace("cmd 1.1 click 5 5")
    assert caplog.records == []
    with caplog.at_level(logging.DEBUG, logger="freefall.brain"):
        session._trace("provider error: bad key sk-test-0123456789abcdef0123456789")
    assert "provider error" in caplog.text and "sk-test-0123456789abcdef0123456789" not in caplog.text


def test_log_level_from_environment(monkeypatch):
    root = logging.getLogger()
    saved = root.level, list(root.handlers)
    try:
        root.handlers.clear()
        monkeypatch.setenv("FREEFALL_LOG_LEVEL", "debug")
        setup_logging()
        assert root.level == logging.DEBUG
        root.handlers.clear()
        monkeypatch.setenv("FREEFALL_LOG_LEVEL", "nonsense")
        setup_logging()
        assert root.level == logging.WARNING
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
