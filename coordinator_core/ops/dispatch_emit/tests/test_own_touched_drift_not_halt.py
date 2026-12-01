"""Measured-rev drift confined to paths the run declared and touched, with no peer holding them, does not
halt a no-review test leg as ``test-infra``; drift a peer holds, an untouched path or a green leg still refuses."""

from __future__ import annotations

import json
from types import SimpleNamespace

from coordinator_core.ops.dispatch_emit import drift_attribution, measured_rev, peer_hunk_gate
from coordinator_core.ops.dispatch_emit import terminal_commit_refusals as refusals
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests.test_test_leg_error_not_drift import (
    LEG_ERROR,
    RID,
    VERDICT,
    _drifted_run,
)

LEDGER = SimpleNamespace(items=[1], all_of_pm_ask=False)


def _run(tmp_path, *, declared=("a.py",), touched=("a.py",)):
    run_dir = _drifted_run(tmp_path)
    (run_dir / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": list(declared)}]}))
    measured_rev.touched_record_path(tmp_path, RID).write_text(json.dumps(list(touched)))
    return run_dir


def _refusal(tmp_path, run_dir, review=LEG_ERROR):
    return refusals._measured_rev_drift_refusal(run_dir, tmp_path, VERDICT, LEDGER, review)


def test_own_touched_declared_drift_does_not_halt_a_no_review_leg(tmp_path):
    assert _refusal(tmp_path, _run(tmp_path)) is None


def test_a_declared_path_the_run_never_touched_still_halts(tmp_path):
    refusal = _refusal(tmp_path, _run(tmp_path, touched=("other.py",)))
    assert refusal["refused"] == "test-infra"
    assert "a.py" in refusal["test_infra"]["reason"]


def test_a_live_peer_footprint_on_the_path_keeps_it_foreign(tmp_path, monkeypatch):
    run_dir = _run(tmp_path)
    monkeypatch.setattr(measured_rev, "live_overlap", lambda *a, **k: {"a.py": ["peer-run"]})
    assert _refusal(tmp_path, run_dir)["refused"] == "test-infra"


def test_a_co_declaring_peer_hold_keeps_it_foreign(tmp_path, monkeypatch):
    run_dir = _run(tmp_path)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [("a.py", "peer-run")])
    assert _refusal(tmp_path, run_dir)["refused"] == "test-infra"


def test_an_unreadable_peer_scan_fails_closed(tmp_path, monkeypatch):
    run_dir = _run(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", boom)
    assert drift_attribution.own_touched(tmp_path, run_dir, ["a.py"]) == []
    assert _refusal(tmp_path, run_dir)["refused"] == "test-infra"


def test_a_green_leg_still_drifts_on_an_own_touched_path(tmp_path):
    for review in (None, {}):
        refusal = _refusal(tmp_path, _run(tmp_path), review)
        assert refusal["refused"] == "ledger-unmet"


def test_only_the_own_touched_path_is_cleared_from_a_mixed_drift(tmp_path):
    (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
    run_dir = _run(tmp_path, declared=("a.py", "b.py"))
    record = measured_rev_record_path(tmp_path, RID)
    blobs = json.loads(record.read_text())
    from coordinator_core.git import commit

    blobs["blobs"]["b.py"] = commit.checkin_blob_sha(tmp_path, "b.py")
    record.write_text(json.dumps(blobs))
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    refusal = _refusal(tmp_path, run_dir)
    assert refusal["refused"] == "test-infra"
    assert refusal["test_infra"]["reason"] == "measured-rev-drift: b.py"
