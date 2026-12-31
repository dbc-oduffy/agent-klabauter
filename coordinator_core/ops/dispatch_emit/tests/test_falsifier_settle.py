"""`falsifier_settle.settle`: what each stored result does to the close-job record before the run is closed again."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import close_without_script, engine_falsifier, falsifier_job, run_close
from coordinator_core.ops.dispatch_emit import falsifier_settle as fs
from coordinator_core.ops.dispatch_emit import terminal_commit

RUN = "settle-run"
PLAN = "plan.md"
SHA = "a" * 40
HELD = {"status": "met", "observation": "o", "register_rows": [{"id": "R1"}, {"id": "R2"}]}
PENDING = {"status": "indeterminate", "falsifier": {"engine_run": {"status": "indeterminate", "pending": True}}}


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.job_dir = root / "state" / "warp" / RUN
        self.closes: list = []
        self.rejudges: list = []
        self.requeued: list = []
        self.stale = None

    def plan(self, extra: str = "") -> None:
        (self.root / PLAN).write_text(f"---\nplan_id: pln-x\n{extra}---\nbody\n", encoding="utf-8")

    def record(self, criterion=None, queued=(), minutes: int = 30) -> None:
        run_close.write_close_job(
            self.root, RUN, queued, datetime.now().astimezone() + timedelta(minutes=minutes),
            plan_rel=PLAN, terminal_sha=SHA, criterion=criterion,
        )

    def settle(self, exit_code=0, ran: bool = True) -> str:
        job = {"state": "done", "token": "t", "how": "`x`", "kind": "criterion", "ran": ran,
               "exit_code": exit_code if ran else None, "output": "out", "commit": SHA, "blobs": {}}
        self.job_dir.mkdir(parents=True, exist_ok=True)
        (self.job_dir / falsifier_job.JOB_FILE).write_text(json.dumps(job), encoding="utf-8")
        fs.settle(self.root, RUN, {**job, "job_dir": str(self.job_dir)})
        return falsifier_job.read(self.job_dir)["settled"]

    def stored(self) -> dict:
        return run_close._load(self.root, RUN)


@pytest.fixture
def env(tmp_path, monkeypatch) -> Env:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    made = Env(tmp_path)
    made.plan()
    monkeypatch.setattr(terminal_commit, "_handler", lambda params, repo_root=None: made.closes.append(params) or {})
    monkeypatch.setattr(fs, "_rejudge", lambda root, plan, record, held: made.rejudges.append(held) or "r.md")
    monkeypatch.setattr(
        close_without_script, "_requeue_background", lambda root, common, stem: made.requeued.append(stem),
    )
    monkeypatch.setattr(falsifier_job, "declared_paths", lambda *a: [])
    monkeypatch.setattr(falsifier_job, "stale_reason", lambda *a: made.stale)
    return made


def _hold(env: Env, **extra) -> None:
    engine_falsifier.write_held(env.root, RUN, {"held_criterion": HELD, **extra})


def test_a_pass_with_a_held_met_rejudges_and_closes_the_run(env):
    env.record(criterion=PENDING)
    _hold(env)
    env.settle()
    assert env.rejudges == [HELD]
    assert [(c["plan_path"], c["run_id"]) for c in env.closes] == [(PLAN, RUN)]
    assert "script_path" not in env.closes[0]


@pytest.mark.parametrize("exit_code, held, criterion", [
    (0, False, PENDING),
    (1, True, PENDING),
    (0, True, {"status": "not_met"}),
])
def test_no_rejudge_without_a_pass_a_held_met_and_a_pending_criterion(env, exit_code, held, criterion):
    env.record(criterion=criterion)
    if held:
        _hold(env)
    env.settle(exit_code)
    assert env.rejudges == [] and len(env.closes) == 1


def test_no_close_job_record_leaves_the_result_for_the_next_close(env):
    assert "next close" in env.settle()
    assert env.closes == []


def test_an_indeterminate_result_is_stored_with_the_hand_close_and_closes_nothing(env):
    env.record(criterion=PENDING)
    env.settle(ran=False)
    engine = env.stored()["criterion"]["falsifier"]["engine_run"]
    assert engine["status"] == "indeterminate" and "stamp-implemented" in engine["next"]
    assert not env.closes and not env.requeued


def test_a_record_with_no_criterion_gets_inputs_and_requeued_legs(env):
    env.record()
    _hold(env)
    env.settle()
    inputs = env.stored()["inputs"]
    assert inputs["engine_run"]["status"] == "pass" and inputs["ledger_met"] == "met: R1, R2"
    assert env.requeued == [RUN] and not env.closes


@pytest.mark.parametrize("exit_code, on_record", [(0, "met"), (1, "indeterminate")])
def test_an_unguided_xs_spine_with_a_plan_id_takes_the_held_criterion_only_on_a_pass(env, exit_code, on_record):
    env.plan('derived_from: "sizing object"\n')
    env.record(criterion=PENDING)
    _hold(env)
    env.settle(exit_code)
    assert env.stored()["criterion"]["status"] == on_record
    assert env.rejudges == [] and len(env.closes) == 1


def test_a_stale_result_restarts_twice_then_gives_up(env):
    env.stale = "declared path a.txt changed since the falsifier ran"
    env.record(criterion=PENDING)
    _hold(env)
    env.settle()
    env.settle()
    assert engine_falsifier.read_held(env.root, RUN)["restarts"] == 2 and len(env.closes) == 2
    assert "indeterminate" in env.settle()
    assert len(env.closes) == 2 and env.rejudges == []


def test_settle_waits_for_queued_legs(env, monkeypatch):
    env.record(criterion=PENDING, queued=("plan-reconciliation",))
    waits: list = []

    def sleep(_seconds):
        assert not env.closes
        waits.append(1)
        run_close.record_leg_outcome(env.root, RUN, "plan-reconciliation", "ran", "done")

    monkeypatch.setattr(fs.time, "sleep", sleep)
    env.settle()
    assert waits == [1] and len(env.closes) == 1


def test_settle_never_raises(env, monkeypatch):
    env.record(criterion=PENDING)
    monkeypatch.setattr(terminal_commit, "_handler", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert env.settle() == "settle failed: RuntimeError: boom"
