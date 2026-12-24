"""
coordinator_core.ipc — JSON-RPC 2.0 in-process dispatch + op-registry seam.

Purpose: Op-registry (register_op) and in-process dispatch core (dispatch_message)
for the command-type execution model. Callers pass a pre-parsed JSON-RPC 2.0 dict
directly to dispatch_message; no socket, no connection loop, no service lifecycle.

UDS daemon transport (start_server_async / _handle_connection / socket_path) and
the resident-service model were retired by DR-215.
Backlink: docs/decisions/DR-215-coordinator-core-command-type-execution-model.md

Wire format (Decision D1 — supersedes design spike §2.2 length-prefixed-JSON):
    Request:  {"jsonrpc":"2.0","id":<int>,"method":"<op>","params":{...}}\n
    Response: {"jsonrpc":"2.0","id":<int>,"result":{...}}\n
           or {"jsonrpc":"2.0","id":<int>,"error":{"code":<int>,"message":"..."}}\n

Op-registry seam: register_op(name, handler) stores async/sync callables keyed by
method name. C2–C4 ops self-register by importing this module at load time. The seam
is pinned here so every wave that authors an op can import `register_op` without
depending on the broader package init.

Spec backlink: pln-pcore-03-beachhead-coordinator-core-fecdbb § C1 / C1b
Design spike: docs/research/2026-07-01-resident-service-architecture.md §1.6 §2.1 §2.2 §2.3

Decisions:
    D1 — Wire format: NDJSON + JSON-RPC 2.0 (ratified in pcore-03 handoff; length-prefixed-JSON
         from spike §2.2 is recorded as considered-and-superseded).
    D3 — POSIX-first; Windows named-pipe server is best-effort / documented-conditional.
         Full UDS path on POSIX; TODO(D3/pcore-01) stub on Windows.

Negative-spec (hard-won):
    - The core is read-mostly for coordinator substrate. Handlers MUST NOT write coordinator
      substrate (handoffs, review-trail, commits, state/, archive/). Writers of substrate
      remain the EM/agent's job via bash/git surfaces (design spike §1.6).

      Two populations of hooks.* ops exist; their disk-write permissions differ:

      ADVISORY ops (7, pcore-04) — strictly read-only with respect to disk:
        - nudge_foreground_agent_dispatch: calibration is in-memory via _BG_CAPABLE_SESSIONS
          (pcore-04 Change 1 re-plumb); .harness-bg-capable sentinel write was removed.
        - postuse_advisory_dispatch: all advisory state is in-memory via
          _THROTTLE_LAST_CHECK / _ADVISORY_FIRED / _CRITICAL_FIRED / _RT_BARK_ONCE /
          _COMPACTION_CONSUMED (pcore-04 B-F1 re-plumb); /tmp sentinel touch()/unlink()
          ops and the runtime-tripwire-fire-log.tsv append were all removed.
          External /tmp compaction markers (written by PreCompact hook, not this op) are
          READ but not deleted; consumption is tracked in _COMPACTION_CONSUMED.
        - All other advisory ops: read-only (transcript reads, env reads, file-existence
          checks only). No advisory hook op writes any file — that is the COMPUTE_ONLY
          invariant (OpClass in coordinator_core/authz/classification.py; DR-208), and any
          disk write from an advisory hook handler is a violation.

      BOOKKEEPING ops (3, pcore-08 + receiver-state-sensor) — MAY write under
      .coordinator-local/coordinator-sessions/ only:
        - agent_completion_log:    appends to .coordinator-local/coordinator-sessions/logs/agent-audit.jsonl
        - track_dispatched_agents: writes .coordinator-local/coordinator-sessions/<sid>/dispatched-agents.txt
                                   and .coordinator-local/coordinator-sessions/.agents/<aid>/em-session-id.txt
        - receiver_state_sensor:   writes .coordinator-local/coordinator-sessions/<sid>/receiver-state.json
                                   (NEW sibling file, docs/plans/2026-08-14-receiver-state-sensor.md)
        Write confinement (hard): bookkeeping ops MUST NOT write state/, archive/, or any
        path outside .coordinator-local/coordinator-sessions/. The write target is session-runtime/liveness
        layer — not coordinator substrate (agent-klabauter's disk-truth custody) and not rag's
        workstate_store projection (custody-vs-projection boundary,
        docs/decisions/DR-236-state-is-disk-truth-workstate-store-is-pro.md; the successor
        substrate-write carve-out DR for this confinement rule is DR-241, now authored —
        docs/decisions/DR-241-sovereign-tracker-substrate-write-carveout.md).
        Classification: all five are MUTATING (DR-208, classification.py).

      FLEET archival ops (3, DR-211) — sanctioned MUTATING archival-writer category
        (deliberate DR-211 carve-out, not a silent exception):
        - fleet.archive_completed_plans:    git-mv completed plan docs into archive/
        - fleet.archive_completed_handoffs: git-mv consumed handoffs into archive/
        - fleet.prune_closed_bugs:          git-mv closed bug entries into archive/
        D2 bounds: per-record idempotent, commutative, git-reversible,
        act-time-terminality-re-verifying, reachable only over the ungated UDS.
        **Transport-bound vacated 2026-07-06 by DR-215:** in-process command-type
        satisfies the safety rationale more strongly than ungated-UDS.
        Write confinement (hard): fleet archival ops MAY git-mv into archive/ and issue
        atomic scoped-pathspec commits ONLY; MUST NOT write rag's relational store
        (dual-write ban, docs/decisions/DR-211-fleet-op-substrate-write-boundary.md).
        Classification: all three are MUTATING (DR-208, classification.py).

      FLEET review-trail-findings-reap ops (2 more, DR-218) — sanctioned MUTATING
        delete category, distinct semantic from the DR-211 trio above (git rm, NOT
        git mv into archive/; DR-211 § D5 explicitly excludes state/review-trail/
        from its own carve-out, so this is a separate DR, not an extension of the
        DR-211 count above):
        - fleet.reap_unintegrated_findings: git-rm aged (>14d), marker-absent
                                            sidecars from state/review-trail/findings/
        - fleet.reap_integrated_findings:   git-rm marker-present sidecars (age-
                                            independent) from state/review-trail/findings/
        D2/D2a bounds (delete-adapted from DR-211 § D2, not identical to it): per-record
        idempotent, commutative, cwd-scope-guarded, act-time-terminality-re-verifying,
        fail-closed-to-keep. See classification.py's per-op DR-208 five-question
        affirmation blocks for the full bound-by-bound citation.
        Write confinement (hard): these ops MAY git-rm + scoped-pathspec-commit ONLY
        under state/review-trail/findings/; MUST NOT write rag's relational store
        (dual-write ban, docs/decisions/DR-218-review-trail-aged-unintegrated-reap-boundary.md).
        Classification: both are MUTATING (DR-208, classification.py).

      HANDOFF lifecycle ops (4, DR-212) — sanctioned MUTATING in-place frontmatter-mutation
        category (deliberate DR-212 carve-out; STRONGER crossing than DR-211 — state/handoffs/
        is a more deeply reserved noun than archive/; DR-211 governs git-mv out of state/,
        DR-212 governs in-place writes INTO state/handoffs/ frontmatter; see DR-212 § Context):
        - handoff.transition:  in-place frontmatter mutation of a single state/handoffs/*.md file
        - handoff.stamp:       in-place frontmatter mutation of a single state/handoffs/*.md file
        - handoff.normalize:   batch canonicalize sweep of all state/handoffs/*.md files
                               (D2(ii) batch-normalize exception: N per-file idempotent writes,
                               each atomic, no cross-file state, no archive/ touch; DR-212 D2(ii)
                               amended — see docs/decisions/DR-212-… § D2)
        - handoff.stamp_phase: in-place frontmatter mutation of a single state/handoffs/*.md file
                               (handoff_phase: {continuation|execution} + execution-only
                               execution_authorized_{by,at,sha,note}, sourced from the cited
                               plan's frontmatter; see
                               docs/plans/2026-07-17-agent-klabauter-handoff-phase-execution-emit-leg.md § C4)
        D2 bounds: per-file idempotent, single-target-file-only (handoff.normalize: scan-all
        exception per DR-212 D2(ii) — N per-file idempotent writes; transition/stamp/stamp_phase
        remain single-target-file-only), scope-limited to
        state/handoffs/*.md frontmatter ONLY (no body mutation, no other state/ path, no
        archive/ write, no git commit), reachable only over the ungated UDS (never HTTP).
        **Transport-bound vacated 2026-07-06 by DR-215:** in-process command-type
        satisfies the safety rationale more strongly than ungated-UDS.
        Write confinement (hard): handoff lifecycle ops MAY mutate state/handoffs/*.md
        frontmatter fields ONLY; MUST NOT write any other state/ path, MUST NOT write
        archive/, MUST NOT issue git commits, MUST NOT write rag's relational store
        (dual-write ban, docs/decisions/DR-211-fleet-op-substrate-write-boundary.md
        Invariant-1; DR-212 D4).
        Ownership authority: agent-klabauter owns the authoritative mutation mechanism for handoff
        lifecycle stamps (DR-210 § 1 two-way ownership cut — "authoritative work-state-
        mutation ops"). MUTATING classification is orthogonal to reserved-noun-write
        permission (DR-211 § 1 two-axes framing); DR-212 resolves the latter for this noun.
        Classification: all four are MUTATING (DR-208, classification.py).

      QUEUE write ops (2, DR-213) — sanctioned MUTATING additive-create category
        (deliberate DR-213 carve-out; additive-create semantics, append-only per-entry
        YAML; distinct from DR-211 archival-move and DR-212 in-place frontmatter-mutation):
        - queue.append:   appends a per-entry YAML file to one of four state/ subdirs:
                          state/debt-backlog/, state/bug-backlog/,
                          state/improvement-queue/, or state/lessons/
        - queue.promote:  appends a per-entry YAML file to state/lessons-outbox/
        D2 bounds (derived from additive-create semantics — NOT copied from DR-211's
        archival-move bounds; DR-211's act-time terminality-re-verify does NOT apply
        to additive-create and is explicitly excluded here):
          per-entry idempotent-by-filename-overwrite (same date+slug → os.replace
          overwrites → one file, last-write-wins), commutative, git-reversible,
          reachable only over the ungated UDS.
        **Transport-bound vacated 2026-07-06 by DR-215:** in-process command-type
        satisfies the safety rationale more strongly than ungated-UDS.
        Write confinement (hard): queue write ops MAY write ONLY to the five named
        state/ subdirs above, append-only per-entry YAML; MUST NOT write rag's
        relational store (dual-write ban); MUST NOT write any cross-repo index.
        Classification: both are MUTATING (DR-208, classification.py).

      REA LEDGER write op (1) — sanctioned MUTATING additive-create plus append-only category,
        in the queue.append shape:
        - rea_ledger.write: validates a batch of canonical records, then creates
          state/rea-ledger/claim/<sha256>.json and state/rea-ledger/evidence_record/<id>.json
          (create-once, identical bytes a no-op) and appends lines to
          state/rea-ledger/unknown_revision/<unknown_id>.jsonl (prior bytes never rewritten).
        Write confinement (hard): rea_ledger.write MAY write ONLY those three path shapes under
        the main worktree's state/rea-ledger/; MUST NOT write any other state/ path, archive/,
        or rag's relational store (dual-write ban); MUST NOT spawn git or commit.
        Classification: MUTATING (DR-208, classification.py).

      QUEUE CLOSURE (1, DR-270) — sanctioned MUTATING in-place-mutation-plus-self-commit
        category (deliberate DR-270 carve-out; a third write shape distinct from both
        DR-212's in-place-mutation-no-commit bound and DR-213's additive-create-no-commit
        bound above).
        The op below is GRAVESTONED — killed at `c07062c99`, kill-ledger `## K-049`, and
        absent from `_REGISTRY` and `OP_MODULE_MAP`. The category is retained because
        PLAN STATUS TRANSITION below cites it as the defining instance of this write
        shape; it is a shape definition, not a dispatchable surface. Re-registering
        `queue.close` from this text is the kill-ledger's named failure — a revival needs
        a named caller and a from-zero requirement, never this description:
        - queue.close: in-place stamps `status`/`closed_at`/`closed_by` on one named,
                       already-existing state/improvement-queue/*.yaml entry, issues one
                       scoped commit of that single path via
                       coordinator_core.ops.ceremony.git_native.commit_scoped, then
                       delegates the terminal archival move to the unmodified
                       fleet.archive_queue_entry.
        Write confinement (hard): queue.close MAY in-place-mutate ONLY the one named
        state/improvement-queue/*.yaml entry it was called with, and MAY issue ONLY one
        scoped commit over that single path; MUST NOT write rag's relational store
        (dual-write ban); MUST NOT scan state/improvement-queue/ for other entries; archival
        write confinement past this point is DR-211's, via delegation.
        Authorization: DR-272 § 2 ratifies in-place-mutation-plus-self-commit against
        DR-212's "MUST NOT issue git commits" bound (this entry's own open item, now
        resolved — DR-272 is the reconciliation, not a re-derivation of it here).
        Classification: MUTATING (DR-208, classification.py).

      PLAN STATUS TRANSITION (1, DR-272) — sanctioned MUTATING in-place-mutation-plus-
        self-commit category (DR-272 § 2 authorization; same third write shape as QUEUE
        CLOSURE above, extended here to a second reserved noun):
        - plan_status_transition (stamp-implemented verb): in-place stamps the `status:`
          frontmatter field on one named, caller-supplied docs/plans/*.md file to
          `implemented`, then issues one scoped commit of that single path via
          coordinator_core.ops.ceremony.git_native.commit_scoped. Direct-import CLI
          entry point (no @register_op / no JSON-RPC wiring — see the module's own
          Negative-spec), listed here because DR-272's registry-completeness ruling
          (§ 4 Consequences) reaches it regardless of dispatch shape.
        D2 bounds (DR-272 § 2.4): per-record idempotent (terminal/deferred statuses are
        a no-op), git-reversible (single frontmatter field flip), resume-authenticated
        (Bound 1 — a stranded uncommitted flip is re-read and re-validated against its
        own expected terminal state before the stranded commit is issued), reachable
        only via direct in-process import (not a registered op — see above).
        Write confinement (hard): plan_status_transition MAY in-place-mutate ONLY the
        one named docs/plans/*.md entry it was called with (path-contained to the
        resolved git worktree root — C2a), and MAY issue ONLY one scoped commit over
        that single path; MUST NOT write rag's relational store (dual-write ban); MUST
        NOT scan docs/plans/ for other entries.
        Authorization: DR-272 § 2 ratifies this op's writer-side commit ownership,
        superseding the module's own prior concession that DR-211 "does not itself
        admit" it — DR-272, not a widened reading of DR-211 D1, is the admitting
        record (DR-272 § 4 Consequences).
        Classification: MUTATING (DR-208, classification.py).

      MEMO TRANSITION (1, DR-272; commit ownership DR-273) — sanctioned MUTATING
        in-place-mutation-plus-self-commit category (DR-272 § 2 authorization; DR-273
        already established writer-side commit ownership for this op — DR-272 supplies
        the registry block and the DR-212 reconciliation DR-273 did not itself carry):
        - memo.transition: in-place mutates lifecycle frontmatter fields (status plus
          verb-specific fields — picked_up_at/by, decision/decision_note/realized_by,
          actioned_note) on one named, caller-supplied cross-repo/ or state/ memo file
          across four verbs (claim, action, release, resolve), then issues one scoped
          commit of that single path via
          coordinator_core.ops.ceremony.git_native.commit_scoped, using the git root
          the op's own containment check resolves.
        D2 bounds (DR-272 § 2.4): per-record idempotent (each verb carries its own
        no-op short-circuit ahead of the commit helper — see the module's own Verb
        contracts), git-reversible (single-path field writes), resume-authenticated
        (Bound 1 — DR-272's authenticated-resume requirement applies per verb, against
        that verb's own expected terminal state), reachable only via in-process
        command-type dispatch (memo.transition is a @register_op'd JSON-RPC method).
        Write confinement (hard): memo.transition MAY in-place-mutate ONLY the one
        named memo path it was called with, containment-gated to a git-tracked
        cross-repo/ or state/ subtree, and MAY issue ONLY one scoped commit over that
        single path; MUST NOT write rag's relational store (dual-write ban); MUST NOT
        acquire or write .coordinator-local/coordinator-sessions/memo-claims/ (a separate claim
        surface owned by archive_stamp.py, out of this op's scope).
        Authorization: DR-273 established commit ownership; DR-272 § 2 supplies the
        DR-212 reconciliation DR-273 did not itself carry, and is the record this
        registry block cites for that leg.
        Classification: MUTATING (DR-208, classification.py).

      AUTO-MEMORY ARCHIVE op (1, DR-413 — PROPOSED, pending PM ratification) —
        proposed MUTATING in-place-mutation-plus-self-commit category (same third
        write shape as QUEUE CLOSURE / PLAN STATUS TRANSITION / MEMO TRANSITION above,
        extended here to a new reserved-noun scope). NOT YET RATIFIED: DR-413's
        `status:` is `proposed`, not `accepted` — this entry documents the proposal,
        it does not itself admit the write:
        - archive_auto_memory_rows: writes the closing session's own auto-memory
          drain residue, verbatim and append-only, into
          state/auto-memory-archive/<date>-<short-sid>.md, then issues one scoped
          commit of that single artifact path via
          coordinator_core.git.commit.commit_paths (zero git spawns, no push leg).
          Reached via a direct in-process import from coordinator/bin/archive-
          auto-memory-rows.py, mirroring check_auto_memory_drained's own CLI shape
          — not a @register_op'd JSON-RPC method.
        D2 bounds (proposed, DR-413 § D2): per-record idempotent (append-only,
        content-addressed by resolved body path; a re-run is a no-op or a refused
        already-durable NothingToCommit), commutative, git-reversible, no act-time-
        terminality-re-verify (categorically inapplicable — this op archives, it
        does not decide promote/drop), same-repo only (writes only its own resolved
        --root, imported from check_auto_memory_drained's _resolve_root).
        Write confinement (hard, proposed): archive_auto_memory_rows MAY write ONLY
        state/auto-memory-archive/, append-only, and MAY issue ONLY one scoped
        commit over the single artifact path it wrote in the same pass; MUST NOT
        write any other state/ path, MUST NOT write archive/, MUST NOT write
        state/handoffs/ (DR-212's noun), MUST NOT push, MUST NOT write rag's
        relational store (dual-write ban); MUST NOT be invoked from inside a
        wsc-commit critical section (DR-413 § D4 — a sequencing constraint the DR's
        bound discharges, not a runtime check this call site enforces itself).
        Authorization: coordinator-content-repo-em accepted option (a), commit-only
        (cross-repo/inbox/2026-08-07-coordinator-content-repo-em-archive-op-carveout-answer-
        option-a.md) — DR-413 is the registered record of that acceptance, proposed
        here pending PM ratification.
        Classification: MUTATING (DR-208, classification.py).

      MEMO send op — RETIRED 2026-08-23 (PM ruling: killed op dies outright, no
        stub). The DR-214-send-class cross-tree write category this registry block
        used to authorize (memo.send: schema-valid memo file into a registry-
        enumerated receiver's cross-repo/inbox/, non-committing) has no live
        handler; `memo.send` is not in the op registry. See
        docs/decisions/DR-214-send-class-cross-tree-write-boundary.md for the
        historical D2 seven-bound this category was admitted under.

      DISTILL-DISPOSAL ops (7, DR-228) — sanctioned MUTATING category split into two
        tiers by write-shape, both crossing ``state/`` (the reserved-noun question
        DR-228 § D6 resolves: ``state/scratch/`` is INSIDE the reserved substrate set,
        not an ephemeral exemption):
        - Disposal tier (3) — create + in-place-stamp + delete + commit, the heaviest
          combination any DR in this lineage has sanctioned:
          - distill.assemble_disposal_manifest: creates the disposal manifest under
                                                 state/scratch/artifact-distillation/<run-id>/
          - distill.stamp_disposal:             in-place all-four-or-none stamp of the
                                                 manifest's disposal_authorized_{by,at,sha,note}
                                                 fields (DR-212-style; DEC-2)
          - distill.apply_disposal:             class-aware git rm/unlink over the
                                                 stamped manifest's eligible set, appends
                                                 state/distillation-log.md rows, issues
                                                 ONE scoped-pathspec commit over the union
                                                 of touched paths
          D2a bounds (delete-adapted from DR-218 § D2/D2a, restated for this noun):
          per-record idempotent, commutative, cwd-scope-guarded, act-time-terminality-
          re-verifying (TOCTOU re-check via delete_guard), fail-closed-to-keep. D2b bounds
          (new to this category): stamped-manifest-gated (refuses any unstamped or
          sha-drifted manifest) and drain-ordering-verified (refuses unless the harvest
          commit is a verified ancestor, via `git merge-base --is-ancestor` PLUS a
          containment check, never a bare `git cat-file -e`).
        - Scratch tier (4, amended 2026-08-06 to add cartography.chunk_table) —
          create-or-full-overwrite, no delete, no commit; strictly lighter than the
          disposal tier:
          - distill.scope:            emits the Workflow INPUT JSON under
                                       state/scratch/artifact-distillation/<run-id>/
          - distill.curation_status:  emits a derived snapshot to the fixed path
                                       state/ceremony/curation-status.json (--emit only;
                                       not run-scoped, since it is a recomputable
                                       point-in-time snapshot, not a per-run artifact)
          - memo.fate_partition:      emits a fate-partition shard under
                                       state/scratch/artifact-distillation/<run-id>/
          - cartography.chunk_table:  emits a reduced source-file chunk table under
                                       <target_root>/state/scratch/cartography-chunk-table/<run-id>/
                                       (--emit only; coordinator-content-repo's cross-tree consumer —
                                       cross-repo/inbox/2026-08-06-coordinator-content-repo-em-cartography-
                                       chunk-table-producer-seam.md)
          D6 bounds: write-confined to the op's own named target only; create-or-full-
          rewrite only (never partial in-place mutation); no delete; no commit (landing
          it — if warranted — is the calling EM/session's job via ordinary git surfaces);
          schema_version-pinned on every emitted JSON.
        Write confinement (hard): disposal-tier ops MAY create/stamp under
        state/scratch/artifact-distillation/<run-id>/ and (apply_disposal only) git-rm +
        scoped-pathspec-commit ONLY; scratch-tier ops MAY create-or-overwrite ONLY their
        own named target (state/scratch/artifact-distillation/<run-id>/, the one fixed
        state/ceremony/curation-status.json path, or — cartography.chunk_table only —
        <target_root>/state/scratch/cartography-chunk-table/<run-id>/, target_root being
        that op's own caller-supplied root rather than the dispatching worktree, per the
        cartography.* family's target-resolution model); none of the seven MAY write
        rag's relational store (dual-write ban, docs/decisions/DR-211-fleet-op-substrate-write-boundary.md
        Invariant-1).
        Classification: all seven are MUTATING (DR-208, classification.py), each citing
        DR-228 and its specific tier's bound letters.

      CHANGELOG / COMPLETION / REVIEW-TRAIL write ops (7, DR-216) — sanctioned MUTATING
        mixed-semantics category (deliberate DR-216 carve-out; additive-create AND
        content-additive in-place mutation over a distinct noun population — week-changelog,
        review-trail, and docs/plans/*.md completion sections — not a footnote to DR-212
        (different nouns) or DR-213 (adds in-place semantics DR-213 explicitly excludes)):
        - changelog.append_day:         additive-create (+ in-place append) to
                                        state/week-changelog/
        - changelog.backfill_gaps:      in-place mutation of state/week-changelog/
        - changelog.inject_anchor:      in-place anchor-block append (+ named coverage-anchor
                                        bump exception, D2(iii-b)) to
                                        archive/daily-summaries/<date>-<machine>.md
        - completion.reconcile_commits: in-place mutation of a completion entry's `commits:`
                                        list, confined to archive/completed/**/*.md or the
                                        caller-supplied docs/plans/<plan>.md
        - plan.append_session:          in-place append of a session record inside the
                                        caller-supplied docs/plans/<plan>.md
        - release.write_index:          one archive/releases/<tag>.yaml per version tag
                                        lacking one, listing the entries its tree first held;
                                        also called in process by release.cut_tag and
                                        release.cut_tag_and_publish
        - review_trail.write:           additive-create into state/review-trail/
        D2 bounds: per-record idempotent, git-reversible, content-additive in-place only
        (two named rewrite exceptions: F11's `commits: []` inline-empty-list-to-populated-form
        substitution, and D2(iii-b)'s strict-ancestor-convergent coverage-anchor bump),
        confined to the named nouns, no git commit issued by the handler, single-writer-per-file
        LOCKED via `coordinator_core.locked_write.locked_rmw` at the two multi-writer sites
        (`completion.reconcile_commits`, `plan.append_session`) per DR-216's 2026-08-06
        amendment — the remaining four ops retain the unenforced single-writer posture, asserted
        only because no second writer to their nouns has been demonstrated. In-process
        command-type from birth (DR-215) — no transport clause; reachable only via
        `python -m coordinator_core.invoke`.
        Write confinement (hard): DR-216 ops MAY write ONLY state/week-changelog/,
        state/review-trail/, docs/plans/*.md completion/session sections, and the two
        op-confined archive/ sub-nouns (archive/completed/ for completion.reconcile_commits,
        archive/daily-summaries/ for changelog.inject_anchor); MUST NOT write state/handoffs/
        (DR-212's noun), any other state/ path, any other archive/ path, or rag's relational
        store (dual-write ban, docs/decisions/DR-236-state-is-disk-truth-workstate-store-is-pro.md,
        successor authority to the superseded 2026-07-03 tri-plane DR).
        Classification: all six are MUTATING (DR-208, classification.py).

      SOVEREIGN-TRACKER append-ordered event-store class (library-only, zero ops, DR-241) —
        sanctioned MUTATING append-ordered category ratified in charter ahead of any handler
        code (deliberate DR-241 carve-out; DEC-4: this DR registers zero ops). The
        affirmation obligation is compliance with DR-241's own five D2 bounds below, not a
        DR-208 §5 citation duty (docs/decisions/DR-241-sovereign-tracker-substrate-write-carveout.md
        § Amendment (2026-07-28), "Correction — DR-208 §5 is the wrong citation"). That
        affirmation landed early, at sat-01b, not sat-06 (same § Amendment); the `person_*`
        emitters were separately affirmed at DR-241's § Amendment (2026-08-11), "sat-05
        person-registry event handler affirmation":
        - tracker_store.append_event / tracker_store.read_events: library functions in
          coordinator_core/tracker_store.py with no registered caller as of this entry;
          NOT an op, NOT OP_CLASSIFICATION-entered (DEC-4).
        D2 bounds (constructed fresh for this class — no predecessor's bounds transfer
        wholesale; see DR-241 § 1 semantic-distinctness): idempotent by content-derived
        event id carrying a global-uniqueness guarantee (UUID or explicit machine
        qualification — a bare per-machine `sequence` does NOT satisfy this), commutative
        modulo total order (the (applied_at, observed_at, id) triple resolves a
        deterministic global order at read time regardless of merge direction or shard-glob
        order — never file-append order, never bare `sequence`), git-reversible
        (append-only; no in-place mutation, no deletion), explicitly NO terminality-re-verify
        (categorical inapplicability, not a relaxation), in-process command-type dispatch
        only.
        Write confinement (hard): sanctioned writes MAY target ONLY
        state/sovereign-tracker/ in the CONSUMING repo's own tree — per-repo, never
        fleet-wide and never agent-klabauter's tree on another repo's behalf (DEC-11); MUST NOT
        write any other state/ path, MUST NOT write archive/, MUST NOT write rag's
        relational store (dual-write ban,
        docs/decisions/DR-236-state-is-disk-truth-workstate-store-is-pro.md).
        Classification: a future tracker.* op would be MUTATING (DR-208 §2) — this DR
        does not register one; the guard C3 adds (asserting no coordinator_core/ops/
        module imports tracker_store and no OP_CLASSIFICATION entry references it) holds
        this no-op-registered status honest in code, not merely in prose.

      Backlinks:
        docs/plans/2026-07-04-pcore-04-advisory-hook-ops-agent-klabauter-engine.md § AC4 / C7
        docs/plans/2026-07-04-pcore-08-async-bookkeeping-hooks-engine-vs-mcp.md § D2
        docs/decisions/DR-211-fleet-op-substrate-write-boundary.md § D2 / D3
        docs/decisions/DR-212-handoff-lifecycle-inplace-frontmatter-mutation-carveout.md § D2 / D3
        docs/decisions/DR-213-queue-write-substrate-carveout.md § D2
        docs/decisions/DR-214-send-class-cross-tree-write-boundary.md § D2
        docs/decisions/DR-216-changelog-completion-reviewtrail-write-carveout.md § D2 / D3 / D4
        docs/decisions/DR-228-distill-disposal-substrate-writer-category.md § D1 / D2a / D2b / D6
        docs/decisions/DR-241-sovereign-tracker-substrate-write-carveout.md § D1 / D2
        docs/decisions/DR-413-archive-op-substrate-write-carve-out.md § D1 / D2 / D3 / D4 (PROPOSED)

    - Do NOT use thread-per-connection. Single asyncio event loop; request-scoped handlers.
      StreamReader.readline() handles partial-line reassembly natively (AC12).
    - Do NOT persist op-handler state across requests. Handlers receive params + repo_root per call.
    - The UDS daemon transport (start_server_async / _handle_connection / socket_path) was
      REMOVED by C5 per DR-215 command-type execution-model retirement. coordinator_core is
      now an in-process command-type engine; dispatch_message is called directly by callers
      (invoke/__main__.py, test fixtures, ceremony scripts) — no socket, no service loop.
      Backlink: docs/decisions/DR-215-coordinator-core-command-type-execution-model.md
"""

from __future__ import annotations

import _thread
import contextvars
import importlib
import os
import sys as _sys


def _cap_blas_threads() -> None:
    # Engine and hook processes only (setdefault, process-local; never a profile or box-wide env):
    # an uncapped OpenBLAS commits ~750 MiB per process at 24 cores. Keys mirror
    # spawn_depth.BLAS_THREAD_KEYS (pinned by test_engine_blas_thread_cap); inline to add no import.
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(key, "1")


_cap_blas_threads()


from coordinator_core import _ENGINE_SITE_DIR_NAME, _prepend_engine_site

# pathlib, typing, types and threading stay off the import path: this module's cold-start module
# count is ceilinged in benchmarks/import-budget-manifest.json. Path is imported function-locally;
# `ipc.Path` still resolves through `__getattr__` for callers that read it.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any, Callable, Dict, List, Optional, Sequence

from coordinator_core.lifecycle import (
    git_common_dir,
)


def __getattr__(name: str):
    if name == "Path":
        from pathlib import Path

        return Path
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_logger = None


def _log():
    global _logger
    if _logger is None:
        import logging
        from coordinator_core import source_free_traceback

        source_free_traceback.install()
        _logger = logging.getLogger(__name__)
    return _logger

# ---------------------------------------------------------------------------
# JSON-RPC 2.0 standard error codes (spec §5.1)
# ---------------------------------------------------------------------------
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603    # Internal JSON-RPC error

# ---------------------------------------------------------------------------
# App-defined error code — JSON-RPC 2.0 §5.1 reserves -32000..-32099 for
# implementation-defined "Server error" codes.
# ---------------------------------------------------------------------------
STRUCTURAL_PIN_ERROR = -32001
"""An op handler raised an exception carrying ``structurally_wedged = True`` (e.g.
coordinator_core.ops.emit.validate.ContractPinError). Distinct from INTERNAL_ERROR: a
structural-pin failure is not transient — it recurs on every invocation until the
underlying pin (contract version vs. vendored bundle) is remediated, so a caller that
retries or degrades-to-skip on INTERNAL_ERROR must NOT do the same here. See
dispatch_message's exception handling below and coordinator_core.invoke.__main__'s
distinct exit code (2) for this class."""

UNSTAMPED_ENGINE_ROOT_ERROR = -32005
"""`dispatch_message` refused because the `coordinator_core` package THIS PROCESS has
imported carries no engine build stamp -- see `_refuse_unstamped_dispatch`'s own
docstring for the ruling this enforces and `warm.skew.UnstampedEngineRootError`
(-32005 is the next free app-code slot after WARM_DISPATCH_INDETERMINATE, -32004,
`coordinator_core.warm.client`) for the sibling check on the warm axis this one
extends to dispatch generally."""

OP_SUSPENDED_ERROR = -32006
"""`dispatch_message` refused because the op is TURNED OFF for blowing the 2s max bar
-- see `coordinator_core.op_budget_suspension` for the ruling, the measured evidence
per op, and the cold-measurement bar an op must clear to come back. Distinct from
METHOD_NOT_FOUND: the op exists and would work, which is the problem. Distinct from
a timeout: nothing ran, so nothing was paid for. A caller that degrades-to-skip on
METHOD_NOT_FOUND should do the same here; a caller that RETRIES on either is wrong,
since this recurs identically until the op is made fast or deleted."""

ENTRYPOINT_NOT_WARM_LOADABLE_ERROR = -32007
"""`invoke.from_argv` refused to warm-load a named `coordinator/bin` CLI into the shared
server, because that name is not on the committed warm-load allowlist
(`coordinator_core/ops/warm_entrypoint_allowlist.json`).

WHY THIS NEEDS ITS OWN CODE, AND WHY THE DOOR MUST TREAT IT AS UNDISPATCHED. This refusal
fires in `_resolve_entrypoint_script`, strictly BEFORE `_load_entrypoint_main` imports the
module body and before that CLI's `main(argv)` is ever called -- nothing ran, nothing
mutated. Under the previous blanket `INTERNAL_ERROR` (-32603) the native door could not
prove that, so `door_core.c :: is_provably_undispatched` correctly refused to re-run the
request cold and emitted WARM_DISPATCH_INDETERMINATE instead. That is the mechanism that
forced a name off the door entirely and onto a `.cmd`/interpreter trampoline: the warm
allowlist was acting as an ENTRYPOINT-EXISTENCE boundary when it is only ever an
OPTIMIZATION boundary.

With this code the allowlist means what it says -- "this CLI is not vetted to be loaded
into the shared process" -- and the door falls through to that name's own cold leg, which
is the correct answer for an unvetted CLI. Every `coordinator/bin` name can therefore
carry the one native door image regardless of its warm-loadability (PM ruling 2026-08-29:
one native entrypoint per platform, and that entrypoint is the door).

Distinct from METHOD_NOT_FOUND: the OP (`invoke.from_argv`) exists and dispatched fine; it
is the named CLI that is not warm-loadable. Distinct from INVALID_PARAMS: the caller's
request is well-formed and correct -- a door image legitimately named itself, and the right
outcome is a cold run, not a caller-side fix."""

POOL_NOT_STARTED_ERROR = -32010
"""The warm server refused or withdrew the request before any worker started it: the request
provably never started, so it is safe to re-run and is never indeterminate. Distinct from
WARM_DISPATCH_INDETERMINATE (-32004), which means a started op outran its deadline."""


# ---------------------------------------------------------------------------
# Dispatch-axis stamp gate (state/handoffs/2026-08-21_103635_reaching-the-
# warm-engine.md; PM ruling verbatim: "for any live ops there should be no
# fallback to agent-klabauter. none whatsoever ... I want that shit to fail hard every
# time if it can't go via Klabauter").
#
# Four caller-side resolvers already existed on this box before this row
# (coordinator-invoke.py's require_dispatch_engine_on_path, cc_invoke's
# delegation to coordinator_engine_root_with_class, the 745 settings-home
# forwarders' exec_cli, and the warm axis's own UnstampedEngineRootError) --
# each correctly refuses an unstamped published root WHEN CONSULTED. None of
# them is consulted by a caller that skips straight to `import coordinator_core`
# or `python -m coordinator_core.invoke`, which is served instead by this
# box's machine-wide editable install (unconditionally pointing at the live,
# unstamped agent-klabauter tree). This gate closes that gap at the one seam
# every dispatch -- cold or warm, CLI or hook, however it got here -- actually
# passes through: `dispatch_message` itself, "the SOLE process-level dispatch
# chokepoint" per its own docstring above.
# ---------------------------------------------------------------------------

_unstamped_dispatch_allowed = False

#: ARMED. PM ruling, verbatim: "for any live ops there should be no fallback to
#: agent-klabauter. none whatsoever ... I want that shit to fail hard every time if it
#: can't go via Klabauter." This flag is the single seam that decides whether
#: the gate below REFUSES or merely stands ready, and it refuses.
#:
#: History, so nobody re-derives it. The gate first landed in `30ac82322260`
#: and was reverted by `d179bfb39` on the reading that the 233 recorded
#: live-tree cold dispatches were `hooks.postuse_advisory_dispatch` and
#: `hooks.track_touched_files`, which would make an armed gate refuse every
#: tool call fleet-wide. That reading does not reproduce: both of those ops go
#: through `coordinator-content-repo/coordinator/hooks/scripts/postuse-advisory-dispatch.py`,
#: which resolves via `_engine_root.resolve_agent_klabauter_root()` to the STAMPED
#: klabauter mirror, and setuptools' `_EditableFinder` sits after `PathFinder`
#: in `sys.meta_path`, so that script's `sys.path.insert(0, root)` wins over the
#: machine-wide editable pin rather than losing to it.
#:
#: The population that DOES resolve unstamped is a different family: the git
#: hooks (`prepare-commit-msg`, `post-commit`, `pre-commit`, `pre-push`,
#: `post-checkout`) exec through the settings-home forwarder, whose
#: `_resolve_agent_klabauter.resolve_agent_klabauter_root_with_class()` returns
#: `(<live tree>, RESOLUTION_LIVE_WORKING_TREE)` by design. Those import the
#: engine unstamped -- which is why they contribute `client-cold.jsonl` rows,
#: `record_client_cold_fallback` keying `svc_dir` on `_engine_clone_root()` --
#: but they do not dispatch ops: none of the CLIs they exec references
#: `dispatch_ops_from_hook` or `ipc.dispatch`. A row in that file is evidence of
#: an unstamped IMPORT, never of a gated DISPATCH, and conflating the two is
#: what produced the original count.
#:
#: The remaining sanctioned unstamped dispatcher is this repo's own test suite,
#: which imports and dispatches against the live tree by construction and opts
#: out explicitly in `conftest.py::pytest_configure` -- see
#: `allow_unstamped_dispatch` for that carve-out and the CLI flag beside it.
#:
#: DISARMING IT: flip to False. Do that only to stop an actual observed
#: fleet-wide refusal, and say so in the commit -- not to quiet a single
#: caller, which should instead route through `coordinator-invoke`.
_STAMP_GATE_ARMED = True


def allow_unstamped_dispatch() -> None:
    """Explicit, process-local opt-out of the stamp gate below.

    SANCTIONED CALLERS. Two per the PM ruling: (1) `coordinator_core`'s
    own `conftest.py`, so the test suite -- which imports and dispatches
    against the live tree by design -- keeps working; (2) an explicit CLI
    flag on the dispatch entrypoint (`coordinator_core.invoke.__main__`'s
    `--allow-unstamped-dispatch`), typed per invocation, for deliberate
    manual testing against a live engine build. Neither is ambient: a
    conftest fixture runs only inside that process's own pytest collection,
    and a CLI flag is visible in the command that set it.

    Also opted out: the `--tree` child of
    `coordinator/bin/check-dispatch-event-parity.py`, which dispatches an
    unpublished checkout on purpose and only when `--tree` is typed.

    Not a toggle callers are expected to pair with a matching "off" call --
    tests that need the ENFORCED behaviour for one case (asserting the
    refusal itself) flip the underlying `_unstamped_dispatch_allowed` flag
    off via `monkeypatch.setattr`, which reverts automatically at that
    test's teardown -- see `test_dispatch_message.py`'s own gate tests. A
    bespoke reset function here would be a second, competing revert
    mechanism for the same state.
    """
    global _unstamped_dispatch_allowed
    _unstamped_dispatch_allowed = True


#: Set by the test suite's `conftest.py::pytest_configure` so the CLIs a test
#: spawns (which reach the engine through `cc_invoke` -> `coordinator_core.invoke`)
#: inherit the suite's own unstamped allowance. Honoured only by
#: `allow_unstamped_dispatch_under_pytest` and only while pytest itself is
#: running a test in the same environment.
PYTEST_UNSTAMPED_DISPATCH_ENV = "COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH"


def allow_unstamped_dispatch_under_pytest() -> bool:
    """Extend the suite's unstamped allowance to a spawned child.

    Requires BOTH `PYTEST_CURRENT_TEST` (written by pytest itself, only while a
    test runs) and `PYTEST_UNSTAMPED_DISPATCH_ENV` (written by the suite's
    conftest): neither is ever present in a production environment, so a real
    caller cannot reach the carve-out. Returns whether it applied.
    """
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get(PYTEST_UNSTAMPED_DISPATCH_ENV) == "1"
    ):
        allow_unstamped_dispatch()
        return True
    return False


def is_unstamped_dispatch_allowed() -> bool:
    """Public reader for `_unstamped_dispatch_allowed` -- the single opt-in
    this module exposes, read by `invoke.__main__` to decide whether a
    warm-unavailable dispatch may fall through to cold at all (see
    `_dispatch_argv_body`'s own "fail hard, not just fail closed" block):
    the same explicit, deliberate, per-invocation carve-out covers both the
    stamp gate above and the no-cold-fallback policy, rather than growing a
    second, independently-toggled opt-in for what is the same "this is a
    deliberate manual/test invocation" declaration."""
    return _unstamped_dispatch_allowed


_DISPATCH_ENGINE_ROOT = None


def _dispatch_engine_root():
    """This process's engine root as a Path; resolved on first use so pathlib stays off import."""
    global _DISPATCH_ENGINE_ROOT
    if _DISPATCH_ENGINE_ROOT is None:
        from pathlib import Path

        _DISPATCH_ENGINE_ROOT = Path(__file__).resolve().parent.parent
    return _DISPATCH_ENGINE_ROOT


#: Repo-relative parts to this process's own engine build stamp -- mirrors
#: `warm.skew.ENGINE_STAMP_FILENAME` / `_engine_stamp_path` byte-for-byte in
#: shape. This is one of SIX independent copies of this value on this box
#: (see `coordinator_core/tests/test_engine_stamp_predicate_pin.py`'s module
#: docstring for the full list and why each cannot simply import the
#: canonical one) -- keep all six in sync by hand if the stamp filename or
#: location ever changes; that test is the drift guard.
_ENGINE_STAMP_RELATIVE_PARTS = ("coordinator_core", "_engine_stamp")

#: Cached verdict: is `_DISPATCH_ENGINE_ROOT` a stamped engine build? `None`
#: means "not yet computed". Memoized, not re-stat'd per dispatch (staff EM
#: review, this row): the root of an ALREADY-IMPORTED package cannot change
#: for the life of the process, so the cost of proving it is paid once, not
#: per request on a warm server serving many dispatches/sec (the brightline
#: is measured in process time -- see CLAUDE.md § brightline).
_engine_stamped_verdict: Optional[bool] = None


def _reset_engine_stamped_verdict_for_test() -> None:
    """Test-only seam: clear the memoized stamp verdict.

    Needed because a test may monkeypatch `_DISPATCH_ENGINE_ROOT` (or the
    stamp file itself) to simulate a differently-rooted process; without a
    reset the FIRST test to compute the verdict would pin it for every
    later test in the same pytest process.
    """
    global _engine_stamped_verdict
    _engine_stamped_verdict = None


def _is_dispatch_engine_stamped() -> bool:
    """True iff `_DISPATCH_ENGINE_ROOT` carries a valid engine build stamp.

    DELIBERATELY NOT `warm.engine_root.is_engine_root` -- that predicate is
    `dispatch_message`'s natural single-implementation source of truth, and
    importing it was the first cut of this row. Measured (this box,
    `coordinator_core/benchmarks/process_time.py::batched_process_time_ms`,
    K=20): importing `coordinator_core.warm.engine_root` (which pulls
    `warm.skew` -> `coordinator_core.engine_version` +
    `coordinator_core.lifecycle`) costs ~21ms of PROCESS time per cold CLI
    invocation, on a chokepoint every single dispatch on this box now pays
    once. That is the exact defect class `warm.client`'s own module
    docstring fights at length (`spawn_detached`'s lazy import, W11's
    `is_warm_enabled()`-before-`warm.client`-import ordering) -- and the
    same tradeoff `coordinator/lib/resolve-agent-klabauter/_resolve_agent_klabauter.py`
    already made for the identical reason (see that module's own
    `_is_stamped_engine_root` docstring: "cannot import
    coordinator_core... its entire job is to FIND agent-klabauter, so it cannot
    presuppose agent-klabauter is already importable"). This is that module's
    pattern applied one layer down: a THIRD standalone twin of the same
    two-line predicate, not a fourth import edge onto a hot chokepoint.
    Never raises.
    """
    global _engine_stamped_verdict
    if _engine_stamped_verdict is None:
        stamp_path = _dispatch_engine_root().joinpath(*_ENGINE_STAMP_RELATIVE_PARTS)
        try:
            _engine_stamped_verdict = len(stamp_path.read_bytes()) > 0
        except OSError:
            _engine_stamped_verdict = False
    return _engine_stamped_verdict


def _unstamped_dispatch_refusal(request_id) -> dict:
    """JSON-RPC 2.0 error envelope for a dispatch refused by the stamp gate.

    Register (docs/wiki/guard-messaging.md § Register): one fact, one
    runnable alternative, no self-legitimacy, no apology. Names
    `coordinator-invoke` (which resolves the published engine through the
    existing, already-stamp-gated resolver chain) rather than a slash
    command -- this can fire from a bare CLI invocation before any Claude
    Code session exists.
    """
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": UNSTAMPED_ENGINE_ROOT_ERROR,
            "message": (
                f"dispatch refused: engine root {_dispatch_engine_root()} has no build stamp -- "
                "not a published engine. Dispatch via coordinator-invoke, or "
                "pass --allow-unstamped-dispatch for deliberate manual testing."
            ),
        },
    }


class CallerFacingValidationError(ValueError):
    """Raised by an op handler for a caller-supplied-PARAMETER validation failure whose
    message is deliberately written to be read by the caller — e.g. a closed-enum
    rejection that already names its own legal value set (``review_trail_write._validate``'s
    ``reviewer``/``scope``/``verdict``/``scope_kind`` checks).

    ``caller_facing_validation = True`` is a duck-type marker consumed by
    ``_handler_exception_error``, mirroring ``ContractPinError``'s ``structurally_wedged``
    marker above: an op handler that raises an exception carrying this attribute gets
    ``INVALID_PARAMS`` (-32602) with the exception's OWN message preserved (length-bounded),
    instead of the blanket ``INTERNAL_ERROR`` / class-name-only shape every other,
    unclassified exception still gets. That blanket shape is the RIGHT default for an
    arbitrary exception (its message is not assumed safe to surface), but it actively
    defeats a validator that already did the work of naming its own remediation — a caller
    reduced to ``-32603 Internal error: ValueError`` has to guess the legal enum values one
    at a time against the allow-list in the module's own source, exactly what happened here:
    cross-repo/inbox/2026-08-15-example-retrieval-repo-em-wsc-review-trail-skips-silently.md.

    Subclasses ``ValueError`` (not a bare ``Exception``), so every existing
    ``pytest.raises(ValueError, ...)`` call site against a function that now raises this
    stays passing unchanged — this is a narrowing of WHICH ``ValueError`` an op handler
    raises for validation, never a widening of the exception hierarchy those tests assert
    against. A caller invoking the underlying Python function directly (not through the IPC
    boundary) sees no behavior change at all; only ``dispatch_message``'s error-shaping reads
    this marker.

    Any future op-handler validator that already composes a caller-facing message (names its
    own legal values, points at a concrete remediation) should raise this same class rather
    than inventing a parallel signal — mirrors ``ContractPinError``'s own "any future sibling
    ... should set this same attribute" guidance."""

    caller_facing_validation = True


#: Bound on the preserved message length for a `CallerFacingValidationError` — long enough for
#: every enum-rejection message this module composes today (the longest, an ALL-invalid-enum-
#: fields aggregate from `review_trail_write._validate`, runs well under 1000 chars), short
#: enough to cap a pathological caller-constructed message from ballooning the JSON-RPC error
#: payload. Never applies to the STRUCTURAL_PIN_ERROR branch above, which has its own message
#: shape and is not subject to this bound.
_CALLER_FACING_MESSAGE_MAX_LEN = 2000

# ---------------------------------------------------------------------------
# Per-invocation dispatch timeout (C3 / AC-3 / Gap-1)
#
# Per-invocation hung-op guard: cancels a runaway or hanging op handler after
# DISPATCH_TIMEOUT_SECS, preventing the caller from blocking indefinitely.
# (In the command-type model, one op runs per process — the "other partitions"
# framing of the multiplex era no longer applies; the guard is now a simple
# per-invocation safety net.)
#
# Overridable via env var, resolved PER-REQUEST by `_resolve_dispatch_timeout_secs()`
# below (C11) rather than once at import — a warm, long-lived engine process would
# otherwise have this knob permanently pinned to whatever `COORDINATOR_
# DISPATCH_TIMEOUT_SECS` happened to read at process start, with no way to retune
# it without a restart. `DISPATCH_TIMEOUT_SECS` below remains a real module
# attribute (computed once, at import, from the env as seen then) and is still
# the value `_resolve_dispatch_timeout_secs()` falls back to when the env var is
# absent at request time — this is deliberate, not a residual of the old
# import-time-only design: it lets a caller (production or test) set the knob
# either way — via the env var (picked up live, per request) or by assigning
# `ipc.DISPATCH_TIMEOUT_SECS` directly (the fallback default) — and both take
# effect on the very next dispatch, never requiring a fresh process. Integration
# tests use either form to exercise the timeout path without slowing the suite.
#
# Note: the timeout is only effective if the handler is either:
#   (a) an async handler that yields control (e.g. awaits I/O or asyncio.sleep), OR
#   (b) a sync handler offloaded via asyncio.to_thread — asyncio.wait_for cancels the
#       AWAIT, not the thread. Python has no thread-cancellation primitive: the worker
#       thread keeps running inside the handler after the timeout fires and the caller
#       unblocks. (2026-08-07 ceremony-lock-leak audit,
#       state/audits/2026-08-07-ceremony-lock-leak-root-cause.md — this comment
#       previously claimed the thread WAS cancelled, which is false and was directly
#       contradicted by invoke/__main__.py's own comments on the same path.)
#
#       The cross-process lock this paragraph used to name was ceremony_lock, deleted
#       2026-08-08 by fa88f327b (docs/plans/2026-08-07-excise-the-ceremony-lock.md).
#       The surviving lock surface is coordinator_core/locked_write, which is
#       kernel-backed (fcntl.flock / msvcrt.locking) and therefore released by the OS
#       on process death by ANY means — os._exit included. os._exit is load-bearing
#       for termination LATENCY, not for lock reclaim: measured 1.22s vs 20.1s for
#       sys.exit, which blocks joining the executor thread.
#       Negative spec: do NOT infer from this that an abandoned handler thread is
#       harmless in a long-lived process. It is harmless only because the process
#       exits. Verified 2026-08-15:
#       docs/research/spike-verdicts/2026-08-15-warm-engine-os-exit-and-lock-reclaim.md
# Blocking-sync handlers NOT wrapped in asyncio.to_thread cannot be interrupted by
# asyncio.wait_for — the event loop stalls for the full blocking duration.
# C3 wraps all sync handlers via asyncio.to_thread to ensure the AWAIT (not the
# thread) can time out, so the caller unblocks even though the thread runs on.
#
# DEC-2 (docs/plans/2026-07-22-wsc-tail-sub-2s-invoke-budget.md): this guard is a
# RUNAWAY guard, not a performance budget — it exists to unblock a caller stuck
# behind a genuinely hung op, not to enforce a target latency. The <2s figure for
# ceremony.wsc_tail (and its wsc_commit/wsc_resolve predecessors) is enforced as a
# regression-tested performance property by KPI test
# (test_wsc_tail_parity.py::test_kpi_wsc_tail_blocking_path_under_2s), not by
# tightening this timeout — collapsing the guard down toward the target would
# convert every transient disk stall into an abandoned-mid-mutation event (see the
# negative-spec below). This guard now applies uniformly to every op, including the
# three ceremony.* ops that formerly carried a widened 120s per-op override — see
# `_timeout_for` below; the override table that used to hold those rows is retired.
#
# Negative-spec (hard-won, relocated verbatim from the retired per-op override
# table's comment block — the Staff Engineer F11: this is MORE true after the override retirement,
# not less, so it must survive the table edit rather than vanish with it): a
# CLIENT-side transport timeout does NOT abort server-side op execution. The engine
# keeps running to completion after the caller has given up — mutating ops (e.g.
# ceremony.wsc_tail, ceremony.wsc_commit) actually commit, so their mutations
# (including git commits) can and do land AFTER the client already treated the call
# as failed. Observed, not theoretical: in the 2026-07-22 sibling dogfood run, two
# commits (fleet.archive_completed_plans, fleet.archive_completed_handoffs) landed
# after the caller's client timed out at its floor. A caller that times out MUST
# reconcile against actual repo state before retrying — never assume a transport
# timeout means "nothing happened" and blind-retry, which re-runs the mutation. Any
# op that also commits inherits this hazard by construction — say so if it does.
#
# Spec backlink: docs/decisions/DR-215-coordinator-core-command-type-execution-model.md
# ---------------------------------------------------------------------------
# NARROW-ONLY ENV KNOB (2026-08-21, PM ruling). This constant is the built-in
# default AND the ceiling `COORDINATOR_DISPATCH_TIMEOUT_SECS` is clamped against
# in `_resolve_dispatch_timeout_secs()`. It is a bare literal on purpose: it used
# to be `float(os.environ.get("COORDINATOR_DISPATCH_TIMEOUT_SECS", "30"))`, which
# made the env var its own ceiling — `COORDINATOR_DISPATCH_TIMEOUT_SECS=420` set
# the module constant to 420 at import, and a clamp against it would have been a
# clamp against nothing. Reading the env here is therefore the bypass, not a
# convenience, and the read is gone.
#
# What the knob can still do: LOWER the guard, live, per request, with no restart
# (`COORDINATOR_DISPATCH_TIMEOUT_SECS=0.5` for a fast-fail run resolves to 0.5).
# What it can no longer do: raise it. An op that does not fit inside its guard is
# an op with a defect; the remedy is to make the op cheaper — fewer spawns,
# batched git, a warm path — never a larger number here or in the environment.
# Re-running a failing op with more time is the behaviour this clamp exists to
# make impossible, and it is impossible from any sibling repo too: the env is the
# only surface a caller outside this process has.
#
# Assigning `ipc.DISPATCH_TIMEOUT_SECS` directly still moves both the default and
# the ceiling together — that is the in-process test seam (several suites raise it
# to exercise the timeout path), and it is not reachable by an operator, who has
# the environment and nothing else.
DISPATCH_TIMEOUT_SECS: float = 30.0
# A cold mutating op is awaited up to this multiple of its backstop, then reported hung.
_COLD_AWAIT_CEILING_FACTOR: float = 5.0
# Cold mutating ops reported hung at their own backstop, not the ceiling: the gate answers
# a bounded question, so a handler past its backstop is stuck, and waiting 5x only delays the
# loud failure. Its re-run is idempotent (pinned by test_ask_gate_late_commit_reads_back), so the
# hung envelope reports retry_safe.
_COLD_FAIL_AT_BACKSTOP_OPS: frozenset = frozenset({"dispatch.ask_gate"})


def _warn_on_near_miss_timeout_env(environ: Optional[Dict[str, str]] = None) -> None:
    """Design-as-offers near-miss hint for the timeout env-var knob.

    A caller who sets a `COORDINATOR_*TIMEOUT*`-shaped env var that ISN'T the
    real `COORDINATOR_DISPATCH_TIMEOUT_SECS` knob gets silent no-op today — the
    typo'd var is simply ignored and the caller has no idea why their timeout
    override never took effect. This scans the environment at import time and
    warns on any near-miss so the caller is pointed at the real knob instead of
    debugging a silent no-op.

    Advisory only — this function never clamps anything, and it never offers the
    knob as a way to buy an op more time: the real knob narrows and cannot widen
    (see `DISPATCH_TIMEOUT_SECS`). Naming a var that "did not take effect" must
    not read as "set the right one and your op gets its time back", because it
    would not.

    Narrowed match (Review: code-reviewer F1) — a key only counts as a
    near-miss if it CONTAINS "COORDINATOR" AND ENDS WITH "_TIMEOUT" or
    "_TIMEOUT_SECS" (mirroring the real knob's naming shape), excluding the
    exact real-knob name. A bare "COORDINATOR" + "TIMEOUT" substring-anywhere
    test would also fire on legitimate future vars that merely mention timeout
    in passing (e.g. `COORDINATOR_SUBAGENT_TIMEOUT_LOG_PATH`), turning the
    "did you mean?" hint into a nag — the opposite of design-as-offers intent.

    `environ` is injectable (defaults to `os.environ`) so tests can exercise
    the scan without mutating the real process environment.
    """
    env = os.environ if environ is None else environ
    for key in env:
        upper = key.upper()
        looks_like_timeout_knob = upper.endswith("_TIMEOUT") or upper.endswith("_TIMEOUT_SECS")
        if "COORDINATOR" in upper and looks_like_timeout_knob and key != "COORDINATOR_DISPATCH_TIMEOUT_SECS":
            _log().warning(
                "coordinator_core.ipc: env var %r is set but not a recognized engine "
                "timeout knob. The only one is COORDINATOR_DISPATCH_TIMEOUT_SECS, and "
                "it narrows the dispatch guard only — it cannot widen it.",
                key,
            )


try:
    _warn_on_near_miss_timeout_env()
except Exception:
    _log().debug("coordinator_core.ipc: near-miss timeout env scan failed at import", exc_info=True)

# ---------------------------------------------------------------------------
# Per-op dispatch timeout overrides — RETIRED (DEC-2, docs/plans/
# 2026-07-22-wsc-tail-sub-2s-invoke-budget.md)
#
# This table formerly widened the dispatch cap to 120s for ceremony.wsc_commit,
# ceremony.wsc_resolve, and ceremony.wsc_tail, on the premise that their cold-run
# tail genuinely exceeded the global 30s default. DEC-2 retires all three rows: a
# dispatch timeout is a runaway guard, not a performance budget, and a widened
# per-op cap only masked what should instead be a measured, regression-tested
# latency property. All ops — including these three — now fall to the single
# global DISPATCH_TIMEOUT_SECS runaway guard above, whose comment block carries
# the relocated reconcile-before-retry negative-spec (the Staff Engineer F11) and the DEC-2
# rationale in full. The sub-2s performance target for ceremony.wsc_tail is
# enforced by KPI test (test_wsc_tail_parity.py::test_kpi_wsc_tail_blocking_path_under_2s),
# not by any per-op timeout knob.
#
# Historical spec backlink (why these three ops were widened in the first place):
# state/improvement-queue/2026-07-13-ceremony-wsc-commit-reliably-times-out-o-62330efd3dd4.yaml
# cross-repo/archive/2026-07-13-example-retrieval-repo-ue-addon-em-wsc-commit-30s-timeout-friction.md
#
# Kept as an empty table (not deleted outright) so `_timeout_for`, `--dump-op-timeouts`,
# and the `OP_TIMEOUT_OVERRIDES` cross-repo parity re-export keep their existing shape —
# a future op with a genuinely justified widened cap has a table to land in without
# reintroducing this one's now-retired rationale.
#
# coverage.gate's row was removed here (K-001, state/kill-ledger.md, 2026-08-16): the
# close path no longer invokes the op that needed this widened cap — see the kill
# ledger for the measured cost and disposition. `coverage.gate` may still be reached
# off the close path (mint-only plumbing behind `cmd_brightline_gate`, itself
# removed 2026-08-19 per state/kill-ledger.md K-007); that caller
# now resolves via the ordinary global runaway-guard timeout like any unlisted op.
#
# ceremony.scoped_git_commit carried a 150.0s row here from 2026-08-15, sized at ~3.7x
# headroom over a measured 40.9s worst sample for a ~2100-path publish commit. REVOKED
# 2026-08-21 by the ceremony budget below. The measurement was honest; the conclusion
# was not. That trial recorded 53 `git` subprocess spawns for one commit -- the spawn
# count WAS the defect, and a cap sized to accommodate it is how the cost stayed
# unexamined for six days. A budget is a choice, not a measurement: read against its
# caller's end-to-end target (the close ceremony's 500ms, DR-344), a 150s per-op cap is
# 300x the ceremony that invokes it, which makes the cap itself the finding. Sizing a
# number against the load norm is what `docs/wiki/machine-load-norm.md` forbids outright
# -- a loaded box raises the bar and never relaxes one.
#
# The reconcile-before-retry negative-spec above is UNAFFECTED and more load-bearing
# now, not less: a tighter budget means callers reach it more often, and a client-side
# timeout still never aborts server-side execution. Never blind-retry a timed-out
# ceremony; reconcile against real repo state first.
# ---------------------------------------------------------------------------
#
# percolate.build_token_index (2026-08-26, docs/plans/2026-08-26-payload-parity-asks-
# an-index-not-the-payload.md chunk C3) resolves via the global runaway-guard default
# below rather than a row here, deliberately: it already bounds its own process time
# internally at DR-344's 500ms brightline
# (`coordinator_core.ops.percolate_build_token_index :: _BUDGET_SECS`, derived from
# `coordinator_core.op_census.timing.PROCESS_TIME_BAR_MS`, not a private literal) via
# a deadline stamped at entry with each slice sized from the remainder (DR-349 §
# "Decision" point 4). A per-op row here would only widen its ceiling, which nothing
# about this op needs — the internal deadline is what makes a breach here evidence of
# a real defect (a hung stat/read on a bad filesystem) rather than a tight-cap
# artifact, and a table row would just be a second, looser number to keep in sync
# with the first.
#
# push.outstanding (docs/plans/2026-10-06-the-push-ceiling-resolves-per-repo.md C4):
# 130.0 = PUSH_CEILING_MAX_SECS (120.0) + 10.0 for the outstanding-work decision and
# the reporting tail. A literal, not an import: ipc.py must not import ops. The per-repo
# ladder deadline inside the op is what stops the push; this row is only a backstop
# above it (same shape as PUSH_RETRY_BUDGET_SECS vs the 30s guard).
_OP_TIMEOUT_OVERRIDES: Dict[str, float] = {"push.outstanding": 130.0}


# ---------------------------------------------------------------------------
# The ceremony budget -- a ratchet on PROCESS TIME, not a tunable
# (2026-08-21 PM ruling; restated 2026-10-12, state/rulings/2026-10-12-apm-ceremony-budget-process-time.md)
#
# EVERY ceremony op is held to CEREMONY_BUDGET_SECS of its own process time. What is
# measured today: the CPU of a SYNC handler's thread, plus child CPU charged through
# `charge_op_cpu_secs` -- only `git.run.run_git` charges it, and only on Windows. A
# coroutine handler is NOT measured (loop-thread `thread_time` mixes the coroutines
# interleaved on that thread); it is charged only for `run_git` children, so an overrun
# row can under-report it. The rule still binds it; no check enforces it yet. Children
# started outside `run_git` are not charged. Wall clock is not a
# cost -- it measures peer load. An op over the bar is REPORTED (a process-time row from
# `_report_ceremony_overrun`) and its result is returned unchanged; nothing is killed,
# cancelled or retried on a breach. The only wall-clock limit is the backstop,
# `DISPATCH_TIMEOUT_SECS`, which means "hung", never "slow". No per-op exception, no env
# widening: `coordinator_core/tests/test_ceremony_budget_ratchet.py` fails on any edit
# that lifts the constant or lets an override row widen a ceremony op past the backstop.
# The number may be LOWERED, never raised.
#
# Why a ceiling rather than a table of per-op rows: a new ceremony op must be BORN
# inside the budget, not admitted to it. Prefix matching makes the correct path the
# default and leaves no shape for an exception to take.
#
# Why 2s when the brightline is 500ms: 500ms is the end-to-end target (DR-344); this is
# the runaway bar, deliberately generous so a report is unambiguous evidence of a real
# defect. The remedy is always to make the op cheaper, never to raise the number.
#
# Read docs/decisions/DR-348-the-ceremony-budget-is-a-ratchet.md before touching it.
# ---------------------------------------------------------------------------
CEREMONY_BUDGET_SECS: float = 2.0

# CPU seconds charged to the dispatch in flight: a sync handler's thread appends its own
# `thread_time` delta, and `git.run.run_git` (the only child runner that charges, Windows
# only) appends each git child's Job CPU through `charge_op_cpu_secs`. A list, bound before
# `to_thread` copies the context, so appends from the pool thread are visible to the
# dispatcher.
_op_cpu_secs_var: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "coordinator_core_ipc_op_cpu_secs", default=None
)


_corr_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "coordinator_core_ipc_corr_id", default=None
)


def current_corr_id() -> Optional[str]:
    """The corr_id the dispatch in flight is recorded under; None outside one."""
    return _corr_id_var.get()


_dispatch_op_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "coordinator_core_ipc_dispatch_op", default=None
)

#: True while `dispatch_from_hook` drives `dispatch_message` by hand with no event loop: a sync handler runs
#: inline (in a context copy) instead of under `asyncio.to_thread` + `wait_for`. The op's own deadline
#: (`dispatch_abandon.DEADLINE`, checked by the guard phases) still binds; the per-request `wait_for`
#: abandon does not, because the door kills the cold child at its own wall bound.
_INLINE_SYNC_HANDLER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "coordinator_core_ipc_inline_sync_handler", default=False
)

#: True once the inline branch has called the handler. `dispatch_from_hook` falls back to `loop_pool.run`
#: only while this is False; once True a suspension is an error, never a re-dispatch.
_INLINE_HANDLER_STARTED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "coordinator_core_ipc_inline_handler_started", default=False
)


def _sync_handler_registered(op_name: str, envelope: dict) -> bool:
    """True when `op_name` resolves to a sync handler (loads only the owning op module)."""
    import inspect

    try:
        handler = get_op_handler(op_name, envelope)
    except Exception:  # noqa: BLE001 -- any lookup failure takes the loop path, which reports it
        return False
    return handler is not None and not inspect.iscoroutinefunction(handler)


def _drive_without_loop(coro: Any) -> Any:
    """Run a coroutine that never suspends to completion on the calling thread; raises
    _InlineSuspended (coroutine closed) if it yields to an event loop. The handler may have run
    partway, so the caller reports the error and never re-dispatches."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise _InlineSuspended("dispatch suspended on an event loop in inline mode")


class _InlineSuspended(RuntimeError):
    """An inline-driven dispatch yielded to an event loop after starting."""


#: A pool worker binds a dict here before dispatch; the chokepoint copies a
#: `hooks.preuse_*` op's `slow_phase`/`spans` row fields into it so the worker
#: can relay them to the accept process. Mutation (not rebinding) is what
#: crosses the asyncio task's context copy.
PREUSE_ROW_FIELDS_SINK: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "coordinator_core_ipc_preuse_row_fields_sink", default=None
)


def current_dispatch_op() -> Optional[str]:
    """The JSON-RPC method of the dispatch in flight; None outside one.

    A handler called directly inside a dispatch reads that dispatch's method; a nested
    `dispatch_message` rebinds it for its own span.
    """
    return _dispatch_op_var.get()


def charge_op_cpu_secs(secs: float) -> None:
    """Charge `secs` of CPU to the dispatch in flight; no-op outside one.

    Today the only caller that charges a child's CPU is `git.run.run_git` (Windows).
    """
    bucket = _op_cpu_secs_var.get()
    if bucket is not None:
        bucket.append(secs)


def _report_ceremony_overrun(method: str, cpu_secs: float, repo_root: Any) -> None:
    """Record a process-time row when a ceremony op's CPU exceeds CEREMONY_BUDGET_SECS.

    Report only: the caller returns the op's result unchanged. Never raises.
    """
    if cpu_secs <= CEREMONY_BUDGET_SECS or not is_ceremony_method(method):
        return
    import time as _t

    from pathlib import Path

    try:
        record_op_process_time(
            op=method,
            process_ms=cpu_secs * 1000.0,
            measurement_scope=MEASUREMENT_SCOPE_THREAD_AND_CHILDREN,
            source_path="ceremony_budget_overrun",
            t_start=_t.time(),
            repo_root=Path(repo_root) if repo_root else None,
        )
    except Exception:
        # A failed report row must not turn a completed op into an error response.
        import logging

        logging.getLogger(__name__).debug("ceremony overrun report failed for %s", method, exc_info=True)

_CEREMONY_METHOD_PREFIX = "ceremony."

_CEREMONY_PACKAGE_PREFIX = "coordinator_core.ops.ceremony."


_CEREMONY_PACKAGE_ALIASES = frozenset({
    "commit.exec_bit_change",
    # Ceremony-invoked outside the `ceremony.` prefix.
    "orientation.regenerate_cache",
    "review.snapshot_diff_and_head",
    "close.background",
    "close.review",
    "governed_by.ledger",
})


def _owning_module_is_ceremony(method: str) -> bool:
    """True when `method`'s implementation lives in the ceremony package.

    Both lookups are strictly free — a dict `get` against tables already resident in
    this process — and neither is allowed to trigger an import. `coordinator_core.ops`
    costs ~420ms and 350 submodules to import; paying that inside a timeout resolver
    on the dispatch hot path would breach the brightline outright
    (`docs/decisions/DR-344-the-brightline-process-budget-for-agent-klabauter.md`), so
    `_registry_map` is consulted only when something else already loaded it.

    Two independent sources, because each covers the other's blind spot:
      - `_REGISTRY` carries the resolved handler's own `__module__`. On the dispatch
        path this is always populated by the time `_timeout_for` runs — handler
        resolution happens upstream in `dispatch_message` — so a renamed ceremony op
        cannot reach `asyncio.wait_for` with the wrong budget.
      - `OP_MODULE_MAP` is the static method->module table, which knows an op's owning
        module without the op being registered. It makes the `--dump-op-timeouts`
        projection exact for a renamed ceremony op in any process that has the ops
        package loaded.

    Returns False rather than raising if neither source is available; the caller falls
    back to the name prefix, which is the pre-existing behaviour.
    """
    handler = _REGISTRY.get(method)
    if handler is not None:
        module = getattr(handler, "__module__", "")
        if isinstance(module, str) and module.startswith(_CEREMONY_PACKAGE_PREFIX):
            return True
    registry_map = _sys.modules.get("coordinator_core.ops._registry_map")
    op_module_map = getattr(registry_map, "OP_MODULE_MAP", None)
    if isinstance(op_module_map, dict):
        module = op_module_map.get(method)
        if isinstance(module, str) and module.startswith(_CEREMONY_PACKAGE_PREFIX):
            return True
    return False


def is_ceremony_method(method: str) -> bool:
    """True when `method` falls under the ceremony budget.

    Single source of truth for ceremony membership: `_timeout_for`, the
    `--dump-op-timeouts` projection, and the ratchet test all route through this
    rather than re-spelling the membership test and drifting apart.

    Membership is a UNION of three signals, never an intersection. Any one of them
    makes an op ceremony, so the budget is escaped only by an op that is neither named
    ceremony, nor listed below, nor resolvable to the ceremony package — at which point
    it is not a rename, it is a different op.

    The frozenset is what makes this correct in a COLD process, and it is not
    redundant with `_owning_module_is_ceremony`. That helper reads two tables that must
    already be resident; it never imports, because importing
    `coordinator_core.ops._registry_map` costs a measured 470ms and pulls 351 ops
    submodules, which breaches DR-344's 500ms end-to-end brightline on its own. So in a
    fresh interpreter — a `--dump-op-timeouts` spawn, a cold CLI invocation — both of
    its sources miss and it returns False. Relying on it alone made membership
    load-order dependent: the same op was budgeted or not depending on what else the
    process happened to have imported, which is the silent escape this budget exists to
    make impossible. The explicit table is O(1), import-free, and true everywhere.
    `_owning_module_is_ceremony` is kept as a belt-and-braces catch for a
    ceremony-package op that lands with no row here, on the warm dispatch path where
    `_REGISTRY` is populated — but it is the backstop, not the guarantee.
    """
    if not isinstance(method, str):
        return False
    return (
        method.startswith(_CEREMONY_METHOD_PREFIX)
        or method in _CEREMONY_PACKAGE_ALIASES
        or _owning_module_is_ceremony(method)
    )


def _resolve_dispatch_timeout_secs() -> float:
    """Live, per-request read of the global runaway-guard timeout, clamped narrow-only.

    Re-reads `COORDINATOR_DISPATCH_TIMEOUT_SECS` from `os.environ` on every
    call rather than trusting the import-time snapshot baked into the
    `DISPATCH_TIMEOUT_SECS` module constant — in a warm, long-lived engine
    process that constant is otherwise pinned for the process's entire life,
    making the knob un-retunable without a restart. Falls back to the
    `DISPATCH_TIMEOUT_SECS` module attribute (not a private closed-over copy)
    when the env var is absent or unparsable, so a caller that sets
    `ipc.DISPATCH_TIMEOUT_SECS` directly (as several tests do) keeps working
    identically to before.

    The env-derived value is then `min()`-ed against `DISPATCH_TIMEOUT_SECS` —
    narrow-only, never widening. This is THE seam, not one of several: `os.environ` is read here and nowhere else,
    so every consumer downstream (`_timeout_for`, `warm.lifecycle`'s drain
    ceiling, `--dump-op-timeouts`) inherits the ceiling without re-stating it,
    and there is no path by which an unclamped env value reaches a caller.
    Clamping one level up in `_timeout_for` instead would have left this
    function as a public, unbounded second reading of the same knob.

    Narrowing stays fully live: 0.5 resolves to 0.5. Widening is inert, not an
    error — 420 resolves to the default, silently and identically to it, because
    an operator who wanted more time is not entitled to it and a raised
    exception here would land on the dispatch hot path.
    """
    raw = os.environ.get("COORDINATOR_DISPATCH_TIMEOUT_SECS")
    if raw is None:
        return DISPATCH_TIMEOUT_SECS
    try:
        requested = float(raw)
    except (TypeError, ValueError):
        return DISPATCH_TIMEOUT_SECS
    return min(requested, DISPATCH_TIMEOUT_SECS)


def _dispatch_timeout_unclamped(method: str, msg: Any = None) -> float:
    """Per-op timeout resolution honouring `_OP_TIMEOUT_OVERRIDES` -- the shared
    body of `_timeout_for` (for non-ceremony ops) and `mutation_read_deadline_for`."""
    if method in _OP_TIMEOUT_OVERRIDES:
        return _OP_TIMEOUT_OVERRIDES[method]
    return _resolve_dispatch_timeout_secs()


def _timeout_for(method: str, msg: Any = None) -> float:
    """Per-op WALL-CLOCK backstop: how long before a dispatch is declared hung.

    `msg` is the JSON-RPC request envelope when one is in hand; optional because most
    resolution paths need only the method name.

    A ceremony op resolves to `_resolve_dispatch_timeout_secs()` (`DISPATCH_TIMEOUT_SECS`,
    narrow-only via `COORDINATOR_DISPATCH_TIMEOUT_SECS`) and an `_OP_TIMEOUT_OVERRIDES`
    row cannot widen it. `CEREMONY_BUDGET_SECS` is a process-time bar enforced after the
    handler returns, never a wall-clock limit
    (state/rulings/2026-10-12-apm-ceremony-budget-process-time.md).

    Any other op resolves to its `_OP_TIMEOUT_OVERRIDES` row if listed, else the same
    global backstop. The table holds one row, `push.outstanding`; it stays live so a
    justified NON-ceremony widening has somewhere to land.
    """
    if is_ceremony_method(method):
        return _resolve_dispatch_timeout_secs()
    return _dispatch_timeout_unclamped(method, msg)


def mutation_read_deadline_for(method: str, msg: Any = None) -> float:
    """How long a client may wait to READ the answer to a mutation it has
    already put on the wire. The override-honouring resolution of `_timeout_for`.

    `CEREMONY_BUDGET_SECS` is a process-time PERFORMANCE bar (DR-344); this is a
    TRANSPORT deadline: how long before a client concludes it will never hear
    back. Since 2026-10-12 (state/rulings/2026-10-12-apm-ceremony-budget-process-time.md)
    both resolve a ceremony op to the same wall backstop, so this differs from
    `_timeout_for` only for a non-ceremony `_OP_TIMEOUT_OVERRIDES` row. A longer
    read is never a resend, so it cannot double-execute.

    Negative spec: not a general-purpose timeout. "How long may this op take"
    is `_timeout_for`. This is only for a client that has
    already delivered a mutating request and is deciding how long to keep
    reading the same response.
    """
    return _dispatch_timeout_unclamped(method, msg)


# ---------------------------------------------------------------------------
# Repo-key transport field (C1a seam — AC-1 / AC-1c)
#
# Mandatory JSON-RPC envelope field for all working-tree-scoped ops.
# Missing or empty on a working-tree-scoped op → structured fail-loud error (C1c).
# Emit ops (goal.append) are common_dir-scoped
# (per-repo emission, 2026-07-07) and REQUIRE this field — no longer central.
# Reading and routing this field into per-request partition resolution lands in C1b/C1c.
#
# Wire shape:  { "_origin_worktree": "/abs/path/to/worktree", ... }
#
# Spec backlink: pln-coordinator-core-global-multip-9ddcf7 § C1a
# ---------------------------------------------------------------------------
_ORIGIN_WORKTREE_FIELD = "_origin_worktree"

# Telemetry-only companion field to _ORIGIN_WORKTREE_FIELD (C7,
# 2026-08-20-a-refusal-cannot-exit-zero) — the CALLER's actual process cwd,
# stamped unconditionally by coordinator_core.invoke.__main__.main for every
# op, including "none"-scoped ops that never get _origin_worktree. Read ONLY
# by op-latency telemetry recording below, as a fallback when
# resolve_request_repo(msg) is None, so a warm-served none-scoped op still
# attributes its row to the caller's repo instead of the server's own cwd
# (coordinator_core.telemetry.op_latency._write_entry's Path.cwd() fallback,
# which in a warm pool worker is the SERVER's cwd). Never used for authz or
# repo-scope resolution — that stays _ORIGIN_WORKTREE_FIELD's job.
_CALLER_CWD_FIELD = "_caller_cwd"

# ---------------------------------------------------------------------------
# AC-1b op-keying table (C1c) — moved to coordinator_core.op_scopes (2026-07-21)
# to break the asyncio-on-import chain: `import coordinator_core` re-exports
# OP_KEY_SCOPE / WORKTREE_SCOPED_OPS as a cross-repo parity surface, and this
# module (ipc.py) does `import asyncio` at top level — so the old inline
# definition here dragged asyncio into every stdlib-only op's import path.
# Re-exported below for backward compatibility: existing callers using
# `from coordinator_core.ipc import OP_KEY_SCOPE, WORKTREE_SCOPED_OPS,
# _OP_KEY_SCOPE` (including test fixtures that mutate `ipc._OP_KEY_SCOPE` in
# place) keep working unchanged — same dict/frozenset objects, just defined
# in op_scopes.py now.
#
# Spec backlink: pln-coordinator-core-global-multip-9ddcf7 § C1c
# DR:            docs/decisions/2026-07-04-coordinator-core-global-multiplex-topology.md § AC-1b
# Amendment:     docs/plans/2026-07-07-per-repo-emission-cutover.md § C3
# Split:         cross-repo/inbox/2026-07-21-claude-central-em-python-bin-cold-invocation-minutes-per-call.md
# ---------------------------------------------------------------------------
from coordinator_core.op_scopes import (  # noqa: E402,F401
    OP_KEY_SCOPE,
    WORKTREE_SCOPED_OPS,
    _OP_KEY_SCOPE,
)

from coordinator_core import op_budget_suspension  # noqa: E402
from coordinator_core._hook_envelope import payload_of  # noqa: E402
from coordinator_core.contract.op_params import declared_param_keys  # noqa: E402

OP_TIMEOUT_OVERRIDES = type(type.__dict__)(dict(_OP_TIMEOUT_OVERRIDES))


_NEVER_DENY_ON_MISSING_KEY_OPS = frozenset({
    "hooks.preuse_bash_dispatch",
    "hooks.postuse_stop_family_dispatch",
    "hooks.guard_manufactured_blocker",
    "hooks.guard_turn_intent",
    "hooks.guard_terminal_review",
})


def resolve_op_repo_key(method: str, request_repo: Optional[Path]) -> Optional[Path]:
    """Resolve the effective repo key for this op per the AC-1b keying table.

    Reads _OP_KEY_SCOPE to determine how the per-request repo key is derived:
    - "none":       returns None (no per-request key needed).
    - "common_dir": returns git_common_dir(request_repo) — the shared
                    .git directory, correct for linked-worktree setups.
                    Emit ops (goal.append) are
                    common_dir-scoped since the 2026-07-07 per-repo-emission cutover.
    - "show_top":   returns request_repo directly (per-worktree key).

    NOTE: "central" scope has been retired (2026-07-07). No op is currently
    classified "central". The sentinel check below handles any legacy "central"
    value as equivalent to "none" for backward compatibility with persisted data,
    but new ops must NOT use "central".

    AC-1c — fail-loud on unresolvable key:
        If the op scope requires a key but _origin_worktree was absent or
        unresolvable, raises ValueError with a diagnostic message.  The caller
        (dispatch_message) converts this to an INVALID_PARAMS (-32602) error —
        never a silent fallback to a default repo.

    Returns:
        Path  — the canonical repo key for partition lookup (already resolved).
        None  — for "none" scope ops (and legacy "central" if any remain).

    Raises:
        ValueError — if scope requires a key but request_repo is None or the
                     path cannot be resolved to a valid git common directory.

    Spec backlink: pln-coordinator-core-global-multip-9ddcf7 § C1c
    Amendment:     docs/plans/2026-07-07-per-repo-emission-cutover.md § C3
    """
    scope = _OP_KEY_SCOPE.get(method, "none")
    if scope in ("none", "central"):
        return None
    if request_repo is None:
        raise ValueError(
            f"op {method!r} (scope={scope!r}) requires _origin_worktree but it was absent "
            f"or not a valid string.  Pass the originating worktree path as the "
            f"'_origin_worktree' JSON-RPC envelope field."
        )
    if scope == "common_dir":
        try:
            return git_common_dir(request_repo)
        except (RuntimeError, OSError) as exc:
            raise ValueError(
                f"op {method!r} routing key unresolvable: {exc}.  "
                f"Ensure _origin_worktree ({request_repo}) is a valid path inside a git repository."
            ) from exc
    return request_repo


def _file_path_param(params: dict) -> Optional[str]:
    """Extract an absolute file_path from request params for the fallback below.

    Reads the flat top-level "file_path" field (hooks.track_touched_files' shape,
    and most PostToolUse hook ops); falls back to a nested "tool_input.file_path"
    shape some hook payloads carry. Returns None if neither is a non-empty string.
    """
    params = payload_of(params)
    raw = params.get("file_path")
    if isinstance(raw, str) and raw:
        return raw
    tool_input = params.get("tool_input")
    if isinstance(tool_input, dict):
        raw = tool_input.get("file_path")
        if isinstance(raw, str) and raw:
            return raw
    return None


def resolve_op_repo_key_with_file_path_fallback(
    method: str, request_repo: Optional[Path], params: dict
) -> Optional[Path]:
    """Resolve the op repo key, falling back to the request's file_path's own repo.

    A resolvable `_origin_worktree` (request_repo) ALWAYS wins — this never
    overrides a valid origin. Only when resolve_op_repo_key(method, request_repo)
    fails (origin absent, or present but not inside any git repo — e.g. a
    subagent whose cwd reset to a non-repo directory) does this fall back to the
    request params' `file_path`: if that path's containing directory resolves
    (pure-Python upward walk via lifecycle.git_common_dir — no subprocess spawn)
    to a git repo, that repo becomes the routing key instead of refusing the op.

    Raises ValueError (same as resolve_op_repo_key) if neither origin nor
    file_path resolves to a repo.
    """
    from pathlib import Path

    try:
        return resolve_op_repo_key(method, request_repo)
    except ValueError as exc:
        file_path = _file_path_param(params)
        if not file_path:
            raise
        parent = Path(file_path).resolve().parent
        try:
            return git_common_dir(parent)
        except (RuntimeError, OSError):
            raise exc from None


_REALPATH_DEADLINE_SECS = 0.5
#: Distinct caller-supplied roots are unbounded in principle; at the cap the cache restarts empty.
_REALPATH_CACHE_MAX = 512
_REALPATH_CACHE: "dict[str, Path]" = {}
_REALPATH_CACHE_LOCK = _thread.allocate_lock()


def _resolve_root_cached(raw: str) -> Path:
    """Canonical `Path(raw).resolve()`, resolved once per raw string for the engine's life.

    A miss resolves under `bounded_io.run_bounded`; a realpath the kernel holds past
    `_REALPATH_DEADLINE_SECS` returns the absolute unresolved Path and is not cached, so the
    next call retries.
    """
    from pathlib import Path

    from coordinator_core.bounded_io import run_bounded

    with _REALPATH_CACHE_LOCK:
        hit = _REALPATH_CACHE.get(raw)
    if hit is not None:
        return hit
    resolved = run_bounded(
        f"realpath:{raw}",
        lambda: Path(raw).resolve(),
        deadline=_REALPATH_DEADLINE_SECS,
        default=None,
    )
    if resolved is None:
        return Path(os.path.abspath(raw))
    with _REALPATH_CACHE_LOCK:
        if len(_REALPATH_CACHE) >= _REALPATH_CACHE_MAX:
            _REALPATH_CACHE.clear()
        _REALPATH_CACHE[raw] = resolved
    return resolved


def resolve_request_repo(msg: dict) -> Optional[Path]:
    """Extract and resolve the _origin_worktree from a JSON-RPC message envelope.

    Reads the _ORIGIN_WORKTREE_FIELD top-level envelope field (C1a transport seam) and
    returns the canonical Path (Path.resolve()) if present and non-empty, else None.
    Another platform's absolute path also returns None, with a stderr refusal.
    The canonical Path is cached per raw string; while a realpath is kernel-blocked the
    return is the absolute unresolved Path (junction, 8.3 or case may differ from the
    canonical form) until a later call resolves and caches it.

    Does NOT validate that the path exists on disk — that is the op handler's job.
    Does NOT enforce that the field is present — enforcement (fail-loud for working-tree
    ops with a missing key) lands in C1c / resolve_op_repo_key.

    Returns:
        Optional[Path] — canonical resolved Path if _origin_worktree is a non-empty string;
                         None if the field is absent, empty, not a string, or
                         another platform's absolute path.

    Spec backlink: pln-coordinator-core-global-multip-9ddcf7 § C1b

    Cloud-session fallback (coordinator-content-repo#85 row 8): the remote hook envelope
    (`CLAUDE_CODE_REMOTE=true`) carries no cwd and never stamps
    `_origin_worktree`. Rather than let every common_dir-scoped op fail
    loud for the entire session, fall back to `CLAUDE_PROJECT_DIR` (the
    env var the cloud runner sets to the checked-out project root) and
    then the process cwd. Local/cold sessions are unaffected: this branch
    only runs when the envelope field itself is absent.
    """
    from pathlib import Path

    raw = msg.get(_ORIGIN_WORKTREE_FIELD)
    if not raw or not isinstance(raw, str):
        if os.environ.get("CLAUDE_CODE_REMOTE") == "true":
            fallback = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
            if fallback:
                _sys.stderr.write(
                    "coordinator_core.ipc: _origin_worktree absent on remote "
                    f"envelope; falling back to {fallback!r} "
                    "(CLAUDE_PROJECT_DIR or process cwd)\n"
                )
                return _resolve_root_cached(fallback)
        return None
    if _refused_foreign(raw):
        return None
    return _resolve_root_cached(native_repo_path(raw))


def _on_windows() -> bool:
    return os.name == "nt"


def _drive_exists(letter: str) -> bool:
    """Reads the drive table only: a stat of a dead network drive can block."""
    import ctypes

    mask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    return bool(mask >> (ord(letter.upper()) - ord("A")) & 1)


def native_repo_path(raw: str) -> str:
    """On Windows, Git Bash's `/c/dev/x` as `C:/dev/x` when drive C exists; anything else unchanged."""
    if not _on_windows() or raw[:1] != "/" or raw[2:3] not in ("", "/"):
        return raw
    letter = raw[1:2]
    if not (letter.isascii() and letter.isalpha() and _drive_exists(letter)):
        return raw
    return f"{letter.upper()}:/{raw[3:]}"


def foreign_platform_path_refusal(raw: str) -> Optional[str]:
    """Refusal text when `raw` is another platform's absolute path: drive or UNC on POSIX, `/...` on
    Windows unless `native_repo_path` can translate it."""
    from pathlib import PureWindowsPath

    if _on_windows():
        native = native_repo_path(raw)
        foreign = native.startswith("/") and not native.startswith("//")
    else:
        foreign = not raw.startswith("/") and bool(PureWindowsPath(raw).drive)
    if not foreign:
        return None
    return f"repo path {raw!r} is not an absolute path on this platform; pass this host's own path."


def _refused_foreign(raw: str) -> bool:
    refusal = foreign_platform_path_refusal(raw)
    if refusal:
        _sys.stderr.write(f"coordinator_core.ipc: {refusal}\n")
    return refusal is not None


def resolve_caller_cwd(msg: dict) -> Optional[Path]:
    """Extract the caller's process cwd from a JSON-RPC message envelope (C7).

    Reads the _CALLER_CWD_FIELD companion field (telemetry-only, never
    authz/repo-scope) and returns the canonical Path if present and
    non-empty, else None. Deliberately does NOT ``.resolve()`` against the
    CURRENT process — the whole point is that this path may not exist
    relative to whichever process (warm pool worker or cold CLI) happens to
    read it; ``Path(raw)`` is already absolute (``os.getcwd()`` always is).

    Returns:
        Optional[Path] — the caller's cwd if _caller_cwd is a non-empty
                         string; None if the field is absent, empty, not a
                         string (e.g. a pre-C7 client that never stamped it), or
                         another platform's absolute path.

    Spec backlink: docs/plans/2026-08-20-a-refusal-cannot-exit-zero.md § C7
    """
    from pathlib import Path

    raw = msg.get(_CALLER_CWD_FIELD)
    if not raw or not isinstance(raw, str) or _refused_foreign(raw):
        return None
    return Path(native_repo_path(raw))


# ---------------------------------------------------------------------------
# Self-report scope-touch contract (design (b) — EM ruling, 2026-08-04)
#
# Purpose: a sanctioned-mutating handler (e.g. an engine op invoked via a
# `coordinator/bin/` CLI, never routed through the PreToolUse Edit/Write hot
# path that fires `track_touched_files`) writes files that otherwise carry
# NO session claim — `session.scope.compute_scope` sees them only via the
# `mtime_dirty_since_started_at` fallback, with no `touched.txt` entry to
# attribute them to a session, so they land in `orphans` and
# `scoped_git_commit` refuses them. Known defect:
# state/improvement-queue/2026-08-03-sanctioned-mutating-clis-record-no-sessi-dedd1f017d02.yaml.
#
# Contract: a handler MAY set `result[_SCOPE_TOUCH_PATHS_KEY]` to a list of
# repo-relative or absolute paths it ACTUALLY WROTE this call — never an
# intended/declared surface. This is a hard requirement, not a style
# preference: state/lessons/2026-08-03-a-commit-pathspec-must-come-from-the-exe-a035adecbc88.yaml
# is a landed lesson that a commit pathspec must come from the REAL write
# set, never a `surface:`-shaped declaration, because the two legitimately
# diverge (a handler that intended to write N paths but only wrote M of them,
# or wrote a different path than planned on a fallback branch). A handler
# that declares nothing behaves exactly as before this contract existed — no
# claim, no change (safe failure direction: under-coverage, never a false
# claim; a rushed/incorrect declaration can only WITHHOLD a path from other
# live sessions — see `session.scope.compute_scope` Step 3 — never falsely
# grant one, since `_record_self_reported_touches` below writes ONLY into
# the resolved session's OWN `touched.txt`, and every downstream reader of
# that file already treats an entry there as a claim to be weighed against
# peer liveness, not as ground truth).
#
# `dispatch_message` (the sole process-level dispatch chokepoint every
# CLI-routed and hook-routed op passes through — see that function's own
# docstring) reads and STRIPS this key BEFORE building the wire envelope —
# the key must NEVER reach a caller. The FLEET envelope shape is documented
# elsewhere as frozen/non-extensible without a bilateral cross-repo memo;
# this key is engine-internal plumbing, not a new envelope field.
#
# Recording writes each owning repo's declared paths with ONE
# `touch_record.append_events` call, every path normalised by
# `session.scope.normalize_touch_path` (the one shared dialect). Identity is
# `session.core.attributable_session_id`; a self-reported path is untrusted
# handler input, so it is validated (on-disk file, owning repo) first.
#
# Fail-open, unconditionally: a failure anywhere in this recording path
# (unresolvable identity, an unreadable/unwritable session dir, a malformed
# declared path) must never fail the op that already succeeded — see
# `_record_self_reported_touches`'s own try/except shape.
#
# trap: a session id is a REPO-LOCAL namespace key. Recording into a foreign
# repo must never materialise a session there: `core.ensure_session` and any
# `meta.json` / `last_activity` write in a foreign repo make the caller's sid
# read as a live peer, which steals a live native session's claim in
# `compute_scope` and can make that repo's tier-4 sentinel resolution
# ambiguous.
#
# invariant: a declared path is recorded under the caller's sid in its OWNING
# repo (no-spawn `.git` ancestor walk). In the caller's own repo it is always
# recorded. In a foreign repo it is recorded ONLY when no other live session
# there already claims it (`claim_index.lookup` + `liveness.session_live`,
# read once per repo per batch); a claimed path is skipped and counted per
# repo under `_TOUCH_SKIPPED_CLAIMED_KEY` in the op's reply. A foreign repo's
# `meta.json` is never created or rewritten. Every skip is logged.
#
# Known residual — linked-worktree containment mismatch (2026-08-05 review,
# not yet fixed): `caller_repo_root` above is derived from `git_root(sid_cwd)`
# — the caller's OWN worktree root, whichever worktree that is. But
# `common_dir`-scoped handlers (`memo.send`/`memo.compose`/`memo.draft`, and
# any sibling following the same precedent) derive the paths they declare
# via `main_worktree_root(git_common_dir(...))` — the repo's MAIN worktree
# root, per Key Decision 5. In a linked-worktree setup where the dispatching
# `_origin_worktree` is a linked worktree (not the main worktree root), these
# two roots differ, so every path such a handler declares fails containment
# here and is silently skipped (logged, not recorded) — the declaration is
# dead on arrival. Fails safe (under-declaration, this contract's designed
# direction), not a correctness bug, but if you're debugging "why wasn't my
# memo-outbox write claimed?" from a linked-worktree checkout, this is why.
_SCOPE_TOUCH_PATHS_KEY = "_scope_touch_paths"

from coordinator_core.session.declared_writes import (  # noqa: E402
    _ACTIVE as _declared_writes_var,
)
from coordinator_core.locked_write import LockTimeout, held_lock  # noqa: E402

# invariant: no declared path is ever dropped by count. Cost is bounded by
# repo count (one `held_lock` and one `append_events` per owning repo); a
# single path line over `touch_record.MAX_ENCODED_LINE_LEN` is dropped alone
# by `append_events`' own RETAIN rule.

#: Reply key naming the per-repo count of foreign paths skipped because a live
#: session there already claims them: `{<repo root>: <count>}`, set only when
#: a count is nonzero.
_TOUCH_SKIPPED_CLAIMED_KEY = "_touch_skipped_claimed"

#: Bounded acquire timeout for the one batch lock taken per owning repo.
_TOUCH_BATCH_LOCK_TIMEOUT_SECS = 0.2


def _resolve_declared_touch_root_and_path(
    raw_path: object,
    sid_cwd: Optional[str],
    caller_repo_root: Optional[str],
    repo_memo: Optional[dict] = None,
) -> tuple:
    """Validate one `_SCOPE_TOUCH_PATHS_KEY` entry.

    Returns `(resolved, skip_reason)`: `resolved` is `(repo_root, abs_path)`
    when the declaration is accepted (never `None` in that case);
    `skip_reason` is a short human-readable string when the declaration is
    rejected (and `resolved` is `None`), else `None`. The caller
    (`_record_self_reported_touches`) logs every skip — see this module's
    `_SCOPE_TOUCH_PATHS_KEY` contract comment for why a silent skip is not
    acceptable here even though skipping is the SAFE failure direction.

    A declared path is untrusted handler input (the contract's own
    ACTUALLY-WROTE requirement is unenforceable here — this function cannot
    know what a handler really wrote, only what it claims) — treat it
    accordingly: skip (never raise) on anything that is not a non-empty
    string, has no owning git repo, is not an existing regular file, or the
    caller's own repo root is itself unresolvable.

    The returned `repo_root` is the path's OWNING repo: `caller_repo_root`
    (precomputed ONCE per dispatch, realpath'd) when the path sits inside it,
    else the nearest ancestor holding a `.git` entry found by a no-spawn walk,
    memoised per parent directory in `repo_memo`. A path with no owning repo
    is skipped. See this module's `_SCOPE_TOUCH_PATHS_KEY` contract comment
    for what the recorder does with a foreign `repo_root`.

    Only a FILE may be declared, never a directory (F2 fix, 2026-08-04): a
    directory reaches `commit_pipeline.explicit_stage`'s `git add -- <dir>`
    pathspec and stages the entire subtree, while `compute_offer`
    simultaneously (and correctly) lists the files under it as orphans,
    since only the directory entry — not its contents — was ever recorded
    as touched. Reproduced by staff-eng review.

    `os.path.realpath` on the candidate so a macOS `/var` -> `/private/var`
    symlink prefix mismatch cannot produce a false "outside the repo"
    verdict (same discipline as `session.scope.normalize_touch_path`);
    `caller_repo_root` is realpath'd once by the caller.
    """
    if not isinstance(raw_path, str) or not raw_path:
        return None, "not a non-empty string"
    if not caller_repo_root:
        return None, "caller repo root unresolvable"

    if os.path.isabs(raw_path):
        anchor = raw_path
    elif sid_cwd:
        anchor = os.path.join(sid_cwd, raw_path)
    else:
        anchor = raw_path

    abs_path = os.path.realpath(anchor)
    if not os.path.isfile(abs_path):
        return (
            None,
            "not an existing regular file (directories are rejected; a "
            "path that was never actually written cannot be verified)",
        )
    if abs_path.startswith(caller_repo_root + os.sep):
        return (caller_repo_root, abs_path), None
    owner = _owning_repo_root_no_spawn(os.path.dirname(abs_path), repo_memo)
    if not owner:
        return None, "no owning git repo found above the path"
    return (owner, abs_path), None


def _owning_repo_root_no_spawn(parent: str, memo: Optional[dict]) -> Optional[str]:
    """Nearest ancestor of `parent` holding a `.git` entry (realpath'd), or `None`.

    Pure `os.path` walk, no git spawn; every directory visited is memoised in
    `memo` so a batch pays one walk per distinct directory chain.
    """
    if memo is None:
        memo = {}
    visited = []
    current = parent
    owner: Optional[str] = None
    while True:
        if current in memo:
            owner = memo[current]
            break
        visited.append(current)
        if os.path.lexists(os.path.join(current, ".git")):
            owner = current
            break
        up = os.path.dirname(current)
        if up == current:
            break
        current = up
    for seen in visited:
        memo[seen] = owner
    return owner


def _foreign_claimed_paths(sid: str, root: str, rel_paths: list) -> set:
    """Subset of `rel_paths` that a live session other than `sid` already claims in repo `root`.

    One `claim_index.lookup` for the whole list plus one `session_live` per
    distinct claimant; an unanswerable lookup counts as claimed. Raises on a
    read failure so the caller records nothing for that repo.
    """
    from coordinator_core.session import claim_index, liveness

    claimants = claim_index.lookup(rel_paths, cwd=root)
    live: Dict[str, bool] = {}
    claimed = set()
    for rel in rel_paths:
        for other in claimants.get(rel, ()):
            if other == sid:
                continue
            if other == claim_index.UNANSWERABLE:
                claimed.add(rel)
                break
            if other not in live:
                live[other] = liveness.session_live(other, root)
            if live[other]:
                claimed.add(rel)
                break
    return claimed


def _declared_but_unchanged(sid: str, root: str, rels: Dict[str, str]) -> Dict[str, str]:
    """`{rel: hash}` for each declared path whose bytes still equal the newest fingerprint `sid` itself recorded.

    Such a declaration changed nothing the session had not already observed, so it is a read, never a
    write claim a peer's commit must wait on. A path with no recorded fingerprint (new, released, or
    hash-less newest event) is absent and stays a write. Never raises.
    """
    from pathlib import Path

    from coordinator_core.session import touch_record as _touch_record

    try:
        seen = _touch_record.last_seen_hashes(sid, list(rels), root)
        out: Dict[str, str] = {}
        for rel, prior in seen.items():
            if prior and _touch_record.compute_content_hash(Path(rels[rel])) == prior:
                out[rel] = prior
        return out
    except Exception:  # noqa: BLE001 -- failure keeps the conservative write kind
        return {}


def _record_repo_batch(
    sid: str, root: str, abs_paths: list, own: bool, skipped_claimed: Dict[str, int]
) -> None:
    """Append every path in `abs_paths` to `sid`'s touch record in repo `root` as one `append_events`.

    `own` is the caller's repo: it gets `ensure_session` and a `last_activity`
    refresh. A foreign repo gets neither, and a path a live peer there already
    claims is skipped and counted in `skipped_claimed[root]`.
    """
    from pathlib import Path

    from coordinator_core.session import core as _session_core
    from coordinator_core.session import scope as _scope
    from coordinator_core.session import touch_record as _touch_record

    sdir = _session_core.session_dir(sid, root)
    if not sdir:
        return
    rels: Dict[str, str] = {}
    for abs_path in abs_paths:
        rel = _scope.normalize_touch_path(abs_path, root, root)
        if rel is not None:
            rels.setdefault(rel, abs_path)
    if not own and rels:
        claimed = _foreign_claimed_paths(sid, root, list(rels))
        for rel in claimed:
            _log().info(
                "coordinator_core.ipc: skipped self-reported touch %r for "
                "session %r: claimed by a live session in %s", rel, sid, root,
            )
            del rels[rel]
        if claimed:
            skipped_claimed[root] = len(claimed)
    if not rels:
        return
    if own:
        _session_core.ensure_session(sid, root, sessions_base=os.path.dirname(sdir))
    sink = Path(sdir) / _scope._TOUCH_RECORD_FILENAME
    unchanged = _declared_but_unchanged(sid, root, rels)
    events = [
        {
            "session_id": sid,
            "agent_id": None,
            "verb": _touch_record.VERB_TOUCH,
            "path": rel,
            "kind": _touch_record.KIND_READ if rel in unchanged else _touch_record.KIND_WRITE,
            **({"content_hash": unchanged[rel]} if rel in unchanged else {}),
        }
        for rel in rels
    ]
    locked = False
    try:
        with held_lock(
            Path(os.path.abspath(str(sink))),
            anchor_root=Path(os.path.realpath(root)),
            timeout=_TOUCH_BATCH_LOCK_TIMEOUT_SECS,
        ):
            _touch_record.append_events(sink, events)
            locked = True
    except (LockTimeout, RuntimeError, ValueError, OSError) as exc:
        _log().debug(
            "coordinator_core.ipc: batch touch lock unavailable, appending "
            "unlocked: %s", exc,
        )
    if not locked:
        _touch_record.append_events(sink, events)
    if own:
        _session_core.update_meta_field(sdir, "last_activity", _session_core.now_iso())


def _record_self_reported_touches(result: object, sid_cwd: Optional[str]) -> object:
    """Strip `_SCOPE_TOUCH_PATHS_KEY` from `result` (if present) and record a
    `KIND_WRITE` touch event for every validated declared path, one atomic
    append per owning repo.

    MUST be called exactly once, on every dispatch path, before the wire
    envelope is built — see the module-level contract comment above this
    function. The key is popped FIRST, unconditionally, before any recording
    is attempted, so a failure anywhere below can never leak it onto the
    wire (fail-open covers recording, never the strip).

    `sid_cwd` (the dispatching request's `_origin_worktree`, when present)
    anchors session-identity resolution and the caller's own repo; see this
    module's `_SCOPE_TOUCH_PATHS_KEY` contract comment for the foreign-repo
    rule.

    Every declaration this function skips (no owning repo, not-a-file,
    claimed by a live session in a foreign repo, ...) is logged — never
    silently dropped. Foreign paths skipped as claimed are also counted per
    repo in `result[_TOUCH_SKIPPED_CLAIMED_KEY]`.

    Returns `result` (same object, mutated in place) — never raises; never
    fails the op.
    """
    if not isinstance(result, dict):
        return result

    declared = result.pop(_SCOPE_TOUCH_PATHS_KEY, None)
    if declared is None:
        return result
    try:
        if not isinstance(declared, list):
            return result

        from coordinator_core.session import core as _session_core

        # AC8 (docs/plans/2026-08-30-the-c-door-sends-the-callers-session-
        # identity.md) - this resolution MINTS: the id chosen here names the
        # session dir a touch record is written into, so a wrong id does not
        # merely mislabel a read, it creates an entry under a session that did
        # not do the work and leaves the session that did with none. Inside a
        # warm dispatch `os.environ` belongs to whoever spawned the server, so
        # degrading to it files every served session's touches under one
        # stranger - self-consistently, which is why nothing downstream can
        # spot it.
        #
        # Warm therefore takes tier 0 alone and, carrying nothing, declines to
        # mint. That lands on the SAME arm the unresolvable case already used
        # ("no claim, op still succeeds"), so the failure direction is the one
        # this seam already chose deliberately: under-declaration, never a
        # false claim (see the `_SCOPE_TOUCH_PATHS_KEY` contract comment).
        # Cold is untouched - `os.environ` there is the caller's own.
        # Routed through the
        # one shared accessor (session.core.attributable_session_id) rather
        # than re-deriving the warm/cold branch here.
        sid = _session_core.attributable_session_id(sid_cwd)
        if not sid:
            return result

        caller_repo_root: Optional[str] = None
        if sid_cwd:
            root = _session_core.git_root(sid_cwd)
            if root:
                caller_repo_root = os.path.realpath(root)

        repo_memo: dict = {}
        resolved_paths = []
        for raw_path in declared:
            try:
                resolved, skip_reason = _resolve_declared_touch_root_and_path(
                    raw_path, sid_cwd, caller_repo_root, repo_memo
                )
                if resolved is None:
                    _log().info(
                        "coordinator_core.ipc: skipped self-reported touch "
                        "%r for session %r: %s",
                        raw_path, sid, skip_reason,
                    )
                    continue
                resolved_paths.append(resolved)
            except Exception as exc:
                _log().debug(
                    "coordinator_core.ipc: self-reported touch failed to "
                    "resolve %r: %s",
                    raw_path, exc,
                )

        if not resolved_paths:
            return result

        by_root: Dict[str, list] = {}
        for path_repo_root, abs_path in resolved_paths:
            by_root.setdefault(path_repo_root, []).append(abs_path)

        skipped_claimed: Dict[str, int] = {}
        for batch_root, abs_paths in by_root.items():
            try:
                _record_repo_batch(
                    sid, batch_root, abs_paths, batch_root == caller_repo_root,
                    skipped_claimed,
                )
            except Exception as exc:
                _log().debug(
                    "coordinator_core.ipc: self-reported touch batch failed "
                    "for repo %r: %s", batch_root, exc,
                )
        if skipped_claimed:
            result[_TOUCH_SKIPPED_CLAIMED_KEY] = skipped_claimed
            _log().warning(
                "coordinator_core.ipc: session %r skipped foreign touch paths "
                "already claimed by a live session there: %s",
                sid, skipped_claimed,
            )
    except Exception as exc:
        _log().debug(
            "coordinator_core.ipc: self-reported touch recording failed: %s", exc
        )
    return result


_REGISTRY: Dict[str, Callable] = {}

# Registered schemas only; dispatch and contract.op_contract read accepted_params_schema.
_PARAMS_SCHEMA: Dict[str, dict] = {}


def accepted_params_schema(name: str) -> Optional[dict]:
    """Return the strict params schema dispatch enforces for op *name*, or None.

    A strict registered schema is returned as is. Otherwise the keys declared in
    ``contract.op_params`` are added to a copy of the registered schema (or to an
    empty one) and it is made strict. A mutating op with no declaration gets no
    declared keys, so dispatch refuses them all. None means nothing is enforced.
    """
    registered = _PARAMS_SCHEMA.get(name)
    if not isinstance(registered, dict):
        registered = None
    elif (
        isinstance(registered.get("properties"), dict)
        and registered.get("additionalProperties") is False
    ):
        return registered
    declared = declared_param_keys(name)
    if declared is None:
        from coordinator_core.authz.classification import OpClass, classify

        try:
            if classify(name) is not OpClass.MUTATING:
                return None
        except KeyError:
            return None
    schema = dict(registered) if registered is not None else {"type": "object"}
    properties = dict(schema.get("properties") or {})
    for key in sorted(declared or ()):
        properties.setdefault(key, {})
    schema["properties"] = properties
    schema["additionalProperties"] = False
    return schema


# "ticket" marks the launcher's own hooks.foreign_hook request.
_HOST_EVENT_KEYS = frozenset({"payload", "hook_event_name", "session_id", "tool_name", "tool_input", "ticket"})


def _is_host_hook_event(name: str, params: dict) -> bool:
    """True for a hooks.* call carrying a host event, wrapped or bare.

    invariant: such a call is never refused for its keys. An older launcher sends the event
    bare or adds keys of its own, and a refusal there means the guard did not run.
    """
    return name.startswith("hooks.") and not _HOST_EVENT_KEYS.isdisjoint(params)


def undeclared_param_keys(name: str, params: dict) -> list:
    """Return the sorted *params* keys that op *name* does not accept.

    Empty when accepted_params_schema(name) is None, or for a host hook event. Keys starting with ``_``
    (envelope fields such as ``_origin_worktree``) are never reported.
    """
    sent = [k for k in params if isinstance(k, str) and not k.startswith("_")]
    if not sent or _is_host_hook_event(name, params):
        return []
    schema = accepted_params_schema(name)
    if schema is None:
        return []
    return sorted(k for k in sent if k not in schema["properties"])


def get_op_handler(name: str, msg: Any = None) -> Optional[Callable]:
    """Return the registered handler callable for *name*, or None if not registered.

    Callers that need to invoke a fleet op by its public key string (e.g.
    ``"fleet.archive_completed_plans"``) can call this directly — a registry MISS
    triggers the same lazy-import + eager-fallback resolution as the IPC dispatch
    path (`_lazy_import_and_lookup`) before returning None, so it works correctly
    without the caller having to pre-import the op's owning module itself (lazy
    registration is now unconditional — see coordinator_core/ops/__init__.py).
    Returns None only when the op is genuinely unregistered — callers should
    treat None as a not-found condition.

    **TWO refusal shapes, and None is only one of them.** A SUSPENDED or KILLED
    op does not return None: it raises ``op_budget_suspension.OpSuspendedError``
    from the roster check below. The return annotation says ``Optional[Callable]``
    and cannot say otherwise, so this paragraph is the only place the second
    shape is written down. A caller that guards ``if handler is None`` and stops
    there does not refuse a killed op — it crashes on one.

    Handle BOTH, and route them to the SAME answer:

        try:
            handler = get_op_handler(key)
        except OpSuspendedError:
            handler = None          # or the caller's own fail-closed branch
        if handler is None:
            ...                     # the not-found path, unchanged

    Folding the raise into the existing not-found branch is deliberate, not
    laziness: a killed op should reach the fail-closed answer the unregistered
    case already produced, never a second divergent path a caller has to reason
    about separately.

    Why this paragraph exists (2026-08-27): the kill sweep ``d20d56893`` added the
    raise and left this docstring describing None as the only outcome. Thirteen
    non-test call sites implement the contract it taught, all guarding ``is None``
    with no ``try``; one of them raised out of ``post_commit_stamp_and_ship``
    AFTER the ceremony commit had already landed, which is the worst available
    shape — an operator distrusting a commit that actually succeeded. Fixing call
    sites while leaving this text in place would reproduce the defect in the next
    caller written against it.

    2026-07-25 break-class fix: this used to be a bare `_REGISTRY.get(name)`, which
    returned None for any sibling op not yet imported under lazy ops — breaking
    every caller that resolves a sibling op by key (e.g. `cutover.advance`
    resolving `cutover.gate`) whenever it ran as anything other than the directly
    dispatched op. See
    cross-repo/inbox/2026-07-25-coordinator-content-repo-em-cutover-advance-cannot-resolve-gate-op.md.

    Added to allow fleet-op callers to resolve handlers
    via the public op key rather than accessing the op module's private handler
    function name directly.
    """
    if op_budget_suspension.is_suspended(name):
        raise op_budget_suspension.OpSuspendedError(
            op_budget_suspension.refusal_message(name)
        )
    handler = _REGISTRY.get(name)
    if handler is None:
        handler = _lazy_import_and_lookup(name, msg)
    return handler


def register_op(
    name: str,
    handler: Optional[Callable] = None,
    params_schema: Optional[dict] = None,
) -> Callable:
    """Register a JSON-RPC method handler in the op-registry.

    Supports two calling forms:

    Parametrized decorator (preferred — used by op modules):
        @register_op("ping")
        async def _ping(params: dict, repo_root: Optional[Path] = None) -> dict: ...

    Direct call (for programmatic registration):
        register_op("ping", _ping)

    Handler signature: (params: dict, repo_root: Optional[Path]) -> Any
        params:     the "params" field from the JSON-RPC request (dict; empty dict if absent).
        repo_root:  the per-request resolved repo root (Path or None).  Derived from the
                    _origin_worktree envelope field (C1b-ii seam).  None for "none"-keyed
                    ops (ping, advisory hooks). Non-None (common_dir) for emit ops
                    (goal.append) — per-repo emission
                    (reclassified from "central" 2026-07-07).
        return:     serialised as the "result" field of the JSON-RPC response.

    Handlers may be async (preferred) or sync.  Async handlers run on the event loop
    and are wrapped with asyncio.wait_for for per-request timeout (AC-3).  Sync handlers
    are offloaded to asyncio.to_thread (thread-pool executor) so the event loop stays
    live for other partitions while sync work runs — do NOT add blocking I/O to async
    handlers without wrapping it in asyncio.to_thread at the call site (AC-3 Gap-3).

    ``params_schema`` (optional JSON-Schema dict) is op-contract metadata. Dispatch
    refuses an undeclared param key with INVALID_PARAMS before the handler runs,
    for every strict schema and every mutating op (see accepted_params_schema). A
    mutating op without a strict schema declares its keys in
    ``contract/op_params``. ``x-unknown-param-hint`` is appended to the refusal.
    """
    def _decorator(fn: Callable) -> Callable:
        _REGISTRY[name] = fn
        if params_schema is not None:
            _PARAMS_SCHEMA[name] = params_schema
        else:
            _PARAMS_SCHEMA.pop(name, None)
        _log().debug("coordinator_core.ipc: registered op %r", name)
        return fn

    if handler is not None:
        return _decorator(handler)
    return _decorator


def _record_registry_fallback(
    method: str, stage: str, mapped: bool, cwd: Optional[str] = None
) -> None:
    """Count one escalation past the targeted-import fast path — never raise.

    Deliberately swallowing: an op must not fail to resolve because its
    telemetry could not be written (registry_fallback_counter's
    CANNOT-BREAK-DISPATCH CONTRACT). Imports are function-local and the write
    is unconditional-cost only on a path already paying for a 233-module
    sweep, so this adds nothing measurable to the fast path it is absent from.

    `cwd` is threaded through from whatever repo root the caller already has
    in hand (e.g. the JSON-RPC envelope's `_caller_cwd` field) — never
    re-resolved here, since `record_registry_fallback`'s own `cwd=None`
    default falls straight through `resolve_git_root_cheap(None)`'s first
    guard and skips the write entirely (no exception, no signal it happened).
    """
    try:
        from coordinator_core import registry_fallback_counter as _fbc
        from coordinator_core.ops.session_context import resolve_current_session_id

        _fbc.record_registry_fallback(
            method, stage, resolve_current_session_id() or "", mapped=mapped, cwd=cwd
        )
    except Exception:  # noqa: BLE001 -- see docstring; telemetry never breaks dispatch
        pass


def _lazy_import_and_lookup(method: str, msg: Any = None) -> Optional[Callable]:
    """Import the owning module for *method* on a registry MISS, then re-check.

    Lazy op registration (F6 / agent-klabauter-windows-portability § C4): imports fire each
    op module's register_op(...) side-effect. This targets ONLY the missing op's
    module instead of the whole coordinator_core.ops package (~55 modules).

    Resolution order:
      1. OP_MODULE_MAP[method] — if present, import that module and re-check the
         registry. Handles the common case in one targeted import.
      2. HOOKS-SCOPED FALLBACK — if *method* is a `hooks.*` op and step 1
         didn't register it, force coordinator_core.hooks's own full-load
         routine (`coordinator_core.hooks._eager_import_all()`) and re-check.
         Every `hooks.*` key in OP_MODULE_MAP maps to its owning
         coordinator_core.hooks.<module>, so step 1 serves it; a miss there
         means the map drifted (and is recorded as a registry-fallback event).
         This stage is ordered AHEAD of step 3 so a drifted hooks.* key is
         served by importing only the coordinator_core.hooks package rather
         than escalating to all ~160 op modules.
      3. MISS — an unmapped op, or a map entry that did not register it, is
         counted as a registry-fallback event and answered None. It never runs
         coordinator_core.ops._eager_import_all() on the request thread; the
         map-covers-every-op pin is test_registry_miss_never_eager_imports_on_request.

    Returns:
        The registered handler callable if found after import, else None.
    """
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    module_path = OP_MODULE_MAP.get(method)
    if module_path is not None:
        try:
            importlib.import_module(module_path)
        except ImportError as exc:
            # Recorded so the METHOD_NOT_FOUND branch surfaces the real import
            # failure; the whole-package import that used to record it is gone.
            from coordinator_core.ops import _POISONED_MODULES

            _POISONED_MODULES[module_path] = exc
            _log().debug(
                "coordinator_core.ipc: lazy import of %r for op %r failed: %s",
                module_path, method, exc,
            )
        else:
            handler = _REGISTRY.get(method)
            if handler is not None:
                return handler
            _log().debug(
                "coordinator_core.ipc: lazy import of %r did not register op %r "
                "(stale OP_MODULE_MAP entry?)",
                module_path, method,
            )

    # HOOKS-SCOPED FALLBACK (drift path): a hooks.* miss escalates to the hooks
    # package's own full-load routine BEFORE the not-found miss below,
    # so it never pays for a 562-module ops import to serve one hook.
    if method.startswith("hooks."):
        from coordinator_core.hooks import _eager_import_all as _hooks_eager_import_all

        # Reaching here means step 1 missed: every hooks.* key maps to its
        # owning module, so this is map drift — count it.
        _caller_cwd = resolve_caller_cwd(msg) if isinstance(msg, dict) else None
        _record_registry_fallback(
            method,
            "hooks-scoped",
            mapped=module_path is not None,
            cwd=str(_caller_cwd) if _caller_cwd is not None else None,
        )
        _hooks_eager_import_all()
        handler = _REGISTRY.get(method)
        if handler is not None:
            return handler
        _log().debug(
            "coordinator_core.ipc: hooks-scoped full import did not register "
            "op %r — answering not-found",
            method,
        )

    # A miss that neither the map nor the hooks package served is answered as
    # not-found: a whole-package import on the request thread stalls every other
    # op behind it (a cold boot read ~560 modules at 0.5-1s each). Map drift is
    # counted here and pinned shut in CI by test_registry_miss_never_eager_imports_on_request.
    _caller_cwd = resolve_caller_cwd(msg) if isinstance(msg, dict) else None
    _record_registry_fallback(
        method,
        "safe-fallback",
        mapped=module_path is not None,
        cwd=str(_caller_cwd) if _caller_cwd is not None else None,
    )
    return None


class _EscapedBaseException(Exception):
    """Carrier for a non-``Exception`` ``BaseException`` raised by an op handler.

    ``asyncio`` treats ``SystemExit`` and ``KeyboardInterrupt`` specially inside a
    Task: ``Task.__step`` re-raises them into the event loop instead of handing them
    to the awaiter, so the ``await`` in ``asyncio.wait_for`` sees a bare
    ``CancelledError`` and the ``except BaseException`` arm at the dispatch site
    never runs. The exception then leaves the process-level dispatch chokepoint and
    terminates the engine, which is exactly what that arm exists to prevent.
    Converting at the handler boundary, before the Task machinery sees it, keeps it
    an ordinary exception the whole way up.
    """

    def __init__(self, wrapped: BaseException):
        super().__init__("%s: %s" % (type(wrapped).__name__, wrapped))
        self.wrapped = wrapped


def _run_handler_absorbing_base(handler, params, repo_root) -> Any:
    """Call a sync op handler, re-raising a bare BaseException as a carrier.

    ``asyncio`` is imported in-function, not at module scope: this module is held
    to a module-count ceiling on the engine's cold-start path
    (``benchmarks/import-budget-manifest.json``), which is also why the dispatch
    site imports it lazily. By the time this runs the dispatcher has already
    imported it, so the statement is a ``sys.modules`` dict lookup.
    """
    import time

    # TRAP: not `import asyncio` -- the inline hook seam (`_INLINE_SYNC_HANDLER`) runs this with no event
    # loop, and importing asyncio there is the ~45ms the seam exists to skip. Nothing can raise its
    # CancelledError in a process that never loaded asyncio.
    _aio = _sys.modules.get("asyncio")
    _cancelled = (_aio.CancelledError,) if _aio is not None else ()
    cpu_start = time.thread_time()
    try:
        return handler(params, repo_root=repo_root)
    except (Exception, *_cancelled):
        raise
    except BaseException as exc:
        raise _EscapedBaseException(exc) from exc
    finally:
        charge_op_cpu_secs(time.thread_time() - cpu_start)
        from coordinator_core import dispatch_abandon

        dispatch_abandon.handler_finished()


def _recycle_on_abandoned_threads(method: str, abandoned_event: Any) -> None:
    """Count an abandoned MUTATING sync handler thread and recycle the warm server at the
    threshold. Warm-served requests only: a cold process has no server to recycle. Never raises."""
    try:
        from coordinator_core.session.core import in_warm_served_request  # noqa: PLC0415 - lazy, import budget

        if not in_warm_served_request():
            return
        from coordinator_core.warm.client import _op_may_mutate  # noqa: PLC0415 - cycle

        if not _op_may_mutate(method):
            return
        from coordinator_core import dispatch_abandon  # noqa: PLC0415

        count = dispatch_abandon.note_abandoned_mutating(abandoned_event)
        if count is None:
            return
        from coordinator_core.warm import hang_restart  # noqa: PLC0415

        if count < hang_restart.ABANDONED_MUTATING_RECYCLE_THRESHOLD:
            return
        import os  # noqa: PLC0415
        import sys  # noqa: PLC0415

        server = sys.modules.get("coordinator_core.warm.server")
        worker_stall_dir = getattr(server, "_WORKER_STALL_DIR", None)
        if worker_stall_dir is not None:
            svc_dir, server_pid = worker_stall_dir.parent, os.getppid()
        else:
            from coordinator_core.warm import breadcrumb  # noqa: PLC0415

            svc_dir, server_pid = breadcrumb.svc_dir(), os.getpid()
        hang_restart.maybe_restart_on_abandoned(count, svc_dir=svc_dir, server_pid=server_pid)
    except Exception:  # noqa: BLE001 -- counting an abandonment must never turn a timeout into a crash
        _log().exception("coordinator_core.ipc: abandoned-thread recycle check failed for op %r", method)


class LateCompletion:
    """Request-scoped capture of a sync handler's real outcome.

    A warm-served mutating op that outlives its budget has already had its
    timeout envelope returned; the handler thread runs on. `complete` runs on
    that thread as it exits, so the outcome survives the closed event loop.
    `sink`, when set, is called exactly once with the late envelope, from whichever
    of `complete` (handler thread) or `mark_timed_out` (event-loop thread) runs
    second, and only if the timeout envelope was already returned.
    """

    def __init__(self, sink=None):
        self._lock = _thread.allocate_lock()
        self._sink = sink
        self._timed_out = False
        self._id = None
        self._done = False
        self._exc: Optional[BaseException] = None
        self._value: Any = None

    def mark_timed_out(self, id_: Any) -> None:
        with self._lock:
            self._timed_out = True
            self._id = id_
            fire = self._done and self._sink is not None
        if fire:
            self._fire()

    def complete(self, value: Any = None, exc: Optional[BaseException] = None) -> None:
        with self._lock:
            self._done = True
            self._value = value
            self._exc = exc
            fire = self._timed_out and self._sink is not None
        if fire:
            self._fire()

    def _fire(self) -> None:
        envelope = self.late_envelope()
        if envelope is None:
            return
        try:
            self._sink(envelope)
        except Exception:  # noqa: BLE001 -- recording never fails the handler thread
            pass

    def late_envelope(self) -> Optional[dict]:
        """The handler's real envelope when it finished after its timeout envelope
        was returned; None while it still runs or when it finished inside budget."""
        with self._lock:
            if not (self._timed_out and self._done):
                return None
            exc, value, id_ = self._exc, self._value, self._id
        if exc is not None:
            if isinstance(exc, _EscapedBaseException):
                exc = exc.wrapped
            return {"jsonrpc": "2.0", "id": id_, "error": _handler_exception_error(exc)}
        if isinstance(value, dict) and _SCOPE_TOUCH_PATHS_KEY in value:
            value = {k: v for k, v in value.items() if k != _SCOPE_TOUCH_PATHS_KEY}
        return {"jsonrpc": "2.0", "id": id_, "result": value}


#: Bound by the warm server around one dispatch; None on every other path.
LATE_COMPLETION: "contextvars.ContextVar[Optional[LateCompletion]]" = contextvars.ContextVar(
    "coordinator_core_late_completion", default=None
)


def _run_handler_recording(late: LateCompletion, handler, params, repo_root):
    try:
        value = _run_handler_absorbing_base(handler, params, repo_root)
    except BaseException as exc:
        late.complete(exc=exc)
        raise
    late.complete(value=value)
    return value


async def _await_handler_absorbing_base(awaitable):
    """Await an async op handler, re-raising a bare BaseException as a carrier."""
    import asyncio

    try:
        return await awaitable
    except (Exception, asyncio.CancelledError):
        raise
    except BaseException as exc:
        raise _EscapedBaseException(exc) from exc


def _handler_exception_error(exc: BaseException) -> dict:
    """Build the JSON-RPC error object for an exception that escaped an op handler.

    Selects STRUCTURAL_PIN_ERROR (preserving the exception's own message, which already
    states the remediation — see ContractPinError) when ``exc`` carries the
    ``structurally_wedged`` duck-type marker; selects ENTRYPOINT_NOT_WARM_LOADABLE_ERROR
    (preserving the message, length-bounded — see that constant's docstring) when ``exc``
    carries the ``entrypoint_not_warm_loadable`` marker, which the native door reads as
    provably-undispatched and answers by running the named CLI cold; selects INVALID_PARAMS
    (preserving the
    exception's own message, length-bounded — see CallerFacingValidationError) when ``exc``
    carries the ``caller_facing_validation`` duck-type marker; otherwise falls back to the
    generic INTERNAL_ERROR shape, which now carries both the exception class name and its
    own ``str(exc)`` text — mirroring the STRUCTURAL_PIN_ERROR shape above — rather than
    discarding the message text as the prior class-name-only reduction did.
    """
    if getattr(exc, "structurally_wedged", False):
        return {"code": STRUCTURAL_PIN_ERROR, "message": f"{type(exc).__name__}: {exc}"}
    if getattr(exc, "entrypoint_not_warm_loadable", False):
        message = str(exc)
        if len(message) > _CALLER_FACING_MESSAGE_MAX_LEN:
            message = message[:_CALLER_FACING_MESSAGE_MAX_LEN] + "...(truncated)"
        return {"code": ENTRYPOINT_NOT_WARM_LOADABLE_ERROR, "message": message}
    if getattr(exc, "caller_facing_validation", False):
        message = str(exc)
        if len(message) > _CALLER_FACING_MESSAGE_MAX_LEN:
            message = message[:_CALLER_FACING_MESSAGE_MAX_LEN] + "...(truncated)"
        return {"code": INVALID_PARAMS, "message": message}
    return {"code": INTERNAL_ERROR, "message": f"Internal error: {type(exc).__name__}: {exc}"}


async def _dispatch_message_impl(msg: dict) -> dict:
    """Validate a pre-parsed JSON-RPC 2.0 message dict and invoke the registered handler.

    Purpose: shared core for the dispatch pipeline — takes an ALREADY-PARSED dict
    (step 1, JSON parsing, is handled by the caller) and performs steps 2-7, returning
    a JSON-RPC 2.0 result-or-error dict (NOT bytes).

    Validation precedence (spec-pinned — do NOT reorder):
        jsonrpc version → params type → method string → op suspension →
        registry lookup → handler invoke

    Spec backlink: pln-pcore-03-beachhead-coordinator-core-fecdbb § C1 / C1b

    Returns:
        On success: {"jsonrpc": "2.0", "id": id_, "result": <handler return value>}
        On error:   {"jsonrpc": "2.0", "id": id_, "error": {"code": <int>, "message": <str>}}
    """
    id_ = msg.get("id")

    # Step 2: Validate jsonrpc version field (JSON-RPC 2.0 §4).
    jsonrpc = msg.get("jsonrpc")
    if jsonrpc != "2.0":
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": INVALID_REQUEST,
                "message": f"Invalid Request: 'jsonrpc' must be '2.0', got {jsonrpc!r}",
            },
        }

    method = msg.get("method")

    # Step 3: Validate params type (JSON-RPC 2.0 §4: params MUST be Object when present).
    # Array (positional) params are not supported — reject with -32602.
    params_raw = msg.get("params")
    if params_raw is None:
        params = {}
    elif isinstance(params_raw, dict):
        params = params_raw
    else:
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": INVALID_PARAMS,
                "message": (
                    f"Invalid params: named params (Object) required; "
                    f"got {type(params_raw).__name__}"
                ),
            },
        }

    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": INVALID_REQUEST,
                "message": "Invalid Request: 'method' must be a non-empty string",
            },
        }

    # Step 4b: Refuse a SUSPENDED op (PM ruling 2026-08-21 — over 2s max is off).
    #
    # Positioned deliberately BEFORE the registry lookup below, not after: the lookup
    # lazily imports the op's owning module, and for a suspended op that import buys
    # nothing — the call is going to be refused either way. Refusing here makes a
    # breach cost one dict lookup instead of a module import on a box running ~50
    # concurrent sessions.
    #
    # Consequence, stated rather than discovered: this fires for EVERY caller,
    # including the CLIs and hooks that wrap these ops. That is the ruling's intent —
    # the op stops firing, and the failure is what surfaces who actually needed it.
    if op_budget_suspension.is_suspended(method):
        _log().debug("coordinator_core.ipc: refusing suspended op %r", method)
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": OP_SUSPENDED_ERROR,
                "message": op_budget_suspension.refusal_message(method),
            },
        }

    # Step 5: Look up handler (AC12: unknown method → -32601)
    #
    # Lazy op registration (F6 / agent-klabauter-windows-portability § C4): the op-registry
    # is populated by each op module's register_op(...) side-effect at IMPORT time.
    # Rather than eagerly importing all ~55 op modules at process startup (Windows
    # cold-compile tax, no __pycache__ warm-up), a registry MISS here triggers a
    # targeted import of ONLY the missing op's owning module (via OP_MODULE_MAP),
    # then retries the lookup once. If the map has no entry for this op, or the
    # targeted import still didn't register it (map drift), fall back to importing
    # the whole coordinator_core.ops package — today's eager behavior — and retry
    # once more. This makes the map a pure performance optimization: a stale or
    # incomplete map degrades to today's correctness, never to a broken dispatch.
    handler = get_op_handler(method, msg)
    if handler is None:
        # 2026-07-21 break-class fix: a registry MISS that survives both the
        # targeted lazy import (see
        # _lazy_import_and_lookup) is ambiguous on its face — it could mean
        # "no such op" OR "the op's owning module failed to import". Those
        # are very different failures and must not look the same to a
        # caller. Disambiguate via coordinator_core.ops._POISONED_MODULES
        # (populated by _eager_import_all() and by the targeted import's
        # ImportError): if *method*'s owning module (per OP_MODULE_MAP) is
        # recorded there, surface the REAL import exception instead of a
        # generic "Method not found" — see coordinator_core/ops/__init__.py's
        # module docstring "Negative-spec" for why silently reporting
        # "unknown op" here would be strictly worse than today's collapse.
        from coordinator_core.ops import get_poisoned_modules
        from coordinator_core.ops._registry_map import OP_MODULE_MAP

        owning_module = OP_MODULE_MAP.get(method)
        poisoned = get_poisoned_modules()
        if owning_module is not None and owning_module in poisoned:
            cause = poisoned[owning_module]
            _log().debug(
                "coordinator_core.ipc: method %r not found because its "
                "owning module %r failed to import: %s",
                method, owning_module, cause,
            )
            return {
                "jsonrpc": "2.0",
                "id": id_,
                "error": {
                    "code": INTERNAL_ERROR,
                    "message": (
                        f"Op {method!r} is unavailable: its owning module "
                        f"{owning_module!r} failed to import "
                        f"({type(cause).__name__}: {cause})"
                    ),
                },
            }
        _log().debug("coordinator_core.ipc: method not found: %r", method)
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": METHOD_NOT_FOUND,
                "message": f"Method not found: {method!r}",
            },
        }

    # The lookup above lazily registered the op's schema, so read it only now.
    undeclared = undeclared_param_keys(method, params)
    if undeclared:
        schema = accepted_params_schema(method) or {}
        accepted = sorted(schema.get("properties", ()))
        message = (
            f"undeclared param key(s) {undeclared} for {method}; accepted: {accepted}. "
            "Nothing ran; resend with accepted keys only"
        )
        hint = schema.get("x-unknown-param-hint")
        if hint:
            message = f"{message}. {hint}"
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {"code": INVALID_PARAMS, "message": message},
        }

    request_repo = resolve_request_repo(msg)

    try:
        op_repo_key = resolve_op_repo_key_with_file_path_fallback(method, request_repo, params)
    except ValueError as exc:
        # PM ruling (coordinator-content-repo#85 row 8): "a hook never denies because
        # routing/engine context is missing -- it passes with a loud stderr
        # note, never a refusal." Scoped to _NEVER_DENY_ON_MISSING_KEY_OPS
        # NOT every "hooks.*" op: several hook ops (e.g.
        # hooks.track_touched_files) genuinely need the repo key for
        # correctness -- misattributing a touched-file write to the wrong
        # repo is worse than the refusal AC-1c already gives them, and
        # test_dispatch_message.py pins that fail-loud contract for those.
        # This degrade applies only to the Pre/PostToolUse guard-chain
        # composition ops and the Stop guard ops (a non-Claude host payload
        # carries no _origin_worktree), where `repo_root` is
        # used only to scope the composed guard chain, not to attribute a
        # write.
        if method in _NEVER_DENY_ON_MISSING_KEY_OPS:
            _sys.stderr.write(
                f"coordinator_core.ipc: routing key unresolvable for {method!r} "
                f"({exc}); degrading to repo_root=None per hook-never-denies ruling\n"
            )
            op_repo_key = None
        else:
            _log().debug("coordinator_core.ipc: routing key error for %r: %s", method, exc)
            return {
                "jsonrpc": "2.0",
                "id": id_,
                "error": {
                    "code": INVALID_PARAMS,
                    "message": (
                        foreign_platform_path_refusal(str(msg.get(_ORIGIN_WORKTREE_FIELD) or ""))
                        or f"Missing required routing key: {exc}"
                    ),
                },
            }

    # Step 6: Invoke handler — pass (params, repo_root=op_repo_key) so handlers receive the
    # canonical per-request repo key (git_common_dir or show-toplevel per AC-1b table).
    # For central/"none"-scoped ops op_repo_key is None.
    #
    # C3 / AC-3 fault containment:
    #   - asyncio.wait_for provides a per-request timeout (DISPATCH_TIMEOUT_SECS) that
    #     bounds the poison-request class for BOTH async and sync handlers.
    #   - Async handlers: wait_for can cancel the coroutine if it yields (e.g. awaits I/O).
    #     Blocking I/O inside async handlers MUST be wrapped in asyncio.to_thread at the
    #     call site (see AC-3 Gap-3 / async-handler-discipline grep gate).
    #   - Sync handlers: offloaded via asyncio.to_thread so the event loop is not stalled
    #     while sync work runs in a thread-pool executor.  This makes the per-invocation
    #     timeout effective: abandoning the thread future unblocks the caller.
    #   - CancelledError from asyncio shutdown MUST propagate (re-raised, never swallowed).
    #   - BaseException subclasses (SystemExit, KeyboardInterrupt, MemoryError) that escape
    #     an op handler are logged and converted to INTERNAL_ERROR, preventing unexpected
    #     process-level side-effects from propagating to the caller.
    #
    # inspect.iscoroutinefunction preferred over
    # asyncio.iscoroutinefunction (deprecated Python 3.12+); no behavior change.
    #
    # Spec backlink: pln-coordinator-core-global-multip-9ddcf7 § C3
    #
    # DR-215 command-type retirement: drain/in-flight machinery removed — no concurrent
    # requests in the command-type model (one op per process). _handle_connection and
    # start_server_async removed by C5. is_draining/in_flight_increment/in_flight_decrement
    # no longer called from dispatch_message.
    # Backlink: docs/decisions/DR-215-coordinator-core-command-type-execution-model.md
    _drain_deferred_release(op_repo_key or request_repo)
    op_timeout = _timeout_for(method, msg)
    # DR-276: open a declare-write collection around the handler so an op may use
    # `session.declared_writes.declare_write()` and have it work identically here
    # and on the in-process path (`coordinator_core.cli_entry.run_op_main`). The
    # list object is bound BEFORE `asyncio.to_thread` copies the context — that
    # copy makes a rebind invisible to us, but appends to the same list are not.
    # Setting `result[_SCOPE_TOUCH_PATHS_KEY]` directly remains fully supported;
    # the two are merged below, so an op may use either or both.
    #
    # Deliberate: a declaration made before the handler RAISES or TIMES OUT is
    # dropped, because those branches return an error envelope without reaching
    # the merge. That is this contract's designed direction (under-declaration,
    # never a false claim) and matches the pre-DR-276 behaviour exactly.
    #
    # C11: bound via `ContextVar.set()`'s returned Token, reset in `finally` below
    # (mirroring `session.declared_writes.collecting()`'s own shape, and the
    # Token/reset pattern `contract.apply_base.session_identity()` uses for the
    # same overlapping-dispatch problem). The prior comment here argued nothing
    # leaks because "every dispatch REBINDS the var as its first act" — TRUE
    # serially, FALSE under overlapping requests: two interleaved `to_thread`-
    # offloaded dispatches share the same `ContextVar` slot in the absence of a
    # per-dispatch Token/reset pair, so a later dispatch's bare `set()` can stomp
    # a still-in-flight sibling's list, and unwinding via `reset()` is the only
    # way to hand the slot back to whatever the caller's context held before this
    # dispatch (default `None`, or an outer `collecting()` block) rather than
    # leaving this dispatch's list bound after it returns. The failure direction
    # is a MISATTRIBUTED write claim — exactly the direction the prior comment
    # said could not happen.
    _declared_writes: list = []
    _declared_writes_token = _declared_writes_var.set(_declared_writes)
    # Set on timeout so a handler thread that outlives its budget refuses its
    # irreversible step (`git.commit.commit_paths`) instead of landing late.
    import inspect
    import threading
    import time
    from coordinator_core import dispatch_abandon
    _abandoned = threading.Event()
    _abandoned_token = dispatch_abandon.ACTIVE.set(_abandoned)

    def _abandon(thread: bool = False) -> None:
        """Set the abandon Event and free any ref lock the abandoned handler still holds.

        `thread`: a sync handler thread outlives this abandonment; a mutating one counts toward
        the warm engine's self-recycle."""
        _abandoned.set()
        try:
            from coordinator_core.git import ref_lock

            ref_lock.release_abandoned(_abandoned)
        except Exception:  # noqa: BLE001 -- releasing a lock must never turn a timeout into a crash
            _log().exception("coordinator_core.ipc: ref-lock release failed for op %r", method)
        if thread:
            _recycle_on_abandoned_threads(method, _abandoned)

    # A cold (IN_PROCESS) mutating sync op that outlives the backstop is awaited, not
    # abandoned (see the sync branch), so no deadline binds: remaining() reads None
    # there rather than a 0.0 nothing enforces. The wait itself is bounded by
    # `op_timeout * _COLD_AWAIT_CEILING_FACTOR`; past it the op may still have
    # completed, so the envelope says reconcile before retrying.
    _await_on_breach = False
    if not inspect.iscoroutinefunction(handler):
        _await_on_breach = _cold_mutating_op(method)
    _deadline_token = dispatch_abandon.DEADLINE.set(
        None if _await_on_breach else time.monotonic() + op_timeout
    )
    _op_cpu: list = []
    _op_cpu_token = _op_cpu_secs_var.set(_op_cpu)
    _completed_after_backstop: Optional[dict] = None
    try:
        if _INLINE_SYNC_HANDLER.get() and not inspect.iscoroutinefunction(handler):
            # No loop, no worker thread, no wait_for: `dispatch_from_hook` drives this coroutine by hand.
            # A raised handler error becomes the same envelope the threaded branch returns.
            _INLINE_HANDLER_STARTED.set(True)
            try:
                result = contextvars.copy_context().run(
                    _run_handler_absorbing_base, handler, params, op_repo_key
                )
            except Exception as exc:
                _log().error(
                    "coordinator_core.ipc: op %r raised %s: %s", method, type(exc).__name__, exc,
                    exc_info=True,
                )
                if isinstance(exc, _EscapedBaseException):
                    exc = exc.wrapped
                return {
                    "jsonrpc": "2.0",
                    "id": id_,
                    "error": _handler_exception_error(exc),
                }
        elif inspect.iscoroutinefunction(handler):
            import asyncio

            try:
                result = await asyncio.wait_for(
                    _await_handler_absorbing_base(
                        handler(params, repo_root=op_repo_key)
                    ),
                    timeout=op_timeout,
                )
            except asyncio.TimeoutError:
                _abandon()
                _log().error(
                    "coordinator_core.ipc: op %r timed out after %ss", method, op_timeout
                )
                return _timeout_error_envelope(method, op_timeout, id_)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                _log().error(
                    "coordinator_core.ipc: op %r raised %s: %s", method, type(exc).__name__, exc,
                    exc_info=True,
                )
                if isinstance(exc, _EscapedBaseException):
                    exc = exc.wrapped
                return {
                    "jsonrpc": "2.0",
                    "id": id_,
                    "error": _handler_exception_error(exc),
                }
        else:
            import asyncio

            _late = None if _await_on_breach else LATE_COMPLETION.get()
            _thread_box: list = []
            if _late is None:
                _fut = asyncio.ensure_future(
                    asyncio.to_thread(
                        _note_thread, _thread_box, _run_handler_absorbing_base, handler, params, op_repo_key
                    )
                )
            else:
                _fut = asyncio.ensure_future(
                    asyncio.to_thread(
                        _note_thread, _thread_box, _run_handler_recording, _late, handler, params, op_repo_key
                    )
                )
            _fut.add_done_callback(lambda f: f.cancelled() or f.exception())
            _t0 = time.monotonic()
            _cpu0 = time.process_time()
            try:
                result = await asyncio.wait_for(asyncio.shield(_fut), timeout=op_timeout)
            except asyncio.TimeoutError:
                _log().error(
                    "coordinator_core.ipc: op %r timed out after %ss", method, op_timeout
                )
                if not _await_on_breach:
                    _abandon(thread=True)
                    if _late is not None:
                        _late.mark_timed_out(id_)
                    return _timeout_error_envelope(method, op_timeout, id_)
                _completed_after_backstop = {
                    "case": "completed_after_backstop",
                    "op": method,
                    "backstop_secs": op_timeout,
                }
                _attempts = [_cold_attempt("backstop", _t0, _cpu0, "elapsed")]
                _completed_after_backstop["attempts"] = _attempts
                _t1, _cpu1 = time.monotonic(), time.process_time()
                _ceiling = op_timeout * (
                    1.0 if method in _COLD_FAIL_AT_BACKSTOP_OPS else _COLD_AWAIT_CEILING_FACTOR
                )
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(_fut),
                        timeout=max(_ceiling - (time.monotonic() - _t0), 0.0),
                    )
                except asyncio.TimeoutError:
                    if _fut.done():
                        # The handler itself raised TimeoutError; that is its error, not the ceiling.
                        raise
                    _stuck = _stuck_at(_thread_box)
                    _abandon(thread=True)
                    _attempts.append(_cold_attempt("await_ceiling", _t1, _cpu1, "hung"))
                    _log().error(
                        "coordinator_core.ipc: op %r hung past ceiling %ss; attempts %s; stuck %s",
                        method, _ceiling, _attempts, _stuck,
                    )
                    return _hung_past_ceiling_envelope(
                        method, op_timeout, _ceiling, time.monotonic() - _t0, id_, _attempts, _stuck
                    )
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    _attempts.append(_cold_attempt("await_ceiling", _t1, _cpu1, "raised"))
                    _completed_after_backstop["waited_secs"] = round(time.monotonic() - _t0, 3)
                    _log().error(
                        "coordinator_core.ipc: op %r raised %s: %s", method, type(exc).__name__, exc,
                        exc_info=True,
                    )
                    if isinstance(exc, _EscapedBaseException):
                        exc = exc.wrapped
                    err = _handler_exception_error(exc)
                    err.setdefault("data", {})["diagnosis"] = _completed_after_backstop
                    return {"jsonrpc": "2.0", "id": id_, "error": err}
                _attempts.append(_cold_attempt("await_ceiling", _t1, _cpu1, "completed"))
                _completed_after_backstop["waited_secs"] = round(time.monotonic() - _t0, 3)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                _log().error(
                    "coordinator_core.ipc: op %r raised %s: %s", method, type(exc).__name__, exc,
                    exc_info=True,
                )
                if isinstance(exc, _EscapedBaseException):
                    exc = exc.wrapped
                return {
                    "jsonrpc": "2.0",
                    "id": id_,
                    "error": _handler_exception_error(exc),
                }
        # _mark_partition_active removed by DR-215 strip (2026-07-06) — no-op call retired.
        #
        # Self-report scope-touch contract (design (b) — see the module-level comment
        # above _SCOPE_TOUCH_PATHS_KEY): strip + record BEFORE the wire envelope is
        # built, on every dispatch path (both the async and sync handler branches
        # above converge into this one `result` var). Fail-open by construction —
        # never raises, never mutates `result`'s shape beyond popping the key.
        #
        # DR-276: fold anything the handler declared via `declare_write()` into the
        # same key, so the two declaration styles converge before the single
        # recorder runs. Order is preserved and duplicates are dropped here.
        if _declared_writes and isinstance(result, dict):
            merged = list(result.get(_SCOPE_TOUCH_PATHS_KEY) or []) + list(_declared_writes)
            deduped = list(dict.fromkeys(merged))
            result[_SCOPE_TOUCH_PATHS_KEY] = deduped
        result = _record_self_reported_touches(result, str(request_repo) if request_repo else None)
        _report_ceremony_overrun(method, sum(_op_cpu), request_repo)
        envelope = {"jsonrpc": "2.0", "id": id_, "result": result}
        if _completed_after_backstop is not None:
            envelope["data"] = {"diagnosis": _completed_after_backstop}
        return envelope
    finally:
        _op_cpu_secs_var.reset(_op_cpu_token)
        _declared_writes_var.reset(_declared_writes_token)
        dispatch_abandon.ACTIVE.reset(_abandoned_token)
        dispatch_abandon.DEADLINE.reset(_deadline_token)


def _cold_mutating_op(method: str) -> bool:
    """True when `method` may mutate AND this process runs ops IN_PROCESS (cold).

    Fail-closed on the mutation test (`warm.client._op_may_mutate`); any import
    failure answers False, which keeps the abandon-and-report path.
    """
    try:
        from coordinator_core.session.core import in_warm_served_request  # noqa: PLC0415 - lazy, import budget
        from coordinator_core.telemetry import op_latency  # noqa: PLC0415 - lazy, import budget

        if in_warm_served_request() or op_latency.execution_route() != op_latency.IN_PROCESS:
            return False
        from coordinator_core.warm.client import _op_may_mutate  # noqa: PLC0415 - cycle

        return bool(_op_may_mutate(method))
    except Exception:  # noqa: BLE001
        return False


_STUCK_FRAME_LIMIT = 8


def _note_thread(box: list, fn: Callable, *args: Any) -> Any:
    """Run `fn(*args)` on the offloaded thread after recording that thread's ident in `box`."""
    import threading  # noqa: PLC0415 - import budget

    box.append(threading.get_ident())
    return fn(*args)


def _stuck_at(box: list) -> dict:
    """Where the abandoned handler thread is now: `{"stuck_at": [{file, line, function}, ...]}` innermost first,
    or `{"stuck_at": None, "stuck_at_unavailable": <reason>}` when the thread is unknown or already gone."""
    import sys  # noqa: PLC0415 - import budget

    if not box:
        return {"stuck_at": None, "stuck_at_unavailable": "handler thread ident was never recorded"}
    frame = sys._current_frames().get(box[0])
    if frame is None:
        return {"stuck_at": None, "stuck_at_unavailable": f"handler thread {box[0]} is no longer running"}
    frames: list = []
    while frame is not None and len(frames) < _STUCK_FRAME_LIMIT:
        frames.append({"file": frame.f_code.co_filename, "line": frame.f_lineno, "function": frame.f_code.co_name})
        frame = frame.f_back
    return {"stuck_at": frames}


def _cold_attempt(phase: str, wall0: float, cpu0: float, outcome: str) -> dict:
    """One cold-await attempt record: process ms (whole-process CPU, thread-inclusive) beside wall ms.

    A wall figure far above process ms is a wait (lock, child, I/O), not compute. No spawn.
    """
    import time  # noqa: PLC0415 - import budget

    return {
        "phase": phase,
        "outcome": outcome,
        "process_ms": round((time.process_time() - cpu0) * 1000.0, 1),
        "wall_ms": round((time.monotonic() - wall0) * 1000.0, 1),
    }


def _hung_past_ceiling_envelope(
    method: str, backstop: float, ceiling: float, waited: float, id_: Any,
    attempts: Optional[list] = None,
    stuck: Optional[dict] = None,
) -> dict:
    """-32004 for a cold mutating op still running at the await ceiling: it may have completed.

    `stuck` (from `_stuck_at`) lands in `diagnosis` as `stuck_at` frames or `stuck_at_unavailable`, and the
    innermost frame is named in the message."""
    try:
        from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE as code  # noqa: PLC0415
    except Exception:  # pragma: no cover - defensive
        code = INTERNAL_ERROR
    idempotent = method in _COLD_FAIL_AT_BACKSTOP_OPS
    stuck = stuck or {"stuck_at": None, "stuck_at_unavailable": "no stack capture was attempted"}
    innermost = (stuck.get("stuck_at") or [None])[0]
    where = (
        f"stuck at {innermost['file']}:{innermost['line']} in {innermost['function']}; "
        if innermost else ""
    )
    return {
        "jsonrpc": "2.0",
        "id": id_,
        "error": {
            "code": code,
            "message": (
                f"cold-run dispatch hung: op {method!r} was still running after "
                f"{round(waited, 3)}s (ceiling {ceiling}s); {where}it may have completed -- "
                + (
                    "re-run the same call once: it reads back the committed state."
                    if idempotent
                    else "reconcile before any retry. Retry is NOT safe."
                )
            ),
            "data": {
                "retry_safe": idempotent,
                "next_action": (
                    f"re-run {method!r} with the same params once"
                    if idempotent
                    else f"reconcile: inspect the state {method!r} writes (run record, sizing) "
                    f"before any refire"
                ),
                "diagnosis": {
                    "case": "hung_past_ceiling",
                    "op": method,
                    "waited_secs": round(waited, 3),
                    "ceiling_secs": ceiling,
                    "backstop_secs": backstop,
                    "attempts": list(attempts or []),
                    **stuck,
                }
            },
        },
    }


def _timeout_error_envelope(
    method: str, op_timeout: float, id_: Any, dispatch_key: Optional[str] = None
) -> dict:
    """The error envelope for a dispatch that exceeded its budget.

    WHY A TIMED-OUT MUTATION IS NOT A FAILURE (F1, 2026-08-27). `asyncio.
    wait_for` cancels the AWAIT, never the THREAD -- this module's own AC-3
    comment above says so. So when a sync handler offloaded via `asyncio.
    to_thread` breaches its budget, the handler keeps running to completion in
    its thread: the commit lands, the handler computes the correct answer, and
    that answer is discarded because nobody is waiting for it any more. The
    caller then sees a bare `INTERNAL_ERROR` reading "op timed out", which is
    indistinguishable from "the op did not run" -- and re-invokes.

    That re-invocation is the actual defect. It has been observed six times on
    `ceremony.scoped_git_commit`, proven by a Commit-Token mismatch between the
    landed commit and the token its own retry searched for, and once it left a
    duplicate empty commit in shared history. See
    `state/bug-backlog/2026-08-26-run-commit-pipeline-reports-failure-af-
    3f84418091fd.yaml`.

    So: for an op that MAY MUTATE, report indeterminacy rather than failure,
    reusing the envelope `warm/client.py` already landed one seam out --
    `WARM_DISPATCH_INDETERMINATE` and `_OP_TIMEOUT_INDETERMINATE_MESSAGE`,
    classified by that module's fail-closed `_op_may_mutate` (an unknown op
    answers True, because one honest error costs less than a mutation executed
    twice). A COMPUTE_ONLY op keeps the plain `INTERNAL_ERROR`: re-running a
    read is free, and nothing is gained by making its caller reconcile.

    Negative-spec:
      - Does NOT stop the abandoned thread. Nothing short of a cancellable
        handler protocol does. A genuinely slow commit still occupies the box
        for its full duration while its caller has moved on. This removes the
        DOUBLE EXECUTION, which is the disease; the misreport was the symptom.
      - Does NOT widen any budget. `CEREMONY_BUDGET_SECS` is a process-time bar
        reported after the handler returns; this envelope fires only at the wall
        backstop (`DISPATCH_TIMEOUT_SECS`), which means the op is HUNG, not slow.
      - Imports `warm.client` LAZILY, inside the function. `warm.client`
        imports this module (`_mutation_deadline_for` reads `_timeout_for`), so
        a module-scope import here is a cycle; this module is also measured
        against an import-budget ceiling and this path runs only on a timeout.
      - An import that fails falls back to the historical `INTERNAL_ERROR`
        rather than inventing a local copy of the constant -- a second copy of
        a shared code is how the two spellings drift apart.
    """
    try:
        from coordinator_core.warm.client import (  # noqa: PLC0415 - see docstring
            WARM_DISPATCH_INDETERMINATE,
            _OP_TIMEOUT_INDETERMINATE_MESSAGE,
            _op_may_mutate,
            _poll_command_for,
            stall_dir_named,
        )
    except Exception:  # pragma: no cover - defensive, see negative-spec
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": INTERNAL_ERROR,
                "message": f"op timed out after {op_timeout}s",
            },
        }

    if _op_may_mutate(method):
        try:
            from coordinator_core.telemetry import op_latency  # noqa: PLC0415 - timeout path only

            warm = op_latency.execution_route() != op_latency.IN_PROCESS
        except Exception:  # noqa: BLE001 -- telemetry is fail-open; default to warm wording
            warm = True
        lead = (
            _OP_TIMEOUT_INDETERMINATE_MESSAGE
            if warm
            else _OP_TIMEOUT_INDETERMINATE_MESSAGE.replace(
                "warm dispatch indeterminate", "cold-run dispatch indeterminate", 1
            ).replace("inside the warm engine", "in this cold (in-process) run", 1)
        )
        stall_dir = stall_dir_named()
        poll = (
            f" Reconcile: {_poll_command_for(dispatch_key)} (finished carries the op's late result)."
            if dispatch_key
            else ""
        )
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "error": {
                "code": WARM_DISPATCH_INDETERMINATE,
                "message": (
                    f"{lead} "
                    f"(op {method!r} ran {'warm' if warm else 'cold'}, timed out after "
                    f"{op_timeout}s and is hung; its thread is "
                    f"abandoned, not stopped -- reconcile before any retry; "
                    f"stall_dir={stall_dir}){poll}"
                ),
                "data": {
                    "retry_safe": False,
                    "stall_dir": stall_dir,
                    "diagnosis": {
                        "case": "no_reply",
                        "op": method,
                        "waited_secs": op_timeout,
                        "stage": "op timed out",
                    }
                },
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": id_,
        "error": {
            "code": INTERNAL_ERROR,
            "message": (
                f"op timed out after {op_timeout}s: the op is hung; its thread is "
                f"abandoned, not stopped"
            ),
        },
    }


async def dispatch_message(
    msg: dict, *, caller: Optional[str] = None, corr_id: Optional[str] = None
) -> dict:
    """Validate + dispatch ``msg``, recording a durable per-op wall-clock sample.

    Thin timing wrapper around ``_dispatch_message_impl`` (which retains this
    function's original name in every doc comment/backlink above and does the
    actual JSON-RPC validation/dispatch work unchanged). This is the SOLE
    process-level dispatch chokepoint every CLI-routed
    (coordinator_core.invoke.__main__) and hook-routed (dispatch_from_hook)
    call passes through — wrapping here captures every invocation exactly
    once, with no risk of double-counting a call that goes through both a
    CLI wrapper and this function.

    Records via coordinator_core.telemetry.op_latency.record_op_latency —
    see that module's own docstring for the sink, concurrency, kill-switch,
    and fail-open guarantees. A telemetry failure here can never fail the
    op: the record call is unconditionally wrapped to swallow every
    exception, and this wrapper itself never raises anything the impl
    function did not already raise (asyncio.CancelledError re-raises through
    unchanged — recording best-effort completes first via `finally`).

    Also appends a "started" row (op_latency.record_op_started) BEFORE
    `_dispatch_message_impl` is awaited, wrapped in the same unconditional
    swallow-everything contract. A process killed after that point (e.g. a
    caller-side `subprocess.run(timeout=)` in cc_invoke, which kills the
    child before this `finally` block ever runs) still leaves the started
    row on disk — the vanished-invocation case op_latency's module docstring
    now documents. The started and completion rows share a `corr_id` minted
    once at entry via `op_latency.new_correlation_id()`.

    ``caller`` (C15, 2026-08-25-reconcile-open-comes-back-under-the-bar):
    the invoking module/entry point, DECLARED by the caller rather than
    recovered by a best-effort stack walk. This function is the SOLE
    process-level dispatch chokepoint (above), so it is the one seam every
    entry point already passes through — threading the identity through this
    parameter makes attribution 100% by construction: every one of this
    function's own call sites now passes an explicit, hand-written string
    naming itself (see each call site's own comment). A caller that omits
    ``caller`` falls back to `op_latency.caller_module()`'s best-effort frame
    walk, kept ONLY for a caller that cannot declare itself — as of C15 every
    known call site declares, so the walk is dead code on the measured
    population, not a silent 95%-style out. `caller_module()` itself is
    unchanged: still honest, still returns `None` rather than guessing.

    outcome classification (measurement only — see module's own
    DISPATCH_TIMEOUT_SECS negative-spec above for what "timeout" does and
    does NOT mean):
        "timeout" — the impl's own per-invocation asyncio.wait_for fired
                    (detected via the error message's "op timed out after"
                    prefix — that string is authored a few lines above in
                    this same module, not translated/localized, so matching
                    it here is stable). Means the CALLER gave up; the
                    handler thread may still be running to completion.
        "error"   — any other JSON-RPC error response, or an exception that
                    escapes the impl call entirely.
        "ok"      — a success response (no "error" key).

    Spec backlink: state/handoffs/2026-08-08-engine-fails-the-load-norm.md
                   docs/wiki/machine-load-norm.md

    ``corr_id`` (2026-08-25-a-process-time-row-cannot-be-joined-to-its-own):
    a wrapping call site (dispatch_from_hook, dispatch_ops_from_hook) that
    mints its own `corr_id` before calling here MAY hand it in, so its own
    `record_op_process_time` row shares the SAME `corr_id` as the
    started/complete rows this function records -- the join the process-time
    row exists to support. Omitted (the default, and every pre-existing
    call site), this function mints its own via `new_correlation_id()`
    exactly as before -- purely additive, never a behavior change for an
    unmigrated caller.

    STAMP GATE (checked FIRST, before anything else in this function): a
    refused dispatch never ran, so it gets no `record_op_started`/
    `record_op_latency` row -- those measure real invocations, and a
    refusal is not one. See `_is_dispatch_engine_stamped`'s own docstring
    for what this enforces and `allow_unstamped_dispatch` for the two
    sanctioned ways past it.

    THE GATE IS ARMED (`_STAMP_GATE_ARMED = True`) -- it refuses for real.
    Read that flag's own comment for the ruling it enforces and for which
    caller families resolve stamped vs unstamped on this box.
    """
    if _STAMP_GATE_ARMED and not _unstamped_dispatch_allowed and not _is_dispatch_engine_stamped():
        request_id = msg.get("id") if isinstance(msg, dict) else None
        return _unstamped_dispatch_refusal(request_id)

    import time as _time

    method = msg.get("method") if isinstance(msg, dict) else None
    request_repo = resolve_request_repo(msg) if isinstance(msg, dict) else None
    # C7 fallback: a "none"-scoped op never carries _origin_worktree (see
    # WORKTREE_SCOPED_OPS gating in invoke.__main__.main), so request_repo is
    # routinely None for it even on a live client. Prefer the caller's
    # stamped process cwd over letting op_latency._write_entry fall back to
    # THIS process's own cwd — which, warm-served, is the server's, not the
    # caller's.
    telemetry_repo_root = request_repo
    if telemetry_repo_root is None and isinstance(msg, dict):
        telemetry_repo_root = resolve_caller_cwd(msg)

    t_start = _time.time()
    perf_start = _time.perf_counter()
    # The brightline's own unit, taken at the same seam as the wall-clock pair
    # above so process-time coverage equals `started` coverage by construction
    # rather than by remembering to wire up each new entry point
    # (MEASUREMENT_SCOPE_PER_OP_HANDLER's comment has the population this fixed).
    process_start = _time.process_time()
    thread_start = _time.thread_time()
    spawn_start = _spawn_count_or_none()
    _ancestors = _ANCESTOR_RECORDS.get()
    _record = _enter_dispatch(_ancestors)
    _ancestor_token = _ANCESTOR_RECORDS.set(_ancestors + (_record,))
    _nested_parent = _NESTED_DISPATCH_CPU_MS.get()
    _nested_token = _NESTED_DISPATCH_CPU_MS.set([])
    outcome = "ok"

    sid = None
    if caller is None:
        try:
            from coordinator_core.telemetry.op_latency import caller_module

            caller = caller_module()
        except Exception:
            caller = None
    # The JSON-RPC `error.code` off the response, so the `outcome == "error"`
    # population on disk is READABLE without probing a live registry. See
    # `record_op_latency`'s own `error_code` note for the incident.
    error_code = None
    error_kind = None
    try:
        from coordinator_core.telemetry.op_latency import (
            new_correlation_id,
            record_op_started,
        )
        from coordinator_core.session.core import (
            carried_session_id,
            in_warm_served_request,
            resolve_session_id,
        )

        if corr_id is None:
            corr_id = new_correlation_id()
        sid = resolve_session_id() or None
        if carried_session_id():
            sid_source = "carried"
        elif in_warm_served_request():
            sid_source = "spawner-env"
        else:
            sid_source = "env"
        record_op_started(
            op=method if isinstance(method, str) else "<unknown>",
            t_start=t_start,
            corr_id=corr_id,
            repo_root=telemetry_repo_root,
            sid=sid,
            caller=caller,
            sid_source=sid_source,
        )
    except Exception:
        _log().debug(
            "coordinator_core.ipc: op-started recording failed for %r", method,
            exc_info=True,
        )

    _corr_token = _corr_id_var.set(corr_id)
    _op_token = _dispatch_op_var.set(method if isinstance(method, str) else None)
    # Bound BEFORE the handler's to_thread hop (op_row_fields' trap): only mutation of
    # this dict crosses back from the handler's context copy.
    _op_row_fields = None
    _row_fields_token = None
    try:
        from coordinator_core.telemetry import op_row_fields as _op_row_fields

        _row_fields_token = _op_row_fields.begin()
    except Exception:
        _op_row_fields = None
    try:
        response = await _dispatch_message_impl(msg)
        error = response.get("error") if isinstance(response, dict) else None
        if error is not None:
            message = error.get("message", "") if isinstance(error, dict) else ""
            code = error.get("code") if isinstance(error, dict) else None
            error_code = code if isinstance(code, int) else None
            error_kind = message if isinstance(message, str) else None
            outcome = "timeout" if isinstance(message, str) and message.startswith("op timed out after") else "error"
        return response
    except BaseException as exc:
        # An exception that escapes dispatch is not converted to a JSON-RPC
        # error response, so `error_code` stays None and the row on disk used
        # to carry no identity at all -- the single largest un-diagnosable
        # failure population on the box entered it through here.
        outcome = "error"
        error_kind = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _corr_id_var.reset(_corr_token)
        _dispatch_op_var.reset(_op_token)
        try:
            _row_fields = _op_row_fields.drain(_row_fields_token) if _op_row_fields is not None else {}
        except Exception:
            _row_fields = {}
        try:
            _sink = PREUSE_ROW_FIELDS_SINK.get()
            if _sink is not None and isinstance(method, str) and method.startswith("hooks.preuse_"):
                for _k in ("slow_phase", "spans"):
                    if _row_fields.get(_k) is not None:
                        _sink[_k] = _row_fields[_k]
        except Exception:
            pass
        elapsed_ms = (_time.perf_counter() - perf_start) * 1000.0
        span_ms = (_time.process_time() - process_start) * 1000.0
        _cpu_ms = (_time.thread_time() - thread_start) * 1000.0
        uncontaminated = _exit_dispatch(_record)
        _ANCESTOR_RECORDS.reset(_ancestor_token)
        try:
            children_ms = sum(_NESTED_DISPATCH_CPU_MS.get() or ())
        except Exception:
            children_ms = 0.0
        finally:
            _NESTED_DISPATCH_CPU_MS.reset(_nested_token)
        own_ms = span_ms - children_ms
        # A negative delta is not always clock noise. Children dispatched
        # CONCURRENTLY each charge their whole span to this frame, and their
        # spans overlap on one process-wide clock, so the sum can legitimately
        # exceed it. Review (slice-a Finding 3): clamping in silence discards
        # that signal. Clamp, and say the figure is no longer this op's own.
        clamped = own_ms < 0.0
        if clamped:
            own_ms = 0.0
        if _nested_parent is not None:
            try:
                _nested_parent.append(span_ms)
            except Exception:
                pass
        _spawn_end = _spawn_count_or_none()
        _spawns = (
            _spawn_end - spawn_start
            if _spawn_end is not None and spawn_start is not None
            else None
        )
        try:
            record_op_process_time(
                op=method if isinstance(method, str) else "<unknown>",
                process_ms=own_ms,
                measurement_scope=(
                    MEASUREMENT_SCOPE_PER_OP_HANDLER
                    if (uncontaminated and not clamped)
                    else MEASUREMENT_SCOPE_PROCESS_WIDE
                ),
                source_path="dispatch_chokepoint",
                t_start=t_start,
                sid=sid,
                corr_id=corr_id,
                caller=caller,
                repo_root=telemetry_repo_root,
                spawns=_spawns,
                extra_fields=_row_fields,
                cpu_ms=_cpu_ms,
            )
        except Exception:
            _log().debug(
                "coordinator_core.ipc: chokepoint process-time recording failed for %r",
                method, exc_info=True,
            )
        try:
            from coordinator_core.telemetry.op_latency import record_op_latency

            record_op_latency(
                op=method if isinstance(method, str) else "<unknown>",
                t_start=t_start,
                elapsed_ms=elapsed_ms,
                outcome=outcome,
                repo_root=telemetry_repo_root,
                sid=sid,
                corr_id=corr_id,
                caller=caller,
                error_code=error_code,
                error_kind=error_kind,
            )
        except Exception:
            _log().debug(
                "coordinator_core.ipc: op-latency recording failed for %r", method,
                exc_info=True,
            )


#: Discriminator values for `record_op_process_time`'s `measurement_scope` field
#: (C9, state/dispatch-briefs/2026-08-21-the-cli-bootstrap-tax-dies-at-the-
#: interpreter-floor/C9.md). `elapsed_ms` (op_latency.record_op_latency) stays
#: wall clock, unchanged unit, unchanged consumers -- see that field's own
#: module docstring. This is a SEPARATE key ("process_ms", row `kind`
#: "process_time") for CPU time, never a redefinition of `elapsed_ms` in place:
#: 187,074 existing wall-clock rows carry no schema version and no
#: discriminator, and `telemetry/cost_census.py` + `telemetry/engine_report.py`
#: (two sites) aggregate them as homogeneous -- silently mixing units under one
#: name is the exact defect this row exists to remove, not reintroduce one
#: level down.
#:
#: PER_OP_PROCESS: `time.process_time()` delta taken entirely inside a single
#: process running exactly one op at a time for the delta's duration --
#: uncontaminated by any peer op. True of the pool-worker path
#: (`warm.server._pool_dispatch_worker`, one `ProcessPoolExecutor` task at a
#: time per worker process, source_path "pool_worker"), the one-shot CLI path
#: (`dispatch_from_hook`, source_path "one_shot_cli"), and the hook-batch path
#: (`dispatch_ops_from_hook`, source_path "hook_batch"). All three writers take
#: `process_start = time.process_time()` AFTER the interpreter has booted and
#: this module has been imported, so this scope does NOT carry interpreter start
#: -- a reader quoting this scope as a cold-start figure holds a number it does not hold
#: (docs/research/spike-verdicts/2026-08-27-seam-process-time-excludes-interpreter-startup.md).
#:
#: PROCESS_WIDE: `time.process_time()` delta taken on an accept-process
#: connection thread (`warm.server._run_dispatch`), where `WORKER_POOL_SIZE`
#: threads share ONE interpreter and ONE `process_time()` clock -- the delta
#: can include CPU spent on OTHER concurrently-dispatched ops on sibling
#: threads during the same wall-clock span, so it is process-wide, not this
#: op's own CPU. Recording it under the same name as PER_OP_PROCESS would be
#: the identical unit-mixing hazard the wall-clock/process-time split exists
#: to stop, one level down -- so the two never share a value under one
#: unlabelled key; `measurement_scope` is the required discriminator.
#: PER_OP_HANDLER: `time.process_time()` delta taken at the `dispatch_message`
#: chokepoint, with the CPU of any NESTED dispatch subtracted out, while this
#: dispatch was the only one in flight in the process. It is this op's own
#: handler CPU and nothing else -- narrower than PER_OP_PROCESS, which also
#: carries envelope parse and response serialization (but, like PER_OP_HANDLER,
#: not interpreter start -- see PER_OP_PROCESS above).
#:
#: Why it exists (the-meter-02 AC-6, 2026-08-27): the other two scopes are
#: recorded at three OUTER entry points (`dispatch_from_hook`,
#: `dispatch_ops_from_hook`, `warm.server` -- `coordinator_core.invoke.__main__`'s
#: cold path records PROCESS_WIDE via `_record_dispatch_process_time`, not
#: PER_OP_PROCESS), so an op reaching `dispatch_message`
#: by any other path -- one op composing another, a module `_main`, an in-process
#: caller -- recorded `started`/`complete` and NO process time at all. Measured
#: 2026-08-27: 17 of 64 observed ops had zero `process_time` rows, among them
#: eight live kill-ledger CANDIDATES (K-018/019/020/029/030/042/043), which is
#: precisely the population the brightline must be able to convict on. Recording
#: at the chokepoint closes that by construction: coverage now equals `started`
#: coverage, because it is the same seam.
#:
#: This NEVER replaces a PER_OP_PROCESS row and never shares its name. A
#: CLI-routed op now writes two process-time rows -- the outer whole-process one
#: and this inner handler one -- which is two honest measurements of different
#: spans, not a double count. A reader that averages them together commits the
#: unit-mixing this discriminator exists to prevent: select ONE scope, state
#: which (`op_census.meter` does, in its Population).
MEASUREMENT_SCOPE_PER_OP_HANDLER = "per_op_handler"
MEASUREMENT_SCOPE_PER_OP_PROCESS = "per_op_process"
MEASUREMENT_SCOPE_PROCESS_WIDE = "process_wide"
#: THREAD_AND_CHILDREN: `time.thread_time()` delta of a sync handler's thread plus the CPU
#: charged through `charge_op_cpu_secs` (`run_git` children, Windows only); excludes
#: sibling ops' CPU. A coroutine handler is not thread-measured.
MEASUREMENT_SCOPE_THREAD_AND_CHILDREN = "thread_and_children"
_MEASUREMENT_SCOPES = frozenset({
    MEASUREMENT_SCOPE_THREAD_AND_CHILDREN,
    MEASUREMENT_SCOPE_PER_OP_HANDLER,
    MEASUREMENT_SCOPE_PER_OP_PROCESS,
    MEASUREMENT_SCOPE_PROCESS_WIDE,
})

_NESTED_DISPATCH_CPU_MS: "contextvars.ContextVar[Optional[List[float]]]" = (
    contextvars.ContextVar("coordinator_core.ipc.nested_dispatch_cpu_ms", default=None)
)

#: Contamination is observed CONTINUOUSLY, not sampled at two instants.
#:
#: The first cut of this compared a global in-flight count against this
#: dispatch's nesting depth at entry and at exit. Review (2026-08-27, slice-a
#: Finding 1) showed that misses a sibling that both starts and finishes
#: strictly INSIDE this dispatch's span: neither sample point sees it, yet its
#: CPU is in this span's `process_time()` delta. The row would then claim
#: `per_op_handler` -- the narrowest, most-trusted scope, the one the brightline
#: is read in -- while carrying another op's CPU. A discriminator that is wrong
#: in the direction of overclaiming precision is worse than no discriminator.
#:
#: So each dispatch owns a record, and an entering dispatch marks every active
#: record that is not one of its own ancestors -- and is marked by them in turn.
#: Contamination is therefore recorded the moment the overlap exists, whenever
#: within the span it happens, rather than inferred from two snapshots.
#:
#: An ancestor is never contamination: a parent awaiting its child burns no CPU
#: during the child's span, and treating it as a sibling would label every
#: composed op PROCESS_WIDE -- pessimising exactly the ops most worth measuring.
#: Ancestry is carried explicitly on `_ANCESTOR_RECORDS` rather than inferred
#: from a count, because a count cannot tell an ancestor from a stranger.


class _DispatchRecord:
    """One in-flight dispatch, and whether a non-ancestor overlapped its span."""

    __slots__ = ("contaminated",)

    def __init__(self) -> None:
        self.contaminated = False


_ACTIVE_DISPATCHES: "List[_DispatchRecord]" = []
_ACTIVE_DISPATCH_LOCK = _thread.allocate_lock()

_ANCESTOR_RECORDS: "contextvars.ContextVar[tuple]" = contextvars.ContextVar(
    "coordinator_core.ipc.ancestor_dispatch_records", default=()
)


def _enter_dispatch(ancestors: tuple) -> "_DispatchRecord":
    """Register a dispatch as in flight, cross-marking it against every active
    non-ancestor. The list is short (in-flight dispatches, not history), so the
    scan is a handful of identity comparisons under a lock already held for a
    list append."""
    rec = _DispatchRecord()
    with _ACTIVE_DISPATCH_LOCK:
        for other in _ACTIVE_DISPATCHES:
            if not any(other is a for a in ancestors):
                other.contaminated = True
                rec.contaminated = True
        _ACTIVE_DISPATCHES.append(rec)
    return rec


def _exit_dispatch(rec: "_DispatchRecord") -> bool:
    """Deregister a dispatch. True if no non-ancestor ever overlapped its span."""
    with _ACTIVE_DISPATCH_LOCK:
        for i, other in enumerate(_ACTIVE_DISPATCHES):
            if other is rec:
                del _ACTIVE_DISPATCHES[i]
                break
        return not rec.contaminated


def _drain_deferred_release(repo) -> None:
    """Release this session's deferred post-commit claims before the next op body.

    One directory listing when nothing is pending. Skipped while a land deadline is
    bound (a commit op's own budget); failures are swallowed to debug."""
    try:
        if not repo:
            return
        from coordinator_core.ops.dispatch_emit import land_deadline

        if land_deadline._DEADLINE.get() is not None:
            return
        sid = _telemetry_sid()
        if not sid:
            return
        from coordinator_core.session import deferred_release

        if deferred_release.has_pending(sid, str(repo)):
            deferred_release.drain(sid, str(repo))
    except Exception:
        _log().debug("coordinator_core.ipc: deferred release drain failed", exc_info=True)


def _telemetry_sid() -> Optional[str]:
    """Session id for a process-time row, or None.

    Every `process_time`-kind row in the sink carried `sid: null` until
    2026-08-25 -- 2,108 of 2,108 for `hooks.track_touched_files` alone -- because
    the four `record_op_process_time` call sites never passed one, while the
    wall-clock `started`/`complete` rows beside them did. A CPU sample that
    cannot be joined to a session cannot be ranked within one, so the sink could
    not answer "what does fire #1 of a session cost" in process time at all, and
    an audit needing that had to fall back to wall clock.

    `resolve_session_id` is a ContextVar read plus up to three env reads with no
    I/O and no spawn, so this is free on the hot path. Never raises: a telemetry
    row with a null sid is strictly better than a broken dispatch.
    """
    try:
        from coordinator_core.session.core import resolve_session_id

        return resolve_session_id() or None
    except Exception:
        return None


def _spawn_count_or_none() -> Optional[int]:
    """Process-local spawn count, or ``None`` if the counter is unavailable.

    Function-local AND `try/except`-wrapped, like this module's two other
    `coordinator_core.telemetry` imports and for the same reason: `ipc.py` carries
    a documented negative spec that telemetry never appears in its top-level
    import closure (pinned by
    `coordinator/tests/test_publish_payload_import_closure.py::test_ipc_telemetry_negative_spec_holds_under_new_discriminator`),
    because the publish payload must not drag telemetry into every consumer.

    Returns ``None`` rather than ``0`` on failure. Zero is the substantive claim
    that an op spawned nothing; absence is "not counted here". Collapsing the two
    is how an unmeasured op comes to read as a cheap one.
    """
    try:
        from coordinator_core.telemetry.spawn_counter import spawn_count

        return spawn_count()
    except Exception:
        return None


def _spawn_delta(start: Optional[int], end: Optional[int]) -> Optional[int]:
    """Spawns between two readings, or ``None`` if either end is unavailable.

    Returns a plain ``int``, trusting -- without re-asserting -- that
    `spawn_counter`'s own negative spec holds ("not reset between ops,
    ever"). If that global were ever reset mid-measurement this could return
    a negative delta; not a bug given that contract holds today, but this
    function depends on it rather than defending against its violation.
    """
    if start is None or end is None:
        return None
    return end - start


def record_op_process_time(
    *,
    op: str,
    process_ms: float,
    measurement_scope: str,
    source_path: str,
    t_start: float,
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    corr_id: Optional[str] = None,
    spawns: Optional[int] = None,
    caller: Optional[str] = None,
    extra_fields: Optional[dict] = None,
    cpu_ms: Optional[float] = None,
) -> None:
    """Append one durable process-time sample, alongside (never replacing) the
    wall-clock `elapsed_ms` row `dispatch_message` already records.

    `cpu_ms` is the dispatching thread's `time.thread_time()` delta in ms
    (0.1 rounding), recorded beside `process_ms` and omitted when None; it
    excludes every sibling thread's CPU, which `process_ms` can include.

    Reuses `coordinator_core.telemetry.op_latency._write_entry` -- the
    module's own single append discipline (kill switch, route stamping,
    repo-key resolution, one atomic `atomic_append.append_line` call, never
    raises) -- rather than re-deriving any of that here. Writes to the SAME
    sink (`op-latency.jsonl`) under a DISTINCT row `kind`, `"process_time"`,
    so the existing `kind != "complete"` skip already present at both
    `cost_census.py::run_census` and `engine_report.py`'s four aggregation
    sites (verified against source before this function was written, per
    this row's own instruction) excludes these rows from every wall-clock
    percentile automatically -- no consumer edit required, and no existing
    percentile is diluted by a CPU-time sample entering its `elapsed_ms`
    population.

    `measurement_scope` MUST be one of `MEASUREMENT_SCOPE_PER_OP_PROCESS` /
    `MEASUREMENT_SCOPE_PROCESS_WIDE` above -- an unrecognised value is
    coerced to `"unknown"` rather than raising, matching this function's own
    never-breaks-dispatch contract (an invalid label costs one
    lower-confidence row, never a peer's op).

    The row carries NO per-row `clock_resolution_ms`: nothing read it, and
    every non-zero `process_ms` in the sink is a multiple of the tick, so a
    consumer recovers the tick from the population. This function only feeds `process_ms` to
    `op_latency.note_observed_process_ms`, whose process-wide minimum is what
    `op_budget_breaches` reports as its self-assessed clock resolution.

    There is deliberately NO `spawns_counted` companion bool. It was written
    and removed the same day (overengineering review, 2026-08-30): its value
    was `spawns is not None`, evaluated one line above the conditional that
    omits `spawns` on exactly that condition, so it restated key absence in a
    second place with no reader consulting it. `"spawns" in row` is the same
    fact, already true, and cannot fall out of sync with itself.

    Never raises -- same fail-open contract as every other telemetry call on
    this hot path (`record_op_started` / `record_op_latency` above).
    """
    try:
        from coordinator_core.telemetry.op_latency import (
            _write_entry,
            note_observed_process_ms,
        )
        import os as _os

        scope = measurement_scope if measurement_scope in _MEASUREMENT_SCOPES else "unknown"
        entry = {
            "op": op,
            "t_start": t_start,
            "process_ms": process_ms,
            "measurement_scope": scope,
            "source_path": source_path,
            "pid": _os.getpid(),
            "sid": sid,
            "kind": "process_time",
            "corr_id": corr_id,
            "caller": caller,
        }
        if spawns is not None:
            entry["spawns"] = spawns
        if cpu_ms is not None:
            entry["cpu_ms"] = round(cpu_ms, 1)
        if extra_fields and scope == MEASUREMENT_SCOPE_PER_OP_HANDLER:
            for key, value in extra_fields.items():
                entry.setdefault(key, value)
        note_observed_process_ms(process_ms)
        _write_entry(entry, repo_root)
    except Exception:
        _log().debug(
            "coordinator_core.ipc: process-time recording failed for %r", op,
            exc_info=True,
        )


class HookDispatchError(Exception):
    """A JSON-RPC error response surfaced by ``dispatch_from_hook``.

    Attributes:
        code:    the JSON-RPC error code (e.g. METHOD_NOT_FOUND, INTERNAL_ERROR).
        message: the raw JSON-RPC error message (not including the op-name prefix
                 that ``str(exc)`` carries — see the constructor).
    """

    def __init__(self, op_name: str, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{op_name}: {message} (code={code})")


def dispatch_from_hook(
    op_name: str,
    params: dict,
    *,
    origin_worktree: Optional[str] = None,
) -> dict:
    """Build a JSON-RPC 2.0 envelope, dispatch it in-process, and return the op's result.

    The single engine-side home for the post-import dispatch body that seven DoE hook
    shims currently hand-roll identically (build envelope -> asyncio.run(dispatch_message)
    -> unwrap result). DR-118 rules that a DoE-resident hook shim is a pointer only —
    resolve the engine root, hand over the raw payload, translate the verdict into the
    harness channel, and degrade. Transport policy (the envelope shape, the dispatch call,
    error surfacing) is engine-resident, not the shim's to reimplement.

    Spec backlink: cross-repo/archive/2026-07-31-coordinator-content-repo-em-dr116-seam-contents-and-ipc-hook-dispatch.md
                   (DoE's DR-118 — the memo's filename says dr116 because DoE renumbered
                   the ruling at execute time; DR-116 in the DoE tree is an unrelated
                   record, per 2026-07-31-coordinator-content-repo-em-dr116-is-now-dr118-citation-correction.md)

    Args:
        op_name:         the JSON-RPC "method" to dispatch.
        params:          the JSON-RPC "params" dict.
        origin_worktree: stamped into the envelope's "_origin_worktree" field ONLY when
                          it is a non-empty string. A None or empty-string value is
                          OMITTED from the envelope entirely rather than carried as ""  —
                          resolve_request_repo() already treats an empty/absent field
                          identically (``if not raw or not isinstance(raw, str): return
                          None``), so this omission is behavior-preserving, not a change
                          in effective resolution.

    Returns:
        The handler's JSON-RPC "result" value. If the response carries no "result" key
        (defensive — should not happen for a success response), returns ``{}`` rather
        than raising KeyError.

    Raises:
        HookDispatchError: if the JSON-RPC response carries an "error" object (unknown
            op, handler exception, timeout, etc.) — carries ``.code`` and ``.message``
            attributes from the JSON-RPC error object; the op name is included in the
            exception's string form.

    Negative spec (this function's non-responsibilities — stay with the calling shim):
        - Does NOT catch ImportError. This function lives inside the module that might
          be unimportable in the first place, so it cannot hold the "engine unimportable
          -> exit 0" fail-open guard — that guard remains each shim's own responsibility,
          wrapping its own `import coordinator_core...` line, not a try/except inside here.
        - Does NOT retry, gate on environment, or decide whether/what to speak on failure.
          The harness contract (stderr + exit 2) belongs to the shim exclusively; this
          function only raises or returns — it never touches stderr, sys.exit, or any
          harness-facing surface.
        - Does NOT swallow exceptions from dispatch_message beyond the JSON-RPC error
          envelope dispatch_message itself already converts handler exceptions into
          (STRUCTURAL_PIN_ERROR / INTERNAL_ERROR) — an error response always surfaces as
          HookDispatchError, never as a bare traceback escaping this function un-wrapped.
    """
    import time as _time

    envelope = _hook_envelope(op_name, params, origin_worktree)

    t_start = _time.time()
    process_start = _time.process_time()
    spawn_start = _spawn_count_or_none()
    _caller = "coordinator_core.ipc.dispatch_from_hook"
    from coordinator_core.telemetry.op_latency import new_correlation_id

    _corr_id = new_correlation_id()
    try:
        response = None
        if _sync_handler_registered(op_name, envelope):
            _token = _INLINE_SYNC_HANDLER.set(True)
            _started_token = _INLINE_HANDLER_STARTED.set(False)
            try:
                response = _drive_without_loop(
                    dispatch_message(envelope, caller=_caller, corr_id=_corr_id)
                )
            except _InlineSuspended as exc:
                # A handler that already ran is never re-dispatched (it may have written).
                if _INLINE_HANDLER_STARTED.get():
                    raise HookDispatchError(op_name, INTERNAL_ERROR, str(exc)) from exc
            finally:
                _INLINE_HANDLER_STARTED.reset(_started_token)
                _INLINE_SYNC_HANDLER.reset(_token)
        if response is None:
            from coordinator_core import loop_pool

            response = loop_pool.run(dispatch_message(envelope, caller=_caller, corr_id=_corr_id))
    finally:
        process_ms = (_time.process_time() - process_start) * 1000.0
        request_repo = resolve_request_repo(envelope) or resolve_caller_cwd(envelope)
        record_op_process_time(
            op=op_name,
            process_ms=process_ms,
            measurement_scope=MEASUREMENT_SCOPE_PER_OP_PROCESS,
            source_path="one_shot_cli",
            t_start=t_start,
            repo_root=request_repo,
            sid=_telemetry_sid(),
            corr_id=_corr_id,
            spawns=_spawn_delta(spawn_start, _spawn_count_or_none()),
            caller=_caller,
        )
    return _unwrap_hook_response(op_name, response)


def _hook_envelope(
    op_name: str,
    params: dict,
    origin_worktree: Optional[str],
) -> dict:
    """Build the JSON-RPC 2.0 envelope both hook entry points dispatch.

    Shared by dispatch_from_hook and dispatch_ops_from_hook so the two cannot
    drift on envelope shape or on the omit-empty _origin_worktree rule
    documented in dispatch_from_hook's Args section.

    A hooks.* event sent bare is wrapped under ``payload``, the one key those ops
    declare; ``_``-prefixed transport keys stay at top level.
    """
    if op_name.startswith("hooks.") and isinstance(params, dict) and "payload" not in params:
        transport = {k: v for k, v in params.items() if k.startswith("_")}
        event = {k: v for k, v in params.items() if not k.startswith("_")}
        params = {**transport, "payload": event}
    msg: dict = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": op_name,
        "params": params,
    }
    if origin_worktree:
        msg[_ORIGIN_WORKTREE_FIELD] = origin_worktree
    return msg


def _unwrap_hook_response(op_name: str, response: dict) -> dict:
    """Return the "result" value, or raise HookDispatchError for an error envelope."""
    error = response.get("error")
    if error is not None:
        raise HookDispatchError(
            op_name,
            error.get("code", INTERNAL_ERROR),
            error.get("message", ""),
        )
    return response.get("result", {})


def dispatch_ops_from_hook(
    ops: Sequence[tuple],
    *,
    origin_worktree: Optional[str] = None,
) -> list:
    """Dispatch several ops from one hook, sequentially, under a single event loop.

    The multi-op sibling of dispatch_from_hook, for a hook shim that carries more
    than one independent concern in a single invocation (DoE's
    postuse-advisory-dispatch.py: an advisory dispatch plus a bookkeeping
    dispatch, where a failure in either must not suppress the other).

    Spec backlink: cross-repo/inbox/2026-08-19-coordinator-content-repo-em-widen-the-seam-dispatch-ops-from-hook.md

    Ops run in the order given, each awaited to completion before the next
    starts. Sequential is the contract, not an implementation detail:
    dispatch_message's safety under two in-flight calls in one loop is
    unverified, and concurrent scheduling has already been tried and rejected
    on the DoE side for breaking the nudge-firing tests.

    Args:
        ops:             (op_name, params) pairs, dispatched in sequence.
        origin_worktree: stamped into every envelope under the same omit-empty
                         rule dispatch_from_hook documents.

    Returns:
        One entry per input op, positionally aligned: the handler's "result"
        value on success, or a HookDispatchError instance (RETURNED, not raised)
        on an error envelope. Callers discriminate with isinstance. An empty
        ``ops`` returns [] without opening an event loop.

    Negative spec:
        - Does NOT raise HookDispatchError. Raising would let the first failing
          concern suppress every later one, which is the exact isolation this
          entry point exists to provide.
        - Does NOT catch ImportError, retry, gate on environment, or speak to
          the harness — identical to dispatch_from_hook's negative spec, and for
          the same reason: this code lives inside the module that may itself be
          unimportable, so the fail-open guard stays with the calling shim.
        - Does NOT add a broad except around dispatch_message. Handler
          exceptions and timeouts already arrive as JSON-RPC error envelopes and
          become returned HookDispatchError entries; anything escaping that
          contract is an engine-level fault, not a per-op concern to swallow.
        - Does NOT schedule concurrently. See above.
    """
    import asyncio
    import time as _time

    op_list = list(ops)
    if not op_list:
        return []

    async def _run_all() -> list:
        results: list = []
        for op_name, params in op_list:
            envelope = _hook_envelope(op_name, params, origin_worktree)
            # Per-op process time, same contract as dispatch_from_hook's own
            # sample. This loop is sequential and single-threaded inside one
            # process -- it awaits each dispatch to completion before starting
            # the next and never schedules concurrently (see this function's
            # negative spec) -- so a `process_time()` delta taken around one
            # iteration contains that op's CPU and no sibling's. That is the
            # PER_OP_PROCESS case, not the accept-thread PROCESS_WIDE one,
            # where `WORKER_POOL_SIZE` threads share a clock.
            t_start = _time.time()
            process_start = _time.process_time()
            spawn_start = _spawn_count_or_none()
            _caller = "coordinator_core.ipc.dispatch_ops_from_hook"
            from coordinator_core.telemetry.op_latency import new_correlation_id

            _corr_id = new_correlation_id()
            try:
                response = await dispatch_message(
                    envelope, caller=_caller, corr_id=_corr_id
                )
            finally:
                record_op_process_time(
                    op=op_name,
                    process_ms=(_time.process_time() - process_start) * 1000.0,
                    measurement_scope=MEASUREMENT_SCOPE_PER_OP_PROCESS,
                    source_path="hook_batch",
                    t_start=t_start,
                    sid=_telemetry_sid(),
                    corr_id=_corr_id,
                    repo_root=(
                        resolve_request_repo(envelope) or resolve_caller_cwd(envelope)
                    ),
                    spawns=_spawn_delta(spawn_start, _spawn_count_or_none()),
                    caller=_caller,
                )
            try:
                results.append(_unwrap_hook_response(op_name, response))
            except HookDispatchError as exc:
                results.append(exc)
        return results

    return asyncio.run(_run_all())

