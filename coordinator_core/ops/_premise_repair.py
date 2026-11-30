"""Premise-repair interface: repair kinds, the premise-checker's ``corrected:`` citation parse,
and the execution-time falsifier row builder. Pure stdlib, no IO.

Contract source: premise-checker.md § Verdicts (``corrected: <citation>`` in a row's evidence;
``convertible: execution-time falsifier row`` on an UNCHECKABLE row).
"""

from __future__ import annotations

import re
from typing import Any, Optional

REPAIR_CITATION = "premise-citation-corrected"
REPAIR_FALSIFIER = "uncheckable-to-falsifier-row"
REPAIR_REGISTER_PIN = "register-pin-missing"
REPAIR_REGISTER_UNCLAIMED = "register-rows-unclaimed"

_CORRECTED = re.compile(r"(?i)\bcorrected\s*:\s*(?:`([^`]+)`|(\S+))")
_TRAILING = ".,;:)]}\"'"


def corrected_citation(row: Any) -> Optional[str]:
    """The citation after ``corrected:`` in ``row["evidence"]``, or None when the row carries none.

    Backticks and trailing sentence punctuation are stripped; an empty result is None, and so is
    a bare word with no ``/`` or ``.``: that is prose, and only backticks make it a citation.
    """
    if not isinstance(row, dict):
        return None
    evidence = row.get("evidence")
    if not isinstance(evidence, str):
        return None
    match = _CORRECTED.search(evidence)
    if match is None:
        return None
    value = (match.group(1) or match.group(2) or "").strip().rstrip(_TRAILING).strip()
    if match.group(1) is None and not any(c in value for c in "/."):
        return None
    return value or None


def convertible(row: Any) -> bool:
    """True for an UNCHECKABLE row; the ``convertible:`` marker is optional, never required."""
    return isinstance(row, dict) and row.get("verdict") == "UNCHECKABLE"


def falsifier_task(anchor_id: str, claim: str, next_id: str, register_rows: Optional[list] = None) -> dict:
    """A plan-tasks row that restates ``claim`` as an execution-time check.

    ``performer: em`` is load-bearing: an executor row that writes nothing and runs a check is
    refused by prep_gate's test-runner-out-of-role-row finding. ``register_rows`` (a claimed id
    when the plan carries ``register_claims``) keeps prep_gate's register-citations check passing.
    """
    claim = " ".join(str(claim).split())
    row = _falsifier_row(anchor_id, claim, next_id)
    if register_rows:
        row["register_rows"] = list(register_rows)
    return row


def _falsifier_row(anchor_id: str, claim: str, next_id: str) -> dict:
    return {
        "id": next_id,
        "title": f"Execution-time falsifier for premise {anchor_id}",
        "change_kind": "test-edit",
        "performer": "em",
        "writes": [],
        "reads_at_head": [],
        "consumes": [],
        "acceptance": f"At execution time, verify premise {anchor_id} holds: {claim}",
        "queue_scope": "project",
        "disposition": "open",
        "body": (
            f"Converted from UNCHECKABLE premise {anchor_id}. Check the claim when the plan "
            f"executes: {claim}. If it does not hold, stop and report the plan's premise as "
            "falsified."
        ),
    }
