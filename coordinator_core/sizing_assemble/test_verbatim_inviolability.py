"""A sizing never relaxes, rewrites or mis-cites a standing PM verbatim, and records its PM turns for later runs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import coordinator_core.ops.baton_pm_turns as pm_turns
import coordinator_core.sizing_assemble as sa
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling
from coordinator_core.session import record_homes

pytestmark = pytest.mark.complete

_RULING = Ruling(
    id="private-repo-no-relitigate",
    pm_turn="state/sizings/x.yaml R5",
    scope=("private",),
    text="This is a private repo; do not relitigate it.",
    recorded="2026-11-21",
)
_NAME = "2026-12-05-x.yaml"
_DRAFT = """schema: sizing-object
intent: "Ship the thing"
estimate:
  tshirt: XS
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: draft
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
"""


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    Path(record_homes.record_path(str(tmp_path), "sizings", _NAME)).parent.mkdir(parents=True)
    assert store.append(tmp_path, _RULING).get("applied") == [_RULING.id]
    return tmp_path


def _doc(evidence: str, statement: str = "the gate refuses a relaxed ruling") -> dict:
    return {
        "intent": "Ship the thing",
        "premise": {"provenance": "read", "evidence": evidence},
        "exit_criterion": {"statement": statement, "accepted": None},
    }


_DEFERRAL = "Whether the private repo needs a licence is pending a PM ruling?"


def test_a_deferral_of_a_standing_ruling_is_refused(repo: Path) -> None:
    refusals = sa.verbatim_gate_refusals(repo, _doc("tests/x.py:3", statement=_DEFERRAL))
    assert len(refusals) == 1
    assert _RULING.id in refusals[0]
    assert "exit_criterion.statement" in refusals[0]


def test_a_deferral_in_intent_or_a_deferred_register_row_is_refused(repo: Path) -> None:
    doc = _doc("tests/x.py:3")
    doc["intent"] = _DEFERRAL
    assert any("intent" in r and _RULING.id in r for r in sa.verbatim_gate_refusals(repo, doc))
    doc = _doc("tests/x.py:3")
    doc["requirement_register"] = {"rows": [{"id": "R9", "status": "deferred", "reason": _DEFERRAL}]}
    assert any("register_row:R9" in r for r in sa.verbatim_gate_refusals(repo, doc))


def test_premise_evidence_naming_a_ruling_is_not_gated(repo: Path) -> None:
    assert sa.verbatim_gate_refusals(repo, _doc(_DEFERRAL)) == []
    assert sa.verbatim_gate_refusals(repo, _doc("Per state/lessons/2026-99-99-missing.yaml this holds.")) == []


def test_a_nonexistent_lesson_citation_is_refused(repo: Path) -> None:
    refusals = sa.verbatim_gate_refusals(
        repo, _doc("tests/x.py:3", statement="Per state/lessons/2026-99-99-missing.yaml this holds.")
    )
    assert len(refusals) == 1
    assert "missing_lesson" in refusals[0]


def test_clean_fields_and_a_bare_engine_size_rule_mention_pass(repo: Path) -> None:
    assert sa.verbatim_gate_refusals(repo, _doc("tests/x.py:3 shows the gap")) == []
    assert sa.verbatim_gate_refusals(repo, _doc("tests/x.py:3", statement="refuses authority via engine-size-rule")) == []


def test_a_pm_verbatim_intent_is_not_gated(repo: Path) -> None:
    doc = _doc("tests/x.py:3")
    doc.update(intent="not a blocker, ask the PM", intent_source="pm-verbatim")
    assert sa.verbatim_gate_refusals(repo, doc) == []


def test_write_back_refuses_and_leaves_the_sizing_unchanged(repo: Path) -> None:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    bad_intent = "Per state/lessons/2026-99-99-missing.yaml this holds."
    draft = _DRAFT.replace("Ship the thing", bad_intent)
    path.write_text(draft, encoding="utf-8")
    rel = path.relative_to(repo).as_posix()
    decision = sa.route(estimate={"tshirt": "M"}, intent=bad_intent, premise_provenance="read")
    with pytest.raises(sa.SizingAssembleError, match="missing_lesson"):
        sa.write_back(
            repo, rel, decision, premise_provenance="read",
            premise_evidence="tests/x.py:3 shows the gap",
        )
    assert path.read_text(encoding="utf-8") == draft


def test_write_back_records_embedded_pm_turns_in_the_standing_feed(repo: Path, monkeypatch) -> None:
    window = [{"turn": 4, "ts": "2026-12-05T10:00:00Z", "text": "Use the engine; never hand-write it."}]
    monkeypatch.setattr(pm_turns, "bound_window", lambda *_a, **_k: list(window))
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    rel = path.relative_to(repo).as_posix()
    sa.write_back(repo, rel, sa.route(estimate={"tshirt": "M"}, intent="Ship the thing"))
    records = [json.loads(ln) for ln in (repo / store.VERBATIM_DIR / "2026-12.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["id"], r["text"], r["recorded"]) for r in records] == [
        (f"{Path(_NAME).stem}.T4", "Use the engine; never hand-write it.", "2026-12-05")
    ]
    assert any(r.text == "Use the engine; never hand-write it." for r in store.load(repo))


def test_the_engine_rule_gate_that_raises_stamps_but_one_that_refuses_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from coordinator_core.ops.rulings import gate
    from coordinator_core.review_assemble import exec_auth_stamp as eas

    def _boom(*_a, **_k):
        raise OSError("register unreadable")

    monkeypatch.setattr(gate, "gate_text", _boom)
    with caplog.at_level("WARNING"):
        assert eas._engine_rule_refusal("---\nx: 1\n---\nbody\n", tmp_path, "s.yaml") is None
    assert any("fail-open" in r.getMessage() for r in caplog.records)

    monkeypatch.setattr(gate, "gate_text", lambda *_a, **_k: {"verdict": "refuse", "message": "relaxed ruling"})
    refusal = eas._engine_rule_refusal("---\nx: 1\n---\nbody\n", tmp_path, "s.yaml")
    assert refusal is not None and "relaxed ruling" in refusal
