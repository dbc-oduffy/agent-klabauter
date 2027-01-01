"""dispatch.resume_paused materializes the halt of a run whose headless owner died, then resumes it; landed, superseded and live runs still refuse."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import (
    abandoned_runs, ask_compose, failed_fire_halt, halt_pauses, halt_resume_build, halted_run,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import fire, headless, notify

REL = "state/sizings/2026-12-12-owner-lost.yaml"
RUN = "warp-2026-12-12-owner-lost-20261212T120000-aaaaaa"
FIRE_ID = "a" * 32
DEAD_PID = 2_000_000_000
NO_MARKER = "has no halted marker"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "return { ready: [] };\n")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(failed_fire_halt, "_token_sizing", lambda root, run_id: REL)
    monkeypatch.setattr(failed_fire_halt, "_run_has_landed_products", lambda root, run_id: False)
    registry = tmp_path / "fires"
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-12", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    record_dir(tmp_path, RUN).mkdir(parents=True)

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})
    return tmp_path


def _fire(repo: Path, fire_id: str = FIRE_ID, **fields: object) -> None:
    record = {"repo_root": str(repo), "fire_id": fire_id, "run_id": RUN, "executor": "headless", "pid": DEAD_PID,
              "state": "exited", "exit_code": None, "outcome": "failed", "outcome_basis": notify.DEAD_OWNER_BASIS,
              "started_at": "2026-12-12T14:00:00Z", **fields}
    registry = fire._registry_dir(str(repo))
    registry.mkdir(parents=True, exist_ok=True)
    headless._save_record(fire._record_path(registry, fire_id), record)


def _marker(repo: Path) -> dict | None:
    return halted_run.read_strict(record_dir(repo, RUN))


def test_a_settled_dead_owner_with_no_marker_is_halted_through_the_single_writer_and_resumed(repo: Path) -> None:
    _fire(repo)
    assert _marker(repo) is None
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert Path(reply["script_path"]).is_file()
    marker = _marker(repo)
    assert marker["status"] == "halted" and marker["sizing_rel"] == REL
    assert "owner pid" in marker["reason"] and notify.DEAD_OWNER_BASIS in marker["reason"]


def test_the_marker_is_written_by_failed_fire_halt_not_a_second_writer(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fire(repo)
    seen: list = []
    real = failed_fire_halt.halt_unlanded_fire
    monkeypatch.setattr(failed_fire_halt, "halt_unlanded_fire", lambda record: seen.append(record) or real(record))
    assert halt_pauses.resume_paused({"run_id": RUN}, repo)["exit_code"] == 0
    assert len(seen) == 1 and seen[0]["run_id"] == RUN and seen[0]["outcome_basis"] == notify.DEAD_OWNER_BASIS


def test_a_running_record_whose_owner_pid_is_gone_is_settled_and_resumed(repo: Path) -> None:
    _fire(repo, state="running", outcome=None, outcome_basis=None)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert _marker(repo)["status"] == "halted"


def test_a_landed_run_still_refuses_and_writes_no_marker(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fire(repo)
    monkeypatch.setattr(failed_fire_halt, "_run_has_landed_products", lambda root, run_id: True)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and NO_MARKER in reply["error"]
    assert _marker(repo) is None


def test_a_run_that_already_has_a_marker_never_takes_the_owner_lost_route(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="run_failed", sizing_rel=REL, reason="x")
    halted_run.mark_superseded(rd, halted_run.read_strict(rd), {"kind": "superseded-by-fire", "fire_id": "b" * 32, "at": "t"})
    _fire(repo)
    monkeypatch.setattr(failed_fire_halt, "halt_unlanded_fire", lambda record: pytest.fail("a marked run is not re-halted"))
    halt_pauses.resume_paused({"run_id": RUN}, repo)


def test_a_clean_sibling_fire_blocks_the_materialized_halt(repo: Path) -> None:
    _fire(repo)
    _fire(repo, fire_id="b" * 32, outcome="clean", outcome_basis="exit 0", exit_code=0)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and NO_MARKER in reply["error"]
    assert _marker(repo) is None


def test_a_live_owner_is_never_halted(repo: Path) -> None:
    import os

    _fire(repo, state="running", outcome=None, outcome_basis=None, pid=os.getpid(), pid_birth=None, pid_birth_denied=True)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1 and NO_MARKER in reply["error"]
    assert _marker(repo) is None


def test_a_run_with_no_fire_record_or_a_non_owner_failure_still_refuses(repo: Path) -> None:
    assert NO_MARKER in halt_pauses.resume_paused({"run_id": RUN}, repo)["error"]
    _fire(repo, executor="headless", outcome_basis="exit code 1")
    assert NO_MARKER in halt_pauses.resume_paused({"run_id": RUN}, repo)["error"]
    assert _marker(repo) is None


def test_a_failed_status_read_names_the_git_argv_and_stderr(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git.run import GitResult

    monkeypatch.setattr(abandoned_runs, "run_git", lambda args, **k: GitResult(128, "", "fatal: bad index file\n", False))
    named = abandoned_runs._handler({"run_ids": [RUN]}, repo)
    assert named["ok"] is True and named["status_deferred"] is True and named["reaped"] == []
    assert "git -C" in named["note"] and "status" in named["note"] and "exit 128" in named["note"]
    assert "bad index file" in named["note"]
    reply = abandoned_runs._handler({}, repo)
    assert reply["ok"] is False
    assert "git -C" in reply["error"] and "status" in reply["error"] and "exit 128" in reply["error"]
    assert "bad index file" in reply["error"]
    json.dumps(named)
    json.dumps(reply)
