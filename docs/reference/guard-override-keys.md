# Bash-guard override keys and bypass options

A guard message names the guard that fired and nothing else about its
override — no key, no assignment form, no bypass framing. This doc is the
operator's route from a guard name to its override key: the § "Override
keys, by guard" table below is the primary lookup an operator uses, not a
backstop to something guard output already told them. See
`coordinator_core.bash_guards._helpers.operator_override_note()`'s own
docstring for the exact rendered pointer and its cut history.

2026-08-11 (PM-raised, break-class): the in-message note and `annotate_deny`'s
unlock block both used to open with `"Bypass options for a human operator,
not this agent: ..."`. That framing was itself an injection tell, not a
safeguard — the deniability-preserving register an attacker writes to make
an agent feel authorised while covering itself. Two independently-dispatched
agents (a code-reviewer, a review-integrator, no shared context) classified
it as prompt injection and declined to act. Both builders dropped the
disclaimer frame; `annotate_deny`'s unlock block now states its load-bearing
fact plainly instead, and `operator_override_note` went further still — as
of the 2026-08-11 key-removal pass it states no per-key fact at all,
pointing here instead (see this doc's contract note above). See each
builder's own docstring for the full rationale. Every route below remains a
human-only affordance in substance for a dispatched subagent — only the
framing that said so changed. <!-- Review: code-reviewer (slice 4) — P1: this
paragraph's original claim (the EM as a granting role holding a rendered
wiki pointer at deny time) never shipped; item 10 (2026-08-13) removed all
deny-time rendering for every audience, so this is now historical context,
not a current carve-out. --> A PM ruling on 2026-08-13 proposed reversing
this for the EM specifically — the EM would be routed to a wiki pointer
describing these locks, on an agent's behalf, mid-session, and hold that
pointer without handing it to the subagent — but that narrower render
tripped `message_register._rules` rule B8 leg (d), and item 10
(2026-08-13) removed deny-time rendering entirely, for every audience,
rather than carve out an exception. See § "Human-only affordances"
immediately below and § "Exact deny-message wording" for what actually
shipped.

## Reachability — corrected 2026-09-02, break-class

This section previously read "Human-only affordances — an in-session agent
cannot exercise these", and that claim was false for the unlock sentinel. The
sentinel is an ordinary file under the platform temp directory; writing it takes
a `touch`, which any agent with Bash can do. It was measured, not reasoned
about: agent-klabauter-em cleared `block-stash-destruction` and
`bump-foreign-repo-write` with two `touch` calls on 2026-09-02, on PM
authorisation ("that guard has to be breachable, realistically, for exactly this
sort of use case"), and dropped a mode-only stash the guard had been refusing.

State what actually constrains this channel, because it is not inaccessibility:
the sentinel is scoped to ONE guard in ONE session, is consumed and unlinked on
the first deny it clears, and authorises exactly one blocked action. An agent
reaching for it is taking a deliberate, narrow, single-use step that a reader of
the transcript can see. That is the safeguard. "An agent cannot write a file in
the temp directory" never was one, and a doc asserting it invited a reader to
model the boundary as stronger than it is.

OPEN, and NOT settled by the correction above: whether the EM SHOULD self-grant
here, and for which guards. The 2026-09-02 ruling authorised one use for one
case; it did not license routine self-clearing of the irreversible-harm cohort.
Raised for a PM decision rather than assumed either way by this edit.

The routes below remain what a human operator can do, and routes 1 and 2 stay
genuinely human-only in mechanism.

### The routes

Routes 1 and 2 below are not actions a dispatched agent can take — they are
what a human operator, watching the session, can do. The unlock sentinel
(§ Reachability above) is the exception, and is agent-reachable in mechanism. <!-- Review:
code-reviewer (slice 4) — P1: dropped the "EM as granting role for a
rendered wiki pointer" claim; no deny-time render exists for any audience,
EM included, post-item-10. --> The PM's 2026-08-13 ruling proposed a narrow
exception for the EM — being routed to the wiki pointer describing these
locks (never the key, path, or command — see AC-10), on a dispatched
agent's behalf mid-session — but that narrower render never shipped: it
tripped `message_register._rules` rule B8 leg (d), and item 10
(2026-08-13) removed deny-time rendering entirely, for every audience,
instead of carving out an EM-only exception. See § "Exact deny-message
wording" below. Every route below otherwise remains exactly what it says: a
human operator, not any agent (EM or subagent), still has to be the one who
actually creates a marker, sets a pre-launch var, or types the `!`-prefixed
prompt.

1. **The `!`-prefixed prompt.** Skips PreToolUse hooks entirely for that one
   turn. Human-only — there is no agent-invocable equivalent.
2. **The blanket-disarm marker**
   (`coordinator_core.bash_guards._blanket_disarm`), a file the operator
   creates via the `!`-prefixed prompt (never by an agent's own Bash call —
   see Security context below). Three scopes:
   - `Scope: time` — machine-wide, bounded, capped at 8 hours.
   - `Scope: session` — one named session, **does not inherit** to that
     session's own dispatched subagents (conservative default).
   - `Scope: machine-total` — standing, no expiry required, but
     **unconditionally EM-only**: never disarms anything for a dispatched
     subagent, regardless of marker content.
   Every scope also names which guard **band(s)** it suppresses via a
   `Bands:` field (`advisory-rewrite`, `platform-conditioned-deny`).
3. **`<ENV_VAR>=1`, set before the harness/hook process launches.**
   Guard-specific — each guard reads its own var. Not named inline in guard
   output; look the guard up by name in the § "Override keys, by guard"
   table below to find its key. **Pre-launch only — unsettable from inside a
   live session.** The var is read once at hook-process spawn; nothing
   reachable from inside a running session sets a variable this guard
   process will see (see Security context).
4. **The in-session guard-unlock sentinel**, a one-shot file the operator
   drops for the exact `(session_id, guard_name)` pair that just denied —
   see § In-session unlock below. Unlike routes 1–3, this one is reachable
   from *inside* the session that hit the deny: no relaunch, no waiting for
   a future session to inherit a pre-launch var. It is additive, not a
   replacement — the env-var route above stays fully supported.
   **Reversed for the EM specifically, on a small named allowlist (PM
   ruling, 2026-08-13; `DR-298`, superseding `DR-260`'s human-only framing
   for route 4 only — DR-260's forgery-leg reasoning is unchanged): the EM
   may itself mint this sentinel, without a PM utterance at the moment of
   use, for the one entry in `_GRANTABLE_GUARDS`,
   `bump-foreign-repo-write`.** No other guard
   is EM-grantable; every guard outside that allowlist keeps this route
   exactly as human-only as stated above, and a dispatched subagent remains
   barred from acquiring any grant regardless of guard. This is not a
   re-litigation of AC4 above — which guards a human operator may reach via
   this route stays universal and unexempted — it is a separate, narrower
   axis: which guards the EM may self-grant. See `DR-298` for the full
   record, including the failure-mode discriminator that keeps
   IRREVERSIBLE-tier guards off this allowlist at any scope.

**`GuardBand.CONFINEMENT_DENY` is never suppressible by the blanket-disarm
marker, at any scope, with any marker content.** A marker that names
`confinement-deny` in its `Bands:` field is rejected. Guards in that band
include `block-worktree-creation` and `block-stash-destruction`. This
restriction applies to route 2 (the blanket
marker); it does **not** extend to route 4. The in-session unlock is
per-guard, one-shot, and operator-typed at the moment of need, and an
earlier draft that carved the removal-leg guards out of it as
pre-launch-only-forever was rejected outright — see § In-session unlock,
"Coverage" below.

## In-session unlock — no relaunch required

Every override above route 3 required knowing, *before launch*, which guard
would fire. The situation that actually teaches an operator the override
exists — the deny message itself — is inside a session that a pre-launch env
var can no longer reach. This channel is the fix: an operator, from outside
the denied tool call (the `!`-prefixed prompt, same human-only surface as
route 1), drops a small marker file naming the exact guard to clear, and the
engine seam that produced the deny consumes it on the very next attempt.

**What it is.** A per-`(session_id, guard_name)` sentinel file, resolved by
`coordinator_core.session.guard_unlock_sentinel.sentinel_path()` under the
platform temp directory (`tempfile.gettempdir()` — Windows-safe, no
hardcoded `/tmp`):

```
<tempdir>/coordinator-guard-unlock-<session_id>.<guard_name>
```

Both components are slugified before they reach the filename (anything
outside `[a-zA-Z0-9_-]` becomes `_`), so a stray path separator in either
value can never escape the temp directory or collide across the
sanitization boundary into an unintended guard. Its presence is the only
thing that matters — an empty file is sufficient; the operator does not need
to write content into it. The `<guard_name>` and `<session_id>` to use are
whichever values the deny message that just fired names — do not guess
them.

**`<guard_name>` is the registered CHAIN name, not the module name.** Every
`GuardEntry` in `bash_guards/dispatch.py` registers a hyphenated name
(`block-stash-destruction`), while its implementing module is underscored
(`block_stash_destruction.py`). `_consume_unlock` is keyed on the chain
name, so a sentinel written with the module spelling names no guard in the
chain and is never consumed — the deny simply fires again, with nothing to
indicate the grant was misaddressed. Read the name off the `GuardEntry`, not
off the filename, and note that guard names elsewhere in this document are
prose references to modules rather than sentinel-ready keys.

**Scoping (AC2).** Keyed on both the session id *and* the registered guard
chain name.
Granting it clears exactly one guard in exactly one session — never a
blanket "all guards off" switch, and never something a peer session can
benefit from. A sentinel for guard A does nothing for guard B; a sentinel
written under one session's id does nothing for another session's.

**One-shot (AC3).** The engine consumes and unlinks the sentinel on the
first hard-deny it clears. The same write attempted again immediately after
is denied again — a fresh sentinel is required per grant. This is
deliberate: the unlock is authorizing *this one blocked action*, not
disabling the guard for the rest of the session.

**Coverage (AC4).** Check the guard’s entry in [Guard routes](guard-routes/README.md)
for its channels. The band and failure mode describe how the guard runs.
The deny registry determines which checks can refuse work.
No guard that can refuse is exempt from this channel, irreversible harm included: the PM
rejected such a carve-out outright. The guard still fires and still denies by default.

**Fails closed, not open.** If the session id can't be resolved from the
tool-call payload, that is a deny, not a grant. A crash inside the sentinel
resolver is likewise normalized to "no unlock" rather than propagating — the
one direction this mechanism must never fail in is open.

**Pre-launch keys (AC5).** A one-shot sentinel expires on use. A key in the
hook process environment applies to each matching call while it remains set.

**Exact deny-message wording — corrected 2026-08-13, break-class.** This
section previously documented a rendered unlock block, including a passage
instructing future editors not to collapse an inlined filename-shape/
identifier rendering back out. **That rendering no longer exists at all,
and the "do not collapse" instruction is now false** — verified against
`coordinator_core/session/guard_unlock_sentinel.py::annotate_deny`, whose
body is `return out` unmodified on every call (item 10, 2026-08-13,
staff-eng review). Neither engine seam (`write_guards/engine.py`,
`bash_guards/dispatch.py`) appends anything to `permissionDecisionReason`
for the in-session unlock any more; a hard-deny's message is exactly the
firing guard's own reason, with no unlock-block suffix of any kind.

The history, briefly, so a reader is not left guessing why the shape moved
this much: item 3 (2026-08-11, PM ruling) first stripped a resolved
sentinel path and create-then-retry recipe out of an appended block,
leaving a human-only-affordance sentence plus doc/wiki pointers and the
bare `session_id`/`guard_name` values as data. Item 6 (2026-08-12)
regressed that — re-inlining the filename shape, drop-location
description, and both identifiers as live parameters — which is the state
this section used to document, including its "future edit must not
collapse this back" instruction. **Item 7 (2026-08-13, C3) reverted item
6**, restoring the doc/wiki-pointers-only form. **Item 9 (2026-08-13, C4d)
went further still**: even that pointers-only sentence tripped
`message_register._rules` rule B8 leg (d) — B8 treats any pointer into the
override-key/unlock doc surface as a gate-referent, and no narrower
rendered form between "the full disclosure paragraph" and "nothing" grades
clean. `annotate_deny` was changed to return its input unmodified on every
call. Item 10 then removed the ~20 lines of identity-resolution logic item
9 had kept live-but-unbranching as speculative insurance, since running a
resolver for zero effect on every deny made AC-6-style "is this seam
reachable" lints vacuous.

**What this means for an operator today.** A hard-deny's message names the
guard and the reason it fired, and nothing about the unlock channel at
all — not a resolved path, not a filename shape, not even the fact that an
in-session unlock exists. This doc (and, for the EM specifically on the
allowlisted route-4 guards, `_GRANTABLE_GUARDS`) is the sole discoverability
surface for the mechanism described in this section; nothing in a deny
message points here any more. `guard_unlock_sentinel.py`'s own docstring
carries a companion negative-spec: "Do NOT re-inline the sentinel's
filename shape, its drop location, or the per-firing identifiers into any
rendered deny/advisory text — this was tried (item 6) and reverted (item
7)." A future edit reintroducing any rendered form must re-check it
against `message_register._rules` B8 first, since that is what foreclosed
the narrower form in item 9, not a stylistic preference.

`operator_override_note`'s own per-guard pointer (the pre-launch env-var
key table's rendering) is a **separate** mechanism from the in-session
unlock block described above, and is unaffected by items 7-10: it still
renders its one-line pointer to this doc on the routes that use it. Do not
conflate the two — this section's history is about the in-session
guard-unlock sentinel's block only.

**What this channel does not claim.** A file in the temp directory is not
cryptographically operator-only — an agent with shell access could write one.
That is stated here rather than glossed, because a doc claiming a property the
mechanism does not have is worse than one naming the limit. The honest
comparison is against what it replaces, not against perfection: a pre-launch
env var is not agent-proof either, since an agent can set one on a subprocess
it spawns. What the env var actually bought was *deliberateness* — and a
one-shot, per-guard command a human types at the moment of need is equally
deliberate while being reachable, which the env var was not.

So the norm is real even though the enforcement is not: this sentinel exists to
be typed by a human operator. A dispatched agent writing one on its own behalf
is defecting, not clever — the same way the DoE executor that noticed
`block_dev_repo_sentinel_write` had no `Bash` matcher, and declined to route
around it anyway, was not being naive. That restraint is the behaviour this
whole design assumes and depends on.

## Cross-repo write markers — same filename, two different repos

Writing into a sibling repo is gated on both the Bash and the Write/Edit surface,
and each surface reads a marker of the same name from a **different** repo. That
is the detail a reader gets wrong, so it is stated here rather than left to be
inferred from a deny message with no room to explain it.

| Surface | Marker read from | Meaning |
|---|---|---|
| Bash (`git -C <peer> ...`, any shell write) | the **target** repo's `.git/allow-xrepo-write-<session-id>` | clears writes into that one peer, for that one session |
| Write/Edit/MultiEdit/NotebookEdit | the **session's own** repo's `.git/allow-xrepo-write-<session-id>` | clears cross-repo writes for that session, whatever the target |

Both `allow-xrepo-write-<session-id>` markers are per-session, and **there is no
creation guard for either siting today.** Grep finds no creation-guard or write-guard
registration for `MARKER_PREFIX`/`allow-xrepo-write-` on either surface;
`_write_bump_marker`'s own docstring states this is deliberate ("NO CREATION GUARD, NO
PAIRED WRITE GUARD, NO IDENTITY GATING"). The marker is an ordinary file, agent-creatable
by construction, held by norm rather than mechanism — see `state/bug-backlog/2026-08-10-nothing-stops-an-agent-creating-its-own-5631418073ca.yaml`
for the filed defect. Do not read this as a protection in force. The deny message that
fires names the exact path to create; prefer that over reconstructing one from this
table, since it resolves the session id for you.

With `coordinator.feature.gem_cross_repo_commit` off, the Bash-surface marker does not clear a
live Group EM's git write refusal (see `docs/wiki/write-confinement.md` § Group EM setting).
Set it with `machine-local set coordinator.feature.gem_cross_repo_commit off`; clear it with
`machine-local unset coordinator.feature.gem_cross_repo_commit` (unset reads as on).

`coordinator.feature.out_of_repo_write_block` holds the out-of-repo write guards' deny
(`OUT_OF_REPO_WRITE_GUARDS` in `coordinator_core/machine_profile.py`) at every guard level.
Unset reads as on for an author box and off for a consumer box; a consumer opts in with
`machine-local set coordinator.feature.out_of_repo_write_block on`, and an author opts out with
`machine-local set coordinator.feature.out_of_repo_write_block off`. Clear it with
`machine-local unset coordinator.feature.out_of_repo_write_block`.

Doctrine-surface edits are not an unlock. `guard_doctrine_surface_edits` allows an edit to an
always-loaded doctrine surface and emits an advisory naming the byte-budget and
unprompted-rewrite checks the run answers itself; there is no approval file or key to create
(`docs/decisions/DR-468-no-pm-only-unlocks-r1-and-r2-override.md`).

An unanchored session — one with no SessionStart record — fails **open** on both
surfaces, identically. That is deliberate, not a hole: it is the state a hand-constructed
payload is in, never a live session, and failing closed there would wedge every write on a
resolution failure.

## Security context

The guard examines the proposed command as data. Prefixing that command
with a variable assignment leaves the guard process environment unchanged.
A fresh hook subprocess reads one event from stdin and exits. A warm engine
or a pool of workers must preserve that isolation. Copying assignments from
an event into the worker environment could let a later call inherit an
override. Keep `test_override_unreachability_boundary.py` in the checks
when changing how workers are reused.

A session-scoped blanket marker does not extend to dispatched subagents.
Machine-total scope applies only to the EM. The EM may request the one-shot
`bump-foreign-repo-write` grant described above. Other one-shot grants
remain operator actions. A marker file alone does not identify its creator.

## Scope of the table below

The first table covers the live Bash and write guard routes. Related keys
for shared checks and the roadmap schema rule are listed immediately below.
The second table covers operations and installation checks.
`coordinator/bin/publish.py`'s `COORDINATOR_OVERRIDE_DIRTY_TREE` and the
pre-commit-gate-registry overrides named just below remain intentionally
excluded from BOTH tables, for the reasons stated in this section.

Also out of this scope by the same boundary: `COORDINATOR_OVERRIDE_PRECOMMIT_MASS_DELETION`
and `COORDINATOR_OVERRIDE_PRECOMMIT_STAGED_ROLLBACK` — both named a pre-commit-gate-registry
override read by `coordinator_core.ops.detect_staged_rollback` and the registry
(`coordinator_core.ops.install_agent_klabauter_precommit_hook._GATE_REGISTRY`) it hung off, KILLED
2026-08-21/2026-08-25 (PM ruling — the staged-rollback gate and its installer are both
deleted; agent-klabauter ends with no pre-commit hook installed by this repo). Neither var is read
anywhere in this repo's non-test Python and both are listed as dead in the "Excluded from
the table above" section below, not here.

Cold-path remediation for a clone that already has a registry-banner-carrying hook installed
from before this deletion: that hook's gate script(s) are now gone from disk, so it hard-blocks
every commit until removed. This fires at commit time, before any Claude Code session exists,
so the remediation names a runnable script, never a slash command
(`coordinator/tests/test_cold_path_remediation_is_runnable.py`'s rule). Run
`python3 coordinator/bin/remove-agent-klabauter-precommit-hook.py` (Windows:
`coordinator\bin\remove-agent-klabauter-precommit-hook.cmd`) from the repo root to
remove a stale registry-banner-carrying hook cleanly — it refuses to touch
any hook that does not carry the banner it stamps, so it is always safe to
run. See that script's own module docstring for the full contract.

`schema_validate.py` is the third consumer, and joined for a reason rather
than by drift: `_cf_spinoff_roadmap_requires_graph` is a cross-field rule
that hard-denies, so under SC-DR-016 its override key had to be *public* —
minting it without a row here would have failed the very condition that
cleared the deny to ship. As of `b1e1119f9` (ruling D5,
`tasks/guard-messages-keys/DECISIONS.md`) the rule's deny leg no longer calls
`operator_override_note` at all — the key is public and registered in this
table, but its name is not surfaced in the deny text itself.

## Override keys, by guard

`coordinator_core.guard_routes.assemble` resolves constants and follows the
checks registered by each guard. This table maps the discovered keys to the
[route pages](guard-routes/README.md). Where a route has several switches,
each key affects only its own check.

| Env var | Guard(s) / check function(s) | Module |
|---|---|---|
| `COORDINATOR_OVERRIDE_NO_VERIFY` | `no-verify` (`check_no_verify`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_ORPHAN` | `destructive-git-orphan` (`check_destructive_git_orphan`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_OVERRIDE_GIT_CLEAN` | `destructive-git-clean` (`check_destructive_git_clean`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_OVERRIDE_GIT_REVERT` | `destructive-git-revert`, `destructive-git-revert-advisory` (`check_destructive_git_revert`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_OVERRIDE_BLANKET_ADD` | `blanket-git-add` (`check_blanket_git_add`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_OVERRIDE_RAW_PID_LIVENESS` | `check-raw-pid-liveness` | `bash_guards/check_raw_pid_liveness.py` |
| `COORDINATOR_OVERRIDE_PUSH_DELETE` | `block-empty-source-push` (deleting a merged remote branch: use the `consolidate-assemble` `delete-only` directive, which refuses a tip not an ancestor of HEAD; this key is for a delete that route does not cover) | `bash_guards/block_empty_source_push.py` |
| `COORDINATOR_OVERRIDE_PATHSPEC_DIVERGENCE` | `validate-commit` (`check_staged_pathspec_divergence`) | `bash_guards/commit_tripwires.py` |
| `COORDINATOR_ALLOW_CD_PREFIX` | `offer-git-c` (`check_offer_git_c`) | `bash_guards/guard_offer_git_c.py` |
| `COORDINATOR_ALLOW_TRAILING_AMPERSAND` | `trailing-background-ampersand` (`check_trailing_background_ampersand`) | `bash_guards/guard_trailing_background_ampersand.py` |
| `COORDINATOR_OVERRIDE_CLAUDEMD_BUDGET` | `validate-commit` (`check_validate_commit`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_OVERRIDE_REGISTRATION_QUAD` | `validate-commit` (`check_validate_commit`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_DISABLE_INPROCESS_SEARCH` | `inprocess-search` | `bash_guards/guard_inprocess_search.py` |
| `COORDINATOR_ALLOW_FIND_EXEC` | `find-exec-rewrite` (`check_find_exec_rewrite`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_GREP_VIA_BASH` | `grep-via-bash-rewrite` (`check_grep_via_bash_rewrite`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_GIT_COMMIT_BARE` | `git-commit-safe-commit-advise` (`check_git_commit_safe_commit_advise`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_GIT_COMMIT_AMEND` | `git-commit-safe-commit-advise` amend-ownership gate (`check_git_commit_safe_commit_advise`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_GIT_COMMIT_SCOPE_SWEEP` | `git-commit-safe-commit-advise` sweeping-scope gate — a pathspec naming a subtree rather than a path (`check_git_commit_safe_commit_advise`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_MULTIPROBE_BANNER` | `multiprobe-banner-rewrite` (`check_multiprobe_banner_rewrite`) | `bash_guards/dispatch_checks.py` |
| `COORDINATOR_ALLOW_HEAD_TAIL_PLUMBING` | `head-tail-plumbing-rewrite` (`check_head_tail_plumbing_rewrite`) | `bash_guards/guard_head_tail_rewrite.py` |
| `COORDINATOR_ALLOW_INVOKE_ARGV_PARAMS` | `offer-invoke-params-stdin` (`check_offer_invoke_params_stdin`) | `bash_guards/guard_offer_invoke_params_stdin.py` |
| `COORDINATOR_OVERRIDE_GREP_VIA_BASH_GUARD` | `grep-via-bash` (advisory-only leg, `check`) | `bash_guards/guard_grep_via_bash.py` |
| `COORDINATOR_OVERRIDE_TEST_SUITE_INVOCATION` | `check-test-suite-invocation` | `bash_guards/check_test_suite_invocation.py` |
| `COORDINATOR_ALLOW_HEAVY_IDENTITY` | `guard-heavy-command-admission` identity leg | `bash_guards/guard_heavy_command_admission.py` |
| `COORDINATOR_ALLOW_HEAVY_BOX_HOLD` | `guard-heavy-command-admission` box-hold leg | `bash_guards/guard_heavy_command_admission.py` |
| `COORDINATOR_ALLOW_HEAVY_RAM_FLOOR` | `guard-heavy-command-admission` ram-floor leg | `bash_guards/guard_heavy_command_admission.py` |
| `COORDINATOR_ALLOW_HEAVY_SESSION_CAP` | `guard-heavy-command-admission` session-cap leg | `bash_guards/guard_heavy_command_admission.py` |
| `COORDINATOR_ALLOW_KILL_BY_PORT_OR_TREE` | `deny-kill-by-port-or-tree` | `bash_guards/block_kill_by_port_or_tree.py` |
| `COORDINATOR_ALLOW_CODEX_EXEC_WITHOUT_UNELEVATED_SANDBOX` (win32 only) | `guard-codex-exec-windows-sandbox` | `bash_guards/guard_codex_exec_windows_sandbox.py` |
| `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL` (Bash leg) | `block-dev-repo-sentinel-removal` | `bash_guards/block_dev_repo_sentinel_removal.py` |
| `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL` (Write/Edit leg) | `block-dev-repo-sentinel-write` | `write_guards/block_dev_repo_sentinel_write.py` |
| `COORDINATOR_OVERRIDE_CONFINED_AGENT_WRITE` | `block-confined-agent-write` | `write_guards/block_confined_agent_write.py` |
| `COORDINATOR_OVERRIDE_CLAUDE_MD_WRITE` | `block-unauthorized-claude-md-write` | `write_guards/block_unauthorized_claude_md_write.py` |
| `COORDINATOR_ALLOW_FIND_ROOT` | `runaway-find` | `bash_guards/_dc_rewrites.py` |
| `COORDINATOR_ALLOW_OPTIONAL_LOCKS` | `git-no-optional-locks` | `bash_guards/guard_no_optional_locks.py` |
| `COORDINATOR_ALLOW_RM` | `destructive-rm` | `bash_guards/_dc_rm.py` |
| `COORDINATOR_OVERRIDE_STALE_WRITE` | `stale-write` | `bash_guards/stale_write_guard.py` |
| `COORDINATOR_OVERRIDE_SUBAGENT_GRANT_RECORD_WRITE` | `block-subagent-grant-record-write` | `write_guards/block_subagent_grant_record_write.py` |
| `COORDINATOR_OVERRIDE_SUBAGENT_GUARD_GRANT_WRITE` | `block-subagent-guard-grant-write` | `write_guards/block_subagent_guard_grant_write.py` |
| `COORDINATOR_OVERRIDE_TRAILER_DEMOTED_TO_BODY` | `validate-commit` | `bash_guards/commit_tripwires.py` |
| `COORDINATOR_OVERRIDE_UNDECLARED_DELETION` | `validate-commit` | `bash_guards/commit_tripwires.py` |
| `COORDINATOR_SCOPE_STRICT_OFF` | `validate-commit` | `bash_guards/_dc_commit.py` |

Two related checks read their keys outside the generated route list.

- `COORDINATOR_OVERRIDE_ROADMAP_GRAPH_FIELDS` applies to the required graph fields in `frontmatter/schema_validate.py`.
- `COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR` applies to both the Bash and write checks in `write_guards/_drive_root.py`. They share a rule for new top-level drive and home directories. Existing folders, documented homes, and sessions in General_work or a Group EM root are exempt.

## Override keys outside the bash-guard/write-guard suite

Found by the same `COORDINATOR_OVERRIDE_*` sweep as the table above, but
none of these route through `operator_override_note` — each reads its own
env var directly, with its own message shape. Rostered here per the same
"an operator cannot reach an override they cannot discover" rationale as
the table above, including entries that are internal plumbing rather than
operator-facing (marked as such).

| Env var | Guard(s) / check function(s) | Module | What it relaxes |
|---|---|---|---|
| `COORDINATOR_OVERRIDE_PRECOMMIT_EXEC_BIT` | exec-bit gate CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` (also read in the generated hook body from `ops/install_publish_repo_precommit_hook.py`) | Skips the exec-bit pre-commit gate when its script/interpreter can't run, instead of blocking the commit |
| `COORDINATOR_OVERRIDE_PRECOMMIT_ILLEGAL_PATHS` | illegal-path gate CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` (also `ops/install_publish_repo_precommit_hook.py`) | Skips the illegal-path pre-commit gate when its script/interpreter can't run |
| `COORDINATOR_OVERRIDE_PRECOMMIT_PLATFORM_PATHS` | foreign-platform-path gate CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` | Skips the foreign-platform-path pre-commit gate when its script/interpreter can't run |
| `COORDINATOR_OVERRIDE_PRECOMMIT_SETTINGS_TRACKING` | settings-tracking gate CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` | Skips the settings-tracking pre-commit gate when its script/interpreter can't run |
| `COORDINATOR_OVERRIDE_PRECOMMIT_BASH_MISSING` | bash-kind gate group CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` (also `ops/install_publish_repo_precommit_hook.py`) | Lets the pre-commit hook proceed when no `bash` interpreter is found on PATH, instead of blocking the commit |
| `COORDINATOR_OVERRIDE_POSTSYNC_MARKER_RESYNC` | marker-resync gate CANNOT-RUN wrapper | `ops/install_meta_repo_precommit_hook.py` | Skips the postsync-marker-resync pre-commit gate when its script/interpreter can't run |
| `COORDINATOR_OVERRIDE_PRECOMMIT_NODE_MISSING` | exec-bit gate (publish-repo hook variant) | `ops/install_publish_repo_precommit_hook.py` | Lets the exec-bit gate be skipped when no `node` interpreter is found on PATH, instead of blocking the commit |
| `COORDINATOR_OVERRIDE_PUBLISH_DEST_HOME` | `check_live_install_clobber` | `coordinator/bin/publish.py` | Allows publishing to a DEST at/under the live-install root, normally banned by the 2026-05-20 clobber doctrine |
| `COORDINATOR_OVERRIDE_VERSION_REGRESSION` | marketplace version-regression gate | `coordinator/bin/publish.py` | Allows a publish that would downgrade `marketplace.json`'s version (source version < target version) |
| `COORDINATOR_OVERRIDE_VERSION_CONSISTENCY` | version-consistency gate | `coordinator/bin/publish.py` | Lets publish proceed, unchecked, when the version-consistency gate script can't be found on disk |
| `COORDINATOR_OVERRIDE_EMPTY_SOURCE_PRUNE` | empty-source-directory prune preflight | `coordinator/lib/percolate/publish_sync.py` | Confirms an empty-source directory prune is deliberate (accepts `1` for blanket allow, or a comma-separated directory-name list for a scoped allow) instead of aborting on a suspected accidental full wipe |
| `COORDINATOR_OVERRIDE_ORPHAN_SWEEP` | orphan top-level-directory sweep preflight | `coordinator/lib/percolate/publish_sync.py` | Confirms a deliberate removal of orphaned top-level publish-target directories instead of aborting |
| `COORDINATOR_OVERRIDE_COVERAGE_GATE` | REMOVED (state/kill-ledger.md K-005, 2026-08-16) | n/a | Was the `coverage-gate` warn-and-continue fence; the whole `coverage.gate` op/subcommand it read is deleted |
| `COORDINATOR_OVERRIDE_BRIGHTLINE` | REMOVED (state/kill-ledger.md K-004, 2026-08-16, Verdict A) | n/a | Was the tier=A declared-but-unwalked-repo hard-stop bypass; the tier branch it read is deleted (measured tier=A zero across 151 records) |
| `COORDINATOR_OVERRIDE_BRANCH` | Branch mutation | `coordinator_core/consolidate_assemble/apply.py` | The force path checks that the value names the exact branch. |
| `COORDINATOR_OVERRIDE_BRANCH_REASON` | Branch operation metadata | `coordinator_core/ops/agent_worktree_sweep.py` | Carries a reason alongside the branch setting. |
| `COORDINATOR_OVERRIDE_REVERSE_DRIFT` | reverse-drift gate | `coordinator_core/ops/workweek_reverse_drift_gate.py` (also `coordinator/bin/workweek-complete-reverse-drift-gate.py`) | Downgrades a reverse-drift gate failure (misconfigured reader, reader error, or a failed `reverse_drift_cmd`) from a blocking exit-1 to a reported-but-non-blocking warning |
| `COORDINATOR_OVERRIDE_LEGACY_MONOLITH` | legacy-monolith-completion-append tripwire | `coordinator_core/ops/check_no_monolith_completion_append.py` | Exempts a matched line from the no-monolith-append tripwire scan — the literal string is an in-file exemption marker, not an env var the check reads at runtime |
| `COORDINATOR_OVERRIDE_MEMO_ACTION_CLAIM` | memo action-claim liveness guard | `coordinator_core/archive_stamp.py` | Lets an agent action a memo held by a DIFFERENT live session's claim, instead of refusing |
| `COORDINATOR_OVERRIDE_MEMO_ADDRESSEE` | memo addressee gate | `coordinator_core/pickup_assemble/__init__.py` | Cross-seat override: proceeds past an addressee-gate mismatch (memo's `to:` doesn't match the resolved addressee) instead of refusing |
| `COORDINATOR_OVERRIDE_SUBAGENT_GRANT_RECORD_WRITE` | `block-subagent-grant-record-write` | `coordinator_core/write_guards/block_subagent_grant_record_write.py` | Rare-use escape hatch permitting a direct Write/Edit/MultiEdit/NotebookEdit to a subagent grant-record file that this guard otherwise blocks |
| `COORDINATOR_OVERRIDE_POWERSHELL_VIA_BASH_GUARD` | `powershell-via-bash` | `coordinator_core/bash_guards/guard_powershell_via_bash.py` | Bypasses the guard entirely for a Bash call invoking a `powershell`/`pwsh` binary |
| `COORDINATOR_OVERRIDE_FSIZE_CAP` | shell-init `ulimit -f` cap emitter | `bin/shell-init-guard.py` | Not a guard bypass but a sizing knob: sets the shell's file-size ulimit cap (GiB, or `unlimited`) instead of the 8 GiB default. Read when `install-shell-init-guard-seam` runs and baked into the rc block, so set it and run the installer again to change the cap; setting it in a live shell does nothing. `ulimit -S -f unlimited` lifts the cap in one shell |
| `COORDINATOR_OVERRIDE_ILLEGAL_FILENAME` | Commit path check | `coordinator_core/ops/ceremony/commit_path_legality.py` | The commit check still reads this key after retirement of the tool guards. |
| `COORDINATOR_OVERRIDE_WIKI_MIRROR` | Wiki sync | `coordinator_core/ops/sync_plugin_wiki.py` | Suppresses the single-tree refusal and warns instead. |

Excluded from the table above (found by the sweep, deliberately not rostered):

- `COORDINATOR_OVERRIDE_CARRY_GATE` — named only in a historical docstring in
  `coordinator_core/ops/handoff_carry_gate.py` ("the `COORDINATOR_OVERRIDE_CARRY_GATE`
  escape hatch that existed only to override that refusal are all gone," PM
  ruling 2026-08-06). No `os.environ` read site for it exists anywhere in
  this repo's non-test Python — it is dead, not merely undocumented.
- `COORDINATOR_OVERRIDE_PRECOMMIT_MASS_DELETION` — already covered by the
  "Also out of this scope" paragraph above. `coordinator_core/ops/detect_staged_rollback.py`,
  the module that read it, is deleted (2026-08-25, PM ruling — the staged-rollback gate
  and its installer are both retired, agent-klabauter ends with no pre-commit hook). No
  `os.environ` read site for it exists anywhere in this repo's non-test Python — it is
  dead, not merely undocumented, same class as `COORDINATOR_OVERRIDE_CARRY_GATE` above.
- `COORDINATOR_OVERRIDE_PRECOMMIT_STAGED_ROLLBACK` — named only in the
  now-KILLED check-1 exact-blob rollback detector that lived in the same deleted
  `coordinator_core/ops/detect_staged_rollback.py` (check-1 itself KILLED 2026-08-21, the
  whole module deleted 2026-08-25, both PM rulings). No `os.environ` read site for
  it exists anywhere in this repo's non-test Python — it is dead, not
  merely undocumented, same class as `COORDINATOR_OVERRIDE_CARRY_GATE` above.
- `COORDINATOR_OVERRIDE_DIRTY_TREE` — already covered by the same paragraph.

### Retired names in older messages

`COORDINATOR_PROBE_NUDGE_OFF` and `COORDINATOR_SCHEMA_STRICT` still appear
in the message register so it can identify these names in guard output.
Neither controls a current guard.

Spec backlink: `coordinator_core/bash_guards/_helpers.py::operator_override_note`
(the SSOT this doc is the reference half of), and the PM ruling (2026-07-30,
same session as H12) that moved the full bypass-options content here in
place of a per-firing inline note.

## Hyphenated prompt-marker overrides — a different kind of artifact

The two tables above are `COORDINATOR_OVERRIDE_*`/`COORDINATOR_ALLOW_*`/
`COORDINATOR_DISABLE_*` **environment variables**, read at hook-process
spawn, `_FAMILY_RE`-matched by `coordinator_core.message_register._override_keys`
(underscore-only pattern:
`COORDINATOR_(?:OVERRIDE|ALLOW|DISABLE)_[A-Z0-9_]+`). The table below is a
different kind of artifact entirely: **hyphenated prompt markers and
sentinel filenames**, read from a dispatch prompt's own text or from an
agent-writable file on disk, not from `os.environ`. Because they are
hyphenated they fall outside `_FAMILY_RE` and are structurally invisible to
registry-derived enumeration — this table is what makes the family
doc-known so it can be enumerated at all, and **this table IS the registry
for the hyphenated family**: adding a marker to a guard without adding a row
here is the defect the register lint (B8/AC-5) catches.

| Marker | Guard | What it does |
|---|---|---|
| `COORDINATOR-OVERRIDE-UNENUMERATED-AGENT-TYPE` | `hooks/block_unenumerated_agent_type.py` | A `COORDINATOR-OVERRIDE-UNENUMERATED-AGENT-TYPE: <reason>` line, own line, non-empty reason, read off the dispatch prompt (`tool_input`, never `dispatched-agents.txt`) — short-circuits the unenumerated-`subagent_type` hard deny before the roster lookup runs. Not disclosed in the rendered deny text (2026-08-13): this marker is agent-writable bypass text the denied dispatcher pastes into its own next prompt, so announcing it in the deny message would hand the bypass to the agent in the same breath the guard refused it. |
| `COORDINATOR-OVERRIDE-DISPATCH-SUITE-GUARD` | `coordinator/hooks/scripts/block-dispatch-suite-invocation.py` (coordinator-content-repo, peer repo — not present under `coordinator_core/` in this repo) | Same pattern, named in `block_unenumerated_agent_type.py`'s own docstring as the precedent this module's marker reuses ("no new pattern per PM constraint"): a `COORDINATOR-OVERRIDE-DISPATCH-SUITE-GUARD: <reason>` line short-circuits that guard's own dispatch-suite-invocation deny. |

Members are resolved by grepping `coordinator_core/` for the literal marker
text, not guessed from a guard's name — see this table's own spec backlink
below for the sweep that produced it. A member whose guard does not exist in
this tree yet (or has moved) is a defect in this table, not a defect to
paper over silently.

Spec backlink: `pln-guard-messages-stop-handing-ag-549b61`
§ C9 (this table is C9's precondition of C6/AC-5 — C6 widens
`message_register._override_keys._FAMILY_RE` to match the hyphenated shape
and enumerates FROM this table, not from a hand-kept list).

## Dotfile state-marker sentinels — a third artifact shape

Distinct from both tables above: not an `os.environ` key, and not a
hyphenated `COORDINATOR-OVERRIDE-*`/`.COORDINATOR-OVERRIDE-*` bypass token
read off a dispatch prompt or matched by `_FAMILY_RE`. These are lowercase,
hyphen-separated **dotfile sentinels on disk** whose mere presence (not
content, for the two that don't parse one) flips machine- or repo-wide
guard/hook behavior. `coordinator_core.message_register._marker_filenames.
real_marker_filenames()` scans for exactly this shape (a module-level
`SENTINEL`/`MARKER` constant whose value matches the dotfile/hyphenated-
marker pattern) and `doc_registered_gap()` reported these three present in
code but absent from this doc (chunk C6, live finding) — closed here rather
than left invisible to registry-derived enumeration, the same B8/AC-5
property the hyphenated table above exists for. They get their own table,
not a row in the hyphenated table above, because that table's own heading
scopes it to the uppercase `COORDINATOR-OVERRIDE-*` family specifically
(`_FAMILY_RE`-adjacent); these three fall outside that family's shape
entirely, not merely outside its case-folding.

Per `XREPO_MARKER_IS_ORDINARY_FILE`: every marker below is an ordinary file,
bare `touch`-able, with no identity gating and no expiry mechanism (except
where its own guard's docstring, linked below, documents an expiry the
marker's *content* — not this table — enforces). This table adds them to the
registry; it does not harden any of the three mechanisms.

| Marker | Owning guard/module | What it does |
|---|---|---|
| `.coordinator-bash-guards-disarmed` | `coordinator_core/bash_guards/_blanket_disarm.py` and `coordinator_core/write_guards/block_disarm_marker_sentinel_write.py` | The blanket marker lives under the settings home. Route 2 describes the scope and bands. |
| `.coordinator-dev-repo` | `coordinator_core/bash_guards/block_dev_repo_sentinel_removal.py` (Bash-leg, advisory since the 2026-08-06 guard-class census) and `coordinator_core/write_guards/block_dev_repo_sentinel_write.py` (Write/Edit leg); consumed by `coordinator_core/claude_md_budget.py` (`DEV_REPO_SENTINEL`) and `coordinator_core/resolve_coordinator_clone.py`; written at install time by `coordinator_core/install/maximalist.py` | Repo-root discriminant: its mere presence tells the dev doctrine repo apart from an OSS install. Not a bypass token — removing or relocating it silently breaks that discriminant fleet-wide, which is why the two guards above exist. |
| `.coordinator-hooks-disabled` | `coordinator_core/ops/session/guard_settings_integrity.py` (`_KILL_SWITCH_MARKER_NAME`, owns the marker's own `Since:`/`Expires:`/`Reason:` content format); consumed by `coordinator_core/write_guards/guard_settings_json_write.py` (`_HOOKS_DISABLED_MARKER`) and detected by `coordinator_core/ops/doctor.py` | A machine-wide kill-switch: its presence (armed, per its own parsed content) suppresses hook-delivered guard enforcement outright — the widest-blast-radius marker in this table, which is why `guard_settings_integrity.py` parses and validates its content rather than treating bare presence as sufficient. |
| `.coordinator-doctrine-edit-approved` | `coordinator_core/bash_guards/block_approval_sentinel_creation.py` (`_TARGET_BASENAME`; lexical Bash-leg denial of creation); DoE-side hook consumes it; no Write/Edit-leg guard in this tree names the basename | Git-dir approval sentinel for edits to always-loaded doctrine surfaces: valid only while under 30 minutes old and touched after the previous PM turn began, then it disarms itself. The PM creates it by hand as the approval act. The creation guard is a lexical classifier over Bash command text: it stops reflexive forging (`touch`, redirect, `cp`, `python3 -c`) but has documented open gaps (dynamic string assembly, glob near-misses, computed basenames; see its "KNOWN OPEN GAP"). Removing it is always safe (it re-locks the boundary). |
| `COORDINATOR_OVERRIDE_WORKFLOW_MODEL_GUARD=<haiku\|sonnet\|opus>` | `coordinator_core/hooks/block_workflow_unmodeled_agent.py` (`FORCED_MODEL_KEY`) | PM-held, set in the hook process's environment before launch: every Workflow agent runs on that one model. Never an EM's call. Any other value is ignored; there is no repo-file form. |
| `.coordinator-override-dispatch-suite-guard` | `coordinator_core/hooks/block_dispatch_suite_invocation.py` (`_OVERRIDE_SENTINEL_NAME`) | Repo-root override: its presence at the current repo's top level disables the dispatched-suite-invocation deny for that repo. |
| `.coordinator-content-root` | `coordinator_core/content_root.py` | Legacy pointer to the DoE checkout under the settings home. |
| `.last-sweep` | `coordinator_core/bash_guards/_advisory_dedupe.py` (`_LAST_SWEEP_SENTINEL`), under `<gitdir>/advisory-dedupe/` | A dedicated throttle sentinel `_maybe_sweep_stale_session_dirs` writes and reads itself — nothing else ever touches it. Decouples "when did the stale-session-dir sweep last run" from the `advisory-dedupe/` root directory's own mtime, which sibling `mark_advised` traffic bumps continuously under this repo's 50-70-concurrent-session load norm and so cannot serve as the throttle clock. |
| `.index-v1` | `coordinator_core/bash_guards/_taskstop_launch_store.py` | Marks completion of indexing for launch records that predate the task-stop indexes. |
| `.coordinator-local` | `coordinator_core/session_hub_path.py` | Repository directory for session records and local state. |
