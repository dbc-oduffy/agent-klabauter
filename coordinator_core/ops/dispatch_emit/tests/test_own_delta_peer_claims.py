"""peer_claims: line spans other live or paused runs attribute to themselves."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import write_object
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_pauses, own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.own_delta_peer_claims import PeerClaims, peer_claims

RUN = "ask-20261210T000000-aaaaaa"
PEER = "ask-20261210T000001-bbbbbb"
PAUSED = "ask-20261210T000002-cccccc"
PATH = "src/shared.py"
HEAD = b"".join(f"line{i}\n".encode() for i in range(1, 11))


def _with(edits: dict) -> bytes:
    return b"".join(f"{edits.get(i, f'line{i}')}\n".encode() for i in range(1, 11))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git" / "objects").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for rid in (RUN, PEER, PAUSED):
        (root / RECORD_DIR_ROOT / rid).mkdir(parents=True)
        (root / RECORD_DIR_ROOT / rid / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: ())
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {})
    return root


def _live(monkeypatch, *rids: str) -> None:
    monkeypatch.setattr(
        co_tenant_owner, "peer_hunk_runs", lambda root, path, *, exclude_run_id: tuple(r for r in rids if r != exclude_run_id)
    )


def _paused(monkeypatch, *rids: str) -> None:
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: {r: {} for r in rids})


def _blob(root: Path, data: bytes) -> str:
    return write_object(resolve_git_common_dir(root), b"blob", data)


def _claims(root: Path, worktree: bytes, **kw) -> PeerClaims:
    return peer_claims(root, RUN, PATH, HEAD, worktree, **kw)


def test_no_peer_is_empty(repo: Path) -> None:
    assert _claims(repo, _with({3: "mine"})) == PeerClaims((), ())


def test_a_live_peers_journaled_span_is_located(repo: Path, monkeypatch) -> None:
    _live(monkeypatch)
    _live(monkeypatch, PEER)
    own_edit_journal.append(record_dir(repo, PEER), PATH, "edit", "line5", "peer five\npeer six")
    got = _claims(repo, _with({5: "peer five\npeer six"}).replace(b"line6\n", b"", 1))
    assert got.unreadable == ()
    assert got.spans == ((4, 6, PEER),)


def test_the_runs_own_id_is_never_a_peer(repo: Path, monkeypatch) -> None:
    _live(monkeypatch, RUN)
    own_edit_journal.append(record_dir(repo, RUN), PATH, "edit", "line5", "mine")
    assert _claims(repo, _with({5: "mine"})) == PeerClaims((), ())


def test_a_recurring_block_is_claimed_at_every_occurrence(repo: Path, monkeypatch) -> None:
    _live(monkeypatch, PEER)
    own_edit_journal.append(record_dir(repo, PEER), PATH, "edit", "line2", "same")
    got = _claims(repo, _with({2: "same", 8: "same"}))
    assert got.spans == ((1, 2, PEER), (7, 8, PEER))


def test_print_and_recorded_additions_are_located(repo: Path, monkeypatch) -> None:
    _live(monkeypatch, PEER)
    _paused(monkeypatch, PAUSED)
    (record_dir(repo, PEER) / "write_prints.json").write_text(
        json.dumps({PATH: _blob(repo, _with({2: "printed"}))}), encoding="utf-8"
    )
    (record_dir(repo, PAUSED) / WITHHELD_OWN_DELTA_FILE).write_text(
        json.dumps({"paths": {PATH: {"blob": _blob(repo, _with({9: "recorded"}))}}}), encoding="utf-8"
    )
    got = _claims(repo, _with({2: "printed", 9: "recorded"}))
    assert got.unreadable == ()
    assert got.spans == ((1, 2, PEER), (8, 9, PAUSED))


def test_a_paused_run_not_naming_the_path_is_no_peer(repo: Path, monkeypatch) -> None:
    _paused(monkeypatch, PAUSED)
    own_edit_journal.append(record_dir(repo, PAUSED), "other.py", "edit", "a", "line5")
    assert _claims(repo, _with({5: "line5x"})) == PeerClaims((), ())


def test_a_corrupt_peer_journal_is_unreadable(repo: Path, monkeypatch) -> None:
    _live(monkeypatch, PEER)
    own_edit_journal.journal_path(record_dir(repo, PEER)).write_text("{not json\n", encoding="utf-8")
    assert _claims(repo, _with({5: "x"})) == PeerClaims((), (PEER,))


def test_an_unreadable_print_blob_is_unreadable(repo: Path, monkeypatch) -> None:
    _live(monkeypatch, PEER)
    (record_dir(repo, PEER) / "write_prints.json").write_text(json.dumps({PATH: "0" * 40}), encoding="utf-8")
    assert _claims(repo, HEAD).unreadable == (PEER,)


def test_a_listing_failure_never_raises(repo: Path, monkeypatch) -> None:
    def boom(root, path, *, exclude_run_id):
        raise RuntimeError("listing down")

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", boom)
    got = _claims(repo, HEAD)
    assert got.spans == () and got.unreadable


def test_a_shared_cache_lists_paused_runs_once(repo: Path, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(halt_pauses, "paused_runs", lambda root: calls.append(1) or {})
    cache: dict = {}
    for _ in range(3):
        _claims(repo, HEAD, cache=cache)
    assert len(calls) == 1
