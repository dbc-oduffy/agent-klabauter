"""A row standing for another repo's landed work is never dispatched here once its gates clear.

Pins both sides: cleared landed-work gates owned by another repo with no writes of the row's own
are excluded as ``foreign-landed`` and release dependents; every other shape reads as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import spine_read
from coordinator_core.ops.dispatch_emit.spine_read import (
    FOREIGN_LANDED_REASON,
    coded_or_withheld,
    drop_em_discharged,
    foreign_landed_owners,
    read_spine,
)
from coordinator_core.ops.plan_tasks_render import load_rows

_SLUG = "other-landed-e1"


@pytest.fixture(autouse=True)
def _registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``own-repo`` is registered at ``tmp_path``; every other owner is unregistered."""
    from coordinator_core import machine_resolver
    from coordinator_core.ops.fleet import _memo_resolver

    monkeypatch.setattr(_memo_resolver, "receiver_em_to_repo_key", lambda owner: owner)
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path) if key == "own-repo" else None
    )


def _gate(owner="other-repo", requires="landed-work", cleared=True, extra="") -> str:
    lines = [f"    - owner_repo: {owner}", "      condition: the owner lands it"]
    if requires:
        lines.append(f"      requires: {requires}")
    if cleared is not None:
        lines.append(f"      cleared: {'true' if cleared else 'false'}")
    return "\n".join(lines) + "\n" + extra


def _e1(gates: str, extra_keys: str = "  writes: []\n") -> str:
    head = "- id: E1\n  title: owner repo lands it\n  change_kind: code-edit\n  surface: other/x.py\n"
    return head + extra_keys + "  external_gate:\n" + gates if gates else head + extra_keys


_C5 = (
    "- id: C5\n  title: dependent\n  change_kind: code-edit\n  surface: pkg/c.py\n"
    "  writes:\n    - pkg/c.py\n  depends_on:\n    - chunk: E1\n"
    "      gate_kind: output-consumption-runtime\n      note: reads E1\n"
)


def _plan(tmp_path: Path, rows: str, front: str = "", name: str = "plan.md") -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    path = tmp_path / name
    path.write_text(
        f"---\ntitle: fixture\n{front}---\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n",
        encoding="utf-8",
    )
    return path


def _read(plan: Path, **kw):
    exclusions: list = []
    rows = read_spine(plan, exclusions, **kw)
    return rows, {e["id"]: e for e in exclusions}


def test_cleared_foreign_landed_row_is_excluded_and_dependent_runs(tmp_path: Path) -> None:
    rows, excl = _read(_plan(tmp_path, _e1(_gate()) + _C5))

    assert [r.id for r in rows] == ["C5"]
    assert excl["E1"]["reason"] == FOREIGN_LANDED_REASON == "foreign-landed"
    assert "other-repo" in excl["E1"]["detail"]
    assert rows[0].depends_on == []
    assert "C5" not in excl


def test_exclusions_not_requested_still_drops_row(tmp_path: Path) -> None:
    assert [r.id for r in read_spine(_plan(tmp_path, _e1(_gate()) + _C5))] == ["C5"]


def test_uncleared_gate_is_withheld_as_before(tmp_path: Path) -> None:
    rows, excl = _read(_plan(tmp_path, _e1(_gate(cleared=False)) + _C5))

    assert rows == []
    assert excl["E1"]["reason"] == "external_gate"
    assert excl["C5"]["reason"] == "transitive_gate_closure"


def test_cleared_row_with_its_own_writes_dispatches(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _e1(_gate(), "  writes:\n    - pkg/e.py\n") + _C5)
    rows, excl = _read(plan)

    assert [r.id for r in rows] == ["E1", "C5"] or {r.id for r in rows} == {"E1", "C5"}
    assert "E1" not in excl


@pytest.mark.parametrize("name", ["writes", "writes_under", "artifact_outputs", "scratch_outputs", "runtime_writes"])
def test_other_write_declarations_count_as_own_files(tmp_path: Path, name: str) -> None:
    raw = {"id": "E1", "external_gate": [{"owner_repo": "other-repo", "requires": "landed-work", "cleared": True}]}
    assert foreign_landed_owners(raw, (), tmp_path) == ("other-repo",)
    assert foreign_landed_owners({**raw, name: ["pkg/"]}, (), tmp_path) == ()


def test_absent_writes_key_is_still_foreign_landed(tmp_path: Path) -> None:
    rows, excl = _read(_plan(tmp_path, _e1(_gate(), extra_keys="") + _C5))

    assert [r.id for r in rows] == ["C5"] and excl["E1"]["reason"] == FOREIGN_LANDED_REASON


def test_gate_naming_this_repo_dispatches(tmp_path: Path) -> None:
    rows, excl = _read(_plan(tmp_path, _e1(_gate(owner="own-repo")) + _C5))

    assert {r.id for r in rows} == {"E1", "C5"}
    assert "E1" not in excl


@pytest.mark.parametrize("requires", ["commit-in-owner-repo", None])
def test_other_or_no_requires_reads_as_before(tmp_path: Path, requires) -> None:
    rows, excl = _read(_plan(tmp_path, _e1(_gate(requires=requires)) + _C5))

    assert {r.id for r in rows} == {"E1", "C5"}
    assert "E1" not in excl


def test_mixed_cleared_and_uncleared_gate_withholds(tmp_path: Path) -> None:
    gates = _gate() + _gate(owner="third-repo", cleared=False)
    rows, excl = _read(_plan(tmp_path, _e1(gates) + _C5))

    assert rows == [] and excl["E1"]["reason"] == "external_gate"


def test_mixed_with_own_repo_gate_reads_as_before(tmp_path: Path) -> None:
    gates = _gate() + _gate(owner="own-repo")
    rows, excl = _read(_plan(tmp_path, _e1(gates) + _C5))

    assert {r.id for r in rows} == {"E1", "C5"}


def test_ac_closure_gate_is_ignored(tmp_path: Path) -> None:
    gates = _gate() + "    - owner_repo: third-repo\n      condition: ac only\n      blocks: ac-closure\n"
    rows, excl = _read(_plan(tmp_path, _e1(gates) + _C5))

    assert [r.id for r in rows] == ["C5"] and excl["E1"]["reason"] == FOREIGN_LANDED_REASON


def test_frontmatter_gate_with_row(tmp_path: Path) -> None:
    front = (
        "external_gate:\n  - id: g1\n    row: E1\n    owner_repo: other-repo\n    condition: lands\n"
        "    requires: landed-work\n    cleared: true\n"
    )
    rows, excl = _read(_plan(tmp_path, _e1("") + _C5, front=front))

    assert [r.id for r in rows] == ["C5"] and excl["E1"]["reason"] == FOREIGN_LANDED_REASON


def test_frontmatter_gate_uncleared_withholds(tmp_path: Path) -> None:
    front = (
        "external_gate:\n  - id: g1\n    row: E1\n    owner_repo: other-repo\n    condition: lands\n"
        "    requires: landed-work\n"
    )
    rows, excl = _read(_plan(tmp_path, _e1("") + _C5, front=front))

    assert rows == [] and excl["E1"]["reason"] == "external_gate"


def test_receipt_cleared_gate(tmp_path: Path) -> None:
    gate = _gate(cleared=None, extra=f"      receipt: {_SLUG}\n")
    plan = _plan(tmp_path, _e1(gate) + _C5)
    rows, excl = _read(plan)
    assert rows == [] and excl["E1"]["reason"] == "external_gate"

    sent = tmp_path / ".coordinator-local" / "memo-outbox" / "sent"
    sent.mkdir(parents=True)
    (sent / f"{_SLUG}.md").write_text("sent\n", encoding="utf-8")
    rows, excl = _read(plan)

    assert [r.id for r in rows] == ["C5"] and excl["E1"]["reason"] == FOREIGN_LANDED_REASON


def test_cleared_gate_owners_does_not_hide_the_foreign_row(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _e1(_gate()) + _C5)
    rows, excl = _read(plan, cleared_gate_owners=frozenset({"other-repo"}))

    assert [r.id for r in rows] == ["C5"] and excl["E1"]["reason"] == FOREIGN_LANDED_REASON


def test_deferred_row_is_not_foreign_landed(tmp_path: Path) -> None:
    assert foreign_landed_owners(
        {"id": "E1", "deferred": True, "external_gate": [{"owner_repo": "o", "requires": "landed-work", "cleared": True}]},
        (),
        tmp_path,
    ) == ()


def test_no_root_means_no_foreign_landed_row(tmp_path: Path) -> None:
    gate = {"owner_repo": "o", "requires": "landed-work", "cleared": True}
    assert foreign_landed_owners({"id": "E1", "external_gate": [gate]}, (), None) == ()


def test_drop_em_discharged_closes_the_foreign_row(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _e1(_gate()) + _C5)
    text = plan.read_text(encoding="utf-8")
    rows = load_rows(text).rows

    assert drop_em_discharged(plan, text, rows, ["E1", "C5"]) == ["C5"]


def test_drop_em_discharged_keeps_uncleared_foreign_row(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _e1(_gate(cleared=False)) + _C5)
    text = plan.read_text(encoding="utf-8")

    assert drop_em_discharged(plan, text, load_rows(text).rows, ["E1", "C5"]) == ["E1", "C5"]


def test_coded_or_withheld_counts_foreign_row_as_landed(tmp_path: Path) -> None:
    coded = "- id: C0\n  title: done\n  change_kind: code-edit\n  surface: a.py\n  disposition: coded\n"
    text = _plan(tmp_path, coded + _e1(_gate())).read_text(encoding="utf-8")

    assert coded_or_withheld(text, tmp_path) is True
    assert coded_or_withheld(text) is False
    own = _plan(tmp_path, coded + _e1(_gate(owner="own-repo")), name="own.md").read_text(encoding="utf-8")
    assert coded_or_withheld(own, tmp_path) is False


def test_cross_plan_chunk_edge_resolves_unheld(tmp_path: Path) -> None:
    _plan(tmp_path, _e1(_gate()), name="a.md")
    edge = (
        "  depends_on_plan:\n    - plan: a.md\n      chunk: E1\n      gate_kind: output-consumption-runtime\n"
    )
    row = "- id: B1\n  title: b\n  change_kind: code-edit\n  surface: pkg/b.py\n  writes:\n    - pkg/b.py\n" + edge
    rows, excl = _read(_plan(tmp_path, row, name="b.md"))

    assert [r.id for r in rows] == ["B1"] and not excl


def test_cross_plan_chunk_edge_holds_while_uncleared(tmp_path: Path) -> None:
    _plan(tmp_path, _e1(_gate(cleared=False)), name="a.md")
    edge = (
        "  depends_on_plan:\n    - plan: a.md\n      chunk: E1\n      gate_kind: output-consumption-runtime\n"
    )
    row = "- id: B1\n  title: b\n  change_kind: code-edit\n  surface: pkg/b.py\n  writes:\n    - pkg/b.py\n" + edge
    rows, excl = _read(_plan(tmp_path, row, name="b.md"))

    assert rows == [] and excl["B1"]["reason"] == "depends_on_plan"


def test_module_exports_reason_constant() -> None:
    assert spine_read.FOREIGN_LANDED_REASON == "foreign-landed"
