"""since_base_overlap: the halt lane's code-write commit ("halted: land the verified code writes of <run>") is the
named run's own, or its sizing lineage's; another run's same subject is still foreign."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git import since_base_overlap
from coordinator_core.git.tests.test_since_base_overlap import PATH, _halt_record_setup
from coordinator_core.ops.dispatch_emit.ask_contract import halted_code_run_id, halted_run_id

_RUN = "warp-2026-12-19-grok-mail-midturn-wake-rollcall-15070b-20261219T152501-5d3772"
_REFIRE = "warp-2026-12-19-grok-mail-midturn-wake-rollcall-15070b-20261219T170000-aaaaaa"
_OTHER = "warp-2026-12-19-some-other-sizing-bbbbbb-20261219T152501-5d3772"


def _subject(run: str, suffix: str = "") -> str:
    return f"halted: land the verified code writes of {run}{suffix}"


@pytest.mark.parametrize("suffix", ["", " (process files)"])
def test_own_code_write_halt_commit_is_not_overlap(tmp_path: Path, suffix: str) -> None:
    base = _halt_record_setup(tmp_path, _subject(_RUN, suffix))

    assert since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=_RUN) == []


def test_same_lineage_code_write_halt_commit_is_own(tmp_path: Path) -> None:
    base = _halt_record_setup(tmp_path, _subject(_RUN))

    assert since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=_REFIRE) == []


def test_another_runs_code_write_halt_commit_is_still_foreign(tmp_path: Path) -> None:
    base = _halt_record_setup(tmp_path, _subject(_OTHER))

    assert len(since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=_RUN)) == 1


def test_a_code_write_halt_commit_with_no_run_id_is_foreign(tmp_path: Path) -> None:
    base = _halt_record_setup(tmp_path, _subject(_RUN))

    assert len(since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=None)) == 1


def test_halted_run_id_is_not_widened_to_the_code_write_subject() -> None:
    assert halted_run_id(_subject(_RUN)) is None
    assert halted_code_run_id(_subject(_RUN)) == _RUN
    assert halted_code_run_id(_subject(_RUN, " (process files)")) == _RUN
    assert halted_code_run_id(f"warp: record halted {_RUN} run artifacts") is None
    assert halted_code_run_id("halted: land the verified code writes of ../evil") is None
