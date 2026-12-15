"""Credit gate: pure set arithmetic deciding whether a terminal commit may credit a chunk.

Stdlib only, POSIX repo-relative strings, no subprocess or git. ``terminal_commit`` feeds it the
snapshot it already holds.
"""

from __future__ import annotations

from typing import AbstractSet, Iterable, Mapping, Optional, Sequence

REFUSED_CREDITED_UNCOMMITTED = "credited-chunk-uncommitted"
REFUSED_NO_CREDITED_LANDING = "no-credited-chunk-landed"
REFUSED_CREDITED_PREFIX_ZERO_PATHS = "credited-prefix-row-zero-paths"

DOCS_CHUNK_ID = "docs"
SIZING_CHUNK_ID = "sizing"

KEPT_REVIEW_CHUNK_ID = "kept-review"

#: Chunk ids ``ask_stage`` mints that carry run records or carried hunks, not delivery.
#: terminal_commit's "run-note" scope chunk never appears in ``request.chunks`` for crediting, so it
#: is not a member.
BOOKKEEPING_CHUNK_IDS = frozenset({DOCS_CHUNK_ID, SIZING_CHUNK_ID, KEPT_REVIEW_CHUNK_ID})


def stranded_residue(
    stranded: Mapping[str, Sequence[str]], paths: Iterable[str]
) -> dict[str, list[str]]:
    """The subset of ``paths`` a stranded chunk declares, as ``{chunk id: sorted paths}``."""
    wanted = set(paths)
    out: dict[str, list[str]] = {}
    for cid, declared in stranded.items():
        hit = sorted(wanted.intersection(declared))
        if hit:
            out[cid] = hit
    return out


def uncommitted_credited(
    credited: Mapping[str, Sequence[str]],
    commit_paths: AbstractSet[str],
    deleted: AbstractSet[str],
    sibling: AbstractSet[str],
    changed: Optional[AbstractSet[str]],
) -> dict[str, list[str]]:
    """Per credited chunk, the paths that differ from HEAD yet are not in this commit.

    ``changed`` None means the snapshot was unanswerable: every declared path counts as changed.
    An empty result means the credit holds.
    """
    landing = commit_paths | deleted | sibling
    out: dict[str, list[str]] = {}
    for cid, declared in credited.items():
        missing = sorted(
            p for p in set(declared) if (changed is None or p in changed) and p not in landing
        )
        if missing:
            out[cid] = missing
    return out


def zero_path_prefix_credit(
    chunks_prefixes: Mapping[str, Sequence[str]],
    landed: Mapping[str, Sequence[str]],
    dirty: AbstractSet[str],
) -> dict[str, list[str]]:
    """Per credited chunk that declares prefixes yet landed no path, the ``dirty`` paths under a prefix.

    ``dirty`` is the caller's set of existing, non-ignored files that differ from HEAD. A prefix
    matches whole path segments. A chunk with landed paths or no prefixes is never listed.
    """
    out: dict[str, list[str]] = {}
    for cid, prefixes in chunks_prefixes.items():
        if not prefixes or landed.get(cid):
            continue
        bounds = [(p.rstrip("/"), p.rstrip("/") + "/") for p in prefixes]
        hit = sorted(f for f in dirty if any(f == p or f.startswith(under) for p, under in bounds))
        if hit:
            out[cid] = hit
    return out


def ledger_regradable(
    candidates: Iterable[str],
    blocked: AbstractSet[str],
    files: Mapping[str, AbstractSet[str]],
    reviewed: Optional[AbstractSet[str]],
) -> list[str]:
    """Candidate ids, in input order, a clean review covers (caller has already passed the ledger).

    A candidate qualifies when it is not in ``blocked`` and has a non-empty file set wholly
    inside ``reviewed``. Empty when no clean review exists.
    """
    if reviewed is None:
        return []
    out: list[str] = []
    for cid in candidates:
        if cid in blocked:
            continue
        own = files.get(cid)
        if own and set(own) <= set(reviewed):
            out.append(cid)
    return out


#: A pass's own notes and captures: writes the footprint check flags but never product.
PROCESS_OUTPUT_PREFIXES = (".coordinator-local/workflow-sidecars/", "scratch/")
_OUTSIDE_FOOTPRINT_REASON = "remnant wrote outside the footprint:"


def _remnant_pass_done(remnant: Mapping) -> bool:
    """True for a ``fixed`` pass, or a ``blocked`` one whose only block is outside-footprint writes to process outputs."""
    if remnant.get("status") == "fixed":
        return True
    paths = remnant.get("paths")
    return (
        remnant.get("status") == "blocked"
        and str(remnant.get("last_reason") or "").startswith(_OUTSIDE_FOOTPRINT_REASON)
        and isinstance(paths, list) and bool(paths)
        and all(isinstance(p, str) and p.startswith(PROCESS_OUTPUT_PREFIXES) for p in paths)
    )


def remnant_supersedes_blocked(files: AbstractSet[str], remnant: object) -> bool:
    """True when the run's ``recovery.json`` ``remnant`` record shows a verified ``fixed`` pass over ``files``.

    The pass must have nothing still open, report no write outside its own footprint, and its
    footprint (entries ending ``/`` are prefixes) must cover every one of ``files``. Such a pass
    postdates the chunk's BLOCKED report, so the report no longer bars the ledger re-grade.
    A write under ``PROCESS_OUTPUT_PREFIXES`` is the pass's own notes, not a footprint breach: a
    pass blocked only by those writes counts as fixed.
    """
    if not files or not isinstance(remnant, Mapping) or not _remnant_pass_done(remnant):
        return False
    if remnant.get("still_open"):
        return False
    stray = [p for p in remnant.get("paths") or () if not (isinstance(p, str) and p.startswith(PROCESS_OUTPUT_PREFIXES))]
    if stray:
        return False
    raw = remnant.get("footprint")
    footprint = [f for f in (raw if isinstance(raw, list) else []) if isinstance(f, str)]
    return all(
        any(p.startswith(f) if f.endswith("/") else p == f for f in footprint) for p in files
    )


def recovery_blocks_superseded(
    ids: Iterable[str], chunks: Mapping[str, object], files: Mapping[str, AbstractSet[str]], remnant: object
) -> list[str]:
    """Ids, in input order, whose ``recovery.json`` entry is ``blocked`` and whose files a later ``fixed`` remnant pass covers.

    ``chunks`` is the record's ``chunks`` map and ``files`` each chunk's declared paths. An
    ``exhausted`` or ``held`` entry is never superseded: only a ``blocked`` one, which the remnant
    pass that followed it repaired.
    """
    out: list[str] = []
    for cid in ids:
        entry = chunks.get(cid)
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == "blocked"
            and remnant_supersedes_blocked(set(files.get(cid, ())), remnant)
        ):
            out.append(cid)
    return out


def credit_regradable(
    candidates: Iterable[str], credits: Mapping[str, str], held: AbstractSet[str]
) -> dict[str, str]:
    """``{id: evidence}`` for each candidate the EM credited and no hold bars."""
    return {cid: credits[cid] for cid in candidates if cid in credits and cid not in held}


def without_withheld(regraded: Mapping[str, str], withheld_ids: Iterable[str]) -> dict[str, str]:
    """``regraded`` minus the chunks whose every path the EM withheld: a withheld row is never credited."""
    barred = set(withheld_ids)
    return {cid: why for cid, why in regraded.items() if cid not in barred}


def post_commit_only_ids(declared: Mapping[str, Sequence[str]]) -> frozenset[str]:
    """Ids of writes-empty chunks (their only act follows the commit), when a product chunk declares paths.

    ``declared`` maps every request chunk to its declared paths and prefixes. A writes-empty row
    holds nothing to strand, so it never gates the commit of a path-bearing product row; with no
    such product row the set is empty and the gate judges every chunk as before.
    """
    if not any(paths for cid, paths in declared.items() if cid not in BOOKKEEPING_CHUNK_IDS):
        return frozenset()
    return frozenset(cid for cid, paths in declared.items() if not paths)


def no_credited_landing(
    stranded_ids: AbstractSet[str],
    contributing_ids: AbstractSet[str],
    landed_ids: AbstractSet[str],
) -> bool:
    """True when something is stranded and no non-bookkeeping chunk contributes or already landed."""
    if not stranded_ids:
        return False
    return not ((set(contributing_ids) | set(landed_ids)) - BOOKKEEPING_CHUNK_IDS)


def configured_root_evidence_ids(
    declared: Mapping[str, Sequence[str]],
    product_under_root: AbstractSet[str],
    changed: Optional[AbstractSet[str]],
    landing: Optional[AbstractSet[str]] = None,
    tracked: AbstractSet[str] = frozenset(),
) -> list[str]:
    """Chunk ids, in input order, whose product is wholly under a configured out-of-tree root and whose
    tracked evidence file has landed: changed and carried in the commit (when ``landing`` is given), or
    already tracked and unchanged.

    ``declared`` maps a chunk id to its tracked paths; ``product_under_root`` holds the ids whose every
    runtime write resolved under a configured root; ``tracked`` the declared paths tracked at HEAD. A chunk
    qualifies when it declares a path whose name carries ``evidence`` and every declared path has landed.
    ``changed`` None (unanswerable change state) credits nothing.
    """
    if changed is None:
        return []

    def landed(p: str) -> bool:
        if p in changed:
            return landing is None or p in landing
        return p in tracked

    out: list[str] = []
    for cid, paths in declared.items():
        if cid not in product_under_root or not paths:
            continue
        if any("evidence" in p.lower() for p in paths) and all(landed(p) for p in paths):
            out.append(cid)
    return out
