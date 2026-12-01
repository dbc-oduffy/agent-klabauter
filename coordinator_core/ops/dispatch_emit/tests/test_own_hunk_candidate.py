"""`own_hunk_candidate.close_over`: the staged paths that leave with a withheld path (case 7: a consumer of
a definition only the withheld worktree content has; case 5: a test of a withheld module)."""

from __future__ import annotations


import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc


PRODUCER = "pkg/producer.py"
CONSUMER = "pkg/consumer.py"
OUTER = "pkg/outer.py"
TEST = "pkg/tests/test_producer.py"
ROW_TEST = "pkg/tests/test_rowcheck.py"
PLAN = "docs/plans/p.md"
SPINE = """# plan

## Tasks

```yaml plan-tasks
- id: R1
  title: row one
  disposition: open
  writes:
    - pkg/producer.py
    - pkg/tests/test_rowcheck.py
```
"""
PRODUCER_HEAD = "def verify(x):\n    return x\n"
PRODUCER_LIVE = "def verify(x, leg=None):\n    return x\n\n\ndef fresh():\n    return 1\n"


def test_an_unreadable_root_returns_empty_and_never_raises(tmp_path):
    assert ohc.close_over(tmp_path / "missing", [CONSUMER], [PRODUCER]) == {}


def test_candidate_refuses_a_file_past_the_match_bound_as_coarse(tmp_path):
    head = "".join(f"line{i}\n" for i in range(1, 1501)).encode()
    tree = head.replace(b"line1\n", b"EDIT1\n", 1).replace(b"line1500\n", b"EDIT1500\n", 1)

    res = ohc.candidate(tmp_path, "ask-20261114T100000-aaaaaa", "pkg/big.py", head, tree, declared=True)

    assert res["refused"] == ohc.COARSE and "bytes" not in res


def test_one_line_edits_near_both_ends_of_a_400_line_file_split_into_two_exact_blocks():
    head = [f"line {i:03d}".encode() for i in range(1, 401)]
    keys = [*head]
    keys[1], keys[398] = b"edit 002", b"edit 399"

    ops = ohc.split_opcodes(head, keys)

    assert [(tag, i1, i2) for tag, i1, i2, _j1, _j2 in ops] == [("replace", 1, 2), ("replace", 398, 399)]
    assert not any(ohc.is_coarse_span(i1, i2, j1, j2) for _tag, i1, i2, j1, j2 in ops)


def test_a_replace_past_the_bound_with_no_shared_line_is_coarse_and_a_long_pure_insert_is_not():
    head = [f"line {i:03d}".encode() for i in range(1, 401)]
    rewritten = [f"new {i:03d}".encode() for i in range(1, 401)]
    grown = [*head, *(f"tail {i:03d}".encode() for i in range(300))]

    (replace,) = ohc.split_opcodes(head, rewritten)
    (insert,) = ohc.split_opcodes(head, grown)

    assert ohc.is_coarse_span(*replace[1:])
    assert insert[0] == "insert" and not ohc.is_coarse_span(*insert[1:])
