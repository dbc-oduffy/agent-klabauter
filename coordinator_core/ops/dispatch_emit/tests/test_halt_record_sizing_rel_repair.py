"""A halt record whose sizing_rel is null is repaired from the run's own record on read and by every halt writer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _null_marker(repo: Path, *, status: str = "halted", run_json: object = REL, manifest: object = None) -> Path:
    """A halted record as 99230a left it: `sizing_rel` null in halted.json; run.json / manifest.json as given."""
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    marker = {"status": status, "halted": "criterion_not_met", "sizing_rel": None, "run_base_sha": BASE}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    if run_json is not None:
        (rd / "run.json").write_text(json.dumps({"sizing_rel": run_json}), encoding="utf-8")
    if manifest is not None:
        (rd / "manifest.json").write_text(json.dumps({"sizing_rel": manifest}), encoding="utf-8")
    return rd


def _on_disk(rd: Path) -> dict:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))


def test_read_repairs_a_null_sizing_rel_from_run_json(repo: Path) -> None:
    rd = _null_marker(repo)
    assert halted_run._read(rd)["sizing_rel"] == REL
    assert halted_run.read_strict(rd)["sizing_rel"] == REL


def test_read_repairs_from_the_manifest_when_run_json_names_none(repo: Path) -> None:
    rd = _null_marker(repo, run_json=None, manifest=REL)
    assert halted_run._read(rd)["sizing_rel"] == REL


def test_a_sizing_no_longer_on_disk_is_not_a_repair(repo: Path) -> None:
    rd = _null_marker(repo, run_json="state/sizings/gone.yaml")
    assert halted_run._read(rd)["sizing_rel"] is None


def test_a_record_no_source_can_repair_stays_null_and_is_named(repo: Path) -> None:
    rd = _null_marker(repo, run_json=None)
    assert halted_run._read(rd)["sizing_rel"] is None
    detail = halted_run.unrepaired_sizing_detail(rd)
    assert RUN in detail and "run.json" in detail and "manifest.json" in detail


def test_a_landed_marker_is_not_given_a_sizing(repo: Path) -> None:
    rd = _null_marker(repo, status="landed")
    assert halted_run._read(rd)["sizing_rel"] is None


def test_a_halt_writer_given_no_sizing_carries_the_prior_markers_forward(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE, marker_only=True)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=None, marker_only=True)
    assert _on_disk(rd)["sizing_rel"] == REL


def test_a_halt_writer_given_no_sizing_fills_it_from_run_json(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": REL}), encoding="utf-8")
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=None, marker_only=True)
    assert _on_disk(rd)["sizing_rel"] == REL


def test_a_halt_writer_with_no_source_writes_null(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=None, marker_only=True)
    assert _on_disk(rd)["sizing_rel"] is None


def _stage_next_action(sizing: str) -> dict:
    from coordinator_core.ops.dispatch_emit.ask_contract import refire_next_action_for

    return refire_next_action_for("example_retrieval_repo_not_serving", run_id=RUN, sizing_rel=sizing, detail="re-run the sizing stage")


def test_a_stage_halt_given_no_sizing_records_the_one_its_next_action_names(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": None}), encoding="utf-8")
    halted_run.write_halt_marker(
        rd, halted="example_retrieval_repo_not_serving", sizing_rel=None, next_action=_stage_next_action(REL), marker_only=True
    )
    on_disk = _on_disk(rd)
    assert on_disk["sizing_rel"] == REL
    assert not on_disk["resume_command"].startswith("unsized halt")


def test_a_next_action_naming_a_sizing_not_on_disk_leaves_the_halt_unsized(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    rd.mkdir(parents=True)
    halted_run.write_halt_marker(
        rd, halted="example_retrieval_repo_not_serving", sizing_rel=None,
        next_action=_stage_next_action("state/sizings/gone.yaml"), marker_only=True,
    )
    on_disk = _on_disk(rd)
    assert on_disk["sizing_rel"] is None
    assert on_disk["resume_command"].startswith("unsized halt")


def test_the_resume_build_no_longer_drops_a_null_sizing_run(repo: Path) -> None:
    _null_marker(repo)
    record = halt_resume_build.build(repo, RUN)
    assert record is not None and record["composed_script_rel"]


def test_resume_paused_repairs_the_marker_and_composes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _null_marker(repo)

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert _on_disk(rd)["sizing_rel"] == REL


def test_resume_paused_on_an_unrepairable_record_refuses_naming_its_sources(repo: Path) -> None:
    _null_marker(repo, run_json=None)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 1
    assert "names no sizing" in reply["error"] and "run.json" in reply["error"] and "manifest.json" in reply["error"]


def test_a_next_action_sizing_is_kept_when_the_record_dir_has_no_repo_root(tmp_path: Path) -> None:
    rd = tmp_path / "loose-record"
    rd.mkdir()
    assert halted_run._next_action_sizing(rd, _stage_next_action(REL)) == REL
    assert halted_run._next_action_sizing(rd, None) is None
