"""Tests for the live mid-stage run detector."""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.session import liveness
from coordinator_core.warm import live_runs

pytestmark = pytest.mark.complete

NOW = datetime(2026, 10, 31, 23, 0, 0, tzinfo=timezone.utc)


def _ts(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


LIVE_SESSIONS: set = set()


@pytest.fixture(autouse=True)
def _injected_session_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    LIVE_SESSIONS.clear()
    LIVE_SESSIONS.add("sess1")
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid in LIVE_SESSIONS)


def _token(root, run_id, kind: str = "live") -> None:
    base = root / ".git" / "coordinator-warp-run-tokens"
    if kind == "claimed":
        base = base / "claimed"
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{run_id}.json").write_text(
        json.dumps({"run_id": run_id, "minted_at": time.time()}), encoding="utf-8"
    )


def _run(root, run_id, stage, minutes_ago, session_id: str | None = "sess1", token: str | None = "live") -> None:
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    if token:
        _token(root, run_id, token)
    data = {"stage": stage, "last_activity_at": _ts(minutes_ago)}
    if session_id is not None:
        data["session_id"] = session_id
    (d / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")


def test_reports_recent_midstage_and_skips_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    repo = tmp_path / "r1"
    _run(repo, "live", "staged", 2)
    _run(repo, "halted", "halted", 1)
    _run(repo, "done", "complete", 1)
    _run(repo, "stale", "staged", 600)
    bad = repo / "state" / "warp" / "bad"
    bad.mkdir(parents=True)
    (bad / "run-stage.json").write_text("{not json", encoding="utf-8")

    got = live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW)

    assert got == [live_runs.LiveRun("r1", "live", "staged", _ts(2))]


def test_minted_run_with_unproven_runner_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    _run(tmp_path, "r1", "minted", 1)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda root, rid, **k: True)
    assert not live_runs.run_is_live(tmp_path, "r1", now=NOW)
    assert not live_runs.run_stage_live(tmp_path, "r1", now=NOW)
    assert live_runs.find_live_runs({"repos.x": str(tmp_path)}, now=NOW) == []


def test_minted_run_with_proven_runner_stays_live_and_other_stages_skip_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    calls = []
    monkeypatch.setattr(warp_live, "runner_unproven", lambda root, rid, **k: calls.append(rid) or False)
    _run(tmp_path, "r1", "minted", 1)
    _run(tmp_path, "r2", "executing", 1)
    assert live_runs.run_is_live(tmp_path, "r1", now=NOW)
    assert live_runs.run_is_live(tmp_path, "r2", now=NOW)
    assert calls == ["r1"]


def test_a_real_minted_run_with_no_runner_is_not_live_and_a_launched_one_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import launch_records, warp_live

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)
    for rid in ("r1", "r2"):
        _run(tmp_path, rid, "minted", 1)
        token = tmp_path / ".git" / "coordinator-warp-run-tokens" / f"{rid}.json"
        token.write_text(
            json.dumps(
                {
                    "run_id": rid,
                    "minted_at": time.time() - 3600,
                    "session_id": "sess1",
                    "script_path": f"scratch/warp/{rid}.mjs",
                }
            ),
            encoding="utf-8",
        )
    path = Path(launch_records.record_path(str(managed), "sess1", "task1"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"scriptPath": "scratch/warp/r2.mjs", "fired_at": time.time() - 3500}), encoding="utf-8"
    )

    assert not live_runs.run_is_live(tmp_path, "r1", now=NOW)
    assert live_runs.run_is_live(tmp_path, "r2", now=NOW)


def test_missing_repo_is_skipped(tmp_path: Path) -> None:
    assert live_runs.find_live_runs({"repos.x": str(tmp_path / "nope")}, now=NOW) == []


def test_format_refusal_names_every_run_id_and_repo_and_carries_no_override_key() -> None:
    text = live_runs.format_refusal(
        [live_runs.LiveRun("r1", "a", "staged", "t1"), live_runs.LiveRun("r2", "b", "x", "t2")], 7.0
    )
    assert "r1 a stage=staged" in text and "r2 b stage=x" in text
    assert "2 run(s)" in text and "holding 7s" in text
    assert "--allow" not in text


def test_token_free_find_lists_a_staged_run_between_ops(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "between-ops", "staged", 2, token=None)

    assert live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW) == []
    got = live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW, require_token=False)
    assert got == [live_runs.LiveRun("r1", "between-ops", "staged", _ts(2))]


def _fresh_staged_run(root, run_id):
    """A real run-stage.json stamped now, owner live, holding its run token as a run between ops does."""
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    _token(root, run_id)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (d / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "last_activity_at": stamp, "session_id": "sess1"}), encoding="utf-8"
    )
    return d / "run-stage.json"


def test_hold_refuses_for_a_foreign_repo_staged_run_after_the_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    clock = [0.0]
    sleeps: list[float] = []

    def fake_sleep(s) -> None:
        sleeps.append(s)
        clock[0] += s

    runs, held = live_runs.hold_for_mid_stage_runs(
        bound_s=5.0, poll_s=2.0, sleep=fake_sleep, monotonic=lambda: clock[0]
    )

    assert [(r.repo, r.run_id, r.stage) for r in runs] == [("foreign", "run-foreign", "staged")]
    assert held >= 5.0 and sleeps == [2.0, 2.0, 1.0]
    assert "foreign run-foreign" in live_runs.format_refusal(runs, held)


def test_hold_returns_clear_once_the_run_reaches_a_terminal_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    rec = _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    clock = [0.0]

    def fake_sleep(s) -> None:
        clock[0] += s
        rec.write_text(json.dumps({"stage": "complete", "session_id": "sess1"}), encoding="utf-8")

    runs, held = live_runs.hold_for_mid_stage_runs(
        bound_s=60.0, poll_s=2.0, sleep=fake_sleep, monotonic=lambda: clock[0]
    )

    assert runs == [] and held == 2.0


def test_hold_with_no_mid_stage_run_returns_without_sleeping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.empty": str(tmp_path / "empty")})

    def no_sleep(_s):
        raise AssertionError("slept with nothing to wait for")

    assert live_runs.hold_for_mid_stage_runs(bound_s=5.0, sleep=no_sleep)[0] == []


def test_window_boundary_is_inclusive(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "edge", "staged", 30)
    _run(repo, "past", "staged", 31)
    got = live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW)
    assert [r.run_id for r in got] == ["edge"]


def test_default_registry_is_read_when_repos_omitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.fleet import _memo_resolver

    repo = tmp_path / "r1"
    _run(repo, "live", "staged", 2)
    monkeypatch.setattr(_memo_resolver, "read_registry_repos", lambda: {"repos.r1": str(repo)})
    got = live_runs.find_live_runs(now=NOW)
    assert [r.run_id for r in got] == ["live"]


def test_unreadable_registry_reports_no_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.fleet import _memo_resolver

    def broken():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(_memo_resolver, "read_registry_repos", broken)
    assert live_runs.find_live_runs(now=NOW) == []


def _session_run(root, run_id, stage, minutes_ago, session_id: str = "sess1") -> None:
    _run(root, run_id, stage, minutes_ago, session_id)


def test_hand_landed_run_without_token_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    repo = tmp_path / "r1"
    _run(repo, "hand", "staged", 1, token=None)
    assert not live_runs.run_is_live(repo, "hand", now=NOW)
    assert live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW) == []


def test_live_token_makes_the_same_run_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "tok", "staged", 1)
    assert live_runs.run_is_live(repo, "tok", now=NOW)
    assert [r.run_id for r in live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW)] == ["tok"]


def test_claimed_token_keeps_a_terminal_committing_run_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "mid", "staged", 1, token="claimed")
    assert live_runs.run_is_live(repo, "mid", now=NOW)


def test_unreadable_token_store_reads_as_held_but_malformed_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    repo = tmp_path / "r1"

    def denied(_root):
        raise PermissionError("denied")

    monkeypatch.setattr(run_token, "held_records", denied)
    assert live_runs._token_held(repo, "x") is True

    def malformed(_root):
        raise ValueError("bad")

    monkeypatch.setattr(run_token, "held_records", malformed)
    assert live_runs._token_held(repo, "x") is False


def test_halted_run_is_not_live_with_a_token(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "h", "halted", 1)
    assert not live_runs.run_is_live(repo, "h", now=NOW)


def test_owner_holds_ignores_the_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r1"
    _run(repo, "hand", "staged", 120, token=None)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: True)
    assert live_runs.run_owner_holds(repo, "hand")


def test_stage_only_predicate_keeps_a_tokenless_midstage_run_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "between", "staged", 1, token=None)
    assert not live_runs.run_is_live(repo, "between", now=NOW)
    assert live_runs.run_stage_live(repo, "between", now=NOW)


def test_stage_only_predicate_still_refuses_terminal_and_stale_runs(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "done", "halted", 1, token=None)
    _run(repo, "old", "staged", 120, token=None)
    assert not live_runs.run_stage_live(repo, "done", now=NOW)
    assert not live_runs.run_stage_live(repo, "old", now=NOW)


def test_abandoned_runs_reaper_uses_the_stage_only_predicate() -> None:
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    assert abandoned_runs.run_stage_live is live_runs.run_stage_live
    assert not hasattr(abandoned_runs, "run_is_live")


def _journal(home, repo, session_id, name, text, minutes_ago) -> None:
    from coordinator_core.group_em.idle_report import projects_dir_for

    d = Path(projects_dir_for(str(repo), str(home))) / session_id / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text(text, encoding="utf-8")
    t = (NOW - timedelta(minutes=minutes_ago)).timestamp()
    os.utime(f, (t, t))


def test_fresh_naming_journal_does_not_keep_a_stalled_run_live(tmp_path: Path) -> None:
    repo, home = tmp_path / "r1", tmp_path / "home"
    _session_run(repo, "run-a", "staged", 600)
    _journal(home, repo, "sess1", "wf_x.json", '{"run": "run-a"}', 0)
    assert not live_runs.run_is_live(repo, "run-a", now=NOW)
    assert live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW) == []


def test_fresh_own_activity_stays_live_beside_a_fresh_journal(tmp_path: Path) -> None:
    repo, home = tmp_path / "r1", tmp_path / "home"
    _session_run(repo, "run-a", "staged", 2)
    _journal(home, repo, "sess1", "wf_x.json", '{"run": "run-a"}', 0)
    assert live_runs.run_is_live(repo, "run-a", now=NOW)


def test_terminal_stage_is_not_live_even_with_fresh_journal(tmp_path: Path) -> None:
    repo, home = tmp_path / "r1", tmp_path / "home"
    _session_run(repo, "done", "halted", 1)
    _journal(home, repo, "sess1", "wf_d.json", "done", 1)
    assert not live_runs.run_is_live(repo, "done", now=NOW)


def test_landed_stage_is_not_live_even_with_fresh_journal(tmp_path: Path) -> None:
    repo, home = tmp_path / "r1", tmp_path / "home"
    _session_run(repo, "shipped", "landed", 1)
    _journal(home, repo, "sess1", "wf_l.json", "shipped", 1)
    assert not live_runs.run_is_live(repo, "shipped", now=NOW)


def test_missing_record_or_session_id_is_not_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    assert not live_runs.run_is_live(repo, "ghost", now=NOW)
    _run(repo, "nosess", "staged", 1, session_id=None)
    assert not live_runs.run_is_live(repo, "nosess", now=NOW)


def test_traversal_session_id_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _session_run(repo, "t", "staged", 1, session_id="../x")
    assert not live_runs.run_is_live(repo, "t", now=NOW)


def test_same_root_listed_under_two_keys_reports_once(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "live", "staged", 2)
    got = live_runs.find_live_runs({"repos.a": str(repo), "repos.b": str(repo)}, now=NOW)
    assert len(got) == 1


def test_dead_owner_with_fresh_activity_is_not_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "dead", "minted", 1, session_id="gone")
    _run(repo, "alive", "minted", 1)
    assert not live_runs.run_is_live(repo, "dead", now=NOW)
    assert live_runs.run_is_live(repo, "alive", now=NOW)
    got = live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW)
    assert [r.run_id for r in got] == ["alive"]


def test_live_owner_with_terminal_stage_is_not_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _run(repo, "h", "halted", 1)
    _run(repo, "c", "complete", 1)
    assert live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW) == []


def test_owner_liveness_error_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(sid, cwd=None):
        raise RuntimeError("meta unreadable")

    monkeypatch.setattr(liveness, "session_live", broken)
    repo = tmp_path / "r1"
    _run(repo, "x", "staged", 1)
    assert not live_runs.run_is_live(repo, "x", now=NOW)


def test_owner_liveness_is_checked_once_per_session_per_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []

    def counting(sid, cwd=None) -> bool:
        calls.append(sid)
        return sid in LIVE_SESSIONS

    monkeypatch.setattr(liveness, "session_live", counting)
    repo = tmp_path / "r1"
    for i in range(5):
        _run(repo, f"run-{i}", "staged", 1)
    _run(repo, "dead-1", "staged", 1, session_id="gone")
    _run(repo, "dead-2", "staged", 1, session_id="gone")

    got = live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW)

    assert len(got) == 5
    assert sorted(calls) == ["gone", "sess1"]


def test_owner_holds_a_stale_non_terminal_run_while_the_owner_lives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r1"
    _session_run(repo, "long", "staged", 120)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: True)
    assert live_runs.run_owner_holds(repo, "long")
    assert not live_runs.run_is_live(repo, "long", now=NOW)


def test_owner_does_not_hold_a_terminal_or_ownerless_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r1"
    _session_run(repo, "done", "landed", 120)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: True)
    assert not live_runs.run_owner_holds(repo, "done")
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: False)
    _session_run(repo, "dead", "staged", 1)
    assert not live_runs.run_owner_holds(repo, "dead")


# --- Phantom-live shapes: runs that ended or never ran but whose run-stage.json still reads live. ---
# Each fixture is one run dir under state/warp, otherwise live (fresh stamp, live owner, token held),
# so only the run's ended state decides. The handover bar is hold_for_mid_stage_runs's own.


def _stranded(root, run_id, stage, halt=None, *, minutes_ago: int = 1, token_age_s: float = 0.0, token_fields=None):
    """A run whose run-stage.json is left at `stage`; `halt` writes the run's real halted.json through
    halted_run.write_halt_marker (which stamps stage=halted) and the stage is then restored, the
    leftover the phantom shapes share."""
    from coordinator_core.ops.dispatch_emit import halted_run

    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    base = root / ".git" / "coordinator-warp-run-tokens"
    base.mkdir(parents=True, exist_ok=True)
    token = {"run_id": run_id, "minted_at": time.time() - token_age_s, **(token_fields or {})}
    (base / f"{run_id}.json").write_text(json.dumps(token), encoding="utf-8")
    stage_data = {"stage": stage, "last_activity_at": _ts(minutes_ago), "session_id": "sess1"}
    if halt is not None:
        halted_run.write_halt_marker(d, halted=halt, sizing_rel="state/sizings/2026-11/x.yaml")
    (d / "run-stage.json").write_text(json.dumps(stage_data), encoding="utf-8")
    return d


def _handover_live(repo) -> list[str]:
    return [
        r.run_id
        for r in live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW, require_token=True, skip_superseded=True)
    ]


def test_a_tokenless_staged_run_does_not_hold_the_handover(tmp_path: Path) -> None:
    """2026-11-04: a staged/"resumed" predecessor with no token refused two publishes for 30 minutes."""
    repo = tmp_path / "r1"
    _run(repo, "phantom", "staged", 2, token=None)
    assert _handover_live(repo) == []


def _sized(root, run_id, stage, started, sizing: str = "state/sizings/2026-11-04-abc123-1-fix.yaml") -> None:
    _run(root, run_id, stage, 1)
    d = root / "state" / "warp" / run_id
    data = json.loads((d / "run-stage.json").read_text(encoding="utf-8"))
    data["started_at"] = started
    (d / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")
    (d / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")


def test_a_run_whose_sizing_has_a_later_warp_run_does_not_hold_the_handover(tmp_path: Path) -> None:
    """An ask's minted marker once its warp run started, and a run a refire replaced, step aside for
    the later run, which alone decides."""
    repo = tmp_path / "r1"
    _sized(repo, "ask-20261104T094954-82f900", "minted", "2026-11-04T09:49:55Z")
    _sized(repo, "warp-2026-11-04-abc123-1-fix-20261104T081330-f8e6cd", "staged", "2026-11-04T08:13:30Z")
    _sized(repo, "warp-2026-11-04-abc123-1-fix-20261104T095046-fcd0f3", "staged", "2026-11-04T09:50:45Z")
    assert _handover_live(repo) == ["warp-2026-11-04-abc123-1-fix-20261104T095046-fcd0f3"]


def test_control_executing_run_with_live_owner_is_live_for_the_handover(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "control", "executing")
    assert _handover_live(repo) == ["control"]
    assert live_runs.run_is_live(repo, "control", now=NOW)


def test_control_freshly_minted_run_inside_the_runner_grace_is_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "fresh", "minted", token_age_s=5.0)
    assert _handover_live(repo) == ["fresh"]


def test_control_resumed_marker_does_not_end_a_run(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    d = _stranded(repo, "resumed", "executing")
    (d / "halted.json").write_text(json.dumps({"status": "resumed", "halted": "refused"}), encoding="utf-8")
    assert _handover_live(repo) == ["resumed"]


def test_dead_owner_staged_run_is_not_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "dead", "staged")
    data = json.loads((repo / "state" / "warp" / "dead" / "run-stage.json").read_text(encoding="utf-8"))
    data["session_id"] = "gone"
    (repo / "state" / "warp" / "dead" / "run-stage.json").write_text(json.dumps(data), encoding="utf-8")
    assert _handover_live(repo) == []
    assert not live_runs.run_is_live(repo, "dead", now=NOW)


@pytest.mark.designed_red
@pytest.mark.parametrize(
    "halted, stage",
    [
        ("parked", "minted"),
        ("refused", "minted"),
        ("stage_pending", "staged"),
    ],
    ids=["parked-left-minted", "refusal-halted-left-minted", "stage-pending-exit-left-staged"],
)
def test_a_run_with_a_halt_marker_is_not_live_whatever_its_stage_reads(tmp_path: Path, halted, stage) -> None:
    """A halted run is over: the halt marker decides, not the stage a halt path forgot to stamp."""
    repo = tmp_path / "r1"
    _stranded(repo, "halted-run", stage, halted)
    assert _handover_live(repo) == []
    assert not live_runs.run_is_live(repo, "halted-run", now=NOW)
    assert not live_runs.run_stage_live(repo, "halted-run", now=NOW)


@pytest.mark.parametrize("halted", ["usage_limit", "design_review"])
def test_a_returned_halt_left_at_staged_with_a_held_token_is_not_live(tmp_path: Path, halted) -> None:
    """A halted run whose run-stage.json still reads staged and whose token is unspent is over: its refire must not read it live."""
    repo = tmp_path / "r1"
    _stranded(repo, "returned-halt", "staged", halted)
    assert not live_runs.run_is_live(repo, "returned-halt", now=NOW)
    assert not live_runs.run_stage_live(repo, "returned-halt", now=NOW)
    assert _handover_live(repo) == []


def test_control_a_staged_run_with_a_held_token_and_no_marker_is_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "working", "staged")
    assert live_runs.run_is_live(repo, "working", now=NOW)


@pytest.mark.designed_red
def test_a_closed_run_left_at_staged_is_not_live(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    d = _stranded(repo, "closed", "staged")
    (d / "halted.json").write_text(json.dumps({"status": "closed", "halted": "stage_pending"}), encoding="utf-8")
    assert _handover_live(repo) == []


@pytest.mark.designed_red
def test_a_never_started_minted_run_past_the_grace_is_not_live(tmp_path: Path) -> None:
    """The Workflow returned at once ('hook did not rewrite it'): token minted long ago, no submission, no launch, stage minted."""
    repo = tmp_path / "r1"
    _stranded(repo, "never-ran", "minted", token_age_s=3600.0)
    assert _handover_live(repo) == []
    assert not live_runs.run_is_live(repo, "never-ran", now=NOW)


@pytest.mark.designed_red
def test_phantoms_beside_a_live_run_leave_only_the_live_run(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "a-live", "executing")
    _stranded(repo, "b-parked", "minted", "parked")
    _stranded(repo, "c-refused", "minted", "refused")
    _stranded(repo, "d-pending", "staged", "stage_pending")
    _stranded(repo, "e-never", "minted", token_age_s=3600.0)
    assert _handover_live(repo) == ["a-live"]


def test_a_commit_halted_run_left_at_staged_never_holds_the_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ask-20261105T132059-61266a: commit refused, halt record written, stage still `staged`, fresh stamp,
    live owner and held token. The hold returns clear at once instead of waiting out the bound."""
    repo = tmp_path / "r1"
    _stranded(repo, "ask-halted", "staged", "commit")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.r1": str(repo)})
    sleeps = []
    runs, _ = live_runs.hold_for_mid_stage_runs(bound_s=120.0, poll_s=2.0, sleep=sleeps.append)
    assert runs == [] and sleeps == []


def test_control_a_staged_run_without_a_halt_record_still_holds_the_handover(tmp_path: Path) -> None:
    repo = tmp_path / "r1"
    _stranded(repo, "ask-live", "staged")
    assert _handover_live(repo) == ["ask-live"]


def _held_marker(monkeypatch, held: bool = True) -> None:
    from coordinator_core.warm import breadcrumb

    monkeypatch.setattr(breadcrumb, "handover_pending_held", lambda engine_root=None, **_: held)


def test_drain_refuses_without_the_handover_pending_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _held_marker(monkeypatch, held=False)
    with pytest.raises(RuntimeError):
        live_runs.drain_for_handover(tmp_path)


def test_drain_returns_at_once_for_a_staged_run_with_no_leg_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    _held_marker(monkeypatch)

    def no_sleep(_s):
        raise AssertionError("slept with no leg in flight")

    runs, held = live_runs.drain_for_handover(tmp_path, in_flight=lambda r: False, sleep=no_sleep)
    assert runs == [] and held < 0.5


def test_drain_waits_for_a_leg_in_flight_then_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    _held_marker(monkeypatch)
    clock = [0.0]
    sleeps: list[float] = []

    def fake_sleep(s) -> None:
        sleeps.append(s)
        clock[0] += s

    runs, held = live_runs.drain_for_handover(
        tmp_path, in_flight=lambda r: clock[0] < 4.0, bound_s=60.0, poll_s=2.0,
        sleep=fake_sleep, monotonic=lambda: clock[0],
    )
    assert runs == [] and sleeps == [2.0, 2.0] and held == 4.0


def test_drain_reports_a_leg_still_in_flight_when_the_bound_lapses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    _held_marker(monkeypatch)
    clock = [0.0]

    def fake_sleep(s) -> None:
        clock[0] += s

    runs, held = live_runs.drain_for_handover(
        tmp_path, in_flight=lambda r: True, bound_s=5.0, poll_s=2.0,
        sleep=fake_sleep, monotonic=lambda: clock[0],
    )
    assert [r.run_id for r in runs] == ["run-foreign"] and held >= 5.0


def _bind_supervisor(tmp_path, dispatch):
    import threading
    from http.server import ThreadingHTTPServer

    from coordinator_core.warm import cookie, skew, supervisor

    skew.write_engine_stamp(tmp_path, "sha-test")
    secret = cookie.ensure(tmp_path)
    ctx = supervisor._ServerContext(
        httpd=None, engine_root=tmp_path, version_state=skew.ServerVersionState(tmp_path), dispatch=dispatch,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), supervisor._make_handler(ctx))
    ctx.httpd = httpd
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1], secret


def _post_op(port, secret) -> None:
    import urllib.request

    from coordinator_core.warm import cookie, supervisor

    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{supervisor.HOOK_PATH}",
        data=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash"}).encode(),
        headers={"Content-Type": "application/json", cookie.COOKIE_HEADER: secret},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=10).read()


def _wait_until(predicate, secs: float = 5.0) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_supervisor_in_flight_count_reads_nonzero_for_an_op_held_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.warm import supervisor

    started, release = threading.Event(), threading.Event()

    def blocking_dispatch(msg, *, caller=None, isolated: bool = False):
        started.set()
        release.wait(10)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

    httpd, port, secret = _bind_supervisor(tmp_path, blocking_dispatch)
    monkeypatch.setattr(supervisor, "read_discovery", lambda root=None: {"port": port})
    monkeypatch.setattr(supervisor, "discovery_is_live", lambda record: True)
    worker = threading.Thread(target=_post_op, args=(port, secret), daemon=True)
    try:
        assert supervisor.in_flight_count(tmp_path) == 0
        worker.start()
        assert started.wait(5)
        assert supervisor.in_flight_count(tmp_path) == 1
        assert live_runs.engine_legs_in_flight(tmp_path) is True
        release.set()
        worker.join(5)
        assert _wait_until(lambda: supervisor.in_flight_count(tmp_path) == 0)
    finally:
        release.set()
        httpd.shutdown()


def test_supervisor_parks_a_new_op_while_the_handover_marker_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.warm import breadcrumb, supervisor

    started = threading.Event()

    def dispatch(msg, *, caller=None, isolated: bool = False):
        started.set()
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

    monkeypatch.setattr(supervisor, "HANDOVER_PARK_POLL_SECS", 0.01)
    httpd, port, secret = _bind_supervisor(tmp_path, dispatch)
    monkeypatch.setattr(supervisor, "read_discovery", lambda root=None: {"port": port})
    monkeypatch.setattr(supervisor, "discovery_is_live", lambda record: True)
    worker = threading.Thread(target=_post_op, args=(port, secret), daemon=True)
    try:
        with breadcrumb.hold_handover_pending(tmp_path):
            worker.start()
            time.sleep(0.3)
            assert not started.is_set()
            assert supervisor.in_flight_count(tmp_path) == 0
        assert started.wait(5)
        worker.join(5)
    finally:
        httpd.shutdown()


def test_supervisor_in_flight_count_is_zero_without_a_live_listener_and_unknown_when_unaskable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import supervisor

    monkeypatch.setattr(supervisor, "read_discovery", lambda root=None: None)
    assert supervisor.in_flight_count(tmp_path) == 0
    monkeypatch.setattr(supervisor, "read_discovery", lambda root=None: {"port": 1})
    monkeypatch.setattr(supervisor, "discovery_is_live", lambda record: True)
    monkeypatch.setattr(supervisor.cookie, "read", lambda root=None: None)
    assert supervisor.in_flight_count(tmp_path) is None


def test_front_door_in_flight_status_counts_relays_and_refuses_a_bad_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from coordinator_core.warm import front_door

    monkeypatch.setattr(front_door._FrontDoorContext, "_boot_credential", staticmethod(lambda: "k"))
    monkeypatch.setattr(front_door.door_credential, "read_secret", lambda: "k")

    class _NoDials:
        def record(self, **_kw):
            pass

    class _Unbound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Unbound)
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=tmp_path)
    ctx.dials = _NoDials()
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    monkeypatch.setattr(front_door, "read_discovery", lambda root=None: {"port": port})
    monkeypatch.setattr(front_door, "discovery_is_live", lambda record: True)
    try:
        assert front_door.in_flight_count(tmp_path) == 0
        ctx.in_flight.enter()
        assert front_door.in_flight_count(tmp_path) == 1
        bad = urllib.request.Request(
            f"http://127.0.0.1:{port}{front_door.IN_FLIGHT_PATH}",
            headers={front_door.door_credential.CREDENTIAL_HEADER: "wrong"},
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(bad, timeout=5)
        assert err.value.code == 403
        ctx.in_flight.exit()
        assert front_door.in_flight_count(tmp_path) == 0
    finally:
        httpd.shutdown()


@pytest.mark.parametrize(
    ("supervisor_count", "door_count", "expected"),
    [(0, 0, False), (1, 0, True), (0, 2, True), (None, 0, True), (0, None, True)],
)
def test_engine_legs_in_flight_combines_both_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supervisor_count, door_count, expected) -> None:
    from coordinator_core.warm import front_door, supervisor

    monkeypatch.setattr(supervisor, "in_flight_count", lambda root=None, **k: supervisor_count)
    monkeypatch.setattr(front_door, "in_flight_count", lambda root=None, **k: door_count)
    assert live_runs.engine_legs_in_flight(tmp_path) is expected


def test_drain_default_probe_gates_on_engine_legs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign"
    _fresh_staged_run(foreign, "run-foreign")
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.foreign": str(foreign)})
    _held_marker(monkeypatch)
    monkeypatch.setattr(live_runs, "engine_legs_in_flight", lambda root: False)
    assert live_runs.drain_for_handover(tmp_path, sleep=lambda s: None)[0] == []
    monkeypatch.setattr(live_runs, "engine_legs_in_flight", lambda root: True)
    runs, _ = live_runs.drain_for_handover(tmp_path, bound_s=0.0, sleep=lambda s: None)
    assert [r.run_id for r in runs] == ["run-foreign"]


def test_supervisor_park_gives_up_at_its_bound_when_the_marker_never_clears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import breadcrumb, supervisor

    monkeypatch.setattr(supervisor, "HANDOVER_PARK_POLL_SECS", 0.01)
    monkeypatch.setattr(supervisor, "HANDOVER_PARK_BOUND_SECS", 0.2)
    ctx = type("Ctx", (), {"engine_root": tmp_path})()
    with breadcrumb.hold_handover_pending(tmp_path):
        started = time.monotonic()
        supervisor._park_while_handover_pending(ctx)
        elapsed = time.monotonic() - started
    assert 0.2 <= elapsed < 2.0


MISTRAL_SID = "02a205b1-1111-4222-8333-444455556666"


def _mistral_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pid_alive: bool, session_alive: bool = True) -> None:
    from coordinator_core.session import core

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    rows = tmp_path / "settings" / "host-sessions" / "mistral"
    rows.mkdir(parents=True)
    (rows / f"{MISTRAL_SID}.json").write_text(
        json.dumps({"schema_version": 1, "provider": "mistral", "session_id": MISTRAL_SID, "pid": 4242,
                    "start_epoch": 1700000000.0, "cwd": str(tmp_path)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid_alive)
    if session_alive:
        LIVE_SESSIONS.add(MISTRAL_SID)


def test_dead_host_owner_with_a_recency_live_session_does_not_hold_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r1"
    _run(repo, "vibe", "staged", 1, session_id=MISTRAL_SID)
    _mistral_owner(tmp_path, monkeypatch, pid_alive=False)
    assert not live_runs.run_owner_holds(repo, "vibe")
    assert not live_runs.run_is_live(repo, "vibe", now=NOW)
    assert live_runs.find_live_runs({"repos.r1": str(repo)}, now=NOW) == []


def test_live_host_owner_still_holds_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "r1"
    _run(repo, "vibe", "staged", 1, session_id=MISTRAL_SID)
    _mistral_owner(tmp_path, monkeypatch, pid_alive=True)
    assert live_runs.run_owner_holds(repo, "vibe")
    assert live_runs.run_is_live(repo, "vibe", now=NOW)


def test_owner_without_a_registry_row_keeps_the_session_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    LIVE_SESSIONS.add(MISTRAL_SID)
    repo = tmp_path / "r1"
    _run(repo, "vibe", "staged", 1, session_id=MISTRAL_SID)
    assert live_runs.run_owner_holds(repo, "vibe")


def test_host_gone_raising_keeps_the_session_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry

    def boom(session_id: str) -> bool:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(host_session_registry, "host_gone", boom)
    LIVE_SESSIONS.add(MISTRAL_SID)
    repo = tmp_path / "r1"
    _run(repo, "vibe", "staged", 1, session_id=MISTRAL_SID)
    assert live_runs.run_owner_holds(repo, "vibe")
    LIVE_SESSIONS.discard(MISTRAL_SID)
    assert not live_runs.run_owner_holds(repo, "vibe")


# --- Overlap liveness: a minted run with no fire past the launch grace holds no stage-wait slot. ---


def _minted_run(root: Path, run_id: str, stage: str, token_age_s: float) -> None:
    """A live-owned run at `stage` whose held token was minted `token_age_s` ago."""
    _run(root, run_id, stage, 1, token=None)
    base = root / ".git" / "coordinator-warp-run-tokens"
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{run_id}.json").write_text(json.dumps({"run_id": run_id, "minted_at": time.time() - token_age_s}), encoding="utf-8")


def test_a_live_owner_does_not_hold_a_minted_run_with_no_fire_past_the_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    repo = tmp_path / "r1"
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: False)
    _minted_run(repo, "stale", "minted", warp_live.MINTED_RUNNER_GRACE_SECONDS + 60)
    _minted_run(repo, "fresh", "minted", 5)
    assert not live_runs.run_owner_holds(repo, "stale")
    assert live_runs.run_owner_holds(repo, "fresh")


def test_the_same_stale_minted_run_holds_with_a_registered_fire_or_a_stage_past_minted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    repo = tmp_path / "r1"
    old = warp_live.MINTED_RUNNER_GRACE_SECONDS + 60
    _minted_run(repo, "fired", "minted", old)
    _minted_run(repo, "later", "staged", old)
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: run_id == "fired")
    assert live_runs.run_owner_holds(repo, "fired")
    assert live_runs.run_owner_holds(repo, "later")


# --- Owner liveness through owner_alive: a recorded fire pid outranks the session registry; a positive pid-gone witness wins over a live session. ---


def _fire_record(run_id: str, pid: int, birth: float | None) -> dict:
    return {"run_id": run_id, "state": "running", "pid": pid, "pid_birth": birth, "log_path": ""}


def _with_fire(monkeypatch: pytest.MonkeyPatch, record: dict) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "_fire_records", lambda root: [record])


def test_a_live_fire_pid_holds_the_run_though_the_session_registry_reads_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool.record import pid_create_time

    repo = tmp_path / "r1"
    _run(repo, "long", "staged", 600, session_id="stale-sess")
    assert not live_runs._owner_live("stale-sess")
    _with_fire(monkeypatch, _fire_record("long", os.getpid(), pid_create_time(os.getpid())))
    assert live_runs.run_owner_holds(repo, "long")
    assert live_runs.run_owner_basis(repo, "long") == "pid+birth"


def test_a_fire_pid_birth_inside_tolerance_still_holds_and_one_outside_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ask_spool.record import pid_create_time
    from coordinator_core.warm import owner_liveness

    repo = tmp_path / "r1"
    _run(repo, "skew", "staged", 600, session_id="stale-sess")
    born = pid_create_time(os.getpid())
    _with_fire(monkeypatch, _fire_record("skew", os.getpid(), born + 2.0))
    assert live_runs.run_owner_holds(repo, "skew")
    _with_fire(monkeypatch, _fire_record("skew", os.getpid(), born + owner_liveness.OWNER_BIRTH_TOLERANCE_S + 60))
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)
    assert not live_runs.run_owner_holds(repo, "skew")


def test_a_positively_gone_fire_pid_does_not_hold_even_with_a_live_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import owner_liveness

    repo = tmp_path / "r1"
    _run(repo, "gone", "staged", 1)
    monkeypatch.setattr(owner_liveness, "_pid_state", lambda pid: False)
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: True)
    _with_fire(monkeypatch, _fire_record("gone", 4_000_000, 1.0))
    assert not live_runs.run_owner_holds(repo, "gone")


def test_a_fresh_submission_transcript_holds_a_run_whose_session_registry_is_stale(tmp_path: Path) -> None:
    from coordinator_core import warp_live

    repo = tmp_path / "r1"
    _run(repo, "tx", "staged", 600, session_id="stale-sess")
    assert not live_runs.run_owner_holds(repo, "tx")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    sub = warp_live._submission_path(repo, "tx")
    sub.parent.mkdir(parents=True, exist_ok=True)
    sub.write_text(json.dumps({"transcript_path": str(transcript)}), encoding="utf-8")
    assert live_runs.run_owner_holds(repo, "tx")
    old = time.time() - 4000
    os.utime(transcript, (old, old))
    assert not live_runs.run_owner_holds(repo, "tx")
