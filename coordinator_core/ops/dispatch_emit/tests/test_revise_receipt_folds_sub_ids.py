"""The revise receipt credits a checklist row from its dotted sub-ids; the ledger-check halt names a discharging route."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_refire_carries_notes_every_mint_path import _spy_texts
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    ASK,
    BASE,
    _fire,
    _halt,
    repo,
)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node evaluates the composed JS")

_RECEIPT_DRIVER = """
const _manifest = { rows: [{ id: 'X1' }] };
const _reviseWanted = () => [{ id: 'N1', item: '- [ ] N1 text' }];
const _rows = { X1: Promise.resolve({ revise_items: %s }) };
const _groups = {};
const log = () => {};
%s
_reviseReceipt().then((g) => console.log(JSON.stringify(g)));
"""


def _receipt(items: list[dict]) -> list[dict]:
    js = ask_compose._REVISE_RECEIPT_JS.replace("__REVIEWER__", json.dumps("reviewer"))
    out = subprocess.run(
        ["node", "-e", _RECEIPT_DRIVER % (json.dumps(items), js)], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


def _it(i: str, status: str = "met") -> dict:
    return {"id": i, "status": status, "evidence": "did it"}


def test_sub_ids_all_met_credit_the_parent_row() -> None:
    assert _receipt([_it("N1.1"), _it("N1.2"), _it("N1.3")]) == []


def test_one_unmet_sub_id_leaves_the_parent_unmet_and_names_it() -> None:
    gaps = _receipt([_it("N1.1"), _it("N1.2", "unmet"), _it("N1.3")])
    assert [g["id"] for g in gaps] == ["N1"]
    assert "N1.2" in gaps[0]["why"] and "N1.1" not in gaps[0]["why"] and "N1.3" not in gaps[0]["why"]


def test_an_exact_item_wins_over_sub_ids() -> None:
    assert _receipt([_it("N1"), _it("N1.1", "unmet")]) == []
    assert [g["why"] for g in _receipt([_it("N1", "unmet"), _it("N1.1")])] == ["unmet"]


def test_no_item_and_a_lookalike_id_stay_unreported() -> None:
    assert [g["why"] for g in _receipt([])] == ["unreported"]
    assert [g["why"] for g in _receipt([_it("N10.1"), _it("N1x")])] == ["unreported"]


def test_the_halt_remedy_for_an_em_note_names_a_discharging_route(repo, monkeypatch) -> None:  # noqa: F811
    seen = _spy_texts(monkeypatch)
    _halt(repo, ASK, BASE)
    _fire(repo)
    script = seen["script"]
    assert "_blkNotes" in script and "retract_note {note_id: ' + _blkNotes[0]" in script
    assert "applied by hand" not in script
    foreign = script[script.index("come from the EM"):]
    note_sentence = foreign[: foreign.index("then resume.")]
    assert "verbatim + from" not in note_sentence and "claim" not in note_sentence
