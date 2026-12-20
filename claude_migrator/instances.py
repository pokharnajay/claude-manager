"""Separate copies ("instances") of the Claude desktop app on this Mac.

Claude.app runs one copy per data folder. Started with
`--user-data-dir=<folder>`, a second copy keeps its own sign-in, chats and
settings in that folder, so it can be signed in to a different account while
the usual copy keeps running.

* The main instance is plain Claude.app, with its data in
  ~/Library/Application Support/Claude.
* Every other instance is a small launcher app in ~/Applications. Its
  Info.plist names the instance and its data folder, and its binary opens
  Claude.app with that folder (see launcher/main.swift). The launchers are the
  list: nothing else records which instances exist, so one made here shows up
  in Spotlight and the Dock, and one deleted in Finder is simply gone.

All copies share ~/.claude, since Claude Code reads it, not the desktop app.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from . import safety, storage
from .safety import SafetyError

CLAUDE_APP = Path("/Applications/Claude.app")
CLAUDE_EXECUTABLE = str(CLAUDE_APP / "Contents" / "MacOS" / "Claude")
CLAUDE_BUNDLE_ID = "com.anthropic.claudefordesktop"
NOT_INSTALLED = ("Claude isn't installed on this Mac. Get it from claude.ai/download, "
                 "then try again.")
_found_app: Path | None = None


def _is_claude(app: Path) -> bool:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as handle:
            return plistlib.load(handle).get("CFBundleIdentifier") == CLAUDE_BUNDLE_ID
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False


def claude_app() -> Path | None:
    """Where Claude.app is: /Applications, ~/Applications, or wherever
    Spotlight knows it by its bundle id. None if it is not installed."""
    global _found_app
    if _found_app is not None and _is_claude(_found_app):
        return _found_app
    candidates = [CLAUDE_APP, Path.home() / "Applications" / "Claude.app"]
    try:
        found = subprocess.run(
            ["mdfind", f"kMDItemCFBundleIdentifier == '{CLAUDE_BUNDLE_ID}'"],
            capture_output=True, text=True, timeout=5,
        ).stdout.splitlines()
        candidates += [Path(line) for line in found if line.endswith(".app")]
    except (OSError, subprocess.SubprocessError):
        pass
    _found_app = next((app for app in candidates if _is_claude(app)), None)
    return _found_app

LAUNCHERS = Path.home() / "Applications"
HOME = Path.home() / "Library" / "Application Support" / "Claude Instances"
ACCOUNTS_FILE = "accounts.json"

DATA_KEY = "ClaudeUserDataDir"
NAME_KEY = "ClaudeInstanceName"
BUNDLE_PREFIX = "local.claude-instances."
MAIN_NAME = "Claude"
MAX_NAME = 40
MIN_MACOS = "13.0"

HERE = Path(__file__).resolve().parent
LAUNCHER_SOURCE = HERE / "launcher" / "main.swift"
# Put there by packaging/build.py, so the packaged app needs no compiler.
LAUNCHER_PREBUILT = HERE / "launcher" / "claude-instance-launcher"

LSREGISTER = Path(
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)


@dataclass(frozen=True)
class Instance:
    name: str
    data_dir: Path
    launcher: Path | None = None  # None for the main instance

    @property
    def is_main(self) -> bool:
        return self.launcher is None

    @property
    def key(self) -> str:
        return os.path.normpath(str(self.data_dir))


# ---------------------------------------------------------------- discovery


def main_instance(app_support: Path = storage.APP_SUPPORT) -> Instance:
    return Instance(MAIN_NAME, app_support)


def _read_plist(path: Path) -> dict:
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except Exception:  # any app can sit in ~/Applications, with any kind of broken plist
        return {}
    return data if isinstance(data, dict) else {}


def discover(launchers: Path = LAUNCHERS, app_support: Path = storage.APP_SUPPORT) -> list[Instance]:
    """The main instance, then every instance launcher, by name.

    One row per data folder: a launcher copied in Finder, or put back from the
    Trash after a rename, opens the same instance, so only the first by name
    counts. Hidden apps (a launcher set aside mid-rename) never count."""
    main = main_instance(app_support)
    found = []
    if launchers.is_dir():
        for app in launchers.glob("*.app"):
            if app.name.startswith("."):
                continue
            info = _read_plist(app / "Contents" / "Info.plist")
            data = info.get(DATA_KEY)
            if isinstance(data, str) and data.startswith("/"):
                name = info.get(NAME_KEY) if isinstance(info.get(NAME_KEY), str) else app.stem
                found.append(Instance(name, Path(data), app))
    # The app whose file name is its own name wins over a "… copy".
    found.sort(key=lambda i: (i.name.casefold(), i.launcher.stem != i.name, i.launcher.name))
    seen = {main.key}
    others = []
    for instance in found:
        if instance.key not in seen:
            seen.add(instance.key)
            others.append(instance)
    return [main, *others]


# ------------------------------------------------------------------ running

_USER_DATA = re.compile(r"--user-data-dir=(.+?)(?=\s--|$)")
# Claude's main process, wherever Claude.app is installed. Its helpers sit
# under Contents/Frameworks, so they never match.
_CLAUDE_MAIN = re.compile(r"^/.*?/Claude\.app/Contents/MacOS/Claude(?=\s|$)")


def parse_processes(text: str, app_support: Path = storage.APP_SUPPORT) -> dict[str, int]:
    """Map instance key -> pid from `ps -o pid=,args=` output.

    Only Claude's main process counts: its helpers live under Frameworks/ and
    carry the same --user-data-dir, and the Claude Code binary is elsewhere.
    No --user-data-dir means the main instance.
    """
    running: dict[str, int] = {}
    for line in text.splitlines():
        pid_text, _, args = line.strip().partition(" ")
        args = args.strip()
        if not pid_text.isdigit():
            continue
        if not _CLAUDE_MAIN.match(args):
            continue
        match = _USER_DATA.search(args)
        folder = Path(match.group(1)).expanduser() if match else app_support
        running.setdefault(os.path.normpath(str(folder)), int(pid_text))
    return running


def running_instances(app_support: Path = storage.APP_SUPPORT) -> dict[str, int] | None:
    """Instance key -> pid of every copy running now; None if that could not
    be found out (never read as "nothing is running")."""
    try:
        result = subprocess.run(["ps", "-Aww", "-o", "pid=,args="], capture_output=True,
                                text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_processes(result.stdout, app_support) if result.returncode == 0 else None


def _app_kit(script: str, pid: int) -> str:
    """Run a few lines of AppKit against one process, by pid.

    Addressing the process rather than the app matters: every instance is the
    same Claude.app, so `tell application "Claude"` could reach any of them.
    """
    program = (
        "function run(argv) { ObjC.import('AppKit');"
        " var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(parseInt(argv[0]));"
        " if (!app || app.isNil()) { return 'gone'; } " + script + " }"
    )
    result = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", program, str(pid)], capture_output=True, text=True
    )
    return result.stdout.strip()


def activate(pid: int) -> None:
    _app_kit("app.unhide; app.activateWithOptions($.NSApplicationActivateAllWindows); return 'ok';", pid)


def request_quit(pid: int) -> None:
    """Ask one copy to quit, the same as ⌘Q — never a kill, so it saves first."""
    _app_kit("app.terminate; return 'ok';", pid)


def open_instance(instance: Instance, pid: int | None = None) -> None:
    """Bring a running copy forward, or start it. A SafetyError says why it
    could not start."""
    if pid:
        activate(pid)
        return
    app = claude_app()
    if app is None:
        raise SafetyError(NOT_INSTALLED)
    if instance.launcher is not None and instance.launcher.exists():
        command = ["open", str(instance.launcher)]
    elif instance.is_main:
        # -n: with another instance running, a plain `open` would only bring
        # that one forward instead of starting this.
        command = ["open", "-n", "-a", str(app)]
    else:
        command = ["open", "-n", "-a", str(app), "--args", f"--user-data-dir={instance.data_dir}"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return  # macOS is still starting it; the board picks it up when it runs
    if result.returncode != 0:
        raise SafetyError(f"macOS could not start {instance.name}.\n" + result.stderr.strip()[-300:])


# ----------------------------------------------------------------- creating


def check_name(name: str, existing: list[Instance], launchers: Path = LAUNCHERS,
               renaming: Path | None = None) -> str:
    """The cleaned-up name, or a SafetyError saying what is wrong with it.

    `renaming` is the launcher being renamed: on a Mac's case-insensitive disk
    it is the "existing app" a change of capitals only would collide with."""
    name = " ".join(name.split())
    if not name:
        raise SafetyError("Give the instance a name.")
    if len(name) > MAX_NAME:
        raise SafetyError(f"Keep the name to {MAX_NAME} characters.")
    if any(ch in name for ch in "/:\\") or name.startswith("."):
        raise SafetyError("A name cannot contain / : or \\, or start with a dot.")
    taken = {i.name.casefold() for i in existing} | {MAIN_NAME.casefold()}
    if name.casefold() in taken:
        raise SafetyError(f"There is already an instance called “{name}”.")
    wanted = launchers / f"{name}.app"
    if wanted.exists() and not (renaming is not None and _same_file(wanted, renaming)):
        raise SafetyError(f"~/Applications already has an app called “{name}”.")
    return name


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "instance"


def badge_text(name: str) -> str:
    """What goes on the icon's badge: a trailing number, or initials."""
    digits = re.search(r"(\d+)\s*$", name)
    if digits:
        return digits.group(1)[-2:]
    words = re.findall(r"[^\W_]+", name)
    if not words:
        return "?"
    letters = words[0][0] + (words[1][0] if len(words) > 1 else "")
    return letters.upper()


def swift_command(source: Path, output: Path) -> list[str]:
    """Compile for this Mac's processor and for macOS 13 on. Without a target,
    swiftc can stamp the binary with a newer macOS than the one running, and
    Launch Services then refuses to open the app (error -10825)."""
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    return ["swiftc", "-O", "-target", f"{arch}-apple-macos{MIN_MACOS}", "-o", str(output), str(source)]


def launcher_binary(cache: Path = HOME / "bin") -> Path:
    """The compiled launcher: the packaged one, or compiled once from source."""
    if LAUNCHER_PREBUILT.is_file():
        return LAUNCHER_PREBUILT
    recipe = LAUNCHER_SOURCE.read_bytes() + " ".join(swift_command(Path("s"), Path("o"))).encode()
    digest = hashlib.sha256(recipe).hexdigest()[:12]
    target = cache / f"claude-instance-launcher-{digest}"
    if target.is_file():
        return target
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as work:
        built = Path(work) / "launcher"
        result = subprocess.run(swift_command(LAUNCHER_SOURCE, built), capture_output=True, text=True)
        if result.returncode != 0:
            raise SafetyError(
                "Could not build the instance launcher. Install Apple's command line tools "
                "(xcode-select --install) and try again.\n" + result.stderr.strip()[-400:]
            )
        os.replace(built, target)
    return target


def base_icon_png(target: Path) -> Path | None:
    """Claude's own icon as a 1024px PNG, or None if it cannot be read."""
    app = claude_app()
    icon = app / "Contents" / "Resources" / "electron.icns" if app else None
    if icon is None or not icon.is_file():
        return None
    result = subprocess.run(
        ["sips", "-s", "format", "png", "-z", "1024", "1024", str(icon), "--out", str(target)],
        capture_output=True,
    )
    return target if result.returncode == 0 and target.is_file() else None


def iconset_to_icns(pngs: dict[str, Path], target: Path) -> None:
    """Turn `{"icon_16x16.png": path, …}` into an .icns file."""
    with tempfile.TemporaryDirectory() as work:
        iconset = Path(work) / "icon.iconset"
        iconset.mkdir()
        for name, path in pngs.items():
            shutil.copy2(path, iconset / name)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(target)], check=True,
                       capture_output=True)


def write_launcher(name: str, data_dir: Path, launchers: Path, binary: Path,
                   icon: Path | None = None) -> Instance:
    """Build `<name>.app` in `launchers`, beside it first and then moved into
    place, so a half-made app never appears."""
    launchers.mkdir(parents=True, exist_ok=True)
    final = launchers / f"{name}.app"
    if final.exists():
        raise SafetyError(f"~/Applications already has an app called “{name}”.")
    work = Path(tempfile.mkdtemp(prefix=".claude-instance-", dir=launchers))
    try:
        app = work / f"{name}.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "Resources").mkdir()
        executable = app / "Contents" / "MacOS" / "launcher"
        shutil.copy2(binary, executable)
        executable.chmod(0o755)
        info = {
            "CFBundleName": name,
            "CFBundleDisplayName": name,
            "CFBundleExecutable": "launcher",
            "CFBundleIdentifier": BUNDLE_PREFIX + slug(name),
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0",
            "CFBundleVersion": "1",
            "LSMinimumSystemVersion": MIN_MACOS,
            # Its window is Claude's, so the launcher itself never needs a Dock
            # tile of its own while it runs (it can still be kept in the Dock).
            "LSUIElement": True,
            NAME_KEY: name,
            DATA_KEY: str(data_dir),
            "ClaudeAppPath": str(claude_app() or CLAUDE_APP),
        }
        if icon is not None and icon.is_file():
            shutil.copy2(icon, app / "Contents" / "Resources" / "AppIcon.icns")
            info["CFBundleIconFile"] = "AppIcon"
        with open(app / "Contents" / "Info.plist", "wb") as handle:
            plistlib.dump(info, handle)
        subprocess.run(["codesign", "--force", "--sign", "-", str(app)], capture_output=True)
        os.rename(app, final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if LSREGISTER.exists():
        subprocess.run([str(LSREGISTER), "-f", str(final)], capture_output=True)
    return Instance(name, data_dir, final)


def new_data_dir(name: str, home: Path = HOME) -> Path:
    folder = home / slug(name)
    number = 2
    while folder.exists():
        folder = home / f"{slug(name)}-{number}"
        number += 1
    return folder


def create_instance(name: str, existing: list[Instance], launchers: Path = LAUNCHERS,
                    home: Path = HOME, icon: Path | None = None,
                    binary: Path | None = None) -> Instance:
    name = check_name(name, existing, launchers)
    data_dir = new_data_dir(name, home)
    data_dir.mkdir(parents=True)
    try:
        return write_launcher(name, data_dir, launchers, binary or launcher_binary(home / "bin"), icon)
    except BaseException:
        # Only remove the folder made just now, and only while it is still empty.
        try:
            data_dir.rmdir()
        except OSError:
            pass
        raise


# ----------------------------------------------------------------- renaming


TRASH = Path.home() / ".Trash"


def check_rename(instance: Instance, name: str, existing: list[Instance]) -> str:
    """The cleaned-up new name for `instance`, or a SafetyError."""
    if instance.is_main or instance.launcher is None:
        raise SafetyError("The main Claude app keeps its name. Only instances made here can be renamed.")
    others = [i for i in existing if i.key != instance.key]
    return check_name(name, others, instance.launcher.parent, renaming=instance.launcher)


def _to_trash(path: Path, name: str, trash: Path = TRASH) -> None:
    """Move to the Trash, not delete, so a mistake can still be put back."""
    trash.mkdir(exist_ok=True)
    stem, suffix = os.path.splitext(name)
    target, number = trash / name, 2
    while target.exists():
        target = trash / f"{stem} {number}{suffix}"
        number += 1
    shutil.move(str(path), str(target))


def clean_leftovers(launchers: Path = LAUNCHERS, work: Path | None = None,
                    trash: Path = TRASH) -> None:
    """Tidy what an app killed mid-job (crash, force quit, power cut) left
    behind. Runs at start, when the app lock says no job of ours is running.

    * a half-made launcher (`.claude-instance-*` folder): removed;
    * a launcher set aside by a rename: put back if no launcher opens its data
      folder now, otherwise to the Trash;
    * working folders of a migration: removed (copies only; the accounts
      themselves were never changed through them)."""
    if launchers.is_dir():
        for entry in launchers.glob(".claude-instance-*"):
            try:
                if entry.name.startswith(".claude-instance-renaming-") and entry.suffix == ".app":
                    info = _read_plist(entry / "Contents" / "Info.plist")
                    data, name = info.get(DATA_KEY), info.get(NAME_KEY)
                    taken = {i.key for i in discover(launchers)}
                    home = launchers / f"{name}.app" if isinstance(name, str) else None
                    if (isinstance(data, str) and os.path.normpath(data) not in taken
                            and home is not None and not home.exists()):
                        os.rename(entry, home)
                    else:
                        _to_trash(entry, entry.name.split("-", 4)[-1], trash)
                elif entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue
    if work is not None and work.is_dir():
        for entry in work.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)


def rename_instance(instance: Instance, name: str, existing: list[Instance], binary: Path,
                    icon: Path | None = None, trash: Path = TRASH) -> Instance:
    """Give an instance a new name: a new launcher under that name (with its
    badge), the old one to the Trash. Its data folder, and so its account and
    chats, stay exactly where they are, and a running copy keeps running."""
    name = check_rename(instance, name, existing)
    if name == instance.name:
        return instance
    old = instance.launcher
    assert old is not None  # check_rename refused the main instance
    aside = old.parent / f".claude-instance-renaming-{os.getpid()}-{slug(instance.name)}.app"
    os.rename(old, aside)
    try:
        made = write_launcher(name, instance.data_dir, old.parent, binary, icon)
    except BaseException:
        os.rename(aside, old)
        raise
    try:
        _to_trash(aside, f"{instance.name}.app", trash)
    except OSError:
        shutil.rmtree(aside, ignore_errors=True)  # only the old launcher; no data lives in it
    return made


# ----------------------------------------------------------------- accounts


def load_accounts(home: Path = HOME) -> dict[str, dict]:
    """What has been learned or typed about each account, by UUID.

    A fresh instance often has no e-mail on disk yet, and once Claude compacts
    its storage an e-mail that was there can become hard to find again, so
    every e-mail seen is remembered here, beside names typed by hand.
    """
    try:
        data = json.loads((home / ACCOUNTS_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


_accounts_lock = threading.Lock()


def remember_account(uuid: str, home: Path = HOME, **fields: str | None) -> None:
    with _accounts_lock:  # the background scan and the window both write here
        _remember_account(uuid, home, fields)


def _remember_account(uuid: str, home: Path, fields: dict) -> None:
    accounts = load_accounts(home)
    entry = dict(accounts.get(uuid, {}))
    changed = False
    for key, value in fields.items():
        if value and entry.get(key) != value:
            entry[key] = value
            changed = True
    if changed:
        accounts[uuid] = entry
        home.mkdir(parents=True, exist_ok=True)
        safety.write_atomic(home / ACCOUNTS_FILE, json.dumps(accounts, indent=2, sort_keys=True))


def account_text(uuid: str | None, email: str | None, saved: dict) -> tuple[str, bool]:
    """(what to show for the signed-in account, whether it is a real name)."""
    if uuid is None:
        return "Not signed in", True
    known = email or saved.get("email") or saved.get("label") or saved.get("name")
    if known:
        return known, True
    return f"Account {uuid.split('-')[0]}", False
