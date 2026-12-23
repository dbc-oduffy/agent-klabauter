"""`records.query` returns flat, sharded and moved records of each month tree exactly once."""
from __future__ import annotations

import re

import pytest

from coordinator_core.ops import records_query
from coordinator_core.session import output_tree_layout

_DOC = "---\ntitle: t\ncreated: 2026-01-02\nstatus: active\n---\n\nbody\n"
_LEDGER = "---\ncreated: 2026-01-02\nstatus: active\n---\n\n## Session Ledger\n\n| Field | Value |\n|---|---|\n| session | s1 |\n"
_YAML = "title: t\ncreated: 2026-01-02\nstatus: active\n"


def _query(root, record_type):
    result = records_query._handler(
        {"type": record_type, "format": "paths", "limit": 0}, repo_root=root / ".git"
    )
    return sorted(p for p in result["records"].split("\n") if p)


@pytest.mark.parametrize(
    "record_type,tree,suffix,text,fragment",
    [
        ("plan", "docs/plans", ".md", _DOC, ""),
        ("handoff", "state/handoffs", ".md", _DOC, ""),
        ("handoff-ledger", "state/handoffs", ".md", _LEDGER, "#ledger-0"),
        ("sizing-object", "state/sizings", ".yaml", _YAML, ""),
    ],
)
def test_flat_sharded_and_moved_records_listed_once(tmp_path, record_type, tree, suffix, text, fragment):
    (tmp_path / ".git").mkdir()
    base = tmp_path / tree
    for sub in ("2026-01", ".archive", "drafts"):
        (base / sub).mkdir(parents=True)
    for rel in (
        "2026-01-01-flat",
        "2026-01/2026-01-02-sharded",
        "2026-01-03-moved",
        ".archive/2026-01-04-archived",
        "drafts/2026-01-05-draft",
    ):
        (base / f"{rel}{suffix}").write_text(text, encoding="utf-8")

    def expected(*rels):
        return [f"{tree}/{rel}{suffix}{fragment}" for rel in rels]

    assert _query(tmp_path, record_type) == expected(
        "2026-01-01-flat", "2026-01-03-moved", "2026-01/2026-01-02-sharded"
    )

    (base / f"2026-01-03-moved{suffix}").rename(base / "2026-01" / f"2026-01-03-moved{suffix}")

    assert _query(tmp_path, record_type) == expected(
        "2026-01-01-flat", "2026-01/2026-01-02-sharded", "2026-01/2026-01-03-moved"
    )


def test_every_single_level_type_on_a_month_tree_lists_its_month_folders():
    month_trees = set(output_tree_layout.trees())
    missing = []
    for record_type, glob in records_query._TYPE_TO_GLOB.items():
        if record_type in records_query._WILDCARD_DIR_TYPES:
            continue
        folder = glob.rpartition("/")[0]
        brace = re.fullmatch(r"(.*)\{([^{}/]+)\}(.*)", folder)
        folders = [folder] if brace is None else [
            f"{brace[1]}{alt}{brace[3]}" for alt in brace[2].split(",")
        ]
        if month_trees.intersection(folders) and record_type not in records_query._MONTH_LISTED_TYPES:
            missing.append(record_type)

    assert missing == []
