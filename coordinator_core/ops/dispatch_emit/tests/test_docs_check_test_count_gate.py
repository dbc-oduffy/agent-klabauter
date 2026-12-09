"""dispatch.docs_check_rag_gate refuses a delivery note or checker report whose test count cites no verdict."""

from __future__ import annotations

import hashlib
import json

from coordinator_core.ops.dispatch_emit import docs_check_gate_op as gate
from coordinator_core.ops.dispatch_emit.ask_contract import DELIVERY_NOTE_DIR

RUN_ID = "ask-20261106T000000-abc123"
LABEL = "plan-docs-check"
VERDICT = "scratch/test-leg.json"


def _note(root, text: str) -> None:
    path = root / DELIVERY_NOTE_DIR / f"{RUN_ID}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _verdict_digest(root) -> str:
    body = json.dumps({"tests_run": 12, "tests_failed": 0})
    (root / "scratch").mkdir(exist_ok=True)
    (root / VERDICT).write_text(body, encoding="utf-8")
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _call(root) -> dict:
    return gate._handler({"repo_root": str(root), "run_id": RUN_ID, "label": LABEL})


def test_an_uncited_count_in_a_non_ue_repo_is_test_count_uncited(tmp_path):
    _note(tmp_path, "# Delivery\n\n12 passed, 0 failed.\n")

    out = _call(tmp_path)

    assert out["verdict"] == "test_count_uncited"
    assert out["test_counts"]["uncited"]


def test_a_cited_matching_count_stays_not_applicable(tmp_path):
    digest = _verdict_digest(tmp_path)
    _note(tmp_path, f"# Delivery\n\n12 passed, 0 failed [verdict: {VERDICT} sha256:{digest}]\n")

    assert _call(tmp_path) == {"verdict": "not_applicable"}


def test_a_cited_count_the_file_does_not_carry_is_refused(tmp_path):
    digest = _verdict_digest(tmp_path)
    _note(tmp_path, f"# Delivery\n\n99 passed [verdict: {VERDICT} sha256:{digest}]\n")

    out = _call(tmp_path)

    assert out["verdict"] == "test_count_uncited"
    assert out["test_counts"]["mismatched"]


def test_a_note_with_no_count_stays_not_applicable(tmp_path):
    _note(tmp_path, "# Delivery\n\nAll green.\n")

    assert _call(tmp_path) == {"verdict": "not_applicable"}


def test_a_higher_precedence_verdict_is_not_replaced(tmp_path, monkeypatch):
    _note(tmp_path, "# Delivery\n\n12 passed.\n")
    monkeypatch.setattr(gate, "_rag_verdict", lambda params, repo_root=None: {"verdict": "citation_unbacked"})

    assert _call(tmp_path)["verdict"] == "citation_unbacked"
