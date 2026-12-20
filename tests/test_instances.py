"""Instances: finding them, telling which run, making new ones, naming accounts."""

from __future__ import annotations

import plistlib
import shutil
from pathlib import Path

import pytest

from claude_migrator import instances
from claude_migrator.instances import Instance
from claude_migrator.safety import SafetyError

EXE = instances.CLAUDE_EXECUTABLE


@pytest.fixture(autouse=True)
def no_launch_services(monkeypatch, tmp_path) -> None:
    """Test launchers must not be registered with the real Launch Services."""
    monkeypatch.setattr(instances, "LSREGISTER", tmp_path / "no-lsregister")


def make_launcher(folder: Path, name: str, data_dir: Path, marked: bool = True) -> Path:
    app = folder / f"{name}.app"
    (app / "Contents").mkdir(parents=True)
    info = {"CFBundleName": name}
    if marked:
        info |= {instances.NAME_KEY: name, instances.DATA_KEY: str(data_dir)}
    with open(app / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump(info, handle)
    return app


# ------------------------------------------------------------------ discovery


def test_the_main_instance_is_always_first(tmp_path) -> None:
    found = instances.discover(tmp_path / "none", tmp_path / "Claude")
    assert [i.name for i in found] == ["Claude"]
    assert found[0].is_main


def test_launchers_in_applications_are_the_other_instances(tmp_path) -> None:
    apps = tmp_path / "Applications"
    make_launcher(apps, "Work", tmp_path / "work")
    make_launcher(apps, "alpha", tmp_path / "alpha")
    make_launcher(apps, "Some Other App", tmp_path / "x", marked=False)
    broken = apps / "Broken.app" / "Contents"
    broken.mkdir(parents=True)
    (broken / "Info.plist").write_text("<?xml version='1.0'?><plist><dict><key>a</key>\x01</dict>")
    found = instances.discover(apps, tmp_path / "Claude")
    assert [i.name for i in found] == ["Claude", "alpha", "Work"]
    assert found[2].data_dir == tmp_path / "work"
    assert found[2].launcher == apps / "Work.app"


# -------------------------------------------------------------------- running


def test_running_copies_are_told_apart_by_their_data_folder(tmp_path) -> None:
    main = tmp_path / "Claude"
    ps = "\n".join([
        f"  101 {EXE}",
        f"  202 {EXE} --user-data-dir=/Users/me/Library/Application Support/Claude 2",
        f"  303 {EXE} --user-data-dir=/Users/me/Work Data --startup",
        # Helpers carry the same flag but are not the app itself.
        f"  404 /Applications/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/"
        f"Claude Helper --type=renderer --user-data-dir=/Users/me/Work Data",
        "  505 /usr/bin/claude --resume",
        "garbage line",
    ])
    running = instances.parse_processes(ps, main)
    assert running == {
        str(main): 101,
        "/Users/me/Library/Application Support/Claude 2": 202,
        "/Users/me/Work Data": 303,
    }


def test_claude_is_found_wherever_it_is_installed(tmp_path) -> None:
    main = tmp_path / "Claude"
    elsewhere = "/Users/me/My Apps/Claude.app/Contents/MacOS/Claude"
    ps = "\n".join([
        f"  111 {elsewhere}",
        f"  222 {elsewhere} --user-data-dir=/Users/me/Work",
        "  333 /Users/me/My Apps/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/"
        "Claude Helper --user-data-dir=/Users/me/Work",
        "  444 /Users/me/Claude.app/Contents/MacOS/Claude Code --x",
        "  555 /bin/zsh -c /Applications/Claude.app/Contents/MacOS/Claude",
    ])
    assert instances.parse_processes(ps, main) == {str(main): 111, "/Users/me/Work": 222}


def test_starting_without_claude_says_so(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(instances, "claude_app", lambda: None)
    with pytest.raises(SafetyError, match="isn't installed"):
        instances.open_instance(Instance("Work", tmp_path / "w"))


def test_claude_app_is_recognised_by_its_bundle_id(tmp_path) -> None:
    app = tmp_path / "Claude.app"
    (app / "Contents").mkdir(parents=True)
    with open(app / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleIdentifier": "com.anthropic.claudefordesktop"}, handle)
    assert instances._is_claude(app)
    with open(app / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleIdentifier": "com.example.other"}, handle)
    assert not instances._is_claude(app)
    assert not instances._is_claude(tmp_path / "Missing.app")


def test_nothing_running_means_an_empty_map(tmp_path) -> None:
    assert instances.parse_processes("", tmp_path) == {}


# ------------------------------------------------------------------- creating


def test_names_are_checked(tmp_path) -> None:
    existing = [Instance("Claude", tmp_path / "Claude"), Instance("Work", tmp_path / "w", tmp_path / "Work.app")]
    assert instances.check_name("  Side   project ", existing, tmp_path) == "Side project"
    for bad in ("", "   ", "work", "claude", "a/b", "x:y", ".hidden", "n" * 41):
        with pytest.raises(SafetyError):
            instances.check_name(bad, existing, tmp_path)


def test_a_name_already_used_by_an_app_is_refused(tmp_path) -> None:
    (tmp_path / "Notes.app").mkdir()
    with pytest.raises(SafetyError):
        instances.check_name("Notes", [], tmp_path)


def test_badges_use_a_trailing_number_or_initials() -> None:
    assert instances.badge_text("Claude 2") == "2"
    assert instances.badge_text("Client 12") == "12"
    assert instances.badge_text("Work") == "W"
    assert instances.badge_text("side project") == "SP"
    assert instances.badge_text("!!!") == "?"


def test_new_data_folders_never_reuse_an_existing_one(tmp_path) -> None:
    (tmp_path / "work").mkdir()
    assert instances.new_data_dir("Work", tmp_path) == tmp_path / "work-2"


def test_creating_an_instance_makes_a_launcher_it_can_be_found_by(tmp_path) -> None:
    apps, home = tmp_path / "Applications", tmp_path / "Instances"
    binary = tmp_path / "launcher-bin"
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    made = instances.create_instance("Dev Account", [], apps, home, binary=binary)

    assert made.launcher == apps / "Dev Account.app"
    assert made.data_dir == home / "dev-account" and made.data_dir.is_dir()
    with open(made.launcher / "Contents" / "Info.plist", "rb") as handle:
        info = plistlib.load(handle)
    assert info[instances.DATA_KEY] == str(made.data_dir)
    assert info["CFBundleIdentifier"] == "local.claude-instances.dev-account"
    assert info["LSUIElement"] is True
    assert (made.launcher / "Contents" / "MacOS" / "launcher").stat().st_mode & 0o111
    # No half-made bundle is left behind.
    assert [p.name for p in apps.iterdir()] == ["Dev Account.app"]

    found = instances.discover(apps, tmp_path / "Claude")
    assert [i.name for i in found] == ["Claude", "Dev Account"]


def test_a_failed_launcher_leaves_no_empty_data_folder(tmp_path) -> None:
    apps, home = tmp_path / "Applications", tmp_path / "Instances"
    with pytest.raises(OSError):
        instances.create_instance("Broken", [], apps, home, binary=tmp_path / "missing")
    assert not (home / "broken").exists()
    assert not any(apps.iterdir())


# ------------------------------------------------------------------- accounts


def test_accounts_seen_or_named_are_remembered(tmp_path) -> None:
    uuid = "11111111-1111-4111-8111-111111111111"
    assert instances.load_accounts(tmp_path) == {}
    instances.remember_account(uuid, tmp_path, email="me@example.org")
    instances.remember_account(uuid, tmp_path, label="Work", name=None)
    assert instances.load_accounts(tmp_path) == {uuid: {"email": "me@example.org", "label": "Work"}}


def test_an_unreadable_accounts_file_is_treated_as_empty(tmp_path) -> None:
    (tmp_path / instances.ACCOUNTS_FILE).write_text("{not json")
    assert instances.load_accounts(tmp_path) == {}


def test_what_is_shown_for_an_account() -> None:
    uuid = "1f2e3d4c-5b6a-4789-8abc-def012345678"
    assert instances.account_text(None, None, {}) == ("Not signed in", True)
    assert instances.account_text(uuid, "a@b.co", {}) == ("a@b.co", True)
    assert instances.account_text(uuid, None, {"label": "Dev"}) == ("Dev", True)
    assert instances.account_text(uuid, None, {}) == ("Account 1f2e3d4c", False)


# ------------------------------------------------------------------- renaming


def _made(tmp_path, name: str = "Claude 2") -> tuple[Instance, Path, Path]:
    apps, home = tmp_path / "Applications", tmp_path / "Instances"
    binary = tmp_path / "launcher-bin"
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    return instances.create_instance(name, [], apps, home, binary=binary), binary, tmp_path / "Trash"


def test_renaming_keeps_the_data_folder_and_trashes_the_old_app(tmp_path) -> None:
    made, binary, trash = _made(tmp_path)
    (made.data_dir / "config.json").write_text("{}")
    renamed = instances.rename_instance(made, "  Work   Account ", [made], binary, trash=trash)

    assert renamed.name == "Work Account"
    assert renamed.launcher == made.launcher.parent / "Work Account.app"
    assert renamed.data_dir == made.data_dir and (made.data_dir / "config.json").exists()
    with open(renamed.launcher / "Contents" / "Info.plist", "rb") as handle:
        info = plistlib.load(handle)
    assert info[instances.NAME_KEY] == "Work Account"
    assert info[instances.DATA_KEY] == str(made.data_dir)
    assert info["CFBundleIdentifier"] == "local.claude-instances.work-account"
    assert [p.name for p in made.launcher.parent.iterdir()] == ["Work Account.app"]
    assert [p.name for p in trash.iterdir()] == ["Claude 2.app"]
    found = instances.discover(made.launcher.parent, tmp_path / "Claude")
    assert [i.name for i in found] == ["Claude", "Work Account"]


def test_a_change_of_capitals_only_is_a_rename(tmp_path) -> None:
    made, binary, trash = _made(tmp_path, "work")
    renamed = instances.rename_instance(made, "Work", [made], binary, trash=trash)
    assert renamed.name == "Work"
    assert [p.name for p in made.launcher.parent.iterdir()] == ["Work.app"]


def test_renames_that_are_refused(tmp_path) -> None:
    made, binary, trash = _made(tmp_path)
    other = Instance("Other", tmp_path / "other", made.launcher.parent / "Other.app")
    with pytest.raises(SafetyError, match="already"):
        instances.rename_instance(made, "other", [made, other], binary, trash=trash)
    with pytest.raises(SafetyError, match="already"):
        instances.rename_instance(made, "Claude", [made], binary, trash=trash)
    with pytest.raises(SafetyError, match="keeps its name"):
        instances.check_rename(instances.main_instance(tmp_path / "Claude"), "Mine", [])
    assert made.launcher.exists() and not trash.exists()


def test_a_failed_rename_puts_the_old_app_back(tmp_path) -> None:
    made, _, trash = _made(tmp_path)
    with pytest.raises(OSError):
        instances.rename_instance(made, "New", [made], tmp_path / "missing", trash=trash)
    assert [p.name for p in made.launcher.parent.iterdir()] == ["Claude 2.app"]
    assert not trash.exists()


def test_the_same_name_changes_nothing(tmp_path) -> None:
    made, binary, trash = _made(tmp_path)
    assert instances.rename_instance(made, "Claude 2", [made], binary, trash=trash) == made
    assert not trash.exists()


def test_one_row_per_data_folder_and_no_hidden_apps(tmp_path) -> None:
    launchers, data = tmp_path / "Applications", tmp_path / "data"
    binary = tmp_path / "launcher"
    binary.write_bytes(b"#!/bin/sh\n")
    instances.write_launcher("Work", data / "work", launchers, binary)
    shutil.copytree(launchers / "Work.app", launchers / "Work copy.app")  # duplicated in Finder
    shutil.copytree(launchers / "Work.app", launchers / ".claude-instance-renaming-1-work.app")
    instances.write_launcher("Main twin", tmp_path / "support", launchers, binary)
    found = instances.discover(launchers, tmp_path / "support")
    assert [(i.name, i.launcher.name if i.launcher else None) for i in found] == [
        ("Claude", None), ("Work", "Work.app"),
    ]


def test_a_failed_process_check_is_not_read_as_nothing_running(monkeypatch) -> None:
    def broken(*_a, **_k):
        raise OSError("no ps")
    monkeypatch.setattr(instances.subprocess, "run", broken)
    assert instances.running_instances() is None


def test_leftovers_of_a_killed_job_are_tidied(tmp_path) -> None:
    launchers, trash, work = tmp_path / "Applications", tmp_path / "Trash", tmp_path / "transfers"
    binary = tmp_path / "launcher"
    binary.write_bytes(b"#!/bin/sh\n")
    half = launchers / ".claude-instance-abc123"
    (half / "Work.app").mkdir(parents=True)
    # A rename cut off after the old launcher was set aside and before the new one was made.
    made = instances.write_launcher("Side", tmp_path / "side", launchers, binary)
    stashed = launchers / ".claude-instance-renaming-1-side.app"
    made.launcher.rename(stashed)
    (work / "claude-transfer-1" / "account").mkdir(parents=True)
    instances.clean_leftovers(launchers, work, trash)
    assert not half.exists()
    assert (launchers / "Side.app").exists() and not stashed.exists()
    assert not any(work.iterdir())
    # Set aside again, but a launcher for that folder exists now: it goes to the Trash.
    shutil.copytree(launchers / "Side.app", stashed)
    instances.clean_leftovers(launchers, work, trash)
    assert not stashed.exists() and any(trash.iterdir())
