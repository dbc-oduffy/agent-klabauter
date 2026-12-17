"""pause_resume: an open pause resumes only when its kind's recorded cause has cleared; the rest stay surfaced."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halted_run, pause_resume
from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
RUN_B = "warp-2026-10-16-refire-c2-20260102T000000-bbbbbb"
BASE = "a" * 40
MOVED = "b" * 40
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
RESET = "2026-12-01T10:00:00+00:00"
RESET_EPOCH = datetime.fromisoformat(RESET).replace(tzinfo=timezone.utc).timestamp()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: BASE)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _halt(repo: Path, kind: str, run_id: str = RUN, **kw) -> Path:
    rd = record_dir(repo, run_id)
    halted_run.write_halt_marker(rd, halted=kind, sizing_rel=REL, run_base_sha=BASE, **kw)
    return rd


def _pause(repo: Path, run_id: str = RUN) -> halt_pauses.Pause:
    return {p.run_id: p for p in halt_pauses.open_pauses(repo)}[run_id]


def _leg(rd: Path, **fields) -> None:
    (rd / "test-leg.json").write_text(json.dumps(fields), encoding="utf-8")


def test_every_cause_cleared_value_names_a_predicate() -> None:
    assert set(hrc.CAUSE_CLEARED.values()) <= set(pause_resume._PREDICATES)
    assert set(pause_resume._PREDICATES) == {
        "head-moved", "co-tenant-gone", "retest-green", "usage-window-reset", "human-answer-recorded",
        "mirror-slot-free",
    }


def test_red_kinds_are_mechanical_red_fix_and_pause_on_retest_green() -> None:
    for kind in ("test_infra_failure", "targeted-tests-failed", "ledger-unmet-acceptance-red"):
        assert hrc.HALT_REMEDY[kind] == (hrc.MECHANICAL, hrc.RED_FIX_REMEDY)
        assert hrc.CAUSE_CLEARED[kind] == "retest-green"


def test_retest_green_resumes_only_on_a_green_leg_at_head(repo: Path) -> None:
    rd = _halt(repo, "targeted-tests-failed")
    pause = _pause(repo)
    assert not pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="fail", tests_failed=2, tests_run=5, head_sha=BASE)
    assert not pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="pass", tests_failed=0, tests_run=0, head_sha=BASE)
    assert not pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="pass", tests_failed=0, tests_run=5, head_sha=MOVED)
    assert not pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="pass", tests_failed=0, tests_run=5, head_sha=BASE)
    assert pause_resume.cause_cleared(repo, pause)
    assert pause_resume.auto_resume(repo, 0.0) == [RUN]


def test_review_blocked_on_failing_tests_pauses_on_retest_green_and_other_review_blocked_stays_a_decision(repo: Path) -> None:
    items = [{"id": "a/test_x.py::test_y", "remaining": "failing"}]
    rd = _halt(repo, "review_blocked", blocking_items=items)
    pause = _pause(repo)
    assert pause_resume.remedy_kind(pause, halted_run.read_strict(rd)) == hrc.REVIEW_BLOCKED_FAILING_TEST
    assert not pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="pass", tests_failed=0, tests_run=5, head_sha=BASE)
    assert pause_resume.cause_cleared(repo, pause)
    other = _halt(repo, "review_blocked", run_id="warp-other-20260101T000000-bbbbbb", blocking_items=[{"id": "slice:s1", "remaining": "1 unapplied"}])
    odd = _pause(repo, "warp-other-20260101T000000-bbbbbb")
    assert pause_resume.remedy_kind(odd, halted_run.read_strict(other)) == "review_blocked"
    _leg(other, status="pass", tests_failed=0, tests_run=5, head_sha=BASE)
    assert not pause_resume.cause_cleared(repo, odd)


def test_retest_green_counts_a_pass_with_skips_leg_and_still_refuses_a_failing_one(repo: Path) -> None:
    rd = _halt(repo, "targeted-tests-failed")
    pause = _pause(repo)
    _leg(rd, status="pass-with-skips", tests_failed=0, tests_run=5, head_sha=BASE)
    assert pause_resume.cause_cleared(repo, pause)
    _leg(rd, status="pass-with-skips", tests_failed=1, tests_run=5, head_sha=BASE)
    assert not pause_resume.cause_cleared(repo, pause)


def test_retest_green_also_clears_when_head_moved_past_the_run_base(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo, "targeted-tests-failed")
    pause = _pause(repo)
    _leg(rd, status="fail", tests_failed=2, tests_run=5, head_sha=BASE)
    assert not pause_resume.cause_cleared(repo, pause, 0.0)
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: MOVED)
    assert pause_resume.cause_cleared(repo, pause, 0.0)


def test_retest_green_also_clears_after_the_backoff_and_not_before(repo: Path) -> None:
    rd = _halt(repo, "test_infra_failure")
    pause = _pause(repo)
    _leg(rd, status="fail", tests_failed=2, tests_run=5, head_sha=BASE)
    halted = pause_resume._halted_epoch(pause)
    assert halted is not None
    assert not pause_resume.cause_cleared(repo, pause, halted + pause_resume.RETEST_BACKOFF_SECONDS - 1)
    assert pause_resume.cause_cleared(repo, pause, halted + pause_resume.RETEST_BACKOFF_SECONDS)


def test_head_moved_compares_the_run_base_with_head(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, "stale-retest-freshness")
    pause = _pause(repo)
    assert not pause_resume.cause_cleared(repo, pause)
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: MOVED)
    assert pause_resume.cause_cleared(repo, pause)
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: None)
    assert not pause_resume.cause_cleared(repo, pause)


def test_co_tenant_gone_needs_refused_paths_and_a_moved_head(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _halt(repo, "peer-contested")
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: MOVED)
    assert not pause_resume.cause_cleared(repo, _pause(repo))
    _halt(repo, "peer-contested", refused_paths=[{"path": "a.py", "measured": "x", "landing": "y"}])
    assert pause_resume.cause_cleared(repo, _pause(repo))
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: BASE)
    assert not pause_resume.cause_cleared(repo, _pause(repo))


def test_usage_window_reset_waits_for_the_recorded_instant(repo: Path) -> None:
    _halt(repo, "usage_limit", reason=f"sizing {RESET}")
    pause = _pause(repo)
    assert not pause_resume.cause_cleared(repo, pause, RESET_EPOCH - 1)
    assert pause_resume.cause_cleared(repo, pause, RESET_EPOCH)
    _halt(repo, "usage_limit", reason="no instant here")
    assert not pause_resume.cause_cleared(repo, _pause(repo), RESET_EPOCH + 1e9)


def test_human_answer_recorded_needs_an_unconsumed_revision(repo: Path) -> None:
    rd = _halt(repo, "room")
    pause = _pause(repo)
    assert not pause_resume.cause_cleared(repo, pause)
    marker = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    marker[halted_run.REVISED_AT_FIELD] = "2026-12-01T09:00:00Z"
    (rd / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    assert pause_resume.cause_cleared(repo, pause)
    marker[halted_run.REVISED_CONSUMED_FIELD] = "2026-12-01T09:00:00Z"
    (rd / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    assert not pause_resume.cause_cleared(repo, pause)


def test_a_kind_with_no_predicate_never_auto_resumes_and_stays_listed(repo: Path) -> None:
    _halt(repo, "review_blocked")
    assert "review_blocked" not in hrc.CAUSE_CLEARED
    assert not pause_resume.cause_cleared(repo, _pause(repo), RESET_EPOCH + 1e9)
    assert pause_resume.auto_resume(repo, RESET_EPOCH + 1e9) == []
    assert RUN in {p.run_id for p in halt_pauses.open_pauses(repo)}


def test_auto_resume_returns_only_cleared_runs(repo: Path) -> None:
    _halt(repo, "usage_limit", RUN_B, reason=f"x {RESET}")
    _halt(repo, "usage_limit", RUN, reason=f"x {RESET}")
    _halt(repo, "review_blocked", "warp-2026-10-16-refire-c2-20260103T000000-cccccc")
    ids = pause_resume.auto_resume(repo, RESET_EPOCH + 1)
    assert sorted(ids) == sorted([RUN, RUN_B])
    assert pause_resume.auto_resume(repo, RESET_EPOCH - 1) == []


def test_cause_cleared_launches_and_rewrites_nothing(repo: Path) -> None:
    rd = _halt(repo, "usage_limit", reason=f"x {RESET}")
    before = (rd / halted_run.HALTED_FILE).read_bytes()
    pause_resume.auto_resume(repo, RESET_EPOCH + 1)
    assert (rd / halted_run.HALTED_FILE).read_bytes() == before
