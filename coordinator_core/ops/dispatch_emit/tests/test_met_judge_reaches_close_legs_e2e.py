"""A met judge reaches every close leg of the terminal commit only over a falsifier the engine ran to a pass.

The judge result goes through the engine's verdict rules, lands in `inline_review.criterion` the way
the run record carries it, and drives `dispatch.land_run` over the full-path fixture and then its close job: the
review stamp mints, the plan is stamped implemented, the completion entry is written and the baton
ships, with no re-judge record. The legs are read from the close-job record, not the landing reply. The same run with a falsifier `fail` closes none of them.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys

import pytest

from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.ceremony import close_background
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.emit import _JUDGE_VERDICT_RULES_JS
from coordinator_core.ops.dispatch_emit.run_close import close_job_path
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _falsifier_already_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    # Imported here: that module imports this one's `_run_close_job` users.
    from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import finished_falsifier_jobs

    finished_falsifier_jobs(monkeypatch)



def _judged(falsifier_verdict: str) -> dict:
    """The d50b82 judge shape, run through the engine's post-hoc verdict rules."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    verdict = {
        "status": "met",
        "differs_from_baseline": True,
        "observed": [
            {"kind": "command", "ref": "py -m pytest", "result": "3 passed"},
            {"kind": "file", "ref": "a.py", "result": "exists"},
        ],
        "clauses": [{"clause": "a.py exists", "status": "met", "observed_ref": "a.py"}],
        "falsifier": {
            "present": True, "ran": True, "verdict": falsifier_verdict,
            "output_anchor": "AttributeError: ROADMAP_NEXT_ACTION_JS",
        },
    }
    script = f"const log = () => {{}}; console.log(JSON.stringify({_JUDGE_VERDICT_RULES_JS}({json.dumps(verdict)})));"
    out = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


def _review(judged: dict) -> dict:
    review = copy.deepcopy(driver.INLINE_REVIEW)
    review["criterion"] = {
        **review["criterion"],
        **judged,
        "register_rows": judged.get("register_rows", []),
    }
    return review


def _record_how(repo, how: str) -> None:
    """Name *how* as the plan's falsifier and commit it, as a plan leg would.

    The spine row declares its write, so the result binds to that blob and not to HEAD."""
    plan = repo / driver.PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("  surface: a.py\n", "  surface: a.py\n  writes: [a.py]\n", 1).replace(
            "  text: a.py exists\n", f"  text: a.py exists\n  falsifier:\n    how: '`{how}`'\n", 1
        ),
        encoding="utf-8",
    )
    driver._git(repo, "commit", "-q", "-m", "falsifier", "--", driver.PLAN_REL)


_PASSES = f"{Path(sys.executable).as_posix()} -c pass"


def _run(tmp_path, monkeypatch, judged: dict, how: str = _PASSES):
    from coordinator_core.session import claims

    repo, script = driver.build_fixture(tmp_path / "work")
    _record_how(repo, how)
    outbox = tmp_path / "lessons-outbox"
    outbox.mkdir()
    monkeypatch.setenv("LESSON_PROMOTE_OUTBOX_ROOT", str(outbox))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    monkeypatch.setattr(
        claims, "list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([("handoff-claims", "b.md")], [])
    )
    monkeypatch.setattr(close_background, "_launch_close_review", lambda ctx: True)
    out = land_run._handler(
        {"script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
         "inline_review": _review(judged)},
        repo_root=repo / ".git",
    )
    assert out.get("committed") is True, out
    return repo, out, _run_close_job(repo, out)


def _run_close_job(repo, out) -> dict:
    """Run the landing's close job in-process and return its recorded leg statuses."""
    run_id = out["close"]["run_id"]
    record = json.loads((repo / close_job_path(run_id)).read_text(encoding="utf-8"))
    close_background._handler(
        {"run_id": run_id, "claimed_batons": record["claimed_batons"], "source_memo": record.get("source_memo")},
        repo_root=repo / ".git",
    )
    settled = json.loads((repo / close_job_path(run_id)).read_text(encoding="utf-8"))
    return {leg: (r["status"], r["detail"]) for leg, r in settled["legs"].items()}


@pytest.mark.parametrize("derive", [False, True])
def test_indeterminate_with_a_met_ledger_lands_work_but_leaves_the_gate_open(tmp_path, monkeypatch, derive, capsys):
    judged = _judged("fail")
    assert judged["status"] == "indeterminate"
    if derive:
        judged = _judged("pass")
        judged["clauses"] = []
        review = _review

        def with_empty_clauses(result):
            doc = review(result)
            doc["criterion"]["clauses"] = result["clauses"]
            return doc

        monkeypatch.setitem(globals(), "_review", with_empty_clauses)
    run_job = _run_close_job

    def with_ledger(repo, out):
        path = repo / close_job_path(out["close"]["run_id"])
        job = json.loads(path.read_text(encoding="utf-8"))
        job.setdefault("inputs", {})["ledger_met"] = "ledger-met: R1"
        path.write_text(json.dumps(job), encoding="utf-8")
        return run_job(repo, out)

    monkeypatch.setitem(globals(), "_run_close_job", with_ledger)
    repo, out, legs = _run(tmp_path, monkeypatch, judged)
    assert out["committed"] and out["criterion_status"] == "indeterminate"
    plan = (repo / driver.PLAN_REL).read_text(encoding="utf-8")
    assert "status: implemented" not in plan and "exit_criterion_met:" not in plan
    assert "status: indeterminate" in plan.partition("review_stamp:")[2]
    for leg in ("plan-reconciliation", "baton-ship", "completion-entry"):
        assert legs[leg][0] == "failed" and "indeterminate" in legs[leg][1]
    assert "--rejudge" in legs["completion-entry"][1]

    from coordinator_core.ops import plan_status_transition

    assert plan_status_transition.stamp_implemented(
        str(repo / driver.PLAN_REL), no_commit=True, ledger_met="ledger-met: R1",
        falsifier_verdict="pass", falsifier_output="ledger-met: R1", prose="ledger",
        cascade=False,
    ) != 0
    assert "review_stamp criterion is indeterminate" in capsys.readouterr().err
    assert (repo / driver.PLAN_REL).read_text(encoding="utf-8") == plan


def _rejudge_files(repo) -> list:
    return [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts and "rejudge" in p.name]


@pytest.fixture(autouse=True)
def _work_dir(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()


def test_a_met_over_a_falsifier_the_engine_cannot_run_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, out, _legs = _run(tmp_path, monkeypatch, _judged("error"), how="no-such-falsifier-command-xyz")

    assert out["criterion_status"] == "indeterminate", out
    assert out["engine_falsifier"]["status"] == "indeterminate", out
    text = (repo / driver.PLAN_REL).read_text(encoding="utf-8")
    assert "status: implemented" not in text
    assert "status: met" not in text.partition("review_stamp:")[2]


def test_a_met_the_engine_runs_to_a_pass_closes_every_leg_in_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    judged = _judged("error")
    assert judged["status"] == "met" and judged["reason"].startswith("met; recorded falsifier did not run")

    repo, out, legs = _run(tmp_path, monkeypatch, judged)

    assert out["criterion_status"] == "met", out
    assert legs["review-stamp"][0] == "ran", legs
    assert legs["plan-reconciliation"][0] != "failed", legs
    assert legs["completion-entry"][0] == "ran", legs
    assert legs["baton-ship"][0] == "ran", legs
    assert legs["close-commit"][0] == "ran", legs
    text = (repo / driver.PLAN_REL).read_text(encoding="utf-8")
    assert "status: implemented" in text and "review_stamp:" in text
    assert "status: met" in text.split("review_stamp:", 1)[1]
    assert legs["baton-ship"][1].startswith("shipped at "), legs
    assert _rejudge_files(repo) == []


def test_the_same_run_with_a_falsifier_fail_closes_none_of_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    judged = _judged("fail")
    assert judged["status"] == "indeterminate"

    repo, out, _legs = _run(tmp_path, monkeypatch, judged)

    assert out.get("criterion_status") != "met", out
    stamp = (repo / driver.PLAN_REL).read_text(encoding="utf-8").partition("review_stamp:")[2]
    assert "status: met" not in stamp
    assert "status: implemented" not in (repo / driver.PLAN_REL).read_text(encoding="utf-8")
    assert _rejudge_files(repo) == []


def test_withheld_work_lands_without_certifying_the_whole_plan(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_withheld_clauses_do_not_halt_criterion import (
        _PLAN_TEXT, _WITHHELD, _not_met, _rules,
    )

    held = "- id: C12" + _PLAN_TEXT.split("- id: C12", 1)[1].split("```", 1)[0]
    anchor = "  deferred: false\n"
    monkeypatch.setattr(driver, "_PLAN", driver._PLAN.replace(anchor, anchor + held, 1))
    judged = _rules(_not_met(
        falsifier={"verdict": "pass", "output_anchor": "a.py exists"}, differs_from_baseline=True,
    ), ["C12"])
    assert judged["status"] == "met" and judged["withheld_clauses"] == _WITHHELD

    repo, out, legs = _run(tmp_path, monkeypatch, judged)
    job = repo / close_job_path(out["close"]["run_id"])
    assert json.loads(job.read_text(encoding="utf-8"))["criterion"]["withheld_clauses"] == _WITHHELD
    plan = (repo / driver.PLAN_REL).read_text(encoding="utf-8")
    assert "status: executing" in plan
    assert "disposition: coded" in plan.split("- id: C3", 1)[1].split("- id: C12", 1)[0]
    assert "disposition: open" in plan.split("- id: C12", 1)[1]
    assert "status: met" not in plan.partition("review_stamp:")[2]
    assert legs["close-commit"][0] == "ran"
    for leg in ("review-stamp", "plan-reconciliation", "completion-entry", "baton-ship"):
        status, detail = legs[leg]
        assert status == "queued" and "callers switched" in detail and "C12" in detail
