"""Real-process `set` runs: this copy against itself and against an O_EXCL-protocol copy."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO = Path(__file__).resolve().parents[3]
_IMPL = _REPO / "coordinator" / "templates" / "bin" / "_machine_local.py"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_OLD_LOCK = ".registry-write.lock"

# The lock protocol of installed O_EXCL copies, redefined over the current file.
_OLD_PROTOCOL = '''
@contextlib.contextmanager
def _registry_write_lock(timeout_s: float = 10.0):
    lock_path = os.path.join(_registry_dir(), ".registry-write.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > 60:
                    os.remove(lock_path)
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise SystemExit(f"machine-local: registry is locked by another writer ({lock_path}); retry")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.remove(lock_path)
        except OSError:
            pass


'''


@pytest.fixture
def sandbox(tmp_path) -> Path:
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    return reg


@pytest.fixture
def old_copy(tmp_path) -> Path:
    source = _IMPL.read_text(encoding="utf-8")
    head, marker, tail = source.partition("def main() -> int:")
    assert marker
    path = tmp_path / "_machine_local.py"
    path.write_text(head + _OLD_PROTOCOL + marker + tail, encoding="utf-8")
    return path


def _env(sandbox: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("REPO_")}
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(sandbox)
    return env


def _run(sandbox: Path, *args: str, impl: Path = _IMPL) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(impl), *args],
        env=_env(sandbox), capture_output=True, text=True, timeout=60,
        creationflags=_NO_CONSOLE,
    )


def _start(sandbox: Path, impl: Path, key: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(impl), "set", key, f"/x/{key}"],
        env=_env(sandbox), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=_NO_CONSOLE,
    )


def _assert_all_present(sandbox: Path, keys: list[str]) -> None:
    content = (sandbox / "registry.local.toml").read_text(encoding="utf-8")
    assert [k for k in keys if f'"{k}"' not in content] == []


def test_parallel_sets_of_distinct_keys_all_survive(sandbox):
    keys = [f"repos.par{i}" for i in range(6)]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda k: _run(sandbox, "set", k, f"/x/{k}"), keys))

    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    _assert_all_present(sandbox, keys)
    assert not (sandbox / _OLD_LOCK).exists()


@pytest.mark.deliberate_wall_clock(reason="the lock is free by then; the writer must not wait out its timeout")
def test_old_and_new_copies_writing_together_keep_every_key(sandbox, old_copy):
    jobs = [(impl, f"repos.{tag}{i}") for i in range(6) for tag, impl in (("old", old_copy), ("new", _IMPL))]

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        results = list(pool.map(lambda j: _run(sandbox, "set", j[1], f"/x/{j[1]}", impl=j[0]), jobs))

    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    _assert_all_present(sandbox, [key for _, key in jobs])
    started = time.monotonic()
    after = _run(sandbox, "set", "repos.after", "/x/after", impl=old_copy)
    assert after.returncode == 0, after.stderr
    assert time.monotonic() - started < 8


def test_new_copy_waits_for_a_live_old_writer(sandbox):
    old = sandbox / _OLD_LOCK
    old.write_text(str(os.getpid()), encoding="utf-8")
    proc = _start(sandbox, _IMPL, "repos.waits")
    try:
        time.sleep(1.5)
        assert proc.poll() is None
        assert old.read_text(encoding="utf-8") == str(os.getpid())
        old.unlink()
        _, err = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert proc.returncode == 0, err
    _assert_all_present(sandbox, ["repos.waits"])


def test_old_copy_waits_for_a_live_new_writer(sandbox, old_copy, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(sandbox))
    spec = importlib.util.spec_from_file_location("_ml_lock_holder", _IMPL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    proc = None
    try:
        with mod._registry_write_lock():
            proc = _start(sandbox, old_copy, "repos.waits")
            time.sleep(1.5)
            assert proc.poll() is None
            assert (sandbox / _OLD_LOCK).read_text(encoding="utf-8") == str(os.getpid())
        _, err = proc.communicate(timeout=30)
    finally:
        if proc is not None:
            proc.kill()
    assert proc.returncode == 0, err
    _assert_all_present(sandbox, ["repos.waits"])


def test_read_only_verb_ignores_a_held_lock(sandbox):
    (sandbox / _OLD_LOCK).write_text(str(os.getpid()), encoding="utf-8")
    result = _run(sandbox, "has", "repos.nope")
    assert result.returncode == 1, result.stderr
    assert (sandbox / _OLD_LOCK).exists()
