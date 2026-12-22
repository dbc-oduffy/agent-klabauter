"""The source-only run's binding check, owed-work list, record and result."""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import exact_tests
from coordinator_core.ops.dispatch_emit import source_only_contract as soc
from coordinator_core.ops.dispatch_emit import stage_selected_rows_op as stage_op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PLAN_REL = "docs/plans/2026-12-22-source-only.md"
SIZING_REL = "state/sizings/2026-12-22-source-only.yaml"

SIZING = """schema: sizing-object
name: source-only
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

PLAN = f"""---
title: fixture
status: approved
sizing_object: {SIZING_REL}
register_claims:
  sizing: {SIZING_REL}
  rows: [R1]
---
# Fixture

## Tasks

```yaml plan-tasks
- id: C0
  title: selected row
  change_kind: code-edit
  surface: pkg/c0.py
  writes:
    - pkg/c0.py
    - pkg/new.py
  register_rows: [R1]
- id: C1
  title: unselected row
  change_kind: code-edit
  surface: pkg/c1.py
  writes:
    - pkg/c1.py
    - tests/test_c1.py
  register_rows: [R1]
- id: C2
  title: em row
  change_kind: code-edit
  surface: pkg/c2.py
  performer: em
  writes: []
  test_criterion:
    kind: ue-automation
    tests: [Project.Outside.Fence]
  register_rows: [R1]
```
"""

ENTRY = "one\ntwo\n"


def _repo(tmp_path: Path, exact: list[str] | None = None) -> None:
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    for rel, text in ((PLAN_REL, PLAN), (SIZING_REL, SIZING), ("pkg/c0.py", ENTRY)):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    params = {"run_id": "r1", "plan_path": PLAN_REL, "rows": ["C0"]}
    if exact:
        (tmp_path / "tests").mkdir(exist_ok=True)
        for rel in exact:
            (tmp_path / rel).write_text("", encoding="utf-8")
        params["exact_tests"] = exact
    reply = stage_op.stage_selected(tmp_path, params)
    assert reply.get("ok") is True, reply


def _path(root: Path, name: str) -> Path:
    return record_dir(root, "r1") / name


def _sha(root: Path, name: str) -> str:
    return hashlib.sha256(_path(root, name).read_bytes()).hexdigest()


def _verify(root: Path, **kwargs) -> soc.Binding:
    return soc.verify_binding(root, "r1", _sha(root, "stage-receipt.json"), _sha(root, "manifest.json"), **kwargs)


def _edit(root: Path, name: str, change) -> None:
    data = json.loads(_path(root, name).read_text(encoding="utf-8"))
    change(data)
    _path(root, name).write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _edit_manifest(root: Path, change) -> None:
    """Change the manifest and re-vouch it, so only the changed field can refuse."""
    _edit(root, "manifest.json", change)
    raw = _path(root, "manifest.json").read_bytes()

    def _rehandle(receipt):
        receipt["manifest_handle"].update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))

    _edit(root, "stage-receipt.json", _rehandle)


def test_an_untouched_stage_binds(tmp_path: Path) -> None:
    _repo(tmp_path)
    binding = _verify(tmp_path)
    assert binding.refusal is None
    assert binding.plan_path == PLAN_REL
    assert [r["id"] for r in binding.manifest["rows"]] == ["C0"]


@pytest.mark.parametrize("name", ["stage-receipt.json", "manifest.json"])
def test_a_sha_that_differs_names_the_file(tmp_path: Path, name: str) -> None:
    _repo(tmp_path)
    shas = {n: _sha(tmp_path, n) for n in ("stage-receipt.json", "manifest.json")}
    shas[name] = "0" * 64
    binding = soc.verify_binding(tmp_path, "r1", shas["stage-receipt.json"], shas["manifest.json"])
    assert binding.refusal.startswith(f"{name} differs")


@pytest.mark.parametrize("name", ["stage-receipt.json", "manifest.json"])
def test_a_missing_file_refuses(tmp_path: Path, name: str) -> None:
    _repo(tmp_path)
    shas = {n: _sha(tmp_path, n) for n in ("stage-receipt.json", "manifest.json")}
    _path(tmp_path, name).unlink()
    binding = soc.verify_binding(tmp_path, "r1", shas["stage-receipt.json"], shas["manifest.json"])
    assert f"{name} is missing" in binding.refusal


def test_a_stale_manifest_handle_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit(tmp_path, "manifest.json", lambda m: m.update(extra=1))
    assert "manifest_handle" in _verify(tmp_path).refusal


def test_a_run_stage_without_the_fence_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit(tmp_path, "run-stage.json", lambda d: d.pop("selected_rows_fence"))
    assert "run-stage.json" in _verify(tmp_path).refusal


def test_a_receipt_without_the_fence_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit(tmp_path, "stage-receipt.json", lambda d: d.pop("selected_rows_fence"))
    assert "lacks selected_rows_fence" in _verify(tmp_path).refusal


def test_a_fence_that_differs_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit(tmp_path, "stage-receipt.json", lambda d: d["selected_rows_fence"].append("pkg/z.py"))
    assert "differs between" in _verify(tmp_path).refusal


def test_receipt_rows_that_differ_refuse(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit(tmp_path, "stage-receipt.json", lambda d: d.update(rows=["C0", "C1"]))
    assert "row ids" in _verify(tmp_path).refusal


def test_a_row_writing_outside_the_fence_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit_manifest(tmp_path, lambda m: m["rows"][0]["writes"].append("pkg/z.py"))
    assert "outside selected_rows_fence: pkg/z.py" in _verify(tmp_path).refusal


def test_a_changed_spine_refuses_only_when_checked(tmp_path: Path) -> None:
    _repo(tmp_path)
    plan = tmp_path / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("title: em row", "title: other"), encoding="utf-8")
    assert "spine" in _verify(tmp_path).refusal
    assert _verify(tmp_path, check_spine=False).refusal is None


def test_a_changed_or_appeared_file_refuses_only_when_entry_is_checked(tmp_path: Path) -> None:
    _repo(tmp_path)
    (tmp_path / "pkg/c0.py").write_text("changed\n", encoding="utf-8")
    (tmp_path / "pkg/new.py").write_text("appeared\n", encoding="utf-8")
    refusal = _verify(tmp_path).refusal
    assert "pkg/c0.py" in refusal and "pkg/new.py" in refusal
    assert _verify(tmp_path, check_entry=False).refusal is None


def test_a_fenced_path_with_no_entry_hash_refuses(tmp_path: Path) -> None:
    _repo(tmp_path)
    _edit_manifest(tmp_path, lambda m: m["write_entry_baseline"].pop("pkg/c0.py"))
    assert "absent from write_entry_baseline: pkg/c0.py" in _verify(tmp_path).refusal


def test_exact_lists_that_disagree_refuse(tmp_path: Path) -> None:
    _repo(tmp_path, exact=["tests/test_x.py"])
    assert _verify(tmp_path).exact_tests == ("tests/test_x.py",)
    _path(tmp_path, exact_tests.PIN_NAME).unlink()
    assert "exact test list differs" in _verify(tmp_path).refusal


def test_the_result_holds_only_the_lines_added_after_work_entry(tmp_path: Path) -> None:
    _repo(tmp_path)
    manifest = _verify(tmp_path).manifest
    assert soc.save_entry_blobs(tmp_path, manifest) is None
    (tmp_path / "pkg/c0.py").write_bytes((ENTRY + "three\n").encode())
    assert soc.entry_and_post(tmp_path, "r1", "pkg/c0.py") is None
    assert soc.write_result(tmp_path, "r1", manifest, rows=["C0"], exact_tests_result=None) is None
    entry, post = soc.entry_and_post(tmp_path, "r1", "pkg/c0.py")
    added = [ln for ln in difflib.ndiff(entry.decode().splitlines(), post.decode().splitlines()) if ln[:1] in "+-"]
    assert added == ["+ three"]
    assert soc.read_result(tmp_path, "r1")["exact_tests"] is None
    assert soc.entry_and_post(tmp_path, "r1", "pkg/elsewhere.py") is None

    (tmp_path / "pkg/c0.py").write_bytes(b"reviewed\n")
    assert soc.seal_reviewed(tmp_path, "r1") is None
    assert soc.entry_and_post(tmp_path, "r1", "pkg/c0.py") == (ENTRY.encode(), b"reviewed\n")


def test_a_path_absent_at_work_entry(tmp_path: Path) -> None:
    _repo(tmp_path)
    manifest = _verify(tmp_path).manifest
    assert soc.save_entry_blobs(tmp_path, manifest) is None
    (tmp_path / "pkg/new.py").write_bytes(b"new\n")
    assert soc.write_result(tmp_path, "r1", manifest, rows=["C0"], exact_tests_result=None) is None
    assert soc.entry_and_post(tmp_path, "r1", "pkg/new.py") == (None, b"new\n")


def test_an_unreadable_result_raises(tmp_path: Path) -> None:
    _repo(tmp_path)
    _path(tmp_path, soc.RESULT_NAME).write_text("{", encoding="utf-8")
    with pytest.raises(soc.SourceOnlyUnreadable):
        soc.entry_and_post(tmp_path, "r1", "pkg/c0.py")


def _record_and_result(root: Path) -> dict:
    manifest = _verify(root).manifest
    assert soc.save_entry_blobs(root, manifest) is None
    record = {
        "run_id": "r1", "plan_path": PLAN_REL, "receipt_sha256": _sha(root, "stage-receipt.json"),
        "manifest_sha256": _sha(root, "manifest.json"), "rows": ["C0"], "fence": ["pkg/c0.py", "pkg/new.py"],
        "script_path": "s.js", "script_sha256": "c", "owed": {"rows": [], "tests": []},
    }
    soc.write_record(root, "r1", record)
    assert soc.write_result(root, "r1", manifest, rows=["C0"], exact_tests_result=None) is None
    return record


def test_a_later_stage_retires_the_record_and_result(tmp_path: Path) -> None:
    _repo(tmp_path)
    _record_and_result(tmp_path)
    _edit_manifest(tmp_path, lambda m: m.update(head_sha="f" * 40))
    assert soc.read_record(tmp_path, "r1").state == soc.RECORD_ABSENT
    assert soc.read_result(tmp_path, "r1") is None
    assert soc.entry_and_post(tmp_path, "r1", "pkg/c0.py") is None


def test_a_changed_manifest_retires_neither(tmp_path: Path) -> None:
    _repo(tmp_path)
    record = _record_and_result(tmp_path)
    _edit(tmp_path, "manifest.json", lambda m: m.update(head_sha="f" * 40))
    assert soc.read_record(tmp_path, "r1") == soc.RecordRead(soc.RECORD_VALID, record=record)
    assert soc.read_result(tmp_path, "r1")["rows"] == ["C0"]
    assert "manifest.json differs" in soc.verify_binding(
        tmp_path, "r1", record["receipt_sha256"], record["manifest_sha256"]
    ).refusal


def test_owed_work_names_the_unselected_row_the_em_row_and_outside_tests(tmp_path: Path) -> None:
    _repo(tmp_path, exact=["tests/test_x.py"])
    manifest = _verify(tmp_path).manifest
    manifest["declared_test_targets"] = ["tests/test_x.py", "tests/test_wider.py"]
    owed = soc.owed_work(tmp_path, PLAN_REL, manifest)
    assert sorted(r["id"] for r in owed["rows"]) == ["C1", "C2"]
    targets = {t["target"] for t in owed["tests"]}
    assert {"tests/test_c1.py", "tests/test_wider.py", "Project.Outside.Fence"} <= targets
    assert "tests/test_x.py" not in targets


def test_the_record_reads_absent_valid_or_unreadable(tmp_path: Path) -> None:
    _repo(tmp_path)
    assert soc.read_record(tmp_path, "r1").state == soc.RECORD_ABSENT
    record = {
        "run_id": "r1", "plan_path": PLAN_REL, "receipt_sha256": "a",
        "manifest_sha256": _sha(tmp_path, "manifest.json"),
        "rows": ["C0"], "fence": ["pkg/c0.py"], "script_path": "s.js", "script_sha256": "c",
        "owed": {"rows": [], "tests": []},
    }
    soc.write_record(tmp_path, "r1", record)
    assert soc.read_record(tmp_path, "r1") == soc.RecordRead(soc.RECORD_VALID, record=record)
    _path(tmp_path, soc.RECORD_NAME).write_text("{}", encoding="utf-8")
    assert soc.read_record(tmp_path, "r1").state == soc.RECORD_UNREADABLE
    with pytest.raises(ValueError):
        soc.write_record(tmp_path, "r1", {"run_id": "r1"})
