"""Name addressing helpers: fold a unique case-insensitive match and list the live names sharing a typed name's stem."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from _unimatrix.paths import box_id

BOX_SLUG_CAP = 12


def box_slug(box) -> str:
    """The short device slug a roster name ends with: the box's first dot label, lowercased, non-alphanumerics folded to
    `-`, capped at 12 (the slug the external registry mints into a Muse address, which substitutes 'box' where this returns ''). Non-str or empty `box` gives ''."""
    if not isinstance(box, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "-", box.split(".")[0].lower()).strip("-")[:BOX_SLUG_CAP].rstrip("-")


def _session_owner(owner):
    """Peer owners tag the same vendor and target pair that registration owners carry."""
    if (isinstance(owner, tuple) and len(owner) == 3 and owner[0] == "peer"
            and all(isinstance(part, str) and part for part in owner[1:])):
        return owner[1:]
    return owner


def _fold_matches(candidates, exact_name=None) -> tuple:
    names = set()
    owners = set()
    registered_names = set()
    for _address, owner, name in candidates:
        identity = _session_owner(owner)
        owners.add(identity)
        names.add(name)
        if identity == owner:
            registered_names.add(name)
    matches = sorted(names)
    if len(owners) != 1:
        return None, matches
    if exact_name in names:
        return exact_name, matches
    # Prefer an already registered destination over its router peer face.
    return (min(registered_names) if registered_names else matches[0]), matches


def _fold_exact(name, candidates) -> tuple:
    """Case-fold `name` against candidates: `(canonical | None, matches)`, no box-suffix handling."""
    folded = name.casefold()
    return _fold_matches(
        (c for c in candidates if isinstance(c[2], str) and c[2].casefold() == folded), exact_name=name)


def fold_unique(name, candidates, own_box=None) -> tuple:
    """Return `(canonical | None, matches)` for `name` against `(address, owner, canonical_name)` candidates.

    `matches` lists the sorted distinct canonical names at the first matching spelling or suffix.
    `canonical` is None unless those candidates share one owner. A peer owner tagged with a
    nonempty vendor and target shares the identity of the corresponding registration owner.
    Prefer an exact spelling when available, then the first registered name, then the first match.
    With `own_box`, `<stem>.<own_box>` can also resolve through `<stem>`.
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
        return _fold_matches(listed)
    muse = [c for c in candidates if _is_muse(c[1])]
    for cut in range(len(parts) - 1, 0, -1):
        stem = ".".join(parts[:cut])
        folded_stem = stem.casefold()
        hits = [c for c in muse if isinstance(c[2], str) and c[2].casefold() == folded_stem]
        if hits:
            return _fold_matches(hits)
    return _fold_box_spelling(parts, candidates)


def _stem_box_cuts(parts) -> list:
    """`(casefolded stem, box id)` for each dot cut of a split name that leaves a non-empty box id."""
    return [(".".join(parts[:cut]).casefold(), box_id(".".join(parts[cut:]))) for cut in range(1, len(parts))
            if box_id(".".join(parts[cut:]))]


def _fold_box_spelling(parts, candidates) -> tuple:
    """Fold `<stem>.<box spelling>` onto the candidate names `<stem>.<other spelling of the same box>`.

    Two box spellings are one box when `paths.box_id` agrees (case, `-lan` and `.local` dropped), so
    `.Mac-mini`, `.mac-mini` and `.mac-mini-lan` reach one mirrored session whichever the row's own fields
    carry. The stem must match exactly (casefolded); never a stem match across boxes."""
    wanted = set(_stem_box_cuts(parts))
    if not wanted:
        return None, []
    hits = [c for c in candidates if isinstance(c[2], str) and "." in c[2]
            and wanted & set(_stem_box_cuts(c[2].split(".")))]
    return _fold_matches(hits)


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


NEAR_MISS_MIN_LEN = 4
SUGGEST_MIN_RATIO = 0.85


def _is_close(typed, cand) -> bool:
    """A casefolded name is close to `typed` at similarity >= `SUGGEST_MIN_RATIO`, or when one is the other's
    leading part ending at a `-` or `.` boundary (a dropped suffix), the shorter side >= `NEAR_MISS_MIN_LEN`."""
    short, long_ = sorted((typed, cand), key=len)
    if len(short) >= NEAR_MISS_MIN_LEN and long_.startswith(short) and long_[len(short):len(short) + 1] in ("-", "."):
        return True
    return _ratio(typed, cand) >= SUGGEST_MIN_RATIO


def suggest(name, rows, limit=5) -> list:
    """Up to `limit` distinct names from `rows` close to the mistyped `name`, closest first, ties broken by name.

    `rows` are dicts `{name, same_box, live, stale}`; only a row with `same_box` and `live` true and `stale`
    not true counts, and a malformed row is skipped. Close is case-insensitive: a transposed or wrong letter
    (similarity >= `SUGGEST_MIN_RATIO`) or a dropped suffix. A name equal to `name` is not a suggestion.
    Empty or non-str `name`, `limit` <= 0 or no close row gives []. Pure; `nearest` is the unscored sibling.
    """
    if not isinstance(name, str) or not name or not isinstance(limit, int) or limit <= 0:
        return []
    typed = name.casefold()
    scored = []
    for row in rows if isinstance(rows, (list, tuple)) else ():
        if not isinstance(row, dict):
            continue
        candidate = row.get("name")
        if (not isinstance(candidate, str) or not candidate or candidate == name
                or row.get("same_box") is not True or row.get("live") is not True or row.get("stale") is True):
            continue
        cand = candidate.casefold()
        if _is_close(typed, cand):
            scored.append((-_ratio(typed, cand), candidate))
    return [candidate for _score, candidate in sorted(set(scored))[:limit]]


def _tokens_truncate_to_match(typed, registered) -> bool:
    """True when both hyphen-token lists have equal length and every pair is equal or one token is a prefix of the other (a slug truncated at registration)."""
    if len(typed) != len(registered):
        return False
    return all(a == b or (min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a))) for a, b in zip(typed, registered))


def near_misses(name, names) -> list:
    """The sorted distinct `names` that `name` is a near-miss of; [] when none.

    A near-miss is a casefolded name that is not equal to `name` yet either matches it token by token with a
    truncated repo slug (`example-game-repo` vs `holode`), or is a prefix of it or contains it or is contained in it,
    the shorter side at least `NEAR_MISS_MIN_LEN` characters. No similarity scoring. Non-str or empty `name` gives [].
    """
    if not isinstance(name, str) or not name:
        return []
    typed = name.casefold()
    found = set()
    for candidate in names:
        if not isinstance(candidate, str) or not candidate:
            continue
        cand = candidate.casefold()
        if cand == typed:
            continue
        shorter = min(len(cand), len(typed))
        if _tokens_truncate_to_match(typed.split("-"), cand.split("-")) or (
                shorter >= NEAR_MISS_MIN_LEN and (cand in typed or typed in cand)):
            found.add(candidate)
    return sorted(found)


def did_you_mean(name, names) -> str:
    """`; did you mean <name>` when exactly one of `names` is a near-miss of `name`, else ''. Never a routing decision."""
    found = near_misses(name, names)
    return f"; did you mean {found[0]}" if len(found) == 1 else ""


def stem(name) -> str:
    """The casefolded name before its first dot, minus one trailing `-<token>` (`agent-klabauter-e7.box` -> `agent-klabauter`).

    A name with no hyphen is its own stem. Non-str or empty `name` gives ''.
    """
    if not isinstance(name, str) or not name:
        return ""
    base = name.casefold().split(".", 1)[0]
    head, sep, _tail = base.rpartition("-")
    return head if sep and head else base


def sharing_stem(name, names, own_box=None, boxes=None) -> list:
    """The sorted distinct `names` whose stem equals the stem of `name`; [] when none do.

    No similarity scoring: a name that does not share the typed name's stem is never listed.
    When `name` carries a box suffix, a name on a different box (by `paths.box_id`) is never listed: a
    name's box is `boxes[name]` when given, else its own dot suffix, else `own_box`; a name whose box is
    unknown is kept.
    """
    wanted = stem(name)
    if not wanted:
        return []
    typed_box = box_id(name.partition(".")[2]) if isinstance(name, str) and "." in name else ""
    boxes = boxes or {}

    def on_typed_box(n) -> bool:
        if not typed_box:
            return True
        raw = boxes.get(n) or (n.partition(".")[2] if "." in n else own_box)
        return not raw or box_id(raw) == typed_box

    return sorted({n for n in names if isinstance(n, str) and stem(n) == wanted and on_typed_box(n)})
