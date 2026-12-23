"""A failed test leg with `baseline_method` null is attributed at the run base: base-red ids are `pre_existing`
flags, base-green ids are `caused` and keep the run charged, an unmeasurable id stays `unverified` (charged)."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import reverify_delivery as rd

RED = "tests/test_a.py::test_old_red"
RED2 = "tests/test_a.py::test_old_red_two"
GREEN = "tests/test_b.py::test_introduced"


def _leg(failing: list[str], **extra) -> dict:
    return {"status": "fail", "failed": len(failing), "failing": failing, "baseline_method": None, "baseline": None, **extra}


def _measure(red: set[str]):
    calls: list[list[str]] = []

    def measure(ids):
        calls.append(list(ids))
        return set(ids), set(ids) & red

    measure.calls = calls
    return measure


def test_split_base_red_and_green_charges_only_the_caused_id():
    measure = _measure({RED, RED2})
    out = rd.attribute_null_baseline(_leg([RED, GREEN, RED2]), measure, "abc123")
    assert out["baseline_method"] == "export"
    assert out["baseline"]["pre_existing"] == [RED, RED2]
    assert out["baseline"]["caused"] == [GREEN]
    assert out["baseline"]["base_sha"] == "abc123"
    assert rd.charged_status(out) == "fail"
    assert measure.calls == [[RED, GREEN, RED2]]


def test_all_base_red_passes_with_the_flag_recorded():
    out = rd.attribute_null_baseline(_leg([RED, RED2]), _measure({RED, RED2}), "abc123")
    assert out["baseline"]["pre_existing"] == [RED, RED2]
    assert out["baseline"]["caused"] == []
    assert rd.charged_status(out) == "pass"


def test_all_base_green_stays_charged():
    out = rd.attribute_null_baseline(_leg([GREEN]), _measure(set()))
    assert out["baseline"]["caused"] == [GREEN]
    assert rd.charged_status(out) == "fail"


def test_id_absent_at_base_is_caused():
    out = rd.attribute_null_baseline(_leg([RED, GREEN]), lambda ids: ({RED}, {RED}))
    assert out["baseline"]["pre_existing"] == [RED]
    assert out["baseline"]["caused"] == [GREEN]
    assert rd.charged_status(out) == "fail"


def test_unmeasured_ids_are_unverified_and_charged():
    for measure in (None, lambda ids: None, lambda ids: (_ for _ in ()).throw(RuntimeError("mirror busy"))):
        out = rd.attribute_null_baseline(_leg([RED]), measure)
        assert out["baseline"]["pre_existing"] == []
        assert [u["id"] for u in out["baseline"]["unverified"]] == [RED]
        assert rd.charged_status(out) == "fail"


def test_unattributed_leg_is_charged_without_attribution():
    assert rd.charged_status(_leg([RED])) == "fail"


def test_legs_that_need_no_attribution_pass_through_untouched():
    measure = _measure({RED})
    cases = [
        {"status": "pass", "failing": [], "baseline_method": None},
        _leg([RED], baseline_method="export", baseline={"pre_existing": [RED], "caused": [], "unverified": []}),
        _leg([RED], baseline={"method": rd.NODE_MEASURED_METHOD, "caused": [], "foreign": [RED], "evidence": [RED]}),
        {"status": "fail", "failed": 2, "baseline_method": None},
    ]
    for case in cases:
        assert rd.attribute_null_baseline(case, measure) is case
    assert measure.calls == []


def test_attributed_leg_clears_the_ledger_readers_only_with_a_measured_base_log(tmp_path):
    from coordinator_core.completion_receipts.verdict import baseline_clears

    log = tmp_path / "null-baseline.log"
    log.write_text(f"FAILED {RED} - boom\nFAILED {RED2} - boom\n", encoding="utf-8")
    measure = _measure({RED, RED2})
    measure.base_log, measure.base_root = str(log), str(tmp_path)
    out = rd.attribute_null_baseline(_leg([RED, RED2]), measure, "abc123")
    assert out["baseline"]["evidence"] == [RED, RED2]
    assert baseline_clears(out)
    caused = rd.attribute_null_baseline(_leg([RED, GREEN]), measure, "abc123")
    assert not baseline_clears(caused)
    assert not baseline_clears(rd.attribute_null_baseline(_leg([RED]), _measure({RED}), "abc123"))


def test_record_path_without_a_base_leaves_ids_unverified(tmp_path):
    out = rd.attribute_at_run_base(tmp_path, None, _leg([RED]))
    assert out["baseline_method"] == "export"
    assert [u["id"] for u in out["baseline"]["unverified"]] == [RED]
    assert rd.charged_status(out) == "fail"


def test_record_path_with_a_base_that_cannot_be_measured_leaves_ids_unverified(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import landing_retest

    monkeypatch.setattr(landing_retest, "run_base_for", lambda *a, **k: "abc123")
    out = rd.attribute_at_run_base(tmp_path, "run-1", _leg([RED]))
    assert out["baseline"]["base_sha"] == "abc123"
    assert [u["id"] for u in out["baseline"]["unverified"]] == [RED]
    assert rd.charged_status(out) == "fail"
