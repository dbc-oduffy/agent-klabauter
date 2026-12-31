"""dispatch.terminal_commit on an ask run lands a delivery note that states a test count without a verdict
citation and reports advisory `test-count-uncited`; a cited, matching count lands with no advisory."""

from __future__ import annotations

import hashlib
import json

import pytest

from coordinator_core.ops.dispatch_emit import run_token, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import DELIVERY_NOTE_DIR, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.test_count_citation import TEST_COUNT_REFUSED
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (
    _REVIEWED,
    DLV,
    PLAN,
    _SID,
    RUN,
    _git,
    _verdict,
    _write,
    repo,  # noqa: F401  (fixture)
)
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NOTE = f"{DELIVERY_NOTE_DIR}/{RUN}.md"
VERDICT = "scratch/test-leg.json"


def _all_met_verdict() -> dict:
    return _verdict({"status": "met", "wired": True, "evidence": "verified"})


def _call(root, token=None) -> dict:
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C9"], "inline_review": _REVIEWED,
        "session_id": _SID, "ledger_verdict": _all_met_verdict(), "run_id": RUN,
    }
    if token:
        params["run_token"] = token
    return terminal_commit._handler(params, repo_root=root / ".git")


def _verdict_file(root) -> str:
    body = json.dumps({"tests_run": 12, "tests_failed": 0})
    _write(root, VERDICT, body)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _test_count_advisories(out: dict) -> list:
    return [a for a in out.get("advisory", ()) if a.get("reason") == TEST_COUNT_REFUSED]


def test_an_uncited_test_count_lands_with_an_advisory(repo):  # noqa: F811
    journaled_write(repo, RUN, "a.py", "def a_tool():\n    return 1\n")
    journaled_write(repo, RUN, NOTE, "# Delivery\n\nValidation: 245 passed / 1 failed.\n")
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)
    _write(repo, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    token = run_token.mint(repo, RUN, "run.mjs")
    before = _git(repo, "rev-parse", "HEAD")

    out = _call(repo, token)

    assert out["committed"] is True, out
    assert "refused" not in out
    (advisory,) = _test_count_advisories(out)
    assert advisory["test_counts"]["uncited"]
    assert _git(repo, "rev-parse", "HEAD") != before


def test_the_registry_records_test_count_uncited_without_denying():
    from coordinator_core.ops.dispatch_emit.land_refusal_registry import LAND_REFUSAL_REGISTRY

    assert LAND_REFUSAL_REGISTRY[TEST_COUNT_REFUSED].denies is False


def test_a_count_citing_its_verdict_file_lands(repo):  # noqa: F811
    digest = _verdict_file(repo)
    journaled_write(repo, RUN, "a.py", "def a_tool():\n    return 1\n")
    journaled_write(repo, RUN, NOTE, f"# Delivery\n\n12 passed, 0 failed [verdict: {VERDICT} sha256:{digest}]\n")

    out = _call(repo)

    assert out["committed"] is True, out
    assert not _test_count_advisories(out)


def test_a_cited_count_the_verdict_does_not_carry_lands_with_an_advisory(repo):  # noqa: F811
    digest = _verdict_file(repo)
    journaled_write(repo, RUN, "a.py", "def a_tool():\n    return 1\n")
    journaled_write(repo, RUN, NOTE, f"# Delivery\n\n99 passed [verdict: {VERDICT} sha256:{digest}]\n")

    out = _call(repo)

    assert out["committed"] is True, out
    assert "refused" not in out
    (advisory,) = _test_count_advisories(out)
    assert advisory["test_counts"]["mismatched"]


def test_a_note_stating_no_count_lands_unchanged(repo):  # noqa: F811
    journaled_write(repo, RUN, "a.py", "def a_tool():\n    return 1\n")
    journaled_write(repo, RUN, NOTE, "# Delivery\n\nAll tests green.\n")

    out = _call(repo)

    assert out["committed"] is True, out
    assert "test_counts" not in out
