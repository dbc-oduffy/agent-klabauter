"""Mutating machine-local verbs hold a cross-process registry write lock; readers do not."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import os
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_IMPL = _REPO / "coordinator" / "templates" / "bin" / "_machine_local.py"

_OS_LOCK = ".registry-write.os-lock"
_OLD_LOCK = ".registry-write.lock"
_DEAD_PID = 999999999


def _load_impl():
    spec = importlib.util.spec_from_file_location("_ml_lock_under_test", _IMPL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    return _load_impl()


def test_mutating_set_is_the_documented_verb_list():
    mod = _load_impl()
    assert mod._MUTATING_COMMANDS == frozenset(
        {"set", "unset", "retire-publisher", "array-append", "array-set",
         "migrate-publish-mirrors", "relocate-store", "replace"}
    )
    assert not mod._MUTATING_COMMANDS & {"get", "has", "keys", "dump", "check", "path", "dir", "require"}


def _hold(mod, lock: Path) -> int:
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    assert mod._try_os_lock(fd)
    return fd


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


@contextlib.contextmanager
def _held(mod, lock: Path, content: str):
    """Hold the OS lock through a second handle, as another writer would."""
    lock.write_text(content, encoding="utf-8")
    fd = os.open(lock, os.O_RDWR)
    try:
        assert mod._try_os_lock(fd)
        yield
    finally:
        os.close(fd)


def _assert_refused(mod) -> None:
    with pytest.raises(SystemExit) as exc:
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("lock acquired while held")
    assert "locked by another writer" in str(exc.value)


def test_lock_is_free_again_after_an_exception(mod):
    with pytest.raises(RuntimeError):
        with mod._registry_write_lock():
            raise RuntimeError("boom")
    with mod._registry_write_lock(timeout_s=0.2):
        pass


@pytest.mark.parametrize("name", [_OS_LOCK, _OLD_LOCK])
def test_an_os_lock_holder_is_waited_for(mod, tmp_path, name):
    """The new name is held by a same-protocol copy, the old name by an interim copy."""
    fd = _hold(mod, tmp_path / name)
    os.write(fd, str(_DEAD_PID).encode())  # the OS lock alone must refuse
    try:
        _assert_refused(mod)
    finally:
        os.close(fd)
    with mod._registry_write_lock(timeout_s=0.2):
        pass


def test_while_held_both_protocols_see_the_lock(mod, tmp_path):
    old = tmp_path / _OLD_LOCK
    with mod._registry_write_lock():
        assert old.read_text(encoding="utf-8") == str(os.getpid())
        with pytest.raises(FileExistsError):
            os.close(os.open(old, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        fd = os.open(old, os.O_RDWR)
        try:
            assert not mod._try_os_lock(fd)
        finally:
            os.close(fd)
    assert not old.exists()
    assert (tmp_path / _OS_LOCK).exists()


def test_the_permanent_lock_file_is_never_unlinked(mod, tmp_path):
    lock = tmp_path / _OS_LOCK
    with mod._registry_write_lock():
        first = lock.stat().st_ino
    with mod._registry_write_lock():
        assert lock.stat().st_ino == first


@pytest.mark.parametrize("content,age", [
    (str(_DEAD_PID), 0),
    ("", 5),
    ("not-a-pid", 5),
    ("live", 700),
])
def test_a_leftover_old_name_file_is_taken_over(mod, tmp_path, content, age):
    old = tmp_path / _OLD_LOCK
    old.write_text(str(os.getppid()) if content == "live" else content, encoding="utf-8")
    _age(old, age)
    with mod._registry_write_lock(timeout_s=0.2):
        assert old.read_text(encoding="utf-8") == str(os.getpid())
    assert not old.exists()


@pytest.mark.parametrize("content,age", [("live", 0), ("live", 120), ("", 0)])
def test_a_live_old_writers_file_is_neither_taken_nor_removed(mod, tmp_path, content, age):
    old = tmp_path / _OLD_LOCK
    text = str(os.getppid()) if content == "live" else content
    old.write_text(text, encoding="utf-8")
    _age(old, age)
    _assert_refused(mod)
    assert old.read_text(encoding="utf-8") == text


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open lock file")
def test_release_leaves_a_successors_file_alone(mod, tmp_path):
    old = tmp_path / _OLD_LOCK
    with mod._registry_write_lock():
        old.unlink()
        old.write_text("successor", encoding="utf-8")
    assert old.read_text(encoding="utf-8") == "successor"


@pytest.mark.skipif(os.name == "nt", reason="flock is POSIX")
def test_unsupported_lock_is_named_not_reported_as_contention(mod, monkeypatch):
    import fcntl

    def _unsupported(_fd, _op):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", _unsupported)
    with pytest.raises(SystemExit) as exc:
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("write went ahead without a lock")
    assert "cannot lock" in str(exc.value)
    assert "another writer" not in str(exc.value)


@pytest.mark.parametrize("holder", ["live", "dead", "unreadable"])
def test_held_lock_times_out_whatever_the_file_says_or_its_age(mod, tmp_path, holder):
    lock = tmp_path / _OLD_LOCK
    content = {"live": str(os.getpid()), "dead": str(_DEAD_PID), "unreadable": ""}[holder]
    with _held(mod, lock, content):
        _age(lock, 3600)
        _assert_refused(mod)
        assert lock.exists()


@pytest.mark.parametrize("content", ["dead", "own"])
def test_unheld_lock_file_is_acquired_at_once(mod, tmp_path, content):
    lock = tmp_path / _OLD_LOCK
    lock.write_text(str(_DEAD_PID if content == "dead" else os.getpid()), encoding="utf-8")
    with mod._registry_write_lock(timeout_s=0.2):
        pass
