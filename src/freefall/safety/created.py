"""Full access: the files and folders the AI created, kept across restarts.

The safety gate lets Full access `rm` a path only when the AI made it (see
gate.own_delete). This set remembers those paths in a small owner-only JSON
file under the data folder, so a restart does not forget them. On load it
drops every path that no longer exists (so a file someone else makes later
under the same name is not the AI's), and every path that is not absolute or
is a system location. A file another user could have written is ignored.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from collections.abc import Iterable

FILENAME = "created-paths.json"
MAX_PATHS = 5000


def _trusted(p: Path) -> bool:
    """Owned by this user and not writable by group or others."""
    if sys.platform == "win32":
        return False  # no ownership check here; the exception is POSIX-only anyway
    try:
        st = p.lstat()
    except OSError:
        return False
    import stat

    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


class CreatedPaths(set):
    """A set of absolute paths; `add` and `forget` write it to `path`."""

    def __init__(self, path: str | Path | None = None):
        super().__init__()
        self.path = Path(path) if path else None
        if self.path is not None:
            self._load()

    def _load(self) -> None:
        from .gate import is_system_path

        assert self.path is not None
        if not self.path.exists() or not _trusted(self.path) or not _trusted_dir(self.path.parent):
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(data, list):
            return
        kept = {
            os.path.normpath(p) for p in data
            if isinstance(p, str) and os.path.isabs(p) and not is_system_path(p) and os.path.lexists(p)
        }
        super().update(kept)
        if sorted(kept) != data:
            self._save()

    def add(self, p: str) -> None:
        if p in self:
            return
        super().add(p)
        self._save()

    def forget(self, paths: Iterable[str]) -> None:
        """Drop these paths and everything inside them (they were deleted)."""
        gone = {c for c in self for p in paths if c == p or c.startswith(p + os.sep)}
        if gone:
            self.difference_update(gone)
            self._save()

    def _save(self) -> None:
        if self.path is None or sys.platform == "win32":
            return
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not _trusted_dir(self.path.parent):
                return
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".created-", suffix=".json")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(sorted(self)[-MAX_PATHS:], f)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise
        except OSError:
            pass  # the set still works for this session


def _trusted_dir(d: Path) -> bool:
    try:
        st = d.stat()
    except OSError:
        return False
    return st.st_uid == os.getuid() and not st.st_mode & 0o022
