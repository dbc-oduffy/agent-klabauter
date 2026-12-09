"""landing_closure seeds from the own-edits journal and walks halted journal suppliers to a set or a named cycle."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_closure as lc
from coordinator_core.ops.dispatch_emit import own_edit_journal

A, B, C = "ask-A", "ask-B", "ask-C"
LIVE: set = set()


def _journal(root: Path, run_id: str, files: dict) -> None:
    for path, text in files.items():
        own_edit_journal.append(root / "state" / "warp" / run_id, path, "write", "", text, run_id=run_id)
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _stage(root: Path, run_id: str, stage: str) -> None:
    (root / "state" / "warp" / run_id / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A tree where the withheld own-delta is empty for every run, so only journals carry deltas."""
    monkeypatch.setattr(lc, "_own_deltas", lambda root, rid: {})
    monkeypatch.setattr(lc, "_head_sources", lambda root, rels: {r: None for r in rels})
    monkeypatch.setattr(lc, "_uncommitted", lambda root: {p.relative_to(root).as_posix() for p in root.rglob("*.py")})
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, run_token

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, exclude_run_id: ())
    LIVE.clear()
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid in LIVE)
    return tmp_path


def test_run_with_journal_but_no_withheld_delta_is_not_no_own_delta(tree):
    _journal(tree, A, {"pkg/a.py": "X = 1\n"})
    out = lc.closure(tree, A)
    assert out["runs"] == [A]
    assert out["paths"] == ["pkg/a.py"]
    assert out["unresolved"] == []


def test_run_with_no_journal_and_no_delta_stays_no_own_delta(tree):
    out = lc.closure(tree, A)
    assert out["unresolved"] == [[A, "", lc.NO_DELTA]]


def test_halted_journal_supplier_is_walked_transitively(tree):
    _journal(tree, A, {"pkg/a.py": "from pkg.b import fb\n"})
    _journal(tree, B, {"pkg/b.py": "from pkg.c import fc\ndef fb(): pass\n"})
    _journal(tree, C, {"pkg/c.py": "def fc(): pass\n"})
    for rid in (B, C):
        _stage(tree, rid, "halted")
    out = lc.closure(tree, A)
    assert out["runs"] == [A, B, C]
    assert out["paths"] == ["pkg/a.py", "pkg/b.py", "pkg/c.py"]
    assert out["unresolved"] == []
    assert out["cycles"] == []


def test_mutual_halted_suppliers_return_a_named_cycle(tree):
    _journal(tree, A, {"pkg/a.py": "from pkg.b import fb\ndef fa(): pass\n"})
    _journal(tree, B, {"pkg/b.py": "from pkg.a import fa\ndef fb(): pass\n"})
    _stage(tree, B, "halted")
    out = lc.closure(tree, A)
    assert out["runs"] == [A, B]
    assert out["unresolved"] == []
    assert [sorted(c) for c in out["cycles"]] == [[A, B]]


def test_live_journal_owner_is_unresolved_and_never_joins(tree):
    _journal(tree, A, {"pkg/a.py": "from pkg.b import fb\n"})
    _journal(tree, B, {"pkg/b.py": "def fb(): pass\n"})
    _stage(tree, B, "halted")
    LIVE.add(B)
    out = lc.closure(tree, A)
    assert out["runs"] == [A]
    assert out["unresolved"] == [["pkg/a.py", "pkg.b", lc.LIVE_OWNER]]


def test_non_halted_journal_owner_never_joins(tree):
    _journal(tree, A, {"pkg/a.py": "from pkg.b import fb\n"})
    _journal(tree, B, {"pkg/b.py": "def fb(): pass\n"})
    out = lc.closure(tree, A)
    assert out["runs"] == [A]
    assert out["unresolved"]
