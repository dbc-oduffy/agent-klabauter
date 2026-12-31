"""A fire that exits failed halts the runs it drove; a resumed record is never left `resumed`."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import headless

RUN = "warp-2026-11-20-passive-freshness-status-969ba3-20261120T005822-b26336"
ERROR = "AgentFailed: codex returned no schema-valid result: 'arm' is a required property"


@pytest.fixture(autouse=True)
def _no_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])


def _resumed(root: Path) -> Path:
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None, reason="original halt")
    assert halted_run.mark_resumed(rd)
    return rd


def test_failed_resume_replaces_resumed_marker_with_a_halt_naming_the_failure(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _resumed(tmp_path)
    result = {"parent_id": "resume-" + RUN, "runs": [{"run_id": RUN, "status": "failed", "error": ERROR}]}
    ids = failed_fire_halt.failed_run_ids(result, str(tmp_path / "resume-x.launcher.workflow.mjs"))
    assert failed_fire_halt.halt_failed_fire(tmp_path, ids, ERROR) == [RUN]
    marker = json.loads((rd / "halted.json").read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "run_failed"
    assert "'arm' is a required property" in marker["reason"]


def test_failed_run_without_a_marker_gets_a_halt_from_its_script_name(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    script = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    ids = failed_fire_halt.failed_run_ids(None, str(script))
    failed_fire_halt.halt_failed_fire(tmp_path, ids, "Expecting ',' delimiter: line 1 column 485")
    assert halted_run.read_strict(rd)["halted"] == "run_failed"


def test_existing_halt_is_left_alone_and_unknown_run_is_not_invented(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN, "warp-never-minted"], "boom") == []
    assert not record_dir(tmp_path, "warp-never-minted").exists()


def test_headless_execute_halts_failed_run_instead_of_exiting_silently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(headless, "_halt_failed_fire", lambda record, result, error, driven=None: seen.append(error))
    source = tmp_path / f"{RUN}.workflow.mjs"
    source.write_text("export const meta={};\nthrow new Error('boom');", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    import hashlib
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"fire_id": "t", "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts), "backend": "codex", "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 10}), encoding="utf-8")
    assert headless.execute(path)["exit_code"] == 1
    assert seen and "boom" in seen[0]


def test_a_landed_record_is_not_overwritten_by_a_failed_fire(tmp_path):
    import json
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run = "warp-2026-11-20-x-111111-20261120T000000-aaaaaa"
    rd = record_dir(tmp_path, run)
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": halted_run.STATUS_LANDED}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [run], "boom") == []
    assert json.loads((rd / "halted.json").read_text(encoding="utf-8"))["status"] == halted_run.STATUS_LANDED


def test_a_run_with_no_prior_halt_takes_its_sizing_from_the_token_record_and_names_the_refire(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, run_token

    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": False})
    sizing = "state/sizings/2026-11/2026-11-20-passive-freshness-status-969ba3.yaml"
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (tmp_path / ".git").mkdir(exist_ok=True)
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs", sizing_rel=sizing)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "script-missing") == [RUN]
    marker = halted_run.read_strict(rd)
    assert marker["sizing_rel"] == sizing
    assert marker["next_action"]["resume"]["sizing"] == sizing and marker["next_action"]["resume"]["run_id"] == RUN


def test_a_failed_fire_halt_returns_one_next_action_and_no_intermediate_resume_prompt(tmp_path, monkeypatch):
    """The halt names one engine call; the committed halted_by carries that same action, with no second prompt."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, run_token, terminal_commit

    seen = []
    monkeypatch.setattr(terminal_commit, "_handler", lambda params, repo_root=None: seen.append(params) or {"committed": True})
    monkeypatch.setattr("coordinator_core.lifecycle.git_common_dir", lambda root: root)
    sizing = "state/sizings/2026-11/2026-11-20-passive-freshness-status-969ba3.yaml"
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (tmp_path / ".git").mkdir(exist_ok=True)
    run_token.mint(tmp_path, RUN, f"scratch/warp/{RUN}.workflow.mjs", sizing_rel=sizing)
    commits: dict = {}
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "script-missing", commits) == [RUN]
    marker = halted_run.read_strict(rd)
    action = marker["next_action"]
    assert isinstance(action, dict) and isinstance(action["call"], str) and action["call"].count("Workflow(") == 1
    assert not [k for k in marker if "prompt" in k.lower() or k in ("next_actions", "resume_prompts")]
    assert len(seen) == 1 and seen[0]["halted_by"]["next_action"] == action


def test_a_run_with_no_sizing_anywhere_halts_with_the_abandon_action_never_null(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    commits: dict = {}
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom", commits) == [RUN]
    marker = halted_run.read_strict(rd)
    assert marker["sizing_rel"] is None
    action = marker["next_action"]
    assert halt_refire.is_exit_next_action(action) and action["route"] == "abandon"
    assert json.loads(action["call"].split("'")[1]) == {"abandon_run": RUN}


def test_a_run_whose_only_sizing_is_in_fire_intake_or_run_json_halts_with_that_sizing(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": False})
    intake_sizing = "state/sizings/2026-12/2026-12-18-intake-aaaaaa.yaml"
    bound_sizing = "state/sizings/2026-12/2026-12-18-bound-bbbbbb.yaml"
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "fire-intake.json").write_text(json.dumps({"sizing_rel": intake_sizing}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom") == [RUN]
    assert halted_run.read_strict(rd)["sizing_rel"] == intake_sizing

    other = "warp-2026-12-18-other-cccccc-20261218T000000-aaaaaa"
    rd2 = record_dir(tmp_path, other)
    rd2.mkdir(parents=True)
    (rd2 / "run.json").write_text(json.dumps({"sizing_rel": bound_sizing}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [other], "boom") == [other]
    marker = halted_run.read_strict(rd2)
    assert marker["sizing_rel"] == bound_sizing and marker["next_action"]["resume"]["sizing"] == bound_sizing


def test_the_abandon_action_reaches_the_halt_commit_as_halted_by(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, terminal_commit

    seen = []
    monkeypatch.setattr(terminal_commit, "_handler", lambda params, repo_root=None: seen.append(params) or {"committed": True})
    monkeypatch.setattr("coordinator_core.lifecycle.git_common_dir", lambda root: root)
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom", {}) == [RUN]
    assert len(seen) == 1 and seen[0]["halted_by"]["next_action"] == halted_run.read_strict(rd)["next_action"]


def test_a_run_with_only_a_submission_sizing_halts_with_that_sizing(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": False})
    sizing = "state/sizings/2026-12/2026-12-12-06bc0f-1-warm-guard-pool-saturated.yaml"
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "submission.json").write_text(json.dumps({"run_id": RUN, "sizing_rel": sizing}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom") == [RUN]
    marker = halted_run.read_strict(rd)
    assert marker["sizing_rel"] == sizing and marker["next_action"]["resume"]["sizing"] == sizing


def test_a_submission_without_a_string_sizing_still_halts_unsized(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "submission.json").write_text(json.dumps({"run_id": RUN, "sizing_rel": None}), encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom") == [RUN]
    assert halted_run.read_strict(rd)["sizing_rel"] is None


def test_emit_run_hint_never_raises_on_a_malformed_params_shape(tmp_path):
    assert headless._emit_run_hint({"preminted_run_id": RUN}, str(tmp_path)) == RUN
    assert headless._emit_run_hint({"paramsFile": str(tmp_path / "absent.json")}, str(tmp_path)) is None
    assert headless._emit_run_hint({"preminted_run_id": 7}, str(tmp_path)) is None
    assert headless._emit_run_hint("not a dict", str(tmp_path)) is None


def _git_root(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    return tmp_path


def test_the_emit_record_is_live_inside_the_scope_and_gone_after_any_exit(tmp_path):
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    with minted_run.emit_scope(root, RUN):
        assert minted_run.emit_live(root, RUN)
        assert not minted_run.emit_held_by_other(root, RUN)
    assert not minted_run.emit_live(root, RUN)
    with pytest.raises(RuntimeError):
        with minted_run.emit_scope(root, RUN):
            raise RuntimeError("emit failed")
    assert not minted_run.emit_live(root, RUN)


def test_a_dead_pid_record_reads_gone_and_is_removed(tmp_path, monkeypatch):
    from coordinator_core.group_em import session_registry
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 4242, "tid": 1, "run_id": RUN, "token": "x"}), encoding="utf-8")
    assert not minted_run.emit_live(root, RUN)
    assert not path.exists()


def test_an_aged_record_reads_gone_even_when_its_pid_is_alive_and_a_young_one_reads_live(tmp_path):
    import os
    import time

    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": os.getpid(), "tid": 1, "run_id": RUN, "token": "x"}), encoding="utf-8")
    assert minted_run.emit_live(root, RUN)
    old = time.time() - minted_run._EMIT_RECORD_MAX_AGE_SECS - 60
    os.utime(path, (old, old))
    assert not minted_run.emit_live(root, RUN)
    assert not path.exists()


def test_a_commit_thread_that_dies_records_its_error_in_the_stamp(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    stamps: list = []

    def boom(repo_root, run_id):
        raise RuntimeError("commit exploded")

    monkeypatch.setattr(failed_fire_halt, "commit_written_halt", boom)
    assert failed_fire_halt.start_commit("k-err", tmp_path, ["r1"], stamps.append)
    failed_fire_halt.join_commits()
    assert stamps and stamps[-1]["committed"] is False
    assert "commit exploded" in stamps[-1]["error"]


def test_a_nested_or_second_emit_never_removes_the_record_a_live_holder_owns(tmp_path):
    from coordinator_core.ops.dispatch_emit import minted_run

    root = _git_root(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with minted_run.emit_scope(root, RUN):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(10)
        assert minted_run.emit_held_by_other(root, RUN)
        with minted_run.emit_scope(root, RUN):
            pass
        assert minted_run.emit_live(root, RUN), "a second emit's exit removed the live holder's record"
    finally:
        release.set()
        thread.join(10)
    assert not minted_run.emit_live(root, RUN)

    with minted_run.emit_scope(root, RUN):
        with minted_run.emit_scope(root, RUN):
            pass
        assert minted_run.emit_live(root, RUN), "a nested re-entry's exit removed the outer hold"
    assert not minted_run.emit_live(root, RUN)


def test_dispatch_emit_answers_emit_pending_for_a_preminted_run_another_emit_holds(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run, op

    root = _git_root(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with minted_run.emit_scope(root, RUN):
            held.set()
            release.wait(10)

    entered: list = []
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: entered.append(1) or {"path": "p", "run_id": RUN})
    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(10)
        reply = op._dispatch_emit({"preminted_run_id": RUN}, root)
        assert reply["status"] == "emit_pending" and reply["path"] == "" and reply["run_id"] == RUN
        assert reply["retry_after"] > 0 and not entered
    finally:
        release.set()
        thread.join(10)
    assert op._dispatch_emit({"preminted_run_id": RUN}, root)["path"] == "p" and entered


def test_an_emit_that_mints_its_own_run_holds_the_record_until_dispatch_emit_exits_by_any_exit(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run, op

    root = _git_root(tmp_path)
    seen: list = []

    def body(*_a, **_k):
        op._hold_emit_liveness(root, RUN)
        seen.append(minted_run.emit_live(root, RUN))
        if len(seen) == 2:
            raise RuntimeError("emit failed after the mint")
        return {"path": "p"}

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    assert op._dispatch_emit({}, root) == {"path": "p"}
    assert not minted_run.emit_live(root, RUN)
    with pytest.raises(RuntimeError):
        op._dispatch_emit({}, root)
    assert seen == [True, True] and not minted_run.emit_live(root, RUN)


def _driver_log(tmp_path: Path, result: str) -> dict:
    log = tmp_path / "driver.log"
    log.write_text(json.dumps({"type": "result", "subtype": "success", "result": result}) + "\n", encoding="utf-8")
    return {"log_path": str(log)}


def test_marker_only_writes_the_marker_and_commits_nothing(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *a, **k: pytest.fail("marker_only committed"))
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom", marker_only=True) == [RUN]
    assert halted_run.read_strict(rd)["halted"] == "run_failed"


def test_driver_cause_reads_a_json_result_prose_and_nothing(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    structured = _driver_log(tmp_path, json.dumps({"halted_by": "refusal", "reason": "no ready plan"}))
    assert failed_fire_halt.driver_cause(structured) == ("refusal", "no ready plan")
    nested = _driver_log(tmp_path, json.dumps({"halted_by": {"halted": "ledger-check", "reason": "r"}}))
    assert failed_fire_halt.driver_cause(nested) == ("ledger-check", "r")
    prose = _driver_log(tmp_path, "The halt reason is `plan-blitz reported no ready plan`.")
    assert failed_fire_halt.driver_cause(prose) == (None, "plan-blitz reported no ready plan")
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "nothing")) == (None, None)
    assert failed_fire_halt.driver_cause({"log_path": str(tmp_path / "absent.log")}) == (None, None)
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, json.dumps({"halted_by": "Bad Token!"})))[0] is None


def test_driver_cause_never_reads_plain_prose_halted_by_as_a_cause(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "The run was halted by the operator."))[0] is None
    assert failed_fire_halt.driver_cause(_driver_log(tmp_path, "halted_by `refusal`"))[0] == "refusal"


@pytest.fixture
def _fire_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import fire

    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")


def _unstaged_record(root, **extra):
    return {"fire_id": "fire-1", "state": "exited", "outcome": "not_landed", "exit_code": 0,
            "outcome_basis": f"the driver exited cleanly but run {RUN} has no readable run-stage: it never staged",
            "driver_session_id": "drv-1", "caller_session_id": "sess-firer", "run_id": RUN,
            "repo_root": str(root), **extra}


def test_clean_exit_before_run_stage_halts_driver_exited_unstaged_with_receipt_and_firing_owner(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "engine-host-session")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "engine-host-session")
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "fire-intake.json").write_text(json.dumps({
        "run_id": RUN, "fire_id": "fire-1", "sizing_rel": "state/sizings/2026-12/x.yaml",
        "caller_session_id": "sess-firer", "caller_host": "claim-box"}), encoding="utf-8")
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, caller_session_id=None))
    assert stamp["runs"] == [RUN], stamp
    assert stamp["halted"] == "driver_exited_unstaged"
    marker = halted_run.read_strict(rd)
    assert marker["halted"] == "driver_exited_unstaged" and marker["stage_reached"] == "none"
    assert marker["exit_receipt"] == {"fire_id": "fire-1", "exit_code": 0, "driver_session_id": "drv-1",
                                      "outcome_basis": _unstaged_record(tmp_path)["outcome_basis"]}
    assert marker["fire_id"] == "fire-1" and marker["sizing_rel"] == "state/sizings/2026-12/x.yaml"
    assert marker["owner_session"] == "sess-firer" and marker["owner_host"] == "claim-box"
    assert "sizing_rel_absent_reason" not in marker and "fire_id_absent_reason" not in marker
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert marker["next_action"]["resume"]["sizing"] == "state/sizings/2026-12/x.yaml"


def test_unstaged_halt_without_sizing_caller_or_fire_id_names_each_absence_and_abandons(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire, op

    record = {**_unstaged_record(tmp_path), "fire_id": None, "caller_session_id": None}
    stamp = failed_fire_halt.halt_unlanded_fire(record)
    rd = record_dir(tmp_path, RUN)
    assert stamp["runs"] == [RUN], "a run with no record dir still gets the halt: the dir is created"
    marker = halted_run.read_strict(rd)
    assert marker["halted"] == "driver_exited_unstaged" and marker["sizing_rel"] is None
    assert "fire-intake.json" in marker["sizing_rel_absent_reason"]
    assert marker["fire_id_absent_reason"] and marker["owner_absent_reason"]
    assert "owner_session" not in marker and "fire_id" not in marker
    action = marker["next_action"]
    assert halt_refire.is_exit_next_action(action) and action["route"] == "abandon"
    assert json.loads(action["call"].split("'")[1]) == {"abandon_run": RUN}
    reply = op._abandon_run({"abandon_run": RUN}, tmp_path)
    assert reply["abandoned"] is True
    assert halted_run.read_strict(rd)["status"] == "closed"


def test_abandon_leaves_a_run_halted_for_another_cause_untouched(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import op

    rd = record_dir(tmp_path, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None)
    assert op._abandon_run({"abandon_run": RUN}, tmp_path)["abandoned"] is False
    assert halted_run.read_strict(rd)["status"] == "halted"


def test_failed_fire_and_a_staged_run_still_halt_run_failed(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    failed = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, outcome="failed"))
    assert failed["halted"] == "run_failed"
    assert "owner_session" not in halted_run.read_strict(rd)
    rd2 = record_dir(tmp_path, RUN + "-b")
    rd2.mkdir(parents=True)
    (rd2 / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    staged = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RUN + "-b"))
    assert staged["halted"] == "run_failed"


def test_a_driver_named_cause_wins_over_the_unstaged_cause_and_creates_no_dir(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    log = _driver_log(tmp_path, json.dumps({"halted_by": "refusal", "reason": "no ready plan"}))
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, log_path=log["log_path"]))
    assert stamp.get("skipped") == "no record dir" and not record_dir(tmp_path, RUN).exists()


def test_unstaged_halt_is_startable_and_its_fields_survive_the_commit_rewrite(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_record_commit, minted_run

    rd = record_dir(tmp_path, RUN)
    failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path))
    assert minted_run._failed_before_staging(rd)
    carry = halted_record_commit._unstaged_carry(rd, "driver_exited_unstaged")
    assert carry["fire_id"] == "fire-1" and carry["extra"]["owner_session"] == "sess-firer"
    halted_run.write_halt_marker(rd, halted="driver_exited_unstaged", sizing_rel=None, **carry)
    assert halted_run.read_strict(rd)["owner_session"] == "sess-firer"
    assert halted_record_commit._unstaged_carry(rd, "run_failed") == {}


SIZING = "state/sizings/2026-12/x.yaml"


def _staged_run(root: Path, *, fire_id: object = "fire-1", stage: str = "staged") -> Path:
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    body = {"stage": stage, "staged_at": "2026-12-13T00:00:00+00:00", "registration_generation": "gen-1"}
    if fire_id:
        body["fire_id"] = fire_id
    (rd / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")
    (rd / "fire-intake.json").write_text(json.dumps({"run_id": RUN, "sizing_rel": SIZING}), encoding="utf-8")
    return rd


def _staged_record(root, **extra):
    return _unstaged_record(root, **{"exit_code": None, "executor": "headless", **extra})


@pytest.mark.parametrize("code", [None, 3])
def test_bound_not_landed_fire_halts_staged_with_a_typed_action_and_stage_evidence(_fire_registry, tmp_path, code):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire

    rd = _staged_run(tmp_path)
    stamp = failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path, exit_code=code))
    assert stamp["runs"] == [RUN] and stamp["halted"] == "driver_exited_staged_not_landed", stamp
    marker = halted_run.read_strict(rd)
    assert marker["halted"] == "driver_exited_staged_not_landed" and marker["stage_reached"] == "staged"
    assert marker["bound_fire_id"] == "fire-1" and marker["fire_id"] == "fire-1"
    assert marker["staged_at"] == "2026-12-13T00:00:00+00:00" and marker["registration_generation"] == "gen-1"
    assert marker["exit_receipt"]["exit_code"] == code and marker["exit_receipt"]["fire_id"] == "fire-1"
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert marker["next_action"]["resume"]["sizing"] == SIZING
    assert json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["stage"] == "staged"


def test_staged_halt_without_a_sizing_carries_the_abandon_action(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire

    rd = _staged_run(tmp_path)
    (rd / "fire-intake.json").unlink()
    failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path))
    marker = halted_run.read_strict(rd)
    assert halt_refire.is_exit_next_action(marker["next_action"]) and marker["sizing_rel_absent_reason"]


def test_a_second_staged_halt_writes_nothing(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _staged_run(tmp_path)
    failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path))
    before = (rd / "halted.json").read_bytes()
    again = failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path))
    assert again["runs"] == [] and "already halted" in again["skipped"]
    assert (rd / "halted.json").read_bytes() == before


def test_staged_refusal_names_each_reason_and_halts_nothing(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt as ffh
    from coordinator_core.ops.workflow_fire import fire

    rd = _staged_run(tmp_path)
    ok = _staged_record(tmp_path)
    assert ffh.staged_not_landed_refusal(tmp_path, RUN, ok) is None
    assert "not exited" in ffh.staged_not_landed_refusal(tmp_path, RUN, {**ok, "state": "running"})
    assert "not_landed" in ffh.staged_not_landed_refusal(tmp_path, RUN, {**ok, "outcome": "clean"})
    assert "exit code 0" in ffh.staged_not_landed_refusal(tmp_path, RUN, {**ok, "exit_code": 0})
    assert "bound to fire fire-1" in ffh.staged_not_landed_refusal(tmp_path, RUN, {**ok, "fire_id": "fire-2"})
    fire._registry_dir(str(tmp_path)).mkdir(parents=True, exist_ok=True)
    (fire._registry_dir(str(tmp_path)) / "fire-9.json").write_text(
        json.dumps({"fire_id": "fire-9", "run_id": RUN, "state": "running"}), encoding="utf-8")
    assert "newer fire fire-9" in ffh.staged_not_landed_refusal(tmp_path, RUN, ok)
    for name in list(fire._registry_dir(str(tmp_path)).iterdir()):
        name.unlink()
    for refused in (_staged_record(tmp_path, exit_code=0), {**ok, "state": "running"}, {**ok, "fire_id": "fire-2"}):
        stamp = ffh.halt_unlanded_fire(refused)
        assert stamp["runs"] == [] and stamp["skipped"], stamp
        assert not (rd / "halted.json").exists()


def test_staged_refusal_refuses_an_unbound_minted_or_landed_run(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt as ffh

    rd = _staged_run(tmp_path, fire_id=None)
    assert "binds no fire" in ffh.staged_not_landed_refusal(tmp_path, RUN, _staged_record(tmp_path))
    _staged_run(tmp_path, stage="minted")
    assert "not staged" in ffh.staged_not_landed_refusal(tmp_path, RUN, _staged_record(tmp_path))
    _staged_run(tmp_path)
    monkeypatch.setattr(ffh, "_run_has_landed_products", lambda *_a: True)
    assert ffh.staged_not_landed_refusal(tmp_path, RUN, _staged_record(tmp_path)) == "run landed"
    assert ffh.halt_unlanded_fire(_staged_record(tmp_path))["runs"] == []
    assert not (rd / "halted.json").exists()


def test_staged_halt_runs_with_a_just_settled_live_run_stage(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.warm import live_runs

    rd = _staged_run(tmp_path)
    monkeypatch.setattr(live_runs, "run_stage_live", lambda *_a, **_k: True)
    assert failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path))["runs"] == [RUN]
    assert halted_run.read_strict(rd)["halted"] == "driver_exited_staged_not_landed"


def test_staged_halt_fields_survive_the_commit_rewrite(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_record_commit

    rd = _staged_run(tmp_path)
    failed_fire_halt.halt_unlanded_fire(_staged_record(tmp_path))
    carry = halted_record_commit._unstaged_carry(rd, "driver_exited_staged_not_landed")
    assert carry["fire_id"] == "fire-1" and carry["extra"]["bound_fire_id"] == "fire-1"
    halted_run.write_halt_marker(rd, halted="driver_exited_staged_not_landed", sizing_rel=None, **carry)
    assert halted_run.read_strict(rd)["staged_at"] == "2026-12-13T00:00:00+00:00"


RESEARCH_RUN = "pipeline-research-20261213T010517-40c2b9"
RESEARCH_SIZING = "state/sizings/x.yaml"


def _research_run(root: Path, *, finished: bool) -> Path:
    scratch = root / "scratch" / "warp"
    (scratch / RESEARCH_RUN).mkdir(parents=True)
    (scratch / f"{RESEARCH_RUN}.workflow.mjs").write_text("// script\n", encoding="utf-8")
    (scratch / f"{RESEARCH_RUN}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (scratch / RESEARCH_RUN / "submission.json").write_text(
        json.dumps({"run_id": RESEARCH_RUN, "sizing_rel": RESEARCH_SIZING}), encoding="utf-8")
    (scratch / RESEARCH_RUN / "synthesis.md").write_text("synthesis\n", encoding="utf-8")
    if finished:
        (scratch / RESEARCH_RUN / "finished.md").write_text("done\n", encoding="utf-8")
        (scratch / RESEARCH_RUN / "ledger-gate.json").write_text('{"ok": true}', encoding="utf-8")
    return scratch / RESEARCH_RUN


def test_a_finished_research_run_is_skipped_never_halted_run_failed(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _research_run(tmp_path, finished=True)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp.get("skipped") == "research finished" and stamp["runs"] == []
    assert not (rd / "halted.json").exists()
    assert not (record_dir(tmp_path, RESEARCH_RUN) / "halted.json").exists()
    assert not (tmp_path / "state" / "warp" / RESEARCH_RUN).exists()
    record_dir(tmp_path, RESEARCH_RUN).mkdir(parents=True)
    assert failed_fire_halt._skip_reason(tmp_path, RESEARCH_RUN) == "research finished"


def test_a_research_run_whose_ledger_gate_is_not_ok_still_halts_with_the_submission_sizing(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _research_run(tmp_path, finished=True)
    (rd / "ledger-gate.json").write_text('{"ok": false}', encoding="utf-8")
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp["runs"] == [RESEARCH_RUN], stamp
    assert halted_run.read_strict(record_dir(tmp_path, RESEARCH_RUN))["sizing_rel"] == RESEARCH_SIZING


def test_an_unfinished_research_run_halts_with_sizing_from_submission_json(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    _research_run(tmp_path, finished=False)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp["runs"] == [RESEARCH_RUN], stamp
    marker = halted_run.read_strict(record_dir(tmp_path, RESEARCH_RUN))
    assert marker["sizing_rel"] == RESEARCH_SIZING and "sizing_rel_absent_reason" not in marker


def _verdict_only_research_run(root: Path, *, gate: str | None = None) -> Path:
    rd = _research_run(root, finished=True)
    (rd / "ledger-gate.json").unlink()
    (rd / "verdict.md").write_text("verdict\n", encoding="utf-8")
    if gate is not None:
        (rd / "ledger-gate.json").write_text(gate, encoding="utf-8")
    return rd


def test_a_finished_research_run_with_a_verdict_and_no_ledger_gate_is_skipped_never_halted(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _verdict_only_research_run(tmp_path)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp.get("skipped") == "research finished" and stamp["runs"] == []
    assert not (rd / "halted.json").exists()
    assert not (record_dir(tmp_path, RESEARCH_RUN) / "halted.json").exists()


def test_a_finished_run_with_no_verdict_and_no_gate_or_a_failing_gate_still_halts(_fire_registry, tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    rd = _verdict_only_research_run(tmp_path)
    (rd / "ledger-gate.json").write_text('{"ok": false}', encoding="utf-8")
    assert not failed_fire_halt.run_delivered(tmp_path, RESEARCH_RUN)
    (rd / "finished.md").unlink()
    (rd / "ledger-gate.json").unlink()
    assert not failed_fire_halt.run_delivered(tmp_path, RESEARCH_RUN)


def test_a_verdict_only_finished_run_is_not_never_staged_for_the_fire_classifier(tmp_path):
    from coordinator_core.ops.workflow_fire import fire

    _verdict_only_research_run(tmp_path)
    assert fire._not_landed_basis({"run_id": RESEARCH_RUN, "repo_root": str(tmp_path)}) is None


_WITNESS_RUNS = [
    ("pipeline-research-20261213T024713-2bbeaf", ("finished.md", "verdict.md")),
    ("pipeline-research-20261213T030122-ce618a", ("research.md", "empirical.md", "finished.md")),
    ("pipeline-research-20261213T011249-ce618a", ("research.md", "empirical.md", "finished.md")),
    ("pipeline-research-20261213T010624-ce6ea8", ("verdict.md", "finished.md")),
    ("pipeline-research-20261213T030017-ce6ea8", ("verdict.md", "finished.md")),
]


@pytest.mark.parametrize(("run_id", "files"), _WITNESS_RUNS)
def test_a_witness_finished_research_run_is_never_halted_and_is_clean(_fire_registry, tmp_path, run_id, files):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import fire

    scratch = tmp_path / "scratch" / "warp"
    (scratch / run_id).mkdir(parents=True)
    (scratch / f"{run_id}.workflow.mjs").write_text("// script\n", encoding="utf-8")
    (scratch / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (scratch / run_id / "submission.json").write_text(
        json.dumps({"run_id": run_id, "sizing_rel": RESEARCH_SIZING}), encoding="utf-8")
    for name in files:
        (scratch / run_id / name).write_text("x\n", encoding="utf-8")

    assert failed_fire_halt.run_delivered(tmp_path, run_id)
    assert fire._not_landed_basis({"run_id": run_id, "repo_root": str(tmp_path)}) is None
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=run_id))
    assert stamp.get("skipped") == "research finished" and stamp["runs"] == []
    assert not (scratch / run_id / "halted.json").exists()
    assert not (record_dir(tmp_path, run_id) / "halted.json").exists()


def _halt_writer_stamp(root: Path, run_id: str) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, "halted", session_id="goalnet-daemon-session", now="2026-12-13T03:41:46Z")


def test_a_halt_writer_stamp_over_a_never_staged_run_does_not_retarget_the_submitter(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    _halt_writer_stamp(tmp_path, RUN)
    stage = json.loads((record_dir(tmp_path, RUN) / "run-stage.json").read_text(encoding="utf-8"))
    assert stage["submitter_session_id"] == "goalnet-daemon-session"
    assert failed_fire_halt.submitter_of(tmp_path, RUN) is None
    (record_dir(tmp_path, RUN) / "fire-intake.json").write_text(
        json.dumps({"run_id": RUN, "caller_session_id": "owner-session"}), encoding="utf-8")
    assert failed_fire_halt.submitter_of(tmp_path, RUN) == "owner-session"


def test_a_halt_writer_stamp_over_a_staged_run_keeps_its_first_submitter(tmp_path):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "minted", session_id="owner-session", now="2026-12-13T02:00:00Z")
    write_run_stage_at(rd, "halted", session_id="goalnet-daemon-session", now="2026-12-13T03:41:46Z")
    assert failed_fire_halt.submitter_of(tmp_path, RUN) == "owner-session"


def test_the_halt_notice_wakes_the_fire_owner_not_the_session_a_halt_writer_stamped(_fire_registry, tmp_path):
    from coordinator_core.ask_spool import notice
    from coordinator_core.ops.workflow_fire import fire, notify

    _halt_writer_stamp(tmp_path, RUN)
    (record_dir(tmp_path, RUN) / "fire-intake.json").write_text(
        json.dumps({"run_id": RUN, "caller_session_id": "owner-session"}), encoding="utf-8")
    path = tmp_path / "fire-record.json"
    refreshed = {"fire_id": "fire-1", "repo_root": str(tmp_path), "run_id": RUN,
                 "unlanded_halt": {"runs": [RUN], "halted": "run_failed", "reason": "boom"}}
    fire._write_record(path, refreshed)
    assert notify._halt_notice(path, refreshed).get("halt_notice_at")
    assert Path(notice.notice_path(str(tmp_path), "owner-session")).is_file()
    assert not Path(notice.notice_path(str(tmp_path), "goalnet-daemon-session")).exists()


_PARENT_ASK = "ask-20261215T000000-bbbbbb"


def _parent_ask(root: Path) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rd = record_dir(root, _PARENT_ASK)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": RESEARCH_SIZING}), encoding="utf-8")
    write_run_stage_at(rd, "minted", now="2026-12-15T00:00:00Z")
    return rd


def test_a_clean_research_fire_end_closes_the_parent_ask_and_stamps_it(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, live_run_index

    monkeypatch.setattr(live_run_index, "read", lambda *_a, **_k: {_PARENT_ASK: {}})
    _research_run(tmp_path, finished=True)
    ask_rd = _parent_ask(tmp_path)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp.get("skipped") == "research finished" and stamp["runs"] == []
    assert stamp["parents_closed"] == {"closed": [_PARENT_ASK], "superseded": {}}
    assert halted_run._read(ask_rd)["status"] == "closed"


def test_a_delivered_run_without_a_clean_ledger_gate_closes_no_parent(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, live_run_index

    monkeypatch.setattr(live_run_index, "read", lambda *_a, **_k: {_PARENT_ASK: {}})
    _verdict_only_research_run(tmp_path)
    ask_rd = _parent_ask(tmp_path)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp.get("skipped") == "research finished" and stamp["parents_closed"] == {}
    assert halted_run._read(ask_rd) is None


def test_an_unfinished_research_run_closes_no_parent(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, live_run_index

    monkeypatch.setattr(live_run_index, "read", lambda *_a, **_k: {_PARENT_ASK: {}})
    _research_run(tmp_path, finished=False)
    ask_rd = _parent_ask(tmp_path)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert "parents_closed" not in stamp
    assert halted_run._read(ask_rd) is None


def test_the_parent_close_never_raises_into_the_stamp(_fire_registry, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, research_parent_close

    def _boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(research_parent_close, "close_parent_on_research", _boom)
    _research_run(tmp_path, finished=True)
    stamp = failed_fire_halt.halt_unlanded_fire(_unstaged_record(tmp_path, run_id=RESEARCH_RUN))
    assert stamp.get("skipped") == "research finished" and stamp["parents_closed"] == {}


@pytest.mark.parametrize("began, halted", [(60, "run_failed"), (-60, "minted_without_dispatch")])
def test_a_halt_older_than_the_fire_gives_way_to_the_failure_of_the_fire(tmp_path, monkeypatch, began, halted):
    """A run found never dispatched was started without its marker turning to `resumed`; a halt the fire wrote itself stays."""
    from datetime import datetime

    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": False})
    rd = record_dir(tmp_path, RUN)
    halted_run.write_halt_marker(rd, halted="minted_without_dispatch", sizing_rel="state/sizings/x.yaml", reason="never dispatched")
    before = halted_run.read_strict(rd)
    written = datetime.fromisoformat(before["halted_at"]).timestamp()
    record = {"repo_root": str(tmp_path), "run_id": RUN, "started_at": written + began}
    headless._halt_failed_fire(record, None, "RuntimeError: roadmap-blitz returned no gate_report_path")
    marker = halted_run.read_strict(rd)
    assert marker["halted"] == halted and record["halted_runs"] == ([RUN] if began > 0 else [])
    assert ("roadmap-blitz returned no gate_report_path" in marker["reason"]) is (began > 0)
    assert marker["sizing_rel"] == "state/sizings/x.yaml"


@pytest.mark.parametrize("other", ["sibling", "child", "new binding", "em", None])
def test_only_the_exited_driver_may_retire_a_still_live_stage(_fire_registry, tmp_path, monkeypatch, other):
    import time

    from coordinator_core.ops.dispatch_emit import failed_fire_halt, minted_run
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.warm import live_runs

    rd = _staged_run(tmp_path, stage="minted", fire_id="new" if other == "new binding" else "fire-1")
    monkeypatch.setattr(live_runs, "run_stage_live", lambda *_: True)
    monkeypatch.setattr(minted_run, "pending_chained_child", lambda *_: "child" if other == "child" else None)
    monkeypatch.setattr(fire, "live_em_driver", lambda *_: {"session": "other"} if other == "em" else None)
    if other == "sibling":
        from coordinator_core.session_hub_path import hub_for_common

        folder = hub_for_common(_git_root(tmp_path) / ".git") / "workflow-fires"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sibling.json").write_text(json.dumps(
            {"run_id": RUN, "state": "pending", "reserved_at": time.time(), "fire_id": "sibling"}
        ))
    row = _unstaged_record(tmp_path, outcome="failed", exit_code=1, execution_started=True,
                           failure_subtype="no_terminal_envelope", outcome_basis="missing terminal result")
    result = failed_fire_halt.halt_unlanded_fire(row)
    assert result["runs"] == ([RUN] if other is None else [])
    assert (rd / "halted.json").exists() == (other is None)
