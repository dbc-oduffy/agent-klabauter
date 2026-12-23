"""apply_own_delta: the row's hunks land on HEAD, a peer's dirty hunks never ride along."""
from coordinator_core.git.own_delta_merge import apply_own_delta, settle_over_landed
import pytest

PRE = b'"""Doc."""\n\ndef f():\n    return 1\n'


def test_settle_over_landed_keeps_clear_hunks_and_drops_colliding_ones() -> None:
    base = b"one\ntwo\nthree\nfour\nfive\n"
    landed = base.replace(b"two", b"TWO-landed")
    own = base.replace(b"two", b"two-mine").replace(b"five", b"five-mine")
    assert settle_over_landed(base, landed, own) == b"one\nTWO-landed\nthree\nfour\nfive-mine\n"


def test_settle_over_landed_takes_landed_whole_without_a_base_or_over_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge

    assert settle_over_landed(None, b"landed\n", b"mine\n") == b"landed\n"
    monkeypatch.setattr(own_delta_merge, "MAX_FOLD_LINES", 1)
    assert settle_over_landed(b"a\nb\n", b"A\nb\n", b"a\nB\n") == b"A\nb\n"


@pytest.mark.parametrize("dense_pairs_per_line", [0, None])
def test_the_diff_opcodes_equal_stock_sequence_matcher_on_repetitive_inputs(
    monkeypatch: pytest.MonkeyPatch, dense_pairs_per_line
) -> None:
    import difflib
    import random

    from coordinator_core.git import own_delta_merge as odm

    if dense_pairs_per_line is not None:
        monkeypatch.setattr(odm, "_DENSE_PAIRS_PER_LINE", dense_pairs_per_line)
    rng = random.Random(20261222)
    alphabet = [b"\n", b"    return\n", b"x\n", b"y\n"]
    longest = 40 if dense_pairs_per_line == 0 else 300
    for _ in range(400):
        letters = alphabet[:rng.randint(2, 4)]
        a, b = ([rng.choice(letters) for _ in range(rng.choice((0, rng.randint(1, longest))))] for _ in range(2))
        stock = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
        assert odm._BlockMatcher(a, b).get_opcodes() == stock, (a, b)


def test_over_cap_input_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge

    monkeypatch.setattr(own_delta_merge, "MAX_FOLD_LINES", 3)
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

    monkeypatch.setattr(odm, "MAX_FOLD_LINES", 3)
    small, big = b"a\nb\n", b"a\nb\nc\nd\n"
    assert odm.too_large(small, small, small) is False
    assert all(odm.too_large(*(big if i == j else small for j in range(3))) is True for i in range(3))
    assert odm.apply_own_delta(big, small, b"a\nb\nc\nZ\n") is None
    assert odm.conflict_hunks(big, small, b"a\nb\nc\nZ\n") == []


def _numbered(n: int, marks: dict) -> bytes:
    return "".join(f"{marks.get(i, f'line {i}')}\n" for i in range(n)).encode()


def _merge_file(tmp_path, current: bytes, base: bytes, other: bytes):
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    paths = []
    for name, data in (("cur", current), ("base", base), ("oth", other)):
        (tmp_path / name).write_bytes(data)
        paths.append(str(tmp_path / name))
    done = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True, **no_console_creationflags())
    return done.returncode, done.stdout


def test_ten_k_apart_edits_fold_both_directions_like_git_merge_file(tmp_path) -> None:
    n = 12000
    base = _numbered(n, {})
    ours = _numbered(n, {100: "ROW EDIT"})
    theirs = _numbered(n, {10100: "PEER EDIT"})
    rc, oracle = _merge_file(tmp_path, theirs, base, ours)
    assert rc == 0
    assert apply_own_delta(base, ours, theirs) == oracle
    rc, oracle = _merge_file(tmp_path, ours, base, theirs)
    assert rc == 0
    assert apply_own_delta(base, theirs, ours) == oracle


def test_true_overlap_in_a_large_file_refuses_and_names_the_range_git_marks(tmp_path) -> None:
    from coordinator_core.git.own_delta_merge import conflict_hunks

    n = 12000
    base = _numbered(n, {})
    ours = _numbered(n, {5000: "ROW EDIT"})
    theirs = _numbered(n, {5000: "PEER EDIT"})
    rc, oracle = _merge_file(tmp_path, theirs, base, ours)
    assert rc > 0
    first_conflict = next(i for i, ln in enumerate(oracle.splitlines()) if ln.startswith(b"<<<<<<<")) + 1
    assert apply_own_delta(base, ours, theirs) is None
    hunks = conflict_hunks(base, ours, theirs)
    assert [h["base_lines"] for h in hunks] == [f"{first_conflict}-{first_conflict}"]
    assert hunks[0]["run"] == ["ROW EDIT"] and hunks[0]["head"] == ["PEER EDIT"]


def test_a_far_insertion_and_deletion_fold_with_repeated_lines_around(tmp_path) -> None:
    base = b"".join(b"x\n" if i % 3 else b"line %d\n" % i for i in range(9000))
    lines = base.splitlines(keepends=True)
    ours = b"".join(lines[:40] + [b"inserted\n"] + lines[40:])
    theirs = b"".join(lines[:8000] + lines[8003:])
    rc, oracle = _merge_file(tmp_path, theirs, base, ours)
    assert rc == 0
    assert apply_own_delta(base, ours, theirs) == oracle


def test_a_gap_without_anchors_past_max_gap_lines_is_over_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge as odm

    monkeypatch.setattr(odm, "MAX_GAP_LINES", 10)
    base = b"".join(b"x\n" if i % 2 else b"y\n" for i in range(60))
    ours = b"A\n" + base[2:-2] + b"B\n"
    theirs = b"C\n" + base[2:-2] + b"D\n"
    assert odm.apply_own_delta(base, ours, theirs) is None
    assert odm.conflict_hunks(base, ours, theirs) == []


def test_many_small_gaps_past_the_per_call_budget_are_over_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge as odm

    monkeypatch.setattr(odm, "MAX_TOTAL_GAP_LINES", 20)
    lines = []
    for blk in range(6):
        lines.append(f"anchor {blk}\n".encode())
        lines.extend(b"x\n" if i % 2 else b"y\n" for i in range(12))
    base = b"".join(lines)
    edited = list(lines)
    for blk in range(6):
        edited[blk * 13 + 1] = b"E1\n"
        edited[blk * 13 + 12] = b"E2\n"
    ours = b"".join(edited)
    theirs = base + b"tail\n"
    assert odm.apply_own_delta(base, ours, theirs) is None
    assert odm.conflict_hunks(base, ours, theirs) == []
    monkeypatch.setattr(odm, "MAX_TOTAL_GAP_LINES", 10_000)
    assert odm.apply_own_delta(base, ours, theirs) == ours + b"tail\n"


def test_many_anchorless_gaps_up_to_the_fold_cap_stay_under_the_commit_budget() -> None:
    import time

    from coordinator_core.git.own_delta_merge import MAX_FOLD_LINES, MAX_GAP_LINES

    step = MAX_GAP_LINES - 1
    lines = []
    for blk in range(MAX_FOLD_LINES // step - 1):
        lines.append(f"anchor {blk}\n".encode())
        lines.extend(b"\n" if i % 2 else b"    return\n" for i in range(step - 1))
    edited = list(lines)
    for blk in range(len(lines) // step):
        edited[blk * step + 1] = b"ROW-A\n"
        edited[blk * step + step - 1] = b"ROW-B\n"
    base, ours, theirs = b"".join(lines), b"".join(edited), b"".join(lines) + b"peer\n"
    t = time.process_time()
    out = apply_own_delta(base, ours, theirs)
    assert time.process_time() - t < 0.25
    assert out is None or out == ours + b"peer\n"


def test_the_twelve_k_line_merge_is_fast() -> None:
    import time

    base = _numbered(12000, {})
    ours, theirs = _numbered(12000, {100: "ROW"}), _numbered(12000, {10100: "PEER"})
    t = time.process_time()
    assert apply_own_delta(base, ours, theirs) is not None
    assert time.process_time() - t < 0.1


def test_the_adversarial_no_anchor_input_at_the_merge_cap_is_under_the_commit_budget() -> None:
    import time

    from coordinator_core.git.own_delta_merge import MAX_MERGE_LINES

    base = b"".join(b"\n" if i % 2 else b"    return\n" for i in range(MAX_MERGE_LINES))
    ours = b"ROW-FIRST\n" + base[len(b"    return\n"):-1] + b"ROW-LAST\n"
    theirs = b"PEER-FIRST\n" + base[len(b"    return\n"):-1] + b"PEER-LAST\n"
    t = time.process_time()
    apply_own_delta(base, ours, theirs)
    assert time.process_time() - t < 0.5


def _t(*lines: str) -> bytes:
    return "".join(f"{ln}\n" for ln in lines).encode()


# (base, run post, head that already holds the run hunk plus a peer edit): the merge must return head.
_ALREADY_PRESENT = {
    "insertion_beside_peer_replacement": (
        _t("y", "y", "z", "y", "}", "x", "", "", "}"),
        _t("y", "y", "z", "y", "}", "x", "", "x", "", "}"),
        _t("y", "y", "z", "y", "}", "x", "PEER", "x", "", "}"),
    ),
    "insertion_shifted_by_repeated_lines": (
        _t("x", "z", "}", "", "x", "", "", ""),
        _t("x", "z", "}", "", "x", "", "", "", "}"),
        _t("x", "z", "}", "", "x", "", "PEER", "", "}"),
    ),
    "block_insertion_before_peer_replacement": (
        _t("x", "y", "x", "z", "x"),
        _t("x", "y", "x", "z", "", "y", "x"),
        _t("x", "y", "x", "z", "", "y", "PEER"),
    ),
    "deletion_of_one_of_repeated_lines": (
        _t("x", "y", "y", "}", "x"),
        _t("x", "y", "}", "x"),
        _t("PEER", "y", "}", "x"),
    ),
    "replacement_beside_peer_replacement": (
        _t("}", "x", "x", "", "y"),
        _t("}", "R0", "x", "", "y"),
        _t("}", "R0", "x", "PEER", "y"),
    ),
}


@pytest.mark.parametrize("name", sorted(_ALREADY_PRESENT))
def test_a_run_hunk_already_in_head_is_not_applied_again(name: str) -> None:
    base, post, head = _ALREADY_PRESENT[name]
    assert apply_own_delta(base, post, head) == head


@pytest.mark.parametrize("name", sorted(_ALREADY_PRESENT))
def test_the_symmetric_merge_of_a_present_hunk_agrees(name: str) -> None:
    base, post, head = _ALREADY_PRESENT[name]
    assert apply_own_delta(base, head, post) == head


def test_a_peer_insertion_at_the_same_point_absorbs_the_run_insertion() -> None:
    base = _t("a", "b")
    post = _t("a", "R", "b")
    head = _t("a", "P", "R", "b")
    assert apply_own_delta(base, post, head) == head
    assert apply_own_delta(base, head, post) == head
    head_first = _t("a", "R", "P", "b")
    assert apply_own_delta(base, post, head_first) == head_first
    assert apply_own_delta(base, head_first, post) == head_first


def test_a_peer_replacement_absorbing_the_run_insertion_at_its_edge() -> None:
    base = _t("a", "b", "c")
    post = _t("a", "b", "R", "c")
    head = _t("a", "B", "R", "c")
    assert apply_own_delta(base, post, head) == head
    assert apply_own_delta(base, head, post) == head


def test_two_separate_identical_insertions_both_survive() -> None:
    base = _t("a", "b", "c")
    post = _t("a", "X", "b", "X", "c")
    head = _t("a", "b", "C")
    assert apply_own_delta(base, post, head) == _t("a", "X", "b", "X", "C")


def test_a_peer_insertion_equal_to_the_run_one_elsewhere_does_not_hide_it() -> None:
    base = _t("a", "b", "c", "d")
    post = _t("a", "X", "b", "c", "d")
    head = _t("a", "b", "c", "X", "d")
    assert apply_own_delta(base, post, head) == _t("a", "X", "b", "c", "X", "d")


def test_one_of_two_identical_run_insertions_present_the_other_still_lands() -> None:
    base = _t("a", "b", "c")
    post = _t("a", "X", "b", "X", "c")
    head = _t("a", "X", "b", "C")
    assert apply_own_delta(base, post, head) == _t("a", "X", "b", "X", "C")


def test_one_head_hunk_matches_at_most_one_run_hunk() -> None:
    base = _t("a", "b", "c")
    post = _t("a", "X", "b", "X", "c")
    head = _t("a", "X", "b", "c")
    assert apply_own_delta(base, post, head) == post


def test_a_hunk_present_in_a_crlf_file_is_not_applied_again() -> None:
    base, post, head = (x.replace(b"\n", b"\r\n") for x in _ALREADY_PRESENT["insertion_beside_peer_replacement"])
    assert apply_own_delta(base, post, head) == head


def test_a_hunk_that_cannot_be_placed_within_the_budget_refuses_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import own_delta_merge as odm

    monkeypatch.setattr(odm, "MAX_PRESENCE_LINES", 0)
    base = _t("a", "b", "c", "d")
    post = _t("a", "X", "b", "c", "X", "d")
    head = _t("a", "b", "c", "X", "D")
    assert odm.apply_own_delta(base, post, head) is None
    assert odm.conflict_hunks(base, post, head) == [
        {"base_lines": "2-2", "run": ["X"], "head": []},
        {"base_lines": "4-4", "run": ["X"], "head": []},
    ]


def test_a_head_that_only_partly_holds_a_run_hunk_receives_the_rest() -> None:
    base = _t("a", "b")
    assert apply_own_delta(base, _t("a", "R1", "R2", "b"), _t("a", "R1", "b")) == _t("a", "R1", "R2", "b")
    assert apply_own_delta(base, _t("a", "R1", "R2", "b"), _t("a", "R1", "P", "b")) is None


def test_conflict_hunks_names_nothing_for_a_present_hunk() -> None:
    from coordinator_core.git.own_delta_merge import conflict_hunks

    for base, post, head in _ALREADY_PRESENT.values():
        assert conflict_hunks(base, post, head) == []
