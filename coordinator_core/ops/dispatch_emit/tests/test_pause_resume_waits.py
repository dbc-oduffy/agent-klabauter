"""A wait on a halted or dead holder resolves itself: no PM flag, the holder is resumed or dropped, dependents stay parked."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    ask_compose, blocker_check, halted_run, pause_resume, pending_oracle, refire_budget, stage_wait, stranded_wait,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, record_dir

pytestmark = pytest.mark.complete

WAITER = "ask-20261201T204310-22f34b"
HOLDER = "warp-2026-12-01-holder-20261201T203000-8a6b4a"
REL = "state/sizings/2026-12-01-holder.yaml"
WAITER_REL = "state/sizings/2026-12-01-waiter.yaml"
BASE = "a" * 40
MOVED = "b" * 40
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
PEER = [{"path": "a.py", "measured": "x", "landing": "y"}]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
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
        "interaction_mode": "pm", "deliverable_id": "dlv-holder-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-01", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _halt_holder(repo: Path, kind: str, **kw) -> None:
    halted_run.write_halt_marker(record_dir(repo, HOLDER), halted=kind, sizing_rel=REL, run_base_sha=BASE, **kw)


def _park(repo: Path, **kw) -> None:
    stage_wait.park(repo, WAITER, [HOLDER], [], session_id="s1", sizing_rel=WAITER_REL, reason="co-tenant-wait", **kw)


def _spooled(repo: Path) -> list[dict]:
    return [
        json.loads(spool.read_entry(spool.entry_path(str(repo), sid))[1])["tool_input"]["args"]
        for sid in spool.list_pending(str(repo))
    ]


def _holder_refires(repo: Path) -> list[dict]:
    return [a for a in _spooled(repo) if a[RESUME_RUN_ID_ARG] == HOLDER]


def _flags(repo: Path) -> list[Path]:
    flags = repo / "state" / "pm-flags"
    return sorted(flags.glob("*.json")) if flags.is_dir() else []


def _open_live_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The holder keeps a live token: `blocker_check` reads it `live` with no sizing, so only `stage_wait` acts."""
    monkeypatch.setattr(blocker_check, "_run_end", lambda root, owner, home=None: blocker_check.Verdict(blocker_check.LIVE, {}))


def test_co_tenant_dependency_holder_whose_cause_cleared_is_resumed_uncharged(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_dependency", refused_paths=PEER)
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: MOVED)
    _open_live_verdict(monkeypatch)
    _park(repo)

    acts = stage_wait.resume_halted_holders(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("holder-resume", HOLDER)]
    (args,) = _holder_refires(repo)
    assert args["sizing"] == REL
    assert not refire_budget._path(repo, REL).exists()
    assert stage_wait.read(repo, WAITER)["started"] is False
    assert stage_wait.resume_halted_holders(repo, now=1001.0) == []
    assert len(_holder_refires(repo)) == 1


def test_waiter_behind_an_uncleared_halted_holder_refires_it_then_proceeds_past_it(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_dependency")
    _open_live_verdict(monkeypatch)
    _park(repo)
    moment = 1000.0
    cooldown = stage_wait.HOLDER_COOLDOWN_S + 1

    for attempt in range(pending_oracle.MAX_AUTO_REFIRES):
        acts = stage_wait.resume_halted_holders(repo, now=moment + attempt * cooldown)
        assert [(a["action"], a["attempt"]) for a in acts] == [("holder-refire", attempt + 1)]
        assert stage_wait.read(repo, WAITER)["started"] is False
    final = stage_wait.resume_halted_holders(repo, now=moment + 10 * cooldown)

    assert [(a["action"], a["owner"]) for a in final] == [("proceed-without-holder", HOLDER)]
    assert final[0]["woken"]["run_id"] == WAITER
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and record["proceeded_without"] == [HOLDER] and record["blockers"] == []
    assert _flags(repo) == []


def test_a_refire_inside_the_cooldown_waits(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_dependency")
    _open_live_verdict(monkeypatch)
    _park(repo)
    assert len(stage_wait.resume_halted_holders(repo, now=1000.0)) == 1

    assert stage_wait.resume_halted_holders(repo, now=1000.0 + stage_wait.HOLDER_COOLDOWN_S - 1) == []
    assert len(_holder_refires(repo)) == 1


def test_a_decision_pause_holder_keeps_its_dependents_parked(repo, monkeypatch) -> None:
    _halt_holder(repo, "room")
    _open_live_verdict(monkeypatch)
    _park(repo)

    assert stage_wait.resume_halted_holders(repo, now=1000.0 + 100 * stage_wait.HOLDER_COOLDOWN_S) == []
    assert _holder_refires(repo) == []
    assert stage_wait.read(repo, WAITER)["started"] is False


def test_a_holder_stranded_wait_already_refires_is_left_to_it_until_its_cause_clears(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_dependency", refused_paths=PEER)
    _park(repo)

    assert stage_wait.resume_halted_holders(repo, now=1000.0) == []
    monkeypatch.setattr(pause_resume.git_state, "head_sha", lambda root, **kw: MOVED)
    assert [a["action"] for a in stage_wait.resume_halted_holders(repo, now=1000.0)] == ["holder-resume"]


def test_the_idle_tick_resumes_the_holder_and_starts_a_dropped_waiter(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_dependency")
    _open_live_verdict(monkeypatch)
    _park(repo)
    resumed: list = []
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, "_resume_stage_waiter", lambda root, waiter, sha=None: resumed.append(waiter["run_id"]))
    monkeypatch.setattr(pending_oracle, "_last_tick", {})
    cooldown = stage_wait.HOLDER_COOLDOWN_S + 1

    assert pending_oracle.on_idle_tick([repo], now=1000.0) is True
    for step in range(1, pending_oracle.MAX_AUTO_REFIRES + 1):
        assert pending_oracle.on_idle_tick([repo], now=1000.0 + step * max(cooldown, pending_oracle.TICK_INTERVAL_S)) is True

    assert len(_holder_refires(repo)) == pending_oracle.MAX_AUTO_REFIRES
    assert resumed == [WAITER]
    assert stage_wait.read(repo, WAITER)["started"] is True


def test_a_predecessor_halt_leaves_the_dependent_parked_and_its_landing_resumes_it(repo) -> None:
    _halt_holder(repo, "review_blocked")
    _park(repo)

    assert stage_wait.sweep_terminal(repo) == []
    assert stage_wait.read(repo, WAITER)["started"] is False

    marker = record_dir(repo, HOLDER) / halted_run.HALTED_FILE
    marker.write_text(json.dumps({"status": "landed", "sha": "c" * 40}), encoding="utf-8")

    assert [w["run_id"] for w in stage_wait.sweep_terminal(repo)] == [WAITER]
    assert stage_wait.read(repo, WAITER)["started"] is True


@pytest.mark.parametrize("policy", [None, "surface", "proceed"])
def test_a_dead_remote_predecessor_is_dropped_with_no_pm_flag_under_every_policy(repo, policy) -> None:
    kw = {} if policy is None else {"on_blocker_dead": policy}
    stage_wait.park(repo, WAITER, [{"kind": "remote_run", "ref": "box-run-1"}], [], session_id="s1", sizing_rel=WAITER_REL, **kw)
    result = blocker_check.remote_result_path(repo, "box-run-1")
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(json.dumps({"status": "dead"}), encoding="utf-8")

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["proceed-without-owner"]
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and record["proceeded_without"] == ["box-run-1"]
    assert record["on_blocker_dead"] == "proceed" and "status" not in record
    assert _flags(repo) == [] and pending_oracle.open_flags(repo) == []


def test_a_dead_owner_is_refired_then_dropped_at_the_cap_with_no_pm_flag(repo) -> None:
    run_dir = repo / "state" / "warp" / "ask-20261201T204100-0bac9d"
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text(
        json.dumps({"status": "halted", "sizing_rel": REL, "halted": "dependents_unstarted"}), encoding="utf-8"
    )
    stage_wait.park(repo, WAITER, ["ask-20261201T204100-0bac9d"], [], session_id="s1", sizing_rel=WAITER_REL, on_blocker_dead="surface")
    moment = 1000.0
    step = stranded_wait.REFIRE_COOLDOWN_S + 1

    for n in range(stranded_wait.MAX_STRANDED_REFIRES):
        assert [a["action"] for a in stranded_wait.sweep(repo, now=moment + n * step)] == ["owner-refire"]
    final = stranded_wait.sweep(repo, now=moment + 10 * step)

    assert [a["action"] for a in final] == ["proceed-without-owner"]
    assert stage_wait.read(repo, WAITER)["started"] is True
    assert _flags(repo) == []


def test_a_genuine_pending_oracle_row_still_writes_its_pm_flag(repo) -> None:
    entry = {"owner": "dba", "closing_check": {"command": ["true"], "expect": ""}, "requester_citation": "turn 3"}

    row_path = pending_oracle.write_pm_flag(repo, WAITER, "C4", entry)
    held = pending_oracle.write_pm_flag(repo, WAITER, "blocker-run_end-x", entry)
    refused = pending_oracle.write_pm_flag(repo, WAITER, "close-landed-refused", entry)

    assert row_path.is_file() and json.loads(row_path.read_text(encoding="utf-8"))["needs_pm"] is True
    assert not held.exists() and not refused.exists()
    assert [f["row"] for f in pending_oracle.open_flags(repo)] == ["C4"]


def test_a_refused_close_landed_hold_resolves_on_the_next_sweep_without_a_flag(repo) -> None:
    stage_wait.park(repo, WAITER, [HOLDER], [], session_id="s1", sizing_rel=WAITER_REL, resume_action="close_landed")
    stranded_wait.hold_close_landed(repo, stage_wait.read(repo, WAITER), "d" * 40, "refused")
    assert stage_wait.read(repo, WAITER)["status"] == "attention"

    stranded_wait.sweep(repo, now=1000.0)
    assert stage_wait.read(repo, WAITER)["status"] == "attention"

    (stage_wait._wait_dir(repo) / f"{WAITER}.hold").unlink()
    stranded_wait.sweep(repo, now=1001.0)

    record = stage_wait.read(repo, WAITER)
    assert record.get("status") != "attention" and record["resume_action"] == "refire"
    assert _flags(repo) == []


def _park_with_writes(repo: Path, writes: list, reason: str = "co-tenant-wait") -> None:
    stage_wait.park(repo, WAITER, [HOLDER], writes, session_id="s1", sizing_rel=WAITER_REL, reason=reason)


def _no_owner(monkeypatch: pytest.MonkeyPatch, owner: object = None) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda root, path, *, exclude_run_id, include_waiting=False: {"run_id": owner, "state": "live" if owner else None},
    )


def test_a_co_tenant_wait_on_a_halted_holder_lands_the_waiters_uncontended_writes(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_wait")
    _open_live_verdict(monkeypatch)
    _no_owner(monkeypatch)
    _park_with_writes(repo, ["coordinator_core/x.py"])

    acts = stage_wait.resume_halted_holders(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("release-uncontended", HOLDER)]
    assert acts[0]["woken"]["run_id"] == WAITER
    assert stage_wait.read(repo, WAITER)["started"] is True
    assert _holder_refires(repo) == [] and _flags(repo) == []


def test_a_co_tenant_wait_whose_writes_a_live_peer_holds_stays_parked(repo, monkeypatch) -> None:
    _halt_holder(repo, "co_tenant_wait")
    _open_live_verdict(monkeypatch)
    _no_owner(monkeypatch, owner="ask-live-peer")
    _park_with_writes(repo, ["coordinator_core/x.py"])

    acts = stage_wait.resume_halted_holders(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["holder-refire"]
    assert stage_wait.read(repo, WAITER)["started"] is False


def test_a_stage_wait_on_a_paused_holder_is_not_released_by_uncontended_writes(repo, monkeypatch) -> None:
    _halt_holder(repo, "room")
    _open_live_verdict(monkeypatch)
    _no_owner(monkeypatch)
    _park_with_writes(repo, ["coordinator_core/x.py"], reason="")

    assert stage_wait.resume_halted_holders(repo, now=1000.0) == []
    assert stage_wait.read(repo, WAITER)["started"] is False


def test_a_dead_predecessor_with_uncontended_writes_releases_the_wait(repo, monkeypatch) -> None:
    monkeypatch.setattr(blocker_check, "_run_end", lambda root, owner, home=None: blocker_check.Verdict(blocker_check.DEAD, {}))
    _no_owner(monkeypatch)
    _park_with_writes(repo, ["coordinator_core/x.py"], reason="")

    acts = stage_wait.resume_halted_holders(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["release-uncontended"]
    assert stage_wait.read(repo, WAITER)["started"] is True and _flags(repo) == []


def test_wait_released_refuses_empty_writes_and_a_failed_lookup(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    assert pause_resume.wait_released(repo, WAITER, []) is False
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *a, **k: (_ for _ in ()).throw(OSError("lookup failed")))
    assert pause_resume.wait_released(repo, WAITER, ["a.py"]) is False
