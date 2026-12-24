"""`ceremony.commit_v2` `blobs_from: "withheld-own-delta"` re-derives a record's `unlandable` path live: the
run's own hunk lands over a peer-shared file, an overlapping peer hunk still refuses. Throwaway repos under `tmp_path`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SID = "m\n\nSession-Id: 11111111-1111-4111-8111-111111111111"
_RUN = "warp-2026-12-11-rederive-test-aaaaaa-20261211T000000-bbbbbb"
_PEER = "warp-2026-12-11-rederive-peer-cccccc-20261211T000000-dddddd"
_F = "f.py"


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, 11)).encode("utf-8")


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(repo.parent))
    return git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _setup(tmp_path: Path, monkeypatch, worktree: bytes, peer_old: str, peer_new: str) -> Path:
    """HEAD holds `line1..10`; the run's record lists `f.py` as unlandable; the worktree holds `worktree`;
    a live peer journaled `peer_old` -> `peer_new` on `f.py`."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / _F).write_bytes(_text({}))
    _git(repo, "add", "--", _F)
    _git(repo, "commit", "-q", "-m", "seed")
    base = _git(repo, "rev-parse", "HEAD").strip()
    head_blob = _git(repo, "rev-parse", f"HEAD:{_F}").strip()
    rec = record_dir(repo, _RUN)
    rec.mkdir(parents=True)
    (rec / "halted.json").write_text(json.dumps({"status": "halted", "run_base_sha": base}), encoding="utf-8")
    (rec / "manifest.json").write_text(json.dumps({"rows": [], "write_baseline": {_F: head_blob}}), encoding="utf-8")
    (rec / "withheld-own-delta.json").write_text(json.dumps({"paths": {}, "unlandable": [_F]}), encoding="utf-8")
    peer = record_dir(repo, _PEER)
    peer.mkdir(parents=True)
    (peer / "manifest.json").write_text(json.dumps({"rows": []}), encoding="utf-8")
    own_edit_journal.append(peer, _F, "edit", peer_old, peer_new)
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: (_PEER,) if path == _F else ()
    )
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    (repo / _F).write_bytes(worktree)
    return repo


def _call(repo: Path, **params) -> dict:
    params.setdefault("message", _SID)
    return commit_v2._handler(params, repo_root=repo / ".git")


def test_an_unlandable_path_with_a_claimed_non_overlapping_peer_hunk_lands_only_the_runs_hunk(tmp_path, monkeypatch):
    tree = _text({2: "OWN", 8: "PEERTEXT"})
    repo = _setup(tmp_path, monkeypatch, tree, "line8", "PEERTEXT")

    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta", paths=[_F])

    assert reply["committed"] is True
    assert _git(repo, "show", f"HEAD:{_F}").encode() == _text({2: "OWN"})
    assert (repo / _F).read_bytes() == tree
    assert "PEERTEXT" in _git(repo, "diff", "HEAD", "--", _F)


def test_paths_absent_lands_the_nameable_unlandable_path(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch, _text({2: "OWN", 8: "PEERTEXT"}), "line8", "PEERTEXT")

    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta")

    assert reply["committed"] is True
    assert _git(repo, "show", f"HEAD:{_F}").encode() == _text({2: "OWN"})


def test_an_unlandable_path_whose_own_hunk_overlaps_a_peer_hunk_stays_refused_with_the_reason(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch, _text({2: "OWN", 3: "PEERTEXT"}), "line3", "PEERTEXT")
    head = _git(repo, "rev-parse", "HEAD")

    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta", paths=[_F])

    assert reply["committed"] is False and reply["refused"] == "blobs-from-path-unrecorded"
    assert "overlaps" in reply["error"]
    assert _git(repo, "rev-parse", "HEAD") == head


def test_paths_absent_with_only_an_unnameable_unlandable_path_commits_nothing(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch, _text({2: "OWN", 3: "PEERTEXT"}), "line3", "PEERTEXT")
    head = _git(repo, "rev-parse", "HEAD")

    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta")

    assert reply["committed"] is False
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_path_the_record_never_listed_is_still_unrecorded(tmp_path, monkeypatch):
    repo = _setup(tmp_path, monkeypatch, _text({2: "OWN"}), "line8", "PEERTEXT")
    (repo / "other.py").write_bytes(b"x\n")

    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta", paths=["other.py"])

    assert reply["committed"] is False and reply["refused"] == "blobs-from-path-unrecorded"
