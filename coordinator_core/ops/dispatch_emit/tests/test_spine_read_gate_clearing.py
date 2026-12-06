
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from pathlib import Path

_HEADER = "# fixture plan\n\n## Tasks\n\n"


def _write_plan(tmp_path, body: str):
    path = tmp_path / "plan.md"
    path.write_text(_HEADER + "```yaml plan-tasks\n" + body + "\n```\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("case_id", "gate_entry_yaml", "expect_dispatchable"),
    [
        (
            "closure_evidence-truthy-no-cleared-key",
            """      condition: their thing must ship first
      blocks: execution
      closure_evidence: >-
        Not yet received.
""",
            # This is the defect row (AC1): presence of closure_evidence
            # alone used to clear the gate (ADMITTED). It must now withhold.
            False,
        ),
        (
            "closure_evidence-truthy-cleared-false",
            """      condition: their thing must ship first
      blocks: execution
      cleared: false
      closure_evidence: >-
        Not yet received.
""",
            False,
        ),
        (
            "no-closure-evidence-at-all",
            """      condition: their thing must ship first
      blocks: execution
""",
            False,
        ),
        (
            "cleared-true-no-evidence-named",
            """      condition: their thing must ship first
      blocks: execution
      cleared: true
""",
            True,
        ),
    ],
)
def test_four_clearing_shapes(tmp_path: Path, case_id, gate_entry_yaml, expect_dispatchable) -> None:
    body = (
        "- id: C1\n"
        f"  title: {case_id}\n"
        "  surface: some/surface\n"
        "  external_gate:\n"
        "    - owner_repo: some-other-repo\n"
        f"{gate_entry_yaml}"
    )
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == ({"C1"} if expect_dispatchable else set())


def test_blocks_ac_closure_never_withholds_regardless_of_cleared(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: only an acceptance criterion is gated
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship before the AC can close
      blocks: ac-closure
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == {"C1"}


@pytest.mark.parametrize("blocks_value", [None, "typo-value"])
def test_absent_or_unrecognized_blocks_resolves_to_execution_and_withholds(
    tmp_path: Path, blocks_value
) -> None:
    blocks_line = "" if blocks_value is None else f"      blocks: {blocks_value}\n"
    body = (
        "- id: C1\n"
        "  title: fail-closed blocks, no cleared-true key\n"
        "  surface: some/surface\n"
        "  external_gate:\n"
        "    - owner_repo: some-other-repo\n"
        "      condition: their thing must ship first\n"
        f"{blocks_line}"
    )
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def _klabauter_gated(writes: list[str]) -> str:
    return (
        "- id: C1\n"
        "  title: mirror row\n"
        "  surface: some/surface\n"
        "  writes:\n"
        + "".join(f"    - '{w}'\n" for w in writes)
        + "  external_gate:\n"
        "    - owner_repo: agent-klabauter\n"
        "      requires: commit-in-owner-repo\n"
        "      condition: land in klabauter\n"
        "      blocks: execution\n"
    )


@pytest.mark.parametrize(
    "writes",
    [
        ["C:/dev/agent-klabauter/coordinator/bin/x.py", "C:/dev/agent-klabauter/coordinator/bin/tests/t.py"],
        [r"C:\dev\agent-klabauter\coordinator\bin\x.py"],
        ["/home/u/agent-klabauter/coordinator/bin/x.py"],
        ["coordinator/bin/x.py"],
    ],
)
def test_mirror_only_klabauter_gate_is_dropped_and_writes_resolve_to_agent_klabauter(tmp_path: Path, writes) -> None:
    rows = read_spine(_write_plan(tmp_path, _klabauter_gated(writes)))

    assert [r.id for r in rows] == ["C1"]
    assert all(w.startswith("coordinator/bin/") for w in rows[0].writes)


def test_klabauter_only_path_keeps_the_gate_and_withholds(tmp_path: Path) -> None:
    body = _klabauter_gated(
        ["C:/dev/agent-klabauter/coordinator/bin/x.py", "C:/dev/agent-klabauter/README.md"]
    )

    assert read_spine(_write_plan(tmp_path, body)) == []
