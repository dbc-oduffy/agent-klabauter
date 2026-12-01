"""Name addressing helpers: fold a unique case-insensitive match and rank the nearest live names."""
from __future__ import annotations

from difflib import SequenceMatcher


def _fold_exact(name, candidates) -> tuple:
    """Case-fold `name` against candidates: `(canonical | None, matches)`, no box-suffix handling."""
    folded = name.casefold()
    names = set()
    owners = set()
    for _address, owner, canonical_name in candidates:
        if isinstance(canonical_name, str) and canonical_name.casefold() == folded:
            names.add(canonical_name)
            owners.add(owner)
    matches = sorted(names)
    if not matches or len(owners) != 1:
        return None, matches
    return (name if name in names else matches[0]), matches


def fold_unique(name, candidates, own_box=None) -> tuple:
    """Return `(canonical | None, matches)` for `name` against `(address, owner, canonical_name)` candidates.

    `matches` is the sorted distinct canonical names whose `str.casefold()` equals the folded `name`;
    `canonical` is set only when exactly one distinct owner matches, else None. With `own_box` (the
    router's own box id), `<stem>.<own_box>` folds to the live local `<stem>` for any owner.
    """
    if not isinstance(name, str) or not name:
        return None, []
    canonical, matches = _fold_exact(name, candidates)
    if matches:
        return canonical, matches
    return _fold_box_suffix(name, candidates, own_box)


def _is_muse(owner) -> bool:
    return isinstance(owner, tuple) and "muse" in owner


def _fold_box_suffix(name, candidates, own_box=None) -> tuple:
    """Resolve `<name>.<box>` to the live local session's address.

    Strips trailing dot segments (a box id may itself contain dots). A suffix equal to `own_box` folds the
    stem against every candidate owner; any other suffix folds against Muse-owned candidates only (the
    from-address a Muse's message carries). Same `(canonical | None, matches)` contract as `fold_unique`."""
    parts = name.split(".")
    own = own_box.casefold() if isinstance(own_box, str) and own_box else None
    if own:
        for cut in range(len(parts) - 1, 0, -1):
            if ".".join(parts[cut:]).casefold() == own:
                canonical, matches = _fold_exact(".".join(parts[:cut]), candidates)
                if matches:
                    return canonical, matches
    muse = [c for c in candidates if _is_muse(c[1])]
    for cut in range(len(parts) - 1, 0, -1):
        stem = ".".join(parts[:cut])
        folded_stem = stem.casefold()
        hits = [c for c in muse if isinstance(c[2], str) and c[2].casefold() == folded_stem]
        names = {c[2] for c in hits}
        owners = {c[1] for c in hits}
        if names:
            matches = sorted(names)
            return (matches[0] if len(owners) == 1 else None), matches
    return None, []


def _ratio(a, b) -> float:
    return SequenceMatcher(None, a, b).ratio()


def nearest(name, names, limit=5) -> list:
    """Return up to `limit` of `names` closest to `name`, best first, ties broken by name.

    Scores the casefolded full name and the stem before its first dot, taking the better of the two;
    there is no cutoff, so any non-empty `names` yields a result. Empty or non-str `name` gives [].
    """
    if not isinstance(name, str) or not name or limit <= 0:
        return []
    folded = name.casefold()
    stem = folded.split(".", 1)[0]
    scored = []
    for candidate in {n for n in names if isinstance(n, str)}:
        cand = candidate.casefold()
        best = max(_ratio(folded, cand), _ratio(stem, cand.split(".", 1)[0]))
        scored.append((-best, candidate))
    scored.sort()
    return [candidate for _score, candidate in scored[:limit]]
