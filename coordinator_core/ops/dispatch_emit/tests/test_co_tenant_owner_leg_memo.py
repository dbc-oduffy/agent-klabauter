"""A test leg reads the co-tenant claim index once and each holder's liveness once, for the whole leg."""

from __future__ import annotations

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import co_tenant_owner, own_edit_journal

pytestmark = pytest.mark.complete


def test_main_runs_the_whole_leg_inside_one_scope_and_closes_it(monkeypatch):
    seen: list = []
    monkeypatch.setattr(test_leg_run, "_main", lambda argv: seen.append(call_io_scope.scope_open()) or 0)
    assert not call_io_scope.scope_open()
    assert test_leg_run.main(["--"]) == 0
    assert seen == [True]
    assert not call_io_scope.scope_open()


def test_every_scan_of_one_leg_shares_one_claim_index_and_one_liveness_per_holder(tmp_path, monkeypatch):
    builds: list = []
    probes: list = []

    def index(root, rid):
        builds.append(rid)
        return {"a.py": ("holder-1",), "b.py": ("holder-1", "holder-2")}

    monkeypatch.setattr(co_tenant_owner, "_claim_index", index)
    monkeypatch.setattr(co_tenant_owner, "_holder_liveness", lambda root, rid: probes.append(rid) or co_tenant_owner.LIVE)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.test_reach._tracked", lambda root: frozenset())
    monkeypatch.setattr(co_tenant_owner, "_own_claims", lambda root, rid: frozenset())

    def scans(argv):
        for paths in (["a.py"], ["b.py"], ["a.py", "b.py"]):
            assert set(co_tenant_owner.foreign_untracked(tmp_path, "run-x", paths)) == set(paths)
        return 0

    monkeypatch.setattr(test_leg_run, "_main", scans)
    test_leg_run.main(["--"])
    assert builds == ["run-x"]
    assert sorted(probes) == ["holder-1", "holder-2"]


def test_warp_record_root_is_listed_once_per_scope_and_matches_the_tag_as_a_segment(tmp_path, monkeypatch):
    base = tmp_path / "state" / "warp"
    names = ["warp-s-20260101T000000-abc123", "warp-s-abc123-20260102T000000-ffffff", "ask-20260103T000000-abc123",
             "warp-s-20260101T000000-abc1234", "abc123-warp-x", "warp-s-20260101T000000-zabc123"]
    for name in names:
        (base / name).mkdir(parents=True)
    listed: list = []
    real = own_edit_journal.os.listdir
    monkeypatch.setattr(own_edit_journal.os, "listdir", lambda p: listed.append(str(p)) or real(p))
    want = sorted(names[:3])
    with call_io_scope.call_io_scope():
        for tag in ("abc123", "abc123", "deadbeef"):
            got = own_edit_journal._tagged_listing(base, tag)
            assert sorted(got) == (want if tag == "abc123" else [])
    assert listed == [str(base)]
    own_edit_journal._tagged_listing(base, "abc123")
    own_edit_journal._tagged_listing(base, "abc123")
    assert len(listed) == 3


def test_declared_overlay_is_split_once_per_leg_and_callers_cannot_mutate_the_memo(tmp_path, monkeypatch):
    splits: list = []

    def split(root, rid, writes):
        splits.append(rid)
        return ["a.py"], {"a.py": b"x"}, {"a.py": ["peer"]}

    monkeypatch.setattr(test_leg_run.cov, "own_delta_detail", split)
    monkeypatch.setattr(test_leg_run, "_declared_writes", lambda root, rid: [])
    with call_io_scope.call_io_scope():
        first = test_leg_run._declared_overlay_detail(tmp_path, "run-x")
        first[0].append("junk")
        first[2]["a.py"].append("junk")
        again = test_leg_run._declared_overlay_detail(tmp_path, "run-x")
    assert splits == ["run-x"]
    assert again == (["a.py"], {"a.py": b"x"}, {"a.py": ["peer"]})
    test_leg_run._declared_overlay_detail(tmp_path, "run-x")
    test_leg_run._declared_overlay_detail(tmp_path, "run-x")
    assert splits == ["run-x"] * 3


def test_nothing_outlives_the_leg(tmp_path, monkeypatch):
    builds: list = []
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda root, rid: builds.append(rid) or {})
    monkeypatch.setattr(test_leg_run, "_main", lambda argv: co_tenant_owner.foreign_untracked(tmp_path, "run-x", ["a.py"]) and 0)
    test_leg_run.main(["--"])
    test_leg_run.main(["--"])
    assert builds == ["run-x", "run-x"]
