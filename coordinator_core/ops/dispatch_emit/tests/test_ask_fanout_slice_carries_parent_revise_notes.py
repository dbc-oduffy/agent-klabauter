"""A split's slice sizings carry the parent run's live revise notes with original ids and a predecessor link."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_fanout as mod
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_notes
from coordinator_core.ops.dispatch_emit.tests.test_ask_fanout_fan_out import (  # noqa: F401
    _carrier, _comp, _doc, _go, _parent, repo,
)

PARENT_RUN = "warp-2026-10-23-parent-20261023T000000-aaaaaa"


def _bind_parent_run(repo: Path, notes: list[str]) -> None:
    rl.start(repo, PARENT_RUN)
    dir_ = rl.run_dir(repo, PARENT_RUN)
    rl._write_run(dir_, {**(rl.read_run(dir_) or {}), "sizing_rel": "state/sizings/2026-10-23-parent.yaml"})
    for n in notes:
        rl.revise(repo, PARENT_RUN, note=n)


def _slice_docs(repo: Path, out: dict) -> list[dict]:
    rels = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*.yaml") if "hub" not in p.parts)
    docs = [d for d in (_doc(repo, r) for r in rels) if mod.ASK_PARENT_KEY in (d.get("em_analysis") or {})]
    assert len(docs) == len(out["runs"])
    return docs


def test_each_slice_carries_parent_notes_with_original_ids_and_predecessor(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2", "R3"])
    _bind_parent_run(repo, ["note one", "note two"])
    out = _go(repo, {"parent_sizing": parent, "slices": [_comp("a", ["R1"]), _comp("b", ["R2"]), _carrier(["R3"])]})
    docs = _slice_docs(repo, out)
    assert len(docs) == 3
    for doc in docs:
        analysis = doc["em_analysis"]
        assert analysis[mod.PREDECESSOR_RUN_KEY] == PARENT_RUN
        notes = json.loads(analysis[mod.CARRIED_NOTES_KEY])
        got = [(n["origin_run"], n["origin_id"], n["note"]) for n in notes]
        assert got == [(PARENT_RUN, "N1", "note one"), (PARENT_RUN, "N2", "note two")]
        assert all(n["at"] for n in notes)


def test_retracted_parent_note_is_not_carried(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2"])
    _bind_parent_run(repo, ["keep", "withdrawn"])
    with (rl.run_dir(repo, PARENT_RUN) / rl.NOTES_FILE).open("ab") as fh:
        fh.write(run_notes.retraction_line("N2", "wrong", "2026-12-09T00:00:00Z", "em"))
    out = _go(repo, {"parent_sizing": parent, "slices": [_comp("a", ["R1"]), _carrier(["R2"])]})
    for doc in _slice_docs(repo, out):
        assert [n["note"] for n in json.loads(doc["em_analysis"][mod.CARRIED_NOTES_KEY])] == ["keep"]


def test_parent_with_no_bound_run_carries_nothing(repo: Path) -> None:
    parent = _parent(repo, ["R1", "R2"])
    out = _go(repo, {"parent_sizing": parent, "slices": [_comp("a", ["R1"]), _carrier(["R2"])]})
    for doc in _slice_docs(repo, out):
        assert mod.CARRIED_NOTES_KEY not in doc["em_analysis"]
        assert mod.PREDECESSOR_RUN_KEY not in doc["em_analysis"]
