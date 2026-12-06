"""
coordinator_core.ops.emit_artifact_shape_contract — emit a versioned JSON Schema
contract from the coordinator schema registry (coordinator-content-repo coordinator/schemas/*.yaml
+ *.schema.json).

shell-doc-ok: this changelog quotes real JSON-Schema `$defs`/`$ref`/`$id` pointer
syntax throughout (the artifact this module emits) — accurate documentation, not
a shell paste hazard. `>=`/`->` occurrences below are version-bump/rewrite prose.

Port source: coordinator-content-repo coordinator/bin/emit-artifact-shape-contract.js (642 lines).
Spec backlink: archive/specs/2026-06/2026-06-25-example-initiative-tc-4-fleet-machinery-contract-emit.md § Chunk B1
               docs/plans/2026-07-15-bash-to-naked-python-engine-migration.md, BIG_PORT Wave B
               item emit-artifact-shape-contract

PURPOSE
Emits `artifact-shape-contract/artifact-shape-contract.schema.json` (written under the
Coordinator-content-repo coordinator/ tree, NOT agent-klabauter) — a stable, versioned JSON Schema contract
(draft-2020-12) carrying:
  (a) One JSON Schema per registered schema type (under `$defs`).
  (b) The cross-type liveness mapping as first-class contract data (tc-0 D2 forward
      seam) — so tc-5 (example-retrieval-repo store) can derive LIVE/BLOCKED/DONE without
      re-reading or re-implementing bin/query-records.js in another language.

DESIGN DECISIONS (tc-4 § Ratified design decisions, unchanged by this port)
  D1 — JSON Schema format (cockpit-contract parity); target: draft-2020-12.
  D2 — ONE registry-wide `version` ("1.0.0" originally); NOT per-type versions.
  D3 — Artifact named by CAPABILITY: `artifact-shape-contract`. Consumers
       (example-retrieval-repo, cockpit) are NOT part of the producer surface.

PATTERN REUSE (not coupling)
Reuses cockpit-contract emit patterns (cockpit-contract/scripts/emit-schema.ts:
versioned bundle + per-entity schema files). Source here is the coordinator YAML/JSON
Schema registry, not Zod TypeScript. Separate artifact, separate version line, no
shared module.

CONTRACT_VERSION history (condensed — full per-bump rationale lives in the JS oracle's
own header comment, coordinator-content-repo coordinator/bin/emit-artifact-shape-contract.js:36-49,
preserved there as the historical record; this port carries only the CURRENT pin):
  1.9.0  (2026-06-xx) session-events-summary $def removed (no vendored consumer, additive-safe).
  1.10.0-1.11.0 (2026-07-03) ProvenanceEnvelope sub-shape injected + same-day D9 fix.
  1.12.0 (2026-07-05, 2026-07-09) source_kind 'git_commit' + derivation 'computed' source/output resync.
  1.13.0 (2026-07-09) plan-tasks.schema.json registered (48th schema).
  1.14.0 (2026-07-10) source_kind 'transcript_summary'.
  1.15.0 (2026-07-12) source_kind 'sec_edgar'.
  1.16.0 (2026-07-14) entity_anchor sibling field (identity-space freeze, model A).
  1.17.0 (2026-07-14) source_kind 'code_comparison'.
  1.18.0 (2026-07-20) hoist source-schema `$defs` into the bundle root (repoIdentityTuple,
    provenance, capabilityEntry, indexEntry, + peers) — the internal `$ref: "#/$defs/X"` in a
    JSON-Schema-backed source resolves against the FLAT bundle root, so unhoisted defs were
    dangling. $defs-only; schema_count unchanged.
  1.19.0 (2026-07-21) percolate-store.schema.json registered (54th schema).
  2.0.0  (2026-07-22) DR-084 P4 narrow: handoff status/deployment_state enum values
    REMOVED (active/consumed/abandoned retired for open/claimed + continued/closed).
    Enum-removal is non-additive — consumers holding 1.x semantics would accept
    artifacts the narrowed contract rejects. MAJOR, mirroring the cockpit contract's
    own P3 MAJOR (3.0.0) for the same vocabulary flip. Erratum source:
    cross-repo/archive/2026-07-22-claude-central-em-return-to-doe-actioned.md Ask 2
    (DoE's 4bd0e4f1 regen shipped the narrowed body still stamped 1.19.0).
  2.1.0  (2026-07-27) handoff-archived read-tolerance widening, MINOR: (1) `status`
    enum gains `consumed`, (2) `origin_handoff_id` widened to anyOf[string, null],
    (3) `applies_to` widened to a recursive glob. All three additive/widening — no
    `$defs` removed, no enum value narrowed. Ratified DoE-side in
    coordinator-content-repo coordinator/artifact-shape-contract/DECISIONS.md 2.1.0 row; that row
    notes the bundle regen is agent-klabauter-run and lagged the ratification — this bump
    discharges that lag.
  3.0.0  (2026-07-28) MAJOR: schema_to_json_schema's `_isJsonSchema` branch now
    carries through top-level `allOf` and `additionalProperties` from `.schema.json`
    sources — previously silently dropped (only $schema/title/description/type/
    properties/required/applies_to were copied). Affects all 8 schemas that declare
    either keyword: cutover, handoff, handoff-archived, plan, plan-tasks,
    priority-ledger, spike-result, tier-u-grant. This is a correctness fix, not a
    feature: `coordinator/tests/test_handoff_corpus_conformance.py` validates real
    `state/handoffs/*.md` records against `$defs.handoff` via Draft202012Validator,
    so the drop meant every conditional-required rule (e.g. DR-084's `deployment_state:
    closed requires closed_reason`) and every `additionalProperties: false` closed-
    shape guard went silently unenforced. MAJOR, not MINOR, because restoring the
    constraint is NON-additive from a consumer's perspective — it can reject
    documents the loose bundle previously accepted. Empirically confirmed: replaying
    the fixed `handoff` $def against the live `state/handoffs/*.md` corpus surfaces 5
    pre-existing corpus defects (bad `kind` enum value, an invalid `predecessor`
    literal, 3 successor-handoffs missing `created`) that the bug had been silently
    masking; `handoff-archived` against `archive/handoffs/**` shows 0 new failures.
    Those 5 are reported as a separate defect, not fixed by this bump — they are
    active-corpus data issues, not an emitter/contract problem.
  3.1.0  (2026-08-03) MINOR: derivation gains 'synthesized' — a lawful fourth
    processing stage for an agent-synthesized secondary source (no lawful value
    existed for this today; production artifact dsrc-03 carried 'rolled_up', which
    its own producer documented as wrong). Governance-ratified DoE-side
    (cockpit-contract/DECISIONS.md D42, twin note artifact-shape-contract/
    DECISIONS.md) as the agent-klabauter-side half of the D31 emitter-ownership split — D42
    ratifies the enum widen, this bump lands the bytes. Additive-only: one enum
    array gains one member, no $defs removed, no field narrowed.
  3.2.0  (2026-08-03) MINOR: bundler now rewrites every `$defs.*` `$ref` carrying the
    `https://coordinator.local/schemas/<name>.schema.json` $id-convention prefix to its
    bundled intra-bundle location `#/$defs/<name>`, when `<name>` is a registered def —
    and refuses to emit (rc=1) if it names an unregistered one. Fixes
    `$defs.plan.properties.tasks.items.$ref`, previously left pointing at that
    non-resolving host: a stock `Draft202012Validator` raised `Unresolvable` for any
    plan record carrying a non-empty `tasks:` array (dormant only because `jsonschema`
    resolves `items` lazily, so `{"tasks": []}` passed). The referenced shape was
    already inlined as `$defs['plan-tasks']` — this only rewires the pointer.
    MINOR, not MAJOR, deliberately — contrast with 3.0.0. 3.0.0 was MAJOR because
    restoring dropped `allOf`/`additionalProperties` could reject documents the loose
    bundle previously **accepted**. Here nothing previously-accepted becomes rejected:
    `{"tasks": []}` passed before and still passes, and a non-empty `tasks:` array
    previously produced an `Unresolvable` **error**, not an acceptance. The change
    converts an unresolvable ref into a resolvable intra-bundle one — no `$defs`
    removed, no enum narrowed, no field/required removed. Reported by
    example-retrieval-repo-ue-addon-em (consumer-side containment, per-file demotion to a
    violation row), relayed and verified by coordinator-content-repo-em; contract-owner ruled `tasks`
    stays in-contract, no DoE-side schema edit needed (the source `$id` convention at
    `coordinator/schemas/plan.schema.json:120` is correct as authored — only the
    bundling pass had the gap). See
    cross-repo/inbox/2026-08-03-coordinator-content-repo-em-artifact-contract-external-ref-survives-bundling.md.
  4.0.0  (2026-08-04) MAJOR: `$defs.review.properties.reviewer` enum narrows from persona
    names to agent-registry role slugs — `the Staff Engineer`/`sid`/`the Data Science Reviewer`/`the Front-End Reviewer`/`the UX Reviewer`/`the Director of Engineering` are
    dropped; `staff-eng`/`staff-game-dev`/`staff-data-sci`/`senior-front-end`/`staff-ux`/
    `eng-director`/`vp-product` plus `code-reviewer`/`code-reviewer+staff-eng` remain.
    A persona name is meaningless as a wire value to an OSS consumer who renamed their
    agents or runs none at all; personas survive as human-facing display aliases only.
    Six enum members REMOVED — textbook non-additive, so MAJOR per the bump rule below,
    and consumers must re-vendor. Source narrow: DoE `coordinator/schemas/review.schema.json`
    1.0.0->2.0.0. `schema_count` unchanged at 61 — no $defs added or removed.
    Landed by coordinator-content-repo-em under per-session PM assent (no standing cross-repo grant);
    announced before the edit in
    cross-repo/inbox/2026-08-04-coordinator-content-repo-em-contract-version-bump-owed-4-0-0-and-im-landing-it.md.
    Recorded honestly: the DoE side first regenerated this bundle claiming NO bump was owed,
    citing the same-window-catch-up convention (the 2.1.0/2026-07-28 and 3.0.0/2026-07-31
    no-bump rows). That was wrong — those rows are catch-up regens for a narrow already
    major-bumped at source in an earlier commit, whereas this is the narrow's FIRST landing,
    structurally the 2.0.0 case. Caught by DoE-side review before the close, not by a consumer.
  5.0.0  (2026-08-05) hnd- id pattern narrow: `handoff_id`, `predecessor_id` and
    `origin_handoff_id` now carry `^hnd-(?!placeholder-replace-with)[a-z0-9-]+-[0-9a-f]{6}$`,
    excluding the scaffolder's placeholder slug. Pattern-narrow is non-additive by the same
    reasoning as the 2.0.0 enum-removal: a consumer holding 4.x semantics accepts ids the
    narrowed contract rejects. MAJOR. Cause: coordinator-doc-new minted these ids from the
    title slug at scaffold time, so a --title-less scaffold baked a placeholder into a DURABLE
    id; because such an id is well-formed it matched the old pattern, and a `blocked_by`
    naming one RESOLVED and silently cleared instead of dangling. Mint-site guard
    (agent-klabauter f67a1d859530) landed FIRST and the fleet-wide corpus sweep SECOND, so this
    narrow strands nothing — verified across 7 coordinator repos, 1588 id-field values, zero
    stranded. Mirrors handoff.schema.json's own 4.0.0 -> 5.0.0 (DoE 0391ab20c), which is the
    source this contract regenerates from.
  6.0.0  (2026-08-05) dlv- id pattern narrow: `deliverable_id`'s string arm gains
    `^dlv-(?!placeholder-replace-with)[0-9a-zA-Z][0-9a-zA-Z.-]*$` (null arm untouched — null is
    the documented pre-backfill value). Same false-clear class as 5.0.0 one namespace over, and
    MAJOR by the same reasoning: a consumer holding 5.x semantics accepts ids the narrowed
    contract rejects. Supersedes handoff.schema.json's 5.0.0 NEGATIVE SPEC clause ("this narrow
    does NOT cover `deliverable_id`, which has no pattern in any schema").
    Deliberately NOT a mirror of 5.0.0's character class. `[a-z0-9-]` strands 24 live ids
    fleet-wide, all legitimate `dlv-<stub_id>` mints, because mint_deliverable_id's
    mint-from-stub path passes stub_id through verbatim with no case-folding — 23 uppercase in
    coordinator-content-repo (`computed-skills-B*`, `agent-fleet-G*` families) and 1 dot-bearing in
    example-retrieval-repo-ue-addon. Hence case-permissive, `.`-admitting, and NOT anchored on
    `-[0-9a-f]{6}` (the stub-origin shape carries no hex suffix; the corpus holds
    trailing-dash-before-hex slug-truncation artifacts). Verified twice independently: agent-klabauter
    swept 7 repos / 2200 non-null values, zero rejections; DoE re-derived on their own corpus,
    675 values, zero rejections, and confirmed the 23-id stranding count separately.
    SEQUENCING — THIS CONSTANT MOVES BEFORE THE BODY IT DESCRIBES, DELIBERATELY. The schema
    edit is DoE's: `coordinator/schemas/handoff.schema.json` is authored there and VENDORED
    here (`check_schema_drift` is a byte-for-byte tamper-check against DoE HEAD), so at this
    commit agent-klabauter's vendored copy does NOT yet carry the pattern and this emitter's output body
    is unchanged. That is not a violation of the bump rule below, which forbids two different
    bodies sharing one stamp — not one body briefly spanning two stamps. It is a hard
    precondition: DoE's `coordinator/tests/test_artifact_shape_contract_freshness.py`
    regenerates the bundle in-memory through THIS module against THEIR live schemas and diffs
    it against their committed bundle, so with the constant still at 5.0.0 their only options
    were to commit a red freshness gate or to commit a changed body stamped 5.0.0 — handing
    example-retrieval-repo/cockpit a narrowed domain under an unchanged version. Both doors shut until
    this moves. No consumer is exposed by the ordering: the stamped artifact lives in DoE's
    tree, so until they regenerate, no committed bundle anywhere carries 6.0.0. Their landing
    commit (pattern + regen + pin refresh + handoff.schema.json 5.0.0 -> 6.0.0 +
    plan.schema.json 1.6.0 -> 2.0.0) closes the window. Cross-repo edits were declined in both
    directions per DR-127 — no standing commit grant exists either way.
  6.1.0  (2026-08-13) `peer-set-entry` enters the bundle: DoE registered
    `coordinator/schemas/peer-set-entry.schema.json` at dead2ed6b (per-repo peer-set entry,
    code-comparison C2) and this emitter has never emitted it. `schema_count` 62 -> 63,
    `$defs` +1, zero removed. MINOR per the bump rule below — the delta is entirely additive.
    Classified rather than counted, and verified independently on both sides: 15 `$defs` change
    shape, with zero enum narrows, zero required-additions and zero property removals across the
    whole bundle. The one change that scans as a removal is not one —
    `sizing-object.scout_evidence.items.type: string` becomes `items.anyOf: [string, object]`,
    a widen.
    SEQUENCING — same shape as 6.0.0 above, one severity down: the constant moves before the
    body it describes. DoE's `test_artifact_shape_contract_freshness.py` regenerates in-memory
    through THIS module against THEIR live schemas, so with the constant at 6.0.0 their only
    doors were a red freshness gate or a changed body stamped 6.0.0 — two bodies under one
    stamp, which the bump rule forbids. No consumer is exposed in the window: the stamped
    artifact lives in DoE's tree, so until they regenerate no committed bundle anywhere carries
    6.1.0. They regenerate, commit the bundle, and own the DECISIONS.md row on their side; agent-klabauter
    owns only this constant. Cross-repo edits stay declined in both directions per DR-127.
    Requested in cross-repo/inbox/2026-08-13-coordinator-content-repo-em-contract-not-pinned-bump-6-1-0-owed-first.md.
  7.0.0  (2026-08-14) `reviewed_range` pattern narrow, PLUS the `census-document`
    registration DoE requested as a separate 6.2.0. One MAJOR covers both, deliberately.
    The narrow: `reviewed_range` array items gain
    `^[0-9a-f]{4,64}\\^?\\.{2,3}[0-9a-f]{4,64}$` on both `$defs["review-findings"]` and
    `$defs["run-report"]`, narrowing previously-unconstrained strings to a hex-SHA-range
    shape. Non-additive by the 5.0.0/6.0.0 reasoning — a consumer holding 6.x semantics
    accepts ranges the narrowed contract rejects — so MAJOR, and the additive majority
    around it does not soften that: the bump rule below keys on the presence of a
    non-additive change, not its share of the delta. Source narrow: DoE 8a6c58257.
    FIVE DELTAS RODE THIS STAMP, NOT THE TWO THIS ENTRY ORIGINALLY NAMED. The constant moved
    here at 7dc74dd0c; DoE then held their emit until a peer session's four schema bumps
    committed at 993891f5c, rather than regenerate against a staged index, so all five landed
    in the one body they stamped 7.0.0. Recorded on their side in
    coordinator/artifact-shape-contract/DECISIONS.md's 7.0.0 row; recorded here because this
    history is agent-klabauter's own account of what a stamp it owns covers, and naming two of five
    would leave the other three undiscoverable from this side. (1) `census-document`
    registered: `schema_count` 63 -> 64, `$defs` 77 -> 79, zero removed. The second new `$def`
    is `conversion-census-row`, THIS REPO'S row shape
    (coordinator_core/contract/conversion-census.schema.json) vendored into their envelope and
    hoisted out of its `$defs` — excluded from `schema_count` per the ProvenanceEnvelope
    convention (1.10.0 row). That vendoring is load-bearing for us: a change to our row shape
    changes their bundle body and owes a bump, and the row schema's own DRAFT status grants no
    exemption from that. (2)+(3) `review-findings` 3.0.0 -> 3.1.0 and `run-report`
    2.0.0 -> 2.1.0 WIDEN the very pattern this entry describes as narrowed — the committed
    regex is now `^[0-9a-f]{4,64}(?:\\^|~[0-9]+)?\\.{2,3}[0-9a-f]{4,64}$`, admitting a `~<N>`
    left endpoint alongside `^`. Net: narrowed against any pre-49dd0ecdc consumer, widened
    against the unstamped body, which makes 7.0.0 the first stamp under which the field's
    accepted-value set is honestly named. (4)+(5) `handoff` 8.0.0 -> 8.1.0 and
    `handoff-archived` 2.5.0 -> 2.6.0 adopt `reconcile_disposition` /
    `reconcile_disposition_reason` — optional strings, no `required` entry, no schema-level
    cross-field coupling. All four declare `x-bump-class: nested-field-additive`; note their
    declared version lives at `x-schema-version`, not `version` — only the emitted bundle uses
    a bare `version` key. Additive every one: the MAJOR is still paid for by the narrow alone.
    WHY THIS IS NOT THE USUAL CONSTANT-MOVES-FIRST SEQUENCING. 6.0.0 and 6.1.0 both
    record agent-klabauter moving the stamp ahead of a body DoE had yet to regenerate. This bump
    is the inverse and the rule's actual failure case: the narrowed body ALREADY LANDED
    in DoE's committed bundle at 49dd0ecdc ("refresh five generated artifacts their
    source commits left stale") under an unmoved 6.1.0 stamp. Two different bundle
    bodies have therefore shared one version stamp since that commit — precisely what
    the rule forbids. This constant is closing an open violation, not preceding a
    planned one.
    WHY 7.0.0 AND NOT THE REQUESTED 6.2.0. DoE asked separately for 6.2.0 MINOR to
    register `coordinator/schemas/census-document.schema.json` (`schema_count` 63 -> 64,
    `$defs` +1), on the stated premise that the delta is entirely additive — "zero enum
    narrows, zero required-additions, zero property removals". That premise was true
    when written and stopped being true at 49dd0ecdc. Landing 6.2.0 as MINOR would
    stamp the already-committed pattern narrowing as additive and leave the violation
    open under a new number. The census registration is genuinely additive and is
    carried here unchanged; it is the narrowing it would have travelled beside that
    forces MAJOR. Requesting session's DECISIONS.md row re-opens on their side.
    Both asks arrived as
    cross-repo/inbox/2026-08-14-coordinator-content-repo-em-bug-blitz-engine-plane-findings.md § 4 and
    cross-repo/inbox/2026-08-14-coordinator-content-repo-em-contract-bump-6-2-0-owed-for-census-document.md.
    Cross-repo edits stay declined in both directions per DR-127: agent-klabauter owns this
    constant, DoE owns the regen, the bundle commit, and the DECISIONS.md row.
  8.0.0  (2026-08-14) `conversion-census-row` — the vendored row shape this repo owns —
    changes non-additively at a1f3b7f72. `mechanical_part` and `judgment_part` go
    `type: string` -> `type: object`, each carrying the generation-relevant fields for the
    half it names (`mechanical_part.candidate_op`; `judgment_part.judgment_kind` /
    `round_trip` / `revalidate_at_dispatch`). A consumer holding the 7.0.0 stamp reads both
    as strings and every MIXED row now fails it, so MAJOR — and, as at 7.0.0, the additive
    majority around it does not soften the class: the bump rule keys on the presence of a
    non-additive change, not its share. The additive remainder in the same commit: the
    per-half fields also appear at row level for the single-classification rows,
    `judgment_kind` (named enum, advisory | untrusted_gate) replaces the ordinal
    `judgment_tier` the request originally carried, `round_trip` and
    `revalidate_at_dispatch` split one lossy enum into two orthogonal fields, and
    `x_producer` enters as the producer-namespaced object.
    THE `anyOf` SOFTENING WAS DECLINED ON BOTH SIDES. Admitting `[string, object]` for the
    two halves would preserve 7.x consumers, but it makes the per-half fields optional in
    practice and returns the scaffolder to guessing on exactly the rows this revision
    exists to disambiguate. DoE independently reached the same refusal; no anyOf lands.
    SEQUENCING — the constant-moves-first shape of 6.0.0/6.1.0, not 7.0.0's violation-closing
    inverse. DoE's committed bundle (their 0ca980633) vendors the row pinned at dd2e30c7b,
    the pre-revision string-parts shape, and is therefore stale against the DRAFT it claims
    to vendor. They re-vendor at a1f3b7f72 and regenerate once this constant moves, and have
    stated they will not regenerate against 7.0.0 — so no committed bundle anywhere carries
    8.0.0 until they do, and no consumer is exposed in the window. The row schema's own DRAFT
    status grants no exemption from owing this bump (7.0.0 row, same point).
    Requested in
    cross-repo/inbox/2026-08-14-coordinator-content-repo-em-census-field-set-answer-received-8-0-0-owed.md,
    superseding their earlier 6.2.0 ask. Cross-repo edits stay declined in both directions
    per DR-127: agent-klabauter owns this constant, DoE owns the re-vendor, the regen, the bundle
    commit, and the DECISIONS.md row.
  9.0.0  (2026-09-11) DoE's committed bundle had drifted from its own sources at an
    unchanged 8.0.0 stamp: 24 `$defs` differ from a fresh emit, so the stamp identified two
    different bodies. MAJOR on two non-additive changes. (1) `research-claim` gains required
    `id` and `claim_text`; a consumer holding 8.0.0 accepts records that now fail. (2)
    `plan-tasks.writes` items gain a trailing-separator-refusing `pattern`, refusing a trailing separator, and the
    same bump adds `writes_under` (DoE plan-tasks 2.0.0, their 1f0001b0c; the emitter half is
    this repo's f9777bdffc). The additive remainder is large and does not soften the class,
    per the bump rule below: `plan` gains the mise-prep and exit-criterion fields, `handoff`
    the aggregate-execution and claim-identity fields, the three backlog schemas their
    deferral-grant fields, and `group-em-nomination`, `known-red-registry` and
    `plan-approvability-judgment` emit their full property sets for the first time.
    SEQUENCING inverts the usual shape, and the reason is recorded rather than assumed: the
    drift was already committed on DoE's side, so this constant moves to STAMP a body that
    exists, not ahead of one. DoE regenerates and commits the bundle in the same pass.
    LANDED BY coordinator-content-repo-em, not this repo, under explicit per-session PM assent ("it is
    yours to fix") after DoE asked for the bump in
    state/cross-repo/inbox/2026-09-11-coordinator-content-repo-em-plan-tasks-2-0-0-and-contract-regen.md.
    That is the DR-127 exception, not its retirement: the standing decline in the 7.0.0 and
    8.0.0 rows above still governs every bump without such assent.
  9.1.0  (2026-09-12) ProvenanceEnvelope SUB_SHAPES catches up to the cockpit contract's
    4.7.0: `source_kind` gains `p4_server`/`p4_workspace`, `ref` gains a closed
    `{stream, change}` arm, and the non-null-ref conditional covers the p4 kinds. MINOR —
    additive, no `$defs` removed, no enum narrowed. Recorded here late (b7f498b92a moved the
    constant without a history line).
  9.2.0  (2026-09-22) `queue-grind-profile` registered: DoE's
    `coordinator/schemas/queue-grind-profile.schema.json` (coordinator-content-repo 4b7ea5ddc,
    x-schema-version 1.0.0), picked up by directory discovery. `schema_count` 69 -> 70; its 12
    local `$defs` hoist to the bundle root (`$defs` 85 -> 98), zero removed. The same body
    carries DoE's additive `lesson-entry` and `lessons-outbox` 1.0.0 -> 1.1.0: five optional
    properties and `lesson-entry.status` gaining `discarded`, no `required` added. MINOR per
    the bump rule below. Plan: docs/plans/2026-09-21-bug-blitz-emitter-engine-leg.md, C13.
  10.0.0 (2026-09-22) MAJOR: `queue-grind-profile` gains the optional
    `hand_back_types` property, and `source` gains an optional `args` object plus
    `required: [op]`. The required-add is non-additive — a consumer holding 9.2.0
    accepts `source: {}`, which now fails. `schema_count` 70 and `$defs` 98
    unchanged. Also closes a 9.2.0 stamp collision (an unpublished 9.3.0 stamp for
    the `hand_back_types`/wording delta alone is superseded by this one).
  11.0.0 (2026-09-22) MAJOR: `queue-grind-profile` 3.0.0 -> 4.0.0 narrows
    `appetite.*.where` from a bare array to DNF AND-clauses of
    `[field, queue_grind_where_operator, value?]` tuples, and wires or deletes the
    unreferenced `queue_grind_regenerate_op` and `queue_grind_knob` $defs. A narrowing is
    non-additive — a consumer holding 10.0.0 accepts a malformed clause, which now fails —
    so MAJOR, although every shipped profile's clauses already conform. Sequencing:
    constant-moves-first, like 6.0.0 — DoE regenerates against this stamp.
  11.1.0 (2026-09-24) MINOR: `plan` 2.21.0 widens `status` by non-terminal `blocked`,
    and the bundle picks up `closed_partial` (in plan.schema.json since 2.19.0 but never
    regenerated). Enum-widen only, so additive. Aligns the bundle with cockpit 4.8.0/4.9.0
    PlanSummary.status. Constant-moves-first — DoE regenerates against this stamp.
  12.0.0 (2026-09-24) MAJOR: `plan-tasks` 3.0.0 (PM-adopted, DoE cf21c5adc) requires
    `pm_approved: true` on a deferred row. A const is a narrowing — a document 11.1.0
    accepted can now fail — so MAJOR. Constant-moves-first — DoE regenerates against
    this stamp.
  12.1.0 (2026-10-22) MINOR: additive enum widen of the `plan` liveness mapping by the
    terminal `closed` status (DONE, beside `abandoned`). Constant-moves-first — DoE
    regenerates against this stamp.
  12.2.0 (2026-11-03) MINOR: additive glob widen — DoE c97530993e lets eight
    `x-coordinator-applies_to` globs match flat-or-sharded layouts (research run dirs:
    claims.json, *.md, coverage-audit, gap-report; C8 month shards: state/sizings,
    state/handoffs, docs/plans, docs/plans/*.seam.yaml). Constant-moves-first.
Bump rule (unchanged from JS): additive $defs/enum-widen changes stay minor; any
non-additive change (enum-narrow, field/required removal) bumps MAJOR regardless of
whether a vendored consumer version-asserts yet — two different bundle bodies must
never share a version stamp.

Cross-repo data-layer reuse: YAML-dialect parsing (parse_yaml, load_schemas, match_schema,
parse_frontmatter — schema.js lines 33-397/524-737) is NOT re-derived here. This module
imports load_schemas from coordinator_core.frontmatter.schema_validate (T4d-g1a port,
already landed) — see that module's own docstring for the YAML-dialect negative-spec.
This module owns ONLY the artifact-shape-contract-specific translation layer:
fieldToJsonSchema/schemaToJsonSchema (schema.js lines 61-224), the LIVENESS_MAPPING and
SUB_SHAPES contract data (schema.js lines 227-556), and the emit/CLI-wiring surface
(schema.js lines 558-643).

Negative-spec (faithful port, not a redesign):
  - Unrecognised field descriptors emit `{description: "[emit-note] ..."}` (permissive,
    never silently dropped) — mirrors schema.js fieldToJsonSchema's fallback branches.
  - SUB_SHAPES keys colliding with a schemas/*.yaml|*.schema.json schema name is a
    fail-loud refusal-to-emit (rc=1), not a silent overwrite — mirrors the JS
    Object.assign collision guard (schema.js lines 602-609).
  - schema_count counts ONLY schemas/*.yaml|*.schema.json artifact types; injected
    SUB_SHAPES (ProvenanceEnvelope) are NOT counted — mirrors the JS comment at
    schema.js lines 600-602.
  - `emitted_at` is deliberately NOT emitted (dropped in the JS oracle to keep output
    byte-deterministic across runs for the committed-artifact drift guard) — do not
    reintroduce a timestamp field.

Exit codes (parity-critical):
  0 — contract emitted successfully.
  1 — business failure: SCHEMAS is empty (refusing to emit an empty contract), OR a
      SUB_SHAPES key collides with a registered schema name. Mirrors the JS oracle's
      two `process.exit(1)` call sites (schema.js lines 573-574, 606-608).
  2 — DEDICATED transport/config-failure code (coordinator root not resolvable via the
      EMIT_ARTIFACT_SHAPE_CONTRACT_COORDINATOR_ROOT env var, the schemas directory is
      missing, or that directory is a PUBLISHED SUBSET rather than the authoring corpus —
      the root points at the one-way publish mirror, a fault in WHERE it points, not in
      the corpus's own content, which is what rc=1 reports).
      The JS oracle has no equivalent state (it always resolves its own
      __dirname-relative COORDINATOR constant) — this rc is new surface introduced by
      the cross-repo split (this module runs agent-klabauter-side, schemas live DoE-side) and is
      deliberately a code the business logic never returns (porter-brief addendum § 3b).
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, List

from coordinator_core.frontmatter.schema_corpus import published_subset_reason
from coordinator_core.frontmatter.schema_validate import load_schemas
from coordinator_core.lifecycle_constants import (
    HANDOFF_TERMINAL_DEPLOYMENT,
    HANDOFF_TERMINAL_STATUS,
)
from coordinator_core.ops.records_query import liveness as _records_liveness
from coordinator_core.session.declared_writes import declare_write


CONTRACT_VERSION = "12.2.0"

GENERATES = []

# Env var read by main() to locate the coordinator-content-repo coordinator/ root (schemas/ input,
# artifact-shape-contract/ default output). Set by the DoE-side polyglot trampoline,
# which computes this from its own __file__ location (bin/../ = coordinator/) before
# calling main(argv) — mirrors how the JS oracle derives COORDINATOR from __dirname.
COORDINATOR_ROOT_ENV = "EMIT_ARTIFACT_SHAPE_CONTRACT_COORDINATOR_ROOT"

# Output-dir override env var — literal name preserved from the JS oracle
# (schema.js line 56: ARTIFACT_CONTRACT_OUT_DIR) so existing test tooling that sets
# this var to redirect output to a tmp dir keeps working unchanged.
OUT_DIR_ENV = "ARTIFACT_CONTRACT_OUT_DIR"


SCALAR_TYPES: dict[str, dict] = {
    "string": {"type": "string"},
    "iso-date": {"type": "string", "format": "date"},
    "iso-datetime": {"type": "string", "format": "date-time"},
    "timestamp": {"type": "string", "format": "date-time"},
    "iso-date-or-datetime": {
        "anyOf": [
            {"type": "string", "format": "date"},
            {"type": "string", "format": "date-time"},
        ]
    },
    "boolean": {"type": "boolean"},
    "number": {"type": "number"},
    "list-of-string": {"type": "array", "items": {"type": "string"}},
    "string-or-null": {"type": ["string", "null"]},
    "number-or-null": {"type": ["number", "null"]},
    "string-or-list-of-string": {
        "anyOf": [
            {"type": "string"},
            {"type": "array", "items": {"type": "string"}},
        ]
    },
    "any": {
        "description": "heterogeneous hand-authored value — permissive by design (no type enforcement)"
    },
}


def field_to_json_schema(field_name: str, descriptor: Any) -> dict:
    """Convert a field descriptor from the coordinator YAML schema subset into a
    JSON Schema fragment. Port of schema.js fieldToJsonSchema (lines 103-149).

    Deep-copies SCALAR_TYPES entries (mirrors the JS structuredClone fix, F3) so the
    iso-date-or-datetime token's nested anyOf list is never shared by reference across
    fields — a mutation by one caller must not leak into every other field using it.
    """
    if isinstance(descriptor, str):
        scalar = SCALAR_TYPES.get(descriptor)
        if scalar is not None:
            return copy.deepcopy(scalar)
        return {"description": f'[emit-note] unrecognised field type "{descriptor}" for field "{field_name}"'}

    if isinstance(descriptor, dict):
        if descriptor.get("type") == "enum" and isinstance(descriptor.get("values"), list):
            frag: dict = {"enum": descriptor["values"]}
            if descriptor.get("description"):
                frag["description"] = descriptor["description"]
            return frag

        if descriptor.get("type") == "object" and isinstance(descriptor.get("fields"), dict):
            properties = {}
            for sub_name, sub_desc in descriptor["fields"].items():
                properties[sub_name] = field_to_json_schema(f"{field_name}.{sub_name}", sub_desc)
            frag = {"type": "object", "properties": properties}
            if descriptor.get("description"):
                frag["description"] = descriptor["description"]
            return frag

        descriptor_type = descriptor.get("type")
        if isinstance(descriptor_type, str) and descriptor_type in SCALAR_TYPES:
            frag = dict(SCALAR_TYPES[descriptor_type])
            if descriptor.get("description"):
                frag["description"] = descriptor["description"]
            return frag

        if "type" not in descriptor:
            properties = {}
            for sub_name, sub_desc in descriptor.items():
                properties[sub_name] = field_to_json_schema(f"{field_name}.{sub_name}", sub_desc)
            return {"type": "object", "properties": properties}

        return {"description": f'[emit-note] unrecognised descriptor for field "{field_name}": {json.dumps(descriptor)}'}

    return {"description": f'[emit-note] null/missing descriptor for field "{field_name}"'}


def schema_to_json_schema(schema_name: str, schema: dict, src_file: str) -> dict:
    if schema.get("_isJsonSchema") is True:
        emitted: dict = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": schema_name,
            "description": schema.get("description") or f"Coordinator artifact schema: {schema_name}. Source: schemas/{src_file}.",
            "type": schema.get("type") or "object",
        }
        if isinstance(schema.get("properties"), dict):
            emitted["properties"] = schema["properties"]
        if isinstance(schema.get("required"), list) and len(schema["required"]) > 0:
            emitted["required"] = schema["required"]
        if schema.get("applies_to"):
            emitted["x-coordinator-applies_to"] = schema["applies_to"]
        if isinstance(schema.get("allOf"), list):
            emitted["allOf"] = schema["allOf"]
        if "additionalProperties" in schema:
            emitted["additionalProperties"] = schema["additionalProperties"]
        return emitted

    properties: dict = {}
    required: list = []

    required_block = schema.get("required")
    if isinstance(required_block, dict):
        for field, descriptor in required_block.items():
            properties[field] = field_to_json_schema(field, descriptor)
            required.append(field)

    optional_block = schema.get("optional")
    if isinstance(optional_block, dict):
        for field, descriptor in optional_block.items():
            properties[field] = field_to_json_schema(field, descriptor)

    json_schema: dict = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": schema_name,
        "description": f"Coordinator artifact schema: {schema_name}. Source: schemas/{src_file}.",
        "type": "object",
        "properties": properties,
    }

    if len(required) > 0:
        json_schema["required"] = required

    if schema.get("applies_to"):
        json_schema["x-coordinator-applies_to"] = schema["applies_to"]

    return json_schema


# ---------------------------------------------------------------------------
# Cross-type liveness mapping (first-class contract data)
# ---------------------------------------------------------------------------
# Transcribed verbatim from schema.js LIVENESS_MAPPING (lines 241-408), itself
# transcribed from bin/query-records.js liveness() + canonical-artifact-shapes.md
# § The Cross-Type Liveness Predicate. This is the forward seam for tc-5: example-retrieval-repo
# derives its LIVE/BLOCKED/DONE derivation FROM this published mapping — it does NOT
# re-read query-records.js.
#
# C8b dedup (2026-07-27, plan-line-item-resolution-model): this table used to be a
# second hand-maintained copy of the SAME per-status LIVE/BLOCKED/DONE answers that
# coordinator_core.ops.records_query.liveness() computes at runtime — the "verbatim
# transcribed from ... liveness()" note above is the tell that it was always meant
# to follow that function, not drift independently alongside it. The per-status
# "mapping"/"axes" leaf VALUES below are now derived by calling ``liveness()``
# directly (via ``_derive_status_mapping``/``_derive_axis_mapping`` below) rather
# than re-typed as literals, so the two representations cannot silently disagree
# again. Direction chosen deliberately: this contract-emitter module imports FROM
# records_query (the runtime engine, and the historically-original source per the
# transcription note above), not the reverse — records_query is a leaner,
# lower-level module (no schema-loading/JSON-Schema-translation machinery) and
# stays free of any dependency on this publishing/emission surface.
# The richer per-type STRUCTURE (combination_rule, axis/axes, note, default,
# spec references) stays hand-authored here — only the leaf status→result
# answers are mechanically derived; declarative shape and code-branch shape are
# different questions than the values a set of test inputs would reproduce.
# ---------------------------------------------------------------------------


def _derive_status_mapping(record_type: str, statuses: List[str]) -> dict:
    return {status: _records_liveness({"status": status}, record_type) for status in statuses}


def _derive_axis_mapping(record_type: str, field: str, values: List[str]) -> dict:
    return {value: _records_liveness({field: value}, record_type) for value in values}


# Explicit display-order tuples for the handoff axes (status, deployment_state).
# HANDOFF_TERMINAL_STATUS / HANDOFF_TERMINAL_DEPLOYMENT (lifecycle_constants,
# the SSOT) are unordered frozensets, but this contract is a vendored,
# byte-identity-checked artifact (DoE's test_artifact_shape_contract_freshness.py
# regenerates and diffs against a committed bundle) — a `sorted()` derivation
# would silently reorder consumer-facing bytes on any future Python/hash-seed
# change with no version bump. Order is therefore hand-authored here once, and
# checked against the SSOT below rather than trusted to stay in sync silently.
_HANDOFF_STATUS_DISPLAY_ORDER: tuple[str, ...] = ("claimed", "consumed", "superseded")

# deployment_state's display order additionally carries the three live
# (non-terminal) values, which have no SSOT constant — only the terminal tail
# is checked against HANDOFF_TERMINAL_DEPLOYMENT.
_HANDOFF_DEPLOYMENT_LIVE_DISPLAY_ORDER: tuple[str, ...] = ("awaiting_gate", "ready_to_fire", "in_flight")
_HANDOFF_DEPLOYMENT_TERMINAL_DISPLAY_ORDER: tuple[str, ...] = ("shipped", "continued", "closed", "abandoned")
_HANDOFF_DEPLOYMENT_DISPLAY_ORDER: tuple[str, ...] = (
    _HANDOFF_DEPLOYMENT_LIVE_DISPLAY_ORDER + _HANDOFF_DEPLOYMENT_TERMINAL_DISPLAY_ORDER
)


def _assert_axis_display_order_covers_ssot(
    axis_name: str, display_order: tuple[str, ...], ssot: frozenset[str], *, exact: bool
) -> None:
    order_set = set(display_order)
    ok = order_set == ssot if exact else order_set >= ssot
    if ok:
        return
    missing = sorted(ssot - order_set)
    unexpected = sorted(order_set - ssot) if exact else []
    raise RuntimeError(
        f"coordinator_core/ops/emit_artifact_shape_contract.py: handoff.{axis_name} "
        f"display order has drifted from lifecycle_constants — missing from display "
        f"order: {missing}; unexpected in display order: {unexpected}. Update the "
        "display-order tuple in this module to match the SSOT, preserving intended "
        "display order (do NOT sort — see the comment above on vendored-bundle "
        "byte-identity)."
    )


_assert_axis_display_order_covers_ssot(
    "status", _HANDOFF_STATUS_DISPLAY_ORDER, HANDOFF_TERMINAL_STATUS, exact=True
)
_assert_axis_display_order_covers_ssot(
    "deployment_state", _HANDOFF_DEPLOYMENT_DISPLAY_ORDER, HANDOFF_TERMINAL_DEPLOYMENT, exact=False
)

LIVENESS_MAPPING: dict = {
    "version": CONTRACT_VERSION,
    "spec_backlink": "docs/wiki/canonical-artifact-shapes.md § The Cross-Type Liveness Predicate",
    "implementation_ref": "bin/query-records.js liveness(fm, type)",
    "note": "Rules evaluated in order; first match wins. Unknown values resolve LIVE (open posture).",
    "types": {
        "handoff": {
            "combination_rule": "two-axis",
            "note": "status and deployment_state combine; see axes. DR-084: status new-vocab is claimed (was consumed); superseded is archived-schema-only grandfather, never written. deployment_state new-vocab is continued|closed (was abandoned); read-side stays dual-tolerant on both axes.",
            "axes": {
                "status": _derive_axis_mapping(
                    "handoff", "status", list(_HANDOFF_STATUS_DISPLAY_ORDER)
                ),
                "deployment_state": _derive_axis_mapping(
                    "handoff",
                    "deployment_state",
                    list(_HANDOFF_DEPLOYMENT_DISPLAY_ORDER),
                ),
            },
            "combination_logic": [
                {
                    "condition": (
                        "status ∈ {" + ",".join(_HANDOFF_STATUS_DISPLAY_ORDER) + "} OR "
                        "deployment_state ∈ {" + ",".join(_HANDOFF_DEPLOYMENT_TERMINAL_DISPLAY_ORDER) + "}"
                    ),
                    "result": "DONE",
                },
                {"condition": "deployment_state == awaiting_gate", "result": "BLOCKED"},
                {"condition": "otherwise", "result": "LIVE"},
            ],
        },
        "handoff-archived": {
            "note": "Same schema and combination rule as handoff.",
            "combination_rule": "two-axis",
            "ref": "handoff",
        },
        "cross-repo-memo": {
            "combination_rule": "single-axis",
            "axis": "status",
            "mapping": _derive_status_mapping(
                "cross-repo-memo",
                ["open", "in_progress", "actioned", "reviewed", "action_taken", "closed", "superseded"],
            ),
            "default": "LIVE",
        },
        "plan": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "deployment_state is IGNORED for plan (plans have no deployment_state).",
            # Derived like its single-axis siblings below (2026-07-27, superseding the
            # prior literal-dict holdout): coordinator-content-repo coordinator/tests/
            # test_plan_status_enum_parity.py now cross-checks this mapping's KEYS
            # against plan.schema.json's status enum by importing this module and
            # reading LIVENESS_MAPPING directly (value-based), rather than
            # regex-parsing a literal mapping block from this file's source text —
            # so a derived-call shape here no longer breaks that cross-repo parity
            # check the way a bare regex match on a literal dict would have.
            "mapping": _derive_status_mapping(
                "plan",
                ["draft", "reviewed", "approved", "blocked", "executing", "landed", "implemented", "closed_partial", "deferred", "abandoned", "closed", "superseded"],
            ),
            "default": "LIVE",
        },
        "decision": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "An accepted decision record is terminal — no further lifecycle transitions expected.",
            "mapping": _derive_status_mapping(
                "decision", ["proposed", "accepted", "deprecated", "superseded"]
            ),
            "default": "LIVE",
        },
        "improvement-queue": {
            "combination_rule": "single-axis",
            "axis": "status",
            "query_type": "improvement",
            "mapping": _derive_status_mapping("improvement", ["open", "closed", "deferred"]),
            "default": "LIVE",
        },
        "bug-backlog": {
            "combination_rule": "single-axis",
            "axis": "status",
            "query_type": "bug",
            "mapping": _derive_status_mapping("bug", ["open", "closed", "wontfix", "deferred"]),
            "default": "LIVE",
            "notes": {
                "wontfix": "Terminal — conscious rejection, not deferred work.",
            },
        },
        "debt-backlog": {
            "combination_rule": "single-axis",
            "axis": "status",
            "query_type": "debt",
            "mapping": _derive_status_mapping("debt", ["open", "closed", "deferred"]),
            "default": "LIVE",
        },
        "lesson": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "Status is derived at query time by parseLessonsFile from prose conventions; not a stored frontmatter field.",
            "mapping": _derive_status_mapping("lesson", ["resolved", "open"]),
            "default": "LIVE",
        },
        "roadmap": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "Forward horizon/portfolio record. blocked resolves LIVE (in-flight), NOT the BLOCKED liveness bucket — that bucket is reserved for handoff awaiting_gate and plan deferred. Spec: example-initiative example-workstream example-repo Ask 1.",
            "mapping": _derive_status_mapping(
                "roadmap", ["planning", "active", "blocked", "shipped", "archived"]
            ),
            "default": "LIVE",
        },
        "tracker": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "Current status board / action register; one per repo. Spec: example-initiative example-workstream example-repo Ask 5 promote.",
            "mapping": _derive_status_mapping("tracker", ["active", "archived"]),
            "default": "LIVE",
        },
        "health-status": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "Periodic health summary/ledger. Liveness keys on status (lifecycle axis), NOT on health (posture axis — HEALTHY/WATCH/ACTION/CRITICAL). Spec: example-initiative example-workstream example-repo Ask 5 promote.",
            "mapping": _derive_status_mapping("health-status", ["active", "archived"]),
            "default": "LIVE",
        },
        "decision-guide": {
            "combination_rule": "single-axis",
            "axis": "status",
            "note": "Consolidated/distilled terminal shape of a DR corpus (container document; liveness keys on document currency, NOT per-decision lifecycle). Sibling of per-record `decision` — per-file decision remains the escape hatch for individually-tracked/contested decisions. Spec backlink: cross-repo/inbox/2026-06-27-example-stats-repo-decision-records-fleet-share.md § Q2.",
            "mapping": _derive_status_mapping("decision-guide", ["active", "archived"]),
            "default": "LIVE",
        },
    },
}

# ---------------------------------------------------------------------------
# Injected sub-shapes (NOT schemas/*.yaml|*.schema.json artifact types)
# ---------------------------------------------------------------------------
# Reusable cross-cutting shapes that emitted fleet records EMBED (via $ref), as
# opposed to the artifact TYPES generated from schemas/. Coordinator owns the
# canonical shape (ratified tri-plane boundary: contract-lives-in-coordinator
# polarity) and publishes it here for the fleet to vendor; coordinator itself
# writes no files of this shape, so it is NOT a schemas/ entry and is NOT
# counted in schema_count. PascalCase key distinguishes sub-shapes from the
# kebab-case artifact types. Transcribed verbatim from schema.js SUB_SHAPES
# (lines 423-556).
# Spec backlink: cross-repo/inbox/2026-07-03-add-provenance-envelope-to-artifact-contract.md
# ---------------------------------------------------------------------------

SUB_SHAPES: dict = {
    "ProvenanceEnvelope": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "ProvenanceEnvelope",
        "description": "Cross-cutting provenance sub-shape embedded by emitted fleet work-state records (emission embeds provenance embeds artifact-shape-conformant record). Owned by coordinator-claude per the ratified tri-plane boundary; agent-klabauter emits conformant instances, example-retrieval-repo/cockpit vendor it. NOT a coordinator-local artifact type (no applies_to; coordinator writes no files of this shape).",
        "type": "object",
        "properties": {
            "source_kind": {
                "enum": ["github_graphql", "github_rest", "git_commit", "local_fs", "coordinator_artifact", "transcript_summary", "sec_edgar", "code_comparison", "p4_server", "p4_workspace"],
                "description": "How the fact was obtained. github_*, git_commit, p4_server and p4_workspace are VCS-backed and carry a non-null ref; local_fs, coordinator_artifact, transcript_summary, sec_edgar, and code_comparison are filesystem/artifact/consumer/regulatory/code-comparison-derived and carry no ref.",
            },
            "repo": {
                "type": "string",
                "description": "Repo slug the fact pertains to.",
            },
            "ref": {
                "anyOf": [
                    {
                        "anyOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "branch": {"type": "string"},
                                    "sha": {"type": "string"},
                                },
                                "required": ["branch", "sha"],
                                "additionalProperties": False,
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "stream": {"type": "string"},
                                    # SafeInt bounds, as the cockpit envelope
                                    # emits them (Zod z.number().int() clamps to
                                    # JS MIN/MAX_SAFE_INTEGER). Parity is byte-
                                    # equal, so these must be carried here too.
                                    "change": {
                                        "type": "integer",
                                        "minimum": -9007199254740991,
                                        "maximum": 9007199254740991,
                                    },
                                },
                                "required": ["stream", "change"],
                                "additionalProperties": False,
                            },
                        ]
                    },
                    {"type": "null"},
                ],
                "description": "VCS ref the fact was observed at. Present-as-null (D9): key always present; non-null for VCS-backed sources (git arm {branch, sha} for github_* / git_commit, Perforce arm {stream, change} for p4_server / p4_workspace), null for local_fs / coordinator_artifact / transcript_summary / sec_edgar / code_comparison. Untagged union — the arms are closed and their field sets disjoint, so presence discriminates. Bidirectional conditional enforces the polarity.",
            },
            "path": {
                "type": "string",
                "description": "Source path (repo-relative file path, or artifact locus) the fact was derived from.",
            },
            "observed_at": {
                "type": "string",
                "format": "date-time",
                "description": "ISO-8601 timestamp when the fact was observed/emitted.",
            },
            "derivation": {
                "enum": ["raw", "parsed", "rolled_up", "computed", "synthesized"],
                "description": "Processing stage of the fact: raw (as-fetched), parsed (structured), rolled_up (aggregated), computed (derived, D2), synthesized (agent-derived from other facts rather than fetched/parsed/aggregated, D42).",
            },
            "entity_anchor": {
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string"},
                            "value": {"type": "string"},
                        },
                        "required": ["kind", "value"],
                        "additionalProperties": False,
                    },
                    {"type": "null"},
                ],
                "description": 'Entity-first join anchor. Present-as-null (mirrors ref): non-null for entity-anchored facts (e.g. {kind: "competitor_uid", value: "..."}), null for repo-anchored facts. kind is an open string (DR-301), not a closed enum. Anchorless guard (allOf clause iii) enforces repo !== "" OR (entity_anchor !== null AND entity_anchor.value !== ""). Well-formedness guard (allOf clause iv) additionally enforces that a present entity_anchor has non-empty kind AND value, unconditional on repo.',
            },
        },
        "required": ["source_kind", "repo", "ref", "path", "observed_at", "derivation", "entity_anchor"],
        "additionalProperties": False,
        "allOf": [
            {
                "if": {
                    "properties": {"source_kind": {"enum": ["github_graphql", "github_rest", "git_commit", "p4_server", "p4_workspace"]}},
                    "required": ["source_kind"],
                },
                "then": {
                    "properties": {"ref": {"not": {"type": "null"}}},
                },
            },
            {
                "if": {
                    "properties": {"source_kind": {"enum": ["local_fs", "coordinator_artifact", "transcript_summary", "sec_edgar", "code_comparison"]}},
                    "required": ["source_kind"],
                },
                "then": {
                    "properties": {"ref": {"type": "null"}},
                },
            },
            {
                "if": {
                    "properties": {"repo": {"const": ""}},
                    "required": ["repo"],
                },
                "then": {
                    "properties": {
                        "entity_anchor": {
                            "type": "object",
                            "properties": {
                                "value": {"not": {"const": ""}},
                            },
                            "required": ["kind", "value"],
                        },
                    },
                    "required": ["entity_anchor"],
                },
            },
            {
                # (iv) well-formedness guard, UNCONDITIONAL on repo (2026-07-14 hardening): a
                # present entity_anchor must have non-empty kind AND value, regardless of repo.
                "if": {
                    "properties": {"entity_anchor": {"type": "object"}},
                    "required": ["entity_anchor"],
                },
                "then": {
                    "properties": {
                        "entity_anchor": {
                            "properties": {
                                "kind": {"not": {"const": ""}},
                                "value": {"not": {"const": ""}},
                            },
                        },
                    },
                },
            },
        ],
    },
}

_CROSS_SCHEMA_REF_PREFIX = "https://coordinator.local/schemas/"
_CROSS_SCHEMA_REF_SUFFIX = ".schema.json"


def _fragment_pointer(ref_value: str) -> str:
    """JSON-pointer tail of a `...schema.json#/a/b` ref, relocated under the bundled def; "" when absent."""
    return ref_value.partition("#")[2]


def _rewrite_cross_schema_refs(defs: dict) -> str | None:
    """Walk every `$defs` entry and rewrite in place any `$ref` VALUE carrying the
    `https://coordinator.local/schemas/<name>.schema.json` convention to
    `#/$defs/<name>`, when `<name>` is a key in *defs*.

    shell-doc-ok: quotes real JSON-Schema `$defs`/`$ref`/`$id` pointer syntax.

    Only the `$ref` key's value is ever rewritten — `$id` (including the bundle's own
    top-level `$id`, which lives outside `defs` entirely and is never passed here) and
    any string that merely happens to contain the URL inside a `description`/
    `$comment` are left untouched, since the match is keyed on the dict KEY `$ref`,
    not on string content anywhere in the tree.

    Returns None on success (defs mutated in place, key order preserved — no dict is
    rebuilt, only existing `$ref` values are overwritten, so json.dumps insertion
    order is unaffected). Returns a diagnostic message the moment a `$ref` carries the
    coordinator.local/schemas/ prefix but names a schema absent from *defs* — rewrites
    already applied to defs encountered earlier in the walk are harmless leftovers
    (still-correct pointer rewrites) since the caller refuses to emit ANY output on a
    non-None return; refusing to emit an unresolvable ref is this generator's
    established posture (see the empty-SCHEMAS and SUB_SHAPES-collision guards above).
    """

    def _target_name(ref_value: str) -> str:
        name = ref_value[len(_CROSS_SCHEMA_REF_PREFIX):].partition("#")[0]
        if name.endswith(_CROSS_SCHEMA_REF_SUFFIX):
            name = name[: -len(_CROSS_SCHEMA_REF_SUFFIX)]
        return name

    def _walk(node: Any, enclosing_def_name: str) -> str | None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref" and isinstance(value, str) and value.startswith(_CROSS_SCHEMA_REF_PREFIX):
                    name = _target_name(value)
                    if name not in defs:
                        return (
                            f'cross-schema $ref "{value}" in $defs.{enclosing_def_name} '
                            f'names unregistered schema "{name}"'
                        )
                    node[key] = f"#/$defs/{name}{_fragment_pointer(value)}"
                else:
                    err = _walk(value, enclosing_def_name)
                    if err is not None:
                        return err
        elif isinstance(node, list):
            for item in node:
                err = _walk(item, enclosing_def_name)
                if err is not None:
                    return err
        return None

    for def_name, def_body in defs.items():
        err = _walk(def_body, def_name)
        if err is not None:
            return err
    return None


def _emit(coordinator_root: str) -> int:
    """Load schemas from `<coordinator_root>/schemas`, translate + emit the bundle.

    Returns the business exit code (0 success, 1 empty-schema-set or SUB_SHAPES
    collision) — port of schema.js main() (lines 562-643).
    """
    schemas_dir = os.path.join(coordinator_root, "schemas")
    if not os.path.isdir(schemas_dir):
        print(
            f"emit-artifact-shape-contract: schemas directory not found: {schemas_dir}",
            file=sys.stderr,
        )
        return 2

    subset_reason = published_subset_reason(schemas_dir)
    if subset_reason is not None:
        print(
            f"emit-artifact-shape-contract: refusing to emit from a published subset — "
            f"{subset_reason}. Point {COORDINATOR_ROOT_ENV} at the authoring checkout.",
            file=sys.stderr,
        )
        return 2

    out_dir = os.environ.get(OUT_DIR_ENV)
    out_dir = os.path.abspath(out_dir) if out_dir else os.path.join(coordinator_root, "artifact-shape-contract")

    schemas = load_schemas(schemas_dir)
    schema_names = sorted(k for k in schemas.keys() if not k.startswith("_"))

    if len(schema_names) == 0:
        print(
            "emit-artifact-shape-contract: SCHEMAS is empty — refusing to emit an empty contract.",
            file=sys.stderr,
        )
        return 1

    defs: dict = {}
    count = 0
    issues: List[str] = []

    hoisted_defs: dict = {}

    for name in schema_names:
        schema = schemas[name]
        src_file = f"{name}.yaml"
        try:
            defs[name] = schema_to_json_schema(name, schema, src_file)
            count += 1

            if schema.get("_isJsonSchema") is True and isinstance(schema.get("$defs"), dict):
                for def_name, def_schema in schema["$defs"].items():
                    if def_name in hoisted_defs:
                        if json.dumps(hoisted_defs[def_name], sort_keys=True) != json.dumps(def_schema, sort_keys=True):
                            issues.append(
                                f'$defs hoist collision: "{def_name}" is defined differently by '
                                f'multiple source schemas (already hoisted, then redefined by "{name}")'
                            )
                        continue
                    hoisted_defs[def_name] = def_schema
        except Exception as err:  # noqa: BLE001 — mirrors JS catch(err) { issues.push(err.message) }
            issues.append(f'schema "{name}": {err}')

    for key in hoisted_defs:
        if key in defs:
            print(
                f'emit-artifact-shape-contract: hoisted $defs key "{key}" collides with a '
                "schemas/*.yaml artifact type name — refusing to emit.",
                file=sys.stderr,
            )
            return 1
    defs.update(copy.deepcopy(hoisted_defs))

    if issues:
        print("emit-artifact-shape-contract: schema translation issues:", file=sys.stderr)
        for issue in issues:
            print(f"  - {issue}", file=sys.stderr)

    for key in SUB_SHAPES:
        if key in defs:
            print(
                f'emit-artifact-shape-contract: SUB_SHAPES key "{key}" collides with a schemas/*.yaml schema — refusing to emit.',
                file=sys.stderr,
            )
            return 1
    defs.update(copy.deepcopy(SUB_SHAPES))

    # Rewrite $id-style cross-schema $refs into their bundled #/$defs/<name> location
    # now that the full registered-name set (artifact types + hoisted + SUB_SHAPES)
    # is known. Must run after both merges above — a ref naming a hoisted-only or
    # SUB_SHAPES-only def would false-negative as "unregistered" if run earlier.
    # shell-doc-ok: quotes real JSON-Schema `$id`/`$defs`/`$ref` pointer syntax.
    ref_rewrite_error = _rewrite_cross_schema_refs(defs)
    if ref_rewrite_error is not None:
        print(
            f"emit-artifact-shape-contract: {ref_rewrite_error} — refusing to emit an "
            "unresolvable cross-schema $ref.",
            file=sys.stderr,
        )
        return 1

    bundle: dict = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://coordinator.local/artifact-shape-contract.schema.json",
        "$comment": 'handoff-archived.status includes "superseded" (retired as a write status 2026-06-26) intentionally — retained for archived/legacy/sibling read-tolerance. RETRACTED 2026-07-22: this comment previously asserted that the cockpit emitter validates archived records against handoff-archived.yaml before coerce-at-ingest, and therefore that narrowing the enum breaks emit. Verified false on both sides (claude-central-em retracted their mirrored copy the same day): the emit path reads via ops/ceremony/records_query, which performs no schema validation, then coerces in Python in ops/emit/sections/handoffs.py. No pre-coerce schema validation exists on the emit path at all, so narrowing this enum does NOT break emit. The read-tolerance rationale stands on its own; the emit-breakage claim did not, and had been read as a load-bearing constraint by at least two EMs. See DECISIONS.md for full rationale and version history.',
        "title": "Coordinator artifact shape contract",
        "description": f"Versioned JSON Schema contract for all coordinator tracked artifact types (tc-4 B1). Single registry-wide version {CONTRACT_VERSION}. Consumers vendor this file for a pinned shape; example-retrieval-repo/cockpit are consumers, not part of the producer surface.",
        "version": CONTRACT_VERSION,
        "schema_count": count,
        "routing_strategy": "most-specific-glob-wins",
        "$defs": defs,
        "liveness_mapping": LIVENESS_MAPPING,
    }

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    out_file = os.path.join(out_dir, "artifact-shape-contract.schema.json")
    with open(out_file, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n")
    # DR-276: declared AFTER the write lands, never before — the contract is a
    # report of what was ACTUALLY written, not of an intended surface.
    declare_write(out_file)

    print(f"emitted {count} schemas → {out_file}")
    print(f"contract version: {CONTRACT_VERSION}")
    if issues:
        print(f"translation issues (noted in stderr): {len(issues)}")

    return 0


_USAGE = (
    "usage: emit-artifact-shape-contract\n"
    "\n"
    "Emits artifact-shape-contract/artifact-shape-contract.schema.json into the\n"
    "coordinator-content-repo coordinator root. Takes no arguments.\n"
    "\n"
    "NOTE — this writes into a SIBLING repo's working tree (coordinator-content-repo owns\n"
    "artifact-shape-contract/; agent-klabauter owns the sole regeneration path). The write is\n"
    "deterministic and uncommitted; claim it with the peer rather than leaving it for\n"
    "them to find in a diff.\n"
    "\n"
    "Env: EMIT_ARTIFACT_SHAPE_CONTRACT_COORDINATOR_ROOT (required; the trampoline\n"
    "     sets it), ARTIFACT_CONTRACT_OUT_DIR (output-dir override).\n"
)


def main(argv: List[str]) -> int:
    unknown = [a for a in argv if a not in ("-h", "--help")]
    if any(a in ("-h", "--help") for a in argv) and not unknown:
        print(_USAGE, end="")
        return 0
    if unknown:
        print(
            f"emit-artifact-shape-contract: unrecognized argument(s): {' '.join(unknown)}\n"
            f"{_USAGE}",
            file=sys.stderr,
            end="",
        )
        return 2

    coordinator_root = os.environ.get(COORDINATOR_ROOT_ENV)
    if not coordinator_root:
        print(
            f"emit-artifact-shape-contract: coordinator root not resolved "
            f"(expected {COORDINATOR_ROOT_ENV} in environment)",
            file=sys.stderr,
        )
        return 2
    return _emit(coordinator_root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
