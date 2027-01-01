"""dispatch.record_halted_run_landed on a run whose plan still has unlanded rows hands them to the close job as ``incomplete``, so the sizing stays live and the rows stay open."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RID = "warp-2026-12-17-partial-9e8a32-20261217T000000-abcdef"
UUID = "123e4567-e89b-12d3-a456-426614174000"
PLAN = "docs/plans/p.md"
SIZING = "state/sizings/s.yaml"
SIZING_TEXT = "status: sized\nplan: docs/plans/p.md\n"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(repo), check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _plan_text(dispositions: dict) -> str:
    rows = "".join(
        f"- id: {rid}\n  title: row {rid}\n  writes:\n    - src/{rid.lower()}.py\n  disposition: {disp}\n"
        for rid, disp in dispositions.items()
    )
    return (
        f"---\ntitle: p\nplan_id: pln-p\nsizing_object: {SIZING}\n---\n\n# p\n\n## Tasks\n\n"
        f"```yaml plan-tasks\n{rows}```\n"
    )


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)


def _land(tmp_path: Path, landed: list, dispositions: dict | None = None) -> tuple[dict, dict]:
    """Halt a run whose 3-row plan is open, commit the *landed* rows' files, record the landing; return (reply, close-job record)."""
    dispositions = dispositions or {"C1": "open", "C2": "open", "C3": "open"}
    _git(tmp_path, "init", "-q")
    (tmp_path / "one").write_text("one", encoding="utf-8")
    for rel, text in ((PLAN, _plan_text(dispositions)), (SIZING, SIZING_TEXT)):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    d = tmp_path / "state" / "warp" / RID
    d.mkdir(parents=True)
    (d / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "x", "sizing_rel": SIZING, "plan": PLAN}), encoding="utf-8",
    )
    _git(tmp_path, "add", "--", "one", PLAN, SIZING)
    _git(tmp_path, "commit", "-q", "-m", "base")
    for rid in landed:
        (tmp_path / "src").mkdir(exist_ok=True)
        (tmp_path / "src" / f"{rid.lower()}.py").write_text("x = 1\n", encoding="utf-8")
        _git(tmp_path, "add", "--", f"src/{rid.lower()}.py")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "hand land")
    sha = _git(tmp_path, "rev-parse", "HEAD")
    out = op._handler({"run_id": RID, "sha": sha, "session_id": UUID}, tmp_path)
    assert out["ok"] is True and out["written"] is True, out
    job = json.loads((tmp_path / run_close.close_job_path(RID)).read_text(encoding="utf-8"))
    return out, job


def test_one_row_hand_landed_hands_the_other_two_to_the_close_job_as_incomplete(tmp_path):
    out, job = _land(tmp_path, ["C2"])
    assert "sizing-ship" in out["close"]["queued"], out
    assert job["inputs"]["incomplete"] == ["C1", "C3"], job
    assert (tmp_path / SIZING).read_text(encoding="utf-8") == SIZING_TEXT
    assert _plan_text({"C1": "open", "C2": "open", "C3": "open"}) == (tmp_path / PLAN).read_text(encoding="utf-8")


def test_sizing_ship_leg_leaves_the_sizing_live_on_that_job(tmp_path):
    from coordinator_core.ops.ceremony import close_background as cb

    _, job = _land(tmp_path, ["C2"])
    ctx = cb.JobContext(
        root=tmp_path, common_dir=tmp_path / ".git", run_id=RID, claimed_batons=(), source_memo=None,
        terminal_sha=job["terminal_sha"], record=job,
    )
    assert cb._inputs(ctx).get("incomplete") == ["C1", "C3"]
    assert cb._sizing_unshipped(ctx) is False
    assert (tmp_path / SIZING).read_text(encoding="utf-8") == SIZING_TEXT


def test_every_row_landed_still_queues_the_close_with_no_incomplete_input(tmp_path):
    _, job = _land(tmp_path, ["C1", "C2", "C3"])
    assert "incomplete" not in job["inputs"], job


def test_a_row_already_coded_in_the_plan_is_not_incomplete(tmp_path):
    _, job = _land(tmp_path, ["C2"], {"C1": "coded", "C2": "open", "C3": "open"})
    assert job["inputs"]["incomplete"] == ["C3"], job


@pytest.mark.parametrize("tests_status, incomplete", [("pass", []), ("fail", ["C1"])])
def test_a_partly_changed_row_the_run_finished_is_not_incomplete(tmp_path, tests_status, incomplete):
    """One of two declared writes changed: the run's met, passing outcome credits the row; failed tests do not."""
    _git(tmp_path, "init", "-q")
    plan = _plan_text({"C1": "open"}).replace("    - src/c1.py\n", "    - src/c1.py\n    - src/keep.py\n")
    record = f"state/warp/{RID}"
    review = {"criterion": {"status": "met"}, "tests": {"status": tests_status}}
    for rel, text in (
        (PLAN, plan), ("src/c1.py", "base\n"), ("src/keep.py", "base\n"),
        (f"{record}/manifest.json", json.dumps({"rows": [{"id": "C1"}]})),
        (f"{record}/run-outcome.json", json.dumps({"inline_review": review})),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "--", PLAN, "src", record)
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "src/c1.py").write_text("landed\n", encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "hand land")
    sha = _git(tmp_path, "rev-parse", "HEAD")

    evidence = op._close_inputs(tmp_path, PLAN, sha, [sha], RID)

    assert evidence.get("incomplete", []) == incomplete, evidence
