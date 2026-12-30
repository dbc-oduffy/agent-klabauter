"""stranded_wait: a waiter parked behind a dead blocker ends by owner refire, wake, or proceeding without the owner."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    blocker_check, run_token, stage_wait, stranded_wait,
)
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = pytest.mark.complete

WAITER = "ask-20261123T084702-aaaaaa"
OWNER = "ask-20261123T084702-0bac9d"
OWNER_SIZING = "state/sizings/owner.yaml"
WAITER_SIZING = "state/sizings/waiter.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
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
def test_unchanged_owner_leaves_the_waiter_parked(repo, marker, policy) -> None:
    _marker(repo, OWNER, **marker)
    _park(repo, on_blocker_dead=policy)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert acts == []
    assert _owner_refires(repo) == []
    assert stage_wait.read(repo, WAITER)["started"] is False
    assert [a for a in _spooled(repo) if a[RESUME_RUN_ID_ARG] == WAITER] == []


def test_repeated_ticks_spool_nothing_while_the_owner_cause_is_unchanged(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    stranded_wait.sweep(repo, now=time.time() + 10)

    assert stranded_wait.sweep(repo, now=time.time() + 20) == []
    assert _owner_refires(repo) == []
    assert not stage_wait.read(repo, WAITER).get("owner_refires")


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


@pytest.mark.parametrize(
    ("kind", "lands_first"),
    [("run_end", False), ("run_end", True), ("run_landed", True)],
    ids=["ended-then-landed", "landed-then-ended", "landed-only"],
)
def test_halted_waiter_uses_held_recovery_after_predecessor_clears(repo, kind, lands_first) -> None:
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    sizing = repo / WAITER_SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text("deliverable_id: dlv-waiter\n", encoding="utf-8")
    _marker(repo, WAITER, status="halted", halted="parked", sizing_rel=WAITER_SIZING)
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    stage_wait.park(repo, WAITER, [{"kind": kind, "ref": OWNER}], [], sizing_rel=WAITER_SIZING)

    stranded_wait.sweep(repo)
    assert spool.list_pending(str(repo)) == []

    if lands_first:
        _marker(repo, OWNER, status="landed", sha="b" * 40)
    else:
        (repo / "state" / "warp" / OWNER / "halted.json").unlink()
    stranded_wait.sweep(repo)
    if not lands_first:
        _marker(repo, OWNER, status="landed", sha="b" * 40)
    stranded_wait._RECORDS.clear()
    stranded_wait.sweep(repo)

    (entry,) = spool.list_pending(str(repo))
    header, _ = spool.read_entry(spool.entry_path(str(repo), entry))
    assert header["queued"] and header["recovery_event"]["delivery_id"] == "dlv-waiter"
    witness = header["recovery_event"]["clearing_witness"]
    if kind == "run_end":
        assert witness["blockers"] == [{"blocker": {"kind": "run_end", "ref": OWNER}}]
    else:
        assert witness == {"kind": "run_landed", "ref": OWNER, "sha": "b" * 40}

    successor = "ask-20261203T000000-cccccc"
    script = repo / RUN_DIR_ROOT / f"{successor}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.touch()
    assert spool.claim(str(repo), entry)
    minted = spool.mark_minted(str(repo), entry)
    header, payload = spool.read_entry(minted)
    drain._rewrite(minted, {**header, "run_id": successor}, payload)
    launches = []

    def fire(root, run_id):
        launches.append((root, run_id))
        return {"fire_id": "successor-fire", "state": "running", "execution_started": True}

    drain._fire_recovery(repo, entry, minted, fire, time.time())
    stranded_wait._RECORDS.clear()
    stranded_wait.sweep(repo)
    drain._fire_recovery(repo, entry, minted, fire, time.time())
    assert launches == [(repo, successor)]
    receipt = record_dir(repo, successor) / "recovery-launch.jsonl"
    assert len(receipt.read_text(encoding="utf-8").splitlines()) == 1
    assert spool.list_pending(str(repo)) == []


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


def test_launcherless_halt_alone_does_not_clear_the_owner_cause(repo, monkeypatch) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    monkeypatch.setattr(run_token, "is_live", lambda _root, _run: True)
    monkeypatch.setattr(run_token, "escrowed", lambda _root, _run: None)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert acts == []
    assert _spooled(repo) == []


def test_resumed_owner_is_left_alone(repo) -> None:
    _marker(repo, OWNER, status="resumed", sizing_rel=OWNER_SIZING)
    _park(repo)

    assert stranded_wait.sweep(repo, now=1000.0) == []
    assert _spooled(repo) == []


def test_legacy_attempts_do_not_drop_a_waiters_blocker(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo, on_blocker_dead="proceed")
    run_token._stamp_resume(repo, WAITER, {"owner_refires": {OWNER: 4}})
    assert stranded_wait.sweep(repo, now=1000.0) == []
    record = stage_wait.read(repo, WAITER)
    assert "proceeded_without" not in record and record["blockers"] == [OWNER] and not record["started"]


def test_rewriting_the_same_halt_does_not_prove_clearance(repo) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)
    _park(repo)
    moment = time.time()
    stranded_wait.sweep(repo, now=moment)
    assert stranded_wait.sweep(repo, now=moment + 1) == []
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING)

    acts = stranded_wait.sweep(repo, now=moment + 5)

    assert acts == []


def test_on_idle_tick_reports_whether_it_acted_and_never_raises(repo, monkeypatch) -> None:
    write_checkout_head(repo)
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({repo}))
    _marker(repo, OWNER, status="landed")
    _park(repo)

    assert stranded_wait.on_idle_tick([repo], now=1000.0) is True
    assert stranded_wait.on_idle_tick([repo], now=1001.0) is False
    monkeypatch.setattr(stranded_wait, "sweep", lambda *_a, **_k: 1 / 0)
    assert stranded_wait.on_idle_tick([repo]) is False


def test_fifty_record_tick_is_cheap_and_spawns_nothing(repo, monkeypatch) -> None:
    for n in range(50):
        owner = f"ask-20261123T084702-{n:06x}"
        _marker(repo, owner, status="halted", sizing_rel=OWNER_SIZING)
        _park(repo, run_id=f"ask-20261124T000000-{n:06x}", owner=owner)
    moment = time.time()
    assert stranded_wait.sweep(repo, now=moment) == []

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


def test_cleared_run_end_wakes_by_refire_with_no_session(repo) -> None:
    _park(repo)

    stranded_wait.sweep(repo, now=1000.0)

    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["session"], record["action"], record["sha"]) == (True, None, "refire", None)
    assert isinstance(record["woken_at"], float) and "resumed_by" not in record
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


def test_refused_close_landed_is_attention_never_resumed_and_deleting_the_hold_refires(repo, em, monkeypatch) -> None:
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
    assert _flags(repo) == []
    assert record["hold"] == str(_hold(repo)) and _hold(repo).is_file()
    assert [t for t, _, _ in em["sent"]] == ["s1"] and "close_landed" in em["sent"][0][1]
    assert stranded_wait.sweep(repo, now=1001.0) == [] and _waiter_refires(repo) == []

    _hold(repo).unlink()
    acts = stranded_wait.sweep(repo, now=1002.0)

    assert [a["action"] for a in acts] == ["pm-resolved"]
    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["pm_resolved"], record["action"]) == (True, True, "refire")
    assert "resumed_by" not in record
    assert "proceeded_without" not in record
    assert len(_waiter_refires(repo)) == 1


def test_a_close_landed_hold_whose_notice_went_undelivered_retries_it_next_sweep(repo, em) -> None:
    em["ended"].add("s1")
    stage_wait.park(
        repo, WAITER, [{"kind": "run_landed", "ref": OWNER}], [], session_id="s1", sizing_rel=WAITER_SIZING,
        resume_action="close_landed",
    )
    stranded_wait.hold_close_landed(repo, stage_wait.read(repo, WAITER), SHA, "refused")
    assert em["sent"] == [] and stage_wait.read(repo, WAITER)["em_notice"] == {"target": None, "sent_at": None}

    em["repo"] = ["repo-em"]
    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["em-notice"]
    assert [t for t, _, _ in em["sent"]] == ["repo-em"] and "close_landed" in em["sent"][0][1]
    record = stage_wait.read(repo, WAITER)
    assert record["status"] == "attention" and record["em_notice"]["target"] == "repo-em"
    assert stranded_wait.sweep(repo, now=1002.0) == [] and len(em["sent"]) == 1


def test_notify_action_tells_the_group_em_and_spools_no_refire(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_split_tree

    sent: list = []
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: sent.append(text) or True)
    _park(repo, resume_action="notify")

    stranded_wait.sweep(repo, now=1000.0)

    assert len(sent) == 1 and WAITER in sent[0]
    assert _waiter_refires(repo) == []
    assert stage_wait.read(repo, WAITER)["action"] == "notify"


@pytest.fixture
def em(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stubs the bridge delivery and the live repo roster; `sent` lists `(target, line, call)`."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    state: dict = {"sent": [], "ended": set(), "repo": []}

    def wake(target: str, entry: dict):
        if target in state["ended"]:
            return False
        state["sent"].append((target, entry["line"], entry["call"]))
        return True

    monkeypatch.setattr(stage_wait, "DEAD_POLICY", "surface")
    monkeypatch.setattr(unlanded_ask, "_wake", wake)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda _root: list(state["repo"]))
    return state


def _hold(root: Path) -> Path:
    return stage_wait._wait_dir(root) / f"{WAITER}.hold"


def test_dead_blocker_under_surface_holds_the_park_and_tells_the_waiter_session_never_a_pm_flag(repo, em) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("attention", OWNER)]
    record = stage_wait.read(repo, WAITER)
    assert record["status"] == "attention" and record["started"] is False
    assert "proceeded_without" not in record and "flag" not in record
    assert record["hold"] == str(_hold(repo)) and _hold(repo).is_file()
    assert record["em_notice"] == {"target": "s1", "sent_at": 1000.0}
    assert _flags(repo) == []
    (target, line, call), = em["sent"]
    assert target == "s1" and WAITER in line and "run_end" in line and OWNER in line
    assert halt_pauses.resume_command_for(OWNER) in call and str(_hold(repo)) in call
    assert stranded_wait.sweep(repo, now=1001.0) == [] and len(em["sent"]) == 1
    assert _spooled(repo) == []
    assert stage_wait.expired(repo, WAITER, now=1000.0 + 10 * stage_wait.STAGE_WAIT_DEADLINE_S) is False


def test_a_waiter_session_that_ended_passes_the_notice_to_a_live_repo_session(repo, em) -> None:
    em["ended"].add("s1")
    em["repo"] = ["s1", "repo-em"]
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)

    stranded_wait.sweep(repo, now=1000.0)

    assert [t for t, _, _ in em["sent"]] == ["repo-em"]
    assert stage_wait.read(repo, WAITER)["em_notice"] == {"target": "repo-em", "sent_at": 1000.0}
    assert _flags(repo) == []


def test_no_live_session_stamps_the_notice_pending_and_retries_next_sweep(repo, em) -> None:
    em["ended"].add("s1")
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)

    stranded_wait.sweep(repo, now=1000.0)

    assert em["sent"] == [] and _flags(repo) == []
    assert stage_wait.read(repo, WAITER)["em_notice"] == {"target": None, "sent_at": None}

    em["repo"] = ["repo-em"]
    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["em-notice"]
    assert [t for t, _, _ in em["sent"]] == ["repo-em"]
    assert stage_wait.read(repo, WAITER)["em_notice"] == {"target": "repo-em", "sent_at": 1001.0}
    assert stranded_wait.sweep(repo, now=1002.0) == [] and len(em["sent"]) == 1


def test_a_legacy_count_alone_does_not_notice_the_waiter_em(repo, em) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING, halted="usage_limit")
    _park(repo)
    run_token._stamp_resume(repo, WAITER, {"owner_refires": {OWNER: 4}})

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert acts == []
    assert em["sent"] == [] and _flags(repo) == []


def test_deleting_the_hold_marker_drops_the_blocker_and_starts_the_waiter(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)
    stranded_wait.sweep(repo, now=1000.0)
    _hold(repo).unlink()

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["pm-resolved"]
    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["proceeded_without"]) == (True, [OWNER])
    assert "hold" not in record and "em_notice" not in record and "status" not in record


def test_the_held_blocker_clearing_ends_the_hold_as_cleared_not_proceeded(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)
    stranded_wait.sweep(repo, now=1000.0)
    (repo / "state" / "warp" / OWNER / "halted.json").unlink()

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["wake"]
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and "proceeded_without" not in record and record["blockers"] == []
    assert not _hold(repo).exists()


def _undriven_halt(repo, em, undriven_s: float, monkeypatch) -> None:
    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING, halted="usage_limit")
    _park(repo)
    real = blocker_check._run_end

    def run_end(root, ref, home=None):
        found = real(root, ref, home)
        return blocker_check.Verdict(found.state, {**found.payload, "undriven_s": undriven_s})

    monkeypatch.setattr(blocker_check, "_run_end", run_end)


def test_a_halt_undriven_past_the_age_notices_the_waiter_em_once(repo, em, monkeypatch) -> None:
    _undriven_halt(repo, em, stranded_wait.UNDRIVEN_HALT_AGE_S, monkeypatch)
    moment = time.time()
    acts = stranded_wait.sweep(repo, now=moment)

    assert [a["action"] for a in acts] == ["attention"]
    assert [t for t, _, _ in em["sent"]] == ["s1"] and "undriven" in em["sent"][0][1]
    assert stranded_wait.sweep(repo, now=moment + 10) == []
    assert _flags(repo) == [] and _owner_refires(repo) == []


def test_a_halt_undriven_under_the_age_sends_nothing(repo, em, monkeypatch) -> None:
    _undriven_halt(repo, em, stranded_wait.UNDRIVEN_HALT_AGE_S - 1, monkeypatch)
    moment = time.time()
    stranded_wait.sweep(repo, now=moment)

    assert stranded_wait.sweep(repo, now=moment + 10) == []
    assert em["sent"] == [] and stage_wait.read(repo, WAITER).get("status") is None


def test_a_deleted_hold_marker_resumes_without_the_blocker_recorded_as_pm(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _park(repo)
    stranded_wait.sweep(repo, now=1000.0)
    _hold(repo).unlink()

    acts = stranded_wait.sweep(repo, now=1001.0)

    assert [a["action"] for a in acts] == ["pm-resolved"]
    record = stage_wait.read(repo, WAITER)
    assert (record["started"], record["pm_resolved"], record["proceeded_without"], record["blockers"]) == (
        True, True, [OWNER], [],
    )
    assert len(_waiter_refires(repo)) == 1
    assert stranded_wait.sweep(repo, now=1002.0) == []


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


def test_dead_remote_blocker_under_surface_holds_the_park(repo, em) -> None:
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


@pytest.fixture
def ticks(repo, monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    calls: list = []
    write_checkout_head(repo)
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({repo}))
    monkeypatch.setattr(unlanded_ask, "tick", lambda root, now=None: calls.append(("unlanded", str(root))) or [])
    return calls


def _roster_file(tmp_path: Path) -> Path:
    return tmp_path / "settings" / stranded_wait.ROSTER_FILE


def test_the_idle_tick_runs_the_unlanded_tick_per_served_repo_and_records_it(repo, tmp_path, ticks) -> None:
    stranded_wait.on_idle_tick([repo], now=1000.0)

    assert ticks == [("unlanded", str(repo))]
    assert json.loads(_roster_file(tmp_path).read_text(encoding="utf-8")) == {"repos": [str(repo)]}


def test_a_recorded_repo_is_ticked_with_nothing_served_and_the_file_is_not_rewritten(repo, tmp_path, ticks) -> None:
    stranded_wait.on_idle_tick([repo], now=1000.0)
    stamp = _roster_file(tmp_path).stat().st_mtime_ns
    ticks.clear()

    stranded_wait.on_idle_tick([repo], now=1001.0)
    assert _roster_file(tmp_path).stat().st_mtime_ns == stamp

    stranded_wait.on_idle_tick([], now=1002.0)
    assert ticks[-1:] == [("unlanded", str(repo))]


def test_a_recorded_root_that_no_longer_exists_is_skipped(repo, tmp_path, ticks) -> None:
    gone = tmp_path / "gone"
    _roster_file(tmp_path).parent.mkdir(parents=True)
    _roster_file(tmp_path).write_text(json.dumps({"repos": [str(gone)]}), encoding="utf-8")

    stranded_wait.on_idle_tick([repo], now=1000.0)

    assert {root for _, root in ticks} == {str(repo)}


def test_one_failing_repo_never_stops_the_others(repo, tmp_path, ticks, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    other = tmp_path / "other"
    write_checkout_head(other)
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({repo, other}))
    seen: list = []

    def boom(root, now=None):
        seen.append(str(root))
        if Path(root) == repo:
            raise RuntimeError("unlanded failed")
        return []

    monkeypatch.setattr(unlanded_ask, "tick", boom)

    assert stranded_wait.on_idle_tick([repo, other], now=1000.0) is False
    assert sorted(seen) == sorted([str(repo), str(other)])


def test_the_idle_tick_skips_detached_unregistered_and_archive_roots(repo, tmp_path, ticks, monkeypatch) -> None:
    detached = tmp_path / "detached"
    write_checkout_head(detached)
    (detached / ".git" / "HEAD").write_text("2" * 40, encoding="ascii")
    unrelated = tmp_path / "unregistered"
    write_checkout_head(unrelated)
    export = tmp_path / "archive"
    export.mkdir()
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({repo, detached, export}))
    roster = _roster_file(tmp_path)
    roster.parent.mkdir(parents=True)
    roster.write_text(json.dumps({"repos": [str(detached), str(export)]}), encoding="utf-8")
    swept = []
    monkeypatch.setattr(stranded_wait, "sweep", lambda root, now=None: swept.append(root))

    stranded_wait.on_idle_tick([repo, detached, unrelated, export], now=1000.0)

    assert swept == [repo]
    assert ticks == [("unlanded", str(repo))]
    assert set(json.loads(roster.read_text(encoding="utf-8"))["repos"]) == {str(repo), str(detached), str(export)}


def test_the_idle_tick_reports_true_when_a_tick_acted(repo, ticks, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    monkeypatch.setattr(unlanded_ask, "tick", lambda root, now=None: [{"action": "message"}])

    assert stranded_wait.on_idle_tick([repo], now=1000.0) is True


def _landed_owner(repo: Path, monkeypatch: pytest.MonkeyPatch, landed: bool) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    _marker(repo, OWNER, status="halted", sizing_rel=OWNER_SIZING, halted="usage_limit")
    monkeypatch.setattr(unlanded_ask, "landed_work", lambda root, run_id, plan_rel: landed)


def test_a_halted_owner_whose_work_is_landed_is_not_refired_and_its_blocker_is_dropped(repo, monkeypatch) -> None:
    _landed_owner(repo, monkeypatch, True)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("owner-landed", OWNER)]
    assert _owner_refires(repo) == []
    record = stage_wait.read(repo, WAITER)
    assert record["started"] is True and record["typed_blockers"] == []


def test_a_halted_owner_whose_work_is_not_landed_waits_for_a_clear(repo, monkeypatch) -> None:
    _landed_owner(repo, monkeypatch, False)
    _park(repo)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert acts == [] and _owner_refires(repo) == []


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


MINTED = "warp-2026-11-30-settings-home-rename-aaaa42-20261130T160449-6a731f"
SIBLING = "warp-2026-11-30-settings-home-rename-aaaa42-20261130T170000-f6a28c"
UNRELATED = "warp-2026-11-30-other-work-bbbb42-20261130T170000-f6a28c"


def test_a_waiter_whose_own_run_landed_is_retired_not_held_and_raises_no_notice(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    _marker(repo, MINTED, status="landed", sha="a" * 40)
    _park(repo, run_id=MINTED)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("retired-landed", MINTED)]
    record = stage_wait.read(repo, MINTED)
    assert record["started"] is True and record["retired_landed"] == MINTED and record["typed_blockers"] == []
    assert em["sent"] == [] and _flags(repo) == []
    assert not (stage_wait._wait_dir(repo) / f"{MINTED}.hold").exists()
    assert stranded_wait.sweep(repo, now=1001.0) == []


def test_a_minted_never_ran_waiter_whose_ask_landed_under_a_sibling_retires(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    (repo / "state" / "warp" / MINTED).mkdir(parents=True)
    _marker(repo, SIBLING, status="landed", sha="b" * 40)
    _park(repo, run_id=MINTED)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [(a["action"], a["owner"]) for a in acts] == [("retired-landed", SIBLING)]
    assert stage_wait.read(repo, MINTED)["retired_landed"] == SIBLING
    assert em["sent"] == [] and _flags(repo) == []


def test_a_waiter_with_no_landed_sibling_is_still_held_and_noticed(repo, em) -> None:
    _marker(repo, OWNER, **DEAD_MARKER)
    (repo / "state" / "warp" / MINTED).mkdir(parents=True)
    _marker(repo, UNRELATED, status="landed", sha="c" * 40)
    _marker(repo, "ask-20261123T084702-bbbbbb", status="landed", sha="d" * 40)
    _park(repo, run_id=MINTED)

    acts = stranded_wait.sweep(repo, now=1000.0)

    assert [a["action"] for a in acts] == ["attention"]
    assert stage_wait.read(repo, MINTED)["status"] == "attention" and len(em["sent"]) == 1


def test_a_deferred_landed_verdict_holds_the_surfacing_to_the_next_sweep(repo, em, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    _marker(repo, OWNER, **DEAD_MARKER)
    monkeypatch.setattr(unlanded_ask, "landed_work", lambda root, run_id, plan_rel: None)
    _park(repo)

    assert stranded_wait.sweep(repo, now=1000.0) == []
    assert em["sent"] == []
    assert stage_wait.read(repo, WAITER).get("status") is None


def _head_opens(monkeypatch, head: Path) -> list:
    opened: list = []
    real = Path.open

    def spy(self, *args, **kwargs):
        if self == head:
            opened.append(str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    return opened


def _age(path: Path) -> None:
    old = time.time() - 60
    os.utime(path, (old, old))


def test_an_eligible_branch_checkout_opens_no_head_while_its_inputs_are_unchanged(repo, monkeypatch) -> None:
    write_checkout_head(repo)
    head = (repo / ".git" / "HEAD").resolve()
    _age(head)
    registered = frozenset({repo.resolve()})
    stranded_wait._ELIGIBLE.clear()
    opened = _head_opens(monkeypatch, head)

    assert stranded_wait._eligible(repo, registered) is True
    first = len(opened)
    assert first >= 1
    assert stranded_wait._eligible(repo, registered) is True
    assert stranded_wait._eligible(repo, registered) is True
    assert len(opened) == first


def test_a_head_rewrite_or_deregistration_is_re_judged_not_remembered(repo, monkeypatch) -> None:
    write_checkout_head(repo)
    head = (repo / ".git" / "HEAD").resolve()
    _age(head)
    registered = frozenset({repo.resolve()})
    stranded_wait._ELIGIBLE.clear()
    assert stranded_wait._eligible(repo, registered) is True
    assert stranded_wait._eligible(repo, registered) is True

    assert stranded_wait._eligible(repo, frozenset()) is False

    head.write_text("2" * 40, encoding="ascii")
    _age(head)
    assert stranded_wait._eligible(repo, registered) is False
    assert stranded_wait._eligible(repo, registered) is False
