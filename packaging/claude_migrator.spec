# PyInstaller recipe for Claude Migrator.app. Run packaging/build.py rather
# than this directly: it draws the icon this refers to first.

from pathlib import Path

ROOT = Path(SPECPATH).parent
NAME = "Claude Migrator"

analysis = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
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
)
collected = COLLECT(exe, analysis.binaries, analysis.datas, name=NAME)
app = BUNDLE(
    collected,
    name=f"{NAME}.app",
    icon=str(ROOT / "build" / "icon.icns"),
    bundle_identifier="io.github.pokharnajay.claude-migrator",
    info_plist={
        "CFBundleDisplayName": NAME,
        "CFBundleShortVersionString": "2.0",
        "LSMinimumSystemVersion": "11.0",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSHighResolutionCapable": True,
        # Shown by macOS the first time each of these is needed.
        "NSDownloadsFolderUsageDescription":
            "Claude Migrator saves backups to Downloads and imports them from there.",
        "NSAppleEventsUsageDescription":
            "Claude Migrator asks Claude to quit before it backs up or imports.",
    },
)
