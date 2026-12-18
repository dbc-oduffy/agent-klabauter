"""``_write_dual`` records live-only reds as foreign ``undeclared-dirt``. Stub exports and logs."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import landing_targeted_tests, retest_targeted


def _dual(
    tmp_path: Path, *, export_summary: bool, baseline, live_red: list[str],
    write_set: tuple = (), live_detail: str = "",
) -> dict:
    root = tmp_path / "repo"
    root.mkdir()
    export_root = tmp_path / "export"
    export_root.mkdir()
    export_log, live_log, path = tmp_path / "e.log", tmp_path / "l.log", tmp_path / "rec" / "v.json"
    export_log.write_text(
        "FAILED test_a.py::t0 - boom\n" + ("1 passed, 1 failed in 0.1s\n" if export_summary else ""), encoding="utf-8",
    )
    live_log.write_text(live_detail + "".join(f"FAILED {n} - boom\n" for n in live_red), encoding="utf-8")
    path.parent.mkdir()
    meta = {"root": str(export_root), "write_set": list(write_set)}
    retest_targeted._write_dual(
        root, path, live_log, export_log, "run-x", ["test_a.py"], [], "", meta, lambda r: [], lambda r: "h" * 40,
        ("fail", None, [1], True), ("fail", None, [1], True), None, baseline,
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _base():
    return {"baseline": {"method": "isolated-export", "caused": [], "foreign": ["test_a.py::t0"],
                         "evidence": ["test_a.py::t0"]}}


def test_live_only_red_is_foreign_undeclared_dirt(tmp_path: Path) -> None:
    record = _dual(tmp_path, export_summary=True, baseline=_base(), live_red=["test_a.py::t0", "test_b.py::dirt"])
    assert record["baseline"]["foreign"] == ["test_a.py::t0", "test_b.py::dirt"]
    assert record["baseline"]["foreign_reason"] == {"test_b.py::dirt": "undeclared-dirt"}
    assert record["baseline"]["caused"] == []


_SECTION = (
    "=== FAILURES ===\n___ dirt ___\n\nAssertionError: gate RED\n  {named}\n\n"
    "___ other ___\n\nboom\n=== short test summary info ===\n"
)


def test_live_only_red_naming_a_peer_path_is_dirt_with_evidence(tmp_path: Path) -> None:
    record = _dual(
        tmp_path, export_summary=True, baseline=_base(), live_red=["test_b.py::dirt"],
        write_set=("pkg/mine.py",), live_detail=_SECTION.format(named="pkg/peer_untracked.py"),
    )
    baseline = record["baseline"]
    assert baseline["foreign_reason"] == {"test_b.py::dirt": "undeclared-dirt"} and baseline["caused"] == []
    assert "test_b.py::dirt" in baseline["evidence"]
    assert landing_targeted_tests.failed_targeted_tests(record) == ([], "pre-existing-only")


def test_live_only_red_naming_an_own_path_stays_caused_and_refuses(tmp_path: Path) -> None:
    record = _dual(
        tmp_path, export_summary=True, baseline=_base(), live_red=["test_b.py::dirt"],
        write_set=("pkg/mine.py",), live_detail=_SECTION.format(named="pkg\\mine.py"),
    )
    baseline = record["baseline"]
    assert baseline["caused"] == ["test_b.py::dirt"] and "foreign_reason" not in baseline
    assert landing_targeted_tests.failed_targeted_tests(record)[1] == "failed"


def test_baseline_skipped_gains_no_baseline_from_dirt(tmp_path: Path) -> None:
    skipped = {"baseline_skipped": {"reason": "x", "files": {}}}
    record = _dual(tmp_path, export_summary=True, baseline=skipped, live_red=["test_b.py::dirt"])
    assert "baseline" not in record and "baseline_skipped" in record


def test_export_pass_without_a_summary_records_no_dirt(tmp_path: Path) -> None:
    record = _dual(tmp_path, export_summary=False, baseline=_base(), live_red=["test_b.py::dirt"])
    assert record["baseline"]["foreign"] == ["test_a.py::t0"]
    assert "foreign_reason" not in record["baseline"]
