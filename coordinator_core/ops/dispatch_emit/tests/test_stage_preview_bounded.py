"""`dispatch.stage_preview` renders a run's effective briefs into scratch without touching run state, and pins its inputs for a parity check."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, stage_preview_op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL
from coordinator_core.ops.tests.test_plan_apply_mechanical_repairs import _flow_claim_fixture

PRIOR = "ask-20261015T000000-aaaaaa"
RUN = "ask-20261015T000001-bbbbbb"
NOTE = "Check the streaming edge case in pkg/a.py before exporting."


def _tree(root: Path, skip: str) -> dict:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and skip not in p.relative_to(root).as_posix()
    }


@pytest.fixture
def world(tmp_path):
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    write_run_scripts(tmp_path, RUN)
    prior = tmp_path / RECORD_DIR_ROOT / PRIOR
    prior.mkdir(parents=True)
    (prior / "notes.jsonl").write_text(json.dumps({"note": NOTE, "at": "2026-10-15T00:00:00Z"}) + "\n", encoding="utf-8")
    record = tmp_path / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"resumed_from": PRIOR}), encoding="utf-8")
    (record / "halted.json").write_text(json.dumps({"status": "halted", "halted": "x", "plan": PLAN_REL}), encoding="utf-8")
    (record / "kept.json").write_text("{}", encoding="utf-8")
    (record / "resume-script.workflow.mjs").write_text("// script\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    return tmp_path


def test_preview_leaves_state_identical_and_writes_only_under_its_scratch_dir(world):
    before = _tree(world, "scratch/stage-preview")
    out = stage_preview_op.preview(world, {"run_id": RUN})
    assert out["ok"], out
    assert out["state_hashes"]["identical"] is True
    assert _tree(world, "scratch/stage-preview") == before
    assert {r["row_id"] for r in out["rows"]} == {"C1", "C2", "C3"}
    for r in out["rows"]:
        assert r["brief_path"].startswith(f"scratch/stage-preview/{RUN}/")
        assert hashlib.sha256((world / r["brief_path"]).read_bytes()).hexdigest() == r["brief_sha256"]
        assert isinstance(r["register_rows"], list)
    assert not (world / RECORD_DIR_ROOT / RUN / "manifest.json").exists()
    assert "token" not in json.dumps(out["state_hashes"]["after"]["run-token"]).replace("run-token", "")


def test_a_revise_note_appears_in_the_brief_of_the_row_it_touches_and_no_other(world):
    out = stage_preview_op.preview(world, {"run_id": RUN})
    briefs = {r["row_id"]: (world / r["brief_path"]).read_text(encoding="utf-8") for r in out["rows"]}
    assert NOTE in briefs["C1"]
    assert NOTE not in briefs["C2"] and NOTE not in briefs["C3"]


def test_the_receipt_pins_digests_selection_and_renderer_identity(world):
    receipt = stage_preview_op.preview(world, {"run_id": RUN})["receipt"]
    assert receipt["requirements_digest"] and receipt["plan_digest"]
    assert sorted(receipt["selection"]["rows"]) == ["C1", "C2", "C3"]
    assert receipt["renderer"]["module"] == "coordinator_core.ops.dispatch_emit.ask_stage"
    assert receipt["renderer"]["source_sha256"] == hashlib.sha256(Path(ask_stage.__file__).read_bytes()).hexdigest()


def test_preview_briefs_equal_the_briefs_the_real_stage_writes_under_identical_inputs(world):
    preview = {r["row_id"]: r["brief_sha256"] for r in stage_preview_op.preview(world, {"run_id": RUN})["rows"]}
    manifest = ask_stage.stage(world, run_id=RUN, plan_rel=PLAN_REL)
    real = {r.id: hashlib.sha256((world / r.brief_path).read_bytes()).hexdigest() for r in manifest.rows}
    assert preview == real


def test_verify_reports_parity_while_every_pin_holds_and_no_parity_once_one_changed(world):
    stage_preview_op.preview(world, {"run_id": RUN})
    same = stage_preview_op.preview(world, {"run_id": RUN, "verify": True})
    assert same["parity"] == stage_preview_op.PARITY and same["changed"] == []
    (world / PLAN_REL).write_text(PLAN + "\nan edit\n", encoding="utf-8")
    moved = stage_preview_op.preview(world, {"run_id": RUN, "verify": True})
    assert moved["parity"] == stage_preview_op.NO_PARITY and "plan_digest" in moved["changed"]


def test_a_changed_requirement_register_is_no_parity(world):
    stage_preview_op.preview(world, {"run_id": RUN})
    (world / RECORD_DIR_ROOT / PRIOR / "notes.jsonl").write_text(
        json.dumps({"note": "another", "at": "2026-10-16T00:00:00Z"}) + "\n", encoding="utf-8"
    )
    moved = stage_preview_op.preview(world, {"run_id": RUN, "verify": True})
    assert moved["parity"] == stage_preview_op.NO_PARITY and "requirements_digest" in moved["changed"]


def test_preview_dispatches_nothing_and_refuses_an_unsafe_run_id(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit

    def boom(*a, **k):
        raise AssertionError("preview dispatched")

    monkeypatch.setattr(emit, "emit_script", boom)
    assert stage_preview_op.preview(world, {"run_id": RUN})["ok"]
    assert stage_preview_op.preview(world, {"run_id": "../x"})["ok"] is False
    assert (world / RECORD_DIR_ROOT / RUN / "resume-script.workflow.mjs").read_text(encoding="utf-8") == "// script\n"


def test_the_mirror_git_dir_reads_run_base_blobs_through_alternates_and_writes_nothing_to_the_real_store(world):
    from coordinator_core.git import git_objects

    real = world / ".git"
    (real / "objects").mkdir(parents=True)
    (real / "refs" / "heads").mkdir(parents=True)
    (real / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    sha = git_objects.write_object(real, b"blob", b"run-base bytes\n")
    before = sorted(p.relative_to(real).as_posix() for p in real.rglob("*"))
    out = stage_preview_op.preview(world, {"run_id": RUN})
    assert out["ok"], out
    mirror_git = world / "scratch" / "stage-preview" / RUN / "root" / ".git"
    assert git_objects.read_object(mirror_git, sha) == ("blob", b"run-base bytes\n")
    assert sorted(p.relative_to(real).as_posix() for p in real.rglob("*")) == before
    mirror_only = git_objects.write_object(mirror_git, b"blob", b"mirror only\n")
    assert git_objects.read_object(real, mirror_only) is None


def test_preview_refuses_oversized_plan_before_hashing(world, monkeypatch):
    limit = 64
    (world / PLAN_REL).write_bytes(b"x" * (limit + 1))
    monkeypatch.setattr(stage_preview_op, "_MAX_COPY_BYTES", limit)

    def unexpected_hash(*args, **kwargs):
        pytest.fail("preview hashed an oversized plan")

    monkeypatch.setattr(stage_preview_op, "protected_state", unexpected_hash)
    reply = stage_preview_op.preview(world, {"run_id": RUN})
    assert reply == {
        "ok": False,
        "run_id": RUN,
        "refusal": f"plan exceeds the preview copy limit: {PLAN_REL}",
    }


def test_preview_reports_omitted_flow_claims_before_rendering(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    plan, _, ids = _flow_claim_fixture(tmp_path)
    params = {"run_id": RUN, "plan_path": plan.relative_to(tmp_path).as_posix(), "only_rows": ["C10"]}
    before = _tree(tmp_path, "scratch/stage-preview")

    def unexpected_render(*args, **kwargs):
        pytest.fail("preview entered the renderer before checking live claims")

    monkeypatch.setattr(ask_stage, "stage", unexpected_render)
    reply = stage_preview_op._handler(params, repo_root=tmp_path)
    assert reply["ok"] is False
    assert "REGISTER-ROWS-UNCLAIMED" in reply["refusal"]
    assert ", ".join(ids[8:]) in reply["refusal"]
    assert reply["state_hashes"]["identical"] is True
    assert _tree(tmp_path, "scratch/stage-preview") == before


def test_preview_repaired_flow_claims_renders_c10_only(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit, revise_absorb

    plan, expected, ids = _flow_claim_fixture(tmp_path)
    (tmp_path / ".git").mkdir()
    rel = plan.relative_to(tmp_path).as_posix()
    result = revise_absorb._claim_handler({"plan": rel, "rows": ids[8:]}, repo_root=tmp_path)
    assert result.get("ok"), result
    assert plan.read_bytes() == expected
    before = _tree(tmp_path, "scratch/stage-preview")

    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("preview dispatched")

    monkeypatch.setattr(emit, "emit_script", unexpected_dispatch)
    reply = stage_preview_op._handler({"run_id": RUN, "plan_path": rel, "only_rows": ["C10"]}, repo_root=tmp_path)
    assert reply["ok"], reply
    assert [row["row_id"] for row in reply["rows"]] == ["C10"]
    assert reply["receipt"]["selection"]["only_rows"] == ["C10"]
    assert reply["state_hashes"]["identical"] is True
    assert _tree(tmp_path, "scratch/stage-preview") == before
    assert not (tmp_path / RECORD_DIR_ROOT / RUN / "manifest.json").exists()
