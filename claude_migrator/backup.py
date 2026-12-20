"""Saves one account's Claude history, and this Mac's Claude setup, to a folder.

A backup is a plain folder in ~/Downloads named `claude-app-backup-<timestamp>`:

    manifest.json                       who it belongs to, and every file in it
    account/claude-code-sessions/<org>/ Claude Code chats, archive flags, tasks
    account/local-agent-mode-sessions/<org>/
                                        Cowork chats, memory, plugins, settings
    account/skills-plugin/<org>/        the account's Cowork skills, for
                                        reference — Claude re-downloads them
    app/                                desktop MCP servers and extensions
    cli/                                ~/.claude — transcripts, settings,
                                        plugins, skills, scheduled tasks …
    cli/mcp-servers.json                MCP servers from ~/.claude.json

Left out on purpose: sign-in state and tokens (config.json, cookies, browser
storage), caches, and the multi-gigabyte VM images Claude downloads again.

Copies go through `cp -c`, which asks APFS for a clone: the copy shares blocks
with the original until one of them changes, so even gigabytes of transcripts
take seconds and almost no disk.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import safety, storage
from .safety import SafetyError

ProgressFn = Callable[[int, int, str], None]

DOWNLOADS = Path.home() / "Downloads"

PREFIX = "claude-app-backup-"
FORMAT = "claude-app-backup"
VERSION = 1
MANIFEST = "manifest.json"

# Machine-wide desktop setup worth carrying along.
APP_ITEMS = (
    "claude_desktop_config.json",
    "Claude Extensions",
    "Claude Extensions Settings",
    "extensions-installations.json",
    "mcp-user-tool-toggles.json",
)

# Everything in ~/.claude is kept except what is running state, cache, or a
# secret. Session keys in particular must never land in a folder in Downloads.
CLI_SKIP = frozenset(
    {
        "sessions",
        "session-env",
        "shell-snapshots",
        "telemetry",
        "statsig",
        "cache",
        "debug",
        "ide",
        "paste-cache",
        ".DS_Store",
        "Icon\r",
    }
)

MCP_FILE = "mcp-servers.json"


@dataclass(frozen=True)
class Item:
    label: str
    src: Path
    rel: str  # where it lands inside the backup


def items_for(
    account_uuid: str, app_support: Path, cli_home: Path, include_cli: bool = True
) -> list[Item]:
    """Everything that goes into a backup of one account, in copy order.

    `include_cli` False leaves ~/.claude out, for a move between two Claude
    instances on this Mac: they share that folder, so there is nothing to carry.
    """
    found = [
        Item("Claude Code chats", app_support / storage.CODE_TREE / account_uuid,
             f"account/{storage.CODE_TREE}"),
        Item("Cowork chats", app_support / storage.AGENT_TREE / account_uuid,
             f"account/{storage.AGENT_TREE}"),
    ]
    skills = app_support / storage.AGENT_TREE / storage.SKILLS_TREE
    if skills.is_dir():
        for org in sorted(skills.iterdir()):
            if storage.is_uuid(org.name):
                found.append(Item("Cowork skills", org / account_uuid,
                                  f"account/{storage.SKILLS_TREE}/{org.name}"))
    for name in APP_ITEMS:
        found.append(Item("Desktop setup", app_support / name, f"app/{name}"))
    if include_cli and cli_home.is_dir():
        for entry in sorted(cli_home.iterdir()):
            if entry.name not in CLI_SKIP:
                found.append(Item("Claude Code setup", entry, f"cli/{entry.name}"))
    return [item for item in found if item.src.exists() and not item.src.is_symlink()]


def linked_items(cli_home: Path) -> list[str]:
    """Top-level entries of ~/.claude that are symlinks (dotfile setups often
    link settings.json, CLAUDE.md or skills). A backup leaves them out, since
    what they point to lives elsewhere; the window says which."""
    try:
        return sorted(e.name for e in cli_home.iterdir() if e.is_symlink() and e.name not in CLI_SKIP)
    except OSError:
        return []


def _files(root: Path):
    """Regular files under `root`, never following a symlink."""
    if root.is_file():
        yield root
        return
    for folder, dirs, files in os.walk(root):
        base = Path(folder)
        dirs[:] = [d for d in dirs if not (base / d).is_symlink()]
        for name in files:
            path = base / name
            if not path.is_symlink():
                yield path


def _clone(src: Path, dst: Path) -> None:
    """Clone on APFS, plain copy anywhere else. Modification times are kept,
    because import uses them to tell which copy of a file is newer."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["cp", "-c", "-p", "-R", str(src), str(dst)], capture_output=True, text=True
    )
    if result.returncode == 0:
        return
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
    else:
        shutil.copy2(src, dst)


def _destination(parent: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = parent / f"{PREFIX}{stamp}"
    suffix = 2
    while dest.exists():
        dest = parent / f"{PREFIX}{stamp}-{suffix}"
        suffix += 1
    return dest


def _cli_mcp_servers(cli_home: Path) -> dict:
    """The MCP servers from ~/.claude.json — and nothing else from it, since
    the rest of that file describes who is signed in."""
    try:
        data = json.loads((cli_home.parent / ".claude.json").read_text())
    except (OSError, ValueError):
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else {}


@dataclass
class BackupResult:
    path: Path
    files: int
    total_bytes: int
    left_out: list[str] = field(default_factory=list)  # symlinks in ~/.claude, not followed


def run_backup(
    account: storage.Account,
    tally: storage.Tally,
    who: dict,
    app_support: Path,
    cli_home: Path,
    parent: Path | None = None,
    progress: ProgressFn | None = None,
    include_cli: bool = True,
) -> BackupResult:
    """Copy everything belonging to `account` into a new folder, then verify it.

    The manifest is written last, after every file has been checked against its
    source, so a folder with a manifest is a complete backup by construction.
    If anything goes wrong the half-made folder is removed and nothing else has
    been touched.
    """
    parent = parent or DOWNLOADS
    items = items_for(account.uuid, app_support, cli_home, include_cli)
    if not any(item.rel.startswith("account/") for item in items):
        raise SafetyError("This account has nothing on this Mac to back up yet.")

    if progress:
        progress(0, 0, "Listing files…")
    # Size of every file before copying. ~/.claude is live (Claude Code keeps
    # writing transcripts and history while this runs), so a file may grow,
    # change or vanish between this list and the copy; the check below allows
    # for that, and only a copy that does not match its file is an error.
    listed: dict[str, tuple[Path, int]] = {}
    for item in items:
        for path in _files(item.src):
            rel = item.rel if path == item.src else f"{item.rel}/{path.relative_to(item.src).as_posix()}"
            try:
                listed[rel] = (path, path.stat().st_size)
            except OSError:
                continue  # gone already
    total = sum(size for _, size in listed.values())

    parent.mkdir(parents=True, exist_ok=True)
    safety.require_free_space(parent, total)
    dest = _destination(parent)
    dest.mkdir()
    try:
        for number, item in enumerate(items, start=1):
            if progress:
                progress(number, len(items), item.label)
            _clone(item.src, dest / item.rel)

        if progress:
            progress(0, 0, "Checking the copy…")
        index: dict[str, int] = {}
        damaged = []
        for rel, (src, before) in listed.items():
            copy = dest / rel
            copied = copy.stat().st_size if copy.is_file() and not copy.is_symlink() else None
            try:
                now = src.stat().st_size
            except OSError:
                now = None
            if copied is None:
                if now is not None:
                    damaged.append(rel)  # still there, yet not copied
                continue  # deleted before it could be copied: nothing to keep
            low, high = min(before, now if now is not None else before), max(before, now or 0)
            if before == now and copied != before or not low <= copied <= high:
                damaged.append(rel)
                continue
            index[rel] = copied

        servers = _cli_mcp_servers(cli_home) if include_cli else {}
        if servers:
            payload = json.dumps({"mcpServers": servers}, indent=2)
            safety.write_atomic(dest / "cli" / MCP_FILE, payload)
            index[f"cli/{MCP_FILE}"] = (dest / "cli" / MCP_FILE).stat().st_size

        if damaged:
            raise SafetyError(
                f"The copy did not match the original ({len(damaged)} file(s), "
                f"e.g. {damaged[0]}). Nothing was changed."
            )

        manifest = {
            "format": FORMAT,
            "version": VERSION,
            "createdAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "machine": socket.gethostname(),
            "account": {"uuid": account.uuid, **who},
            "workspaces": [org.uuid for org in account.orgs],
            "tally": {"chats": tally.chats, "scheduled": tally.scheduled, "cowork": tally.cowork},
            "files": index,
        }
        safety.write_atomic(dest / MANIFEST, json.dumps(manifest, indent=1))
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return BackupResult(path=dest, files=len(index), total_bytes=sum(index.values()),
                        left_out=linked_items(cli_home) if include_cli else [])
