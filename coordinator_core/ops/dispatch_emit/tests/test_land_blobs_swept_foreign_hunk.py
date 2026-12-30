"""`dispatch.land_blobs` never commits a hunk the run did not write relative to its stage-time write baseline.

Replays 36e9e459cb: a peer's hunk is already in the file at stage, so it sits in the run's baseline and, being
in the worktree when `kept.json` is captured, in the recorded blob too.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_blobs, own_edit_journal, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_blobs_contract as contract
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OWN_RUN = "ask-20261114T100000-aaaaaa"
LINES = 120


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def _body(**edits: str) -> bytes:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return ("\n".join(rows) + "\n").encode("utf-8")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "pkg").mkdir()
    (root / X).write_bytes(_body())
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setattr(run_token, "live_records", lambda r: iter([{"run_id": OWN_RUN, "session_id": "S"}]))
    return root


def _stage_and_keep(root: Path, baseline: bytes, worktree: bytes) -> None:
    """The run stages `baseline` as its write baseline; `kept.json` is captured over `worktree`."""
    rec = record_dir(root, OWN_RUN)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "manifest.json").write_text(json.dumps({"write_baseline": {X: blob_sha(baseline)}}), encoding="utf-8")
    (rec / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: blob_sha(worktree)}}}}), encoding="utf-8"
    )
    (root / X).write_bytes(worktree)


def _fire(root: Path) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=(X,)),))
    (root / "run.mjs").write_text(render_marker(request) + "\n", encoding="utf-8")
    params = {"script_path": "run.mjs", "run_id": OWN_RUN, "inline_review": reviewed(), "incomplete_chunks": []}
    return land_blobs._handler(params, repo_root=root / ".git")


def test_a_peer_hunk_in_the_baseline_and_in_kept_json_is_refused_and_head_is_unchanged(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    swept = _body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(l5="x_5 = 'PEER'"), worktree=swept)

    out = _fire(repo)

    assert out["committed"] is False, out
    assert out["refused"] == contract.FOREIGN_HUNK
    assert _git(["rev-parse", "HEAD"], repo) == head
    assert (repo / X).read_bytes() == swept


def test_with_an_own_journal_the_peer_hunk_is_left_out_of_the_landing(repo):
    swept = _body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(l5="x_5 = 'PEER'"), worktree=swept)
    own_edit_journal.append(
        record_dir(repo, OWN_RUN), X, "edit", "x_115 = 115", "x_115 = 'OWN'", run_id=OWN_RUN, agent_id="executor"
    )

    out = _fire(repo)

    landed = _git(["show", f"HEAD:{X}"], repo).splitlines()
    assert landed[4] == "x_5 = 5", (out, "the peer hunk reached HEAD")
    assert out.get("committed") is True, out
    assert landed[114] == "x_115 = 'OWN'"
    assert (repo / X).read_bytes() == swept


def test_an_adopted_edit_in_kept_json_lands_while_the_baseline_peer_hunk_stays_out(repo):
    swept = _body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(l5="x_5 = 'PEER'"), worktree=swept)
    rec = record_dir(repo, OWN_RUN)
    adopted = {"path": X, "old": "x_115 = 115", "new": "x_115 = 'OWN'", "run": "ask-20261114T090000-bbbbbb"}
    (rec / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: blob_sha(swept)}, "adopted": [adopted]}}}), encoding="utf-8"
    )

    out = _fire(repo)

    landed = _git(["show", f"HEAD:{X}"], repo).splitlines()
    assert out.get("committed") is True, out
    assert landed[4] == "x_5 = 5"
    assert landed[114] == "x_115 = 'OWN'"
    assert out.get("adopted_from") == {X: ["ask-20261114T090000-bbbbbb"]}


def test_an_adopted_edit_that_does_not_replay_onto_head_is_still_refused(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    swept = _body(l5="x_5 = 'PEER'", l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(l5="x_5 = 'PEER'"), worktree=swept)
    rec = record_dir(repo, OWN_RUN)
    adopted = {"path": X, "old": "x_115 = 'NOT IN HEAD'", "new": "x_115 = 'OWN'", "run": "ask-20261114T090000-bbbbbb"}
    (rec / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: blob_sha(swept)}, "adopted": [adopted]}}}), encoding="utf-8"
    )

    out = _fire(repo)

    assert out["committed"] is False, out
    assert out["refused"] == contract.FOREIGN_HUNK
    assert _git(["rev-parse", "HEAD"], repo) == head


def test_a_run_with_no_write_baseline_lands_and_reports_the_diagnostic(repo):
    own = _body(l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(), worktree=own)
    (record_dir(repo, OWN_RUN) / "manifest.json").write_text(json.dumps({}), encoding="utf-8")

    out = _fire(repo)

    assert out["committed"] is True, out
    assert any("no write baseline" in d for d in out.get("diagnostics", [])), out


def test_a_file_the_run_wrote_whole_against_a_clean_baseline_lands(repo):
    own = _body(l5="x_5 = 'OWN5'", l115="x_115 = 'OWN'")
    _stage_and_keep(repo, baseline=_body(), worktree=own)

    out = _fire(repo)

    assert out["committed"] is True, out
    assert _git(["show", f"HEAD:{X}"], repo).encode() + b"\n" == own
