"""An external_gate whose named receipt exists on disk counts as cleared; the text alone never does."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.spine_read import (
    _has_uncleared_execution_gate,
    read_spine,
)

_SLUG = "doe-mise-i21-landed"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _plan(root: Path, gate_extra: str) -> Path:
    path = root / "plan.md"
    path.write_text(
        "# plan\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: P3\n"
        "  title: gated row\n"
        "  surface: some/surface\n"
        "  external_gate:\n"
        "    - owner_repo: doe\n"
        "      condition: DoE actions I21\n"
        "      blocks: execution\n"
        f"{gate_extra}"
        "```\n",
        encoding="utf-8",
    )
    return path


def _receipt(root: Path, slug: str = _SLUG) -> None:
    sent = root / ".coordinator-local" / "memo-outbox" / "sent"
    sent.mkdir(parents=True)
    (sent / f"{slug}.md").write_text("sent\n", encoding="utf-8")


def test_receipt_on_disk_clears_the_gate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _receipt(root)
    plan = _plan(root, f"      receipt: {_SLUG}\n")
    assert {r.id for r in read_spine(plan)} == {"P3"}


def test_named_receipt_absent_still_withholds(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(root, f"      receipt: {_SLUG}\n")
    assert {r.id for r in read_spine(plan)} == set()


def test_closure_evidence_text_without_receipt_never_clears(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    plan = _plan(root, f"      closure_evidence: {_SLUG} landed\n")
    assert {r.id for r in read_spine(plan)} == set()


def test_gate_naming_no_slug_withholds_even_with_other_receipts(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _receipt(root)
    plan = _plan(root, "")
    assert {r.id for r in read_spine(plan)} == set()


def test_predicate_without_root_ignores_receipts(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _receipt(root)
    raw = {"external_gate": [{"receipt": _SLUG, "blocks": "execution"}]}
    assert _has_uncleared_execution_gate(raw) is True
    assert _has_uncleared_execution_gate(raw, (), root) is False


def test_string_gate_cleared_by_its_receipt_only(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    raw = {"external_gate": [_SLUG]}
    assert _has_uncleared_execution_gate(raw, (), root) is True
    _receipt(root)
    assert _has_uncleared_execution_gate(raw, (), root) is False
