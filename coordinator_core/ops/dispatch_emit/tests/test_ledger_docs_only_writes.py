"""A row whose writes are docs or data only needs no test run; any testable write still does."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON, stale_tests_refusal


def _write(root, rel):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")


def test_markdown_only_row_is_met_without_a_test_run(tmp_path):
    _write(tmp_path, "corpus/knowledge/page.md")
    assert stale_tests_refusal(tmp_path, ["corpus/knowledge/page.md"], {}, "run-1") is None


def test_docs_and_data_mix_is_met_without_a_test_run(tmp_path):
    for rel in ("a.md", "b.txt", "c.rst"):
        _write(tmp_path, rel)
    assert stale_tests_refusal(tmp_path, ["a.md", "b.txt", "c.rst"], {}, "run-1") is None


def test_python_write_alongside_markdown_still_needs_a_test_run(tmp_path):
    for rel in ("a.md", "mod.py"):
        _write(tmp_path, rel)
    assert stale_tests_refusal(tmp_path, ["a.md", "mod.py"], {}, "run-1").startswith(STALE_TESTS_REASON)


def test_python_only_row_still_needs_a_test_run(tmp_path):
    _write(tmp_path, "mod.py")
    assert stale_tests_refusal(tmp_path, ["mod.py"], {}, "run-1").startswith(STALE_TESTS_REASON)
