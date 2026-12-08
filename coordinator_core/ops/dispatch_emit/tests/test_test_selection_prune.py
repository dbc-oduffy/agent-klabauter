"""prune_selection: derived gone targets are pruned and named, declared gone targets are never pruned."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import test_selection_prune as tsp


def _exists_in(*present):
    return lambda p: p in present


def test_derived_removed_target_is_pruned_with_reason():
    out = tsp.prune_selection(["a/test_a.py", "a/test_b.py"], declared=[], removed=["a/test_a.py"],
                              exists=_exists_in("a/test_a.py", "a/test_b.py"))
    assert out.kept == ("a/test_b.py",)
    assert out.pruned == ({"path": "a/test_a.py", "reason": "removed-at-measured-rev"},)
    assert out.missing_explicit == ()


def test_derived_absent_target_is_pruned_with_absent_reason():
    out = tsp.prune_selection(["a/test_a.py::t"], declared=[], removed=[], exists=_exists_in())
    assert out.kept == ()
    assert out.pruned == ({"path": "a/test_a.py", "reason": "absent-at-measured-tree"},)


def test_declared_missing_target_is_missing_explicit_never_pruned():
    out = tsp.prune_selection(["a/test_a.py", "a/test_b.py"], declared=["a/test_a.py"], removed=["a/test_a.py"],
                              exists=_exists_in("a/test_b.py"))
    assert out.kept == ("a/test_b.py",)
    assert out.pruned == ()
    assert out.missing_explicit == ({"path": "a/test_a.py", "reason": "removed-at-measured-rev"},)


def test_declared_node_id_form_counts_as_declared():
    out = tsp.prune_selection(["a/test_a.py::test_x"], declared=["a/test_a.py"], removed=[], exists=_exists_in())
    assert out.pruned == ()
    assert [m["path"] for m in out.missing_explicit] == ["a/test_a.py"]


def test_all_pruned_leaves_kept_empty():
    out = tsp.prune_selection(["a/test_a.py", "b/test_b.py"], declared=[], removed=["a/test_a.py", "b/test_b.py"],
                              exists=_exists_in())
    assert out.kept == ()
    assert [p["path"] for p in out.pruned] == ["a/test_a.py", "b/test_b.py"]


def test_option_targets_and_present_targets_stay_kept_and_paths_are_posix_normalised():
    out = tsp.prune_selection(["-q", "./a\\test_a.py"], declared=[], removed=[], exists=_exists_in("a/test_a.py"))
    assert out.kept == ("-q", "./a\\test_a.py")
    assert out.pruned == () and out.missing_explicit == ()


def test_selected_test_missing_cause_is_a_named_zero_run_cause():
    assert ltt.ZERO_RUN_SELECTED_TEST_MISSING == "selected-test-missing"
    assert "indeterminate" in ltt._ZERO_RUN_CAUSES[ltt.ZERO_RUN_SELECTED_TEST_MISSING]
