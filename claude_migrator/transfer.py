"""Moves chats and setup from one Claude instance on this Mac into another.

It is a back up and an import done in one step: the account signed in to the
source instance is backed up to a private working folder, and that backup is
imported into the account signed in to the target instance, under the import's
rules — nothing deleted, a chat matched by its session file so none is ever
doubled, and the newer copy of each kept. The working folder is removed
afterwards.

Before anything in the target changes, its whole account is backed up to
Downloads, and the copies of the files the import replaces go inside that
backup, so one folder holds everything needed to go back.

A backup already in Downloads can be imported into an instance the same way.

~/.claude is left out of the backup, because every instance shares it: the
transcripts the chats need are already where the target looks for them.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import backup, instances, restore, storage
from .instances import Instance
from .safety import SafetyError

ProgressFn = Callable[[int, int, str], None]

WORK = instances.HOME / "transfers"


@dataclass
class Transfer:
    source: Instance | None  # None when importing a backup from Downloads
    target: Instance
    folder: Path  # the backup being imported
    plan: restore.ImportPlan
    keep_folder: bool = False  # a backup in Downloads is the person's; never removed here


def signed_in(instance: Instance) -> str:
    uuid = storage.current_account_uuid(instance.data_dir)
    if uuid is None:
        raise SafetyError(f"No account is signed in to {instance.name}. Open it and sign in first.")
    return uuid


def prepare(
    source: Instance,
    target: Instance,
    cli_home: Path,
    who: dict | None = None,
    work: Path | None = None,
    progress: ProgressFn | None = None,
) -> Transfer:
    """Back up the source account and plan the import. Changes nothing in either
    instance."""
    if source.key == target.key:
        raise SafetyError("Pick two different instances.")
    source_uuid = signed_in(source)
    target_uuid = signed_in(target)

    account = storage.find_account(source.data_dir, source_uuid)
    made = backup.run_backup(
        account, storage.tally(account), who or {}, source.data_dir, cli_home,
        parent=work or WORK, progress=progress, include_cli=False,
    )
    try:
        info = restore.read_backup(made.path)
        target_account = storage.find_account(target.data_dir, target_uuid)
        org = storage.active_org(target_account)
        if org is None:
            raise SafetyError(f"Open {target.name} once with its account, then try again.")
        plan = restore.plan_import(info, target.data_dir, cli_home, target_account, org)
    except BaseException:
        shutil.rmtree(made.path, ignore_errors=True)
        raise
    return Transfer(source, target, made.path, plan)


def prepare_import(folder: Path, target: Instance, cli_home: Path) -> Transfer:
    """Plan importing a backup from Downloads into `target`. Changes nothing."""
    target_uuid = signed_in(target)
    info = restore.read_backup(folder)
    target_account = storage.find_account(target.data_dir, target_uuid)
    org = storage.active_org(target_account)
    if org is None:
        raise SafetyError(f"Open {target.name} once with its account, then try again.")
    plan = restore.plan_import(info, target.data_dir, cli_home, target_account, org)
    return Transfer(None, target, folder, plan, keep_folder=True)


def backup_target(
    target: Instance,
    cli_home: Path,
    who: dict | None = None,
    downloads: Path | None = None,
    progress: ProgressFn | None = None,
) -> Path | None:
    """Back up the target's account to Downloads. None when it has nothing on
    this Mac yet, so there is nothing an import could overwrite."""
    uuid = signed_in(target)
    items = backup.items_for(uuid, target.data_dir, cli_home, include_cli=False)
    if not any(item.rel.startswith("account/") for item in items):
        return None
    account = storage.find_account(target.data_dir, uuid)
    made = backup.run_backup(
        account, storage.tally(account), who or {}, target.data_dir, cli_home,
        parent=downloads or backup.DOWNLOADS, progress=progress, include_cli=False,
    )
    return made.path


def run(
    transfer: Transfer,
    cli_home: Path,
    undo_parent: Path | None = None,
    progress: ProgressFn | None = None,
    target_who: dict | None = None,
    downloads: Path | None = None,
    running=None,
) -> restore.ImportResult:
    """Back up the target to Downloads, carry out the prepared import, then
    remove the working folder. If the backup fails, nothing is imported.

    `running` (instances.running_instances by default) is asked once more
    just before the first write: a copy started while the backup was being
    made would rewrite the files under the import."""
    try:
        before = backup_target(transfer.target, cli_home, target_who, downloads, progress)
        _require_stopped(transfer, (running or instances.running_instances)())
        result = restore.execute_import(
            transfer.plan, transfer.target.data_dir, cli_home, undo_parent or before, progress
        )
        result.before = before
        return result
    finally:
        discard(transfer)


def _require_stopped(transfer: Transfer, running: dict[str, int] | None) -> None:
    if running is None:
        raise SafetyError("Could not check that Claude is stopped, so nothing was imported. "
                          "Try again.")
    sides = [transfer.target] + ([transfer.source] if transfer.source is not None else [])
    for instance in sides:
        if instance.key in running:
            raise SafetyError(f"{instance.name} was started during the migration, so nothing was "
                              "imported. Stop it and try again.")


def discard(transfer: Transfer) -> None:
    if not transfer.keep_folder:
        shutil.rmtree(transfer.folder, ignore_errors=True)
