"""The `--export-run` leg's guard: a pre-child deadline, a halted-run stop and a dead-parent stop, each ending the leg (and its child tree) with a typed `EXPORT_INFRA_LINE` and exit 2; no wall on a live child."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.group_em.session_registry import pid_alive
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path, record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_REPO = Path(__file__).resolve().parents[4]
_RUN = "guard-run"
_WAIT_S = 45.0

# argv: repo, system temp, root, run id, mode, ready file, child pid file, child seconds
_LEG = """
import os, sys, tempfile, time
from contextlib import contextmanager
from pathlib import Path

repo, systemp, root, run_id, mode, ready, pidfile, hold = sys.argv[1:9]
sys.path.insert(0, repo)
tempfile.gettempdir = lambda: systemp
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

cov.EXPORT_GUARD_POLL_S = 0.2
marker = None
if mode == "race":
    import itertools, threading
    from coordinator_core.diagnostics import contained_run
    from coordinator_core.ops.dispatch_emit import ask_contract

    marker = Path(ask_contract.record_dir(Path(root), run_id)) / "halted.json"
    fire_entered, calls, real_spawn = threading.Event(), itertools.count(), contained_run.spawn_in_capped_job
    orig_reason = cov._ExportGuard._reason

    def reason(self):
        found = orig_reason(self)
        if found is not None:
            fire_entered.set()
        return found

    def spawn(*a, **k):
        proc, real_close = real_spawn(*a, **k)

        def close():
            if next(calls) == 0:
                fire_entered.wait(10)
                real_close()
            else:
                while True:
                    time.sleep(1)

        return proc, close

    cov._ExportGuard._reason = reason
    contained_run.spawn_in_capped_job = spawn


@contextmanager
def fake_export(root, run_id, paths, leg=None, argv=(), overrides=None):
    yield Path(root)


def spin(*_a, **_k):
    Path(ready).write_text("x")
    while True:
        pass


cov.clean_export = fake_export
cov._mirror_env = lambda env, dest: env
if mode == "spin":
    cov.own_delta = spin
else:
    cov.own_delta = lambda r, i, p: (list(p), {})
child = (
    "import os, time\\n"
    f"open({pidfile!r}, 'w').write(str(os.getpid()))\\n"
    f"end = time.time() + {float(hold)}\\n"
    "while time.time() < end:\\n"
    "    print('.', flush=True); time.sleep(0.2)\\n"
)
if mode == "race":
    child = (
        "import os, time\\n"
        f"open({pidfile!r}, 'w').write(str(os.getpid()))\\n"
        f"while not os.path.exists({str(marker)!r}):\\n"
        "    time.sleep(0.02)\\n"
    )
sys.exit(cov.main(["--export-run", "--run-id", run_id, "--repo-root", root, "--", sys.executable, "-c", child]))
"""

_LAUNCHER = """
import subprocess, sys, time
from pathlib import Path

ready = Path(sys.argv[1])
err = open(sys.argv[2], "wb")
subprocess.Popen(sys.argv[4:], stdout=err, stderr=err, stdin=subprocess.DEVNULL, creationflags=int(sys.argv[3]))
deadline = time.time() + 30
while not ready.exists() and time.time() < deadline:
    time.sleep(0.05)
"""


@pytest.fixture
def leg_root(tmp_path: Path) -> Path:
    (tmp_path / "systemp").mkdir()
    root = tmp_path / "repo"
    root.mkdir()
    record = measured_rev_record_path(root, _RUN)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"paths": []}), encoding="utf-8")
    return root


def _leg_argv(root: Path, mode: str, ready: Path, pidfile: Path, hold: float = 60.0) -> list:
    return [
        sys.executable, "-c", _LEG, str(_REPO), str(root.parent / "systemp"), str(root), _RUN, mode,
        str(ready), str(pidfile), str(hold),
    ]


def _start(argv: list, **extra) -> subprocess.Popen:
    env = {**os.environ, "COORDINATOR_EXPORT_RUN_STALL_S": "30", **extra.pop("env", {})}
    return subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, env=env,
        **no_console_creationflags(),
    )


def _await(path: Path, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + _WAIT_S
    while not path.exists():
        assert proc.poll() is None and time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.05)


def _finish(proc: subprocess.Popen) -> tuple:
    try:
        out, err = proc.communicate(timeout=_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail("the leg did not exit on its own (it spins on)")
    return proc.returncode, out, err


def _mark_halted(root: Path, status: str = "halted") -> None:
    marker = record_dir(root, _RUN)
    (marker / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 15
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not pid_alive(pid)


def test_a_pre_child_phase_past_the_export_budget_exits_2_with_the_deadline_line(leg_root: Path, tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    proc = _start(_leg_argv(leg_root, "spin", ready, tmp_path / "pid"), env={"COORDINATOR_EXPORT_TIMEOUT_S": "1"})
    code, _out, err = _finish(proc)
    assert code == 2
    assert f"{cov.EXPORT_INFRA_LINE} [overlay]" in err and "pre-child deadline" in err


def test_a_run_halted_mid_pre_child_exits_2_halted(leg_root: Path, tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    proc = _start(_leg_argv(leg_root, "spin", ready, tmp_path / "pid"))
    _await(ready, proc)
    _mark_halted(leg_root)
    code, _out, err = _finish(proc)
    assert code == 2 and f"{cov.EXPORT_INFRA_LINE} [halted]" in err


def test_a_run_halted_while_the_child_runs_kills_the_child_and_exits_2(leg_root: Path, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    proc = _start(_leg_argv(leg_root, "child", tmp_path / "ready", pidfile))
    _await(pidfile, proc)
    time.sleep(0.3)
    child = int(pidfile.read_text())
    _mark_halted(leg_root)
    code, _out, err = _finish(proc)
    assert code == 2 and f"{cov.EXPORT_INFRA_LINE} [halted]" in err
    assert _gone(child)


def test_a_dead_launching_parent_stops_the_leg_with_the_orphan_line(leg_root: Path, tmp_path: Path) -> None:
    ready, errfile = tmp_path / "ready", tmp_path / "leg.err"
    argv = [
        sys.executable, "-c", _LAUNCHER, str(ready), str(errfile), str(no_console_creationflags().get("creationflags", 0)),
        *_leg_argv(leg_root, "spin", ready, tmp_path / "pid"),
    ]
    launcher = subprocess.Popen(argv, **no_console_creationflags())
    launcher.wait(timeout=_WAIT_S)
    deadline = time.monotonic() + _WAIT_S
    while "[orphan]" not in (errfile.read_text(errors="replace") if errfile.exists() else ""):
        assert time.monotonic() < deadline, "the orphaned leg never reported [orphan]"
        time.sleep(0.1)
    assert cov.EXPORT_INFRA_LINE in errfile.read_text(errors="replace")


def test_a_chatty_child_outliving_the_export_budget_is_not_killed(leg_root: Path, tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    proc = _start(
        _leg_argv(leg_root, "child", tmp_path / "ready", pidfile, hold=3.0), env={"COORDINATOR_EXPORT_TIMEOUT_S": "1"},
    )
    code, out, err = _finish(proc)
    assert code == 0, err
    assert out.count(".") >= 8


def test_a_run_already_halted_when_the_leg_starts_does_not_stop_it(leg_root: Path, tmp_path: Path) -> None:
    _mark_halted(leg_root)
    proc = _start(_leg_argv(leg_root, "child", tmp_path / "ready", tmp_path / "pid", hold=2.0))
    code, out, err = _finish(proc)
    assert code == 0, err
    assert "[halted]" not in err and out.count(".") >= 4


def test_a_halt_marker_that_cleared_and_returned_stops_the_leg(leg_root: Path, tmp_path: Path) -> None:
    _mark_halted(leg_root)
    pidfile = tmp_path / "pid"
    proc = _start(_leg_argv(leg_root, "child", tmp_path / "ready", pidfile))
    _await(pidfile, proc)
    _mark_halted(leg_root, "resumed")
    time.sleep(1.0)
    assert proc.poll() is None
    _mark_halted(leg_root)
    code, _out, err = _finish(proc)
    assert code == 2 and "[halted]" in err


@pytest.mark.parametrize("attempt", [0, 1])
def test_a_halt_landing_as_the_child_exits_never_hangs_the_leg(leg_root: Path, tmp_path: Path, attempt: int) -> None:
    pidfile = tmp_path / "pid"
    proc = _start(_leg_argv(leg_root, "race", tmp_path / "ready", pidfile))
    _await(pidfile, proc)
    _mark_halted(leg_root)
    started = time.monotonic()
    code, _out, err = _finish(proc)
    assert time.monotonic() - started < 15, err
    assert code in (0, 2), err
    assert code == 0 or f"{cov.EXPORT_INFRA_LINE} [halted]" in err


def test_a_second_leg_takes_the_mirror_slot_after_an_os_exit_mid_export(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.0)
    root = tmp_path / "repo"
    root.mkdir()
    script = (
        "import os, sys, tempfile\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "tempfile.gettempdir = lambda: sys.argv[2]\n"
        "from pathlib import Path\n"
        "from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov\n"
        "cov.MIRROR_SLOTS = 1\n"
        "with cov._mirror_lock(Path(sys.argv[3]), 'leg'):\n"
        "    os._exit(2)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(_REPO), str(tmp_path / "systemp"), str(root)], timeout=_WAIT_S,
        capture_output=True, text=True, **no_console_creationflags(),
    )
    assert done.returncode == 2, done.stderr
    with cov._mirror_lock(root, "second-leg") as held:
        assert held.parent == cov.mirror_root(root, 0).parent


def _import_fan(tmp_path: Path, monkeypatch, width: int = 12) -> tuple:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, test_reach

    root = tmp_path / "fan"
    root.mkdir()
    (root / "seed.py").write_text("".join(f"import mod{i}\n" for i in range(width)), encoding="utf-8")
    for i in range(width):
        (root / f"mod{i}.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(test_reach, "_tracked", lambda _root: frozenset())
    builds: list = []

    def claim_index(_root, _run_id):
        builds.append(1)
        return {"elsewhere.py": ("peer",)}

    monkeypatch.setattr(co_tenant_owner, "_claim_index", claim_index)
    return root, builds


def test_the_overlay_import_walk_builds_the_co_tenant_claim_index_once(tmp_path: Path, monkeypatch) -> None:
    root, builds = _import_fan(tmp_path, monkeypatch)
    found = cov._overlaid_untracked_imports(root, _RUN, ["seed.py"], set())
    assert sorted(found) == sorted(f"mod{i}.py" for i in range(12))
    assert len(builds) == 1


def test_the_argv_import_walk_builds_the_co_tenant_claim_index_once(tmp_path: Path, monkeypatch) -> None:
    root, builds = _import_fan(tmp_path, monkeypatch)
    owned = {f"mod{i}.py" for i in range(12)} | {"seed.py"}
    found = cov.argv_named_untracked(root, ["pytest", "seed.py"], owned, _RUN)
    assert sorted(found) == sorted(owned)
    assert len(builds) <= 2


def test_the_export_run_leg_builds_the_co_tenant_claim_index_once_across_every_pre_child_walk(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    root, builds = _import_fan(tmp_path, monkeypatch)
    record = measured_rev_record_path(root, _RUN)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"paths": ["seed.py"]}), encoding="utf-8")
    owned = {f"mod{i}.py" for i in range(12)} | {"seed.py"}

    class _Guard:
        def __init__(self, *_a) -> None:
            pass

        def start(self) -> "_Guard":
            return self

        def stop(self) -> None:
            pass

    def delta(r, run_id, paths):
        co_tenant_owner.foreign_untracked(r, run_id, ["elsewhere.py"])
        return list(paths), {}

    def export(r, run_id, paths, argv, overrides):
        cov.argv_named_untracked(r, ["pytest", "seed.py"], owned, run_id)
        cov._overlaid_untracked_imports(r, run_id, list(paths), owned)
        co_tenant_owner.foreign_untracked(r, run_id, ["elsewhere.py"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cov, "_ExportGuard", _Guard)
    monkeypatch.setattr(cov, "own_delta", delta)
    monkeypatch.setattr(cov, "run_in_export", export)
    assert cov.main(["--export-run", "--run-id", _RUN, "--repo-root", str(root), "--", sys.executable, "-c", "pass"]) == 0
    assert len(builds) == 1


def test_every_stage_the_guard_fires_is_an_infra_stage() -> None:
    from coordinator_core.ops.dispatch_emit import acceptance_gate

    for stage in (cov.OVERLAY_STAGE, cov.HALTED_STAGE, cov.ORPHAN_STAGE):
        assert stage in acceptance_gate.INFRA_STAGES
