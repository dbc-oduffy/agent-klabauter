"""The reverify brief credits an earlier delivery proven by a recorded criterion_evidence row and
commit, and counts that row's foreign-cwd test run instead of an empty-target "run nothing"."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _v5_fragment
from coordinator_core.ops.tests.test_review_stamp_superseding_record import _git, _record, _repo

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_ERR = {"status": "error", "run": 0, "failed": 0, "sidecar": None}
_PASS = {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0}
_RUN_NOTHING = "run nothing and report status"


def _emit(tmp_path: Path, monkeypatch, rows: list) -> str:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    record = _record(repo, head, delivery=_PASS, tests=_ERR)
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text("---\nplan_id: pln-x\nstatus: executing\n---\nbody\n", encoding="utf-8")
    entries = [
        {
            "recorded_at": "2026-12-14T00:00:00Z",
            "clause": "C1 verifier and tests",
            "command": row["command"].replace("<sha>", head),
            "exit_code": row["exit_code"],
            "output_path": "out.txt",
            "output_sha256": "c49f13c2" + "0" * 56,
            "output_tail": "16 passed",
        }
        for row in rows
    ]
    plan.with_name("p.evidence.yaml").write_text(
        yaml.safe_dump({"criterion_evidence": entries}), encoding="utf-8"
    )
    monkeypatch.setattr(rd, "_head_sha", lambda root: head)
    out = repo / "p.mjs"
    rd.emit_reverify(repo_root=repo, plan_path=str(plan), run_record=str(record), out_path=str(out))
    return out.read_text(encoding="utf-8")


def test_exit_zero_row_at_an_ancestor_commit_is_credited_and_its_foreign_cwd_test_counted(tmp_path, monkeypatch):
    text = _emit(
        tmp_path, monkeypatch,
        [{"command": "cd /other/repo && python -m pytest pkg/tests/test_x.py -q  # commit <sha>", "exit_code": 0}],
    )
    assert "c49f13c2" in text
    assert "pkg/tests/test_x.py" in text
    assert "count this recorded run, made from another cwd" in text
    assert _RUN_NOTHING not in text


def test_a_non_zero_row_is_never_credited(tmp_path, monkeypatch):
    text = _emit(
        tmp_path, monkeypatch,
        [{"command": "cd /other/repo && python -m pytest pkg/tests/test_x.py -q  # commit <sha>", "exit_code": 1}],
    )
    assert "count this recorded run" not in text
    assert _RUN_NOTHING in text


def test_an_exit_zero_row_naming_no_ancestor_commit_is_not_credited(tmp_path, monkeypatch):
    text = _emit(
        tmp_path, monkeypatch,
        [{"command": "python -m pytest pkg/tests/test_x.py -q  # commit deadbeef0", "exit_code": 0}],
    )
    assert "count this recorded run" not in text
    assert _RUN_NOTHING in text


def test_a_credited_row_that_ran_no_pytest_is_backed_but_leaves_the_empty_instruction(tmp_path, monkeypatch):
    text = _emit(
        tmp_path, monkeypatch,
        [{"command": "python verify.py --commit <sha>", "exit_code": 0}],
    )
    assert "count this recorded run" not in text


def _verifier_brief(tmp_path: Path, exit_code: int) -> str:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text("---\nplan_id: pln-x\nstatus: executing\n---\nbody\n", encoding="utf-8")
    row = {
        "clause": "C1", "command": f"cd /other && python -m pytest t/test_x.py  # {head}",
        "exit_code": exit_code, "output_sha256": "c49f13c2" + "0" * 56,
    }
    plan.with_name("p.evidence.yaml").write_text(yaml.safe_dump({"criterion_evidence": [row]}), encoding="utf-8")
    return rd.compose_reverify_script(
        fragment=_v5_fragment(), stage_schemas=_STAGE_SCHEMAS, plan_path=str(plan), run_record_rel="r.md",
        plan_id="pln-x", run_base_sha=head, head_sha=head, claims=[{"claim": "c", "anchor": "a"}],
        rerun_tests=False, repo_root=repo,
    )


def test_the_delivery_verifier_brief_names_an_exit_zero_row_as_backed_delivery(tmp_path):
    text = _verifier_brief(tmp_path, 0)
    assert "recorded criterion_evidence rows" in text and "c49f13c2" in text


def test_the_delivery_verifier_brief_never_credits_a_non_zero_row(tmp_path):
    assert "recorded criterion_evidence rows" not in _verifier_brief(tmp_path, 2)
