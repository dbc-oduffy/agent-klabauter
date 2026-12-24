"""dispatch.stage_wait_status: a parked run's status, blocker states and engine resume, read without writing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core import ipc
from coordinator_core.ask_spool import held, record
from coordinator_core.ops.dispatch_emit import blocker_check, halt_split_tree, pending_oracle, run_token, stage_wait, stage_wait_status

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


def _marker(repo, status, run_id="waiter"):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(repo, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "halted.json").write_text(json.dumps({"status": status, "run_id": run_id}), encoding="utf-8")


def _listing(repo):
    home = run_token._record_home(repo)
    # The run-pointers file is an index any token listing rebuilds, not state the op records.
    return sorted(
        (p.name, p.stat().st_mtime_ns, p.stat().st_size)
        for p in home.rglob("*") if p.is_file() and not p.name.startswith("coordinator-warp-run-pointers")
    )


def test_a_run_parked_on_a_live_blocker_is_waiting(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], now=1000.0)
    reply = _status(repo, now=1060.0)
    assert reply["exit_code"] == 0 and reply["status"] == "waiting"
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "live"}]
    assert reply["resumed_by"] is None and reply["flag"] is None and reply["waited_s"] == 60.0
    assert reply["resume_action"] == "refire" and reply["on_blocker_dead"] == "proceed"


def test_a_cleared_blocker_resumes_the_run_by_the_engine_with_no_session(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], session_id="s1", now=1000.0)
    assert [w["run_id"] for w in stage_wait.wake_on_end(repo, "peer")] == ["waiter"]
    _marker(repo, "running")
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
    _marker(repo, "landed")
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
    _marker(repo, "running")
    assert _status(repo)["resumed_by"] == "pm"


def _started(repo):
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, resumed_by="engine", action="refire", resumed_at=1090.0)
    stage_wait._write(stage_wait._path(repo, "waiter"), record)


def test_a_started_record_whose_marker_still_reads_halted_is_waiting_not_resumed(repo, states) -> None:
    states["peer"] = ("cleared", None)
    _started(repo)
    _marker(repo, "halted")
    before = _listing(repo)
    reply = _status(repo, now=1100.0)
    assert reply["status"] == "waiting" and reply["resumed_by"] is None and reply["action"] is None
    assert stage_wait.read(repo, "waiter")["started"] is True
    assert _listing(repo) == before


def test_a_queued_spool_entry_does_not_make_a_halted_run_resumed(repo, states) -> None:
    states["peer"] = ("cleared", None)
    _started(repo)
    _marker(repo, "halted")
    entry = _hold(repo)
    assert entry
    assert _status(repo, now=1100.0)["status"] == "waiting"


def test_a_started_record_with_a_live_token_is_resumed(repo, states) -> None:
    _started(repo)
    _marker(repo, "halted")
    run_token.mint(repo, "waiter", "scratch/warp/x.mjs")
    assert _status(repo, now=1100.0)["status"] == "resumed"


def _run_stage(repo, stage, run_id="waiter", **fields):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(repo, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps({"stage": stage, **fields}), encoding="utf-8")


def _minted(repo):
    """A minted, unfired `waiter` holding a written script for its sizing: a submit of that sizing re-sends it."""
    for rel in ("state/sizings/waiter.yaml", "scratch/warp/x.mjs"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x: 1\n", encoding="utf-8")
    run_token.mint(repo, "waiter", "scratch/warp/x.mjs", sizing_rel="state/sizings/waiter.yaml")
    _run_stage(repo, "minted")


def test_a_woken_minted_run_with_a_token_but_no_fire_is_not_resumed_and_names_the_start_call(repo, states) -> None:
    states["peer"] = ("cleared", None)
    _started(repo)
    _minted(repo)
    reply = _status(repo, now=1100.0)
    assert reply["status"] != "resumed"
    assert reply["note"] == "wake spooled, not started"
    assert '"sizing": "state/sizings/waiter.yaml"' in reply["start_call"] and "start_refusal" not in reply
    assert reply["resumed_by"] is None and reply["action"] is None


def test_a_woken_minted_run_whose_fire_is_live_reads_resumed(repo, states) -> None:
    states["peer"] = ("cleared", None)
    _started(repo)
    run_token.mint(repo, "waiter", "scratch/warp/x.mjs")
    _run_stage(repo, "staged", staged_at=1095.0)
    reply = _status(repo, now=1100.0)
    assert reply["status"] == "resumed" and "note" not in reply


def test_a_close_landed_wake_needs_no_live_fire_to_read_resumed(repo, states) -> None:
    stage_wait.park(repo, "waiter", [{"kind": "run_landed", "ref": "peer"}], [], resume_action="close_landed", now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, resumed_by="engine", action="close_landed", sha=SHA, resumed_at=1090.0)
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    reply = _status(repo, now=1100.0)
    assert reply["status"] == "resumed" and "note" not in reply


def test_a_started_record_with_no_marker_and_no_token_is_not_resumed(repo, states) -> None:
    _started(repo)
    assert _status(repo, now=1100.0)["status"] == "waiting"


def test_a_dead_blocker_is_never_an_attention_park_and_expires_past_the_deadline(repo, states) -> None:
    states["peer"] = ("dead", None)
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    reply = _status(repo, now=1000.0 + stage_wait.STAGE_WAIT_DEADLINE_S + 1)
    assert reply["status"] == "expired"
    assert reply["blockers"] == [{"kind": "run_end", "ref": "peer", "state": "dead"}]
    assert reply["resumed_by"] is None and reply["action"] is None


def test_a_started_notify_record_with_no_marker_is_resumed(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], resume_action="notify", now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, resumed_by="engine", action="notify", resumed_at=1090.0)
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    assert _status(repo, now=1100.0)["status"] == "resumed"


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


def test_a_surfaced_dead_blocker_is_attention_with_its_flag_until_the_flag_is_removed(repo, states, monkeypatch) -> None:
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: None)
    sid = _hold(repo)
    states["peer"] = ("dead", None)
    held.evaluate(repo, {**held.held_entries(repo)[0][1], "spool_id": sid})
    flag = pending_oracle.flag_path(repo, sid, held.FLAG_ROW)
    assert flag.exists()
    reply = _spool(repo, sid)
    assert (reply["status"], reply["flag"]) == ("attention", str(flag))
    flag.unlink()
    assert _spool(repo, sid)["status"] == "ready"


def test_a_surfaced_dead_blocker_is_ready_once_its_flag_is_closed(repo, states, monkeypatch) -> None:
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda root, text: None)
    sid = _hold(repo)
    states["peer"] = ("dead", None)
    held.evaluate(repo, {**held.held_entries(repo)[0][1], "spool_id": sid})
    flag = pending_oracle.flag_path(repo, sid, held.FLAG_ROW)
    assert _spool(repo, sid)["status"] == "attention"
    flag.with_name(flag.name[: -len(".json")] + ".closed").write_text("closed\n")
    reply = _spool(repo, sid)
    assert (reply["status"], reply["flag"]) == ("ready", None)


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


CBF9A7 = "warp-2026-12-10-casper-ada-debug-likeness-gap-closure-20dfe8-20261211T022443-cbf9a7"
E08DA7 = "warp-2026-12-11-remove-coordinator-claude-names-153028-20261211T021025-e08da7"
NATIVE = "tools/likeness-prototype/likeness/pipeline/native_autorun.py"


def _cbf9a7_shape(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The cbf9a7-park-repro.json shape built inline: parked halt marker naming `waits_on`, no wait record file,
    a manifest declaring the overlapped path, a halted died_mid_stage holder, and an accepted abandonment view."""
    from coordinator_core.ops.dispatch_emit import run_artifacts
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    waiter, holder = record_dir(repo, CBF9A7), record_dir(repo, E08DA7)
    for directory in (waiter, holder):
        directory.mkdir(parents=True, exist_ok=True)
    (waiter / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "parked", "waits_on": [E08DA7], "run_id": CBF9A7}), encoding="utf-8",
    )
    (waiter / "manifest.json").write_text(json.dumps({"rows": [{"id": "C3", "writes": [NATIVE]}]}), encoding="utf-8")
    (holder / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "died_mid_stage", "run_id": E08DA7}), encoding="utf-8",
    )
    monkeypatch.setattr(run_artifacts, "read_tracked_outcome", lambda root, run_id: {"state": "abandoned"})
    return holder


def _tree(directory: Path) -> list:
    return sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in directory.rglob("*") if p.is_file())


def test_a_legacy_parked_marker_reports_its_wait_and_the_abandonment_view_does_not_mask_it(repo, states, monkeypatch) -> None:
    holder = _cbf9a7_shape(repo, monkeypatch)
    assert stage_wait._path(repo, CBF9A7).exists() is False
    before = _tree(holder)
    reply = _status(repo, CBF9A7)
    assert reply["exit_code"] == 0 and reply["status"] == "waiting"
    assert reply["blockers"] == [{"kind": "run_end", "ref": E08DA7, "state": "live"}]
    assert _tree(holder) == before and stage_wait._path(repo, CBF9A7).exists() is False


def test_an_abandoned_run_with_no_wait_still_replies_none(repo, states, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_artifacts
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    directory = record_dir(repo, CBF9A7)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "halted.json").write_text(json.dumps({"status": "halted", "halted": "died_mid_stage"}), encoding="utf-8")
    monkeypatch.setattr(run_artifacts, "read_tracked_outcome", lambda root, run_id: {"state": "abandoned"})
    reply = _status(repo, CBF9A7)
    assert (reply["status"], reply["blockers"]) == ("none", [])


def test_a_legacy_parked_marker_reads_resumed_after_the_holder_release_and_stays_held_with_a_live_owner(
    repo, states, monkeypatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    holder = _cbf9a7_shape(repo, monkeypatch)
    monkeypatch.setattr(
        "subprocess.Popen", lambda *a, **k: pytest.fail("a launch or capture was spawned"),
    )
    owners = {NATIVE: "live-run"}
    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda root, path, *, exclude_run_id, include_waiting=False: {"run_id": owners.get(path), "state": None},
    )
    before = _tree(holder)
    held = stage_wait.release_on_holder_release(repo, E08DA7)
    assert [(a["waiter"], a["action"]) for a in held] == [(CBF9A7, "still-held")]
    assert _status(repo, CBF9A7)["status"] == "waiting" and stage_wait._path(repo, CBF9A7).exists() is False
    owners.clear()
    released = stage_wait.release_on_holder_release(repo, E08DA7)
    assert [(a["waiter"], a["action"], a["legacy_marker"]) for a in released] == [(CBF9A7, "release-uncontended", True)]
    assert _tree(holder) == before
    reply = _status(repo, CBF9A7)
    assert released[0]["started"] is True and stage_wait.read(repo, CBF9A7)["proceeded_without"] == [E08DA7]
    assert reply["status"] == "waiting" and reply["blockers"] == []
    _marker(repo, "running", CBF9A7)
    assert _status(repo, CBF9A7)["status"] == "resumed"


def _live_overlap(repo, rid, writes):
    from coordinator_core.ops.dispatch_emit import ask_contract, live_run_writes

    run_token.mint(repo, rid, "x.mjs", marker=True, session_id="s-peer", sizing_rel="state/sizings/peer.yaml")
    ask_contract.record_dir(repo, rid).mkdir(parents=True, exist_ok=True)
    ask_contract.write_run_stage(repo, rid, "staged")
    manifest = {"rows": [{"writes": writes}]}
    staged = repo / ask_contract.RUN_DIR_ROOT / rid
    staged.mkdir(parents=True, exist_ok=True)
    (staged / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(repo, rid, manifest)


HOLDER = "warp-h-20261222T162222-ee61a2"


def test_a_woken_run_behind_a_live_overlap_names_the_holder_and_offers_no_start(repo, monkeypatch) -> None:
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    _live_overlap(repo, HOLDER, ["a.py"])
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, typed_blockers=[], blockers=[], recovery_blockers=[{"kind": "run_end", "ref": "peer"}])
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    _minted(repo)
    monkeypatch.setattr(
        blocker_check, "evaluate",
        lambda root, blocker: blocker_check.Verdict("cleared" if blocker["ref"] == "peer" else "live", {}),
    )

    reply = _status(repo, now=1100.0)

    assert reply["status"] == "waiting"
    assert reply["blockers"] == [{"kind": "run_end", "ref": HOLDER, "state": "live", "paths": ["a.py"]}]
    assert "start_call" not in reply and reply["note"] == "held by a live run, not startable"
    assert HOLDER in reply["park_reason"] and "a.py" in reply["park_reason"]

    run_token.discard(repo, HOLDER, wake=False)
    free = _status(repo, now=1100.0)

    assert free["blockers"] == [] and "start_call" in free
    assert "no live run overlaps" in free["park_reason"] and "peer" in free["park_reason"]


def test_a_live_blocker_is_named_in_the_park_reason_with_the_record_reason(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], reason="co-tenant-wait", now=1000.0)
    reply = _status(repo, now=1001.0)
    assert reply["note"] == "held by a live run, not startable"
    assert "peer (live)" in reply["park_reason"] and "co-tenant-wait" in reply["park_reason"]


def test_an_unwoken_wait_with_no_live_blocker_says_the_sweep_starts_it(repo, states) -> None:
    states["peer"] = ("cleared", None)
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    reply = _status(repo, now=1001.0)
    assert "peer is cleared" in reply["park_reason"] and "next sweep" in reply["park_reason"]


def test_a_wait_with_no_recorded_blocker_says_so(repo, states) -> None:
    stage_wait.park(repo, "waiter", ["peer"], [], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(typed_blockers=[], blockers=[])
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    assert "no blocker is recorded" in _status(repo, now=1001.0)["park_reason"]


def test_a_failed_overlap_read_is_not_reported_as_no_overlap(repo, states, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    def boom(*args, **kwargs):
        raise OSError("unreadable")

    states["peer"] = ("cleared", None)
    monkeypatch.setattr(co_tenant_owner, "_live_footprints", boom)
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], now=1000.0)

    reason = _status(repo, now=1001.0)["park_reason"]

    assert "no live blocker" in reason and "next sweep" in reason and "could not be read" in reason
    record = stage_wait.read(repo, "waiter")
    record.update(typed_blockers=[], blockers=[])
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    assert "could not be read" in _status(repo, now=1001.0)["park_reason"]


def test_a_failed_overlap_read_offers_no_start(repo, states, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    def boom(*args, **kwargs):
        raise OSError("unreadable")

    states["peer"] = ("cleared", None)
    stage_wait.park(repo, "waiter", ["peer"], ["a.py"], now=1000.0)
    record = stage_wait.read(repo, "waiter")
    record.update(started=True, typed_blockers=[], blockers=[], recovery_blockers=[{"kind": "run_end", "ref": "peer"}])
    stage_wait._write(stage_wait._path(repo, "waiter"), record)
    _minted(repo)
    assert "start_call" in _status(repo, now=1100.0)
    monkeypatch.setattr(co_tenant_owner, "_live_footprints", boom)

    reply = _status(repo, now=1100.0)

    assert reply["status"] == "waiting" and "start_call" not in reply
    assert reply["note"] == "overlap with live runs unread, not startable yet"
    assert "could not be read" in reply["park_reason"] and "no live run overlaps" not in reply["park_reason"]


def test_a_resumed_run_carries_no_park_reason(repo, states) -> None:
    _started(repo)
    _marker(repo, "running")
    assert "park_reason" not in _status(repo, now=1100.0)
