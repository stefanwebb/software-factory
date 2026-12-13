"""gate.keep_report: which JUnit reports the gate keeps in the round folder, and why it refuses the rest."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from software_factory import gate
from software_factory.gate import REPORT_MAX_BYTES, keep_report, report_snapshot

REL = "reports/junit.xml"
XML = b'<testsuite><testcase classname="t" name="a"/></testsuite>'


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    worktree, round_dir = tmp_path / "wt", tmp_path / "round-1"
    (worktree / "reports").mkdir(parents=True)
    round_dir.mkdir()
    return worktree, round_dir


def run(worktree: Path, round_dir: Path, write=None, rel: str = REL) -> tuple[str, Path]:
    """Snapshot, 'run the checks' (call write), then keep_report into checks-report.xml."""
    dest = round_dir / "checks-report.xml"
    before, start = report_snapshot(worktree / rel), time.time()
    if write:
        write()
    return keep_report(worktree, rel, dest, before, start), dest


def test_fresh_report_is_kept(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(XML))
    assert line == "Test report: kept reports/junit.xml as checks-report.xml"
    assert dest.read_bytes() == XML


def test_rewritten_report_is_kept(dirs):
    worktree, round_dir = dirs
    (worktree / REL).write_bytes(b"old")
    old = time.time() - 100
    os.utime(worktree / REL, (old, old))
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(XML))
    assert line.startswith("Test report: kept") and dest.read_bytes() == XML


def test_missing_report(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir)
    assert line == "Test report: none kept: reports/junit.xml not found"
    assert not dest.exists()


def test_untouched_report_is_stale(dirs):
    worktree, round_dir = dirs
    (worktree / REL).write_bytes(XML)  # committed, or left from an earlier run, within this second
    line, dest = run(worktree, round_dir)
    assert line == "Test report: none kept: reports/junit.xml wasn't written by this run"
    assert not dest.exists()


def test_old_mtime_is_stale(dirs):
    worktree, round_dir = dirs

    def write() -> None:
        (worktree / REL).write_bytes(XML)
        os.utime(worktree / REL, (1_000_000_000, 1_000_000_000))

    line, dest = run(worktree, round_dir, write)
    assert line == "Test report: none kept: reports/junit.xml wasn't written by this run"
    assert not dest.exists()


def test_symlink_out_of_the_worktree(dirs, tmp_path):
    worktree, round_dir = dirs
    secret = tmp_path / "secret.xml"
    secret.write_bytes(XML)
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).symlink_to(secret))
    assert line == "Test report: none kept: reports/junit.xml is outside the worktree"
    assert not dest.exists()


def test_symlink_inside_the_worktree(dirs):
    worktree, round_dir = dirs
    (worktree / "real.xml").write_bytes(XML)
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).symlink_to(worktree / "real.xml"))
    assert line == "Test report: none kept: reports/junit.xml isn't a regular file"
    assert not dest.exists()


def test_symlinked_directory_out_of_the_worktree(dirs, tmp_path):
    worktree, round_dir = dirs
    outside = tmp_path / "outside"
    outside.mkdir()
    (worktree / "reports").rmdir()
    (worktree / "reports").symlink_to(outside)
    line, dest = run(worktree, round_dir, lambda: (outside / "junit.xml").write_bytes(XML))
    assert line == "Test report: none kept: reports/junit.xml is outside the worktree"
    assert not dest.exists()


def test_folder_swapped_for_a_symlink_after_the_realpath_check(dirs, tmp_path, monkeypatch):
    """A process left behind by checks.sh swaps reports/ for a symlink between the realpath check and the read."""
    worktree, round_dir = dirs
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "junit.xml").write_bytes(b"host secret")
    (worktree / "reports").rmdir()
    (worktree / "reports").symlink_to(outside)
    monkeypatch.setattr(gate.os.path, "realpath", lambda p: os.path.abspath(p))  # what it said before the swap
    line, dest = run(worktree, round_dir, lambda: (outside / "junit.xml").write_bytes(XML))
    assert line == "Test report: none kept: reports/junit.xml isn't a regular file"
    assert not dest.exists()


def test_report_under_a_file_is_refused(dirs):
    worktree, round_dir = dirs
    (worktree / "reports").rmdir()
    line, dest = run(worktree, round_dir, lambda: (worktree / "reports").write_bytes(XML))
    assert line == "Test report: none kept: reports/junit.xml isn't a regular file"
    assert not dest.exists()


def test_directory_is_not_a_regular_file(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).mkdir())
    assert line == "Test report: none kept: reports/junit.xml isn't a regular file"


def test_fifo_does_not_hang(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir, lambda: os.mkfifo(worktree / REL))
    assert line == "Test report: none kept: reports/junit.xml isn't a regular file"
    assert not dest.exists()


def test_oversized_report(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(b"x" * (REPORT_MAX_BYTES + 1)))
    assert line == "Test report: none kept: reports/junit.xml is larger than 5 MiB"
    assert not dest.exists()


def test_report_exactly_at_the_cap_is_kept(dirs):
    worktree, round_dir = dirs
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(b"x" * REPORT_MAX_BYTES))
    assert line.startswith("Test report: kept") and dest.stat().st_size == REPORT_MAX_BYTES


def test_earlier_report_in_the_round_folder_is_removed(dirs):
    worktree, round_dir = dirs
    (round_dir / "checks-report.xml").write_bytes(b"from an earlier gate run")
    line, dest = run(worktree, round_dir)
    assert line.startswith("Test report: none kept:")
    assert not dest.exists()


def test_exceptions_do_not_propagate(dirs, monkeypatch):
    worktree, round_dir = dirs

    def boom(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(gate.os, "open", boom)
    line, dest = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(XML))
    assert line == "Test report: none kept: reports/junit.xml couldn't be read (denied)"
    assert not dest.exists()


def test_failed_copy_does_not_propagate(dirs):
    worktree, round_dir = dirs
    (round_dir / "checks-report.xml").mkdir()  # can't be written as a file
    line, _ = run(worktree, round_dir, lambda: (worktree / REL).write_bytes(XML))
    assert line.startswith("Test report: none kept: reports/junit.xml couldn't be read (")
