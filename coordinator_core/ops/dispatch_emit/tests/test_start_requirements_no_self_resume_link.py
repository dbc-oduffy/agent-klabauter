"""An in-place rebuild of a minted run (edfccb) records no resume link to itself, so the ledger does not refuse it."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import op
from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

RUN = "warp-2026-12-17-fix-person-mint-input-manifest-reds-930a71-20261217T211124-edfccb"


@pytest.mark.parametrize("key", ["resumes_ask", "resumed_from"])
def test_a_run_resuming_itself_passes_no_resumed_from(tmp_path, monkeypatch, key):
    seen = {}
    monkeypatch.setattr(op, "_resume_halt_marker", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "start", lambda root, run_id, **kw: seen.update(kw) or tmp_path)
    op._start_requirements({"root": str(tmp_path), "run_id": RUN, key: RUN}, all_of_pm_ask=False)
    assert seen["resumed_from"] is None


def test_a_run_resuming_another_keeps_the_link(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(op, "_resume_halt_marker", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "start", lambda root, run_id, **kw: seen.update(kw) or tmp_path)
    op._start_requirements({"root": str(tmp_path), "run_id": RUN, "resumes_ask": "ask-1-prior"}, all_of_pm_ask=False)
    assert seen["resumed_from"] == "ask-1-prior"


def test_an_in_place_rebuild_under_a_new_engine_does_not_close_its_own_run(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run

    closed = []
    monkeypatch.setattr(halted_run, "ran_under_engine", lambda rd: "old-engine")
    monkeypatch.setattr(halt_resume_record, "engine_sha", lambda: "new-engine")
    monkeypatch.setattr(halted_run, "mark_superseded_by_refire", lambda *a, **k: closed.append(k) or True)
    assert op._closed_for_fresh_refire(tmp_path, RUN, RUN) is False
    assert op._closed_for_fresh_refire(tmp_path, RUN, "warp-successor-run") is True
    assert closed == [closed[0]] and closed[0]["successor"] == "warp-successor-run"
