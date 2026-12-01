"""stranded_wait: a waiter parked behind a dead blocker ends by owner refire, wake, or proceeding without the owner."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import pending_oracle, refire_budget, run_token, stage_wait, stranded_wait
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

pytestmark = pytest.mark.complete

WAITER = "ask-20261123T084702-aaaaaa"
OWNER = "ask-20261123T084702-0bac9d"
OWNER_SIZING = "state/sizings/owner.yaml"
WAITER_SIZING = "state/sizings/waiter.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _marker(root: Path, run_id: str, **fields: object) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps(fields), encoding="utf-8")


def _park(root: Path, run_id: str = WAITER, owner: str = OWNER, **kw: object) -> None:
    stage_wait.park(root, run_id, [owner], [], session_id="s1", sizing_rel=WAITER_SIZING, reason="co-tenant-wait", **kw)


def _spooled(root: Path) -> list[dict]:
    return [
        json.loads(spool.read_entry(spool.entry_path(str(root), sid))[1])["tool_input"]["args"]
        for sid in spool.list_pending(str(root))
    ]


def _owner_refires(root: Path) -> list[dict]:
    return [a for a in _spooled(root) if a[RESUME_RUN_ID_ARG] == OWNER]


@pytest.mark.parametrize(
    "marker,policy",
    [
        ({"status": "halted", "sizing_rel": OWNER_SIZING}, "surface"),
        ({"status": "superseded", "sizing_rel": OWNER_SIZING}, "proceed"),
        ({"status": "halted", "sizing_rel": OWNER_SIZING, "halted": "minted, not started: script unverified"}, "surface"),
    ],
    ids=["halted", "superseded-proceed", "launcherless"],
)
def test_dead_owner_gets_its_refire_spooled_and_the_waiter_keeps_waiting(repo, marker, policy) -> None:
    _marker(repo, OWNER, **marker)
    _park(repo, on_blocker_dead=policy)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"], a["attempt"]) for a in acts] == [("owner-refire", OWNER, 1)]
    (args,) = _owner_refires(repo)
    assert args["sizing"] == OWNER_SIZING
    assert stage_wait.read(repo, WAITER)["started"] is False
    assert [a for a in _spooled(repo) if a[RESUME_RUN_ID_ARG] == WAITER] == []


def test_second_tick_spools_nothing_while_the_refire_is_outstanding(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    stranded_wait.sweep(repo, now=time.time() + 10)

    assert stranded_wait.sweep(repo, now=time.time() + 20) == []
    assert len(_owner_refires(repo)) == 1
    assert stage_wait.read(repo, WAITER)["owner_refires"] == {OWNER: 1}


def test_owner_landed_wakes_the_waiter_and_spools_its_refire_once(repo) -> None:
    _marker(repo, OWNER, status="landed")
    _park(repo)

    first = stranded_wait.sweep(repo, now=1000.0)
    second = stranded_wait.sweep(repo, now=1001.0)

    assert [(a["action"], a["waiter"]) for a in first] == [("wake", WAITER)]
    assert second == []
    (args,) = _spooled(repo)
    assert args[RESUME_RUN_ID_ARG] == WAITER and args["sizing"] == WAITER_SIZING
    assert stage_wait.read(repo, WAITER)["started"] is True


def test_owner_with_no_marker_no_longer_holds_the_path(repo) -> None:
    _park(repo)

    assert [a["action"] for a in stranded_wait.sweep(repo, now=1000.0)] == ["wake"]
    assert [a[RESUME_RUN_ID_ARG] for a in _spooled(repo)] == [WAITER]


def test_marker_without_a_sizing_is_dropped_as_no_owner(repo) -> None:
    _marker(repo, OWNER, status="halted")
    _park(repo)

    assert [a["action"] for a in stranded_wait.sweep(repo, now=1000.0)] == ["wake"]
    assert _owner_refires(repo) == []


def test_live_owner_with_launcher_is_left_alone(repo, monkeypatch) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    monkeypatch.setattr(run_token, "is_live", lambda _root, _run: True)
    monkeypatch.setattr(run_token, "escrowed", lambda _root, _run: "token")

    assert stranded_wait.sweep(repo, now=1000.0) == []
    assert _spooled(repo) == []


def test_live_launcherless_halted_owner_is_refired(repo, monkeypatch) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    monkeypatch.setattr(run_token, "is_live", lambda _root, _run: True)
    monkeypatch.setattr(run_token, "escrowed", lambda _root, _run: None)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["owner-refire"]
    assert len(_spooled(repo)) == 1


def test_resumed_owner_is_left_alone(repo) -> None:
    _marker(repo, OWNER, status="resumed", sizing_rel=OWNER_SIZING)
    _park(repo)

    assert stranded_wait.sweep(repo, now=1000.0) == []
    assert _spooled(repo) == []


def test_past_the_cap_the_waiter_proceeds_without_the_owner_under_proceed_policy(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo, on_blocker_dead="proceed")
    moment = time.time()
    for n in range(stranded_wait.MAX_STRANDED_REFIRES):
        acts = stranded_wait.sweep(repo, now=moment + n * (stranded_wait.REFIRE_COOLDOWN_S + 1))
        assert [a["attempt"] for a in acts] == [n + 1]
    assert len(_owner_refires(repo)) == stranded_wait.MAX_STRANDED_REFIRES

    final = stranded_wait.sweep(repo, now=moment + 10 * (stranded_wait.REFIRE_COOLDOWN_S + 1))

    assert [a["action"] for a in final] == ["proceed-without-owner"]
    record = stage_wait.read(repo, WAITER)
    assert record["proceeded_without"] == [OWNER] and record["blockers"] == [] and record["started"] is True
    assert [a for a in _spooled(repo) if a[RESUME_RUN_ID_ARG] == WAITER] != []
    assert stranded_wait.sweep(repo, now=moment + 99999) == []


def test_owner_that_rehalted_after_the_refire_is_refired_without_the_cooldown(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    moment = time.time()
    stranded_wait.sweep(repo, now=moment)
    assert stranded_wait.sweep(repo, now=moment + 1) == []
    time.sleep(0.05)
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)

    acts = stranded_wait.sweep(repo, now=moment + 5)

    assert [a["attempt"] for a in acts] == [2]


def test_on_idle_tick_reports_whether_it_acted_and_never_raises(repo, monkeypatch) -> None:
    _marker(repo, OWNER, status="landed")
    _park(repo)

    assert stranded_wait.on_idle_tick([repo], now=1000.0) is True
    assert stranded_wait.on_idle_tick([repo], now=1001.0) is False
    monkeypatch.setattr(stranded_wait, "sweep", lambda *_a, **_k: 1 / 0)
    assert stranded_wait.on_idle_tick([repo]) is False


def test_spool_refire_default_source_ids_are_unchanged_and_a_new_source_never_dedupes(repo) -> None:
    assert pending_oracle.spool_refire(repo, OWNER, OWNER_SIZING, 1) is True
    assert pending_oracle.spool_refire(repo, OWNER, OWNER_SIZING, 1) is False
    ids = spool.list_pending(str(repo))
    assert len(ids) == 1
    assert pending_oracle.spool_refire(repo, OWNER, OWNER_SIZING, 1, source="stranded-wait", reason="r") is True
    assert len(spool.list_pending(str(repo))) == 2


def test_fifty_record_tick_is_cheap_and_spawns_nothing(repo, monkeypatch) -> None:
    for n in range(50):
        owner = f"ask-20261123T084702-{n:06x}"
        _marker(repo, owner, status="halted", sizing_rel=OWNER_SIZING)
        _park(repo, run_id=f"ask-20261124T000000-{n:06x}", owner=owner)
    moment = time.time()
    assert len(stranded_wait.sweep(repo, now=moment)) == 50

    def _no_spawn(*_a, **_k):
        raise AssertionError("sweep spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    # The real-home leak check realpaths on every settings_home() call, but only under pytest (conftest
    # sets the env); the warm tick never pays it, so the budget is measured without it.
    from coordinator_core import _settings_home

    assert os.environ.get("COORDINATOR_SETTINGS_HOME")
    monkeypatch.delenv(_settings_home.FORBID_REAL_SETTINGS_HOME_ENV, raising=False)
    start = time.process_time()
    acts = stranded_wait.sweep(repo, now=moment + 1)
    elapsed_ms = (time.process_time() - start) * 1000

    assert acts == []
    assert elapsed_ms < 50


SHA = "a" * 40
DEAD_MARKER = {"status": "halted", "sizing_rel": OWNER_SIZING, "halted": "dependents_unstarted"}


def _flags(root: Path) -> list[Path]:
    return sorted((root / "state" / "pm-flags").glob("*.json")) if (root / "state" / "pm-flags").is_dir() else []


def _waiter_refires(root: Path) -> list[dict]:
    return [a for a in _spooled(root) if a[RESUME_RUN_ID_ARG] == WAITER]


def test_cleared_run_end_resumes_by_refire_stamped_engine_with_no_session(repo) -> None:
    _park(repo)

    stranded_wait.sweep(repo, now=1000.0)

    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["resumed_by"], record["session"], record["action"], record["sha"]) == (
        True, "engine", None, "refire", None,
    )
    assert isinstance(record["resumed_at"], float)
    assert len(_waiter_refires(repo)) == 1


def test_run_landed_blocker_close_landed_ships_at_the_marker_sha_after_retiring_the_token(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_close_hand_landed

    run_token.mint(repo, WAITER, "w.mjs", marker=True, session_id="s1", sizing_rel=WAITER_SIZING)
    stage_wait.park(
        repo, WAITER, [{"kind": "run_landed", "ref": OWNER}], [], session_id="s1", sizing_rel=WAITER_SIZING,
        resume_action="close_landed",
    )
    seen: list = []

    def _handler(params, repo_root=None):
        seen.append((dict(params), run_token.is_live(repo, WAITER)))
        return {"ok": True}

    monkeypatch.setattr(run_close_hand_landed, "_handler", _handler)
    assert stranded_wait.sweep(repo, now=1000.0) == [] and seen == []
    _marker(repo, OWNER, status="landed", sha=SHA)

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [(a["action"], a["waiter"]) for a in acts] == [("wake", WAITER)]
    assert seen == [({"run_id": WAITER, "sha": SHA}, False)]
    record = stage_wait.read(repo, WAITER)
    assert (record["resumed_by"], record["action"], record["sha"], record["session"]) == ("engine", "close_landed", SHA, None)
    assert _spooled(repo) == []
    assert stranded_wait.sweep(repo, now=1002.0) == [] and len(seen) == 1


def test_refused_close_landed_is_attention_never_resumed_and_the_pm_answer_refires(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_close_hand_landed

    stage_wait.park(
        repo, WAITER, [{"kind": "run_landed", "ref": OWNER}], [], session_id="s1", sizing_rel=WAITER_SIZING,
        resume_action="close_landed",
    )
    monkeypatch.setattr(run_close_hand_landed, "_handler", lambda *_a, **_k: {"ok": False, "error": "sha not an ancestor"})
    _marker(repo, OWNER, status="landed", sha=SHA)

    stranded_wait.sweep(repo, now=1000.0)

    record = stage_wait.read(repo, WAITER)
    assert record["started"] is False and record["status"] == "attention" and "resumed_by" not in record
    (flag,) = _flags(repo)
    assert "sha not an ancestor" in flag.read_text(encoding="utf-8")
    assert stranded_wait.sweep(repo, now=1001.0) == [] and _waiter_refires(repo) == []

    flag.unlink()
    acts = stranded_wait.sweep(repo, now=1002.0)

    assert [a["action"] for a in acts] == ["pm-resolved"]
    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["resumed_by"], record["action"]) == (True, "pm", "refire")
    assert "proceeded_without" not in record
    assert len(_waiter_refires(repo)) == 1


def test_notify_action_tells_the_group_em_and_spools_no_refire(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_split_tree

    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    _park(repo, resume_action="notify")

    stranded_wait.sweep(repo, now=1000.0)

    assert len(sent) == 1 and WAITER in sent[0]
    assert _waiter_refires(repo) == []
    assert stage_wait.read(repo, WAITER)["action"] == "notify"


def test_dead_blocker_under_surface_holds_the_park_for_the_pm_and_never_proceeds(repo) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("attention", OWNER)]
    record = stage_wait.read(repo, WAITER)
    assert record["status"] == "attention" and record["started"] is False
    assert "proceeded_without" not in record
    (flag,) = _flags(repo)
    text = flag.read_text(encoding="utf-8")
    assert OWNER in text and "dead run_end" in text
    assert stranded_wait.sweep(repo, now=1001.0) == [] and _flags(repo) == [flag]
    assert _spooled(repo) == []
    assert stage_wait.expired(repo, WAITER, now=1000.0 + 10 * stage_wait.STAGE_WAIT_DEADLINE_S) is False


def test_answered_attention_flag_resumes_without_the_blocker_recorded_as_pm(repo) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)
    stranded_wait.sweep(repo, now=1000.0)
    _flags(repo)[0].unlink()

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["pm-resolved"]
    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["resumed_by"], record["proceeded_without"], record["blockers"]) == (
        True, "pm", [OWNER], [],
    )
    assert len(_waiter_refires(repo)) == 1
    assert stranded_wait.sweep(repo, now=1002.0) == []


def test_surface_policy_at_the_refire_cap_holds_for_the_pm_instead_of_proceeding(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    moment = time.time()
    for n in range(stranded_wait.MAX_STRANDED_REFIRES):
        stranded_wait.sweep(repo, now=moment + n * (stranded_wait.REFIRE_COOLDOWN_S + 1))

    final = stranded_wait.sweep(repo, now=moment + 10 * (stranded_wait.REFIRE_COOLDOWN_S + 1))

    assert [a["action"] for a in final] == ["attention"]
    assert "proceeded_without" not in stage_wait.read(repo, WAITER)


def test_dead_remote_blocker_under_proceed_is_dropped_and_recorded(repo) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    blocker = {"kind": "remote_run", "ref": "box-run-1"}
    stage_wait.park(repo, WAITER, [blocker], [], session_id="s1", sizing_rel=WAITER_SIZING, on_blocker_dead="proceed")
    result = blocker_check.remote_result_path(repo, "box-run-1")
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(json.dumps({"status": "dead"}), encoding="utf-8")

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["proceed-without-owner"]
    assert stage_wait.read(repo, WAITER)["proceeded_without"] == ["box-run-1"]


def test_dead_remote_blocker_under_surface_holds_the_park(repo) -> None:
    from coordinator_core.ops.dispatch_emit import blocker_check

    stage_wait.park(
        repo, WAITER, [{"kind": "remote_run", "ref": "box-run-1"}], [], session_id="s1", sizing_rel=WAITER_SIZING
    )
    result = blocker_check.remote_result_path(repo, "box-run-1")
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(json.dumps({"status": "dead"}), encoding="utf-8")

    assert [a["action"] for a in stranded_wait.sweep(repo, now=1000.0)] == ["attention"]


def test_file_state_blocker_clears_when_the_file_appears(repo) -> None:
    stage_wait.park(
        repo, WAITER, [{"kind": "file_state", "ref": "out/ready.txt"}], [], session_id="s1", sizing_rel=WAITER_SIZING,
    )

    assert stranded_wait.sweep(repo, now=1000.0) == []
    (repo / "out").mkdir()
    (repo / "out" / "ready.txt").write_text("x", encoding="utf-8")

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("wake", "out/ready.txt")]
    assert len(_waiter_refires(repo)) == 1


def test_a_chain_of_parked_runs_unblocks_in_sequence_as_each_run_ends(repo) -> None:
    first, second, third = (f"ask-20261124T000000-{n:06x}" for n in (1, 2, 3))
    for run_id in (first, second, third):
        run_token.mint(repo, run_id, "w.mjs", marker=True, session_id="s1", sizing_rel=f"state/sizings/{run_id}.yaml")
    for run_id, blocker in ((second, first), (third, second)):
        stage_wait.park(repo, run_id, [blocker], [], session_id="s1", sizing_rel=f"state/sizings/{run_id}.yaml")

    assert stranded_wait.sweep(repo, now=1000.0) == []

    run_token.consume(repo, first)
    assert stage_wait.read(repo, second)["started"] is True
    assert stage_wait.read(repo, third)["started"] is False

    run_token.consume(repo, second)
    assert stage_wait.read(repo, third)["started"] is True
    assert stranded_wait.sweep(repo, now=1001.0) == []


def _spend_budget(root: Path) -> None:
    for _ in range(pending_oracle.MAX_AUTO_REFIRES):
        assert refire_budget.charge(root, OWNER_SIZING)


def test_a_spent_sizing_budget_takes_the_cap_branch_and_holds_the_waiter_for_the_pm(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo, on_blocker_dead="surface")
    _spend_budget(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["attention"]
    assert _owner_refires(repo) == []
    assert stage_wait.read(repo, WAITER).get("owner_refires") in (None, {})


def test_a_spent_sizing_budget_under_proceed_policy_ends_the_wait_without_the_owner(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo, on_blocker_dead="proceed")
    _spend_budget(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["proceed-without-owner"]
    assert _owner_refires(repo) == []
    assert stage_wait.read(repo, WAITER)["started"] is True


def test_an_unspent_budget_still_refires_and_draws_from_it(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)

    assert [a["action"] for a in stranded_wait.sweep(repo, now=1000.0)] == ["owner-refire"]
    assert refire_budget.charge(repo, OWNER_SIZING) and refire_budget.charge(repo, OWNER_SIZING)
    assert not refire_budget.charge(repo, OWNER_SIZING)


@pytest.fixture
def ticks(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core import baton_page
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    calls: list = []
    monkeypatch.setattr(unlanded_ask, "tick", lambda root, now=None: calls.append(("unlanded", str(root))) or [])
    monkeypatch.setattr(baton_page, "tick", lambda root, now=None: calls.append(("page", str(root))) or [])
    return calls


def _roster_file(tmp_path: Path) -> Path:
    return tmp_path / "settings" / stranded_wait.ROSTER_FILE


def test_the_idle_tick_runs_both_ticks_per_served_repo_and_records_it(repo, tmp_path, ticks) -> None:
    stranded_wait.on_idle_tick([repo], now=1000.0)

    assert ticks == [("unlanded", str(repo)), ("page", str(repo))]
    assert json.loads(_roster_file(tmp_path).read_text(encoding="utf-8")) == {"repos": [str(repo)]}


def test_a_recorded_repo_is_ticked_with_nothing_served_and_the_file_is_not_rewritten(repo, tmp_path, ticks) -> None:
    stranded_wait.on_idle_tick([repo], now=1000.0)
    stamp = _roster_file(tmp_path).stat().st_mtime_ns
    ticks.clear()

    stranded_wait.on_idle_tick([repo], now=1001.0)
    assert _roster_file(tmp_path).stat().st_mtime_ns == stamp

    stranded_wait.on_idle_tick([], now=1002.0)
    assert ticks[-2:] == [("unlanded", str(repo)), ("page", str(repo))]


def test_a_recorded_root_that_no_longer_exists_is_skipped(repo, tmp_path, ticks) -> None:
    gone = tmp_path / "gone"
    _roster_file(tmp_path).parent.mkdir(parents=True)
    _roster_file(tmp_path).write_text(json.dumps({"repos": [str(gone)]}), encoding="utf-8")

    stranded_wait.on_idle_tick([repo], now=1000.0)

    assert {root for _, root in ticks} == {str(repo)}


def test_one_failing_tick_never_stops_the_others(repo, tmp_path, ticks, monkeypatch) -> None:
    from coordinator_core import baton_page
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    other = tmp_path / "other"
    other.mkdir()

    def boom(root, now=None):
        raise RuntimeError("unlanded failed")

    monkeypatch.setattr(unlanded_ask, "tick", boom)

    assert stranded_wait.on_idle_tick([repo, other], now=1000.0) is False
    assert sorted(root for _, root in ticks) == sorted([str(repo), str(other)])
    assert {name for name, _ in ticks} == {"page"}

    monkeypatch.setattr(baton_page, "tick", boom)
    assert stranded_wait.on_idle_tick([repo], now=1001.0) is False


def test_the_idle_tick_reports_true_when_a_tick_acted(repo, ticks, monkeypatch) -> None:
    from coordinator_core import baton_page

    monkeypatch.setattr(baton_page, "tick", lambda root, now=None: [{"action": "page"}])

    assert stranded_wait.on_idle_tick([repo], now=1000.0) is True


def _landed_owner(repo: Path, monkeypatch: pytest.MonkeyPatch, landed: bool) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    monkeypatch.setattr(unlanded_ask, "landed_work", lambda root, run_id, plan_rel: landed)


def test_a_halted_owner_whose_work_is_landed_is_not_refired_and_its_blocker_is_dropped(repo, monkeypatch) -> None:
    _landed_owner(repo, monkeypatch, True)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("owner-landed", OWNER)]
    assert _owner_refires(repo) == []
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and record["typed_blockers"] == []


def test_a_halted_owner_whose_work_is_not_landed_is_still_refired(repo, monkeypatch) -> None:
    _landed_owner(repo, monkeypatch, False)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["owner-refire"] and len(_owner_refires(repo)) == 1


def test_a_close_landed_waiter_behind_a_landed_owner_is_held_for_the_pm(repo, monkeypatch) -> None:
    _landed_owner(repo, monkeypatch, True)
    _park(repo, resume_action="close_landed")

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["waiter"]) for a in acts] == [("attention", WAITER)]
    assert _owner_refires(repo) == []
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is False and record["status"] == stranded_wait.STATUS_ATTENTION


def test_a_landed_verdict_not_yet_read_this_sweep_defers_the_refire(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    monkeypatch.setattr(unlanded_ask, "landed_work", lambda root, run_id, plan_rel: None)
    _park(repo)

    assert stranded_wait.sweep(repo, now=1000.0) == []
    assert _owner_refires(repo) == []
