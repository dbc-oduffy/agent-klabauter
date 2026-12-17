"""A re-run overlay that finished with a verdict still keyed to another landing ends the wait with a reason, not a deadline."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import land_deadline

RUN = "ask-test-d82b64"
MEASURED = {"sha": "a" * 40, "base_sha": "b" * 40, "blobs": {"p.py": "c" * 40}}


def _stale() -> "cov.OverlayVerdict":
    return cov.OverlayVerdict("mismatch", "the overlay verdict was keyed to a different landing set blobs", ("tests/test_p.py",))


def test_finished_unmatchable_verdict_returns_mismatch_naming_remeasure(tmp_path, monkeypatch):
    stats = iter([None, (1, 1)] + [(1, 1)] * 50)
    monkeypatch.setattr(cov, "_verdict_stat", lambda root, run_id: next(stats))
    monkeypatch.setattr(cov, "check_verdict", lambda root, run_id, measured, git_root=None: _stale())

    def child(engine, script, argv):
        cov._release_inflight(tmp_path, RUN)
        return True

    out = cov.reverify_on_mismatch(tmp_path, RUN, MEASURED, _stale(), spawn=child)
    assert out.verdict == "mismatch"
    assert "cannot match this landing" in out.detail and "dispatch.measured_rev" in out.detail


def test_a_live_child_still_parks_at_the_deadline(tmp_path, monkeypatch):
    stats = iter([None, (1, 1)] + [(1, 1)] * 50)
    monkeypatch.setattr(cov, "_verdict_stat", lambda root, run_id: next(stats))
    monkeypatch.setattr(cov, "check_verdict", lambda root, run_id, measured, git_root=None: _stale())
    monkeypatch.setattr(cov, "REVERIFY_STEP_SECS", 0.3)
    with pytest.raises(land_deadline.LandDeadlineExceeded):
        cov.reverify_on_mismatch(tmp_path, RUN, MEASURED, _stale(), spawn=lambda *a: True)
