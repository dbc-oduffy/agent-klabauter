"""`own_hunk_candidate.candidate`: a peer that landed, or whose recorded delta is already in HEAD, never owns a hunk.
A line HEAD lacks and only a landed run recorded is not the current run's either: nobody is proven to own it."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

X = "pkg/shared.py"
OWN = "ask-20261210T154753-a2bc5e"
PEER = "ask-20261209T172456-9d8afa"
LINES = 60


def _git(args, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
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


def _peer_keeps_the_hunk(root: Path, run_id: str, data: bytes) -> None:
    sha = _blob(root, data)
    (_rdir(root, run_id) / "kept.json").write_text(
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


def _candidate(root: Path) -> dict:
    return ohc.candidate(root, OWN, X, _body(), _body(x30="x_30 = 'HUNK'"), declared=True)


def test_a_live_peer_that_kept_the_hunk_still_owns_it(repo):
    _peer_keeps_the_hunk(repo, PEER, _body(x30="x_30 = 'HUNK'"))

    res = _candidate(repo)

    assert res["refused"] == ohc.NO_EVIDENCE
    assert [f["owner"] for f in res["foreign"]] == [PEER]


def test_a_peer_recorded_landed_never_owns_the_hunk(repo):
    _peer_keeps_the_hunk(repo, PEER, _body(x30="x_30 = 'HUNK'"))
    (_rdir(repo, PEER) / "halted.json").write_text(
        json.dumps({"run_id": PEER, "status": "landed", "sha": "a7bf000aee"}), encoding="utf-8")

    res = _candidate(repo)

    assert res["refused"] == ohc.NO_EVIDENCE
    assert [f["owner"] for f in res["foreign"]] == [ohc.UNKNOWN_OWNER]
    assert PEER not in ohc._peer_dirs(repo, OWN, X)


def test_a_landed_peers_line_the_run_recorded_too_is_the_runs_own(repo):
    _peer_keeps_the_hunk(repo, PEER, _body(x30="x_30 = 'HUNK'"))
    _peer_keeps_the_hunk(repo, OWN, _body(x30="x_30 = 'HUNK'"))
    (_rdir(repo, PEER) / "halted.json").write_text(
        json.dumps({"run_id": PEER, "status": "landed", "sha": "a7bf000aee"}), encoding="utf-8")

    res = _candidate(repo)

    assert res["excluded"] == []
    assert res["bytes"] == _body(x30="x_30 = 'HUNK'")


def test_a_peer_whose_recorded_delta_is_already_in_head_never_owns_the_hunk(repo):
    _peer_keeps_the_hunk(repo, PEER, _body(x30="x_30 = 'HUNK'"))
    head_blob = _git(["rev-parse", f"HEAD:{X}"], repo)
    (_rdir(repo, PEER) / WITHHELD_OWN_DELTA_FILE).write_text(
        json.dumps({"paths": {X: {"blob": head_blob}}}), encoding="utf-8")

    res = _candidate(repo)

    assert res["excluded"] == []
    assert PEER not in ohc._peer_dirs(repo, OWN, X)


def test_an_unreadable_liveness_check_keeps_the_peer(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import hunk_provenance

    _peer_keeps_the_hunk(repo, PEER, _body(x30="x_30 = 'HUNK'"))

    def boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(hunk_provenance, "_delta_in_head", boom)

    assert PEER in ohc._peer_dirs(repo, OWN, X)
    assert _candidate(repo)["owner"] == PEER


def test_ten_peers_scan_spawns_at_most_one_git_per_peer(repo, monkeypatch):
    for i in range(10):
        _peer_keeps_the_hunk(repo, f"ask-20261209T1724{i:02d}-aaaaa{i}", _body(x30="x_30 = 'HUNK'"))
    calls: list = []
    real = subprocess.run

    def counting(*a, **k):
        calls.append(a[0] if a else k.get("args"))
        return real(*a, **k)

    monkeypatch.setattr(subprocess, "run", counting)

    assert len(ohc._peer_dirs(repo, OWN, X)) == 10
    assert len(calls) <= 10
