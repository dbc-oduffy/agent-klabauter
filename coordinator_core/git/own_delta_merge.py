"""Pure line-based 3-way merge that lands one row's pre->post delta onto HEAD bytes.

Stdlib only, zero spawns, zero I/O. Lines split with keepends, so line endings and a
missing trailing newline round-trip byte-for-byte.
"""
from __future__ import annotations

import difflib
from bisect import bisect_left
from collections import Counter
from itertools import repeat
from typing import List, Optional, Tuple

_Edit = Tuple[int, int, Tuple[bytes, ...]]

MAX_MERGE_LINES = 2000
MAX_FOLD_LINES = 50000
MAX_GAP_LINES = 2000
MAX_TOTAL_GAP_LINES = MAX_GAP_LINES
MAX_PRESENCE_LINES = 200000
_MAX_ANCHOR_DEPTH = 40


class _OverBudget(Exception):
    """A gap between anchors is longer than MAX_GAP_LINES: the diff is not attempted."""


_DENSE_PAIRS_PER_LINE = 32


class _BlockMatcher(difflib.SequenceMatcher):
    """SequenceMatcher(None, a, b, autojunk=False) with the same answers at bounded cost on repeated lines.

    Stock find_longest_match visits every equal line pair, quadratic when few distinct lines repeat. Past
    _DENSE_PAIRS_PER_LINE pairs per line it binary-searches the block length instead. The result must
    stay stock's: the longest block, then the smallest start in a, then in b. That holds only with no
    junk and no autojunk.
    """

    def __init__(self, a: List[bytes], b: List[bytes]) -> None:
        super().__init__(None, a, b, autojunk=False)
        ids: dict = {}
        self._ea = "".join([chr(ids.setdefault(x, len(ids))) for x in a])
        self._eb = "".join([chr(ids.setdefault(x, len(ids))) for x in b])

    def find_longest_match(
        self, alo: int = 0, ahi: Optional[int] = None, blo: int = 0, bhi: Optional[int] = None
    ) -> difflib.Match:
        ahi = len(self.a) if ahi is None else ahi
        bhi = len(self.b) if bhi is None else bhi
        pairs = sum(map(len, map(self.b2j.get, self.a[alo:ahi], repeat(()))))
        if pairs <= _DENSE_PAIRS_PER_LINE * (ahi - alo + bhi - blo):
            return super().find_longest_match(alo, ahi, blo, bhi)
        ea, eb = self._ea, self._eb
        size, start, longest = 0, alo, min(ahi - alo, bhi - blo)
        while size < longest:
            k = (size + longest + 1) // 2
            blocks = {eb[j:j + k] for j in range(blo, bhi - k + 1)}
            at = next((i for i in range(alo, ahi - k + 1) if ea[i:i + k] in blocks), None)
            if at is None:
                longest = k - 1
            else:
                size, start = k, at
        if not size:
            return difflib.Match(alo, blo, 0)
        return difflib.Match(start, eb.find(ea[start:start + size], blo, bhi), size)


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
    sm = _BlockMatcher(base[a1:a2], other[b1:b2])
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


def _cost(edits: List[_Edit]) -> int:
    """Lines removed plus lines added by `edits`: the size of the change, independent of how the diff aligned it."""
    return sum((e[1] - e[0]) + len(e[2]) for e in edits)


def _occurrences(index: dict, lines: List[bytes], block: Tuple[bytes, ...]) -> int:
    """How many times `block` occurs as a run of consecutive `lines`; `index` maps a line to its positions."""
    n = len(block)
    return sum(1 for p in index.get(block[0], ()) if tuple(lines[p:p + n]) == block)


def _index(lines: List[bytes]) -> dict:
    out: dict = {}
    for p, ln in enumerate(lines):
        out.setdefault(ln, []).append(p)
    return out


def _reads_either_way(base: List[bytes], o: _Edit, others: List[_Edit]) -> bool:
    """True when `o` removes lines that another edit with replacement lines removes too: the text fits both
    "`o` is in" and "the other edit replaced them", so the merge cannot tell and must not guess."""
    removed = tuple(base[o[0]:o[1]])
    return bool(removed) and any(t[2] and tuple(base[t[0]:t[1]]) == removed for t in others)


def _presence(base: List[bytes], head: List[bytes], theirs: List[_Edit], o: _Edit,
              idx: dict, budget: List[int]) -> str:
    """Is run edit `o` already in head at its aligned location: "present", "absent" or "unclear".

    The test is the distance, not the diff's alignment: base with only `o` applied is as much closer to head
    than base is as `o` is large when `o` is wholly in head, however the diff laid out head's edits beside a
    peer's. No gain is "absent"; a smaller gain than `o`'s size is a hunk only partly present, "unclear", as is a
    check that would pass the MAX_PRESENCE_LINES budget or MAX_GAP_LINES diff limit, and so is an edit that
    removes lines a head edit with replacement lines also removes (a peer replacing the very line the run
    deleted reads either way). Only an edit whose lines occur in head (a deletion: whose block is rarer in
    head than in base) is checked."""
    i1, i2, run = o
    if "head" not in idx:
        idx["head"] = _index(head)
    if run:
        if not _occurrences(idx["head"], head, run):
            return "absent"
    else:
        block = tuple(base[i1:i2])
        if "base" not in idx:
            idx["base"] = _index(base)
        if _occurrences(idx["head"], head, block) >= _occurrences(idx["base"], base, block):
            return "absent"
    budget[0] -= len(base) + len(head)
    if budget[0] < 0:
        return "unclear"
    try:
        gain = _cost(theirs) - _cost(_edits(base[:i1] + list(run) + base[i2:], head))
    except _OverBudget:
        return "unclear"
    size = (i2 - i1) + len(run)
    if gain >= size:
        return "unclear" if _reads_either_way(base, o, theirs) else "present"
    return "unclear" if gain > 0 else "absent"


def _plan(base: List[bytes], post: List[bytes], head: List[bytes], ours: List[_Edit],
          theirs: List[_Edit]) -> Tuple[Optional[str], set, List[Tuple[_Edit, Optional[_Edit]]]]:
    """`(whole, present, refusals)` for one merge.

    `whole` is "head" when every run edit is already in head (head is post plus peer edits: the distances
    base->post, post->head and base->head add up) and "post" when every head edit is already in post (the
    symmetric merge); then nothing is applied. Otherwise `present` holds the indexes of run edits that are the
    same tuple as a head edit or that `_presence` finds in head, and `refusals` pairs each other run edit that
    collides with a head edit, or is only partly in head (paired with None), with that head edit."""
    theirs_set = set(theirs)
    theirs_cost = _cost(theirs)
    idx: dict = {}
    idx["head"], idx["post"] = _index(head), _index(post)
    in_head = all(not o[2] or _occurrences(idx["head"], head, o[2]) for o in ours)
    in_post = all(not t[2] or _occurrences(idx["post"], post, t[2]) for t in theirs)
    if in_head or in_post:
        try:
            gap = _cost(_edits(post, head))
        except _OverBudget:
            gap = None
        if gap is not None:
            if in_head and _cost(ours) + gap == theirs_cost and not any(
                    _reads_either_way(base, o, theirs) for o in ours):
                return "head", set(), []
            if in_post and theirs_cost + gap == _cost(ours) and not any(
                    _reads_either_way(base, t, ours) for t in theirs):
                return "post", set(), []
    budget = [MAX_PRESENCE_LINES]
    present: set = set()
    collisions: List[Tuple[_Edit, Optional[_Edit]]] = []
    for oi, o in enumerate(ours):
        if o in theirs_set:
            present.add(oi)
            continue
        verdict = _presence(base, head, theirs, o, idx, budget)
        if verdict == "present":
            present.add(oi)
        elif verdict == "unclear":
            collisions.append((o, None))
        else:
            for t in theirs:
                if _collide(o, t):
                    collisions.append((o, t))
                    break
    return None, present, collisions


def too_large(pre: bytes, post: bytes, head: bytes) -> bool:
    """True when any of the three images exceeds MAX_FOLD_LINES, the size past which no merge is attempted
    (`apply_own_delta` returns None and `conflict_hunks` returns [] for it)."""
    return any(len(x.splitlines()) > MAX_FOLD_LINES for x in (pre, post, head))


def apply_own_delta(pre: bytes, post: bytes, head: bytes) -> Optional[bytes]:
    """Apply the pre->post delta onto head; None when a hunk collides with a head change or cannot be placed.

    A hunk whose pre-side span is unchanged in head applies; head changes elsewhere
    are kept. A run hunk already in head at its aligned location applies zero more times: the
    same edit, the same change laid out differently by the diff (a block sliding over repeated
    lines, or a peer edit beside it absorbing it into a larger edit) and a head holding
    the whole run delta all count as present. Two separate identical insertions at different
    places are two hunks; one head copy vouches for the one it is aligned with. A hunk only partly
    in head, or one the distance check cannot decide within MAX_PRESENCE_LINES, returns None. Edits on
    touching but non-overlapping lines both apply (git would flag a conflict); an insertion strictly
    inside a head-side replaced or deleted span collides. When every head edit is already in post,
    the result is post.

    Cost: None before any diff when pre, post or head exceeds MAX_FOLD_LINES (a larger file's path
    is dropped by the caller, never merged). Alternating blank/``return`` lines at MAX_MERGE_LINES
    take about 10 ms of process time.
    """
    if pre == head:
        return post
    if pre == post or post == head:
        return head
    if too_large(pre, post, head):
        return None
    base = pre.splitlines(keepends=True)
    post_l, head_l = post.splitlines(keepends=True), head.splitlines(keepends=True)
    try:
        ours = _edits(base, post_l)
        theirs = _edits(base, head_l)
    except _OverBudget:
        return None
    whole, present, refusals = _plan(base, post_l, head_l, ours, theirs)
    if whole == "head":
        return head
    if whole == "post":
        return post
    if refusals:
        return None
    merged: List[_Edit] = list(theirs)
    merged.extend(o for oi, o in enumerate(ours) if oi not in present)
    merged.sort(key=lambda e: (e[0], e[1]))
    out: List[bytes] = []
    pos = 0
    for i1, i2, lines in merged:
        out.extend(base[pos:i1])
        out.extend(lines)
        pos = i2
    out.extend(base[pos:])
    return b"".join(out)


def settle_over_landed(base: Optional[bytes], landed: bytes, own: bytes) -> bytes:
    """`landed` plus every base->own hunk that collides with no base->landed hunk; a colliding one is dropped.

    `landed` itself when there is no `base` or a side is over the size or budget cap. Unlike
    `apply_own_delta` this never refuses, so the caller keeps `own` readable somewhere.
    """
    if base is None or too_large(base, landed, own):
        return landed
    lines = base.splitlines(keepends=True)
    try:
        theirs = _edits(lines, landed.splitlines(keepends=True))
        ours = _edits(lines, own.splitlines(keepends=True))
    except _OverBudget:
        return landed
    merged: List[_Edit] = list(theirs)
    merged.extend(o for o in ours if o not in theirs and not any(_collide(o, t) for t in theirs))
    merged.sort(key=lambda e: (e[0], e[1]))
    out: List[bytes] = []
    pos = 0
    for i1, i2, replacement in merged:
        out.extend(lines[pos:i1])
        out.extend(replacement)
        pos = i2
    out.extend(lines[pos:])
    return b"".join(out)


def conflict_hunks(pre: bytes, post: bytes, head: bytes) -> List[dict]:
    """The hunks `apply_own_delta` refuses: each run edit that collides with a head edit, or that is only
    partly in head (its `head` list empty), as `{"base_lines": "i1+1-i2", "run": [...], "head": [...]}`
    (1-based, base line numbers; text decoded with replacement, at most 5 lines each). Empty when the merge
    applies, when a hunk already in head is the only difference, or when a side is over the cap."""
    if too_large(pre, post, head):
        return []
    base = pre.splitlines(keepends=True)
    post_l, head_l = post.splitlines(keepends=True), head.splitlines(keepends=True)
    try:
        theirs = _edits(base, head_l)
        ours_edits = _edits(base, post_l)
    except _OverBudget:
        return []
    return [
        {
            "base_lines": f"{o[0] + 1}-{max(o[1], o[0] + 1)}",
            "run": [ln.decode("utf-8", "replace").rstrip("\r\n") for ln in o[2][:5]],
            "head": [ln.decode("utf-8", "replace").rstrip("\r\n") for ln in (t[2][:5] if t else ())],
        }
        for o, t in _plan(base, post_l, head_l, ours_edits, theirs)[2]
    ]
