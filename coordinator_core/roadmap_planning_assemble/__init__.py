"""
coordinator_core.roadmap_planning_assemble — the `roadmap-planning-assemble`
computed-skill engine (DR-047 computed-skills contract: coordinator-content-repo
coordinator/docs/wiki/computed-skills.md), spine seam.

Purpose: computes the mechanical routing over `roadmap-planning`'s
**spine** — Phase 1 synthesis, N sprint descriptors, the cross-sprint edge
set, no batons — into one read-only decision object shaped
{artifact, preflight, gates, directives, judgment_points, decisions,
narration, next_move} per the contract's Decision-Object Schema-of-Record.
The sprint-scoped half (everything inside one sprint) is a SEPARATE
assembler (`sprint_planning_assemble`, chunk C11) — this module computes
only the census rows whose `seam` is `spine` or `both`
(coordinator-content-repo state/plan-sidecars/roadmap-planning.census-steps.md, schema
2.0.0, source_sha 1e598af754b15144a717673cd1b90002e5b6ee61).

Spec backlink: docs/plans/2026-08-21-engine-half-of-the-roadmap-sprint-spine-split.md,
chunk C10. Source memo:
cross-repo/inbox/2026-08-20-coordinator-content-repo-em-roadmap-sprint-split-assembler-ops.md.

Consumes manifest (12 ops, corrected census — NOT 25, DoE's original count
was wrong; `dispatch-cluster-scout` was gravestoned, see
docs/decisions/DR-cluster-scout-planner-gravestone.md): 3 literal-name (`roadmap-number-stubs`, `audit-roadmap`,
`coordinator-doc-new`), 3 capability matches under a different name
(`read-authoring-session-path`, `stamp-deployment-state`,
`reject-path-shaped-gate-dependency`), 6 adapted-not-bound
(`inventory-corpus-files`, `read-sizing-object-fields`,
`detect-pm-gate-signal`, `generate-stub-index-query-callout`,
`stamp-problem-set-field`,
`stamp-sizing-object-field`). This module names candidate ops in
`directives[].cli` for the spine/both rows it reaches; it never imports or
calls any of them (an assembler `brief` is read-only per the contract, same
as `sizing_assemble.route()` never writes state).

Class A's eight (`apply-roadmap-seed-precondition-exemption`,
`route-to-phase1`, `bind-problem-set-as-corpus`,
`seed-clusters-from-problem-set`, `seed-phase1-from-stub-scope`,
`seed-phase1-inventory-from-sizing-object`, `derive-run-id-from-stub-id`,
`cite-sizing-object-in-overview`) were NEVER callable on either disk — they
are skill-body control flow and transcription rules the census's
"Consumes-manifest correction" section names explicitly as
"assembler-internal glue, not a consumed op". This module expresses each as
a computed decision-object field or `directives[]` content (never a
`directives[].cli` binding, never imported, never invoked) — see
`_class_a_glue_directives()`.

HARD performance constraint (AC2/AC3/AC4, this chunk's own non-negotiable):
NO module-scope import of `coordinator_core.ops`. `sizing_assemble` is the
reference shape this module copies verbatim: module-scope imports are
`typing`/`__future__` only, `json`/`sys` deferred into the CLI entry
(`main()`), no `register_op`, no `OP_CLASSIFICATION`/`_EAGER_OP_MODULES`/
`OP_MODULE_MAP` entry. Target: sizing-assemble's measured shape
(120.3ms / 2.0 procs per call through its real CLI) — a COPIED BUILD-TIME
REFERENCE TARGET, not a live `sizing_assemble` measurement (2026-09-06
engine-half-roadmap-verification-debt plan, C3): a fresh in-tree
`getrusage(RUSAGE_CHILDREN)` measurement of `sizing_assemble.route()`
through its real CLI on 2026-09-17 (k=20, fresh process per sample) read
~56.8ms process time — under this 120.3ms figure and far under the
428.1ms regression a 2026-08-23 handoff attributed to this same module,
which its own Session Ledger later refuted as measured against the
klabauter mirror's build rather than this tree. Re-measured 2026-09-30
(k=25, fresh process per sample, in-process `route()` call, getrusage
children): median ~56.0ms, max ~75.7ms — 120.3ms stays a reference
target only. Budget ceiling remains
≤200ms / ≤2.0 procs/call (DR-344 §7's single-process bar).

READ-ONLY, by construction: `brief()` only reads its arguments — it never
shells out, never writes a stub/OVERVIEW/spine record. Mirrors
`sizing_assemble.route()`'s and `pickup_assemble.brief()`'s read-only
compute-half contract; a future mutating `apply` half (per the contract's
§ The compute/apply split) is out of this chunk's writes list. C3
(docs/plans/2026-09-11-document-scaffolding-is-emitted-not-remembered.md)
narrows "never touches disk" to "never WRITES": the shared
`scaffold_directive.build_scaffold_directive` constructor this module now
calls for `roadmap-baton`/`roadmap-seed` performs one `Path.is_file()` stat
per emitted directive to compute `already_satisfied` (AC4) — a read, never
a write, and no subprocess (git or otherwise) is spawned to get there.

C3's emission is entry-point-gated and additive-only, so it never fires for
a caller shaped like this module's own pre-C3 tests: `roadmap-baton` needs
`entry_point == "B"` (i.e. `stub_id` resolved), `roadmap-seed` needs an
explicit `goals` sequence supplied by the caller (never inferred) — a
caller that supplies neither gets the pre-C3 directive set, byte-identical.

Entry points (A/B/C/D, per residue/entry-points-b-c-d.md): exactly one of
`input_corpus_path` (A), `stub_id` (B), `problem_set_path` (C), or
`sizing_object_path` (D) is the expected caller shape; more than one
supplied is the `entryD-4-resolve-competing-entries` judgment point (tier 2
advisory — this module cannot decide which shape reflects the "actual input
shape", it can only surface that more than one arrived).

Negative-spec:
    - Do NOT import `coordinator_core.ops` at module scope, or at all,
      anywhere in this module. That import alone costs +371.9ms
      (docs/research/spike-verdicts/2026-08-21-assembler-ops-under-the-
      brightline.md) — the entire reason this module exists as a hand-built
      CLI rather than a registered op.
    - Do NOT call any of the 13 consumed ops or Class A's eight glue names.
      This module composes their names/output SHAPE into the decision
      object; it never imports or subprocess-invokes them. Execution is the
      contract's `apply` half's job (§ The compute/apply split), not
      shipped in this chunk's writes list.
    - Do NOT manufacture a `recommendation` for a judgment point this
      module has no evidence to narrow. Every advisory JUDGMENT/MIXED-
      judgment-half row from the census is semantic-authoring content
      (clustering granularity, verdict authoring, OVERVIEW prose) this
      module cannot compute — each is emitted as tier 3
      (`recommendation: null, reason: "insufficient-evidence"`), never a
      manufactured tier-2 offer (computed-skills.md § Candor is the design
      principle).
    - Do NOT emit a `recommendation` on a PM gate. Every `untrusted_gate`
      row (p1.5.0-pm-authorize-research-depth, p1.5.4-pm-round1,
      p1.5.6-pm-round2, entryC-5-precondition-confirm) is the
      recommendation-forbidden security class per computed-skills.md § The
      three-tier model: the PM's disposition is sourced from PM-authored
      content this engine does not itself compute, so no consumer may
      derive a disposition from an engine-authored offer here.
    - Do NOT include a sprint-seam-only census row. `residue-gate-text-
      subsystem-named` and `residue-frontmatter-fields-fill` (seam:
      "sprint") belong to `sprint_planning_assemble` (C11), not here.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Optional, Sequence

from coordinator_core.bounded_slug import bounded_slug
from coordinator_core.session.output_tree_layout import write_rel
from coordinator_core.contract.decision_object.envelope import (
    build_envelope,
    _emit as _envelope_emit,
)
from coordinator_core.contract.decision_object.judgment import (
    build_judgment_point as _build_judgment_point,
    build_untrusted_gate_judgment_point as _build_untrusted_gate_judgment_point,
)
from coordinator_core.roadmap_planning_assemble.scaffold_directive import (
    Flag,
    build_scaffold_directive,
)

CLASS_A_GLUE = (
    "apply-roadmap-seed-precondition-exemption",
    "route-to-phase1",
    "bind-problem-set-as-corpus",
    "seed-clusters-from-problem-set",
    "seed-phase1-from-stub-scope",
    "seed-phase1-inventory-from-sizing-object",
    "derive-run-id-from-stub-id",
    "cite-sizing-object-in-overview",
)

ENTRY_POINTS = ("A", "B", "C", "D")

_SPINE_CANDIDATE_OPS: dict[str, str] = {
    "p2.1.5-number-stubs": "roadmap-number-stubs",
    "p2.4-disjointness-audit": "audit-roadmap",
    "p2.6-2.7-audit-roadmap-close": "audit-roadmap",
    "entryB-1-read-authoring-session": "read-authoring-session-path",
    "entryB-lifecycle-stamps": "stamp-deployment-state",
    "entryC-4-inherit-problem-set-ref": "stamp-problem-set-field",
    "entryD-1-read-sizing-object": "read-sizing-object-fields",
}


_ROADMAP_BATON_FLAG_SPEC: tuple[Flag, ...] = (
    Flag("--roadmap-id", "roadmap_id", required=True),
    Flag("--stub-id", "stub_id", required=True),
)

_ROADMAP_SEED_FLAG_SPEC: tuple[Flag, ...] = (
    Flag("--goals", "goals", required=True),
)


_SEED_SLUG_MAX_BYTES = 60


def _roadmap_baton_and_seed_directives(
    entry_point: Optional[str],
    resolved_run_id: Optional[str],
    stub_id: Optional[str],
    problem_set_path: Optional[str],
    sizing_object_path: Optional[str],
    goals: Optional[Sequence[str]],
) -> list[dict[str, Any]]:
    """C3: emits `roadmap-baton` (entry B) and `roadmap-seed` (explicit
    `goals`) scaffold directives through the shared constructor. Additive
    and entry-gated (module docstring's READ-ONLY section) -- a caller that
    supplies neither `stub_id` (via entry B) nor `goals` gets none of these,
    so every pre-C3 caller/test is unaffected.

    Negative-spec: does NOT gate `roadmap-seed` on `entry_point == "C"` --
    the `problem_set_path` a caller supplies there is THIS invocation's own
    input corpus (a problem-set already ratified upstream), never a signal
    that a NEW roadmap-seed should be minted; only an explicit `goals`
    sequence (the ratified-goal FK SKILL.md Step 5a requires) triggers it.
    """
    root = Path.cwd()
    today = date.today().isoformat()
    directives: list[dict[str, Any]] = []

    if entry_point == "B" and stub_id is not None and resolved_run_id is not None:
        out_path = write_rel("state/handoffs", f"{today}_000000_roadmap-{stub_id}.md")
        resolved = {
            "roadmap_id": resolved_run_id,
            "stub_id": stub_id,
            "out": out_path,
        }
        directive = build_scaffold_directive(
            "d-scaffold-roadmap-baton",
            "roadmap-baton",
            resolved,
            _ROADMAP_BATON_FLAG_SPEC,
            root=root,
            depends_on=["d-number-stubs"],
        )
        directive["args"].append(
            f"--sizing-object={sizing_object_path}"
            if sizing_object_path
            else "--no-sizing-object"
        )
        directives.append(directive)

    if goals:
        goal_slug_source = problem_set_path or resolved_run_id or "roadmap"
        out_path = write_rel(
            "state/handoffs",
            f"{today}-roadmap-seed-{bounded_slug(goal_slug_source, _SEED_SLUG_MAX_BYTES)}.md",
        )
        resolved = {
            "goals": ",".join(goals),
            "out": out_path,
        }
        directive = build_scaffold_directive(
            "d-scaffold-roadmap-seed",
            "roadmap-seed",
            resolved,
            _ROADMAP_SEED_FLAG_SPEC,
            root=root,
        )
        directives.append(directive)

    return directives


class RoadmapPlanningAssembleError(ValueError):
    pass


def _directive(id_: str, cli: Optional[str], args: list[str], depends_on, already_satisfied: bool) -> dict[str, Any]:
    return {
        "id": id_,
        "cli": cli,
        "args": list(args),
        "depends_on": depends_on,
        "already_satisfied": already_satisfied,
    }


def _judgment_point(
    id_: str,
    question: str,
    evidence: str,
    dispositions: list[dict[str, Any]],
    round_trip: str,
    revalidate_at_dispatch: bool = False,
    recommendation: Optional[dict[str, str]] = None,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    return _build_judgment_point(
        recommendation,
        id=id_,
        question=question,
        dispositions=dispositions,
        evidence=evidence,
        reason=reason or "insufficient-evidence",
        revalidate_at_dispatch=revalidate_at_dispatch,
        round_trip=round_trip,
    )


def _pm_gate_judgment_point(
    id_: str,
    question: str,
    evidence: str,
    dispositions: list[dict[str, Any]],
    round_trip: str,
) -> dict[str, Any]:
    return _build_untrusted_gate_judgment_point(
        id=id_,
        question=question,
        dispositions=dispositions,
        evidence=evidence,
        reason="recommendation-forbidden",
        revalidate_at_dispatch=False,
        round_trip=round_trip,
    )


def _resolve_entry_point(
    input_corpus_path: Optional[str],
    stub_id: Optional[str],
    problem_set_path: Optional[str],
    sizing_object_path: Optional[str],
) -> tuple[Optional[str], list[str]]:
    supplied = []
    if input_corpus_path is not None:
        supplied.append("A")
    if stub_id is not None:
        supplied.append("B")
    if problem_set_path is not None:
        supplied.append("C")
    if sizing_object_path is not None:
        supplied.append("D")
    if len(supplied) == 1:
        return supplied[0], supplied
    return None, supplied


def _class_a_glue_directives(
    stub_id: Optional[str],
    problem_set_path: Optional[str],
    sizing_object_path: Optional[str],
    entry_point: Optional[str],
) -> list[dict[str, Any]]:
    directives: list[dict[str, Any]] = []

    if entry_point == "B" and stub_id is not None:
        directives.append(
            _directive("g-derive-run-id-from-stub-id", None, [f"run_id={stub_id}"], None, False)
        )
        directives.append(
            _directive("g-apply-roadmap-seed-precondition-exemption", None, ["exempt=true"], None, True)
        )
        directives.append(_directive("g-route-to-phase1", None, ["phase=1"], None, False))

    if entry_point == "C" and problem_set_path is not None:
        directives.append(
            _directive("g-bind-problem-set-as-corpus", None, [f"input_corpus_path={problem_set_path}"], None, False)
        )
        directives.append(
            _directive("g-seed-clusters-from-problem-set", None, [f"source={problem_set_path}"], None, False)
        )

    if entry_point == "B" and stub_id is not None:
        directives.append(
            _directive("g-seed-phase1-from-stub-scope", None, [f"stub_id={stub_id}"], None, False)
        )

    if entry_point == "D" and sizing_object_path is not None:
        directives.append(
            _directive(
                "g-seed-phase1-inventory-from-sizing-object",
                None,
                [f"sizing_object_path={sizing_object_path}"],
                None,
                False,
            )
        )
        directives.append(
            _directive("g-cite-sizing-object-in-overview", None, [f"sizing_object_path={sizing_object_path}"], None, False)
        )

    return directives


def _spine_mechanical_directives(entry_point: Optional[str], run_id: Optional[str]) -> list[dict[str, Any]]:
    """Directives for the MECHANICAL spine/both-seam census rows this
    assembler reaches, naming a REAL consumed-op CLI (never Class A's glue).
    Composed unconditionally (not entry-point-gated) except where the row's
    own locus is entry-point-specific — mirrors the census's own seam
    column, not this module's invention."""
    directives: list[dict[str, Any]] = []

    directives.append(
        _directive(
            "d-dispatch-cluster-scout",
            None,
            ["--run-id", run_id or ""],
            None,
            False,
        )
    )
    directives.append(
        _directive(
            "d-number-stubs",
            _SPINE_CANDIDATE_OPS["p2.1.5-number-stubs"],
            ["--run-id", run_id or ""],
            None,
            False,
        )
    )
    directives.append(
        _directive(
            "d-disjointness-audit",
            _SPINE_CANDIDATE_OPS["p2.4-disjointness-audit"],
            [run_id or ""],
            None,
            False,
        )
    )
    directives.append(
        _directive(
            "d-audit-roadmap-close",
            _SPINE_CANDIDATE_OPS["p2.6-2.7-audit-roadmap-close"],
            [run_id or ""],
            None,
            False,
        )
    )

    if entry_point == "B":
        directives.append(
            _directive(
                "d-read-authoring-session",
                _SPINE_CANDIDATE_OPS["entryB-1-read-authoring-session"],
                ["--stub-id", run_id or ""],
                None,
                False,
            )
        )
        directives.append(
            _directive(
                "d-stamp-deployment-state",
                _SPINE_CANDIDATE_OPS["entryB-lifecycle-stamps"],
                ["--run-id", run_id or "", "--state", "in_flight"],
                None,
                False,
            )
        )

    if entry_point == "C":
        directives.append(
            _directive(
                "d-stamp-problem-set-field",
                _SPINE_CANDIDATE_OPS["entryC-4-inherit-problem-set-ref"],
                ["--run-id", run_id or ""],
                None,
                False,
            )
        )

    if entry_point == "D":
        directives.append(
            _directive(
                "d-read-sizing-object-fields",
                _SPINE_CANDIDATE_OPS["entryD-1-read-sizing-object"],
                ["--run-id", run_id or ""],
                None,
                False,
            )
        )

    return directives


def _spine_judgment_points(entry_point: Optional[str], entry_points_supplied: list[str]) -> list[dict[str, Any]]:
    """Every spine/both-seam JUDGMENT row and MIXED judgment-half from the
    census, tiered per computed-skills.md § The three-tier model. Advisory
    rows are tier 3 (this module has no semantic evidence to offer a
    recommendation from — § Candor); untrusted_gate PM rows use the
    recommendation-forbidden constructor."""
    points: list[dict[str, Any]] = []

    points.append(
        _judgment_point(
            "j-p1.1-inventory-summaries",
            "Write a title + summary line per inventoried input file?",
            "directives[?id=='d-inventory-corpus-files']",
            [{"value": "authored", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.2-cluster",
            "How should the inventoried inputs cluster into 20-60 coverage units?",
            "artifact.input_corpus_path",
            [{"value": "clustered", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.2b-subfloor-fold",
            "Does any sub-floor cluster grain-fold into a sibling, or hold as its own MERGE?",
            "j-p1.2-cluster",
            [
                {"value": "grain-fold", "resolves": []},
                {"value": "merge", "resolves": []},
            ],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.3-verdict",
            "What verdict (MERGE/DEFER/KEEP/DROP/MOVE) does each cluster get?",
            "j-p1.2-cluster",
            [
                {"value": v, "resolves": []}
                for v in ("merge", "defer", "keep", "drop", "move")
            ],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.4-resolutions",
            "For each conflicting-cluster pair, what is the conflict statement, resolution, and rationale?",
            "j-p1.3-verdict",
            [{"value": "authored", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.5.0-research-depth-recommend",
            "Recommend escalating any KEEP/MERGE cluster to /research (deep-research)?",
            "residue/research-depth-assessment.md escalation-criteria checklist",
            [
                {"value": "recommend-escalate", "resolves": []},
                {"value": "no-escalation", "resolves": []},
            ],
            "terminal",
        )
    )
    points.append(
        _pm_gate_judgment_point(
            "j-p1.5.0-pm-authorize-research-depth",
            "Authorize, decline, or partially authorize the deep-research escalation?",
            "j-p1.5.0-research-depth-recommend",
            [
                {"value": "authorize", "resolves": ["d-dispatch-cluster-scout"]},
                {"value": "decline", "resolves": ["d-dispatch-cluster-scout"]},
                {"value": "partial", "resolves": ["d-dispatch-cluster-scout"]},
            ],
            "round_trip",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.5.2-author-overview",
            "Author one OVERVIEW.md section per KEEP cluster, citing the research corpus and carrying a Contested block?",
            "j-p1.3-verdict",
            [{"value": "authored", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.5.3-peer-team-asks",
            "What content (unblocks/deliverable/rationale/contact/sharp-question) does each peer-team ask carry?",
            "j-p1.2-cluster",
            [{"value": "authored", "resolves": []}, {"value": "none-needed", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _pm_gate_judgment_point(
            "j-p1.5.4-pm-round1",
            "PM shape approval — proceed to sequential reviews and shape-approved status?",
            "j-p1.5.2-author-overview",
            [
                {"value": "approved", "resolves": ["d-dispatch-cluster-scout"]},
                {"value": "changes-requested", "resolves": []},
            ],
            "round_trip",
        )
    )
    points.append(
        _judgment_point(
            "j-p1.5.5-sequential-reviews",
            "What content does each selected reviewer's review carry?",
            "j-p1.5.4-pm-round1",
            [{"value": "conducted", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _pm_gate_judgment_point(
            "j-p1.5.6-pm-round2",
            "PM final approval — diff vs. shape-approved acceptable, proceed to Phase 2?",
            "j-p1.5.5-sequential-reviews",
            [
                {"value": "approved", "resolves": []},
                {"value": "changes-requested", "resolves": []},
            ],
            "round_trip",
        )
    )
    points.append(
        _judgment_point(
            "j-p2.1.5-multi-sprint-boundary",
            "Where does each multi-sprint boundary land, beyond what roadmap-number-stubs itself resolves?",
            "directives[?id=='d-number-stubs']",
            [{"value": "assigned", "resolves": []}],
            "round_trip",
        )
    )
    points.append(
        _judgment_point(
            "j-p2.4-disjointness-fold",
            "Does any surviving wave-N stub pair need a fold+renumber audit-roadmap cannot itself detect?",
            "directives[?id=='d-disjointness-audit']",
            [{"value": "fold-and-renumber", "resolves": []}, {"value": "none-needed", "resolves": []}],
            "round_trip",
        )
    )
    points.append(
        _judgment_point(
            "j-p2.8-sequential-reviews",
            "Conduct/integrate the Phase 2 review, or author the domain-reviewer skip rationale?",
            "j-p2.1.5-multi-sprint-boundary",
            [{"value": "conducted", "resolves": []}, {"value": "skipped-with-rationale", "resolves": []}],
            "terminal",
        )
    )
    points.append(
        _judgment_point(
            "j-residue-stub-dedup-canonicalization",
            "Among filename-timestamp duplicate stubs, which is canonical (per git provenance, never the HHMMSS prefix)?",
            "preflight.dedup_candidates",
            [{"value": "canonicalized", "resolves": []}, {"value": "no-duplicates", "resolves": []}],
            "terminal",
        )
    )

    if entry_point is None and len(entry_points_supplied) > 1:
        points.append(
            _judgment_point(
                "j-entryD-4-resolve-competing-entries",
                f"More than one entry point supplied ({', '.join(entry_points_supplied)}) — which reflects the actual input shape?",
                "artifact.entry_points_supplied",
                [{"value": ep, "resolves": []} for ep in entry_points_supplied],
                "terminal",
            )
        )
    elif entry_point is None and not entry_points_supplied:
        points.append(
            _judgment_point(
                "j-entry-point-unresolved",
                "No entry point (input_corpus_path/stub_id/problem_set_path/sizing_object_path) was supplied — which applies?",
                "artifact.entry_points_supplied",
                [{"value": ep, "resolves": []} for ep in ENTRY_POINTS],
                "terminal",
            )
        )

    if entry_point == "C":
        points.append(
            _pm_gate_judgment_point(
                "j-entryC-5-precondition-confirm",
                "Fewer than 5 problem-set items — confirm with the PM before proceeding rather than a single coordinator:plan call?",
                "artifact.problem_set_item_count",
                [
                    {"value": "confirmed-proceed", "resolves": []},
                    {"value": "route-single-plan-instead", "resolves": []},
                ],
                "terminal",
            )
        )

    return points


def brief(
    *,
    run_id: Optional[str] = None,
    input_corpus_path: Optional[str] = None,
    stub_id: Optional[str] = None,
    problem_set_path: Optional[str] = None,
    sizing_object_path: Optional[str] = None,
    goals: Optional[Sequence[str]] = None,
    decisions: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Computes and returns the roadmap-planning spine's decision object,
    per DR-047's Decision-Object Schema-of-Record. READ-ONLY: writes
    nothing, mutates nothing, calls nothing (C3's `already_satisfied`
    existence stat is a read -- see module docstring).

    Exactly one of `input_corpus_path` (Entry Point A), `stub_id` (B),
    `problem_set_path` (C), or `sizing_object_path` (D) is the expected
    caller shape. `run_id` is required unless derivable from `stub_id`
    (Entry Point B: `derive-run-id-from-stub-id`, Class A glue — `run_id :=
    stub_id` verbatim). `goals` (C3) is the ratified-goal FK sequence a
    caller supplies to mint a `roadmap-seed` directive (SKILL.md § Step
    5a) -- never inferred from any other argument; omitted entirely, no
    directive emitted, matching every pre-C3 caller.

    Returns:
        A dict: {artifact, preflight, gates, directives, judgment_points,
        decisions, narration, next_move} — see module docstring.
    """
    decisions = dict(decisions or {})

    entry_point, entry_points_supplied = _resolve_entry_point(
        input_corpus_path, stub_id, problem_set_path, sizing_object_path
    )

    resolved_run_id = run_id
    if resolved_run_id is None and entry_point == "B" and stub_id is not None:
        resolved_run_id = stub_id

    if resolved_run_id is None and entry_point is not None:
        raise RoadmapPlanningAssembleError(
            "run_id is required and could not be derived (only Entry Point B derives it from stub_id)"
        )

    artifact = {
        "run_id": resolved_run_id,
        "entry_point": entry_point,
        "entry_points_supplied": entry_points_supplied,
        "input_corpus_path": input_corpus_path,
        "stub_id": stub_id,
        "problem_set_path": problem_set_path,
        "sizing_object_path": sizing_object_path,
    }

    preflight = {
        "seam": "spine",
        "dedup_candidates": [],
    }

    gates = {
        "entry_point_resolution": {
            "verdict": "resolved" if entry_point is not None else "ambiguous-or-unresolved",
        },
    }

    directives: list[dict[str, Any]] = []
    directives.extend(
        _class_a_glue_directives(stub_id, problem_set_path, sizing_object_path, entry_point)
    )
    directives.extend(_spine_mechanical_directives(entry_point, resolved_run_id))
    directives.extend(
        _roadmap_baton_and_seed_directives(
            entry_point,
            resolved_run_id,
            stub_id,
            problem_set_path,
            sizing_object_path,
            goals,
        )
    )

    judgment_points = _spine_judgment_points(entry_point, entry_points_supplied)

    narration = (
        f"Ran ahead of you: computed the roadmap-planning spine routing for entry point "
        f"{entry_point or 'UNRESOLVED'}, {len(directives)} directive(s), "
        f"{len(judgment_points)} judgment point(s)."
    )
    next_move = ""
    if entry_point is None:
        next_move = (
            "Entry point unresolved — resolve which of input_corpus_path/stub_id/"
            "problem_set_path/sizing_object_path applies (see j-entry-point-unresolved "
            "or j-entryD-4-resolve-competing-entries) before proceeding."
        )

    envelope = build_envelope(
        artifact=artifact,
        preflight=preflight,
        gates=gates,
        directives=directives,
        judgment_points=judgment_points,
        decisions=decisions,
        narration=narration,
        next_move=next_move,
    )
    return dict(_envelope_emit(envelope))


EXIT_OK = 0
EXIT_USAGE = 2
EXIT_TRANSPORT_FAIL = 3


def _usage(prog: str, stream=None) -> int:
    stream = __import__("sys").stderr if stream is None else stream
    print(
        f"{prog}: usage: {prog} [--run-id <id>] [--input-corpus <path>] "
        "[--stub-id <id>] [--problem-set <path>] [--sizing-object <path>] "
        "[--goals <goal-id>[,<goal-id>...]] [--decisions <json> | --decisions-file <path>]",
        file=stream,
    )
    return EXIT_USAGE


def main(argv: list[str]) -> int:
    import json
    import sys

    from coordinator_core.ceremony_common.json_payload_flag import (
        detect_conflicting_payload_channels,
        resolve_json_payload_flag,
    )

    prog = "roadmap-planning-assemble"
    run_id = None
    input_corpus_path = None
    stub_id = None
    problem_set_path = None
    sizing_object_path = None
    goals: Optional[list[str]] = None
    decisions: dict[str, Any] = {}

    conflict = detect_conflicting_payload_channels(argv)
    if conflict is not None:
        print(f"{prog}: {conflict}", file=sys.stderr)
        return EXIT_USAGE

    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("--help", "-h"):
            _usage(prog, stream=sys.stdout)
            return EXIT_OK
        if tok == "--run-id" and i + 1 < len(argv):
            run_id = argv[i + 1]
            i += 2
        elif tok == "--input-corpus" and i + 1 < len(argv):
            input_corpus_path = argv[i + 1]
            i += 2
        elif tok == "--stub-id" and i + 1 < len(argv):
            stub_id = argv[i + 1]
            i += 2
        elif tok == "--problem-set" and i + 1 < len(argv):
            problem_set_path = argv[i + 1]
            i += 2
        elif tok == "--sizing-object" and i + 1 < len(argv):
            sizing_object_path = argv[i + 1]
            i += 2
        elif tok == "--goals" and i + 1 < len(argv):
            goals = [g for g in argv[i + 1].split(",") if g]
            i += 2
        elif (payload := resolve_json_payload_flag(argv, i)).consumed:
            if payload.error is not None:
                print(f"{prog}: {payload.error}", file=sys.stderr)
                return EXIT_USAGE
            decisions = payload.value
            i += payload.consumed
        else:
            print(f"{prog}: unrecognized argument {tok!r}", file=sys.stderr)
            return _usage(prog)

    try:
        decision = brief(
            run_id=run_id,
            input_corpus_path=input_corpus_path,
            stub_id=stub_id,
            problem_set_path=problem_set_path,
            sizing_object_path=sizing_object_path,
            goals=goals,
            decisions=decisions,
        )
    except RoadmapPlanningAssembleError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - structural backstop, mirrors sizing_assemble
        print(f"{prog}: unexpected failure: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT_FAIL

    print(json.dumps(decision, indent=2, sort_keys=True))
    return EXIT_OK
