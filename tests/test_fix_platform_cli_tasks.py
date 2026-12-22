from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import cli, config
from freefall.tasks import TaskStore
from freefall.types import DisplayGeometry


@pytest.fixture
def desk(monkeypatch, tmp_path):
    """`freefall run` in dry-run with a drawn screen and no hooks."""
    monkeypatch.setattr(config, "CONFIG_PATHS", [])
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FREEFALL_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr("freefall.capture.displays.pick_display",
                        lambda i=0: DisplayGeometry(1, 0, 0, 64, 40, 1.0, True))
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (1.0, 1.0))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *a: SimpleNamespace(
        name="drawn", grab=lambda d, m: Image.new("RGB", (64, 40), "white")))
    return tmp_path


RUN = ["run", "--provider", "fake:demo", "--decider", "local", "--no-tap", "--quiet", "--max-turns", "1"]


def test_each_run_is_its_own_task(desk, monkeypatch):
    from freefall.brain import Brain

    seen = []

    async def run(self, task):
        if self.tasks.active() is None:  # what the real run does
            self.tasks.add(task, activate=True)
        seen.append(self.tasks.active().title)
        return SimpleNamespace(status="done", turns=1, commands=0, summary="", error=None, timings=[])
    monkeypatch.setattr(Brain, "run", run)
    assert cli.main([*RUN, "--text", "first request"]) == 0
    assert cli.main([*RUN, "--text", "second request"]) == 0
    # Before: the first request stayed "active" for ever and the planner was
    # told it is still working on it in every later run.
    assert seen == ["first request", "second request"]
    store = TaskStore(desk / "data" / "tasks.sqlite")
    assert [t.status for t in store.list()] == ["done", "done"]
    store.close()
