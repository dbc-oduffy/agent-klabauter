"""A halt's own-set landing reads its peers once for the whole set, and the touch scan skips lines before the run."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import (
    co_tenant_owner,
    halted_record_commit,
    halted_record_eviction,
    land_run_halt,
    own_hunk_candidate,
    review_edits,
)

RUN = "warp-own-set-20261223T000000-aaaaaa"
OWN = [f"pkg/mod_{i:02d}.py" for i in range(20)]
DECLARED = OWN[1]
RECORDED = OWN[2]
BLOCKED = OWN[3]


@pytest.fixture()
def calls(monkeypatch):
    seen: dict = {"siblings": 0, "queries": [], "declared": {}}

    def siblings(root, run_id):
        seen["siblings"] += 1
        return {DECLARED: "peer"}

    def runs(root, paths, *, exclude_run_id):
        seen["queries"].append(list(paths))
        return {p: ("peer",) if p in (RECORDED, BLOCKED) else () for p in paths}

    def candidate(root, run_id, path, *, declared):
        seen["declared"][path] = declared
        return {"error": "foreign"} if path == BLOCKED else {"bytes": b"x"}

    monkeypatch.setattr(review_edits, "live_sibling_declared", siblings)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", runs)
    monkeypatch.setattr(halted_record_commit, "_candidate_for", candidate)
    monkeypatch.setattr(land_run_halt, "_entries_at", lambda root, rev, paths: {p: None for p in paths})
    monkeypatch.setattr(own_hunk_candidate, "close_over", lambda *a, **k: {})
    return seen


def _land(tmp_path):
    withheld: dict = {}
    result = land_run_halt.own_set_landing(tmp_path, RUN, set(OWN), [], set(OWN), withheld)
    return result, withheld


def test_twenty_paths_make_one_sibling_read_and_one_batched_query(tmp_path, calls):
    (landing, supplied, foreign), withheld = _land(tmp_path)

    assert calls["siblings"] == 1
    assert calls["queries"] == [OWN]
    assert {p for p, declared in calls["declared"].items() if not declared} == {DECLARED, RECORDED, BLOCKED}
    assert landing == set(OWN) - {BLOCKED}
    assert (supplied, foreign) == ({}, {})
    assert withheld == {BLOCKED: land_run_halt.FOREIGN_HUNKS}


def test_a_failed_peer_read_shares_every_path(tmp_path, calls, monkeypatch):
    def broken(*a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", broken)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", broken)
    (landing, _supplied, _foreign), withheld = _land(tmp_path)

    assert not any(calls["declared"].values())
    assert len(calls["declared"]) == len(OWN)
    assert landing == set(OWN) - {BLOCKED}
    assert withheld == {BLOCKED: land_run_halt.FOREIGN_HUNKS}


def test_a_failed_read_of_one_path_shares_that_path_only(tmp_path, calls, monkeypatch):
    def broken(*a, **k):
        raise OSError("unreadable")

    def one(root, path, *, exclude_run_id):
        if path == OWN[7]:
            raise OSError("unreadable")
        return ("peer",) if path in (RECORDED, BLOCKED) else ()

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", broken)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", one)
    _land(tmp_path)

    assert {p for p, declared in calls["declared"].items() if not declared} == {DECLARED, RECORDED, BLOCKED, OWN[7]}


def test_lines_before_the_run_start_are_skipped_and_the_paths_are_unchanged():
    def line(path, ts):
        rec = {"v": 1, "verb": "T", "ts": ts, "sid": "s1", "agent": None, "path": path, "kind": "w"}
        return (json.dumps(rec, separators=(",", ":")) + "\n").encode()

    raw = line("a/old.py", 5.0) + line("a/at_start.py", 100.0) + b"not json\n" + line("a/new.py", 150.0)

    assert halted_record_eviction._write_touch_paths(raw, 100.0) == {"a/at_start.py", "a/new.py"}
    assert halted_record_eviction._write_touch_paths(line("a/old.py", 5.0), 100.0) == set()
