"""own_from_prints.decide: ownership of a path from write prints and the in-process worktree blob id."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_objects
from coordinator_core.ops.dispatch_emit import kept_work, own_delta_index as odi, own_from_prints, run_write_prints as rwp
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ME, PEER = "run-me", "run-peer"


def _sha(data: bytes) -> str:
    return kept_work.blob_sha(data)


def _print(root: Path, run: str, rel: str, data, at: float) -> None:
    """Record `data` (None: an absent file) as `run`'s print of `rel` at `at`, as run_write_prints would."""
    home = record_dir(root, run)
    home.mkdir(parents=True, exist_ok=True)
    prints = rwp.read(root, run) or {}
    sha = None if data is None else _sha(data)
    prints[rel] = sha
    (home / rwp.PRINTS_FILE).write_text(json.dumps(prints), encoding="utf-8")
    if sha is not None:
        with (home / rwp.PRINT_LOG_FILE).open("a", encoding="utf-8", newline="\n") as log:
            log.write(json.dumps({"path": rel, "sha": sha, "at": at, "window_start": None}) + "\n")


def _worktree(root: Path, rel: str, data: bytes) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(data)


@pytest.fixture(autouse=True)
def _peers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(odi, "_live_peer_ids", lambda root, run_id: [PEER])


def test_own_match_is_own_at_the_worktree_blob(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {"a.txt": _sha(b"mine\n")}
    assert got.withheld == {} and got.unread is False


def test_worktree_drift_is_withheld_with_no_named_peer(tmp_path: Path) -> None:
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    _worktree(tmp_path, "a.txt", b"mine\nsomeone else\n")

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {}
    assert got.withheld == {"a.txt": []}


def test_later_peer_print_withholds_and_names_the_peer(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    _print(tmp_path, PEER, "a.txt", b"theirs\n", 20.0)

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {}
    assert got.withheld == {"a.txt": [PEER]}


def test_earlier_peer_print_leaves_the_path_own(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, PEER, "a.txt", b"theirs\n", 5.0)
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {"a.txt": _sha(b"mine\n")}
    assert got.withheld == {}


def test_deleted_print_matches_an_absent_file_and_not_a_present_one(tmp_path: Path) -> None:
    _print(tmp_path, ME, "gone.txt", None, 10.0)
    _print(tmp_path, ME, "back.txt", None, 10.0)
    _worktree(tmp_path, "back.txt", b"reappeared\n")

    got = own_from_prints.decide(tmp_path, ME, ["gone.txt", "back.txt"])

    assert got.own == {"gone.txt": None}
    assert got.withheld == {"back.txt": []}


def test_path_the_run_never_printed_is_withheld_naming_printing_peers(tmp_path: Path) -> None:
    _worktree(tmp_path, "free.txt", b"x\n")
    _worktree(tmp_path, "theirs.txt", b"y\n")
    _print(tmp_path, ME, "other.txt", b"o\n", 1.0)
    _print(tmp_path, PEER, "theirs.txt", b"y\n", 2.0)

    got = own_from_prints.decide(tmp_path, ME, ["free.txt", "theirs.txt"])

    assert got.own == {}
    assert got.withheld == {"free.txt": [], "theirs.txt": [PEER]}


def test_dropped_peer_print_does_not_withhold(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    _print(tmp_path, PEER, "a.txt", b"theirs\n", 20.0)
    rwp.drop(tmp_path, PEER, "a.txt")

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {"a.txt": _sha(b"mine\n")}


def test_unreadable_prints_set_unread_and_decide_nothing_own(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    (record_dir(tmp_path, ME) / rwp.PRINTS_FILE).write_text("{not json", encoding="utf-8")

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.unread is True
    assert got.own == {}
    assert got.withheld == {"a.txt": []}


def test_unreadable_peer_ledger_is_unread_not_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    peer_log = record_dir(tmp_path, PEER) / rwp.PRINT_LOG_FILE
    peer_log.parent.mkdir(parents=True, exist_ok=True)
    peer_log.write_bytes(b"")
    monkeypatch.setattr(rwp, "stat_cached", lambda path, parse: None)

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.unread is True and got.own == {}


def test_absent_prints_file_is_an_empty_record_not_unread(tmp_path: Path) -> None:
    _worktree(tmp_path, "a.txt", b"x\n")

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.unread is False
    assert got.withheld == {"a.txt": []}


def test_resumed_chain_print_is_the_runs_own(tmp_path: Path) -> None:
    prior = "run-prior"
    _print(tmp_path, prior, "a.txt", b"mine\n", 10.0)
    home = record_dir(tmp_path, ME)
    home.mkdir(parents=True, exist_ok=True)
    (home / "run.json").write_text(json.dumps({"resumed_from": prior}), encoding="utf-8")
    _worktree(tmp_path, "a.txt", b"mine\n")

    got = own_from_prints.decide(tmp_path, ME, ["a.txt"])

    assert got.own == {"a.txt": _sha(b"mine\n")}


def test_decides_with_no_blob_read_and_no_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worktree(tmp_path, "a.txt", b"mine\n")
    _worktree(tmp_path, "b.txt", b"b\n")
    _print(tmp_path, ME, "a.txt", b"mine\n", 10.0)
    _print(tmp_path, ME, "b.txt", b"b\n", 10.0)
    _print(tmp_path, PEER, "b.txt", b"b2\n", 20.0)

    def refuse(*args, **kwargs):
        raise AssertionError("decide opened a blob or spawned a process")

    monkeypatch.setattr(git_objects, "read_object", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)

    got = own_from_prints.decide(tmp_path, ME, ["a.txt", "b.txt"])

    assert got.unread is False
    assert got.own == {"a.txt": _sha(b"mine\n")}
    assert got.withheld == {"b.txt": [PEER]}
