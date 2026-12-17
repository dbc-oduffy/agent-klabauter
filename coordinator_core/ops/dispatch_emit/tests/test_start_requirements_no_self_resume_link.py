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
