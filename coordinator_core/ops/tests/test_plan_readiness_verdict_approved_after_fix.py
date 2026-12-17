"""plan.readiness_verdict: an APPROVED_AFTER_FIX review clears only with its applied list."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import plan_readiness_verdict as op
from coordinator_core.ops.tests.test_plan_readiness_verdict import PASS, _gate

pytestmark = pytest.mark.complete


def _ledger(root: Path, rows: list, name: str = "rev.md") -> str:
    (root / name).write_text(
        "---\nagent_type: coordinator:plan-reviewer\nfindings_ledger: {rows: 1}\n---\n# R\n\n"
        f"## Findings Ledger\n\n```json\n{json.dumps(rows)}\n```\n",
        encoding="utf-8",
    )
    return name


def _out(reviews: list, root=None) -> dict:
    return op.readiness_verdict(_gate(PASS, verdict="PREPPED"), None, reviews, root)


def _entry(verdict: str, **extra) -> list:
    return [{"reviewer": "opus", "verdict": verdict, **extra}]


@pytest.mark.parametrize("key", ["applied_findings", "appliedFindings"])
@pytest.mark.parametrize("verdict", ["APPROVED_AFTER_FIX", "approved_after_fix"])
def test_inline_applied_list_matches_ok(key, verdict):
    got = _out(_entry(verdict, **{key: ["F1"]}))
    ok = _out(_entry("OK"))
    assert got["verdict"] == ok["verdict"] == "ready"
    assert got["blocking_findings"] == ok["blocking_findings"] == 0


@pytest.mark.parametrize("extra", [{}, {"applied_findings": []}, {"applied_findings": [""]}, {"applied_findings": [None, "  "]}, {"appliedFindings": "F1"}])
def test_missing_or_empty_applied_list_fails_closed(extra):
    got = _out(_entry("APPROVED_AFTER_FIX", **extra))
    assert got["verdict"] == "judgment"
    assert got["blocking_findings"] >= 1


def test_ledger_with_all_rows_applied_and_verified_clears(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": True, "status": "applied"}])
    assert _out(_entry("APPROVED_AFTER_FIX", ledger=ledger), tmp_path)["verdict"] == "ready"


@pytest.mark.parametrize(
    "rows",
    [[], [{"id": "F1", "verified": True, "status": "deferred"}], [{"id": "F1", "verified": False}]],
)
def test_ledger_empty_or_unapplied_fails_closed(tmp_path, rows):
    ledger = _ledger(tmp_path, rows)
    got = _out(_entry("APPROVED_AFTER_FIX", ledger=ledger), tmp_path)
    assert got["verdict"] == "judgment"
    assert got["blocking_findings"] >= 1


def test_blocked_without_ledger_still_judgment():
    assert _out(_entry("BLOCKED"))["verdict"] == "judgment"


def test_applied_list_does_not_clear_blocked():
    assert _out(_entry("BLOCKED", applied_findings=["F1"]))["verdict"] == "judgment"


def test_approved_after_fix_is_not_a_bare_clear_verdict():
    assert "approved_after_fix" not in op._CLEAR_VERDICTS


def test_inline_applied_list_does_not_override_an_unapplied_ledger(tmp_path):
    ledger = _ledger(tmp_path, [{"id": "F1", "verified": False, "status": "open"}])
    got = _out(_entry("APPROVED_AFTER_FIX", ledger=ledger, applied_findings=["F1"]), tmp_path)
    assert got["verdict"] == "judgment"
    assert got["blocking_findings"] >= 1
