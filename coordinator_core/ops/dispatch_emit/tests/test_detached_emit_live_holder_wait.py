"""A detached emit meeting a live holder of the run's emit record waits for the script; it never writes a halt."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import detached_emit, emit_failure, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

RUN = "warp-live-holder-20261217T000000-abc123"


@pytest.fixture
def root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.fixture
def sleeper():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.time() + 5
        while minted_run.process_birth(proc.pid) is None and time.time() < deadline:
            time.sleep(0.02)
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _params(root: Path) -> Path:
    path = root / "scratch" / "warp" / "defer-params-x.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ask": "x", "preminted_run_id": RUN}), encoding="utf-8")
    return path


def _script(root: Path) -> Path:
    path = root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script\n", encoding="utf-8")
    return path


def _hold(root: Path, proc) -> None:
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"pid": proc.pid, "tid": 1, "run_id": RUN, "token": "t", "birth": minted_run.process_birth(proc.pid)}
    path.write_text(json.dumps(record), encoding="utf-8")


def _no_halt(root: Path) -> None:
    assert not (record_dir(root, RUN) / "halted.json").exists()
    assert not (record_dir(root, RUN) / detached_emit.FAILURES_FILE).exists()


def _later(seconds: float, fn) -> threading.Thread:
    thread = threading.Thread(target=lambda: (time.sleep(seconds), fn()), daemon=True)
    thread.start()
    return thread


def test_the_script_appearing_during_the_wait_returns_0_with_no_halt(root, sleeper):
    _hold(root, sleeper)
    thread = _later(0.3, lambda: _script(root))
    calls: list = []
    assert detached_emit.run(root, RUN, 0, _params(root), emit=lambda p, r: calls.append(p), poll_s=0.02) == 0
    thread.join()
    assert calls == []
    _no_halt(root)
    assert not (root / emit_failure.REFUSAL_LOG_REL).exists()


def test_a_holder_that_never_writes_the_script_is_a_flag_not_a_halt(root, sleeper):
    _hold(root, sleeper)
    calls: list = []
    assert detached_emit.run(
        root, RUN, 0, _params(root), emit=lambda p, r: calls.append(p), poll_s=0.02, live_holder_cap_s=0.2
    ) == 1
    assert calls == []
    _no_halt(root)
    assert not (root / emit_failure.REFUSAL_LOG_REL).exists()
    lines = (root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8").splitlines()
    assert sum("CHILD FAILED" in line for line in lines) == 1
    assert minted_run._read_emit_record(minted_run._emit_record_path(root, RUN))["pid"] == sleeper.pid


def test_a_holder_that_dies_without_the_script_is_replaced_and_the_emit_runs(root):
    gone = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    gone.wait()
    _hold(root, gone)
    seen: list = []

    def emit(params, r):
        seen.append(minted_run._read_emit_record(minted_run._emit_record_path(r, RUN))["pid"])
        _script(r)
        return {"run_id": RUN}

    assert detached_emit.run(root, RUN, 0, _params(root), emit=emit, poll_s=0.02) == 0
    assert seen == [os.getpid()]
    _no_halt(root)


def test_the_live_path_child_script_exits_0_beside_a_live_holder(root, sleeper):
    _hold(root, sleeper)
    params = _params(root)
    script = Path(detached_emit.__file__)
    env = {**os.environ, "PYTHONPATH": str(script.parents[3])}
    thread = _later(0.3, lambda: _script(root))
    done = subprocess.run(
        [sys.executable, str(script), str(root), RUN, "0", str(params)],
        env=env, cwd=str(root), capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    thread.join()
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (record_dir(root, RUN) / "halted.json").exists()
