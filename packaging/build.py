"""Builds Claude Migrator.app, and with --install puts it in /Applications.

    .venv/bin/python packaging/build.py --install

The app is self-contained: Python and Qt travel inside it, so it keeps working
wherever this folder goes. It is signed ad hoc, which is all a Mac asks of an
app built on the same machine.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP = DIST / "Claude Migrator.app"
INSTALLED = Path("/Applications/Claude Migrator.app")
BUNDLE_ID = "io.github.pokharnajay.claude-migrator"
ACCENT_TOP, ACCENT_BOTTOM = "#d9774f", "#b5573a"


def draw_icon(target: Path) -> None:
    """The site's mark — a card with an arrow leaving it — on the accent tile."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath, QPen

    app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841  (painting needs one)
    iconset = BUILD / "icon.iconset"
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir(parents=True)

    def render(size: int) -> QImage:
        image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.scale(size / 1024, size / 1024)

        # macOS app icons sit on a rounded tile inset from the canvas edge.
        tile = QRectF(100, 100, 824, 824)
        gradient = QLinearGradient(tile.topLeft(), tile.bottomLeft())
        gradient.setColorAt(0, QColor(ACCENT_TOP))
        gradient.setColorAt(1, QColor(ACCENT_BOTTOM))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(tile, 185, 185)

        unit = 21.0  # the mark is drawn on a 24-unit grid, centred on the tile
        origin = 512 - 12 * unit

        def at(x: float, y: float) -> QPointF:
            return QPointF(origin + x * unit, origin + y * unit)

        pen = QPen(QColor("white"), 2.2 * unit, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(QRectF(at(3, 4), at(13, 20)), 2 * unit, 2 * unit)
        arrow = QPainterPath(at(13, 12))
        arrow.lineTo(at(21, 12))
        arrow.moveTo(at(17.5, 8.5))
        arrow.lineTo(at(21, 12))
        arrow.lineTo(at(17.5, 15.5))
        painter.drawPath(arrow)
        painter.end()
        return image

    for points in (16, 32, 128, 256, 512):
        render(points).save(str(iconset / f"icon_{points}x{points}.png"))
        render(points * 2).save(str(iconset / f"icon_{points}x{points}@2x.png"))
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(target)], check=True)


def build() -> None:
    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        sys.exit(f"PyInstaller is missing. Install it with:\n  {sys.executable} -m pip install pyinstaller")

    BUILD.mkdir(exist_ok=True)
    draw_icon(BUILD / "icon.icns")
    pyinstaller.run([
        str(ROOT / "packaging" / "claude_migrator.spec"),
        "--noconfirm",
        "--clean",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "pyinstaller"),
    ])
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(APP)], check=True)
    print(f"\nBuilt {APP}")


def install() -> None:
    """Copy the app into /Applications, replacing only an earlier copy of itself."""
    if INSTALLED.exists():
        with open(INSTALLED / "Contents" / "Info.plist", "rb") as handle:
            existing = plistlib.load(handle).get("CFBundleIdentifier")
        if existing != BUNDLE_ID:
            sys.exit(f"{INSTALLED} belongs to something else ({existing}); leaving it alone.")
        shutil.rmtree(INSTALLED)
    subprocess.run(["ditto", str(APP), str(INSTALLED)], check=True)
    print(f"Installed {INSTALLED}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--install", action="store_true", help="also copy the app into /Applications")
    args = parser.parse_args()
    build()
    if args.install:
        install()


if __name__ == "__main__":
    main()
