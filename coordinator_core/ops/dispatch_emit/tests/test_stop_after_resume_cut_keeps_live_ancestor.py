"""A resume-cut never discards a live, undischarged stop_after marker on an ancestor a fire resumed."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_contract as ac


def _run(root: Path, rid: str, *, marker: str | None = None, halt: dict | None = None, cut: bool = False, **links) -> Path:
    d = ac.record_dir(root, rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(links), encoding="utf-8")
    if marker:
        ac.write_stop_after_marker(d, marker, "em")
    if halt is not None:
        (d / "halted.json").write_text(json.dumps(halt), encoding="utf-8")
    if cut:
        (d / ac.RESUME_PARK_CUT_FILE).write_text('{"cut": "resume"}\n', encoding="utf-8")
    return d


def _lineage(root: Path, ancestor_halt: dict) -> None:
    """044003 -> 0e649c -> 340aa4 (carries the cut) -> ebcf9f (armed stop_after=plan)."""
    _run(root, "ebcf9f", marker="plan", halt=ancestor_halt)
    _run(root, "r340aa4", cut=True, resumed_from="ebcf9f")
    _run(root, "r0e649c", resumed_from="r340aa4")
    _run(root, "r044003", resumed_from="r0e649c")


def test_a_cut_run_still_inherits_a_resumed_live_marker_down_the_lineage(tmp_path: Path) -> None:
    _lineage(tmp_path, {"status": "resumed", "halted": "criterion"})

    for rid in ("r340aa4", "r0e649c", "r044003"):
        source = ac.stop_after_source(tmp_path, rid)
        assert source and source["run_id"] == "ebcf9f" and source["inherited"], rid
        assert ac.lineage_stop_after(tmp_path, rid) == ac.STOP_AFTER_PLAN


def test_a_cut_run_drops_an_ancestor_no_fire_resumed(tmp_path: Path) -> None:
    _lineage(tmp_path, {"status": "halted", "halted": "criterion"})

    assert ac.stop_after_source(tmp_path, "r044003") is None


def test_a_cut_run_drops_a_parked_ancestor_even_when_resumed(tmp_path: Path) -> None:
    _lineage(tmp_path, {"status": "resumed", "halted": ac.HALT_PARKED})

    assert ac.stop_after_source(tmp_path, "r044003") is None


def test_a_cut_run_drops_a_resumed_ancestor_whose_marker_is_no_longer_live(tmp_path: Path) -> None:
    _lineage(tmp_path, {"status": "resumed", "halted": "criterion"})
    (ac.record_dir(tmp_path, "ebcf9f") / ac.STOP_AFTER_FILE).unlink()

    assert ac.stop_after_source(tmp_path, "r044003") is None


def test_an_uncut_lineage_is_unchanged(tmp_path: Path) -> None:
    _run(tmp_path, "anc", marker="plan", halt={"status": "halted", "halted": "criterion"})
    _run(tmp_path, "child", resumed_from="anc")

    assert ac.stop_after_source(tmp_path, "child")["run_id"] == "anc"
