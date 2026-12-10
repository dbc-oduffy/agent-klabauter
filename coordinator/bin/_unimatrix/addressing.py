"""Name addressing helpers: fold a unique case-insensitive match and list the live names sharing a typed name's stem."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

BOX_SLUG_CAP = 12


def box_slug(box) -> str:
    """The short device slug a roster name ends with: the box's first dot label, lowercased, non-alphanumerics folded to
    `-`, capped at 12 (the slug the external registry mints into a Muse address, which substitutes 'box' where this returns ''). Non-str or empty `box` gives ''."""
    if not isinstance(box, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "-", box.split(".")[0].lower()).strip("-")[:BOX_SLUG_CAP].rstrip("-")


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


def _mirror_listed_forms(canonical) -> set:
    """The casefolded roster names a mirrored `<stem>.<Box>` name is listed under: `<stem>-<box slug>` per dot cut."""
    parts = canonical.split(".")
    return {f"{'.'.join(parts[:cut])}-{slug}".casefold()
            for cut in range(1, len(parts)) if (slug := box_slug(".".join(parts[cut:])))}


def _fold_box_suffix(name, candidates, own_box=None) -> tuple:
    """Resolve `<name>.<box>` or `<name>-<own box slug>` to the live local session's address, and a mirrored
    `<stem>-<box slug>` listing name to its `<stem>.<Box>` candidate.

    Strips trailing dot segments (a box id may itself contain dots). A suffix equal to `own_box` folds the
    stem against every candidate owner; any other suffix folds against Muse-owned candidates only (the
    from-address a Muse's message carries). Same `(canonical | None, matches)` contract as `fold_unique`."""
    parts = name.split(".")
    own = own_box.casefold() if isinstance(own_box, str) and own_box else None
    slug = box_slug(own_box)
    tail = f"-{slug}" if slug else ""
    if tail and len(name) > len(tail) and name.casefold().endswith(tail):
        canonical, matches = _fold_exact(name[:-len(tail)], candidates)
        if matches:
            return canonical, matches
    if own:
        for cut in range(len(parts) - 1, 0, -1):
            if ".".join(parts[cut:]).casefold() == own:
                canonical, matches = _fold_exact(".".join(parts[:cut]), candidates)
                if matches:
                    return canonical, matches
    listed = [c for c in candidates if isinstance(c[2], str) and name.casefold() in _mirror_listed_forms(c[2])]
    if listed:
        names = sorted({c[2] for c in listed})
        return (names[0] if len({c[1] for c in listed}) == 1 else None), names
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

    Kept for the sibling repos' vendored hooks (`_sendmessage_unimatrix_route.py`) that still call it;
    this repo's router answers with `sharing_stem` instead. Empty or non-str `name` gives [].
    """
    if not isinstance(name, str) or not name or limit <= 0:
        return []
    folded = name.casefold()
    name_stem = folded.split(".", 1)[0]
    scored = []
    for candidate in {n for n in names if isinstance(n, str)}:
        cand = candidate.casefold()
        best = max(_ratio(folded, cand), _ratio(name_stem, cand.split(".", 1)[0]))
        scored.append((-best, candidate))
    scored.sort()
    return [candidate for _score, candidate in scored[:limit]]


def stem(name) -> str:
    """The casefolded name before its first dot, minus one trailing `-<token>` (`agent-klabauter-e7.box` -> `agent-klabauter`).

    A name with no hyphen is its own stem. Non-str or empty `name` gives ''.
    """
    if not isinstance(name, str) or not name:
        return ""
    base = name.casefold().split(".", 1)[0]
    head, sep, _tail = base.rpartition("-")
    return head if sep and head else base


def sharing_stem(name, names) -> list:
    """The sorted distinct `names` whose stem equals the stem of `name`; [] when none do.

    No similarity scoring: a name that does not share the typed name's stem is never listed.
    """
    wanted = stem(name)
    if not wanted:
        return []
    return sorted({n for n in names if isinstance(n, str) and stem(n) == wanted})
