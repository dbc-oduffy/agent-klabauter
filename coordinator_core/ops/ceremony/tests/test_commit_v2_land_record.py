"""
coordinator_core.ops.ceremony.tests.test_commit_v2_land_record

Purpose: a keyed `ceremony.commit_v2` writes a `safe_commit` land record (attempt id, base, expected
blobs) before it commits and the landed sha after; an unkeyed (cold) call writes nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_intent
from coordinator_core.warm import dispatch_ack, dispatch_fence
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SID = "11111111-2222-4333-8444-555555555555"
_KEY = "1234-0-5678"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    _git(["config", "core.autocrlf", "false"], root)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(["add", "--", "a.txt"], root)
    _git(["commit", "-q", "-m", "hand-committed a"], root)
    (root / "a.txt").write_text("a2\n", encoding="utf-8")
    return root


@pytest.fixture
def journal(tmp_path):
    claim_dir = tmp_path / "svc" / "claims"
    claim_dir.mkdir(parents=True)
    dispatch_fence.hold(str(claim_dir), _KEY)
    yield dispatch_ack.journal_dir_beside(claim_dir)
    dispatch_fence.release()
    land_intent._held = None


def _params(**extra) -> dict:
    return {"paths": ["a.txt"], "message": "change a\n\nAttempt-Id: feedface", "session_id": _SID, **extra}


def test_a_keyed_commit_journals_intent_then_the_landed_sha(repo, journal):
    base = _git(["rev-parse", "HEAD"], repo)
    params = _params()

    reply = commit_v2._handler(params, repo_root=repo / ".git")

    assert reply["committed"] is True
    rec = dispatch_ack.read_land_intent(journal, _KEY)
    assert rec["kind"] == land_intent.KIND_SAFE_COMMIT
    assert rec["attempt_id"] == "feedface"
    assert rec["base"] == base
    assert rec["phase"] == "committed" and rec["sha"] == reply["sha"]
    assert rec["committed_shas"] == [reply["sha"]]
    assert rec["retry_params"] == params


@pytest.mark.parametrize("gate_check", [False, True])
def test_intent_is_available_during_gates_only_for_a_mutation(repo, journal, monkeypatch, gate_check):
    seen = []

    def refuse(*args, **kwargs):
        seen.append(dispatch_ack.read_land_intent(journal, _KEY))
        return "test gate refusal"

    monkeypatch.setattr(commit_v2, "_pre_commit_gates", refuse)
    params = _params(gate_check=True) if gate_check else _params()
    commit_v2._handler(params, repo_root=repo / ".git")

    assert len(seen) == 1
    if gate_check:
        assert seen[0] is None
    else:
        assert seen[0]["phase"] == "claimed"
        assert seen[0]["retry_params"] == params


def test_intent_is_on_disk_at_committing_before_commit_paths_runs(repo, journal, monkeypatch):
    seen: dict = {}
    real = commit_v2.commit_paths

    def spy(*a, **k):
        seen["rec"] = dispatch_ack.read_land_intent(journal, _KEY)
        return real(*a, **k)

    monkeypatch.setattr(commit_v2, "commit_paths", spy)

    commit_v2._handler(_params(), repo_root=repo / ".git")

    assert seen["rec"]["phase"] == "committing"
    assert seen["rec"]["base"] == _git(["rev-parse", "HEAD~1"], repo)
    assert "sha" not in seen["rec"]


def test_expected_content_sha256_is_journaled_as_the_expected_blob(repo, journal, monkeypatch):
    import hashlib

    digest = hashlib.sha256(b"a2\n").hexdigest()
    seen: dict = {}
    real = commit_v2.commit_paths

    def spy(*a, **k):
        seen["rec"] = dispatch_ack.read_land_intent(journal, _KEY)
        return real(*a, **k)

    monkeypatch.setattr(commit_v2, "commit_paths", spy)

    commit_v2._handler(_params(expected_content_sha256={"a.txt": digest}), repo_root=repo / ".git")

    assert seen["rec"]["expected_blobs"] == {"a.txt": {"sha256": digest}}


def test_partial_blob_expectations_cannot_attribute_a_landing(repo, journal, monkeypatch):
    import hashlib

    (repo / "b.txt").write_bytes(b"b\n")
    real = commit_v2.commit_paths

    def spy(*args, **kwargs):
        record = dispatch_ack.read_land_intent(journal, _KEY)
        assert record["phase"] == "committing"
        assert not record.get("expected_blobs")
        return real(*args, **kwargs)

    monkeypatch.setattr(commit_v2, "commit_paths", spy)
    params = _params(
        paths=["a.txt", "b.txt"], message="change both", ignored_untracked=[],
        expected_content_sha256={"a.txt": hashlib.sha256(b"a2\n").hexdigest()},
    )
    assert commit_v2._handler(params, repo_root=repo / ".git")["committed"] is True


def test_an_unkeyed_commit_writes_no_record_and_still_lands(repo):
    reply = commit_v2._handler(_params(), repo_root=repo / ".git")

    assert reply["committed"] is True
    assert land_intent._held is None
