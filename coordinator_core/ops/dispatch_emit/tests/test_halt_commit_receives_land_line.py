"""A halted run whose rows are DONE lands a non-empty pathspec: the halt commit never reaches commit_v2 empty.

Replays the review-prep halt shape: ``state/warp`` is git-ignored, the run record is run state, and
the DONE rows' product is held record-only under a non-ledger halt, so the landable set is only
what the halt writes itself.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, process_artifact_policy
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

RUN = "warp-2026-12-08-deny-registry-nine-guard-cases-2026-12-08-tf-coordinator-core-bash-guards-tests-te-c75b8761c1f4-20261208T114842-f6bd09"
HALT = {"halted": "review_blocked", "reason": "foreign-prep-prefix: manifest-x-prep.diff"}
PRODUCT = ("coordinator_core/x/a.py", "coordinator_core/x/b.py")


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: True)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, ".gitignore", f"{RECORD_DIR_ROOT}/\n")
    _write(tmp_path, "README.md", "seed\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    _write(tmp_path, f"{RECORD_DIR_ROOT}/{RUN}/run.json", json.dumps({}))
    for i, p in enumerate(PRODUCT):
        _write(tmp_path, p, f"v = {i}\n")
        _write(tmp_path, f"reports/C{i}.md", f"DONE: C{i}\n")
    chunks = tuple(
        ChunkCommit(id=f"C{i}", title=f"C{i}", paths=(p,), report=f"reports/C{i}.md") for i, p in enumerate(PRODUCT)
    )
    _write(tmp_path, "run.mjs", render_marker(CommitRequest(chunks=chunks, session_id=None, repo_root=None, plan_path=None)) + "\n")
    return tmp_path


def _spy(monkeypatch) -> list:
    seen: list = []
    real = halted_record_commit._commit_v2_retrying_ref_cas

    def spy(worktree_root, repo_root, commit_params):
        seen.append([*commit_params.get("paths", ()), *commit_params.get("deleted_paths", ())])
        return real(worktree_root, repo_root, commit_params)

    monkeypatch.setattr(halted_record_commit, "_commit_v2_retrying_ref_cas", spy)
    return seen


def _params() -> dict:
    return {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: HALT}


def test_a_halt_whose_rows_are_done_commits_a_non_empty_pathspec(repo, monkeypatch):
    seen = _spy(monkeypatch)

    out = halted_record_commit.commit_halted_record(repo, repo, _params())

    assert out["committed"] is False and out["sha"] is None, out
    assert out["missing_code_writes"] == sorted(PRODUCT), out
    sha = out["halt_commit"]["sha"]
    assert out["halt_commit"]["committed"] is True and isinstance(sha, str), out
    assert len(seen) == 1 and seen[0], seen
    assert seen[0] == [f"state/run-evidence/2026-12/{RUN}/outcome.json"], seen
    names = _git(repo, "show", "--name-only", "--format=", sha).split()
    assert names == seen[0], names
    assert out["withheld"] == {p: "halt-record-only" for p in PRODUCT}, out


def test_a_halt_with_nothing_landable_never_reaches_commit_v2(repo, monkeypatch):
    monkeypatch.setattr(process_artifact_policy, "hosts_coordinator_state", lambda root: False)
    seen = _spy(monkeypatch)

    out = halted_record_commit.commit_halted_record(repo, repo, _params())

    assert seen == [], seen
    assert out["committed"] is False and out["nothing_to_commit"] is True, out
