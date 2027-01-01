"""write_proof.peer_only_remainders: what stays changed after a landing is a peer's only when every line is recorded."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import own_delta_live, own_delta_peer_claims, write_proof

PATH = "pkg/shared.py"
HEAD = b"base = 0\nmine = 1\n"


@pytest.fixture
def ask(tmp_path, monkeypatch):
    def run(tree: bytes, spans=(), image=HEAD, deleted=(), unreadable=()):
        (tmp_path / "pkg").mkdir(exist_ok=True)
        (tmp_path / PATH).write_bytes(tree)

        class View:
            def __init__(self, *_a):
                pass

            def entry(self, _p):
                return ("100644", "0" * 40)

            def head_bytes(self, _p):
                return HEAD

        monkeypatch.setattr("coordinator_core.authoring_leaks.HeadView", View)
        monkeypatch.setattr(
            own_delta_live, "derive_own_delta", lambda *_a: {PATH: own_delta_live.OwnDelta(PATH, image, "journal")},
        )
        monkeypatch.setattr(
            own_delta_peer_claims, "peer_claims",
            lambda *_a, **_k: own_delta_peer_claims.PeerClaims(tuple(spans), tuple(unreadable), tuple(deleted)),
        )
        return PATH in write_proof.peer_only_remainders(tmp_path, "run", [PATH])

    return run


def test_a_line_the_peer_recorded_is_the_peers(ask):
    assert ask(HEAD + b"theirs = 1\n", [(2, 3, "peer")]) is True


def test_a_line_nobody_recorded_may_be_the_runs_own(ask):
    assert ask(HEAD + b"theirs = 1\nwhose = 1\n", [(2, 3, "peer")]) is False


def test_own_lines_head_lacks_are_unlanded(ask):
    assert ask(HEAD + b"theirs = 1\n", [(2, 3, "peer")], image=HEAD + b"more = 1\n") is False


def test_a_removed_or_changed_line_is_never_taken_for_a_peers_insert(ask):
    assert ask(b"base = 0\n", [(0, 1, "peer")]) is False
    assert ask(b"base = 0\nmine = 2\n", [(1, 2, "peer")]) is False


def test_an_unreadable_or_deleting_peer_proves_nothing(ask):
    assert ask(HEAD + b"theirs = 1\n", [(2, 3, "peer")], unreadable=("peer",)) is False
    assert ask(HEAD + b"theirs = 1\n", [(2, 3, "peer")], deleted=("peer",)) is False


def test_a_failed_read_leaves_the_path_unlanded(ask, monkeypatch):
    assert ask(HEAD + b"theirs = 1\n", [(2, 3, "peer")]) is True

    def broken(*_a, **_k):
        raise RuntimeError("store")

    monkeypatch.setattr(own_delta_live, "derive_own_delta", broken)
    assert write_proof.peer_only_remainders(".", "run", [PATH]) == frozenset()
