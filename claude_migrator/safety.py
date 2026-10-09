"""Guard rails shared by backup and import.

Every write this tool performs goes through here. The rules are:

* A file is never written in place. It is copied to a temporary file beside
  its destination and renamed over it, so nothing ever sees half a file.
* A new file is put in place with an exclusive link, so it can never clobber a
  file that appeared after the import was planned.
* Nothing is copied from or to a path that escapes the directory it belongs to.
* Nothing that was already there is ever deleted.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


class SafetyError(Exception):
    """A precondition for writing was not met. Nothing was written."""


# --------------------------------------------------------------------- paths


def is_contained(path: Path, root: Path) -> bool:
    """True when `path` resolves to somewhere inside `root`.

    Guards against a symlinked or `..`-laden entry pulling a copy outside the
    directory being migrated.
    """
    try:
        resolved_root = root.resolve(strict=False)
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return resolved == resolved_root or resolved_root in resolved.parents


def require_contained(path: Path, root: Path, what: str) -> None:
    if not is_contained(path, root):
        raise SafetyError(f"{what} resolves outside {root}: {path}")


# --------------------------------------------------------------------- space


def free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return usage.free


def require_free_space(destination: Path, needed: int, margin: float = 1.15) -> None:
    """Refuse to start a copy that cannot finish.

    APFS clones make the real cost near zero, but the fallback path is a true
    copy, so the requirement is checked against the uncloned size.
    """
    available = free_bytes(destination)
    required = int(needed * margin)
    if available < required:
        raise SafetyError(
            f"Not enough free space: {required // 1_000_000} MB needed, "
            f"{available // 1_000_000} MB available."
        )


# --------------------------------------------------------------------- writes


def place_file(src: Path, dst: Path, replace: bool) -> bool:
    """Copy `src` to `dst` in one step, keeping its modification time.

    With `replace` False the copy only lands if `dst` still does not exist, and
    False is returned if it does. With `replace` True an existing file is
    swapped for the copy atomically.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".migrator", dir=dst.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as source:
            shutil.copyfileobj(source, out)
        shutil.copystat(src, temp)
        if replace:
            os.replace(temp, dst)
            return True
        try:
            os.link(temp, dst)
        except FileExistsError:
            return False
        return True
    finally:
        temp.unlink(missing_ok=True)


def write_atomic(path: Path, payload: str) -> None:
    """Replace a file's contents in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------- lock


class SingleInstance:
    """Stops two copies of the tool from writing at the same time."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> SingleInstance:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            os.write(self._fd, str(os.getpid()).encode())
        except FileExistsError:
            if self._stale():
                self.path.unlink(missing_ok=True)
                return self.__enter__()
            raise SafetyError(
                "Another copy of Claude Migrator is already running."
            ) from None
        return self

    def _stale(self) -> bool:
        try:
            pid = int(self.path.read_text().strip())
        except (OSError, ValueError):
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
        self.path.unlink(missing_ok=True)
