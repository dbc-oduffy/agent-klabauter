"""An incomplete review prep reply: nothing-new verdict over an empty or reviewed own diff, one re-ask otherwise."""

import json
from pathlib import Path

import pytest

from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT, NOTHING_NEW_VERDICT
from coordinator_core.ops.review_mint.tests.test_execute_review import (
    _FULL,
    _PARTITIONED_PREP,
    _SLICES,
    _run_in_wave,
    _run_prep_block_with_replies,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "review_prep_incidents"
_INCIDENTS = ["run_3624d3", "run_68f93d"]
_ROWS = 4
_AGENTS = 4
_INCOMPLETE = {"slices": [], "verdict": None, "error": None, "foreign_claims": [], "product_files": None}
_INCOMPLETE_PATCH = "(r, n) => ({ prep: { ..." + json.dumps(_INCOMPLETE) + ", seq: n }, review: { v: 'x' } })"
_RETRIED_CAUSE = " (prep reply incomplete: no verdict or error after 1 retry)"
_REVIEWED_PATCH = "(r, n) => n < " + str(_AGENTS) + " ? (" + _INCOMPLETE_PATCH + ")(r, n) : r"


def _incident(name: str) -> dict:
    return json.loads((_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _prior_review(*, verdict: str = "APPROVED", findings: int = 0, applied: int = 0) -> str:
    wave = [{"slice_id": "s1", "verdict": verdict, "findings": findings, "applied": applied}]
    prep = {"slices": [{"id": "s1", "files": ["a.py"]}]}
    return f"const _phaseVerdict = (n) => n === 'review' ? {json.dumps({'wave': wave, 'prep': prep})} : null;\n"


@pytest.mark.parametrize("name", _INCIDENTS)
def test_incident_incomplete_prep_over_an_empty_own_diff_proceeds_verify_only(name):
    incident = _incident(name)
    result = _run_in_wave(_FULL, _ROWS, landed=incident["landed"], patch=_INCOMPLETE_PATCH)
    assert "error" not in result
    assert not str(result.get("halted", "")).startswith(NO_SLICES_HALT)
    assert result["prep"]["verdict"] == NOTHING_NEW_VERDICT == "nothing-new-to-review"
    assert result["verifyOnly"] is True
    assert result["delivery"] is not None
    assert len(result["spawned"]) == _AGENTS


@pytest.mark.parametrize("name", _INCIDENTS)
def test_incident_reply_without_the_nothing_new_evidence_still_halts_after_one_retry(name):
    landed = {row: {"paths": ["x.py"], "declared": entry["declared"]} for row, entry in _incident(name)["landed"].items()}
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH)
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE
    assert _AGENTS <= result["prep"]["seq"] < 2 * _AGENTS


def test_incomplete_reply_over_landed_product_paths_is_re_asked_once_and_the_retry_proceeds():
    landed = {"C1": {"paths": ["a.py"], "declared": ["a.py"]}}
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_REVIEWED_PATCH)
    assert "halted" not in result and "error" not in result
    assert len(result["spawned"]) == 2 * _AGENTS
    assert result["prep"]["slices"] == _SLICES


def test_a_second_incomplete_reply_halts_and_never_loops():
    landed = {"C1": {"paths": ["a.py"], "declared": ["a.py"]}}
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH)
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE
    assert _AGENTS <= result["prep"]["seq"] < 2 * _AGENTS


def test_a_row_naming_no_paths_is_unknown_never_nothing_new():
    result = _run_in_wave(_FULL, _ROWS, landed={"C1": {"status": "coded"}}, patch=_INCOMPLETE_PATCH)
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE


def test_paths_a_carried_prior_review_covers_are_nothing_new():
    landed = {"C1": {"paths": ["a.py"], "declared": ["a.py"]}}
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH, prelude=_prior_review())
    assert "halted" not in result
    assert result["prep"]["verdict"] == NOTHING_NEW_VERDICT and result["verifyOnly"] is True
    assert len(result["spawned"]) == _AGENTS


@pytest.mark.parametrize(
    "landed,prior",
    [
        ({"C1": {"paths": ["a.py", "b.py"], "declared": ["a.py"]}}, _prior_review()),
        ({"C1": {"paths": ["a.py"], "declared": ["a.py"]}}, _prior_review(verdict="BLOCKED", findings=2, applied=0)),
        ({"C1": {"paths": ["a.py"], "declared": ["a.py"]}}, ""),
    ],
)
def test_an_unreviewed_own_delta_is_not_nothing_new(landed, prior):
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH, prelude=prior)
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE


def test_declared_product_paths_every_landed_row_accounts_for_stay_nothing_new():
    landed = _incident("run_68f93d")["landed"]
    declared = sorted({p for row in landed.values() for p in row["declared"]})
    prelude = f"const _reviewPaths = {json.dumps(declared)};\n"
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH, prelude=prelude)
    assert "halted" not in result and result["prep"]["verdict"] == NOTHING_NEW_VERDICT


def test_a_declared_product_path_no_landed_row_declares_is_not_nothing_new():
    landed = _incident("run_68f93d")["landed"]
    prelude = "const _reviewPaths = ['pkg/unaccounted.py'];\n"
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=_INCOMPLETE_PATCH, prelude=prelude)
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE


@pytest.mark.parametrize(
    "reply,cause",
    [
        ({**_INCOMPLETE, "verdict": "PARTITION-MANDATORY"}, "prep verdict: PARTITION-MANDATORY"),
        ({**_INCOMPLETE, "error": "freeze failed"}, "prep error: freeze failed"),
        ({**_INCOMPLETE, "foreign_claims": [{"path": "p.py"}]}, "prep reply incomplete: no verdict or error"),
        ({**_INCOMPLETE, "product_files": 3}, "prep reply incomplete: no verdict or error"),
    ],
)
def test_a_reply_with_a_verdict_error_peer_claim_or_product_files_still_halts_without_nothing_new(reply, cause):
    landed = _incident("run_68f93d")["landed"]
    patch = "(r, n) => ({ prep: { ..." + json.dumps(reply) + ", seq: n } })"
    result = _run_in_wave(_FULL, _ROWS, landed=landed, patch=patch)
    assert result["halted"].startswith(NO_SLICES_HALT + " (" + cause)
    assert "after 1 retry" not in result["halted"]
    assert result["prep"]["seq"] < _AGENTS
    assert (result["prep"] or {}).get("verdict") != NOTHING_NEW_VERDICT


def test_prep_phase_incomplete_reply_is_re_asked_once_and_the_second_reply_proceeds():
    result = _run_prep_block_with_replies([_INCOMPLETE, _PARTITIONED_PREP])
    assert "halted" not in result and "error" not in result
    assert result["slices"] == _PARTITIONED_PREP["slices"] and result["calls"] == 2


def test_prep_phase_second_incomplete_reply_halts_with_the_retried_cause():
    result = _run_prep_block_with_replies([_INCOMPLETE, _INCOMPLETE])
    assert result["halted"] == NO_SLICES_HALT + _RETRIED_CAUSE
    assert result["calls"] == 2
