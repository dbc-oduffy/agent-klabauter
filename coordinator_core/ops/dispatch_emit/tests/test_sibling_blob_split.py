"""`sibling_blob_split.split`: HEAD plus the run's own hunks, derived from a peer's recorded blob."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc
from coordinator_core.ops.dispatch_emit import sibling_blob_split as sbs

GAP = rhc.MAX_MATCHED_MIDDLE + 20


def _lines() -> list:
    return [b"line %d" % i for i in range(GAP * 2)]


def _join(lines, eol=b"\n") -> bytes:
    return eol.join(lines) + eol


def _fixture(eol=b"\n"):
    base = _lines()
    own = list(base)
    own[2] = b"OWN edit"
    peer = list(base)
    peer[-3] = b"PEER edit"
    both = list(base)
    both[2] = b"OWN edit"
    both[-3] = b"PEER edit"
    return _join(base, eol), _join(both, eol), _join(peer, eol), _join(own, eol)


def test_splits_own_top_hunk_from_peer_bottom_hunk():
    head, tree, blob, own = _fixture()
    assert rhc.exceeds_match_bound(sbs._key(head), sbs._key(tree))
    got = sbs.split(head, tree, {"peer-a": [blob]})
    assert got is not None
    assert got["bytes"] == own
    assert got["excluded"] == [{"lines": str(len(_lines()) - 2), "owner": "peer-a"}]


def test_crlf_tree_keeps_raw_line_endings():
    head, tree, blob, own = _fixture(b"\r\n")
    got = sbs.split(head, tree, {"peer-a": [blob]})
    assert got is not None and got["bytes"] == own
    assert b"\r\n" in got["bytes"]


def test_overlapping_hunks_refuse():
    base = _lines()
    peer = list(base)
    peer[5] = b"PEER edit"
    both = list(base)
    both[5] = b"OWN edit"
    both[-3] = b"OWN tail"
    assert sbs.split(_join(base), _join(both), {"peer-a": [_join(peer)]}) is None


def test_adjacent_edit_on_peer_hunk_refuses():
    base = _lines()
    peer = list(base)
    peer[5] = b"PEER edit"
    both = list(peer)
    both[6] = b"OWN adjacent"
    both[-3] = b"OWN tail"
    got = sbs.split(_join(base), _join(both), {"peer-a": [_join(peer)]})
    assert got is None or got["bytes"] != _join(both)


def test_no_peer_blobs_is_none():
    head, tree, _blob, _own = _fixture()
    assert sbs.split(head, tree, {}) is None
    assert sbs.split(head, tree, {"peer-a": []}) is None


def test_unrelated_blob_is_none():
    head, tree, _blob, _own = _fixture()
    assert sbs.split(head, tree, {"peer-a": [b"something else\n"]}) is None


def test_two_peers_picks_the_blob_that_splits():
    head, tree, blob, own = _fixture()
    got = sbs.split(head, tree, {"peer-a": [b"unrelated\n"], "peer-b": [blob]})
    assert got is not None and got["bytes"] == own
    assert got["excluded"][0]["owner"] == "peer-b"
