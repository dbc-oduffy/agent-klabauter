"""coordinator_core.write_guards.bump_out_of_repo_tool_write — the
write-confinement speed bump's tool-surface leg: `Write`/`Edit`/`MultiEdit`/
`NotebookEdit`.

Spec backlink: coordinator-content-repo:pln-write-confinement-guards-cross-996567 [coordinator-content-repo
repo], chunk C7, "Tool-surface guard — Write/Edit/MultiEdit".

THIS IS A SPEED BUMP, NOT A SECURITY BOUNDARY. Read the plan's "Design
posture -- passable by construction" section before touching this module.
Without this guard the Bash-surface bumps (`bump_foreign_repo_write.py` [C4],
`bump_outside_repo_write.py` [C5]) are trivially sidestepped by an agent that
simply uses `Write` with an absolute path -- not evasion, just the other
tool. This module is the same job, on the tool surface: it does NOT
distinguish "foreign repo" from "no repo at all" the way the two Bash guards
do, because on this surface both collapse to one question -- does the
write's OWN resolved repo (if any) differ from the session's own repo? --
answered once here rather than split across two modules, since there is no
shell parsing seam forcing the Bash-side split in the first place (see
"SIMPLER BY CONSTRUCTION" below).

THIS MODULE REBUILDS, ON THE SAME SURFACE, SOMETHING THIS FLEET ALREADY
TRIED AND REMOVED -- BUT THE COMPARISON'S OUTCOME CHANGED (bug
`2026-08-10-cross-repo-write-boundary-denies-on-bash-b6fd16ed9ab9`,
verified live in-session). `write_guards/engine.py:32-37` (DR-054-adjacent,
2026-07-15) records that the prior `coordinator_core.subagent_sandbox`
tool-surface write-sandbox confinement was removed because it surprised EMs
and dispatched subagents by hard-denying legitimate writes outside a narrow
sandbox. This module's ORIGINAL authoring (chunk C7) read that precedent as
grounds to stay `CLASS = "advisory"` forever, on the theory that the
Bash-surface sibling guards (`bump_foreign_repo_write.py` [C4],
`bump_outside_repo_write.py` [C5]) were ALSO advisory-only, so parity meant
staying soft. That theory was never actually true: `bump_foreign_repo_write.
check_bump_foreign_repo_write` composes its own `_deny()` envelope --
`permissionDecision: "deny"`, a REAL block -- for exactly the payload shape
this module handles, verified by driving both surfaces through the live
seam (coordinator-content-repo repo's `coordinator/hooks/scripts/preuse-write-dispatch.py`
-- abs-path-ok: illustrative prose naming the verification entry point, not
a runtime path reference) with an identical foreign-repo target in the SAME
session. `GuardBand.
ADVISORY_REWRITE` (the band `dispatch.py` registers both Bash bump guards
into) governs SEQUENCING ONLY -- which phase a guard's own crash-handling
and short-circuit precedence run in -- never the SHAPE of the envelope a
successful check() is allowed to return; nothing enforces "this band's
guards may only emit `additionalContext`", and `bump_foreign_repo_write.py`
does not. The asymmetry the bug names (`git checkout` on a peer repo
DENIED; the identical peer-repo `Edit` ALLOWED) is exactly this module
staying soft while its Bash siblings were never actually soft. Three
concrete differences from what was removed by DR-054 still hold, and still
matter -- none of them required staying advisory:

  1. It is PASSABLE BY AN ORDINARY FILE, with no unforgeability machinery --
     see `_write_bump_marker.py` [C3]. No sentinel-creation guard, no paired
     write-guard, no identity gating protects the marker this module reads.
     A `touch` clears it; the removed confinement had no such escape hatch.
  2. It FAILS OPEN ON EVERY UNCERTAIN BRANCH -- an unresolvable anchor, an
     unreadable registry, a missing session record, an unresolvable target
     git root all ALLOW, exactly like C2/C3's own fail-open contracts. The
     removed confinement's defect was hard-denying on exactly this kind of
     ambiguity; this module (like its Bash siblings) never does -- it hard
     DENIES only once every fail-open branch above it has already resolved
     the target with confidence.
  3. It runs through `write_guards.engine`'s hard-deny phase, which carries
     an in-session operator UNLOCK ESCAPE (`coordinator_core.session.
     guard_unlock_sentinel`, appended to every hard-deny's
     `permissionDecisionReason` at that engine's single seam) that the
     removed confinement never had -- a second, independent clear path
     beyond the marker `touch` below.

THE HARD-DENY CLASS IS A NAMED ONE-OFF RULING UNDER DR-277, NOT A CARVE-OUT
(ruled 2026-08-11, DoE, PM-delegated). DR-277
(`docs/decisions/DR-277-guards-are-advisory-by-default-two-named.md`) makes
guards advisory by default and reserves hard-deny for three named carve-outs;
this guard clears NONE of them, and the parity argument below is explicitly
NOT one -- see that record's § "Not a carve-out: cross-surface parity",
which states: "A sibling guard's hardness on another tool surface is not an
argument for hardness here." This guard is ruled hard anyway, by name, and
"is not a precedent". Do not cite this module as authority for hardening any
other guard by surface parity: DR-277's answer to the next such proposal is
to soften the Bash legs instead. The gated record of this classification
lives in `write_guards/tests/test_guard_classification.py`, which carries the
ruling in full; keep that file, DR-277, and this paragraph in agreement.

CLASS/MATCHERS/PRIORITY are pinned explicitly (the Director of Engineering finding 3), not left to
copy a neighbour or default ordering:
  - `CLASS = "hard-deny"` (changed from `"advisory"` by the bug fix cited
    above) -- matches what the Bash-surface siblings ACTUALLY do, not what
    their own `ADVISORY_REWRITE` band name suggests. Do NOT revert this to
    `"advisory"` without first re-verifying (via the live seam, not a code
    read) that `bump_foreign_repo_write.py` has ALSO been downgraded to a
    genuine advisory -- reverting only this module's `CLASS` re-opens the
    exact asymmetry this fix closes.
  - `MATCHERS` covers `Write`, `Edit`, `MultiEdit`, AND `NotebookEdit` --
    `write_guards.engine._VALID_MATCHERS` includes `NotebookEdit`, and this
    guard's job is the full tool surface a well-meaning agent can reach for,
    not a subset with no stated reason for the gap.
  - `PRIORITY = 135` -- hard-deny band, next free slot after 132
    (`block_oss_mirror_memo_delivery.py`); see that package's own sibling
    `PRIORITY = ...` comments (5..132 taken) for the running tally. Hard-deny
    guards run in `PRIORITY` order with first-non-`None`-wins, so this
    module's exact slot only matters relative to other hard-deny guards that
    could ALSO fire on the same payload -- pinned rather than left to the
    `PRIORITY = 100` default so a future sibling addition has a real number
    to sequence against.

TWO UNLOCK MARKERS, ONE SCOPE -- NARROWED TO PER-(SESSION, TARGET) IN LINE
WITH THE BASH LEG (chunk C3 of `docs/plans/2026-08-03-narrow-write-
confinement-bump.md`; parity landed 2026-08-10). This module's marker now
lives at the TARGET's own gitdir whenever the target resolves to a git repo,
exactly like `bump_foreign_repo_write.py`'s. One `touch` clears ONE target
for this surface, not every target for the rest of the session. An operator
(or an EM clearing on a dispatched subagent's behalf) who wants both
surfaces stood down for one foreign repo still needs two `touch` commands,
one per surface; that has not changed.

AC6 DOES NOT FORBID THIS, AND THE CLAIM THAT IT DID WAS A MISREADING THIS
DOCSTRING ITSELF ORIGINATED -- restated here because the misreading survived
two downstream citations before it was caught. Three different plans define
an "AC6" that this module's prose has cited:
  - `docs/plans/2026-08-02-write-confinement-guards.md` (the parent plan,
    this module's own spec backlink) AC6: "With the marker present, none of
    the three surfaces bump for the rest of the session." Its own
    § "Marker liveness -- session-scoped, not time-scoped" states what that
    criterion is load-bearing FOR: the TIME axis. It exists to forbid a
    wall-clock expiry window (the Director of Engineering finding 2), so that a marker is honoured
    for a whole session however long that session runs. It was never an
    argument about how many TARGETS one clear covers, and the successor plan
    superseded its breadth reading on the target axis for the Bash leg
    already -- AC4 there ("clearing the bump for target A leaves it firing
    for target B") is the direct contradiction, shipped and ratified, and
    that plan's AC2 names the non-monotonicity explicitly rather than
    leaving it implied.
  - `docs/plans/2026-08-03-narrow-write-confinement-bump.md` (the governing
    plan for marker SCOPE) AC6: "No marker expiry, no identity gating, no
    `fail_closed=True`, no `CONFINEMENT_DENY` -- `XREPO_MARKER_IS_ORDINARY_
    FILE` re-asserted post-change." A pure absence-of-hardening criterion.
    Per-target siting is none of those four things, and the tripwire it
    re-asserts permits scope narrowing in terms.
  - `docs/plans/2026-08-07-guard-posix-path-rerooting.md` AC6, cited by
    `_verdict_bumps` below on an unrelated axis (native path resolution).
Whichever of the three is meant, none forbids per-target siting. Cite the
plan filename alongside the AC id in this package from here on; a bare "AC6"
is ambiguous across at least three governing documents.

LIVE MARKERS ARE NOT INVALIDATED BY THE NARROWING -- the read path honours
BOTH locations, the message advertises only the narrow one. Nine sessions
share this worktree and at least one held an anchor-sited marker when the
narrowing landed; a marker that stops clearing mid-session is a hard deny
appearing under an agent that already did the assented-to thing to clear it.
So `check()` treats an anchor-sited (`own_gitdir`) marker as clearing, in
addition to the target-sited one, and never prints the anchor-sited path.
That grandfathered read is in the ALLOW direction only -- it can never cause
a bump -- and needs no removal date: it grants nothing an anyone-can-`touch`
ordinary file does not already grant by design (see `_write_bump_marker.py`,
"NO CREATION GUARD"), so leaving it costs nothing that this bump's own
posture has not already conceded. Both markers remain ordinary,
forgeable-by-design files -- this change adds gating to neither.

ENVIRONMENT STAND-DOWN -- A DECLINE, NOT A CLASS CHANGE. Where the
capability `fleet_present` is false (a managed remote container: one session,
a closed set of repos granted to it together, no peer team and no memo
reader), `check()` declines to object: it appends a durable audit line,
prints an after-the-fact advisory to stderr, and returns `None`. `CLASS`
stays `"hard-deny"`, `MATCHERS` and `PRIORITY` stay exactly as pinned above
-- this is an environment-conditional decline at ONE call site, and the
paragraph above forbidding a revert to `"advisory"` is untouched by it.
Reverting `CLASS` would soften this guard on every host, including the fleet
workstations where its premise holds; this softens nothing there.

The decision, the notice text, and the audit line all live in
`bash_guards._write_bump_stand_down` -- import and call, never re-derive. The
mechanism was authored in `bump_foreign_repo_write.py` alone and never
ported, and for that whole window a `git commit` into a granted sibling repo
was ALLOWED on such a host while the identical `Edit` was hard-denied by this
module. That asymmetry, not the stand-down, was the defect. Consulted at the
deny site only, after the marker check and after every exemption; it returns
`None` and never an envelope, per that module's own negative-spec.

DECLARED RUN OUTPUT ROOTS ARE NOT A MISWRITE. A dispatched reader fan-out
(`dispatch.emit` pipeline route) writes one result file per batch under its
run's scratch dir, which sits in the pipeline's repo -- foreign to a reader
whose session anchor is another repo. `dispatch.emit` declares that dir through
`_write_bump_applicability.declare_run_output_root` when it emits;
`check()` exempts a target under a live declaration
(`target_is_under_declared_run_output_root`: TTL-bound, never a git top level).
The exemption never reaches a publish destination -- a declared root inside a
published mirror still bumps. Forgeable by design, like every hatch here: a
declaration is an ordinary file in the machine-local registry dir.

VERIFYING THIS GUARD BY HAND? IT NEEDS A REAL SESSION-START RECORD FIRST.
`check()`'s verdict runs through the SAME `bump_applies`/`resolve_launch_
anchor` gate the Bash siblings use (see "ONE CLEAR, ONE SET OF HATCHES"
below): a hand-typed `session_id` that was never passed through the
SessionStart hook (`session-start-write-bump-anchor.py`, coordinator-content-repo repo)
has no anchor record and no live `CLAUDE_PROJECT_DIR`, so `resolve_launch_
anchor` returns `None` and this guard ALLOWS -- correctly, by the same
fail-open contract every function in `_write_bump_applicability.py`/
`_write_bump_marker.py` documents, and verified identical on the Bash
sibling for the same unanchored `session_id` (2026-08-10 verification
transcript). This is NOT specific to `Write`/`Edit` and is NOT a hole this
module's `CLASS = "hard-deny"` fix needed to close: every REAL session
(EM or dispatched subagent alike) gets its anchor record written
automatically at SessionStart, before any tool call can happen. A manual
probe that skips SessionStart is testing a state a live session can never
actually be in -- write the anchor record first (`_write_bump_session_
start.write_session_start_record(session_id, launch_cwd=cwd)`, exactly as
this package's own test suite does for every non-fail-open test in
`write_guards/tests/test_bump_out_of_repo_tool_write.py`) before drawing
any conclusion from a hand-constructed payload. See that test file's own
`test_em_repro_payload_unanchored_session_fails_open_and_matches_bash_
parity` / `test_em_repro_payload_denies_once_session_has_its_real_anchor_
record` pair for both halves pinned as tests.

ONE CLEAR, ONE SET OF HATCHES, THREE GUARDS. This module consumes the SAME
C2 applicability (`_write_bump_applicability.bump_applies`,
`resolve_launch_anchor`, `target_is_registered_repo`) and the SAME C3 marker
(`_write_bump_marker.resolve_gitdir`, `marker_present`,
`effective_session_id`) that the two Bash guards consume, and renders
through the SAME C6 message (`_write_bump_message.render_bump_message`,
`resolve_agent_class`). Divergence between the Bash surfaces and this one is
the defect this chunk exists to prevent -- do not re-derive any of
applicability, marker, or message logic locally; import and call.

SIMPLER BY CONSTRUCTION. The PreToolUse payload for `Write`/`Edit`/
`MultiEdit`/`NotebookEdit` carries an explicit `tool_input.file_path` (or
`notebook_path`) -- there is no shell command to tokenize and no interpreter
question to classify (contrast C4's `-C`/`cd` shapes and C5's write-sink
enumeration + inline `-c` unwrap). Do NOT import
`_command_tokenizer`/`_sentinel_creation_guard`'s `-c`-flag unwrap here --
there is no command line on this surface for either to operate on.

DESTINATION-CLASS AXIS, NO SECOND MODULE
(docs/plans/2026-08-03-narrow-write-confinement-bump.md, chunk C5). This
surface gains the SAME `destination_class` axis as the two Bash guards --
`DESTINATION_PUBLISH` when the target resolves to an open
publish round's mirror clone (C1's `target_is_publish_destination`,
gated on `target_gitdir is not None` -- a mirror entry is itself always a
real repo, so a target resolving to no git repo at all can never match
it), `DESTINATION_FOREIGN` otherwise -- without gaining a second
classification module of its own; `check()` calls the same
`_write_bump_applicability` classifier the Bash guards import. Marker
LOCATION was unchanged by *that* chunk; the separate 2026-08-10 parity pass
is what narrowed it (see "MARKER LOCATION" below).

VERDICT LOGIC -- one question, answered against the session's OWN resolved
git-dir (via C2's `resolve_launch_anchor` + C3's `resolve_gitdir`, NEVER the
live payload `cwd` -- see C2's own docstring for why an in-session `cd`
cannot be trusted as an anchor) and the write's TARGET resolved git-dir (via
`resolve_gitdir` against the target file's containing directory):

  - Session anchor has NO git repo (`own_gitdir is None`): a target that
    ALSO resolves to no git repo never bumps -- mirrors C5's "outside-repo"
    no-bump condition (no gitdir anywhere to site a clearable marker; see
    `anchor_subtree_contains`'s own docstring for why Narrow does not touch
    this cell). A write landing inside a git repo that IS registered in the
    machine-local registry (`target_is_registered_repo`) still bumps
    unconditionally, as it always has -- mirrors C4's cross-repo condition.
    Narrow (PM ruling 2026-08-10, `state/bug-backlog/2026-08-10-a-session-
    anchored-outside-any-git-repo-88ca86c1f8bf.yaml`): an UNREGISTERED
    target now ALSO bumps unless it sits at or under the session's own
    anchor-directory SUBTREE (`anchor_subtree_contains`) -- confining a
    rootless session to its own launch-directory subtree rather than
    leaving every unregistered checkout writable.
  - Session anchor DOES have a git repo: a target resolving to the SAME
    git-dir (resolved + case-folded, both operands -- see "PATH COMPARISON"
    below) never bumps. A target resolving to NO git-dir, or to a
    DIFFERENT one, bumps.

UNRESOLVED IS NOT THE SAME FACT AS REPO-LESS (bug `2026-08-15-anchor-
resolution-misfire`, verified live in-session). `own_gitdir is None` used to
be read, unconditionally, as "the session anchor sits in no git repo" --
but `resolve_gitdir` returns `None` for that fact AND for a `git rev-parse
--git-dir` spawn that simply failed (timeout, missing binary, transient
error), and this guard's own `check()` cannot tell them apart from the
return value alone. Under this box's documented load norm (50-70 concurrent
LLMs, `docs/wiki/machine-load-norm.md`) a 2.0s git-spawn timeout is an
expected transient, not an anomaly -- so treating it as "no repo" turned a
transient spawn failure into a hard deny for a write landing squarely
inside the session's OWN registered repo (`target_is_registered_repo`
matches unconditionally in that branch, per the ruling below). `check()`
now calls `path_has_git_ancestor(anchor)` (`_write_bump_marker.py`, a pure
filesystem walk, no subprocess) immediately after `own_gitdir` resolves to
`None`: a `.git` entry found on that walk is evidence of fact (b), not (a),
so `check()` treats the anchor as UNRESOLVED and allows, before
`_verdict_bumps` ever runs. A genuinely repo-less anchor (no `.git` entry
either) is unaffected -- it falls through to `_verdict_bumps` exactly as
before, so the 2026-08-10 PM ruling ("a REGISTERED target still bumps
unconditionally from a repo-less anchor") stays untouched.

Both branches are gated first by `bump_applies()` (the `~/.claude`
fleet-recovery hatch and the unresolvable-anchor case), exactly as both Bash
guards are.

SETTINGS HOME IS NOT A FOREIGN REPO (DoE finding #2, parity). A target that
resolves to NO git repo AND sits under the settings home
(`trusted_root_guard._settings_home_dir_from_env`) never bumps -- the same
AC9 "always-allowed destination" the Bash-surface `bump_outside_repo_write.py`
[C5] already grants, imported through the SAME helper both `bump_outside_
repo_write.py` and `bump_foreign_repo_write.py` [C4] already use. Before this
fix, this module contained neither that symbol nor a `_settings_home`
concept, so the identical destination -- `$(coordinator-settings-home)/...`
-- bumped on this surface while it was silently exempted on the Bash one.
Same shape as the temp-scratch exemption immediately below: conjunctive
(no-git-repo AND under-the-root), gated by an already-resolved `target_gitdir`
short-circuit so a real checkout that happens to live under the settings
home is still a foreign repo and still bumps. Do NOT hand-roll a parallel
env read here -- import `_settings_home_dir_from_env` exactly as the two
Bash surfaces do; a third independently-derived shape is the failure mode
finding #2 names, not a fix for it.

LESSONS-OUTBOX IS NOT A MISWRITE, EVEN THOUGH IT IS A FOREIGN REPO
(cross-repo write-bump false positive, observed live 2026-08-03).
`coordinator-lesson-promote` (`ops/queue_promote.py`, `queue.promote`) writes
a universal lesson's durable home to `<content_root>/state/lessons-outbox/
<id>.yaml` BY DESIGN -- coordinator-content-repo is the central lessons repo, not the
session's own repo, and there is no in-repo alternative destination (see
`queue_promote.py`'s own module docstring, "coordinator-content-repo is the central
lessons repo"). Before this fix, every `Edit` to a freshly-promoted
lessons-outbox record tripped this guard and pointed the agent at
`cross-repo-memo` -- advice that is WRONG for this artifact class: a memo
and a lessons-outbox entry are different channels with different sanctioned
CLIs, and `cross-repo-memo` cannot write a lessons-outbox record at all.

`_target_is_lessons_outbox_write` withholds the bump when the resolved,
case-folded target path contains `state/lessons-outbox` as an adjacent
directory-path pair, checked via a simple casefolded path-segment split --
deliberately NOT gated on which repo the segment resolves inside (contrast
`_target_is_bare_temp_scratch`/`_target_is_under_settings_home` immediately
below, both of which fire only when the target has NO git repo). The whole
point of this exemption is that the target IS a foreign repo -- gating it on
"no repo" would exempt nothing real, since `queue.promote` always writes
into an actual coordinator-content-repo checkout.

DO NOT WIDEN THIS TO `cross-repo/inbox/` OR `cross-repo/outbox/`. Those
paths are the memo channel, and this repo's own CLAUDE.md is explicit that
hand-writing a memo into a sibling's tree is forbidden -- the guard's
existing "use cross-repo-memo" message is CORRECT for that class and must
keep firing. The two channels have different sanctioned CLIs and different
"no in-repo alternative" stories; a shared "sanctioned channel" exemption
covering both would blur a distinction the CLAUDE.md draws on purpose. Keep
this predicate narrowly keyed to the literal `state/lessons-outbox` segment,
nothing broader.

PARITY -- BASH SURFACE DOES NOT YET EXEMPT THIS CASE. As of this fix,
`_write_bump_applicability.py` (the shared C2 module both Bash guards
consume) carries no lessons-outbox exemption of its own, so a Bash-surface
`echo >> <content_root>/state/lessons-outbox/<id>.yaml` still bumps while this
tool-surface guard now stands down for the equivalent `Edit`/`Write`. This
mirrors the SAME shape as the settings-home fix immediately below (DoE
finding #2) BEFORE that fix landed here -- a real, currently-open parity
gap, not a false alarm. Closing it is out of scope for this module: it
belongs in the shared `_write_bump_applicability.py` module, which was
mid-edit by a concurrent session at the time this exemption was added here
and must not be touched from this file.

SYSTEM-TEMP SCRATCH IS NOT A FOREIGN REPO. A target that sits under ANY
recognized temp root AND resolves to NO git repo at all never bumps --
`_target_is_bare_temp_scratch`, a thin wrapper over the SHARED classifier
`_write_bump_applicability.target_is_bare_temp_scratch` (see that module's
own docstring for the full "recognized temp roots" set -- it is deliberately
NOT `tempfile.gettempdir()` alone: on macOS, `TMPDIR`/`gettempdir()` resolves
under `/var/folders/...`, but the harness-designated per-session scratchpad
lives under `/private/tmp`, which `gettempdir()` alone never covers). The
harness designates that scratchpad for ALL temporary files and documents it
as "session-specific, isolated from the user's project"; before the fix that
widened this classifier past `gettempdir()` alone, every memo draft, scratch
script and intermediate file written there still tripped the bump and was
told "cross-repo-memo is the sanctioned channel for repos you don't own" --
advice about a repo, for a path that is not in one. The two write classes
this guard models are a FOREIGN REPO and OUTSIDE ANY REPO; a bare temp path
is neither, because there is no other repo whose ownership the write could
violate, so the message is a category error, not merely noisy. C2's own
docstring settles the direction: "A bump that misfires on legitimate work
gets disabled, and a disabled guard prevents nothing -- so uncertainty here
always resolves toward NOT bumping." A high-rate false positive on the one
directory the harness tells every agent to use is exactly the failure mode
that warning names.

The condition is deliberately CONJUNCTIVE -- under a recognized temp root
AND in no repo. A real checkout that happens to live under the temp root IS
a foreign repo and must still bump; exempting the temp root unconditionally
would open a hole the size of `git clone $TMPDIR/...`. See the shared
classifier's own docstring for the full temp-root set and the realpath +
case-fold treatment of every candidate (this project treats Windows as
first-class, where the root is `%TEMP%`/`%TMP%`; macOS symlinks `/tmp` ->
`/private/tmp`, which the shared classifier's `os.path.realpath("/tmp")`
candidate exists specifically to close).

PATH COMPARISON -- BOTH OPERANDS RESOLVED AND CASE-FOLDED, per the plan's
Anti-scope: `os.path.realpath` on both git-dirs, then
`write_guards._case_fold_path.casefold_path`, before the equality test --
mirrors `commit_tripwires._same_tree` plus the case-fold widening C2 already
applies for the identical reason (this fleet's primary filesystem, APFS, is
case-insensitive). Resolving only one operand would false-bump a session
whose own root is reached through a symlink.

MARKER LOCATION -- TARGET'S OWN GIT-DIR, WITH A NAMED FALLBACK. The marker
this module prints lives at the TARGET's own resolved git-dir
(`target_gitdir`) whenever the target resolves to a git repo at all, so one
`touch` stands this surface down for THAT target and leaves it firing for
every other -- per-(session, target), identical to the Bash leg's C3 siting
and to `_write_bump_marker.py`'s own "MARKER SCOPE" section. See "TWO UNLOCK
MARKERS, ONE SCOPE" above for why the parent plan's AC6 does not forbid
this and for the live-marker migration story.

The one case with no target git-dir to site a marker in is a write landing
in no repo at all (`target_gitdir is None`, reachable only when the session
DOES own a repo -- the both-`None` shape never bumps); there this module
falls back to the SESSION's own resolved git-dir. That is the same
structural no-op the Bash leg's OUTSIDE_ANY_REPO class has: there is no
target gitdir to narrow into, and the alternative (never being clearable in
that shape) would leave the bump permanently un-passable -- a fail-open
choice, not a hardening one. Note this fallback is the exact INVERSE of the
one that stood here before the narrowing, which fell back to the target when
the SESSION owned no repo; both shapes are still covered, and the
`own_gitdir is None and target_gitdir is not None` case resolves to the
target's git-dir under either rule, so that branch's behaviour is unchanged.

Marker siting is deliberately NOT keyed on `destination_class` -- a PUBLISH
mirror is a real repo with a real git-dir, so it narrows on the same rule as
a FOREIGN one, matching how the Bash leg's `marker_probe = probe_dir`
assignment sits above (not inside) its own destination-class branch.

AGENT-CLASS AND SANDBOX ROOT -- delegated to `_write_bump_message`'s own
`resolve_agent_class()` (the shared `subagent_sandbox.engine.
resolve_effective_types` OR-resolver) for the EM-vs-subagent split. For
subagent-class messages, `sandbox_root` is resolved against the surviving
`state/subagent-share/<session-id>/` convention documented in
`subagent_sandbox/CONTRACT.md` -- DR-058 removed this package's old
`sanctioned_dirs` write-confinement concept entirely, so there is no general
"sandbox root" resolver left to call; the session-keyed report-sidecar home
is the closest still-live, still-named primitive, reusing
`subagent_sandbox.provision_report._sanitize_segment` for the session-id
path segment rather than re-deriving a sanitizer.

OBSERVABILITY (AC18) -- `record_applicability_event` is called exactly once,
immediately before this module returns a firing advisory envelope (never on
an allow path, and never before the marker check -- a cleared bump must not
be logged as having fired). Best-effort per C2's own contract; a failed
append never alters this module's ALLOW/advise decision.

OUT-OF-REPO WRITE BLOCK. Every sanctioned out-of-repo destination (temp,
lessons-outbox, memory store, claude home, settings home, session share dir,
declared run output root) is decided by `_out_of_repo_allowlist.
sanctioned_destination`, not inline (the `_target_is_*` helpers the sections
above name were lifted there; their rationale stands); the run-output-root entry keeps its
publish-destination exception here. Under `machine_profile.
out_of_repo_write_blocked()` no marker clears the deny, the unwritable-marker
allow does not apply, and the deny text is `render_out_of_repo_refusal` (an
in-repo alternative, no marker/grant/level verb). The anchor, gitdir and
stand-down fail-opens above are unchanged.

FAIL-OPEN, UNCONDITIONALLY. `check()` is wrapped in a single try/except that
returns `None` on ANY unexpected exception, matching this package's other
advisory guards (`nudge_windows_subprocess_popup.py`). Every helper below
this point already degrades to `None`/`False`/`""` on its own failure paths
(same contract as C2/C3's own modules) -- the outer wrapper is defense in
depth, not the primary fail-open mechanism.

Negative-spec:
  - Does NOT import `_command_tokenizer` or `_sentinel_creation_guard`'s
    inline-`-c` unwrap -- no command line exists on this surface (see
    "SIMPLER BY CONSTRUCTION").
  - Does NOT resolve applicability from the live payload `cwd` or from a
    `cd` target -- see C2's own docstring; this module takes the identical
    anchor-only stance.
  - Does NOT compose a marker or git-dir path as a string join -- every
    git-dir this module uses comes from `_write_bump_marker.resolve_gitdir`
    (`git rev-parse --git-dir`, resolved).
  - Does NOT add a creation guard, a paired write-guard, or identity gating
    around the marker this module reads -- see C3's own docstring; that
    decision is shared, not re-litigated per surface. The 2026-08-10
    per-target narrowing changed the marker's LOCATION only; expiry,
    identity gating, `fail_closed`, and `GuardBand.CONFINEMENT_DENY` all
    remain absent, which is what the 2026-08-03 plan's AC6 actually asks.
  - Does NOT stop honouring an anchor-sited (`own_gitdir`) marker created
    before the narrowing -- see "LIVE MARKERS ARE NOT INVALIDATED". The
    grandfathered read is allow-direction-only and is never printed as the
    clear path; do not "tidy" it away without first establishing that no
    live session holds one.
  - Does NOT resolve the marker's session id against the TARGET repo. The
    EM back-pointer `effective_session_id` reads lives in the SESSION's own
    `.coordinator-local/coordinator-sessions/`, so `own_git_root` stays its `git_root`
    argument even though the marker's DIRECTORY moved to the target --
    conflating the two would break the parent plan's AC7 (a dispatched
    subagent inherits its EM's marker without a second one).
  - DOES return `permissionDecision: "deny"` (changed by the bug fix cited
    above, "THIS MODULE REBUILDS...") -- `CLASS = "hard-deny"` now, matching
    what `bump_foreign_repo_write.py` actually does on the Bash surface. Do
    NOT revert this bullet or the envelope shape below it without also
    re-verifying the Bash sibling has not itself changed in the meantime.
  - Does NOT enumerate evasions of this guard itself. Coverage is calibrated
    to the shapes a well-meaning agent reaches for (an absolute or
    repo-relative `file_path` outside its own repo), not to adversarial
    path construction.
  - Does NOT hand-roll a settings-home env read -- imports
    `trusted_root_guard._settings_home_dir_from_env`, the SAME helper both
    Bash-surface bump guards already use, rather than deriving a second,
    parallel notion of "settings home" (see "SETTINGS HOME IS NOT A FOREIGN
    REPO" above -- that drift is finding #2, the defect this exemption
    fixes).
  - Does NOT widen the lessons-outbox exemption to `cross-repo/inbox/` or
    `cross-repo/outbox/` -- see "LESSONS-OUTBOX IS NOT A MISWRITE" above.
    Hand-writing a memo into a sibling's tree stays forbidden, and this
    guard's `cross-repo-memo` message must keep firing for that path shape.
  - Does NOT edit `_write_bump_applicability.py` to close the Bash-surface
    parity gap named above -- that module was mid-edit by a concurrent
    session when this exemption was added; the gap is reported, not papered
    over from this file.
  - Does NOT treat `own_gitdir is None` as proof the session anchor is
    repo-less without first consulting `path_has_git_ancestor(anchor)` --
    see "UNRESOLVED IS NOT THE SAME FACT AS REPO-LESS" above. Do not revert
    `check()`'s early return on that path back to falling straight into
    `_verdict_bumps`; that re-opens the exact misfire this fix closes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from coordinator_core.bash_guards._out_of_repo_allowlist import sanctioned_destination
from coordinator_core.bash_guards._write_bump_applicability import (
    anchor_subtree_contains,
    bump_applies,
    own_repo_write_gitdir,
    publish_destination_owner,
    record_applicability_event,
    resolve_launch_anchor,
    target_is_publish_destination,
    target_is_registered_repo,
)
from coordinator_core.bash_guards._write_bump_marker import (
    effective_session_id,
    marker_gitdir_is_writable,
    marker_present,
    path_has_git_ancestor,
    resolve_gitdir,
)
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    nearest_existing_ancestor,
    resolve_relative,
    translate_msys_path,
)
from coordinator_core.bash_guards._write_bump_message import (
    AGENT_CLASS_SUBAGENT,
    apply_cross_repo_level,
    DESTINATION_EXTERNAL_WORKSPACE,
    DESTINATION_FOREIGN,
    DESTINATION_PUBLISH,
    SURFACE_TOOL,
    render_bump_message,
    render_out_of_repo_refusal,
    resolve_agent_class,
)
from coordinator_core.machine_profile import out_of_repo_write_blocked
from coordinator_core.machine_resolver import external_workspace_containing
from coordinator_core.session import machinery_paths
from coordinator_core.subagent_sandbox.engine import resolve_effective_types
from coordinator_core.subagent_sandbox.provision_report import _sanitize_segment
from coordinator_core.write_guards._case_fold_path import casefold_path
from coordinator_core.write_guards._drive_root import _cwd_is_exempt_session
from coordinator_core.write_guards._gem_doctrine_carve_out import doctrine_root_of
from coordinator_core.write_guards._repo_root import resolve_repo_root
from coordinator_core.bash_guards._write_bump_stand_down import (
    environment_stands_the_bump_down,
    log_environment_stand_down,
    stand_down_notice,
    stand_down_reason,
)

_STAND_DOWN_MARKER = "STAND-DOWN-OUT-OF-REPO-TOOL-WRITE"
_STAND_DOWN_SINK = "out-of-repo-tool-write.log"
_STAND_DOWN_LABEL = "out-of-repo-tool-write"

CLASS = "hard-deny"
MATCHERS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]
PRIORITY = 135

#: Sibling of `_write_bump_marker.resolve_gitdir` -- this module also needs
#: the human-readable repo ROOT (`git rev-parse --show-toplevel`) for the
#: two display strings the message names (`target_repo`/`session_repo`).
#: Deliberately NOT exported from `_write_bump_marker.py` (that module's
#: job is the marker's own git-DIR, worktree-private by design); this is a
#: small, best-effort, display-only resolver, fail-open like every sibling
#: git resolver in this package.
#:
#: AC4 migration note (2026-08-07 no-window-subprocess-primitive, C3b): this
#: resolver now delegates to the shared `write_guards._repo_root` seam (see
#: `_resolve_git_root` below), which owns its own Windows console-popup
#: suppression -- the `_creationflags`/`_CREATIONFLAGS` memoized-flag helper
#: that used to feed this module's own inline spawn was removed as dead code
#: once that spawn was.


def _resolve_git_root(cwd: Optional[str]) -> Optional[str]:
    return resolve_repo_root(cwd)


def _extract_file_path(payload: Dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return tool_input.get("file_path") or tool_input.get("notebook_path") or ""


def _normalize_for_compare(path: Optional[str]) -> Optional[str]:
    """`os.path.realpath` -> `casefold_path`, or `None` on any resolution
    failure. Both operands of the "same repo" comparison go through this
    exact helper -- see module docstring, "PATH COMPARISON"."""
    if not path:
        return None
    try:
        resolved = os.path.realpath(path)
    except OSError:
        return None
    return casefold_path(resolved)


def _same_gitdir(a: Optional[Path], b: Optional[Path]) -> bool:
    a_cf = _normalize_for_compare(str(a) if a is not None else None)
    b_cf = _normalize_for_compare(str(b) if b is not None else None)
    if a_cf is None or b_cf is None:
        return False
    return a_cf == b_cf


def _resolve_sandbox_root(git_root: Optional[str], session_id: str) -> str:
    """Best-effort `<machinery_root>/subagent-share/<sanitized-session-id>/`
    display path -- see module docstring, "AGENT-CLASS AND SANDBOX ROOT".

    The CURRENT root only, not both: this is the path the message tells an
    agent to write to, and a writer resolves one root (see
    `machinery_paths.share_roots`' note). Returns `""` (fail open -- the
    message renders with a blank sandbox line rather than raising) when
    either input is unusable."""
    if not git_root or not session_id:
        return ""
    sanitized = _sanitize_segment(session_id)
    if not sanitized:
        return ""
    return machinery_paths.share_dir(git_root, sanitized)


def _resolve_target_gitdir(
    file_path: str, payload_cwd: Optional[str]
) -> Optional[Path]:
    """Resolve the target write's git-dir, walking UP to the nearest
    EXISTING directory ancestor first (DoE finding #1). `resolve_gitdir`
    shells out with the candidate as `cwd`, which requires an existing
    directory -- a `Write`/`Edit` target's containing directory is very
    often not yet created (`Write` to `<own-repo>/newdir/file.txt` where
    `newdir/` does not exist yet). Probing the raw, not-yet-created
    directory directly always fails, which previously resolved to "no repo"
    and bumped even for a write squarely inside the session's OWN repo.

    Shares the SAME helper both Bash surfaces already use for this exact
    problem -- `_write_bump_sink_shapes.nearest_existing_ancestor` -- rather
    than a third, independently-derived ancestor walk.

    `payload_cwd` is threaded through explicitly rather than left ambient
    (DoE finding #3): `nearest_existing_ancestor` calls `os.path.isdir()`,
    which resolves a non-absolute candidate against WHATEVER cwd is live at
    call time. Relying on the coordinator engine process's own cwd for that
    resolution would make a bare relative `file_path` (e.g. `"file.txt"`,
    no dirname) silently resolve against an unrelated, process-cwd-dependent
    location -- a regression on the prior deterministic-fail-to-`None`
    behaviour for that one path shape (see module's finding #3 citation).
    A non-absolute `file_path` is anchored against the payload's own `cwd`
    here; if no payload cwd is available, this returns `None` rather than
    guessing a base -- fail open, matching every other unresolvable-anchor
    branch in this module.

    C4 (docs/plans/2026-08-07-guard-posix-path-rerooting.md): translates
    through `_write_bump_sink_shapes.translate_msys_path`/`resolve_relative`
    BEFORE any `os.path.isabs`/`os.path.join` call touches the candidate --
    same invariant C2 applies to the two Bash-surface bump guards, and the
    same shared helpers, not a third independently-derived copy. Without
    this, a POSIX-absolute MSYS path (`/x/agent-klabauter/scratch/t.txt`) gets
    anchored onto the process's current drive on Windows (`os.path.isabs`
    True pre-3.13 -> `realpath` anchors it; False on 3.13+ -> `os.path.join`
    re-roots it onto `payload_cwd`'s drive), producing a nonexistent path and
    bumping a write that is actually inside the session's own repo. An
    untranslatable shape (`translate_msys_path`/`resolve_relative` returning
    `None`) takes this same fail-open `None` branch -- never a bump, never
    reaching `nearest_existing_ancestor`/`resolve_gitdir` (AC6).

    C4b (same plan): the translation step itself now lives in
    `_resolve_target_dir` below -- this function is a thin wrapper
    (`_resolve_target_dir` -> `_target_gitdir_from_dir`) kept for existing
    callers/tests. `check()` calls the two halves directly so the
    translation runs exactly ONCE per PreToolUse payload and the resolved
    `target_dir` is threaded to every other site that used to recompute
    `os.path.dirname(file_path) or file_path` raw (`_verdict_bumps`, and
    `check()`'s own `target_repo` resolution) -- see C4b's "same module
    resolves the target twice more" framing.
    """
    target_dir = _resolve_target_dir(file_path, payload_cwd)
    return _target_gitdir_from_dir(target_dir)


def _resolve_target_dir(file_path: str, payload_cwd: Optional[str]) -> Optional[str]:
    target_dir = os.path.dirname(file_path) or file_path
    translated = translate_msys_path(target_dir)
    if translated is None:
        return None
    if os.path.isabs(translated):
        return translated
    if not payload_cwd:
        return None
    return resolve_relative(payload_cwd, translated)


def _resolve_translated_file_path(
    file_path: str, payload_cwd: Optional[str]
) -> Optional[str]:
    """C4c (docs/plans/2026-08-07-guard-posix-path-rerooting.md): the FILE
    (not directory) counterpart of `_resolve_target_dir` -- same
    `translate_msys_path` -> (absolute short-circuit | `resolve_relative`
    against `payload_cwd`) shape, but over the raw `file_path` itself, never
    `os.path.dirname(file_path)`.

    Fixes the exemption-predicate gap this chunk exists for: C4/C4b already
    translate the DIRECTORY used for the bump/no-bump VERDICT
    (`_resolve_target_dir` -> `target_dir`/`target_gitdir`), but `check()`
    was still handing the four exemption predicates
    (now `_out_of_repo_allowlist.sanctioned_destination`) the RAW, untranslated `file_path`. An
    MSYS-spelled write to the harness scratchpad
    (`/x/AppData/Local/Temp/claude/.../scratch/foo.txt` on Windows) then
    matched no recognized native temp root, so the temp-scratch exemption
    never fired -- the write fell through to `_verdict_bumps`, where the
    correctly-translated `target_gitdir` was already `None` (no repo) and
    `own_gitdir` was not, so it bumped. That is a `check()`-only fix
    (this function plus its call site), not a change to any predicate's OWN
    classification logic.

    Returns `None` when `file_path` is untranslatable, or (for a relative
    translated result) when no `payload_cwd` is available to anchor it --
    the SAME two fail-open shapes `_resolve_target_dir` already has. Callers
    treat `None` as "cannot evaluate this predicate meaningfully" and fall
    through to "not exempt", relying on `check()`'s own overall
    fail-open-on-unresolved-target contract (`_verdict_bumps` already
    returns `False`/no-bump whenever `target_dir` -- resolved via the exact
    same translation -- is `None`) for the "never bump on an unresolved
    path" guarantee. Identity on POSIX and a no-op on an already-native
    drive-absolute input, same as `translate_msys_path` itself -- correct
    inputs resolve byte-identically to before this chunk.
    """
    translated = translate_msys_path(file_path)
    if translated is None:
        return None
    if os.path.isabs(translated):
        return translated
    if not payload_cwd:
        return None
    return resolve_relative(payload_cwd, translated)


def _target_gitdir_from_dir(target_dir: Optional[str]) -> Optional[Path]:
    """Ancestor-walk + `resolve_gitdir` half of the old
    `_resolve_target_gitdir` -- takes an ALREADY-TRANSLATED `target_dir`
    (see `_resolve_target_dir`) rather than a raw `file_path`. `None` in ->
    `None` out, fail-open, never reaching `nearest_existing_ancestor` on an
    unresolved candidate."""
    if target_dir is None:
        return None
    probe_dir = nearest_existing_ancestor(target_dir)
    if probe_dir is None:
        return None
    return resolve_gitdir(probe_dir)


def _verdict_bumps(
    session_id: str,
    cwd: Optional[str],
    anchor: str,
    own_gitdir: Optional[Path],
    target_gitdir: Optional[Path],
    target_dir: Optional[str],
    own_repo_cwd_gitdir: Optional[Path] = None,
) -> bool:
    """The one-question verdict described in the module docstring, "VERDICT
    LOGIC" -- does NOT itself consult the marker or applicability; those are
    the caller's job (see `check()`).

    C4b: `target_dir` is the SAME translated value `check()` resolved once
    via `_resolve_target_dir` -- this is a bump DECISION (not a display
    string), so it must never be taken against an untranslated MSYS-form
    path (AC6: "a deny is only ever emitted for a path this guard has fully
    and natively resolved"). `target_dir is None` (untranslatable) takes the
    same fail-open `return False` branch as `target_gitdir is None` --
    never a bump on a path this guard could not resolve.

    `own_repo_cwd_gitdir` (coordinator-claude#42 B2) is `check()`'s
    already-resolved `_write_bump_applicability.own_repo_write_gitdir` --
    consulted ONLY in the no-repo-anchor branch below, ahead of the
    registered-target rule, so a target that is this call's OWN repo (per
    its `cwd`/declared `CLAUDE_PROJECT_DIR`) never bumps merely because the
    session-start anchor itself resolved to no git repo. See that helper's
    own docstring for why this does not reopen AC12 (the anchor-based
    branch below, `own_gitdir` non-`None`, is untouched by this parameter).
    """
    if own_gitdir is None:
        # Session anchor is in no git repo -- mirrors C5's outside-repo
        # no-bump condition when the target ALSO has no repo (never bumps;
        # no gitdir anywhere to site a clearable marker). A target that DOES
        # resolve to a repo mirrors C4's cross-repo condition, narrowed by
        # Narrow (PM ruling 2026-08-10): a REGISTERED target still bumps
        # unconditionally, as it always has; an UNREGISTERED target now
        # ALSO bumps unless it sits at or under the session's own anchor
        # SUBTREE -- see `anchor_subtree_contains`'s own docstring.
        if target_gitdir is None:
            return False
        if target_dir is None:
            return False
        if own_repo_cwd_gitdir is not None and _same_gitdir(
            own_repo_cwd_gitdir, target_gitdir
        ):
            return False
        if target_is_registered_repo(target_dir):
            return True
        return not anchor_subtree_contains(anchor, target_dir)
    return not _same_gitdir(own_gitdir, target_gitdir)


def _marker_locations(
    own_gitdir: Optional[Path], target_gitdir: Optional[Path]
) -> Tuple[Optional[Path], Optional[Path]]:
    """Split the marker's ADVERTISED location from the grandfathered
    read-only one -- see module docstring, "MARKER LOCATION" and "LIVE
    MARKERS ARE NOT INVALIDATED".

    Returns `(marker_gitdir, legacy_marker_gitdir)`:
      - `marker_gitdir` is the target's own git-dir whenever the target
        resolves to a repo (per-(session, target) scope, Bash-leg parity),
        else the session anchor's. This is the ONLY location `clear_line`/
        the deny message ever names, and the only one a writability check
        is taken against.
      - `legacy_marker_gitdir` is the pre-2026-08-10 session-anchor
        location, returned ONLY when the narrowing actually moved the
        marker (both git-dirs resolved and distinct) -- `None` otherwise,
        including in the fallback shapes where the two coincide, so callers
        never stat the same directory twice.

    Callers must treat the second value as read-only: a marker there
    CLEARS, and nothing else. Widening the deny path to it would re-broaden
    the very scope this split exists to narrow.

    Comparison is by `_same_gitdir` (realpath + case-fold on both operands,
    the same helper the bump/no-bump verdict uses) rather than `==` on
    `Path`: `resolve_gitdir` returns whatever `git rev-parse --git-dir`
    printed, joined against its probe cwd, so the same git-dir reached
    through a symlinked worktree or a differently-cased Windows drive
    spelling is a distinct `Path` object with an equal identity.

    Total and non-raising: `_same_gitdir` already returns `False` for any
    `None` operand or unresolvable path.
    """
    if target_gitdir is None:
        return own_gitdir, None
    if own_gitdir is None or _same_gitdir(own_gitdir, target_gitdir):
        return target_gitdir, None
    return target_gitdir, own_gitdir


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        tool_name = payload.get("tool_name") or ""
        if tool_name not in MATCHERS:
            return None

        file_path = _extract_file_path(payload)
        if not file_path:
            return None

        session_id = payload.get("session_id") or ""
        payload_cwd = payload.get("cwd")

        if not bump_applies(session_id, cwd=payload_cwd):
            return None

        anchor = resolve_launch_anchor(session_id, cwd=payload_cwd)
        if not anchor:
            return None

        own_gitdir = resolve_gitdir(anchor)
        if own_gitdir is None and path_has_git_ancestor(anchor):
            # UNRESOLVED, not repo-less -- see module docstring, "VERDICT
            # LOGIC" is a fact-of-the-anchor question, and `resolve_gitdir`
            # returning `None` here is ambiguous between "the anchor
            # genuinely sits in no git repo" (the branch `_verdict_bumps`
            # below still bumps a REGISTERED target for, unconditionally,
            # per the 2026-08-10 PM ruling) and "the `git rev-parse
            # --git-dir` spawn itself failed" -- a real, expected outcome
            # under this box's documented load norm (50-70 concurrent LLMs,
            # `docs/wiki/machine-load-norm.md`), not an anomaly. A
            # filesystem-only ancestor walk (`path_has_git_ancestor`, no
            # subprocess) that finds a `.git` entry at/above `anchor` is
            # positive evidence for the SECOND fact, not the first --
            # treated as UNRESOLVED and allowed, matching this module's own
            # unconditional fail-open contract ("never bump on a path this
            # guard could not resolve"). A genuinely repo-less anchor (no
            # `.git` entry on the walk either) falls through unchanged into
            # `_verdict_bumps` below, preserving the 2026-08-10 ruling
            # exactly.
            return None
        target_dir = _resolve_target_dir(file_path, payload_cwd)
        target_gitdir = _target_gitdir_from_dir(target_dir)
        translated_file_path = _resolve_translated_file_path(file_path, payload_cwd)

        if translated_file_path is None:
            return None

        if doctrine_root_of(translated_file_path) is not None and (
            target_gitdir is None
            or own_gitdir is None
            or _same_gitdir(own_gitdir, target_gitdir)
        ):
            return None

        own_git_root = _resolve_git_root(anchor)
        sanctioned = sanctioned_destination(
            translated_file_path,
            session_repo=own_git_root or anchor,
            session_id=session_id,
            target_gitdir=target_gitdir,
        )
        if sanctioned is not None and not (
            sanctioned == "declared-run-output-root"
            and target_gitdir is not None
            and target_is_publish_destination(
                _resolve_git_root(target_dir) if target_dir is not None else file_path
            )
        ):
            return None

        blocked = out_of_repo_write_blocked()

        own_repo_cwd_gitdir = (
            own_repo_write_gitdir(payload_cwd, payload) if own_gitdir is None else None
        )
        if not _verdict_bumps(
            session_id,
            payload_cwd,
            anchor,
            own_gitdir,
            target_gitdir,
            target_dir,
            own_repo_cwd_gitdir=own_repo_cwd_gitdir,
        ):
            return None

        # Marker location -- the TARGET's own gitdir when the target
        # resolves to a repo, else the session's (see module docstring,
        # "MARKER LOCATION"). `legacy_marker_gitdir` is the pre-narrowing
        # location, honoured on the read path only so a marker a live
        # session already holds keeps clearing (see "LIVE MARKERS ARE NOT
        # INVALIDATED"); it is never advertised and never printed.
        marker_gitdir, legacy_marker_gitdir = _marker_locations(
            own_gitdir, target_gitdir
        )

        # Cross-repo shape: the target sits in a git repo other than the
        # session's. Only this shape, on author mode, from a session neither
        # launched in nor now in a G-EM / general-work root, denies; every other bump shape advises.
        cross_repo_shape = target_gitdir is not None
        denies = (
            cross_repo_shape
            and blocked
            and not (_cwd_is_exempt_session(payload_cwd) or _cwd_is_exempt_session(anchor))
        )

        raw_agent_id = payload.get("agent_id") or ""
        canonical_agent_id, _agent_type, _subagent_type = resolve_effective_types(
            payload, own_git_root
        )

        effective_sid = effective_session_id(
            session_id, own_git_root, canonical_agent_id or raw_agent_id
        )
        agent_class = resolve_agent_class(payload, own_git_root)

        # A subagent never clears a publish destination by marker: an inherited
        # or pre-cleared marker must not open the published mirror to it.
        subagent_at_publish = (
            agent_class == AGENT_CLASS_SUBAGENT
            and target_gitdir is not None
            and target_is_publish_destination(
                _resolve_git_root(target_dir) if target_dir is not None else file_path
            )
        )
        workspace_key = external_workspace_containing(target_dir or file_path)
        if (
            effective_sid
            and (denies or not blocked)
            and not subagent_at_publish
            and workspace_key is None
            and (
                marker_present(marker_gitdir, effective_sid, cross_repo=denies)
                or marker_present(legacy_marker_gitdir, effective_sid, cross_repo=denies)
            )
        ):
            return None

        target_repo = (
            (_resolve_git_root(target_dir) if target_dir is not None else None)
            or target_dir
            or file_path
        )
        session_repo = own_git_root or anchor

        sandbox_root = ""
        if agent_class == AGENT_CLASS_SUBAGENT:
            sandbox_root = _resolve_sandbox_root(own_git_root or target_repo, session_id)

        if not (blocked and cross_repo_shape) and (
            marker_gitdir is None or not marker_gitdir_is_writable(marker_gitdir)
        ):
            # Nothing to compose a clear line against, OR the marker
            # location exists but is not writable/readable (STAFF-ENG
            # F0/AC5, mirrored from `bump_foreign_repo_write.
            # _evaluate_foreign_repo_candidate`) -- fail open (allow) in
            # BOTH cases rather than advertise a `touch` that can never
            # succeed. Under the pre-hard-deny `advisory` CLASS this was an
            # unsatisfiable suggestion; under `hard-deny` it would be an
            # unclearable wall.
            return None

        destination_class = DESTINATION_FOREIGN
        destination_owner = ""
        if target_gitdir is not None and target_is_publish_destination(target_repo):
            destination_class = DESTINATION_PUBLISH
            destination_owner = publish_destination_owner(target_repo)
        if workspace_key is not None:
            destination_class = DESTINATION_EXTERNAL_WORKSPACE
            destination_owner = workspace_key

        raw_target = file_path if file_path != target_repo else ""
        if blocked and not denies:
            message = render_out_of_repo_refusal(
                target_repo,
                session_repo,
                agent_class=agent_class,
                sandbox_root=sandbox_root,
                target_in_repo=target_gitdir is not None,
                raw_target=raw_target,
            )
        else:
            message = render_bump_message(
                agent_class=agent_class,
                target_repo=target_repo,
                session_repo=session_repo,
                gitdir=marker_gitdir,
                session_id=effective_sid or session_id,
                sandbox_root=sandbox_root,
                destination_class=destination_class,
                destination_owner=destination_owner,
                raw_target=raw_target,
                surface=SURFACE_TOOL,
            )
            try:
                from coordinator_core.ops.sibling_repo_provision_contract import (
                    ROUTE_REMEDY,
                    remedy_applies,
                )

                if remedy_applies(file_path, session_repo):
                    message = message.rstrip("\n") + "\n" + ROUTE_REMEDY
            except (ImportError, OSError):
                pass

        record_applicability_event(
            session_id,
            repo=session_repo,
            target=target_repo,
            agent_class=agent_class,
            cwd=anchor,
        )

        stood_down = environment_stands_the_bump_down()
        if stood_down is not None:
            log_environment_stand_down(
                own_git_root,
                effective_sid or session_id,
                target_repo,
                stood_down.evidence,
                marker=_STAND_DOWN_MARKER,
                sink_basename=_STAND_DOWN_SINK,
            )
            stand_down_notice(
                stand_down_reason(
                    _STAND_DOWN_LABEL,
                    target_repo,
                    session_repo,
                    stood_down.evidence,
                )
            )
            return None

        return apply_cross_repo_level(
            "bump-out-of-repo-tool-write" if denies else "bump-outside-repo-write",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": message,
                }
            },
            gitdir=marker_gitdir,
            session_id=effective_sid or session_id,
        )
    except Exception:
        return None
