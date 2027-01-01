"""`own_hunk_candidate.candidate`: a coarse tree splits via a named peer's recorded blob, else stays refused."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OWN = "ask-20261210T154753-a2bc5e"
PEER = "ask-20261209T172456-9d8afa"
LINES = rhc.MAX_MATCHED_MIDDLE * 2 + 50
OWN_LINE = 5
PEER_LINE = LINES - 5


def _git(args, cwd: Path) -> str:
    return git_setup.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
                          **no_console_creationflags()).stdout.strip()


def _body(**edits: str) -> bytes:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for line, text in edits.items():
        rows[int(line[1:]) - 1] = text
    return ("\n".join(rows) + "\n").encode("utf-8")


def _blob(root: Path, data: bytes) -> str:
    return subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=str(root), input=data, capture_output=True,
                          check=True, **no_console_creationflags()).stdout.decode().strip()


def _rdir(root: Path, run_id: str) -> Path:
    path = root / RECORD_DIR_ROOT / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _peer_records(root: Path, data: bytes) -> None:
    sha = _blob(root, data)
    (_rdir(root, PEER) / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: sha}}}}), encoding="utf-8")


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
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    _rdir(root, OWN)
    return root


PEER_EDIT = {f"x{PEER_LINE}": "x_peer = 'PEER'"}
OWN_EDIT = {f"x{OWN_LINE}": "x_own = 'OWN'"}


def _tree() -> bytes:
    return _body(**PEER_EDIT, **OWN_EDIT)


def test_the_premise_is_coarse(repo):
    assert rhc.exceeds_match_bound(_body().splitlines(), _tree().splitlines())


def test_a_peer_blob_splits_the_coarse_tree_and_names_the_peer(repo):
    _peer_records(repo, _body(**PEER_EDIT))

    res = ohc.candidate(repo, OWN, X, _body(), _tree(), declared=True)

    assert res["bytes"] == _body(**OWN_EDIT)
    assert [e["owner"] for e in res["excluded"]] == [PEER]


def test_no_peer_blob_still_refuses_coarse(repo):
    res = ohc.candidate(repo, OWN, X, _body(), _tree(), declared=True)

    assert res["refused"] == ohc.COARSE


def test_a_peer_blob_overlapping_the_own_hunk_still_refuses(repo):
    _peer_records(repo, _body(**PEER_EDIT, **{f"x{OWN_LINE}": "x_other = 'PEER'"}))

    res = ohc.candidate(repo, OWN, X, _body(), _tree(), declared=True)

    assert "bytes" not in res
    assert res["refused"] == ohc.COARSE


def test_an_unreadable_peer_blob_is_skipped(repo):
    (_rdir(repo, PEER) / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {X: "0" * 40}}}}), encoding="utf-8")

    res = ohc.candidate(repo, OWN, X, _body(), _tree(), declared=True)

    assert res["refused"] == ohc.COARSE
