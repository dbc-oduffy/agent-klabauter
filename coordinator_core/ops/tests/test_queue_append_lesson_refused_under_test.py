"""A running test cannot write a lesson outside a temporary root (``queue.append``).

The temporary roots are narrowed to ``tmp_path/temp``, so ``tmp_path/repo`` stands for a
non-temporary root and nothing live is ever aimed at.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import temp_layout
from coordinator_core.ops import queue_append
from coordinator_core.telemetry import op_latency


@pytest.fixture
def roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> "tuple[Path, Path]":
    temp, repo = tmp_path / "temp", tmp_path / "repo"
    temp.mkdir()
    repo.mkdir()
    monkeypatch.setattr(queue_append, "_lesson_temp_roots", lambda: [str(temp)])
    monkeypatch.delenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, raising=False)
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    return temp, repo


def _write(worktree: Path) -> dict:
    return queue_append.append_queue_entry(
        "lessons",
        title="refusal probe",
        body="body",
        scope="project",
        status="open",
        caller_worktree=worktree,
    )


@pytest.mark.parametrize("route", [None, op_latency.WARM_SERVER])
def test_non_temporary_target_is_refused_and_nothing_is_created(roots, monkeypatch, route) -> None:
    _, repo = roots
    if route:
        monkeypatch.setenv(op_latency.ROUTE_ENV, route)
    with pytest.raises(queue_append._LiveLessonWriteUnderTest, match="lessons"):
        _write(repo)
    assert list(repo.iterdir()) == []


def test_non_temporary_redirect_is_refused_before_it_is_stamped(roots, monkeypatch) -> None:
    _, repo = roots
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(repo / "redirect"))
    with pytest.raises(queue_append._LiveLessonWriteUnderTest):
        _write(repo)
    assert list(repo.iterdir()) == []


def test_temporary_target_is_written(roots) -> None:
    temp, _ = roots
    out_path = Path(_write(temp)["out_path"])
    assert out_path.is_file()
    assert out_path.parent == temp / "state" / "lessons"


def test_without_a_test_marker_nothing_is_refused(roots, monkeypatch) -> None:
    _, repo = roots
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert Path(_write(repo)["out_path"]).is_file()


def test_real_temp_roots_admit_the_default_basetemp() -> None:
    basetemp = temp_layout.pytest_basetemp_root(Path(__file__).parents[3])
    queue_append._refuse_live_lesson_write(str(basetemp / "1-abc" / "state" / "lessons" / "x.yaml"))
