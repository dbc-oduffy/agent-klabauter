"""structural-index-refresh: every path must stay non-blocking and exit 0."""
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_SRC = Path(__file__).resolve().parents[1] / "structural-index-refresh.py"
_spec = importlib.util.spec_from_file_location("structural_index_refresh_cli", _SRC)
sir = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sir)


def test_import_leaves_sys_path_unchanged():
    before = list(sys.path)
    spec = importlib.util.spec_from_file_location("structural_index_refresh_inert", _SRC)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert sys.path == before


def test_bootstrap_without_file_global_is_a_noop():
    before = list(sys.path)
    source = _SRC.read_text(encoding="utf-8")
    module = types.ModuleType("sir_no_file")
    exec(compile(source, str(_SRC), "exec"), module.__dict__)  # noqa: S102
    module.__dict__.pop("__file__", None)
    module._bootstrap()
    assert sys.path == before


class FakeProc:
    def __init__(self, rc=0, timeout=False):
        self.rc, self.timeout = rc, timeout

    def wait(self, timeout=None):
        if self.timeout:
            raise subprocess.TimeoutExpired("ensure", timeout)
        return self.rc


@pytest.fixture
def spawned(monkeypatch):
    calls = []

    def fake(rag, root):
        calls.append((rag, root))
        return FakeProc(rc=state.rc, timeout=state.timeout)

    class State:
        rc = 0
        timeout = False

    state = State()
    monkeypatch.setattr(sir, "spawn_ensure", fake)
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    return state, calls


def _status(root, **fields):
    d = root / ".structural-index"
    d.mkdir(exist_ok=True)
    (d / "status.json").write_text(json.dumps(fields), encoding="utf-8")


def test_registry_missing_is_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: None)
    called = []
    monkeypatch.setattr(sir, "spawn_ensure", lambda *a: called.append(a))
    assert sir.refresh(tmp_path, 1, env={}) is None
    assert not called
    assert sir.main(["--root", str(tmp_path)]) == 0


def test_flag_off_skips_everything(tmp_path, monkeypatch):
    def boom():
        raise AssertionError("registry consulted")

    monkeypatch.setattr(sir, "resolve_index_repo", boom)
    assert sir.refresh(tmp_path, 1, env={sir.KILL_SWITCH: "1"}) is None


def test_cold_build_goes_to_background_without_waiting(tmp_path, spawned):
    state, calls = spawned
    state.timeout = True  # would surface as a timeout line if waited on
    assert "cold build started" in sir.refresh(tmp_path, 1, env={})
    assert len(calls) == 1


def test_full_rebuild_required_goes_to_background(tmp_path, spawned):
    _status(tmp_path, state="stale", full_rebuild_required=True, reason="toolchain_changed")
    state, _ = spawned
    state.timeout = True
    assert "cold build started" in sir.refresh(tmp_path, 1, env={})


def test_timeout_leaves_ensure_running(tmp_path, spawned):
    state, _ = spawned
    state.timeout = True
    _status(tmp_path, state="stale", full_rebuild_required=False)
    assert "still running in background" in sir.refresh(tmp_path, 5, env={})


def test_noop_is_silent_and_incremental_reports(tmp_path, spawned):
    _status(tmp_path, state="fresh", full_rebuild_required=False, refresh={"mode": "noop"})
    assert sir.refresh(tmp_path, 1, env={}) is None
    _status(tmp_path, full_rebuild_required=False, refresh={"mode": "incremental"})
    assert "incremental" in sir.refresh(tmp_path, 1, env={})


def test_ensure_failure_reported_not_raised(tmp_path, spawned):
    state, _ = spawned
    state.rc = 4
    _status(tmp_path, full_rebuild_required=False)
    assert "exited 4" in sir.refresh(tmp_path, 1, env={})


def test_already_running_says_another_run_holds_the_lock(tmp_path, spawned):
    state, _ = spawned
    state.rc = sir.ALREADY_RUNNING
    _status(tmp_path, full_rebuild_required=False)
    line = sir.refresh(tmp_path, 1, env={})
    assert "holds the lock" in line and "pending" in line and sir.RECORD_NAME in line


def test_launch_lines_say_launched_pending_and_name_the_receipt(tmp_path, spawned):
    state, _ = spawned
    state.timeout = True
    for status in (None, {"full_rebuild_required": False}):
        if status is not None:
            _status(tmp_path, **status)
        line = sir.refresh(tmp_path, 0, env={})
        assert "launched" in line and "pending" in line
        assert str(sir.record_path(tmp_path)) in line


def test_a_child_that_finishes_at_once_is_reported_not_pending(tmp_path, spawned):
    state, _ = spawned
    state.rc = 4
    _status(tmp_path, full_rebuild_required=False)
    line = sir.refresh(tmp_path, 0, env={})
    assert "exited 4" in line and "pending" not in line
    state.rc = 0
    _status(tmp_path, full_rebuild_required=False, refresh={"mode": "noop"})
    assert sir.refresh(tmp_path, 0, env={}) is None


def test_failed_export_behind_the_wrapper_reaches_the_launcher_and_the_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(5, "boom\n"))
    assert sir.main(["--run-and-record", "--root", str(tmp_path), "--rag", "/rag"]) == 5
    assert _record(tmp_path)["exit_code"] == 5

    class WrapperProc:
        pid = 1

        def wait(self, timeout=None):
            return 5

    monkeypatch.setattr(sir, "spawn_ensure", lambda rag, root: WrapperProc())
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    _status(tmp_path, full_rebuild_required=False)
    assert sir.main(["--root", str(tmp_path)]) == 0
    assert "exited 5" in capsys.readouterr().out


def test_wrapper_leaves_the_receipt_to_the_run_holding_the_lock(tmp_path, monkeypatch):
    sir._write_record(tmp_path, {"started_at": "t", "finished_at": None, "exit_code": None,
                                 "pending": True, "stderr_tail": []})
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(sir.ALREADY_RUNNING, ""))
    assert sir.run_and_record(Path("/rag"), tmp_path) == sir.ALREADY_RUNNING
    assert _record(tmp_path)["pending"] is True


def test_launched_receipt_is_in_place_before_the_child_starts(tmp_path, monkeypatch):
    _admission(monkeypatch, 100000)
    seen = []

    def popen(cmd, **kw):
        seen.append(_record(tmp_path))
        return FakePid()

    monkeypatch.setattr(sir.subprocess, "Popen", popen)
    sir.spawn_ensure(Path("/rag"), tmp_path)
    rec = seen[0]
    assert rec["pending"] is True and rec["finished_at"] is None and rec["exit_code"] is None
    assert rec["started_at"] and rec["stderr_tail"] == []


def test_pending_receipt_replaces_an_earlier_runs_exit_zero(tmp_path, monkeypatch):
    _admission(monkeypatch, 100000)
    sir._write_record(tmp_path, {"started_at": "old", "finished_at": "old", "exit_code": 0, "stderr_tail": []})
    monkeypatch.setattr(sir.subprocess, "Popen", lambda cmd, **kw: FakePid())
    sir.spawn_ensure(Path("/rag"), tmp_path)
    assert _record(tmp_path)["exit_code"] is None


def test_a_child_that_never_starts_ends_the_receipt_as_a_failure(tmp_path, monkeypatch):
    _admission(monkeypatch, 100000)

    def popen(*a, **k):
        raise OSError("no exe")

    monkeypatch.setattr(sir.subprocess, "Popen", popen)
    with pytest.raises(OSError):
        sir.spawn_ensure(Path("/rag"), tmp_path)
    rec = _record(tmp_path)
    assert rec["exit_code"] == -1 and "pending" not in rec and rec["finished_at"]
    assert "no exe" in rec["stderr_tail"][-1]


def test_record_write_leaves_no_temp_file(tmp_path):
    sir._write_record(tmp_path, {"exit_code": 0})
    assert [p.name for p in (tmp_path / ".structural-index").iterdir()] == [sir.RECORD_NAME]


def test_flag_staleness_never_calls_a_pending_run_current(tmp_path, monkeypatch):
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    _status(tmp_path, state="fresh")
    sir._write_record(tmp_path, {"started_at": "t", "finished_at": None, "exit_code": None,
                                 "pending": True, "stderr_tail": []})
    assert "pending" in sir.flag_staleness(tmp_path, env={})


class WaitPopen:
    """Popen stand-in: writes `stderr` to the passed file, then `wait` times out `hangs` times."""

    def __init__(self, rc, emitted, hangs=0, **kw):
        assert kw["stderr"] not in (subprocess.PIPE, None)
        kw["stderr"].write(emitted)
        kw["stderr"].flush()
        self.rc, self.hangs, self.pid = rc, hangs, 4242

    def wait(self, timeout=None):
        if self.hangs and timeout is not None:
            self.hangs -= 1
            raise subprocess.TimeoutExpired("ensure", timeout)
        return self.rc


def _fake_popen(rc, stderr, hangs=0):
    return lambda cmd, **kw: WaitPopen(rc, stderr, hangs, **kw)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += sir.POLL_INTERVAL_S
        return self.now


def _record(tmp_path):
    return json.loads((tmp_path / ".structural-index" / "refresh-last.json").read_text(encoding="utf-8"))


def test_wedged_tree_is_killed_and_recorded(tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(0, "boot\n", hangs=10**6))
    monkeypatch.setattr(sir, "_tree_sample", lambda pid: (5.0, False))
    monkeypatch.setattr(sir, "_monotonic", Clock())
    monkeypatch.setattr(sir, "_kill_tree", killed.append)
    assert sir.run_and_record(Path("/rag"), tmp_path) == sir.NO_PROGRESS_EXIT
    assert killed == [4242]
    rec = _record(tmp_path)
    assert rec["exit_code"] == sir.NO_PROGRESS_EXIT
    assert "no CPU progress" in rec["stderr_tail"][-1]
    assert rec["stderr_tail"][0] == "boot"


def test_rising_cpu_is_never_killed(tmp_path, monkeypatch):
    cpu = iter(float(i) for i in range(1, 1000))
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(0, "", hangs=200))
    monkeypatch.setattr(sir, "_tree_sample", lambda pid: (next(cpu), False))
    monkeypatch.setattr(sir, "_monotonic", Clock())
    monkeypatch.setattr(sir, "_kill_tree", lambda pid: pytest.fail("killed a progressing tree"))
    assert sir.run_and_record(Path("/rag"), tmp_path) == 0
    assert _record(tmp_path)["exit_code"] == 0


def test_suspended_tree_is_never_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(0, "", hangs=200))
    monkeypatch.setattr(sir, "_tree_sample", lambda pid: (5.0, True))
    monkeypatch.setattr(sir, "_monotonic", Clock())
    monkeypatch.setattr(sir, "_kill_tree", lambda pid: pytest.fail("killed a suspended tree"))
    assert sir.run_and_record(Path("/rag"), tmp_path) == 0


def test_without_psutil_waits_unbounded(tmp_path, monkeypatch):
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(0, "", hangs=3))
    monkeypatch.setattr(sir, "_tree_sample", lambda pid: None)
    monkeypatch.setattr(sir, "_kill_tree", lambda pid: pytest.fail("killed without a sampler"))
    assert sir.run_and_record(Path("/rag"), tmp_path) == 0


def test_run_and_record_writes_failure_record(tmp_path, monkeypatch):
    err = "\n".join(f"line{i}" for i in range(8)) + "\nsqlite3.OperationalError: database is locked\n"
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(1, err))
    assert sir.run_and_record(Path("/rag"), tmp_path) == 1
    rec = json.loads((tmp_path / ".structural-index" / "refresh-last.json").read_text(encoding="utf-8"))
    assert rec["exit_code"] == 1
    assert len(rec["stderr_tail"]) == 5
    assert rec["stderr_tail"][-1].endswith("database is locked")
    assert rec["started_at"] and rec["finished_at"]


def test_run_and_record_success_and_spawn_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(sir.subprocess, "Popen", _fake_popen(0, ""))
    sir.run_and_record(Path("/rag"), tmp_path)
    path = tmp_path / ".structural-index" / "refresh-last.json"
    assert json.loads(path.read_text(encoding="utf-8"))["exit_code"] == 0

    def boom(*a, **k):
        raise OSError("no exe")

    monkeypatch.setattr(sir.subprocess, "Popen", boom)
    assert sir.run_and_record(Path("/rag"), tmp_path) == -1
    assert "no exe" in json.loads(path.read_text(encoding="utf-8"))["stderr_tail"][-1]


def test_hidden_mode_dispatches_wrapper(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sir, "run_and_record", lambda rag, root: seen.append((rag, root)) or 7)
    assert sir.main(["--run-and-record", "--root", str(tmp_path), "--rag", "/rag"]) == 7
    assert seen == [(Path("/rag"), tmp_path.resolve())]


def _admission(monkeypatch, avail_mb, trusted=True):
    from coordinator_core.ops.ceremony import post_close_admission as adm
    from coordinator_core.group_em import admission_post

    posts = []
    monkeypatch.setattr(adm, "read_available", lambda: (avail_mb, trusted))
    monkeypatch.setattr(
        admission_post, "post", lambda kind, **kw: posts.append((kind, kw)) or {"posted": True}
    )
    return posts


def test_spawn_ensure_launches_detached_wrapper_not_ensure(tmp_path, monkeypatch):
    posts = _admission(monkeypatch, 100000)
    captured = {}
    monkeypatch.setattr(
        sir.subprocess, "Popen", lambda cmd, **kw: captured.update(cmd=cmd, kw=kw) or FakePid()
    )
    sir.spawn_ensure(Path("/rag"), tmp_path)
    assert "--run-and-record" in captured["cmd"] and "ensure" not in captured["cmd"]
    assert captured["kw"]["stdout"] == subprocess.DEVNULL
    assert ("creationflags" in captured["kw"]) or captured["kw"].get("start_new_session")
    assert [p[0] for p in posts] == ["START"]


def test_spawn_ensure_admitted_child_is_below_normal(tmp_path, monkeypatch):
    _admission(monkeypatch, 100000)
    captured = {}
    monkeypatch.setattr(sir.subprocess, "Popen", lambda cmd, **kw: captured.update(kw=kw) or FakePid())
    monkeypatch.setattr(sir.subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000, raising=False)
    monkeypatch.setattr(sir.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(sir.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    niced = []
    fake_os = types.SimpleNamespace(name="nt", nice=niced.append)
    monkeypatch.setattr(sir, "os", fake_os)
    sir.spawn_ensure(Path("/rag"), tmp_path)
    assert captured["kw"]["creationflags"] & 0x4000
    fake_os.name = "posix"
    sir.spawn_ensure(Path("/rag"), tmp_path)
    captured["kw"]["preexec_fn"]()
    assert niced == [sir.POSIX_NICE]


class FakePid:
    pid = 4242


def test_start_notice_follows_popen_and_carries_pid(tmp_path, monkeypatch):
    posts = _admission(monkeypatch, 100000)
    order = []

    def popen(cmd, **kw):
        order.append(("popen", len(posts)))
        return FakePid()

    monkeypatch.setattr(sir.subprocess, "Popen", popen)
    sir.spawn_ensure(Path("/rag"), tmp_path)
    assert order == [("popen", 0)]
    assert len(posts) == 1
    kind, kw = posts[0]
    assert kind == "START" and kw["pids"] == [4242] and "peak" in kw["note"]


def test_failed_popen_posts_nothing(tmp_path, monkeypatch):
    posts = _admission(monkeypatch, 100000)

    def popen(*a, **k):
        raise OSError("no exe")

    monkeypatch.setattr(sir.subprocess, "Popen", popen)
    with pytest.raises(OSError):
        sir.spawn_ensure(Path("/rag"), tmp_path)
    assert posts == []


def test_structural_index_refresh_never_lowers_io_priority():
    source = Path(sir.__file__).read_text(encoding="utf-8")
    assert not any(word in source for word in ("ioprio", "iopolicy", "ionice", "io_priority"))


def test_spawn_ensure_defers_and_records_when_memory_short(tmp_path, monkeypatch):
    posts = _admission(monkeypatch, 9000)  # 2048 + 8192 > 9000
    monkeypatch.setattr(
        sir.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned despite deferral")
    )
    assert sir.spawn_ensure(Path("/rag"), tmp_path) is None
    rec = json.loads((tmp_path / ".structural-index" / "refresh-last.json").read_text(encoding="utf-8"))
    assert "need 10240MB > avail 9000MB" in rec["deferred"]
    assert posts == []


def test_unreadable_memory_defers_and_refresh_reports(tmp_path, monkeypatch):
    _admission(monkeypatch, None, trusted=False)
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    monkeypatch.setattr(
        sir.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned despite deferral")
    )
    assert "deferred" in sir.refresh(tmp_path, 1, env={})


def test_flag_staleness_spawns_nothing_and_flags_cold(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    monkeypatch.setattr(sir, "spawn_ensure", lambda *a: pytest.fail("spawned"))
    monkeypatch.setattr(sir.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    assert "stale" in sir.flag_staleness(tmp_path, env={})
    assert sir.main(["--root", str(tmp_path), "--flag-only"]) == 0
    assert "stale" in capsys.readouterr().out


def test_flag_staleness_silent_when_current_or_off(tmp_path, monkeypatch):
    monkeypatch.setattr(sir, "resolve_index_repo", lambda: Path("/rag"))
    _status(tmp_path, state="fresh")
    assert sir.flag_staleness(tmp_path, env={}) is None
    sir._write_record(tmp_path, {"exit_code": 1, "stderr_tail": []})
    assert "may be stale" in sir.flag_staleness(tmp_path, env={})
    assert sir.flag_staleness(tmp_path, env={sir.KILL_SWITCH: "1"}) is None


def test_main_exits_zero_on_unexpected_error(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(sir, "refresh", boom)
    assert sir.main(["--root", str(tmp_path)]) == 0
    assert "skipped" in capsys.readouterr().out


def _export_command(tmp_path, monkeypatch, registered):
    """The command `run_and_record` starts when the registry names `registered` as the index repo's python."""
    from coordinator_core import machine_resolver

    seen = []

    def popen(cmd, **kwargs):
        seen.append(cmd)
        raise OSError("not started")

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: registered if key == "example_retrieval_repo.python" else None)
    monkeypatch.setattr(sir, "_python", lambda: "own-python")
    monkeypatch.setattr(sir.subprocess, "Popen", popen)
    sir.run_and_record(Path("/rag"), tmp_path)
    return seen[0]


def test_export_runs_under_the_index_repos_registered_interpreter(tmp_path, monkeypatch):
    registered = tmp_path / "python3.14"
    registered.write_text("", encoding="utf-8")
    cmd = _export_command(tmp_path, monkeypatch, str(registered))
    assert cmd[0] == str(registered) and cmd[2] == "ensure"


@pytest.mark.parametrize("registered", [None, "", "/gone/python3.14"])
def test_export_falls_back_to_the_launchers_interpreter(tmp_path, monkeypatch, registered):
    assert _export_command(tmp_path, monkeypatch, registered)[0] == "own-python"
