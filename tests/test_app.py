"""The window: two buttons, and what makes them available."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from claude_migrator import backup as backup_module  # noqa: E402
from claude_migrator import ui as app_module  # noqa: E402
from claude_migrator.ui import MigratorWindow  # noqa: E402
from tests.conftest import NEW, NEW_ORG, OLD  # noqa: E402


@pytest.fixture(scope="session")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def claude(monkeypatch):
    """Whether Claude is running, switchable mid-test."""
    state = {"running": False}
    monkeypatch.setattr(app_module, "claude_is_running", lambda: state["running"])
    return state


@pytest.fixture
def downloads(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "Downloads"
    monkeypatch.setattr(backup_module, "DOWNLOADS", folder)
    return folder


@pytest.fixture
def window(qt_app, storage_root: Path, cli_root: Path, claude, downloads):
    win = MigratorWindow(storage_root, cli_root)
    settle(qt_app, win)
    yield win
    close(qt_app, win)


def pump(qt_app, predicate, seconds: float = 15.0) -> bool:
    """Spin the Qt event loop until `predicate` holds, as a real window would."""
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def settle(qt_app, win, seconds: float = 30.0) -> None:
    assert pump(qt_app, lambda: win._thread is None, seconds), "a background job never finished"


def close(qt_app, win) -> None:
    settle(qt_app, win)
    win.close()
    win.deleteLater()


def back_up_old(qt_app, window) -> Path:
    other = next(account for account, _, _ in window.others if account.uuid == OLD)
    window._back_up(other)
    settle(qt_app, window)
    return window.last_output


def new_chats(storage_root: Path) -> set[str]:
    return {p.name for p in (storage_root / "claude-code-sessions" / NEW / NEW_ORG).glob("local_*.json")}


# ------------------------------------------------------------------ the look


def test_it_names_the_signed_in_account_and_what_it_holds(window) -> None:
    assert window.current.uuid == NEW
    assert window.account_name.text() == "new@example.org"
    assert window.account_detail.text().startswith("1 chat")


def test_scheduled_runs_are_not_counted_as_chats() -> None:
    from claude_migrator.storage import Tally

    text = app_module.describe_tally(Tally(chats=161, scheduled=1190, cowork=6))
    assert text == "161 chats · 6 Cowork · 1190 scheduled-task runs"


def test_both_buttons_are_ready_when_claude_is_closed(window) -> None:
    assert window.backup_button.isEnabled()
    assert window.import_button.isEnabled()
    assert window.banner_box.isHidden()


def test_details_are_tucked_away_until_asked_for(window) -> None:
    assert window.log.isHidden()
    window.details_button.click()
    assert not window.log.isHidden()
    window.details_button.click()
    assert window.log.isHidden()


# ------------------------------------------------------------ Claude running


def test_everything_waits_while_claude_runs(qt_app, storage_root, cli_root, claude, downloads) -> None:
    claude["running"] = True
    win = MigratorWindow(storage_root, cli_root)
    settle(qt_app, win)
    assert not win.backup_button.isEnabled()
    assert not win.import_button.isEnabled()
    assert not win.other_button.isEnabled()
    assert not win.banner_box.isHidden()
    assert win.quit_claude_button.isEnabled(), "the way out must stay available"
    close(qt_app, win)


def test_claude_quitting_is_noticed_without_a_click(qt_app, window, claude) -> None:
    claude["running"] = True
    window._poll()
    assert not window.backup_button.isEnabled()
    claude["running"] = False
    window._poll()
    assert window.backup_button.isEnabled()
    assert window.banner_box.isHidden()


def test_claude_starting_just_before_a_click_is_caught(qt_app, window, claude) -> None:
    claude["running"] = True
    window._back_up()
    assert window._thread is None
    assert "Quit it first" in window.status.text()
    assert window.status.property("error") is True


def test_a_different_sign_in_is_noticed_without_a_click(qt_app, window, storage_root) -> None:
    config = storage_root / "config.json"
    config.write_text(json.dumps({"lastKnownAccountUuid": OLD}))
    window._poll()
    settle(qt_app, window)
    assert window.current.uuid == OLD
    assert all(account.uuid != OLD for account, _, _ in window.others)


def test_no_signed_in_account_says_what_to_do(qt_app, storage_root, cli_root, claude, downloads) -> None:
    (storage_root / "config.json").unlink()
    win = MigratorWindow(storage_root, cli_root)
    settle(qt_app, win)
    assert "No signed-in account" in win.account_name.text()
    assert not win.backup_button.isEnabled()
    assert not win.import_button.isEnabled()
    close(qt_app, win)


# ------------------------------------------------------------------- back up


def test_back_up_makes_a_folder_in_downloads(qt_app, window, downloads) -> None:
    window.backup_button.click()
    settle(qt_app, window)
    (folder,) = downloads.glob("claude-app-backup-*")
    assert window.last_output == folder
    assert folder.name in window.status.text()
    assert not window.reveal_button.isHidden()
    assert json.loads((folder / "manifest.json").read_text())["account"]["uuid"] == NEW


def test_another_account_can_be_backed_up_without_signing_in_to_it(qt_app, window) -> None:
    assert not window.other_button.isHidden()
    folder = back_up_old(qt_app, window)
    assert json.loads((folder / "manifest.json").read_text())["account"]["uuid"] == OLD


def test_the_other_account_menu_backs_up_the_account_it_names(qt_app, window, monkeypatch) -> None:
    """`triggered` passes a `checked` flag that must not take the account's place."""
    chosen = []
    monkeypatch.setattr(window, "_back_up", lambda account=None: chosen.append(account))
    menu = window._other_menu()
    menu.actions()[0].trigger()
    assert [account.uuid for account in chosen] == [OLD]


def test_accounts_with_nothing_in_them_are_not_offered(window) -> None:
    assert all(tally.total for _, _, tally in window.others)


# -------------------------------------------------------------------- import


def test_import_brings_another_accounts_chats_in(qt_app, window, storage_root, monkeypatch) -> None:
    folder = back_up_old(qt_app, window)
    asked = []
    monkeypatch.setattr(window, "_ask_to_import", lambda intro, details: asked.append(intro) or True)

    window._plan_import(folder)
    settle(qt_app, window)
    settle(qt_app, window)  # the import itself, then the recount

    assert {"local_old0.json", "local_old1.json", "local_old2.json"} <= new_chats(storage_root)
    assert asked and "into new@example.org" in asked[0]
    assert window.status.text().startswith("Imported into new@example.org")
    assert window.account_detail.text().startswith("3 chats")


def test_the_confirmation_says_what_will_happen(qt_app, window, monkeypatch) -> None:
    folder = back_up_old(qt_app, window)
    shown = {}
    monkeypatch.setattr(window, "_ask_to_import", lambda intro, details: shown.update(details=details) or False)
    window._plan_import(folder)
    settle(qt_app, window)
    assert "3 chats to add" in shown["details"]
    assert "1 Cowork chat to add" in shown["details"]
    assert "Nothing here is deleted" in shown["details"]


def test_cancelling_changes_nothing(qt_app, window, storage_root, monkeypatch) -> None:
    folder = back_up_old(qt_app, window)
    monkeypatch.setattr(window, "_ask_to_import", lambda intro, details: False)
    window._plan_import(folder)
    settle(qt_app, window)
    assert new_chats(storage_root) == {"local_current.json"}
    assert "cancelled" in window.status.text()


def test_importing_the_same_backup_again_says_there_is_nothing_new(qt_app, window, monkeypatch) -> None:
    folder = back_up_old(qt_app, window)
    monkeypatch.setattr(window, "_ask_to_import", lambda intro, details: True)
    window._plan_import(folder)
    settle(qt_app, window)
    settle(qt_app, window)
    window._plan_import(folder)
    settle(qt_app, window)
    assert window.status.text().startswith("Nothing to import")


def test_picking_a_folder_that_is_not_a_backup_explains_why(qt_app, window, tmp_path) -> None:
    (tmp_path / "Photos").mkdir()
    window._plan_import(tmp_path / "Photos")
    settle(qt_app, window)
    assert "not a Claude Migrator backup" in window.status.text()
    assert window.status.property("error") is True
    assert window.backup_button.isEnabled(), "a refused import must not leave the window stuck"


# --------------------------------------------------------- background work


def test_a_job_completes_and_releases_its_thread(qt_app, window) -> None:
    """Regression: a lambda receiver once ran the finish slot inside the worker
    thread, which then waited on itself and aborted the process."""
    window._start(lambda progress, log: (log("working"), "done")[1], "Working…")
    settle(qt_app, window)
    assert window._thread is None and window._worker is None
    assert "working" in window.log.toPlainText()
    assert window.status.text() == "done"


def test_a_job_can_log_a_blank_line(qt_app, window) -> None:
    def chatty(progress, log):
        log("first")
        log()
        log("second")
        return "ok"

    window._start(chatty, "Working…")
    settle(qt_app, window)
    assert window.status.text() == "ok"


def test_a_failing_job_is_reported_and_the_buttons_come_back(qt_app, window) -> None:
    def explode(progress, log):
        raise RuntimeError("disk on fire")

    window._start(explode, "Working…")
    settle(qt_app, window)
    assert window.status.text() == "disk on fire"
    assert window.backup_button.isEnabled()


def test_buttons_are_off_while_a_job_runs(qt_app, window) -> None:
    import threading

    gate = threading.Event()
    window._start(lambda progress, log: (gate.wait(5), "done")[1], "Working…")
    assert not window.backup_button.isEnabled()
    assert not window.import_button.isEnabled()
    gate.set()
    settle(qt_app, window)
    assert window.backup_button.isEnabled()


def test_closing_mid_job_waits_for_it(qt_app, window) -> None:
    import threading

    from PySide6.QtGui import QCloseEvent

    gate = threading.Event()
    window._start(lambda progress, log: (gate.wait(5), "done")[1], "Working…")
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted(), "closed with a job still writing"
    assert window._close_when_done
    gate.set()
    settle(qt_app, window)


# ------------------------------------------------------------ button legibility


def test_a_disabled_button_is_visibly_recessed(window) -> None:
    """Enabled and disabled must not share a fill, or a dead button invites clicks."""
    style = window.styleSheet()

    def block(selector: str) -> str:
        start = style.index(selector)
        return style[start : style.index("}", start)]

    enabled_fill = block("QPushButton {").split("background:")[1].split(";")[0].strip()
    disabled_fill = block("QPushButton:disabled").split("background:")[1].split(";")[0].strip()
    assert enabled_fill != disabled_fill
    assert "border:" in block("QPushButton:disabled")
