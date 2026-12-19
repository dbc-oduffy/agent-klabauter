"""Tests for workstream_scope.scope_history: the own / out-of-workstream / unattributed split."""

from __future__ import annotations

from coordinator_core.workstream_complete.session_history import SessionCommit, SessionHistory
from coordinator_core.workstream_complete.workstream_scope import scope_history

SID = "11111111-2222-3333-4444-555555555555"
A, B = "dlv-aaaa", "dlv-bbbb"


def _c(n: int, dlv: str = "", sid: str = SID, parents: tuple[str, ...] = ("p",)) -> SessionCommit:
    return SessionCommit((f"{n:x}" * 40)[:40],parents, n, "2026-01-01T00:00:00+00:00", f"s{n}", (sid,), dlv, ())


def _h(*commits: SessionCommit, resolved: bool = True) -> SessionHistory:
    return SessionHistory(SID, "f" * 40, "e" * 40, tuple(commits), resolved, "" if resolved else "floor-missing")


def _shas(cs) -> list[str]:
    return [c.sha for c in cs]


def test_deliverable_id_splits_own_out_and_unattributed() -> None:
    a1, b1, b2, u = _c(1, A), _c(2, B), _c(3, B), _c(4)
    s = scope_history(_h(a1, b1, b2, u), deliverable_id=B)
    assert s.verdict == "scoped"
    assert _shas(s.own) == _shas([b1, b2])
    assert _shas(s.out_of_workstream) == _shas([a1])
    assert _shas(s.unattributed) == _shas([u])
    assert _shas(s.history.own) == _shas([b1, b2])
    assert len(s.history.window) == 4


def test_claimed_commits_are_own_by_prefix_even_without_trailer() -> None:
    a1, u = _c(1, A), _c(2)
    s = scope_history(_h(a1, u), claimed=[u.sha[:7 + 5]])
    assert s.verdict == "scoped" and _shas(s.own) == [u.sha]
    assert _shas(s.out_of_workstream) == [a1.sha] and s.unattributed == ()


def test_empty_claimed_is_an_answer_not_absence() -> None:
    s = scope_history(_h(_c(1, A), _c(2)), claimed=[])
    assert s.verdict == "scoped" and s.own == ()
    assert s.history.own == ()
    none = scope_history(_h(_c(1, A), _c(2)), claimed=None)
    assert none.verdict == "session" and none.history.workstream_shas is None


def test_coded_refs_are_own() -> None:
    a1, u = _c(1, A), _c(2)
    s = scope_history(_h(a1, u), coded_refs=[("C1", u.sha[:10]), ("C2", "short")])
    assert s.verdict == "scoped" and _shas(s.own) == [u.sha]


def test_unknown_short_and_ambiguous_claims_go_to_unknown() -> None:
    x, y = _c(0x10), _c(0x11)
    x = SessionCommit("abcdef1" + "0" * 33, x.parents, 1, x.committed_at, "x", x.session_ids, "", ())
    y = SessionCommit("abcdef1" + "1" * 33, y.parents, 2, y.committed_at, "y", y.session_ids, "", ())
    s = scope_history(_h(x, y), claimed=["abcdef1", "deadbeef", "abc"])
    assert s.unknown_claims == ("abcdef1", "deadbeef", "abc")
    assert s.own == ()


def test_claim_outside_session_commits_is_unknown() -> None:
    peer = _c(1, sid="99999999-8888-7777-6666-555555555555")
    mine = _c(2)
    s = scope_history(_h(peer, mine), claimed=[peer.sha])
    assert s.unknown_claims == (peer.sha,)
    assert s.own == () and s.unattributed == (mine,)


def test_merges_are_in_no_list() -> None:
    m = _c(1, B, parents=("p1", "p2"))
    b1 = _c(2, B)
    s = scope_history(_h(m, b1), deliverable_id=B)
    assert _shas(s.own) == [b1.sha]
    assert m.sha not in _shas(s.history.own)


def test_no_id_one_deliverable_is_session_two_is_ambiguous() -> None:
    one = scope_history(_h(_c(1, A), _c(2)))
    assert one.verdict == "session" and one.history.workstream_shas is None
    assert (one.own, one.out_of_workstream, one.unattributed) == ((), (), ())
    two = scope_history(_h(_c(1, A), _c(2, B)))
    assert two.verdict == "ambiguous" and two.history.workstream_shas is None


def test_unresolved_history_is_returned_unchanged() -> None:
    h = _h(resolved=False)
    s = scope_history(h, deliverable_id=B, claimed=["abcdef1"])
    assert s.verdict == "unresolved" and s.history is h
    assert (s.own, s.out_of_workstream, s.unattributed) == ((), (), ())
