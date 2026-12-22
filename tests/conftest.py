"""Keep the suite away from this computer's own Freefall and make runs alike.

Config's folders (`data_dir`, `runs_dir`, the user config file) are read from
the home folder when freefall is imported, so the home folder and the
environment are swapped here, before that import. Without this the suite adds
its own tasks to what a developer's Freefall has learned
(~/.freefall/learning), and reads their saved instructions, settings and keys
(with a key set, some tests then call that provider).
"""
import atexit
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

HOME = Path(tempfile.mkdtemp(prefix="freefall-tests-home-"))
atexit.register(shutil.rmtree, HOME, ignore_errors=True)
os.environ["HOME"] = os.environ["USERPROFILE"] = str(HOME)
for name in list(os.environ):
    # Proxies too: through one, a request to a real host looks like a local one.
    if name.startswith("FREEFALL_") or name.endswith("_API_KEY") or name.lower().endswith("_proxy"):
        del os.environ[name]

from freefall.server.session import Session


@pytest.fixture(autouse=True)
def fresh_home():
    """What one test saved in the home folder is gone before the next."""
    yield
    shutil.rmtree(HOME / ".freefall", ignore_errors=True)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """A test that looks up a real host fails, even where the code under test
    treats an unreachable host as normal."""
    lookup, asked = socket.getaddrinfo, []

    def local_only(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in (None, "", "localhost", "::1") or name.startswith("127."):
            return lookup(host, *args, **kwargs)
        asked.append(name)
        raise socket.gaierror(f"tests have no network ({name})")

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    yield
    assert not asked, f"looked up {asked}: stub the client, or point it at 127.0.0.1"


@pytest.fixture(autouse=True)
def instant_confirmations(monkeypatch):
    """Scripted clients answer confirmations at once; the real cooldown
    (Session.CONFIRM_COOLDOWN_S) has its own test in test_permissions.py."""
    monkeypatch.setattr(Session, "CONFIRM_COOLDOWN_S", 0.0)
