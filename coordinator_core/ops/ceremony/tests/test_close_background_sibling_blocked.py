"""The plan-reconciliation leg names the sibling run a still-open spine row waits on, and the refire call."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register, review_stamp
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony.tests.test_close_background_land_run_legs import (
    BATON,
    LAND_LEGS,
    PLAN,
    RUN,
    SIZING,
    _at_head,
    _build,
    _commit,
    _fake_mint,
    _flip_ctx,
    _git,
    _job,
    _record,
    _write,
)
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.win_portability import no_console_creationflags

# Tiering follows the imported land_run_legs helpers, which drive real git.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENTRY = {
    "row": "C2",
    "run_id": "sib-0772b0",
    "label": "module-axis",
    "status": "running",
    "plan": "docs/plans/other.md",
    "via": "depends_on_plan",
    "refire": 'Workflow({name: "w", args: {sizing: "s.yaml"}})',
}


def _detail(tmp_path, **record) -> str:
    root = tmp_path / "repo"
    sha = _build(root, spine=True)
    _fake_mint(root / PLAN, root)
    result = cb._plan_flip(_flip_ctx(root, sha, **record))
    assert result.status == "failed" and "spine row(s) still open" in result.detail
    return result.detail


def test_open_row_with_a_sibling_entry_names_the_run_status_and_refire(tmp_path: Path) -> None:
    detail = _detail(tmp_path, inputs={"sibling_blocked": [ENTRY]})
    assert f"C2 (waits on sibling run sib-0772b0, running; after it lands: {ENTRY['refire']})" in detail


def test_text_is_bare_without_the_key(tmp_path: Path) -> None:
    detail = _detail(tmp_path)
    assert "waits on sibling" not in detail
    assert detail.endswith("C2") or ", C2" in detail or "open: C2" in detail


def test_entry_for_a_row_that_is_not_open_adds_nothing(tmp_path: Path) -> None:
    other = dict(ENTRY, row="C9")
    assert "waits on sibling" not in _detail(tmp_path, inputs={"sibling_blocked": [other]})


def test_wait_notes_skip_malformed_entries_and_keep_the_first_per_row() -> None:
    notes = cb._sibling_wait_notes(["x", {"row": "C1"}, ENTRY, dict(ENTRY, run_id="later")])
    assert list(notes) == ["C2"] and "sib-0772b0" in notes["C2"]
    assert cb._sibling_wait_notes(None) == {}


@pytest.fixture
def withheld_run(tmp_path):
    root = tmp_path / "repo"
    sha = _build(root, spine=True)
    (root / "state" / "workstreams").mkdir()
    plan = _at_head(root, PLAN).replace("id: C2", "id: C12")
    plan = plan.replace(
        "  writes: [src/b.py]\n",
        "  writes: [src/b.py]\n  register_rows: [R2]\n"
        "  external_gate:\n"
        "    - owner_repo: coordinator-content-repo\n"
        "      requires: landed-work\n"
        "      closure_key: {kind: memo-thread, id: callers}\n",
    )
    _write(root, PLAN, plan)
    register = {
        "sources": [{"doc": "brief.md", "ref": "relayed"}],
        "rows": [
            {"id": rid, "source_text": rid, "anchor": "relayed", "surface": "internal",
             "status": "open", "claimed_by": [PLAN], "wired": False}
            for rid in ("R1", "R2")
        ],
    }
    _write(root, SIZING, _at_head(root, SIZING) + "\n" + yaml.safe_dump({"requirement_register": register}))
    _commit(root, "record C12 dependency", PLAN, SIZING)
    return root, sha


def _background(root: Path) -> dict:
    cli = os.environ.get("COORDINATOR_TEST_CLOSE_CLI")
    if cli:
        engine = str(Path(cb.__file__).resolve().parents[3])
        proc = subprocess.run(
            [cli, "close.background", json.dumps({"run_id": RUN}), "--allow-unstamped-dispatch"],
            cwd=root, capture_output=True, text=True, timeout=20, **no_console_creationflags(),
            env={**os.environ, "COORDINATOR_WARM": "0",
                 "COORDINATOR_DOOR_ENGINE_ROOT": engine, "COORDINATOR_ENGINE_ROOT": engine},
        )
        envelope = json.loads(proc.stdout)
        assert proc.returncode == 0 or "error" in envelope.get("result", {}), (envelope, proc.stderr)
        return envelope["result"]
    return cb._handler({"run_id": RUN}, repo_root=root / ".git")


def _queue_withheld(root, sha, owners=("C12",)):
    clause = {"clause": "callers switched", "rows": list(owners), "register_rows": ["R2"]}
    record = ".coordinator-local/test-review.md"
    base = _git(root, "rev-parse", f"{sha}^")
    _write(root, record, (
        f"---\nprep: {{run_base_sha: {base}, product_files: 1, foreign_claims: []}}\n"
        "delivery: {verdict: PASS, claims_unbacked: 0}\n"
        "tests: {status: pass, run: 1, failed: 0}\n"
        "criterion: {status: met, observation: confirmed on the terminal tree}\n"
        "---\n"
    ))
    _job(
        root, sha, LAND_LEGS, claimed_batons=[BATON],
        criterion={
            "status": "met", "observation": "o", "withheld_clauses": [clause],
            "register_rows": [{"id": "R2", "claim": "this-plan", "status": "open", "wired": False}],
        },
        inputs={
            "credited_rows": ["C1"], "ledger_met": "ledger-met: R1", "ledger_judged": ["R1"],
            "review_record": record,
        },
    )


def test_landed_work_keeps_the_plan_open_with_the_withheld_clause(withheld_run):
    root, sha = withheld_run
    _queue_withheld(root, sha)

    outcome = _background(root)

    assert outcome["outcome"] == "partial", outcome
    assert outcome["legs"]["coded-stamp"]["status"] == "ran"
    assert outcome["legs"]["close-commit"]["status"] == "ran"
    for leg in ("review-stamp", "plan-reconciliation", "deliverable-cascade", "completion-entry", "baton-ship"):
        assert "callers switched" in outcome["legs"][leg]["detail"]
        assert "C12" in outcome["legs"][leg]["detail"]
        assert "coordinator-content-repo" in outcome["legs"][leg]["detail"]
    assert _record(root)["completion-entry"]["detail"] == outcome["legs"]["completion-entry"]["detail"]
    record = run_close._load(root, RUN)
    assert record["terminal_sha"] == sha
    assert record["criterion"]["withheld_clauses"] == [
        {"clause": "callers switched", "rows": ["C12"], "register_rows": ["R2"]}
    ]
    assert "status: executing" in _at_head(root, PLAN)
    assert "disposition: coded" in _at_head(root, PLAN)
    assert "review_stamp:" not in _at_head(root, PLAN)
    assert "deployment_state: ready_to_fire" in _at_head(root, BATON)
    assert not list((root / "archive" / "completed").rglob("*.md"))
    register = requirement_register.read_register(_at_head(root, SIZING))
    assert {r["id"]: r["status"] for r in register.rows} == {"R1": "met", "R2": "open"}


def test_plan_with_no_withheld_clause_still_closes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sha = _build(root)
    monkeypatch.setattr(review_stamp, "mint", _fake_mint)
    _job(root, sha, LAND_LEGS, claimed_batons=[BATON])

    outcome = _background(root)

    assert outcome["legs"]["completion-entry"]["status"] == "ran", outcome
    assert "status: implemented" in _at_head(root, PLAN)


@pytest.mark.parametrize("reclose", [False, True])
def test_retry_closes_once_after_the_withheld_row_lands(withheld_run, monkeypatch, reclose):
    root, sha = withheld_run
    _queue_withheld(root, sha)
    assert _background(root)["outcome"] == "partial"
    run_close.amend_close_job(root, RUN, deadline=datetime.now().astimezone() - timedelta(seconds=1))
    assert _background(root)["outcome"] == "partial"

    _write(root, PLAN, _at_head(root, PLAN).replace(
        "      requires: landed-work", "      requires: landed-work\n      cleared: true",
    ))
    _commit(root, "clear external dependency", PLAN)
    assert _background(root)["outcome"] == "partial"

    _write(root, "src/b.py", "callers switched\n")
    delivered = _commit(root, "land C12\n\nLands-Chunks: C12", "src/b.py")
    assert cb._coded_stamp(_flip_ctx(root, delivered)).status == "ran"
    _write(root, SIZING, requirement_register.apply_verdicts(
        _at_head(root, SIZING),
        [{"id": "R2", "status": "met", "wired": True, "command": "check callers", "observed": "switched"}],
        PLAN, delivered, datetime.now().astimezone(),
    ))
    _commit(root, "reconcile delivered C12", PLAN, SIZING)

    if reclose:
        from coordinator_core.ops.dispatch_emit import land_run

        launched = []
        monkeypatch.setattr(land_run, "_launch_close_job", lambda *args: launched.append(args))
        land_run._requeue_close(root, {}, key=RUN)
        assert len(launched) == 1
    outcome = _background(root)

    assert outcome["legs"]["completion-entry"]["status"] == "ran", outcome
    assert outcome["legs"]["plan-reconciliation"]["status"] == "ran", outcome
    assert "status: implemented" in _at_head(root, PLAN)
    assert "deployment_state: shipped" in _at_head(root, BATON)
    assert run_close._load(root, RUN)["terminal_sha"] == sha
    completion = outcome["legs"]["completion-entry"]["detail"].removeprefix("entry ")
    assert (root / completion).is_file()
    assert "completion-entry" not in _background(root).get("legs", {})
    assert list((root / completion).parent.glob(f"*{RUN.rsplit('-', 1)[-1]}.md")) == [root / completion]


@pytest.mark.parametrize("owners", [(), ("C99",)])
def test_a_missing_owner_cannot_discharge_the_clause(withheld_run, owners):
    root, sha = withheld_run
    _queue_withheld(root, sha, owners)
    outcome = _background(root)
    assert outcome["outcome"] == "partial", outcome
    assert "owner" in outcome["legs"]["plan-reconciliation"]["detail"]
