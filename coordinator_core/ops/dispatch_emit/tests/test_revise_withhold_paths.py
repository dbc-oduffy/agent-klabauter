"""workflow.revise withhold_paths: recorded to the run's withhold.jsonl, adds no register row."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_withhold
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import _bound, _rows, repo  # noqa: F401

ENTRY = {"path": "web/cards.tsx", "reason": "peer run hunks"}


def _lines(dir_):
    return [json.loads(x) for x in (dir_ / run_withhold.WITHHOLD_FILE).read_text(encoding="utf-8").splitlines()]


def test_withhold_paths_alone_succeeds_and_writes_the_file(repo):
    _bound(repo, "run-one", ask="first ask")
    reply = rl._handler({"run_id": "run-one", "withhold_paths": [ENTRY]}, repo_root=repo)
    assert reply["ok"] is True and reply["item"] is None
    assert reply["withhold_paths"] == [ENTRY]
    lines = _lines(rl.run_dir(repo, "run-one"))
    assert [(x["path"], x["reason"]) for x in lines] == [("web/cards.tsx", "peer run hunks")]


def test_withhold_paths_adds_no_register_row(repo):
    _bound(repo, "run-one", ask="first ask")
    before = _rows(repo)
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    assert _rows(repo) == before


def test_withhold_paths_beside_a_note_writes_both(repo):
    _bound(repo, "run-one", ask="first ask")
    _, dir_, added = rl.revise(repo, "run-one", note="fyi", withhold_paths=[ENTRY])
    assert added is None
    assert (dir_ / rl.NOTES_FILE).is_file() and (dir_ / run_withhold.WITHHOLD_FILE).is_file()


def test_withhold_paths_needs_no_bound_sizing(repo):
    rl.start(repo, "run-raw")
    _, dir_, added = rl.revise(repo, "run-raw", withhold_paths=[ENTRY])
    assert added is None and (dir_ / run_withhold.WITHHOLD_FILE).is_file()


@pytest.mark.parametrize("bad", [
    [{"path": "../x", "reason": "r"}],
    [{"path": "state/warp/run/run.json", "reason": "r"}],
    [{"path": "a.py", "reason": "  "}],
    [{"path": "", "reason": "r"}],
    ["a.py"],
])
def test_a_bad_entry_is_refused_and_writes_nothing(repo, bad):
    _bound(repo, "run-one", ask="first ask")
    reply = rl._handler({"run_id": "run-one", "withhold_paths": bad}, repo_root=repo)
    assert "error" in reply
    assert not (rl.run_dir(repo, "run-one") / run_withhold.WITHHOLD_FILE).exists()


def test_a_non_list_is_refused(repo):
    _bound(repo, "run-one", ask="first ask")
    assert "error" in rl._handler({"run_id": "run-one", "withhold_paths": "a.py"}, repo_root=repo)


def test_a_held_run_refuses_and_creates_nothing(repo):
    with pytest.raises(rl.LedgerRefused):
        rl.revise(repo, "run-never", withhold_paths=[ENTRY])
    assert not rl.run_dir(repo, "run-never").exists()


WAITER = "run-waiter"
KEPT = "web/kept.tsx"


def _park_waiter(repo, monkeypatch, owners):
    """Park WAITER on `run-one` (run_end) writing the withheld ENTRY path and KEPT; `owners` maps a path to a live owner."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, stage_wait

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo / "settings"))
    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda r, path, *, exclude_run_id, include_waiting=False: {"run_id": owners.get(path), "state": None},
    )
    stage_wait.park(repo, WAITER, [{"kind": "run_end", "ref": "run-one"}], [ENTRY["path"], KEPT], session_id="s1")
    return stage_wait


def test_withhold_wakes_a_waiter_whose_only_intersection_was_withheld(repo, monkeypatch):
    _bound(repo, "run-one", ask="first ask")
    stage_wait = _park_waiter(repo, monkeypatch, {})
    reply = rl._handler({"run_id": "run-one", "withhold_paths": [ENTRY]}, repo_root=repo)
    assert reply["ok"] is True
    assert [(a["waiter"], a["owner"], a["action"], a["started"]) for a in reply["park_reevaluation"]] == [
        (WAITER, "run-one", "release-uncontended", True)
    ]
    assert stage_wait.read(repo, WAITER)["started"] is True


def test_withhold_leaves_a_still_intersecting_waiter_parked(repo, monkeypatch):
    _bound(repo, "run-one", ask="first ask")
    stage_wait = _park_waiter(repo, monkeypatch, {KEPT: "run-one"})
    reply = rl._handler({"run_id": "run-one", "withhold_paths": [ENTRY]}, repo_root=repo)
    assert reply["ok"] is True
    assert reply["park_reevaluation"] == [{"waiter": WAITER, "owner": "run-one", "action": "still-held"}]
    assert stage_wait.read(repo, WAITER)["started"] is False


def test_a_failed_re_evaluation_leaves_the_revise_ok(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import stage_wait

    _bound(repo, "run-one", ask="first ask")

    def boom(root, holder):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(stage_wait, "release_on_holder_release", boom)
    reply = rl._handler({"run_id": "run-one", "withhold_paths": [ENTRY]}, repo_root=repo)
    assert reply["ok"] is True
    assert reply["park_reevaluation"] == [] and "scan failed" in reply["park_reevaluation_error"]
    assert (rl.run_dir(repo, "run-one") / run_withhold.WITHHOLD_FILE).is_file()


def test_a_revise_without_withhold_does_not_re_evaluate(repo, monkeypatch):
    _bound(repo, "run-one", ask="first ask")
    reply = rl._handler({"run_id": "run-one", "note": "fyi"}, repo_root=repo)
    assert "park_reevaluation" not in reply


def test_owner_of_skips_a_live_run_for_the_paths_it_withheld(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_lineage, run_token

    _bound(repo, "run-one", ask="first ask")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo / "settings"))
    monkeypatch.setattr(co_tenant_owner, "_live_footprints", lambda root, ex: {"run-one": frozenset({ENTRY["path"], KEPT})})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: True)
    monkeypatch.setattr(run_lineage, "chain_kin", lambda root, ex, cands: set())

    def owner(path):
        return co_tenant_owner._owner_of(repo, path, WAITER, False)["run_id"]

    assert owner(ENTRY["path"]) == "run-one" and owner(KEPT) == "run-one"
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    assert owner(ENTRY["path"]) is None
    assert owner(KEPT) == "run-one"


def test_the_empty_precondition_text_lists_withhold_paths(repo):
    _bound(repo, "run-one", ask="first ask")
    with pytest.raises(rl.LedgerRefused, match="withhold_paths"):
        rl.revise(repo, "run-one")


OTHER = {"path": KEPT, "reason": "peer run hunks too"}
RELEASE = {"path": ENTRY["path"], "reason": "blocker landed"}


def test_release_withhold_lifts_one_exact_path_and_journals_it(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[ENTRY, OTHER])
    dir_ = rl.run_dir(repo, "run-one")
    outcome: dict = {}
    before = _rows(repo)
    rl.revise(repo, "run-one", release_withhold=[RELEASE], outcome=outcome)
    assert run_withhold.read([dir_]) == {KEPT: OTHER["reason"]}
    last = _lines(dir_)[-1]
    assert (last["path"], last["reason"], last["released"]) == (ENTRY["path"], "blocker landed", True)
    assert len(_lines(dir_)) == 3
    assert outcome["release_withhold"] == [ENTRY["path"]]
    assert _rows(repo) == before


def test_release_withhold_replies_and_is_an_applied_key(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    reply = rl._handler({"run_id": "run-one", "release_withhold": [RELEASE]}, repo_root=repo)
    assert reply["ok"] is True and reply["release_withhold"] == [RELEASE]
    assert "release_withhold" in reply["applied"]
    assert run_withhold.read([rl.run_dir(repo, "run-one")]) == {}


def test_release_of_an_unwithheld_path_refuses_and_writes_nothing(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    dir_ = rl.run_dir(repo, "run-one")
    before = (dir_ / run_withhold.WITHHOLD_FILE).read_bytes()
    reply = rl._handler(
        {"run_id": "run-one", "release_withhold": [RELEASE, {"path": "web/never.tsx", "reason": "r"}]}, repo_root=repo
    )
    assert "web/never.tsx" in reply["error"] and "not currently withheld" in reply["error"]
    assert (dir_ / run_withhold.WITHHOLD_FILE).read_bytes() == before


@pytest.mark.parametrize("bad", ["a.py", [{"path": "../x", "reason": "r"}], [{"path": "a.py", "reason": " "}]])
def test_a_bad_release_is_refused(repo, bad):
    _bound(repo, "run-one", ask="first ask")
    assert "error" in rl._handler({"run_id": "run-one", "release_withhold": bad}, repo_root=repo)


def test_release_on_a_held_run_refuses_and_creates_nothing(repo):
    with pytest.raises(rl.LedgerRefused):
        rl.revise(repo, "run-never", release_withhold=[RELEASE])
    assert not rl.run_dir(repo, "run-never").exists()


def test_release_and_withhold_of_the_same_path_refuses(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    with pytest.raises(rl.LedgerRefused, match="same path"):
        rl.revise(repo, "run-one", withhold_paths=[ENTRY], release_withhold=[RELEASE])


def test_a_withhold_with_a_blocker_run_lifts_when_that_run_lands(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[{**ENTRY, "blocker_run": "run-blocker"}, OTHER])
    dir_ = rl.run_dir(repo, "run-one")
    blocker = dir_.parent / "run-blocker"
    blocker.mkdir()
    assert set(run_withhold.read([dir_])) == {ENTRY["path"], KEPT}
    (blocker / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    assert set(run_withhold.read([dir_])) == {KEPT}


def test_release_of_a_landed_blocker_withhold_refuses_as_not_withheld(repo):
    _bound(repo, "run-one", ask="first ask")
    rl.revise(repo, "run-one", withhold_paths=[{**ENTRY, "blocker_run": "run-blocker"}])
    dir_ = rl.run_dir(repo, "run-one")
    (dir_.parent / "run-blocker").mkdir()
    (dir_.parent / "run-blocker" / "halted.json").write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    with pytest.raises(rl.LedgerRefused, match="not currently withheld"):
        rl.revise(repo, "run-one", release_withhold=[RELEASE])


def test_the_empty_precondition_text_lists_release_withhold(repo):
    _bound(repo, "run-one", ask="first ask")
    with pytest.raises(rl.LedgerRefused, match="release_withhold"):
        rl.revise(repo, "run-one")


def test_stage_overlap_ignores_the_paths_a_blocker_withheld(repo):
    from coordinator_core.ops.dispatch_emit import ask_stage

    _bound(repo, "run-one", ask="first ask")
    hits = {"run-one": [ENTRY["path"], "web/kept.tsx"]}
    assert ask_stage._without_blocker_withholds(repo, hits) == hits
    rl.revise(repo, "run-one", withhold_paths=[ENTRY])
    assert ask_stage._without_blocker_withholds(repo, hits) == {"run-one": ["web/kept.tsx"]}
    assert ask_stage._without_blocker_withholds(repo, {"run-one": [ENTRY["path"]]}) == {}
