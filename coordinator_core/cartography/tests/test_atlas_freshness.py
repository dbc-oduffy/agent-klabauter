"""Spawn-free unit tests for atlas_freshness: plan_repair, apply_repair and the acted ledger."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.cartography import atlas_freshness as af
from coordinator_core.cartography.atlas_freshness import (
    ACTED_LEDGER_RELPATH,
    ActedFact,
    RepairPlan,
    apply_repair,
    plan_repair,
    read_acted,
    record_acted,
)

_FILE_INDEX = """\
---
last_mapped: 2026-08-06
---

# File index

## Directory → system

### cartography — atlas tooling

`coordinator_core/cartography/`
"""

_PAGE = "docs/architecture/systems/cartography.md"
_PAGE_TEXT = "---\nsystem: cartography\nfiles: 7\nlines: 10\n---\n\n# cartography\n\nprose 7 files\n"


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _atlas(root: Path) -> None:
    _write(root, "docs/architecture/file-index.md", _FILE_INDEX)
    _write(root, _PAGE, _PAGE_TEXT)


@pytest.fixture
def no_spawn(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)


def test_covered_additions_and_deletions_record_no_fact(tmp_path, no_spawn):
    _atlas(tmp_path)
    a, d = "coordinator_core/cartography/new_mod.py", "coordinator_core/cartography/old.py"
    assert plan_repair(tmp_path, [a, d], {d}, {a}) == []


def test_modified_covered_path_is_content_drift(tmp_path, no_spawn):
    _atlas(tmp_path)
    p = "coordinator_core/cartography/tree.py"
    facts = plan_repair(tmp_path, [p], set())
    assert [(f.page, f.kind) for f in facts] == [(_PAGE, "content_drift")]
    assert p in facts[0].detail and facts[0].at


def test_uncovered_source_candidate_is_flagged(tmp_path, no_spawn):
    _atlas(tmp_path)
    p = "coordinator_core/mystery_pkg/thing.py"
    facts = plan_repair(tmp_path, [p], set(), {p})
    assert [f.kind for f in facts] == ["uncovered"]
    assert p in facts[0].detail


def test_non_candidates_are_ignored(tmp_path, no_spawn):
    _atlas(tmp_path)
    paths = [
        "coordinator_core/cartography/tests/test_x.py",
        "coordinator_core/cartography/readme.md",
        "state/handoffs/x.py",
    ]
    assert plan_repair(tmp_path, paths, set(), set(paths)) == []


def test_unreadable_atlas_is_empty(tmp_path, no_spawn):
    p = "coordinator_core/cartography/new_mod.py"
    assert plan_repair(tmp_path, [p], set(), {p}) == []


def test_missing_package_table_section_is_empty_and_never_uncovered(tmp_path, no_spawn):
    _write(tmp_path, "docs/architecture/file-index.md", "---\nlast_mapped: 2026-08-06\n---\n\n# File index\n")
    _write(tmp_path, _PAGE, _PAGE_TEXT)
    p = "coordinator_core/anything/new_mod.py"
    assert plan_repair(tmp_path, [p], set(), {p}) == []


def test_windows_separators_are_normalised(tmp_path, no_spawn):
    _atlas(tmp_path)
    p = "coordinator_core\\cartography\\tree.py"
    facts = plan_repair(tmp_path, [p], set())
    assert [f.detail for f in facts] == ["coordinator_core/cartography/tree.py"]


def test_recorded_files_count_reads_only_the_frontmatter():
    assert af.recorded_files_count(_PAGE_TEXT.encode()) == 7
    assert af.recorded_files_count(b"---\nsystem: x\n---\nfiles: 3\n") is None


def test_with_page_counts_sets_both_frontmatter_counts_only():
    page = _PAGE_TEXT.replace("\n", "\r\n").encode()
    want = page.replace(b"files: 7", b"files: 8").replace(b"lines: 10", b"lines: 11")
    assert af.with_page_counts(page, 8, 11) == want
    assert af.with_page_counts(page, 7, 10) is None


def test_with_page_counts_adds_no_field_a_page_lacks():
    assert af.with_page_counts(b"---\nsystem: x\nfiles: 1\n---\n", 2, 9) == b"---\nsystem: x\nfiles: 2\n---\n"
    assert af.with_page_counts(b"---\nsystem: x\nlines: 1\n---\n", 2, 9) is None


def test_apply_repair_without_a_git_index_treats_page_as_dirty(tmp_path):
    _atlas(tmp_path)
    assert apply_repair(tmp_path, [RepairPlan(_PAGE, 8)]) == []
    assert (tmp_path / _PAGE).read_text(encoding="utf-8") == _PAGE_TEXT


def test_ledger_roundtrip_newest_per_page_wins(tmp_path):
    record_acted(tmp_path, [ActedFact("p1", "", "content_drift", "a", "2026-11-01")], "sha1")
    record_acted(tmp_path, [ActedFact("p1", "", "uncovered", "b"), ActedFact("p2", "", "content_drift", "c")], "sha2")
    got = read_acted(tmp_path)
    assert set(got) == {"p1", "p2"}
    assert (got["p1"].kind, got["p1"].sha) == ("uncovered", "sha2")
    assert got["p1"].at != ""
    assert (tmp_path / ACTED_LEDGER_RELPATH).read_text(encoding="utf-8").count("\n") == 3


def test_fact_with_own_sha_keeps_it(tmp_path):
    record_acted(tmp_path, [ActedFact("p", "own", "page_dirty", "")], "other")
    assert read_acted(tmp_path)["p"].sha == "own"


def test_read_acted_absent_ledger_is_empty(tmp_path):
    assert read_acted(tmp_path) == {}


def test_read_acted_skips_malformed_lines(tmp_path):
    ledger = tmp_path / ACTED_LEDGER_RELPATH
    ledger.parent.mkdir(parents=True)
    ledger.write_text('not json\n{"page": "p"}\n{"page":"q","sha":"s","kind":"k","detail":"d","at":"2026-11-01"}\n', encoding="utf-8")
    assert list(read_acted(tmp_path)) == ["q"]


def test_record_acted_empty_creates_nothing(tmp_path):
    record_acted(tmp_path, [], "sha")
    assert not (tmp_path / ACTED_LEDGER_RELPATH).exists()


def test_module_exports_contract():
    assert af.ACTED_LEDGER_RELPATH == ".coordinator-local/freshness/atlas-acted.jsonl"
