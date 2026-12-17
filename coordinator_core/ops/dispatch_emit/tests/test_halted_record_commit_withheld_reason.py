"""A halt that withholds product paths names why and what clears them: reply `reason` and `next_action`, a human
`withheld[p]` (never the bare code), and a `Halt-Reason:` trailer that is not HALT_NO_REASON_TEXT.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_halted_record_commit_withheld_reason.py -q
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _write_record,
    repo,
)
from coordinator_core.session import scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"


def _withheld_halt(repo, monkeypatch, halted: dict) -> dict:
    _write_record(repo, RUN)
    (repo / "extra.py").write_text("y = 1\n", encoding="utf-8")
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: ["extra.py"])
    return _call(repo, halted, session_id=SESSION, doc_paths=["extra.py"])


def test_withheld_product_path_carries_a_human_reason_and_a_next_action(repo, monkeypatch):
    out = _withheld_halt(repo, monkeypatch, {"halted": "refusal", "reason": "sizing refused"})

    assert out["committed"] is True, out
    why = out["withheld"]["extra.py"]
    assert why == hrc.HALT_PRODUCT_REASON
    assert why != hrc.HALT_PRODUCT_CODE and why.startswith(f"{hrc.HALT_PRODUCT_CODE}: ")
    assert out["run_artifacts"]["withheld"]["extra.py"] == why
    assert "extra.py" in out["reason"] and "withheld" in out["reason"]
    assert out["next_action"] and "extra.py" in out["next_action"]


def test_trailer_names_the_withheld_set_when_the_halt_names_no_other_cause(repo, monkeypatch):
    out = _withheld_halt(repo, monkeypatch, {"halted": "parked"})

    assert out["committed"] is True, out
    body = _git(["log", "-1", "--format=%B", out["sha"]], repo)
    assert ask_contract.HALT_NO_REASON_TEXT not in body
    line = next(ln for ln in body.splitlines() if ln.startswith("Halt-Reason:"))
    assert "extra.py" in line and hrc.HALT_PRODUCT_CODE in line


def test_a_halt_that_names_a_cause_keeps_it_in_the_trailer(repo, monkeypatch):
    out = _withheld_halt(repo, monkeypatch, {"halted": "refusal", "reason": "sizing refused"})

    body = _git(["log", "-1", "--format=%B", out["sha"]], repo)
    assert "Halt-Reason: sizing refused" in body


def test_a_blank_reason_is_named_unrecorded_with_its_site():
    withheld = {"a.py": "", "b.py": "peer-held", "c.py": None}
    hrc._name_unrecorded(withheld, "site-x")
    assert withheld == {"a.py": "unrecorded: site-x", "b.py": "peer-held", "c.py": "unrecorded: site-x"}


def test_no_withheld_path_means_no_reason_or_next_action():
    assert hrc._withheld_reply({}) == {}
    assert ask_contract.withheld_cause_text({}) == ""
    assert ask_contract.halted_record_message("r", {"halted": "parked"}).endswith(ask_contract.HALT_NO_REASON_TEXT)
