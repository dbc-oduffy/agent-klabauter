"""A recovery fire's review treats its predecessor run's claim as its own; an unrelated session's claim stays foreign."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.session import claim_index

PRED = "ask-20261211T180255-acc595"
FIRE = "ask-20261211T190000-bbb111"
TEST_FILE = "tests/test_gate_structural_index.py"
PRED_SESSION = "sess-predecessor"
OTHER_SESSION = "sess-unrelated"
FIRE_SESSION = "sess-recovery-fire"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    _write(tmp_path / "state/warp" / PRED / "run-stage.json", json.dumps({"session_id": PRED_SESSION}))
    _write(tmp_path / "state/warp" / FIRE / "run.json", json.dumps({"predecessor": PRED}))
    monkeypatch.setattr(land_run, "_submitter_session", lambda *_a, **_k: None)
    return tmp_path


def _claims(monkeypatch, table: dict) -> None:
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **_k: {p: list(table.get(p, [])) for p in paths})


def test_lineage_selves_hold_the_predecessors_session_not_a_stranger(root):
    selves = rp.lineage_self_sessions(root, FIRE, FIRE_SESSION)
    assert PRED_SESSION in selves and FIRE_SESSION in selves
    assert OTHER_SESSION not in selves


def test_foreign_claims_keeps_a_predecessor_claimed_test_and_drops_a_stranger_claim(root, monkeypatch):
    other = "tests/test_other.py"
    _claims(monkeypatch, {TEST_FILE: [PRED_SESSION], other: [OTHER_SESSION]})
    own = rp.lineage_self_sessions(root, FIRE, FIRE_SESSION)
    got = rp.foreign_claims(root, "A..B", [TEST_FILE, other], own, scanned=frozenset({TEST_FILE, other}))
    assert got == [other]
    # without the lineage the predecessor's claim is foreign (the observed defect)
    assert rp.foreign_claims(root, "A..B", [TEST_FILE], FIRE_SESSION, scanned=frozenset({TEST_FILE})) == [TEST_FILE]


def test_without_foreign_claimed_keeps_the_predecessor_claimed_file_only(root, monkeypatch):
    other = "tests/test_other.py"

    class Table(dict):
        recorded_kind: dict = {}

    table = Table({TEST_FILE: [PRED_SESSION], other: [OTHER_SESSION]})
    monkeypatch.setattr(land_run, "_bounded_claim_lookup", lambda *_a, **_k: table)
    monkeypatch.setattr(rp, "_sibling_declared", lambda *_a, **_k: set())
    monkeypatch.setattr(rp, "_cotenant_named", lambda *_a, **_k: set())
    kept = rp._without_foreign_claimed(root, [TEST_FILE, other], FIRE_SESSION, FIRE)
    assert kept == [TEST_FILE]
    # the same call for a run with no link to the predecessor drops it
    assert rp._without_foreign_claimed(root, [TEST_FILE], FIRE_SESSION, "ask-20261211T200000-ccc222") == []
