"""dispatch.land_run lands a DONE chunk that reads a needed file from scratch and reports one line as
`scratch_input_advisory`; the clean variant lands with no advisory."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.benchmarks import terminal_commit_full_path as driver
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    """A built run whose one DONE chunk writes `a.py`; returns `(repo, land)`."""
    repo, script = driver.build_fixture(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", driver.SESSION_ID)
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "machine-scratch"))
    monkeypatch.setattr(land_run, "_launch_close_job", lambda root, key, batons, memo: True)
    request = CommitRequest(chunks=(ChunkCommit(id="C3", title="t3", paths=("a.py",)),), plan_path=driver.PLAN_REL)
    (repo / script).write_text("// emitted script\n" + render_marker(request) + "\n", encoding="utf-8")
    inline_review = copy.deepcopy(driver.INLINE_REVIEW)
    sidecar = tmp_path / "review-sidecar.md"
    sidecar.write_text("verdict: PASS\n", encoding="utf-8")
    inline_review["wave_reviews"] = [{"slice_id": "s1", "verdict": "PASS", "sidecar_path": str(sidecar)}]

    def land() -> dict:
        return land_run._handler(
            {
                "script_path": script, "incomplete_chunks": [], "session_id": driver.SESSION_ID,
                "inline_review": inline_review,
            },
            repo_root=repo / ".git",
        )

    return repo, land


def test_a_scratch_read_lands_with_one_advisory_line(run) -> None:
    repo, land = run
    (repo / "a.py").write_text('MODEL = load("scratch/likeness/models/face.task")\n', encoding="utf-8")
    before = _head(repo)

    out = land()

    assert out["committed"] is True, out
    assert out.get("refused") is None, out
    assert _head(repo) != before
    assert len(out["scratch_input_advisory"]) == 1, out
    assert "a.py:1" in out["scratch_input_advisory"][0]


def test_a_clean_chunk_lands_without_the_key(run) -> None:
    repo, land = run
    (repo / "a.py").write_text("v = 2\n", encoding="utf-8")
    before = _head(repo)

    out = land()

    assert out["committed"] is True, out
    assert "scratch_input_advisory" not in out, out
    assert _head(repo) != before
