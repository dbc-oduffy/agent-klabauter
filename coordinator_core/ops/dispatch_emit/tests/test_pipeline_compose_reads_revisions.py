"""A composed pipeline script makes every stage prompt read the run's revisions file."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER, reads_revisions, revisions_rel
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _compose, agent_graph
from pathlib import Path


def test_every_stage_prompt_carries_marker_and_normalised_path() -> None:
    script = _compose(run_id="r1")
    name = "pipeline-structured-r1"
    assert reads_revisions(script)
    assert script.count(REVISIONS_MARKER) == 1
    assert revisions_rel(name) in script
    assert script.count("const REVISIONS = ") == 1
    assert script.count("(RELAY + REVISIONS + '\\n\\n' + ") == len(agent_graph(script))


def test_path_binds_to_prefixed_name_not_raw_run_id() -> None:
    raw = _compose(run_id="r1")
    full = _compose(run_id="pipeline-structured-r1")
    assert revisions_rel("pipeline-structured-r1") in raw
    assert revisions_rel("r1") not in raw.replace(revisions_rel("pipeline-structured-r1"), "")
    assert raw == full


def test_research_run_id_keeps_its_name_so_writer_and_stages_share_one_file(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_run import append_revision, finished_rel

    run_id = "pipeline-research-20261101T181654-abc123"
    script = _compose(run_id=run_id)
    assert f"name: '{run_id}'" in script
    written = append_revision(tmp_path, run_id, "narrow to cell A", "em", "verbatim")
    assert written == tmp_path / revisions_rel(run_id)
    assert f"Revisions file: {revisions_rel(run_id)} " in script
    assert finished_rel(run_id) in script
    assert "pipeline-structured-pipeline-research" not in script


_SIZING = "state/sizings/2026-12/x.yaml"
_PRIOR = "pipeline-research-20261201T100000-aaaaaa"
_NEW = "pipeline-research-20261201T110000-bbbbbb"
_CLOSE = {"op": "research.close", "params": {"sizing": _SIZING}}


def _prior_run(root: Path, *, halted: bool, revisions: str | None) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_run import halted_rel
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    base = root / RUN_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{_PRIOR}.workflow.mjs").write_text(f'x {{"sizing": "{_SIZING}"}}', encoding="utf-8")
    (base / f"{_PRIOR}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    if halted:
        (root / halted_rel(_PRIOR)).parent.mkdir(parents=True, exist_ok=True)
        (root / halted_rel(_PRIOR)).write_text("research_belt\n", encoding="utf-8")
    if revisions is not None:
        (root / revisions_rel(_PRIOR)).parent.mkdir(parents=True, exist_ok=True)
        (root / revisions_rel(_PRIOR)).write_text(revisions, encoding="utf-8")


_NOTE = "## 2026-12-01T10:00:00Z from em (verbatim)\n\nhalt diagnosis: belt cap\n\n"


def _refire(root: Path, run_id: str = _NEW) -> str:
    from coordinator_core.ops.dispatch_emit.op import _carry_halted_revisions_once
    from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
    from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _structured

    manifest, inputs, schedule = _structured()
    script = compose_chain_script(
        [(manifest, inputs, schedule)], run_id=run_id, agent_type_host=None, next_action=_CLOSE, repo_root=str(root)
    )
    _carry_halted_revisions_once(root, _SIZING, manifest.pipeline, run_id)
    return script


def test_compose_itself_never_writes_a_revisions_file(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
    from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _structured

    _prior_run(tmp_path, halted=True, revisions=_NOTE)
    manifest, inputs, schedule = _structured()
    compose_chain_script(
        [(manifest, inputs, schedule)], run_id=_NEW, agent_type_host=None, next_action=_CLOSE, repo_root=str(tmp_path)
    )
    assert not (tmp_path / revisions_rel(_NEW)).exists()


def test_refire_of_a_halted_run_carries_its_revisions(tmp_path: Path) -> None:
    _prior_run(tmp_path, halted=True, revisions=_NOTE)
    _refire(tmp_path)
    carried = (tmp_path / revisions_rel(_NEW)).read_text(encoding="utf-8")
    assert f"## carried from {_PRIOR}: 2026-12-01T10:00:00Z from em (verbatim)" in carried
    assert "halt diagnosis: belt cap" in carried


def test_refire_does_not_carry_from_a_live_run_or_one_without_revisions(tmp_path: Path) -> None:
    _prior_run(tmp_path, halted=False, revisions=_NOTE)
    _refire(tmp_path)
    assert not (tmp_path / revisions_rel(_NEW)).exists()
    (tmp_path / revisions_rel(_PRIOR)).unlink()
    from coordinator_core.ops.dispatch_emit.pipeline_run import halted_rel

    (tmp_path / halted_rel(_PRIOR)).write_text("research_belt\n", encoding="utf-8")
    _refire(tmp_path)
    assert not (tmp_path / revisions_rel(_NEW)).exists()


def test_recompose_keeps_the_existing_revisions_file(tmp_path: Path) -> None:
    _prior_run(tmp_path, halted=True, revisions=_NOTE)
    target = tmp_path / revisions_rel(_NEW)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("later revision\n", encoding="utf-8")
    _refire(tmp_path)
    assert target.read_text(encoding="utf-8") == "later revision\n"


def test_carried_revisions_keep_their_original_id_and_halted_run(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_run import append_revision, revision_entries

    _prior_run(tmp_path, halted=True, revisions=None)
    append_revision(tmp_path, _PRIOR, "first ask", "em", "verbatim")
    append_revision(tmp_path, _PRIOR, "second ask", "em", "note")
    _refire(tmp_path)
    append_revision(tmp_path, _NEW, "native after carry", "em", "note")

    entries = revision_entries(tmp_path, _NEW)

    assert [(e["id"], e["run"], e["note"]) for e in entries] == [
        ("revision-1", _PRIOR, "first ask"),
        ("revision-2", _PRIOR, "second ask"),
        ("revision-3", _NEW, "native after carry"),
    ]
    assert [e["at"] for e in entries[:2]] == [e["at"] for e in revision_entries(tmp_path, _PRIOR)]


def test_a_block_carried_twice_takes_the_innermost_run_and_id(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_run import revision_entries

    target = tmp_path / revisions_rel(_NEW)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"## carried from {_PRIOR}: carried from pipeline-research-20261130T000000-cccccc: revision-2: "
        "2026-12-01T10:00:00Z from em (verbatim)\n\ndeep\n\n"
        f"## carried from {_PRIOR}: 2026-12-01T10:00:00Z from em (verbatim)\n\nlegacy\n\n",
        encoding="utf-8",
    )

    assert [(e["id"], e["run"]) for e in revision_entries(tmp_path, _NEW)] == [
        ("revision-2", "pipeline-research-20261130T000000-cccccc"),
        ("revision-2", _NEW),
    ]


def test_requirement_notes_returns_the_halted_run_revisions_once(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.op import _requirement_notes
    from coordinator_core.ops.dispatch_emit.pipeline_run import append_revision

    _prior_run(tmp_path, halted=True, revisions=None)
    append_revision(tmp_path, _PRIOR, "keep cell A", "em", "verbatim")
    _refire(tmp_path)

    notes = [(n["id"], n["run"], n["note"]) for n in _requirement_notes(tmp_path, _SIZING)]

    assert notes == [("revision-1", _PRIOR, "keep cell A")]


def test_finished_instruction_rides_the_last_stage_only() -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_run import finished_rel

    script = _compose(run_id="r1")
    path = finished_rel("pipeline-structured-r1")
    assert script.count(path) == 1
    assert script.count("+ FINISH") + script.count("? FINISH :") == 1

