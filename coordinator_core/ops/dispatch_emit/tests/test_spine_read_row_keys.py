"""spine_read reads a row's model tag, refuses an unknown one, and warns on unread row keys."""

from __future__ import annotations

import json
import logging

import pytest

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.spine_read import (
    KNOWN_ROW_KEYS,
    ROW_KEY_ALIASES,
    InvalidFieldTypeError,
    read_spine,
)
from pathlib import Path

PLAN_REL = "docs/plans/2026-10-01-keys.md"


def _plan(tmp_path, extra: str, rid: str = "C1", agent_type: str = "coordinator:executor"):
    body = (
        f"- id: {rid}\n  title: row\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        f"  writes:\n    - pkg/a.py\n  agent_type: {agent_type}\n{extra}"
    )
    plan = (
        "---\ndeliverable_id: dlv-keys-abc123\n---\n# Keys\n\n## Tasks\n\n```yaml plan-tasks\n"
        + body + "```\n"
    )
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    path = tmp_path / PLAN_REL
    path.write_text(plan, encoding="utf-8", newline="\n")
    return path


def test_model_alias_reaches_the_emitter_row(tmp_path: Path) -> None:
    _plan(tmp_path, "  model: opus\n  effort: high\n")
    assert read_spine(tmp_path / PLAN_REL)[0].agent_model == "opus"


def test_model_alias_stages_opus_row_for_unpinned_type(tmp_path: Path) -> None:
    _plan(tmp_path, "  model: opus\n  effort: high\n", agent_type="coordinator:workflow-maker")
    m = stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    assert m.rows[0].model == "opus"


def test_untagged_row_keeps_default(tmp_path: Path) -> None:
    _plan(tmp_path, "")
    assert read_spine(tmp_path / PLAN_REL)[0].agent_model is None


def test_unknown_model_refused_naming_row(tmp_path: Path) -> None:
    _plan(tmp_path, "  model: gpt5\n")
    with pytest.raises(InvalidFieldTypeError, match="C1"):
        read_spine(tmp_path / PLAN_REL)


def test_conflicting_model_tags_refused(tmp_path: Path) -> None:
    _plan(tmp_path, "  model: opus\n  agent_model: sonnet\n")
    with pytest.raises(InvalidFieldTypeError, match="C1"):
        read_spine(tmp_path / PLAN_REL)


def test_unknown_key_stages_with_warning_naming_key_and_row(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _plan(tmp_path, "  mystery_knob: 1\n")
    with caplog.at_level(logging.WARNING):
        rows = read_spine(tmp_path / PLAN_REL)
    assert [r.id for r in rows] == ["C1"]
    assert any("mystery_knob" in r.getMessage() and "'C1'" in r.getMessage() for r in caplog.records)


def test_known_key_does_not_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _plan(tmp_path, "  model: opus\n")
    with caplog.at_level(logging.WARNING):
        read_spine(tmp_path / PLAN_REL)
    assert not any("does not read" in r.getMessage() for r in caplog.records)


def test_disjoint_parallel_true_reaches_the_emitter_row_without_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _plan(tmp_path, "  disjoint_parallel: true\n")
    with caplog.at_level(logging.WARNING):
        rows = read_spine(tmp_path / PLAN_REL)
    assert rows[0].disjoint_parallel is True
    assert not any("does not read" in r.getMessage() for r in caplog.records)


def test_disjoint_parallel_absent_defaults_false(tmp_path: Path) -> None:
    _plan(tmp_path, "")
    assert read_spine(tmp_path / PLAN_REL)[0].disjoint_parallel is False


def test_em_run_with_needs_slot_is_a_known_key_and_reads_without_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # em_run withholds only a non-code row; a code deliverable routes to an executor regardless.
    path = _plan(tmp_path, "  em_run: true\n  needs_slot: true\n")
    path.write_text(
        path.read_text(encoding="utf-8").replace("pkg/a.py", "docs/a.md").replace("code-edit", "doc-edit"),
        encoding="utf-8", newline="\n",
    )
    with caplog.at_level(logging.WARNING):
        rows = read_spine(tmp_path / PLAN_REL)
    assert rows == []  # an em_run row is the EM's, so it is withheld from the dispatched rows
    assert not any("em_run" in r.getMessage() for r in caplog.records)


def test_em_run_passes_the_mise_prep_spine_check() -> None:
    from coordinator_core.ops.dispatch_emit import spine_read

    plan = (
        "---\ndeliverable_id: dlv-keys-abc123\n---\n# Keys\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: P1\n  title: row\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        "  writes:\n    - pkg/a.py\n  em_run: true\n  needs_slot: true\n```\n"
    )
    result = spine_read.load_rows_memo(plan)
    unknown = sorted(k for r in result.rows for k in r if k not in KNOWN_ROW_KEYS)
    assert unknown == []
    assert "em_run" in KNOWN_ROW_KEYS


def test_stage_role_is_a_known_key_and_does_not_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _plan(tmp_path, "  stage_role: scout\n")
    with caplog.at_level(logging.WARNING):
        rows = read_spine(tmp_path / PLAN_REL)
    assert rows[0].stage_role == "scout"
    assert not any("does not read" in r.getMessage() for r in caplog.records)


def test_exports_for_readiness_consumers() -> None:
    assert ROW_KEY_ALIASES["model"] == "agent_model"
    assert {"model", "agent_model", "effort"} <= KNOWN_ROW_KEYS


def test_box_requires_is_a_known_key_and_does_not_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert "box_requires" in KNOWN_ROW_KEYS
    _plan(tmp_path, "  box_requires:\n    settings_keys: []\n")
    with caplog.at_level(logging.WARNING):
        read_spine(tmp_path / PLAN_REL)
    assert not any("does not read" in r.getMessage() for r in caplog.records)


def test_a_row_key_the_emitter_consumes_is_not_warned(tmp_path: Path, caplog) -> None:
    _plan(tmp_path, "  expect_partial: true\n")
    with caplog.at_level(logging.WARNING):
        read_spine(tmp_path / PLAN_REL)
    assert "expect_partial" not in caplog.text


def test_scratch_outputs_reach_the_emitter_row_and_stay_out_of_writes(tmp_path: Path, caplog) -> None:
    assert "scratch_outputs" in KNOWN_ROW_KEYS
    _plan(tmp_path, "  scratch_outputs:\n    - run_dir:replay/inputs.json\n    - scratch_root:7bda19/m.json\n")
    with caplog.at_level(logging.WARNING):
        row = read_spine(tmp_path / PLAN_REL)[0]
    assert [(o.root, o.rel) for o in row.scratch_outputs] == [
        ("run_dir", "replay/inputs.json"),
        ("scratch_root", "7bda19/m.json"),
    ]
    assert row.writes == ["pkg/a.py"]
    assert row.writes_under == ()
    assert "scratch_outputs" not in caplog.text


def test_runtime_writes_is_a_known_row_key_and_a_relative_entry_is_refused(tmp_path: Path, caplog) -> None:
    assert "runtime_writes" in KNOWN_ROW_KEYS
    _plan(tmp_path, "  runtime_writes:\n    - /abs/out/m.json\n")
    with caplog.at_level(logging.WARNING):
        row = read_spine(tmp_path / PLAN_REL)[0]
    assert row.runtime_writes == ("/abs/out/m.json",)
    assert "runtime_writes" not in caplog.text
    _plan(tmp_path, "  runtime_writes:\n    - rel/m.json\n")
    with pytest.raises(InvalidFieldTypeError, match="C1"):
        read_spine(tmp_path / PLAN_REL)


_ARTIFACT_YAML = (
    "  artifact_outputs:\n"
    "    - produce: run_dir:out/r.html\n"
    "      deliver_to: desktop:r/r.html\n"
    "      authority:\n"
    "        sizing: state/sizings/x.yaml\n"
    "        row: R1\n"
    "        quote: to my Desktop\n"
    "        destination: desktop:r/r.html\n"
)


def test_artifact_outputs_reach_the_emitter_row_and_stay_out_of_writes(tmp_path: Path, caplog) -> None:
    assert "artifact_outputs" in KNOWN_ROW_KEYS
    _plan(tmp_path, _ARTIFACT_YAML)
    with caplog.at_level(logging.WARNING):
        row = read_spine(tmp_path / PLAN_REL)[0]
    (out,) = row.artifact_outputs
    assert (out.produce.root, out.produce.rel, out.root, out.rel) == ("run_dir", "out/r.html", "desktop", "r/r.html")
    assert row.writes == ["pkg/a.py"]
    assert "artifact_outputs" not in caplog.text


def test_artifact_outputs_reach_the_wave_row(tmp_path: Path) -> None:
    _plan(tmp_path, _ARTIFACT_YAML)
    from coordinator_core.ops.dispatch_emit.wave_map import build_waves

    waves = build_waves(read_spine(tmp_path / PLAN_REL))
    assert waves[0][0].artifact_outputs[0].rel == "r/r.html"


def test_an_artifact_output_without_authority_is_refused_naming_row(tmp_path: Path) -> None:
    _plan(tmp_path, "  artifact_outputs:\n    - produce: run_dir:o.html\n      deliver_to: desktop:o.html\n", rid="C7")
    with pytest.raises(InvalidFieldTypeError) as ei:
        read_spine(tmp_path / PLAN_REL)
    assert "C7" in str(ei.value) and "authority-missing" in str(ei.value)


@pytest.mark.parametrize(
    "entry",
    ["replay/inputs.json", "run_dir:/abs/x", "run_dir:a/../b", "run_dir:" + "Q" + ":/x","scratch_root:\\\\x", "bogus:x"],
)
def test_a_malformed_scratch_output_is_refused_naming_row_and_entry(tmp_path: Path, entry: str) -> None:
    _plan(tmp_path, f"  scratch_outputs:\n    - '{entry}'\n", rid="C7")
    with pytest.raises(InvalidFieldTypeError) as ei:
        read_spine(tmp_path / PLAN_REL)
    assert "C7" in str(ei.value)
    assert entry in str(ei.value) or repr(entry) in str(ei.value)


def test_every_row_field_the_plan_format_allows_is_a_known_key() -> None:
    import coordinator_core.frontmatter as frontmatter

    schema = Path(frontmatter.__file__).parent / "schemas" / "plan-tasks.schema.json"
    allowed = set(json.loads(schema.read_text(encoding="utf-8"))["properties"])
    assert sorted(allowed - KNOWN_ROW_KEYS) == []


def test_the_prep_gate_accepts_an_em_row_with_a_test_criterion(tmp_path: Path) -> None:
    from coordinator_core.roadmap import prep_gate

    _plan(
        tmp_path,
        "  body: Edit pkg/a.py.\n- id: C4\n  title: live proof\n  body: Run the case in the editor.\n  change_kind: verification\n  surface: pkg/a.py\n  writes: []\n"
        "  em_run: true\n  needs_slot: true\n  test_criterion:\n    kind: ue-automation\n"
        "    tests:\n      - Game.Feature.Case\n",
    )
    verdict = prep_gate._spine(tmp_path / PLAN_REL, (tmp_path / PLAN_REL).read_text(encoding="utf-8"), tmp_path)
    assert verdict["status"] == "PASS", verdict
