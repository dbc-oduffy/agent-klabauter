"""A roll waits on a run a Claude session drives in-session, and names it; halted, parked and finished runs never block."""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.session import record_homes
from coordinator_core.warm import breadcrumb, engine_roll, handover, live_runs, pair_stop

SESSION = "2eaabace-74a9-411e-9a27-046834b7f19e"


def _iso(ago_s: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=ago_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def runs(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    state = SimpleNamespace(root=root, tokens=set(), owner={})
    warp = Path(record_homes.home_dir(str(root), "warp"))

    def add(run_id, *, stage="staged", ago=60, token=True, owner=None, halted=None, session=SESSION):
        d = warp / run_id
        d.mkdir(parents=True)
        (d / "run-stage.json").write_text(
            json.dumps({"stage": stage, "last_activity_at": _iso(ago), "session_id": session}), encoding="utf-8"
        )
        if halted:
            (d / "halted.json").write_text(json.dumps({"status": halted}), encoding="utf-8")
        if token:
            state.tokens.add(run_id)
        if owner:
            state.owner[run_id] = owner

    state.add = add
    monkeypatch.setattr(live_runs, "_registered_repos", lambda: {"repos.demo": str(root)})
    monkeypatch.setattr(run_token, "held_records", lambda r, **k: [{"run_id": i} for i in sorted(state.tokens)])
    monkeypatch.setattr(live_runs, "_recorded_owner_state", lambda r, run_id: state.owner.get(run_id))
    return state


def _ids():
    return [r.run_id for r in live_runs.find_session_driven_runs()]


def test_a_token_holding_staged_run_with_fresh_activity_is_counted_with_its_owner(runs):
    runs.add("ask-20261218T140754-06e962")
    (run,) = live_runs.find_session_driven_runs()
    assert (run.repo, run.run_id, run.stage, run.session_id) == ("demo", "ask-20261218T140754-06e962", "staged", SESSION)


def test_a_long_stage_that_stamps_nothing_counts_while_its_transcript_is_live(runs):
    runs.add("long-run", ago=3 * 3600, owner=("live", "transcript-fresh"))
    assert _ids() == ["long-run"]


@pytest.mark.parametrize(
    "kw",
    [
        dict(stage="halted"),
        dict(stage="complete"),
        dict(halted="halted"),
        dict(halted="superseded"),
        dict(halted="landed"),
        dict(token=False),
        dict(ago=3 * 3600),
        dict(owner=("dead", "pid-gone")),
    ],
)
def test_a_halted_parked_finished_stale_or_dead_run_does_not_count(runs, kw):
    runs.add("gone-run", **kw)
    assert _ids() == []


@pytest.mark.parametrize("home", ["state", "scratch"])
def test_a_died_mid_stage_halt_marker_in_either_record_home_ends_a_fresh_run(runs, home):
    runs.add("ask-20261218T140754-391bad")
    run_dir = runs.root / home / "warp" / "ask-20261218T140754-391bad"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": "halted", "reason": "died_mid_stage"}), encoding="utf-8")
    assert _ids() == []


def test_a_resumed_marker_in_scratch_does_not_end_a_fresh_run(runs):
    runs.add("ask-20261218T140754-391bad")
    run_dir = runs.root / "scratch" / "warp" / "ask-20261218T140754-391bad"
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
    assert _ids() == ["ask-20261218T140754-391bad"]


def test_a_fresh_run_whose_owner_session_the_registry_reports_dead_does_not_count(runs, monkeypatch):
    from coordinator_core.session import host_session_registry

    asked = []
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, *a, **k: asked.append(sid) or True)
    runs.add("dead-owner-run")
    assert _ids() == []
    assert asked == [SESSION]


def test_a_fresh_run_with_an_unknown_owner_still_counts(runs, monkeypatch):
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, *a, **k: False)
    runs.add("unknown-owner-run")
    assert _ids() == ["unknown-owner-run"]


def test_a_registry_read_failure_never_reads_as_dead(runs, monkeypatch):
    from coordinator_core.session import host_session_registry

    def boom(*a, **k):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(host_session_registry, "host_gone", boom)
    runs.add("unreadable-registry-run")
    assert _ids() == ["unreadable-registry-run"]


def test_the_registry_is_not_read_for_a_run_with_a_live_owner_signal(runs, monkeypatch):
    from coordinator_core.session import host_session_registry

    monkeypatch.setattr(host_session_registry, "host_gone", lambda *a, **k: pytest.fail("registry read"))
    runs.add("live-signal-run", owner=("live", "heartbeat"))
    assert _ids() == ["live-signal-run"]


def test_a_run_replaced_by_a_later_run_of_its_sizing_does_not_count(runs):
    warp = Path(record_homes.home_dir(str(runs.root), "warp"))
    old, new = "warp-2026-12-18-x-1b73ba-20261218T130000-bbbbbb", "warp-2026-12-18-x-1b73ba-20261218T150000-aaaaaa"
    runs.add(old)
    runs.add(new)
    for rid, started in ((old, "2026-12-18T13:00:00Z"), (new, "2026-12-18T15:00:00Z")):
        stage = json.loads((warp / rid / "run-stage.json").read_text(encoding="utf-8"))
        (warp / rid / "run-stage.json").write_text(json.dumps({**stage, "started_at": started}), encoding="utf-8")
        (warp / rid / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/2026-12-18-x-1b73ba.yaml"}), encoding="utf-8")
    assert _ids() == [new]


def _roll_env(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.delenv(breadcrumb.PUBLISH_HOLDER_TOKEN_ENV, raising=False)
    clone = tmp_path / "clone"
    (clone / "coordinator_core").mkdir(parents=True)
    (clone / "coordinator_core" / "_engine_source_head").write_text("sha:old\n")
    calls = []

    def ff(root, *, own_hold=False):
        calls.append(own_hold)
        if not own_hold:
            return SimpleNamespace(ok=False, reason="", behind=1, ahead=0, dirty=False, fast_forwarded=False, deferred_to_roll=True)
        return SimpleNamespace(ok=True, reason="", behind=0, ahead=0, dirty=False, fast_forwarded=True, deferred_to_roll=False)

    monkeypatch.setattr(live_runs, "drain_for_handover", lambda root, **k: ([], 0.0))
    monkeypatch.setattr(pair_stop, "probe_pair_terminable", lambda root, **k: [])
    monkeypatch.setattr(handover, "start_successor_pair_in_hold", lambda root, **k: True)
    monkeypatch.setattr(engine_roll, "live_fire_pids", lambda: [])
    monkeypatch.setattr(engine_roll, "hold_path", lambda: tmp_path / "hold.json")
    monkeypatch.setattr(engine_roll, "refresh_installs", lambda root: {})
    monkeypatch.setattr(engine_roll, "level_stamp", lambda root: None)
    return clone, ff, calls


def test_a_roll_waits_on_an_in_session_run_and_names_its_id_and_owner(runs, tmp_path, monkeypatch):
    clone, ff, calls = _roll_env(tmp_path, monkeypatch)
    runs.add("ask-20261218T140754-06e962")
    out = engine_roll.roll(clone, fast_forward=ff)
    assert out["outcome"] == "roll_waiting_fires" and out["ok"] is False
    assert "ask-20261218T140754-06e962" in out["reason"] and SESSION in out["reason"]
    assert calls == []
    runs.tokens.clear()
    assert engine_roll.roll(clone, fast_forward=ff)["outcome"] == "rolled"


def test_now_rolls_past_an_in_session_run(runs, tmp_path, monkeypatch):
    clone, ff, _ = _roll_env(tmp_path, monkeypatch)
    runs.add("ask-20261218T140754-06e962")
    assert engine_roll.roll(clone, fast_forward=ff, now=True)["outcome"] == "rolled"


ENGINE_KEY = json.dumps(["/repo", "dlv-x", "predecessor", "warp-old"])
RESUME_SCRIPT = "/repo/state/warp/rearmed-run/resume-script.workflow.mjs"


@pytest.fixture
def rearmed(runs, tmp_path, monkeypatch):
    """A run the engine re-armed: staged, resumed, its launch parked, nothing dispatched."""
    from coordinator_core import launch_records, warp_live

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)

    def arm(*, resumed=300, active=None, call=ENGINE_KEY, launched=None):
        runs.add("rearmed-run", ago=resumed if active is None else active)
        d = Path(record_homes.home_dir(str(runs.root), "warp")) / "rearmed-run"
        stage = json.loads((d / "run-stage.json").read_text(encoding="utf-8"))
        stage["resumed_at"] = stage["last_activity_at"] if active is None else _iso(resumed)
        (d / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
        (d / "halted.json").write_text(json.dumps({"status": "resumed"}), encoding="utf-8")
        (d / "refire-pending.json").write_text(
            json.dumps({"script_path": RESUME_SCRIPT, "tool_use_id": call}), encoding="utf-8"
        )
        if launched is not None:
            path = Path(launch_records.record_path(str(managed), SESSION, "task1"))
            path.parent.mkdir(parents=True, exist_ok=True)
            fired = datetime.now(timezone.utc).timestamp() - launched
            path.write_text(
                json.dumps({"scriptPath": RESUME_SCRIPT, "fired_at": fired, "tool_use_id": "toolu_9"}), encoding="utf-8"
            )

    return arm


def test_a_voided_or_unfired_rearm_is_not_live_work(rearmed):
    rearmed()
    assert _ids() == []


@pytest.mark.parametrize(
    "kw",
    [
        dict(resumed=30),
        dict(resumed=300, active=60),
        dict(call="toolu_1"),
        dict(launched=200),
    ],
    ids=["inside the grace", "activity since", "a harness call", "a launch record since"],
)
def test_a_rearmed_run_with_any_sign_of_a_launch_still_counts(rearmed, kw):
    rearmed(**kw)
    assert _ids() == ["rearmed-run"]


def test_a_rearmed_run_with_a_live_fire_still_counts(rearmed, monkeypatch):
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda root, run_id: True)
    rearmed()
    assert _ids() == ["rearmed-run"]


@pytest.mark.parametrize("minted_ago, submission, counted", [
    (900, {"tool_use_id": json.dumps(["/repo", "ask-old"])}, False),
    (30, {"tool_use_id": json.dumps(["/repo", "ask-old"])}, True),
    (900, {"tool_use_id": "toolu_01abc"}, True),
])
def test_a_made_run_holds_no_roll_once_nothing_shows_a_start(runs, monkeypatch, minted_ago, submission, counted):
    """A resume the engine made and nobody started, inside the fresh-activity window; one with a session's own call counts."""
    from coordinator_core import warp_live

    runs.add("made-run", stage="minted", ago=60)
    record = {"run_id": "made-run", "session_id": SESSION, "script_path": "scratch/warp/made-run.workflow.mjs",
              "minted_at": datetime.now(timezone.utc).timestamp() - minted_ago}
    monkeypatch.setattr(run_token, "held_records", lambda r, **k: [record])
    monkeypatch.setattr(warp_live, "_token_record", lambda root, run_id: record)
    folder = runs.root / "scratch" / "warp" / "made-run"
    folder.mkdir(parents=True)
    (folder / "submission.json").write_text(json.dumps({"session_id": SESSION, **submission}), encoding="utf-8")
    assert _ids() == (["made-run"] if counted else [])
