"""Tests for _unimatrix.singleton: per-box daemon lock and owner-gone watcher."""
import errno
import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import singleton  # noqa: E402

CHILD = (
    "import sys; sys.path.insert(0, sys.argv[1]); from _unimatrix import singleton; "
    "singleton.hold(sys.argv[2], sys.argv[3]); print('ACQUIRED')"
)


@pytest.fixture(autouse=True)
def settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(singleton, "_held", [])
    return tmp_path


def _child(role, identity, home):
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(home))
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(BIN_DIR), role, identity],
        capture_output=True, text=True, timeout=30, env=env,
    )


def test_lock_lives_under_settings_home_locks(settings_home):
    handle = singleton.hold("roster", "far-a")
    assert handle.path.parent == settings_home / "unimatrix" / "locks"
    assert handle.path.name.startswith("roster-") and handle.path.suffix == ".lock"
    handle.close()


def test_second_hold_in_child_exits_75_naming_first_pid(settings_home):
    handle = singleton.hold("roster", "far-a")
    res = _child("roster", "far-a", settings_home)
    assert res.returncode == singleton.HELD_RC == 75
    assert f"held by pid {os.getpid()}" in res.stderr
    assert "ACQUIRED" not in res.stdout
    handle.close()


def test_other_identity_and_other_role_do_not_collide(settings_home):
    handle = singleton.hold("roster", "far-a")
    assert "ACQUIRED" in _child("roster", "far-b", settings_home).stdout
    assert "ACQUIRED" in _child("mirror-all", "far-a", settings_home).stdout
    handle.close()


def test_released_lock_is_takeable_after_holder_dies(settings_home):
    first = _child("roster", "far-a", settings_home)  # the child exits at once, dropping the lock
    assert "ACQUIRED" in first.stdout
    second = singleton.hold("roster", "far-a")
    assert second.path.exists()
    second.close()


@pytest.mark.parametrize("record", [None, "", "{torn", '{"pid": "x"}', '{"pid": 0}'])
def test_absent_or_torn_holder_record_reads_unknown(settings_home, capsys, record):
    handle = singleton.hold("roster", "far-a")
    holder = singleton._holder_path(handle.path)
    if record is None:
        holder.unlink()
    else:
        holder.write_text(record, encoding="utf-8")
    res = _child("roster", "far-a", settings_home)
    assert res.returncode == 75
    assert "held by pid unknown" in res.stderr
    handle.close()


def test_stale_holder_record_with_dead_pid_reads_unknown(settings_home):
    handle = singleton.hold("roster", "far-a")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    singleton._holder_path(handle.path).write_text('{"pid": %d}' % dead.pid, encoding="utf-8")
    assert "held by pid unknown" in _child("roster", "far-a", settings_home).stderr
    handle.close()


def test_path_override_keeps_named_lock_file(settings_home, tmp_path):
    lock = tmp_path / "router.lock"
    handle = singleton.hold("serve", str(tmp_path), path=lock)
    assert handle.path == lock and lock.exists()
    assert singleton._holder_path(lock).name == "router.holder.json"
    with pytest.raises(SystemExit) as exc:
        singleton.hold("serve", str(tmp_path), path=lock)
    assert exc.value.code == 75
    handle.close()


def _fake_lock_modules(monkeypatch, contend):
    """Fake msvcrt and fcntl; `contend` makes the lock call raise EACCES like a held lock."""
    calls = []

    def lock(*args):
        calls.append(args)
        if contend:
            raise OSError(errno.EACCES, "held")

    msvcrt = types.SimpleNamespace(locking=lambda fd, mode, n: lock("msvcrt", mode), LK_NBLCK=2, LK_UNLCK=0)
    fcntl = types.SimpleNamespace(flock=lambda fd, op: lock("fcntl", op), LOCK_EX=2, LOCK_NB=4, LOCK_UN=8)
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    monkeypatch.setitem(sys.modules, "fcntl", fcntl)
    return calls


@pytest.mark.parametrize("windows,branch", [(True, "msvcrt"), (False, "fcntl")])
def test_both_lock_branches_take_and_refuse(settings_home, monkeypatch, capsys, windows, branch):
    calls = _fake_lock_modules(monkeypatch, contend=False)
    handle = singleton.hold("bridge", "ep", windows=windows)
    assert calls and calls[0][0] == branch
    assert singleton.holder_pid(handle.path) == os.getpid()

    _fake_lock_modules(monkeypatch, contend=True)
    with pytest.raises(SystemExit) as exc:
        singleton.hold("bridge", "ep2", windows=windows)
    assert exc.value.code == 75
    assert "bridge: already running for ep2, held by pid unknown" in capsys.readouterr().err


def test_non_contention_oserror_propagates(settings_home, monkeypatch):
    def boom(*a):
        raise OSError(errno.ENOSPC, "disk")

    monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace(
        flock=lambda fd, op: boom(), LOCK_EX=2, LOCK_NB=4, LOCK_UN=8))
    with pytest.raises(OSError):
        singleton.hold("bridge", "ep", windows=False)


def test_owner_gone_dead_pid_and_changed_start_and_live_match():
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    assert singleton.owner_gone(dead.pid, "whatever") is True
    me = os.getpid()
    start = singleton.owner_start(me)
    assert singleton.owner_gone(me, start) is False
    assert singleton.owner_gone(me, "not-" + str(start)) is True


def test_owner_gone_unreadable_start_is_not_gone(monkeypatch):
    def unreadable(pid, platform=None):
        raise OSError("no")

    monkeypatch.setattr(singleton._proc, "proc_start", unreadable)
    assert singleton.owner_gone(os.getpid(), "any") is False
    assert singleton.owner_gone(os.getpid(), None) is False


def test_watch_owner_logs_then_calls_on_gone(capsys):
    gone = threading.Event()
    singleton.watch_owner(os.getpid(), "changed-start", gone.set, poll=0.01, role="inbox")
    assert gone.wait(10)
    assert f"inbox: owner gone (pid {os.getpid()}), exiting" in capsys.readouterr().err


def test_watch_owner_stays_quiet_while_owner_lives(capsys):
    gone = threading.Event()
    singleton.watch_owner(os.getpid(), singleton.owner_start(os.getpid()), gone.set, poll=0.01)
    assert not gone.wait(0.2)
    assert "owner gone" not in capsys.readouterr().err


def _tree(root, body="# a\n"):
    (root / "_unimatrix").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(exist_ok=True)
    (root / "unimatrix-x.py").write_text("# refs unimatrix-y.py\n", encoding="utf-8")
    (root / "unimatrix-y.py").write_text(body, encoding="utf-8")
    (root / "_unimatrix" / "m.py").write_text("x = 1\n", encoding="utf-8")
    (root / "lib" / "l.py").write_text("y = 1\n", encoding="utf-8")
    return root


def test_code_stamp_tracks_closure_lib_and_unimatrix_not_the_installer(tmp_path):
    root = _tree(tmp_path / "a")
    base = singleton.code_stamp(root, "unimatrix-x.py")
    assert singleton.code_stamp(root, "unimatrix-x.py") == base
    (root / "unimatrix-install.py").write_text("# unimatrix-x.py\n", encoding="utf-8")
    (root / "unimatrix-z.py").write_text("changed\n", encoding="utf-8")
    assert singleton.code_stamp(root, "unimatrix-x.py") == base
    for rel in ("_unimatrix/m.py", "lib/l.py", "unimatrix-y.py"):
        original = (root / rel).read_text(encoding="utf-8")
        (root / rel).write_text(original + "# edit\n", encoding="utf-8")
        assert singleton.code_stamp(root, "unimatrix-x.py") != base, rel
        (root / rel).write_text(original, encoding="utf-8")


def test_hold_records_source_and_code_stamp_and_holder_record_returns_it(settings_home, monkeypatch):
    root = _tree(settings_home / "inst")
    main = types.SimpleNamespace(__file__=str(root / "unimatrix-x.py"))
    monkeypatch.setitem(sys.modules, "__main__", main)
    handle = singleton.hold("roster", "far-a")
    rec = singleton.holder_record(handle.path)
    assert rec["pid"] == os.getpid()
    assert Path(rec["source"]) == (root / "unimatrix-x.py").resolve()
    assert rec["codeStamp"] == singleton.code_stamp(root, "unimatrix-x.py")
    assert singleton.holder_pid(handle.path) == os.getpid()
    handle.close()


def test_holder_record_is_none_for_dead_or_absent_holder(settings_home):
    handle = singleton.hold("roster", "far-a")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    singleton._holder_path(handle.path).write_text('{"pid": %d}' % dead.pid, encoding="utf-8")
    assert singleton.holder_record(handle.path) is None
    singleton._holder_path(handle.path).unlink()
    assert singleton.holder_record(handle.path) is None
    assert singleton.holder_mismatch(handle.path, "/x", "s") is False
    handle.close()


def test_mismatched_holder_other_source_older_stamp_or_missing_fields(settings_home):
    handle = singleton.hold("roster", "far-a")
    holder = singleton._holder_path(handle.path)

    def write(**extra):
        holder.write_text(json.dumps({"pid": os.getpid(), "procStart": singleton.owner_start(os.getpid()), **extra}),
                          encoding="utf-8")

    src = str(settings_home / "inst" / "unimatrix-x.py")
    write(source=src, codeStamp="new")
    assert singleton.holder_mismatch(handle.path, src, "new") is False
    assert singleton.holder_mismatch(handle.path, str(settings_home / "clone" / "unimatrix-x.py"), "new") is True
    assert singleton.holder_mismatch(handle.path, src, "newer") is True
    write(source=src)
    assert singleton.holder_mismatch(handle.path, src, "new") is True
    write(codeStamp="new")
    assert singleton.holder_mismatch(handle.path, src, "new") is True
    write()
    assert singleton.holder_mismatch(handle.path, src, "new") is True
    handle.close()


def test_owner_check_and_hold_spawn_nothing(settings_home, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    handle = singleton.hold("roster", "far-a")
    singleton.owner_gone(os.getpid(), singleton.owner_start(os.getpid()))
    handle.close()
