"""`fire.open_records_of_run`: a guard asks it for every shell call, so it reads the run's open fires and nothing else."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire


def _put(folder: Path, fire_id: str, run_id: str | None, state: str) -> Path:
    path = fire._record_path(folder, fire_id)
    fire._write_record(path, {"fire_id": fire_id, "run_id": run_id, "state": state})
    return path


def _ids(folder: Path) -> list:
    return sorted(r["fire_id"] for r in fire.open_records_of_run(folder, "mine"))


def test_only_the_runs_open_fires_are_found_and_no_other_record_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(30):
        _put(tmp_path, f"x{i}", "theirs" if i % 2 else "mine", "exited")
    _put(tmp_path, "waits", "mine", "pending")
    _put(tmp_path, "runs", "mine", "running")
    _put(tmp_path, "other", "theirs", "running")
    _put(tmp_path, "bare", None, "running")
    seen: list = []
    real = fire._read_record
    monkeypatch.setattr(fire, "_read_record", lambda path: seen.append(path.stem) or real(path))
    assert _ids(tmp_path) == ["runs", "waits"]
    assert sorted(seen) == ["runs", "waits"]


def test_a_fire_leaves_when_it_exits_and_comes_back_when_it_runs_again(tmp_path: Path) -> None:
    _put(tmp_path, "a", "mine", "running")
    assert _ids(tmp_path) == ["a"]
    _put(tmp_path, "a", "mine", "exited")
    assert _ids(tmp_path) == [] and not list((tmp_path / fire.OPEN_FIRES_DIR).iterdir())
    _put(tmp_path, "a", "mine", "running")
    assert _ids(tmp_path) == ["a"]


def test_the_record_decides_not_the_file(tmp_path: Path) -> None:
    path = _put(tmp_path, "a", "mine", "running")
    path.write_bytes(path.read_bytes().replace(b"running", b"exited"))
    _put(tmp_path, "gone", "mine", "running").unlink()
    assert _ids(tmp_path) == []


def test_a_discarded_reservation_leaves_no_file(tmp_path: Path) -> None:
    fire._discard_reservation(_put(tmp_path, "a", "mine", "pending"))
    assert not list((tmp_path / fire.OPEN_FIRES_DIR).iterdir())


def test_no_registry_is_no_fire(tmp_path: Path) -> None:
    assert _ids(tmp_path / "absent") == []
