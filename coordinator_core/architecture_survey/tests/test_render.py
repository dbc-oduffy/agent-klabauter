"""Pins render_structure: determinism, marker handling, uncovered needs, index line."""
from __future__ import annotations

import copy
import json

from coordinator_core.architecture_survey import render
from coordinator_core.architecture_survey.contract import validate_structure
from pathlib import Path

TODAY = "2026-10-12"


def _need(payload=None, covered: bool = True, reason=None):
    return {"covered": covered, "door": "d" if covered else None, "calls": 1 if covered else 0,
            "reason": reason, "payload": payload if covered else None}


def _structure(behind: int = 0, file_index: bool = True, edges: bool = True):
    return {
        "run_id": "20261012T093000Z-ab12",
        "index": {"commit": "abc1234", "commits_behind": behind,
                  "state": "current" if behind == 0 else "behind", "dropped_paths": 0, "unindexed": []},
        "needs": {
            "system-map": _need({"systems": [{"name": "b"}, {"name": "a"}]}),
            "edges": _need({"edges": [{"from_system": "b", "to_system": "a", "weight": 7},
                                      {"from_system": "a", "to_system": "b", "weight": 2}],
                            "limits": {"excludes": "dynamic imports", "floor": "weight>=1"}},
                           covered=edges, reason="gap"),
            "file-index": _need([{"path": "z/two.py", "system": "b"}, {"path": "a/one.py", "system": "a"}],
                                covered=file_index, reason="gap"),
            "dead-paths": _need([]),
            "last-touch": _need(covered=False, reason="none"),
        },
        "systems": [{"name": "b", "file_count": 3, "line_count": 30, "fingerprint": "fb"},
                    {"name": "a", "file_count": 1, "line_count": 10, "fingerprint": "fa"}],
    }


def _snapshot(root):
    atlas = root / "docs" / "architecture"
    return {p.name: p.read_bytes() for p in sorted(atlas.iterdir())}


def test_block_records_line_counts_only_when_given() -> None:
    structure = {**_structure(), "systems": []}
    plain = render._block_text(structure)
    assert "a/one.py -> a\n" in plain and "Recorded:" not in plain and "unmapped:" not in plain
    counted = render._block_text(
        structure, line_counts={"a/one.py": 4, "z/two.py": 5, "u.py": 6}, unmapped=["u.py"]
    )
    assert "Recorded: 2 mapped files, 1 unmapped, 15 lines." in counted
    assert "```\na/one.py -> a 4\nz/two.py -> b 5\nunmapped: u.py 6\n```" in counted


def test_fixture_is_schema_valid() -> None:
    assert validate_structure(_structure()) == []


def test_two_renders_are_byte_identical(tmp_path: Path) -> None:
    render.render_structure(tmp_path, _structure(), today=TODAY)
    first = _snapshot(tmp_path)
    render.render_structure(tmp_path, _structure(), today=TODAY)
    assert _snapshot(tmp_path) == first
    assert b"\r" not in b"".join(first.values())


def test_text_outside_markers_survives_and_block_replaced(tmp_path: Path) -> None:
    atlas = tmp_path / "docs" / "architecture"
    atlas.mkdir(parents=True)
    old = f"head\n\n{render.BEGIN_MARKER}\nSTALE\n{render.END_MARKER}\n\ntail\n"
    (atlas / "file-index.md").write_text(old, encoding="utf-8", newline="\n")
    d = render.render_structure(tmp_path, _structure(), today=TODAY)
    text = (atlas / "file-index.md").read_text(encoding="utf-8")
    assert text.startswith("head\n\n") and text.endswith("\n\ntail\n")
    assert "STALE" not in text and "a/one.py -> a" in text
    assert "markers-added" not in d.evidence


def test_no_markers_gains_one_block_once(tmp_path: Path) -> None:
    atlas = tmp_path / "docs" / "architecture"
    atlas.mkdir(parents=True)
    (atlas / "file-index.md").write_text("# File Index\n\nprose\n", encoding="utf-8", newline="\n")
    d = render.render_structure(tmp_path, _structure(), today=TODAY)
    assert "markers-added" in d.evidence
    d2 = render.render_structure(tmp_path, _structure(), today=TODAY)
    text = (atlas / "file-index.md").read_text(encoding="utf-8")
    assert text.count(render.BEGIN_MARKER) == 1 and text.startswith("# File Index\n\nprose\n")
    assert "markers-added" not in d2.evidence


def test_uncovered_file_index_writes_counts_and_no_rows(tmp_path: Path) -> None:
    d = render.render_structure(tmp_path, _structure(file_index=False), today=TODAY)
    text = (tmp_path / "docs" / "architecture" / "file-index.md").read_text(encoding="utf-8")
    assert "| a | 1 | 10 |" in text
    assert " -> " not in text and "```" not in text
    assert "file-index uncovered" in d.evidence


def test_uncovered_edges_leaves_matrix_byte_identical(tmp_path: Path) -> None:
    render.render_structure(tmp_path, _structure(), today=TODAY)
    before = (tmp_path / "docs" / "architecture" / "connectivity-matrix.md").read_bytes()
    d = render.render_structure(tmp_path, _structure(edges=False), today="2027-01-01")
    assert (tmp_path / "docs" / "architecture" / "connectivity-matrix.md").read_bytes() == before
    assert "edges uncovered" in d.evidence


def test_uncovered_edges_creates_no_matrix(tmp_path: Path) -> None:
    render.render_structure(tmp_path, _structure(edges=False), today=TODAY)
    assert not (tmp_path / "docs" / "architecture" / "connectivity-matrix.md").exists()


def test_behind_line_carries_commit_and_count(tmp_path: Path) -> None:
    render.render_structure(tmp_path, _structure(behind=12), today=TODAY)
    atlas = tmp_path / "docs" / "architecture"
    for name in ("connectivity-matrix.md", "file-index.md"):
        assert "Structure as of index commit abc1234, 12 commits behind HEAD" in (atlas / name).read_text(encoding="utf-8")
    render.render_structure(tmp_path, _structure(behind=0), today=TODAY)
    assert "Structure as of index commit abc1234, current" in (atlas / "file-index.md").read_text(encoding="utf-8")


def test_matrix_name_order_floor_and_fingerprints(tmp_path: Path) -> None:
    s = _structure()
    s["systems"] = list(reversed(s["systems"]))
    render.render_structure(tmp_path, s, today=TODAY)
    atlas = tmp_path / "docs" / "architecture"
    matrix = (atlas / "connectivity-matrix.md").read_text(encoding="utf-8")
    assert matrix.startswith(f"---\nlast_mapped: {TODAY}\n---\n")
    assert "| a | . | 2 |" in matrix and "| b | 7 | . |" in matrix
    assert "`floor`: weight>=1" in matrix
    fp = json.loads((atlas / "structure-fingerprint.json").read_text(encoding="utf-8"))
    assert fp == {"index_commit": "abc1234", "systems": {"a": "fa", "b": "fb"}}


def test_both_pages_carry_a_generated_by_header(tmp_path: Path) -> None:
    render.render_structure(tmp_path, _structure(), today=TODAY)
    atlas = tmp_path / "docs" / "architecture"
    for name in ("connectivity-matrix.md", "file-index.md"):
        assert render.GENERATED_BY in (atlas / name).read_text(encoding="utf-8")


def test_file_index_renders_from_rows_alone_when_system_map_and_systems_are_absent(tmp_path: Path) -> None:
    s = _structure()
    s["needs"]["system-map"] = _need(covered=False, reason="gap")
    s["systems"] = []
    s["index"] = _unmeasured_index("rag-unavailable")
    d = render.render_structure(tmp_path, s, today=TODAY)
    text = (tmp_path / "docs" / "architecture" / "file-index.md").read_text(encoding="utf-8")
    assert "| a | 1 |" in text and "| b | 1 |" in text and "a/one.py -> a" in text
    assert "Lines" not in text and "commits behind" not in text
    assert "file-index.md" in d.evidence


def _unmeasured_index(reason: str) -> dict:
    return {"commit": None, "commits_behind": None, "state": "unmeasured",
            "dropped_paths": None, "unindexed": None, "reason": reason}


def test_unmeasured_index_names_reason_and_writes_null_commit(tmp_path: Path) -> None:
    s = _structure()
    s["index"] = _unmeasured_index("door-pending: waited 20s")
    assert validate_structure(s) == []
    render.render_structure(tmp_path, s, today=TODAY)
    atlas = tmp_path / "docs" / "architecture"
    for name in ("connectivity-matrix.md", "file-index.md"):
        text = (atlas / name).read_text(encoding="utf-8")
        assert "Structure from an unmeasured index: door-pending: waited 20s." in text
        assert "current" not in text and "None" not in text
    assert "| System | Files | Lines (symbol spans) |" in (atlas / "file-index.md").read_text(encoding="utf-8")
    fp = json.loads((atlas / "structure-fingerprint.json").read_text(encoding="utf-8"))
    assert fp["index_commit"] is None


def test_file_index_untouched_when_system_map_and_file_index_both_uncovered(tmp_path: Path) -> None:
    s = _structure(file_index=False)
    s["needs"]["system-map"] = _need(covered=False, reason="gap")
    d = render.render_structure(tmp_path, s, today=TODAY)
    assert not (tmp_path / "docs" / "architecture" / "file-index.md").exists()
    assert "file-index.md untouched" in d.evidence


def test_system_symbols_carry_sym_tag_only_when_resolved(tmp_path: Path) -> None:
    s = _structure()
    s["systems"][0]["symbols"] = [
        {"qualified_name": "b.mod.fn", "sym": "scip-python python p 0.1 `b.mod`/fn()."},
        {"qualified_name": "b.mod.gone"},
    ]
    render.render_structure(tmp_path, s, today=TODAY)
    text = (tmp_path / "docs" / "architecture" / "file-index.md").read_text(encoding="utf-8")
    assert "- b: `b.mod.fn` [sym: scip-python python p 0.1 `b.mod`/fn().]" in text
    assert "- b: `b.mod.gone`\n" in text


def test_structure_not_mutated(tmp_path: Path) -> None:
    s = _structure()
    before = copy.deepcopy(s)
    render.render_structure(tmp_path, s, today=TODAY)
    assert s == before


def test_render_emits_system_symbols_from_the_example_retrieval_repo_store(tmp_path: Path) -> None:
    from coordinator_core.symbol_knowledge.tests.test_anchors import _store

    _store(tmp_path, [("z/two.py", "fn", "function", "", "scip fn")])
    render.render_structure(tmp_path, _structure(), today=TODAY)
    text = (tmp_path / "docs" / "architecture" / "file-index.md").read_text(encoding="utf-8")
    assert "- b: `fn` [sym: scip fn]" in text
    assert "- a:" not in text
    assert text.count("[sym:") == 1
