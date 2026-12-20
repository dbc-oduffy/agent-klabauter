"""`dispatch.stage_selected_rows` stages only the named rows and stamps their write fence into the manifest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import stage_selected_rows_op as op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY

PLAN_REL = "docs/plans/2026-12-14-selected.md"
SIZING_REL = "state/sizings/2026-12-14-selected.yaml"

SIZING = """schema: sizing-object
name: selected
estimate:
  tshirt: M
route: plan
requirement_register:
  rows:
  - id: R1
    source_text: first
    anchor: relayed
    surface: internal
    status: open
    claimed_by: []
"""


def _plan(status: str, c3_disposition: str = "open") -> str:
    return (
        f"---\ntitle: fixture\nstatus: {status}\nsizing_object: {SIZING_REL}\nregister_claims:\n"
        f"  sizing: {SIZING_REL}\n  rows: [R1]\n---\n# Fixture\n\n## Tasks\n\n"
        "```yaml plan-tasks\n"
        "- id: C0\n  title: contract\n  change_kind: code-edit\n  surface: pkg/c0.py\n"
        "  writes: []\n  register_rows: [R1]\n"
        "- id: C2\n  title: selected row\n  change_kind: code-edit\n  surface: pkg/c2.py\n"
        "  writes:\n    - pkg/c2.py\n    - tests/test_c2.py\n  register_rows: [R1]\n"
        "- id: C3\n  title: sibling row\n  change_kind: code-edit\n  surface: pkg/c3.py\n"
        f"  writes:\n    - pkg/c3.py\n  register_rows: [R1]\n  disposition: {c3_disposition}\n"
        "- id: C4\n  title: dependent row\n  change_kind: code-edit\n  surface: pkg/c4.py\n"
        "  writes:\n    - pkg/c4.py\n  register_rows: [R1]\n"
        "  depends_on:\n    - chunk: C3\n      gate_kind: output-consumption-runtime\n      note: x\n"
        "```\n"
    )


def _repo(tmp_path: Path, status: str = "approved", c3_disposition: str = "open") -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_plan(status, c3_disposition), encoding="utf-8", newline="\n")
    (tmp_path / SIZING_REL).write_text(SIZING, encoding="utf-8", newline="\n")


def _params(rows: list[str]) -> dict:
    return {"run_id": "r1", "plan_path": PLAN_REL, "rows": rows}


def _manifest(root: Path) -> dict:
    return json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))


def test_selected_rows_stage_exactly_those_rows_and_stamp_the_fence(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply.get("ok") is True, reply
    assert sorted(reply["rows"]) == ["C0", "C2"]
    assert reply[FENCE_KEY] == ["pkg/c2.py", "tests/test_c2.py"]
    manifest = _manifest(tmp_path)
    assert sorted(r["id"] for r in manifest["rows"]) == ["C0", "C2"]
    assert manifest[FENCE_KEY] == ["pkg/c2.py", "tests/test_c2.py"]
    stage = json.loads((record_dir(tmp_path, "r1") / "run-stage.json").read_text(encoding="utf-8"))
    assert stage[FENCE_KEY] is True


def test_receipt_lists_exactly_the_selected_rows_and_the_launcher_matches_it(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply.get("ok") is True, reply
    receipt = json.loads((record_dir(tmp_path, "r1") / "stage-receipt.json").read_text(encoding="ascii"))
    assert receipt["rows"] == ["C0", "C2"]
    assert "C3" not in receipt["rows"] and "C4" not in receipt["rows"]
    assert receipt["launcher"] == reply["launcher"]
    assert receipt["launcher"]["rows"] == receipt["rows"]
    assert receipt["launcher"][FENCE_KEY] == receipt[FENCE_KEY] == _manifest(tmp_path)[FENCE_KEY]
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt

    assert ask_stage_receipt.partial(record_dir(tmp_path, "r1")) is False


def test_receipt_carries_a_reason_for_each_manifest_test_target(tmp_path: Path) -> None:
    _repo(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_c2.py").write_text("", encoding="utf-8")
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply.get("ok") is True, reply
    targets = _manifest(tmp_path)["test_targets"]
    assert targets
    receipt = json.loads((record_dir(tmp_path, "r1") / "stage-receipt.json").read_text(encoding="ascii"))
    assert sorted(receipt["test_selection"]) == sorted(targets)
    assert all(receipt["test_selection"][t] for t in targets)


def test_explicit_plan_stop_is_superseded_for_the_stage_and_kept_on_disk(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_FILE, write_stop_after_marker

    _repo(tmp_path)
    record = record_dir(tmp_path, "r1")
    record.mkdir(parents=True)
    write_stop_after_marker(record, "plan", "em")
    marker_before = (record / STOP_AFTER_FILE).read_bytes()
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply.get("ok") is True, reply
    assert sorted(reply["rows"]) == ["C0", "C2"]
    assert reply[op.PLAN_STOP_KEY]["run_id"] == "r1"
    receipt = json.loads((record / "stage-receipt.json").read_text(encoding="ascii"))
    assert receipt[op.PLAN_STOP_KEY]["run_id"] == "r1"
    assert (record / STOP_AFTER_FILE).read_bytes() == marker_before


def test_no_plan_stop_leaves_the_receipt_without_a_superseded_stop(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C0"]))
    assert reply.get("ok") is True, reply
    assert op.PLAN_STOP_KEY not in reply


def test_fence_follows_the_effective_writes_of_the_staged_rows(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C2"]))
    assert reply.get("ok") is True, reply
    manifest = _manifest(tmp_path)
    effective = sorted({w for r in manifest["rows"] for w in r["writes"]})
    assert manifest[FENCE_KEY] == effective


def test_unknown_row_id_is_refused_and_stages_nothing(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C0", "C9"]))
    assert reply["ok"] is False and "C9" in reply["refusal"]
    assert not (record_dir(tmp_path, "r1") / "manifest.json").exists()


def test_draft_plan_is_refused(tmp_path: Path) -> None:
    _repo(tmp_path, status="draft")
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply["ok"] is False and "draft" in reply["refusal"]
    assert not (record_dir(tmp_path, "r1") / "manifest.json").exists()


def test_unlanded_dependency_outside_the_selection_is_refused_naming_it(tmp_path: Path) -> None:
    _repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C4"]))
    assert reply["ok"] is False and "C3" in reply["refusal"]
    assert not (record_dir(tmp_path, "r1") / "manifest.json").exists()


def test_landed_dependency_outside_the_selection_is_accepted(tmp_path: Path) -> None:
    _repo(tmp_path, c3_disposition="coded")
    reply = op.stage_selected(tmp_path, _params(["C4"]))
    assert reply.get("ok") is True, reply
    assert reply["rows"] == ["C4"] and reply[FENCE_KEY] == ["pkg/c4.py"]


def test_empty_rows_and_unsafe_run_id_are_refused(tmp_path: Path) -> None:
    _repo(tmp_path)
    assert op.stage_selected(tmp_path, _params([]))["ok"] is False
    assert op.stage_selected(tmp_path, {**_params(["C0"]), "run_id": "../x"})["ok"] is False


@pytest.mark.parametrize(
    "recorded, expected",
    [("revisions.jsonl", True), ("notes.jsonl", True), (None, False)],
)
def test_ledger_resume_follows_recorded_revisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: str | None, expected: bool) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    _repo(tmp_path)
    record = record_dir(tmp_path, "r1")
    record.mkdir(parents=True, exist_ok=True)
    if recorded:
        (record / recorded).write_text('{"note": "narrow"}\n', encoding="utf-8")
    seen: dict = {}
    real = ask_stage.stage

    def spy(root, **kwargs):
        seen.update(kwargs)
        return real(root, **kwargs)

    monkeypatch.setattr(ask_stage, "stage", spy)
    op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert seen["ledger_resume"] is expected and seen["only_rows"] == ["C0", "C2"]


def test_a_refused_stage_spawns_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    _repo(tmp_path)
    real = subprocess.Popen
    spawned: list = []

    def counting(*args, **kwargs):
        spawned.append(args[0] if args else kwargs.get("args"))
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", counting)
    refused = op.stage_selected(tmp_path, _params(["C9"]))
    assert refused["ok"] is False
    assert spawned == []


def _bytes_of(record: Path) -> dict:
    return {n: ((record / n).read_bytes() if (record / n).exists() else None) for n in ("manifest.json", "run-stage.json", "stage-receipt.json")}


@pytest.mark.parametrize("case", ["stray", "ask_stage_error", "unreadable_manifest", "receipt_write_failure"])
def test_refused_stage_leaves_manifest_and_run_stage_byte_identical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    _repo(tmp_path, c3_disposition="coded")
    assert op.stage_selected(tmp_path, _params(["C0"])).get("ok") is True
    record = record_dir(tmp_path, "r1")
    before = _bytes_of(record)
    real = ask_stage.stage

    def run_then_break(root, **kwargs):
        model = real(root, **kwargs)
        if case == "stray":
            return type("M", (), {"rows": [*model.rows, type("R", (), {"id": "C9"})()]})()
        if case == "unreadable_manifest":
            (record / "manifest.json").write_text("{not json", encoding="utf-8")
        return model

    def boom(*a, **k):
        raise ask_stage.AskStageError("boom")

    if case == "ask_stage_error":
        monkeypatch.setattr(ask_stage, "stage", boom)
    else:
        monkeypatch.setattr(ask_stage, "stage", run_then_break)
    if case == "receipt_write_failure":
        def fail(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(op, "_write_receipt", fail)
        with pytest.raises(OSError):
            op.stage_selected(tmp_path, _params(["C2"]))
    else:
        reply = op.stage_selected(tmp_path, _params(["C2"]))
        assert reply["ok"] is False
    assert _bytes_of(record) == before


def test_a_dependency_outside_the_selection_refuses_before_any_write(tmp_path: Path) -> None:
    _repo(tmp_path)
    assert op.stage_selected(tmp_path, _params(["C0"])).get("ok") is True
    record = record_dir(tmp_path, "r1")
    before = _bytes_of(record)
    reply = op.stage_selected(tmp_path, _params(["C4"]))
    assert reply["ok"] is False and "C3" in reply["refusal"]
    assert _bytes_of(record) == before


def test_ledger_resume_stages_exactly_the_selected_rows(tmp_path: Path) -> None:
    _repo(tmp_path)
    record = record_dir(tmp_path, "r1")
    record.mkdir(parents=True, exist_ok=True)
    (record / "revisions.jsonl").write_text('{"note": "narrow"}\n', encoding="utf-8")
    reply = op.stage_selected(tmp_path, _params(["C2"]))
    assert reply.get("ok") is True, reply
    assert sorted(r["id"] for r in _manifest(tmp_path)["rows"]) == ["C2"]


def test_a_successful_restage_retains_the_prior_ancestry(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import stage_ancestry

    _repo(tmp_path)
    assert op.stage_selected(tmp_path, _params(["C0"])).get("ok") is True
    record = record_dir(tmp_path, "r1")
    prior = (record / "manifest.json").read_bytes()
    assert op.stage_selected(tmp_path, _params(["C2"])).get("ok") is True
    import hashlib

    found = stage_ancestry.find(record, hashlib.sha256(prior).hexdigest()[:12])
    assert found is not None and found.manifest == prior


def test_the_run_start_restage_keeps_the_fence_and_an_outside_path_is_still_refused(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage
    from coordinator_core.ops.dispatch_emit.terminal_commit_refusals import _selected_rows_fence_findings

    _repo(tmp_path)
    assert op.stage_selected(tmp_path, _params(["C0", "C2"])).get("ok") is True
    for rows in (["C0", "C2"], None):
        ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL, only_rows=rows)
        assert _manifest(tmp_path)[FENCE_KEY] == ["pkg/c2.py", "tests/test_c2.py"]
        findings = _selected_rows_fence_findings(tmp_path, "r1", ["pkg/c2.py", "pkg/c3.py"], PLAN_REL)
        assert [f.path for f in findings] == ["pkg/c3.py"]


def test_a_new_selection_replaces_the_fence_and_a_plain_stage_has_none(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    _repo(tmp_path)
    ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    assert FENCE_KEY not in _manifest(tmp_path)
    assert op.stage_selected(tmp_path, _params(["C0", "C2"])).get("ok") is True
    assert op.stage_selected(tmp_path, _params(["C3"])).get("ok") is True
    assert _manifest(tmp_path)[FENCE_KEY] == ["pkg/c3.py"]
