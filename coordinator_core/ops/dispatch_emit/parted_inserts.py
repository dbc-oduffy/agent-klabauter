"""Lines a run inserted that other runs' inserts at the same place have parted from their anchor.

A journaled edit "after this line, add mine" no longer reads as standing once another run adds a line between the
two, and it cannot be replayed onto a HEAD that already holds it. This module answers only the unambiguous case:
every edit of the run is a pure insertion, and each inserted block stands exactly once, at its anchor. Anything else
is None and the replay rules decide.

Known limit: a run's insert that something unrecorded took out, and that a peer then typed again at the same place,
is credited to the run, though a peer's line parts it from its anchor. The peer side has the same limit.
"""

from __future__ import annotations

import difflib
from typing import List, Optional, Sequence, Tuple


def _lf(text: object) -> bytes:
    data = text if isinstance(text, bytes) else str(text or "").encode("utf-8")
    return data.replace(b"\r\n", b"\n")


def _sides(old: object, new: object) -> Tuple[List[bytes], List[bytes]]:
    """The lines of both texts; an edit that ends inside a line on both sides is read as ending with it."""
    old_lf, new_lf = _lf(old), _lf(new)
    if old_lf and new_lf and not old_lf.endswith(b"\n") and not new_lf.endswith(b"\n"):
        old_lf, new_lf = old_lf + b"\n", new_lf + b"\n"
    return old_lf.splitlines(keepends=True), new_lf.splitlines(keepends=True)


def inserted(old: object, new: object) -> List[Tuple[List[bytes], bytes, bytes]]:
    """``(block, line before, line after)`` for each block a pure insertion adds; empty for any other edit.

    The two neighbours are the nearest lines that are not blank."""
    old_lines, new_lines = _sides(old, new)
    if not old_lines:
        return []
    found = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "insert":
            before = next((line for line in reversed(new_lines[:j1]) if line.strip()), b"")
            found.append((new_lines[j1:j2], before, next((line for line in new_lines[j2:] if line.strip()), b"")))
        elif tag != "equal":
            return []
    return found if all(any(line.strip() for line in block) for block, _b, _a in found) else []


def places(lines: Sequence[bytes], block: Sequence[bytes]) -> List[int]:
    """The line numbers at which ``block`` stands whole in ``lines``."""
    width = len(block)
    return [i for i in range(len(lines) - width + 1) if lines[i] == block[0] and list(lines[i:i + width]) == list(block)]


def beside(tree: Sequence[bytes], start: int, end: int, before: bytes, after: bytes) -> Optional[Tuple[int, int]]:
    """The line numbers of the neighbours the edit named, on their sides of the block (-1 for one it did not name);
    None when it named none, or when one is missing, repeated or on the wrong side."""
    if not before and not after:
        return None
    found = []
    for line, low, high in ((before, 0, start), (after, end, len(tree))):
        at = [n for n, have in enumerate(tree) if have == line] if line else []
        if line and (len(at) != 1 or not low <= at[0] < high):
            return None
        found.append(at[0] if at else -1)
    return found[0], found[1]


def _changes(old: Sequence[bytes], new: Sequence[bytes]) -> List[Tuple[str, int, int, int, int]]:
    """The difflib opcodes from ``old`` to ``new``; only the part between the common head and tail is compared."""
    short = min(len(old), len(new))
    top = next((n for n in range(short) if old[n] != new[n]), short)
    tail = next((n for n in range(short - top) if old[-1 - n] != new[-1 - n]), short - top)
    codes = [("equal", 0, top, 0, top)] if top else []
    between = difflib.SequenceMatcher(None, old[top:len(old) - tail], new[top:len(new) - tail], autojunk=False)
    codes += [(tag, i1 + top, i2 + top, j1 + top, j2 + top) for tag, i1, i2, j1, j2 in between.get_opcodes()]
    if tail:
        codes.append(("equal", len(old) - tail, len(old), len(new) - tail, len(new)))
    return codes


def _kept(old: Sequence[bytes], new: Sequence[bytes]) -> List[bool]:
    """For each line of ``new``, whether ``old`` already had it."""
    kept = [False] * len(new)
    for tag, _i1, _i2, j1, j2 in _changes(old, new):
        if tag == "equal":
            kept[j1:j2] = [True] * (j2 - j1)
    return kept


def _at_anchor(tree: Sequence[bytes], kept: Sequence[bool], start: int, end: int, before: bytes, after: bytes) -> bool:
    """True when only added or blank lines stand between the block and each line it was put next to."""
    sides = beside(tree, start, end, before, after)
    if sides is None:
        return False
    between = [*(range(sides[0] + 1, start) if before else ()), *(range(end, sides[1]) if after else ())]
    return not any(kept[n] and tree[n].strip() for n in between)


def image(head: Optional[bytes], entries: Sequence[dict], worktree: bytes, base: Optional[bytes] = None) -> Optional[bytes]:
    """HEAD plus the run's own inserted lines where the worktree has them; None when the replay rules must decide.

    It answers only when they cannot: an insert is parted from its anchor, HEAD holds one already, or HEAD moved
    since ``base``, the run's recorded base. Lines HEAD gained since that base may part an insert too."""
    if head is None or not entries:
        return None
    old_head = _lf(head).splitlines(keepends=True)
    tree = worktree.splitlines(keepends=True)
    old_base = old_head if base is None else _lf(base).splitlines(keepends=True)
    needed = old_base != old_head
    head_kept: List[bool] = []
    own: List[Tuple[int, int, bytes, bytes]] = []
    for entry in entries:
        if entry.get("kind") != "edit" or entry.get("replace_all"):
            return None
        blocks = inserted(entry.get("old", ""), entry.get("new", ""))
        if not blocks:
            return None
        stands = _lf(entry.get("new", "")) in worktree
        landed = bool(places(old_head, _sides(entry.get("old", ""), entry.get("new", ""))[1]))
        at = [(places(tree, b), places(old_head, b), b, before, after) for b, before, after in blocks]
        if not stands and not any(here for here, *_rest in at) and _lf(entry.get("old", "")) in worktree:
            if any(line.strip() and tree.count(line) > old_head.count(line) for b, _x, _y in blocks for line in b):
                return None  # split by a later edit, not undone
            continue
        for here, there, block, before, after in at:
            if len(here) != 1 or len(there) > 1:
                return None
            if there:
                head_kept = head_kept or (_kept(old_base, old_head) if base is not None else [False] * len(old_head))
                if not landed and not _at_anchor(old_head, head_kept, there[0], there[0] + len(block), before, after):
                    return None  # HEAD's copy stands elsewhere: it is another line, not this insert
                needed = True
                continue
            own.append((here[0], here[0] + len(block), before, after))
        needed = needed or not stands
    if not needed:
        return None
    mine = {n for start, end, _b, _a in own for n in range(start, end)}
    if len(mine) != sum(end - start for start, end, _b, _a in own):
        return None
    rest = [n for n in range(len(tree)) if n not in mine]
    others = [tree[n] for n in rest]
    codes = _changes(old_head, others)
    since = codes if old_base == old_head else _changes(old_base, others)
    kept = [False] * len(tree)
    for tag, _i1, _i2, j1, j2 in since:
        if tag == "equal":
            for j in range(j1, j2):
                kept[rest[j]] = True
    if not all(_at_anchor(tree, kept, *block) for block in own):
        return None
    ours = {tree[n] for n in mine}
    if any(line and line not in old_head and line not in ours for _s, _e, *sides in own for line in sides):
        return None  # HEAD no longer holds the line it was put next to
    added: dict = {}
    for start, end, _before, _after in sorted(own):
        k = sum(1 for n in rest if n < start)
        spot = next((i1 + (k - j1 if tag == "equal" else 0) for tag, i1, _i2, j1, j2 in codes
                     if (tag == "equal" and j1 <= k <= j2) or (tag == "insert" and j1 <= k <= j2)), None)
        if spot is None or (spot and not old_head[spot - 1].endswith(b"\n")):
            return None
        added.setdefault(spot, []).extend(tree[start:end])
    out: List[bytes] = []
    for i in range(len(old_head) + 1):
        out.extend(added.get(i, ()))
        if i < len(old_head):
            out.append(old_head[i])
    return b"".join(out)
