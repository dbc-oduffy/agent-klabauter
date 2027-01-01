"""
coordinator_core.ops.ceremony.records_query — in-process records-query helper for ceremony
renderers.

Purpose: frontmatter enumerate + full-grammar ``where``/``since``-filter over every
record type ``coordinator_core.ops.records_query`` supports — the read-side foundation C8b
(``render-handoff-tracker.js`` port) and C8c (``refresh-queries.js`` roadmap-callout port)
build their table assembly on.  Unlike ``coordinator_core.ops.records_query`` (the JSON-RPC
``"records.query"`` op), this is a plain synchronous Python function called in-process by the
renderer ops — no ``register_op``, no async handler, no wire envelope.

Spec backlink: pln-rebuild-the-wsc-commit-ceremon-f7c2a0 § C8a
Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292 § T4d-g1
  (query-records.js grammar EXTEND, ``since=`` + full type-set widening)

Negative-spec:
  - Does NOT depend on, and is NOT depended on by, C6's memo-sweep
    (``fleet.archive_actioned_memos``) — the two are disjoint helpers over the same
    ``cross-repo/inbox/`` directory for different purposes (sweep mutates/archives;
    this helper only reads).
  - Does NOT register a JSON-RPC op — this is an in-process library call for C8b/C8c to
    import directly, not a wire surface reachable via ``cc_invoke``.
  - Does NOT reimplement file-collection, ``.yaml``-vs-``.md`` parsing, the
    ``where``/``since`` grammar, consumed-marker normalization, roadmap-status
    normalization, ``liveness`` injection, the synthetic
    ``handoff-ledger``/``research-claim`` record assembly, or the DR-115
    legacy-prose-queue invisibility signal — reuses
    ``coordinator_core.ops.records_query``'s ``_TYPE_TO_GLOB`` / ``_collect_files`` /
    ``_load_record`` / ``_apply_plan_filename_filter`` / ``_matches_where`` /
    ``_parse_where`` / ``_parse_since`` / ``_collect_handoff_ledger_records`` /
    ``_collect_research_claim_records`` / ``_legacy_prose_signal`` verbatim so the same
    faithful-strangle logic (ported from ``query-records.js``) does not drift into a
    second, silently-diverging copy — this module now supports every type
    ``_TYPE_TO_GLOB`` does, by construction. ``legacy_prose_signal()`` (below) is a
    thin public re-export of ``_legacy_prose_signal`` — the JSON-RPC ``records.query``
    op (``coordinator_core.ops.records_query._handler``) and this in-process seam
    therefore compute the SAME signal for the same ``(record_type, worktree_root)``
    pair by construction, not by a parity test alone (see
    ``coordinator_core/ops/ceremony/tests/test_records_query.py``'s
    ``TestLegacyProseSignalParity`` for the drift-guard regardless).
  - ``query_records`` does NOT implement ``--older-than`` — out of scope for the
    single-type renderer call sites it serves; add if a caller needs it (the same
    ``coordinator_core.ops.records_query`` helpers back it already). ``sort`` is
    supported via ``_sort_records``.
  - ``query_unattached_all`` (below) ports the ``--unattached`` multi-type union
    lens — ``coordinator_core.ops.records_query.UNATTACHED_TYPES`` /
    ``_query_unattached_all`` verbatim, same no-second-copy rationale as the rest
    of this module. ``--fleet`` remains unported — out of scope for the renderer
    call sites this helper serves; the synthetic ``lesson``/``handoff-ledger``/
    ``research-claim`` types (and ``decision``/``review``) ARE now supported, same as
    ``coordinator_core.ops.records_query``.
"""

from __future__ import annotations
import re
import sys

from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.ops.records_query import (
    _LISTING,
    _SYNTHETIC_TYPES,
    _RecordsCollectError,
    _TYPE_TO_GLOB,
    _apply_plan_filename_filter,
    _collect_files,
    _collect_handoff_ledger_records,
    _collect_research_claim_records,
    _legacy_prose_signal,
    _load_record,
    flush_record_cache,
    _matches_where,
    _parse_older_than,
    _parse_since,
    _parse_where,
    _query_unattached_all,
    _sort_records,
)


def query_records(
    record_type: str,
    worktree_root: Path,
    *,
    where: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = 0,
    sort: Optional[str] = None,
) -> list[dict]:
    """Enumerate + since/where-filter ``record_type`` records under ``worktree_root``.

    Params:
        record_type: any key of ``coordinator_core.ops.records_query._TYPE_TO_GLOB``
                     (``handoff``, ``handoff-archived``, ``plan``, ``cross-repo-memo``,
                     ``bug``, ``debt``, ``improvement``, ``tracker``, ``roadmap``,
                     ``health-status``, ``decision-guide``, ``completion``,
                     ``decision``, ``review``, ``lesson``, ``handoff-ledger``,
                     ``research-claim``).
        worktree_root: repo worktree root (already resolved by the caller).
        where: optional full-grammar expression (``=``, ``!=``, ``<``, ``>``, ``<=``,
               ``>=``, ``field in (a,b,c)``, bare-field presence) — see
               ``coordinator_core.ops.records_query._parse_where``. An unparseable
               clause raises ``SystemExit`` (fail-loud, same contract).
        since: optional ``Nd``/``Nw``/``Nm``/``YYYY-MM-DD`` — filters ``created >=
               cutoff`` (records lacking ``created`` are excluded), applied BEFORE
               ``where`` (query-records.js:1469-1493 ordering). Invalid input raises
               ``SystemExit`` (propagated from ``_parse_since``).
        limit: max records after since/where filtering. ``<= 0`` means unlimited —
               mirrors ``query-records.js``'s ``opts.limit && opts.limit > 0`` guard
               (query-records.js:1509-1511).
        sort: optional field name (``-`` prefix = descending), applied after
              filtering and before ``limit`` via ``_sort_records``.

    Returns:
        A list of ``{"path": <repo-relative str>, "frontmatter": <dict>}`` dicts.  Files
        with no parseable frontmatter block are silently skipped (mirrors
        ``query-records.js``'s default ``includeUnparseable=false`` behavior — renderers
        that need fail-loud parse-error surfacing do their own frontmatter=None handling
        on top of this helper, per C8b's active-filter spec).

    Raises:
        ValueError: unknown ``record_type``.
        SystemExit: unsupported ``where`` operator or invalid ``since`` value.
    """
    if record_type not in _TYPE_TO_GLOB:
        valid = ", ".join(sorted(_TYPE_TO_GLOB))
        raise ValueError(f"records_query: unknown type: {record_type!r}. Valid: {valid}.")

    clauses: list[dict] = []
    if where:
        clauses = _parse_where(where)

    since_cutoff = _parse_since(since)

    try:
        if record_type in _SYNTHETIC_TYPES:
            if record_type == "handoff-ledger":
                results: list[dict] = _collect_handoff_ledger_records(worktree_root)
            else:
                results = _collect_research_claim_records(worktree_root)
        else:
            candidates = _collect_files(worktree_root, record_type)

            if record_type == "plan":
                candidates = _apply_plan_filename_filter(candidates)

            results = []
            for fpath in candidates:
                rec = _load_record(fpath, worktree_root, record_type)
                if rec is not None:
                    results.append(rec)
            flush_record_cache(worktree_root)
    except _RecordsCollectError as exc:
        print(
            f"skip: query_records: _collect_files({record_type!r}) failed: {exc}",
            file=sys.stderr,
        )
        return []

    results = filter_records(results, where, since)

    if sort:
        results = _sort_records(results, sort)

    if limit > 0:
        results = results[:limit]

    return results


_DATED_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")


def newest_records(record_type: str, worktree_root: Path) -> tuple[int, Iterator[dict]]:
    """``(files listed, their records)`` of a one-record-per-file type, newest first by the
    filename's date; undated names come last.

    The iterator reads a file only when its record is asked for, so a caller that stops early
    pays for what it took, not for the corpus. Exhaust or ``close()`` it to persist the record cache."""
    try:
        files = _collect_files(worktree_root, record_type)
    except _RecordsCollectError as exc:
        print(f"skip: newest_records: _collect_files({record_type!r}) failed: {exc}", file=sys.stderr)
        files = []
    # trap: a listing entry must not outlive the load that follows it, and most of these are never loaded.
    for fpath in files:
        _LISTING.pop(fpath, None)
    files.sort(key=lambda p: (_DATED_NAME_RE.match(p.name) is not None, p.name), reverse=True)

    def load() -> Iterator[dict]:
        try:
            for fpath in files:
                rec = _load_record(fpath, worktree_root, record_type)
                if rec is not None:
                    yield rec
        finally:
            flush_record_cache(worktree_root)

    return len(files), load()


def filter_records(records: list[dict], where: Optional[str], since: Optional[str]) -> list[dict]:
    """The ``since`` then ``where`` filtering ``query_records`` applies to an
    enumerated record list, for callers that enumerate a type once and filter it
    several times. Same ``SystemExit`` contract on an unparseable argument."""
    clauses = _parse_where(where) if where else []
    since_cutoff = _parse_since(since)
    if since_cutoff:
        records = [
            r for r in records
            if r["frontmatter"].get("created")
            and str(r["frontmatter"]["created"]) >= since_cutoff
        ]
    if clauses:
        records = [r for r in records if _matches_where(r["frontmatter"], clauses)]
    return records


def legacy_prose_signal(record_type: str, worktree_root: Path) -> Optional[dict]:
    return _legacy_prose_signal(worktree_root, record_type)


def query_unattached_all(
    worktree_root: Path,
    *,
    where: Optional[str] = None,
    since: Optional[str] = None,
    older_than: Optional[str] = None,
    sort: Optional[str] = None,
    limit: int = 0,
) -> list[dict]:
    """Union ``--unattached`` records across ``coordinator_core.ops.records_query
    .UNATTACHED_TYPES`` (``bug``, ``debt``, ``improvement``, ``roadmap``,
    ``handoff``, ``plan``) — the null-initiative-FK multi-type lens.

    In-process wrapper over ``coordinator_core.ops.records_query
    ._query_unattached_all`` — same param-parsing convention as ``query_records``
    above (``where``/``since`` parsed via the shared ``_parse_where``/``_parse_since``
    helpers, raising ``SystemExit`` on unparseable input, same contract).

    Params:
        worktree_root: repo worktree root (already resolved by the caller).
        where/since/older_than: same grammar as ``query_records``, applied PER
                     TYPE before the union is assembled.
        sort/limit:  applied ONCE to the assembled union, not per type — a
                     per-type limit would truncate before the union is
                     complete and silently produce a different, wrong result
                     set (this ordering is load-bearing, see
                     ``_query_unattached_all``'s docstring).

    Returns:
        A list of ``{"path": ..., "frontmatter": ..., "_type": <source type>}``
        dicts — the ``_type`` tag lets a caller (e.g. markdown-list rendering)
        pick the right per-type display function for each record.
    """
    clauses: list[dict] = []
    if where:
        clauses = _parse_where(where)

    since_cutoff = _parse_since(since)
    older_than_cutoff = _parse_older_than(older_than) if older_than else None

    return _query_unattached_all(
        worktree_root,
        clauses=clauses,
        since_cutoff=since_cutoff,
        older_than_cutoff=older_than_cutoff,
        sort_str=sort,
        limit=limit,
    )
