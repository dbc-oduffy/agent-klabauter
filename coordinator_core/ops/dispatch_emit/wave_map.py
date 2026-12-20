"""
coordinator_core.ops.dispatch_emit.wave_map — normalized rows -> ordered waves.

Purpose: the single wave-derivation entry point for the dispatch-emit pipeline
(docs/plans/2026-08-12-emitter-turns-a-spine-into-one-workflow.md § C2). Takes
the ``EmitterRow`` list ``spine_read.read_spine`` produces and derives an
ordered list of waves — groups of rows that may dispatch in parallel — from
three constraints that are COMPUTED here, never read off the spine:

  1. Write overlap. Two rows whose declared ``writes`` sets intersect cannot
     share a wave. A row whose ``writes`` is the ``UNDECLARED`` sentinel
     (spine_read.py's AC2 distinction) cannot share a wave with ANY other
     row, including another UNDECLARED row — undeclared means unknown, not
     empty, so no overlap claim can be proven false. Overlap is
     path-containment-aware in both directions (a directory write and a
     write to a file inside it are the same surface), not exact string
     equality.
  2. Dependency. A ``depends_on`` edge forces its target row into a strictly
     later wave than its predecessor. Both declarable gate kinds
     (``output-consumption-runtime``, ``epistemic-premise``) order
     identically here — the kind is carried through onto the emitted row for
     the downstream brief-writer (C4), but never used to relax ordering.
  3. Read-after-write. A row's declared ``reads:`` intersecting another
     row's declared ``writes:`` (a real list, not UNDECLARED) forces the
     writer into a strictly earlier wave than the reader — this is what
     stops modules that import each other from landing in one parallel
     wave when write-overlap alone sees disjoint files (the plan's own
     spine is the reproducing case: spine_read.py, wave_map.py, pathspec.py
     and emit.py write disjoint files but each imports the previous one).

## Declared-beats-derived (break-class fix, 2026-08-20)

The two edge sources are not co-equal in authority. A ``depends_on`` edge is
an explicit authoring statement of order; a read-after-write edge is
INFERRED from path sets. When they disagree — the pair carries a declared
edge one way and a derived edge the other — the derived edge is DROPPED and
a ``logging.warning`` names the drop. Only cycles that survive that
resolution raise: a genuinely circular ``depends_on`` set is still an
authoring bug worth refusing on.

The reproducing case (example-retrieval-repo-em cross-repo memo, 2026-08-20) is a spike
row that reads a file AT HEAD to reach a verdict, and a later row that
implements the verdict into that same file and gates ``epistemic-premise``
on the spike. Both legs are correct authoring; unioning them refused a
correctly-filled spine. The derived rule exists to stop two WRITERS that
import each other co-scheduling (point 3 above) — it has no standing to
overturn an author who already said which way round the order goes.

Note what this does NOT do: it does not exempt a row from derived edges
because its ``writes`` are disjoint from every other row's. The engine
cannot tell a reference-read at HEAD from a read that wants the writer's
output, and a reader with disjoint writes can legitimately need either. The
author distinguishes them by declaring the edge — which this resolution now
honours.

A cycle in the combined depends_on + read-after-write predecessor graph
(including a self-edge) is detected and raises ``WaveCycleError`` fail-loud,
naming the cycle's members and EACH LEG'S PROVENANCE (declared vs derived,
and for a derived leg the colliding path) — it is never silently ordered or hung on. This
check runs against the FULL predecessor graph, before the epistemic-premise
holdout below removes any row, so a cycle made up entirely of held-out rows
is still caught rather than reported as two indistinguishable ordinary
holds (see § Epistemic-premise holdout).

## Epistemic-premise holdout (break-class fix, 2026-08-19)

A row gated ``epistemic-premise`` on a predecessor (plan-tasks.schema.json's
``gate_kind`` enum: the predecessor "decides whether this row should exist
at all... there is no interface to pin and nothing to author against until
its verdict lands") whose ``writes`` is UNDECLARED cannot be placed in ANY
wave without either sinking the whole emit (``pathspec.commit_pathspec``'s
``NoWritesDeclaredError`` when it lands alone) or fabricating a surface it
does not have. ``build_waves`` HOLDS such a row OUT of this pass's wave
graph entirely, transitively (a row that itself depends on a held row
cannot run against a predecessor that did not run), and reports every held
row by id via ``logging.warning`` before deriving waves from what remains.

## BLOCKED-predecessor holdout (2026-09-26, IBMFR-R01)

A depends_on edge gated ``output-consumption-runtime`` OR ``epistemic-premise``
whose target chunk is absent from this pass's row set — because that
predecessor's disposition or run state is BLOCKED, however that absence
reached this pure function — withholds the dependent row, together with its
transitive dependents, exactly like the epistemic-premise holdout below:
see ``_blocked_predecessor_gates`` / ``_compute_held_out`` route 2. Without
this, ``_predecessors``'s ``chunk in row_ids`` guard silently drops the
edge (nothing present to order against) and the dependent schedules as if
unblocked — the bug this holdout closes. This module has no channel of its
own for a BLOCKED *run-time* verdict beyond a predecessor's simple absence
from ``rows``; a dedicated runtime-BLOCKED signal, if one is needed beyond
that, is emit.py's to carry in (tracked as a follow-up edge onto R22, not
done here).

This is a scheduling decision, not a disposition mutation — a held row
carries no changed ``disposition``/``deferred``/``writes``/anything; it
simply does not appear in this call's wave output, and re-appears once a
later ``read_spine`` call sees its epistemic predecessor's verdict resolve
the gate (either the row's ``writes`` becomes declared, or the
``depends_on`` edge/row is edited away in the plan body).

The predicate is exactly two-part and BOTH parts are required:
  (a) the row carries a ``depends_on`` edge with
      ``gate_kind == "epistemic-premise"``, and
  (b) the row's own ``writes`` is the UNDECLARED sentinel (identity check,
      never truthiness — see AC2 above). ``writes: []`` is a POSITIVE
      empty declaration, not UNDECLARED, and does not hold the row out.
A row satisfying only one half keeps its current (unheld) behaviour
exactly — including a row that itself gates ``epistemic-premise`` on a
predecessor but declares real writes, which stays live and orders no
differently than an ``output-consumption-runtime`` gate would.

This module is a pure function: same rows in, same wave order out, no I/O,
no mutation of its inputs.

## DAG emission (2026-09-27, C3)

``build_waves`` validates and reports; ``build_dag`` is what the emitter
schedules from. ``dag_from_waves(waves)`` re-expresses an already-validated
wave list as ``DagPlan`` — waves flattened into one topological order, each
row's ``after`` naming exactly the row ids its own promise must await
(declared/derived ordering edges plus a write-overlap edge back to any
earlier-wave row) — and ``build_dag(rows)`` composes it with ``build_waves``.
Neither function re-validates: a cycle, holdout or overlap-collapse already
happened in ``build_waves``; ``dag_from_waves`` only re-derives edges over
rows ``build_waves`` already placed.

Negative-spec:
  - Does NOT re-derive the UNDECLARED-vs-empty distinction; it trusts
    ``spine_read``'s sentinel via identity check.
  - Does NOT reuse the retired ``fan_out_integrator`` op's overlap helper as-is —
    that helper validated a caller-supplied partition (raises on overlap);
    this module DERIVES a partition from scratch, which is a different
    problem shape. Its exact-string-equality comparison is also insufficient
    here (see point 1 above) and is not carried over.
  - Does NOT special-case ``gate_kind`` beyond carrying it through and the
    one named epistemic-premise holdout above — every other gate kind
    orders identically (see module docstring above).
  - Does NOT stamp any disposition or write to the plan file for a held
    row — see § Epistemic-premise holdout above.
"""

from __future__ import annotations

import functools
import logging
import posixpath
from typing import Mapping, NamedTuple, Optional, Sequence

from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED, EmitterRow

_logger = logging.getLogger(__name__)

_EPISTEMIC_PREMISE = "epistemic-premise"


class WaveRow(NamedTuple):

    id: str
    title: str
    surface: str
    writes: object
    reads: list
    depends_on: list
    agent_type: Optional[str] = None
    agent_model: Optional[str] = None
    effort: Optional[str] = None
    body: str = ""
    writes_under: tuple = ()
    scratch_outputs: tuple = ()
    artifact_outputs: tuple = ()
    runtime_writes: tuple = ()
    verification_runs: Optional[bool] = None
    change_kind: Optional[str] = None
    appends: tuple = ()
    memo_send: Optional[Mapping] = None
    stage_role: Optional[str] = None
    acceptance: str = ""


class WaveCycleError(ValueError):
    pass


class SelfConsumingChunkError(WaveCycleError):
    """A chunk reads a path that a LATER-wave chunk writes, so the derived edge points forward.

    Typically the chunk lists a path in both its own writes and reads.
    """

    def __init__(self, chunk: str, later_chunk: str, paths: list[str]) -> None:
        self.chunk = chunk
        self.later_chunk = later_chunk
        self.paths = paths
        if paths:
            shown = ", ".join(paths)
            message = (
                f"chunk {chunk} consumes {shown} which it also writes, and later chunk "
                f"{later_chunk} writes it too: remove {shown} from {chunk}'s reads or "
                f"declare an ordering between {chunk} and {later_chunk}"
            )
        else:
            message = (
                f"chunk {chunk} must run after later chunk {later_chunk} (no shared "
                f"read/write path resolved): declare an ordering between "
                f"{chunk} and {later_chunk}"
            )
        super().__init__(message)


def _forward_edge_paths(reader: EmitterRow, writer: EmitterRow) -> list[str]:
    """Paths ``reader`` reads that ``writer`` writes (exact match, normalized)."""
    if writer.writes is UNDECLARED or not isinstance(writer.writes, list):
        return []
    written = {_normalize_path(p) for p in writer.writes}
    return [p for p in reader.reads if _normalize_path(p) in written]


class DagNode(NamedTuple):
    """One scheduled row plus the row ids its own promise must await.

    ``after`` unions two edge sources: ``_predecessors``'s real ordering
    edges (declared depends_on, plus surviving read-after-write) over the
    full flattened row set, and a write-overlap edge back to any row in an
    EARLIER wave whose ``writes`` collide with this row's (``_writes_overlap``)
    — the wave-placement algorithm already keeps overlapping writers apart by
    wave index; this is that separation re-expressed as an explicit DAG edge
    so the emitter can serialize it without reading wave index at all.
    Ordered to match ``nodes``' flattened (topological) order, never id
    sort order or insertion order into the set.
    """

    row: WaveRow
    after: tuple


class DagPlan(NamedTuple):
    """The DAG form ``build_dag``/``dag_from_waves`` schedule from.

    ``nodes`` is the waves flattened into one topological order (unchanged
    from ``build_waves``'s own within-wave and across-wave ordering).
    ``waves`` is passed through unchanged — ``build_waves`` stays the
    validator and reporter (cycles, epistemic and BLOCKED-predecessor
    holdout, overlap); this is what the emitter schedules from.
    """

    nodes: tuple
    waves: list
    max_concurrent_rows: int
    critical_path_rows: int


@functools.lru_cache(maxsize=None)
def _normalize_path(path: str) -> str:
    return posixpath.normpath(path).lower()


def _is_ancestor(anc: str, path: str) -> bool:
    """Strict ancestor test on normalized paths (``.`` roots every relative path)."""
    if anc == ".":
        return path != "." and not path.startswith("/")
    return path.startswith(anc if anc.endswith("/") else anc + "/")


def _paths_overlap(a: str, b: str) -> bool:
    path_a, path_b = _normalize_path(a), _normalize_path(b)
    return path_a == path_b or _is_ancestor(path_a, path_b) or _is_ancestor(path_b, path_a)


def _writes_overlap(a: EmitterRow, b: EmitterRow) -> bool:
    """True if ``a`` and ``b`` cannot share a wave on write-overlap grounds.

    Either side UNDECLARED forces separation (AC2): undeclared is unknown,
    not empty, so it cannot be proven disjoint from anything, including
    another UNDECLARED row.

    A ``writes_under:`` prefix counts as a declared write here. Because
    ``_paths_overlap`` is ancestor-aware, two rows under one prefix, or a
    prefix and a file beneath it, cannot share a wave.
    """
    if a.writes is UNDECLARED or b.writes is UNDECLARED:
        return True
    a_paths, a_above = _overlap_profile((*a.writes, *a.writes_under))
    b_paths, b_above = _overlap_profile((*b.writes, *b.writes_under))
    return not (
        a_paths.isdisjoint(b_paths)
        and a_paths.isdisjoint(b_above)
        and a_above.isdisjoint(b_paths)
    )


@functools.lru_cache(maxsize=16384)
def _overlap_profile(paths: tuple) -> tuple[frozenset, frozenset]:
    """The normalized ``paths`` and every strict ancestor of them, so two rows'
    overlap is set intersection (equal path, or one a strict ancestor of the
    other: the ``_paths_overlap`` relation) rather than an all-pairs scan."""
    normalized = {_normalize_path(p) for p in paths}
    above: set[str] = set()
    for path in normalized:
        if path.startswith("/"):
            above.add("/")
        elif path != ".":
            above.add(".")
        parent = posixpath.dirname(path)
        while parent and parent != path:
            above.add(parent)
            path, parent = parent, posixpath.dirname(parent)
    return frozenset(normalized), frozenset(above)


class _WaveWrites:
    """One wave's write profile: ``collides(row)`` is True exactly when
    ``_writes_overlap(row, placed)`` holds for some placed row, answered by
    set intersection against the wave's union rather than a scan of its rows."""

    __slots__ = ("paths", "above", "undeclared", "size")

    def __init__(self) -> None:
        self.paths: set[str] = set()
        self.above: set[str] = set()
        self.undeclared = False
        self.size = 0

    def collides(self, row) -> bool:
        if not self.size:
            return False
        if row.writes is UNDECLARED or self.undeclared:
            return True
        paths, above = _overlap_profile((*row.writes, *row.writes_under))
        return not (
            self.paths.isdisjoint(paths)
            and self.paths.isdisjoint(above)
            and self.above.isdisjoint(paths)
        )

    def add(self, row) -> None:
        self.size += 1
        if row.writes is UNDECLARED:
            self.undeclared = True
            return
        paths, above = _overlap_profile((*row.writes, *row.writes_under))
        self.paths |= paths
        self.above |= above


class _EarlierWrites:
    """Inverted index over the waves placed before a row's own: the ids of the
    rows whose writes overlap it, in time proportional to the hits."""

    def __init__(self, waves) -> None:
        self._waves = waves
        self._by_path: dict[str, list[str]] = {}
        self._by_ancestor: dict[str, list[str]] = {}
        self._all: list[str] = []
        self._undeclared: list[str] = []
        self._indexed = 0

    def overlapping_ids(self, row, own_wave: int) -> set[str]:
        while self._indexed < own_wave:
            for other in self._waves[self._indexed]:
                self._all.append(other.id)
                if other.writes is UNDECLARED:
                    self._undeclared.append(other.id)
                    continue
                paths, above = _overlap_profile((*other.writes, *other.writes_under))
                for path in paths:
                    self._by_path.setdefault(path, []).append(other.id)
                for ancestor in above:
                    self._by_ancestor.setdefault(ancestor, []).append(other.id)
            self._indexed += 1
        if row.writes is UNDECLARED:
            return set(self._all)
        hits = set(self._undeclared)
        paths, above = _overlap_profile((*row.writes, *row.writes_under))
        for path in paths:
            hits.update(self._by_path.get(path, ()))
            hits.update(self._by_ancestor.get(path, ()))
        for ancestor in above:
            hits.update(self._by_path.get(ancestor, ()))
        return hits


def _declared_closure(declared: dict[str, set[str]]) -> dict[str, set[str]]:
    """Transitive closure of the declared predecessor graph.

    ``declared[x]`` is ``x``'s direct declared predecessors (the rows its
    own ``depends_on`` edges name). This returns, for every row, the full
    set of rows the declared graph places before it at ANY depth — direct
    predecessors plus their predecessors, recursively — so a caller can ask
    "does the author's own depends_on graph already order A before B" for a
    multi-hop chain, not just an immediate pair.

    Computed ONCE per ``_predecessors`` call (memoized per node below), not
    per candidate pair — this function is already part of an O(rows^2)
    caller, and a per-pair graph walk would make the whole thing O(rows^3)
    (see § Declared-beats-derived, transitive widening, in the module
    docstring).

    Built over DECLARED edges only — never mixes in derived read-after-write
    edges, which would let a derived edge justify suppressing another
    derived edge (circular, and can silently drop a real ordering).

    Cycle-safe: a node currently being expanded is skipped rather than
    re-entered, so a declared cycle (refused later by ``_detect_cycle``)
    cannot recurse forever here.
    """
    closure: dict[str, set[str]] = {}

    def expand(node: str, in_progress: set[str]) -> set[str]:
        if node in closure:
            return closure[node]
        if node in in_progress:
            return set()
        in_progress.add(node)
        result: set[str] = set()
        for pred in declared.get(node, ()):
            result.add(pred)
            result |= expand(pred, in_progress)
        in_progress.discard(node)
        closure[node] = result
        return result

    for node in declared:
        expand(node, set())
    return closure


def _append_only_paths(rows: list[EmitterRow]) -> set[str]:
    """Normalized exact paths every writer in ``rows`` lists under ``appends:``.

    A read of such a path never orders: appending rows commute, so the reader
    sees the hub file's head either way. One in-place writer (or a
    ``writes_under`` prefix covering the path) makes it an ordinary write.
    """
    appended: set[str] = set()
    in_place: set[str] = set()
    prefixes: list[str] = []
    for row in rows:
        if row.writes is UNDECLARED or not isinstance(row.writes, list):
            continue
        declared = {_normalize_path(p) for p in getattr(row, "appends", ()) or ()}
        for path in row.writes:
            norm = _normalize_path(path)
            (appended if norm in declared else in_place).add(norm)
        prefixes.extend(_normalize_path(p) for p in row.writes_under)
    return {
        path
        for path in appended - in_place
        if not any(path == pre or _is_ancestor(pre, path) for pre in prefixes)
    }


def _cyclic_derived_edges(
    preds: dict[str, set[str]], derived: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The ``derived`` (row, predecessor) edges lying on some cycle of ``preds``.

    An edge is on a cycle exactly when both endpoints share a strongly
    connected component (Tarjan, iterative: a spine can run to ~1000 rows).
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    comp: dict[str, int] = {}
    counter = 0
    for root in preds:
        if root in index:
            continue
        work = [(root, iter(sorted(preds[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, it = work[-1]
            advanced = False
            for succ in it:
                if succ not in preds:
                    continue
                if succ not in index:
                    index[succ] = low[succ] = counter
                    counter += 1
                    stack.append(succ)
                    on_stack.add(succ)
                    work.append((succ, iter(sorted(preds[succ]))))
                    advanced = True
                    break
                if succ in on_stack:
                    low[node] = min(low[node], index[succ])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp[member] = node
                    if member == node:
                        break
    return {
        (reader, writer)
        for reader, writer in derived
        if reader == writer or comp.get(reader) == comp.get(writer)
    }


def _order_pairs(
    order: Sequence[str], row_ids: set[str]
) -> list[tuple[str, str]]:
    """``(earlier, later)`` for each consecutive pair of ``order`` once ids
    absent from ``row_ids`` (and repeats) are dropped, so a held-out or
    unknown id never breaks the chain around it."""
    present = [rid for rid in dict.fromkeys(order) if rid in row_ids]
    return list(zip(present, present[1:]))


def _predecessors(
    rows: list[EmitterRow],
    provenance: dict[tuple[str, str], str] | None = None,
    order: Sequence[str] = (),
) -> dict[str, set[str]]:
    """Row id -> set of row ids that must land in a strictly earlier wave.

    Combines three edge sources: declared ``depends_on`` edges, declared
    ``order`` edges (the durable ``order_rows``: each consecutive pair of
    ids present in ``rows`` lands earlier-before-later, labelled
    ``declared: order_rows``), and
    read-after-write edges (a row's ``reads`` intersecting another row's
    declared ``writes``). Both are COMPUTED here, never hand-declared.

    Declared outranks derived (§ Declared-beats-derived in the module
    docstring): a derived read-after-write edge is DROPPED, with a
    ``logging.warning``, when the pair is already ordered the other way by
    the declared graph — directly OR transitively through one or more
    intermediate rows (``_declared_closure`` above). Direct declaration is
    the depth-1 case of that and stays covered exactly as before.

    ``provenance``, when supplied, is filled in place with
    ``(row_id, predecessor_id) -> label`` for every edge kept, so a caller
    can name each leg's origin (``_detect_cycle``'s message). A declared
    label wins over a derived one for a pair edged both ways round the same
    direction — the author's statement is the one worth reporting.
    """
    row_ids = {row.id for row in rows}
    preds: dict[str, set[str]] = {row.id: set() for row in rows}
    declared: dict[str, set[str]] = {row.id: set() for row in rows}
    append_only = _append_only_paths(rows)
    derived_edges: set[tuple[str, str]] = set()

    for row in rows:
        for edge in row.depends_on:
            chunk = edge.get("chunk") if isinstance(edge, dict) else None
            if chunk in row_ids:
                preds[row.id].add(chunk)
                declared[row.id].add(chunk)
                if provenance is not None:
                    gate_kind = (
                        edge.get("gate_kind") if isinstance(edge, dict) else None
                    ) or "unspecified"
                    provenance[(row.id, chunk)] = (
                        f"declared: depends_on, gate_kind={gate_kind}"
                    )

    for earlier_id, later_id in _order_pairs(order, row_ids):
        preds[later_id].add(earlier_id)
        declared[later_id].add(earlier_id)
        if provenance is not None:
            provenance.setdefault(
                (later_id, earlier_id), "declared: order_rows"
            )

    declared_closure = _declared_closure(declared)

    readers_at: dict[str, set[int]] = {}
    readers_below: dict[str, set[int]] = {}
    for position, reader in enumerate(rows):
        for read_path in reader.reads:
            normalized, above = _overlap_profile((read_path,))
            for path in normalized:
                readers_at.setdefault(path, set()).add(position)
            for ancestor in above:
                readers_below.setdefault(ancestor, set()).add(position)

    for writer in rows:
        if writer.writes is UNDECLARED or not isinstance(writer.writes, list):
            continue
        write_paths = {_normalize_path(path): path for path in writer.writes}
        write_prefixes = {
            _normalize_path(prefix): prefix for prefix in writer.writes_under
        }
        candidates: set[int] = set()
        for path in write_paths:
            candidates |= readers_at.get(path, set())
        for prefix in write_prefixes:
            candidates |= readers_at.get(prefix, set())
            candidates |= readers_below.get(prefix, set())
            for ancestor in _overlap_profile((prefix,))[1]:
                candidates |= readers_at.get(ancestor, set())
        for position in sorted(candidates):
            reader = rows[position]
            if reader.id == writer.id:
                continue
            collisions = []
            for read_path in reader.reads:
                normalized = _normalize_path(read_path)
                if normalized in append_only:
                    continue
                if normalized in write_paths:
                    collisions.append((read_path, write_paths[normalized]))
                    continue
                under = next(
                    (
                        prefix
                        for norm_prefix, prefix in write_prefixes.items()
                        if norm_prefix == normalized
                        or _is_ancestor(norm_prefix, normalized)
                        or _is_ancestor(normalized, norm_prefix)
                    ),
                    None,
                )
                if under is not None:
                    collisions.append((read_path, under))
            if not collisions:
                continue
            if reader.id in declared_closure[writer.id]:
                read_path, write_path = collisions[0]
                if provenance is not None:
                    direct = reader.id in declared[writer.id]
                    relation = (
                        "declares depends_on"
                        if direct
                        else "transitively orders (via depends_on)"
                    )
                    _logger.warning(
                        "wave_map: dropped derived edge %s -> %s (%s reads %s, "
                        "written by %s); %s %s %s and a declared edge outranks "
                        "a derived one",
                        reader.id,
                        writer.id,
                        reader.id,
                        read_path,
                        writer.id,
                        writer.id,
                        relation,
                        reader.id,
                    )
                continue
            preds[reader.id].add(writer.id)
            if writer.id not in declared[reader.id]:
                derived_edges.add((reader.id, writer.id))
            if provenance is not None and (reader.id, writer.id) not in provenance:
                read_path, write_path = collisions[0]
                provenance[(reader.id, writer.id)] = (
                    f"derived: {reader.id} reads {read_path}, "
                    f"written by {writer.id}"
                )

    for reader_id, writer_id in sorted(_cyclic_derived_edges(preds, derived_edges)):
        preds[reader_id].discard(writer_id)
        if provenance is not None:
            provenance.pop((reader_id, writer_id), None)
            _logger.warning(
                "wave_map: dropped derived edge %s -> %s (%s reads a path "
                "written by %s); a cycle passes through it and a derived "
                "edge never creates one",
                reader_id,
                writer_id,
                reader_id,
                writer_id,
            )

    return preds


def _epistemic_premise_predecessors(row: EmitterRow) -> list[str]:
    return [
        edge.get("chunk")
        for edge in row.depends_on
        if isinstance(edge, dict) and edge.get("gate_kind") == _EPISTEMIC_PREMISE
    ]


_RUNTIME_ORDER_GATE_KINDS = frozenset({"output-consumption-runtime", _EPISTEMIC_PREMISE})


def _blocked_predecessor_gates(
    row: EmitterRow, row_ids: set[str]
) -> list[tuple[str, str]]:
    """``(chunk, gate_kind)`` pairs for this row's ``depends_on`` edges that
    name ``output-consumption-runtime`` or ``epistemic-premise`` and target a
    chunk absent from ``row_ids`` — this pass's dispatchable-row set.

    A predecessor can be absent from ``rows`` for any reason ``read_spine``
    excludes a row (closed disposition, ``deferred: true``, an uncleared
    execution gate, ...), or because a caller-supplied BLOCKED run-time
    verdict withheld it upstream — from this pure function's vantage every
    one of those reads identically as "the predecessor did not make it into
    this pass", which is exactly the row-body's "disposition or run state is
    BLOCKED" signal. ``_predecessors``'s ``chunk in row_ids`` guard silently
    DROPS such an edge (nothing to order against); this helper is what turns
    that drop into a hold instead of a silent, unblocked schedule — a
    depends_on gate onto a missing/BLOCKED predecessor must withhold the
    dependent, never wave it through because the predecessor happens not to
    be here to object.

    Every other ``gate_kind`` (or an edge with none declared) orders no
    differently than before this row existed — only these two runtime-order
    kinds carry this hold; see module docstring point 2.
    """
    return [
        (edge.get("chunk"), edge.get("gate_kind"))
        for edge in row.depends_on
        if isinstance(edge, dict)
        and edge.get("gate_kind") in _RUNTIME_ORDER_GATE_KINDS
        and edge.get("chunk") not in row_ids
    ]


def _compute_held_out(
    rows: list[EmitterRow], preds: dict[str, set[str]]
) -> dict[str, str]:
    """Row id -> human-readable hold reason, for every row this pass excludes
    from the wave graph (§ Epistemic-premise holdout in the module
    docstring).

    Three membership routes, all computed here rather than trusted from a
    caller:

      1. Direct (epistemic-premise, undeclared writes) — the row carries an
         ``epistemic-premise`` depends_on edge AND its own ``writes`` is
         UNDECLARED (both halves required; see module docstring predicate).
      2. Direct (BLOCKED predecessor) — the row carries a depends_on edge
         gated ``output-consumption-runtime`` or ``epistemic-premise`` whose
         target chunk is absent from this pass's row set (see
         ``_blocked_predecessor_gates``) — the predecessor is BLOCKED (by
         disposition or run state), so the edge's ordering cannot be
         honoured and the dependent is withheld rather than let through.
      3. Transitive — the row (transitively, via ``preds``, which already
         combines depends_on and read-after-write edges) depends on a row
         already held for any of the above reasons. A row cannot run against
         a predecessor that did not run.

    ``preds`` must be derived from the FULL ``rows`` list (before any
    holdout filtering) — the transitive walk needs every edge, including
    ones pointing at rows route 1 or 2 is about to hold.
    """
    row_ids = {row.id for row in rows}
    reasons: dict[str, str] = {}
    for row in rows:
        gates = _epistemic_premise_predecessors(row)
        if gates and row.writes is UNDECLARED:
            reasons[row.id] = (
                "epistemic-premise gate on "
                + ", ".join(gates)
                + ", surface not yet declared"
            )

    for row in rows:
        if row.id in reasons:
            continue
        blocked_gates = _blocked_predecessor_gates(row, row_ids)
        if blocked_gates:
            names = ", ".join(
                f"{chunk} (gate_kind={gate_kind})" for chunk, gate_kind in blocked_gates
            )
            reasons[row.id] = (
                "depends_on predecessor BLOCKED (not present in this pass): "
                + names
            )

    changed = True
    while changed:
        changed = False
        for row in rows:
            if row.id in reasons:
                continue
            blockers = sorted(preds[row.id] & reasons.keys())
            if blockers:
                reasons[row.id] = "depends on held row(s) " + ", ".join(blockers)
                changed = True

    return reasons


def held_out_row_ids(rows: list[EmitterRow]) -> frozenset[str]:
    """Ids `build_waves` would hold out of the wave graph for these rows (silent)."""
    return frozenset(_compute_held_out(rows, _predecessors(rows)))


def transitive_dependents(rows: list[EmitterRow], seeds: set[str]) -> dict[str, list[str]]:
    """Row id -> the held ids it directly depends on, for every row that
    (transitively, over declared and read-after-write edges) depends on a
    row in ``seeds``. ``seeds`` themselves are not keys."""
    preds = _predecessors(rows)
    held = set(seeds)
    out: dict[str, list[str]] = {}
    changed = True
    while changed:
        changed = False
        for row in rows:
            if row.id in held:
                continue
            blockers = sorted(preds[row.id] & held)
            if blockers:
                out[row.id] = blockers
                held.add(row.id)
                changed = True
    return out


def _report_held_out(held: dict[str, str]) -> None:
    for row_id in sorted(held):
        _logger.warning(
            "wave_map: held %s out of this pass's wave graph (%s)",
            row_id,
            held[row_id],
        )


def _cycle_message(
    members: list[str], provenance: dict[tuple[str, str], str] | None
) -> str:
    head = "cycle detected among rows: " + " -> ".join(members)
    if not provenance:
        return head
    lines = [head, "  each hop reads 'must land in a later wave than':"]
    for node, pred in zip(members, members[1:]):
        origin = provenance.get((node, pred), "provenance unavailable")
        lines.append(f"    {node} -> {pred}  ({origin})")
    return "\n".join(lines)


def _detect_cycle(
    preds: dict[str, set[str]],
    provenance: dict[tuple[str, str], str] | None = None,
) -> None:
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node: WHITE for node in preds}
    path: list[str] = []

    def visit(node: str) -> None:
        color[node] = GRAY
        path.append(node)
        # sorted(): preds[node] is a set, and Python's set iteration order
        # for str elements depends on per-process hash randomization
        # (PYTHONHASHSEED) — without a deterministic visit order, WHICH
        # predecessor is visited first (and so which cycle path/member
        # ordering ends up in the raised message) could vary run to run,
        # even though whether a cycle exists is itself deterministic.
        for pred in sorted(preds[node]):
            if pred == node:
                raise WaveCycleError(
                    _cycle_message([node, node], provenance)
                    if provenance
                    else f"cycle detected: row {node!r} depends on itself"
                )
            if color.get(pred) == GRAY:
                start = path.index(pred)
                members = path[start:] + [pred]
                raise WaveCycleError(_cycle_message(members, provenance))
            if color.get(pred) == WHITE:
                visit(pred)
        path.pop()
        color[node] = BLACK

    for node in list(preds):
        if color[node] == WHITE:
            visit(node)


def _topological_order(rows: list[EmitterRow], preds: dict[str, set[str]]) -> list[EmitterRow]:
    placed_ids: set[str] = set()
    ordered: list[EmitterRow] = []
    pending = list(rows)

    while pending:
        for row in pending:
            if preds[row.id] <= placed_ids:
                ordered.append(row)
                placed_ids.add(row.id)
                pending.remove(row)
                break
        else:  # pragma: no cover - _detect_cycle already rules this out
            raise WaveCycleError(
                "cycle detected among rows: " + ", ".join(row.id for row in pending)
            )

    return ordered


def _blocked_rows_last(
    rows: list[EmitterRow], preds: dict[str, set[str]]
) -> list[EmitterRow]:
    """``rows`` with every ``blocked_on`` row no other row needs moved to the end.

    A blocked row placed first becomes the ``after`` predecessor of every
    write-overlapping sibling (``dag_from_waves``), and it never lands in-run.
    Placed last it takes the edges to its siblings instead. A blocked row that
    some non-blocked row transitively depends on (declared or read-after-write)
    keeps its place: those edges are real.
    """
    needed: set[str] = set()
    stack = [row.id for row in rows if not row.blocked_on]
    while stack:
        for pred in preds[stack.pop()]:
            if pred not in needed:
                needed.add(pred)
                stack.append(pred)
    deferred = {row.id for row in rows if row.blocked_on and row.id not in needed}
    if not deferred:
        return rows
    return [r for r in rows if r.id not in deferred] + [
        r for r in rows if r.id in deferred
    ]


def _prioritized(
    rows: list[EmitterRow], preds: dict[str, set[str]], priority: Sequence[str]
) -> list[EmitterRow]:
    """``rows`` stable-reordered so each priority id (given order) and its
    transitive predecessors come first; the rest keep input order. Ids absent
    from ``rows`` are skipped. ``_topological_order`` takes the first ready row
    in this order, so every edge still holds."""
    by_id = {row.id: row for row in rows}
    front: dict[str, None] = {}
    for pid in priority:
        if pid not in by_id:
            continue
        needed = {pid}
        stack = [pid]
        while stack:
            for pred in preds.get(stack.pop(), ()):
                if pred not in needed:
                    needed.add(pred)
                    stack.append(pred)
        for row in rows:
            if row.id in needed:
                front.setdefault(row.id)
    if not front:
        return rows
    return [by_id[rid] for rid in front] + [r for r in rows if r.id not in front]


def priority_report(
    rows: list[EmitterRow], priority: Sequence[str]
) -> tuple[list[str], list[dict]]:
    """``(applied, unhonoured)`` for a ``build_waves`` priority list.

    ``applied`` is the priority ids (deduplicated, given order) that
    ``build_waves`` schedules; ``unhonoured`` is ``[{id, reason}]`` for each id
    absent from ``rows`` or held out of the wave graph.
    """
    present = {row.id for row in rows}
    held = _compute_held_out(rows, _predecessors(rows)) if rows else {}
    applied: list[str] = []
    unhonoured: list[dict] = []
    seen: set[str] = set()
    for pid in priority:
        if pid in seen:
            continue
        seen.add(pid)
        if pid not in present:
            unhonoured.append(
                {"id": pid, "reason": "not in this pass's row set"}
            )
        elif pid in held:
            unhonoured.append({"id": pid, "reason": f"held out: {held[pid]}"})
        else:
            applied.append(pid)
    return applied, unhonoured


def build_waves(
    rows: list[EmitterRow], priority: Sequence[str] = ()
) -> list[list[WaveRow]]:
    provenance: dict[tuple[str, str], str] = {}
    full_preds = _predecessors(rows, provenance)
    _detect_cycle(full_preds, provenance)
    held = _compute_held_out(rows, full_preds)
    if held:
        _report_held_out(held)
    rows = [row for row in rows if row.id not in held]

    preds = _predecessors(rows, order=priority)
    if priority:
        try:
            _detect_cycle(preds)
        except WaveCycleError:
            order_provenance: dict[tuple[str, str], str] = {}
            _detect_cycle(
                _predecessors(rows, order_provenance, order=priority),
                order_provenance,
            )
            raise
    ordered_rows = _blocked_rows_last(rows, preds)
    if priority:
        ordered_rows = _prioritized(ordered_rows, preds, priority)
    order = _topological_order(ordered_rows, preds)

    wave_of: dict[str, int] = {}
    waves: list[list[EmitterRow]] = []
    wave_index: list[_WaveWrites] = []

    for row in order:
        min_wave = 0
        for pred_id in preds[row.id]:
            predecessor_wave = wave_of.get(pred_id)
            if predecessor_wave is not None:
                min_wave = max(min_wave, predecessor_wave + 1)

        candidate = min_wave
        while True:
            if candidate >= len(waves):
                waves.append([])
            if candidate >= len(wave_index):
                wave_index.append(_WaveWrites())
            if not wave_index[candidate].collides(row):
                waves[candidate].append(row)
                wave_index[candidate].add(row)
                wave_of[row.id] = candidate
                break
            candidate += 1

    return [
        [
            WaveRow(
                id=row.id,
                title=row.title,
                surface=row.surface,
                writes=row.writes,
                writes_under=row.writes_under,
                scratch_outputs=row.scratch_outputs,
                artifact_outputs=row.artifact_outputs,
                runtime_writes=getattr(row, "runtime_writes", ()),
                reads=row.reads,
                depends_on=row.depends_on,
                agent_type=row.agent_type,
                agent_model=row.agent_model,
                effort=row.effort,
                body=row.body,
                verification_runs=getattr(row, "verification_runs", None),
                change_kind=row.change_kind,
                appends=getattr(row, "appends", ()),
                memo_send=getattr(row, "memo_send", None),
                stage_role=getattr(row, "stage_role", None),
                acceptance=getattr(row, "acceptance", ""),
            )
            for row in wave
        ]
        for wave in waves
        if wave
    ]


def cap_waves(waves: list[list[WaveRow]], cap: int) -> list[list[WaveRow]]:
    """Split any wave wider than ``cap`` into consecutive sub-waves of at most ``cap`` rows.

    Pure and order-preserving: predecessors stay in strictly earlier waves,
    so no ordering or write-overlap invariant changes. Spawns nothing.
    """
    size = max(1, cap)
    return [wave[i : i + size] for wave in waves for i in range(0, len(wave), size)]


def dag_from_waves(
    waves: list[list[WaveRow]], order: Sequence[str] = ()
) -> DagPlan:
    """Waves (as ``build_waves`` returns them) -> the DAG the emitter schedules from.

    ``after(row)`` is the union of: ``_predecessors`` over the flattened row
    set (declared depends_on plus surviving read-after-write edges), and an
    edge to every row in an EARLIER wave whose ``writes`` overlap this row's
    (``_writes_overlap``) — the wave-placement pass already keeps such rows
    apart by wave index; this re-expresses that separation as an explicit
    edge, since a DAG-scheduled row has no wave index to consult at run
    time. ``critical_path_rows`` is the longest ``after`` chain, counted in
    rows (one more than the deepest ASAP depth); ``max_concurrent_rows`` is
    the largest number of rows sharing one ASAP depth.
    """
    flat = [row for wave in waves for row in wave]
    order_index = {row.id: i for i, row in enumerate(flat)}
    preds = _predecessors(flat, order=order)
    wave_of ={row.id: wave_idx for wave_idx, wave in enumerate(waves) for row in wave}

    nodes: list[DagNode] = []
    depth: dict[str, int] = {}
    depth_counts: dict[int, int] = {}
    earlier = _EarlierWrites(waves)

    for row in flat:
        after_ids = set(preds[row.id])
        own_wave = wave_of[row.id]
        after_ids.update(earlier.overlapping_ids(row, own_wave))

        after = tuple(
            sorted(after_ids, key=lambda rid: order_index[rid])
        )
        for a in after:
            if a not in depth:
                raise SelfConsumingChunkError(
                    row.id, a, _forward_edge_paths(row, flat[order_index[a]])
                )
        row_depth = 1 + max((depth[a] for a in after), default=-1)
        depth[row.id] = row_depth
        depth_counts[row_depth] = depth_counts.get(row_depth, 0) + 1
        nodes.append(DagNode(row=row, after=after))

    max_concurrent_rows = max(depth_counts.values(), default=0)
    critical_path_rows = (max(depth.values()) + 1) if depth else 0

    return DagPlan(
        nodes=tuple(nodes),
        waves=waves,
        max_concurrent_rows=max_concurrent_rows,
        critical_path_rows=critical_path_rows,
    )


def build_dag(rows: list[EmitterRow]) -> DagPlan:
    """``dag_from_waves(build_waves(rows))`` — the emitter's one entry point."""
    return dag_from_waves(build_waves(rows))
