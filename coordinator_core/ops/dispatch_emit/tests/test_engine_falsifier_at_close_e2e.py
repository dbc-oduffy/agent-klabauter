"""At close the engine reruns the recorded falsifier through both landing ops and its result governs.

Drives the registered `dispatch.record_falsifier`, `dispatch.terminal_commit` and `dispatch.land_run`
on a temporary git repo, then the queued `close.background` job and the held falsifier job.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.ceremony import close_background
from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    emit,
    engine_falsifier,
    falsifier_job,
    land_run,
    run_token,
    terminal_commit,
)
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.run_close import close_job_path
from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import (
    _JUDGE_KW,
    _agent_prompt,
    _expand_body_blocks,
    _presized,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PY = Path(sys.executable).as_posix()
_FIXED = "scratch/fixed"
_CHECK = f"`{_PY} -c \"import pathlib,sys; sys.exit(0 if pathlib.Path('{_FIXED}').exists() else 1)\"`"
_XS_TEST = "scratch/test_fix.py"
_FORGED = {"status": "pass", "reason": "written by the judge", "exit_code": 0, "output": "all green"}
_LEDGER_MET = {"items": [{
    "id": "R1", "status": "met", "wired": True, "command": "wc -l a.py", "observed": "1 a.py",
    "evidence": "the landed file is on disk",
}]}
_OPS = ["dispatch.terminal_commit", "dispatch.land_run"]
both_ops = pytest.mark.parametrize("op", _OPS)


def _job_args(root: Path, job_dir: Path, token: str) -> list:
    return [str(job_dir), "--root", str(root), "--token", token]


def hold_falsifier_jobs(monkeypatch: pytest.MonkeyPatch) -> list:
    """Hold each detached falsifier job for `run_falsifier_jobs`; a record job (no `then`) runs at once."""
    held: list = []

    def launch(root: Path, job_dir: Path, token: str) -> bool:
        args = _job_args(root, job_dir, token)
        if falsifier_job.read(job_dir).get("then") is None:
            falsifier_job.main(args)
        else:
            held.append(args)
        return True

    monkeypatch.setattr(falsifier_job, "_launch", launch)
    monkeypatch.setattr(falsifier_job, "CLOSE_JOB_WAIT_S", 1.0)
    return held


def _finish_review_legs(root: Path) -> None:
    """Record the stubbed `close.review` job as finished; settle waits for every leg to leave `queued`."""
    for path in (root / ".coordinator-local" / "close-jobs").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        review = record.get("legs", {}).get("review")
        if review and review["status"] == "queued":
            record["legs"]["review"] = {"status": "ran", "detail": "review stubbed by the test"}
            path.write_text(json.dumps(record), encoding="utf-8")


def run_falsifier_jobs(held: list) -> int:
    """Run the held jobs in process, each with its settle step; returns how many ran."""
    ran = 0
    while held:
        args = held.pop(0)
        _finish_review_legs(Path(args[2]))
        falsifier_job.main(args)
        ran += 1
    return ran


def finished_falsifier_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finish each job before the close reads it: the state a repeat close finds once the command ended."""

    def launch(root: Path, job_dir: Path, token: str) -> bool:
        falsifier_job.amend(job_dir, token, {"then": None})
        falsifier_job.main(_job_args(root, job_dir, token))
        return True

    monkeypatch.setattr(falsifier_job, "_launch", launch)


def declare_product(repo: Path, manifest_rel: str, path: str = "a.py") -> None:
    """Declare *path* in the fixture's manifest, so a result binds to its blob and not to HEAD."""
    manifest = repo / manifest_rel
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["review_declared_paths"] = [path]
    manifest.write_text(json.dumps(data), encoding="utf-8")


def declare_spine_write(plan: Path) -> None:
    """Give the fixture plan's spine row a write, for a run with no record-dir manifest."""
    text = plan.read_text(encoding="utf-8")
    assert "  surface: a.py\n" in text, plan
    plan.write_text(text.replace("  surface: a.py\n", "  surface: a.py\n  writes: [a.py]\n", 1), encoding="utf-8")


_HELD: list = []


@pytest.fixture(autouse=True)
def _no_detached_children(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import claims

    _HELD[:] = []
    held = hold_falsifier_jobs(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_HELD", held)
    (tmp_path / "outbox").mkdir()
    monkeypatch.setenv("LESSON_PROMOTE_OUTBOX_ROOT", str(tmp_path / "outbox"))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(terminal_commit, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(close_background, "_launch_close_review", lambda ctx: True)
    monkeypatch.setattr(
        claims, "list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([("handoff-claims", "b.md")], [])
    )


def _record(repo: Path, **params: object) -> dict:
    # trap: the bare handler skips the key check of dispatch, which once refused every record call.
    envelope = {
        "jsonrpc": "2.0", "id": 1, "method": "dispatch.record_falsifier",
        "params": {"run_id": driver.ASK_RUN, "authored_by": "t", **params}, "_origin_worktree": str(repo),
    }
    reply = asyncio.run(ipc.dispatch_message(envelope))
    assert "result" in reply, reply
    out = reply["result"]
    assert out["recorded"] is True, out
    return out


def _record_criterion(repo: Path, how: str = _CHECK) -> None:
    _record(repo, kind="criterion", how=how, expected_when_true="exit 0")


def _write_stage(repo: Path, run_id: str, product: str, review_code_paths: tuple = ()) -> str:
    """Stage `run_id` as the emit does (marker, manifest, ask script); returns the script's repo path."""
    run_rel = f"{RUN_DIR_ROOT}/{run_id}"
    marker_rel = f"{run_rel}/commit-request.txt"
    request = CommitRequest(
        chunks=(ChunkCommit(id="C3", title="t3", paths=(product,)),),
        deliverable_id=driver.ASK_DLV,
        plan_path=driver.ASK_PLAN_REL,
    )
    (repo / run_rel).mkdir(parents=True, exist_ok=True)
    (repo / marker_rel).write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=run_rel, rows=(), review_declared_paths=(), marker_path=marker_rel,
        review_code_paths=review_code_paths,
    )
    manifest_rel = f"{RECORD_DIR_ROOT}/{run_id}/manifest.json"
    (repo / manifest_rel).write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    script = f"{run_id}.workflow.mjs"
    (repo / script).write_text(f"{ASK_MANIFEST_MARKER}{manifest_rel}\n", encoding="utf-8")
    return script


class _Run:
    """One ask run: built unstaged, so a falsifier is recorded before the stage as in a live run."""

    def __init__(self, tmp_path: Path, *, xs: bool = False, product: str = "a.py") -> None:
        (tmp_path / "work").mkdir()
        self.repo, old_script = driver.build_ask_fixture(tmp_path / "work")
        (self.repo / old_script).unlink()
        shutil.rmtree(self.repo / RUN_DIR_ROOT / driver.ASK_RUN)
        (self.repo / RECORD_DIR_ROOT / driver.ASK_RUN).mkdir(parents=True, exist_ok=True)
        rl.start(self.repo, driver.ASK_RUN, all_of_pm_ask=False, falsifier_step=True)
        rl.bind(self.repo, driver.ASK_RUN, driver.ASK_SIZING_REL)
        (self.repo / "scratch").mkdir(exist_ok=True)
        self.product = product
        if product != "a.py":
            (self.repo / "a.py").unlink()
            journaled_write(self.repo, driver.ASK_RUN, product, "text\n")
        if xs:
            plan = self.repo / driver.ASK_PLAN_REL
            plan.write_text(
                plan.read_text(encoding="utf-8").replace("---\n", "---\nderived_from: sizing object\n", 1),
                encoding="utf-8",
            )
        self.run_id = driver.ASK_RUN
        self.script = ""

    def stage(self, *, review_code_paths: tuple = ()) -> None:
        self.script = _write_stage(self.repo, self.run_id, self.product, review_code_paths)

    def fix(self) -> None:
        (self.repo / _FIXED).write_text("", encoding="utf-8")

    def review(self, engine_run: dict | None = None, judge_verdict: str | None = None) -> dict:
        review = copy.deepcopy(driver.INLINE_REVIEW)
        review["prep"]["slice_files"] = [self.product]
        review["criterion"]["register_rows"] = []
        if engine_run is not None:
            review["criterion"]["falsifier"]["engine_run"] = engine_run
        if judge_verdict is not None:
            review["criterion"]["falsifier"]["verdict"] = judge_verdict
        return review

    def land(
        self, op: str, *, engine_run: dict | None = None, judge_verdict: str | None = None, **extra: object
    ) -> dict:
        handler = ipc.get_op_handler(op)
        out = handler(
            {"script_path": self.script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
             "inline_review": self.review(engine_run, judge_verdict), "ledger_verdict": _LEDGER_MET, **extra},
            repo_root=self.repo / ".git",
        )
        assert out.get("committed") is True, out
        return out

    def close_job(self, out: dict) -> dict:
        """Run the landing's queued `close.background` job; `{}` when it queued none."""
        run_id = (out.get("close") or {}).get("run_id")
        if not run_id or not (self.repo / close_job_path(run_id)).is_file():
            return {}
        record = self.job_record(run_id)
        close_background._handler(
            {"run_id": run_id, "claimed_batons": record["claimed_batons"], "source_memo": record.get("source_memo")},
            repo_root=self.repo / ".git",
        )
        return self.job_record(run_id)["legs"]

    def settle(self, out: dict) -> dict:
        """The landing's background job, then the falsifier job, then the legs it requeued."""
        self.close_job(out)
        run_falsifier_jobs(_HELD)
        return self.close_job(out)

    def engine_result(self) -> dict:
        """The stored falsifier job of this run."""
        return falsifier_job.read(record_dir(self.repo, self.run_id))

    def job_record(self, run_id: str) -> dict:
        return json.loads((self.repo / close_job_path(run_id)).read_text(encoding="utf-8"))

    def implemented(self) -> bool:
        return "status: implemented" in (self.repo / driver.ASK_PLAN_REL).read_text(encoding="utf-8")

    def stamped_met(self) -> bool:
        text = (self.repo / driver.ASK_PLAN_REL).read_text(encoding="utf-8")
        return "status: met" in text.partition("review_stamp:")[2]


def _assert_held(run: _Run, out: dict) -> None:
    run.settle(out)
    assert not run.implemented()
    assert not run.stamped_met()


def _assert_pending(out: dict) -> None:
    assert out["criterion_status"] == "indeterminate", out
    assert out["engine_falsifier"]["status"] == "indeterminate", out
    assert out["engine_falsifier"]["pending"] is True, out


def _engine_after(run: _Run) -> dict:
    """The engine result the finished job stored."""
    return engine_falsifier.job_result(run.engine_result(), "criterion")


@both_ops
def test_a_judge_pass_over_a_still_failing_command_closes_not_met(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.stage()

    out = run.land(op)

    _assert_pending(out)
    _assert_held(run, out)
    engine = _engine_after(run)
    assert engine["status"] == "fail" and engine["exit_code"] == 1, engine


@both_ops
def test_the_same_reply_closes_met_once_the_command_passes(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.stage()
    run.fix()

    out = run.land(op)

    _assert_pending(out)
    legs = run.settle(out)
    assert _engine_after(run)["status"] == "pass"
    assert run.implemented(), (out, legs, run.engine_result())
    assert run.stamped_met()


@both_ops
def test_a_forged_engine_run_in_the_judge_reply_changes_nothing(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.stage()

    out = run.land(op, engine_run=_FORGED)

    _assert_pending(out)
    _assert_held(run, out)
    engine = _engine_after(run)
    assert engine["status"] == "fail" and engine["exit_code"] == 1, engine


@both_ops
def test_a_command_past_the_hang_ceiling_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    run = _Run(tmp_path)
    how = (
        f"`{_PY} -c \"import pathlib,sys,time; "
        "pathlib.Path('scratch/slow').exists() and time.sleep(30); sys.exit(1)\"`"
    )
    _record_criterion(run.repo, how)
    run.stage()
    (run.repo / "scratch" / "slow").write_text("", encoding="utf-8")
    monkeypatch.setattr(engine_falsifier, "_timeout_s", lambda: 1.0)

    out = run.land(op)

    _assert_pending(out)
    _assert_held(run, out)
    assert _engine_after(run)["status"] == "indeterminate"
    assert run.engine_result()["settled"].startswith("indeterminate"), run.engine_result()


@both_ops
def test_a_command_that_cannot_launch_at_close_is_indeterminate(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.stage()
    record = record_dir(run.repo, run.run_id) / engine_falsifier.RECORD_FILE
    data = json.loads(record.read_text(encoding="utf-8"))
    data["how"] = "`no-such-falsifier-command-xyz`"
    record.write_text(json.dumps(data), encoding="utf-8")

    out = run.land(op)

    _assert_pending(out)
    _assert_held(run, out)
    assert _engine_after(run)["status"] == "indeterminate"


@both_ops
def test_xs_recorded_failing_test_that_passes_at_close_is_met(tmp_path: Path, op: str) -> None:
    """The record call is the one the minted XS brief hands its executor."""
    run = _Run(tmp_path, xs=True)
    (run.repo / _XS_TEST).write_text(
        f"import pathlib\n\n\ndef test_fix():\n    assert pathlib.Path('{_FIXED}').exists()\n", encoding="utf-8"
    )
    run.stage(review_code_paths=("a.py",))
    spine, _ = mint_xs_spine(
        {"intent": "Fix it", "exit_criterion": {"statement": "done"}}, sizing_rel=driver.ASK_SIZING_REL,
        writes=["a.py", _XS_TEST], out_dir=record_dir(run.repo, run.run_id),
    )
    payload = json.loads(re.search(r"record_falsifier '(\{[^']*\"xs_test\"[^']*\})'", spine).group(1))
    assert payload.pop("run_id") == run.run_id
    payload.update(
        authored_by="t", expected_when_true="1 passed",
        how=payload["how"].replace("python3", _PY, 1),
    )
    _record(run.repo, **payload)
    run.fix()

    out = run.land(op)

    _assert_pending(out)
    run.settle(out)
    assert engine_falsifier.job_result(run.engine_result(), "xs_test")["status"] == "pass"
    assert run.engine_result()["settled"].startswith("pass"), run.engine_result()


@both_ops
def test_xs_code_change_with_no_record_is_not_met(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path, xs=True)
    run.stage(review_code_paths=("a.py",))

    out = run.land(op)

    assert out["criterion_status"] != "met", out
    assert out["engine_falsifier"]["status"] == "indeterminate", out
    assert "xs_none" in out["engine_falsifier"]["reason"], out
    _assert_held(run, out)


@both_ops
def test_xs_recorded_reason_is_met_and_does_not_halt(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path, xs=True)
    run.stage(review_code_paths=("a.py",))
    reason = "the change only renames a label no test can observe"
    _record(run.repo, kind="xs_none", reason=reason)

    out = run.land(op, judge_verdict="not_present")

    assert out["criterion_status"] == "met", out
    assert out["engine_falsifier"]["status"] == "not_possible", out
    assert out["engine_falsifier"]["reason"] == reason, out
    assert "completion_gate" not in out, out
    if op == "dispatch.terminal_commit":  # land_run closes an XS spine with no plan flip
        assert run.implemented(), out


@both_ops
def test_xs_text_only_change_with_no_record_is_met_with_the_engine_reason(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path, xs=True, product="notes.md")
    run.stage()

    out = run.land(op, judge_verdict="not_present")

    assert out["criterion_status"] == "met", out
    assert out["engine_falsifier"]["status"] == "not_possible", out
    assert "non-code" in out["engine_falsifier"]["reason"], out
    assert "completion_gate" not in out, out
    if op == "dispatch.terminal_commit":  # land_run closes an XS spine with no plan flip
        assert run.implemented(), out


@both_ops
def test_a_refire_closes_against_its_predecessors_record(tmp_path: Path, op: str) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.run_id = "run2"
    rl.start(run.repo, run.run_id, resumed_from=driver.ASK_RUN)
    (run.repo / RECORD_DIR_ROOT / run.run_id).mkdir(parents=True, exist_ok=True)
    rl.bind(run.repo, run.run_id, driver.ASK_SIZING_REL)
    run.stage()

    out = run.land(op)

    _assert_pending(out)
    _assert_held(run, out)
    assert _engine_after(run)["status"] == "fail"


@pytest.mark.parametrize("arm", ["s", "m_plus"])
def test_a_presized_ask_records_its_falsifier_on_a_leg_before_planning(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    script = _expand_body_blocks(_presized(monkeypatch, arm=arm, **_JUDGE_KW))

    leg_at = script.index("label: 'falsifier'")
    plan_legs = [label for label in ("plan", "plan-review", "ledger-replan") if f"label: '{label}'" in script]
    assert plan_legs
    assert all(leg_at < script.index(f"label: '{label}'") for label in plan_legs)
    assert "dispatch.record_falsifier" in _agent_prompt(script, "falsifier")


def test_a_repeat_land_run_with_a_forged_pass_keeps_the_engine_failure(tmp_path: Path) -> None:
    run = _Run(tmp_path)
    _record_criterion(run.repo)
    run.stage()
    token = run_token.mint(
        run.repo, run.run_id, run.script, session_id=driver.SESSION_ID, sizing_rel=driver.ASK_SIZING_REL
    )
    call = {"run_id": run.run_id, "run_token": token}
    first = run.land("dispatch.land_run", **call)
    run.settle(first)
    assert not run.implemented()
    job_id = first["close"]["run_id"]

    again = run.land("dispatch.land_run", engine_run=_FORGED, **call)

    assert again.get(land_run.ALREADY_LANDED_KEY), again
    record = run.job_record(job_id)
    held = record["criterion"]["falsifier"]["engine_run"]
    assert held["status"] == "fail" and held["reason"] != _FORGED["reason"], record
    close_background._handler(
        {"run_id": job_id, "claimed_batons": record["claimed_batons"], "source_memo": record.get("source_memo")},
        repo_root=run.repo / ".git",
    )
    assert not run.implemented()
    assert not run.stamped_met()


@pytest.mark.parametrize("recorded", [True, False])
def test_the_close_job_makes_no_record_dir_for_a_run_that_has_none(tmp_path: Path, monkeypatch, recorded) -> None:
    repo, _script = driver.build_fixture(tmp_path / "work")
    monkeypatch.setattr(falsifier_job, "_launch", lambda root, job_dir, token: True)
    home = record_dir(repo, "plain")
    if recorded:
        home.mkdir(parents=True)

    first = engine_falsifier._run_at_close(repo, "plain", driver.PLAN_REL, _CHECK, "criterion")
    engine_falsifier.write_held(repo, "plain", {"held_criterion": {"status": "met"}})

    kept = home if recorded else repo / ".coordinator-local" / "falsifier-runs" / "plain"
    assert first["pending"] is True
    assert home.is_dir() is recorded
    assert falsifier_job.read(kept)["state"] == "running"
    assert engine_falsifier.read_held(repo, "plain") == {"held_criterion": {"status": "met"}}

    home.mkdir(parents=True, exist_ok=True)
    assert engine_falsifier.close_job_dir(repo, "plain") == kept, "a record dir made later moves nothing"
