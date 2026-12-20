"""Importing a backup: what lands where, what is never doubled, what is never lost."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from claude_migrator import backup, restore, storage
from claude_migrator.safety import SafetyError
from tests.conftest import NEW, NEW_ORG, OLD, OLD_ORG


def back_up(storage_root: Path, cli_root: Path, tmp_path: Path, uuid: str = OLD) -> Path:
    account = storage.find_account(storage_root, uuid)
    return backup.run_backup(
        account, storage.tally(account), {"email": f"{uuid[:4]}@example.org"},
        storage_root, cli_root, parent=tmp_path / "Downloads",
    ).path


def plan_into(folder: Path, storage_root: Path, cli_root: Path, uuid: str = NEW) -> restore.ImportPlan:
    target = storage.find_account(storage_root, uuid)
    return restore.plan_import(
        restore.read_backup(folder), storage_root, cli_root, target, storage.active_org(target)
    )


def import_into(folder, storage_root, cli_root, tmp_path, uuid: str = NEW) -> restore.ImportResult:
    plan = plan_into(folder, storage_root, cli_root, uuid)
    return restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")


def new_org(storage_root: Path, tree: str = "claude-code-sessions") -> Path:
    return storage_root / tree / NEW / NEW_ORG


def age(path: Path, seconds: float) -> None:
    """Move a file's modification time back (or, negative, forward)."""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


# --------------------------------------------------------------- reading one


def test_a_folder_that_is_not_a_backup_is_refused(tmp_path) -> None:
    (tmp_path / "random").mkdir()
    with pytest.raises(SafetyError, match="not a Claude Manager backup"):
        restore.read_backup(tmp_path / "random")


def test_picking_the_downloads_folder_itself_says_what_to_pick(storage_root, cli_root, tmp_path) -> None:
    back_up(storage_root, cli_root, tmp_path)
    with pytest.raises(SafetyError, match="holds backups"):
        restore.read_backup(tmp_path / "Downloads")


def test_a_backup_from_the_old_version_is_explained(tmp_path) -> None:
    folder = tmp_path / "claude-backup-20260914-163228"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({"currentAccount": OLD, "contents": []}))
    with pytest.raises(SafetyError, match="older version"):
        restore.read_backup(folder)


def test_a_backup_from_a_newer_version_is_refused(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["version"] = 99
    (folder / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SafetyError, match="newer version"):
        restore.read_backup(folder)


def test_a_backup_with_a_file_missing_is_refused(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    (folder / "account" / "claude-code-sessions" / OLD_ORG / "local_old0.json").unlink()
    with pytest.raises(SafetyError, match="incomplete"):
        restore.read_backup(folder)


def test_a_backup_with_a_file_changed_is_refused(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    (folder / "cli" / "CLAUDE.md").write_text("tampered with, and longer")
    with pytest.raises(SafetyError, match="incomplete"):
        restore.read_backup(folder)


@pytest.mark.parametrize("bad", ["account/../../escape.json", "/etc/passwd", "elsewhere/x.json", "cli//x"])
def test_a_manifest_listing_a_path_outside_the_backup_is_refused(storage_root, cli_root, tmp_path, bad) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["files"][bad] = 1
    (folder / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SafetyError, match="should not"):
        restore.read_backup(folder)


def test_a_file_swapped_for_a_symlink_is_refused(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    target = folder / "cli" / "CLAUDE.md"
    target.unlink()
    target.symlink_to("/etc/hosts")
    with pytest.raises(SafetyError, match="outside|incomplete"):
        restore.read_backup(folder)


def test_reading_says_whose_backup_it_is(storage_root, cli_root, tmp_path) -> None:
    info = restore.read_backup(back_up(storage_root, cli_root, tmp_path))
    assert info.account_uuid == OLD
    assert info.label == "1111@example.org"
    assert info.tally == storage.Tally(chats=2, scheduled=1, cowork=1)
    assert info.created_at is not None


# ------------------------------------------------ into a different account


def test_chats_land_in_the_signed_in_accounts_active_workspace(storage_root, cli_root, tmp_path) -> None:
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    names = {p.name for p in new_org(storage_root).glob("local_*.json")}
    assert names == {"local_current.json", "local_old0.json", "local_old1.json", "local_old2.json"}
    cowork = new_org(storage_root, "local-agent-mode-sessions")
    assert (cowork / "local_cw0.json").exists()
    assert (cowork / "local_cw0" / "blob.bin").read_bytes() == b"payload"
    assert (cowork / "agent" / "memory" / "notes.md").read_text() == "remember this"


def test_the_accounts_skills_plugin_is_left_to_claude(storage_root, cli_root, tmp_path) -> None:
    """Claude downloads it per account. Mixing two accounts' copies broke its manifest."""
    plugin = storage_root / "local-agent-mode-sessions" / "skills-plugin" / NEW_ORG / NEW
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "mine"}')
    age(plugin / ".claude-plugin" / "plugin.json", 86400)
    old_plugin = storage_root / "local-agent-mode-sessions" / "skills-plugin" / OLD_ORG / OLD
    (old_plugin / ".claude-plugin").mkdir()
    (old_plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "theirs"}')

    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["name"] == "mine"
    assert not (plugin / "skills").exists()


def test_the_signed_in_accounts_own_chats_are_kept(storage_root, cli_root, tmp_path) -> None:
    before = (new_org(storage_root) / "local_current.json").read_text()
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert (new_org(storage_root) / "local_current.json").read_text() == before


def test_importing_twice_doubles_nothing(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    import_into(folder, storage_root, cli_root, tmp_path)
    after_first = sorted(p.name for p in new_org(storage_root).iterdir())

    second = plan_into(folder, storage_root, cli_root)
    assert second.is_empty, [c.dst.name for c in second.copies] + [w.label for w in second.writes]
    assert sorted(p.name for p in new_org(storage_root).iterdir()) == after_first


def test_a_newer_copy_in_the_backup_replaces_the_one_here(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    import_into(folder, storage_root, cli_root, tmp_path)
    here = new_org(storage_root) / "local_old0.json"
    here.write_text('{"title": "stale"}')
    age(here, 3600)

    plan = plan_into(folder, storage_root, cli_root)
    assert [c.dst.name for c in plan.copies if c.replace] == ["local_old0.json"]
    result = restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")
    assert json.loads(here.read_text())["title"] == "Old session 0"
    assert result.replaced == 1
    saved = result.undo / "Claude" / "claude-code-sessions" / NEW / NEW_ORG / "local_old0.json"
    assert saved.read_text() == '{"title": "stale"}', "the replaced copy was not saved first"


def test_a_newer_copy_here_is_kept(storage_root, cli_root, tmp_path) -> None:
    """Carrying on a chat after importing it must survive importing the backup again."""
    folder = back_up(storage_root, cli_root, tmp_path)
    import_into(folder, storage_root, cli_root, tmp_path)
    here = new_org(storage_root) / "local_old1.json"
    here.write_text('{"title": "continued since"}')
    age(here, -600)  # carried on ten minutes after the backup

    plan = plan_into(folder, storage_root, cli_root)
    assert plan.kept_newer == 1
    restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")
    assert json.loads(here.read_text())["title"] == "continued since"


def test_a_transcript_that_grew_here_is_not_cut_back(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    transcript = cli_root / "projects" / "-tmp-project" / "cli-old0.jsonl"
    transcript.write_text('{"type":"user"}\n{"type":"assistant"}\n')
    age(transcript, -600)
    import_into(folder, storage_root, cli_root, tmp_path)
    assert transcript.read_text().count("\n") == 2


def test_lists_are_merged_not_replaced(storage_root, cli_root, tmp_path) -> None:
    code, cowork = new_org(storage_root), new_org(storage_root, "local-agent-mode-sessions")
    (code / "archived-sessions.idx").write_text(json.dumps({"v": 1, "archived": ["local_current"]}))
    (code / "scheduled-tasks.json").write_text(json.dumps({
        "scheduledTasks": [{"id": "mine", "enabled": True}], "recordedSkips": {}, "flag": True,
    }))
    (cowork / "artifacts.json").write_text(json.dumps([{"id": "art-new"}]))

    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)

    archived = json.loads((code / "archived-sessions.idx").read_text())["archived"]
    assert sorted(archived) == ["local_current", "local_old0"]
    tasks = json.loads((code / "scheduled-tasks.json").read_text())
    assert [t["id"] for t in tasks["scheduledTasks"]] == ["mine", "nightly"]
    assert tasks["flag"] is True
    assert [a["id"] for a in json.loads((cowork / "artifacts.json").read_text())] == ["art-new", "art-old"]


def test_a_list_missing_here_is_created(storage_root, cli_root, tmp_path) -> None:
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    archived = json.loads((new_org(storage_root) / "archived-sessions.idx").read_text())
    assert archived["archived"] == ["local_old0"]


def test_an_unreadable_list_here_is_left_alone(storage_root, cli_root, tmp_path) -> None:
    idx = new_org(storage_root) / "archived-sessions.idx"
    idx.write_text("{not json")
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert idx.read_text() == "{not json"


def test_caches_stay_behind(storage_root, cli_root, tmp_path) -> None:
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    cowork = new_org(storage_root, "local-agent-mode-sessions")
    assert not (cowork / "rpm").exists()
    assert not (cowork / "cowork-gb-cache.json").exists()


def test_mcp_servers_are_added_and_nothing_else_in_claude_json_changes(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    claude_json = cli_root.parent / ".claude.json"
    claude_json.write_text(json.dumps({
        "oauthAccount": {"accountUuid": NEW}, "mcpServers": {"linear": {"url": "x"}}, "numStartups": 9,
    }))
    import_into(folder, storage_root, cli_root, tmp_path)
    data = json.loads(claude_json.read_text())
    assert data["mcpServers"] == {"linear": {"url": "x"}, "github": {"command": "gh-mcp"}}
    assert data["oauthAccount"] == {"accountUuid": NEW}
    assert data["numStartups"] == 9


def test_an_mcp_server_of_the_same_name_here_is_kept(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    claude_json = cli_root.parent / ".claude.json"
    claude_json.write_text(json.dumps({"mcpServers": {"github": {"command": "mine"}}}))
    import_into(folder, storage_root, cli_root, tmp_path)
    assert json.loads(claude_json.read_text())["mcpServers"] == {"github": {"command": "mine"}}


def test_setup_missing_here_is_brought_over(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    (cli_root / "CLAUDE.md").unlink()
    shutil.rmtree(storage_root / "Claude Extensions")
    import_into(folder, storage_root, cli_root, tmp_path)
    assert (cli_root / "CLAUDE.md").read_text() == "Be brief."
    assert (storage_root / "Claude Extensions" / "ext.one" / "manifest.json").exists()


def test_sign_in_state_is_never_touched(storage_root, cli_root, tmp_path) -> None:
    config = (storage_root / "config.json").read_text()
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert (storage_root / "config.json").read_text() == config
    assert storage.current_account_uuid(storage_root) == NEW


def test_the_imported_chats_are_counted_for_the_signed_in_account(storage_root, cli_root, tmp_path) -> None:
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert storage.tally(storage.find_account(storage_root, NEW)) == storage.Tally(chats=3, scheduled=1, cowork=1)


def test_no_undo_folder_when_nothing_existing_changes(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    (cli_root.parent / ".claude.json").write_text(json.dumps({"mcpServers": {"github": {}}}))
    result = import_into(folder, storage_root, cli_root, tmp_path)
    assert result.undo is None
    assert not list((tmp_path / "Downloads").glob("claude-import-undo-*"))


def test_the_undo_folder_explains_itself(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    (new_org(storage_root) / "archived-sessions.idx").write_text(json.dumps({"v": 1, "archived": []}))
    result = import_into(folder, storage_root, cli_root, tmp_path)
    assert result.undo is not None
    assert "original path" in (result.undo / "README.txt").read_text()
    assert json.loads((result.undo / "Claude" / "claude-code-sessions" / NEW / NEW_ORG / "archived-sessions.idx").read_text())["archived"] == []


def test_one_file_failing_does_not_stop_the_rest(storage_root, cli_root, tmp_path, monkeypatch) -> None:
    from claude_migrator import safety

    real = safety.place_file

    def flaky(src, dst, replace):
        if dst.name == "local_old1.json":
            raise OSError("permission denied")
        return real(src, dst, replace)

    monkeypatch.setattr(safety, "place_file", flaky)
    result = import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert [p.name for p, _ in result.failed] == ["local_old1.json"]
    assert (new_org(storage_root) / "local_old0.json").exists()


# ----------------------------------------------- into the same account again


def test_restoring_an_account_puts_chats_back_where_they_were(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path, uuid=OLD)
    lost = storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_old1.json"
    lost.unlink()
    import_into(folder, storage_root, cli_root, tmp_path, uuid=OLD)
    assert json.loads(lost.read_text())["title"] == "Old session 1"


def test_restoring_keeps_separate_workspaces_separate(storage_root, cli_root, tmp_path) -> None:
    other_org = "66666666-6666-4666-8666-666666666666"
    side = storage_root / "claude-code-sessions" / OLD / other_org
    side.mkdir()
    (side / "local_side.json").write_text("{}")
    age(side / "local_side.json", 86400)
    folder = back_up(storage_root, cli_root, tmp_path, uuid=OLD)
    (side / "local_side.json").unlink()

    import_into(folder, storage_root, cli_root, tmp_path, uuid=OLD)
    assert (side / "local_side.json").exists()
    assert not (storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_side.json").exists()


def test_a_backup_folded_from_two_workspaces_keeps_the_newer_of_a_clash(storage_root, cli_root, tmp_path) -> None:
    other_org = "66666666-6666-4666-8666-666666666666"
    side = storage_root / "claude-code-sessions" / OLD / other_org
    side.mkdir()
    (side / "local_old0.json").write_text('{"title": "older twin"}')
    age(side / "local_old0.json", 86400)
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert json.loads((new_org(storage_root) / "local_old0.json").read_text())["title"] == "Old session 0"


# ------------------------------------------------------------ deleted chats


def test_a_chat_deleted_here_stays_deleted(storage_root, cli_root, tmp_path) -> None:
    (new_org(storage_root) / "deleted_old1").write_text("1790000000000")
    plan = plan_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root)
    assert plan.deleted_here == 1
    restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")
    assert not (new_org(storage_root) / "local_old1.json").exists()
    assert (new_org(storage_root) / "local_old0.json").exists()


def test_a_deleted_cowork_chat_does_not_come_back_with_its_folder(storage_root, cli_root, tmp_path) -> None:
    cowork = new_org(storage_root, "local-agent-mode-sessions")
    (cowork / "deleted_cw0").write_text("1790000000000")
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert not (cowork / "local_cw0.json").exists()
    assert not (cowork / "local_cw0").exists()


def test_deletion_markers_in_a_backup_are_not_carried_over(storage_root, cli_root, tmp_path) -> None:
    """One could hide a chat that the signed-in account still has."""
    (storage_root / "claude-code-sessions" / OLD / OLD_ORG / "deleted_current").write_text("1")
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert not (new_org(storage_root) / "deleted_current").exists()
    assert (new_org(storage_root) / "local_current.json").exists()


# ------------------------------------- which copy is newer, by its contents


def write_chat(path: Path, title: str, last_activity: int, cli: str = "cli-x") -> None:
    path.write_text(json.dumps({
        "sessionId": path.stem, "cliSessionId": cli, "title": title, "lastActivityAt": last_activity,
    }))


def test_a_chat_carried_on_elsewhere_replaces_a_copy_claude_merely_touched(storage_root, cli_root, tmp_path) -> None:
    """Regression: Claude rewrites session files when an account signs in,
    without touching the conversation. The stale copy then had the newer file
    timestamp, so the import kept it and the latest messages never arrived."""
    source = storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_old0.json"
    write_chat(source, "Carried on", 1_790_000_900_000, cli="cli-new")
    folder = back_up(storage_root, cli_root, tmp_path)

    here = new_org(storage_root) / "local_old0.json"
    write_chat(here, "Stale", 1_790_000_000_000, cli="cli-old")
    age(here, -600)  # touched by Claude after the backup was made

    import_into(folder, storage_root, cli_root, tmp_path)
    assert json.loads(here.read_text())["cliSessionId"] == "cli-new"


def test_a_chat_carried_on_here_is_kept_even_when_its_file_looks_older(storage_root, cli_root, tmp_path) -> None:
    source = storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_old0.json"
    write_chat(source, "Backed up", 1_790_000_000_000)
    folder = back_up(storage_root, cli_root, tmp_path)

    here = new_org(storage_root) / "local_old0.json"
    write_chat(here, "Carried on here", 1_790_000_900_000)
    age(here, 86400)

    plan = plan_into(folder, storage_root, cli_root)
    assert plan.kept_newer >= 1
    restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")
    assert json.loads(here.read_text())["title"] == "Carried on here"


def test_the_same_conversation_touched_by_claude_counts_as_unchanged(storage_root, cli_root, tmp_path) -> None:
    folder = back_up(storage_root, cli_root, tmp_path)
    import_into(folder, storage_root, cli_root, tmp_path)
    for chat in new_org(storage_root).glob("local_old*.json"):
        age(chat, -600)
    plan = plan_into(folder, storage_root, cli_root)
    assert plan.is_empty, [c.dst.name for c in plan.copies]
    assert plan.kept_newer == 0


def test_the_longer_transcript_wins_whatever_the_timestamps_say(storage_root, cli_root, tmp_path) -> None:
    """Transcripts only ever grow, so the longer one holds everything the shorter one does."""
    transcript = cli_root / "projects" / "-tmp-project" / "cli-old0.jsonl"
    transcript.write_text('{"type":"user"}\n{"type":"assistant"}\n')
    age(transcript, 86400)
    folder = back_up(storage_root, cli_root, tmp_path)

    transcript.write_text('{"type":"user"}\n')
    age(transcript, -600)
    import_into(folder, storage_root, cli_root, tmp_path)
    assert transcript.read_text().count("\n") == 2


def test_a_cowork_chats_folder_follows_the_chat(storage_root, cli_root, tmp_path) -> None:
    old_cowork = storage_root / "local-agent-mode-sessions" / OLD / OLD_ORG
    write_chat(old_cowork / "local_cw0.json", "Cowork, carried on", 1_790_000_900_000)
    (old_cowork / "local_cw0" / "blob.bin").write_bytes(b"latest")
    folder = back_up(storage_root, cli_root, tmp_path)

    cowork = new_org(storage_root, "local-agent-mode-sessions")
    write_chat(cowork / "local_cw0.json", "Cowork, stale", 1_790_000_000_000)
    (cowork / "local_cw0").mkdir()
    (cowork / "local_cw0" / "blob.bin").write_bytes(b"stale")
    for path in (cowork / "local_cw0.json", cowork / "local_cw0" / "blob.bin"):
        age(path, -600)

    import_into(folder, storage_root, cli_root, tmp_path)
    assert (cowork / "local_cw0" / "blob.bin").read_bytes() == b"latest"
    assert json.loads((cowork / "local_cw0.json").read_text())["title"] == "Cowork, carried on"


def test_a_chat_carried_on_after_it_was_deleted_here_comes_back(storage_root, cli_root, tmp_path) -> None:
    """Regression: a chat deleted in A in September, then carried on in B in
    October, was kept out of A because of September's deletion marker."""
    source = storage_root / "claude-code-sessions" / OLD / OLD_ORG / "local_old1.json"
    write_chat(source, "Carried on after the deletion", 1_790_000_900_000)
    folder = back_up(storage_root, cli_root, tmp_path)
    marker = new_org(storage_root) / "deleted_old1"
    marker.write_text("1789603800051")  # deleted well before that last message

    plan = plan_into(folder, storage_root, cli_root)
    assert plan.deleted_here == 0 and plan.undeleted == 1
    result = restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "Downloads")

    assert json.loads((new_org(storage_root) / "local_old1.json").read_text())["title"] == "Carried on after the deletion"
    assert not marker.exists(), "a marker left beside the chat could hide it again"
    saved = result.undo / "Claude" / "claude-code-sessions" / NEW / NEW_ORG / "deleted_old1"
    assert saved.read_text() == "1789603800051"


def test_a_chat_deleted_here_after_its_last_message_stays_deleted(storage_root, cli_root, tmp_path) -> None:
    marker = new_org(storage_root) / "deleted_old1"
    marker.write_text("1790000900000")  # deleted after the backup's last message
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert not (new_org(storage_root) / "local_old1.json").exists()
    assert marker.exists()


def test_a_marker_without_a_readable_date_keeps_the_chat_deleted(storage_root, cli_root, tmp_path) -> None:
    (new_org(storage_root) / "deleted_old1").write_text("garbled")
    import_into(back_up(storage_root, cli_root, tmp_path), storage_root, cli_root, tmp_path)
    assert not (new_org(storage_root) / "local_old1.json").exists()


def test_a_cowork_chat_carried_on_after_deletion_comes_back_with_its_folder(storage_root, cli_root, tmp_path) -> None:
    old_cowork = storage_root / "local-agent-mode-sessions" / OLD / OLD_ORG
    write_chat(old_cowork / "local_cw0.json", "Cowork, carried on", 1_790_000_900_000)
    folder = back_up(storage_root, cli_root, tmp_path)
    cowork = new_org(storage_root, "local-agent-mode-sessions")
    (cowork / "deleted_cw0").write_text("1789603800051")

    import_into(folder, storage_root, cli_root, tmp_path)
    assert (cowork / "local_cw0.json").exists()
    assert (cowork / "local_cw0" / "blob.bin").read_bytes() == b"payload"
    assert not (cowork / "deleted_cw0").exists()


def test_claude_json_is_read_again_when_written(storage_root, cli_root, tmp_path) -> None:
    """Claude Code keeps writing ~/.claude.json, also while the plan waits for a yes."""
    folder = back_up(storage_root, cli_root, tmp_path)
    claude_json = cli_root.parent / ".claude.json"
    claude_json.write_text(json.dumps({"numStartups": 1}))
    plan = plan_into(folder, storage_root, cli_root)
    claude_json.write_text(json.dumps({"numStartups": 2, "mcpServers": {"linear": {"url": "x"}}}))
    restore.execute_import(plan, storage_root, cli_root, undo_parent=tmp_path / "undo")
    data = json.loads(claude_json.read_text())
    assert data["numStartups"] == 2
    assert data["mcpServers"] == {"linear": {"url": "x"}, "github": {"command": "gh-mcp"}}
