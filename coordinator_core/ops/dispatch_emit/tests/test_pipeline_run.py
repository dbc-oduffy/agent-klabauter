"""pipeline_run: resolver and revisions-file contract."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import pipeline_run as pr
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from pathlib import Path

RID = "pipeline-research-20261024T000000-abc123"


def _emit(root, run_id=RID):
    d = root / RUN_DIR_ROOT
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    return d / f"{run_id}.workflow.mjs"


def test_resolves_emitted_run(tmp_path: Path) -> None:
    script = _emit(tmp_path)
    assert pr.emitted_pipeline_run(tmp_path, RID) == script


def test_unemitted_wrong_prefix_and_unsafe_ids_refuse(tmp_path: Path) -> None:
    assert pr.emitted_pipeline_run(tmp_path, RID) is None
    _emit(tmp_path, "ask-20261024T000000-abc123")
    assert pr.emitted_pipeline_run(tmp_path, "ask-20261024T000000-abc123") is None
    assert pr.emitted_pipeline_run(tmp_path, "pipeline-../x") is None
    assert pr.emitted_pipeline_run(tmp_path, "pipeline-a/b") is None


def test_run_name_keeps_any_pipeline_prefixed_id_and_prefixes_bare_ones() -> None:
    assert pr.run_name("structured", "pipeline-research-x") == "pipeline-research-x"
    assert pr.run_name("structured", "r1") == "pipeline-structured-r1"


def test_revisions_rel_and_marker() -> None:
    assert pr.revisions_rel(RID) == f"scratch/warp/{RID}/revisions.md"
    assert pr.reads_revisions(f"x\n{pr.REVISIONS_MARKER}\ny")
    assert not pr.reads_revisions("no marker here")
    assert pr.reads_revisions(pr.REVISIONS_MARKER.replace("'", "\\'"))


def test_append_revision_takes_an_explicit_rel(tmp_path: Path) -> None:
    rel = "state/scratch/bug-blitz/r1/revisions.md"
    path = pr.append_revision(tmp_path, "r1", "a ruling", "em", "verbatim", rel=rel)
    assert path == tmp_path / rel and "a ruling" in path.read_text(encoding="utf-8")


def test_state_unknown_live_finished(tmp_path: Path) -> None:
    assert pr.pipeline_run_state(tmp_path, RID) == "unknown"
    assert pr.pipeline_run_state(tmp_path, "pipeline-../x") == "unknown"
    _emit(tmp_path)
    assert pr.pipeline_run_state(tmp_path, RID) == "live"
    marker = tmp_path / pr.finished_rel(RID)
    assert pr.finished_rel(RID) == f"{RUN_DIR_ROOT}/{RID}/finished.md"
    marker.parent.mkdir(parents=True)
    marker.write_text("last stage\n", encoding="utf-8")
    assert pr.pipeline_run_state(tmp_path, RID) == "finished"


def _emit_for(root, run_id, sizing, mtime):
    import json
    import os

    script = _emit(root, run_id)
    script.write_text(f'close({{"sizing": {json.dumps(sizing)}}})', encoding="utf-8")
    os.utime(script, (mtime, mtime))


def test_halted_state_and_finished_wins(tmp_path: Path) -> None:
    _emit(tmp_path)
    assert pr.halted_rel(RID) == f"{RUN_DIR_ROOT}/{RID}/halted.md"
    path = pr.mark_halted(tmp_path, RID, "belt refused")
    assert path == tmp_path / pr.halted_rel(RID)
    assert pr.pipeline_run_state(tmp_path, RID) == "halted"
    pr.mark_halted(tmp_path, RID, "second cause")
    assert path.read_text(encoding="utf-8") == "belt refused\n"
    (tmp_path / pr.finished_rel(RID)).write_text("done\n", encoding="utf-8")
    assert pr.pipeline_run_state(tmp_path, RID) == "finished"


def test_newest_run_for_sizing_sees_halted_executing_run_does_not(tmp_path: Path) -> None:
    sz = "state/sizings/x.yaml"
    old = "pipeline-research-20261201T152428-a4edbd"
    new = "pipeline-research-20261201T210745-a4edbd"
    _emit_for(tmp_path, old, sz, 1000)
    _emit_for(tmp_path, new, sz, 2000)
    assert pr.executing_run(tmp_path, sz) == new
    pr.mark_halted(tmp_path, new, "halted at research_belt")
    assert pr.newest_run_for_sizing(tmp_path, sz) == new
    assert pr.executing_run(tmp_path, sz) is None
    assert pr.newest_run_for_sizing(tmp_path, "state/sizings/other.yaml") is None


def _finish(root, run_id, gate='{"ok": true}'):
    run = root / RUN_DIR_ROOT / run_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "finished.md").write_text("done\n", encoding="utf-8")
    if gate is not None:
        (run / "ledger-gate.json").write_text(gate, encoding="utf-8")


def test_research_finished_needs_finished_marker_and_ok_gate(tmp_path: Path) -> None:
    assert pr.research_finished(tmp_path, RID) is False
    _emit(tmp_path)
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate=None)
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate='{"ok": false}')
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate="not json")
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate="[true]")
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID, gate='{"ok": "true"}')
    assert pr.research_finished(tmp_path, RID) is False
    _finish(tmp_path, RID)
    assert pr.research_finished(tmp_path, RID) is True
    assert pr.research_finished(tmp_path, "pipeline-../x") is False


def test_closed_research_run_needs_finished_and_trail_record(tmp_path: Path) -> None:
    sz = "state/sizings/x.yaml"
    old = "pipeline-research-20261201T152428-a4edbd"
    new = "pipeline-research-20261201T210745-a4edbd"
    _emit_for(tmp_path, old, sz, 1000)
    _emit_for(tmp_path, new, sz, 2000)
    assert pr.closed_research_run(tmp_path, sz) is None
    _finish(tmp_path, old)
    _finish(tmp_path, new)
    assert pr.closed_research_run(tmp_path, sz) is None
    trail = tmp_path / "docs" / "research" / "trail"
    trail.mkdir(parents=True)
    (trail / f"{old}.yaml").write_text("x\n", encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == old
    (trail / f"{new}.yaml").write_text("x\n", encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == new
    (tmp_path / RUN_DIR_ROOT / new / "ledger-gate.json").write_text('{"ok": false}', encoding="utf-8")
    assert pr.closed_research_run(tmp_path, sz) == old
    assert pr.closed_research_run(tmp_path, "state/sizings/other.yaml") is None


def test_append_creates_dir_and_appends_blocks(tmp_path: Path) -> None:
    p1 = pr.append_revision(tmp_path, RID, "first note\n", "em-1", "revision")
    p2 = pr.append_revision(tmp_path, RID, "second note", "em-2", "revision")
    assert p1 == p2 == tmp_path / pr.revisions_rel(RID)
    text = p1.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert text.count("## ") == 2
    assert text.index("first note") < text.index("second note")
    assert "from em-1 (revision)" in text and "from em-2 (revision)" in text
