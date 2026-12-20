"""The window: two buttons.

* Back Up saves the signed-in account's Claude history and this Mac's Claude
  setup to ~/Downloads/claude-app-backup-<timestamp>.
* Import reads one of those folders into whichever account is signed in now.

Both stay off while Claude is running, because Claude holds these files open
and rewrites its own index as it goes. The window watches for Claude quitting
and for a different account signing in, so there is nothing to refresh by hand.
"""

from __future__ import annotations

import os
import subprocess
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import backup, identity, instances, restore, safety, storage
from .identity import Identity
from .safety import SafetyError
from .storage import Account, Tally

ACCENT = "#c96442"

# How often to look for Claude quitting or a different account signing in.
POLL_MS = 2000

def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def human_date(stamp: float | None) -> str:
    return datetime.fromtimestamp(stamp).strftime("%d %b %Y") if stamp else "—"


def describe_tally(tally: Tally) -> str:
    if tally.total == 0:
        return "No chats yet"
    parts = [f"{tally.chats} chat{'s' if tally.chats != 1 else ''}"]
    if tally.cowork:
        parts.append(f"{tally.cowork} Cowork")
    if tally.scheduled:
        parts.append(f"{tally.scheduled} scheduled-task run{'s' if tally.scheduled != 1 else ''}")
    return " · ".join(parts)


def plan_lines(plan: restore.ImportPlan) -> list[str]:
    """What an import will do, one line per kind of change."""
    lines = []
    for kind, noun in (("chat", "chat"), ("cowork", "Cowork chat")):
        added, updated = plan.count(kind, False), plan.count(kind, True)
        if added:
            lines.append(f"{added} {noun}{'s' if added != 1 else ''} to add")
        if updated:
            lines.append(f"{updated} {noun}{'s' if updated != 1 else ''} to update with a newer copy")
    files = plan.count("file", False) + plan.count("file", True)
    if files:
        lines.append(f"{files} other file{'s' if files != 1 else ''} — transcripts, settings, plugins, skills")
    if plan.writes:
        lines.append(f"{len(plan.writes)} list{'s' if len(plan.writes) != 1 else ''} to merge — "
                     + ", ".join(sorted({w.label for w in plan.writes})))
    if plan.kept_newer:
        lines.append(f"{plan.kept_newer} item{'s' if plan.kept_newer != 1 else ''} kept, because the copy here is newer")
    if plan.undeleted:
        lines.append(f"{plan.undeleted} chat{'s' if plan.undeleted != 1 else ''} you deleted here but "
                     f"carried on elsewhere since come{'s' if plan.undeleted == 1 else ''} back")
    if plan.deleted_here:
        lines.append(f"{plan.deleted_here} chat{'s' if plan.deleted_here != 1 else ''} you deleted here stay{'s' if plan.deleted_here == 1 else ''} deleted")
    return lines


def claude_is_running() -> bool:
    """True when the main Claude instance has its session files open.

    Only the main instance counts here: other instances keep their data in
    folders of their own, so they can run while the main one is backed up.
    """
    return main_claude_pid() is not None


def main_claude_pid() -> int | None:
    main = instances.main_instance()
    return (instances.running_instances(main.data_dir) or {}).get(main.key)


# --------------------------------------------------------------------------- work


class Worker(QObject):
    progressed = Signal(int, int, str)
    logged = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, job) -> None:
        super().__init__()
        self._job = job

    def log(self, line: str = "") -> None:
        """Jobs call `log()` with no argument for a blank line.

        `Signal(str).emit` cannot be handed to them directly: it rejects a
        zero-argument call, and the resulting TypeError surfaced as the whole
        job having failed.
        """
        self.logged.emit(line)

    def run(self) -> None:
        try:
            self.finished.emit(True, self._job(self.progressed.emit, self.log))
        except Exception as exc:  # reported in the window rather than crashing it
            self.finished.emit(False, str(exc))


# --------------------------------------------------------------------------- widgets


class Spinner(QWidget):
    """A small indeterminate progress indicator; Qt ships none."""

    def __init__(self, diameter: int = 14, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._diameter = diameter
        self._angle = 0
        self.setFixedSize(diameter + 2, diameter + 2)
        self._timer = QTimer(self)
        self._timer.setInterval(1000 // 30)
        self._timer.timeout.connect(self._advance)

    def start(self) -> None:
        if not self._timer.isActive():
            self._timer.start()
        self.show()

    def stop(self) -> None:
        self._timer.stop()
        self.hide()

    def _advance(self) -> None:
        self._angle = (self._angle + 12) % 360
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802  (Qt naming)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(Qt.NoBrush)
        track = QColor(ACCENT)
        track.setAlpha(55)
        box = QRectF(1.0, 1.0, self._diameter, self._diameter)
        painter.setPen(QPen(track, 2.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawArc(box, 0, 360 * 16)
        painter.setPen(QPen(QColor(ACCENT), 2.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawArc(box, -self._angle * 16, 100 * 16)


class Card(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 18, 20, 18)
        self.body.setSpacing(6)


def _label(text: str = "", name: str | None = None, wrap: bool = False) -> QLabel:
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


def _blurb(text: str, lines: int = 3) -> QLabel:
    """A wrapped description that is never squeezed below `lines` lines.

    A top-level window ignores a wrapped label's height-for-width, so without a
    floor a short window clips the text instead of growing.
    """
    label = _label(text, "muted", wrap=True)
    label.setMinimumHeight(label.fontMetrics().lineSpacing() * lines + 2)
    label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
    return label


def stylesheet(dark: bool) -> str:
    """The look shared by every tab."""
    # Apple's system greys: the window behind, cards a step lighter on top.
    window_bg = "#1c1c1e" if dark else "#f2f2f7"
    surface = "#2c2c2e" if dark else "#ffffff"
    border = "#3a3a3c" if dark else "#e3e3e6"
    muted = "#8e8e93" if dark else "#6e6e73"
    log_bg = "#161618" if dark else "#f2f2f7"
    # Buttons need more contrast than the cards, or a disabled one reads as
    # a line of plain text rather than a control that is switched off.
    button_bg = "#3a3a3c" if dark else "#ffffff"
    button_border = "#4a4a4d" if dark else "#c8c6c2"
    # A disabled button has to be unmistakably recessed. Made too close to
    # the enabled fill, it invites a click that does nothing at all.
    button_off_bg = "#242426" if dark else "#f4f3f1"
    button_off_border = "#2e2e30" if dark else "#e4e2de"
    button_off_text = "#636366" if dark else "#b0ada9"

    return f"""
            QWidget {{
                font-family: '.AppleSystemUIFont', 'Helvetica Neue', Helvetica;
                font-size: 13px;
            }}
            #title {{ font-size: 21px; font-weight: 600; }}
            #muted {{ color: {muted}; }}
            #eyebrow {{
                font-size: 10px; font-weight: 700; color: {muted}; letter-spacing: 1.1px;
            }}
            #accountName {{ font-size: 16px; font-weight: 600; }}
            #cardTitle {{ font-size: 15px; font-weight: 600; }}
            #status {{ color: {muted}; }}
            #status[error="true"] {{ color: {ACCENT}; }}
            #card {{
                background: {surface}; border: 1px solid {border}; border-radius: 12px;
            }}
            #banner {{
                background: rgba(201,100,66,0.12);
                border: 1px solid rgba(201,100,66,0.35);
                border-radius: 8px;
            }}
            #bannerText {{ color: {ACCENT}; }}
            #log {{
                background: {log_bg}; border: 1px solid {border};
                border-radius: 10px; padding: 10px; color: {muted};
            }}
            QPushButton {{
                background: {button_bg};
                border: 1px solid {button_border};
                border-radius: 7px;
                padding: 7px 16px;
                font-weight: 500;
            }}
            QPushButton:hover {{ border-color: {ACCENT}; }}
            QPushButton:pressed {{ background: {button_off_bg}; }}
            QPushButton#primary {{
                background: {ACCENT}; border: 1px solid {ACCENT};
                color: white; font-weight: 600; padding: 9px 22px;
            }}
            QPushButton#primary:hover {{ background: #b5573a; border-color: #b5573a; }}
            QPushButton:disabled, QPushButton#primary:disabled {{
                color: {button_off_text};
                background: {button_off_bg};
                border: 1px solid {button_off_border};
                font-weight: 400;
            }}
            QPushButton:disabled:hover {{ border-color: {button_off_border}; }}
            QPushButton#link {{
                background: transparent; border: none; padding: 2px 0;
                color: {ACCENT}; font-weight: 500; text-align: left;
            }}
            QPushButton#link:hover {{ text-decoration: underline; }}
            QPushButton#link:disabled {{ color: {button_off_text}; background: transparent; border: none; }}
            QProgressBar {{ background: {border}; border: none; border-radius: 2px; }}
            QProgressBar::chunk {{ background: {ACCENT}; border-radius: 2px; }}
            #instanceName {{ font-size: 15px; font-weight: 600; }}
            #small {{ color: {muted}; font-size: 11px; }}
            #stateOn {{ color: #34c759; font-weight: 600; }}
            #stateOff {{ color: {muted}; font-weight: 500; }}
            #sideLabel {{
                font-size: 10px; font-weight: 700; color: {muted}; letter-spacing: 1.1px;
            }}
            #arrow {{ font-size: 22px; color: {muted}; }}
            QComboBox {{
                background: {button_bg}; border: 1px solid {button_border};
                border-radius: 7px; padding: 6px 10px; min-height: 20px;
            }}
            QComboBox:hover {{ border-color: {ACCENT}; }}
            QComboBox:disabled {{ color: {button_off_text}; background: {button_off_bg}; }}
            QComboBox#picker {{ combobox-popup: 0; padding: 0; border-radius: 9px; min-height: 54px; }}
            QComboBox#picker::drop-down {{ border: none; width: 0px; }}
            QComboBox#picker::down-arrow {{ image: none; width: 0px; height: 0px; }}
            QComboBox#picker QAbstractItemView {{
                background: {surface}; border: 1px solid {button_border};
                border-radius: 9px; padding: 4px; outline: 0;
            }}
            QTabWidget::pane {{ border: none; }}
            QTabBar::tab {{
                padding: 7px 18px; margin-right: 4px; border: 1px solid transparent;
                border-radius: 7px; color: {muted}; font-weight: 500;
            }}
            QTabBar::tab:selected {{
                background: {surface}; border-color: {border}; color: palette(text);
            }}
            QTabBar::tab:hover:!selected {{ color: {ACCENT}; }}
            #appRoot {{ background: {window_bg}; }}
            #segments {{
                background: {log_bg}; border: 1px solid {border}; border-radius: 9px;
            }}
            QPushButton#segment {{
                background: transparent; border: 1px solid transparent; border-radius: 7px;
                padding: 5px 20px; color: {muted}; font-weight: 500;
            }}
            QPushButton#segment:hover:!checked {{ color: palette(text); }}
            QPushButton#segment:checked {{
                background: {button_bg}; border-color: {button_border}; color: palette(text);
                font-weight: 600;
            }}
            #scrim {{ background: rgba(0, 0, 0, 0.45); }}
            #sheet {{ background: {surface}; border: 1px solid {button_border}; border-radius: 14px; }}
            #sheetTitle {{ font-size: 15px; font-weight: 600; }}
            #sheetDetails {{ color: palette(text); background: {log_bg}; border-radius: 8px; padding: 10px; }}
            #sheetError {{ color: #ff6961; }}
            QLineEdit#field {{
                background: {log_bg}; border: 1px solid {button_border}; border-radius: 8px;
                padding: 8px 10px; selection-background-color: {ACCENT};
            }}
            QLineEdit#field:focus {{ border-color: {ACCENT}; }}
            QPushButton#dangerPrimary {{
                background: #d70015; border: 1px solid #d70015; color: white;
                font-weight: 600; padding: 9px 22px;
            }}
            QPushButton#dangerPrimary:hover {{ background: #b80012; border-color: #b80012; }}
            #savedRow {{ background: {surface}; border: 1px solid {border}; border-radius: 10px; }}
            #savedTitle {{ font-weight: 600; }}
            QPushButton#danger:hover {{ border-color: #ff453a; color: #ff453a; }}
            QScrollArea {{ border: none; background: transparent; }}
            #rows {{ background: transparent; }}
        """


# --------------------------------------------------------------------------- window


class MigratorWindow(QWidget):
    def __init__(self, app_support: Path, cli_home: Path) -> None:
        super().__init__()
        self.app_support = app_support
        self.cli_home = cli_home

        self.current: Account | None = None
        self.who: Identity | None = None
        self.others: list[tuple[Account, Identity, Tally]] = []
        self.scanned = False
        self.claude_running = False
        self.last_output: Path | None = None
        # The signed-in account as of the last look, so a sign-in elsewhere is
        # noticed even when that look failed.
        self._seen_account: str | None = None
        self._close_when_done = False

        self._thread: QThread | None = None
        self._worker: Worker | None = None
        self._outcome: tuple[bool, str] = (True, "")
        self._on_success = None
        self._result = None

        self.setWindowTitle("Claude Migrator")
        self.setMinimumWidth(640)
        self.resize(680, 540)
        self._build()
        self._apply_style()

        self.claude_running = claude_is_running()
        self.refresh()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_MS)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()
        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(self._on_app_state)

    # -- layout ------------------------------------------------------------

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 22)
        root.setSpacing(16)

        heading = QVBoxLayout()
        heading.setSpacing(4)
        heading.addWidget(_label("Claude Migrator", "title"))
        heading.addWidget(_label(
            "Back up an account's Claude history and setup, then import it into another account.",
            "muted", wrap=True,
        ))
        root.addLayout(heading)

        self.banner_box = QFrame()
        self.banner_box.setObjectName("banner")
        banner_row = QHBoxLayout(self.banner_box)
        banner_row.setContentsMargins(14, 10, 12, 10)
        banner_row.setSpacing(12)
        self.banner = _label(
            "<b>Quit Claude to continue.</b> Back Up and Import stay off while it runs — "
            "it keeps these files open and rewrites them as it goes.",
            "bannerText", wrap=True,
        )
        banner_row.addWidget(self.banner, 1)
        self.quit_claude_button = QPushButton("Quit Claude")
        self.quit_claude_button.clicked.connect(self._quit_claude)
        banner_row.addWidget(self.quit_claude_button)
        self.banner_box.hide()
        root.addWidget(self.banner_box)

        account = Card()
        account.body.addWidget(_label("SIGNED IN", "eyebrow"))
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        self.account_spinner = Spinner()
        name_row.addWidget(self.account_spinner)
        self.account_name = _label("Reading this Mac…", "accountName")
        self.account_name.setTextInteractionFlags(Qt.TextSelectableByMouse)
        name_row.addWidget(self.account_name, 1)
        account.body.addLayout(name_row)
        self.account_detail = _label("", "muted", wrap=True)
        account.body.addWidget(self.account_detail)
        root.addWidget(account)

        actions = QHBoxLayout()
        actions.setSpacing(14)

        save = Card()
        save.body.addWidget(_label("Back up", "cardTitle"))
        save.body.addWidget(_blurb(
            "Saves this account's chats, Cowork, settings, plugins and skills to Downloads."
        ))
        save.body.addStretch(1)
        self.backup_button = QPushButton("Back Up")
        self.backup_button.setObjectName("primary")
        self.backup_button.clicked.connect(lambda: self._back_up())
        save.body.addSpacing(8)
        save.body.addWidget(self.backup_button)
        self.other_button = QPushButton("Back up another account on this Mac…")
        self.other_button.setObjectName("link")
        self.other_button.setCursor(Qt.PointingHandCursor)
        self.other_button.clicked.connect(self._choose_other)
        self.other_button.hide()
        save.body.addWidget(self.other_button, 0, Qt.AlignLeft)
        actions.addWidget(save, 1)

        load = Card()
        load.body.addWidget(_label("Import", "cardTitle"))
        load.body.addWidget(_blurb(
            "Brings a backup into the signed-in account. Chats already here are "
            "updated, never doubled."
        ))
        load.body.addStretch(1)
        self.import_button = QPushButton("Import…")
        self.import_button.setObjectName("primary")
        self.import_button.clicked.connect(self._import)
        load.body.addSpacing(8)
        load.body.addWidget(self.import_button)
        # Holds the place of the link under Back Up, so the two buttons line up.
        self.import_balance = QWidget()
        self.import_balance.hide()
        load.body.addWidget(self.import_balance)
        actions.addWidget(load, 1)
        root.addLayout(actions)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status = _label("", "status", wrap=True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        status_row.addWidget(self.status, 1)
        self.reveal_button = QPushButton("Show in Finder")
        self.reveal_button.clicked.connect(self._reveal)
        self.reveal_button.hide()
        status_row.addWidget(self.reveal_button, 0, Qt.AlignTop)
        root.addLayout(status_row)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.hide()
        root.addWidget(self.progress)

        self.details_button = QPushButton("Show details")
        self.details_button.setObjectName("link")
        self.details_button.setCursor(Qt.PointingHandCursor)
        self.details_button.clicked.connect(self._toggle_details)
        root.addWidget(self.details_button, 0, Qt.AlignLeft)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setObjectName("log")
        self.log.setFont(QFont("Menlo", 11))
        self.log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.log.setMinimumHeight(160)
        self.log.hide()
        root.addWidget(self.log, 1)
        # Takes up the slack while the details are hidden, so the cards stay
        # their natural height instead of stretching.
        root.addStretch(1)
        self._slack = root.itemAt(root.count() - 1).spacerItem()
        self._root = root

    def _apply_style(self) -> None:
        dark = self.palette().color(QPalette.Window).lightness() < 128
        self.setStyleSheet(stylesheet(dark))

    # -- reading this Mac --------------------------------------------------

    def refresh(self) -> None:
        """Re-read who is signed in and what every account holds."""
        if self._busy():
            return
        self.account_spinner.start()
        app_support, cli_home = self.app_support, self.cli_home
        self._seen_account = storage.current_account_uuid(app_support)

        def job(progress, log):
            current = storage.current_account_uuid(app_support)
            accounts = storage.discover_accounts(app_support)
            people = identity.resolve_identities(app_support, cli_home)
            self._result = (current, [(a, identity.describe(a.uuid, people), storage.tally(a)) for a in accounts])
            return ""

        self._start(job, "", on_success=self._apply_refresh, quiet=True)

    def _apply_refresh(self, _message: str) -> None:
        current, accounts = self._result
        self.account_spinner.stop()
        self.scanned = True
        self.current = self.who = None
        self.others = []

        for account, who, tally in accounts:
            if account.uuid == current:
                self.current, self.who = account, who
                self.account_name.setText(who.label)
                detail = describe_tally(tally)
                if account.last_activity:
                    detail += f" · last used {human_date(account.last_activity)}"
                self.account_detail.setText(detail)
            elif tally.total:
                self.others.append((account, who, tally))

        if self.current is None:
            self.account_name.setText("No signed-in account found")
            self.account_detail.setText(
                "Open Claude and sign in, then come back — this window notices on its own."
            )
        self.other_button.setVisible(bool(self.others))
        # Measured only now: before the stylesheet lands the link is sized like
        # a full button, and the two buttons end up out of line.
        self.other_button.ensurePolished()
        self.import_balance.setFixedHeight(self.other_button.sizeHint().height())
        self.import_balance.setVisible(bool(self.others))
        self._refresh_controls()

    def _poll(self) -> None:
        """Notice Claude quitting, or another account signing in, by itself."""
        running = claude_is_running()
        if running != self.claude_running:
            self.claude_running = running
            self._refresh_controls()
        if not self._busy() and storage.current_account_uuid(self.app_support) != self._seen_account:
            self.refresh()

    def _on_app_state(self, state) -> None:
        if state == Qt.ApplicationActive:
            self._poll()

    def _refresh_controls(self) -> None:
        self.banner_box.setVisible(self.claude_running)
        free = not self._busy() and not self.claude_running and self.scanned
        self.backup_button.setEnabled(free and self.current is not None)
        self.import_button.setEnabled(free and self.current is not None)
        self.other_button.setEnabled(free)

    # -- back up -----------------------------------------------------------

    def _ready(self) -> bool:
        """Common preconditions for anything that reads or writes Claude's files."""
        if self._busy() or not self.scanned:
            return False
        if claude_is_running():
            self.claude_running = True
            self._refresh_controls()
            self._fail("Claude is running. Quit it first.")
            return False
        return True

    def _choose_other(self) -> None:
        if not self._ready() or not self.others:
            return
        self._other_menu().exec(self.other_button.mapToGlobal(QPoint(0, self.other_button.height())))

    def _other_menu(self) -> QMenu:
        menu = QMenu(self)
        for account, who, tally in self.others:
            text = f"{who.label} — {describe_tally(tally)}, last used {human_date(account.last_activity)}"
            # `triggered` passes a `checked` flag, which would otherwise land in
            # the first parameter and back up the wrong account.
            menu.addAction(text, lambda *_, a=account: self._back_up(a))
        return menu

    def _back_up(self, account: Account | None = None) -> None:
        if not self._ready():
            return
        account = account or self.current
        if account is None:
            return
        who = next((w for a, w, _ in self.others if a.uuid == account.uuid), self.who)
        label = who.label if who else account.short
        details = {
            key: value
            for key, value in (("email", who.email), ("name", who.full_name), ("org", who.org_name))
            if who and value
        }
        app_support, cli_home = self.app_support, self.cli_home

        def job(progress, log):
            log(f"Backing up {label}…")
            fresh = storage.find_account(app_support, account.uuid)
            result = backup.run_backup(
                fresh, storage.tally(fresh), details, app_support, cli_home, progress=progress
            )
            self.last_output = result.path
            log(f"Saved {result.files} files, {human_bytes(result.total_bytes)}, to {result.path}")
            log("Every file was checked against the original.")
            return f"Backed up {label} to {result.path.name} — {human_bytes(result.total_bytes)}, checked."

        self.last_output = None
        self._start(job, f"Backing up {label}…")

    # -- import ------------------------------------------------------------

    def _import(self) -> None:
        if not self._ready() or self.current is None:
            return
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose a claude-app-backup folder", str(backup.DOWNLOADS)
        )
        if not chosen:
            return
        self._plan_import(Path(chosen))

    def _plan_import(self, folder: Path) -> None:
        if not self._ready() or self.current is None:
            return
        target_uuid = self.current.uuid
        app_support, cli_home = self.app_support, self.cli_home

        def job(progress, log):
            log(f"Checking {folder}…")
            info = restore.read_backup(folder)
            account = storage.find_account(app_support, target_uuid)
            org = storage.active_org(account)
            if org is None:
                raise SafetyError("Open Claude once with this account, then try again.")
            self._result = restore.plan_import(info, app_support, cli_home, account, org)
            return ""

        self.last_output = None
        self._start(job, "Checking the backup…", on_success=self._confirm_import)

    def _confirm_import(self, _message: str) -> None:
        plan: restore.ImportPlan = self._result
        info = plan.info
        if plan.is_empty:
            self._report("Nothing to import — everything in that backup is already here.")
            return

        when = info.created_at.strftime("%d %b %Y, %H:%M") if info.created_at else "an unknown date"
        target = self.who.label if self.who else "this account"
        lines = plan_lines(plan)

        same = info.account_uuid == plan.target_uuid
        intro = (
            f"Restore the backup of {target} from {when}?"
            if same else
            f"Import the backup of {info.label} from {when} into {target}?"
        )
        details = (
            "\n".join(f"•  {line}" for line in lines)
            + "\n\nNothing here is deleted. Anything that changes is first saved to Downloads."
        )
        if not self._ask_to_import(intro, details):
            self._report("Import cancelled. Nothing was changed.")
            return
        self._run_import(plan)

    def _ask_to_import(self, intro: str, details: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Import")
        box.setText(intro)
        box.setInformativeText(details)
        box.setStandardButtons(QMessageBox.Cancel | QMessageBox.Yes)
        box.button(QMessageBox.Yes).setText("Import")
        box.setDefaultButton(QMessageBox.Yes)
        box.exec()
        return box.clickedButton() is box.button(QMessageBox.Yes)

    def _run_import(self, plan: restore.ImportPlan) -> None:
        if not self._ready():
            return
        app_support, cli_home = self.app_support, self.cli_home
        target = self.who.label if self.who else "this account"

        def job(progress, log):
            log(f"Importing {plan.info.path.name} into {target}…")
            result = restore.execute_import(plan, app_support, cli_home, progress=progress)
            log(f"Added      : {result.added}")
            log(f"Updated    : {result.replaced}")
            log(f"Merged     : {result.merged}")
            log(f"Kept newer : {plan.kept_newer}")
            if result.undo:
                self.last_output = result.undo
                log(f"Files changed by this import were saved first to {result.undo}")
            for path, error in result.failed:
                log(f"FAILED {path}: {error}")
            if result.failed:
                raise SafetyError(f"{len(result.failed)} file(s) could not be written — see details.")
            return f"Imported into {target}. Open Claude to see the chats."

        self._start(job, "Importing…", on_success=self._imported)

    def _imported(self, message: str) -> None:
        self._report(message)
        self.refresh()

    # -- reporting ---------------------------------------------------------

    def say(self, line: str = "") -> None:
        self.log.append(line)
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _report(self, message: str) -> None:
        self._set_status(message, error=False)
        if message:
            self.say(message)
        self.reveal_button.setVisible(self.last_output is not None)

    def _fail(self, message: str) -> None:
        self._set_status(message, error=True)
        self.say(f"Stopped: {message}")
        self.reveal_button.setVisible(self.last_output is not None)

    def _set_status(self, message: str, error: bool) -> None:
        self.status.setText(message)
        self.status.setProperty("error", error)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def _toggle_details(self) -> None:
        showing = self.log.isHidden()
        self.log.setVisible(showing)
        self.details_button.setText("Hide details" if showing else "Show details")
        self._slack.changeSize(
            0, 0, QSizePolicy.Minimum, QSizePolicy.Fixed if showing else QSizePolicy.Expanding
        )
        self._root.invalidate()
        if showing and self.height() < 700:
            self.resize(self.width(), 700)

    # -- threading ---------------------------------------------------------

    def _busy(self) -> bool:
        return self._thread is not None

    def _start(self, job, status: str, on_success=None, quiet: bool = False) -> None:
        self._on_success = on_success
        self._outcome = (True, "")
        if not quiet:
            self._set_status(status, error=False)
            self.reveal_button.hide()
            self.progress.setRange(0, 0)
            self.progress.show()

        self._thread = QThread()
        self._worker = Worker(job)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)

        # Every receiver below must be a bound method of a QObject living in the
        # GUI thread. Connecting to a plain callable (a lambda) gives Qt no
        # receiver to attribute, so it runs the slot directly in the worker
        # thread — which crashed the app: the slot called wait() on the very
        # thread it was running in, and the QThread was then destroyed while
        # still running.
        self._worker.logged.connect(self.say)
        self._worker.progressed.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)

        # Shutdown belongs to the thread itself, never to a slot that might be
        # executing inside it.
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._on_thread_finished)
        self._refresh_controls()
        self._thread.start()

    def _on_progress(self, index: int, total: int, label: str) -> None:
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(index)
        else:
            self.progress.setRange(0, 0)
        if label and self.progress.isVisible():
            self.status.setText(label if not total else f"{label} ({index}/{total})")

    def _on_finished(self, ok: bool, message: str) -> None:
        self._outcome = (ok, message)

    def _on_thread_finished(self) -> None:
        """Runs in the GUI thread once the worker thread has actually stopped,
        so whatever runs next is free to start another job."""
        thread, self._thread, self._worker = self._thread, None, None
        if thread is not None:
            thread.deleteLater()
        self.progress.hide()
        self.account_spinner.stop()
        self._refresh_controls()

        ok, message = self._outcome
        callback, self._on_success = self._on_success, None
        if not ok:
            self._fail(message)
        elif callback is not None and not self._close_when_done:
            callback(message)
        elif message:
            self._report(message)

        if self._close_when_done:
            self.close()

    # -- misc --------------------------------------------------------------

    def _quit_claude(self) -> None:
        """Ask the main Claude to quit, the same as Cmd-Q. A request, never a
        kill: it gets to finish and save. The poll notices once it has gone.
        Addressed by process, so another instance is never the one asked."""
        pid = main_claude_pid()
        if pid is not None:
            instances.request_quit(pid)
        self._set_status("Asking Claude to quit…", error=False)

    def _reveal(self) -> None:
        if self.last_output:
            subprocess.run(["open", "-R", str(self.last_output)])

    def closeEvent(self, event) -> None:  # noqa: N802  (Qt naming)
        """Never close mid-job: finish it, then close.

        Closing would destroy a QThread that is still running, which aborts the
        process rather than quitting it — in the middle of a write.
        """
        if self._busy():
            self._close_when_done = True
            self._set_status("Finishing — the window closes when this is done.", error=False)
            event.ignore()
            return
        self._poll_timer.stop()
        super().closeEvent(event)


def main() -> int:
    app = QApplication([])
    app.setApplicationName("Claude Manager")
    app.setApplicationDisplayName("Claude Manager")

    lock = safety.SingleInstance(Path.home() / "Library" / "Caches" / "claude-migrator.lock")
    try:
        lock.__enter__()
    except SafetyError as exc:
        QMessageBox.warning(None, "Claude Manager", str(exc))
        return 1

    try:
        from .instances_ui import MainWindow
        from . import transfer

        try:  # only now, with the lock held, can nothing of ours be mid-job
            instances.clean_leftovers(instances.LAUNCHERS, transfer.WORK)
        except Exception:  # tidying is a nicety; never keep the app from opening over it
            pass

        window = MainWindow(storage.APP_SUPPORT, storage.CLI_HOME)
        window.show()
        code = app.exec()
    finally:
        lock.__exit__()
    if any(t.is_alive() and t.daemon for t in threading.enumerate()):
        # Only a read-only background scan can still be running (the window
        # never closes during a job). Leave now rather than tear Qt down
        # under it.
        os._exit(code)
    return code
