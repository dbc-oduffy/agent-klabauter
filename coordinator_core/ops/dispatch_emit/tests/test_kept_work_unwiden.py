"""kept_work.manifest_paths honours the widen record's un-widen tombstone."""

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen, kept_work

SHA = "a" * 40


def _run(tmp_path: Path, rows: list, baseline: dict) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    doc = {"rows": rows, "review_declared_paths": [], "write_baseline": baseline}
    (tmp_path / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
    return tmp_path


def test_manifest_paths_omits_a_tombstoned_rows_path(tmp_path: Path) -> None:
    rdir = _run(
        tmp_path,
        [{"id": "C1", "writes": ["c.py"]}, {"id": "W2", "writes": ["w.py"]}],
        {"c.py": SHA, "w.py": SHA},
    )
    assert kept_work.manifest_paths([rdir]) == {"c.py", "w.py"}
    in_run_widen.record_unwiden(rdir, "W2")
    assert kept_work.manifest_paths([rdir]) == {"c.py"}


def test_manifest_paths_keeps_a_path_another_row_declares(tmp_path: Path) -> None:
    rdir = _run(
        tmp_path,
        [{"id": "C1", "writes": ["s.py"]}, {"id": "W2", "writes": ["s.py"]}],
        {"s.py": SHA},
    )
    in_run_widen.record_unwiden(rdir, "W2")
    assert kept_work.manifest_paths([rdir]) == {"s.py"}


def test_manifest_paths_drops_a_widened_record_of_the_tombstoned_row(tmp_path: Path) -> None:
    rdir = _run(tmp_path, [{"id": "C1", "writes": ["c.py"]}], {})
    in_run_widen.record_widen(rdir, "W2", "w.py")
    assert kept_work.manifest_paths([rdir]) == {"c.py", "w.py"}
    in_run_widen.record_unwiden(rdir, "W2")
    assert kept_work.manifest_paths([rdir]) == {"c.py"}


def test_manifest_paths_counts_a_path_re_recorded_after_the_tombstone(tmp_path: Path) -> None:
    rdir = _run(tmp_path, [{"id": "C1", "writes": ["c.py"]}], {})
    in_run_widen.record_widen(rdir, "W2", "w.py")
    in_run_widen.record_unwiden(rdir, "W2")
    in_run_widen.record_widen(rdir, "W2", "w.py")
    assert kept_work.manifest_paths([rdir]) == {"c.py", "w.py"}


def test_malformed_line_still_raises(tmp_path: Path) -> None:
    rdir = _run(tmp_path, [{"id": "C1", "writes": ["c.py"]}], {})
    (rdir / in_run_widen.WIDEN_RECORD_NAME).write_text('{"unwiden": "W2"}\nnot json\n', encoding="utf-8")
    with pytest.raises(kept_work.WideningEvidenceError):
        kept_work.manifest_paths([rdir])


def test_manifest_paths_covers_a_moved_path_and_matches_a_dot_slash_record(tmp_path: Path) -> None:
    rdir = _run(tmp_path, [{"id": "C1", "writes": ["c.py"]}, {"id": "C2", "writes": ["d.py"]}], {})
    (rdir / in_run_widen.WIDEN_RECORD_NAME).write_text('{"row": "C1", "path": "./m.py"}\n', encoding="utf-8")
    in_run_widen.record_move(rdir, "m.py", "C1", "C2", reason="r", witness="w")
    in_run_widen.record_unwiden(rdir, "C1")
    assert kept_work.manifest_paths([rdir]) == {"d.py", "m.py"}


def test_a_move_line_with_a_blank_row_or_an_unknown_line_still_raises(tmp_path: Path) -> None:
    rdir = _run(tmp_path, [{"id": "C1", "writes": ["c.py"]}], {})
    sink = rdir / in_run_widen.WIDEN_RECORD_NAME
    sink.write_text('{"move": "m.py", "from": "C1", "to": " "}\n', encoding="utf-8")
    with pytest.raises(kept_work.WideningEvidenceError):
        kept_work.manifest_paths([rdir])
    sink.write_text('{"mystery": 1}\n', encoding="utf-8")
    with pytest.raises(kept_work.WideningEvidenceError):
        kept_work.manifest_paths([rdir])
