"""Migrating one instance's account into another's, on the same Mac."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_migrator import transfer
from claude_migrator.instances import Instance
from claude_migrator.safety import SafetyError
from tests.conftest import OLD, SECRET, write_session

OTHER = "55555555-5555-4555-8555-555555555555"
OTHER_ORG = "66666666-6666-4666-8666-666666666666"


@pytest.fixture
def source(storage_root: Path) -> Instance:
    """The fake main instance, signed in to the account that has the chats."""
    config = storage_root / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "lastKnownAccountUuid": OLD}))
    return Instance("Claude", storage_root)


@pytest.fixture
def target(tmp_path: Path) -> Instance:
    """A second instance, signed in to an account with one chat of its own."""
    root = tmp_path / "Claude 2"
    chats = root / "claude-code-sessions" / OTHER / OTHER_ORG
    chats.mkdir(parents=True)
    write_session(chats / "local_mine.json", "mine", "cli-mine", "Its own chat")
    (root / "local-agent-mode-sessions" / OTHER / OTHER_ORG).mkdir(parents=True)
    (root / "config.json").write_text(json.dumps({"lastKnownAccountUuid": OTHER}))
    return Instance("Claude 2", root, tmp_path / "Claude 2.app")


def chats(instance: Instance) -> set[str]:
    folder = instance.data_dir / "claude-code-sessions" / OTHER / OTHER_ORG
    return {p.name for p in folder.glob("local_*.json")}


def snapshot(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_chats_move_from_left_to_right(source, target, cli_root, tmp_path) -> None:
    work, downloads = tmp_path / "work", tmp_path / "Downloads"
    moving = transfer.prepare(source, target, cli_root, who={"email": "old@example.org"}, work=work)
    assert moving.plan.count("chat", False) == 3
    assert chats(target) == {"local_mine.json"}  # planning changes nothing

    result = transfer.run(moving, cli_root, undo_parent=downloads)
    assert not result.failed
    assert chats(target) == {"local_mine.json", "local_old0.json", "local_old1.json", "local_old2.json"}
    # The working backup is gone afterwards.
    assert not any(work.iterdir())


def test_the_shared_claude_folder_is_left_alone(source, target, cli_root, tmp_path) -> None:
    before = snapshot(cli_root)
    claude_json = (cli_root.parent / ".claude.json").read_text()
    moving = transfer.prepare(source, target, cli_root, work=tmp_path / "work")
    assert not any("cli/" in rel for rel in moving.plan.info.files)
    transfer.run(moving, cli_root, undo_parent=tmp_path / "Downloads")
    assert snapshot(cli_root) == before
    assert (cli_root.parent / ".claude.json").read_text() == claude_json


def test_sign_in_state_never_crosses_over(source, target, cli_root, tmp_path) -> None:
    moving = transfer.prepare(source, target, cli_root, work=tmp_path / "work")
    transfer.run(moving, cli_root, undo_parent=tmp_path / "Downloads")
    for path in target.data_dir.rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(errors="ignore"), path
    assert json.loads((target.data_dir / "config.json").read_text())["lastKnownAccountUuid"] == OTHER


def test_migrating_twice_adds_nothing_the_second_time(source, target, cli_root, tmp_path) -> None:
    transfer.run(transfer.prepare(source, target, cli_root, work=tmp_path / "w"), cli_root,
                 undo_parent=tmp_path / "Downloads")
    again = transfer.prepare(source, target, cli_root, work=tmp_path / "w")
    assert again.plan.count("chat", False) == 0 and again.plan.count("chat", True) == 0
    transfer.discard(again)


def test_the_same_instance_on_both_sides_is_refused(source, cli_root, tmp_path) -> None:
    with pytest.raises(SafetyError, match="two different"):
        transfer.prepare(source, source, cli_root, work=tmp_path / "w")


def test_an_instance_nobody_is_signed_in_to_is_refused(source, target, cli_root, tmp_path) -> None:
    (target.data_dir / "config.json").write_text("{}")
    with pytest.raises(SafetyError, match="No account is signed in to Claude 2"):
        transfer.prepare(source, target, cli_root, work=tmp_path / "w")


def test_a_failed_plan_leaves_no_working_folder(source, target, cli_root, tmp_path) -> None:
    # Signed in, but the account has never been opened: there is no workspace.
    (target.data_dir / "config.json").write_text(
        json.dumps({"lastKnownAccountUuid": "77777777-7777-4777-8777-777777777777"})
    )
    work = tmp_path / "w"
    with pytest.raises(SafetyError, match="Open Claude 2 once"):
        transfer.prepare(source, target, cli_root, work=work)
    assert not any(work.iterdir())


# ------------------------------------------------- back and forth, and backups


def session(instance: Instance, name: str, account: str, org: str) -> dict:
    path = instance.data_dir / "claude-code-sessions" / account / org / name
    return json.loads(path.read_text())


def test_migrating_backs_up_the_target_first(source, target, cli_root, tmp_path, private_downloads) -> None:
    moving = transfer.prepare(source, target, cli_root, work=tmp_path / "w")
    result = transfer.run(moving, cli_root, target_who={"email": "two@example.org"})
    assert result.before is not None and result.before.parent == private_downloads
    manifest = json.loads((result.before / "manifest.json").read_text())
    assert manifest["account"] == {"uuid": OTHER, "email": "two@example.org"}
    # The backup holds the target as it was: only its own chat.
    saved = {p.name for p in result.before.rglob("local_*.json")}
    assert saved == {"local_mine.json"}
    # Nothing else lands loose in Downloads.
    assert [p.name for p in private_downloads.iterdir()] == [result.before.name]


def test_there_and_back_again_updates_without_doubling(source, target, cli_root, tmp_path) -> None:
    from tests.conftest import OLD_ORG

    # 1 -> 2
    transfer.run(transfer.prepare(source, target, cli_root, work=tmp_path / "w"), cli_root)
    assert chats(target) == {"local_mine.json", "local_old0.json", "local_old1.json", "local_old2.json"}

    # Carried on in 2: one moved-over chat gets newer, and 2 starts another.
    folder = target.data_dir / "claude-code-sessions" / OTHER / OTHER_ORG
    write_session(folder / "local_old1.json", "old1", "cli-old1", "Old session 1, continued",
                  lastActivityAt=1_790_000_009_000)
    write_session(folder / "local_new.json", "new", "cli-new", "Started in 2")

    # 2 -> 1
    transfer.run(transfer.prepare(target, source, cli_root, work=tmp_path / "w"), cli_root)
    back = {p.name for p in (source.data_dir / "claude-code-sessions" / OLD / OLD_ORG).glob("local_*.json")}
    assert back == {"local_old0.json", "local_old1.json", "local_old2.json", "local_mine.json",
                    "local_new.json"}  # each chat once: nothing doubled, nothing lost
    assert session(source, "local_old1.json", OLD, OLD_ORG)["title"] == "Old session 1, continued"

    # Something older never wins: going 1 -> 2 again changes no chat.
    again = transfer.prepare(source, target, cli_root, work=tmp_path / "w")
    assert again.plan.count("chat", False) == 0 and again.plan.count("chat", True) == 0
    transfer.discard(again)
    assert session(target, "local_old1.json", OTHER, OTHER_ORG)["title"] == "Old session 1, continued"


def test_an_older_copy_never_overwrites_a_newer_one(source, target, cli_root, tmp_path) -> None:
    from tests.conftest import OLD_ORG

    transfer.run(transfer.prepare(source, target, cli_root, work=tmp_path / "w"), cli_root)
    folder = source.data_dir / "claude-code-sessions" / OLD / OLD_ORG
    write_session(folder / "local_old0.json", "old0", "cli-old0", "Newer in 1", lastActivityAt=1_790_000_009_000)
    transfer.run(transfer.prepare(target, source, cli_root, work=tmp_path / "w"), cli_root)
    assert session(source, "local_old0.json", OLD, OLD_ORG)["title"] == "Newer in 1"


def test_a_backup_in_downloads_can_be_imported_and_is_kept(source, target, cli_root, tmp_path,
                                                           private_downloads) -> None:
    from claude_migrator import backup, storage

    account = storage.find_account(source.data_dir, OLD)
    made = backup.run_backup(account, storage.tally(account), {}, source.data_dir, cli_root,
                             parent=private_downloads, include_cli=False)
    importing = transfer.prepare_import(made.path, target, cli_root)
    assert importing.source is None and importing.plan.count("chat", False) == 3
    result = transfer.run(importing, cli_root)
    assert chats(target) == {"local_mine.json", "local_old0.json", "local_old1.json", "local_old2.json"}
    assert made.path.is_dir()  # the person's backup stays
    assert result.before is not None and result.before != made.path


def test_a_side_started_during_the_backup_stops_the_import(source, target, cli_root, tmp_path) -> None:
    moving = transfer.prepare(source, target, cli_root, work=tmp_path / "w")
    before = snapshot(target.data_dir)
    with pytest.raises(SafetyError, match="started during the migration"):
        transfer.run(moving, cli_root, running=lambda: {target.key: 4242})
    assert snapshot(target.data_dir) == before
    with pytest.raises(SafetyError, match="Could not check"):
        transfer.run(transfer.prepare(source, target, cli_root, work=tmp_path / "w2"), cli_root,
                     running=lambda: None)
