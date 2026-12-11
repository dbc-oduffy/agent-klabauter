"""Mutating machine-local verbs hold a cross-process .registry-write.lock; readers do not."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_IMPL = _REPO / "coordinator" / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_impl():
    spec = importlib.util.spec_from_file_location("_ml_lock_under_test", _IMPL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mutating_set_is_the_documented_verb_list():
    mod = _load_impl()
    assert mod._MUTATING_COMMANDS == frozenset(
        {"set", "unset", "retire-publisher", "array-append", "array-set",
         "migrate-publish-mirrors", "relocate-store", "replace"}
    )
    assert not mod._MUTATING_COMMANDS & {"get", "has", "keys", "dump", "check", "path", "dir", "require"}


def test_lock_removed_on_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    mod = _load_impl()
    with pytest.raises(RuntimeError):
        with mod._registry_write_lock():
            assert (tmp_path / ".registry-write.lock").exists()
            raise RuntimeError("boom")
    assert not (tmp_path / ".registry-write.lock").exists()


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=_NO_CONSOLE)
    proc.wait()
    return proc.pid


def _age(path: Path, seconds: int) -> None:
    old = path.stat().st_mtime - seconds
    os.utime(path, (old, old))


def test_live_holder_lock_times_out_and_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    lock.write_text(str(os.getpid()), encoding="utf-8")
    mod = _load_impl()
    with pytest.raises(SystemExit) as exc:
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("lock acquired while held")
    assert "locked by another writer" in str(exc.value)
    assert lock.read_text(encoding="utf-8") == str(os.getpid())


def test_live_holder_lock_is_not_broken_however_old(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    lock.write_text(str(os.getpid()), encoding="utf-8")
    _age(lock, 3600)
    mod = _load_impl()
    with pytest.raises(SystemExit):
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("lock of a live holder was broken")
    assert lock.exists()


def test_dead_holder_lock_is_broken_even_when_fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    lock.write_text(str(_dead_pid()), encoding="utf-8")
    mod = _load_impl()
    with mod._registry_write_lock(timeout_s=1.0):
        assert lock.read_text(encoding="utf-8") == str(os.getpid())
    assert not lock.exists()


def test_unreadable_pid_lock_is_broken_only_when_60s_old(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    lock.write_text("", encoding="utf-8")
    mod = _load_impl()
    with pytest.raises(SystemExit):
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("fresh unreadable lock was broken")
    _age(lock, 120)
    with mod._registry_write_lock(timeout_s=1.0):
        assert lock.exists()
    assert not lock.exists()


def test_unbreakable_dead_holder_lock_still_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    lock.write_text(str(_dead_pid()), encoding="utf-8")
    mod = _load_impl()

    def _deny(_path):
        raise PermissionError("held open")

    monkeypatch.setattr(mod.os, "remove", _deny)
    with pytest.raises(SystemExit) as exc:
        with mod._registry_write_lock(timeout_s=0.2):
            pytest.fail("lock acquired while held")
    assert "locked by another writer" in str(exc.value)


def test_release_leaves_a_lock_another_writer_took_over(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    lock = tmp_path / ".registry-write.lock"
    mod = _load_impl()
    with mod._registry_write_lock():
        lock.write_text(str(os.getpid() + 1), encoding="utf-8")
    assert lock.exists()
