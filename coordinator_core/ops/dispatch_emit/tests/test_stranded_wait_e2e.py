"""A parked co-tenant waiter recovers a halted, launcherless owner before resuming."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner, run_token, stage_wait, stranded_wait
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = pytest.mark.complete

WAITER = "ask-20261123T080000-280a50"
OWNER = "ask-20261123T084702-0bac9d"
LANDED_REFIRE = "ask-20261124T020000-0bac9d"
OWNER_SIZING = "state/sizings/2026-11/2026-11-23-owner-0bac9d.yaml"
WAITER_SIZING = "state/sizings/2026-11/2026-11-23-waiter-280a50.yaml"
PEER = "pkg/peer.py"
TICK_BUDGET_MS = 50


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({root.resolve()}))
    sizing = root / OWNER_SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text("status: routed\ndeliverable_id: dlv-owner\n", encoding="utf-8")
    return root


def _spooled(root: Path) -> list[dict]:
    return [
        json.loads(spool.read_entry(spool.entry_path(str(root), sid))[1])["tool_input"]["args"]
        for sid in spool.list_pending(str(root))
    ]


def _refires_of(root: Path, run_id: str) -> list[dict]:
    return [a for a in _spooled(root) if a[RESUME_RUN_ID_ARG] == run_id]


def _stage(root: Path, run_id: str, stage: str) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": stage, "last_activity_at": "2026-11-24T02:00:00Z"}), encoding="utf-8")


def _halt_owner_at_commit(root: Path) -> None:
    run_dir = root / "state" / "warp" / OWNER
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({
        "status": "halted",
        "sizing_rel": OWNER_SIZING,
        "halted": "halted at commit: verify-overlay red",
        "run_artifacts": {"withheld": {PEER: "kept"}},
    }), encoding="utf-8")
    _stage(root, OWNER, "halted")


def _timed_tick(root: Path, now: float) -> tuple[list[dict], float]:
    start = time.process_time()
    acts = stranded_wait.sweep(root, now=now)
    return acts, (time.process_time() - start) * 1000


def test_idle_tick_refires_the_halted_owner_first_then_the_waiter_once_the_owner_lands(repo, monkeypatch) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=WAITER_SIZING)
    stage_wait.park(
        repo, WAITER, [OWNER], [PEER], session_id="waiter-sess", sizing_rel=WAITER_SIZING, reason="co-tenant-wait",
        on_blocker_dead="proceed",
    )
    _halt_owner_at_commit(repo)
    assert not run_token.is_live(repo, OWNER) and run_token.escrowed(repo, OWNER) is None
    assert co_tenant_owner._halted_marker(repo, OWNER) is not None

    spawns: list = []

    def _spawn(*args, **kwargs):
        spawns.append(args)
        raise AssertionError("idle tick spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _spawn)
    now = time.time()

    first, first_ms = _timed_tick(repo, now)
    assert [(a["action"], a["owner"], a["waiter"]) for a in first] == [("owner-refire", OWNER, WAITER)]
    (owner_args,) = _spooled(repo)
    assert owner_args[RESUME_RUN_ID_ARG] == OWNER and owner_args["sizing"] == OWNER_SIZING
    assert stage_wait.read(repo, WAITER)["started"] is False

    idle, idle_ms = _timed_tick(repo, now + 5)
    assert idle == [] and len(_spooled(repo)) == 1

    _marker(repo, OWNER, status="landed", sha="a" * 40)

    second, second_ms = _timed_tick(repo, now + 10)
    assert [(a["action"], a["owner"], a["waiter"]) for a in second] == [("wake", OWNER, WAITER)]
    (waiter_args,) = _refires_of(repo, WAITER)
    assert waiter_args["sizing"] == WAITER_SIZING and waiter_args["repo"] == str(repo.resolve())
    assert len(_refires_of(repo, OWNER)) == 1
    assert stage_wait.read(repo, WAITER)["started"] is True

    after, after_ms = _timed_tick(repo, now + 15)
    assert after == [] and len(_refires_of(repo, WAITER)) == 1

    print(
        f"TICKS process_ms owner-refire={first_ms:.2f} idle={idle_ms:.2f} wake={second_ms:.2f} after={after_ms:.2f} "
        f"spawns={len(spawns)} spool_ids={spool.list_pending(str(repo))}"
    )
    assert max(first_ms, idle_ms, second_ms, after_ms) < TICK_BUDGET_MS
    assert spawns == []


def test_owner_that_has_not_landed_keeps_the_waiter_parked_without_duplicate_refires(repo) -> None:
    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=WAITER_SIZING)
    stage_wait.park(
        repo, WAITER, [OWNER], [PEER], session_id="waiter-sess", sizing_rel=WAITER_SIZING, reason="co-tenant-wait",
        on_blocker_dead="proceed",
    )
    _halt_owner_at_commit(repo)
    moment = time.time()
    assert [a["action"] for a in stranded_wait.sweep(repo, now=moment)] == ["owner-refire"]
    for n in range(1, 7):
        assert stranded_wait.sweep(repo, now=moment + n * (stranded_wait.REFIRE_COOLDOWN_S + 1)) == []
    assert len(_refires_of(repo, OWNER)) == 1
    assert _refires_of(repo, WAITER) == []
    assert not stage_wait.read(repo, WAITER)["started"]
    assert co_tenant_owner._proceeded_without(repo, WAITER) == frozenset()


def _marker(root: Path, run_id: str, **fields: object) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps(fields), encoding="utf-8")


def test_status_op_reports_engine_resume_with_the_marker_sha_and_a_halted_blocker_as_waiting_never_flagged(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_close_hand_landed, stage_wait_status

    sha = "b" * 40
    monkeypatch.setattr(run_close_hand_landed, "_handler", lambda *_a, **_k: {"ok": True})
    stage_wait.park(
        repo, WAITER, [{"kind": "run_landed", "ref": OWNER}], [], session_id="waiter-sess",
        sizing_rel=WAITER_SIZING, resume_action="close_landed",
    )
    other = "ask-20261123T080000-0ddba1"
    stage_wait.park(repo, other, [{"kind": "run_end", "ref": LANDED_REFIRE}], [], session_id="s2", sizing_rel=WAITER_SIZING)
    _marker(repo, OWNER, status="landed", sha=sha)
    _marker(repo, LANDED_REFIRE, status="halted", sizing_rel=OWNER_SIZING, halted="dependents_unstarted")

    stranded_wait.sweep(repo, now=time.time())

    resumed = stage_wait_status.stage_wait_status({"run_id": WAITER}, repo)
    assert (resumed["status"], resumed["resumed_by"], resumed["session"], resumed["action"], resumed["sha"]) == (
        "resumed", "engine", None, "close_landed", sha,
    )
    held = stage_wait_status.stage_wait_status({"run_id": other}, repo)
    assert held["status"] == "waiting" and not held["flag"] and held["sha"] is None
    assert "proceeded_without" not in stage_wait.read(repo, other)
    assert not (repo / "state" / "pm-flags").exists()


OWNER_SESSION = "owner-sess"
WAITER_SESSION = "waiter-sess"
REPO_EM = "repo-em-sess"


@pytest.fixture
def hosts(repo, monkeypatch: pytest.MonkeyPatch) -> dict:
    from coordinator_core.agent_pipe import bridge
    from coordinator_core.group_em import read_pass
    from coordinator_core.ops.dispatch_emit import halt_split_tree
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.session import liveness

    state: dict = {"sent": [], "gem": [], "ended": set(), "live_repo": [], "owner": (True, "stable-pid")}

    def session_live_with_basis(sid, cwd=None):
        return state["owner"] if sid == OWNER_SESSION else (True, "stable-pid")

    class _Delivery:
        status = "delivered"

    monkeypatch.setattr(liveness, "session_live_with_basis", session_live_with_basis)
    monkeypatch.setattr(completion, "recipient_ended", lambda target: target in state["ended"])
    monkeypatch.setattr(bridge, "make_message", lambda sender, target, text: (target, text))
    monkeypatch.setattr(bridge, "route", lambda msg: state["sent"].append(msg) or _Delivery())
    monkeypatch.setattr(
        read_pass, "fetch_live_agents",
        lambda _root, **_k: [{"sessionId": s, "cwd": str(repo)} for s in state["live_repo"]],
    )
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: state["gem"].append(text) or True)
    return state


@pytest.fixture
def surface_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """`stage_wait.read` stamps every record `DEAD_POLICY`; the notice branch of `_tick_record` runs only on `surface`."""
    monkeypatch.setattr(stage_wait, "DEAD_POLICY", "surface")


def _pm_flags(root: Path) -> list:
    flags = root / "state" / "pm-flags"
    return sorted(p.name for p in flags.iterdir()) if flags.is_dir() else []


def _park_waiter(root: Path) -> None:
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id=WAITER_SESSION, sizing_rel=WAITER_SIZING)
    stage_wait.park(
        root, WAITER, [{"kind": "run_end", "ref": OWNER}], [PEER], session_id=WAITER_SESSION,
        sizing_rel=WAITER_SIZING, reason="co-tenant-wait",
    )


def _undriven_halted_owner(root: Path, undriven_s: float) -> None:
    _marker(root, OWNER, status="halted", sizing_rel=OWNER_SIZING, halted="halted at commit: verify-overlay red",
            run_artifacts={"withheld": {PEER: "kept"}})
    aged = time.time() - undriven_s
    os.utime(root / "state" / "warp" / OWNER / "halted.json", (aged, aged))


def _admit_owner_recovery(root: Path, moment: float) -> float:
    assert stranded_wait.on_idle_tick([root], now=moment) is True
    assert len(_refires_of(root, OWNER)) == 1
    return moment + stranded_wait.REFIRE_COOLDOWN_S + 1


def test_host_dead_owner_token_with_no_marker_wakes_the_waiter_through_the_idle_tick(repo, hosts) -> None:
    run_token.mint(repo, OWNER, "o.mjs", marker=True, session_id=OWNER_SESSION, sizing_rel=OWNER_SIZING)
    _park_waiter(repo)
    assert run_token.is_live(repo, OWNER) and co_tenant_owner._halted_marker(repo, OWNER) is None

    assert stranded_wait.on_idle_tick([repo]) is False
    assert stage_wait.read(repo, WAITER)["started"] is False

    hosts["owner"] = (False, "host-gone")
    assert stranded_wait.on_idle_tick([repo], now=time.time() + stranded_wait.REVALIDATE_S + 1) is True

    from coordinator_core.ops.dispatch_emit import stage_wait_status

    assert stage_wait.read(repo, WAITER)["started"] is True
    assert stage_wait_status.stage_wait_status({"run_id": WAITER}, repo)["status"] == "waiting"
    _marker(repo, WAITER, status="running")
    woke = stage_wait_status.stage_wait_status({"run_id": WAITER}, repo)
    assert (woke["status"], woke["resumed_by"], woke["session"]) == ("resumed", "engine", None)
    assert len(_refires_of(repo, WAITER)) == 1 and _refires_of(repo, OWNER) == []
    ((target, text),) = hosts["sent"]
    assert target == WAITER_SESSION and f"run {WAITER} woken by the engine after " in text
    assert "refire spooled, not started" in text and "resumed by the engine" not in text
    assert hosts["gem"] == [] and _pm_flags(repo) == []

    assert stranded_wait.on_idle_tick([repo]) is False and len(_refires_of(repo, WAITER)) == 1


def test_a_recency_window_witness_never_wakes_the_waiter(repo, hosts) -> None:
    run_token.mint(repo, OWNER, "o.mjs", marker=True, session_id=OWNER_SESSION, sizing_rel=OWNER_SIZING)
    _park_waiter(repo)
    hosts["owner"] = (False, "recency-window")

    assert stranded_wait.on_idle_tick([repo]) is False
    assert stage_wait.read(repo, WAITER)["started"] is False and _refires_of(repo, WAITER) == []


def test_undriven_halt_surfaces_to_the_waiter_once_after_recovery_is_queued(repo, hosts, surface_policy) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    _park_waiter(repo)
    _undriven_halted_owner(repo, blocker_check.UNDRIVEN_HALT_AGE_S * 2)

    moment = _admit_owner_recovery(repo, time.time())
    assert hosts["sent"] == [] and _pm_flags(repo) == []

    assert stranded_wait.on_idle_tick([repo], now=moment) is True

    ((target, text),) = hosts["sent"]
    assert target == WAITER_SESSION
    assert OWNER in text and halt_pauses.resume_command_for(OWNER) in text and f"{WAITER}.hold" in text
    assert _pm_flags(repo) == [] and hosts["gem"] == []
    record = stage_wait.read(repo, WAITER)
    assert record["status"] == "attention" and record["em_notice"]["target"] == WAITER_SESSION
    assert len(_refires_of(repo, OWNER)) == 1

    assert stranded_wait.on_idle_tick([repo], now=moment + 5) is False and len(hosts["sent"]) == 1


def test_waiter_session_ended_notice_goes_to_a_live_repo_em_never_the_group_em(repo, hosts, surface_policy) -> None:
    _park_waiter(repo)
    _undriven_halted_owner(repo, blocker_check.UNDRIVEN_HALT_AGE_S * 2)
    hosts["ended"].add(WAITER_SESSION)
    hosts["live_repo"].append(REPO_EM)

    moment = _admit_owner_recovery(repo, time.time())
    assert stranded_wait.on_idle_tick([repo], now=moment) is True

    ((target, text),) = hosts["sent"]
    assert target == REPO_EM and OWNER in text
    assert stage_wait.read(repo, WAITER)["em_notice"]["target"] == REPO_EM
    assert hosts["gem"] == [] and _pm_flags(repo) == []


def test_waiter_whose_own_ask_landed_is_retired_and_raises_no_notice_or_flag(repo, hosts, surface_policy) -> None:
    _park_waiter(repo)
    _marker(repo, WAITER, status="landed", sha="c" * 40)
    _undriven_halted_owner(repo, blocker_check.UNDRIVEN_HALT_AGE_S * 2)

    moment = _admit_owner_recovery(repo, time.time())
    assert stranded_wait.on_idle_tick([repo], now=moment) is True

    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and record["retired_landed"] == WAITER and record.get("status") != "attention"
    assert hosts["sent"] == [] and hosts["gem"] == [] and _pm_flags(repo) == []
    assert not (repo / "state" / "stage-wait" / f"{WAITER}.hold").exists()
    assert _refires_of(repo, WAITER) == []

    assert stranded_wait.on_idle_tick([repo], now=moment + 5) is False
    assert hosts["sent"] == [] and _pm_flags(repo) == []


def test_minted_never_ran_waiter_whose_ask_landed_under_a_sibling_retires_without_a_marker(repo, hosts, surface_policy) -> None:
    never_ran = "warp-2026-11-30-settings-home-rename-aaaa42-20261130T160449-6a731f"
    sibling = "warp-2026-11-30-settings-home-rename-aaaa42-20261130T170000-f6a28c"
    run_token.mint(repo, never_ran, "w.mjs", marker=True, session_id=WAITER_SESSION, sizing_rel=WAITER_SIZING)
    stage_wait.park(
        repo, never_ran, [{"kind": "run_end", "ref": OWNER}], [PEER], session_id=WAITER_SESSION,
        sizing_rel=WAITER_SIZING, reason="co-tenant-wait",
    )
    _marker(repo, sibling, status="landed", sha="d" * 40)
    _undriven_halted_owner(repo, blocker_check.UNDRIVEN_HALT_AGE_S * 2)
    assert co_tenant_owner._halted_marker(repo, never_ran) is None

    moment = _admit_owner_recovery(repo, time.time())
    assert stranded_wait.on_idle_tick([repo], now=moment) is True

    record = stage_wait.read(repo, never_ran)
    assert record["started"] is True and record["retired_landed"] == sibling
    assert hosts["sent"] == [] and hosts["gem"] == [] and _pm_flags(repo) == []
    assert _refires_of(repo, never_ran) == []

    assert stranded_wait.on_idle_tick([repo], now=moment + 5) is False
    assert hosts["sent"] == [] and _pm_flags(repo) == []
