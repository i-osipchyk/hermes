"""Two ways the pipeline's state files could be lost, closed.

* **A write that dies halfway.** ``ideas.json`` is the one artifact that is neither code nor
  cache (CLAUDE.md): losing it loses the thinking. ``atomic_write_text`` writes a temp file in
  the same directory and renames it over the target, so a kill leaves the old file or the new
  one, never half of either.
* **Two processes updating at once.** Every update is read-modify-write; two drivers (or a
  driver and you at a shell) each read the old list and the second write erases the first's.
  ``file_lock`` is an advisory ``flock`` on a sibling ``.lock`` file: the OS releases it when
  the holder dies, so a crash never leaves a stale lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path


class LockHeld(RuntimeError):
    """The lock is held by another process (non-blocking acquisition failed)."""

    def __init__(self, path: Path, holder: str = ""):
        super().__init__(f"{path} is locked" + (f" by {holder}" if holder else ""))
        self.path, self.holder = path, holder


def atomic_write_text(path: Path | str, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def file_lock(path: Path | str, *, blocking: bool = True, note: str = "") -> Iterator[None]:
    """Hold an exclusive advisory lock on ``path`` for the block. ``blocking=False`` raises
    :class:`LockHeld` at once if someone else has it. ``note`` (a pid, say) is written into the
    file so the one who is refused can say who is holding it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            holder = os.pread(fd, 200, 0).decode(errors="replace").strip()
            raise LockHeld(path, holder) from None
        if note:
            os.ftruncate(fd, 0)
            os.pwrite(fd, note.encode(), 0)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
