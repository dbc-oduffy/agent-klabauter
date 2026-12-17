"""Pure line-based 3-way merge that lands one row's pre->post delta onto HEAD bytes.

Stdlib only, zero spawns, zero I/O. Lines split with keepends, so line endings and a
missing trailing newline round-trip byte-for-byte.
"""
from __future__ import annotations

import difflib
from bisect import bisect_left
from collections import Counter
from typing import List, Optional, Tuple

_Edit = Tuple[int, int, Tuple[bytes, ...]]

MAX_MERGE_LINES = 2000
MAX_FOLD_LINES = 50000
MAX_GAP_LINES = 2000
MAX_TOTAL_GAP_LINES = MAX_GAP_LINES
_MAX_ANCHOR_DEPTH = 40


class _OverBudget(Exception):
    """A gap between anchors is longer than MAX_GAP_LINES: the diff is not attempted."""


def _anchors(base: List[bytes], other: List[bytes], a1: int, a2: int, b1: int, b2: int) -> List[Tuple[int, int]]:
    """(base index, other index) pairs of lines unique in both slices, as the longest increasing chain."""
    ca, cb = Counter(base[a1:a2]), Counter(other[b1:b2])
    pos_b = {other[j]: j for j in range(b1, b2) if cb[other[j]] == 1}
    pairs = [(i, pos_b[base[i]]) for i in range(a1, a2) if ca[base[i]] == 1 and base[i] in pos_b]
    tails: List[int] = []
    tail_idx: List[int] = []
    prev = [-1] * len(pairs)
    for k, (_, j) in enumerate(pairs):
        at = bisect_left(tails, j)
        if at == len(tails):
            tails.append(j)
            tail_idx.append(k)
        else:
            tails[at] = j
            tail_idx[at] = k
        prev[k] = tail_idx[at - 1] if at else -1
    chain: List[Tuple[int, int]] = []
    k = tail_idx[-1] if tail_idx else -1
    while k != -1:
        chain.append(pairs[k])
        k = prev[k]
    chain.reverse()
    return chain


def _diff(base: List[bytes], other: List[bytes], a1: int, a2: int, b1: int, b2: int,
          out: List[_Edit], budget: List[int], depth: int = 0) -> None:
    while a1 < a2 and b1 < b2 and base[a1] == other[b1]:
        a1 += 1
        b1 += 1
    while a1 < a2 and b1 < b2 and base[a2 - 1] == other[b2 - 1]:
        a2 -= 1
        b2 -= 1
    if a1 == a2 and b1 == b2:
        return
    if a1 == a2 or b1 == b2:
        out.append((a1, a2, tuple(other[b1:b2])))
        return
    anchors = _anchors(base, other, a1, a2, b1, b2) if depth < _MAX_ANCHOR_DEPTH else []
    if anchors:
        pa, pb = a1, b1
        for i, j in anchors:
            _diff(base, other, pa, i, pb, j, out, budget, depth + 1)
            pa, pb = i + 1, j + 1
        _diff(base, other, pa, a2, pb, b2, out, budget, depth + 1)
        return
    span = max(a2 - a1, b2 - b1)
    if span > MAX_GAP_LINES:
        raise _OverBudget
    budget[0] -= span
    if budget[0] < 0:
        raise _OverBudget
    sm = difflib.SequenceMatcher(None, base[a1:a2], other[b1:b2], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            out.append((a1 + i1, a1 + i2, tuple(other[b1 + j1:b1 + j2])))


def _edits(base: List[bytes], other: List[bytes]) -> List[_Edit]:
    """Line edits turning `base` into `other` as (i1, i2, replacement lines): common prefix/suffix trimmed, then
    lines unique to both sides anchor the split and SequenceMatcher runs only on the gaps. Raises _OverBudget when
    a gap with no anchor exceeds MAX_GAP_LINES, or the gaps handed to SequenceMatcher total over
    MAX_TOTAL_GAP_LINES in this call."""
    out: List[_Edit] = []
    _diff(base, other, 0, len(base), 0, len(other), out, [MAX_TOTAL_GAP_LINES])
    out.sort(key=lambda e: (e[0], e[1]))
    return out


def _collide(a: _Edit, b: _Edit) -> bool:
    a1, a2, _ = a
    b1, b2, _ = b
    if a1 == a2 and b1 == b2:
        return a1 == b1
    if a1 == a2:
        return b1 < a1 < b2
    if b1 == b2:
        return a1 < b1 < a2
    return a1 < b2 and b1 < a2


def too_large(pre: bytes, post: bytes, head: bytes) -> bool:
    """True when any of the three images exceeds MAX_FOLD_LINES, the size past which no merge is attempted
    (`apply_own_delta` returns None and `conflict_hunks` returns [] for it)."""
    return any(len(x.splitlines()) > MAX_FOLD_LINES for x in (pre, post, head))


def apply_own_delta(pre: bytes, post: bytes, head: bytes) -> Optional[bytes]:
    """Apply the pre->post delta onto head; None when a hunk collides with a head change.

    A hunk whose pre-side span is unchanged in head applies; head changes elsewhere
    are kept. An identical change on both sides counts once. Edits on touching but
    non-overlapping lines both apply (git would flag a conflict); an insertion strictly
    inside a head-side replaced or deleted span collides.

    Cost: None before any diff when pre, post or head exceeds MAX_FOLD_LINES (a larger file's path
    is dropped by the caller, never merged). Worst measured input at the cap, alternating
    blank/``return`` lines, is 2000 lines at 250ms process time, under the 500ms bar.
    """
    if pre == head:
        return post
    if pre == post or post == head:
        return head
    if too_large(pre, post, head):
        return None
    base = pre.splitlines(keepends=True)
    try:
        ours = _edits(base, post.splitlines(keepends=True))
        theirs = _edits(base, head.splitlines(keepends=True))
    except _OverBudget:
        return None
    merged: List[_Edit] = list(theirs)
    for o in ours:
        if o in theirs:
            continue
        if any(_collide(o, t) for t in theirs):
            return None
        merged.append(o)
    merged.sort(key=lambda e: (e[0], e[1]))
    out: List[bytes] = []
    pos = 0
    for i1, i2, lines in merged:
        out.extend(base[pos:i1])
        out.extend(lines)
        pos = i2
    out.extend(base[pos:])
    return b"".join(out)


def conflict_hunks(pre: bytes, post: bytes, head: bytes) -> List[dict]:
    """The hunks `apply_own_delta` refuses: each run edit that collides with a head edit, as
    `{"base_lines": "i1+1-i2", "run": [...], "head": [...]}` (1-based, base line numbers; text decoded
    with replacement, at most 5 lines each). Empty when the merge applies or a side is over the cap."""
    if too_large(pre, post, head):
        return []
    base = pre.splitlines(keepends=True)
    try:
        theirs = _edits(base, head.splitlines(keepends=True))
        ours_edits = _edits(base, post.splitlines(keepends=True))
    except _OverBudget:
        return []
    out: List[dict] = []
    for o in ours_edits:
        if o in theirs:
            continue
        for t in theirs:
            if _collide(o, t):
                out.append({
                    "base_lines": f"{o[0] + 1}-{max(o[1], o[0] + 1)}",
                    "run": [ln.decode("utf-8", "replace").rstrip("\r\n") for ln in o[2][:5]],
                    "head": [ln.decode("utf-8", "replace").rstrip("\r\n") for ln in t[2][:5]],
                })
                break
    return out
