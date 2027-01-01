"""dispatch.test_leg measures off the op's dispatch deadline: a `measuring` refusal, then the judged result."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import dispatch_test_leg as leg
from coordinator_core.ops.review_mint import execute_review as er
from coordinator_core.ops.review_mint.tests.test_execute_review import _ratio_review
from coordinator_core.ops.review_mint.tests.test_execute_review_op_entry import _compose, _with_op
from coordinator_core.ops.tests.test_dispatch_test_leg import PLAN_ID, _git, _repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_RESULT = {"status": "pass", "status_after": "pass", "tests_run": 4, "tests_failed": 0, "failing": []}


def _manifest(root: Path, monkeypatch) -> Path:
    run = root / "state" / "warp" / "run-off"
    run.mkdir(parents=True)
    manifest = run / "manifest.json"
    manifest.write_text(json.dumps({"plan_id": PLAN_ID, "run_id": "run-off", "review_declared_paths": []}), encoding="utf-8")
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *_a, **_k: ["test_prod.py"])
    return manifest


def _slow_child(delay_s: float, result: dict):
    """A `_start_detached_measurement` stand-in: a real detached child that writes `result` after `delay_s`."""
    code = (
        "import sys, time, json, pathlib\n"
        f"time.sleep({delay_s})\n"
        f"pathlib.Path(sys.argv[1]).write_text(json.dumps({result!r}))\n"
    )

    def start(root, plan_file, targets, out, lock):
        out.unlink(missing_ok=True)
        child = subprocess.Popen([sys.executable, "-c", code, str(out)], stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        leg._CHILDREN[child.pid] = child
        lock.write_text(json.dumps({"pid": child.pid, "started_at": leg.datetime.now(leg.timezone.utc).isoformat()}), encoding="utf-8")

    return start


def _call(root: Path, manifest: Path, sha: str) -> dict:
    return leg._test_leg({"plan_path": str(manifest), "run_base_sha": sha, "repo_root": str(root), "wait": True})


@pytest.mark.deliberate_wall_clock(reason="the measurement sleeps past the backstop; the first answer must come before it")
def test_a_long_measurement_returns_measuring_inside_the_backstop_then_the_judged_result(tmp_path, monkeypatch):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _manifest(root, monkeypatch)
    monkeypatch.setattr(leg, "_start_detached_measurement", _slow_child(1.5, _RESULT))
    backstop = ipc._timeout_for("dispatch.test_leg")
    assert "dispatch.test_leg" not in ipc._OP_TIMEOUT_OVERRIDES

    started = time.monotonic()
    with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
        _call(root, manifest, sha)
    assert time.monotonic() - started < backstop
    lock = json.loads((manifest.parent / "test-leg.measure.lock").read_text(encoding="utf-8"))
    assert isinstance(lock["pid"], int) and lock["started_at"]

    with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
        _call(root, manifest, sha)

    child = leg._CHILDREN[lock["pid"]]
    child.wait(timeout=30)
    out = _call(root, manifest, sha)
    assert (out["verdict"], out["findings"]) == ("APPROVED", 0)
    record = json.loads((manifest.parent / "test-leg.json").read_text(encoding="utf-8"))
    assert record["tests_run"] == 4 and record["measured_at"]
    assert not (manifest.parent / "test-leg.measure.lock").exists()
    # The recorded verdict is now served without a new child.
    monkeypatch.setattr(leg, "_start_detached_measurement", lambda *a, **k: pytest.fail("re-spawned"))
    assert _call(root, manifest, sha)["verdict"] == "APPROVED"


def test_a_child_that_exits_without_a_result_is_a_typed_failure_and_the_next_call_restarts(tmp_path, monkeypatch):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _manifest(root, monkeypatch)
    started: list = []

    def start(root_, plan_file, targets, out, lock):
        child = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        leg._CHILDREN[child.pid] = child
        child.wait(timeout=30)
        lock.write_text(json.dumps({"pid": child.pid, "started_at": leg.datetime.now(leg.timezone.utc).isoformat()}), encoding="utf-8")
        started.append(child.pid)

    monkeypatch.setattr(leg, "_start_detached_measurement", start)
    with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
        _call(root, manifest, sha)
    with pytest.raises(CallerFacingValidationError, match="exited without a result"):
        _call(root, manifest, sha)
    with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
        _call(root, manifest, sha)
    assert len(started) == 2


def test_a_measurement_older_than_the_run_base_is_not_judged(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    sha = _git(root, "rev-parse", "HEAD")
    manifest = _manifest(root, monkeypatch)
    out = manifest.parent / "test-leg.measure.json"
    out.write_text(json.dumps(_RESULT), encoding="utf-8")
    old = time.time() - 3600
    import os

    os.utime(out, (old, old))
    monkeypatch.setattr(leg, "_start_detached_measurement", lambda *a, **k: None)
    with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
        leg._detached_measurement(root, manifest, ["test_prod.py"], leg.datetime.now(leg.timezone.utc))


def _wave_block() -> str:
    return dict(_compose(_with_op(_ratio_review(), per="run")))["Review wave"]


def test_the_composed_measuring_poll_reads_no_clock():
    block = _wave_block()
    assert leg.MEASURING_MARKER in block
    for forbidden in ("Date.now", "new Date", "performance.now", "Math.random"):
        assert forbidden not in block


def _run_thunk(replies):
    """Run the emitted wave under node; `replies` entries are a value, or {"throw": text} for a rejected engineOp."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    body = "\n".join(ln for ln in _wave_block().splitlines() if not ln.lstrip().startswith("phase("))
    prep = {"verdict": "SINGLE", "product_files": 1, "slices": [], "whole_diff_path": "d/w.diff",
            "whole_diff_sidecars": {"personas": []}}
    script = (
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; let _calls = 0;\n"
        f"const _replies = {json.dumps(replies)};\n"
        "const engineOp = Object.assign(async () => { const r = _replies[_calls++] ?? null; "
        "if (r && r.throw) throw new Error(r.throw); return r; }, { directRun: true });\n"
        "const log = () => {};\n"
        "const agent = async () => ({ verdict: 'APPROVED' });\n"
        "const parallel = (fns) => Promise.all(fns.map(f => f()));\n"
        f"(async () => {{ {body}\n console.log(JSON.stringify({{ calls: _calls, wave: _reviewWave, notRun: _waveNotRun }})); }})();"
    )
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def test_the_test_leg_thunk_polls_through_measuring_to_the_measured_reply(monkeypatch):
    monkeypatch.setattr(er, "_MEASURING_POLL_FIRST_MS", 1)
    monkeypatch.setattr(er, "_MEASURING_POLL_CEILING_MS", 2)
    busy = {"throw": f"{leg.MEASURING_MARKER} (test_leg_run started); re-call"}
    result = _run_thunk([busy, busy, busy, {"verdict": "APPROVED"}])
    assert result["calls"] == 4
    assert result["wave"][-1] == {"verdict": "APPROVED"}
    assert not [n for n in result["notRun"] if n["agent_type"] == "dispatch.test_leg"]


def test_a_typed_refusal_other_than_measuring_is_not_polled(monkeypatch):
    monkeypatch.setattr(er, "_MEASURING_POLL_FIRST_MS", 1)
    result = _run_thunk([{"throw": "dispatch.test_leg: the plan names no test targets"}] * 5)
    assert result["calls"] == 1
    entries = [n for n in result["notRun"] if n["agent_type"] == "dispatch.test_leg"]
    assert len(entries) == 1 and "names no test targets" in entries[0]["reason"]


def test_a_live_child_older_than_the_leg_timeout_is_killed_before_the_replacement_starts(tmp_path, monkeypatch):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _manifest(root, monkeypatch)
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                           **({} if sys.platform == "win32" else {"start_new_session": True}))
    leg._CHILDREN[old.pid] = old
    stale = leg.datetime.now(leg.timezone.utc) - timedelta(seconds=leg.LEG_TIMEOUT_S + 60)
    (manifest.parent / "test-leg.measure.lock").write_text(
        json.dumps({"pid": old.pid, "started_at": stale.isoformat()}), encoding="utf-8")
    started = []
    monkeypatch.setattr(leg, "_start_detached_measurement", lambda *a, **k: started.append(a))
    try:
        with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
            _call(root, manifest, sha)
        assert old.poll() is not None
        assert len(started) == 1
    finally:
        if old.poll() is None:
            old.kill()
        leg._CHILDREN.pop(old.pid, None)


def test_a_live_child_younger_than_the_leg_timeout_is_left_running(tmp_path, monkeypatch):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _manifest(root, monkeypatch)
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    leg._CHILDREN[old.pid] = old
    (manifest.parent / "test-leg.measure.lock").write_text(
        json.dumps({"pid": old.pid, "started_at": leg.datetime.now(leg.timezone.utc).isoformat()}), encoding="utf-8")
    monkeypatch.setattr(leg, "_start_detached_measurement", lambda *a, **k: pytest.fail("restarted"))
    try:
        with pytest.raises(CallerFacingValidationError, match=leg.MEASURING_MARKER):
            _call(root, manifest, sha)
        assert old.poll() is None
    finally:
        old.kill()
        old.wait()
        leg._CHILDREN.pop(old.pid, None)
