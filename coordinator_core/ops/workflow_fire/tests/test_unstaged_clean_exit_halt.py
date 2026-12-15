"""End to end: a driver that exits cleanly before writing run-stage.json halts `driver_exited_unstaged`, refreshed through `fire.fire_status`.

Only `failed_fire_halt._commit` (the halt's git commit) is stubbed; the fire record, log classification,
halt writer, marker and `dispatch.emit abandon_run` all run for real.
"""
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire

RUN = "warp-2026-12-11-never-staged-0a1b2c-20261211T000000-aaaaaa"
SIZING = "state/sizings/2026-12/never-staged.yaml"
CLEAN = '{"type":"result","subtype":"success","is_error":false,"stop_reason":"end_turn"}\n'
FAILED = '{"type":"result","subtype":"error_during_execution","is_error":true}\n'


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    monkeypatch.chdir(root)
    return root


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: False)
    commits: list = []
    monkeypatch.setattr(failed_fire_halt, "_commit",
                        lambda *a, **k: commits.append(a[1]) or {"committed": True, "sha": "abc"})
    return commits


def _fire_record(repo: Path, *, log_text: str = CLEAN) -> dict:
    log = repo / "fire.log"
    log.write_text(log_text, encoding="utf-8")
    record = {"fire_id": "f" * 32, "state": "running", "pid": 999999, "execution_started": True,
              "log_path": str(log), "repo_root": str(repo), "run_id": RUN, "script_path": str(repo / "s.mjs"),
              "sha256": "x", "reserved_at": 1.0, "started_at": 1.0, "caller_session_id": "sess-firer"}
    fire._write_record(fire._record_path(fire._registry_dir(str(repo)), record["fire_id"]), record)
    return record


def _refresh(repo: Path, record: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    status = fire.fire_status(record["fire_id"], cwd=str(repo))
    failed_fire_halt.join_commits()
    return status


def _marker(repo: Path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return halted_run._read(record_dir(repo, RUN))


def test_sizing_via_run_token_yields_a_refire_next_action(repo):
    from coordinator_core.ops.dispatch_emit import halt_refire, run_token

    run_token.mint(repo, RUN, f"scratch/warp/{RUN}.workflow.mjs", sizing_rel=SIZING)
    status = _refresh(repo, _fire_record(repo))
    marker = _marker(repo)
    assert status["outcome"] == "not_landed"
    assert marker["halted"] == "driver_exited_unstaged" and marker["stage_reached"] == "none"
    assert marker["sizing_rel"] == SIZING and "sizing_rel_absent_reason" not in marker
    receipt = marker["exit_receipt"]
    assert receipt["fire_id"] == "f" * 32 and {"exit_code", "outcome_basis", "driver_session_id"} <= set(receipt)
    assert "never staged" in receipt["outcome_basis"]
    assert marker["fire_id"] == "f" * 32
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert not halt_refire.is_exit_next_action(marker["next_action"])


def test_no_sizing_anywhere_names_the_absence_and_abandon_closes_the_run(repo):
    from coordinator_core.ops.dispatch_emit import halt_refire, halted_run, op
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _refresh(repo, _fire_record(repo))
    marker = _marker(repo)
    assert marker["halted"] == "driver_exited_unstaged"
    assert marker["sizing_rel"] is None and marker["sizing_rel_absent_reason"]
    action = marker["next_action"]
    assert halt_refire.is_exit_next_action(action) and not halt_refire.is_refire_next_action(action)
    params = json.loads(action["call"].split("'")[1])
    assert params == {"abandon_run": RUN}
    reply = op._abandon_run(params, repo)
    assert reply["abandoned"] is True
    assert halted_run.read_strict(record_dir(repo, RUN))["status"] == "closed"


def test_owner_is_the_firing_session_not_the_process_environment(repo, monkeypatch):
    for name in ("CLAUDE_CODE_SESSION_ID", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.setenv(name, "warm-host-session")
    _refresh(repo, _fire_record(repo))
    marker = _marker(repo)
    assert marker["owner_session"] == "sess-firer"
    assert "warm-host-session" not in json.dumps(marker)


def test_a_failed_envelope_yields_no_unstaged_marker(repo):
    status = _refresh(repo, _fire_record(repo, log_text=FAILED))
    marker = _marker(repo)
    assert status["outcome"] == "failed"
    assert marker is None or marker["halted"] != "driver_exited_unstaged"


def test_a_finished_research_run_is_clean_never_staged(repo):
    research = "pipeline-research-20261213T010517-40c2b9"
    scratch = repo / "scratch" / "warp"
    (scratch / research).mkdir(parents=True)
    (scratch / f"{research}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    record = {"run_id": research, "repo_root": str(repo)}
    assert "never staged" in fire._not_landed_basis(record)
    (scratch / research / "finished.md").write_text("done\n", encoding="utf-8")
    (scratch / research / "ledger-gate.json").write_text('{"ok": false}', encoding="utf-8")
    assert "never staged" in fire._not_landed_basis(record)
    (scratch / research / "ledger-gate.json").write_text('{"ok": true}', encoding="utf-8")
    assert fire._not_landed_basis(record) is None
    ask = {"run_id": RUN, "repo_root": str(repo)}
    assert "never staged" in fire._not_landed_basis(ask)


def test_a_driver_dead_before_staging_with_only_the_intake_is_refirable_and_owned_by_the_claimer(repo):
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    (rd / "fire-intake.json").write_text(json.dumps({
        "run_id": RUN, "fire_id": "f" * 32, "sizing_rel": SIZING,
        "caller_session_id": "intake-session", "caller_host": "claim-box"}), encoding="utf-8")
    assert not (rd / "run.json").exists() and not (rd / "ask.md").exists()
    _refresh(repo, _fire_record(repo))
    marker = _marker(repo)
    assert marker["halted"] == "driver_exited_unstaged"
    assert marker["sizing_rel"] == SIZING
    assert halt_refire.is_refire_next_action(marker["next_action"])
    assert marker["next_action"]["resume"]["sizing"] == SIZING
    assert marker["owner_session"] == "intake-session" and marker["owner_host"] == "claim-box"
