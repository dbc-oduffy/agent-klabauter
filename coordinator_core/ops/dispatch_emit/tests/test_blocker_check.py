"""blocker_check.evaluate for the five blocker kinds against real record files."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle, stage_wait

pytestmark = pytest.mark.complete

OWNER = "ask-20261123T084702-0bac9d"
SIZING = "state/sizings/owner.yaml"
SHA = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _marker(root: Path, run_id: str = OWNER, **fields: object) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps(fields), encoding="utf-8")


def _eval(root: Path, kind: str, ref: str = OWNER, **extra: object):
    return blocker_check.evaluate(root, {"kind": kind, "ref": ref, **extra})


def test_run_end_without_marker_is_cleared(repo) -> None:
    state, payload = _eval(repo, "run_end")
    assert (state, payload) == ("cleared", {})


def test_run_end_halted_dependents_unstarted_is_dead_and_other_halt_is_live(repo) -> None:
    _marker(repo, status="halted", sizing_rel=SIZING, halted="dependents_unstarted")
    assert _eval(repo, "run_end").state == "dead"
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    verdict = _eval(repo, "run_end")
    assert verdict.state == "live"
    assert verdict.payload["sizing_rel"] == SIZING


def test_cancelled_constant_is_the_kind_resume_gate_refuses(repo) -> None:
    from coordinator_core.ops.dispatch_emit import resume_gate

    _marker(repo, status="halted", sizing_rel=SIZING, halted=blocker_check._HALT_CANCELLED)
    with pytest.raises(resume_gate.ResumeRefused) as refused:
        resume_gate.check_resume(repo, OWNER, "caller", None)
    assert refused.value.reason == resume_gate.REFUSE_CANCELLED


def test_run_end_a_halt_nothing_resumes_is_dead_and_resumable_pauses_stay_live(repo) -> None:
    for ended in ("cancelled", "ledger-check"):
        blocker_check._VERDICTS.clear()
        _marker(repo, status="halted", sizing_rel=SIZING, halted=ended)
        assert _eval(repo, "run_end").state == "dead"
    for resumable in ("commit", "usage_limit"):
        blocker_check._VERDICTS.clear()
        _marker(repo, status="halted", sizing_rel=SIZING, halted=resumable)
        assert _eval(repo, "run_end").state == "live"


def test_run_end_cancelled_halt_with_a_statusless_run_json_is_dead_and_a_resumable_pause_stays_live(repo) -> None:
    run_dir = repo / "state" / "warp" / OWNER
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"run_id": OWNER}), encoding="utf-8")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="cancelled")
    assert _eval(repo, "run_end").state == "dead"
    blocker_check._VERDICTS.clear()
    _marker(repo, status="halted", sizing_rel=SIZING, halted="usage_limit")
    assert _eval(repo, "run_end").state == "live"


def test_run_end_superseded_without_landed_successor_is_dead(repo) -> None:
    _marker(repo, status="superseded", sizing_rel=SIZING)
    assert _eval(repo, "run_end").state == "dead"


def test_a_workflow_chain_unblocks_in_sequence_as_each_blocker_run_completes(repo) -> None:
    first, second = "ask-20261123T084702-aaaaaa", "ask-20261123T084702-bbbbbb"
    _marker(repo, first, status="halted", sizing_rel=SIZING, halted="commit")
    _marker(repo, second, status="halted", sizing_rel=SIZING, halted="commit")
    assert _eval(repo, "run_end", first).state == "live"
    assert _eval(repo, "run_end", second).state == "live"
    (repo / "state" / "warp" / first / "halted.json").unlink()
    assert _eval(repo, "run_end", first).state == "cleared"
    assert _eval(repo, "run_end", second).state == "live"
    _marker(repo, second, status="landed", sha=SHA)
    assert _eval(repo, "run_landed", second).payload == {"sha": SHA}


def test_run_end_resumed_is_pending_and_corrupt_marker_is_live(repo) -> None:
    _marker(repo, status="resumed", sizing_rel=SIZING)
    assert _eval(repo, "run_end").state == "pending"
    other = "ask-20261123T084702-bbbbbb"
    run_dir = repo / "state" / "warp" / other
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text("{not json", encoding="utf-8")
    assert _eval(repo, "run_end", other).state == "live"


def test_run_end_resumed_into_a_new_run_id_follows_the_successor(repo) -> None:
    old = "warp-owner-20261206T214909-7b66ab"
    new = "warp-owner-20261206T221458-f838bb"
    _marker(repo, old, status="resumed", sizing_rel=SIZING)
    _marker(repo, new, status="halted", halted="commit", sizing_rel=SIZING)
    assert _eval(repo, "run_end", old).state == "live"
    _marker(repo, new, status="landed", sha=SHA)
    assert _eval(repo, "run_end", old).state == "cleared"


def test_run_landed_clears_only_with_status_landed_and_a_40_hex_sha(repo) -> None:
    _marker(repo, status="landed", sha=SHA)
    verdict = _eval(repo, "run_landed")
    assert verdict == ("cleared", {"sha": SHA})
    assert verdict.cleared is True


@pytest.mark.parametrize("sha", [None, "abc123", "g" * 40, "A" * 40], ids=["absent", "short", "nonhex", "upper"])
def test_run_landed_without_a_valid_sha_is_pending(repo, sha) -> None:
    fields = {"status": "landed"} if sha is None else {"status": "landed", "sha": sha}
    _marker(repo, **fields)
    assert _eval(repo, "run_landed").state == "pending"


def test_run_landed_unreadable_marker_is_pending_and_dead_owner_is_dead(repo) -> None:
    run_dir = repo / "state" / "warp" / OWNER
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text("[]", encoding="utf-8")
    assert _eval(repo, "run_landed").state == "pending"
    _marker(repo, status="halted", sizing_rel=SIZING, halted="dependents_unstarted")
    assert _eval(repo, "run_landed").state == "dead"


def test_run_landed_with_no_marker_is_pending_not_cleared(repo) -> None:
    assert _eval(repo, "run_landed").state == "pending"


def test_file_state_exists_absent_and_mtime(repo) -> None:
    assert _eval(repo, "file_state", "out/x.txt").state == "live"
    assert _eval(repo, "file_state", "out/x.txt", expect="absent").state == "cleared"
    target = repo / "out" / "x.txt"
    target.parent.mkdir()
    target.write_text("x", encoding="utf-8")
    assert _eval(repo, "file_state", "out/x.txt").state == "cleared"
    assert _eval(repo, "file_state", "out/x.txt", expect="absent").state == "live"
    mtime = target.stat().st_mtime
    assert _eval(repo, "file_state", "out/x.txt", mtime_after=mtime).state == "live"
    assert _eval(repo, "file_state", "out/x.txt", mtime_after=mtime - 10).state == "cleared"


@pytest.mark.parametrize("ref", ["../outside.txt", "/etc/passwd", "C:/Windows/win.ini", "a/../../b"])
def test_file_state_refuses_a_path_outside_the_repo(repo, ref) -> None:
    assert _eval(repo, "file_state", ref, expect="absent").state == "pending"


def test_oracle_check_clears_when_the_flag_file_is_gone(repo) -> None:
    flag = pending_oracle.flag_path(repo, OWNER, "row1")
    flag.parent.mkdir(parents=True)
    flag.write_text("{}", encoding="utf-8")
    assert _eval(repo, "oracle_check", row="row1").state == "live"
    flag.unlink()
    assert _eval(repo, "oracle_check", row="row1").state == "cleared"
    assert _eval(repo, "oracle_check").state == "pending"


def test_remote_run_reads_the_cached_result_and_never_checks_inline(repo, monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    assert _eval(repo, "remote_run", "box9-run1").state == "pending"
    path = blocker_check.remote_result_path(repo, "box9-run1")
    path.parent.mkdir(parents=True, exist_ok=True)
    for status, state in (("running", "live"), ("ended", "cleared"), ("failed", "dead"), ("weird", "pending")):
        path.write_text(json.dumps({"status": status}), encoding="utf-8")
        assert _eval(repo, "remote_run", "box9-run1").state == state
    path.write_text("{nope", encoding="utf-8")
    assert _eval(repo, "remote_run", "box9-run1").state == "pending"
    assert blocker_check.remote_result_path(repo, "../x") is None


def test_unknown_kind_raises_and_missing_ref_is_pending(repo) -> None:
    with pytest.raises(ValueError):
        blocker_check.evaluate(repo, {"kind": "bogus", "ref": "x"})
    assert blocker_check.evaluate(repo, {"kind": "run_end"}).state == "pending"


def test_stage_wait_landed_cleared_reads_the_evaluator(repo) -> None:
    assert stage_wait._landed_cleared(repo, OWNER) is False
    _marker(repo, status="landed", sha=SHA)
    assert stage_wait._landed_cleared(repo, OWNER) is True


def _spool_pending(root: Path, sid: str) -> None:
    record.spool_ask(str(root), b"{}", session_id="s", tool_use_id=sid, reason="held")


def test_spool_ref_pending_then_minted_run_then_withdrawn_or_unknown_is_dead(repo) -> None:
    pending_id = record.spool_id_for("s", "p1", b"{}")
    _spool_pending(repo, "p1")
    assert _eval(repo, "run_end", f"spool:{pending_id}").state == "pending"
    assert record.claim(str(repo), pending_id)
    assert _eval(repo, "run_end", f"spool:{pending_id}").state == "pending"
    record.mark_minted(str(repo), pending_id)
    assert _eval(repo, "run_end", f"spool:{pending_id}").state == "pending"
    minted = Path(record.entry_path(str(repo), pending_id, record.MINTED_SUFFIX))
    minted.write_text(json.dumps({"spool_id": pending_id, "run_id": OWNER}) + "\n{}", encoding="utf-8")
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _eval(repo, "run_end", f"spool:{pending_id}").state == "live"
    _marker(repo, status="landed", sha=SHA)
    assert _eval(repo, "run_landed", f"spool:{pending_id}").payload == {"sha": SHA}
    gone_id = record.spool_id_for("s", "p2", b"{}")
    _spool_pending(repo, "p2")
    assert record.withdraw(str(repo), gone_id, "no longer wanted")["withdrawn"]
    assert _eval(repo, "run_end", f"spool:{gone_id}").state == "dead"
    assert _eval(repo, "run_end", "spool:0123456789abcdef").state == "dead"
    assert _eval(repo, "run_end", "spool:../x").state == "pending"


def test_blocker_repo_evaluates_against_that_root_read_only(repo, tmp_path) -> None:
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _eval(repo, "run_end").state == "live"
    assert _eval(repo, "run_end", repo=str(other)).state == "cleared"
    assert not (other / "state").exists()
    assert _eval(repo, "run_end", repo="relative/dir").state == "pending"
    assert _eval(repo, "run_end", repo=str(tmp_path / "missing")).state == "pending"


def test_commit_landed_reads_the_cache_file_only(repo, monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
    base = "c" * 40
    blocker = {"kind": "commit_landed", "ref": "docs/a.md", "base": base}
    assert blocker_check.evaluate(repo, blocker).state == "pending"
    ident = blocker_check.commit_identity(blocker)
    assert ident == f"path:{base}:docs/a.md"
    path = blocker_check.commit_cache_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    for entry, state, payload in (
        ({"state": "live"}, "live", {}),
        ({"state": "cleared", "sha": SHA}, "cleared", {"sha": SHA}),
        ({"state": "pending"}, "pending", {}),
        ({"state": "weird"}, "pending", {}),
    ):
        path.write_text(json.dumps({"entries": {ident: entry}}), encoding="utf-8")
        verdict = blocker_check.evaluate(repo, blocker)
        assert (verdict.state, verdict.payload) == (state, payload)
    path.write_text("{nope", encoding="utf-8")
    assert blocker_check.evaluate(repo, blocker).state == "pending"


def test_commit_landed_without_a_base_or_with_an_unsafe_path_is_pending(repo) -> None:
    assert blocker_check.commit_identity({"kind": "commit_landed", "ref": "a.md"}) is None
    assert blocker_check.evaluate(repo, {"kind": "commit_landed", "ref": "a.md"}).state == "pending"
    assert blocker_check.commit_identity({"ref": "../a", "base": SHA}) is None
    assert blocker_check.commit_identity({"ref": SHA}) == f"sha:{SHA}"
    assert blocker_check.commit_ref_problem(SHA) is None
    assert blocker_check.commit_ref_problem("docs/a.md") is None
    assert blocker_check.commit_ref_problem("../a") is not None


def _witness(monkeypatch: pytest.MonkeyPatch, result: object) -> None:
    from coordinator_core.session import liveness

    def fake(sid: str, cwd: object = None):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(liveness, "session_live_with_basis", fake)


def _live_token(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    run_token.mint(root, OWNER, "ask.mjs", session_id="sess-1")
    blocker_check._VERDICTS.clear()


@pytest.mark.parametrize("basis", ("stable-pid", "host-gone", "terminal-receipt"))
def test_run_end_live_token_with_positive_dead_witness_and_no_marker_is_cleared(repo, monkeypatch, basis) -> None:
    _live_token(repo)
    _witness(monkeypatch, (False, basis))
    verdict = _eval(repo, "run_end")
    assert verdict.state == "cleared"
    assert verdict.payload == {"basis": basis, "session_id": "sess-1"}


@pytest.mark.parametrize("basis", ("stable-pid", "host-gone", "terminal-receipt"))
def test_run_end_live_token_with_dead_witness_and_resumable_halt_is_live_host_gone(repo, monkeypatch, basis) -> None:
    _live_token(repo)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    _witness(monkeypatch, (False, basis))
    verdict = _eval(repo, "run_end")
    assert verdict.state == "live"
    assert verdict.payload["sizing_rel"] == SIZING
    assert verdict.payload["host_gone"] is True


@pytest.mark.parametrize(
    "result", [RuntimeError("boom"), (False, "recency-window"), (False, "stable-pid-shared"), (False, "unknown"), (True, "stable-pid")]
)
def test_run_end_indeterminate_witness_leaves_a_live_token_live(repo, monkeypatch, result) -> None:
    _live_token(repo)
    _witness(monkeypatch, result)
    verdict = _eval(repo, "run_end")
    assert (verdict.state, verdict.payload) == ("live", {})


def test_run_end_live_token_with_no_session_id_is_unchanged(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    run_token.mint(repo, OWNER, "ask.mjs", session_id=None)
    blocker_check._VERDICTS.clear()
    _witness(monkeypatch, (False, "host-gone"))
    assert _eval(repo, "run_end").state == "live"


def test_run_end_halted_live_verdict_carries_undriven_age_and_a_host_gone_one_is_not_cached(repo, monkeypatch) -> None:
    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    path = repo / "state" / "warp" / OWNER / "halted.json"
    aged = time.time() - 3600
    os.utime(path, (aged, aged))
    verdict = _eval(repo, "run_end")
    assert verdict.state == "live"
    assert verdict.payload["undriven_s"] >= 3600
    _live_token(repo)
    _witness(monkeypatch, (False, "host-gone"))
    assert _eval(repo, "run_end").payload["host_gone"] is True
    assert blocker_check._VERDICTS == {}
    _witness(monkeypatch, (True, "stable-pid"))
    assert "host_gone" not in _eval(repo, "run_end").payload


def test_run_end_tokenless_abandoned_at_minted_shell_is_dead(repo) -> None:
    _marker(repo, status="halted", sizing_rel=SIZING, halted="abandoned_at_minted")
    verdict = _eval(repo, "run_end")
    assert verdict.state == "dead"
    assert verdict.payload["basis"] == "abandoned-at-minted"


def test_run_end_abandoned_at_minted_with_a_live_token_stays_live(repo) -> None:
    _live_token(repo)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="abandoned_at_minted")
    assert _eval(repo, "run_end").state == "live"


def test_run_end_abandoned_at_minted_with_withheld_work_stays_live(repo) -> None:
    _marker(
        repo,
        status="halted",
        sizing_rel=SIZING,
        halted="abandoned_at_minted",
        run_artifacts={"withheld": {"a/b.py": "uncommitted"}},
    )
    assert _eval(repo, "run_end").state == "live"


@pytest.mark.parametrize(
    "halt", ["abandoned", "abandoned_at_minted", "cancelled", "dependents_unstarted", "criterion_not_met", "outside_footprint"]
)
def test_run_end_every_terminal_halt_kind_run_terminality_admits_is_dead(repo, halt) -> None:
    from coordinator_core.ops.dispatch_emit import run_terminality

    _marker(repo, status="halted", sizing_rel=SIZING, halted=halt)
    marker = json.loads((repo / "state" / "warp" / OWNER / "halted.json").read_text(encoding="utf-8"))
    assert run_terminality.classify_marker(repo, OWNER, marker, reconcile=False)["terminal"] is True
    assert _eval(repo, "run_end").state == "dead"


def test_run_end_superseded_status_run_terminality_admits_is_dead(repo) -> None:
    _marker(repo, status="superseded", sizing_rel=SIZING)
    assert _eval(repo, "run_end").state == "dead"


def test_run_end_abandoned_literal_marker_with_withheld_work_stays_live(repo) -> None:
    _marker(
        repo, status="halted", sizing_rel=SIZING, halted="abandoned",
        run_artifacts={"withheld": {"a/b.py": "uncommitted"}},
    )
    assert _eval(repo, "run_end").state == "live"


@pytest.mark.parametrize("halt", ["cancelled", "dependents_unstarted"])
def test_run_end_cancelled_kinds_with_withheld_work_stay_live(repo, halt) -> None:
    _marker(
        repo, status="halted", sizing_rel=SIZING, halted=halt,
        run_artifacts={"withheld": {"a/b.py": "uncommitted"}},
    )
    assert _eval(repo, "run_end").state == "live"


def test_run_end_abandoned_literal_marker_with_a_live_token_stays_live(repo) -> None:
    _live_token(repo)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="abandoned")
    assert _eval(repo, "run_end").state == "live"


def test_run_end_halt_whose_fire_driver_is_live_stays_live_and_uncached(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_driver_liveness

    monkeypatch.setattr(
        halt_driver_liveness, "halt_driver_state",
        lambda *a, **k: {"state": halt_driver_liveness.LIVE, "fire_id": "f1", "reason": "live"},
    )
    _marker(repo, status="halted", sizing_rel=SIZING, halted="abandoned")
    assert _eval(repo, "run_end").state == "live"
    assert blocker_check._VERDICTS == {}


def test_run_end_does_not_write_the_fire_stage_stamp(repo, monkeypatch) -> None:
    def _boom(*a, **k):
        raise AssertionError("the waiter path must stay read-only")

    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "reconcile_terminal_fire_stage", _boom)
    _marker(repo, status="halted", sizing_rel=SIZING, halted="abandoned")
    assert _eval(repo, "run_end").state == "dead"


def _aged_token(root: Path, age_s: float) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    run_token.mint(root, OWNER, "ask.mjs", session_id=None)
    path = run_token._record_path(root, OWNER)
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec["minted_at"] -= age_s
    path.write_text(json.dumps(rec), encoding="utf-8")
    blocker_check._VERDICTS.clear()


def test_run_end_unfired_token_past_the_bound_is_dead_and_never_cached(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: False)
    _aged_token(repo, blocker_check.UNFIRED_ORPHAN_BOUND_S + 60)
    verdict = _eval(repo, "run_end")
    assert (verdict.state, verdict.payload) == ("dead", {"basis": "unfired-orphan"})
    assert blocker_check._VERDICTS == {}


def test_run_end_unfired_token_inside_the_bound_or_executing_or_fired_stays_live(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract, co_tenant_owner

    executing = {"value": False}
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: executing["value"])
    _aged_token(repo, 5.0)
    assert _eval(repo, "run_end").state == "live"

    _aged_token(repo, blocker_check.UNFIRED_ORPHAN_BOUND_S + 60)
    executing["value"] = True
    assert _eval(repo, "run_end").state == "live"

    executing["value"] = False
    stage = repo / "state" / "warp" / OWNER / ask_contract.RUN_STAGE_FILE
    stage.parent.mkdir(parents=True, exist_ok=True)
    stage.write_text(json.dumps({"stage": "running"}), encoding="utf-8")
    assert _eval(repo, "run_end").state == "live"
    stage.unlink()
    assert _eval(repo, "run_end").state == "dead"

    _marker(repo, status="halted", sizing_rel=SIZING, halted="commit")
    assert _eval(repo, "run_end").state == "live"


def test_unfired_orphan_read_failure_is_false(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    _aged_token(repo, blocker_check.UNFIRED_ORPHAN_BOUND_S + 60)
    monkeypatch.setattr(run_token, "minted_at", lambda root, run_id: (_ for _ in ()).throw(RuntimeError("boom")))
    assert blocker_check._unfired_orphan(repo, OWNER, time.time()) is False


def _stage(root: Path, **fields: object) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    path = root / "state" / "warp" / OWNER / ask_contract.RUN_STAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")


@pytest.mark.parametrize("basis", ("stable-pid", "host-gone", "terminal-receipt"))
def test_run_end_dead_submitter_never_launched_run_is_dead_not_cleared(repo, monkeypatch, basis) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: False)
    _live_token(repo)
    _stage(repo, stage="minted")
    _witness(monkeypatch, (False, basis))
    verdict = _eval(repo, "run_end")
    assert (verdict.state, verdict.payload) == ("dead", {"basis": "dead-submitter-orphan", "session_id": "sess-1"})


def test_run_end_dead_submitter_started_or_executing_run_keeps_its_cleared_verdict(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    executing = {"value": False}
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: executing["value"])
    _witness(monkeypatch, (False, "host-gone"))
    for fields in ({"stage": "minted", "plan_started_at": 1.0}, {"stage": "minted", "phase": "plan"}, {"stage": "staged"}):
        _live_token(repo)
        _stage(repo, **fields)
        assert _eval(repo, "run_end").state == "cleared"
    _live_token(repo)
    _stage(repo, stage="minted")
    executing["value"] = True
    assert _eval(repo, "run_end").state == "cleared"


def test_run_end_live_submitter_or_indeterminate_witness_never_launched_run_stays_live(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda root, run_id: False)
    _stage(repo, stage="minted")
    for result in ((True, "stable-pid"), (False, "recency-window"), RuntimeError("boom")):
        _live_token(repo)
        _witness(monkeypatch, result)
        assert _eval(repo, "run_end").state == "live"
