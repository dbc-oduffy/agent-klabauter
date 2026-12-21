"""
coordinator_core.ops.dispatch_emit.spine_read — plan file -> normalized emitter rows.

Purpose: the single spine-reading entry point for the dispatch-emit pipeline
(docs/plans/2026-08-12-emitter-turns-a-spine-into-one-workflow.md § C1).
Every downstream chunk (wave derivation, pathspec derivation, script
emission, op registration) consumes ``read_spine``'s ``EmitterRow`` list —
none of them re-parses a plan file.

Reuse, do not re-parse: locating and YAML-loading the `` ```yaml plan-tasks ``
fenced block is entirely delegated to
``coordinator_core.ops.plan_tasks_render.load_rows``, which itself wraps
``coordinator_core.frontmatter.body_blocks.locate_fenced_block``. This
module adds exactly two things load_rows does not do: the UNDECLARED-vs-
empty-list distinction on ``writes`` (AC2), and depends_on referent
resolution against the row-id set (AC6). It has no fenced-block or YAML
parsing code of its own.

Six fail-loud behaviours, three AC-bearing and three closing gaps the ACs
didn't name:

  1. AC2 — a row with no ``writes:`` key, or a present-but-empty value
     (``writes:`` with nothing after it, or ``writes: null``), gets the
     ``UNDECLARED`` sentinel — never ``None`` and never ``[]``.
     ``writes: []`` (declared empty) stays an empty list, a structurally
     different value from UNDECLARED so a wave-builder cannot conflate
     "writes nothing" with "unknown, treat as colliding with everything"
     (see the plan's Anti-scope: absent writes: must never be read as an
     empty set).
  2. AC6 — every ``depends_on[].chunk`` referent is resolved against the
     spine's row ``id`` set at read time. A dangling referent — a
     well-formed ``{chunk: ..., gate_kind: ...}`` edge whose ``chunk``
     names no row in this spine — raises ``DanglingDependencyError``
     naming both the row holding the edge and the unresolvable id. A
     MALFORMED edge (not an object, or an object with no ``chunk`` key —
     a bare string, a bare scalar, or a dict missing the key) is a
     DIFFERENT failure and raises ``MalformedDependencyEdgeError``
     instead, naming the offending edge value itself and the required
     shape: the edge was never looked at closely enough to know what
     chunk id it meant, so it must never be reported as chunk ``None``.
     Before this edge value ever reaches either check,
     ``schema_validate.check_plan_tasks_source`` runs as a preflight; when
     the FIRST schema-shape error it finds for this spine is under
     ``depends_on``, that error's own field/reason (e.g. an out-of-enum
     ``gate_kind``, or the exact same expected-object-got-str diagnosis)
     is what gets raised, in ``MalformedDependencyEdgeError``'s voice —
     the shipped validator's diagnosis, not a hand-rolled one. This
     referent is asserted in schema prose (plan-tasks.schema.json's
     ``depends_on`` description) but was enforced by no code anywhere in
     the fleet before this module.
  3. A scalar ``writes:``/``reads:``/``depends_on:`` value (e.g.
     ``writes: some/path.py`` instead of a one-item list) raises
     ``InvalidFieldTypeError`` naming the row and the value, rather than
     being silently coerced to a one-item list — left uncoerced, a bare
     string iterates into single characters downstream and silently
     corrupts any overlap comparison.
  4. A missing/non-string ``id``, or an ``id`` that duplicates another
     row's, raises ``InvalidRowIdError`` naming the offending row/id. Not
     an AC in the source plan, but the same failure class as points 2 and
     3 above: downstream, ``wave_map._predecessors`` keys its predecessor
     dict by ``id``, so a duplicate silently collapses two rows' edges
     into one dict entry and corrupts the wave order without raising.
     Enforced once here rather than in every id-keyed consumer.
  5. ``writes_under:`` names directory PREFIXES for a row whose output
     filenames are chosen at run time -- a dated audit, a live-run row's
     output, a write into a growing corpus. Every entry must end in ``/``
     or ``\\``; a file-shaped entry raises ``FileShapedPrefixError``
     because a file belongs in ``writes:``, and taking one here would blur
     the directory-shaped refusal that keeps the two fields apart
     (``pathspec.DirectoryShapedWriteError``). A scalar raises
     ``InvalidFieldTypeError``, as it does for ``writes:``. A row declaring
     a prefix has declared WHERE it writes, so an absent ``writes:`` on
     that row reads as ``[]``, never UNDECLARED: its files are unknown by
     name, not by location, and the epistemic-premise holdout (which keys
     on UNDECLARED) must not hold it. Source:
     state/improvement-queue/2026-09-11-dispatch-emit-takes-a-writes-under-prefi-309100e2b36b.yaml.
  6. A row carrying ``awaiting_gate`` raises ``UndeclaredGateKeyError``
     rather than being read tolerantly like the fields above.
     ``awaiting_gate`` is not a property plan-tasks.schema.json declares,
     the schema sets no ``additionalProperties: false`` to catch it, and
     the only gate this module (or coordinator-content-repo's wave-builder) ever reads
     is ``external_gate``. Read tolerantly, a row carrying it validates
     clean and dispatches exactly as though unblocked, silently discarding
     whatever cross-repo blocker the author meant to name — the dangerous
     direction, since silence reads as "not blocked" rather than as an
     error. Source:
     state/bug-backlog/2026-08-28-awaiting-gate-is-read-by-nothing-an-unde-de280708447e.yaml.

A further behaviour, not one of the fail-loud ones above but load-bearing:
``read_spine`` excludes non-dispatchable rows (closed ``disposition``
values, ``deferred: true``, and an uncleared ``external_gate`` entry that
blocks execution) from its returned list entirely, per coordinator-content-repo's
``skills/execute-plan/SKILL.md`` § Chunk-SET derivation. A row already
shipped (``disposition: coded``), explicitly deferred, or still waiting on
a cross-repo blocker must never reach the dispatch-emit pipeline and re-run
(or first-run) as a live ``coordinator:executor`` call. An
``external_gate`` entry excludes its row only when it is BOTH uncleared (no
explicit ``cleared: true`` — see ``_has_uncleared_execution_gate``) AND its
``blocks`` resolves to ``execution`` — the default when ``blocks`` is
absent, per plan-tasks.schema.json. ``blocks: ac-closure`` never excludes the row: that
gate holds only a named acceptance criterion open, not the row's execution,
and conflating the two stalls an executable chunk. ``depends_on`` referent
resolution (AC6) still runs against the FULL row-id set, before this
filter — a live row legitimately depends on a shipped/gated row, and that
edge is satisfied, not dangling. Once filtering happens, any surviving
row's ``depends_on`` edge pointing at a filtered-out row is stripped (the
edge is satisfied; leaving it would either crash
``wave_map._predecessors`` or wrongly delay the wave). An edge that
resolves to nothing at all is still a hard ``DanglingDependencyError`` —
filtering never softens that check.

Negative-spec:
  - Does NOT validate rows against the full plan-tasks schema (required
    fields, disposition cross-field rules, etc.) — that is
    ``schema_validate.py``'s surface. This module reads tolerantly for
    every field except the two AC-bearing ones it fails loudly on, plus
    the closed-disposition/deferred exclusion described above — a value
    filter, not a cross-field validation rule.
  - The ``check_plan_tasks_source`` preflight (point 2 above) does NOT
    change that: it is consulted, but only its verdict on ``depends_on``
    is ever acted on, and only when at least one raw row declares
    ``depends_on`` at all — a spine with none never pays the full
    schema+cross-field validation cost. ``check_plan_tasks_source``
    returns at most ONE error — the first row-order failure anywhere in
    the spine — so a row missing ``change_kind`` (say) ahead of the
    malformed edge in file order suppresses the depends_on diagnosis for
    that read entirely and this module falls back to its own message;
    that gap is inherent to the shared door's single-error contract, not
    something this module papers over with a second pass. The
    2026-08-06 ruling that a schema-shape violation WARNS, never BLOCKS,
    at write time (``write_guards/validate_frontmatter_schema_deny.py``)
    is UNCHANGED by this — that policy governs the write guard, not the
    emitter, and the emitter already fails loud on a malformed edge
    regardless; the preflight only improves which message it fails loud
    WITH.
  - Does NOT derive waves, pathspecs, or script text — those are C2/C3/C4.
  - Does NOT special-case ``gate_kind`` or any depends_on field beyond
    ``chunk`` — resolving the referent is this module's whole job here.
"""

from __future__ import annotations

import functools
import json
import logging
import posixpath
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterator, Mapping, NamedTuple, Optional

_LOGGER = logging.getLogger(__name__)

import yaml

from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.frontmatter.schema_validate import check_plan_tasks_source
from coordinator_core.frontmatter.yaml_load import SAFE_LOADER
from coordinator_core.ops.dispatch_emit import box_requirements, stage_family
from coordinator_core.ops.dispatch_emit.blob_pins import captured_bytes, read_input_text
from coordinator_core.ops.dispatch_emit import artifact_outputs as artifact_outputs_mod
from coordinator_core.ops.dispatch_emit import runtime_writes as runtime_writes_mod
from coordinator_core.ops.dispatch_emit import scratch_outputs as scratch_outputs_mod
from coordinator_core.ops.dispatch_emit.live_leg import LIVE_MEASURE_REASON, classify_live_leg
from coordinator_core.ops.dispatch_emit.em_only_act import (
    code_deliverable,
    em_only_capability,
    em_run_acceptance_half,
    forbidden_sole_act,
    publication_command,
    publication_sole_act,
    row_is_em_performed,
)
from coordinator_core.ops.plan_tasks_render import RowsResult
from coordinator_core.walk_leg.contract import is_hosted_row, is_walk_row


class _Undeclared:
    """Sentinel type for an absent (or present-but-empty) ``writes:`` field (AC2).

    A distinct type, not ``None``. This class defines no ``__bool__`` or
    ``__len__``, so ``UNDECLARED`` is TRUTHY — a loose ``if not row.writes``
    check is False for ``UNDECLARED`` and True for ``[]``. The two are NOT
    interchangeable under truthiness: a caller that needs to tell "unknown"
    apart from "declared empty" MUST use ``is UNDECLARED`` (identity). A
    caller that blindly truthiness-tests does NOT get correct behaviour
    either way — it silently reads UNDECLARED as "has writes."
    """

    def __repr__(self) -> str:  # pragma: no cover - repr aid only
        return "UNDECLARED"


UNDECLARED = _Undeclared()

NON_DISPATCHABLE_DISPOSITIONS = frozenset({"coded", "spun_off", "backlogged", "wont_do", "voided", "delivered_elsewhere"})

#: Authored aliases for a canonical disposition. Spines written before `coded`
#: was enforced say `done`; every reader folds them where rows are read.
DISPOSITION_ALIASES = {"done": "coded"}


#: Largest leg kill cap, in GiB, an executor row may launch without a Group EM GO.
SELF_ADMIT_KILL_CAP_GIB = 20


def leg_exceeds_self_admit_tier(row) -> bool:
    """True when `row` declares a ``leg.kill_cap_gib`` over ``SELF_ADMIT_KILL_CAP_GIB``.
    A declared cap that is not a positive number cannot be shown safe, so it counts as over."""
    leg = row.get("leg") if isinstance(row, dict) else None
    if not isinstance(leg, dict) or "kill_cap_gib" not in leg:
        return False
    cap = leg["kill_cap_gib"]
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap <= 0:
        return True
    return cap > SELF_ADMIT_KILL_CAP_GIB


def with_leg_slot(row: Any) -> Any:
    """`row` read as ``needs_slot: true`` when its declared leg is over the self-admit tier;
    any other row (or a non-mapping) is returned as is."""
    if isinstance(row, dict) and row.get("needs_slot") is not True and leg_exceeds_self_admit_tier(row):
        return {**row, "needs_slot": True}
    return row


def with_canonical_disposition(row: Any) -> Any:
    """`row` with an aliased `disposition` rewritten to its canonical value and an over-tier
    ``leg`` read as ``needs_slot``; any other row (or a non-mapping) is returned as is."""
    if not isinstance(row, dict):
        return row
    alias = DISPOSITION_ALIASES.get(str(row.get("disposition") or "").strip())
    return with_leg_slot({**row, "disposition": alias} if alias else row)


# The schema's COMPLETE enum -- the closed values plus `open`. Named
# separately because the two sets answer different questions, and conflating
# them is what let an unrecognized value dispatch: membership in
# NON_DISPATCHABLE_DISPOSITIONS answers "is this row done", while membership
# here answers "is this a disposition at all".
KNOWN_DISPOSITIONS = NON_DISPATCHABLE_DISPOSITIONS | {"open"}

_GATE_BLOCKS_AC_CLOSURE = "ac-closure"
_GATE_CLOSURE_EVIDENCE_KEY = "closure_evidence"
_GATE_CLEARED_KEY = "cleared"

_UNDECLARED_GATE_KEY = "awaiting_gate"

#: Plan-row keys the pipeline reads, or deliberately carries as inert metadata.
#: A key outside this set is warned at read; it is never consumed.
KNOWN_ROW_KEYS = frozenset({
    "id", "title", "surface", "change_kind", "body", "disposition", "disposition_ref",
    "disposition_detail", "disposition_note", "writes", "writes_note", "writes_under",
    "queue_scope", "traces_to_brief", "depends_on", "depends_on_plan", "register_rows",
    "reads", "reads_at_head", "consumes", "external_gate", "external_reads_ungated",
    "authorization", "performer", "deferred", "deferred_until", "agent_type", "agent_model",
    "model", "effort", "acceptance", "ready", "needs_slot", "execution_mode", "memo_to",
    "memo_kind", "delivered_via", "case_against", "kind", "pm_approved", "pm_approved_by",
    "pm_disposition", "receipt", "blocked_on", "host", "appends", "falsifier_review_of",
    "satisfies", "verification_runs", "done_when", "disjoint_parallel", "premise_close",
    "em_run", "family", "stage_role", "leg", "expect_partial", "box_requires",
    "scratch_outputs", "artifact_outputs", "runtime_writes", "signoff", "test_criterion",
})

def _premise_close_for(raw: dict, rows_by_id: dict, verdicts: dict, opted_in: bool) -> Optional[dict]:
    """The ``{chunk, verdict, ref}`` citation when ``raw``'s epistemic-premise gate closes it, else None.

    A ``widened`` premise (``halt_em``) also returns its citation (``verdict: "widened"``,
    ``added_scope``): the row is held for the EM, never closed. A legacy-absent outcome (plan not
    opted in, no verdict) dispatches and logs its reason."""
    from coordinator_core.ops.dispatch_emit.premise_gate import evaluate_premise_gate

    outcome = evaluate_premise_gate(raw, rows_by_id, verdicts, opted_in)
    if outcome.action == "dispatch" and outcome.cite:
        _LOGGER.info(
            "read_spine: row %r dispatches: premise %r has no recorded verdict (%s)",
            raw.get("id"), outcome.cite.get("chunk"), outcome.cite.get("reason"),
        )
    return outcome.cite if outcome.action in ("close_wont_do", "halt_em") else None


def _apply_derived_writes(rows: list, raw: dict, rows_by_id: dict, verdicts: dict) -> None:
    """Give the ``EmitterRow`` for ``raw`` the writes its recorded-yes premises derive, in place.

    Only a row whose ``writes`` is UNDECLARED is touched; a declared row keeps its own."""
    from coordinator_core.ops.dispatch_emit.premise_gate import derived_writes

    for index, row in enumerate(rows):
        if row.id == raw.get("id") and row.writes is UNDECLARED:
            derived = derived_writes(raw, rows_by_id, verdicts)
            if derived is not None:
                rows[index] = row._replace(writes=derived)
            return


#: Plan-row key spellings read as another key: ``model`` is ``agent_model``.
ROW_KEY_ALIASES = MappingProxyType({"model": "agent_model"})

#: A model tag is a short family name or a full ``claude-`` id.
KNOWN_ROW_MODELS = frozenset({"opus", "sonnet", "haiku"})


def _row_agent_model(raw: dict, row_id: str) -> Optional[str]:
    """The row's model tag from ``agent_model`` or its alias ``model``; refuse an unknown or conflicting value."""
    values = {k: raw.get(k) for k in ("agent_model", "model") if raw.get(k) is not None}
    if len({repr(v) for v in values.values()}) > 1:
        raise InvalidFieldTypeError(
            f"row {row_id!r} carries conflicting model tags {values!r}; keep one of model / agent_model"
        )
    if not values:
        return None
    value = next(iter(values.values()))
    if not isinstance(value, str) or not (value in KNOWN_ROW_MODELS or value.startswith("claude-")):
        raise InvalidFieldTypeError(
            f"row {row_id!r} model {value!r} is not one of {sorted(KNOWN_ROW_MODELS)} or a claude- id"
        )
    return value


_TERMINAL_NON_CODED = NON_DISPATCHABLE_DISPOSITIONS - {"coded"}

#: ``plan_cache`` slot carrying ``read_spine``'s ``landed_plan_chunks`` into ``resolve_plan_edge``.
_LANDED_PLAN_CHUNKS_KEY = "landed-plan-chunks"


def _repo_root_of(plan_path) -> Optional[Path]:
    here = Path(plan_path).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _plan_status(target: Path) -> Optional[str]:
    """`target`'s frontmatter ``status``; ``None`` when the file is absent."""
    try:
        split = split_frontmatter(read_input_text(target))
    except OSError:
        return None
    if split is None:
        return ""
    try:
        doc = load_frontmatter_doc(split.fm_text)
    except yaml.YAMLError:
        return ""
    return str(doc.get("status") or "") if isinstance(doc, dict) else ""


def _status_edge_hold(owner: str, label: str, wanted: str, actual: Optional[str]) -> Optional[str]:
    """Hold detail for a ``{plan, status}`` edge; ``None`` once ``actual`` has
    reached ``wanted`` along the plan lifecycle. A plan that ended
    ``abandoned``/``superseded`` can never reach it."""
    from coordinator_core.roadmap.plan_gate import _STATUS_LIFECYCLE_ORDER as order

    if actual is None:
        raise DanglingPlanDependencyError(f"{owner} depends_on_plan {label}: plan is absent")
    if wanted not in order:
        raise MalformedDependencyEdgeError(
            f"{owner} depends_on_plan {label}: status {wanted!r} is not a plan status"
        )
    if actual in ("abandoned", "closed", "superseded"):
        raise DanglingPlanDependencyError(
            f"{owner} depends_on_plan {label}: plan is {actual}, never {wanted}"
        )
    if actual in order and actual != "deferred" and order.index(actual) >= order.index(wanted):
        return None
    return f"depends_on_plan {label}: plan status is {actual or 'unset'}, not yet {wanted}"


def _unlanded_plan_edge(
    raw: dict, plan_path, repo_root: Optional[Path], plan_cache: dict
) -> Optional[str]:
    """The first ``depends_on_plan`` edge of ``raw`` not yet satisfied, as a
    detail string; ``None`` when every edge is satisfied or the row declares
    none. An edge is ``{plan, chunk}`` (named row ``coded``, or landed by a
    same-plan checkpoint at HEAD) or ``{plan, status}``
    (plan reached that lifecycle status). Raises ``DanglingPlanDependencyError``
    for an edge that can never be satisfied. With no repo root to resolve
    against, an edge cannot be shown satisfied and withholds the row."""
    return unlanded_plan_edges(
        f"row {raw.get('id')!r}", raw.get("depends_on_plan"), repo_root, plan_cache
    )


def in_run_edge_key(edge) -> Optional[tuple]:
    """``(plan, chunk)`` of a chunk-form ``depends_on_plan`` edge; ``(plan, "*")`` of a
    status-form edge (names a whole in-run plan); else ``None``."""
    if isinstance(edge, dict) and edge.get("plan"):
        plan = str(edge["plan"]).replace("\\", "/")
        if edge.get("chunk"):
            return (plan, str(edge["chunk"]))
        if edge.get("status"):
            return (plan, "*")
    return None


def _without_in_run_edges(raw: dict, in_run: frozenset) -> dict:
    """``raw`` with the ``depends_on_plan`` edges that land in ``in_run`` dropped."""
    edges = raw.get("depends_on_plan")
    if not in_run or not isinstance(edges, list):
        return raw
    kept = [e for e in edges if in_run_edge_key(e) not in in_run]
    return raw if len(kept) == len(edges) else {**raw, "depends_on_plan": kept}


class PlanEdgeResolution(NamedTuple):
    """``named_row`` the predecessor row (canonical disposition) of a chunk edge,
    None for a status edge; ``hold`` the detail while the edge is unsatisfied,
    None once satisfied."""

    named_row: Optional[dict]
    hold: Optional[str]


def resolve_plan_edge(
    owner: str, edge, repo_root: Optional[Path], plan_cache: dict
) -> PlanEdgeResolution:
    """One ``depends_on_plan`` edge: raises ``MalformedDependencyEdgeError`` or
    ``DanglingPlanDependencyError`` for a bad edge, else reports hold state. A chunk
    edge is satisfied by the named row ``coded``, landed by a same-plan checkpoint
    at HEAD (gate-owed and stop-rule rows excluded), or foreign-landed
    (``foreign_landed_owners``: another repo's cleared landed-work row)."""
    if (
        not isinstance(edge, dict)
        or not edge.get("plan")
        or bool(edge.get("chunk")) == bool(edge.get("status"))
    ):
        raise MalformedDependencyEdgeError(
            f"{owner} depends_on_plan entry {edge!r} must be "
            "{plan: <repo-relative .md path>, chunk: <row id> | status: <plan status>, "
            "gate_kind: <kind>}"
        )
    rel = str(edge["plan"]).replace("\\", "/")
    chunk = edge.get("chunk")
    label = f"{rel} {chunk or edge['status']}"
    if ".." in rel.split("/") or rel.startswith("/"):
        raise DanglingPlanDependencyError(
            f"{owner} depends_on_plan {label}: path escapes the repo"
        )
    if repo_root is None:
        return PlanEdgeResolution(
            None, f"depends_on_plan {label}: no repo root to resolve it against"
        )
    from coordinator_core.roadmap.plan_gate import archived_plan_path

    target = repo_root / rel
    archived = False
    if not target.is_file():
        moved = archived_plan_path(repo_root, rel)
        if moved is not None:
            target, archived = moved, True
    if not chunk:
        actual = _plan_status(target)
        if archived and actual not in ("abandoned", "closed", "superseded"):
            actual = str(edge["status"])
        return PlanEdgeResolution(None, _status_edge_hold(owner, label, str(edge["status"]), actual))
    if target not in plan_cache:
        try:
            target_text = read_input_text(target)
        except OSError:
            plan_cache[target] = None
        else:
            loaded = load_rows_memo(target_text)
            plan_cache[target] = (
                {
                    r["id"]: with_canonical_disposition(r)
                    for r in loaded.rows
                    if isinstance(r, dict) and r.get("id")
                }
                if loaded.status is LocateStatus.LOCATED
                else None
            )
            plan_cache[(target, _FOREIGN_LANDED_KEY)] = frozenset(
                _foreign_landed_in_plan(target_text, list((plan_cache[target] or {}).values()), repo_root)
            )
    rows_by_id = plan_cache[target]
    if archived:
        if _plan_status(target) in ("abandoned", "closed", "superseded"):
            raise DanglingPlanDependencyError(
                f"{owner} depends_on_plan {label}: archived plan is {_plan_status(target)}, never coded"
            )
        return PlanEdgeResolution((rows_by_id or {}).get(chunk), None)
    if rows_by_id is None:
        raise DanglingPlanDependencyError(
            f"{owner} depends_on_plan {label}: plan is absent or has no spine"
        )
    named = rows_by_id.get(chunk)
    if named is None:
        raise DanglingPlanDependencyError(
            f"{owner} depends_on_plan {label}: no such row in that plan"
        )
    disposition = named.get("disposition")
    if disposition in _TERMINAL_NON_CODED:
        raise DanglingPlanDependencyError(
            f"{owner} depends_on_plan {label}: predecessor is {disposition}, "
            "never coded"
        )
    hold = (
        None
        if disposition == "coded"
        else f"depends_on_plan {label}: predecessor not yet coded"
        " (satisfied by `disposition: coded` on the row, or its writes matching HEAD)"
    )
    if hold is not None and (plan_cache.get(_LANDED_PLAN_CHUNKS_KEY) or {}).get((rel, chunk)) is not None:
        hold = None
    if hold is not None and chunk in plan_cache.get((target, _FOREIGN_LANDED_KEY), ()):
        hold = None
    if hold is not None and chunk in _checkpoint_landed(repo_root, rel, target, rows_by_id, plan_cache):
        hold = None
    return PlanEdgeResolution(named, hold)


def _checkpoint_landed(
    repo_root: Path, rel: str, target: Path, rows_by_id: dict, plan_cache: dict
) -> frozenset:
    """Open rows of plan ``rel`` landed at HEAD by a same-plan checkpoint, or delivered by a
    trailer-less hand-landing (writes changed since the plan was introduced), walked once
    per plan per ``plan_cache``."""
    key = (target, "checkpoint-landed")
    if key not in plan_cache:
        from coordinator_core.ops.dispatch_emit.checkpoint_stamp import (
            rows_delivered_at_head,
            rows_landed_at_head,
        )

        open_ids = frozenset(
            i for i, r in rows_by_id.items() if r.get("disposition", "open") == "open"
        )
        landed = rows_landed_at_head(repo_root, rel, open_ids)
        rest = {
            i: w if isinstance(w, list) else ()
            for i, w in ((i, rows_by_id[i].get("writes")) for i in open_ids - landed)
        }
        plan_cache[key] = landed | rows_delivered_at_head(repo_root, rel, rest)
    return plan_cache[key]


def unlanded_plan_edges(
    owner: str, edges, repo_root: Optional[Path], plan_cache: dict
) -> Optional[str]:
    """``_unlanded_plan_edge``'s body over any edge list, ``owner`` naming whose
    it is (a row, or the plan itself for frontmatter edges)."""
    if not edges:
        return None
    if not isinstance(edges, list):
        raise MalformedDependencyEdgeError(f"{owner} depends_on_plan is {edges!r}, not a list")
    held: Optional[str] = None
    for edge in edges:
        hold = resolve_plan_edge(owner, edge, repo_root, plan_cache).hold
        held = held or hold
    return held


UPSTREAM_UNEXECUTED = "unexecuted"
UPSTREAM_HALTED = "halted"
UPSTREAM_DANGLING = "dangling"


def _edge_scopes(text: str) -> "Iterator[tuple[str, str, Any]]":
    """``(scope, owner, edges)`` per ``depends_on_plan`` list of a plan: its frontmatter (scope
    ``plan``) and each spine row not yet coded."""
    yield "plan", "plan frontmatter", frontmatter_plan_edges(text)
    from coordinator_core.ops.plan_tasks_render import load_rows

    loaded = load_rows(text)
    if loaded.status is LocateStatus.LOCATED:
        for row in loaded.rows:
            if isinstance(row, dict) and row.get("depends_on_plan"):
                if row.get("disposition") in ("coded", "done"):
                    continue
                yield str(row.get("id")), f"row {row.get('id')!r}", row["depends_on_plan"]


def _plan_key(raw, repo_root: Path) -> str:
    """``raw`` as a repo-relative posix plan path (an absolute path under ``repo_root`` is relativised)."""
    text = str(raw or "").replace("\\", "/")
    try:
        return Path(text).relative_to(repo_root.as_posix()).as_posix() if Path(text).is_absolute() else text
    except ValueError:
        return text


def _halted_runs_by_plan(repo_root: Path) -> dict:
    """``{plan key: first halted run id}`` over one listing of the record root. A run binds to a plan
    by its run-stage ``plan_path``, else by its halt marker's plan field; only halted runs are read."""
    import os

    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD, RECORD_DIR_ROOT, read_run_stage
    from coordinator_core.ops.dispatch_emit.run_dir_stat_cache import record_dir

    bound: dict = {}
    try:
        with os.scandir(repo_root / RECORD_DIR_ROOT) as it:
            names = sorted(e.name for e in it if e.is_dir())
    except OSError:
        return bound
    for name in names:
        if not wrd._halted(repo_root, name):
            continue
        plan = (read_run_stage(repo_root, name) or {}).get("plan_path")
        if not plan:
            try:
                plan = (halted_run.read_strict_run(record_dir(repo_root, name)) or {}).get(HALT_PLAN_FIELD)
            except (ValueError, OSError):
                plan = None
        if plan:
            bound.setdefault(_plan_key(plan, repo_root), name)
    return bound


def upstream_chunk_holds(repo_root: Path, plan_path: Path) -> list:
    """One entry per ``depends_on_plan`` edge of ``plan_path`` (frontmatter, or a row not yet coded)
    that holds or dangles: ``{scope, plan, chunk|status, state, detail}``, ``state`` one of
    ``unexecuted``, ``halted`` (a record dir bound to the predecessor plan carries a halted marker;
    adds ``run``) or ``dangling``. Empty when every edge is satisfied. In-process reads only; the
    record root is scanned once, and only when a chunk edge holds."""
    root = Path(repo_root)
    cache: dict = {}
    found: list = []
    for scope, owner, edges in _edge_scopes(read_input_text(Path(plan_path))):
        if not edges:
            continue
        if not isinstance(edges, list):
            found.append({
                "scope": scope, "plan": "", "state": UPSTREAM_DANGLING,
                "detail": f"{owner} depends_on_plan is {edges!r}, not a list",
            })
            continue
        for edge in edges:
            ident = {"plan": str((edge or {}).get("plan") or "") if isinstance(edge, dict) else ""}
            if isinstance(edge, dict) and edge.get("chunk"):
                ident["chunk"] = str(edge["chunk"])
            elif isinstance(edge, dict) and edge.get("status"):
                ident["status"] = str(edge["status"])
            try:
                hold = resolve_plan_edge(owner, edge, root, cache).hold
            except SpineReadError as exc:
                found.append({"scope": scope, **ident, "state": UPSTREAM_DANGLING, "detail": str(exc)})
                continue
            if hold is not None:
                found.append({"scope": scope, **ident, "state": UPSTREAM_UNEXECUTED, "detail": hold})
    if any("chunk" in h for h in found if h["state"] == UPSTREAM_UNEXECUTED):
        halted = _halted_runs_by_plan(root)
        for h in found:
            run = halted.get(_plan_key(h["plan"], root)) if h["state"] == UPSTREAM_UNEXECUTED and "chunk" in h else None
            if run:
                h["state"], h["run"] = UPSTREAM_HALTED, run
                h["detail"] += f"; its run {run} halted"
    return found


@functools.lru_cache(maxsize=64)
def _absolute_plan_key(plan_path: str) -> str:
    return Path(plan_path).resolve().as_posix().lower()


def _own_plan_key(plan_path: str) -> str:
    """`plan_path` resolved, posix, lower-cased; one resolve per absolute path, not per row.
    A relative path resolves against the cwd, so it is never cached."""
    if Path(plan_path).is_absolute():
        return _absolute_plan_key(plan_path)
    return Path(plan_path).resolve().as_posix().lower()


def _route_own_plan_body_write(writes: list, plan_path) -> list:
    """``writes`` with the plan's own body entry replaced by its evidence sidecar
    when the row also writes a non-body path.

    Trap: an executor may never write a plan body, so on a mixed row the sidecar
    is the only meaning that declaration can have. A row writing only a plan
    body, and any other plan's or problem-set's body, are left as declared.
    """
    from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
    from coordinator_core.write_guards.block_subagent_plan_body_write import _PLAN_BODY_RE

    own = _own_plan_key(str(plan_path))

    def is_body(entry) -> bool:
        return isinstance(entry, str) and bool(
            _PLAN_BODY_RE.search(posixpath.normpath(entry.replace("\\", "/")).lower())
        )

    def is_own_body(entry) -> bool:
        if not is_body(entry):
            return False
        norm = posixpath.normpath(entry.replace("\\", "/")).lower()
        return own == norm or own.endswith("/" + norm)

    if not any(is_own_body(p) for p in writes) or all(is_body(p) for p in writes):
        return writes
    routed = [
        evidence_sidecar_path(Path(posixpath.normpath(p.replace("\\", "/")))).as_posix()
        if is_own_body(p)
        else p
        for p in writes
    ]
    return list(dict.fromkeys(routed))


def _is_operator_row(raw: dict) -> bool:
    return raw.get("execution_mode") == "operator"


from coordinator_core.ops.dispatch_emit.memo_rows import (  # noqa: E402,F401  (re-exports)
    _RECEIVER_INBOX_SEGMENT,
    _is_memo_send_row,
    _is_receiver_inbox_surface,
    inbound_close_path,
    memo_row_dispatchable,
    memo_send_step_block,
    memo_receipt_exists,
    memo_receipt_slug,
    memo_row_slug,
)


def _unbuilt_non_memo_writes(raw: dict, root: Optional[Path]) -> tuple:
    """The row's declared ``writes:`` that are not memo-outbox/inbox drafts and do not exist under
    ``root``. A memo-send row with any is an EM perform row, not owed as a bare memo send."""
    if root is None:
        return ()
    from coordinator_core.ops.fleet.memo_wire import memo_outbox_topic

    missing = []
    for p in raw.get("writes") or ():
        if not isinstance(p, str) or not p.strip():
            continue
        posix = p.replace("\\", "/")
        if _RECEIVER_INBOX_SEGMENT in "/" + posix.lstrip("/") or (
            "outbox" in posix and memo_outbox_topic(p)
        ):
            continue
        if not (root / posix).exists():
            missing.append(p)
    return tuple(missing)


def memo_close_route(row_id: str, slug: Optional[str]) -> str:
    """The one-line register text naming the act that closes a sent memo-send row."""
    from coordinator_core.session.machinery_paths import MEMO_OUTBOX_RELDIR

    if slug is None:
        return (
            f"once sent, close it: `plan.tasks.mutate` verb resolve, id {row_id}, disposition "
            f"delivered_elsewhere, delivered_via memo, disposition_ref {MEMO_OUTBOX_RELDIR}/sent/<slug>.md, "
            "disposition_detail <what was sent and to whom> "
            "(declare receipt: on the row so the receipt names the slug)"
        )
    return (
        f"once sent, close it: `plan.tasks.mutate` verb resolve, id {row_id}, disposition "
        f"delivered_elsewhere, delivered_via memo, disposition_ref {MEMO_OUTBOX_RELDIR}/sent/{slug}.md, "
        "disposition_detail <what was sent and to whom>"
    )


MEMO_KINDS = ("ask", "consult", "fyi", "proposal", "bug", "notice", "friction")
MEMO_DEFAULT_KIND = "ask"
#: A slug becomes a filename under the outbox and a shell argument: no separators, no leading dot.
_MEMO_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")


def memo_draft_fields(raw: dict) -> tuple[Optional[dict], str]:
    """Does this memo-send row name what `cross-repo-memo draft` needs? `({slug, to, title, kind},
    "")` when it does; `(None, reason)` when the slug or the receiver (`memo_to:`) is absent, never
    a guessed recipient. `kind` is `memo_kind:` (one of `MEMO_KINDS`), else `MEMO_DEFAULT_KIND`."""
    receipt = raw.get("receipt")
    if isinstance(receipt, str) and ".." in receipt.replace("\\", "/").split("/"):
        return None, f"memo receipt {receipt!r} climbs out of the outbox"
    slug = memo_row_slug(raw)
    if slug is None:
        return None, "the row names no memo slug"
    if not _MEMO_SLUG_RE.fullmatch(slug):
        return None, f"memo slug {slug!r} is not a plain file stem"
    to = raw.get("memo_to")
    if not isinstance(to, str) or not to.strip():
        return None, "the row names no receiver (memo_to:)"
    kind = raw.get("memo_kind") or MEMO_DEFAULT_KIND
    if kind not in MEMO_KINDS:
        return None, f"memo_kind {kind!r} is not one of {', '.join(MEMO_KINDS)}"
    title = raw.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else slug
    return {"slug": slug, "to": to.strip(), "title": title, "kind": kind}, ""


def em_discharge_eligible(
    raw: dict, extra_gates: tuple = (), entry: object = None, root: Optional[Path] = None
) -> bool:
    """True when an em-discharge entry would close `raw`: an open, undeferred row that is neither a
    memo-send nor an operator row and carries no uncleared execution gate, and that is em-performed
    (declared, or derived by em_only_act) or whose `entry` cites a commit and evidence
    (`em_discharge_closes`). Shared by `read_spine` and the refire gate so the two cannot drift."""
    from coordinator_core.ops.plan_tasks_mutate import em_discharge_closes

    return (
        em_discharge_closes(raw, entry)
        and raw.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
        and not (raw.get("deferred") is True or bool(raw.get("deferred_until")))
        and not _is_memo_send_row(raw)
        and not _is_operator_row(raw)
        and not _has_uncleared_execution_gate(raw, extra_gates, root)
    )


def drop_em_discharged(plan, plan_text: str, rows, open_ids: list) -> list:
    """`open_ids` less every row an `em-discharge` entry satisfies, and every foreign-landed row
    (`foreign_landed_owners`: another repo's cleared landed-work row, which this repo never
    dispatches): the one predicate shared by `read_spine`'s rule, `sizing_fire`,
    `close_out_and_stamp` and `plan.set_code_done`. The evidence sidecar is read once, and only
    when an open row exists."""
    open_set = set(open_ids)
    open_rows = [r for r in rows if isinstance(r, dict) and r.get("id") in open_set]
    if not open_rows:
        return open_ids
    from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

    root = _repo_root_of(plan)
    closed = set(_foreign_landed_in_plan(plan_text, open_rows, root))
    discharged = read_em_discharges(Path(plan))
    if discharged:
        gates = _frontmatter_external_gates(plan_text, open_set)
        closed |= {
            r["id"]
            for r in open_rows
            if r["id"] in discharged
            and em_discharge_eligible(r, tuple(gates.get(r["id"], ())), discharged[r["id"]], root)
        }
    return [i for i in open_ids if i not in closed]


def _row_em_performed(raw: dict, inbound_close: object) -> bool:
    """True when the EM performs `raw`: declared, a memo-send the EM sends, an inbound close, or an
    EM run oracle. The one expression `read_spine` and `drop_em_leg_met` share."""
    return bool(
        row_is_em_performed(raw)
        or (_is_memo_send_row(raw) and not memo_row_dispatchable(raw))
        or inbound_close is not None
        or is_em_run_oracle(raw)
    )


def drop_em_leg_met(plan, plan_text: str, rows, open_ids: list) -> list:
    """`open_ids` less every row `read_spine` would reason `em-leg-met`: em-performed, with recorded
    EM-leg evidence (`met_em_legs`) and no uncleared execution gate."""
    open_set = set(open_ids)
    open_rows = [r for r in rows if isinstance(r, dict) and r.get("id") in open_set]
    performed = []
    for r in open_rows:
        disposition = r.get("disposition")
        deferred = r.get("deferred") is True or bool(r.get("deferred_until"))
        if disposition in NON_DISPATCHABLE_DISPOSITIONS or deferred:
            continue
        if _row_em_performed(r, inbound_close_path(r)):
            performed.append(r)
    if not performed:
        return open_ids
    from coordinator_core.ops.dispatch_emit.em_leg_met import met_em_legs

    met = met_em_legs(plan_text, Path(plan))
    if not met:
        return open_ids
    gates = _frontmatter_external_gates(plan_text, open_set)
    root = _repo_root_of(plan)
    closed = {
        r["id"]
        for r in performed
        if met.get(r["id"]) is not None
        and not _has_uncleared_execution_gate(r, tuple(gates.get(r["id"], ())), root)
    }
    return [i for i in open_ids if i not in closed]


def _has_uncleared_execution_gate(
    raw: dict, extra_gates: tuple = (), root: Optional[Path] = None
) -> bool:
    """True if `raw`'s row-level ``external_gate`` (plus any ``extra_gates``
    resolved onto this row from plan frontmatter — see
    ``_frontmatter_external_gates``) carries an entry that is both uncleared
    (no explicit ``cleared: true``) and blocks ``execution`` (the default
    when ``blocks`` is absent or None).

    With ``root`` given, an entry whose named receipt slug (``receipt`` /
    ``receipt_slug`` / ``closure_key``, or a string entry) has its sender-side
    receipt on disk under ``root`` counts as cleared; the receipt's existence
    clears, never the text.

    Two shapes now count, both from claude-klabauter#43 — a gate declared
    where this reader used to look past it, so the row dispatched as though
    open:

    - A row-level ``external_gate`` entry that is a plain STRING rather than
      a mapping (``external_gate: [some-gate-id]``). A string cannot carry
      ``cleared``/``blocks`` at all, so there is no way for it to declare
      itself cleared or ac-closure-scoped — it always counts as an uncleared
      EXECUTION gate, unconditionally.
    - A frontmatter-level ``external_gate`` entry carrying ``row: <id>``,
      resolved by ``_frontmatter_external_gates`` and threaded in here as
      ``extra_gates`` for the one row it names. Once resolved onto the row,
      it is evaluated exactly like a native row-level mapping entry
      (``cleared``/``blocks`` read the same way).

    ``blocks: ac-closure`` entries never count here — that gate holds only
    a named acceptance criterion open, not the row's execution.

    A gate is cleared ONLY by an explicit ``cleared: true`` — the ONE
    clearing path. ``closure_evidence`` is purely descriptive: it names how
    a gate was or will be verified, and never by itself clears anything,
    however truthy its content, and a ``cleared: false`` (or any value other
    than the literal ``true``) leaves the gate exactly as uncleared as no
    ``cleared`` key at all. A ``closure_evidence`` is typically authored at
    plan-writing time, before the evidence has arrived, so its natural
    content is a description of what is still being AWAITED — treating its
    mere presence as clearing therefore self-cleared the exact gates it was
    meant to describe. This is the retired half of the joint two-repo bump
    (see the schema's own x-bump-note: 1.9.0 landed only the additive
    ``cleared: false`` override as a first step; presence-as-cleared was
    deferred pending this widening, matched on the same schedule against
    coordinator-content-repo's ``_uncleared_execution_gate``).

    Before ``cleared`` was read at all, an author who wrote a status note
    into ``closure_evidence`` and wanted to say "not actually discharged"
    had no way to say so — the schema promised a ``cleared: false`` override
    the reader did not yet implement, and any truthy ``closure_evidence``
    silently disarmed the gate regardless. Found against sat-06 C4, a row
    that writes into a sibling repo's tree, where the disarm would have
    scheduled a cross-tree write on a DR that is still `status: proposed`.
    ``cleared: false`` has been honoured since that fix, and this bump
    subsumes it: both now fall out of the single ``cleared is True`` check.

    NOT tolerant of a malformed ``external_gate`` shape (klabauter#43) —
    the two common authoring mistakes both dispatch a row its own plan
    gated if read tolerantly:

      1. ``external_gate`` present but not a list — e.g. a single gate
         object authored directly instead of wrapped in a one-item list.
         Reading it as "no gate" and returning ``False`` dispatches the row.
      2. A list entry that is not a dict — e.g. a bare string gate note.
         Skipping it and continuing the scan silently drops the one gate
         that was actually declared; an entry that never resolves to a
         mapping can neither be checked for ``cleared: true`` nor for
         ``blocks``, so it can never be shown to be safe.

    Both shapes now GATE the row (return ``True``) rather than being
    skipped: an unparseable or unrecognized declared gate must never read
    as proceed — the same class of defect ``UnknownDispositionError``
    refuses loud on above, a value the reader could not positively confirm
    was safe being treated as though it had. A well-formed
    uncleared-execution entry elsewhere in the same (partially malformed)
    list still excludes the row regardless — malformed neighbors never mask
    a real gate.

    Absence is unaffected: no ``external_gate`` key at all, or an explicit
    ``external_gate: null``, still means no gate was declared and returns
    ``False`` — only a PRESENT-but-malformed value gates.
    """
    own_gate = raw.get("external_gate")
    if own_gate is None and not extra_gates:
        return False
    entries: list = []
    if own_gate is not None:
        if not isinstance(own_gate, list):
            return True
        entries.extend(own_gate)
    entries.extend(extra_gates)
    for entry in entries:
        if not isinstance(entry, dict):
            if _receipt_clears(entry, root):
                continue
            return True
        if entry.get(_GATE_CLEARED_KEY) is True:
            continue
        if entry.get("blocks") != _GATE_BLOCKS_AC_CLOSURE:
            if _receipt_clears(entry, root):
                continue
            return True
    return False


def _receipt_clears(entry: object, root: Optional[Path]) -> bool:
    """True when `root` is known and the gate's named receipt exists on disk there; the text alone never clears."""
    if root is None:
        return False
    from coordinator_core.ops.dispatch_emit.closure_recovery import gate_cleared_by_receipt

    return gate_cleared_by_receipt(entry, root)


#: Exclusion reason of an open row that stands for another repo's work, already landed there.
FOREIGN_LANDED_REASON = "foreign-landed"

_FOREIGN_LANDED_KEY = "foreign-landed"
_OWN_FILE_KEYS = ("writes", "writes_under", "artifact_outputs", "scratch_outputs", "runtime_writes")


def foreign_landed_owners(raw: dict, extra_gates: tuple = (), root: Optional[Path] = None) -> tuple:
    """The sorted ``owner_repo`` names when `raw` is a foreign-landed row, else ``()``.

    Foreign-landed: an open, undeferred row with no write declaration of its own (``writes``,
    ``writes_under``, ``artifact_outputs``, ``scratch_outputs``, ``runtime_writes`` all empty or
    absent) and at least one execution gate (row-level plus `extra_gates`; ``blocks: ac-closure``
    entries are ignored), every one of which is ``requires: landed-work``, owned by a repo other
    than the one rooted at `root` (an unregistered owner counts as another repo), and cleared by
    ``cleared: true`` or a receipt on disk. Such a row stands for work the owner repo landed: it is
    never dispatched here and counts as landed for its dependents. Without `root` the run's own
    repo is unknown, so no row qualifies. No process is spawned."""
    if (
        root is None
        or raw.get("disposition") in NON_DISPATCHABLE_DISPOSITIONS
        or raw.get("deferred") is True
        or raw.get("deferred_until")
        or any(raw.get(k) for k in _OWN_FILE_KEYS)
    ):
        return ()
    own_gate = raw.get("external_gate")
    if own_gate is None:
        entries: list = []
    elif isinstance(own_gate, list):
        entries = list(own_gate)
    else:
        return ()
    entries.extend(extra_gates)
    execution = []
    for entry in entries:
        if not isinstance(entry, dict):
            return ()
        if entry.get("blocks") == _GATE_BLOCKS_AC_CLOSURE:
            continue
        owner = entry.get("owner_repo")
        if entry.get("requires") != "landed-work" or not isinstance(owner, str) or not owner:
            return ()
        if entry.get(_GATE_CLEARED_KEY) is not True and not _receipt_clears(entry, root):
            return ()
        execution.append(entry)
    if not execution:
        return ()
    from coordinator_core.ops.dispatch_emit.cross_repo_write_refusal import own_gate_owners

    owners = {e["owner_repo"] for e in execution}
    if owners & own_gate_owners([{"external_gate": execution}], root):
        return ()
    return tuple(sorted(owners))


def _foreign_landed_map(rows, gates: dict, root: Optional[Path]) -> dict:
    """``{row id: owners}`` over `rows` (raw dicts) for each foreign-landed row, `gates` being the
    plan's frontmatter gates by row id."""
    out: dict = {}
    for raw in rows:
        if isinstance(raw, dict) and isinstance(raw.get("id"), str):
            owners = foreign_landed_owners(raw, tuple(gates.get(raw["id"], ())), root)
            if owners:
                out[raw["id"]] = owners
    return out


def _foreign_landed_in_plan(plan_text: str, rows, root: Optional[Path]) -> dict:
    """``_foreign_landed_map`` reading the frontmatter gates from `plan_text`; ``{}`` when they are
    ambiguous (no row is then called landed)."""
    if root is None:
        return {}
    try:
        gates = _frontmatter_external_gates(plan_text, {r["id"] for r in rows if isinstance(r, dict) and r.get("id")})
    except AmbiguousExternalGateError:
        return {}
    return _foreign_landed_map(rows, gates, root)


class SpineReadError(ValueError):
    """Raised when the plan's `` ```yaml plan-tasks `` block cannot be read.

    Covers every non-LOCATED outcome from ``load_rows`` (ABSENT, MALFORMED)
    — this module does not attempt to emit against a spine it could not
    locate or parse.

    ``row_id`` / ``field`` read the offending row and field off the message
    (``row 'X' declares <field>:`` / ``row 'X' <field>:``); None when absent.
    """

    @property
    def row_id(self) -> Optional[str]:
        m = re.search(r"row ('[^']*'|\"[^\"]*\")", str(self))
        return m.group(1)[1:-1] if m else None

    @property
    def field(self) -> Optional[str]:
        m = re.search(r"\bdeclares ([a-z_]+):", str(self)) or re.search(r"row \S+ ([a-z_]+):", str(self))
        if m:
            return m.group(1)
        return "reads_at_head/reads" if isinstance(self, ContradictoryReadDeclarationError) else None


class MemoRowNoReceiverError(SpineReadError):
    """A dispatchable, unsent memo-send row names no ``memo_to:`` receiver."""


class MemoRowNoReceiptError(SpineReadError):
    """A memo-send row names no slug: no outbox topic on its surface/writes and no ``receipt:``."""


class UnknownDispositionError(SpineReadError):
    """Raised when a row's ``disposition`` is not a value the schema defines.

    The exclusion filter tests membership in
    ``NON_DISPATCHABLE_DISPOSITIONS``, so before this check every
    unrecognized value read as dispatchable by falling through it. That is a
    fail-OPEN on exactly the authoring mistake a reconciliation pass invites:
    an operator marking finished rows reaches for a plausible word (`done`,
    `complete`, `shipped`), the schema rejects it, but nothing on the emit
    path validates and the row dispatches anyway. Observed outcome
    (example-retrieval-repo-ue-addon, 2026-08-20): a wave map covering already-executed
    chunks -- a well-intentioned reconciliation landing in the same place as
    no reconciliation at all, and worse than a stale-but-honest `open`
    because its author believes it was handled.

    Refusing is deliberate, over treating an unknown value as
    non-dispatchable. Silently excluding fails CLOSED -- safe for this run,
    but it drops real work with no signal, and an author who typoed one row
    would get a quietly narrower wave instead of a correction. The refusal
    names the row, the value, and the legal set, so the fix is readable off
    the error rather than out of the schema.
    """


class DanglingDependencyError(SpineReadError):
    """Raised when a ``depends_on[].chunk`` referent has no matching row id (AC6).

    Reserved for a WELL-FORMED edge (an object carrying a ``chunk`` key)
    whose value genuinely resolves to nothing in this spine's row-id set.
    A malformed edge — not an object, or an object with no ``chunk`` key
    at all — is never routed here; see ``MalformedDependencyEdgeError``.

    Extends ``SpineReadError`` (not bare ``ValueError``) so a caller that
    catches ``SpineReadError`` around ``read_spine`` — e.g.
    ``plan_assemble.predicates.composition_graph``'s ``chunk_overlap`` and
    ``path_rename_or_move``, which degrade to ``undetermined(...)`` on any
    unreadable spine — degrades gracefully on a dangling edge exactly as it
    already does on an absent/malformed spine block, instead of raising
    uncaught. A dangling referent is still a real authoring defect (AC6
    keeps raising it), but it is a spine-content defect the same class as
    every other one this module fails loud on, not a reason to crash a
    predicate that has no way to fix the plan file it is reading.
    """


class MalformedDependencyEdgeError(SpineReadError):
    pass


class DanglingPlanDependencyError(SpineReadError):
    """A ``depends_on_plan`` edge whose predecessor can never land: the plan
    file is absent (moved terminal), escapes the repo, the named row is not in
    its spine, or the row reached a terminal non-``coded`` disposition. Waiting
    on it would withhold the dependent row forever."""


class InvalidFieldTypeError(SpineReadError):
    pass


class UndeclaredGateKeyError(SpineReadError):
    pass


class InvalidChangeKindError(SpineReadError):
    """A row's ``change_kind`` is present but not a member of the plan-tasks schema enum."""


_PLAN_TASKS_SCHEMA = (
    Path(__file__).resolve().parents[2] / "frontmatter" / "schemas" / "plan-tasks.schema.json"
)


@functools.lru_cache(maxsize=4)
def _members_at(schema_path: str, mtime_ns: int, size: int) -> frozenset:
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    return frozenset(schema["properties"]["change_kind"]["enum"])


def change_kind_members() -> frozenset:
    """The closed ``change_kind`` enum, read from plan-tasks.schema.json (never copied).

    Memoised on the schema file's (mtime, size) so a long-lived engine sees an
    enum edited after it loaded, as a fresh process does.
    """
    st = _PLAN_TASKS_SCHEMA.stat()
    return _members_at(str(_PLAN_TASKS_SCHEMA), st.st_mtime_ns, st.st_size)


class InvalidRowIdError(SpineReadError):
    """Raised when a spine row's ``id`` is missing, non-string, or a
    duplicate of another row's ``id`` in the same spine.

    ``wave_map.
    _predecessors`` keys its predecessor dict by ``id``; a duplicate or
    missing id silently collapses two rows into one dict entry rather than
    raising, corrupting the predecessor graph and producing a wrong wave
    order with no error at all. ``spine_read`` is where every other
    row-shape guarantee (AC2 UNDECLARED, AC6 dangling depends_on, scalar
    writes:/reads:) is already established and enforced once for every
    downstream consumer, so id presence/uniqueness belongs here rather than
    as an ad hoc check duplicated in ``wave_map`` (and any future consumer
    of ``read_spine``'s output).
    """


class FileShapedPrefixError(SpineReadError):
    pass


class AmbiguousExternalGateError(SpineReadError):
    pass


class ContradictoryReadDeclarationError(InvalidFieldTypeError):
    """Raised when a row names the same path in both ``reads_at_head:``
    (never orders) and ``consumes:``/``reads:`` (orders) — D5.

    A subclass of ``InvalidFieldTypeError`` (the module's existing
    field-type refusal), not a bare ``SpineReadError``: the two declarations
    disagree about whether the same path orders this row, and there is no
    way to pick a side that would not silently discard the author's other
    declaration.
    """


def _row_family_dispatch(raw: dict, row_id: str, writes, plan_path) -> tuple:
    """Return ``(agent_type, body_prefix)`` for a row naming a non-claude ``family``, else ``(None, "")``.

    An unknown family, or one beside an explicit ``agent_type``, is refused.
    """
    try:
        family = stage_family.resolve(raw.get("family"))
    except ValueError as exc:
        raise InvalidFieldTypeError(f"row {row_id!r}: {exc}") from exc
    if family == "claude":
        return None, ""
    if raw.get("agent_type"):
        raise InvalidFieldTypeError(
            f"row {row_id!r} declares family {family!r} and agent_type {raw['agent_type']!r}; "
            "the family names the runner, so keep one"
        )
    paths = [w for w in writes if isinstance(w, str)] if isinstance(writes, list) else []
    # The scratch dir carries `RUN_ID_TOKEN`; `ask_stage.stage` substitutes it, nothing on this path does.
    brief = stage_family.runner_brief(
        family,
        "write" if paths else "other",
        Path(plan_path).as_posix(),
        stage_family.family_scratch_dir(row_id),
        paths,
    )
    return stage_family.RUNNER_AGENT, brief + "\n"


_STAGE_ROLES = ("scout", "research", "review")


def _row_stage_role(raw: dict, row_id: str) -> Optional[str]:
    """Return the row's ``stage_role`` (scout|research|review) or None when absent.

    An unknown role, or one beside ``family``, is refused. Routing waits for the
    run's opt-in, so the role changes neither ``agent_type`` nor ``body`` here.
    """
    role = raw.get("stage_role")
    if role is None or role == "":
        return None
    if not isinstance(role, str) or role not in _STAGE_ROLES:
        raise InvalidFieldTypeError(
            f"row {row_id!r}: unknown stage_role {role!r}; expected one of "
            f"{'|'.join(_STAGE_ROLES)}"
        )
    if raw.get("family") not in (None, ""):
        raise InvalidFieldTypeError(
            f"row {row_id!r} declares stage_role {role!r} and family {raw['family']!r}; "
            "the family names the runner, so keep one"
        )
    return role


class EmitterRow(NamedTuple):
    """One normalized task-spine row for the dispatch-emit pipeline.

    ``agent_type``/``agent_model`` (state/sizings/2026-09-05-a-plan-row-can-
    name-the-agent-that-runs.yaml; plan-tasks.schema.json 1.13.0) are the
    optional per-row overrides ``wave_map.build_waves`` reads off this row
    via ``getattr`` into ``WaveRow`` and ``emit.py``'s ``_row_agent_type``/
    ``_model_opt`` resolve at emit time. Read tolerantly here, matching
    every field on this row but the four fail-loud ones (module docstring):
    a malformed value is `emit.py`'s ``MalformedAgentOverrideError`` to
    raise, not this module's — re-checking the grammar here would be a
    second place the pattern could drift from the vendored schema's own
    ``pattern``. Both default to ``None``, and a spine declaring neither key
    carries both as ``None`` here exactly as before this field existed.
    ``effort`` is read the same tolerant way and carried unjudged to ``WaveRow``.

    A non-claude ``family`` row rides to ``WaveRow`` as ``agent_type`` =
    ``stage_family.RUNNER_AGENT`` with the runner's brief fields prefixed to
    ``body``; ``WaveRow`` carries no family field of its own.

    ``body`` is carried for exactly one reader: ``emit.py``'s
    ``_row_agent_type`` asks whether a row's verification has to RUN
    something, which decides whether the agent it derives can do the row at
    all. Nothing here interprets it; it defaults to ``""`` like the other
    tolerant fields.

    ``verification_runs`` is the DECLARED answer to that same question, and
    it wins over the body when present. The author knows whether their
    verification has to run something; ``emit.py``'s
    ``_verification_requires_a_run`` can only guess it from the words they
    happened to use, and a phrasebook classifier gets better with every
    phrase it learns and never becomes correct. ``None`` means the row
    declared nothing and the prose fallback answers, which is every row
    written before this key existed.

    ``change_kind`` rides the same tolerant read for the same reason: it is
    what tells ``emit.py`` a row's WORK class, which the write path alone
    cannot answer. A ``verification`` row writing only an immutable plan body
    is un-routable — the executor is the plan-body guard's sole block target,
    the enricher's charter forbids execution-tier work — and without this
    field ``_row_agent_type`` cannot see the contradiction, so the row emits,
    dispatches, and burns a wave. Defaults to ``None``; a spine declaring no
    ``change_kind`` maps exactly as before the field existed.

    ``reads`` is the ORDERING read set (§ Design D5): the union of a row's
    declared ``consumes:`` entries and any ``reads:`` entries (``reads:`` is
    the pre-D5 spelling of the same ordering meaning, kept for back-compat
    and logged once per ``read_spine`` call — see ``read_spine``).
    ``wave_map.build_waves`` orders on this field alone and needs no change.

    ``reads_at_head`` is a SEPARATE, non-ordering read set: a path a row
    reads for its verdict at the plan's base revision, never at another
    row's write. It never contributes a wave edge. Defaults to ``()`` so
    coordinator-content-repo's ``emit-dispatch-workflow.py``, which calls ``read_spine``
    and does not know this field, is unaffected by its addition.
    """

    id: str
    title: str
    surface: str
    writes: object  # list[str], or the UNDECLARED sentinel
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
    reads_at_head: tuple = ()
    appends: tuple = ()
    memo_send: Optional[Mapping] = None
    disjoint_parallel: bool = False
    blocked_on: bool = False
    stage_role: Optional[str] = None
    acceptance: str = ""


_YAML_LOADER = SAFE_LOADER
# Above one repo's plan corpus (~300): a set check reads every plan, and a
# full clear at the limit made each read of a larger set miss.
_MEMO_LIMIT = 1024
_FM_DOCS: dict = {}
_FM_SPLITS: dict = {}
_ROWS_MEMO: dict = {}
_SCHEMA_ERRORS: dict = {}


def _remember(memo: dict, key: str, value):
    if len(memo) >= _MEMO_LIMIT:
        memo.clear()
    memo[key] = value
    return value


def split_frontmatter_memo(text: str):
    """``split_frontmatter(text)`` memoised per process by text; the result is immutable.

    One plan's text is split by its ``plan.seam_check`` plan object, its gate read and its
    edge read; the split is a pure function of the text.
    """
    try:
        return _FM_SPLITS[text]
    except KeyError:
        return _remember(_FM_SPLITS, text, split_frontmatter(text))


def load_frontmatter_doc(fm_text: str):
    """``yaml.safe_load(fm_text)`` memoised per process by text; raises ``yaml.YAMLError``.

    The returned document is shared: callers must treat it as read-only.
    """
    try:
        return _FM_DOCS[fm_text]
    except KeyError:
        return _remember(_FM_DOCS, fm_text, yaml.load(fm_text, Loader=_YAML_LOADER))


def _parse_rows(source: str) -> RowsResult:
    """``plan_tasks_render.load_rows`` with libyaml: the same LOCATED/ABSENT/MALFORMED
    contract, ~10x cheaper on a real spine (pure-Python ``safe_load`` was ~95% of the
    prep gate's cost on a large plan)."""
    located = locate_fenced_block(source)
    if located.status is not LocateStatus.LOCATED:
        return RowsResult(status=located.status, rows=[])
    try:
        rows = yaml.load(located.body, Loader=_YAML_LOADER) or []
    except yaml.YAMLError:
        return RowsResult(status=LocateStatus.MALFORMED, rows=[])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return RowsResult(status=LocateStatus.MALFORMED, rows=[])
    return RowsResult(status=LocateStatus.LOCATED, rows=[with_leg_slot(row) for row in rows])


def _schema_error_memo(source: str):
    """``check_plan_tasks_source(source)`` memoised per process by text, as a read-only mapping.

    It is a pure function of the text and, with jsonschema row validation,
    the dearest part of a spine read; a set check reads every plan.
    """
    try:
        return _SCHEMA_ERRORS[source]
    except KeyError:
        error = check_plan_tasks_source(source)
        return _remember(
            _SCHEMA_ERRORS, source, None if error is None else MappingProxyType(dict(error))
        )


def load_rows_memo(source: str):
    """Spine rows of `source`, parsed once per process per text; the result is read-only."""
    hit = _ROWS_MEMO.get(source)
    if hit is None:
        hit = _remember(_ROWS_MEMO, source, _parse_rows(source))
    return hit


def _frontmatter_external_gates(source: str, row_ids: set) -> dict:
    split = split_frontmatter_memo(source)
    if split is None:
        return {}
    try:
        doc = load_frontmatter_doc(split.fm_text)
    except yaml.YAMLError:
        return {}
    if not isinstance(doc, dict):
        return {}
    gate_list = doc.get("external_gate")
    if gate_list is None:
        return {}
    if not isinstance(gate_list, list):
        raise AmbiguousExternalGateError(
            f"plan frontmatter external_gate is {gate_list!r}, not a list "
            "of gate entries"
        )
    by_row: dict = {}
    for entry in gate_list:
        if not isinstance(entry, dict):
            raise AmbiguousExternalGateError(
                f"plan frontmatter external_gate entry {entry!r} is not a "
                "mapping; a frontmatter gate entry must be a mapping "
                "carrying row: <row id>"
            )
        row_id = entry.get("row")
        if row_id is None:
            continue
        if not isinstance(row_id, str) or row_id not in row_ids:
            raise AmbiguousExternalGateError(
                f"plan frontmatter external_gate entry {entry.get('id', entry)!r} "
                f"declares row: {row_id!r}, which does not match any row id "
                "in this plan's task spine"
            )
        by_row.setdefault(row_id, []).append(entry)
    return by_row


def frontmatter_plan_edges(source: str):
    """The plan's own frontmatter ``depends_on_plan`` list (an execution
    precondition on the whole plan), or ``None`` when it declares none."""
    split = split_frontmatter_memo(source)
    if split is None:
        return None
    try:
        doc = load_frontmatter_doc(split.fm_text)
    except yaml.YAMLError:
        return None
    return doc.get("depends_on_plan") if isinstance(doc, dict) else None


def coded_row_ids(plan_path) -> frozenset:
    """Ids of the rows whose canonical ``disposition`` is ``coded``."""
    with open(plan_path, encoding="utf-8") as handle:
        result = load_rows_memo(handle.read())
    if result.status is not LocateStatus.LOCATED:
        raise SpineReadError(
            f"plan {plan_path!r} task-spine block is {result.status.name}, not LOCATED"
        )
    return frozenset(
        raw["id"]
        for raw in map(with_canonical_disposition, result.rows)
        if isinstance(raw, dict) and raw.get("disposition") == "coded" and isinstance(raw.get("id"), str)
    )


def open_row_ids(plan_text: str) -> list:
    """Ids of spine rows neither coded nor in a closed (NON_DISPATCHABLE) disposition; empty when
    the spine is absent or unparseable."""
    result = load_rows_memo(plan_text)
    if result.status is not LocateStatus.LOCATED:
        return []
    return [
        str(r["id"])
        for r in map(with_canonical_disposition, result.rows)
        if isinstance(r, dict) and r.get("id") and r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS
    ]


def coded_or_withheld(plan_text: str, root: Optional[Path] = None) -> bool:
    """True when the plan has at least one coded row and every other row is closed or open but
    withheld (an uncleared execution ``external_gate``, or ``needs_slot: true``) or foreign-landed
    (`foreign_landed_owners`; recognised only when `root`, the run's own repo, is given): the plan
    counts as coded for its dependents. False for an absent/unparseable spine or an ambiguous gate."""
    result = load_rows_memo(plan_text)
    if result.status is not LocateStatus.LOCATED:
        return False
    rows = [with_canonical_disposition(r) for r in result.rows]
    if not rows or not all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in rows):
        return False
    try:
        gates = _frontmatter_external_gates(plan_text, {r["id"] for r in rows})
    except AmbiguousExternalGateError:
        return False
    coded = False
    for r in rows:
        disposition = r.get("disposition")
        if disposition == "coded":
            coded = True
        elif disposition in NON_DISPATCHABLE_DISPOSITIONS:
            continue
        elif r.get("needs_slot") is True:
            continue
        elif foreign_landed_owners(r, tuple(gates.get(r["id"], ())), root):
            continue
        elif not _has_uncleared_execution_gate(r, tuple(gates.get(r["id"], ()))):
            return False
    return coded


def contradictory_read_paths(reads, reads_at_head) -> list:
    """Sorted paths a row names in both the ordering set (``reads:`` /
    ``consumes:``) and ``reads_at_head:``. Non-list or unhashable input yields
    no overlap; type errors stay ``read_spine``'s to raise. The one predicate
    behind ``ContradictoryReadDeclarationError`` and the pre-emit lints."""
    try:
        return sorted(set(reads or ()) & set(reads_at_head or ()))
    except TypeError:
        return []


#: Exclusion reason of a click-through row the engine's walk leg dispatches (carried in ``walk_rows``).
WALK_REASON = "walk"
#: Exclusion reason of a walk row needing a real vendor or production: BLOCKED, never walked, still owed.
WALK_BLOCKED_HOSTED_REASON = "walk-blocked-hosted"

#: Exclusion reasons whose row is still owed, by the EM or an operator, outside the run.
#: ``withheld_by_owed_dependency`` is a row transitively behind such a root.
_OWNED_ROOT_REASONS = frozenset({"memo-send", "em-performed", "operator", WALK_BLOCKED_HOSTED_REASON})

EM_OWNED_REASONS = _OWNED_ROOT_REASONS | {"withheld_by_owed_dependency"}

_EM_RUN_ORACLE = re.compile(r"\bEM-run oracle\b", re.IGNORECASE)
_GAP_TITLE_HEAD = "Close gap: "


def em_run_oracle_text(text: object) -> bool:
    """True when `text` names an EM-run oracle: a check only the EM session can run."""
    return isinstance(text, str) and _EM_RUN_ORACLE.search(text) is not None


def is_em_run_oracle(raw: dict) -> bool:
    """True for a row whose closure is an EM-run oracle: its title names one and the row is
    em-performed or a ledger gap row (`Close gap: ` title). The engine can never execute it, so it
    holds no code row."""
    title = raw.get("title")
    return em_run_oracle_text(title) and (
        row_is_em_performed(raw) or str(title).startswith(_GAP_TITLE_HEAD)
    )


def em_owned_rows(exclusions: Optional[list]) -> list[str]:
    """`<id> (<detail>)` for each excluded row the EM or an operator still owes."""
    return [
        f"{e.get('id')} ({e.get('detail')})"
        for e in exclusions or []
        if e.get("reason") in EM_OWNED_REASONS and not e.get("predecessors_unsatisfied")
    ]


def _drop_mirror_only_gates(raw: dict) -> dict:
    """`raw` with each publish-target `external_gate` entry dropped, and its writes rewritten to the
    agent-klabauter source path, when every declared write lies under a publish-row destination of that
    owner (the files are agent-klabauter's published mirror). Any other write keeps the gate."""
    gates = raw.get("external_gate")
    writes = raw.get("writes")
    under = raw.get("writes_under")
    if not isinstance(gates, list) or not isinstance(writes, list):
        return raw
    if under is not None and not isinstance(under, list):
        return raw
    paths = [*writes, *(under or [])]
    if not paths or not all(isinstance(p, str) for p in paths):
        return raw
    from coordinator_core.git.published_tree_classification import mirror_source_path

    for owner in {g.get("owner_repo") for g in gates if isinstance(g, dict)}:
        if not isinstance(owner, str):
            continue
        mapped = [mirror_source_path(p, owner) for p in paths]
        if None in mapped:
            continue
        kept = [g for g in gates if not (isinstance(g, dict) and g.get("owner_repo") == owner)]
        out = {**raw, "external_gate": kept or None, "writes": mapped[: len(writes)]}
        if under is not None:
            out["writes_under"] = mapped[len(writes):]
        return out
    return raw


def read_spine(
    plan_path,
    exclusions: Optional[list] = None,
    keep_coded: frozenset = frozenset(),
    *,
    schema_preflight: bool = True,
    cleared_gate_owners: frozenset = frozenset(),
    in_run_plan_chunks: frozenset = frozenset(),
    landed_plan_chunks: Optional[Mapping[tuple, str]] = None,
    plan_edge_cache: Optional[dict] = None,
    plan_text: Optional[str] = None,
    walk_rows: Optional[list] = None,
) -> list[EmitterRow]:
    """Read `plan_path`'s task-spine and return normalized ``EmitterRow`` objects.

    ``walk_rows``, when a list is passed (None keeps every walk row ``em-performed``), is APPENDED with one ``{"id", "title"}`` dict per open
    click-through row (``walk_leg.contract.is_walk_row``) the walk leg dispatches; such a row is
    excluded as ``walk``, not ``em-performed``, and still holds its dependents. A hosted walk row
    is excluded as ``walk-blocked-hosted`` (an owed reason) and never listed. A walk row behind a
    blocked non-walk predecessor is excluded flagged ``predecessors_unsatisfied`` and not listed.

    ``plan_text``, when given, is the plan's text the caller already holds: it is parsed in
    place of a disk read of ``plan_path`` (which then only names the plan in messages).

    ``plan_edge_cache`` is a caller-owned dict used in place of the per-call one. Every
    slot ``resolve_plan_edge`` and ``_checkpoint_landed`` store is keyed by the target
    plan's absolute path and holds a value of (target text, repo root, HEAD) alone --
    never of the plan being read. The caller's window is ONE set-wide call at ONE HEAD.
    ``landed_plan_chunks`` is a per-call slot, so passing both raises ``ValueError``.

    ``landed_plan_chunks`` maps ``(repo-relative plan path, chunk id)`` to the checkpoint sha
    that landed it. An ``open`` row of this plan keyed there is excluded as
    ``checkpoint-landed`` and counts as satisfied, so its in-plan dependents are not held;
    a ``depends_on_plan`` chunk edge onto a keyed pair resolves unheld. ``None`` is empty.

    A foreign-landed row (``foreign_landed_owners``: no writes of its own, every execution gate a
    cleared ``landed-work`` gate owned by another repo) is excluded as ``foreign-landed`` and counts
    as satisfied, so its dependents run. It is judged on the gates as declared, before
    ``cleared_gate_owners`` drops any.

    ``in_run_plan_chunks`` names ``(repo-relative plan path, chunk id)`` pairs minted in
    the same run: a row-level ``depends_on_plan`` chunk edge onto one of them orders
    instead of withholding (the mint turns it into a ``depends_on`` edge).

    ``cleared_gate_owners`` names ``external_gate`` ``owner_repo`` values this call treats as the
    run's own repo: their gates withhold nothing. Per-call, so concurrent reads never share it.

    ``keep_coded`` names ``coded`` rows to return as rows anyway (a review of
    hand-landed work needs the row the dispatch would otherwise skip).

    ``schema_preflight=False`` skips the whole-spine schema check that only
    sharpens a malformed ``depends_on`` message; the per-row edge checks below
    still raise. For a reader over a large plan set that does not dispatch
    (``plan.seam_check``), where that check is most of the cost.

    Raises ``SpineReadError`` if the spine block is absent or malformed,
    ``InvalidRowIdError`` if any row's ``id`` is missing/non-string or
    duplicates another row's id, ``MalformedDependencyEdgeError`` if any
    ``depends_on`` entry is not an object with a ``chunk`` key,
    ``DanglingDependencyError`` if a well-formed ``depends_on[].chunk``
    does not resolve against the spine's row-id set (AC6),
    ``InvalidFieldTypeError`` if ``writes:``/``reads:``/``depends_on:`` is
    declared as a non-list value rather than a list, and
    ``UndeclaredGateKeyError`` if any row carries ``awaiting_gate`` (module
    docstring point 6).
    ``writes`` is UNDECLARED (AC2) on any row that omits the key or
    declares it present-but-empty; ``reads`` and ``depends_on`` both
    default to ``[]`` when omitted (neither carries an undeclared-vs-empty
    distinction per the schema — only ``writes`` does, per
    plan-tasks.schema.json).

    ``reads`` (§ Design D5) is the union of declared ``reads:`` and
    ``consumes:`` — both order. ``reads_at_head`` defaults to ``()`` and
    never orders. A row naming the same path in ``reads_at_head:`` and in
    ``reads:``/``consumes:`` raises ``ContradictoryReadDeclarationError``.
    Any row using the (deprecated but still-honoured) ``reads:`` key logs
    one ``logging.warning`` per ``read_spine`` call naming every such row.

    Rows whose ``disposition`` is closed (see
    ``NON_DISPATCHABLE_DISPOSITIONS``), whose ``deferred`` is ``true``, which
    carry an uncleared ``external_gate`` entry blocking ``execution`` (see
    ``_has_uncleared_execution_gate``), or which declare
    ``execution_mode: operator`` (see ``_is_operator_row``), or which name a
    ``depends_on_plan`` row not yet ``coded`` (``_unlanded_plan_edge``; a
    predecessor that can never land raises ``DanglingPlanDependencyError``) are
    excluded from the returned list — they are not dispatchable.

    ``exclusions``, when a list is passed, is APPENDED with one
    ``{"id", "reason", "detail"}`` dict per row this function drops. It is an
    out-parameter rather than a changed return type so no existing caller
    moves, and it re-reads nothing — the classification already happens here.

    Passing it is how a caller avoids a SILENT SKIP, and for
    ``execution_mode: operator`` that is not optional in spirit. A row a human
    must run, dropped without a word, is strictly worse than the mis-dispatch
    this field exists to prevent: a mis-dispatched row at least reports that
    it could not proceed, whereas a vanished one leaves a plan that reads
    fully executed with a step nobody performed. The same argument applies to
    the gate and deferral exclusions that predate this parameter, which is why
    it reports all of them rather than only the new one. An ``external_gate`` entry with
    ``blocks: ac-closure`` does NOT exclude its row — that row executes
    normally; only a named acceptance criterion stays open. depends_on
    referent resolution runs against the full row-id set before this
    exclusion, so an edge onto an excluded row never dangles.

    The two exclusion reasons are NOT interchangeable past that point. A
    closed disposition row's work is done, so a live
    row's edge onto it is satisfied — that edge is stripped from the
    surviving row's ``depends_on`` and the surviving row is otherwise
    unaffected. An uncleared execution-blocking gate is the opposite: the
    gated row's work has NOT run, so a live row's edge onto it is not
    satisfied — that row, and every row transitively depending on it, is
    itself excluded rather than edge-stripped. A row excluded for both
    reasons (closed disposition AND its own uncleared gate) resolves as
    satisfied: its work shipped, so the stale gate is bookkeeping, not a
    live blocker. A ``deferred: true`` row's work did NOT ship: a row
    depending on it, transitively, is withheld and reported with reason
    ``withheld_by_deferred_dependency``.

    (Review: staff-eng, Finding 12) The same stop-at-satisfied rule also
    governs the PASS-THROUGH case: a satisfied row's own predecessor may
    itself be gated (excluded, not satisfied), but propagation deliberately
    stops at the satisfied row rather than laundering that block onto the
    satisfied row's own dependents — its work has demonstrably already run,
    so a stale upstream gate is not their blocker either.
    """
    if plan_text is not None:
        source = plan_text
    elif captured_bytes(Path(plan_path)) is not None:
        source = read_input_text(Path(plan_path))
    else:
        with open(plan_path, encoding="utf-8") as handle:
            source = handle.read()

    result = load_rows_memo(source)
    if result.status is not LocateStatus.LOCATED:
        raise SpineReadError(
            f"plan {plan_path!r} task-spine block is {result.status.name}, not LOCATED"
        )

    raw_rows = [with_canonical_disposition(raw) for raw in result.rows]

    if schema_preflight and any(isinstance(raw, dict) and raw.get("depends_on") for raw in raw_rows):
        schema_error = _schema_error_memo(source)
        if schema_error is not None and schema_error["field"].startswith("depends_on"):
            raise MalformedDependencyEdgeError(
                f"plan {plan_path!r} spine field {schema_error['field']}: "
                f"{schema_error['error']} ({schema_error['hint']})"
            )

    seen_ids: set[str] = set()
    bad_kinds: list[str] = []
    for raw in raw_rows:
        row_id = raw.get("id")
        if not isinstance(row_id, str) or not row_id:
            raise InvalidRowIdError(f"row {raw!r} has a missing or non-string id")
        if row_id in seen_ids:
            raise InvalidRowIdError(f"duplicate row id {row_id!r} in spine")
        seen_ids.add(row_id)
        _kind = raw.get("change_kind")
        if _kind is not None and _kind not in change_kind_members():
            bad_kinds.append(f"row {row_id!r} field change_kind: {_kind!r}")
        _unknown = sorted(k for k in raw if k not in KNOWN_ROW_KEYS and k != _UNDECLARED_GATE_KEY)
        if _unknown:
            _LOGGER.warning(
                "read_spine: row %r carries key(s) %s the pipeline does not read; they are ignored",
                row_id,
                _unknown,
            )
        if _UNDECLARED_GATE_KEY in raw:
            raise UndeclaredGateKeyError(
                f"row {row_id!r} declares {_UNDECLARED_GATE_KEY!r}, which "
                "plan-tasks.schema.json does not define and no reader in "
                "this pipeline consults; the row would dispatch exactly as "
                "though unblocked. Use external_gate to declare a cross-repo "
                "blocker instead."
            )

    if bad_kinds:
        raise InvalidChangeKindError(
            "; ".join(bad_kinds)
            + f" — each not in the plan-tasks schema enum {sorted(change_kind_members())}"
        )

    row_ids = seen_ids

    frontmatter_gates = _frontmatter_external_gates(source, row_ids)
    foreign_landed = _foreign_landed_map(raw_rows, frontmatter_gates, _repo_root_of(plan_path))

    if cleared_gate_owners:

        def keep(g) -> bool:
            return not (isinstance(g, dict) and g.get("owner_repo") in cleared_gate_owners)

        raw_rows = [
            {**raw, "external_gate": [g for g in raw["external_gate"] if keep(g)] or None}
            if isinstance(raw.get("external_gate"), list)
            else raw
            for raw in raw_rows
        ]
        frontmatter_gates = {k: tuple(g for g in v if keep(g)) for k, v in frontmatter_gates.items()}

    raw_rows = [_drop_mirror_only_gates(raw) for raw in raw_rows]

    rows: list[EmitterRow] = []
    rows_using_reads: list[str] = []
    for raw in raw_rows:
        row_id = raw.get("id")
        writes = raw.get("writes")
        if writes is None:
            # Absent key AND present-but-empty value (`writes:` with no
            # scalar/list, or `writes: null`) both collapse to UNDECLARED —
            # AC2 admits exactly two states, never a third (see module
            # docstring point 1).
            writes = UNDECLARED
        elif not isinstance(writes, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares writes: as {writes!r}, not a list"
            )
        else:
            writes = _route_own_plan_body_write(writes, plan_path)
        writes_under = raw.get("writes_under")
        if writes_under is None:
            writes_under = ()
        elif not isinstance(writes_under, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares writes_under: as {writes_under!r}, not a list"
            )
        else:
            for prefix in writes_under:
                if not isinstance(prefix, str) or not prefix.endswith(("/", "\\")):
                    raise FileShapedPrefixError(
                        f"row {row_id!r} declares writes_under: entry {prefix!r}, "
                        "which does not end in a path separator. A single file "
                        "belongs in `writes:`."
                    )
            writes_under = tuple(prefix.replace("\\", "/") for prefix in writes_under)
            if writes is UNDECLARED:
                writes = []
        try:
            scratch_outputs = scratch_outputs_mod.parse(row_id, raw.get("scratch_outputs"))
        except scratch_outputs_mod.ScratchOutputError as exc:
            raise InvalidFieldTypeError(str(exc)) from exc
        try:
            artifact_outputs = artifact_outputs_mod.parse(row_id, raw.get("artifact_outputs"))
        except artifact_outputs_mod.ArtifactOutputError as exc:
            raise InvalidFieldTypeError(str(exc)) from exc
        try:
            runtime_writes = runtime_writes_mod.parse(row_id, raw.get("runtime_writes"))
        except runtime_writes_mod.RuntimeWriteError as exc:
            raise InvalidFieldTypeError(str(exc)) from exc
        declared_reads = raw.get("reads")
        if declared_reads is None:
            declared_reads = []
        elif not isinstance(declared_reads, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares reads: as {declared_reads!r}, not a list"
            )
        else:
            rows_using_reads.append(row_id)

        consumes = raw.get("consumes")
        if consumes is None:
            consumes = []
        elif not isinstance(consumes, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares consumes: as {consumes!r}, not a list"
            )

        reads_at_head = raw.get("reads_at_head")
        if reads_at_head is None:
            reads_at_head = ()
        elif not isinstance(reads_at_head, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares reads_at_head: as {reads_at_head!r}, not a list"
            )
        else:
            reads_at_head = tuple(reads_at_head)

        for field_name, entries in (("reads", declared_reads), ("consumes", consumes)):
            for entry in entries:
                if not isinstance(entry, str):
                    raise InvalidFieldTypeError(
                        f"row {row_id!r} {field_name}: entry {entry!r} is not a path string; "
                        f"write `{field_name}: [<repo-relative path>]`"
                    )

        # reads is the ordering set: declared `reads:` union `consumes:`.
        reads = list(dict.fromkeys([*declared_reads, *consumes]))

        overlap = contradictory_read_paths(reads, reads_at_head)
        if overlap:
            raise ContradictoryReadDeclarationError(
                f"row {row_id!r} declares {overlap!r} in both "
                "reads_at_head: (never orders) and consumes:/reads: (orders); "
                "a path cannot be both"
            )

        depends_on = raw.get("depends_on")
        if depends_on is None:
            depends_on = []
        elif not isinstance(depends_on, list):
            raise InvalidFieldTypeError(
                f"row {row_id!r} declares depends_on: as {depends_on!r}, not a list"
            )

        for edge in depends_on:
            if not isinstance(edge, dict) or "chunk" not in edge:
                raise MalformedDependencyEdgeError(
                    f"row {row_id!r} depends_on entry {edge!r} is not an "
                    "object with a chunk key; depends_on entries must be "
                    "shaped {chunk: <row id>, gate_kind: <kind>[, note: ...]}"
                )
            chunk = edge["chunk"]
            if chunk not in row_ids:
                raise DanglingDependencyError(
                    f"row {row_id!r} depends_on unresolvable chunk {chunk!r}"
                )

        family_agent, family_brief = _row_family_dispatch(raw, row_id, writes, plan_path)
        rows.append(
            EmitterRow(
                id=row_id,
                title=raw.get("title", ""),
                surface=raw.get("surface", ""),
                writes=writes,
                reads=reads,
                depends_on=depends_on,
                agent_type=family_agent or raw.get("agent_type"),
                agent_model=_row_agent_model(raw, row_id),
                effort=raw.get("effort"),
                body=family_brief + (raw.get("body") or ""),
                writes_under=writes_under,
                scratch_outputs=scratch_outputs,
                artifact_outputs=artifact_outputs,
                runtime_writes=runtime_writes,
                verification_runs=(
                    raw["verification_runs"]
                    if isinstance(raw.get("verification_runs"), bool)
                    else None
                ),
                change_kind=raw.get("change_kind"),
                reads_at_head=reads_at_head,
                appends=(
                    tuple(p for p in raw["appends"] if isinstance(p, str))
                    if isinstance(raw.get("appends"), list)
                    else ()
                ),
                memo_send=memo_draft_fields(raw)[0] if memo_row_dispatchable(raw) else None,
                disjoint_parallel=raw.get("disjoint_parallel") is True,
                blocked_on=bool(raw.get("blocked_on")),
                stage_role=_row_stage_role(raw, row_id),
                acceptance=raw["acceptance"] if isinstance(raw.get("acceptance"), str) else "",
            )
        )

    if rows_using_reads:
        _LOGGER.warning(
            "read_spine: row(s) %s use the deprecated reads: key; reads: "
            "still orders (kept for back-compat), but new rows should use "
            "consumes: (orders) or reads_at_head: (never orders) instead",
            ", ".join(rows_using_reads),
        )

    satisfied_ids: set[str] = set()
    blocked_ids: set[str] = set()
    deferred_ids: set[str] = set()
    plan_edge_root: Optional[Path] = None
    if plan_edge_cache is None:
        plan_edge_cache = {}
    elif landed_plan_chunks:
        raise ValueError("plan_edge_cache cannot be shared with landed_plan_chunks")
    landed_map = dict(landed_plan_chunks or {})
    own_plan_rel: Optional[str] = None
    if landed_map:
        plan_edge_cache[_LANDED_PLAN_CHUNKS_KEY] = landed_map
        _own_root = _repo_root_of(plan_path)
        if _own_root is not None:
            try:
                own_plan_rel = Path(plan_path).resolve().relative_to(_own_root.resolve()).as_posix()
            except ValueError:
                own_plan_rel = None
    plan_level_edges = frontmatter_plan_edges(source)
    if plan_level_edges or any(
        isinstance(raw, dict) and raw.get("depends_on_plan") for raw in raw_rows
    ):
        plan_edge_root = _repo_root_of(plan_path)
    plan_level_hold = unlanded_plan_edges(
        "plan frontmatter", plan_level_edges, plan_edge_root, plan_edge_cache
    )
    if walk_rows is not None and exclusions is None:
        exclusions = []
    walk_found: list = []
    discharges: Optional[dict] = None
    met_legs: Optional[dict] = None
    premise_state: Optional[tuple] = None
    source_memo_resolved: Optional[str] = None
    box_flat: Optional[dict] = None
    box_flat_read = False
    for raw in raw_rows:
        disposition = raw.get("disposition")
        deferred = raw.get("deferred") is True or bool(raw.get("deferred_until"))
        inbound_close = (
            inbound_close_path(raw)
            if disposition not in NON_DISPATCHABLE_DISPOSITIONS and deferred is not True
            else None
        )
        forbidden_span = forbidden_sole_act(raw)
        em_capability = em_only_capability(raw)
        em_performed = _row_em_performed(raw, inbound_close)
        publication_cmd = publication_command(raw) if em_performed else None
        publication_only = publication_sole_act(raw) and raw.get("walk") is not True
        memo_slug = None
        memo_delivered = False
        memo_owed = False
        if (
            _is_memo_send_row(raw)
            and disposition not in NON_DISPATCHABLE_DISPOSITIONS
            and deferred is not True
        ):
            slug = memo_row_slug(raw)
            if slug is None and (raw.get("performer") == "em" or _is_receiver_inbox_surface(raw)):
                memo_owed = True
            elif slug is None:
                raise MemoRowNoReceiptError(
                    f"row {raw.get('id')!r} is a memo-send row but names no memo "
                    "topic: stage the draft at .coordinator-local/memo-outbox/<slug>.md "
                    "on surface:/writes:, or declare receipt: "
                    ".coordinator-local/memo-outbox/sent/<slug>.md"
                )
            else:
                memo_slug = slug
                memo_delivered = memo_receipt_exists(_repo_root_of(plan_path), slug)
                to = raw.get("memo_to")
                if not memo_delivered and (not isinstance(to, str) or not to.strip()):
                    raise MemoRowNoReceiverError(
                        f"row {raw.get('id')!r} is a memo-send row but names no memo_to: "
                        "add `memo_to: <receiver>` to the row"
                    )
                if not memo_delivered and memo_row_dispatchable(raw):
                    memo_slug = None
        unbuilt_writes = (
            _unbuilt_non_memo_writes(raw, _repo_root_of(plan_path))
            if (memo_owed or memo_slug is not None or memo_delivered) and em_performed
            else ()
        )
        if unbuilt_writes:
            memo_owed = False
            memo_slug = None
            memo_delivered = False
        em_discharged = None
        if discharges is None:
            from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

            discharges = read_em_discharges(Path(plan_path))
        entry = discharges.get(raw.get("id"))
        if entry is not None:
            if em_discharge_eligible(raw, tuple(frontmatter_gates.get(raw.get("id"), ())), entry):
                em_discharged = (
                    entry.get("recorded_at") if isinstance(entry, dict) else None
                ) or "(no timestamp)"
        em_leg_met = None
        if em_discharged is None and em_performed:
            if met_legs is None:
                from coordinator_core.ops.dispatch_emit.em_leg_met import met_em_legs

                met_legs = met_em_legs(source, Path(plan_path))
            _met = met_legs.get(raw.get("id"))
            if _met is not None:
                em_leg_met = _met.get("recorded_at") or "(no timestamp)"
        own_landed_sha = (
            landed_map.get((own_plan_rel, raw.get("id")))
            if own_plan_rel is not None and disposition in (None, "open")
            else None
        )
        premise_close = None
        if (
            disposition not in NON_DISPATCHABLE_DISPOSITIONS
            and own_landed_sha is None
            and any(
                isinstance(e, dict) and e.get("gate_kind") == "epistemic-premise"
                for e in (raw.get("depends_on") if isinstance(raw.get("depends_on"), list) else ())
            )
        ):
            if premise_state is None:
                from coordinator_core.ops.dispatch_emit.premise_gate import plan_opted_in, read_premise_verdicts

                verdicts = read_premise_verdicts(Path(plan_path))
                by_id = {
                    r.get("id"): (
                        {**r, "disposition": "coded"}
                        if own_plan_rel is not None and (own_plan_rel, r.get("id")) in landed_map
                        else r
                    )
                    for r in raw_rows
                }
                premise_state = (verdicts, by_id, plan_opted_in(Path(plan_path)))
            premise_close = _premise_close_for(raw, premise_state[1], premise_state[0], premise_state[2])
            if premise_close is None:
                _apply_derived_writes(rows, raw, premise_state[1], premise_state[0])
        plan_hold = None
        if not (
            disposition in NON_DISPATCHABLE_DISPOSITIONS
            or own_landed_sha is not None
            or deferred is True
            or em_performed
        ):
            plan_hold = plan_level_hold or _unlanded_plan_edge(
                _without_in_run_edges(raw, in_run_plan_chunks),
                plan_path,
                plan_edge_root,
                plan_edge_cache,
            )
        if disposition is not None and disposition not in KNOWN_DISPOSITIONS:
            raise UnknownDispositionError(
                f"row {raw.get('id')!r} has disposition {disposition!r}, which is "
                "not a value plan-tasks.schema.json defines: refusing rather than "
                "treating it as dispatchable (legal values: "
                f"{', '.join(sorted(KNOWN_DISPOSITIONS))}). A row that shipped in "
                "a commit is 'coded'."
            )
        box_withhold = None
        if box_requirements.parse(raw) is not None:
            if not box_flat_read:
                box_flat_read = True
                try:
                    box_flat = box_requirements._read_strict()
                except Exception:  # noqa: BLE001 - check() re-reads and reports the advisory
                    box_flat = None
            box = box_requirements.check(raw, box_flat)
            box_withhold = box.withhold
            if box.advisory:
                _LOGGER.warning("read_spine: row %r: %s", raw.get("id"), box.advisory)
        if exclusions is not None:
            _reason = None
            if disposition in NON_DISPATCHABLE_DISPOSITIONS:
                _reason = ("disposition", "disposition: %s" % disposition)
            elif own_landed_sha is not None:
                _reason = ("checkpoint-landed", "landed by checkpoint %s" % str(own_landed_sha)[:10])
            elif raw.get("id") in foreign_landed:
                _reason = (
                    FOREIGN_LANDED_REASON,
                    "landed in %s: its landed-work gates are cleared; nothing to dispatch here"
                    % ", ".join(foreign_landed[raw["id"]]),
                )
            elif _has_uncleared_execution_gate(
                raw, tuple(frontmatter_gates.get(raw.get("id"), ())), _repo_root_of(plan_path)
            ):
                # Ahead of deferred/em-performed/operator: a gated row of any
                # mode must reach the gate ledger (StageManifest.gated).
                _reason = ("external_gate", "uncleared external_gate blocking execution")
            elif box_withhold is not None:
                _reason = (
                    box_withhold[0],
                    box_withhold[1].replace("EM STEP:", "EM STEP (%s):" % box_withhold[0], 1),
                )
            elif deferred is True:
                _reason = (
                    "deferred",
                    "deferred: true" if raw.get("deferred") is True else "deferred_until hold",
                )
            elif em_discharged is not None:
                _reason = ("em-discharged", "EM discharge recorded %s" % em_discharged)
            elif em_leg_met is not None:
                _reason = ("em-leg-met", "EM leg evidence recorded %s" % em_leg_met)
            elif premise_close is not None and premise_close.get("verdict") == "widened":
                _reason = (
                    "premise-widened",
                    "premise %s confirmed this row but widened the scope (ref %s): %s. Not closed, not "
                    "dispatched: the EM amends the plan to cover it, then re-records the premise `yes`"
                    % (
                        premise_close["chunk"],
                        premise_close.get("ref") or "none",
                        premise_close.get("added_scope") or "added scope unrecorded",
                    ),
                )
            elif premise_close is not None:
                _reason = (
                    "premise-false",
                    "premise %s recorded %s (ref %s): closes wont_do, no executor dispatched"
                    % (premise_close["chunk"], premise_close["verdict"], premise_close.get("ref") or "none"),
                )
            elif unbuilt_writes:
                _reason = (
                    "em-performed",
                    "EM: perform the row; the memo is one step, not the row. Its non-memo writes "
                    "do not exist yet (%s); close it on those committed writes, never on the memo"
                    % ", ".join(unbuilt_writes),
                )
            elif memo_delivered:
                _reason = (
                    "memo-delivered",
                    "memo already sent: sender-side receipt exists at "
                    ".coordinator-local/memo-outbox/sent/%s.md" % memo_slug,
                )
            elif memo_slug is not None:
                _reason = (
                    "memo-send",
                    "EM: send %s -- run `cross-repo-memo send %s`; the row closes "
                    "on .coordinator-local/memo-outbox/sent/%s.md, not on a claim; %s"
                    % (memo_slug, memo_slug, memo_slug, memo_close_route(str(raw.get("id")), memo_slug)),
                )
            elif memo_owed:
                _reason = (
                    "memo-send",
                    "EM: this memo-send row names no memo slug and was NOT sent; declare "
                    "receipt: .coordinator-local/memo-outbox/sent/<slug>.md, send it, then %s"
                    % memo_close_route(str(raw.get("id")), None),
                )
            elif inbound_close is not None:
                if source_memo_resolved is None:
                    from coordinator_core.ops.dispatch_emit.source_memo_ref import resolve_source_memo

                    root = _repo_root_of(plan_path)
                    source_memo_resolved = (
                        resolve_source_memo(root, str(plan_path)) if root is not None else None
                    ) or ""
                if source_memo_resolved == inbound_close:
                    _reason = (
                        "memo-lifecycle",
                        "the close-out memo-lifecycle leg resolves %s against the landed sha; "
                        "nothing to dispatch or send" % inbound_close,
                    )
                else:
                    _reason = (
                        "em-performed",
                        "EM: set plan frontmatter source_memo to %s so the close-out "
                        "memo-lifecycle leg resolves it; nothing to send" % inbound_close,
                    )
            elif _is_operator_row(raw):
                _reason = (
                    "operator",
                    "execution_mode: operator — a human must run this row; it "
                    "was NOT dispatched and has NOT been done; once it is run, "
                    "release it with `coordinator-invoke plan.tasks.mutate` "
                    "(verb resolve, plan_path, id, disposition coded, disposition_ref <sha>)",
                )
            elif em_performed and not publication_only and classify_live_leg(raw) is not None:
                _reason = (
                    LIVE_MEASURE_REASON,
                    "live-measure leg: the run's live-measure stage restarts the serve and runs the "
                    "measure command; it is not an EM-owned row",
                )
            elif walk_rows is not None and em_performed and not publication_only and is_walk_row(raw) and is_hosted_row(raw):
                _reason = (
                    WALK_BLOCKED_HOSTED_REASON,
                    "BLOCKED: the walk needs a real external vendor or production, so the walk leg "
                    "never passes it; EM: perform it, then run `coordinator-invoke plan.tasks.mutate` "
                    "(verb em-discharge, plan_path, id, text)",
                )
            elif walk_rows is not None and em_performed and not publication_only and is_walk_row(raw):
                _reason = (
                    WALK_REASON,
                    "walk leg: the run's trailing walk wave drives the click-through and em-discharges on PASS",
                )
                walk_found.append({"id": raw.get("id"), "title": raw.get("title") or ""})
            elif em_performed:
                if raw.get("performer") == "em" and (publication_cmd is None or forbidden_span is not None):
                    _lead = "EM: perform it"
                elif forbidden_span is not None:
                    _lead = f"EM: its only act is an agent-forbidden command (`{forbidden_span}`); perform it"
                elif publication_cmd is not None:
                    _lead = f"EM: perform it; its git command is `{publication_cmd}`"
                elif publication_only:
                    _lead = "EM: it is a commit or push only the EM may make, and not a plain one; read the row, then perform it"
                elif em_capability is not None:
                    _lead = f"EM: it is blocked on `{em_capability}`, which only the EM session has; perform it"
                else:
                    _lead = "EM: perform it"
                _reason = (
                    "em-performed",
                    f"{_lead}, then run `coordinator-invoke plan.tasks.mutate` "
                    "(verb em-discharge, plan_path, id, text)",
                )
            elif plan_hold is not None:
                _reason = ("depends_on_plan", plan_hold)
            elif (em_half := em_run_acceptance_half(raw)) is not None:
                _reason = (
                    "em-performed",
                    f"EM: run {em_half} after the code lands; then "
                    "plan.tasks.mutate em-discharge " + str(raw.get("id")),
                )
            if _reason is not None:
                entry = {"id": raw.get("id"), "reason": _reason[0], "detail": _reason[1]}
                if _reason[0] == "premise-false":
                    entry["premise_close"] = premise_close
                exclusions.append(entry)

        if (
            disposition in NON_DISPATCHABLE_DISPOSITIONS
            or own_landed_sha is not None
            or raw.get("id") in foreign_landed
            or memo_delivered
            or em_discharged is not None
            or em_leg_met is not None
        ):
            satisfied_ids.add(raw.get("id"))
        elif premise_close is not None:
            blocked_ids.add(raw.get("id"))
        elif em_performed:
            # Not dispatched, and not done: an open EM row (a premise probe, a
            # memo not yet sent) holds its dependents until it is resolved.
            blocked_ids.add(raw.get("id"))
        elif deferred is True:
            deferred_ids.add(raw.get("id"))
            blocked_ids.add(raw.get("id"))
        elif (
            _has_uncleared_execution_gate(
                raw, tuple(frontmatter_gates.get(raw.get("id"), ())), _repo_root_of(plan_path)
            )
            or _is_operator_row(raw)
            or box_withhold is not None
            or plan_hold is not None
        ):
            blocked_ids.add(raw.get("id"))

    dependents: dict[str, list[str]] = {}
    for row in rows:
        for edge in row.depends_on:
            if not isinstance(edge, dict):
                continue
            chunk = edge.get("chunk")
            if isinstance(chunk, str) and chunk:
                dependents.setdefault(chunk, []).append(row.id)

    # Restated from coordinator-content-repo emit-dispatch-workflow.py's
    # `_transitive_gate_closure` (commit aee52a6a5): a row excluded here not
    # because it carries a gate/operator mode itself, but because it
    # `depends_on`, directly or through a chain, a row this loop already
    # blocked, gets NO `exclusions` entry from the classification loop above
    # -- that loop runs once, before this propagation, and only ever sees the
    # row's own fields. Left unreported, such a row is silently absent from
    # both the dispatched output AND the exclusions ledger, indistinguishable
    # from a row that never existed. `transitive_root` records, for every
    # row blocked ONLY by this propagation, the direct predecessor edge that
    # blocked it, so the appended entry can name the full chain back to the
    # root row, whose own `exclusions` entry supplies the tail's real reason
    # (an uncleared gate, operator mode, or an EM-owed row).
    transitive_root: dict[str, str] = {}
    # Row -> the path whose withheld writer blocked it, for hops that came from
    # `consumes:` rather than `depends_on`. A consumer dispatched beside its
    # withheld producer reads a file that does not exist yet.
    consumed_via: dict[str, str] = {}
    consumers_of = _consume_edges(rows, frozenset(satisfied_ids))
    # An EM-run oracle verifies code; it cannot gate the code, which the engine lands while the
    # oracle stays open for met_by crediting.
    oracle_ids = {
        raw.get("id")
        for raw in raw_rows
        if raw.get("id") in blocked_ids and is_em_run_oracle(raw)
    }
    code_row_ids = {raw.get("id") for raw in raw_rows if code_deliverable(raw)}
    frontier = list(blocked_ids)
    while frontier:
        current = frontier.pop()
        hops = [(d, None) for d in dependents.get(current, ())]
        hops += [(d, path) for d, path in consumers_of.get(current, ())]
        for dependent_id, path in hops:
            if dependent_id in satisfied_ids or dependent_id in blocked_ids:
                continue
            if current in oracle_ids and dependent_id in code_row_ids:
                continue
            blocked_ids.add(dependent_id)
            transitive_root[dependent_id] = current
            if path is not None:
                consumed_via[dependent_id] = path
            frontier.append(dependent_id)

    if exclusions is not None and transitive_root:
        already_reported = {entry.get("id") for entry in exclusions}
        root_entries = {entry.get("id"): entry for entry in exclusions}
        for row_id in transitive_root:
            if row_id in already_reported:
                continue
            chain = [row_id]
            cur = row_id
            while cur in transitive_root:
                cur = transitive_root[cur]
                chain.append(cur)
            if row_id in consumed_via:
                exclusions.append(
                    {
                        "id": row_id,
                        "reason": "withheld_by_consumed_path",
                        "detail": (
                            f"withheld: consumes {consumed_via[row_id]} written by "
                            f"withheld {chain[1]}"
                            + (f"; root {chain[-1]} is withheld" if len(chain) > 2 else "")
                        ),
                    }
                )
                continue
            if chain[-1] in deferred_ids:
                exclusions.append(
                    {
                        "id": row_id,
                        "reason": "withheld_by_deferred_dependency",
                        "detail": (
                            "withheld: depends_on -> "
                            + " -> ".join(chain[1:])
                            + f"; root {chain[-1]} is deferred, not delivered"
                        ),
                    }
                )
                continue
            root_entry = root_entries.get(chain[-1])
            root_reason = root_entry.get("reason") if root_entry else None
            if root_reason in _OWNED_ROOT_REASONS:
                reason = "withheld_by_owed_dependency"
            elif root_reason == "external_gate":
                reason = "transitive_gate_closure"
            else:
                # depends_on_plan roots (or an unresolved root): reaches neither `gated` nor `owed`.
                reason = "withheld_by_held_dependency"
            exclusions.append(
                {
                    "id": row_id,
                    "reason": reason,
                    "root": chain[-1],
                    "root_reason": root_reason,
                    "detail": (
                        "transitively gated via depends_on -> "
                        + " -> ".join(chain[1:])
                        + _closure_root_tail(chain[-1], root_entry)
                    ),
                }
            )

    if exclusions is not None:
        _mark_not_yet_owed(exclusions, rows, blocked_ids)

    if walk_found:
        walk_ids = {w["id"] for w in walk_found}
        edges = {row.id: row.depends_on for row in rows}
        ready = []
        for walk in walk_found:
            behind = [
                e.get("chunk")
                for e in edges.get(walk["id"], ())
                if isinstance(e, dict) and e.get("chunk") in blocked_ids and e.get("chunk") not in walk_ids
            ]
            if behind:
                for entry in exclusions or ():
                    if entry.get("id") == walk["id"]:
                        entry["predecessors_unsatisfied"] = True
            else:
                ready.append(walk)
        if walk_rows is not None:
            walk_rows.extend(ready)

    satisfied_ids -= keep_coded
    excluded_ids = satisfied_ids | blocked_ids
    dispatchable_rows = [row for row in rows if row.id not in excluded_ids]
    released_ids = satisfied_ids | oracle_ids
    for i, row in enumerate(dispatchable_rows):
        if not row.depends_on:
            continue
        stripped = [
            edge
            for edge in row.depends_on
            if not (isinstance(edge, dict) and edge.get("chunk") in released_ids)
        ]
        if len(stripped) != len(row.depends_on):
            dispatchable_rows[i] = row._replace(depends_on=stripped)

    return dispatchable_rows


def _mark_not_yet_owed(exclusions: list, rows: list, blocked_ids: set) -> None:
    """Flag ``predecessors_unsatisfied`` on each EM-owned exclusion that cannot be acted on yet.

    An owed row (or a row withheld behind an owed root) is not owed now while its own
    ``depends_on`` predecessors are still blocked: a close-out memo behind undelivered work
    cannot be sent first. ``em_owned_rows`` skips flagged entries."""
    preds = {
        row.id: [
            e.get("chunk")
            for e in row.depends_on
            if isinstance(e, dict) and isinstance(e.get("chunk"), str)
        ]
        for row in rows
    }
    for entry in exclusions:
        reason = entry.get("reason")
        if reason in _OWNED_ROOT_REASONS:
            owner = entry.get("id")
        elif reason == "withheld_by_owed_dependency":
            owner = entry.get("root")
        else:
            continue
        if any(p in blocked_ids for p in preds.get(owner, ())):
            entry["predecessors_unsatisfied"] = True


def _closure_root_tail(root_id: str, entry: Optional[dict]) -> str:
    """The `transitive_gate_closure` detail tail naming why the root row blocks, by its own exclusion reason."""
    reason = entry.get("reason") if entry else None
    if reason == "external_gate":
        return f"; root {root_id} carries an uncleared external_gate"
    if reason == "operator":
        return f"; root {root_id} is execution_mode: operator"
    if reason in ("em-performed", "memo-send"):
        return f"; root {root_id} is owed by the EM ({entry.get('detail') or reason}), not gated"
    if reason:
        return f"; root {root_id} is held ({reason}: {entry.get('detail') or 'no detail'})"
    return f"; root {root_id} is held"


def _consume_edges(rows: list, satisfied: frozenset = frozenset()) -> dict:
    """Writer row id -> [(consumer row id, path)] for every `consumes:` read of
    a path another row writes. Paths every writer only `appends:` to derive no
    edge (the `wave_map` derived-edge rule), so a hub-file reader is not held.

    Only a writer ordered BEFORE the consumer holds it: a writer the consumer
    transitively precedes by `depends_on`, or (absent a declared order) one
    later in row order, derives no edge. A `satisfied` (coded) writer ordered
    before the consumer satisfies that consumption outright."""
    from coordinator_core.ops.dispatch_emit.wave_map import (
        _append_only_paths,
        _declared_closure,
        _is_ancestor,
        _normalize_path,
    )

    exempt = _append_only_paths(rows)
    position = {row.id: i for i, row in enumerate(rows)}
    declared_preds = {
        row.id: {
            e["chunk"]
            for e in row.depends_on
            if isinstance(e, dict) and e.get("chunk") in position
        }
        for row in rows
    }
    closure = _declared_closure(declared_preds)

    def ordered_before(writer_id: str, consumer_id: str) -> bool:
        if writer_id in closure[consumer_id]:
            return True
        if consumer_id in closure[writer_id]:
            return False
        return position[writer_id] < position[consumer_id]

    writers: list = []
    for row in rows:
        if row.writes is UNDECLARED or not isinstance(row.writes, list):
            continue
        writers.append(
            (
                row.id,
                {_normalize_path(p) for p in row.writes},
                [_normalize_path(p) for p in row.writes_under],
            )
        )
    out: dict = {}
    for row in rows:
        for raw_path in row.reads or ():
            if not isinstance(raw_path, str):
                continue
            path = _normalize_path(raw_path)
            if path in exempt:
                continue
            holders = [
                wid
                for wid, exact, prefixes in writers
                if wid != row.id
                and (path in exact or any(path == pre or _is_ancestor(pre, path) for pre in prefixes))
                and ordered_before(wid, row.id)
            ]
            if any(wid in satisfied for wid in holders):
                continue
            for wid in holders:
                out.setdefault(wid, []).append((row.id, raw_path))
    return out


def describe_exclusions(plan_path) -> str:
    """One line naming every row `read_spine` drops from `plan_path`, with its
    reason; empty when it drops none or the spine is unreadable."""
    dropped: list = []
    try:
        read_spine(plan_path, exclusions=dropped, schema_preflight=False)
    except (SpineReadError, OSError):
        return ""
    return "; ".join(f"{e['id']} ({e['reason']}: {e['detail']})" for e in dropped)


def executable_body(title: str, body: str) -> bool:
    words = _body_words(body)
    return bool(words) and words != _body_words(title)


def _body_words(text: str) -> "list[str]":
    return re.findall(r"[a-z0-9]+", (text or "").lower())
