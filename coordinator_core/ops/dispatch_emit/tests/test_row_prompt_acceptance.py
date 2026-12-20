"""A row's `acceptance` reaches its worker prompt verbatim, once, on the excerpt and bare paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.emit import (
    _WORKFLOW_SCRIPT_BYTE_CAP,
    NoWavesError,
    _bare_excerpts,
    _row_excerpts_for,
    _row_prompt,
    compose_script,
    emit_script,
)
from coordinator_core.ops.dispatch_emit.executor_economy import EXCERPT_MAX_BYTES
from coordinator_core.ops.dispatch_emit.row_excerpts import ACCEPTANCE_LABEL, excerpt_block
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.dispatch_emit.tests.conftest import (
    _V5_ROSTER_FRAGMENT,
    _V5_STAGE_SCHEMAS,
    REVIEW_KW,
)
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow, build_waves

ACC = "Zebra-quartz acceptance: the frobnicator returns 7 when `pytest tests/test_frob.py` passes."
OLD_SENTENCE = "Its `body`, `writes` and `depends_on` are pinned below"
NEW_SENTENCE = "Its `body`, `writes`, `depends_on` and `acceptance` are pinned below"
SRC = "def frob():\n    return 7\n\n\ndef other():\n    return 8\n"


def _plan(tmp_path: Path, acceptance: str | None) -> Path:
    acc = ""
    if acceptance is not None:
        acc = "  acceptance: >-\n" + "".join(f"    {ln}\n" for ln in acceptance.splitlines())
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "frob.py").write_text(SRC, encoding="utf-8")
    plan = tmp_path / "plan.md"
    plan.write_text(
        "# fixture plan\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: frob row\n  change_kind: code-edit\n  surface: src\n"
        "  writes:\n    - src/frob.py\n"
        f"{acc}"
        "  body: |\n    Change frob please.\n"
        "```\n",
        encoding="utf-8",
    )
    return plan


def _row(plan: Path) -> WaveRow:
    return build_waves(read_spine(plan))[0][0]


def _script(plan: Path, root) -> str:
    return emit_script(
        plan, repo_root=root, findings_out=[], review_roster_fragment=_V5_ROSTER_FRAGMENT,
        review_stage_schemas=_V5_STAGE_SCHEMAS,
    )


def test_acceptance_survives_the_spine_and_wave_row(tmp_path: Path) -> None:
    assert _row(_plan(tmp_path, ACC)).acceptance == ACC
    assert _row(_plan(tmp_path, None)).acceptance == ""


def test_emitted_script_with_a_repo_shows_acceptance_once(tmp_path: Path) -> None:
    script = _script(_plan(tmp_path, ACC), tmp_path)
    assert script.count(ACC) == 1
    assert script.count(ACCEPTANCE_LABEL) == 1
    assert NEW_SENTENCE in script and OLD_SENTENCE not in script


def test_emitted_script_without_a_repo_shows_acceptance_once(tmp_path: Path) -> None:
    script = _script(_plan(tmp_path, ACC), None)
    assert script.count(ACC) == 1
    assert NEW_SENTENCE in script


def test_bare_prompt_shows_acceptance_once(tmp_path: Path) -> None:
    row = _row(_plan(tmp_path, ACC))
    prompt = _row_prompt(row, "plan.md")
    assert prompt.count(ACC) == 1
    assert NEW_SENTENCE in prompt
    assert _bare_excerpts(row).endswith(f"{ACCEPTANCE_LABEL}\n{ACC}")


def test_row_without_acceptance_is_unchanged(tmp_path: Path) -> None:
    plan = _plan(tmp_path, None)
    row = _row(plan)
    prompt = _row_prompt(row, "plan.md")
    assert ACCEPTANCE_LABEL not in prompt and "acceptance`" not in prompt
    assert OLD_SENTENCE in prompt
    assert excerpt_block("b", [], tmp_path, "h", {}) == excerpt_block("b", [], tmp_path, "h", {}, acceptance="")
    assert excerpt_block("b", [], tmp_path, "h", {}, acceptance="  \n") == excerpt_block("b", [], tmp_path, "h", {})
    script = _script(plan, tmp_path)
    assert ACCEPTANCE_LABEL not in script and OLD_SENTENCE in script


def test_acceptance_longer_than_the_excerpt_cap_is_whole_and_spans_stay(tmp_path: Path) -> None:
    long_acc = " ".join(f"Criterion {i} holds." for i in range(1, 600))
    assert len(long_acc.encode("utf-8")) > EXCERPT_MAX_BYTES
    plan = _plan(tmp_path, long_acc)
    row = _row(plan)
    assert row.acceptance == long_acc
    block = _row_excerpts_for(tmp_path, "abc123", {}, [row], str(plan))(row)
    assert block.count(long_acc) == 1
    assert "src/frob.py: frob L1-" in block
    assert block.index("src/frob.py") < block.index(ACCEPTANCE_LABEL)
    assert "Criterion 599 holds." in block


def test_a_custom_excerpt_without_acceptance_does_not_claim_it(tmp_path: Path) -> None:
    row = _row(_plan(tmp_path, ACC))
    prompt = _row_prompt(row, "plan.md", excerpts="## Row excerpts\ncustom")
    assert OLD_SENTENCE in prompt and ACC not in prompt


def test_script_byte_cap_still_refuses_an_over_cap_script() -> None:
    rows = [
        [
            WaveRow(
                id=f"C{i}", title=f"t{i}", surface="x", writes=[f"src/f{i}.py"], reads=[],
                depends_on=[], acceptance=ACC,
            )
        ]
        for i in range(1500)
    ]
    with pytest.raises(NoWavesError) as excinfo:
        compose_script(rows, name="big", description="oversized", **REVIEW_KW)
    assert str(_WORKFLOW_SCRIPT_BYTE_CAP) in str(excinfo.value)
