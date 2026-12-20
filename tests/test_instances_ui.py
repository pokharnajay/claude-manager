"""The Instances and Migrate tabs, driven the way a person would."""

from __future__ import annotations

import json
import os
import plistlib
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from claude_migrator import backup, instances, transfer  # noqa: E402
from claude_migrator.instances_ui import MainWindow  # noqa: E402
from tests.conftest import OLD, write_session  # noqa: E402

OTHER = "55555555-5555-4555-8555-555555555555"
OTHER_ORG = "66666666-6666-4666-8666-666666666666"


@pytest.fixture(scope="session")
def qt_app():
    return QApplication.instance() or QApplication([])


def pump(qt_app, predicate, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def running(monkeypatch) -> dict:
    """Which instances are running, by key, switchable mid-test."""
    state: dict[str, int] = {}
    monkeypatch.setattr(instances, "running_instances", lambda *_: dict(state))
    return state


@pytest.fixture
def setup(tmp_path, storage_root, cli_root, monkeypatch, running):
    config = storage_root / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "lastKnownAccountUuid": OLD}))

    second = tmp_path / "Claude 2 data"
    chats = second / "claude-code-sessions" / OTHER / OTHER_ORG
    chats.mkdir(parents=True)
    write_session(chats / "local_mine.json", "mine", "cli-mine", "Its own chat")
    (second / "config.json").write_text(json.dumps({"lastKnownAccountUuid": OTHER}))

    apps = tmp_path / "Applications"
    app = apps / "Claude 2.app" / "Contents"
    app.mkdir(parents=True)
    with open(app / "Info.plist", "wb") as handle:
        plistlib.dump({instances.NAME_KEY: "Claude 2", instances.DATA_KEY: str(second)}, handle)

    monkeypatch.setattr(backup, "DOWNLOADS", tmp_path / "Downloads")
    monkeypatch.setattr(transfer, "WORK", tmp_path / "work")
    return {"apps": apps, "home": tmp_path / "home", "second": second, "chats": chats}


@pytest.fixture
def window(qt_app, setup, storage_root, cli_root):
    win = MainWindow(storage_root, cli_root, setup["apps"], setup["home"])
    assert pump(qt_app, lambda: not win.board.busy() and all(s.scanned for s in win.board.all()))
    yield win
    win.board.stop()
    pump(qt_app, lambda: not win.busy() and not win.board.busy())
    win.deleteLater()


def test_every_instance_is_listed_with_its_account(window) -> None:
    rows = window.instances_tab.rows
    assert len(rows) == 2
    main, second = list(rows.values())
    assert main.name.text() == "Claude  (main)"
    assert second.name.text() == "Claude 2"
    # No e-mail is stored for the second account, so it can be named by hand.
    assert second.account.text() == "Account 55555555"
    assert not second.name_button.isHidden()
    assert "3 chats" in main.detail.text() or "2 chats" in main.detail.text()


def test_running_and_closed_are_shown_and_close_follows(qt_app, window, running) -> None:
    second = list(window.instances_tab.rows.values())[1]
    assert second.state.text() == "○ Stopped"
    assert not second.close_button.isEnabled()
    running[window.board.order[1]] = 4242
    window.board.poll()
    assert pump(qt_app, lambda: second.state.text() == "● Running")
    assert second.close_button.isEnabled()
    assert second.open_button.text() == "Show"


def test_naming_an_account_sticks(qt_app, window) -> None:
    window.board.name_account(OTHER, "dev@team.co")
    second = list(window.instances_tab.rows.values())[1]
    assert second.account.text() == "dev@team.co"
    assert second.name_button.isHidden()
    assert instances.load_accounts(window.board.home)[OTHER]["label"] == "dev@team.co"


def test_migrate_waits_for_both_sides_to_close(qt_app, window, running) -> None:
    tab = window.migrate_tab
    assert tab.source.currentData() == window.board.order[0]
    assert tab.target.currentData() == window.board.order[1]
    assert tab.go_button.isEnabled()

    running[window.board.order[1]] = 4242
    window.board.poll()
    assert pump(qt_app, lambda: not tab.go_button.isEnabled())
    assert not tab.banner_box.isHidden()
    assert "Stop Claude 2" in tab.banner.text()

    tab.target.setCurrentIndex(0)
    assert not tab.go_button.isEnabled()
    assert "two different" in tab.status.text()


def test_migrating_moves_the_chats_left_to_right(qt_app, window, setup, monkeypatch) -> None:
    tab = window.migrate_tab
    asked = []
    monkeypatch.setattr(tab, "_ask", lambda question, details, *_: asked.append(question) or True)
    tab._migrate()
    assert pump(qt_app, lambda: not tab.busy() and "Done" in tab.status.text(), 30)
    assert asked and "into Claude 2" in asked[0]
    names = {p.name for p in setup["chats"].glob("local_*.json")}
    assert names == {"local_mine.json", "local_old0.json", "local_old1.json", "local_old2.json"}
    assert not any((setup["home"].parent / "work").iterdir())


def test_cancelling_a_migration_changes_nothing(qt_app, window, setup, monkeypatch) -> None:
    tab = window.migrate_tab
    monkeypatch.setattr(tab, "_ask", lambda question, details, *_: False)
    tab._migrate()
    assert pump(qt_app, lambda: not tab.busy() and "Cancelled" in tab.status.text(), 30)
    assert {p.name for p in setup["chats"].glob("local_*.json")} == {"local_mine.json"}


def test_only_made_instances_can_be_renamed(window) -> None:
    main, second = list(window.instances_tab.rows.values())
    assert main.rename_button.isHidden()
    assert not second.rename_button.isHidden()


def test_the_pickers_show_name_account_and_state(qt_app, window, running) -> None:
    from claude_migrator.instances_ui import ACCOUNT_ROLE, RUNNING_ROLE

    picker = window.migrate_tab.source
    assert picker.count() == 2
    assert picker.itemText(1) == "Claude 2"
    assert picker.itemData(1, ACCOUNT_ROLE) == "Account 55555555"
    assert picker.itemData(1, RUNNING_ROLE) is False
    picker.setCurrentIndex(1)
    running[window.board.order[1]] = 4242
    window.board.poll()
    # Updated in place: the choice stays, the state follows.
    assert picker.currentIndex() == 1 and picker.itemData(1, RUNNING_ROLE) is True
    assert not picker.grab().isNull()  # draws without error


def test_one_tab_for_migrating_and_backups(window) -> None:
    labels = [button.text() for button in window.segments.buttons]
    assert labels == ["Instances", "Migrate && Backups"]  # && shows as a single &
    window.segments.select(1)
    assert window.pages.currentWidget() is window.migrate_tab


def test_a_migration_backs_up_the_right_side_and_lists_it(qt_app, window, setup, monkeypatch) -> None:
    tab = window.migrate_tab
    monkeypatch.setattr(tab, "_ask", lambda *_: True)
    assert tab.saved_empty.isVisibleTo(tab) and not tab.saved_rows
    tab._migrate()
    assert pump(qt_app, lambda: not tab.busy() and "Done" in tab.status.text(), 30)
    assert "backed up first" in tab.status.text()
    tab.refresh_saved()
    assert len(tab.saved_rows) == 1
    row = next(iter(tab.saved_rows.values()))
    assert row.title.text() == "Backup · 55555555"  # the right side's account, before the change
    assert row.import_button.text() == "Import into Claude 2"


def test_deleting_a_backup_asks_and_removes_it(qt_app, window, setup, monkeypatch) -> None:
    tab = window.migrate_tab
    monkeypatch.setattr(tab, "_ask", lambda *_: True)
    tab._migrate()
    assert pump(qt_app, lambda: not tab.busy() and "Done" in tab.status.text(), 30)
    tab.refresh_saved()
    path = next(iter(tab.saved_rows))

    monkeypatch.setattr(tab, "_confirm_delete", lambda _path: False)
    tab.delete_saved(path)
    assert path.exists()

    monkeypatch.setattr(tab, "_confirm_delete", lambda _path: True)
    tab.delete_saved(path)
    assert pump(qt_app, lambda: not tab.busy() and "Deleted" in tab.status.text(), 30)
    assert not path.exists() and not tab.saved_rows


def test_backing_up_the_left_side_on_its_own(qt_app, window, setup) -> None:
    tab = window.migrate_tab
    assert tab.backup_button.text() == "Back up Claude"
    tab._back_up()
    assert pump(qt_app, lambda: not tab.busy() and "Backed up Claude" in tab.status.text(), 30)
    tab.refresh_saved()
    assert len(tab.saved_rows) == 1


def test_a_sheet_keeps_asking_until_the_answer_is_valid(qt_app, window) -> None:
    from PySide6.QtCore import QTimer

    from claude_migrator.instances_ui import Sheet, ask_text

    seen = []

    def answer():
        sheet = window.findChildren(Sheet)[-1]
        sheet.field.setText("bad")
        sheet.accept()
        seen.append(sheet.error.text())
        assert not sheet._accepted  # still open: the answer was refused
        sheet.field.setText("good")
        sheet.accept()

    QTimer.singleShot(0, answer)
    value = ask_text(window, "Name", "", validate=lambda t: "No." if t == "bad" else None)
    assert value == "good" and seen == ["No."]

    QTimer.singleShot(0, lambda: window.findChildren(Sheet)[-1].reject())
    assert ask_text(window, "Name", "") is None


def test_a_backup_still_being_written_turns_importable_when_done(qt_app, window, setup) -> None:
    tab = window.migrate_tab
    tab._back_up()
    assert pump(qt_app, lambda: not tab.busy() and "Backed up Claude" in tab.status.text(), 30)
    folder = next(iter(tab.saved_rows))
    manifest = folder / "manifest.json"
    held = manifest.read_bytes()
    manifest.unlink()  # as it is while the backup is still being made
    tab.refresh_saved()
    assert not tab.saved_rows[folder].item.readable
    manifest.write_bytes(held)
    tab.refresh_saved()
    assert tab.saved_rows[folder].item.readable


def test_start_waits_while_a_migration_runs(qt_app, window, running) -> None:
    tab = window.instances_tab
    tab.job_running = lambda: True
    tab.open_instance(window.board.order[-1])
    assert "Wait for the migration" in tab.status.text()
    tab.job_running = window.migrate_tab.busy
