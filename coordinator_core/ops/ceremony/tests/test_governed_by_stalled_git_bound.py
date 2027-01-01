"""A governed_by stamp over a git that never exits returns inside the warm pool's stall hold, unstamped."""

from __future__ import annotations

import inspect
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.git import run as git_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import governed_by
from coordinator_core.warm import server

MESSAGE = "subject\n\nbody\n\nPlan: docs/plans/p.md\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_run_git_takes_a_narrow_only_wall_cap() -> None:
    param = inspect.signature(git_run.run_git).parameters.get("wall_cap")
    assert param is not None
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None


@pytest.mark.deliberate_wall_clock(reason="the bound under test is wall clock: a stalled git must not hold the pool worker past STALL_DUMP_SECS")
def test_stamp_over_a_git_that_never_exits_returns_unstamped_inside_the_pool_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_run, "_git_exe", lambda: sys.executable)
    monkeypatch.setattr(git_run, "_GC_AUTO_OFF", ("-c", "import time; time.sleep(600)"))

    t0 = time.monotonic()
    out = governed_by.stamp(MESSAGE, tmp_path)
    elapsed = time.monotonic() - t0

    assert out == MESSAGE
    assert elapsed < git_run.LOCAL_PLUMBING_BUDGET_SECS + 1.0
    assert elapsed < server.STALL_DUMP_SECS


def test_stamp_over_a_healthy_git_still_appends_the_governed_by_line(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("plan\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "plan")

    out = governed_by.stamp(MESSAGE, tmp_path)

    entries = governed_by.parse_trailers(out)
    assert [e["path"] for e in entries] == ["docs/plans/p.md"]


def test_a_staged_prompt_write_that_stalls_raises_indeterminate_inside_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
    from coordinator_core.ops.dispatch_emit import op

    monkeypatch.setattr(hrr, "bounded_write", lambda path, data, deadline_ms, **kw: hrr.STALLED)

    with pytest.raises(op.StagedPromptWriteIndeterminate):
        op._write_staged_prompt(tmp_path / "p.md", b"x", deadline_ms=10.0)
