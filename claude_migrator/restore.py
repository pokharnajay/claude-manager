"""Brings a backup into the signed-in account.

One rule covers every file. A file that is not here yet is added. A file that
is here already is replaced only when the backup's copy is newer, and kept when
the one here is newer. A chat is matched by its session file, so importing the
same backup twice changes nothing the second time, and no chat is ever doubled
up. Nothing that is already here is deleted.

"Newer" is judged by contents wherever the contents say:

* A chat by its own `lastActivityAt` — never by the file's timestamp, which
  Claude bumps when it rewrites session files on sign-in without touching the
  conversation. Judged by timestamp, a stale copy looked newest and was kept.
* A Cowork chat's folder goes with its chat: if the chat comes from the
  backup, so does the folder's content.
* A transcript by its length. Transcripts only ever grow, so the longer one
  holds everything the shorter one does.
* Anything else by its modification time, the only signal there is.

A chat deleted in the signed-in account stays deleted: Claude leaves a
`deleted_<id>` marker holding the time of deletion, and that chat is not brought
back — unless the backup shows it was carried on after that time, somewhere
else. Then it comes back, and the marker is saved to the undo folder and set
aside, since left beside the chat it could hide it again. Markers in the backup
are not carried over, since one could hide a chat that is here.

Three small index files are merged instead, because both sides contribute to
the list each one holds: which chats are archived, Cowork's artifacts, and
scheduled tasks. MCP servers from the backup are added to ~/.claude.json when
one of the same name is not already there.

Before any existing file is changed, a copy of it is saved under
~/Downloads/claude-import-undo-<timestamp>/ at its original path.

A backup from another account is folded into the signed-in account's active
workspace, which is the one Claude shows. A backup of the signed-in account
itself goes back to the workspaces it came from.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import backup, safety, storage
from .safety import SafetyError

ProgressFn = Callable[[int, int, str], None]

UNDO_PREFIX = "claude-import-undo-"

# Copied from ~/.claude. Running state and caches stay behind even if a backup
# holds them.
CLI_IMPORT = frozenset(
    {
        "projects",
        "settings.json",
        "settings.local.json",
        "CLAUDE.md",
        "keybindings.json",
        "plugins",
        "skills",
        "agents",
        "commands",
        "output-styles",
        "hooks",
        "scheduled-tasks",
        "file-history",
        "history.jsonl",
        "todos",
        "plans",
    }
)

# Inside an account's workspace folders: caches, logs and locks that belong to
# the machine or the moment, not to the history.
ACCOUNT_SKIP = frozenset({"rpm", "debug", "backups", ".claude.json.lock", ".DS_Store"})
CACHE_FILE = re.compile(r"^cowork-.*-cache\.json$")
TOMBSTONE = "deleted_"

ARCHIVE_INDEX = "archived-sessions.idx"
ARTIFACTS = "artifacts.json"
TASKS = "scheduled-tasks.json"
MERGED = (ARCHIVE_INDEX, ARTIFACTS, TASKS)

# Filesystems outside APFS round modification times, by up to two seconds on
# exFAT, so two copies that close together count as the same age.
MTIME_SLACK = 2.0


# ----------------------------------------------------------------- the backup


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    account_uuid: str
    label: str
    created_at: datetime | None
    machine: str | None
    tally: storage.Tally
    files: dict[str, int]


def _created(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def read_backup(folder: Path) -> BackupInfo:
    """Check that `folder` is a complete backup, and say who it belongs to.

    Refuses anything else with a reason a person can act on. The folder is
    treated as untrusted: every path it lists must stay inside it, and every
    file must still be there at the size it was backed up.
    """
    manifest_path = folder / backup.MANIFEST
    if not manifest_path.is_file():
        if any(child.name.startswith(backup.PREFIX) for child in folder.glob("*") if child.is_dir()):
            raise SafetyError(
                f"That folder holds backups. Pick one of the {backup.PREFIX}… folders inside it."
            )
        raise SafetyError(
            f"That is not a Claude Manager backup. Pick a {backup.PREFIX}… folder."
        )
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as exc:
        raise SafetyError(f"The backup's manifest cannot be read: {exc}") from None
    if not isinstance(manifest, dict) or manifest.get("format") != backup.FORMAT:
        if isinstance(manifest, dict) and "currentAccount" in manifest:
            raise SafetyError(
                "That backup was made by an older version of Claude Manager. "
                "Make a new one with Back Up."
            )
        raise SafetyError(f"That is not a Claude Manager backup. Pick a {backup.PREFIX}… folder.")
    version = manifest.get("version")
    if not isinstance(version, int) or version > backup.VERSION:
        raise SafetyError("That backup was made by a newer version of Claude Manager. Update this one first.")

    account = manifest.get("account")
    uuid = account.get("uuid") if isinstance(account, dict) else None
    if not isinstance(uuid, str) or not storage.is_uuid(uuid):
        raise SafetyError("The backup does not say which account it came from.")

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise SafetyError("The backup's manifest lists no files.")
    missing = []
    for rel, size in files.items():
        parts = rel.split("/") if isinstance(rel, str) else []
        if (
            not parts
            or parts[0] not in ("account", "app", "cli")
            or any(part in ("", ".", "..") or "\\" in part for part in parts)
            or not isinstance(size, int)
        ):
            raise SafetyError(f"The backup lists a path it should not: {rel!r}")
        path = folder / rel
        safety.require_contained(path, folder, "backup entry")
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            missing.append(rel)
    if missing:
        raise SafetyError(
            f"The backup is incomplete: {len(missing)} file(s) are missing or changed, "
            f"e.g. {missing[0]}. Nothing was imported."
        )

    counts = manifest.get("tally") if isinstance(manifest.get("tally"), dict) else {}
    return BackupInfo(
        path=folder,
        account_uuid=uuid,
        label=account.get("email") or account.get("name") or uuid.split("-")[0],
        created_at=_created(manifest.get("createdAt")),
        machine=manifest.get("machine") if isinstance(manifest.get("machine"), str) else None,
        tally=storage.Tally(
            chats=int(counts.get("chats", 0)),
            scheduled=int(counts.get("scheduled", 0)),
            cowork=int(counts.get("cowork", 0)),
        ),
        files=files,
    )


# --------------------------------------------------------------------- merges


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _merge(name: str, existing, incoming: list):
    """Union of `existing` and every `incoming` value. Returns None to mean
    "leave the file alone" — when a side is unreadable, or nothing changes."""
    if any(value is None for value in incoming):
        return None

    if name == ARCHIVE_INDEX:
        if existing is not None and not isinstance(existing, dict):
            return None
        base = dict(existing or {"v": 1, "archived": []})
        archived = list(base.get("archived") or [])
        for value in incoming:
            if not isinstance(value, dict):
                return None
            archived += [a for a in value.get("archived") or [] if a not in archived]
        base["archived"] = archived
        merged = base

    elif name == ARTIFACTS:
        if existing is not None and not isinstance(existing, list):
            return None
        merged = list(existing or [])

        def key(item):
            if isinstance(item, dict) and "id" in item:
                return ("id", str(item["id"]))
            return ("json", json.dumps(item, sort_keys=True))

        seen = {key(item) for item in merged}
        for value in incoming:
            if not isinstance(value, list):
                return None
            for item in value:
                if key(item) not in seen:
                    seen.add(key(item))
                    merged.append(item)

    elif name == TASKS:
        if existing is not None and not isinstance(existing, dict):
            return None
        if any(not isinstance(value, dict) for value in incoming):
            return None
        merged = dict(existing if existing is not None else incoming[0])
        tasks = list(merged.get("scheduledTasks") or [])
        skips = dict(merged.get("recordedSkips") or {})
        ids = {task.get("id") for task in tasks if isinstance(task, dict)}
        for value in incoming:
            for task in value.get("scheduledTasks") or []:
                if isinstance(task, dict) and task.get("id") not in ids:
                    ids.add(task.get("id"))
                    tasks.append(task)
            for task_id, skip in (value.get("recordedSkips") or {}).items():
                skips.setdefault(task_id, skip)
        merged["scheduledTasks"] = tasks
        merged["recordedSkips"] = skips

    else:
        return None

    return None if merged == existing else merged


# ---------------------------------------------------------------------- plan


@dataclass(frozen=True)
class Copy:
    src: Path
    dst: Path
    replace: bool
    kind: str  # "chat", "cowork", or "file"


@dataclass(frozen=True)
class Write:
    dst: Path
    payload: str
    label: str
    # For a file something else may change while the user reads the plan
    # (~/.claude.json, which Claude Code keeps writing): makes the payload
    # again from the file as it is at that moment, or None if there is
    # nothing left to add. Without it the planned payload is written.
    rebuild: Callable[[], str | None] | None = field(default=None, compare=False)


@dataclass
class ImportPlan:
    info: BackupInfo
    target_uuid: str
    copies: list[Copy] = field(default_factory=list)
    writes: list[Write] = field(default_factory=list)
    kept_newer: int = 0
    unchanged: int = 0
    skipped: int = 0
    deleted_here: int = 0  # chats deleted in this account, which stay deleted
    undeleted: int = 0  # chats deleted here but carried on elsewhere since
    unmark: list[Path] = field(default_factory=list)  # their deletion markers

    def count(self, kind: str, replace: bool) -> int:
        return sum(1 for c in self.copies if c.kind == kind and c.replace == replace)

    @property
    def is_empty(self) -> bool:
        return not self.copies and not self.writes and not self.unmark


def _kind(tree: str, inner: list[str]) -> str:
    if len(inner) == 1 and inner[0].startswith("local_") and inner[0].endswith(".json"):
        return "chat" if tree == storage.CODE_TREE else "cowork"
    return "file"


def _skip_in_account(inner: list[str]) -> bool:
    return (
        any(part in ACCOUNT_SKIP for part in inner)
        or bool(CACHE_FILE.match(inner[-1]))
        or inner[0].startswith(TOMBSTONE)
    )


def _session_id(entry: str) -> str | None:
    """`local_<id>.json` and its `local_<id>/` folder both belong to chat <id>."""
    if not entry.startswith("local_"):
        return None
    return entry[len("local_"):].removesuffix(".json")


def plan_import(
    info: BackupInfo,
    app_support: Path,
    cli_home: Path,
    target: storage.Account,
    target_org: storage.Org,
) -> ImportPlan:
    """Work out exactly what an import would change. Writes nothing."""
    plan = ImportPlan(info=info, target_uuid=target.uuid)
    same_account = info.account_uuid == target.uuid

    chosen: dict[Path, tuple[Path, str, str, tuple | None]] = {}  # dst -> (src, kind, rule, chat)
    revived: dict[Path, bool] = {}  # deletion marker here -> whether its chat comes back
    merges: dict[Path, list[Path]] = {}
    mcp_source: Path | None = None

    for rel in info.files:
        parts = rel.split("/")
        src = info.path / rel
        section = parts[0]

        if section == "account":
            if len(parts) < 4 or not storage.is_uuid(parts[2]):
                plan.skipped += 1
                continue
            tree, org, inner = parts[1], parts[2], parts[3:]
            if _skip_in_account(inner):
                plan.skipped += 1
                continue
            # The skills plugin is kept in a backup but never imported: Claude
            # downloads it for each account from claude.ai, and folding one
            # account's copy into another's swaps parts of a generated plugin.
            if tree not in storage.SESSION_TREES:
                plan.skipped += 1
                continue
            destination_org = org if same_account else target_org.uuid
            dst = app_support.joinpath(tree, target.uuid, destination_org, *inner)
            safety.require_contained(dst, app_support, "destination")
            chat = _session_id(inner[0])
            marker = app_support / tree / target.uuid / destination_org / f"{TOMBSTONE}{chat}"
            if chat and marker.exists():
                if marker not in revived:
                    revived[marker] = _used_after_deletion(
                        info.path.joinpath(*parts[:3], f"local_{chat}.json"), marker
                    )
                    if revived[marker]:
                        plan.undeleted += 1
                        plan.unmark.append(marker)
                    else:
                        plan.deleted_here += 1
                if not revived[marker]:
                    continue
            if len(inner) == 1 and inner[0] in MERGED:
                merges.setdefault(dst, []).append(src)
                continue
            kind = _kind(tree, inner)
            if chat:
                rule = "chat" if kind != "file" else "chat folder"
                chat = (dst.parents[len(inner) - 1], chat)
            else:
                rule = "file"

        elif section == "app":
            if len(parts) < 2 or parts[1] not in backup.APP_ITEMS:
                plan.skipped += 1
                continue
            dst = app_support.joinpath(*parts[1:])
            safety.require_contained(dst, app_support, "destination")
            kind, rule, chat = "file", "file", None

        else:  # cli
            if parts[1:] == [backup.MCP_FILE]:
                mcp_source = src
                continue
            if len(parts) < 2 or parts[1] not in CLI_IMPORT:
                plan.skipped += 1
                continue
            dst = cli_home.joinpath(*parts[1:])
            safety.require_contained(dst, cli_home, "destination")
            kind, chat = "file", None
            rule = "transcript" if parts[1] == "projects" and dst.suffix == ".jsonl" else "file"

        # Two workspaces folded into one can hold the same file. The newer wins.
        current = chosen.get(dst)
        if current is None or _verdict(src, current[0], rule) == "backup":
            chosen[dst] = (src, kind, rule, chat)

    # Chats first: their folders follow whatever was decided for them.
    decided: dict[tuple, str] = {}
    for dst, (src, kind, rule, chat) in sorted(chosen.items(), key=lambda item: item[1][2] != "chat"):
        if dst.is_symlink() or (dst.exists() and not dst.is_file()):
            plan.skipped += 1  # something of a different shape is in the way
            continue
        if not dst.exists():
            verdict = "add"
        elif rule == "chat folder":
            differs = _verdict(src, dst, "file") != "same"
            verdict = decided.get(chat, "backup") if differs else "same"
        else:
            verdict = _verdict(src, dst, rule)
        if rule == "chat":
            decided[chat] = "backup" if verdict == "add" else verdict

        if verdict in ("add", "backup"):
            plan.copies.append(Copy(src, dst, replace=verdict == "backup", kind=kind))
        elif verdict == "here":
            plan.kept_newer += 1
        else:
            plan.unchanged += 1

    for dst, sources in merges.items():
        existing = _read_json(dst) if dst.exists() else None
        if dst.exists() and existing is None:
            plan.skipped += 1  # unreadable here — rewriting it could lose what Claude can still read
            continue
        merged = _merge(dst.name, existing, [_read_json(src) for src in sources])
        if merged is not None:
            plan.writes.append(Write(dst, json.dumps(merged, indent=2), dst.name))

    if mcp_source is not None:
        write = _plan_mcp(mcp_source, cli_home.parent / ".claude.json")
        if write is not None:
            plan.writes.append(write)

    plan.copies.sort(key=lambda c: str(c.dst))
    return plan


def _last_activity(path: Path) -> float | None:
    data = _read_json(path)
    value = data.get("lastActivityAt") if isinstance(data, dict) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _used_after_deletion(chat: Path, marker: Path) -> bool:
    """True when the backup's chat had a message after it was deleted here.

    A marker holds the deletion time in milliseconds. One that cannot be read
    keeps the chat deleted: guessing wrong would resurrect what was thrown away.
    """
    try:
        deleted_at = int(marker.read_text().strip())
    except (OSError, ValueError):
        return False
    last = _last_activity(chat) if chat.is_file() else None
    return last is not None and last > deleted_at


def _verdict(backup_copy: Path, here: Path, rule: str) -> str:
    """Which copy is newer: "backup", "here", or "same" when neither is."""
    if rule == "chat":
        theirs, ours = _last_activity(backup_copy), _last_activity(here)
        if theirs is not None and ours is not None:
            if theirs == ours:
                return "same"  # the same conversation, whatever Claude rewrote since
            return "backup" if theirs > ours else "here"

    there, ours_stat = backup_copy.stat(), here.stat()
    if rule == "transcript":
        if there.st_size == ours_stat.st_size:
            return "same"
        return "backup" if there.st_size > ours_stat.st_size else "here"

    if ours_stat.st_mtime > there.st_mtime + MTIME_SLACK:
        return "here"
    if there.st_mtime > ours_stat.st_mtime + MTIME_SLACK or there.st_size != ours_stat.st_size:
        return "backup"
    return "same"


def _plan_mcp(source: Path, claude_json: Path) -> Write | None:
    incoming = _read_json(source)
    servers = incoming.get("mcpServers") if isinstance(incoming, dict) else None
    if not isinstance(servers, dict) or not servers:
        return None
    merged = _merge_mcp(servers, claude_json)
    if merged is None:
        return None
    payload, count = merged
    return Write(claude_json, payload, f"{count} MCP server(s)",
                 rebuild=lambda: (_merge_mcp(servers, claude_json) or (None,))[0])


def _merge_mcp(servers: dict, claude_json: Path) -> tuple[str, int] | None:
    """~/.claude.json with the servers it lacks added, and how many; None if
    it has them all or cannot be read (it is then never rewritten)."""
    data = _read_json(claude_json) if claude_json.exists() else {}
    if not isinstance(data, dict):
        return None
    present = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
    added = {name: config for name, config in servers.items() if name not in present}
    if not added:
        return None
    data["mcpServers"] = {**present, **added}
    return json.dumps(data, indent=2), len(added)


# ------------------------------------------------------------------- execute


@dataclass
class ImportResult:
    added: int = 0
    replaced: int = 0
    merged: int = 0
    failed: list[tuple[Path, str]] = field(default_factory=list)
    undo: Path | None = None
    # A full backup of the account made just before the import (Migrate makes one).
    before: Path | None = None


def _undo_rel(path: Path, app_support: Path, cli_home: Path) -> str:
    for root, name in ((app_support, "Claude"), (cli_home, ".claude")):
        if path == root or root in path.parents:
            return f"{name}/{path.relative_to(root).as_posix()}"
    return path.name


def execute_import(
    plan: ImportPlan,
    app_support: Path,
    cli_home: Path,
    undo_parent: Path | None = None,
    progress: ProgressFn | None = None,
) -> ImportResult:
    """Carry out the plan, after saving a copy of everything it will change."""
    result = ImportResult()
    changing = (
        [c.dst for c in plan.copies if c.replace]
        + [w.dst for w in plan.writes if w.dst.exists()]
        + list(plan.unmark)
    )

    if changing:
        undo = (undo_parent or backup.DOWNLOADS) / f"{UNDO_PREFIX}{datetime.now():%Y%m%d-%H%M%S}"
        suffix = 2
        while undo.exists():
            undo = undo.with_name(f"{UNDO_PREFIX}{datetime.now():%Y%m%d-%H%M%S}-{suffix}")
            suffix += 1
        for path in changing:
            saved = undo / _undo_rel(path, app_support, cli_home)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, saved)
        (undo / "README.txt").write_text(
            "Claude Manager saved these files just before an import changed them.\n"
            "Each sits at its original path: Claude/ is ~/Library/Application Support/Claude,\n"
            ".claude/ is ~/.claude. Copy one back by hand to undo that change.\n"
        )
        result.undo = undo

    total = len(plan.copies) + len(plan.writes)
    step = max(1, total // 200)
    for number, copy in enumerate(plan.copies, start=1):
        if progress and (number % step == 0 or number == total):
            progress(number, total, "Importing")
        try:
            if safety.place_file(copy.src, copy.dst, replace=copy.replace):
                if copy.replace:
                    result.replaced += 1
                else:
                    result.added += 1
        except OSError as exc:
            result.failed.append((copy.dst, str(exc)))

    for write in plan.writes:
        try:
            payload = write.rebuild() if write.rebuild is not None else write.payload
            if payload is None:
                continue
            safety.write_atomic(write.dst, payload)
            result.merged += 1
        except OSError as exc:
            result.failed.append((write.dst, str(exc)))

    # Last, once the chats they belong to are in place. Each was saved above.
    for marker in plan.unmark:
        try:
            marker.unlink()
        except OSError as exc:
            result.failed.append((marker, str(exc)))
    return result
