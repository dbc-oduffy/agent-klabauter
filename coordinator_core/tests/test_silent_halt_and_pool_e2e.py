"""Each repaired path driven through its real entry point at default arguments.

Pool: a real `_ServerContext._serve_queued` admission path under box load 1.0. Door: the production
`door_posix.c` build against a mute server. Ledger: the `review-findings-ledger.py verify` CLI.
Halt record: `completion.on_idle_tick` over an exited claude fire record.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit import failed_fire_halt
from coordinator_core.ops.tests.test_review_findings_ledger import _verify_one
from coordinator_core.ops.workflow_fire import completion
from coordinator_core.ops.workflow_fire.tests.test_unlanded_fire_halts import (  # noqa: F401
    REASON,
    RUN,
    _fire_record,
    _marker,
    _notices,
    _stage,
    _world,
)
from coordinator_core.warm import pool_sizing, server
from coordinator_core.warm.tests.test_door_call_watchdog_posix import (  # noqa: F401
    _install,
    _make_socket_dir,
    _run,
    _socket_path_for,
    _stub_root,
    _WedgedServer,
    prod_door,
    runtime_base,
)
from coordinator_core.warm.tests.test_hook_lane_full_pool import (  # noqa: F401
    _HEAVY_OP,
    _FakeIO,
    _VersionState,
    _ctx,
    _headroom,
    _serve_async,
    _shutdown,
    _wait,
    headroom,
)
from coordinator_core.win_portability import no_console_creationflags

_COMMIT = "ceremony.commit_v2"
_PAST_10S_HOLDER = "review.prep"
_BUSY_BOX_LOAD = 1.0
_DOOR_BOUND_SECS = 60.0
_REAL_SETTINGS_HOME = os.environ.get("COORDINATOR_SETTINGS_HOME")  # trap: `_world` repoints it at a tmp dir the CLI cannot resolve an engine from


def _reply(io: _FakeIO) -> dict:
    return json.loads(io.written[0])


def test_a_box_at_load_one_with_two_heavy_ops_held_admits_a_third(
    headroom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    size = headroom(_headroom(32 * 1024, load=_BUSY_BOX_LOAD))
    assert size > 2
    ctx, heavy = _ctx(tmp_path, monkeypatch, release, hook_io_blocked=False)
    threads = [_serve_async(ctx, _FakeIO(_HEAVY_OP, i)) for i in range(2)]
    try:
        assert _wait(lambda: ctx._admission_gate()._heavy_held >= 2, 5.0), "two heavy ops never held"
        third = _FakeIO("dispatch.ask_stage", 90)
        threads.append(_serve_async(ctx, third))
        assert _wait(lambda: ctx._admission_gate()._heavy_held >= 3, 5.0), "the third heavy op was not admitted"
        assert not third.written, "the third op ran to completion while two holders were still held"
    finally:
        _shutdown(ctx, release, threads)


@pytest.mark.deliberate_wall_clock(reason="a commit parked at the saturation gate until the hung holder ends is the behaviour under test")
@pytest.mark.parametrize("ncpu", [18, 1])
def test_a_commit_arriving_while_one_op_is_held_past_10s_is_admitted(
    headroom, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ncpu: int
) -> None:
    release = threading.Event()
    size = headroom(_headroom(32 * 1024, load=_BUSY_BOX_LOAD, ncpu=ncpu))
    ctx, _heavy = _ctx(tmp_path, monkeypatch, release, hook_io_blocked=False)
    ctx.__dict__["_classify_stalled_holders"] = lambda: (
        ([_PAST_10S_HOLDER], []) if ctx._admission_gate()._heavy_held >= 1 else ([], [])
    )
    holder = _serve_async(ctx, _FakeIO(_HEAVY_OP, 1))
    threads = [holder]
    try:
        assert _wait(lambda: ctx._admission_gate()._heavy_held >= 1, 5.0)
        commit_io = _FakeIO(_COMMIT, 2)
        threads.append(_serve_async(ctx, commit_io))
        if size > 1:
            assert _wait(lambda: bool(commit_io.written), 5.0), "the commit was not answered beside one hung holder"
        else:
            time.sleep(0.5)
            assert not commit_io.written, f"the commit was refused at once at size 1: {commit_io.written}"
            release.set()
            assert _wait(lambda: bool(commit_io.written), 10.0), "the commit never ran after the holder ended"
        reply = _reply(commit_io)
        assert "result" in reply and "error" not in reply, reply
    finally:
        _shutdown(ctx, release, threads)


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.warm_tier
@pytest.mark.deliberate_wall_clock(reason="the production door's call bound is a wall-clock deadline")
@pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary")
def test_a_built_posix_door_against_a_mute_server_exits_inside_60s(
    tmp_path: Path, runtime_base: Path, prod_door: Path
) -> None:
    root = _stub_root(tmp_path, {"door-prod": "raise SystemExit(7)\n"})
    sock_path = _socket_path_for(runtime_base, root)
    _make_socket_dir(sock_path)
    mute = _WedgedServer(sock_path)
    try:
        proc, elapsed = _run(_install(prod_door, tmp_path, "door-prod"), root, runtime_base, {},
                             timeout=_DOOR_BOUND_SECS + 20)
    finally:
        mute.close()
    assert elapsed < _DOOR_BOUND_SECS, (elapsed, proc.stdout, proc.stderr)
    assert proc.returncode != 0
    assert proc.stdout or proc.stderr


def test_review_findings_ledger_verify_on_an_append_sidecar_exits_zero(tmp_path: Path) -> None:
    sidecar, _ = _verify_one(tmp_path, "head\nline\n", "head\nline\nadded\n", "line", "line\nadded")
    script = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "review-findings-ledger.py"
    env = {k: v for k, v in os.environ.items() if k != "COORDINATOR_SETTINGS_HOME"}
    if _REAL_SETTINGS_HOME:
        env["COORDINATOR_SETTINGS_HOME"] = _REAL_SETTINGS_HOME
    env["COORDINATOR_ENGINE_ROOT"] = str(script.parents[2])
    proc = subprocess.run(
        [sys.executable, str(script), "--root", str(tmp_path), "verify", "--sidecar", str(sidecar)],
        capture_output=True, text=True, timeout=60, env=env, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_an_exited_claude_fire_refreshed_by_the_idle_tick_leaves_halted_json_and_a_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stage(tmp_path)
    _fire_record(tmp_path, json.dumps({"halted_by": "refusal", "reason": REASON}))
    monkeypatch.setattr(failed_fire_halt, "start_commit", lambda *a, **k: True)
    assert _marker(tmp_path) is None
    completion.on_idle_tick([tmp_path], clock=lambda: 100.0)
    marker = _marker(tmp_path)
    assert marker is not None and marker["status"] == "halted" and marker["halted"] == "refusal"
    assert (record_dir(tmp_path, RUN) / "halted.json").is_file()
    [line] = _notices(tmp_path)
    assert line["run_id"] == RUN and REASON in line["reason"]
