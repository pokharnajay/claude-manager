"""The tabbed window: Instances, and Migrate & Backups.

* Instances lists every copy of Claude on this Mac with the account signed in
  to it and whether it is running, opens, closes and renames each one, and
  makes new ones.
* Migrate & Backups moves one instance's chats and setup into another, left to
  right, backing up the right-hand one first; lists the backups in Downloads,
  to show, import or delete; and backs up the left-hand instance on its own.

One Board watches the instances for both tabs: it polls cheaply (processes,
which account each one is signed in to) every couple of seconds, and reads the
slow details (e-mail, chat counts) in the background only when those change.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QEventLoop,
    QFileSystemWatcher,
    QObject,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListView,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStackedWidget,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from . import backup, identity, instances, saved, storage, transfer
from .instances import Instance
from .safety import SafetyError
from .ui import (
    ACCENT,
    POLL_MS,
    Card,
    _label,
    describe_tally,
    plan_lines,
    stylesheet,
)

ICON_SIZES = (16, 32, 128, 256, 512)


# ------------------------------------------------------------------ background


class Background(QObject):
    """Runs one job at a time off the GUI thread, then calls `done(ok, value)`
    back in the GUI thread.

    The job runs on a plain Python thread and reports through signals of this
    object, which lives in the GUI thread, so they arrive queued there. No Qt
    object is ever made, moved or deleted on the worker thread: an earlier
    version moved a QObject to a QThread and deleted it there with
    deleteLater(), and the two runtimes (Qt and Python) freeing the same
    object from two threads crashed the app now and then.
    """

    progressed = Signal(int, int, str)
    _finished = Signal(object)  # (ok, value), emitted on the worker thread

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._done = None
        self._finished.connect(self._on_finished, Qt.QueuedConnection)

    def busy(self) -> bool:
        return self._thread is not None

    def start(self, fn, done) -> None:
        if self.busy():
            raise RuntimeError("a job is already running")
        self._done = done
        self._thread = threading.Thread(target=self._run, args=(fn,), name="claude-manager-job", daemon=True)
        self._thread.start()

    def _run(self, fn) -> None:
        try:
            outcome = (True, fn(self._report))
        except BaseException as exc:  # handed back to the GUI thread, never raised here
            outcome = (False, exc)
        self._finished.emit(outcome)

    def _report(self, index: int, total: int, label: str) -> None:
        self.progressed.emit(index, total, label)

    def _on_finished(self, outcome) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)  # it has only the emit left to return from
        done, self._done = self._done, None
        if done is not None:
            done(*outcome)


# ----------------------------------------------------------------------- board


@dataclass
class Status:
    instance: Instance
    pid: int | None = None
    account_uuid: str | None = None  # as last read, cheaply, from config.json
    scanned_uuid: str | None = None  # the account the details below describe
    scanned: bool = False
    account: str = "Reading…"
    account_known: bool = True
    tally: storage.Tally | None = None
    who: dict = field(default_factory=dict)  # e-mail, name, org — for the backup manifest

    @property
    def running(self) -> bool:
        return self.pid is not None


def _details(instance: Instance, uuid: str | None, cli_home: Path, home: Path) -> dict:
    """The slow part of reading an instance. Runs in the background."""
    if uuid is None:
        return {"uuid": None, "email": None, "who": {}, "tally": None}
    people = identity.resolve_identities(instance.data_dir, cli_home)
    who = identity.describe(uuid, people)
    if who.email:
        instances.remember_account(uuid, home, email=who.email, name=who.full_name)
    tally = storage.tally(storage.find_account(instance.data_dir, uuid))
    details = {k: v for k, v in (("email", who.email), ("name", who.full_name), ("org", who.org_name)) if v}
    return {"uuid": uuid, "email": who.email, "who": details, "tally": tally}


class Board(QObject):
    """Every instance and what it is doing, kept current for both tabs."""

    changed = Signal()
    stopped = Signal()  # the last background read has finished after stop()

    def __init__(self, app_support: Path, cli_home: Path, launchers: Path = instances.LAUNCHERS,
                 home: Path = instances.HOME, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.app_support = app_support
        self.cli_home = cli_home
        self.launchers = launchers
        self.home = home
        self.order: list[str] = []
        self.statuses: dict[str, Status] = {}
        self._scanner = Background(self)
        self._stopping = False
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.poll)

    def start(self) -> None:
        self.poll()
        self._timer.start()

    def stop(self) -> None:
        """Stop polling and start no more reads. `stopped` follows once a read
        that is under way has finished (at once if none is)."""
        self._stopping = True
        self._timer.stop()
        if not self._scanner.busy():
            self.stopped.emit()

    def all(self) -> list[Status]:
        return [self.statuses[key] for key in self.order]

    def get(self, key: str | None) -> Status | None:
        return self.statuses.get(key) if key else None

    def busy(self) -> bool:
        return self._scanner.busy()

    def poll(self) -> None:
        found = instances.discover(self.launchers, self.app_support)
        running = instances.running_instances(self.app_support)
        if running is None:  # could not tell this time: keep what was known
            running = {key: s.pid for key, s in self.statuses.items() if s.pid is not None}
        statuses: dict[str, Status] = {}
        for inst in found:
            status = self.statuses.get(inst.key) or Status(inst)
            status.instance = inst
            pid = running.get(inst.key)
            if status.pid is not None and pid is None:
                status.scanned = False  # it just quit, so its chats may have changed
            status.pid = pid
            status.account_uuid = storage.current_account_uuid(inst.data_dir)
            if status.account_uuid != status.scanned_uuid:
                status.scanned = False
            statuses[inst.key] = status
        self.statuses = statuses
        self.order = [inst.key for inst in found]
        self._apply_saved_names()
        self._scan()
        self.changed.emit()

    def rescan(self) -> None:
        for status in self.statuses.values():
            status.scanned = False
        self.poll()

    def name_account(self, uuid: str, label: str) -> None:
        instances.remember_account(uuid, self.home, label=label)
        self._apply_saved_names()
        self.changed.emit()

    def _apply_saved_names(self) -> None:
        saved = instances.load_accounts(self.home)
        for status in self.statuses.values():
            uuid = status.account_uuid
            if uuid is None:
                status.account, status.account_known = "Not signed in", True
                continue
            read = status.scanned_uuid == uuid
            email = status.who.get("email") if read else None
            entry = saved.get(uuid, {})
            if read or email or entry:
                status.account, status.account_known = instances.account_text(uuid, email, entry)
            else:
                status.account, status.account_known = "Reading…", True

    def _scan(self) -> None:
        if self._scanner.busy() or self._stopping:
            return
        # The main instance is by far the slowest to read, so it goes last.
        pending = sorted((s for s in self.all() if not s.scanned), key=lambda s: s.instance.is_main)
        if not pending:
            return
        # One instance per read, so a big one does not hold up the others.
        jobs = [(pending[0].instance, pending[0].account_uuid)]
        cli_home, home = self.cli_home, self.home

        def work(progress):
            return {inst.key: _details(inst, uuid, cli_home, home) for inst, uuid in jobs}

        self._scanner.start(work, lambda ok, value: self._scanned(ok, value, jobs))

    def _scanned(self, ok: bool, value, jobs) -> None:
        if ok:
            for key, details in value.items():
                status = self.statuses.get(key)
                if status is None:
                    continue
                status.scanned_uuid = details["uuid"]
                status.who = details["who"]
                status.tally = details["tally"]
                # Read again if the account changed while this was being read.
                status.scanned = status.account_uuid == details["uuid"]
        else:
            # Do not spin on a read that keeps failing; the next change retries.
            for inst, uuid in jobs:
                status = self.statuses.get(inst.key)
                if status is not None:
                    status.scanned, status.scanned_uuid = True, uuid
        self._apply_saved_names()
        self.changed.emit()
        if self._stopping:
            self.stopped.emit()
        else:
            QTimer.singleShot(0, self._scan)


# ---------------------------------------------------------------------- sheets


class Sheet(QWidget):
    """A dialog drawn inside the window: the window dims and a card asks.

    Replaces the plain system boxes, so every question looks like the rest of
    the app. exec() waits, like a dialog, and says whether it was confirmed.
    """

    def __init__(self, host: QWidget, title: str, message: str = "", *, details: str = "",
                 text: str | None = None, placeholder: str = "", primary: str = "OK",
                 cancel: str | None = "Cancel", danger: bool = False, validate=None) -> None:
        window = host.window()
        super().__init__(window)
        self.setObjectName("scrim")
        self.setAttribute(Qt.WA_StyledBackground)
        self._validate = validate
        self._accepted = False
        self._loop = QEventLoop(self)

        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignCenter)
        card = QFrame()
        card.setObjectName("sheet")
        card.setFixedWidth(440)
        body = QVBoxLayout(card)
        body.setContentsMargins(24, 22, 24, 20)
        body.setSpacing(10)
        body.addWidget(_label(title, "sheetTitle", wrap=True))
        if message:
            body.addWidget(_label(message, "muted", wrap=True))
        if details:
            box = _label(details, "sheetDetails", wrap=True)
            box.setTextInteractionFlags(Qt.TextSelectableByMouse)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidget(box)
            scroll.setMaximumHeight(240)
            box.adjustSize()
            scroll.setMinimumHeight(min(240, box.sizeHint().height() + 4))
            body.addWidget(scroll)
        self.field: QLineEdit | None = None
        if text is not None:
            self.field = QLineEdit(text)
            self.field.setObjectName("field")
            self.field.setPlaceholderText(placeholder)
            self.field.textChanged.connect(self._clear_error)
            self.field.returnPressed.connect(self.accept)
            body.addSpacing(2)
            body.addWidget(self.field)
        self.error = _label("", "sheetError", wrap=True)
        self.error.hide()
        body.addWidget(self.error)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        if cancel:
            self.cancel_button = QPushButton(cancel)
            self.cancel_button.clicked.connect(self.reject)
            buttons.addWidget(self.cancel_button)
        self.ok_button = QPushButton(primary)
        self.ok_button.setObjectName("dangerPrimary" if danger else "primary")
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.ok_button)
        body.addSpacing(6)
        body.addLayout(buttons)
        outer.addWidget(card)

        window.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802  (Qt naming)
        if watched is self.parent() and event.type() == QEvent.Resize:
            self.setGeometry(self.parent().rect())
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.reject()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.accept()
        else:
            super().keyPressEvent(event)

    def focusNextPrevChild(self, forward: bool) -> bool:  # noqa: N802
        """Tab and Shift-Tab go round the sheet's own controls only, never
        to the window's buttons behind it."""
        chain = [w for w in self.findChildren(QWidget)
                 if w.focusPolicy() & Qt.TabFocus and w.isVisibleTo(self) and w.isEnabled()]
        if chain:
            current = QApplication.focusWidget()
            index = chain.index(current) if current in chain else -1
            chain[(index + (1 if forward else -1)) % len(chain)].setFocus(Qt.TabFocusReason)
        return True

    def _clear_error(self) -> None:
        self.error.hide()

    def value(self) -> str:
        return self.field.text() if self.field is not None else ""

    def accept(self) -> None:
        if self._validate is not None:
            problem = self._validate(self.value())
            if problem:
                self.error.setText(problem)
                self.error.show()
                if self.field is not None:
                    self.field.setFocus()
                return
        self._accepted = True
        self._loop.quit()

    def reject(self) -> None:
        self._accepted = False
        self._loop.quit()

    def exec(self) -> bool:
        self.setGeometry(self.parent().rect())
        self.show()
        self.raise_()
        if self.field is not None:
            self.field.setFocus()
            self.field.selectAll()
        else:
            self.ok_button.setFocus()
        self._loop.exec()
        self.parent().removeEventFilter(self)
        self.hide()
        self.deleteLater()
        return self._accepted


def ask_text(host: QWidget, title: str, message: str, text: str = "", placeholder: str = "",
             primary: str = "OK", validate=None) -> str | None:
    """Ask for a line of text in a sheet; None when cancelled."""
    sheet = Sheet(host, title, message, text=text, placeholder=placeholder, primary=primary,
                  validate=validate)
    return sheet.value() if sheet.exec() else None


def _problem(check) -> callable:
    """Turn a check that raises SafetyError into a validator that returns its message."""
    def validate(text: str) -> str | None:
        try:
            check(text)
        except SafetyError as exc:
            return str(exc)
        return None
    return validate


class Segments(QFrame):
    """The switch between pages, in the style of a macOS segmented control."""

    changed = Signal(int)

    def __init__(self, labels: list[str]) -> None:
        super().__init__()
        self.setObjectName("segments")
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: list[QPushButton] = []
        for index, text in enumerate(labels):
            button = QPushButton(text.replace("&", "&&"))
            button.setObjectName("segment")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            self.group.addButton(button, index)
            row.addWidget(button)
            self.buttons.append(button)
        self.buttons[0].setChecked(True)
        self.group.idClicked.connect(self.changed.emit)

    def select(self, index: int) -> None:
        self.buttons[index].setChecked(True)
        self.changed.emit(index)


# ----------------------------------------------------------------------- icons


def draw_instance_icon(base_png: Path | None, badge: str, folder: Path) -> dict[str, Path]:
    """Claude's icon with a badge in the corner, at every iconset size.

    Painting needs the GUI thread's QApplication, so this runs there; it takes a
    fraction of a second.
    """
    base = QImage(str(base_png)) if base_png else QImage()
    files: dict[str, Path] = {}
    for points in ICON_SIZES:
        for scale in (1, 2):
            size = points * scale
            image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
            image.fill(Qt.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            if not base.isNull():
                painter.drawImage(QRectF(0, 0, size, size), base)
            else:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#d97757"))
                painter.drawRoundedRect(QRectF(size * 0.1, size * 0.1, size * 0.8, size * 0.8),
                                        size * 0.18, size * 0.18)
            radius = size * 0.2
            cx = cy = size - radius - size * 0.03
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("white"))
            painter.drawEllipse(QRectF(cx - radius, cy - radius, 2 * radius, 2 * radius))
            inner = radius * 0.86
            painter.setBrush(QColor("#202020"))
            painter.drawEllipse(QRectF(cx - inner, cy - inner, 2 * inner, 2 * inner))
            font = QFont(".AppleSystemUIFont")
            font.setPixelSize(max(4, int(inner * (1.15 if len(badge) == 1 else 0.85))))
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)
            painter.setPen(QColor("white"))
            painter.drawText(QRectF(cx - inner, cy - inner, 2 * inner, 2 * inner), Qt.AlignCenter, badge)
            painter.end()
            name = f"icon_{points}x{points}{'@2x' if scale == 2 else ''}.png"
            image.save(str(folder / name))
            files[name] = folder / name
    return files


# -------------------------------------------------------------------- widgets


def _later(fn, *args) -> None:
    """Run `fn(*args)` from the event loop, after the current event is over."""
    QTimer.singleShot(0, lambda: fn(*args))


def _short_path(path: Path) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text.startswith(home) else text


def _primary(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("primary")
    return button


def _link(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("link")
    button.setCursor(Qt.PointingHandCursor)
    return button


def _heading(title: str, blurb: str) -> QVBoxLayout:
    box = QVBoxLayout()
    box.setSpacing(4)
    box.addWidget(_label(title, "title"))
    box.addWidget(_label(blurb, "muted", wrap=True))
    return box


def _paint_icon(name: str) -> tuple[Path, dict[str, Path]]:
    """Paint an instance's badged icon, in the GUI thread (painting needs it).
    Returns the scratch folder and the pictures, for _make_icns to finish."""
    work = Path(tempfile.mkdtemp(prefix="claude-instance-icon-"))
    try:
        pngs = draw_instance_icon(instances.base_icon_png(work / "base.png"),
                                  instances.badge_text(name), work)
    except Exception:  # an icon is a nicety; the instance still works without one
        pngs = {}
    return work, pngs


def _make_icns(work: Path, pngs: dict[str, Path]) -> Path | None:
    if not pngs:
        return None
    icon = work / "AppIcon.icns"
    try:
        instances.iconset_to_icns(pngs, icon)
    except (OSError, subprocess.CalledProcessError):
        return None
    return icon


class InstanceRow(Card):
    def __init__(self, tab: InstancesTab, key: str) -> None:
        super().__init__()
        self.tab = tab
        self.key = key
        self.body.setContentsMargins(18, 14, 18, 14)
        self.body.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.name = _label("", "instanceName")
        top.addWidget(self.name)
        self.state = _label("", "stateOff")
        top.addWidget(self.state)
        top.addStretch(1)
        self.rename_button = QPushButton("Rename")
        self.rename_button.clicked.connect(self._rename)
        top.addWidget(self.rename_button)
        self.open_button = QPushButton("Start")
        self.open_button.clicked.connect(self._open)
        top.addWidget(self.open_button)
        self.close_button = QPushButton("Stop")
        self.close_button.clicked.connect(self._close)
        top.addWidget(self.close_button)
        self.body.addLayout(top)

        account = QHBoxLayout()
        account.setSpacing(10)
        self.account = _label("", None)
        self.account.setTextInteractionFlags(Qt.TextSelectableByMouse)
        account.addWidget(self.account)
        self.name_button = _link("Name this account…")
        self.name_button.clicked.connect(self._name_account)
        account.addWidget(self.name_button)
        account.addStretch(1)
        self.body.addLayout(account)

        self.detail = _label("", "small", wrap=True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.body.addWidget(self.detail)

    def show_status(self, status: Status) -> None:
        inst = status.instance
        self.name.setText(inst.name + ("  (main)" if inst.is_main else ""))
        self.state.setText("● Running" if status.running else "○ Stopped")
        self.state.setObjectName("stateOn" if status.running else "stateOff")
        self.state.style().unpolish(self.state)
        self.state.style().polish(self.state)
        self.account.setText(status.account)
        self.name_button.setVisible(not status.account_known and status.account_uuid is not None)
        parts = []
        if status.tally is not None:
            parts.append(describe_tally(status.tally))
        parts.append(_short_path(inst.data_dir))
        self.detail.setText(" · ".join(parts))
        self.open_button.setText("Show" if status.running else "Start")
        self.close_button.setEnabled(status.running)
        self.rename_button.setVisible(not inst.is_main)
        self.rename_button.setEnabled(not self.tab.busy())

    # Each action runs once the click is over: one that opens a sheet runs a
    # nested event loop, and a refresh during it may replace this very row.
    def _open(self) -> None:
        _later(self.tab.open_instance, self.key)

    def _close(self) -> None:
        _later(self.tab.close_instance, self.key)

    def _name_account(self) -> None:
        _later(self.tab.name_account, self.key)

    def _rename(self) -> None:
        _later(self.tab.rename_instance, self.key)


class InstancesTab(QWidget):
    def __init__(self, board: Board) -> None:
        super().__init__()
        self.board = board
        self.rows: dict[str, InstanceRow] = {}
        self._creator = Background(self)
        # Set by the window: whether a migration or backup is running.
        self.job_running = lambda: False

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 20)
        root.setSpacing(14)

        header = QHBoxLayout()
        header.addLayout(_heading(
            "Instances",
            "Each instance is a separate copy of Claude with its own account. "
            "They all share ~/.claude — your Claude Code settings, skills and CLAUDE.md.",
        ), 1)
        self.new_button = _primary("+  New instance")
        self.new_button.clicked.connect(self.new_instance)
        header.addWidget(self.new_button, 0, Qt.AlignTop)
        root.addLayout(header)

        holder = QWidget()
        holder.setObjectName("rows")
        self.list = QVBoxLayout(holder)
        self.list.setContentsMargins(0, 0, 0, 0)
        self.list.setSpacing(10)
        self.list.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

        self.status = _label("", "status", wrap=True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.status)

        board.changed.connect(self.refresh)

    def busy(self) -> bool:
        return self._creator.busy()

    def refresh(self) -> None:
        keys = list(dict.fromkeys(self.board.order))
        if list(self.rows) != keys:
            for row in self.findChildren(InstanceRow):
                self.list.removeWidget(row)
                row.deleteLater()
            self.rows = {}
            for index, key in enumerate(keys):
                row = InstanceRow(self, key)
                self.rows[key] = row
                self.list.insertWidget(index, row)
        for key, row in self.rows.items():
            status = self.board.get(key)
            if status is not None:
                row.show_status(status)
        self.new_button.setEnabled(not self._creator.busy())
        for row in self.rows.values():
            row.rename_button.setEnabled(not self._creator.busy())

    def say(self, message: str, error: bool = False) -> None:
        self.status.setText(message)
        self.status.setProperty("error", error)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    # -- actions -----------------------------------------------------------

    def open_instance(self, key: str) -> None:
        status = self.board.get(key)
        if status is None:
            return
        if not status.running and self.job_running():
            self.say("Wait for the migration or backup to finish, then start it.", error=True)
            return
        try:
            instances.open_instance(status.instance, status.pid)
        except SafetyError as exc:
            self.say(str(exc), error=True)
            return
        self.say(f"Bringing {status.instance.name} forward…" if status.running
                 else f"Starting {status.instance.name}…")
        QTimer.singleShot(1500, self.board.poll)

    def close_instance(self, key: str) -> None:
        status = self.board.get(key)
        if status is None or status.pid is None:
            return
        instances.request_quit(status.pid)
        self.say(f"Stopping {status.instance.name}…")
        QTimer.singleShot(1500, self.board.poll)

    def name_account(self, key: str) -> None:
        status = self.board.get(key)
        if status is None or status.account_uuid is None:
            return
        text = ask_text(
            self, "Name this account",
            f"Claude has not stored the e-mail of the account in {status.instance.name}. "
            "Type it (or any name) to show it here.",
            placeholder="name@example.com", primary="Save",
            validate=lambda t: None if t.strip() else "Type a name.",
        )
        if text:
            self.board.name_account(status.account_uuid, " ".join(text.split()))

    def new_instance(self) -> None:
        if self._creator.busy():
            return
        existing = [s.instance for s in self.board.all()]
        launchers = self.board.launchers
        name = ask_text(
            self, "New instance",
            "A separate copy of Claude with its own account. It also appears in ~/Applications, "
            "for Spotlight and the Dock.",
            placeholder="e.g. Work", primary="Create",
            validate=_problem(lambda t: instances.check_name(t, existing, launchers)),
        )
        if name is None:
            return
        name = instances.check_name(name, existing, launchers)

        # The icon is painted here, in the GUI thread; the rest runs behind.
        work, pngs = _paint_icon(name)
        launchers, home = self.board.launchers, self.board.home

        def job(progress):
            try:
                return instances.create_instance(name, existing, launchers, home, _make_icns(work, pngs))
            finally:
                shutil.rmtree(work, ignore_errors=True)

        self.say(f"Making {name}… (the first one takes a few seconds longer)")
        self._creator.start(job, self._created)
        self.refresh()

    def rename_instance(self, key: str) -> None:
        status = self.board.get(key)
        if status is None or self._creator.busy() or status.instance.is_main:
            return
        old = status.instance
        existing = [s.instance for s in self.board.all()]
        name = ask_text(
            self, f"Rename {old.name}",
            "Its account, chats and settings stay as they are.",
            text=old.name, primary="Rename",
            validate=_problem(lambda t: instances.check_rename(old, t, existing)),
        )
        if name is None:
            return
        name = instances.check_rename(old, name, existing)
        if name == old.name:
            return
        work, pngs = _paint_icon(name)
        home = self.board.home

        def job(progress):
            try:
                binary = instances.launcher_binary(home / "bin")
                return instances.rename_instance(old, name, existing, binary, _make_icns(work, pngs))
            finally:
                shutil.rmtree(work, ignore_errors=True)

        self.say(f"Renaming {old.name} to {name}…")
        self._creator.start(job, lambda ok, value: self._renamed(ok, value, old.name))
        self.refresh()

    def _renamed(self, ok: bool, value, old_name: str) -> None:
        if not ok:
            self.say(f"Could not rename {old_name}: {value}", error=True)
        else:
            self.say(f"Renamed {old_name} to {value.name}. Its account and chats are unchanged; "
                     f"the old app is in the Trash.")
        self.board.poll()

    def _created(self, ok: bool, value) -> None:
        if not ok:
            self.say(f"Could not make the instance: {value}", error=True)
            return
        self.say(f"Made {value.name}. Press Open to start it, then sign in to its account. "
                 f"It is also in ~/Applications, for Spotlight and the Dock.")
        self.board.poll()


ACCOUNT_ROLE = Qt.UserRole + 1
RUNNING_ROLE = Qt.UserRole + 2
PICKER_ROW = 48


def _picker_colors(widget: QWidget) -> tuple[QColor, QColor, bool]:
    dark = widget.palette().color(QPalette.Window).lightness() < 128
    text = QColor("#f2f2f7" if dark else "#1c1c1e")
    muted = QColor("#8e8e93" if dark else "#6e6e73")
    return text, muted, dark


def _paint_instance(painter: QPainter, rect: QRectF, name: str, account: str, running: bool,
                    text: QColor, muted: QColor, name_color: QColor | None = None) -> None:
    """A status dot, the name, and the account under it."""
    dot = QRectF(rect.left(), rect.center().y() - 9, 8, 8)
    if running:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#34c759"))
    else:
        painter.setPen(QPen(muted, 1.2))
        painter.setBrush(Qt.NoBrush)
    painter.drawEllipse(dot.adjusted(0.6, 0.6, -0.6, -0.6))
    left = rect.left() + 18
    width = rect.right() - left

    font = QFont(painter.font())
    font.setPixelSize(13)
    font.setWeight(QFont.DemiBold)
    painter.setFont(font)
    painter.setPen(name_color or text)
    line = QRectF(left, rect.top(), width, rect.height() / 2)
    painter.drawText(line, Qt.AlignLeft | Qt.AlignBottom,
                     painter.fontMetrics().elidedText(name, Qt.ElideRight, int(width)))

    font.setPixelSize(11)
    font.setWeight(QFont.Normal)
    painter.setFont(font)
    painter.setPen(muted)
    line = QRectF(left, rect.center().y() + 2, width, rect.height() / 2 - 2)
    painter.drawText(line, Qt.AlignLeft | Qt.AlignTop,
                     painter.fontMetrics().elidedText(account, Qt.ElideRight, int(width)))


class _PickerDelegate(QStyledItemDelegate):
    """Each choice in the open list: dot, name, account, and a tick on the chosen one."""

    def __init__(self, picker: InstancePicker) -> None:
        super().__init__(picker)
        self.picker = picker

    def sizeHint(self, option, index) -> QSize:
        return QSize(option.rect.width(), PICKER_ROW)

    def paint(self, painter: QPainter, option, index) -> None:
        text, muted, dark = _picker_colors(self.picker)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 2, -4, -2)
        if option.state & QStyle.State_Selected:  # the list moves the selection with the mouse
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(201, 100, 66, 70 if dark else 38))
            painter.drawRoundedRect(rect, 7, 7)
        chosen = index.row() == self.picker.currentIndex()
        body = rect.adjusted(12, 0, -34, 0)
        _paint_instance(painter, body, index.data(Qt.DisplayRole) or "",
                        index.data(ACCOUNT_ROLE) or "", bool(index.data(RUNNING_ROLE)),
                        text, muted, QColor(ACCENT) if chosen else None)
        if chosen:
            _tick(painter, QPointF(rect.right() - 20, rect.center().y()), QColor(ACCENT))
        painter.restore()


def _tick(painter: QPainter, at: QPointF, color: QColor) -> None:
    path = QPainterPath(at + QPointF(-5, 0))
    path.lineTo(at + QPointF(-1.5, 3.5))
    path.lineTo(at + QPointF(5, -4))
    painter.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(path)


def _chevron(painter: QPainter, at: QPointF, color: QColor) -> None:
    path = QPainterPath(at + QPointF(-4.5, -2))
    path.lineTo(at + QPointF(0, 2.5))
    path.lineTo(at + QPointF(4.5, -2))
    painter.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(path)


class InstancePicker(QComboBox):
    """A drop-down of instances drawn in the app's own style (name, account and
    whether it runs), not the plain macOS menu."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("picker")
        self.setView(QListView())
        self.view().setMouseTracking(True)
        self.view().setUniformItemSizes(True)
        self.setItemDelegate(_PickerDelegate(self))
        self.setCursor(Qt.PointingHandCursor)

    def show_instances(self, statuses: list[Status], fallback: int) -> None:
        """Show these instances, keeping the choice. Rows are updated in place
        when the list is the same, so a refresh never disturbs an open list."""
        keys = [s.instance.key for s in statuses]
        current = [self.itemData(i) for i in range(self.count())]
        self.blockSignals(True)
        if current != keys:
            chosen = self.currentData()
            self.clear()
            for status in statuses:
                self.addItem(status.instance.name, status.instance.key)
            if chosen in keys:
                self.setCurrentIndex(keys.index(chosen))
            elif statuses:
                self.setCurrentIndex(min(fallback, len(statuses) - 1))
        for row, status in enumerate(statuses):
            self.setItemText(row, status.instance.name)
            self.setItemData(row, status.account, ACCOUNT_ROLE)
            self.setItemData(row, status.running, RUNNING_ROLE)
        self.blockSignals(False)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = ""
        painter.drawComplexControl(QStyle.CC_ComboBox, option)
        painter.setRenderHint(QPainter.Antialiasing)
        text, muted, _ = _picker_colors(self)
        rect = QRectF(self.rect()).adjusted(14, 4, -36, -4)
        row = self.currentIndex()
        if row >= 0:
            _paint_instance(painter, rect, self.itemText(row), self.itemData(row, ACCOUNT_ROLE) or "",
                            bool(self.itemData(row, RUNNING_ROLE)), text, muted)
        _chevron(painter, QPointF(self.width() - 20, self.height() / 2), muted)


def _size(total: int) -> str:
    size = float(total)
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{total} bytes"


class SavedRow(QFrame):
    """One backup in Downloads, with what can be done with it."""

    def __init__(self, tab: MigrateTab, item: saved.Saved) -> None:
        super().__init__()
        self.setObjectName("savedRow")
        self.tab = tab
        self.item = item
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 10, 10)
        layout.setSpacing(8)
        text = QVBoxLayout()
        text.setSpacing(2)
        if item.kind == saved.UNDO:
            title = "Undo copy · files an earlier import replaced"
        elif item.readable:
            title = f"Backup · {item.account}" if item.account else "Backup"
        else:
            title = "Backup · its manifest cannot be read"
        self.title = _label(title, "savedTitle")
        text.addWidget(self.title)
        parts = [item.created.strftime("%-d %b %Y, %H:%M")] if item.created else []
        if item.tally is not None:
            parts.append(describe_tally(item.tally))
        parts.append(item.path.name)
        self.detail = _label(" · ".join(parts), "small", wrap=True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        text.addWidget(self.detail)
        layout.addLayout(text, 1)

        self.import_button = QPushButton("Import")
        self.import_button.clicked.connect(lambda: _later(tab.import_saved, item.path))
        self.import_button.setVisible(item.readable)
        layout.addWidget(self.import_button, 0, Qt.AlignVCenter)
        self.reveal_button = QPushButton("Show in Finder")
        self.reveal_button.clicked.connect(lambda: _later(tab.reveal_saved, item.path))
        layout.addWidget(self.reveal_button, 0, Qt.AlignVCenter)
        self.delete_button = QPushButton("Delete")
        self.delete_button.setObjectName("danger")
        self.delete_button.clicked.connect(lambda: _later(tab.delete_saved, item.path))
        layout.addWidget(self.delete_button, 0, Qt.AlignVCenter)

    def update_actions(self, target: Status | None, busy: bool) -> None:
        name = target.instance.name if target else "…"
        self.import_button.setText(f"Import into {name}")
        self.import_button.setEnabled(
            not busy and target is not None and target.account_uuid is not None and not target.running
        )
        self.import_button.setToolTip(
            f"Add this backup to {name}, the instance on the right. Stop it first." if target else ""
        )
        self.delete_button.setEnabled(not busy)
        self.reveal_button.setEnabled(not busy)


class MigrateTab(QWidget):
    def __init__(self, board: Board, cli_home: Path) -> None:
        super().__init__()
        self.board = board
        self.cli_home = cli_home
        self._job = Background(self)
        self._job.progressed.connect(self._on_progress)
        self.last_output: Path | None = None
        # The outcome of the last action, kept on screen until the choice changes.
        self._note, self._note_error = "", False

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 20)
        root.setSpacing(16)
        root.addLayout(_heading(
            "Migrate",
            "Adds the chats, Cowork, scheduled tasks and desktop setup of the left instance's "
            "account to the right one's. Nothing there is removed; a chat both have is kept once, "
            "in its newest version. The right one is backed up to Downloads first.",
        ))

        sides = QHBoxLayout()
        sides.setSpacing(12)
        self.source = InstancePicker()
        self.target = InstancePicker()
        self.source_detail = _label("", "muted", wrap=True)
        self.target_detail = _label("", "muted", wrap=True)
        for title, combo, detail in (("FROM", self.source, self.source_detail),
                                     ("TO", self.target, self.target_detail)):
            card = Card()
            card.body.addWidget(_label(title, "sideLabel"))
            card.body.addWidget(combo)
            card.body.addWidget(detail)
            card.body.addStretch(1)
            sides.addWidget(card, 1)
            if title == "FROM":
                sides.addWidget(_label("→", "arrow"), 0, Qt.AlignVCenter)
            combo.currentIndexChanged.connect(self._choice_changed)
        root.addLayout(sides)

        self.banner_box = QFrame()
        self.banner_box.setObjectName("banner")
        banner_row = QHBoxLayout(self.banner_box)
        banner_row.setContentsMargins(14, 10, 12, 10)
        self.banner = _label("", "bannerText", wrap=True)
        banner_row.addWidget(self.banner, 1)
        self.close_button = QPushButton("Stop them")
        self.close_button.clicked.connect(self._close_both)
        banner_row.addWidget(self.close_button)
        self.banner_box.hide()
        root.addWidget(self.banner_box)

        go = QHBoxLayout()
        self.backup_button = QPushButton("Back up")
        self.backup_button.setToolTip("Save the left instance's account to Downloads, on its own.")
        self.backup_button.clicked.connect(self._back_up)
        go.addWidget(self.backup_button)
        go.addStretch(1)
        self.go_button = _primary("Migrate  →")
        self.go_button.clicked.connect(self._migrate)
        go.addWidget(self.go_button)
        root.addLayout(go)

        status_row = QHBoxLayout()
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

        saved_head = QHBoxLayout()
        saved_head.addWidget(_label("BACKUPS IN DOWNLOADS", "sideLabel"))
        saved_head.addStretch(1)
        self.saved_count = _label("", "small")
        saved_head.addWidget(self.saved_count)
        root.addSpacing(4)
        root.addLayout(saved_head)

        holder = QWidget()
        holder.setObjectName("rows")
        self.saved_list = QVBoxLayout(holder)
        self.saved_list.setContentsMargins(0, 0, 0, 0)
        self.saved_list.setSpacing(8)
        self.saved_empty = _label("No backups yet. Each migration saves one here first.", "muted")
        self.saved_list.addWidget(self.saved_empty)
        self.saved_list.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(holder)
        root.addWidget(scroll, 1)
        self.saved_rows: dict[Path, SavedRow] = {}
        self.saved: list[saved.Saved] = []

        self.downloads = backup.DOWNLOADS
        self._watcher = QFileSystemWatcher(self)
        if self.downloads.is_dir():
            self._watcher.addPath(str(self.downloads))
        self._watcher.directoryChanged.connect(self._downloads_changed)
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.setInterval(300)
        self._saved_timer.timeout.connect(self.refresh_saved)
        self.refresh_saved()

        board.changed.connect(self.refresh)

    def busy(self) -> bool:
        return self._job.busy()

    # -- choosing ----------------------------------------------------------

    def refresh(self) -> None:
        statuses = self.board.all()
        for combo, fallback in ((self.source, 0), (self.target, 1)):
            combo.show_instances(statuses, fallback)
        self._update()

    def _chosen(self) -> tuple[Status | None, Status | None]:
        return self.board.get(self.source.currentData()), self.board.get(self.target.currentData())

    @staticmethod
    def _describe(status: Status | None) -> str:
        if status is None:
            return ""
        if status.account_uuid is None:
            return "Not signed in. Open it and sign in first."
        state = "Running" if status.running else "Stopped"
        if status.tally is None:
            return f"{state} · reading…"
        return f"{state} · {describe_tally(status.tally)}"

    def _update(self) -> None:
        source, target = self._chosen()
        self.source_detail.setText(self._describe(source))
        self.target_detail.setText(self._describe(target))
        busy = self._job.busy()

        running = [s for s in (source, target) if s is not None and s.running]
        if source is not None and target is not None and source.instance.key == target.instance.key:
            running = running[:1]
        if running and not busy:
            names = " and ".join(s.instance.name for s in running)
            self.banner.setText(
                f"<b>Stop {names} to migrate.</b> Claude keeps these files open and rewrites "
                "them as it goes."
            )
            self.close_button.setText("Stop it" if len(running) == 1 else "Stop them")
        self.banner_box.setVisible(bool(running) and not busy)

        reason = self._blocked(source, target)
        self.go_button.setEnabled(not busy and reason is None)
        self.backup_button.setText(f"Back up {source.instance.name}" if source else "Back up")
        self.backup_button.setEnabled(
            not busy and source is not None and source.account_uuid is not None and not source.running
        )
        for row in self.saved_rows.values():
            row.update_actions(target, busy)
        self.source.setEnabled(not busy)
        self.target.setEnabled(not busy)
        if not busy:
            text, error = (reason, False) if reason else (self._note, self._note_error)
            self._show(text, error)
            self.reveal_button.setVisible(bool(self._note) and self.last_output is not None)

    def _choice_changed(self) -> None:
        self._note, self._note_error = "", False
        self.last_output = None
        self._update()

    @staticmethod
    def _blocked(source: Status | None, target: Status | None) -> str | None:
        if source is None or target is None:
            return "Pick an instance on each side."
        if source.instance.key == target.instance.key:
            return "Pick two different instances."
        for status in (source, target):
            if status.account_uuid is None:
                return f"Sign in to {status.instance.name} first."
            if status.running:
                return ""  # blocked; the banner above says why and offers to close it
        return None

    def _close_both(self) -> None:
        source, target = self._chosen()
        for status in (source, target):
            if status is not None and status.pid is not None:
                instances.request_quit(status.pid)
        self._show("Stopping them…", error=False)
        QTimer.singleShot(1500, self.board.poll)

    # -- migrating ---------------------------------------------------------

    def _ready(self, source: Status | None, target: Status | None) -> bool:
        self.board.poll()
        source, target = self.board.get(source.instance.key), self.board.get(target.instance.key)
        if source is None or target is None or self._blocked(source, target) is not None:
            self._set_status("Stop both instances first." if source and target else
                             "Pick an instance on each side.", error=True)
            return False
        return True

    def _migrate(self) -> None:
        source, target = self._chosen()
        if self._job.busy() or source is None or target is None or not self._ready(source, target):
            return
        cli_home = self.cli_home
        who = dict(source.who)
        src, dst = source.instance, target.instance

        def job(progress):
            return transfer.prepare(src, dst, cli_home, who=who, progress=progress)

        self.last_output = None
        self.reveal_button.hide()
        self._busy(f"Reading {src.name}…")
        self._job.start(job, self._prepared)

    def _prepared(self, ok: bool, value) -> None:
        self._idle()
        if not ok:
            self._set_status(str(value), error=True)
            return
        moving: transfer.Transfer = value
        origin = moving.source.name if moving.source else moving.folder.name
        if moving.plan.is_empty:
            transfer.discard(moving)
            self._set_status(
                f"Nothing to bring over — everything in {origin} is already in "
                f"{moving.target.name}.", error=False,
            )
            return
        target = self.board.get(moving.target.key)
        if moving.source is not None:
            source = self.board.get(moving.source.key)
            origin = f"{moving.source.name} ({source.account})" if source else moving.source.name
        target_name = f"{moving.target.name} ({target.account})" if target else moving.target.name
        verb = "Migrate" if moving.source is not None else "Import"
        question = f"{verb} {origin} into {target_name}?"
        details = (
            "\n".join(f"•  {line}" for line in plan_lines(moving.plan))
            + f"\n\nNothing in {moving.target.name} is removed. It is backed up to Downloads first."
        )
        if not self._ask(question, details, verb):
            transfer.discard(moving)
            self._set_status("Cancelled. Nothing was changed.", error=False)
            return
        if self._job.busy():  # something else started while the question was open
            transfer.discard(moving)
            return
        self.board.poll()
        sides = [moving.target] + ([moving.source] if moving.source else [])
        for status in (self.board.get(inst.key) for inst in sides):
            if status is not None and status.running:
                transfer.discard(moving)
                self._set_status(f"{status.instance.name} was started meanwhile. Stop it and try again.",
                                 error=True)
                return
        cli_home = self.cli_home
        target_who = dict(target.who) if target else {}

        def job(progress):
            return transfer.run(moving, cli_home, progress=progress, target_who=target_who)

        self._busy(f"Backing up {moving.target.name}, then bringing everything over…")
        self._job.start(job, lambda ok, value: self._migrated(ok, value, moving))

    def _ask(self, question: str, details: str, verb: str = "Migrate") -> bool:
        lines, _, note = details.partition("\n\n")
        return Sheet(self, question, note, details=lines, primary=verb).exec()

    def _migrated(self, ok: bool, value, moving: transfer.Transfer) -> None:
        self._idle()
        self.refresh_saved()
        if not ok:
            self._set_status(f"Migration stopped: {value}", error=True)
            self.board.rescan()
            return
        result = value
        self.last_output = result.before or result.undo
        message = (f"Done: {result.added} added, {result.replaced} updated, {result.merged} lists merged "
                   f"into {moving.target.name}. Open it to see the chats.")
        if result.before is not None:
            message += f" {moving.target.name} was backed up first (listed below)."
        if result.failed:
            message += f" {len(result.failed)} file(s) could not be written, e.g. {result.failed[0][0]}."
        self._set_status(message, error=bool(result.failed))
        self._update()
        self.board.rescan()

    # -- backups -----------------------------------------------------------

    def _downloads_changed(self, _path: str = "") -> None:
        self._saved_timer.start()

    def refresh_saved(self) -> None:
        found = saved.list_saved(self.downloads)
        # Rebuild when anything about a backup changed too, not only the list
        # of folders: one still being written becomes readable when it is done.
        changed = found != self.saved or len(self.saved_rows) != len(found)
        self.saved = found
        if changed:
            for row in self.saved_rows.values():
                self.saved_list.removeWidget(row)
                row.deleteLater()
            self.saved_rows = {}
            for index, item in enumerate(self.saved):
                row = SavedRow(self, item)
                self.saved_rows[item.path] = row
                self.saved_list.insertWidget(index, row)
        self.saved_empty.setVisible(not self.saved)
        count = len(self.saved)
        self.saved_count.setText(f"{count} backup{'s' if count != 1 else ''}" if count else "")
        _, target = self._chosen()
        for row in self.saved_rows.values():
            row.update_actions(target, self._job.busy())

    def reveal_saved(self, path: Path) -> None:
        subprocess.run(["open", "-R", str(path)])

    def delete_saved(self, path: Path) -> None:
        if self._job.busy() or not self._confirm_delete(path):
            return

        def job(progress):
            saved.delete_saved(path, self.downloads)
            return path

        self._busy(f"Deleting {path.name}…")
        self._job.start(job, self._deleted)

    def _confirm_delete(self, path: Path) -> bool:
        return Sheet(self, "Delete this backup for good?",
                     f"{path.name} is deleted, not moved to the Trash, so it cannot be brought back.",
                     primary="Delete", danger=True).exec()

    def _deleted(self, ok: bool, value) -> None:
        self._idle()
        self._set_status(f"Deleted {value.name}." if ok else f"Could not delete it: {value}", error=not ok)
        if ok and self.last_output == value:
            self.last_output = None
            self.reveal_button.hide()
        self.refresh_saved()

    def import_saved(self, path: Path) -> None:
        _, target = self._chosen()
        if self._job.busy() or target is None:
            return
        self.board.poll()
        target = self.board.get(target.instance.key)
        if target is None or target.account_uuid is None or target.running:
            self._set_status(f"Stop {target.instance.name} first." if target else "Pick an instance on the right.",
                             error=True)
            return
        cli_home, dst = self.cli_home, target.instance

        def job(progress):
            return transfer.prepare_import(path, dst, cli_home)

        self.last_output = None
        self.reveal_button.hide()
        self._busy(f"Reading {path.name}…")
        self._job.start(job, self._prepared)

    def _back_up(self) -> None:
        source, _ = self._chosen()
        if self._job.busy() or source is None:
            return
        self.board.poll()
        source = self.board.get(source.instance.key)
        if source is None or source.account_uuid is None or source.running:
            self._set_status(f"Stop {source.instance.name} first." if source else "Pick an instance on the left.",
                             error=True)
            return
        inst, uuid, who, cli_home, downloads = (source.instance, source.account_uuid, dict(source.who),
                                                self.cli_home, self.downloads)

        def job(progress):
            account = storage.find_account(inst.data_dir, uuid)
            return backup.run_backup(account, storage.tally(account), who, inst.data_dir, cli_home,
                                     parent=downloads, progress=progress)

        self.last_output = None
        self.reveal_button.hide()
        self._busy(f"Backing up {inst.name}…")
        self._job.start(job, lambda ok, value: self._backed_up(ok, value, inst.name))

    def _backed_up(self, ok: bool, value, name: str) -> None:
        self._idle()
        if not ok:
            self._set_status(f"Backup stopped: {value}", error=True)
            return
        self.last_output = value.path
        message = f"Backed up {name}: {value.files} files, {_size(value.total_bytes)}."
        if value.left_out:
            shown = ", ".join(value.left_out[:3]) + ("…" if len(value.left_out) > 3 else "")
            message += (f" Left out {len(value.left_out)} linked item(s) in ~/.claude ({shown}); "
                        "they point to files kept elsewhere.")
        self._set_status(message, error=False)
        self.refresh_saved()
        self._update()

    # -- reporting ---------------------------------------------------------

    def _busy(self, message: str) -> None:
        self._note, self._note_error = "", False
        self._show(message, error=False)
        self.progress.setRange(0, 0)
        self.progress.show()
        # After the job has started (the caller does that next), so the
        # buttons and pickers already read as busy.
        QTimer.singleShot(0, self._update)

    def _idle(self) -> None:
        self.progress.hide()
        self._update()

    def _on_progress(self, index: int, total: int, label: str) -> None:
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(index)
        else:
            self.progress.setRange(0, 0)
        if label:
            self.status.setText(label if not total else f"{label} ({index}/{total})")

    def _set_status(self, message: str, error: bool) -> None:
        """Say how something went; it stays until the choice changes."""
        self._note, self._note_error = message, error
        self._show(message, error)

    def _show(self, message: str, error: bool) -> None:
        self.status.setText(message)
        self.status.setProperty("error", error)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def _reveal(self) -> None:
        if self.last_output:
            subprocess.run(["open", "-R", str(self.last_output)])


class MainWindow(QWidget):
    def __init__(self, app_support: Path, cli_home: Path, launchers: Path = instances.LAUNCHERS,
                 home: Path = instances.HOME) -> None:
        super().__init__()
        self.setWindowTitle("Claude Manager")
        self.setObjectName("appRoot")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setMinimumWidth(700)
        self.resize(820, 760)

        self.board = Board(app_support, cli_home, launchers, home, parent=self)
        self.instances_tab = InstancesTab(self.board)
        self.migrate_tab = MigrateTab(self.board, cli_home)

        self.segments = Segments(["Instances", "Migrate & Backups"])
        self.pages = QStackedWidget()
        self.pages.addWidget(self.instances_tab)
        self.pages.addWidget(self.migrate_tab)
        self.segments.changed.connect(self.pages.setCurrentIndex)
        self.instances_tab.job_running = self.migrate_tab.busy

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 14, 0, 0)
        root.setSpacing(4)
        top = QHBoxLayout()
        top.addStretch(1)
        top.addWidget(self.segments)
        top.addStretch(1)
        root.addLayout(top)
        root.addWidget(self.pages, 1)

        dark = self.palette().color(QPalette.Window).lightness() < 128
        self.setStyleSheet(stylesheet(dark))
        self.board.start()

        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(self._on_app_state)

    def _on_app_state(self, state) -> None:
        if state == Qt.ApplicationActive:
            self.board.poll()
            self.migrate_tab.refresh_saved()

    def busy(self) -> bool:
        return self.instances_tab.busy() or self.migrate_tab.busy()

    def closeEvent(self, event) -> None:  # noqa: N802  (Qt naming)
        """Never close mid-job: a write cut off with the window
        aborts the process, possibly in the middle of a write."""
        if self.busy():
            event.ignore()
            QTimer.singleShot(0, lambda: Sheet(self, "Still working", "Wait for the current job to "
                                               "finish, then close.", primary="OK", cancel=None).exec())
            return
        # A background read may still be going; it only reads (its one write,
        # an account label, is atomic), so closing need not wait for it.
        self.board.stop()
        super().closeEvent(event)
