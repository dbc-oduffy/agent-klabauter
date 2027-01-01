"""`ceremony.commit_v2` `run_id` + `blobs_from: "withheld-own-delta"` lands the run record's blobs with no
worktree read, so a CRLF worktree cannot reach the commit; a bad `blobs_from`, a missing record and an
unrecorded path each refuse before any write. Throwaway repos under `tmp_path`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SID = "m\n\nSession-Id: 11111111-1111-4111-8111-111111111111"
_RUN = "warp-2026-12-11-blobs-from-test-aaaaaa-20261211T000000-bbbbbb"


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(repo.parent))
    return git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        input=stdin, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "a.txt").write_bytes(b"base\n")
    (repo / "b.txt").write_bytes(b"base\n")
    _git(repo, "add", "--", "a.txt", "b.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _record(repo: Path, paths: dict) -> None:
    rec = repo / "state" / "warp" / _RUN
    rec.mkdir(parents=True)
    doc = {"paths": {p: {"blob": _git(repo, "hash-object", "-w", "--stdin", stdin=t).strip()} for p, t in paths.items()}}
    (rec / "withheld-own-delta.json").write_text(json.dumps(doc), encoding="utf-8", newline="\n")


def _call(repo: Path, **params) -> dict:
    params.setdefault("message", _SID)
    return commit_v2._handler(params, repo_root=repo / ".git")


def test_blobs_from_lands_the_lf_record_blobs_over_crlf_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    _record(repo, {"a.txt": "base\nlf-a\n", "b.txt": "base\nlf-b\n"})
    (repo / "a.txt").write_bytes(b"base\r\nlf-a\r\n")
    (repo / "b.txt").write_bytes(b"base\r\nlf-b\r\n")
    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta")
    assert reply["committed"] is True
    assert _git(repo, "show", "HEAD:a.txt") == "base\nlf-a\n"
    assert _git(repo, "show", "HEAD:b.txt") == "base\nlf-b\n"


def test_blobs_from_with_named_paths_lands_only_those(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    _record(repo, {"a.txt": "base\nlf-a\n", "b.txt": "base\nlf-b\n"})
    (repo / "a.txt").write_bytes(b"base\r\nlf-a\r\n")
    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta", paths=["a.txt"])
    assert reply["committed"] is True
    assert _git(repo, "show", "HEAD:a.txt") == "base\nlf-a\n"
    assert _git(repo, "show", "HEAD:b.txt") == "base\n"


def test_blobs_from_refuses_an_unrecorded_path(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    _record(repo, {"a.txt": "base\nlf-a\n"})
    head = _git(repo, "rev-parse", "HEAD")
    reply = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta", paths=["b.txt"])
    assert reply["committed"] is False and reply["refused"] == "blobs-from-path-unrecorded"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_blobs_from_refuses_a_missing_record_and_a_bad_source(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    missing = _call(repo, run_id=_RUN, blobs_from="withheld-own-delta")
    assert missing["committed"] is False and missing["refused"] == "blobs-from-record-missing"
    bad = _call(repo, run_id=_RUN, blobs_from="kept")
    assert bad["committed"] is False
    no_run = _call(repo, blobs_from="withheld-own-delta")
    assert no_run["committed"] is False
