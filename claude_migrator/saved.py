"""The backups in Downloads: what each one is, and deleting one for good.

Only folders this app makes are listed or deleted: full backups
(claude-app-backup-…, with a manifest) and the undo copies an import used to
leave (claude-import-undo-…). Anything else in Downloads is never touched.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import backup, restore, storage
from .safety import SafetyError

BACKUP = "backup"
UNDO = "undo"
STAMP = re.compile(r"(\d{8}-\d{6})")


@dataclass(frozen=True)
class Saved:
    path: Path
    kind: str  # BACKUP or UNDO
    created: datetime | None
    account: str | None  # e-mail, name, or the start of the account id
    account_uuid: str | None
    tally: storage.Tally | None
    readable: bool  # a backup whose manifest could be read, so it can be imported


def _kind(path: Path) -> str | None:
    if path.name.startswith(backup.PREFIX):
        return BACKUP
    if path.name.startswith(restore.UNDO_PREFIX):
        return UNDO
    return None


def _stamp(name: str) -> datetime | None:
    match = STAMP.search(name)
    try:
        return datetime.strptime(match.group(1), "%Y%m%d-%H%M%S") if match else None
    except ValueError:
        return None


_cache: dict[tuple[str, int], Saved | None] = {}


def describe(path: Path) -> Saved | None:
    """What a folder holds, read again only when its manifest changes, since
    a big backup's manifest takes a moment to parse. Anything not made by this
    app is passed over without being looked at."""
    if _kind(path) is None:
        return None
    try:
        stamp = (path / backup.MANIFEST).stat().st_mtime_ns
    except OSError:
        stamp = -1
    key = (str(path), stamp)
    if key not in _cache:
        for old in [k for k in _cache if k[0] == key[0]]:
            del _cache[old]  # the same folder, before its manifest changed
        _cache[key] = _describe(path)
    return _cache[key]


def _describe(path: Path) -> Saved | None:
    kind = _kind(path)
    if kind is None or path.is_symlink() or not path.is_dir():
        return None
    created, account, uuid, tally, readable = _stamp(path.name), None, None, None, False
    if kind == BACKUP:
        try:
            manifest = json.loads((path / backup.MANIFEST).read_text())
        except (OSError, ValueError):
            manifest = None
        if isinstance(manifest, dict) and manifest.get("format") == backup.FORMAT:
            readable = True
            who = manifest.get("account") if isinstance(manifest.get("account"), dict) else {}
            uuid = who.get("uuid") if isinstance(who.get("uuid"), str) else None
            account = who.get("email") or who.get("name") or (uuid.split("-")[0] if uuid else None)
            created = restore._created(manifest.get("createdAt")) or created
            counts = manifest.get("tally") if isinstance(manifest.get("tally"), dict) else {}
            try:
                tally = storage.Tally(chats=int(counts.get("chats", 0)),
                                      scheduled=int(counts.get("scheduled", 0)),
                                      cowork=int(counts.get("cowork", 0)))
            except (TypeError, ValueError):
                tally = None
    if created is not None and created.tzinfo is not None:
        created = created.astimezone().replace(tzinfo=None)
    return Saved(path, kind, created, account, uuid, tally, readable)


def list_saved(folder: Path | None = None) -> list[Saved]:
    """Every backup and undo copy in Downloads, newest first."""
    folder = folder or backup.DOWNLOADS
    try:
        children = list(folder.iterdir())
    except OSError:
        return []
    found = [s for s in (describe(child) for child in children) if s is not None]
    present = {str(child) for child in children}
    for gone in [k for k in _cache if k[0] not in present and Path(k[0]).parent == folder]:
        del _cache[gone]
    return sorted(found, key=lambda s: (s.created or datetime.min, s.path.name), reverse=True)


def delete_saved(path: Path, folder: Path | None = None) -> None:
    """Delete a backup or undo copy for good. Refuses anything else."""
    folder = folder or backup.DOWNLOADS
    if (
        _kind(path) is None
        or path.is_symlink()
        or not path.is_dir()
        or path.parent.resolve() != folder.resolve()
    ):
        raise SafetyError("Only backups made by Claude Manager, in Downloads, can be deleted here.")
    shutil.rmtree(path)
    for key in [k for k in _cache if k[0] == str(path)]:
        del _cache[key]
