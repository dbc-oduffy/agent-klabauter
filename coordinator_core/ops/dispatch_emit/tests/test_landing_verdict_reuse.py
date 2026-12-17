"""reused_nodes credits an owed node only from ONE credited leg record at today's blobs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ledger_test_freshness as ltf
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.landing_verdict_reuse import reused_nodes

RUN = "warp-reuse-20260101T000000-aaaaaa"
TEST = "t/test_inv.py"
NODE = f"{TEST}::test_invariant"
OTHER = f"{TEST}::test_other"
PRODUCT = "src/a.py"
GREEN = {"status_after": "pass", "tests_run": 3}


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _leg(root: Path, paths, targets, name="test-leg.json", **extra) -> None:
    stamped = ltf.stamp_green_leg({**GREEN, **extra}, root, paths, targets=targets)
    rdir = record_dir(root, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / name).write_text(json.dumps(stamped), encoding="utf-8")


@pytest.fixture
def tree(tmp_path):
    _put(tmp_path, TEST, "def test_invariant():\n    pass\n")
    _put(tmp_path, PRODUCT, "X = 1\n")
    return tmp_path


def test_a_hit_credits_the_node_at_the_recorded_blobs(tree):
    _leg(tree, [TEST, PRODUCT], [TEST])
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([NODE], [])


def test_a_changed_product_blob_keeps_the_node_owed(tree):
    _leg(tree, [TEST, PRODUCT], [TEST])
    _put(tree, PRODUCT, "X = 2\n")
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_a_changed_test_file_blob_keeps_the_node_owed(tree):
    _leg(tree, [TEST, PRODUCT], [TEST])
    _put(tree, TEST, "def test_invariant():\n    assert True\n")
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_a_landed_path_the_leg_never_hashed_keeps_the_node_owed(tree):
    _put(tree, "src/b.py", "Y = 1\n")
    _leg(tree, [TEST, PRODUCT], [TEST])
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT, "src/b.py"]) == ([], [NODE])


def test_an_uncredited_leg_credits_nothing(tree):
    _leg(tree, [TEST, PRODUCT], [TEST])
    rdir = record_dir(tree, RUN)
    record = json.loads((rdir / "test-leg.json").read_text(encoding="utf-8"))
    for bad in ({"status_after": "fail", "failing": [NODE]}, {"tests_run": 0}, {"over_budget": True}):
        (rdir / "test-leg.json").write_text(json.dumps({**record, **bad}), encoding="utf-8")
        assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE]), bad


def test_blobs_split_across_two_records_do_not_credit(tree):
    _leg(tree, [TEST], [TEST], name="test-leg.json")
    _leg(tree, [PRODUCT], [PRODUCT], name="reverify-tests.json")
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_a_declared_only_test_file_does_not_credit(tree):
    _leg(tree, [TEST, PRODUCT], [PRODUCT])
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_a_record_without_tested_targets_credits_nothing(tree):
    stamped = ltf.stamp_green_leg(dict(GREEN), tree, [TEST, PRODUCT])
    assert "tested_targets" not in stamped
    rdir = record_dir(tree, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "test-leg.json").write_text(json.dumps(stamped), encoding="utf-8")
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_a_node_in_a_pre_existing_red_records_failing_does_not_credit(tree):
    _leg(
        tree, [TEST, PRODUCT], [TEST],
        status_after="fail", failing=[NODE], pre_existing=[NODE],
    )
    assert reused_nodes(tree, RUN, [NODE, OTHER], [PRODUCT]) == ([OTHER], [NODE])


def test_no_record_or_no_run_credits_nothing(tree):
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])
    assert reused_nodes(tree, None, [NODE], [PRODUCT]) == ([], [NODE])


def test_an_unreadable_hash_fails_closed(tree, monkeypatch):
    from coordinator_core.git import commit

    _leg(tree, [TEST, PRODUCT], [TEST])
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda *a, **k: None)
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(commit, "checkin_blob_sha", boom)
    assert reused_nodes(tree, RUN, [NODE], [PRODUCT]) == ([], [NODE])


def test_each_distinct_path_is_hashed_once(tree, monkeypatch):
    from coordinator_core.git import commit

    _leg(tree, [TEST, PRODUCT], [TEST])
    real, seen = commit.checkin_blob_sha, []
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: seen.append(rel) or real(root, rel))
    reused_nodes(tree, RUN, [NODE, OTHER], [PRODUCT, PRODUCT])
    assert sorted(seen) == sorted({TEST, PRODUCT})


def test_tested_blobs_union_is_unchanged_by_the_shared_iterator(tree):
    _leg(tree, [TEST], [TEST], name="test-leg.json")
    _leg(tree, [PRODUCT], [PRODUCT], name="reverify-tests.json")
    union = ltf._tested_blobs(tree, RUN)
    assert set(union) == {TEST, PRODUCT} and all(len(v) == 1 for v in union.values())


def test_stamp_green_leg_stamps_tested_targets_only_when_given(tree):
    assert "tested_targets" not in ltf.stamp_green_leg(dict(GREEN), tree, [TEST])
    out = ltf.stamp_green_leg(dict(GREEN), tree, [TEST, PRODUCT], targets=["t\\test_inv.py"])
    assert out["tested_targets"] == ["t/test_inv.py"]
    red = ltf.stamp_green_leg({"status_after": "fail", "tests_run": 3}, tree, [TEST], targets=[TEST])
    assert "tested_targets" not in red
