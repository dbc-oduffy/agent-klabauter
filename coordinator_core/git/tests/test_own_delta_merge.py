"""apply_own_delta: the row's hunks land on HEAD, a peer's dirty hunks never ride along."""
from coordinator_core.git.own_delta_merge import apply_own_delta
import pytest

PRE = b'"""Doc."""\n\ndef f():\n    return 1\n'


def test_over_cap_input_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge

    monkeypatch.setattr(own_delta_merge, "MAX_MERGE_LINES", 3)
    pre = b"a\nb\nc\nd\n"
    assert apply_own_delta(pre, pre.replace(b"a", b"A"), pre.replace(b"d", b"D")) is None
    assert apply_own_delta(pre, b"x\n", pre) == b"x\n"


def test_large_synthetic_merge_is_fast() -> None:
    import time

    lines = [("line %d\n" % i).encode() for i in range(1900)]
    post = list(lines); post[100] = b"ROW\n"
    head = list(lines); head[1500] = b"PEER\n"
    t = time.process_time()
    out = apply_own_delta(b"".join(lines), b"".join(post), b"".join(head))
    assert time.process_time() - t < 0.5
    assert out is not None and b"ROW\n" in out and b"PEER\n" in out


def test_pre_equals_head_returns_post() -> None:
    post = b'"""New doc."""\n\ndef f():\n    return 1\n'
    assert apply_own_delta(PRE, post, PRE) == post


def test_peer_hunk_elsewhere_absent_row_hunk_present() -> None:
    post = b'"""New doc."""\n\ndef f():\n    return 1\n'
    head = b'"""Doc."""\n\ndef f():\n    return 1\n\ndef g():\n    return 2\n'
    assert apply_own_delta(PRE, post, head) == (
        b'"""New doc."""\n\ndef f():\n    return 1\n\ndef g():\n    return 2\n'
    )


def test_incident_shape_peer_import_block_not_taken_from_post() -> None:
    pre = b'"""Doc."""\n\ndef f():\n    return 1\n'
    post = b'"""Doc."""\n\ndef f():\n    return 2\n'
    head = b'"""Doc."""\nfrom x import y\n\ndef f():\n    return 1\n'
    got = apply_own_delta(pre, post, head)
    assert got == b'"""Doc."""\nfrom x import y\n\ndef f():\n    return 2\n'


def test_overlapping_edit_is_conflict() -> None:
    post = b'"""Doc."""\n\ndef f():\n    return 2\n'
    head = b'"""Doc."""\n\ndef f():\n    return 3\n'
    assert apply_own_delta(PRE, post, head) is None


def test_same_insert_point_is_conflict() -> None:
    pre = b"a\nb\n"
    assert apply_own_delta(pre, b"a\nX\nb\n", b"a\nY\nb\n") is None


def test_identical_change_both_sides_counts_once() -> None:
    pre = b"a\nb\nc\nd\n"
    assert apply_own_delta(pre, b"a\nB\nc\nd\n", b"a\nB\nc\nD\n") == b"a\nB\nc\nD\n"


def test_crlf_preserved() -> None:
    pre = b"a\r\nb\r\nc\r\n"
    post = b"a\r\nB\r\nc\r\n"
    head = b"a\r\nb\r\nc\r\nd\r\n"
    assert apply_own_delta(pre, post, head) == b"a\r\nB\r\nc\r\nd\r\n"


def test_insertion_at_eof() -> None:
    pre = b"a\nb\n"
    post = b"a\nb\nc\n"
    head = b"Z\na\nb\n"
    assert apply_own_delta(pre, post, head) == b"Z\na\nb\nc\n"


def test_no_trailing_newline_round_trips() -> None:
    pre = b"a\nb"
    post = b"A\nb"
    head = b"a\nb"
    assert apply_own_delta(pre, post, head) == b"A\nb"
    assert apply_own_delta(pre, post, b"a\nb\nq") == b"A\nb\nq"


def test_adjacent_non_overlapping_edits_both_apply() -> None:
    pre = b"a\nb\nc\nd\n"
    assert apply_own_delta(pre, b"a\nB\nc\nd\n", b"a\nb\nC\nd\n") == b"a\nB\nC\nd\n"


def test_insert_inside_head_deletion_is_conflict() -> None:
    pre = b"a\nb\nc\nd\n"
    assert apply_own_delta(pre, b"a\nb\nX\nc\nd\n", b"a\nd\n") is None


def test_pre_equals_post_returns_head_untouched() -> None:
    assert apply_own_delta(PRE, PRE, b"peer\n" + PRE) == b"peer\n" + PRE


def test_deletion_only_delta() -> None:
    pre = b"a\nb\nc\n"
    post = b"a\nc\n"
    head = b"Z\na\nb\nc\n"
    assert apply_own_delta(pre, post, head) == b"Z\na\nc\n"


def test_a_delta_already_at_head_past_the_cap_returns_head() -> None:
    big = b"".join(b"line %d\n" % i for i in range(3000))
    head = big.replace(b"line 5\n", b"line five\n")
    assert apply_own_delta(big, head, head) == head


def test_too_large_is_the_size_test_apply_and_conflict_hunks_share(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge as odm

    monkeypatch.setattr(odm, "MAX_MERGE_LINES", 3)
    small, big = b"a\nb\n", b"a\nb\nc\nd\n"
    assert odm.too_large(small, small, small) is False
    assert all(odm.too_large(*(big if i == j else small for j in range(3))) is True for i in range(3))
    assert odm.apply_own_delta(big, small, b"a\nb\nc\nZ\n") is None
    assert odm.conflict_hunks(big, small, b"a\nb\nc\nZ\n") == []
