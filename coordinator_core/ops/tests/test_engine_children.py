"""engine_children: the ledger records what a builder spawned, and reap_owner touches only that."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from coordinator_core.ops import engine_children as ec

REPO_ROOT = Path(__file__).resolve().parents[3]

_SLEEP = "import time; time.sleep(120)"
_PARENT_WITH_GRANDCHILD = textwrap.dedent(
    """
    import subprocess, sys, time
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(sys.argv[1], "w").write(str(g.pid))
    time.sleep(120)
    """
)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "settings-home"
    h.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(h))
    monkeypatch.delenv(ec.OWNER_ENV, raising=False)
    return h


def _alive(pid: int) -> bool:
    return ec._alive(pid)


def _wait_for(path: Path, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} never written")


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


@pytest.fixture()
def cleanup():
    procs: list = []
    yield procs
    for p in procs:
        try:
            psutil.Process(p if isinstance(p, int) else p.pid).kill()
        except Exception:
            pass
        if not isinstance(p, int):
            try:
                p.wait(timeout=5)
            except Exception:
                pass


def _kw():
    return {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}


def test_owner_key_none_when_unset(home, monkeypatch):
    assert ec.owner_key() is None
    monkeypatch.setenv(ec.OWNER_ENV, "  ")
    assert ec.owner_key() is None
    monkeypatch.setenv(ec.OWNER_ENV, "123:456")
    assert ec.owner_key() == "123:456"


def test_no_owner_no_ledger(home, cleanup):
    proc = ec.spawn_recorded([sys.executable, "-c", _SLEEP], None, **_kw())
    cleanup.append(proc)
    assert _alive(proc.pid)
    assert not (home / ec.LEDGER_KEY).exists()


@pytest.mark.parametrize(
    "caller_kw, flags, stderr",
    [({}, 0x08000000, 2), ({"creationflags": 0x10, "stdout": subprocess.DEVNULL}, 0x10, None)],
)
def test_unowned_spawn_gets_no_window_flag_and_caller_flag_wins(monkeypatch, caller_kw, flags, stderr):
    seen: dict = {}

    class _Proc:
        def __init__(self, argv, **kw):
            seen.update(kw)

    monkeypatch.setattr(ec, "no_console_creationflags", lambda: {"creationflags": 0x08000000})
    monkeypatch.setattr(ec.sys, "platform", "win32")
    monkeypatch.setattr(ec.subprocess, "Popen", _Proc)
    ec.spawn_recorded(["x"], None, **caller_kw)
    assert seen["creationflags"] == flags
    assert seen.get("stderr") == stderr


def test_recorded_child_env_drops_owner_key(home, tmp_path, monkeypatch, cleanup):
    monkeypatch.setenv(ec.OWNER_ENV, "own1")
    out = tmp_path / "env.txt"
    code = f"import os; open({str(out)!r}, 'w').write(repr(os.environ.get({ec.OWNER_ENV!r})))"
    proc = ec.spawn_recorded([sys.executable, "-c", code], ec.owner_key(), **_kw())
    cleanup.append(proc)
    assert _wait_for(out) == "None"


def test_recorded_children_reaped_on_owner_exit(home, tmp_path, cleanup):
    gfile = tmp_path / "g.pid"
    proc = ec.spawn_recorded([sys.executable, "-c", _PARENT_WITH_GRANDCHILD, str(gfile)], "own-a", **_kw())
    cleanup.append(proc)
    gpid = int(_wait_for(gfile))
    cleanup.append(gpid)
    assert proc.engine_child_unrecorded is None
    assert _alive(proc.pid) and _alive(gpid)
    ledger = ec.ledger_path("own-a")
    entry = json.loads(ledger.read_text().splitlines()[0])
    assert entry["pid"] == proc.pid and entry["birth"] and ("job_name" in entry or "pgid" in entry)
    result = ec.reap_owner("own-a")
    assert [r["pid"] for r in result["reaped"]] == [proc.pid]
    assert _wait_gone(proc.pid) and _wait_gone(gpid)
    assert not ledger.exists()


def test_reap_after_spawner_exit(home, tmp_path, cleanup):
    gfile = tmp_path / "g.pid"
    rfile = tmp_path / "r.pid"
    spawner = textwrap.dedent(
        f"""
        import subprocess, sys
        from coordinator_core.ops import engine_children as ec
        p = ec.spawn_recorded(
            [sys.executable, "-c", {_PARENT_WITH_GRANDCHILD!r}, {str(gfile)!r}],
            "own-b", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        open({str(rfile)!r}, "w").write(str(p.pid))
        """
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    subprocess.run([sys.executable, "-c", spawner], cwd=REPO_ROOT, env=env, check=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rpid = int(_wait_for(rfile))
    gpid = int(_wait_for(gfile))
    cleanup.extend([rpid, gpid])
    assert _alive(rpid) and _alive(gpid)
    result = ec.reap_owner("own-b")
    assert [r["pid"] for r in result["reaped"]] == [rpid]
    assert _wait_gone(rpid) and _wait_gone(gpid)


def test_unrecorded_process_never_touched(home, cleanup):
    recorded = ec.spawn_recorded([sys.executable, "-c", _SLEEP], "own-c", **_kw())
    bystander = subprocess.Popen([sys.executable, "-c", _SLEEP], **_kw())
    impostor = subprocess.Popen([sys.executable, "-c", _SLEEP], **_kw())
    cleanup.extend([recorded, bystander, impostor])
    where = {"job_name": "coordinator-engine-child-nonexistent-0"} if sys.platform == "win32" else {"pgid": impostor.pid}
    ec._append_line(
        ec.ledger_path("own-c"),
        {"pid": impostor.pid, "birth": ec.process_birth(impostor.pid) - 100000.0, "argv0": "x", "at": 0.0, **where},
    )
    result = ec.reap_owner("own-c")
    assert _wait_gone(recorded.pid)
    assert _alive(bystander.pid)
    assert _alive(impostor.pid)
    skipped = {s["pid"]: s for s in result["skipped"]}
    assert skipped[impostor.pid]["reason"] == "birth_mismatch"
    assert bystander.pid not in {r["pid"] for r in result["reaped"]}


def test_handed_back_child_survives_abandoned_child_reaped(home, cleanup):
    keep = ec.spawn_recorded([sys.executable, "-c", _SLEEP], "own-d", **_kw())
    drop = ec.spawn_recorded([sys.executable, "-c", _SLEEP], "own-d", **_kw())
    cleanup.extend([keep, drop])
    birth = ec.process_birth(keep.pid)

    refused = ec.hand_back("own-d", keep.pid, "project-rag", {})
    assert refused["ok"] is False
    wrong = ec.hand_back("own-d", keep.pid, "project-rag", {"pid": keep.pid, "birth": birth + 500})
    assert wrong["ok"] is False
    assert not (home / ec.LEDGER_KEY / ec.HANDBACKS_FILE).exists()

    ok = ec.hand_back("own-d", keep.pid, "project-rag", {"pid": keep.pid, "birth": birth, "service": "project-rag"})
    assert ok["ok"] is True
    result = ec.reap_owner("own-d")
    assert [r["pid"] for r in result["reaped"]] == [drop.pid]
    assert _wait_gone(drop.pid)
    assert _alive(keep.pid)
    lines = (home / ec.LEDGER_KEY / ec.HANDBACKS_FILE).read_text().splitlines()
    assert len(lines) == 1
    receipt = json.loads(lines[0])
    assert receipt["child_pid"] == keep.pid and receipt["new_owner"] == "project-rag"
    assert abs(receipt["birth"] - birth) < 1


def test_missing_settings_home_is_typed_refusal_and_spawn_proceeds(monkeypatch, cleanup):
    import coordinator_core._settings_home as sh

    def boom():
        raise RuntimeError("no settings home")

    monkeypatch.setattr(sh, "settings_home", boom)
    with pytest.raises(ec.EngineChildrenUnavailable, match=ec.LEDGER_KEY):
        ec.ledger_dir()
    proc = ec.spawn_recorded([sys.executable, "-c", _SLEEP], "own-e", **_kw())
    cleanup.append(proc)
    assert _alive(proc.pid)
    assert ec.LEDGER_KEY in proc.engine_child_unrecorded
    assert ec.reap_owner("own-e")["refused"]
    assert _alive(proc.pid)


def test_record_child_records_a_running_popen(home, cleanup):
    popen_kw = _kw()
    if sys.platform != "win32":
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-c", _SLEEP], **popen_kw)
    cleanup.append(proc)
    assert ec.record_child("own-f", proc) is True
    result = ec.reap_owner("own-f")
    assert [r["pid"] for r in result["reaped"]] == [proc.pid]
    assert _wait_gone(proc.pid)


_LEAVES_GRANDCHILD = textwrap.dedent(
    """
    import subprocess, sys
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(sys.argv[1], "w").write(str(g.pid))
    """
)


def test_end_tree_kills_what_an_exited_child_left_running(home, tmp_path, cleanup):
    pid_file = tmp_path / "gc.pid"
    proc = ec.spawn_recorded([sys.executable, "-c", _LEAVES_GRANDCHILD, str(pid_file)], "own-t", keep_tree=True, **_kw())
    cleanup.append(proc)
    assert proc.wait(timeout=30) == 0
    grandchild = int(pid_file.read_text())
    assert _alive(grandchild)
    assert ec.end_tree(proc) is True
    assert _wait_gone(grandchild)
    assert ec.end_tree(proc) is False


def test_end_tree_does_not_reach_a_child_spawned_without_keep_tree(home, cleanup):
    proc = ec.spawn_recorded([sys.executable, "-c", _SLEEP], "own-u", **_kw())
    cleanup.append(proc)
    assert ec.end_tree(proc) is False
    assert _alive(proc.pid)


@pytest.mark.parametrize("keep_tree, assigned", [(True, True), (True, False), (False, True)])
def test_the_windows_job_handle_is_held_only_for_a_kept_tree(home, tmp_path, monkeypatch, keep_tree, assigned):
    calls = []

    class Proc:
        pid = 4242

    class Info:
        lpAttributeList = None

    api = (lambda name: 77, None, lambda job, proc: assigned, lambda job: calls.append(("terminate", job)) or True,
           lambda proc: None, lambda job: calls.append(("close", job)))
    monkeypatch.setattr(ec, "_win_api", lambda: api)
    monkeypatch.setattr(ec, "_entry", lambda *a, **k: {})
    monkeypatch.setattr(ec.subprocess, "STARTUPINFO", Info, raising=False)
    monkeypatch.setattr(ec.subprocess, "Popen", lambda argv, **kw: Proc())
    proc = ec._spawn_windows(["x"], "own-w", tmp_path / "ledger", {}, keep_tree)
    held = keep_tree and assigned
    assert calls == ([] if held else [("close", 77)])
    monkeypatch.setattr(ec.sys, "platform", "win32")
    assert ec.end_tree(proc) is held
    assert calls == ([("terminate", 77), ("close", 77)] if held else [("close", 77)])
