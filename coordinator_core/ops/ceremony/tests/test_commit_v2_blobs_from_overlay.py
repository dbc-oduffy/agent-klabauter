"""`ceremony.commit_v2` `run_id` + `blobs_from: "measured-rev-overlay"` lands the blobs the run's
`measured-rev.json` records (a `.gitattributes` and a binary file included) in one commit with the caller's
message untouched; an unrecorded path, a missing record and absent `paths` each refuse before any write.
Throwaway repos under `tmp_path`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_RUN = "warp-2026-12-12-overlay-test-aaaaaa-20261212T000000-bbbbbb"
_MSG = "recover\n\nSession-Id: 11111111-1111-4111-8111-111111111111\nUE-Audit: trailer-xyz"
_ATTR = ".gitattributes"
_NPZ = "data/x.npz"
_NPZ_BYTES = bytes([0, 1, 2, 255, 254, 13, 10, 0, 80, 75])


def _git(repo: Path, *args: str, stdin: str | bytes | None = None, text: bool = True):
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(repo.parent))
    return git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=text,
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
    _git(repo, "add", "--", "a.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _blob(repo: Path, data: bytes) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=data, text=False).decode().strip()


def _record(repo: Path, blobs: dict) -> dict:
    ids = {p: _blob(repo, d) for p, d in blobs.items()}
    rec = measured_rev_record_path(repo, _RUN)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps({"blobs": ids, "removed": []}), encoding="utf-8", newline="\n")
    return ids


def _call(repo: Path, **params) -> dict:
    params.setdefault("message", _MSG)
    return commit_v2._handler(params, repo_root=repo / ".git")


def test_overlay_lands_gitattributes_and_binary_at_recorded_blobs_in_one_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    ids = _record(repo, {_ATTR: b"*.npz binary\n", _NPZ: _NPZ_BYTES})
    (repo / "data").mkdir()
    (repo / _ATTR).write_bytes(b"worktree differs\n")
    (repo / _NPZ).write_bytes(b"worktree differs too")
    before = int(_git(repo, "rev-list", "--count", "HEAD"))

    reply = _call(repo, run_id=_RUN, blobs_from="measured-rev-overlay", paths=[_ATTR, _NPZ])

    assert reply["committed"] is True
    assert int(_git(repo, "rev-list", "--count", "HEAD")) == before + 1
    assert _git(repo, "rev-parse", f"HEAD:{_ATTR}").strip() == ids[_ATTR]
    assert _git(repo, "rev-parse", f"HEAD:{_NPZ}").strip() == ids[_NPZ]
    body = _git(repo, "log", "-1", "--format=%B")
    assert "UE-Audit: trailer-xyz" in body and "Session-Id: 11111111-1111-4111-8111-111111111111" in body
    assert (repo / _ATTR).read_bytes() == b"worktree differs\n"


def test_overlay_refuses_an_unrecorded_path_with_head_unmoved(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    _record(repo, {_ATTR: b"*.npz binary\n"})
    head = _git(repo, "rev-parse", "HEAD")

    reply = _call(repo, run_id=_RUN, blobs_from="measured-rev-overlay", paths=[_ATTR, _NPZ])

    assert reply["committed"] is False and reply["refused"] == "blobs-from-path-unrecorded"
    assert _git(repo, "rev-parse", "HEAD") == head
    assert not (repo / _ATTR).exists()


def test_overlay_refuses_a_recorded_blob_that_is_not_stored(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    rec = measured_rev_record_path(repo, _RUN)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps({"blobs": {_ATTR: "a" * 40}}), encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")

    reply = _call(repo, run_id=_RUN, blobs_from="measured-rev-overlay", paths=[_ATTR])

    assert reply["committed"] is False and reply["refused"] == "supplied-blob-missing"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_overlay_requires_paths_and_a_record_and_a_run_id(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = _repo(tmp_path)
    _record(repo, {_ATTR: b"x\n"})
    head = _git(repo, "rev-parse", "HEAD")

    no_paths = _call(repo, run_id=_RUN, blobs_from="measured-rev-overlay")
    assert no_paths["committed"] is False and "paths" in json.dumps(no_paths)
    no_run = _call(repo, blobs_from="measured-rev-overlay", paths=[_ATTR])
    assert no_run["committed"] is False
    missing = _call(repo, run_id="warp-2026-12-12-none-cccccc-20261212T000000-dddddd",
                    blobs_from="measured-rev-overlay", paths=[_ATTR])
    assert missing["committed"] is False and missing["refused"] == "blobs-from-record-missing"
    assert _git(repo, "rev-parse", "HEAD") == head
