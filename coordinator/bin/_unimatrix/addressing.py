"""Name addressing helpers: fold a unique case-insensitive match and rank the nearest live names."""
from __future__ import annotations

from difflib import SequenceMatcher


def fold_unique(name, candidates) -> tuple:
    """Return `(canonical | None, matches)` for `name` against `(address, owner, canonical_name)` candidates.

    `matches` is the sorted distinct canonical names whose `str.casefold()` equals the folded `name`;
    `canonical` is set only when exactly one distinct owner matches, else None.
    """
    if not isinstance(name, str) or not name:
        return None, []
    folded = name.casefold()
    names = set()
    owners = set()
    for _address, owner, canonical_name in candidates:
        if isinstance(canonical_name, str) and canonical_name.casefold() == folded:
            names.add(canonical_name)
            owners.add(owner)
    matches = sorted(names)
    if len(owners) != 1:
        return None, matches
    return (name if name in names else matches[0]), matches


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
