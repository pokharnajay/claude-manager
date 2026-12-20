"""The guarantees the tool rests on: never clobber, never escape, never tear."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from claude_migrator import safety
from claude_migrator.safety import SafetyError


# ------------------------------------------------------------------ placing


def test_a_missing_file_is_added(tmp_path: Path) -> None:
    src = tmp_path / "a.json"
    src.write_text("payload")
    assert safety.place_file(src, tmp_path / "out" / "a.json", replace=False) is True
    assert (tmp_path / "out" / "a.json").read_text() == "payload"


def test_adding_never_touches_a_file_that_appeared_meanwhile(tmp_path: Path) -> None:
    src = tmp_path / "a.json"
    src.write_text("new")
    dst = tmp_path / "a-copy.json"
    dst.write_text("PRECIOUS")

    assert safety.place_file(src, dst, replace=False) is False
    assert dst.read_text() == "PRECIOUS"


def test_replacing_swaps_the_contents(tmp_path: Path) -> None:
    src = tmp_path / "a.json"
    src.write_text("newer")
    dst = tmp_path / "b.json"
    dst.write_text("older")
    assert safety.place_file(src, dst, replace=True) is True
    assert dst.read_text() == "newer"


def test_placing_keeps_the_modification_time(tmp_path: Path) -> None:
    """Import compares modification times, so a copy must not look newer than it is."""
    src = tmp_path / "a.json"
    src.write_text("x")
    os.utime(src, (1_700_000_000, 1_700_000_000))
    safety.place_file(src, tmp_path / "b.json", replace=False)
    assert int((tmp_path / "b.json").stat().st_mtime) == 1_700_000_000


def test_a_failed_copy_leaves_the_original_and_no_partial_file(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "a.json"
    src.write_text("payload")
    dst = tmp_path / "b.json"
    dst.write_text("original")

    def boom(*args, **kwargs):
        raise OSError("disk died mid-copy")

    monkeypatch.setattr(safety.shutil, "copyfileobj", boom)
    with pytest.raises(OSError):
        safety.place_file(src, dst, replace=True)
    assert dst.read_text() == "original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.json", "b.json"]


def test_placing_leaves_no_temp_file_behind(tmp_path: Path) -> None:
    src = tmp_path / "a.json"
    src.write_text("x")
    (tmp_path / "out").mkdir()
    safety.place_file(src, tmp_path / "out" / "a.json", replace=False)
    safety.place_file(src, tmp_path / "out" / "a.json", replace=True)
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["a.json"]


# -------------------------------------------------------------- atomic write


def test_atomic_write_replaces_content(tmp_path: Path) -> None:
    target = tmp_path / "idx"
    target.write_text("old")
    safety.write_atomic(target, "new")
    assert target.read_text() == "new"


def test_atomic_write_leaves_no_temp_file_behind(tmp_path: Path) -> None:
    safety.write_atomic(tmp_path / "idx", "data")
    assert [p.name for p in tmp_path.iterdir()] == ["idx"]


def test_atomic_write_keeps_the_old_file_when_it_fails(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "idx"
    target.write_text("original")
    monkeypatch.setattr(safety.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("nope")))
    with pytest.raises(OSError):
        safety.write_atomic(target, "replacement")
    assert target.read_text() == "original"
    assert [p.name for p in tmp_path.iterdir()] == ["idx"]


# ---------------------------------------------------------------- containment


def test_a_path_inside_the_root_is_contained(tmp_path: Path) -> None:
    assert safety.is_contained(tmp_path / "a" / "b", tmp_path)


def test_a_parent_escape_is_not_contained(tmp_path: Path) -> None:
    assert not safety.is_contained(tmp_path / ".." / "elsewhere", tmp_path)


def test_a_symlink_pointing_outside_is_not_contained(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    link = root / "local_evil.json"
    link.symlink_to(outside)
    assert not safety.is_contained(link, root)


def test_require_contained_raises_for_an_escape(tmp_path: Path) -> None:
    with pytest.raises(SafetyError, match="resolves outside"):
        safety.require_contained(tmp_path.parent / "x", tmp_path, "entry")


# --------------------------------------------------------------------- space


def test_space_check_passes_for_a_small_copy(tmp_path: Path) -> None:
    safety.require_free_space(tmp_path, 1024)


def test_space_check_refuses_an_impossible_copy(tmp_path: Path) -> None:
    with pytest.raises(SafetyError, match="Not enough free space"):
        safety.require_free_space(tmp_path, 2**60)


def test_space_check_works_for_a_directory_not_yet_created(tmp_path: Path) -> None:
    safety.require_free_space(tmp_path / "does" / "not" / "exist", 1024)


# ---------------------------------------------------------------------- lock


def test_lock_blocks_a_second_holder(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    with safety.SingleInstance(lock):
        with pytest.raises(SafetyError, match="already running"):
            safety.SingleInstance(lock).__enter__()


def test_lock_is_released_on_exit(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    with safety.SingleInstance(lock):
        pass
    with safety.SingleInstance(lock):
        pass  # acquiring twice in sequence must work


def test_a_lock_left_by_a_dead_process_is_reclaimed(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    lock.write_text("999999")  # a pid that cannot be running
    with safety.SingleInstance(lock):
        assert lock.read_text() == str(os.getpid())


def test_a_leftover_lock_file_never_blocks_a_start(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    lock.write_text(str(os.getppid()))  # a live process, but one holding no lock
    with safety.SingleInstance(lock):
        assert lock.read_text() == str(os.getpid())
