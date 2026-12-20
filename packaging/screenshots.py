"""Renders the screenshots in docs/screenshots from made-up demo accounts.

    .venv/bin/python packaging/screenshots.py

Nothing real is read or shown: every instance, account, chat and backup here is
invented in a temporary folder, and the app's own code draws the windows.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_SCALE_FACTOR", "2")

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

ACCOUNTS = {
    # name: (account id, workspace id, e-mail, chats, scheduled runs, cowork)
    "Claude": ("a1b2c3d4-0000-4000-8000-000000000001", "0a0b0c0d-0000-4000-8000-0000000000a1",
               "alex@example.com", 38, 12, 4),
    "Work": ("a1b2c3d4-0000-4000-8000-000000000002", "0a0b0c0d-0000-4000-8000-0000000000a2",
             "alex@company.example", 21, 0, 2),
    "Side Project": ("a1b2c3d4-0000-4000-8000-000000000003", "0a0b0c0d-0000-4000-8000-0000000000a3",
                     "alex.builds@example.com", 6, 0, 0),
}


def session(path: Path, number: int, scheduled: bool) -> None:
    data = {"sessionId": f"s{number}", "cliSessionId": f"cli-{number}", "cwd": "/Users/alex/project",
            "title": f"Chat {number}", "isArchived": False, "lastActivityAt": 1_790_000_000_000 + number}
    if scheduled:
        data["scheduledTaskId"] = "daily-digest"
    path.write_text(json.dumps(data))


def build_demo(base: Path) -> dict:
    from claude_migrator import instances

    apps, home, cli = base / "Applications", base / "Instances", base / "dot-claude"
    cli.mkdir(parents=True)
    (cli.parent / ".claude.json").write_text("{}")
    folders = {}
    for name, (uuid, org, email, chats, scheduled, cowork) in ACCOUNTS.items():
        data = base / "Application Support" / name
        code = data / "claude-code-sessions" / uuid / org
        code.mkdir(parents=True)
        for n in range(chats + scheduled):
            session(code / f"local_{name[:2]}{n}.json", n, n >= chats)
        agent = data / "local-agent-mode-sessions" / uuid / org
        agent.mkdir(parents=True)
        for n in range(cowork):
            session(agent / f"local_cw{n}.json", n, False)
        (data / "config.json").write_text(json.dumps({"lastKnownAccountUuid": uuid, "lastActiveOrgUuid": org}))
        instances.remember_account(uuid, home, email=email)
        folders[name] = data
        if name != "Claude":
            app = apps / f"{name}.app" / "Contents"
            app.mkdir(parents=True)
            import plistlib
            with open(app / "Info.plist", "wb") as handle:
                plistlib.dump({instances.NAME_KEY: name, instances.DATA_KEY: str(data)}, handle)

    downloads = base / "Downloads"
    downloads.mkdir()
    for stamp, name, created, counts in (
        ("20261219-183012", "Claude", "2026-12-19T18:30:12+00:00", (38, 12, 4)),
        ("20261218-094455", "Work", "2026-12-18T09:44:55+00:00", (19, 0, 2)),
    ):
        folder = downloads / f"claude-app-backup-{stamp}"
        folder.mkdir()
        uuid, _, email, *_ = ACCOUNTS[name]
        (folder / "manifest.json").write_text(json.dumps({
            "format": "claude-app-backup", "version": 1, "createdAt": created,
            "account": {"uuid": uuid, "email": email},
            "tally": {"chats": counts[0], "scheduled": counts[1], "cowork": counts[2]}, "files": {"x": 1},
        }))
    return {"apps": apps, "home": home, "cli": cli, "downloads": downloads, "folders": folders}


def main() -> None:
    from claude_migrator import backup, instances
    from claude_migrator import instances_ui as ui

    app = QApplication([])
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        demo = build_demo(Path(tmp))
        backup.DOWNLOADS = demo["downloads"]
        running = {os.path.normpath(demo["folders"]["Claude"]): 501, os.path.normpath(demo["folders"]["Work"]): 502}
        instances.running_instances = lambda *_: dict(running)
        # Show the folders where they would be on a real Mac, not the temporary ones.
        ui._short_path = lambda path: f"~/Library/Application Support/{Path(path).name}"

        win = ui.MainWindow(demo["folders"]["Claude"], demo["cli"], demo["apps"], demo["home"])
        win.setAttribute(Qt.WA_DontShowOnScreen)
        win.resize(820, 560)
        win.show()

        def pump(seconds: float) -> None:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(s.scanned for s in win.board.all()):
            pump(0.05)
        pump(0.3)
        win.grab().save(str(OUT / "instances.png"))

        running.clear()
        win.board.poll()
        win.resize(820, 700)
        win.segments.select(1)
        tab = win.migrate_tab
        keys = win.board.order
        tab.source.setCurrentIndex(keys.index(os.path.normpath(demo["folders"]["Work"])))
        tab.target.setCurrentIndex(0)
        tab.refresh_saved()
        pump(0.4)
        win.grab().save(str(OUT / "migrate.png"))

        tab.target.showPopup()
        pump(0.4)
        tab.target.view().window().grab().save(str(OUT / "picker.png"))
        tab.target.hidePopup()
        pump(0.2)

        win.segments.select(0)
        win.resize(820, 560)
        pump(0.3)

        def snap() -> None:
            pump(0.4)
            win.grab().save(str(OUT / "rename.png"))
            for sheet in win.findChildren(ui.Sheet):
                sheet.reject()

        QTimer.singleShot(0, snap)
        ui.ask_text(win.instances_tab, "Rename Work", "Its account, chats and settings stay as they are.",
                    text="Work", primary="Rename")
        win.board.stop()
        pump(0.5)
    print(f"Saved screenshots to {OUT}")


if __name__ == "__main__":
    main()
