"""adopted_draft: run.json adoption record writer and reader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import adopted_draft
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

pytestmark = pytest.mark.complete

RUN = "warp-2026-12-04-adopt-draft-fixture-20261204T020202-def456"
DRAFT, COTENANT = "a/draft.py", "a/cotenant.py"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    git = tmp_path / ".git"
    (git / "objects").mkdir(parents=True)
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    home = tmp_path / RECORD_DIR_ROOT / RUN
    home.mkdir(parents=True)
    (home / "run.json").write_text(json.dumps({"sizing_rel": "s.yaml"}) + "\n", encoding="utf-8")
    return tmp_path


def _run_json(root: Path) -> Path:
    return root / RECORD_DIR_ROOT / RUN / "run.json"


def _write(root: Path, rel: str, text: str) -> str:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(text.encode("utf-8"))
    return fingerprint(root, rel)


def test_record_writes_path_to_blob_map(root: Path) -> None:
    blob = _write(root, DRAFT, "one\n")
    assert adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob}) is True
    data = json.loads(_run_json(root).read_text(encoding="utf-8"))
    assert data["adopted_draft"] == {DRAFT: blob}
    assert data["sizing_rel"] == "s.yaml"


def test_repeat_record_is_a_no_op_and_keeps_first_print(root: Path) -> None:
    blob = _write(root, DRAFT, "one\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    assert adopted_draft.record_adoption(root, _run_json(root), {DRAFT: "0" * 40}) is False
    assert json.loads(_run_json(root).read_text(encoding="utf-8"))["adopted_draft"] == {DRAFT: blob}


def test_malformed_entries_are_dropped(root: Path) -> None:
    assert adopted_draft.record_adoption(root, _run_json(root), {"../x": "a" * 40, "ok.py": 3}) is False
    assert "adopted_draft" not in json.loads(_run_json(root).read_text(encoding="utf-8"))


def test_unmodified_draft_is_adopted(root: Path) -> None:
    blob = _write(root, DRAFT, "one\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    assert adopted_draft.adopted_paths(root, RUN) == frozenset({DRAFT})


def test_later_edit_holding_the_draft_lines_still_descends(root: Path) -> None:
    blob = _write(root, DRAFT, "one\ntwo\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    _write(root, DRAFT, "one\ntwo\nthree\n")
    assert adopted_draft.adopted_paths(root, RUN) == frozenset({DRAFT})


def test_foreign_rewrite_dropping_the_draft_is_not_adopted(root: Path) -> None:
    blob = _write(root, DRAFT, "one\ntwo\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    _write(root, DRAFT, "unrelated\n")
    assert adopted_draft.adopted_paths(root, RUN) == frozenset()


def test_cotenant_path_absent_from_record_is_never_returned(root: Path) -> None:
    blob = _write(root, DRAFT, "one\n")
    _write(root, COTENANT, "peer\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    assert COTENANT not in adopted_draft.adopted_paths(root, RUN)


def test_deleted_path_is_not_adopted(root: Path) -> None:
    blob = _write(root, DRAFT, "one\n")
    adopted_draft.record_adoption(root, _run_json(root), {DRAFT: blob})
    (root / DRAFT).unlink()
    assert adopted_draft.adopted_paths(root, RUN) == frozenset()


def test_unknown_run_or_no_record_is_empty(root: Path) -> None:
    assert adopted_draft.adopted_paths(root, RUN) == frozenset()
    assert adopted_draft.adopted_paths(root, "warp-2026-12-04-nope-20261204T020202-aaaaaa") == frozenset()
