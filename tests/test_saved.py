"""The backups list: what is shown, and deleting for good."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_migrator import saved
from claude_migrator.safety import SafetyError

UUID = "55555555-5555-4555-8555-555555555555"


def make_backup(folder: Path, name: str, created: str, email: str | None = "dev@team.co") -> Path:
    path = folder / name
    path.mkdir()
    account = {"uuid": UUID} | ({"email": email} if email else {})
    (path / "manifest.json").write_text(json.dumps({
        "format": "claude-app-backup", "version": 1, "createdAt": created,
        "account": account, "tally": {"chats": 4, "scheduled": 0, "cowork": 1}, "files": {"a": 1},
    }))
    return path


def test_backups_and_undo_copies_are_listed_newest_first(tmp_path) -> None:
    make_backup(tmp_path, "claude-app-backup-20261201-100000", "2026-12-01T10:00:00+05:30")
    make_backup(tmp_path, "claude-app-backup-20261220-100000", "2026-12-20T10:00:00+05:30", email=None)
    (tmp_path / "claude-import-undo-20261210-090000").mkdir()
    (tmp_path / "claude-app-backup-broken").mkdir()
    (tmp_path / "Holiday photos").mkdir()
    (tmp_path / "claude-app-backup-file.zip").write_text("x")

    found = saved.list_saved(tmp_path)
    assert [s.path.name for s in found] == [
        "claude-app-backup-20261220-100000",
        "claude-import-undo-20261210-090000",
        "claude-app-backup-20261201-100000",
        "claude-app-backup-broken",
    ]
    newest, undo, older, broken = found
    assert newest.account == "55555555" and newest.readable and newest.tally.chats == 4
    assert older.account == "dev@team.co"
    assert undo.kind == saved.UNDO and not undo.readable
    assert broken.kind == saved.BACKUP and not broken.readable


def test_a_missing_downloads_folder_lists_nothing(tmp_path) -> None:
    assert saved.list_saved(tmp_path / "nope") == []


def test_deleting_removes_the_folder_for_good(tmp_path) -> None:
    path = make_backup(tmp_path, "claude-app-backup-20261201-100000", "2026-12-01T10:00:00")
    saved.delete_saved(path, tmp_path)
    assert not path.exists()


def test_only_our_own_folders_in_downloads_can_be_deleted(tmp_path) -> None:
    other = tmp_path / "Holiday photos"
    other.mkdir()
    elsewhere = tmp_path / "deeper"
    elsewhere.mkdir()
    nested = make_backup(elsewhere, "claude-app-backup-20261201-100000", "2026-12-01T10:00:00")
    real = make_backup(tmp_path, "claude-app-backup-20261202-100000", "2026-12-02T10:00:00")
    link = tmp_path / "claude-app-backup-link"
    link.symlink_to(real)
    for path in (other, nested, link):
        with pytest.raises(SafetyError):
            saved.delete_saved(path, tmp_path)
    assert other.exists() and nested.exists() and real.exists()
