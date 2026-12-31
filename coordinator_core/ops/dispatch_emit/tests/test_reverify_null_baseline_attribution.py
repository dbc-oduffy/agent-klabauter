"""A failed test leg with `baseline_method` null is recorded `unverified` at the run base, never `pre_existing`,
and stays charged."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import reverify_delivery as rd

RED = "tests/test_a.py::test_old_red"
GREEN = "tests/test_b.py::test_introduced"


def _leg(failing: list[str], **extra) -> dict:
    return {"status": "fail", "failed": len(failing), "failing": failing, "baseline_method": None, "baseline": None, **extra}


def test_failing_ids_are_unverified_and_charged_never_pre_existing(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import landing_retest

    monkeypatch.setattr(landing_retest, "run_base_for", lambda *a, **k: "abc123")
    out = rd.attribute_at_run_base(tmp_path, "run-1", _leg([RED, GREEN, RED]))
    assert out["baseline_method"] == "export"
    assert out["baseline"]["base_sha"] == "abc123"
    assert out["baseline"]["pre_existing"] == []
    assert out["baseline"]["caused"] == []
    assert [u["id"] for u in out["baseline"]["unverified"]] == [RED, GREEN]
    assert all(u["reason"] for u in out["baseline"]["unverified"])
    assert rd.charged_status(out) == "fail"


def test_record_path_without_a_base_leaves_ids_unverified(tmp_path):
    out = rd.attribute_at_run_base(tmp_path, None, _leg([RED]))
    assert out["baseline"]["base_sha"] is None
    assert [u["id"] for u in out["baseline"]["unverified"]] == [RED]
    assert rd.charged_status(out) == "fail"


def test_unattributed_leg_is_charged_without_attribution():
    assert rd.charged_status(_leg([RED])) == "fail"


def test_legs_that_need_no_attribution_pass_through_untouched(tmp_path):
    cases = [
        {"status": "pass", "failing": [], "baseline_method": None},
        _leg([RED], baseline_method="export", baseline={"pre_existing": [RED], "caused": [], "unverified": []}),
        _leg([RED], baseline={"method": rd.NODE_MEASURED_METHOD, "caused": [], "foreign": [RED], "evidence": [RED]}),
        {"status": "fail", "failed": 2, "baseline_method": None},
    ]
    for case in cases:
        assert rd.attribute_at_run_base(tmp_path, None, case) is case
