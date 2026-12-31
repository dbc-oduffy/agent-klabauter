"""A resumed run's commit legs read the resume script from the run record, never a fixed scratch path."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_rows_commit, run_landing
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-08-resume-demo-20261208T000000-aaaaaa"
SCRATCH = f"scratch/warp/{RUN}.workflow.mjs"
RESUME = f"state/warp/{RUN}/resume-script.workflow.mjs"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout


def _repo(tmp_path: Path, *, resumed: bool) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "a.py").write_text("a = 0\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    marker = render_marker(CommitRequest(chunks=(ChunkCommit(id="r1", title="first", paths=("a.py",)),)))
    target = root / (RESUME if resumed else SCRATCH)
    target.parent.mkdir(parents=True)
    target.write_text(marker + "\n", encoding="utf-8")
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    return root


def test_halted_rows_commit_reads_the_resume_script_when_scratch_path_is_missing(tmp_path):
    root = _repo(tmp_path, resumed=True)

    out = halted_rows_commit._handler(
        {"script_path": SCRATCH, "run_id": RUN, "delivered": ["r1"]}, repo_root=root / ".git"
    )

    assert out["ok"] is True, out
    assert [x["row"] for x in out["landed"]] == ["r1"]


def test_halted_rows_commit_without_run_id_uses_the_param_path_and_still_refuses_a_missing_script(tmp_path):
    root = _repo(tmp_path, resumed=True)

    out = halted_rows_commit._handler(
        {"script_path": SCRATCH, "delivered": ["r1"]}, repo_root=root / ".git"
    )

    assert out["ok"] is False


def test_run_landing_reads_the_resume_script_for_a_resumed_run(tmp_path):
    root = _repo(tmp_path, resumed=True)

    request, _run_dir, text = run_landing._read_request(root, {"script_path": SCRATCH, "run_id": RUN})

    assert [c.id for c in request.chunks] == ["r1"]
    assert "terminal-commit-request" in text


def test_run_landing_without_a_resume_script_reads_the_scratch_script(tmp_path):
    root = _repo(tmp_path, resumed=False)

    request, _run_dir, _text = run_landing._read_request(root, {"script_path": SCRATCH, "run_id": RUN})

    assert [c.id for c in request.chunks] == ["r1"]


def test_run_landing_without_run_id_refuses_a_missing_param_path(tmp_path):
    root = _repo(tmp_path, resumed=True)

    with pytest.raises(run_landing._Refused):
        run_landing._read_request(root, {"script_path": SCRATCH})


def test_terminal_recovery_commits_the_recorded_own_delta_blob_of_a_resumed_run(tmp_path, monkeypatch):
    import json

    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.ops.dispatch_emit.hunk_provenance import recorded_own_delta

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = _repo(tmp_path, resumed=True)
    mine = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=str(root), input="a = 1\n", capture_output=True, text=True,
        check=True, **no_console_creationflags(),
    ).stdout.strip()
    (root / "state" / "warp" / RUN / "withheld-own-delta.json").write_text(
        json.dumps({"paths": {"a.py": {"blob": mine}}}), encoding="utf-8"
    )
    (root / "a.py").write_text("a = 1\npeer = 2\n", encoding="utf-8")

    blobs = recorded_own_delta(root, RUN)
    reply = commit_v2._handler(
        {"paths": ["a.py"], "supplied_blobs": blobs,
         "message": "m\n\nSession-Id: 11111111-1111-4111-8111-111111111111"},
        repo_root=root / ".git",
    )

    assert blobs == {"a.py": mine}
    assert reply["committed"] is True
    assert _git(["rev-parse", "HEAD:a.py"], root).strip() == mine
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 1\npeer = 2\n"
