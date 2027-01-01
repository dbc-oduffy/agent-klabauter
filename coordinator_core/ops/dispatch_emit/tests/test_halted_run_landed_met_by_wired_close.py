"""A run landed through ``met_by_wired`` queues a judge-only review-stamp and ledger-met register rows, and its close legs do not refuse."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.execute_plan_assemble.tests.test_close_out_goal_refusal import _prime_exit_criterion_block
from coordinator_core.testing import git_setup
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import finished_falsifier_jobs
from coordinator_core.ops.dispatch_emit.tests.test_register_gate import _PLAN, _SIZING, _wb_row, _wb_sizing_text
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _falsifier_already_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    finished_falsifier_jobs(monkeypatch)


RUN = "warp-2026-12-03-wired-close-20261203T000000-abcdef"
WIRED_COMMAND = f"grep -c status state/warp/{RUN}/halted.json"
CLOSE_LEGS_UNDER_TEST = ("review-stamp", "sizing-ship", "plan-reconciliation")


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(root), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str, *paths: str) -> str:
    _git(root, "add", "--", *paths)
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _init_repo(root: Path) -> None:
    """A one-commit repo built under the test's own ``tmp_path`` so no process-lifetime temp template outlives the run."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, "README.md", "init\n")
    _commit(root, "init", "README.md")


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)


def _repo(root: Path, terminal_message: str) -> str:
    """A repo with a spineless plan, its sizing (R1 open), a halt marker blocking R1, and a terminal commit; returns that sha."""
    _init_repo(root)
    _write(root, "fixture.py", "v1")
    base = _commit(root, "fixture", "fixture.py")
    block = _prime_exit_criterion_block(derived_from=_SIZING, baseline_ref=base, exit_criterion_met=None)
    _write(
        root, _PLAN,
        f"---\ntitle: wired close\nstatus: approved\nplan_id: pln-wired-close-000001\nsizing_object: {_SIZING}\n"
        f"register_claims:\n  sizing: {_SIZING}\n  rows: [R1]\n{block}---\n\nNo spine.\n",
    )
    _write(root, _SIZING, _wb_sizing_text([_wb_row("R1", claimed=False, anchor="relayed")]))
    _write(
        root, f"state/warp/{RUN}/halted.json",
        json.dumps({"status": "halted", "halted": "ledger-check", "plan": _PLAN, "sizing_rel": _SIZING, "blocking": ["R1"]}),
    )
    _commit(root, "halt", _PLAN, _SIZING, f"state/warp/{RUN}/halted.json")
    _write(
        root, f"state/warp/{RUN}/falsifier.json",
        json.dumps({
            "run_id": RUN, "kind": "criterion", "authored_by": "t", "expected_when_true": "exit 0",
            "how": f"`{Path(sys.executable).as_posix()} -c pass`", "observed": {"exit_code": 1},
        }),
    )
    _write(root, "landed.txt", "landed\n")
    return _commit(root, terminal_message, "landed.txt")


def _rejudge(root: Path) -> None:
    """The judge's recorded ``met`` criterion for the plan: the evidence the judge-only mint reads."""
    from coordinator_core.ops.dispatch_emit.reverify_delivery import record_criterion_rejudge

    row = {"id": "R1", "claim": "this-plan", "status": "met", "wired": True, "surface": "ui", "observed_ref": WIRED_COMMAND}
    record_criterion_rejudge(
        repo_root=root, plan_id="pln-wired-close-000001", head_sha=_git(root, "rev-parse", "HEAD"),
        criterion={"status": "met", "observation": "R1 re-ran green", "register_rows": [row]},
    )


def _land(root: Path, sha: str) -> dict:
    params = {"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "command": WIRED_COMMAND, "observed": "1"}}}
    reply = op._handler(params, root)
    assert reply.get("ok") is True, reply
    assert reply["close"]["launched"] is True, reply
    return reply


def _job(root: Path) -> dict:
    return json.loads((root / ".coordinator-local" / "close-jobs" / f"{RUN}.json").read_text(encoding="utf-8"))


def _run_legs(root: Path) -> dict:
    return cb.run_background(cb.JobContext(root, root / ".git", RUN, (), None))


@pytest.mark.parametrize("terminal_message", ["land the run", "land the run\n\nLands-Chunks: C1"])
def test_met_by_wired_landing_queues_review_stamp_and_closes_without_refusal(tmp_path, terminal_message):
    root = tmp_path / "repo"
    sha = _repo(root, terminal_message)
    _rejudge(root)

    reply = _land(root, sha)

    job = _job(root)
    assert "review-stamp" in job["legs"] and job["settled"] == {}
    assert job["inputs"].pop("engine_run")["status"] == "pass"
    assert job["inputs"] == {"ledger_met": "met: R1", "ledger_judged": ["R1"], "landed_shas": [sha]}
    assert "review-stamp" in reply["close"]["queued"]

    outcomes = _run_legs(root)

    statuses = {leg: outcomes[leg].status for leg in CLOSE_LEGS_UNDER_TEST if leg in outcomes}
    assert set(statuses) == set(CLOSE_LEGS_UNDER_TEST), outcomes
    assert "failed" not in statuses.values(), {leg: outcomes[leg] for leg in CLOSE_LEGS_UNDER_TEST}
    sizing = (root / _SIZING).read_text(encoding="utf-8")
    row = {r["id"]: r for r in rr.read_register(sizing).rows}["R1"]
    assert row["status"] == "met"
    assert WIRED_COMMAND in json.dumps(row)
    assert "requirements ledger" not in json.dumps(row)
    assert "review_stamp:" in (root / _PLAN).read_text(encoding="utf-8")
    assert yaml.safe_load(sizing)["status"] == "shipped"


def test_met_by_wired_landing_with_no_judge_record_reports_the_mint_refusal_and_never_stamps(tmp_path):
    root = tmp_path / "repo"
    sha = _repo(root, "land the run")
    reply = _land(root, sha)
    (root / reply["close"]["rejudge_record"]).unlink()

    outcomes = _run_legs(root)

    assert outcomes["review-stamp"].status == "failed" and "no terminal commit found" in outcomes["review-stamp"].detail
    assert outcomes["plan-reconciliation"].status == "failed"
    assert "review_stamp:" not in (root / _PLAN).read_text(encoding="utf-8")


def test_landing_with_no_met_by_wired_keeps_the_no_review_outcome_path(tmp_path):
    root = tmp_path / "repo"
    _init_repo(root)
    _write(root, f"state/warp/{RUN}/halted.json", json.dumps({"status": "halted", "plan": _PLAN, "blocking": []}))
    sha = _commit(root, "halt", f"state/warp/{RUN}/halted.json")

    out = op._queue_close(root, RUN, sha, {"status": "halted", "plan": _PLAN, "blocking": []}, None)

    assert out["close"]["launched"] is True
    job = _job(root)
    assert "review-stamp" not in job["legs"]
    assert job["settled"]["review-stamp"]["detail"] == "review skipped: no-review-outcome"
    assert set(job["inputs"]) == {"engine_run"}


def test_queue_close_reads_the_wired_proof_from_the_landed_marker_when_the_passed_marker_lacks_it(tmp_path):
    root = tmp_path / "repo"
    _init_repo(root)
    record_dir = ask_contract.record_dir(root, RUN)
    record_dir.mkdir(parents=True)
    (record_dir / "halted.json").write_text(
        json.dumps({"status": "landed", "sha": "a" * 40, "met_by_wired": {"R7": {"command": "python -c pass", "output": "x"}}}),
        encoding="utf-8",
    )

    out = op._queue_close(root, RUN, "a" * 40, {"status": "halted", "plan": _PLAN, "blocking": ["R7"]}, None)

    assert out["close"]["launched"] is True
    inputs = _job(root)["inputs"]
    assert inputs.pop("engine_run")["status"] == "indeterminate"
    assert inputs == {"ledger_met": "met: R7", "ledger_judged": ["R7"]}


PRED = "ask-20261203T100000-aaaaaa"
SUCC = "ask-20261203T100000-bbbbbb"
SUCC_SIZING = "state/sizings/2026-12/2026-12-03-succ.yaml"


def _fan_out(root: Path) -> str:
    """A halted predecessor with a status file, a scratch parent record and a tracked parent copy; returns the fire call its close frees."""
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
    from coordinator_core.warp_fire import fire_command

    parent = c.ParentRecord("P1", (
        c.SiblingRun(run_id=PRED, label="pred", slice_sizing="state/sizings/2026-12/2026-12-03-pred.yaml"),
        c.SiblingRun(run_id=SUCC, label="succ", after=(PRED,), slice_sizing=SUCC_SIZING, status=c.STATUS_AFTER),
    ))
    payload = json.dumps(parent.to_json())
    _write(root, c.parent_record_rel("P1"), payload)
    _write(root, c.run_parent_copy_rel(PRED), payload)
    _write(root, c.status_rel(PRED), json.dumps({"status": "halted", "parent_id": "P1"}))
    _write(root, c.status_rel(SUCC), json.dumps({"status": c.STATUS_AFTER, "parent_id": "P1"}))
    return fire_command(SUCC_SIZING)


def test_landing_names_each_released_successor_fire_as_next_action_across_reap_and_rerun(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c

    root = tmp_path / "repo"
    _init_repo(root)
    _write(root, "work.py", "x")
    sha = _commit(root, "work", "work.py")
    call = _fan_out(root)

    first = op._handler({"run_id": PRED, "sha": sha}, root)
    assert first["ok"] is True and first["siblings"]["released"] == [call], first
    assert first["next_action"].count(call) == 1

    again = op._handler({"run_id": PRED, "sha": sha}, root)
    assert again["written"] is False and again["next_action"].count(call) == 1, again

    (root / c.status_rel(PRED)).unlink()
    (root / c.parent_record_rel("P1")).unlink()
    _write(root, f"state/warp/{PRED}/halted.json", json.dumps({"run_id": PRED, "status": "landed", "sha": sha}))
    _commit(root, "landed marker", f"state/warp/{PRED}/halted.json")
    reaped = op._handler({"run_id": PRED, "sha": sha}, root)
    assert reaped["ok"] is True and reaped["written"] is False, reaped
    assert reaped["next_action"].count(call) == 1, reaped


def test_landing_with_no_waiting_successor_carries_no_next_action(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c

    root = tmp_path / "repo"
    _init_repo(root)
    _write(root, "work.py", "x")
    sha = _commit(root, "work", "work.py")
    _fan_out(root)
    _write(root, c.status_rel(SUCC), json.dumps({"status": c.STATUS_RUNNING, "parent_id": "P1"}))

    out = op._handler({"run_id": PRED, "sha": sha}, root)

    assert out["ok"] is True and "next_action" not in out, out
