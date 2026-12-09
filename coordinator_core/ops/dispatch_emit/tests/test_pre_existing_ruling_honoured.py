"""A pre_existing ruling recorded on a run is honoured by review, reverify, overlay verify and the land gate."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import land_run, requirements_ledger as rl, terminal_commit_review as tcr
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import _bound, repo  # noqa: F401

NODE = "coordinator_core/ops/tests/test_x.py::test_a"
OTHER = "coordinator_core/ops/tests/test_x.py::test_b"
RUN = "run-one"


def _ruled(repo):
    _bound(repo, RUN, ask="first ask")
    rl.revise(repo, RUN, pre_existing=[{"nodeid": NODE, "reason": "red at the run base"}])


def test_helper_returns_only_ruled_ids_and_fails_closed(repo):
    _ruled(repo)
    assert rd.ruled_pre_existing_ids(repo, RUN, [NODE, OTHER]) == frozenset({NODE})
    assert rd.ruled_pre_existing_ids(repo, "", [NODE]) == frozenset()
    assert rd.ruled_pre_existing_ids(repo, "../bad", [NODE]) == frozenset()


def test_reverify_charged_status_passes_a_ruled_red_and_still_charges_an_unruled_one():
    tests = {"status": "fail", "failing": [NODE], "failed": 1}
    assert rd.charged_status(tests) == "fail"
    assert rd.charged_status(tests, {NODE}) == "pass"
    mixed = {"status": "fail", "failing": [NODE, OTHER], "failed": 2}
    assert rd.charged_status(mixed, {NODE}) == "fail"


def test_review_is_not_blocked_on_a_ruled_node_but_is_on_an_unruled_one(repo):
    _ruled(repo)
    review = {"reverify": {"status_after": "fail", "failing": [NODE]}}
    assert tcr._reverify_clean(review) is False
    assert tcr._reverify_clean(tcr._with_ruled_pre_existing(repo, review, RUN)) is True
    mixed = {"reverify": {"status_after": "fail", "failing": [NODE, OTHER]}}
    assert tcr._reverify_clean(tcr._with_ruled_pre_existing(repo, mixed, RUN)) is False


def test_land_gate_clears_a_ruled_node_and_keeps_an_unruled_refusal(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    _ruled(repo)

    def stub(nodes):
        monkeypatch.setattr(li, "_failed_nodes", lambda params, verdict: list(nodes))
        monkeypatch.setattr(li, "_recorded_failed_nodes", lambda root, run_id: [])
        monkeypatch.setattr(li, "reverify_failing_nodes", lambda params: [])
        monkeypatch.setattr(li, "targeted_test_verdict", lambda params: {})

    finding = li.tests_failed_finding("", "red")
    stub([NODE])
    tested, check = land_run._gate_clear_ruled(repo, {}, RUN, li.GateFindings([finding]), "failed")
    assert not tested and check == "pre-existing-only"
    stub([NODE, OTHER])
    tested, check = land_run._gate_clear_ruled(repo, {}, RUN, li.GateFindings([finding]), "failed")
    assert list(tested) == [finding] and check == "failed"
