"""Split a coarse tree into HEAD plus the run's own hunks, using a peer's recorded blob as the middle point.

Pure: no git calls, no IO. Blobs are checkin-form bytes; the tree keeps its raw line endings.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence


def _key(blob: bytes) -> list:
    return [ln.rstrip(b"\r\n") for ln in blob.splitlines(True)]


def _touches(span: tuple, other: tuple) -> bool:
    """True when two `(s1, s2)` ranges overlap, or an insertion sits within or at the edge of the other."""
    (a1, a2), (b1, b2) = span, other
    if a1 == a2 or b1 == b2:
        return b1 <= a1 <= b2 if b1 != b2 else a1 <= b1 <= a2
    return a1 < b2 and b1 < a2


def _lines(first: int, last: int, deletion: bool) -> str:
    if deletion:
        return f"{first} (deletion)"
    return f"{first}-{last}" if last > first else str(first)


def _head_range(a1: int, a2: int, to_head: dict, s_len: int) -> Optional[tuple]:
    """The HEAD `(h1, h2)` range for the S range `[a1, a2)`, or None when it does not map contiguously."""
    if a1 < a2:
        if any(k not in to_head for k in range(a1, a2)):
            return None
        h1, h2 = to_head[a1], to_head[a2 - 1] + 1
        return (h1, h2) if h2 - h1 == a2 - a1 else None
    before = to_head.get(a1 - 1) if a1 > 0 else -1
    after = to_head.get(a1) if a1 < s_len else None
    if before is None:
        return None
    pos = before + 1
    if after is not None and after != pos:
        return None
    return pos, pos


def _try_blob(head: bytes, tree: bytes, blob: bytes, owner: str) -> Optional[tuple]:
    from coordinator_core.ops.dispatch_emit import run_hunk_claims as rhc

    head_keys, s_keys, tree_keys = _key(head), _key(blob), _key(tree)
    if rhc.exceeds_match_bound(s_keys, tree_keys):
        return None
    own_ops = rhc.changed_opcodes(s_keys, tree_keys)
    peer_ops = rhc.changed_opcodes(head_keys, s_keys)
    if not own_ops:
        return None
    for _t, a1, a2, _b1, _b2 in own_ops:
        if any(_touches((a1, a2), (p[3], p[4])) for p in peer_ops):
            return None
    to_head: dict = {}
    covered = {k for p in peer_ops for k in range(p[3], p[4])}
    cursor_h = 0
    cursor_s = 0
    for _t, i1, i2, j1, j2 in peer_ops + [("end", len(head_keys), len(head_keys), len(s_keys), len(s_keys))]:
        for off in range(j1 - cursor_s):
            to_head[cursor_s + off] = cursor_h + off
        cursor_h, cursor_s = i2, j2
    h_lines, t_lines, s_lines = head.splitlines(True), tree.splitlines(True), blob.splitlines(True)
    merged: list = []
    for _t, a1, a2, b1, b2 in own_ops:
        rng = _head_range(a1, a2, to_head, len(s_keys))
        if rng is None or any(k in covered for k in range(a1, a2)):
            return None
        merged.append((rng[0], rng[1], "own", t_lines[b1:b2], None))
    for _t, i1, i2, j1, j2 in peer_ops:
        merged.append((i1, i2, "peer", s_lines[j1:j2], i1))
    merged.sort(key=lambda m: (m[0], m[1], m[2] != "own"))
    out: list = []
    proof: list = []
    excluded: list = []
    pos = 0
    for h1, h2, kind, repl, _ in merged:
        if h1 < pos:
            return None
        out += h_lines[pos:h1]
        proof += h_lines[pos:h1]
        if kind == "own":
            out += repl
        else:
            out += h_lines[h1:h2]
            first = len(proof) + 1
            excluded.append({"lines": _lines(first, first + len(repl) - 1, not repl), "owner": owner})
        proof += repl
        pos = h2
    out += h_lines[pos:]
    proof += h_lines[pos:]
    if b"".join(proof) != tree:
        return None
    changed = sum(max(b2 - b1, a2 - a1) for _t, a1, a2, b1, b2 in own_ops)
    return changed, b"".join(out), excluded


def split(head: bytes, tree: bytes, peer_blobs: Mapping[str, Sequence[bytes]]) -> Optional[dict]:
    """`{"bytes": own_image, "excluded": [{"lines", "owner"}]}` for the peer blob whose delta leaves the fewest own
    changed lines and does not touch them, or None when no recorded blob splits the tree. Fails closed: an
    overlapping, over-bound or unprovable blob is skipped."""
    best: Optional[tuple] = None
    for owner in sorted(peer_blobs):
        for blob in peer_blobs[owner]:
            got = _try_blob(head, tree, blob, owner)
            if got is not None and (best is None or got[0] < best[0]):
                best = got
    if best is None:
        return None
    return {"bytes": best[1], "excluded": best[2]}
