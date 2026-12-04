"""dispatch.stage_wait_status: a parked run's status, blocker states and engine resume, read without writing."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core import ipc
from coordinator_core.ask_spool import held, record
from coordinator_core.ops.dispatch_emit import blocker_check, run_token, stage_wait, stage_wait_status

SHA = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stand in for `blocker_check.evaluate`: a ref -> (state, payload) table the test sets."""
    table: dict = {}
    monkeypatch.setattr(
        blocker_check, "evaluate",
        lambda root, blocker: blocker_check.Verdict(*table.get(blocker["ref"], ("live", None))),
    )
    return table


def _status(repo, run_id="waiter", now=None):
    return stage_wait_status.stage_wait_status({"run_id": run_id}, repo, now=now)


def _listing(repo):
    home = run_token._record_home(repo)
    return sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in home.rglob("*") if p.is_file())


def test_a_run_parked_on_a_live_blocker_is_waiting(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], now=1000.0)
    reply = _status(repo, now=1060.0)
    assert reply["exit_code"] == 0 and reply["status"] == "waiting"
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "live"}]
    assert reply["resumed_by"] is None and reply["flag"] is None and reply["waited_s"] == 60.0
    assert reply["resume_action"] == "refire" and reply["on_blocker_dead"] == "surface"


def test_a_cleared_blocker_resumes_the_run_by_the_engine_with_no_session(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], session_id="s1", now=1000.0)
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "peer")] == ["waiter"]
    reply = _status(repo)
    assert reply["status"] == "resumed"
    assert reply["resumed_by"] == "engine" and reply["session"] is None
    assert reply["blockers"] == []


def test_a_close_landed_resume_reports_its_action_and_landed_sha(repo, states) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": "peer"}], [], resume_action="close_landed", now=1000.0)
    path = stage_wait._path(repo, "waiter")
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, resumed_by="engine", action="close_landed", sha=SHA, resumed_at=1090.0)
    stage_wait._write(path, record)
    reply = _status(repo, now=9999.0)
    assert (reply["status"], reply["resumed_by"], reply["session"], reply["action"], reply["sha"]) == (
        "resumed", "engine", None, "close_landed", SHA,
    )
    assert reply["waited_s"] == 90.0


def test_a_resume_after_the_pm_answered_is_reported_as_pm(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, resumed_by="pm", action="refire", resumed_at=1100.0)
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    assert _status(repo)["resumed_by"] == "pm"


def test_a_dead_blocker_under_surface_is_attention_never_proceeded(repo, states) -> None:
    states["peer"] = ("dead", None)
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    reply = _status(repo, now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S + 1)
    assert reply["status"] == "attention"
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "dead"}]
    assert reply["resumed_by"] is None and reply["action"] is None


def test_a_dead_blocker_under_proceed_is_not_an_attention_park(repo, states) -> None:
    states["peer"] = ("dead", None)
    stage_wait.park(repo, "waiter", ["peer"], [], on_blocker_dead="proceed", now=1000.0)
    assert _status(repo, now=1001.0)["status"] == "waiting"


def test_a_recorded_attention_park_names_its_flag_and_never_expires(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(status="attention", flag="state/pm-flags/waiter.stage-wait.json")
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    reply = _status(repo, now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S + 1)
    assert reply["status"] == "attention" and reply["flag"] == "state/pm-flags/waiter.stage-wait.json"


def test_an_unstarted_wait_past_its_deadline_is_expired(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    assert _status(repo, now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S - 1)["status"] == "waiting"
    assert _status(repo, now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S + 1)["status"] == "expired"


def test_a_landed_blocker_without_its_evaluator_reads_pending(repo, monkeypatch) -> None:
    def unavailable(root, blocker):
        raise ImportError("no evaluator")

    monkeypatch.setattr(blocker_check, "evaluate", unavailable)
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": "peer"}], [], now=1000.0)
    assert _status(repo)["blockers"] == [{"kind": "run_landed", "ref": "peer", "state": "pending"}]


def test_a_missing_or_unsafe_run_is_refused(repo, states) -> None:
    assert _status(repo, "nobody")["exit_code"] == 1
    assert stage_wait_status.stage_wait_status({"run_id": "../x"}, repo)["exit_code"] == 1
    assert stage_wait_status.stage_wait_status({}, repo)["exit_code"] == 1


def test_the_read_writes_nothing(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    before = _listing(repo)
    _status(repo)
    assert _listing(repo) == before


def test_the_op_is_registered_and_dispatches_over_the_repo_root(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    handler = ipc.get_op_handler("dispatch.stage_wait_status")
    assert handler is stage_wait_status._handler
    assert handler({"run_id": "waiter"}, repo)["status"] in ("waiting", "expired")
    assert handler({"run_id": "waiter"})["exit_code"] == 1


def _hold(repo, ref="peer", n=1, **kw):
    payload = {"session_id": "s", "tool_use_id": f"tu{n}", "tool_input": {"name": "ask", "args": {"ask": f"a{n}"}}}
    return held.hold(repo, payload, [{"kind": "run_end", "ref": ref}], session_id="s", tool_use_id=f"tu{n}", now=1000.0, **kw)


def _spool(repo, spool_id, now=1060.0):
    return stage_wait_status.stage_wait_status({"spool_id": spool_id}, repo, now=now)


def _spool_files(repo):
    return sorted(
        (str(p.relative_to(repo)), p.stat().st_mtime_ns, p.stat().st_size) for p in repo.rglob("*") if p.is_file()
    )


def _mint(repo, spool_id, **fields):
    path = record.entry_path(str(repo), spool_id)
    header, body = record.read_entry(path)
    held._rewrite_header(path, {**header, **fields}, body)
    os.rename(path, record.entry_path(str(repo), spool_id, record.CLAIMED_SUFFIX))
    record.mark_minted(str(repo), spool_id)


def test_a_spool_entry_behind_a_live_blocker_is_held_and_the_read_writes_nothing(repo, states) -> None:
    sid = _hold(repo)
    before = _spool_files(repo)
    reply = _spool(repo, sid)
    assert reply["exit_code"] == 0 and reply["status"] == "held" and reply["spool_id"] == sid
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "live"}]
    assert reply["held_s"] == 60.0 and reply["run_id"] is None and reply["flag"] is None
    assert reply["fire_attempts"] == 0 and reply["fire_failed"] is None and reply["on_blocker_dead"] == "surface"
    assert _spool_files(repo) == before


def test_a_spool_entry_whose_blocker_cleared_is_ready(repo, states) -> None:
    sid = _hold(repo)
    states["peer"] = ("cleared", None)
    assert _spool(repo, sid)["status"] == "ready"


def test_a_minted_entry_is_ready_until_its_launch_lands_then_fired(repo, states) -> None:
    sid = _hold(repo)
    states["peer"] = ("cleared", None)
    _mint(repo, sid, run_id="ask-1", minted_at=1030.0, fire_attempts=2, fire_failed="fire_preflight_failed: TimeoutError: x")
    owed = _spool(repo, sid)
    assert (owed["status"], owed["run_id"], owed["fire_attempts"]) == ("ready", "ask-1", 2)
    assert owed["fire_failed"].startswith("fire_preflight_failed") and owed["held_s"] == 30.0
    path = record.entry_path(str(repo), sid, record.MINTED_SUFFIX)
    header, body = record.read_entry(path)
    held._rewrite_header(path, {**header, "fired": "fire-3", "fire_attempts": 3}, body)
    done = _spool(repo, sid)
    assert (done["status"], done["fire_attempts"], done["run_id"]) == ("fired", 3, "ask-1")
    assert owed["fire_id"] is None and done["fire_id"] == "fire-3"
    held._rewrite_header(path, {**header, "fired": True}, body)
    legacy = _spool(repo, sid)
    assert legacy["status"] == "fired" and legacy["fire_id"] is None


def test_a_never_clearing_blocker_under_surface_is_attention_and_writes_no_flag(repo, states) -> None:
    sid = _hold(repo)
    states["peer"] = ("dead", None)
    before = _spool_files(repo)
    reply = _spool(repo, sid)
    assert reply["status"] == "attention" and reply["flag"] is None
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "dead"}]
    assert _spool_files(repo) == before and not (repo / "state" / "pm-flags").exists()


def test_an_attention_entry_names_the_flag_the_drain_wrote_and_is_ready_once_the_pm_closes_it(repo, states) -> None:
    sid = _hold(repo)
    states["peer"] = ("dead", None)
    held.evaluate(repo, {**held.held_entries(repo)[0][1], "spool_id": sid})
    flagged = _spool(repo, sid)
    assert flagged["status"] == "attention" and flagged["flag"] and flagged["flag"].endswith(f"{sid}.{held.FLAG_ROW}.json")
    Path(flagged["flag"]).unlink()
    assert _spool(repo, sid)["status"] == "ready"


def test_a_dead_blocker_under_proceed_does_not_hold_a_spool_entry(repo, states) -> None:
    sid = _hold(repo, on_blocker_dead="proceed")
    states["peer"] = ("dead", None)
    assert _spool(repo, sid)["status"] == "ready"


@pytest.mark.parametrize("legacy", [False, True])
def test_a_withdrawal_is_terminal_with_a_reason_and_no_fire(repo, states, legacy) -> None:
    sid = _hold(repo)
    assert _spool(repo, sid)["status"] == "held"
    assert record.withdraw(str(repo), sid, "original owner is still live")["withdrawn"]
    if legacy:
        os.rename(
            record.entry_path(str(repo), sid, record.WITHDRAWN_SUFFIX),
            record.entry_path(str(repo), sid, record.LEGACY_WITHDRAWN_SUFFIX),
        )
    before = _spool_files(repo)
    assert _spool(repo, sid) == {
        "exit_code": 0, "applied": False, "spool_id": sid, "status": "withdrawn",
        "reason": "original owner is still live",
    }
    assert _spool_files(repo) == before


def test_a_spool_id_is_refused_when_unsafe_unknown_or_never_queued(repo, states) -> None:
    assert _spool(repo, "../x")["exit_code"] == 1
    assert _spool(repo, "nobody")["exit_code"] == 1
    plain, _ = record.spool_ask(str(repo), b'{"a":1}', session_id="s", tool_use_id="plain", reason="engine_unreachable")
    assert "never queued" in _spool(repo, plain)["error"]


def test_run_id_and_spool_id_are_exclusive(repo, states) -> None:
    both = stage_wait_status.stage_wait_status({"run_id": "waiter", "spool_id": "x"}, repo)
    assert both["exit_code"] == 1 and "not both" in both["error"]
    assert stage_wait_status.stage_wait_status({}, repo)["exit_code"] == 1
