"""What a backup holds, what it leaves out, and that it is checked."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from claude_migrator import backup, storage
from claude_migrator.safety import SafetyError
from tests.conftest import NEW, OLD, OLD_ORG, SECRET


def make(storage_root: Path, cli_root: Path, tmp_path: Path, uuid: str = OLD) -> backup.BackupResult:
    account = storage.find_account(storage_root, uuid)
    return backup.run_backup(
        account, storage.tally(account), {"email": "old@example.org"},
        storage_root, cli_root, parent=tmp_path / "Downloads",
    )


def test_the_folder_is_named_as_asked(storage_root, cli_root, tmp_path) -> None:
    result = make(storage_root, cli_root, tmp_path)
    assert result.path.parent == tmp_path / "Downloads"
    assert result.path.name.startswith("claude-app-backup-")


def test_two_backups_in_the_same_second_do_not_collide(storage_root, cli_root, tmp_path) -> None:
    assert make(storage_root, cli_root, tmp_path).path != make(storage_root, cli_root, tmp_path).path


def test_it_holds_the_account_chats_and_nothing_of_other_accounts(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    code = path / "account" / "claude-code-sessions" / OLD_ORG
    assert {p.name for p in code.glob("local_*.json")} == {"local_old0.json", "local_old1.json", "local_old2.json"}
    assert not list(path.rglob("local_current.json")), "another account's chat leaked in"


def test_it_holds_cowork_memory_plugins_and_skills(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    cowork = path / "account" / "local-agent-mode-sessions" / OLD_ORG
    assert (cowork / "local_cw0" / "blob.bin").read_bytes() == b"payload"
    assert (cowork / "agent" / "memory" / "notes.md").read_text() == "remember this"
    assert (cowork / "cowork_settings.json").exists()
    assert (path / "account" / "skills-plugin" / OLD_ORG / "skills" / "tidy" / "SKILL.md").exists()


def test_it_holds_this_macs_setup(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    assert (path / "app" / "claude_desktop_config.json").exists()
    assert (path / "app" / "Claude Extensions" / "ext.one" / "manifest.json").exists()
    assert (path / "cli" / "projects" / "-tmp-project" / "cli-old0.jsonl").exists()
    assert (path / "cli" / "CLAUDE.md").read_text() == "Be brief."
    assert (path / "cli" / "plugins" / "installed_plugins.json").exists()


def test_mcp_servers_are_kept_but_not_who_was_signed_in(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    saved = json.loads((path / "cli" / "mcp-servers.json").read_text())
    assert saved == {"mcpServers": {"github": {"command": "gh-mcp"}}}
    for file in path.rglob("*"):
        if file.is_file():
            assert "oauthAccount" not in file.read_text(errors="ignore"), file


def test_sign_in_tokens_and_session_keys_never_reach_a_backup(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    assert not (path / "app" / "config.json").exists()
    assert not (path / "cli" / "sessions").exists()
    assert not (path / "cli" / "telemetry").exists()
    for file in path.rglob("*"):
        if file.is_file():
            assert SECRET not in file.read_text(errors="ignore"), f"secret leaked into {file}"


def test_the_manifest_says_whose_it_is_and_lists_every_file(storage_root, cli_root, tmp_path) -> None:
    path = make(storage_root, cli_root, tmp_path).path
    manifest = json.loads((path / "manifest.json").read_text())
    assert manifest["format"] == "claude-app-backup"
    assert manifest["account"] == {"uuid": OLD, "email": "old@example.org"}
    assert manifest["tally"] == {"chats": 2, "scheduled": 1, "cowork": 1}
    on_disk = {
        p.relative_to(path).as_posix(): p.stat().st_size
        for p in path.rglob("*") if p.is_file() and p != path / "manifest.json"
    }
    assert manifest["files"] == on_disk


def test_modification_times_survive_the_copy(storage_root, cli_root, tmp_path) -> None:
    """Import decides which copy is newer by these, so they must be the originals'."""
    source = storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_old0.json"
    os.utime(source, (1_700_000_000, 1_700_000_000))
    path = make(storage_root, cli_root, tmp_path).path
    copied = path / "account" / "claude-code-sessions" / OLD_ORG / "local_old0.json"
    assert int(copied.stat().st_mtime) == 1_700_000_000


def test_a_copy_that_does_not_match_is_refused_and_removed(storage_root, cli_root, tmp_path, monkeypatch) -> None:
    real_clone = backup._clone

    def short_clone(src, dst):
        real_clone(src, dst)
        for file in sorted(dst.rglob("*.jsonl")) if dst.is_dir() else []:
            file.write_text("")  # a truncated transcript
            break

    monkeypatch.setattr(backup, "_clone", short_clone)
    with pytest.raises(SafetyError, match="did not match"):
        make(storage_root, cli_root, tmp_path)
    assert list((tmp_path / "Downloads").iterdir()) == []


def test_a_failure_part_way_leaves_nothing_behind(storage_root, cli_root, tmp_path, monkeypatch) -> None:
    def broken(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "_clone", broken)
    with pytest.raises(OSError):
        make(storage_root, cli_root, tmp_path)
    assert list((tmp_path / "Downloads").iterdir()) == []


def test_an_account_with_nothing_on_this_mac_is_refused(storage_root, cli_root, tmp_path) -> None:
    ghost = storage.Account(uuid="55555555-5555-4555-8555-555555555555")
    with pytest.raises(SafetyError, match="nothing on this Mac"):
        backup.run_backup(ghost, storage.Tally(), {}, storage_root, cli_root, parent=tmp_path / "out")


def test_progress_is_reported(storage_root, cli_root, tmp_path) -> None:
    seen: list[str] = []
    account = storage.find_account(storage_root, NEW)
    backup.run_backup(
        account, storage.tally(account), {}, storage_root, cli_root,
        parent=tmp_path / "out", progress=lambda i, n, label: seen.append(label),
    )
    assert "Claude Code chats" in seen


def test_a_file_that_grows_or_goes_during_the_backup_is_fine(storage_root, cli_root, tmp_path, monkeypatch) -> None:
    """~/.claude is live: Claude Code appends to transcripts and history while it runs."""
    growing = cli_root / "history.jsonl"
    growing.write_text("one\n")
    leaving = cli_root / "todo-gone.json"
    leaving.write_text("{}")
    clone = backup._clone

    def busy_clone(src, dst):
        if src == cli_root / "history.jsonl":
            with open(growing, "a") as handle:
                handle.write("two\n" * 100)
        if src == leaving:
            leaving.unlink()
            return
        clone(src, dst)

    monkeypatch.setattr(backup, "_clone", busy_clone)
    result = make(storage_root, cli_root, tmp_path)
    files = json.loads((result.path / "manifest.json").read_text())["files"]
    assert files["cli/history.jsonl"] == (result.path / "cli" / "history.jsonl").stat().st_size
    assert "cli/todo-gone.json" not in files


def test_a_copy_that_lost_data_stops_the_backup(storage_root, cli_root, tmp_path, monkeypatch) -> None:
    clone = backup._clone

    def short_clone(src, dst):
        clone(src, dst)
        if src == cli_root / "CLAUDE.md":
            dst.write_text("Be")

    monkeypatch.setattr(backup, "_clone", short_clone)
    with pytest.raises(SafetyError, match="did not match"):
        make(storage_root, cli_root, tmp_path)
    assert not list((tmp_path / "Downloads").glob("claude-app-backup-*"))


def test_linked_items_in_claude_folder_are_named(storage_root, cli_root, tmp_path) -> None:
    elsewhere = tmp_path / "dotfiles" / "settings.json"
    elsewhere.parent.mkdir()
    elsewhere.write_text("{}")
    (cli_root / "settings.json").unlink(missing_ok=True)
    (cli_root / "settings.json").symlink_to(elsewhere)
    assert make(storage_root, cli_root, tmp_path).left_out == ["settings.json"]
