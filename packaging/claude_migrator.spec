# PyInstaller recipe for Claude Manager.app. Run packaging/build.py rather
# than this directly: it draws the icon and builds the launcher this refers to.

import re
from pathlib import Path

ROOT = Path(SPECPATH).parent
NAME = "Claude Manager"
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "claude_migrator" / "__init__.py").read_text()).group(1)

LAUNCHER = ROOT / "claude_migrator" / "launcher"

analysis = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    # The launcher copied into every Claude instance app (built by build.py),
    # and its source, kept beside it as a fallback.
    datas=[
        (str(LAUNCHER / "claude-instance-launcher"), "claude_migrator/launcher"),
        (str(LAUNCHER / "main.swift"), "claude_migrator/launcher"),
    ],
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name=NAME,
    console=False,
    # One app for Apple Silicon and Intel Macs: Python and Qt are both universal.
    target_arch="universal2",
)
collected = COLLECT(exe, analysis.binaries, analysis.datas, name=NAME)
app = BUNDLE(
    collected,
    name=f"{NAME}.app",
    icon=str(ROOT / "build" / "icon.icns"),
    bundle_identifier="io.github.pokharnajay.claude-migrator",
    info_plist={
        "CFBundleDisplayName": NAME,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        # The Qt inside needs macOS 13 or later.
        "LSMinimumSystemVersion": "13.0",
        "NSHumanReadableCopyright": "MIT License",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSHighResolutionCapable": True,
        # Shown by macOS the first time each of these is needed.
        "NSDownloadsFolderUsageDescription":
            "Claude Manager saves backups to Downloads and imports them from there.",
        "NSAppleEventsUsageDescription":
            "Claude Manager asks a Claude instance to quit before it backs up, imports or migrates.",
    },
)
