"""Builds Claude Manager.app; --install puts it in /Applications, --dmg makes
the drag-to-Applications disk image people download.

    .venv/bin/python packaging/build.py --install
    .venv/bin/python packaging/build.py --dmg

The app is self-contained (Python and Qt travel inside it) and universal: one
app for Apple Silicon and Intel Macs. It is signed ad hoc, not with an Apple
Developer ID, so a copy downloaded from the internet asks once to be allowed
in System Settings › Privacy & Security.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP = DIST / "Claude Manager.app"
DMG = DIST / "Claude-Manager.dmg"
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "claude_migrator" / "__init__.py").read_text()).group(1)
INSTALLED = Path("/Applications/Claude Manager.app")
BUNDLE_ID = "io.github.pokharnajay.claude-migrator"
ACCENT_TOP, ACCENT_BOTTOM = "#d9774f", "#b5573a"


def draw_icon(target: Path) -> None:
    """Two Claude windows, one behind the other, and an arrow moving one into the other."""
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
        gradient.setColorAt(0, QColor("#e3896a"))
        gradient.setColorAt(1, QColor("#a9462a"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(tile, 185, 185)
        shine = QLinearGradient(tile.topLeft(), QPointF(tile.left(), tile.center().y()))
        shine.setColorAt(0, QColor(255, 255, 255, 46))
        shine.setColorAt(1, QColor(255, 255, 255, 0))
        painter.setBrush(shine)
        painter.drawRoundedRect(tile, 185, 185)

        # Two Claude windows, one behind the other: the instances.
        back = QRectF(238, 250, 412, 336)
        front = QRectF(374, 438, 412, 336)
        painter.setBrush(QColor(255, 255, 255, 105))
        painter.drawRoundedRect(back, 64, 64)
        for spread, alpha in ((26, 14), (16, 18), (8, 24)):  # a soft shadow under the front one
            painter.setBrush(QColor(60, 16, 4, alpha))
            painter.drawRoundedRect(front.adjusted(-spread, -spread + 18, spread, spread + 18),
                                    64 + spread, 64 + spread)
        painter.setBrush(QColor("white"))
        painter.drawRoundedRect(front, 64, 64)

        # The arrow: moving one into the other.
        pen = QPen(QColor("#c45a39"), 46, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        y = front.center().y()
        arrow = QPainterPath(QPointF(front.left() + 104, y))
        arrow.lineTo(QPointF(front.right() - 104, y))
        arrow.moveTo(QPointF(front.right() - 178, y - 74))
        arrow.lineTo(QPointF(front.right() - 104, y))
        arrow.lineTo(QPointF(front.right() - 178, y + 74))
        painter.drawPath(arrow)
        painter.end()
        return image

    for points in (16, 32, 128, 256, 512):
        render(points).save(str(iconset / f"icon_{points}x{points}.png"))
        render(points * 2).save(str(iconset / f"icon_{points}x{points}@2x.png"))
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(target)], check=True)


def compile_launcher() -> Path:
    """The binary inside every Claude instance app, built once here so the
    packaged app needs no compiler to make instances."""
    source = ROOT / "claude_migrator" / "launcher" / "main.swift"
    target = source.with_name("claude-instance-launcher")
    sys.path.insert(0, str(ROOT))
    from claude_migrator.instances import MIN_MACOS

    # Both processors, so instances made on an Intel Mac work too.
    parts = []
    for arch in ("arm64", "x86_64"):
        part = BUILD / f"claude-instance-launcher-{arch}"
        subprocess.run(["swiftc", "-O", "-target", f"{arch}-apple-macos{MIN_MACOS}",
                        "-o", str(part), str(source)], check=True)
        parts.append(str(part))
    subprocess.run(["lipo", "-create", *parts, "-output", str(target)], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", str(target)], check=True)
    return target


def build() -> None:
    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        sys.exit(f"PyInstaller is missing. Install it with:\n  {sys.executable} -m pip install pyinstaller")

    BUILD.mkdir(exist_ok=True)
    draw_icon(BUILD / "icon.icns")
    compile_launcher()
    pyinstaller.run([
        str(ROOT / "packaging" / "claude_migrator.spec"),
        "--noconfirm",
        "--clean",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "pyinstaller"),
    ])
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(APP)], check=True)
    executable = APP / "Contents" / "MacOS" / "Claude Manager"
    archs = subprocess.run(["lipo", "-archs", str(executable)], capture_output=True, text=True).stdout.split()
    if sorted(archs) != ["arm64", "x86_64"]:
        sys.exit(f"Expected a universal app, got {archs}.")
    print(f"\nBuilt {APP} ({VERSION}, {' + '.join(archs)})")


def draw_dmg_background(folder: Path) -> Path:
    """The disk image window's backdrop: a hint and an arrow from the app to
    Applications. Drawn at 1x and 2x and joined, so it is sharp on Retina."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath, QPen

    app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841
    files = []
    for scale in (1, 2):
        image = QImage(DMG_SIZE[0] * scale, DMG_SIZE[1] * scale, QImage.Format_ARGB32_Premultiplied)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.scale(scale, scale)
        gradient = QLinearGradient(0, 0, 0, DMG_SIZE[1])
        gradient.setColorAt(0, QColor("#fbf8f6"))
        gradient.setColorAt(1, QColor("#efe8e3"))
        painter.fillRect(QRectF(0, 0, *DMG_SIZE), gradient)

        font = QFont("Helvetica Neue")
        font.setPixelSize(19)
        font.setWeight(QFont.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#2b2b2e"))
        painter.drawText(QRectF(0, 34, DMG_SIZE[0], 30), Qt.AlignHCenter, "Install Claude Manager")
        font.setPixelSize(13)
        font.setWeight(QFont.Normal)
        painter.setFont(font)
        painter.setPen(QColor("#6e6e73"))
        painter.drawText(QRectF(0, 64, DMG_SIZE[0], 24), Qt.AlignHCenter,
                         "Drag the app onto the Applications folder")

        y = DMG_ICON_Y
        left, right = DMG_APP_X + 84, DMG_APPS_X - 84
        pen = QPen(QColor("#c96442"), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        arrow = QPainterPath(QPointF(left, y))
        arrow.lineTo(QPointF(right, y))
        arrow.moveTo(QPointF(right - 16, y - 15))
        arrow.lineTo(QPointF(right, y))
        arrow.lineTo(QPointF(right - 16, y + 15))
        painter.drawPath(arrow)
        painter.end()
        path = folder / f"dmg-background{'@2x' if scale == 2 else ''}.png"
        image.save(str(path))
        files.append(path)
    joined = folder / "dmg-background.tiff"
    subprocess.run(["tiffutil", "-cathidpicheck", str(files[0]), str(files[1]), "-out", str(joined)],
                   check=True, capture_output=True)
    return joined


DMG_SIZE = (640, 400)
DMG_ICON_Y = 220
DMG_APP_X, DMG_APPS_X = 170, 470


def make_dmg() -> Path:
    """The disk image people download: the app beside a link to Applications,
    on a backdrop that says to drag one onto the other."""
    try:
        import dmgbuild
    except ImportError:
        sys.exit(f"dmgbuild is missing. Install it with:\n  {sys.executable} -m pip install dmgbuild")
    background = draw_dmg_background(BUILD)
    DMG.unlink(missing_ok=True)
    settings = {
        "format": "ULFO",  # lzfse: small, and opens on every macOS this app supports
        "filesystem": "APFS",
        "files": [str(APP)],
        "symlinks": {"Applications": "/Applications"},
        "icon": str(BUILD / "icon.icns"),
        "background": str(background),
        "window_rect": ((200, 140), DMG_SIZE),
        "default_view": "icon-view",
        "show_status_bar": False,
        "show_tab_view": False,
        "show_toolbar": False,
        "show_pathbar": False,
        "show_sidebar": False,
        "show_icon_preview": False,
        "icon_size": 112,
        "text_size": 13,
        "icon_locations": {APP.name: (DMG_APP_X, DMG_ICON_Y), "Applications": (DMG_APPS_X, DMG_ICON_Y)},
        "hide_extensions": [APP.name],
    }
    dmgbuild.build_dmg(str(DMG), "Claude Manager", settings=settings)
    digest = hashlib.sha256(DMG.read_bytes()).hexdigest()
    (DMG.parent / f"{DMG.name}.sha256").write_text(f"{digest}  {DMG.name}\n")
    print(f"Made {DMG} ({DMG.stat().st_size / 1e6:.1f} MB)\nSHA-256 {digest}")
    return DMG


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
    parser.add_argument("--dmg", action="store_true", help="also make dist/Claude-Manager.dmg")
    args = parser.parse_args()
    build()
    if args.dmg:
        make_dmg()
    if args.install:
        install()


if __name__ == "__main__":
    main()
