"""`locked_write._lock_key` names one lock for one target, whatever the target is doing at that moment."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core import locked_write as lw

WINDOWS = os.name == "nt"
REPO = Path(__file__).resolve().parents[2]


def _old_key(target: Path) -> str:
    return hashlib.sha1(os.path.realpath(str(target)).encode()).hexdigest()


@pytest.fixture
def target(tmp_path: Path) -> Path:
    folder = tmp_path / "Dir"
    folder.mkdir()
    path = folder / "Tracker-File.yaml"
    path.write_text("0", encoding="utf-8")
    return path


def _symlink(link: Path, to: Path) -> None:
    try:
        os.symlink(to, link, target_is_directory=to.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")


def test_an_existing_file_keeps_the_realpath_key(target: Path) -> None:
    assert lw._lock_key(target) == _old_key(target)
    assert lw._lock_key(target.parent) == _old_key(target.parent)
    root = Path(target.anchor)
    assert lw._lock_key(root) == _old_key(root)


def test_key_ignores_what_realpath_says_about_the_target_itself(target: Path, monkeypatch) -> None:
    before = lw._lock_key(target)
    real = os.path.realpath

    def unsteady(path, *args, **kwargs):
        answer = real(path, *args, **kwargs)
        return answer + ".unresolved" if os.path.basename(str(path)) == target.name else answer

    monkeypatch.setattr(os.path, "realpath", unsteady)
    assert lw._lock_key(target) == before


def test_key_is_the_same_before_during_and_after_missing_or_replaced(target: Path) -> None:
    before = lw._lock_key(target)
    target.unlink()
    assert lw._lock_key(target) == before
    fresh = target.with_name("next.tmp")
    fresh.write_text("1", encoding="utf-8")
    os.replace(fresh, target)
    assert lw._lock_key(target) == before


def test_key_holds_under_a_real_replace_loop(target: Path) -> None:
    before = lw._lock_key(target)
    stop = threading.Event()

    def replace() -> None:
        fresh = target.with_name("next.tmp")
        while not stop.is_set():
            try:
                fresh.write_text("1", encoding="utf-8")
                os.replace(fresh, target)
            except PermissionError:
                continue

    writer = threading.Thread(target=replace, daemon=True)
    writer.start()
    try:
        seen = {lw._lock_key(target) for _ in range(3000)}
    finally:
        stop.set()
        writer.join(30)
    assert seen == {before}


def test_parent_spellings_agree(target: Path) -> None:
    (target.parent / "sub").mkdir()
    assert lw._lock_key(target.parent / "sub" / ".." / target.name) == lw._lock_key(target)
    assert lw._lock_key(Path(str(target.parent) + os.sep)) == lw._lock_key(target.parent)


def test_a_symlink_and_its_real_file_agree(target: Path, tmp_path: Path) -> None:
    link = tmp_path / "link.yaml"
    _symlink(link, target)
    hop = tmp_path / "hop.yaml"
    _symlink(hop, Path("link.yaml"))
    assert lw._lock_key(link) == lw._lock_key(target) == lw._lock_key(hop)
    target.unlink()
    assert lw._lock_key(link) == lw._lock_key(target)


def test_a_link_is_followed_by_reading_it(target: Path, tmp_path: Path, monkeypatch) -> None:
    """Covers hosts that cannot create symlinks: `os.readlink` is faked for one path."""
    link = os.path.join(os.path.realpath(tmp_path), "link.yaml")
    hops = {link: os.path.join("Dir", target.name)}

    def readlink(path):
        if str(path) in hops:
            return hops[str(path)]
        raise OSError("not a link")

    monkeypatch.setattr(os, "readlink", readlink)
    assert lw._lock_key(Path(link)) == lw._lock_key(target)
    target.unlink()
    assert lw._lock_key(Path(link)) == lw._lock_key(target)


def test_a_symlink_loop_still_gives_a_key(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    _symlink(first, second)
    _symlink(second, first)
    assert len(lw._lock_key(first)) == 40


@pytest.mark.skipif(not WINDOWS, reason="junctions are Windows")
def test_a_junction_and_its_real_directory_agree(target: Path, tmp_path: Path) -> None:
    import _winapi

    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(target.parent), str(junction))
    assert lw._lock_key(junction) == lw._lock_key(target.parent)
    assert lw._lock_key(junction / target.name) == lw._lock_key(target)


@pytest.mark.skipif(not WINDOWS, reason="case-insensitive names")
def test_another_letter_case_agrees(target: Path) -> None:
    assert lw._lock_key(target.with_name(target.name.upper())) == lw._lock_key(target)
    assert lw._lock_key(target.parent.with_name("DIR") / target.name.lower()) == lw._lock_key(target)


@pytest.mark.skipif(not WINDOWS, reason="8.3 short names are Windows")
def test_a_short_name_agrees(target: Path) -> None:
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(target), buffer, len(buffer))
    short = os.path.basename(buffer.value)
    if not short or short.lower() == target.name.lower():
        pytest.skip("this volume makes no 8.3 names")
    assert lw._lock_key(target.with_name(short)) == lw._lock_key(target)


_WRITER = """
import os, sys
from pathlib import Path
from coordinator_core.locked_write import held_lock

target, locks, rounds = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
print("asking", flush=True)
for i in range(rounds):
    with held_lock(target, lock_dir=locks, timeout=60):
        value = int(target.read_text(encoding="utf-8"))
        fresh = target.with_name("%d-%d.tmp" % (os.getpid(), i))
        fresh.write_text(str(value + 1), encoding="utf-8")
        for attempt in range(1000):
            try:
                os.replace(fresh, target)
                break
            except PermissionError:
                if attempt == 999:
                    raise
"""


def test_two_processes_replacing_one_file_lose_no_write(target: Path, tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    locks.mkdir()
    rounds = 100
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    writers = [subprocess.Popen([sys.executable, "-c", _WRITER, str(target), str(locks), str(rounds)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
               for _ in range(2)]
    try:
        for writer in writers:
            assert writer.stdout.readline().strip() == "asking"
        for writer in writers:
            _out, err = writer.communicate(timeout=120)
            assert writer.returncode == 0, err
    finally:
        for writer in writers:
            if writer.poll() is None:
                writer.kill()
                writer.wait()
    assert target.read_text(encoding="utf-8") == str(2 * rounds)
