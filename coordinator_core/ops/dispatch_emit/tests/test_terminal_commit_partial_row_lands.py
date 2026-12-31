"""An executor-PARTIAL row whose declared files are all record paths or in a clean review's slice
lands through the partial_committed route and stays incomplete."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.land_run import _partial_chunks as land_run_partial_chunks
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PARTIAL = "PARTIAL: wrote the file\nNot done: `rebuild` AC, EM must run it\n"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


def _review(slice_files=(), delivery="FAIL"):
    return {
        **reviewed(),
        "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [],
                 "slice_files": list(slice_files)},
        "delivery": {"verdict": delivery, "product_files": 1},
        "integration": {"sidecar": "s", "unresolved": [], "confinement_violations": 0},
    }


def _stage(repo: Path, paths, report_text: str = _PARTIAL, write=True) -> str:
    if write:
        for p in paths:
            (repo / p).write_text("new\n", encoding="utf-8")
    (repo / "report-C1.md").write_text(report_text, encoding="utf-8")
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="row", paths=tuple(paths), report="report-C1.md"),)
    )
    (repo / "run.mjs").write_text("// emitted\n" + render_marker(request) + "\n", encoding="utf-8")
    return "run.mjs"


def _call(repo: Path, script: str, review: dict) -> dict:
    return terminal_commit._handler(
        {"script_path": script, "incomplete_chunks": ["C1"], "inline_review": review},
        repo_root=repo / ".git",
    )


def test_untracked_declared_md_without_slice_lands_and_row_stays_open(repo):
    (repo / "neighbour.txt").write_text("x\n", encoding="utf-8")
    out = _call(repo, _stage(repo, ["notes.md"]), _review())
    assert out["committed"] is True, out
    assert out["partial_committed"] == ["C1"]
    assert out["chunks_committed"] == []
    assert out.get("rows_coded", {}) == {}
    assert "rebuild" in out["blockers"]["C1"]
    assert "notes.md" in _git(["ls-tree", "-r", "--name-only", "HEAD"], repo)
    assert "neighbour.txt" not in _git(["ls-tree", "-r", "--name-only", "HEAD"], repo)
    assert "?? neighbour.txt" in _git(["status", "--porcelain"], repo)


def test_py_in_clean_review_slice_lands_with_delivery_fail(repo):
    out = _call(repo, _stage(repo, ["a.py"]), _review(slice_files=["a.py"], delivery="FAIL"))
    assert out["committed"] is True, out
    assert out["partial_committed"] == ["C1"]
    assert out["chunks_committed"] == []
    assert "a.py" in _git(["ls-tree", "-r", "--name-only", "HEAD"], repo)


def test_py_outside_the_slice_stays_withheld(repo):
    out = _call(repo, _stage(repo, ["a.py"]), _review(slice_files=["other.py"]))
    assert out["nothing_to_commit"] is True
    assert out["stranded"] == {"C1": ["a.py"]}
    assert "a.py" not in _git(["ls-files"], repo)


def test_md_plus_py_outside_the_slice_stays_withheld(repo):
    out = _call(repo, _stage(repo, ["notes.md", "a.py"]), _review(slice_files=["other.py"]))
    assert out["nothing_to_commit"] is True
    assert "notes.md" not in _git(["ls-files"], repo)


def test_blocked_report_still_strands(repo):
    out = _call(repo, _stage(repo, ["notes.md"], "BLOCKED: no runtime\n"), _review())
    assert out["nothing_to_commit"] is True
    assert out["stranded"] == {"C1": ["notes.md"]}
    assert "notes.md" not in _git(["ls-files"], repo)


def test_partial_row_that_changed_nothing_commits_nothing(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    out = _call(repo, _stage(repo, ["README.md"], write=False), _review())
    assert _git(["rev-parse", "HEAD"], repo) == head
    assert out.get("committed") is not True


def test_peer_held_path_is_withheld(repo):
    script = _stage(repo, ["notes.md"])
    out = terminal_commit._handler(
        {"script_path": script, "incomplete_chunks": ["C1"], "inline_review": _review(),
         "held": [{"chunk": "C1", "reason": "peer holds it"}]},
        repo_root=repo / ".git",
    )
    assert out.get("committed") is not True
    assert "notes.md" not in _git(["ls-files"], repo)


def test_without_inline_review_the_row_is_still_withheld(repo):
    (repo / "report-C1.md").write_text(_PARTIAL, encoding="utf-8")
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="row", paths=("notes.md",), report="report-C1.md"),)
    )
    blockers: dict = {}
    assert land_run_partial_chunks(repo, request, {"C1"}, blockers) == []
    assert "C1" in blockers
    assert terminal_commit._partial_chunks(repo, request, {"C1"}, {}) == []


def test_land_run_partial_chunks_lands_declared_md_and_keeps_blocker(repo):
    (repo / "report-C1.md").write_text(_PARTIAL, encoding="utf-8")
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="row", paths=("notes.md",), report="report-C1.md"),)
    )
    blockers: dict = {}
    got = land_run_partial_chunks(repo, request, {"C1"}, blockers, _review())
    assert [c.id for c in got] == ["C1"]
    assert "rebuild" in blockers["C1"]
    py = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="row", paths=("a.py",), report="report-C1.md"),)
    )
    assert land_run_partial_chunks(repo, py, {"C1"}, {}, _review(slice_files=["other.py"])) == []
    assert [c.id for c in land_run_partial_chunks(repo, py, {"C1"}, {}, _review(slice_files=["a.py"]))] == ["C1"]
