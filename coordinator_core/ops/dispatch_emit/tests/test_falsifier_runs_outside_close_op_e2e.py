"""A falsifier runs outside the close op, its real result decides the stamp, and a pass binds to files.

Drives the registered `dispatch.land_run` and `dispatch.terminal_commit` on a temporary git repo.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.ceremony import close_background
from coordinator_core.ops.dispatch_emit import falsifier_job, land_run, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine
from coordinator_core.ops.dispatch_emit.tests import test_engine_falsifier_at_close_e2e as base
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PY = Path(sys.executable).as_posix()
_WAIT_S = 120.0


@pytest.fixture(autouse=True)
def _environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import claims

    (tmp_path / "outbox").mkdir()
    monkeypatch.setenv("LESSON_PROMOTE_OUTBOX_ROOT", str(tmp_path / "outbox"))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setattr(close_background, "_launch_close_review", lambda ctx: True)
    monkeypatch.setattr(
        claims, "list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([("handoff-claims", "b.md")], [])
    )


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list:
    """Falsifier jobs held for the test; the close job is not launched."""
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(terminal_commit, "_launch_close_job", lambda *a, **k: True)
    return base.hold_falsifier_jobs(monkeypatch)


def _sleeper(seconds: float, code: int) -> str:
    """Sleeps and exits *code* once `scratch/slow` exists; exits 1 at once before that (at record time)."""
    return (
        f"`{_PY} -c \"import pathlib,sys,time; s=pathlib.Path('scratch/slow').exists(); "
        f"time.sleep({seconds} if s else 0); sys.exit({code} if s else 1)\"`"
    )


def _prepared(tmp_path: Path, how: str, *, declared: tuple = ("a.py",), xs: bool = False) -> base._Run:
    run = base._Run(tmp_path, xs=xs)
    base._record_criterion(run.repo, how)
    run.stage(review_code_paths=declared if xs else ())
    for path in declared:
        base.declare_product(run.repo, f"{RECORD_DIR_ROOT}/{run.run_id}/manifest.json", path)
    (run.repo / "scratch" / "slow").write_text("", encoding="utf-8")
    return run


def _run_without_settle(run: base._Run, held: list) -> None:
    """Finish the held job with no `then` step: a stored result on a plan not yet stamped."""
    args = held.pop()
    falsifier_job.amend(record_dir(run.repo, run.run_id), args[4], {"then": None})
    falsifier_job.main(args)


def _close_again(run: base._Run, out: dict) -> dict:
    handler = ipc.get_op_handler("dispatch.terminal_commit")
    reply = handler(
        {"plan_path": driver.ASK_PLAN_REL, "run_id": out["close"]["run_id"], "session_id": driver.SESSION_ID},
        repo_root=run.repo / ".git",
    )
    assert not reply.get("error"), reply
    return reply


def _show(repo: Path, rev: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", rev], cwd=str(repo), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


def _wait_for(probe, what: str) -> None:
    deadline = time.monotonic() + _WAIT_S
    while not probe():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.25)


@pytest.mark.parametrize("seconds,code", [(22, 0), (1, 3)], ids=["slow-pass", "fail"])
def test_the_landing_returns_first_and_the_detached_result_decides_the_stamp(
    tmp_path: Path, seconds: int, code: int
) -> None:
    """Real detached falsifier and close jobs; no call follows the landing."""
    run = _prepared(tmp_path, _sleeper(seconds, code))
    # The detached close job pays its legs only for an onboarded repo.
    (run.repo / "archive").mkdir(exist_ok=True)

    out = run.land("dispatch.land_run")

    base._assert_pending(out)
    job = run.engine_result()
    assert job["state"] == "running", job
    assert not run.implemented()

    _wait_for(lambda: "settled" in run.engine_result(), "the settle step")
    job = run.engine_result()
    assert job["exit_code"] == code, job
    if code:
        assert not run.implemented() and not run.stamped_met(), job
        return
    assert job["elapsed_secs"] > 20, job
    _wait_for(run.implemented, "the plan to be stamped")


def test_a_pass_is_bound_to_the_landed_commit_and_blobs(tmp_path: Path, held: list) -> None:
    run = _prepared(tmp_path, _sleeper(0, 0))
    out = run.land("dispatch.land_run")
    landed = _show(run.repo, "HEAD")

    _run_without_settle(run, held)

    job = run.engine_result()
    assert job["commit"] == landed, job
    assert job["blobs"] == {"a.py": _show(run.repo, f"{landed}:a.py")}, job
    base._assert_pending(out)


def test_a_pass_goes_stale_on_a_declared_path_only(tmp_path: Path, held: list) -> None:
    run = _prepared(tmp_path, _sleeper(0, 0))
    out = run.land("dispatch.land_run")
    _run_without_settle(run, held)
    first = run.engine_result()
    assert first["exit_code"] == 0 and not run.implemented(), first

    (run.repo / "unrelated.txt").write_text("x\n", encoding="utf-8")
    paths = falsifier_job.declared_paths(run.repo, run.run_id, driver.ASK_PLAN_REL)
    assert falsifier_job.stale_reason(run.repo, first, first["how"], paths) is None
    (run.repo / "a.py").write_text("changed\n", encoding="utf-8")

    reply = _close_again(run, out)

    assert "a.py" in json.dumps(reply), reply
    assert run.engine_result()["token"] != first["token"] and len(held) == 1, reply
    assert not run.implemented()


def test_a_close_made_while_the_job_runs_starts_no_second_job(tmp_path: Path, held: list) -> None:
    run = _prepared(tmp_path, _sleeper(0, 0))
    out = run.land("dispatch.land_run")
    token = run.engine_result()["token"]
    run.close_job(out)

    _close_again(run, out)

    assert run.engine_result()["token"] == token and len(held) == 1
    assert not run.implemented()
    base._finish_review_legs(run.repo)
    run.close_job(out)
    base.run_falsifier_jobs(held)
    run.close_job(out)
    assert run.implemented(), run.engine_result()


def test_an_xs_run_whose_test_passes_gets_its_entry_and_ships_its_baton(tmp_path: Path, held: list) -> None:
    run = base._Run(tmp_path, xs=True)
    plan = run.repo / driver.ASK_PLAN_REL
    assert "plan_id:" in plan.read_text(encoding="utf-8")
    baton = run.repo / driver.BATON_REL
    baton.write_text(baton.read_text(encoding="utf-8").replace(driver.PLAN_DLV, driver.ASK_DLV), encoding="utf-8")
    driver._git(run.repo, "commit", "-q", "-m", "claimed baton delivers this run", "--", driver.BATON_REL)
    test_rel = "scratch/test_fix.py"
    (run.repo / test_rel).write_text(
        "import pathlib\n\n\ndef test_fix():\n    assert pathlib.Path('scratch/fixed').exists()\n", encoding="utf-8"
    )
    run.stage(review_code_paths=("a.py",))
    base.declare_product(run.repo, f"{RECORD_DIR_ROOT}/{run.run_id}/manifest.json")
    spine, _ = mint_xs_spine(
        {"intent": "Fix it", "exit_criterion": {"statement": "done"}}, sizing_rel=driver.ASK_SIZING_REL,
        writes=["a.py", test_rel], out_dir=record_dir(run.repo, run.run_id),
    )
    payload = json.loads(re.search(r"record_falsifier '(\{[^']*\"xs_test\"[^']*\})'", spine).group(1))
    payload.pop("run_id")
    payload.update(authored_by="t", expected_when_true="1 passed", how=payload["how"].replace("python3", _PY, 1))
    base._record(run.repo, **payload)
    run.fix()

    out = run.land("dispatch.land_run")
    base._assert_pending(out)
    run.close_job(out)
    base.run_falsifier_jobs(held)
    run.close_job(out)
    # The settle step closes through the op, which pays these two itself and records them as settled.
    legs = run.job_record(out["close"]["run_id"])["settled"]

    assert legs["completion-entry"]["status"] == "ran", (legs, run.engine_result())
    assert (run.repo / legs["completion-entry"]["detail"].removeprefix("entry ")).is_file(), legs
    assert legs["baton-ship"]["status"] == "ran", (legs, run.engine_result())


def test_a_run_that_declares_its_own_plan_is_not_made_stale_by_its_stamp(tmp_path: Path, held: list) -> None:
    run = _prepared(tmp_path, _sleeper(0, 0))
    manifest = run.repo / RECORD_DIR_ROOT / run.run_id / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["review_declared_paths"] = ["a.py", driver.ASK_PLAN_REL]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    out = run.land("dispatch.land_run")
    run.close_job(out)

    base.run_falsifier_jobs(held)
    run.close_job(out)

    job = run.engine_result()
    assert run.implemented(), job
    paths = falsifier_job.declared_paths(run.repo, run.run_id, driver.ASK_PLAN_REL)
    assert falsifier_job.stale_reason(run.repo, job, job["how"], paths) is None


def test_a_halted_run_landed_on_wired_proof_is_stamped_after_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_halted_run_landed_met_by_wired_close as wired

    monkeypatch.setattr(wired.op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(wired.requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)
    held = base.hold_falsifier_jobs(monkeypatch)
    root = tmp_path / "repo"
    sha = wired._repo(root, "land the run")
    wired._rejudge(root)
    wired._land(root, sha)
    assert wired._job(root)["inputs"]["engine_run"]["pending"] is True
    assert "review_stamp:" not in (root / wired._PLAN).read_text(encoding="utf-8")
    wired._run_legs(root)

    base.run_falsifier_jobs(held)
    wired._run_legs(root)

    assert wired._job(root)["inputs"]["engine_run"]["status"] == "pass", wired._job(root)
    assert "status: implemented" in (root / wired._PLAN).read_text(encoding="utf-8"), wired._job(root)["legs"]


@pytest.mark.deliberate_wall_clock(reason="the falsifier sleeps for a minute; the close must not wait for it")
def test_a_close_with_a_slow_falsifier_costs_no_more_than_one_with_none(tmp_path: Path, held: list) -> None:
    def close_seconds(name: str, slow: bool) -> float:
        parent = tmp_path / name
        parent.mkdir()
        (parent / "outbox").mkdir()
        run = base._Run(parent)
        if slow:
            base._record_criterion(run.repo, _sleeper(60, 0))
            (run.repo / "scratch" / "slow").write_text("", encoding="utf-8")
        run.stage()
        out = run.land("dispatch.land_run")
        run.close_job(out)
        began = time.monotonic()
        _close_again(run, out)
        return time.monotonic() - began

    without = close_seconds("none", False)
    slow = close_seconds("slow", True)

    assert slow - without <= 0.1, (without, slow)
