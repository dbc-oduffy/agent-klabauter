"""coordinator_core.bash_guards.block_subagent_destructive_action -- Python
engine-ification of DoE's retired
``coordinator/hooks/scripts/block-subagent-destructive-action.sh`` PreToolUse
hook (deleted 2026-07-16, DoE ``2f8b8450``; fold-candidate #3 of 5, W3a
recipe section (b)).

This is a faithful engine-ification, not a redesign: it ports the reference
hook's TWO-LAYER CLASSIFIER, deny conditions, ordering, and deny-reason text
byte-for-byte. Any behavior gap noticed while porting is a finding to surface,
not a fix to silently apply here.

Origin incident (2026-07-13): a review-integrator subagent, detecting its own
mis-scoped commit on a shared work/* branch, "repaired history" with
git stash + git rebase -i + git stash pop. The dropped commit held a SIBLING
agent's entire feature. This guard EM-LOCKS the destructive-action class
(git history-rewrite/working-tree-clobber, recursive rm, recursive
chmod/chown) when the caller is a subagent, leaving the EM main-loop
unaffected.

TWO-LAYER CLASSIFIER:
  Layer 1 -- dangerous-surface detection. v2 scope (this change, item 23 of
    docs/plans/2026-09-26-inbox-blitz-agent-klabauter-fixes-doe-thread.md, closing
    deferred D2 from cross-repo/archive/2026-09-23-coordinator-content-repo-em-destructive-
    action-v2-gap-still-open.md): git + rm + chmod/chown -R (v1, unchanged)
    PLUS three named v2 surfaces -- docker, kill/pkill, and a fixed set of
    DB-client binaries (psql/mysql/mariadb/sqlite3). Each of the three is a
    NAMED matcher class, not a widening of the default-deny-with-allowlist
    posture below to those surfaces -- see `_evaluate_docker_surface`/
    `_evaluate_kill_surface`/`_evaluate_dbclient_surface` for what each one
    actually denies. A command touching none of the v1+v2 surfaces allows
    immediately, BEFORE identity resolution, so the overwhelming majority of
    subagent Bash (ls/grep/python/cat) pays no identity-resolution cost.
  Layer 2 -- within a detected dangerous surface, DEFAULT-DENY with a
    safe-forward allowlist for the v1 git/rm/chmod-chown surfaces. A novel
    destructive git verb is denied because it is NOT on the allowlist, not
    because it matched a blocklist entry. The three v2 surfaces above use a
    NAMED-deny shape instead (deny the memo's named destructive verbs; every
    other verb on that surface -- recognized-read-only or not -- allows) --
    a deliberate, narrower posture than v1's, see the plan's own anti-scope
    ("Do not widen `block_subagent_destructive_action.py` beyond the three
    matcher classes the memo names").

IDENTITY AXIS -- DUAL OR-resolver (mirrors the
block_reviewer_bash_outside_allowlist sibling guard's resolver, per the Staff Engineer
Finding 0):
top-level ``agent_type`` (PRIMARY, present at Bash-call time for
UNNAMED/foreground dispatch) OR'd with the back-pointer-chain
``subagent_type`` (SECONDARY, covers NAMED/teammate dispatch). Unlike
fold-candidate #2's set-membership confined-agent check, this guard fires on
ANY resolved subagent type -- it is not an allowlist of confined types, it is
"any resolved subagent + destructive surface -> deny-by-default". AMBIGUOUS
on the SECONDARY leg overrides a populated PRIMARY leg unconditionally.

OVERRIDE-WITHHOLDING (deliberate, per reference hook comment block): this
guard NEVER consults any ``COORDINATOR_OVERRIDE_*``/``COORDINATOR_ALLOW_*``
env var in subagent context -- there is NO subagent-reachable escape hatch
(contrast ``block_subagent_plan_body_bash_write.py``, which DOES honor
``COORDINATOR_OVERRIDE_SUBAGENT_PLAN_BODY``). The Python port MUST NOT add
one. A sanctioned destructive op routes back through the EM main-loop, which
is never blocked by this guard (no agent_id and no agent_type/subagent_type -> allow).

FAIL POSTURE -- two independent rules from two different sibling families:
  - Fail OPEN (allow) on every unevaluable input (missing/malformed
    agent_id, unreadable back-pointer, empty resolved type) -- borrowed from
    the destructive-git guard family, which fails open on infra/parse
    failure so a broken guard never bricks a subagent's benign Bash.
  - Fail CLOSED (deny) ONLY on the AMBIGUOUS identity-collision sentinel --
    borrowed from the identity-resolution sibling family, which denies
    unconditionally when two dispatches collided on one canonical id.

Anti-scope (do NOT extend without a spec update):
  - Do NOT default-deny all subagent Bash -- Layer 1 must gate identity
    resolution; benign Bash exits before any identity-resolution cost.
  - Do NOT add a subagent-reachable override env var.
  - Do NOT widen the docker/kill/DB-client v2 matchers beyond the memo's
    three named classes (docker destructive verbs, kill/pkill of a
    non-liveness-check shape, DB-client DROP/TRUNCATE) -- e.g. do NOT turn
    the docker or DB-client surfaces into a default-deny-with-allowlist like
    v1's git/rm/chmod-chown. `kill`/`Stop-Process -Id` allow only PIDs
    `agent_process_ownership.pid_owned_by_agent` proves launched by the calling
    agent; pkill/killall never allow.

FAIL-OPEN OBSERVABILITY (2026-07-29 addition, PM-authorized, observability
only -- see "FAIL-OPEN OBSERVABILITY" comment block above `_log_fail_open`
for the full rationale): root-caused live by
Coordinator-content-repo state/audits/2026-07-29-destructive-git-guard-inconsistency.md --
a `git rm --cached` denied in one repo and silently allowed the identical
shape in another, and `check()` returning `None` on ANY of the three
fail-open branches above wrote nothing anywhere, so the incident could not
be reproduced after the fact. Each fail-open branch (never the main-thread
allow, which is not a fail-open) now
appends an identity-resolution-tuple record to a settings-home-rooted,
guard-specific log (`_fail_open_log_path`) whenever Layer 1 has ALREADY
flagged the command as touching a dangerous surface -- ordinary benign
subagent Bash still exits at the Layer-1 gate and never reaches this code.
This is a PURE ADDITION: no allow/deny verdict changes on any branch,
confirmed by the existing deny/allow regression suite staying green plus
new tests pinning each fail-open branch's log record and confirming a
fail-open on a NON-flagged command logs nothing.

Ported from the retired DoE bash guard ``block-subagent-destructive-action.sh``
  (deleted 2026-07-16, DoE ``2f8b8450``).
Spec backlink: coordinator-content-repo:pln-subagent-destructive-action-em-88a860
Recipe: scratch/subagent-sandbox/bash-to-python-migration/W3a-preuse-bash-recipe.md section (b).3

INDIRECTION-WRAPPER HARDENING (2026-07-21 addition, NOT part of the original
bash port -- named exception to the anti-scope note above, authorized by
``cross-repo/inbox/2026-07-20-claude-central-em-subagent-destructive-guard-
indirection-bypass.md``): the surface probes above classify on LITERAL
top-level verb tokens (``git``/``rm``/``chmod``/``chown``), so a subagent can
route a denied destructive command through one level of interpreter/xargs/env
indirection -- ``bash <file>``, ``sh -c '...'``, ``env ... <cmd>``, ``xargs``
-- and the wrapper form itself contains none of those tokens at a matching
word-boundary, so Layer 1 never fires. This happened for real (2026-07-20
near-miss, no harm) and is fixed here by adding a SECOND wrapper-shape probe
(``_WRAPPER_PROBE_RE``) alongside the git/rm/chmod probes, and a
subagent-scoped ``_evaluate_wrapper_indirection`` pass in Layer 2:

  - ``<interp> -c '<payload>'`` and ``env ... <cmd>`` shapes are RELIABLY
    parseable (the payload text is present verbatim in the command string)
    -- these are UNWRAPPED via ``shlex`` and the payload is recursively run
    back through the SAME git/rm/chmod matchers used above (reuse, not a
    parallel classifier).
  - ``<interp> <file>`` (no ``-c``) and ``xargs`` shapes are NOT reliably
    parseable (the script's content, or the command xargs will build from
    stdin, is not in the command text at all) -- these are DENIED OUTRIGHT
    for subagents, per the memo's explicit sanction ("Denying ... on those
    specific shapes when the caller is a subagent"). This is a deliberate
    over-block (a legitimate ``bash run-tests.sh`` is denied too) in
    exchange for closing the accidental-bypass case without pretending to
    solve the adversarial one -- see the memo's own "not asking for an
    airtight parser" framing.
  - ``shlex.split`` failure (malformed/unterminated quoting) on a segment
    that already matched the cheap wrapper probe FAILS CLOSED (denies) --
    the opposite fail-direction from the rest of this guard's infra-failure
    posture, because an unparseable wrapper-shaped segment is itself the
    suspect signal, not an infra hiccup.

This hardening only ever engages AFTER the existing subagent-identity
resolution gate (EM main-loop calls remain unaffected) and only widens what
Layer 2 denies -- it never narrows the original ported deny ladder.

DECLARED-DELETE ADMISSION: `git rm` is admitted for a subagent only as
`COORDINATOR_DISPATCH_ROW=<run_id>/<row_id> git rm [-q|-n|--cached] -- <file>...`
where every file is in that manifest row's `writes` and the run's emission receipt names the
payload's session. -r, -f, a directory, a glob, a repoint and any undeclared file stay denied;
the PowerShell dialect and the unparseable-segment fallback stay default-deny. The marker is
self-asserted, so a subagent can name a sibling row of its own run (bound shared with
scratch.delete); `git rm` without -f refuses modified files. Zero spawns.

UNSCOPED-STASH GAP CLOSE (2026-07-26, this change): confirmed real, not a
deliberate carve-out -- the safe-forward allowlist gated bare `git stash`
and `git stash push` (with no pathspec) through to allow on BOTH the
anchored path (`subcmd == "stash": return None`, unconditional) and the
legacy path (`_STASH_WORD_RE.search(seg): return None`, unconditional).
STASH POP ALLOWED (2026-11-13): `git stash pop` restores a stash, so only
`apply` (`_STASH_APPLY_RE`) denies; create/apply/push/save/bare stay denied
(coordinator-content-repo 8b2a1c5acb floor verbs). Earlier notes below that say pop/apply
deny are superseded for pop.

Only `apply` (`_STASH_APPLY_RE`) and `drop`/`clear`
(`_STASH_DROP_CLEAR_RE`) were ever denied; the write-side verb itself was
open. This is the single most dangerous stash shape for a shared working
tree: it sweeps EVERY other live session's uncommitted changes into a
stash owned by one subagent, which may then die (crash, quota exhaustion)
holding it -- exactly what happened on 2026-07-26 (an executor stashed
mid-work, hit a quota limit, and died with the tree reverted and its own
work parked; it survived only because that particular stash happened to be
narrow). Fix, mirroring this file's existing verb-level option-gating idiom
(checkout/switch/branch's `remaining`-scoped flag checks): `git stash` /
`git stash push` (including the IMPLICIT-push flag-only form, e.g.
`git stash -u`) is now denied UNLESS a `--`-delimited pathspec follows,
scoping the stash to specific paths. `list`/`show` (read-only) and the
other named subcommands (`branch`/`store`) are unchanged. `create` and
`save` deny (DoE floor verb set: bare, push, save, create, apply, pop). `pop`/
`apply`/`drop`/`clear` are unaffected (already denied, unconditionally, by
the pre-existing checks above).

STASH-POP/DROP DENY-MESSAGE ALTERNATIVE (2026-07-29, this change): executor
doctrine's "prove the failure is pre-existing" recipe used to read
`git stash push -u -- <own paths>` / `git checkout $MB` / `git stash pop` --
the last step was unconditionally denied here (since allowed for pop; apply
still denied via `_APPLY_ACTION_RE`, no override), so a subagent following the doctrine as written could never
finish it. Confirmed live: a subagent that got stuck this way recovered
by hand via `git show stash@{0}:<path>` + `cp`, and separately, ten
orphaned stash entries were found on this branch, most named
"executor ... probe/WIP" -- the same recipe, abandoned mid-recipe, over
and over. The fix is NOT a narrow-pop allowance: `pop`/`apply` always act
on a STACK POSITION (`stash@{0}` by default), which on a shared branch
with concurrent subagent dispatches has no reliable way to verify "this is
the entry I pushed, not a sibling's" -- there is no git-level identity
check available, only stack order, and stack order is exactly what a
second concurrent scoped-push perturbs. Instead, the doctrine recipe
itself is replaced (this repo's paired doctrine change; guard-side change
is message-only) with a per-file `git show <ref>:<path>` swap that never
touches the stash stack or does a whole-tree checkout at all: save the
edit with plain `cp`, overwrite with the pre-edit content via `git show`
(already on `_SAFE_GIT_SUBCOMMANDS`), run the test, restore with `cp`,
clean up with a bare (non-recursive, non-force) `rm` -- none of which this
guard's existing deny ladder touches, so no guard change was needed to
make the new recipe work. What DID change here is the `pop`/`apply` and
`drop`/`clear` deny messages: they used to fall through to the generic
catch-all reason with no forward path at all; they now name the no-stash
recipe explicitly (design-as-offers: "did you mean X", not a bare "no").
Deny-side behavior (apply/drop/clear hard-denied, unconditionally, for
subagents; pop allowed since 2026-11-13) -- see `test_git_stash_apply_still_
denies`/`test_git_stash_drop_still_denies_as_drop_clear` et al.

SAFE-FORWARD OPTION-SURFACE HARDENING (2026-07-25, THIS change, P0 security
fix): the ANCHORED classifier's safe-forward allowlist
(``_evaluate_git_segment_anchored``) had the SAME defect
``block_reviewer_bash_outside_allowlist`` already fixed same-day in its own
Tier A (that module's Divergence 5): several branches resolved the real
argv SUBCOMMAND correctly, then granted (or denied) based on the subcommand
NAME alone, with NO inspection of the options that followed it. Confirmed
live against real git on this machine, all reaching the safe-forward
allowlist uninspected pre-fix:
  - ``git show --output=/tmp/pwn.py HEAD`` / ``git log --output=<path>`` --
    arbitrary file write (``show``/``log``/``diff``/... sit in
    ``_SAFE_GIT_SUBCOMMANDS``, which returned ``None`` unconditionally).
  - ``git checkout -f`` -- discards ALL uncommitted work; the pathspec/
    dashdash checkout deny only covered a strictly smaller clobber.
  - ``git branch -M main`` -- force-renames over an existing branch,
    destroying its ref (``-D``/``-d --force`` were gated; ``-M`` was not).
  - ``git merge -m "we prefer --ff-only merges" feat`` -- ``_FF_ONLY_RE``
    matched the flag NAME inside the quoted commit-message operand, so
    prose granted the allow for a real non-fast-forward merge.
  - ``git config alias.lg "log --get"`` -- ``_CONFIG_GET_RE`` matched
    ``--get`` inside the alias VALUE operand, so a config WRITE took the
    read-only allow path.
Fix, in two parts:
  1. ``find_git_diff_family_write_flag`` (shared with
     ``block_reviewer_bash_outside_allowlist`` via ``_helpers`` -- see that
     module's docstring item 3) now gates every ``_SAFE_GIT_SUBCOMMANDS``
     member on ``remaining`` (the argv slice AFTER the subcommand, already
     resolved by ``_real_git_subcommand`` for a different purpose) before
     returning the allow.
  2. ``_FF_ONLY_RE``/``_CONFIG_GET_RE`` free-text searches over ``seg`` are
     REPLACED, on the anchored path only, with an exact-token membership
     test against ``remaining`` (``"--ff-only" in remaining`` /
     ``"--get" in remaining``) -- NOT the brief-suggested
     ``dispatch_checks._seg_excluding_freetext_operands`` reuse (that
     helper only strips ``-m``/``--message``-flagged operands, which fixes
     the ``merge -m`` shape but not ``config``'s POSITIONAL value operand,
     which is preceded by no flag at all); the exact-token check against
     the argv this function already computed handles BOTH shapes uniformly
     with no new cross-module dependency, since shlex already collapses a
     quoted multi-word operand into ONE token that can never equal the
     literal flag token.
  3. New verb-level option gates, using the SAME ``remaining``-only
     scoping (never the whole-``seg`` text) so a pre-subcommand GLOBAL
     option sharing a letter (e.g. ``git -C <path> branch x``'s global
     ``-C``) cannot false-trip a subcommand-local check: ``checkout``/
     ``switch`` deny ``-f``/``--force``/``--discard-changes`` (discards
     uncommitted work) and ``-B``/``-C`` (force-creates/resets an existing
     branch, confirmed via ``git checkout -h``/``git switch -h``);
     ``branch`` additionally denies ``-M``/``-C`` (force move/copy even if
     the target exists, confirmed via ``git branch -h``) and ``-m``/``-c``
     combined with ``-f``/``--force`` (same effect); ``tag`` additionally
     denies ``-f``/``--force`` (replaces an existing tag ref, confirmed via
     ``git tag -h``). ``restore`` and ``stash`` were reviewed against their
     own ``-h`` output and found to have no analogous ungated write vector
     beyond what the existing staged/worktree and apply/drop/clear
     gates already cover -- no change made there.
The LEGACY free-text classifier (``_evaluate_git_segment_legacy``) is
intentionally UNCHANGED -- per its own docstring, it is the "fall back to
today's behavior" path used only when ``shlex`` cannot tokenize a segment,
and none of the five confirmed exploit commands above hit that path (all
five tokenize cleanly).

COMMAND-POSITION GIT-TOKEN FIX (2026-07-28, this change): confirmed live --
a subagent's plain ``grep -n "git " file | head -50`` (the literal token
``git `` appearing only inside a double-quoted grep PATTERN, never as an
invoked command) was denied as "unrecognized git verb (default-deny)". Root
cause: `_git_subcommand_and_remaining_for_segment` searched ALL shlex tokens
in a segment for one whose basename equals ``git`` -- not just the
COMMAND-POSITION token -- so a "git" mention anywhere in the argv (a grep
pattern operand, a quoted regex alternation, later in the token list) was
as good as an invocation to the search. When no EXACT ``git`` token existed
(as here -- the quoted pattern tokenizes to one token, ``git ``, that is
never exactly equal to ``git``), the function returned ``parse_ok=False``,
which conflated "genuinely unparseable segment" with "confirmed this
segment does not invoke git" and routed BOTH to the free-text LEGACY
classifier. Legacy's own default-deny then fires on nothing more than the
segment containing the free-text word "git" (via the caller's ``\\bgit\\b``
gate in `_evaluate_git_surface`) -- so any subagent Bash call that merely
MENTIONS "git" as data (a grep/rg pattern, a quoted string, a filename like
`git-crypt`) and does not otherwise match one of legacy's enumerated verb
keywords fell through to its default-deny. This is the SAME "guard's
pattern matching something that merely resembles its target" class as the
guard/queue precedent this fix's commit message cites (see there for the
2026-06-30 drive-letter false-positive and the 2026-07-28 read-side-
matching-semantics lesson) -- the guard here was tested extensively on the
DENY side (five P0 exploit fixes, all with regression tests) and never
against a command that merely CONTAINS the word "git" without invoking it.

Fix, two parts:
  1. `_strip_leading_subshell_and_env` (new) peels a leading subshell-open
     `(` (both `( git ...` spaced and `(git ...` glued) and a leading `env`
     prefix off a segment's tokens, exposing the true COMMAND-POSITION head
     -- matching this module's own definition of "command position" (start
     of command, or immediately after a pipe/`&&`/`||`/`;`/subshell-open/
     `env`; pipe/`;`/`&`/`&&`/`||` are already segment boundaries by the
     time a segment reaches this code, handled upstream by
     `_evaluate_git_surface`'s own `;&|` split).
  2. `_git_subcommand_and_remaining_for_segment` now checks ONLY that
     command-position head (not every token in the segment) against `git`.
     When the head does not normalize to `git`, it returns the
     `_NOT_A_GIT_INVOCATION` sentinel with `parse_ok=True` -- a THIRD state
     distinct from both "bare `git` with no subcommand" (`subcmd is None`,
     unchanged default-deny behavior) and "genuinely unparseable/ambiguous"
     (`parse_ok=False`, unchanged legacy-fallback behavior).
     `_evaluate_git_segment` returns `None` (allow) outright on this
     sentinel, WITHOUT ever reaching the legacy classifier.

Deny-side is unaffected: every confirmed P0 exploit and worktree/remote/
stash fix above invokes `git` (or `env`/subshell-wrapped `git`) as its
actual command-position token, so all still resolve `base == "git"` and
route through the SAME anchored deny ladder as before. A genuine
subshell-wrapped destructive command (`(git push --force)`) is now caught
MORE precisely -- via the anchored path's specific "git push --force"
message -- rather than falling through to the legacy fallback's generic
match, which is a strict improvement, not a narrowing: `_strip_leading_
subshell_and_env` peels the subshell open so `git` still resolves to the
command-position head, and `_real_git_subcommand`/`_evaluate_git_segment_
anchored` classify the remainder exactly as they already do for an
unwrapped `git push --force`.

INDIRECTION-DENY MESSAGE HONESTY + HEREDOC/INLINE-`-c` OVER-BLOCK ASYMMETRY
(2026-08-06, this change -- B2/B3, state/audits/2026-08-06-architecture-
survey-analyst-friction-digest.md, ranked #2 and #3):

  B2. The indirection-deny message's "Safe forward paths:" block never
  named the one wrapper shape that actually works for a multi-statement
  payload -- writing it to a file under the session scratchpad and
  invoking `python3 <path>` (a bare python3-file invocation; see the
  "python/python3 without `-c`" comment above `_C_FLAG_INTERPRETERS`'s
  bare-file branch -- this shape is allowed unconditionally, content
  unexamined, by design). An analyst found this only by trial and error.
  Its first bullet instead read as forbidding that very form ("not via
  `bash <script>` / `sh -c` indirection", unqualified). Verified against
  this module's own classifier (not asserted): `python3 /tmp/x.py` ->
  `check()` returns `None`; `bash /tmp/x.sh` -> denied, "bash <file>
  (interpreter-invoked script -- indirection wrapper, script content
  unexamined)" (`_SHELL_FILE_INTERPRETERS` branch). The message now names
  `python3 <path>` explicitly as the sanctioned route and explicitly
  states `bash <path>`/`sh <path>`/`zsh <path>` do NOT work -- naming a
  path the guard would then block is the defect this fixes, not a
  hypothetical. The opening line's blanket "indirection is blocked for
  subagents" is also replaced (same fix): it overclaimed enforcement this
  guard does not perform, given the python3 carve-out.

  B3. The `python3 -c '<payload>'` over-block (the module's own prior
  language: "a deliberate over-block, not a false positive to work
  around") is bypassable by heredoc for the IDENTICAL logical payload:
  `python3 <<'EOF' ... EOF` reaches the classifier as a BARE python3
  invocation (no `-c` token -- heredoc redirection is not an argv flag),
  which is the SAME always-allowed shape B2 above now points subagents
  toward, and `_strip_heredoc_bodies` (see below) removes the heredoc BODY
  before either path is classified, so the destructive text inside is
  never a classification candidate in the heredoc form while the
  byte-identical text typed inline after `-c` is. Verified live: a
  `python3 -c "...subprocess.run(['git','push','--force',...])..."` denies
  (recurses into `_unwrap_and_classify`); the same call body fed via
  `python3 <<'EOF' ... EOF` returns `None` (allowed).

  This is recorded here as a KNOWN, NAMED divergence, not silently
  patched -- this codebase's "explicit named divergence so it cannot
  later be mistaken for a defect" idiom (see
  `search/tests/test_answer_differential.py::
  test_wc_count_agrees_but_padding_deliberately_diverges`). The finding's
  acceptance criterion explicitly permits either remedy -- a read-only
  allowlist inspecting the inline `-c` payload for read-only-ness, or
  ceasing to claim an enforcement this guard does not perform -- and the
  second is taken deliberately: parsing arbitrary Python source for
  read-only-ness is out of scope for a compensating text classifier, and
  blocking heredoc-fed interpreters outright would break the very
  scratch-script route B2 sanctions (`python3 <path>` is itself commonly
  authored via a `cat > path <<'EOF' ... EOF` write). The deny message's
  "deliberate over-block" claim is therefore narrowed to what is true: the
  INLINE `-c` form is refused because its payload is opaque to this text
  classifier, never that indirection at large is prevented -- a
  bare-file/heredoc-fed interpreter this guard can honestly decline to
  inspect (by design, not oversight) is the sanctioned route, and the
  message now names it as such instead of implying blanket coverage.

  Deny-side is unaffected by both: no allow->deny or deny->allow verdict
  changed on any existing test; this is a message-text and docstring
  change only, per the dispatching brief's explicit scope.

DESTRUCTIVE-ACTION GUARD v2 -- DOCKER/KILL/DB-CLIENT MATCHER CLASSES
(2026-09-26, this change, item 23 of docs/plans/2026-09-26-inbox-blitz-
Agent-klabauter-fixes-doe-thread.md, closing deferred D2 from
cross-repo/archive/2026-09-23-coordinator-content-repo-em-destructive-action-v2-gap-still-
open.md, originally the Staff Engineer Finding 5 of
2026-07-13-subagent-destructive-action-em-lock): the module docstring's own
"OUT of v1" note and anti-scope line named docker/kill/DB-client surfaces as
deliberately unimplemented; this change implements the three matcher
classes the memo names, and nothing beyond them (plan anti-scope: "Do not
widen ... beyond the three matcher classes the memo names").

Each is its own Layer-1 raw-text surface probe (`_DOCKER_SURFACE_RE`/
`_KILL_SURFACE_RE`/`_DBCLIENT_SURFACE_RE`, same cheap boundary-anchored
style as the existing git/rm/chmod-chown probes -- a command touching none
of them pays no identity-resolution cost) plus its own Layer-2 evaluator,
called from `check()` only after identity resolves and only when no earlier
surface already denied:

  - `_evaluate_docker_surface` -- denies the memo's named destructive verbs
    (`docker rm`, `docker rmi`, `docker prune`, `docker system prune`).
    Read-only introspection (`ps`/`images`/`logs`/`inspect`/...) and every
    OTHER docker verb this matcher does not enumerate allow -- this is a
    NAMED deny list, not a default-deny-with-allowlist surface like v1's
    git ladder (the memo's ask was to "distinguish", not to build a docker
    allowlist).
  - `_evaluate_kill_surface` -- denies `kill`/`pkill`/`killall` UNLESS the
    only flag present is `-0` (the liveness-check shape: sends no signal)
    or the command is `kill` of numeric PIDs that ALL pass
    `pid_owned_by_agent` for the payload's raw `agent_id` (the ledger of
    that agent's own Bash commands plus one process-table read). pkill and
    killall are never allowed.
  - `_evaluate_dbclient_surface` -- for a FIXED set of DB-client binaries
    (`psql`/`mysql`/`mariadb`/`sqlite3`), inspects the statement text passed
    via `-c`/`--command`/`-e`/`--execute` (space- or `=`-attached) for a
    `DROP`/`TRUNCATE` keyword (word-boundary, case-insensitive) and denies
    only then -- a concrete client-binary + flag rule, not a naive
    free-text word-match over the whole command (the memo's own framing:
    "not a naive word-match"). `SELECT`/any other statement, or a client
    invocation with no `-c`/`-e`-style flag at all (an interactive session,
    unexamined), allows.

No new spawn: all three reuse this module's own `_tokenize_full_command`/
`_segments_from_tokens`/`_normalize_executable_basename`/`_strip_env_prefix`
machinery already in the process, exactly like the existing wrapper-
indirection evaluator does.

shell-doc-ok: the recipes quoted above are real shell commands a subagent
runs, and the deny-message section exists to name the exact spelling this
guard intercepts -- re-rendering them in prose would leave the guard's
behavior undocumented.
"""

from __future__ import annotations

import contextvars
import fnmatch
import os
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.bash_guards._command_tokenizer import (
    _skip_wrapper_own_argv,
    exceeds_tokenizable_ceiling as _exceeds_tokenizable_ceiling,
    normalize_executable_basename as _normalize_executable_basename,
    segments_from_tokens_with_pipe_flag as _segments_from_tokens,
    tokenize_full_command as _tokenize_full_command,
)
from coordinator_core.bash_guards._dialect import (
    Dialect,
    _strip_ps_quotes,
    dialect_from_tool_name,
    resolve_segments_for_dialect,
    strip_powershell_prose_noise,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards._verdict import record_silent
from coordinator_core.bash_guards._helpers import (
    resolve_git_root,
    _read_backpointer_subagent_type,
    find_git_diff_family_write_flag,
    emit_kind_resolution_failure_signal,
)
from coordinator_core._settings_home import (
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    settings_home,
    settings_home_basename,
)
from coordinator_core.write_guards._subagent_identity import (
    _resolve_subagent_identity,
)


# W3 FIX 1 (2026-07-15, security parity break): the shared _helpers.resolve_effective_types() re-exports
# subagent_sandbox.engine._canonical_agent_id, whose named-teammate leg returns the RAW
# `a<name>-<16hex>` agent_id instead of the bash-canonical `<name>@session-<short>` form.
# For NAMED-TEAMMATE dispatches that keys the wrong back-pointer dir, subagent_type
# resolves empty, and this guard FAILS OPEN where legacy bash DENIES. This module imports
# the ALREADY-CORRECT canonical resolver (write_guards._subagent_identity._resolve_subagent_identity)
# instead, per the same workaround that guard already uses -- see its own docstring.
CLASS = "advisory"

GENERATES = []
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 40

# ---------------------------------------------------------------------------
# Layer 1 -- dangerous-surface probes.
# re.MULTILINE so ^/$ anchor per-line, mirroring `grep -qE ... <<< "$VAR"`'s
# per-line evaluation of a possibly-multi-line herestring.
#
# BOUNDARY-CLASS WIDEN (2026-07-21 review, Findings 1 & 2): a real shell
# treats a bare word identically whether or not it is quoted (`'bash' x`
# runs `bash x`) and treats `$(`/a backtick/`(` immediately preceding a word
# as a command-substitution/subshell boundary (`$(git push --force)` runs
# `git push --force` for its side effect regardless of what the captured
# stdout is subsequently used for). The original class -- `[;&|\s]` only --
# missed both, so a quoted OR substitution-wrapped verb slipped past every
# Layer-1 surface probe (and the paired Layer-2 `_RM_DENY_RE`/recursive-flag
# probes) with zero identity-resolution cost. `_BOUNDARY_PRE`/`_BOUNDARY_POST`
# are shared by ALL boundary-anchored probes below -- git/rm/chmod/
# recursive-flag/rm-deny/wrapper -- not just the new wrapper probe, since
# they all share the exact same defect. This is a normalize-the-boundary-
# class fix, not a per-probe patch: fixing it once here fixes it everywhere
# the shared constants are used.
# ---------------------------------------------------------------------------
_QUOTE_OPEN_CHARS = "'\"`("
_QUOTE_CLOSE_CHARS = "'\"`)"
_BOUNDARY_PRE = r"(?:^|[;&|\s" + re.escape(_QUOTE_OPEN_CHARS) + r"])"
_BOUNDARY_POST = r"(?:[;&|\s" + re.escape(_QUOTE_CLOSE_CHARS) + r"]|$)"

_GIT_SURFACE_RE = re.compile(_BOUNDARY_PRE + r"git" + _BOUNDARY_POST, re.MULTILINE)
_RM_SURFACE_RE = re.compile(_BOUNDARY_PRE + r"rm" + _BOUNDARY_POST, re.MULTILINE)
_CHMOD_CHOWN_RE = re.compile(
    _BOUNDARY_PRE + r"(?:chmod|chown)" + _BOUNDARY_POST, re.MULTILINE
)
_RECURSIVE_FLAG_RE = re.compile(
    _BOUNDARY_PRE + r"-[a-zA-Z]*[Rr][a-zA-Z]*" + _BOUNDARY_POST + r"|--recursive",
    re.MULTILINE,
)

# rm layer-2 deny (reference hook line 456) -- evaluated against the FULL
# CMD_NORM, NOT per-segment (deliberate divergence from the git surface).
_RM_DENY_RE = re.compile(
    _BOUNDARY_PRE + r"rm(?:\s+-[a-zA-Z]*[rRfF][a-zA-Z]*|\s+--recursive|\s+--force)",
    re.MULTILINE,
)

_SUBSTITUTION_OPEN_RE = re.compile(r"\$\(|`")


def _rm_deny_in_command_position(text: str) -> bool:
    """True when `_RM_DENY_RE` matches an `rm` that can execute: one outside any quoted span,
    or inside a double-quoted span after an unclosed `$(`/backtick. An `rm` inside a quoted
    operand (`rg "rm -rf" path`) is text; a wrapper's quoted payload is unwrapped elsewhere."""
    for m in _RM_DENY_RE.finditer(text):
        idx = text.index("rm", m.start())
        quote = ""
        span_start = 0
        i = 0
        while i < idx:
            ch = text[i]
            if ch == "\\" and quote != "'":
                i += 2
                continue
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "'\"":
                quote = ch
                span_start = i + 1
            i += 1
        if not quote:
            return True
        if quote == '"':
            prefix = text[span_start:idx]
            if _SUBSTITUTION_OPEN_RE.search(prefix):
                return True
    return False


# v2 SURFACE PROBES (module comment "DESTRUCTIVE-ACTION GUARD v2"): same
# cheap, boundary-anchored raw-text style as the v1 probes above -- each is
# a Layer-1 gate only, the actual deny/allow classification is Layer-2
# (`_evaluate_docker_surface`/`_evaluate_kill_surface`/
# `_evaluate_dbclient_surface`).
_DOCKER_SURFACE_RE = re.compile(_BOUNDARY_PRE + r"docker" + _BOUNDARY_POST, re.MULTILINE)
_KILL_SURFACE_RE = re.compile(
    _BOUNDARY_PRE + r"(?:kill|pkill|killall)" + _BOUNDARY_POST, re.MULTILINE
)
_DBCLIENT_SURFACE_RE = re.compile(
    _BOUNDARY_PRE + r"(?:psql|mysql|mariadb|sqlite3)" + _BOUNDARY_POST, re.MULTILINE
)

# ---------------------------------------------------------------------------
# Indirection-wrapper probe (2026-07-21 addition -- see module docstring
# "INDIRECTION-WRAPPER HARDENING"). Cheap, boundary-anchored, same style as
# the git/rm/chmod probes above: catches bash/sh/zsh/python[3]/env/xargs
# invoked as a bare word, so Layer 1 can gate identity-resolution cost on
# EITHER a destructive-verb surface OR a wrapper surface. The
# `python3?(?:\.\d+)*` branch also catches versioned interpreter binaries
# (`python3.11`, `python3.12.1`, ...) at the raw-text gate (Finding 4,
# 2026-07-21 review) -- see `_normalize_interpreter_basename` below for the
# matching normalization on the tokenized path.
# ---------------------------------------------------------------------------
_WRAPPER_PROBE_RE = re.compile(
    _BOUNDARY_PRE + r"(?:bash|sh|zsh|python3?(?:\.\d+)*|env|xargs)" + _BOUNDARY_POST,
    re.MULTILINE,
)

_C_FLAG_INTERPRETERS = frozenset({"bash", "sh", "zsh", "python", "python3"})

_SHELL_FILE_INTERPRETERS = frozenset({"bash", "sh", "zsh"})

_MAX_INDIRECTION_DEPTH = 4

_BUNDLED_C_FLAG_RE = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")

#: Versioned python interpreter basename (`python3.11`, `python3.12.1`, ...)
#: normalized to its unversioned form (`python3`) for the
#: `_C_FLAG_INTERPRETERS`/`_SHELL_FILE_INTERPRETERS` membership checks below
#: -- Finding 4, 2026-07-21 review.
_PYTHON_VERSION_SUFFIX_RE = re.compile(r"^(python3?)(?:\.\d+)+$")

#: `.`/`source` builtins execute a script IN-PROCESS -- same blast radius as
#: `bash <file>` (2026-07-21 security-audit finding #5).
_SOURCE_VERBS = frozenset({".", "source"})

# ---------------------------------------------------------------------------
# MACHINE-LOCAL REGISTRY WRITE DENY (2026-08-03, this change, DR-125
# implementation -- docs/decisions/DR-125-subagent-bash-confinement-two-
# classes.md, coordinator-content-repo). Confirmed live (code-reviewer Finding 3,
# narrow-subagent-commit-confinement-two-classes.md chunk C2 review): once
# `coordinator:executor` left `_helpers._CONFINED_FINDINGS_AGENTS`,
# `machine-local set/array-append/array-set/migrate-publish-mirrors`
# reachability depended SOLELY on that allowlist-confinement guard -- no
# guard in `bash_guards/` or `write_guards/` named `machine-local` at all.
# `machine-local set` writes the `repos.*`/`publish.*` TOML registry that
# OTHER trusted tooling (cross-repo-memo path resolution,
# concrete-path-citation remediation text) reads as ground truth for
# absolute-path resolution -- poisoning it redirects those consumers at an
# attacker-chosen path. DR-125 Ruling 1 already scopes the confined
# perimeter to MACHINE-DEGRADING actions and commits; corrupting a registry
# other tooling trusts for path resolution is machine-degrading, so this is
# implementing that ruling, not a new PM decision.
#
# Keyed on COMMAND SHAPE for EVERY resolved subagent type (not on
# `_CONFINED_FINDINGS_AGENTS` membership) -- deliberately stronger than the
# pre-C2 state, where the executor was denied only incidentally via
# allowlist confinement, and consistent with how this module already
# handles force-push/stash/reset: the harm lives in the command, not in
# who ran it.
#
# Subcommand list verified against the real CLI
# (`<settings-home>/bin/_machine_local.py`'s `main()` subparser dispatch
# table), not guessed from a partial list: `get`/`has`/`keys`/`path`/`dir`
# are READ-ONLY (how a subagent legitimately resolves a sibling-repo path)
# and MUST stay reachable; `set`/`array-append`/`array-set`/
# `migrate-publish-mirrors` are the only members that mutate the on-disk
# registry.
#
# Reuses this module's existing segmentation/normalization machinery --
# `_evaluate_tokenized`'s per-segment `norm_head` resolution already
# tolerates a path-prefixed spelling (`/usr/local/bin/machine-local`) and a
# Windows `.cmd` twin via `_normalize_executable_basename`, `-c`/`env`
# interpreter-wrapping via that same function's existing recursive-unwrap
# branches, and `;`/`&&`/`||`/`|` segmentation via `_segments_from_tokens`
# -- no new matcher/segmenter is authored here. An unparseable command
# already fails CLOSED via the existing `tokens is None` branch (denies as
# a wrapper-indirection surface for any resolved subagent), so no separate
# fail-closed path is needed for this addition either.
# ---------------------------------------------------------------------------
_MACHINE_LOCAL_WRITE_SUBCOMMANDS = frozenset(
    {"set", "array-append", "array-set", "migrate-publish-mirrors"}
)

_ARGV0_UNRESOLVED_RE = re.compile(r"^\$")

# ---------------------------------------------------------------------------
# SETTINGS-HOME BIN NARROW EXEMPTION (2026-07-27 addition, authorized by PM
# ruling -- this is a doctrine/guard-inconsistency fix, not a security
# loosening). `coordinator/CLAUDE.md` mandates every skill/command/agent
# fence invoke a settings-home CLI as literally
# ``"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/<cli>"``
# -- an unresolved-`$VAR`-in-argv0 shape that `_ARGV0_UNRESOLVED_RE` above
# denies outright, so a subagent that follows the doctrine it was handed gets
# blocked by this guard. Mirrors the sibling guard
# `block_reviewer_bash_outside_allowlist._first_token_is_allowlisted_binary`'s
# reasoning: the BINARY NAME is what matters for identity, and here it is
# statically known (the trailing `/bin/<name>` path segment) even though the
# directory prefix is an unresolved env var -- so this is narrowing, not
# defeating, the "don't statically resolve an unresolved value" rule.
#
# Narrow by construction (each clause closes one bypass a broader match
# would open):
#   - the var name must be EXACTLY `COORDINATOR_SETTINGS_HOME` (any other
#     variable, e.g. `$FOO/bin/x`, is NOT exempt and still denies);
#   - a `:-` default is permitted ONLY with the documented literal default
#     `$HOME/<settings-dir>` / `${HOME}/<settings-dir>`, where `<settings-dir>`
#     is the current or the legacy settings directory name
#     -- `${COORDINATOR_SETTINGS_HOME:-/tmp/evil}/bin/x` is an
#     attacker-choosable command via the `:-` fallback and is NOT exempt;
#   - the tail after the resolved prefix must be exactly one `/bin/<name>`
#     path segment with no further `/` -- blocks path traversal
#     (`/bin/../../evil`) and blocks embedding a second, unresolved
#     expansion in the tail;
#   - `<name>` is restricted to `[A-Za-z0-9_.-]+` -- no shell metacharacters,
#     no command substitution, no further `$`/backtick.
# Any command-substitution shape (`$(...)`, backticks) anywhere in argv0
# still fails to match this pattern (it requires the literal `$VAR`/`${VAR}`
# token forms only) and falls through to the existing unresolved-argv0 deny.
# The `${CLAUDE_HOME:-$HOME}` rung is the form `resolve-coordinator-bin.md`
# prescribes as the canonical fence; without it the doctrine spelling itself
# was the denied one. `CLAUDE_HOME` is accepted only with a `$HOME` fallback.
_SETTINGS_HOME_DEFAULT_RE = (
    r"(?:\$(?:HOME|\{HOME\})"
    r"|\$\{CLAUDE_HOME:-\$(?:HOME|\{HOME\})\})"
    r"/(?:" + re.escape(SETTINGS_DIR_NAME) + r"|" + re.escape(LEGACY_SETTINGS_DIR_NAME) + r")"
)
_SETTINGS_HOME_BIN_EXEMPT_RE = re.compile(
    r"^\$(?:"
    r"COORDINATOR_SETTINGS_HOME"
    r"|\{COORDINATOR_SETTINGS_HOME\}"
    r"|\{COORDINATOR_SETTINGS_HOME:-" + _SETTINGS_HOME_DEFAULT_RE + r"\}"
    r")/bin/[A-Za-z0-9_.-]+$"
    # The home-prefixed spelling is the same resolved path as the default rung.
    r"|^" + _SETTINGS_HOME_DEFAULT_RE + r"/bin/[A-Za-z0-9_.-]+$"
)


def _is_settings_home_bin_argv0(argv0: str) -> bool:
    """Return ``True`` iff ``argv0`` is the doctrine-mandated settings-home
    CLI invocation form (bare `$COORDINATOR_SETTINGS_HOME`,
    `${COORDINATOR_SETTINGS_HOME}`, or `${COORDINATOR_SETTINGS_HOME:-...}`
    with the documented literal default) followed by exactly one
    `/bin/<name>` segment. See the module comment above
    `_SETTINGS_HOME_BIN_EXEMPT_RE` for why this narrow shape is safe to
    exempt from the unresolved-argv0 deny.
    """
    return bool(_SETTINGS_HOME_BIN_EXEMPT_RE.match(argv0))


_ASSIGN_TOKEN_RE = re.compile(r"^\(*([A-Za-z_][A-Za-z0-9_]*)=(.*?)\)*$")
_VAR_ARGV0_RE = re.compile(r"^\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})$")
_LITERAL_WORD_RE = re.compile(r"^[A-Za-z0-9_./:@+-]+$")
_LAUNCHER_BASENAMES = frozenset({"coordinator-invoke", "coordinator-invoke.exe"})
_VAR_NEUTRAL_HEADS = frozenset({"cd", "echo", "command", "test", "[", "true", "false", ":"})


def _literal_assignment_value(value: str) -> Optional[str]:
    """Return the literal text of an assigned ``value`` (a plain word, or the
    settings-home ``bin/<name>`` path spelled with the COORDINATOR_SETTINGS_HOME variable
    and its default), else ``None``."""
    if value and _LITERAL_WORD_RE.match(value):
        return value
    if value.startswith("$") and _is_settings_home_bin_argv0(value):
        return value
    return None


def _record_assignment_segment(seg: List[str], assigns: "dict[str, list]") -> bool:
    """If ``seg`` is only ``NAME=value`` words, record each value (``None`` when not a
    literal) under its name and return ``True``."""
    found = []
    for tok in seg:
        m = _ASSIGN_TOKEN_RE.match(tok)
        if not m:
            return False
        found.append(m)
    for m in found:
        assigns.setdefault(m.group(1), []).append(_literal_assignment_value(m.group(2)))
    return bool(found)


def _resolve_launcher_var(argv0: str, assigns: "dict[str, list]") -> Optional[str]:
    """Return ``argv0`` rewritten to the literal coordinator-invoke launcher when it is a
    ``$VAR`` whose every earlier assignment in the command line is a literal launcher path."""
    m = _VAR_ARGV0_RE.match(argv0)
    if not m:
        return None
    values = assigns.get(m.group(1) or m.group(2))
    if not values or any(v is None for v in values):
        return None
    for v in values:
        if os.path.basename(v.replace("\\", "/")) not in _LAUNCHER_BASENAMES:
            return None
    return "coordinator-invoke"


def _var_touched_by_other_command(seg: List[str], assigns: "dict[str, list]") -> None:
    """Poison any tracked variable a non-assignment segment could rewrite (``read V``,
    ``export V=..``, ``printf -v V`` ...): its resolution is no longer static."""
    head = seg[0].lstrip("(")
    if head in _VAR_NEUTRAL_HEADS:
        return
    text = " ".join(seg)
    for name in list(assigns):
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text):
            assigns[name].append(None)


def _normalize_interpreter_basename(name: str) -> str:
    m = _PYTHON_VERSION_SUFFIX_RE.match(name)
    return m.group(1) if m else name


# ---------------------------------------------------------------------------
# INVOCATION-HEAD NORMALIZATION (2026-07-25 fix -- closes a gap found during
# the 2026-07-21 verb-anchoring review; case-folding added 2026-07-28,
# Finding 1). `_normalize_executable_basename` is EXACT-basename
# normalization, never substring matching: `gitk`, `git-foo`, and `mygit`
# normalize to themselves unchanged and never equal `git` -- only a
# basename that IS `git`/`git.exe`/`GIT.EXE`/... (modulo suffix/case)
# normalizes to `git`. This is the same "identify the actual operation,
# never resolve uncertainty to ALLOW" theme as the 2026-07-21
# boundary-anchor widen.
#
# 2026-07-29: moved to `_command_tokenizer.normalize_executable_basename`
# (imported above, re-exported under this module's prior private name) --
# this was previously a duplicate-maintained copy alongside
# `block_subagent_commit.py`'s own, which had silently drifted (missing the
# case-fold step). See `_command_tokenizer.py`'s module docstring for the
# consolidation rationale and `tests/test_shared_command_tokenizer_contract.py`
# for the contract that now pins this.
# ---------------------------------------------------------------------------


#: Matches an argv0-shaped raw token at a genuine invocation-HEAD position
#: only -- the very start of the command, or immediately following a
#: `;`/`&`/`|`/newline segment separator (each segment's own argv0) -- so a
#: Windows backslash path can be identified BEFORE any shlex tokenization
#: runs. UNLIKE the shared `_BOUNDARY_PRE` used by the Layer-1 surface
#: probes above, this deliberately does NOT treat plain whitespace or a bare
#: quote char as a boundary on its own (2026-07-25 review fix, P2(a)): doing
#: so let this pre-pass rewrite ANY word in the command whose basename
#: normalized to `git` -- including a mention several arguments deep, e.g.
#: the commit-message path in `git commit -m "see C:\notes\git.exe for
#: details"` -- which is scope creep against this function's own
#: docstring/name ("Rewrite a Windows path token", singular, positional).
#: The optional leading whitespace/quote-open char after the separator is
#: still consumed so a quoted or indented argv0 (`  "C:\...git.exe" push`)
#: is still recognized -- only the POSITION that can start a match narrowed,
#: not the shape of what it matches there.
_ARGV0_HEAD_BOUNDARY_PRE = (
    r"(?:\A|[;&|\n])\s*(?:[" + re.escape(_QUOTE_OPEN_CHARS) + r"])?"
)
_RAW_HEAD_TOKEN_RE = re.compile(r"(" + _ARGV0_HEAD_BOUNDARY_PRE + r")([^\s;&|]+)")


#: Basenames whose Windows backslash-path argv0 form must be rewritten to
#: forward-slash BEFORE shlex tokenization runs (see
#: `_normalize_windows_wrapper_argv0` docstring). `git` was the original
#: (2026-07-25) member; widened here (A2 fix) to every basename
#: `_WRAPPER_PROBE_RE` itself recognizes as an indirection-wrapper
#: interpreter -- `C:\Windows\System32\bash.exe -c '<payload>'` and
#: `C:\Python311\python.exe -c '<payload>'` are the memo's own explicit
#: bypass examples, and both die at the SAME shlex-eats-backslashes root
#: cause `git.exe` did. `python3` stands in for the whole
#: `_PYTHON_VERSION_SUFFIX_RE` family (`python3.11`, ...) via
#: `_normalize_interpreter_basename` in the membership check below.
_WINDOWS_ARGV0_NORMALIZE_BASENAMES = frozenset(
    {"git", "bash", "sh", "zsh", "python", "python3", "env", "xargs"}
)


def _normalize_windows_wrapper_argv0(cmd: str) -> str:
    """Rewrite a `\\`-separated Windows path token, AT ARGV0 POSITION ONLY
    (the head of the command or of a `;`/`&`/`|`/newline-separated segment),
    whose basename normalizes to a member of
    `_WINDOWS_ARGV0_NORMALIZE_BASENAMES` (`C:\\path\\to\\git.exe`,
    `C:\\Windows\\System32\\bash.exe`, `C:\\Python311\\python.exe`, ...)
    into its forward-slash equivalent, BEFORE any shlex tokenization runs.

    POSIX shlex -- which this module RELIES ON elsewhere to unescape a
    backslash-obfuscated verb (`r\\m` -> `rm`, Finding #2, 2026-07-21) --
    treats a bare backslash as an escape character and silently drops it,
    which would otherwise mangle `C:\\path\\to\\bash.exe` into
    `C:pathtobash.exe` before `_normalize_executable_basename` ever runs,
    destroying the very backslash this pass needs to see AND collapsing the
    basename so no separator survives to split on -- the exact A2 gap: the
    Layer-1 `_WRAPPER_PROBE_RE`/tokenized-pass basename check never fires,
    so a Windows-spelled `bash.exe -c`/`python.exe -c` indirection sails
    through undetected. Disabling shlex's escape processing globally to
    preserve backslashes is NOT the fix here -- that would silently re-open
    the Finding #2 bypass class (`r\\m` would stay literal `r\\m` instead of
    unescaping to `rm`). Scoped instead to a raw, pre-tokenization ARGV0
    token whose basename normalizes to EXACTLY one of the recognized
    interpreter/git basenames: an unrelated backslash elsewhere in the
    command (a real backslash-obfuscated `rm`, ordinary prose, a commit
    message mentioning a git.exe path) is untouched -- both because
    normalizing requires the token's basename to actually BE a recognized
    name (modulo suffix/case/version), which `r\\m` and prose never are, AND
    because `_ARGV0_HEAD_BOUNDARY_PRE` never treats a mid-segment word as a
    candidate match position at all (2026-07-25 review fix, P2(a)).
    """

    def _rewrite(m: "re.Match[str]") -> str:
        boundary, token = m.group(1), m.group(2)
        if "\\" in token:
            base = _normalize_interpreter_basename(_normalize_executable_basename(token))
            if base in _WINDOWS_ARGV0_NORMALIZE_BASENAMES:
                token = token.replace("\\", "/")
        return boundary + token

    return _RAW_HEAD_TOKEN_RE.sub(_rewrite, cmd)


# ---------------------------------------------------------------------------
# SPACED-WINDOWS-PATH ARGV0 HOLE (2026-07-28, this change).
# `_RAW_HEAD_TOKEN_RE` above stops its raw-token capture at the FIRST
# WHITESPACE (`[^\s;&|]+`), so an argv0 head whose Windows path contains a
# space -- `C:\Program Files\Git\bin\git.exe`, git-for-Windows' DEFAULT
# install location, not an exotic edge case -- is only ever PARTIALLY
# captured (`C:\Program`), never recognized as a member of
# `_WINDOWS_ARGV0_NORMALIZE_BASENAMES`, and left completely unrewritten.
# Downstream `shlex.split` then does one of two things, NEITHER of which
# lands "git"/"bash"/... at argv0 position:
#   - backslash-separated (`C:\Program Files\Git\bin\git.exe`): POSIX shlex
#     eats each backslash as an escape character, mangling the path into
#     TWO garbage tokens (`C:Program`, `FilesGitbingit.exe`) with no
#     recognizable basename;
#   - forward-slash-separated (`C:/Program Files/Git/bin/git.exe`): no
#     escape-eating, but the UNQUOTED embedded space is still a real shlex
#     word-boundary, so the path splits into `C:/Program` (argv0) and
#     `Files/Git/bin/git.exe` (argument) regardless -- this module's
#     `_evaluate_tokenized`/`_git_subcommand_and_remaining_for_segment`
#     check ONLY `seg_tokens[0]`/`working[0]` (an argv0-POSITION identity
#     check, not a position-independent scan), so the correctly-suffixed
#     second fragment is never inspected as a candidate executable at all.
# So THIS GUARD evaluates the mangled tokens and sees no `git` at argv0,
# hence does not itself deny.
#
# RECONCILED 2026-07-29 (code-reviewer Finding 1, cross-guard contradiction
# with `block_subagent_commit.py`'s sibling analysis of the identical
# shape) -- correction to the framing above, not to the fix: this was
# originally labelled a "P0 security fix" on the premise that the guard's
# own silent-allow verdict means the underlying `git rebase`/`git push`
# ACTUALLY EXECUTES on a real Windows box -- i.e. that some invocation path
# resolves via raw `CreateProcess` successive-space-delimited-prefix
# resolution once this guard fails to deny. That premise does not hold for
# this project's actual harness: the Bash tool's execution shell on
# Windows is Git Bash / MSYS bash (see `docs/wiki/bash-on-windows-
# gotchas.md`, coordinator-content-repo) -- a genuine POSIX shell whose own `exec` does
# real word-splitting/backslash-escape processing BEFORE resolving an
# executable, and hands `CreateProcess` an already-resolved, already-quoted
# application name (never a raw, un-split command line with
# `lpApplicationName=NULL`, which is the specific precondition the
# successive-prefix hazard requires). So the SAME unquoted spaced path that
# mangles into garbage tokens for THIS GUARD'S classifier also mangles into
# garbage tokens for the REAL invoking shell -- the underlying `git`
# invocation itself fails to execute, independent of whether this guard
# denies it. There is no confirmed live exploit chain behind this fix on
# this harness's actual execution model; treat it as defense-in-depth
# classifier hardening (fail-closed on an ambiguous/malformed argv0 shape,
# and correctness for a security-relevant guard) rather than a fix for a
# demonstrated bypass. The fix itself is unchanged and still worth keeping
# for that reason -- ported into `block_subagent_commit.py` on the same
# reconciled basis (see that module's 2026-07-29-part-3 docstring entry).
#
# A REFERENCE FIX for exactly this argv0-head-path shape already exists in
# `dispatch_checks._normalize_windows_git_path_head`/
# `_WINDOWS_GIT_PATH_HEAD_RE` (committed `6bb7a8c4`) -- it captures the
# WHOLE head-position path INCLUDING embedded-space components via a
# non-greedy `(?:[^\\/\r\n]+?[\\/])*` component walk (space is not excluded
# from that character class, only the path separators and newlines are), so
# "Program Files" survives as part of ONE captured path instead of being a
# tokenizer boundary. NOT imported here: `dispatch_checks.py` already
# imports `_normalize_executable_basename` FROM this module (see this
# module's own W3-FIX-1 comment block near the top and this file's import
# block) -- a reverse import would be a direct two-module circular import,
# confirmed by inspection, not assumed. Mirrored instead, and widened from
# `git`-only to every basename `_WINDOWS_ARGV0_NORMALIZE_BASENAMES`
# recognizes (the reference function only ever needed `git`, since its
# caller `_command_really_invokes` is git-specific; this module's argv0
# hardening already covers bash/sh/zsh/python[3]/env/xargs for the
# no-space case via `_normalize_windows_wrapper_argv0` above, so the same
# widening applies here for consistency).
#
# Mirroring alone (bare backslash->forward-slash conversion, matching the
# reference function's own `_rewrite` byte-for-byte) is NOT sufficient for
# THIS module, though it is sufficient for the reference's own caller.
# `dispatch_checks._command_really_invokes` deliberately tolerates the
# residual unquoted-space split after conversion (its own docstring: "that
# is harmless here... the second fragment's OWN basename is still `git.exe`")
# because IT scans every token in the split for a recognized basename,
# position-independent. THIS module's argv0-head checks are POSITIONAL
# (`seg_tokens[0]`/`working[0]` only, by design -- see `_evaluate_tokenized`
# module comment "IDENTIFIES ... at each segment's argv[0] TOKEN position,
# never a raw-substring match"), so a bare separator-only rewrite would
# still leave the corrected path split into TWO tokens by the embedded
# space and still miss it at argv0. The rewrite below additionally
# single-quotes an UNQUOTED path that contains whitespace, so the whole
# space-containing path lands as ONE shlex token at argv0 -- an ALREADY
# double/single-quoted path (`"C:\Program Files\...\git.exe" push`) is left
# with its existing quoting, since POSIX shlex already keeps a quoted
# multi-word span as one token (confirmed: the pre-existing
# `test_windows_git_exe_quoted_double_with_space_denies` test passes today,
# unaffected by this whole gap, precisely because the caller already
# quoted it).
# ---------------------------------------------------------------------------
#: `[\\/]{1,2}` (not a single `[\\/]`) -- Review: code-reviewer, Finding 4
#: (P2, 2026-07-28): a UNC path (`\\server\share\Git\bin\git.exe`) opens
#: with TWO leading backslashes, not one. The original single-separator
#: anchor could consume only the first, and the component-repetition group
#: (`[^\\/\r\n]+?[\\/]`, which requires >=1 non-separator char before its
#: own separator) cannot consume a SECOND separator immediately following
#: the first with zero characters between them -- so the whole match failed
#: at the anchor position and a spaced UNC path fell through unrewritten to
#: the older pass, which itself does not handle an embedded space either
#: (see module comment above `_normalize_windows_argv0_head_path_with_spaces`
#: for why a bare separator-only rewrite is insufficient for spaced paths).
#: Widening the anchor to accept ONE OR TWO leading separators closes this
#: without opening anything new: a drive-letter or single-rooted path still
#: has exactly one separator present to match (the `{1,2}` quantifier is
#: greedy but there is nothing more to consume), so `C:\Program Files\...`
#: and `/usr/bin/git` are unaffected; only a genuine two-separator UNC/
#: double-slash head now also matches.
_WINDOWS_ARGV0_HEAD_PATH_RE = re.compile(
    r"(?P<sep>\A|[;&|\n])(?P<ws>\s*)(?P<q>[\"']?)"
    r"(?P<path>(?:[A-Za-z]:)?[\\/]{1,2}(?:[^\\/\r\n'\"]+?[\\/])*"
    r"(?:git|bash|sh|zsh|python3?(?:\.\d+)*|env|xargs)(?:\.exe)?)"
    r"(?P=q)(?=[\s;&|]|\Z)",
    re.IGNORECASE,
)


def _normalize_windows_argv0_head_path_with_spaces(cmd: str) -> str:
    """Rewrite a Windows absolute (drive-letter- or root-rooted) argv0-head
    path -- `\\`- or `/`-separated, possibly containing embedded-space
    components (`C:\\Program Files\\Git\\bin\\git.exe`), whose basename
    normalizes to a member of `_WINDOWS_ARGV0_NORMALIZE_BASENAMES` -- into
    its forward-slash equivalent, additionally wrapping it in single quotes
    when it was unquoted AND contains whitespace, so the whole path lands
    as ONE `shlex` token at argv0 position instead of splitting on the
    embedded space. See the module comment above `_WINDOWS_ARGV0_HEAD_PATH_RE`
    for why quoting (not just separator conversion) is required here.

    Runs BEFORE `_normalize_windows_wrapper_argv0` (see `check()`): once a
    matched path is quoted here, it no longer contains a bare `\\` outside
    the quotes, so the older pass's `if "\\" in token` gate finds nothing
    left to do for it and is unaffected -- this is a strict widening, not a
    replacement, of the older pass's coverage. A spaced UNC path
    (`\\\\server\\share\\Git\\bin\\git.exe`) is now covered too (Finding 4,
    2026-07-28 fix -- see `_WINDOWS_ARGV0_HEAD_PATH_RE`'s own comment for
    why the anchor needed widening from one leading separator to one-or-two).
    A bare RELATIVE path with no leading separator at all (`Git\\bin\\git.exe`,
    no drive letter, no root) is NOT covered -- this regex is deliberately
    rooted-path-anchored only, matching this function's own name/docstring
    ("absolute (drive-letter- or root-rooted)"); it still falls through
    unchanged to the older pass exactly as before.
    """

    def _rewrite(m: "re.Match[str]") -> str:
        sep, ws, q, path = m.group("sep"), m.group("ws"), m.group("q"), m.group("path")
        normalized = path.replace("\\", "/")
        if not q and re.search(r"\s", normalized) and not (re.match(r"[A-Za-z]:|//", path) or "\\" in path):
            # A spaced POSIX "path" is a command plus its arguments that happen to reach a
            # `/git`-shaped word later (e.g. `grep/git` inside a JSON operand), not one argv0.
            return m.group(0)
        if not q and re.search(r"\s", normalized):
            quoted = normalized.replace("'", "'\\''")
            return sep + ws + "'" + quoted + "'"
        return sep + ws + q + normalized + q

    return _WINDOWS_ARGV0_HEAD_PATH_RE.sub(_rewrite, cmd)


#: Exact `-n`/`--noexec` flag tokens (bug fix, 2026-07-21: state/bug-backlog/
#: 2026-07-21-subagent-guard-false-positive-bash-n-syn-5ef6ef52e2f9.yaml).
#: `-n`/`--noexec` puts bash/sh/zsh into READ-BUT-DO-NOT-EXECUTE mode -- the
#: shell parses the target for syntax errors and exits WITHOUT running a
#: single line of it, so `bash -n <script>` is safe regardless of what the
#: script contains. Matched as an EXACT standalone token only (never a
#: bundled short flag, never a substring of a filename): `bash weird-n-
#: name.sh` tokenizes to one `weird-n-name.sh` token that is never equal to
#: `-n`, so a filename cannot collide with this allowlist.
_NOEXEC_FLAG_TOKENS = frozenset({"-n", "--noexec"})

#: A long option's ATTACHED-value form (`--rcfile=/tmp/x`, `--init-file=x`),
#: matched as a whole token. Used by `_has_script_operand` below to treat any
#: such token as operand-bearing regardless of which option precedes the
#: `=` -- deliberately a shape match, not a named allowlist of "options that
#: source/execute" (`--rcfile`, `--init-file`, ...): a named list fails open
#: the moment bash grows a value-taking option nobody enumerated, which is
#: exactly the bug this fixes (2026-08-22).
_LONG_OPT_WITH_VALUE_RE = re.compile(r"^--[A-Za-z][A-Za-z0-9-]*=")


def _has_noexec_flag_before_script(interpreter_args: List[str]) -> bool:
    for tok in interpreter_args:
        if tok == "--":
            break
        if tok in _NOEXEC_FLAG_TOKENS:
            return True
        if tok.startswith("-"):
            continue
        break
    return False


def _has_script_operand(interpreter_args: List[str]) -> bool:
    """True if `interpreter_args` (the tokens AFTER a `bash`/`sh`/`zsh` name)
    contains a non-option OPERAND -- i.e. the argv actually names a script for
    the shell to run.

    An argv whose every remaining token is one of the shell's OWN option
    tokens names no script at all: `bash --version`, `bash --help`, `sh -l`
    print or set something and exit, and denying them as
    "interpreter-invoked script" describes an invocation that does not exist
    (bug fix, 2026-08-22: an option-only argv reached the bare-`<file>` deny
    branch purely on token COUNT).

    Option scanning matches `_has_noexec_flag_before_script`, with two
    deliberate edges:

    - A literal `--` ends option parsing, so a following token is an operand
      even though it starts with `-`: `bash -- --version` runs a script
      NAMED `--version` and stays denied.
    - A lone `-` is not an option; bash reads the script from stdin, whose
      content this guard cannot examine, so it counts as an operand and
      stays denied.

    An option that TAKES a value (`bash --rcfile <file>`, `bash -O <name>`)
    has its value counted as the operand. That is deliberately unchanged
    from the pre-fix token-count behaviour -- this predicate only ever
    withholds the deny from an argv with NO operand at all, so it can never
    open a shape the count check already denied. `-c` never reaches here:
    the `_BUNDLED_C_FLAG_RE` branch above claims it first, in every caller.

    ATTACHED-FORM VALUE FIX (2026-08-22, code-review finding on this same
    fix's landing): the space-separated case above (`--rcfile <file>`)
    already returns True on the value token, but the attached `=` form
    (`--rcfile=/tmp/evil.rc`) is a SINGLE token starting with `-`, so it fell
    into the "pure option, skip" branch and was never seen as carrying a
    script-bearing value at all -- an argv made entirely of such tokens
    (`bash --rcfile=/tmp/evil.rc --norc`) read as option-only and was
    ALLOWED, letting `--rcfile=`/`--init-file=` source an unexamined file.
    Fixed by treating ANY `--name=value` long option as operand-bearing,
    not by naming just `--rcfile`/`--init-file`: an allowlist of "known
    script-sourcing options" fails open the moment bash grows one this
    guard's author didn't enumerate, exactly the failure mode that produced
    this bug. Any option that takes an attached value is presumed capable of
    carrying one until proven otherwise -- consistent with the existing
    space-separated behaviour, which already denies on ANY value token
    without checking which option preceded it.
    """
    for idx, tok in enumerate(interpreter_args):
        if tok == "--":
            return idx + 1 < len(interpreter_args)
        if _LONG_OPT_WITH_VALUE_RE.match(tok):
            return True
        if tok.startswith("-") and tok != "-":
            continue
        return True
    return False


def _strip_env_prefix(tokens: List[str]) -> List[str]:
    if not tokens or tokens[0] != "env":
        return tokens
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.startswith("-"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        break
    return tokens[i:]


def _unwrap_and_classify(payload: str, depth: int) -> Optional[str]:
    """Apply the SAME git/rm/chmod-R matchers Layer 1/2 use to an unwrapped
    indirection payload (a `-c` string, or an `env`-stripped remainder),
    then recurse into any further indirection shape nested inside it.
    Returns a deny_kind label, or ``None`` if the payload is clean.

    ``strict=False`` on the `_evaluate_git_surface` call below (COMMAND-
    POSITION GIT-TOKEN FIX, 2026-07-28): this payload is NOT guaranteed to be
    real shell syntax -- it is the unwrapped body of an interpreter `-c`
    string, most often actual PYTHON SOURCE (`python -c 'subprocess.run(
    ["git", "push", "--force"])'` is the memo's own bypass example), so a
    shlex-derived "command position" is not a meaningful concept here and
    must NOT be used to allow-outright on a non-git-shaped head token.
    Confirmed live: `subprocess.run(["git", "push", "--force"])` shlex-
    tokenizes (as if it were shell text) to a glued, non-command-shaped
    token list (`['subprocess.run([git,', 'push,', '--force])']`) that
    strict mode would read as "confirmed not a git invocation" and allow --
    exactly the payload the indirection-wrapper hardening exists to catch.
    Non-strict mode preserves the ORIGINAL (pre-fix) full-token-scan
    behavior for this recursive payload-scan context only: a genuine shell
    command reaching `_evaluate_git_surface` from `check()`'s top-level
    `cmd_norm` still gets the strict, command-position-aware fix.
    """
    if _GIT_WORD_RE.search(payload):
        verdict = _evaluate_git_surface(payload, strict=False)
        if verdict is not None:
            return verdict
    if _RM_SURFACE_RE.search(payload) and _RM_DENY_RE.search(payload):
        if not _payload_rms_all_in_scratch(payload):
            return "rm -r/-f (recursive or force)"
    if _chmod_chown_is_recursive(payload):
        return "chmod/chown -R (recursive)"
    return _evaluate_wrapper_indirection(payload, depth)


def _simple_command_end(text: str, start: int) -> int:
    """Index where the simple command at `start` ends. A separator inside quotes, backticks or `$( )`
    does not end it, nor does a redirect's `&`; an unclosed quote runs to the end of `text` (deny side)."""
    quote, depth, i = "", 0, start
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return i
            depth -= 1
        elif depth == 0 and ch in ";|\n":
            if not (ch == "|" and text[i - 1] == ">"):
                return i
        elif depth == 0 and ch == "&" and text[i - 1] not in "<>" and text[i + 1 : i + 2] != ">":
            return i
        i += 1
    return len(text)


def _chmod_chown_is_recursive(text: str) -> bool:
    """True when a chmod/chown in `text` carries a recursive flag itself; another command's `-r` is not its flag."""
    for m in _CHMOD_CHOWN_RE.finditer(text):
        verb = text.index("ch", m.start())
        if _RECURSIVE_FLAG_RE.search(text[verb : _simple_command_end(text, verb)]):
            return True
    return False


# trap: `>` and `<` do not end the segment: a redirect target becomes an operand and fails the scratch check (deny).
_PAYLOAD_RM_END_RE = re.compile(r"""['"`);&|\n]""")


def _payload_rms_all_in_scratch(payload: str) -> bool:
    """True when every `rm -r/-f` in an unwrapped `-c` payload deletes only scratch targets, judged
    by the same per-operand resolver a top-level `rm` gets. Each `rm` is read up to the first
    quote, `)` or command separator; an operand that cut leaves unresolvable stays denied."""
    if _cd_precedes_delete(payload):
        return False
    found = False
    for m in _RM_DENY_RE.finditer(payload):
        start = payload.index("rm", m.start())
        tail = payload[start:]
        end = _PAYLOAD_RM_END_RE.search(tail)
        if not _rm_operands_all(tail[: end.start()] if end else tail, _operand_is_in_repo_scratch):
            return False
        found = True
    return found


#: xargs options that consume a SEPARATE following argv token as their
#: value (short and long spellings) -- used by `_xargs_command_head` to
#: skip past xargs's OWN flags when hunting for the command it will run.
_XARGS_SHORT_VALUE_FLAGS = frozenset({"-n", "-L", "-P", "-I", "-d", "-E", "-s", "-a"})
_XARGS_LONG_VALUE_FLAGS = frozenset(
    {
        "--max-args", "--max-lines", "--max-procs", "--replace",
        "--delimiter", "--max-chars", "--arg-file",
    }
)

#: Commands xargs may assemble that cannot write -- an xargs invocation
#: whose own resolved command head is one of these (or has no head at all,
#: which means xargs runs its default, `echo`) is read-only, so the opaque-
#: indirection advisory is silent for it (module docstring "xargs advisory").
_XARGS_READ_ONLY_HEADS = frozenset(
    {
        "grep", "rg", "cat", "head", "tail", "wc", "ls", "stat", "file",
        "echo", "basename", "dirname", "realpath", "sha256sum", "md5sum",
    }
)


def _xargs_command_head(tokens: List[str]) -> Optional[str]:
    """Return the normalized basename of the command xargs will run, given
    the argv tokens AFTER `xargs` itself, or ``None`` when no command head
    is present (a bare `xargs` runs its default, `echo`, which is read-only).

    Skips xargs's own option tokens, including value-taking ones in both
    their separate-token (`-n 1`, `--max-args 1`) and attached forms
    (`-n1`, `-I{}`, `--max-args=1`), so `xargs -n1 -I{} cat {}` resolves to
    `cat`, never `-I{}` or its value.
    """
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in _XARGS_SHORT_VALUE_FLAGS or tok in _XARGS_LONG_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _XARGS_LONG_VALUE_FLAGS):
            i += 1
            continue
        if (
            len(tok) > 2
            and tok[0] == "-"
            and tok[1] != "-"
            and tok[:2] in _XARGS_SHORT_VALUE_FLAGS
        ):
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        break
    if i >= n:
        return None
    return _normalize_interpreter_basename(_normalize_executable_basename(tokens[i]))


def _xargs_head_is_read_only(tokens: List[str]) -> bool:
    """True iff xargs's own resolved command head (per
    `_xargs_command_head`) is read-only, or absent entirely (defaults to
    `echo`)."""
    head = _xargs_command_head(tokens)
    return head is None or head in _XARGS_READ_ONLY_HEADS


def _evaluate_wrapper_indirection(cmd_text: str, depth: int = 0) -> Optional[str]:
    if depth > _MAX_INDIRECTION_DEPTH:
        return "indirection nesting too deep (fails closed)"

    # Quote-aware segmentation (2026-07-26 fix): a naive `re.split(r"[;&|\n]+",
    # cmd_text)` split on the raw text -- as this function did until now --
    # breaks a `;`/`&`/`|` that is INSIDE a quoted argument value (e.g.
    # `--title "some title; with a semicolon"`) into two bogus segments, one
    # of which is a dangling unterminated-quote fragment. That fragment still
    # matched `_WRAPPER_PROBE_RE` (it retained the `python3`/`bash`/etc.
    # token) and then failed `shlex.split`, tripping the fail-closed
    # "unparseable indirection wrapper" branch on a perfectly ordinary quoted
    # value -- a false positive, not a real indirection attempt. Reuse the
    # same punctuation-aware tokenizer the authoritative tokenized pass uses
    # (`_tokenize_full_command`/`_segments_from_tokens`): it treats an
    # unquoted `;`/`&`/`|` as a real separator but keeps a quoted one attached
    # to its word, so a genuine command-chaining `;` outside quotes still
    # yields a separate segment (and still denies below) while one embedded
    # in a quoted value does not.
    all_tokens = _tokenize_full_command(cmd_text)
    if all_tokens is None:
        return "unparseable indirection wrapper (fails closed)"

    for tokens, _pipe_before in _segments_from_tokens(all_tokens):
        if not tokens:
            continue
        seg = " ".join(shlex.quote(t) for t in tokens)
        if not _WRAPPER_PROBE_RE.search(seg):
            continue

        was_env_wrapped = tokens[0] == "env"
        tokens = _strip_env_prefix(tokens)
        if not tokens:
            continue

        head_base = _normalize_executable_basename(tokens[0])
        head_base = _normalize_interpreter_basename(head_base)

        if head_base == "xargs":
            if _xargs_head_is_read_only(tokens[1:]):
                continue
            return "xargs <cmd> (command assembled from stdin -- indirection wrapper)"

        if head_base in _C_FLAG_INTERPRETERS:
            if head_base in _SHELL_FILE_INTERPRETERS and _has_noexec_flag_before_script(
                tokens[1:]
            ):
                continue

            c_flag_positions = [
                i for i in range(1, len(tokens)) if _BUNDLED_C_FLAG_RE.match(tokens[i])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < len(tokens):
                    inline_payload = tokens[idx + 1]
                else:
                    inline_payload = " ".join(shlex.quote(t) for t in tokens[idx + 1 :]) or seg
                verdict = _unwrap_and_classify(inline_payload, depth + 1)
                if verdict is not None:
                    return f"{head_base} -c '<inline>' -> {verdict}"
                continue
            if head_base in _SHELL_FILE_INTERPRETERS and _has_script_operand(
                tokens[1:]
            ):
                return (
                    f"{head_base} <file> (interpreter-invoked script -- "
                    "indirection wrapper, script content unexamined)"
                )
            # python/python3 without `-c` (e.g. `python3 -m pytest`,
            # `python3 script.py --flag`) is NOT an enumerated bypass shape
            # -- allow, do not fall through to recursion (recursing on
            # UNCHANGED text would just re-match this same branch forever,
            # eventually hitting the depth cap and denying anyway -- the
            # opposite of the intended "not an enumerated shape" outcome).
            continue

        # `head_base` is neither `xargs` nor a `-c`/file-shaped interpreter.
        # Only recurse if `env`-stripping actually made progress (the
        # remaining tokens differ from the original segment) -- e.g.
        # `env FOO=1 <nested-wrapper>` chains resolving back to a direct
        # destructive-verb check. A bare, non-wrapper command that merely
        # matched the cheap `_WRAPPER_PROBE_RE` via an unrelated substring
        # is NOT re-recursed on unchanged text (same infinite-recursion
        # hazard as the python fallthrough above).
        if was_env_wrapped:
            remainder = " ".join(shlex.quote(t) for t in tokens)
            verdict = _unwrap_and_classify(remainder, depth + 1)
            if verdict is not None:
                return verdict

    return None


# v2 MATCHER CLASSES (module comment "DESTRUCTIVE-ACTION GUARD v2"): docker,
# kill/pkill, DB-client. Each function below tokenizes the FULL command once
# (`_tokenize_full_command`, same helper the wrapper-indirection evaluator
# above already uses -- no new spawn) and walks its segments, stripping a
# leading `env` prefix (`_strip_env_prefix`) so `env FOO=bar docker rm x`
# still resolves `docker` at the true command-position head. An unparseable
# command (`_tokenize_full_command` returns ``None``) allows outright for
# ALL THREE -- consistent with this module's existing fail-open posture on
# infra/parse failure (module docstring "FAIL POSTURE").

_DOCKER_READONLY_VERBS = frozenset(
    {"ps", "images", "logs", "inspect", "version", "info", "top", "diff", "port", "stats"}
)
#: Top-level destructive verbs (``docker rm ...``, ``docker rmi ...``).
_DOCKER_DESTRUCTIVE_VERBS = frozenset({"rm", "rmi", "prune"})
#: Resource-namespace subcommands (``docker <namespace> <action>``) whose
#: ``prune``/``rm`` action is the SAME memo-named destructive op, just
#: spelled through docker's real namespaced CLI shape (`docker system
#: prune`, `docker container prune`, `docker volume rm`, ...) rather than
#: the bare top-level verb -- recognizing this nesting is not a widening of
#: the memo's three named verbs, only recognizing docker's actual grammar
#: for them.
_DOCKER_NAMESPACE_VERBS = frozenset({"system", "container", "image", "volume", "network"})
_DOCKER_NAMESPACE_DESTRUCTIVE_ACTIONS = frozenset({"prune", "rm"})


def _docker_command_verb(tokens: List[str]) -> "tuple[Optional[str], Optional[str]]":
    """Return ``(verb, subverb)`` for a docker invocation's argv tokens
    AFTER the ``docker`` head, skipping docker's own global options (``-D``,
    ``--config <path>``, ...) to find the first non-flag token as ``verb``.
    ``subverb`` is the next non-flag token after ``verb`` (used for the
    namespaced ``<namespace> prune``/``<namespace> rm`` shape) -- ``None``
    when absent.
    """
    i, n = 0, len(tokens)
    while i < n and tokens[i].startswith("-"):
        i += 1
    if i >= n:
        return None, None
    verb = tokens[i]
    j = i + 1
    while j < n and tokens[j].startswith("-"):
        j += 1
    subverb = tokens[j] if j < n else None
    return verb, subverb


def _evaluate_docker_surface(cmd_norm: str) -> Optional[str]:
    """Deny the memo's named destructive docker verbs -- ``rm``/``rmi``/
    ``prune``, whether invoked bare (``docker rm ...``) or through docker's
    namespaced CLI shape (``docker system prune``, ``docker volume rm``,
    ...). Read-only introspection (``_DOCKER_READONLY_VERBS``) and every
    OTHER docker verb this matcher does not enumerate allow -- a NAMED deny
    list, not a default-deny surface (see module comment "DESTRUCTIVE-ACTION
    GUARD v2").
    """
    all_tokens = _tokenize_full_command(cmd_norm)
    if all_tokens is None:
        return None
    for tokens, _pipe_before in _segments_from_tokens(all_tokens):
        if not tokens:
            continue
        working = _strip_env_prefix(tokens)
        if not working:
            continue
        head_base = _normalize_executable_basename(working[0])
        if head_base != "docker":
            continue
        verb, subverb = _docker_command_verb(working[1:])
        if verb is None or verb in _DOCKER_READONLY_VERBS:
            continue
        if verb in _DOCKER_DESTRUCTIVE_VERBS:
            return f"docker {verb} (destructive)"
        if verb in _DOCKER_NAMESPACE_VERBS and subverb in _DOCKER_NAMESPACE_DESTRUCTIVE_ACTIONS:
            return f"docker {verb} {subverb} (destructive)"
    return None


#: The ONLY flag this matcher treats as a no-signal liveness check
#: (`kill -0 <pid>` tests existence, sends nothing). Any other signal needs
#: every target PID proven owned by the calling agent.
_KILL_LIVENESS_ONLY_RE = re.compile(r"^-0$")

#: (raw agent_id, session_id) of the payload under evaluation, for the
#: PowerShell leg whose classifier signature carries no payload.
_AGENT_CTX: "contextvars.ContextVar[tuple]" = contextvars.ContextVar(
    "_subagent_agent_ctx", default=("", "")
)


def _all_pids_owned_by_agent(values: List[str], agent_id: str, session_id: str) -> bool:
    """True when `values` is non-empty, all numeric, and every PID is proven
    launched by `agent_id` (ledger plus process-table read)."""
    if not values or not agent_id:
        return False
    pids = []
    for value in values:
        if not value.isdigit():
            return False
        pids.append(int(value))
    from coordinator_core.bash_guards.agent_process_ownership import pid_owned_by_agent

    return all(pid_owned_by_agent(p, agent_id, session_id) for p in pids)


_KILL_SIGNAL_FLAG_RE = re.compile(r"^-(?:\d{1,2}|(?:SIG)?[A-Za-z]{2,8})$")


def _kill_targets_owned_pids(args: List[str], agent_id: str, session_id: str) -> bool:
    """`kill [-SIGNAL | -s SIGNAL | -n NUM] [--] <numeric pid>...` where every
    pid is owned by the agent. Anything else (job specs, `$!`, negative or
    zero pids, name-based `pkill`) is not provable."""
    pids: List[str] = []
    i = 0
    seen_signal = False
    while i < len(args):
        tok = args[i]
        if tok == "--":
            pids.extend(args[i + 1 :])
            break
        if tok in ("-s", "-n") and not seen_signal and i + 1 < len(args):
            seen_signal = True
            i += 2
            continue
        if _KILL_SIGNAL_FLAG_RE.match(tok) and not seen_signal and not pids:
            seen_signal = True
            i += 1
            continue
        pids.append(tok)
        i += 1
    return _all_pids_owned_by_agent(pids, agent_id, session_id)


_PS_STOP_PROCESS_SAFE_SWITCHES = frozenset({"-force", "-passthru", "-whatif"})
_PS_STOP_PROCESS_SAFE_VALUED = frozenset({"-erroraction", "-ea"})


def _ps_stop_process_targets_owned_pids(rest: List[str]) -> bool:
    """`Stop-Process -Id <n>[,<n>...]` (plus `-Force`/`-PassThru`/`-WhatIf`/
    `-ErrorAction x`) where every pid is owned by the agent in `_AGENT_CTX`. `-Name`,
    `-InputObject`, positional or pipeline-fed targets are not provable."""
    values: List[str] = []
    i = 0
    while i < len(rest):
        low = rest[i].lower()
        if low in _PS_STOP_PROCESS_SAFE_SWITCHES:
            i += 1
        elif low in _PS_STOP_PROCESS_SAFE_VALUED and i + 1 < len(rest):
            i += 2
        elif low == "-id" or low.startswith("-id:"):
            tail = low[4:]
            i += 1
            if tail:
                values.extend(v for v in tail.split(",") if v)
            else:
                if i < len(rest) and rest[i] == ":":
                    i += 1
                while i < len(rest):
                    values.extend(v for v in rest[i].split(",") if v)
                    i += 1
                    if i < len(rest) and rest[i] == ",":
                        i += 1
                        continue
                    break
        else:
            return False
    agent_id, session_id = _AGENT_CTX.get()
    return _all_pids_owned_by_agent(values, agent_id, session_id)


def _evaluate_kill_surface(cmd_norm: str, agent_id: str = "", session_id: str = "") -> Optional[str]:
    """Deny `kill`/`pkill`/`killall` UNLESS the only flag token present is
    the bare liveness-check `-0`, or the segment is a `kill` whose numeric
    PIDs are all proven launched by `agent_id` (`pid_owned_by_agent`).
    pkill and killall match by name and are never allowed.
    """
    all_tokens = _tokenize_full_command(cmd_norm)
    if all_tokens is None:
        return None
    for tokens, _pipe_before in _segments_from_tokens(all_tokens):
        if not tokens:
            continue
        working = _strip_env_prefix(tokens)
        if not working:
            continue
        head_base = _normalize_executable_basename(working[0])
        if head_base not in ("kill", "pkill", "killall"):
            continue
        flags = [tok for tok in working[1:] if tok.startswith("-") and tok != "--"]
        if flags == ["-0"] or (len(flags) == 1 and _KILL_LIVENESS_ONLY_RE.match(flags[0])):
            continue
        if head_base == "kill" and _kill_targets_owned_pids(working[1:], agent_id, session_id):
            continue
        return f"{head_base} (process signal -- target not proven launched by this agent)"
    return None


#: Fixed set of DB-client binaries the memo names -- deliberately NOT a
#: free-text "any binary that looks like a DB client" match.
_DBCLIENT_BASENAMES = frozenset({"psql", "mysql", "mariadb", "sqlite3"})
_DBCLIENT_STATEMENT_FLAGS = frozenset({"-c", "--command", "-e", "--execute"})
#: word-boundary, case-insensitive -- matches a DROP/TRUNCATE STATEMENT, not
#: a table/column merely named "drop_x" (word boundary excludes the
#: trailing underscore-joined suffix).
_DB_DESTRUCTIVE_STATEMENT_RE = re.compile(r"\b(?:DROP|TRUNCATE)\b", re.IGNORECASE)


def _evaluate_dbclient_surface(cmd_norm: str) -> Optional[str]:
    """For a fixed DB-client binary, inspect the statement text passed via
    `-c`/`--command`/`-e`/`--execute` (space- or `=`-attached) for a
    DROP/TRUNCATE keyword and deny only then -- a concrete client-binary +
    flag rule (module comment "DESTRUCTIVE-ACTION GUARD v2"), not a naive
    word-match over the whole command. `SELECT`, any other read-only
    statement, or an invocation with none of these flags at all
    (interactive session, unexamined) allows.
    """
    all_tokens = _tokenize_full_command(cmd_norm)
    if all_tokens is None:
        return None
    for tokens, _pipe_before in _segments_from_tokens(all_tokens):
        if not tokens:
            continue
        working = _strip_env_prefix(tokens)
        if not working:
            continue
        head_base = _normalize_executable_basename(working[0])
        if head_base not in _DBCLIENT_BASENAMES:
            continue
        rest = working[1:]
        for idx, tok in enumerate(rest):
            flag, value = tok, None
            if "=" in tok:
                maybe_flag, _, maybe_value = tok.partition("=")
                if maybe_flag in _DBCLIENT_STATEMENT_FLAGS:
                    flag, value = maybe_flag, maybe_value
            elif tok in _DBCLIENT_STATEMENT_FLAGS and idx + 1 < len(rest):
                value = rest[idx + 1]
            if flag in _DBCLIENT_STATEMENT_FLAGS and value is not None:
                if _DB_DESTRUCTIVE_STATEMENT_RE.search(value):
                    return f"{head_base} {flag} (DROP/TRUNCATE statement)"
    return None


_CHECKOUT_KEYWORD_RE = re.compile(r"\bcheckout\b")
_CHECKOUT_DASHDASH_RE = re.compile(r"\bcheckout\b.*--(?:\s|$)")
_CHECKOUT_PATHSPEC_RE = re.compile(r"\bcheckout\b\s+[A-Za-z0-9_.-]*/[A-Za-z0-9_./-]*")

# Anchored to an actual `git restore` SUBCOMMAND invocation (`git`, then
# optional bare short/long global flags, then `restore` as the next word) --
# NOT the bare word `restore` appearing anywhere in the segment's free text.
# Fix for a live false positive: `git commit -m "restore the carve-out"`
# (the word "restore" inside a quoted commit-message operand, nowhere near
# an actual subcommand position) was denied as "git restore (working tree)"
# by this legacy free-text classifier. `block_subagent_commit.py`'s own
# module docstring documents this collision under "Known pre-existing
# false-positive NOT inherited here" -- this is that fix, applied at the
# source. Accepted narrow gap (module's existing accepted-tradeoff style,
# see e.g. the cross-segment-dataflow note above): a global flag that
# consumes a separate value token before the subcommand (`git -C <dir>
# restore ...`) is no longer matched here -- this legacy path is reached
# only for a genuinely unparseable segment or a `strict=False` indirection-
# payload scan (see `_git_subcommand_and_remaining_for_segment`), where a
# real `-C <dir>` shape is vanishingly rare; a real shell segment with a
# clean `-C` invocation shlex-tokenizes fine and is already handled by the
# anchored classifier (`_evaluate_git_segment_anchored`'s `subcmd ==
# "restore"` branch), never reaching this fallback at all.
_RESTORE_KEYWORD_RE = re.compile(r"\bgit\b(?:\s+--?[\w-]+)*\s+restore\b")
_RESTORE_WORKTREE_RE = re.compile(r"(?:-W|--worktree)(?:\s|$)")
_RESTORE_STAGED_RE = re.compile(r"(?:--staged|(?:^|\s)-S(?:\s|$))")

_RESET_KEYWORD_RE = re.compile(r"(?:^|\s)reset(?:\s|$)")
_RESET_STRIP_PREFIX_RE = re.compile(r".*(?:^|\s)reset(?:\s|$)")
_RESET_REF_RE = re.compile(r"(?:HEAD|@\{|[0-9a-f]{7,40}|/)")
_DASHDASH_SEP_RE = re.compile(r"--(?:\s|$)")

_STASH_APPLY_RE = re.compile(r"\bstash\b.*\bapply\b")
#: `stash` subcommands OTHER than the sweep-everything push/bare shape --
#: read-only (`list`/`show`) or a different write shape entirely
#: (`branch`/`store`) not targeted by the 2026-07-26
#: unscoped-stash-gap-close fix (module docstring "UNSCOPED-STASH GAP
#: CLOSE"). `pop`/`apply`/`drop`/`clear` are deliberately NOT here -- they
#: are matched (and returned on) by their own dedicated regexes above/below.
#: `save` is deliberately ABSENT (2026-07-28): `git stash save [<msg>]` is the
#: pre-2.16 deprecated spelling of `git stash push [-m <msg>]` with identical
#: working-tree effect, so listing it here as a non-sweep "other action"
#: exempted a real unscoped sweep from the rule below.
_STASH_OTHER_ACTION_WORD_RE = re.compile(
    r"\bstash\b\s+(?:list|show|branch|store|pop)\b"
)
#: `git stash create` writes a stash commit of every uncommitted change
#: (DoE floor verb set: bare, push, save, create, apply, pop); denied for a
#: subagent regardless of a `--` token, which `create` does not treat as a
#: pathspec.
_STASH_CREATE_RE = re.compile(r"\bstash\b\s+create\b")
_REBASE_RE = re.compile(r"\brebase\b")
_HARD_FLAG_RE = re.compile(r"--hard")
_RESET_WORD_RE = re.compile(r"\breset\b")
_COMMIT_WORD_RE = re.compile(r"\bcommit\b")
_AMEND_FLAG_RE = re.compile(r"--amend")
_PUSH_WORD_RE = re.compile(r"\bpush\b")
_PUSH_FORCE_RE = re.compile(
    r"(?:--force(?:[^\-=]|$)|(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*(?:\s|$)|(?:^|[\s\"'])\+[^\s]+)"
)


def _seg_forcing_form_scan_text(seg: str) -> str:
    """Narrow `seg` to the argv of the `git` it invokes, for the LEGACY
    path's `_PUSH_FORCE_RE` only -- or return `seg` whole when that cannot
    be established.

    The anchored path (`_evaluate_git_segment_anchored`) already has this
    right for every other option gate: its docstring records that the
    2026-07-25 hardening scoped checkout/switch/branch/tag/merge/pull/
    config to `remaining_text` "never `seg`" so a pre-subcommand token
    cannot false-trip a subcommand-local check. Push kept scanning `seg`,
    and the legacy path -- which is where a WRAPPED invocation lands,
    because the anchored callers all require `tokens[0]` to normalize to
    `git` -- never had the scoping at all.

    The reachable consequence, reproduced 2026-09-01 against this module:

        /usr/bin/time -f "%e" git push   ->  "git push --force"

    `time` takes `-f FORMAT`. The push is a plain no-argument push. Same
    defect as CHECK 2's in `dispatch_checks` (see `_seg_forcing_form_scan_
    text` there and `TestCheck2WrapperOwnFlagsAreNotGitsFlags`); reported
    together by example-retrieval-repo-em in `cross-repo/inbox/2026-09-01-example-retrieval-repo-
    em-push-cadence-cap-below-noop-floor.md`.

    Deliberately NOT imported from `dispatch_checks` -- these two modules
    keep their force-form regexes separately for the same reason
    `_real_git_subcommand` is not shared: different token-source contracts,
    and a guard that fails closed on its own terms beats one coupled to a
    sibling's parsing assumptions.

    Cannot open a bypass: `--force` and `+refspec` are push ARGUMENTS, so a
    genuine forcing push carries them after the `git` token and stays in
    the scanned text. Fails CLOSED to the whole segment on a heredoc
    marker, an untokenizable segment, or no `git` token at all -- so the
    free-text fallback this legacy path exists to provide keeps firing on
    exactly the segments it always did.
    """
    if "<<" in seg:
        return seg
    if _exceeds_tokenizable_ceiling(seg):
        return seg
    try:
        tokens = shlex.split(seg, posix=True)
    except ValueError:
        return seg
    for idx, tok in enumerate(tokens):
        if _normalize_executable_basename(tok) == "git":
            return " ".join(tokens[idx:])
    return seg
_BRANCH_WORD_RE = re.compile(r"\bbranch\b")
_BRANCH_DASH_D_UPPER_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*D[a-zA-Z]*(?:\s|$)")
_DASH_D_OR_DELETE_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*d[a-zA-Z]*(?:\s|$)|--delete")
_DASH_F_OR_FORCE_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*(?:\s|$)|--force")
_STASH_DROP_CLEAR_RE = re.compile(r"\bstash\b.*\b(?:drop|clear)\b")
_TAG_WORD_RE = re.compile(r"\btag\b")
_REFLOG_WORD_RE = re.compile(r"\breflog\b")
_REFLOG_ACTION_RE = re.compile(r"\b(?:delete|expire)\b")
_FILTER_BRANCH_REPO_RE = re.compile(r"\bfilter-branch\b|\bfilter-repo\b")
_CLEAN_WORD_RE = re.compile(r"\bclean\b")
_CLEAN_FD_RE = re.compile(
    r"(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*d[a-zA-Z]*(?:\s|$)|(?:^|\s)-[a-zA-Z]*d[a-zA-Z]*f[a-zA-Z]*(?:\s|$)"
)
_CLEAN_DRY_RUN_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*n[a-zA-Z]*(?:\s|$)|(?:^|\s)--dry-run(?:\s|$)")
_CLEAN_FORCE_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*(?:\s|$)|(?:^|\s)--force(?:\s|$)")


def _clean_destroys(text: str, *, anchored: bool) -> bool:
    """True when a `git clean` argument text deletes untracked content: anything but a dry run.

    `anchored` text is the argv after the `clean` subcommand, so any non-dry run denies. Free text (the legacy
    path) may be a prose mention of "clean", so it denies only on a force flag or the -fd cluster.
    """
    if _CLEAN_DRY_RUN_RE.search(re.split(r"\s--(?:\s|$)", text, maxsplit=1)[0]):
        return False
    return anchored or bool(_CLEAN_FD_RE.search(text) or _CLEAN_FORCE_RE.search(text))

#: LEGACY-PATH `worktree`/`remote` second-level classification (2026-07-25
#: fix, P2(b) -- supersedes the prior minimal patch of the same date).
#: `worktree`/`remote` used to sit in `_SAFE_VERB_RE` below as BARE VERBS
#: with no second-level-subcommand check at all, so ANY form -- mutating or
#: not -- free-text-matched the bare word and fell through to the
#: safe-forward allowlist uninspected. A first pass added
#: `_WORKTREE_MUTATE_RE`/`_REMOTE_MUTATE_RE` to deny the KNOWN-mutating
#: forms, but left an unenumerated `git worktree <novel-verb>` falling
#: through to `_SAFE_VERB_RE` and allowing -- i.e. still allow-by-default on
#: anything not on the closed mutating list, which is exactly the
#: enumeration-plus-ambiguity-routing combination that let the `--namespace`
#: P0 reach production (a not-yet-enumerated future git worktree/remote verb
#: is unreachable via the anchored path's default-deny, but IS reachable via
#: legacy through an unenumerated global flag forcing ambiguous routing).
#:
#: INVERTED here per the same "unknown means deny, not allow" fix already
#: applied to the anchored classifier -- but WITHOUT argv-position
#: extraction (deliberately not restructuring legacy into a tokenizer): a
#: lightweight `_NEXT_WORD_AFTER_RE` capture of whatever plain word
#: immediately follows the literal `worktree`/`remote` token (still free
#: text, just a single extra regex step, not shlex/argv walking) is checked
#: against the small READ-ONLY sets below; anything else -- an unrecognized
#: word, OR one of the already-known mutating words -- denies. No
#: following word at all (bare `git worktree`/`git remote`) allows, matching
#: the anchored path's bare-invocation behavior. `_WORKTREE_MUTATE_RE`/
#: `_REMOTE_MUTATE_RE` are kept ONLY for their more specific deny-reason
#: text on the already-known forms; the next-word fallback below is what
#: actually closes the default-deny gap.
_WORKTREE_MUTATE_RE = re.compile(
    r"\bworktree\b.*\b(?:add|remove|prune|move|repair|unlock|lock)\b"
)
_REMOTE_MUTATE_RE = re.compile(
    r"\bremote\b.*\b(?:add|remove|rm|rename|set-url|set-head|set-branches|prune|update)\b"
)
_WORKTREE_WORD_RE = re.compile(r"\bworktree\b")
_REMOTE_WORD_RE = re.compile(r"\bremote\b")
_NEXT_WORD_AFTER_RE = re.compile(r"\s+(\S+)")
_LEGACY_WORKTREE_READONLY = frozenset({"list"})
_LEGACY_REMOTE_READONLY = frozenset({"-v", "show", "get-url"})

#: `git apply` flags that only report on a patch, and those that make it write.
_APPLY_REPORT_FLAGS = frozenset({"--check", "--stat", "--numstat", "--summary"})
_APPLY_WRITE_FLAGS = frozenset({"--apply", "--index", "--cached", "--3way", "-3", "--reject", "--intent-to-add", "-N", "--unsafe-paths"})
#: Flags a worktree-only `git apply` may carry; every other flag refuses.
_APPLY_PLAIN_FLAGS = frozenset({
    "--check", "--stat", "--numstat", "--summary", "--apply", "-v", "--verbose", "-q", "--quiet",
    "-R", "--reverse", "--recount", "--inaccurate-eof", "--allow-empty", "--binary", "-z",
    "--unidiff-zero", "--ignore-space-change", "--ignore-whitespace", "--no-add",
})
_APPLY_VALUE_FLAG_RE = re.compile(r"^(?:--whitespace=[a-z-]+|--(?:exclude|include)=.+|-C\d+|-p\d+)$")
_APPLY_PATCH_MAX_BYTES = 4 * 1024 * 1024
_APPLY_NAME_LINE_RE = re.compile(
    r"^(?:--- |\+\+\+ |rename (?:from|to) |copy (?:from|to) |diff --git )(.*)$"
)
_APPLY_CHAIN_RE = re.compile(r"[;|\n`]|&&|\$\(")
_APPLY_DOTDOT_RE =re.compile(r"(?:^|[/\s])\.\.(?:[/\s]|$)")


def _apply_name_escapes(raw: str, strip: int) -> bool:
    """True when a patch header name can land outside the repo root (stripped or not)."""
    name = raw.split("\t")[0].strip().replace("\\", "/")
    if name == "/dev/null" or not name:
        return False
    if name.startswith(('"', "/")) or _APPLY_DOTDOT_RE.search(name) or re.match(r"^[A-Za-z]:", name):
        return True
    parts = name.split("/")
    if len(parts) > strip:
        stripped = "/".join(parts[strip:])
        if stripped.startswith("/") or re.match(r"^[A-Za-z]:", stripped):
            return True
    return False


def _apply_worktree_refusal(seg: str, remaining: List[str]) -> Optional[str]:
    """None when a worktree `git apply` is admitted, else the refusal reason.

    Admitted: only `_APPLY_PLAIN_FLAGS`/`--directory=<in-repo>` flags, patch operands that are
    readable files inside the repo root, and every path a patch header names resolving inside
    the root. No index, 3way, reject or unsafe-paths form; unparseable input refuses.
    """
    ctx = _SP_CTX.get()
    scratch_dir = _apply_scratch_target(seg)
    if scratch_dir is not None:
        return _apply_scratch_refusal(remaining, scratch_dir, ctx)
    if ctx is None or ctx[2] or re.search(r"(?:^|\s)git\s+(?:\S+\s+)*?(?:-C|-c|--git-dir|--work-tree)\b", seg):
        return "worktree apply needs a resolvable cwd and no cd/-C/--git-dir"
    root = _repo_root_of(Path(ctx[0]))
    if root is None:
        return "worktree apply needs a repo cwd"
    if _APPLY_CHAIN_RE.search(_RAW_CMD.get()):
        return "chained command could rewrite the patch after it is inspected"
    real_root = os.path.realpath(str(root))
    parsed = _apply_parse_operands(remaining)
    if isinstance(parsed, str):
        return parsed
    strip, patches = parsed
    for patch in patches:
        full = os.path.realpath(patch if os.path.isabs(patch) else os.path.join(ctx[0], patch))
        try:
            inside = os.path.commonpath([full, real_root]) == real_root
        except ValueError:
            inside = False
        if not inside:
            return "patch file outside the repo root"
        refusal = _apply_patch_text_refusal(full, strip)
        if refusal:
            return refusal
    return None


def _apply_parse_operands(remaining: List[str]) -> "Tuple[int, List[str]] | str":
    """`(strip, patch operands)` for an apply argv made only of admitted flags, else the refusal reason."""
    strip = 1
    patches: List[str] = []
    for tok in remaining:
        if tok.startswith("-") and tok != "-":
            if tok in _APPLY_PLAIN_FLAGS or _APPLY_VALUE_FLAG_RE.match(tok):
                if tok.startswith("-p"):
                    strip = int(tok[2:])
                continue
            if tok.startswith("--directory="):
                prefix = tok[len("--directory="):].replace("\\", "/")
                if not prefix or prefix.startswith("/") or re.match(r"^[A-Za-z]:", prefix) or _APPLY_DOTDOT_RE.search(prefix):
                    return "--directory outside the repo"
                continue
            return f"flag {tok} not admitted (index/3way/reject/unsafe-paths stay denied)"
        patches.append(tok)
    if not patches or "-" in patches:
        return "needs a patch file operand"
    return strip, patches


def _apply_patch_text_refusal(full: str, strip: int, *, links: bool = False) -> Optional[str]:
    """Refusal reason for the patch file at `full` (size, readability, header names), else None.
    `links` also refuses a symlink mode line."""
    try:
        if os.path.getsize(full) > _APPLY_PATCH_MAX_BYTES:
            return "patch file too large to inspect"
        text = Path(full).read_bytes().decode("utf-8", "replace")
    except OSError:
        return "patch file unreadable"
    names = 0
    for line in text.splitlines():
        if links and re.match(r"^(?:new file mode|new mode|old mode|index \S+) ?(?:\S+ )?120000\b", line):
            return "patch creates or changes a symlink"
        m = _APPLY_NAME_LINE_RE.match(line)
        if not m:
            continue
        names += 1
        if _apply_name_escapes(m.group(1), strip):
            return "patch names a path outside the repo root"
    if not names:
        return "patch has no recognizable file headers"
    return None


_APPLY_SCRATCH_CHAIN_RE = re.compile(r"[;|&\n`<>]|\$\(")
_APPLY_UNRESOLVABLE_RE = re.compile(r"[$`~*?\[\]{}]")


def _norm_cf(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)).casefold()


def _strictly_under(path: str, base: str) -> bool:
    p, b = _norm_cf(path), _norm_cf(base)
    return p != b and p.startswith(b.rstrip(os.sep) + os.sep)


def _under_scratch_root(real: str, session_id: str) -> bool:
    """True when the resolved `real` lies strictly under the session scratchpad,
    `paths.scratch_root` or a system temp root."""
    from coordinator_core.bash_guards._write_bump_applicability import _all_temp_roots
    from coordinator_core.bash_guards.destructive_rm_support import _resolves_under_machine_scratch_root

    if _scratchpad_dir_of(real, session_id) or _resolves_under_machine_scratch_root(real):
        return True
    try:
        return any(
            os.path.dirname(os.path.realpath(str(root))) != os.path.realpath(str(root))
            and _strictly_under(real, str(root))
            for root in _all_temp_roots()
        )
    except (OSError, ValueError):
        return False


def _apply_scratch_repo_ok(real: str, session_id: str) -> bool:
    """True when the repo `git` would find from `real` is absent or a standalone repo lying under
    scratch: `.git` a real directory (not a linked-worktree file or a link), config naming no worktree."""
    root = _repo_root_of(Path(real))
    if root is None:
        return True
    real_root = os.path.realpath(str(root))
    if not _under_scratch_root(real_root, session_id):
        return False
    gitdir = os.path.join(str(root), ".git")
    if os.path.islink(gitdir) or not os.path.isdir(gitdir) or os.path.exists(os.path.join(gitdir, "commondir")):
        return False
    if not _strictly_under(os.path.realpath(gitdir), real_root):
        return False
    try:
        cfg = Path(gitdir, "config")
        text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.exists() else ""
    except OSError:
        return False
    return not re.search(r"(?im)^\s*(?:worktree|gitdir)\s*=", text)


def _apply_scratch_target(seg: str) -> Optional[str]:
    """The resolved scratch directory a `git apply` writes into, or None when its target is not
    provably scratch (no cwd, a dynamic path, several re-points, the shared tree, a link or
    linked worktree). None leaves the verdict to the shared-tree rules."""
    ctx = _SP_CTX.get()
    raw = _RAW_CMD.get()
    if ctx is None or not raw or _exceeds_tokenizable_ceiling(seg):
        return None
    cwd, session_id, _repointed = ctx
    if re.search(r"GIT_DIR|GIT_WORK_TREE|--git-dir|--work-tree", raw):
        return None
    rest = raw
    cd_target: Optional[str] = None
    m = _LEADING_CD_RE.match(raw)
    if m:
        cd_target = m.group(1)
        rest = raw[m.end():]
    if _APPLY_SCRATCH_CHAIN_RE.search(rest) or re.search(r"(?:^|[\s;&|(])cd\s", rest):
        return None
    try:
        toks = shlex.split(seg.replace("\\", "/"))
    except ValueError:
        return None
    if "apply" not in toks or toks[0] != "git":
        return None
    pre = toks[1 : toks.index("apply")]
    dash_c: Optional[str] = None
    if pre:
        if len(pre) != 2 or pre[0] != "-C":
            return None
        dash_c = pre[1]
    if "-C" in toks[toks.index("apply") + 1 :]:
        return None
    if cd_target is not None and dash_c is not None:
        return None
    target = cd_target if cd_target is not None else dash_c
    if target is None:
        target = "."
    target = target.strip("\"'").replace("\\", "/")
    if not target or _APPLY_UNRESOLVABLE_RE.search(target) or target.startswith("-"):
        return None
    target = _msys_to_drive(target, os.name == "nt")
    if not os.path.isabs(target) and not cwd:
        return None
    full = target if os.path.isabs(target) else os.path.join(cwd, target)
    real = os.path.realpath(full)
    if not os.path.isdir(real) or not _under_scratch_root(real, session_id):
        return None
    shared = _repo_root_of(Path(cwd))
    if shared is not None:
        real_shared = os.path.realpath(str(shared))
        if _norm_cf(real) == _norm_cf(real_shared) or _strictly_under(real, real_shared) or _strictly_under(real_shared, real):
            return None
    if not _apply_scratch_repo_ok(real, session_id):
        return None
    return real


def _apply_scratch_refusal(remaining: List[str], target: str, ctx: Optional[tuple]) -> Optional[str]:
    """None when every write of this apply lands in the scratch dir `target`, else the refusal reason.
    Patch files are only read: they may sit in `target` or in the session's repo, reached through no link."""
    parsed = _apply_parse_operands(remaining)
    if isinstance(parsed, str):
        return parsed
    strip, patches = parsed
    bases = [(target, target)]
    shared = _repo_root_of(Path(ctx[0])) if ctx else None
    if shared is not None:
        bases += [(os.path.realpath(str(shared)), os.path.normpath(str(shared)))]
    for patch in patches:
        lex = os.path.normpath(patch if os.path.isabs(patch) else os.path.join(target, patch))
        for real_base, lex_base in bases:
            if not _strictly_under(lex, lex_base) and not _strictly_under(lex, real_base):
                continue
            anchor = real_base if _strictly_under(lex, real_base) else lex_base
            tail = os.path.relpath(os.path.normcase(lex), os.path.normcase(anchor)).split(os.sep)
            cur = anchor
            for part in tail:
                cur = os.path.join(cur, part)
                if os.path.islink(cur):
                    return "patch file path passes through a symlink"
            full = os.path.realpath(lex)
            if not _strictly_under(full, os.path.realpath(real_base)):
                return "patch file outside the scratch target and the repo"
            break
        else:
            return "patch file outside the scratch target and the repo"
        refusal = _apply_patch_text_refusal(full, strip, links=True)
        if refusal:
            return refusal
    return None


#: A `GIT_INDEX_FILE=<literal path>` assignment (`export` or command prefix). A variable-held,
#: empty or `.git/index` value is the shared index, so only a literal other path counts. A leading
#: `$VAR/`, `${VAR}/` or `$VAR\` (also PowerShell `$env:GIT_INDEX_FILE=`) is admitted when a literal
#: tail follows; a bare `$VAR` has no tail, and a variable-prefixed tail named `index` is refused.
_PRIVATE_INDEX_RE = re.compile(
    r"""(?:^|[\s;&|(])(?:export\s+)?(?:GIT_INDEX_FILE=|\$env:GIT_INDEX_FILE\s*=\s*)(["']?)"""
    r"""((?:\$\{?\w+\}?[/\\])?[^\s"';&|$`()]+)\1""",
    re.IGNORECASE,
)


def _private_index_in_play(raw: str, before_word: str) -> bool:
    """True when the command assigns a private `GIT_INDEX_FILE` ahead of ``before_word``."""
    cut = raw.find(before_word)
    for m in _PRIVATE_INDEX_RE.finditer(raw):
        if cut != -1 and m.start() > cut:
            continue
        path = m.group(2).replace("\\", "/")
        if path.rstrip("/").rsplit("/", 1)[-1].lower() == "index" and (
            ".git" in path.split("/") or path.startswith("$")
        ):
            continue
        return True
    return False


#: Plumbing verbs that only add objects or touch the index; `read-tree -u/--reset` writes the worktree.
_OBJECT_PLUMBING_SUBCOMMANDS = frozenset({"write-tree", "commit-tree", "hash-object", "mktree", "mktag"})
_READ_TREE_WORKTREE_FLAGS = frozenset({"-u", "--reset"})
#: `update-ref` options that take a separate argument.
_UPDATE_REF_OPTS_WITH_ARG = frozenset({"-m"})


def _update_ref_verdict(args: List[str]) -> Optional[str]:
    """None when `update-ref` moves one ref with an old-value guard, else the deny kind."""
    positional: List[str] = []
    skip = False
    for tok in args:
        if skip:
            skip = False
        elif tok in _UPDATE_REF_OPTS_WITH_ARG:
            skip = True
        elif tok in ("-d", "--delete", "--stdin"):
            return f"git update-ref {tok} (deletes refs or batches unguarded moves)"
        elif tok.startswith("-"):
            continue
        else:
            positional.append(tok)
    if len(positional) < 3:
        return "git update-ref (needs <ref> <new> <old>; an old value guards the move)"
    return None


def _plumbing_verdict(subcmd: str, args: List[str]) -> Optional[str]:
    """Verdict for a verb in `_PLUMBING_SUBCOMMANDS`: None allows, a string is the deny kind."""
    if subcmd in _OBJECT_PLUMBING_SUBCOMMANDS:
        return None
    if subcmd == "read-tree":
        bad = next(
            (t for t in args if t in _READ_TREE_WORKTREE_FLAGS or (t[:1] == "-" and t[1:2] != "-" and "u" in t)),
            None,
        )
        return None if bad is None else f"git read-tree {bad} (rewrites the working tree)"
    return _update_ref_verdict(args)


_PLUMBING_SUBCOMMANDS = _OBJECT_PLUMBING_SUBCOMMANDS | {"read-tree", "update-ref"}

_REF_ONLY_MERGE_DENY_KIND = "git update-ref of the checked-out branch to a merge commit (index and worktree left behind)"
_REF_ONLY_MERGE_ROUTE = (
    "coordinator-invoke dispatch.commit_merge --repo <repo-root> "
    """'{"theirs_ref":"<ref>","resolved_dir":"<dir>","conflicted":[],"message":"<msg>","expected_head":"<sha>"}'"""
)
_UNRESOLVED_VALUE_RE = re.compile(r"[$`(]")


def _checked_out_branch_ref(start: Optional[str]) -> Optional[str]:
    """`refs/heads/<branch>` that HEAD names at the repo holding ``start``; None when detached or unreadable. No spawn."""
    if not start:
        return None
    here = Path(start)
    for cand in (here, *here.parents):
        dot_git = cand / ".git"
        try:
            if dot_git.is_file():
                text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if not text.startswith("gitdir:"):
                    return None
                gitdir = Path(text[len("gitdir:"):].strip())
                if not gitdir.is_absolute():
                    gitdir = cand / gitdir
            elif dot_git.is_dir():
                gitdir = dot_git
            else:
                continue
            head = (gitdir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        return head[len("ref: "):].strip() if head.startswith("ref: refs/heads/") else None
    return None


def _flag_letters(tok: str) -> str:
    return tok[1:] if tok.startswith("-") and not tok.startswith("--") else ""


def _syncs_worktree(seg: List[str]) -> bool:
    """True for a `read-tree` segment that rewrites the shared index and worktree (`-m -u` or `--reset -u`)."""
    if "read-tree" not in seg:
        return False
    letters = "".join(_flag_letters(t) for t in seg)
    return "u" in letters and ("m" in letters or "--reset" in seg)


def _ref_only_merge_verdict(cmd_norm: str, cwd: Optional[str]) -> Optional[str]:
    """Deny kind when the command moves the checked-out branch to a merge commit with no earlier `read-tree -m -u`.

    A new value is a merge when the command builds it with a two-parent `commit-tree`, or when it is a
    literal commit with a second parent (one batched `cat-file --batch-check` per repo, spent only on
    HEAD-branch update-refs).
    """
    if "update-ref" not in cmd_norm:
        return None
    tokens = _tokenize_full_command(cmd_norm)
    if tokens is None:
        return None
    segments = [seg for seg, _pipe in _segments_from_tokens(tokens)]
    two_parent_build = any(
        "commit-tree" in seg and sum(1 for t in seg if t in ("-p", "--parent")) >= 2 for seg in segments
    )
    candidates: List[Tuple[int, Optional[str], str]] = []
    for index, seg in enumerate(segments):
        if "update-ref" not in seg:
            continue
        verb = seg.index("update-ref")
        workdir = cwd
        if "-C" in seg[:verb] and seg.index("-C") + 1 < verb:
            workdir = seg[seg.index("-C") + 1]
            if cwd and not os.path.isabs(workdir):
                workdir = os.path.join(cwd, workdir)
        positional: List[str] = []
        skip = False
        for tok in seg[verb + 1:]:
            if skip:
                skip = False
            elif tok in _UPDATE_REF_OPTS_WITH_ARG:
                skip = True
            elif not tok.startswith("-"):
                positional.append(tok)
        if len(positional) < 2:
            continue
        ref, new = positional[0], positional[1]
        branch = _checked_out_branch_ref(workdir)
        if branch is None or ref not in ("HEAD", branch):
            continue
        candidates.append((index, workdir, new))
    literal = [(w, n) for _i, w, n in candidates if not _UNRESOLVED_VALUE_RE.search(n)]
    merges = _second_parent_flags(literal)
    for index, workdir, new in candidates:
        if _UNRESOLVED_VALUE_RE.search(new):
            merge = two_parent_build
        else:
            merge = merges.get((workdir, new), False)
        if merge and not any(_syncs_worktree(prior) for prior in segments[:index]):
            return _REF_ONLY_MERGE_DENY_KIND
    return None


def _second_parent_flags(pending: List[Tuple[Optional[str], str]]) -> Dict[Tuple[Optional[str], str], bool]:
    """`{(workdir, rev): True}` for each rev that names a commit with a second parent; one spawn per workdir.

    Recurses over workdirs rather than looping: the amplification gate flags a spawn inside a loop.
    """
    if not pending:
        return {}
    from coordinator_core.git.run import run_git

    first = pending[0][0]
    revs = list(dict.fromkeys(n for w, n in pending if w == first and "\n" not in n))
    rest = _second_parent_flags([(w, n) for w, n in pending if w != first])
    if not revs:
        return rest
    reply = run_git(
        ["cat-file", "--batch-check"], cwd=first, timeout=2.0,
        input="".join(f"{n}^2\n" for n in revs).encode("utf-8"),
    )
    lines = reply.stdout.splitlines() if reply.returncode == 0 else []
    rest.update({(first, n): len(ln.split()) == 3 and ln.split()[1] == "commit" for n, ln in zip(revs, lines)})
    return rest

#: Verbs that stay denied when unrecognized: each can lose work another session has not committed
#: or published, or move a ref off-box.
_IRREVERSIBLE_UNRECOGNIZED_VERBS = frozenset(
    {
        "gc", "prune", "prune-packed", "repack", "replace", "symbolic-ref", "clone",
        "mv", "rm", "archive", "merge-file", "apply", "send-pack", "receive-pack", "fast-import",
        "am", "revert", "checkout-index", "bisect", "submodule", "sparse-checkout", "maintenance",
        "update-index", "send-email", "imap-send", "http-push", "svn", "p4",
    }
)
_READONLY_SECOND_LEVEL = {"submodule": "status", "sparse-checkout": "list", "bisect": "log"}
_SYMBOLIC_REF_READ_FLAGS = frozenset({"-q", "--quiet", "--short", "--no-recurse"})


def _is_readonly_form_of_guarded_verb(subcmd: str, remaining: Optional[List[str]]) -> bool:
    """True for the read-only spelling of a verb that is otherwise default-denied: `submodule status`,
    `sparse-checkout list`, `bisect log`, and `symbolic-ref <name>` (one operand, no write flag)."""
    toks = _strip_redirections(list(remaining or ()))
    if subcmd == "symbolic-ref":
        operands = [t for t in toks if not t.startswith("-")]
        return len(operands) == 1 and all(t in _SYMBOLIC_REF_READ_FLAGS for t in toks if t.startswith("-"))
    return bool(toks) and toks[0] == _READONLY_SECOND_LEVEL.get(subcmd)


_IRREVERSIBLE_UNRECOGNIZED_RE = re.compile(
    r"\bgit\b.*?(?<![\w-])(?:" + "|".join(sorted(_IRREVERSIBLE_UNRECOGNIZED_VERBS, key=len, reverse=True)) + r")(?![\w-])"
)
_SAFE_VERB_RE = re.compile(
    r"\b(?:add|commit|status|log|diff|show|fetch|cherry-pick|cherry(?![-\w])|rev-parse|rev-list|"
    r"ls-files|describe)\b"
)
_PULL_WORD_RE = re.compile(r"\bpull\b")
_MERGE_WORD_RE = re.compile(r"\bmerge\b")
_FF_ONLY_RE = re.compile(r"--ff-only")
_SWITCH_WORD_RE = re.compile(r"\bcheckout\b|\bswitch\b")
_STASH_WORD_RE = re.compile(r"\bstash\b")
_CONFIG_WORD_RE = re.compile(r"\bconfig\b")
_CONFIG_GET_RE = re.compile(r"--get\b")

_GIT_WORD_RE = re.compile(r"\bgit\b")

#: 2026-07-25 P0 fix (this dispatch, "SAFE-FORWARD OPTION-SURFACE HARDENING"
#: in the module docstring) -- new verb-level option gates for the
#: ANCHORED path only, matched against ``remaining_text`` (the argv slice
#: after the subcommand, joined -- NEVER ``seg``, so a pre-subcommand
#: GLOBAL option sharing a letter, e.g. ``git -C <path> branch x``, cannot
#: false-trip a subcommand-local check here).
#: checkout/switch: `-f`/`--force` throws away uncommitted local
#: modifications (confirmed via `git checkout -h`/`git switch -h`) --
#: reuses the already-defined `_DASH_F_OR_FORCE_RE` (branch's generic
#: bundled-`-f`/`--force` detector) rather than a third copy.
_SWITCH_DISCARD_CHANGES_RE = re.compile(r"--discard-changes\b")
#: checkout `-B` / switch `-C` create-OR-RESET an existing branch even if
#: it already exists ("create/reset and checkout/switch a branch" per
#: `git checkout -h`/`git switch -h`) -- same silent-ref-overwrite shape as
#: `git branch -M`/`-C` below.
_CHECKOUT_DASH_B_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*B[a-zA-Z]*(?:\s|$)")
_SWITCH_DASH_C_RE = re.compile(r"(?:^|\s)-[a-zA-Z]*C[a-zA-Z]*(?:\s|$)")
_BRANCH_FORCE_MOVE_OR_COPY_UPPER_RE = re.compile(
    r"(?:^|\s)-[a-zA-Z]*[MC][a-zA-Z]*(?:\s|$)"
)
_BRANCH_MOVE_OR_COPY_RE = re.compile(
    r"(?:^|\s)-[a-zA-Z]*[mc][a-zA-Z]*(?:\s|$)|--move\b|--copy\b"
)


# ---------------------------------------------------------------------------
# SUBCOMMAND-ANCHORED CLASSIFICATION (2026-07-25 false-positive fix).
# Root cause: every `_..._WORD_RE`/`_..._KEYWORD_RE` regex above (checkout,
# restore, reset, stash, rebase, commit, push, branch, tag, reflog,
# filter-branch, clean, pull, merge, switch, config) is a raw `\bword\b`
# search over the WHOLE segment text -- a hyphen is a word-boundary
# character, so it cannot distinguish the real invoked SUBCOMMAND from the
# same word appearing as an operand, a quoted argument, or a hyphenated
# sibling subcommand. Two confirmed false positives, both DENIED as
# "git merge (not --ff-only)" on disk before this fix:
#   - `git grep -n "some-hyphenated-token"` (the pattern argument merely
#     CONTAINS the word "merge")
#   - `git merge-base --is-ancestor A B` (the hyphen is a word boundary, so
#     `\bmerge\b` matches inside `merge-base`)
# `_git_subcommand_for_segment` below determines the REAL subcommand -- the
# first non-flag token following `git`, skipping git's own global options
# -- via `shlex` tokenization, and `_evaluate_git_segment_anchored` gates
# each verb-identity check on THAT token instead of a free-text regex
# search. The flag/argument-detection regexes (`--ff-only`, `--hard`,
# `-D`, ...) are UNCHANGED -- only the "is this segment invoking verb X"
# gate moved from free-text to argv position; scanning for a flag anywhere
# in a segment already known to invoke the right subcommand carries none of
# the mention-vs-invocation ambiguity a bare verb-word search does.
#
# FAIL-CLOSED on shlex failure: an unparseable segment (unbalanced quoting)
# falls back to `_evaluate_git_segment_legacy` -- the ORIGINAL free-text
# classifier, unchanged -- rather than being newly allowed. The legacy
# classifier is intentionally left untouched (including its own
# `_SAFE_VERB_RE`, which does NOT get the new read-only-verb additions
# below) so "fall back to today's behavior" means exactly that.
# ---------------------------------------------------------------------------

_GIT_GLOBAL_OPT_WITH_ARG = frozenset({"-C", "-c"})

_GIT_GLOBAL_OPT_NO_ARG = frozenset(
    {"--no-pager", "-P", "--bare", "--literal-pathspecs", "--paginate", "--no-optional-locks"}
)

_GIT_GLOBAL_OPT_SPACE_FORM = frozenset({"--git-dir", "--work-tree"})


#: Sentinel returned by `_git_subcommand_and_remaining_for_segment` in the
#: `subcmd` slot when the segment's COMMAND-POSITION head (after peeling any
#: leading subshell-open `(` tokens and an `env`-prefix, see
#: `_strip_leading_subshell_and_env`) resolves to something other than
#: `git` -- i.e. the word "git" may still appear elsewhere in the segment
#: (a quoted regex alternation, a grep pattern operand, a filename like
#: `git-crypt`), but this segment does not INVOKE git. Distinct from
#: `subcmd is None` (bare `git`/global-flags-only invocation, e.g. `git -C x`
#: with no further subcommand) -- that case still routes through
#: `_evaluate_git_segment_anchored`'s default-deny ladder unchanged. Distinct
#: also from `parse_ok is False` (shlex genuinely could not tokenize the
#: segment, or an unrecognized global flag made the real subcommand
#: unresolvable) -- that case still fails over to the free-text legacy
#: classifier. See module docstring "COMMAND-POSITION GIT-TOKEN FIX".
_NOT_A_GIT_INVOCATION = object()

#: `parse_ok=False` sentinel distinguishing the INLINE-INTERPRETER
#: CARVE-OUT branch (a `-c`-flagged interpreter head with a bundled `-c`
#: flag -- `python3 -c '...'`, `bash -c '...'`, ...) from a genuinely
#: unparseable REAL shell segment. Both route to the legacy free-text
#: classifier (fail-closed on the specific destructive-verb patterns is
#: unchanged for both), but `_evaluate_git_segment` uses this sentinel to
#: suppress ONLY legacy's terminal "unrecognized git verb (default-deny)"
#: catchall for this branch -- see `_evaluate_git_segment`'s "INDIRECTION-
#: PAYLOAD CATCHALL FIX" docstring entry: an interpreter `-c` payload is
#: not real shell syntax, so the bare free-text presence of "git" here
#: carries no invocation meaning, the same reasoning already applied to
#: `_unwrap_and_classify`'s `strict=False` recursive scan.
_INTERPRETER_C_PAYLOAD_AMBIGUOUS = object()

#: Passthrough wrapper binaries that run their remaining argv unchanged --
#: see `_strip_leading_subshell_and_env`'s BX-13 fix comment. Same set
#: `dispatch_checks.py`'s `_BYPASS_PREFIX` already tolerates.
#: Widened (2026-07-29, code-reviewer Finding 3): `setsid`, `strace`, `doas`,
#: and `busybox` were unrecognized passthrough wrappers -- `setsid git
#: worktree add ../wt-1 x` landed the resolved command-position head on
#: `setsid` (never `git`), which is the SAME "unrecognized wrapper binary
#: hides the real command" defect this set exists to close, just via a
#: different binary name. This is still an ENUMERATED allowlist, not a
#: structural fix -- see the finding's own discussion of why a
#: command-position-anchored classifier could instead fall back to the
#: legacy free-text scanner (deny-capable, not allow-outright) on an
#: UNRECOGNIZED head rather than only on a genuine parse failure; that
#: broader change is out of scope for this pass and is called out
#: separately, not silently deferred.
_PASSTHROUGH_WRAPPERS = frozenset(
    {
        "sudo", "command", "time", "exec", "nice", "nohup", "ionice", "timeout",
        "stdbuf", "which", "type", "setsid", "strace", "doas", "busybox",
    }
)

#: BX-14 fix (2026-07-29, confirmed live via the real dispatcher): the peel
#: below tolerated the wrapper BINARY token but never the wrapper's OWN
#: argument(s) -- `timeout 30 git rebase -i HEAD~3`, `ionice -c2 git stash`,
#: `stdbuf -oL git worktree add ...` all landed the resolved head on
#: `30`/`-c2`/`-oL` (never `git`), so the wrapped command still ran for real
#: while this guard (and every guard/module importing this shared peel,
#: including `block_worktree_creation.py`) allowed. Same flag-set
#: `dispatch_checks.py`'s `_BYPASS_WRAPPER_ARG_FLAGS` uses for the identical
#: gap in `check_no_verify` -- own-module copy (no-cross-module-coupling
#: convention).
#: `_skip_wrapper_own_argv` itself now lives in `_command_tokenizer.py`
#: (2026-07-30, M8 consolidation) -- imported above rather than
#: hand-maintained here; this was the ORIGINAL of the five hand-maintained
#: copies (see that module's own docstring for the full history).


def _strip_leading_subshell_and_env(tokens: List[str]) -> List[str]:
    """Peel leading subshell-open `(` markers and a leading `env` prefix off
    ``tokens`` so the remaining head token is the true COMMAND-POSITION
    executable name -- the start of the command, or immediately following a
    subshell open or an `env` invocation (module docstring "COMMAND-POSITION
    GIT-TOKEN FIX"; pipe/`;`/`&`/`&&`/`||` boundaries are already segment
    boundaries by the time a segment reaches this function, handled by
    `_evaluate_git_surface`'s own `;&|` split, so they need no handling
    here). Handles BOTH the spaced subshell form (`( git push`, `(` its own
    token) and the glued form (`(git push`, no space) -- `shlex.split` with
    default `wordchars` treats `(` as an ordinary character, so a glued
    subshell open stays attached to the following word as one token and must
    be peeled off explicitly rather than relying on basename normalization
    (which only strips path separators and a `.exe` suffix, never a leading
    paren). Nested opens (`((git ...`) are peeled in a loop. Returns the
    tokens unchanged (module-empty list unaffected) if neither a leading
    subshell-open nor an `env` prefix is present.
    """
    working = list(tokens)
    while working:
        head = working[0]
        if head == "(":
            working = working[1:]
            continue
        if head.startswith("(") and len(head) > 1:
            working = [head[1:]] + working[1:]
            continue
        # BRACE-GROUPING FIX (2026-07-29, code-reviewer Finding 1, confirmed
        # live): `{ git push --force; }` was never peeled here -- only a
        # subshell-open `(` was. Bash's `{ ... }` grouping REQUIRES a space
        # after `{` (it is a reserved word, not an operator like `(`), so
        # `shlex.split` always yields it as its OWN token (`{cmd` glued is
        # not valid shell syntax and shlex leaves it as one opaque token that
        # never equals `{`, so there is no glued form to additionally peel,
        # unlike the subshell-open case above). Peeling it here exposes the
        # true command-position head exactly as the `(` peel does -- e.g.
        # `{ git push --force; }` splits (by the caller's own `;`/`&`/`|`
        # segmenter) into a `{ git push --force` segment and a bare `}`
        # segment; peeling `{` off the first lands `git` at command
        # position, restoring the anchored classifier's deny ladder for
        # every destructive verb this guard exists to block.
        if head == "{":
            working = working[1:]
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", head):
            working = working[1:]
            continue
        head_base = _normalize_executable_basename(head)
        if head_base in _PASSTHROUGH_WRAPPERS:
            working = working[1:]
            i = _skip_wrapper_own_argv(working, 0, head_base)
            working = working[i:]
            continue
        break
    return _strip_env_prefix(working)


def _real_git_subcommand(
    argv_after_git: List[str],
) -> "tuple[Optional[str], bool, List[str]]":
    """Return ``(subcommand_or_None, ambiguous, remaining_after_subcommand)``
    -- the real git SUBCOMMAND, the first non-flag token in
    ``argv_after_git`` (the tokens following the literal ``git`` token),
    after skipping git's own global options, plus the tokens that follow
    the subcommand itself (needed by callers that classify on a SECOND-level
    subcommand, e.g. ``worktree``/``remote`` -- see
    `_evaluate_git_segment_anchored`). ``subcommand_or_None`` is ``None`` if
    no such token exists (bare ``git``, or a global-flags-only invocation),
    in which case ``remaining_after_subcommand`` is ``[]``; ``ambiguous`` is
    ``True`` when an unrecognized flag token's argument-taking shape is
    unknown.

    LOAD-BEARING INVARIANT: an unrecognized global option means we do not
    know whether it consumes the following token as its value or not -- and
    not knowing must NEVER produce an ALLOW. Guessing "no argument" for an
    unrecognized `--xxx` token was the exact P0 bypass this function existed
    to close (`git --namespace status push --force` resolved `"status"`,
    the value of `--namespace`, as the subcommand, and never inspected
    `push --force`). Rather than hand-enumerate git's full global-option
    surface (a maintenance burden that reopens this class every time git
    adds one), any token whose consumption shape we don't explicitly know
    sets ``ambiguous=True`` so the caller fails this segment over to the
    legacy free-text classifier -- ambiguity resolves to the MORE
    conservative classifier, never to a guess.
    """
    i = 0
    n = len(argv_after_git)
    while i < n:
        tok = argv_after_git[i]
        if tok in _GIT_GLOBAL_OPT_WITH_ARG:
            i += 2
            continue
        if tok in _GIT_GLOBAL_OPT_NO_ARG:
            i += 1
            continue
        if tok in _GIT_GLOBAL_OPT_SPACE_FORM:
            i += 2
            continue
        if tok.startswith("--") and "=" in tok:
            i += 1
            continue
        if tok.startswith("-"):
            # Unrecognized `-`/`--`-prefixed token with argument shape
            # UNCERTAIN (could be a bare no-arg flag, or a flag that
            # consumes the next token as its value -- e.g. `--namespace`,
            # `--super-prefix`, `--config-env`, `--exec-path`, or any future
            # git global option not enumerated above). Do not guess --
            # fail this segment over to the legacy classifier.
            return None, True, []
        return tok, False, argv_after_git[i + 1 :]
    return None, False, []


#: Matches a shell OR PowerShell redirection OPERATOR at the start of a
#: token: an optional leading fd digit, then one of --
#:   `>`, `>>`, `&>`, `&>>`   -- output-direction (bash): covers `2>&1`
#:                               (operator "2>", target "&1" glued on), `>|`,
#:                               `>&2`, `2>&-` too -- the group only anchors
#:                               a PREFIX, so anything starting with digit*
#:                               then `>` or `&>` matches regardless of what
#:                               follows.
#:   `<`, `<<`, `<<<`, `<>`   -- input-direction (bash): plain redirect,
#:                               heredoc marker, herestring, read-write open.
#:   `*>`, `*>>`              -- PowerShell all-streams redirect; `*` is not
#:                               a valid bash redirection lead so this is
#:                               additive, never a bash false-positive.
#: `re.match` anchors this at position 0 without requiring the whole token to
#: be consumed, since a target is often glued onto the same shlex token as
#: its operator (`>/dev/null`, `</dev/null`).
_REDIRECTION_OP_RE = re.compile(r"^(?:\d*(?:>>?|&>>?|<{1,3}|<>)|\*>>?)")


def _strip_leading_redirection_tokens(tokens: "List[str]") -> "List[str]":
    """Drop a leading run of shell-redirection tokens from `tokens`.

    2026-08-22 fix (UNSCOPED-STASH GAP, REOPENED): `shlex` has no concept of
    shell redirection -- `git stash 2>&1` tokenizes to `["git", "stash",
    "2>&1"]`, an ordinary-looking 3rd token, not two tokens split apart by a
    stream-redirect operator the way a real shell would see it. Any caller
    that reads `remaining[0]` as "the first real argument after the
    subcommand" (the `stash` branch of `_evaluate_git_segment_anchored`, and
    `block_subagent_stash_creation`'s mirror of it) was silently handed
    `"2>&1"` as that argument -- not `None` (bare `git stash`, denied) and
    not a real flag/subcommand, so the stash branch's `is_push_or_bare` test
    failed and the command fell through to the safe-forward allowlist. A
    redirection is never a real git argument; this treats one exactly like
    the absence of an argument, matching what the shell itself would see.

    2026-08-23 fix (same gap, two more character classes): the original
    regex only matched bash's OUTPUT-direction operators. `<`-family input
    redirection (`git stash </dev/null`) and PowerShell's `*>`/`*>>`
    all-streams redirect are exactly as invisible to `shlex`/the PowerShell
    tokenizer as `>` was, and displace `remaining[0]` the identical way.
    Widened rather than special-cased so every `remaining[0]` reader (this
    module's stash branch, both `block_subagent_stash_creation` legs, and
    `block_stash_destruction`'s two sites) gets the fix from one shared
    helper -- see `docs/reference` note on not hand-copying this check.

    Handles both a self-contained token (operator and target glued together,
    e.g. `"2>&1"`, `">/dev/null"`, `"</dev/null"`) and a bare operator
    followed by its target as a SEPARATE token (e.g. `[">", "/dev/null"]`,
    `["2>", "/dev/null"]`, `["<<<", "x"]`) -- the latter only occurs when the
    shell command had whitespace between the operator and its target, which
    the tokenizer still splits into two tokens. Consumes a run of more than
    one redirection (`2>&1 >/tmp/log`), not just one, since a caller may
    chain several before any real argument.
    """
    i = 0
    n = len(tokens)
    while i < n:
        match = _REDIRECTION_OP_RE.match(tokens[i])
        if not match:
            break
        if match.end() < len(tokens[i]):
            i += 1
        else:
            i += 1
            if i < n:
                i += 1
    return tokens[i:]


def _git_subcommand_and_remaining_for_segment(
    seg: str, strict: bool = True,
) -> "tuple[Optional[str], bool, List[str]]":
    """Tokenize ``seg`` (a segment already known to contain a free-text
    ``\\bgit\\b`` match -- see `_evaluate_git_surface`) with ``shlex`` and
    resolve the real subcommand. Returns ``(subcommand_or_None, parse_ok,
    remaining_after_subcommand)``.

    ``strict`` (module docstring "COMMAND-POSITION GIT-TOKEN FIX") selects
    between two resolution strategies:

    - ``strict=True`` (default -- used for a REAL shell command segment,
      i.e. anything reachable from `check()`'s top-level ``cmd_norm``):
      resolves the subcommand from the segment's COMMAND-POSITION head only
      (after `_strip_leading_subshell_and_env`). If that head does NOT
      normalize to ``git``, returns the `_NOT_A_GIT_INVOCATION` sentinel
      with ``parse_ok=True`` -- a THIRD state, distinct from both "bare
      ``git`` with no subcommand" (``subcmd is None``) and "genuinely
      unparseable/ambiguous" (``parse_ok=False``). The caller must allow
      this segment outright on the sentinel, NOT fall over to the legacy
      free-text classifier -- routing it to legacy is exactly the
      false-positive class this fix closes (legacy's own default-deny fires
      on the mere free-text presence of "git" anywhere in the segment,
      regardless of whether git is actually invoked -- confirmed live via a
      plain ``grep -n "git " file`` denial).
    - ``strict=False`` (used ONLY by `_unwrap_and_classify`'s recursive
      payload scan): preserves the ORIGINAL, pre-fix behavior -- scans EVERY
      token in the segment for one whose basename equals ``git``, anywhere
      in the argv, not just command position. An unwrapped interpreter `-c`
      payload is not guaranteed to be real shell syntax (most often it is
      actual PYTHON SOURCE, e.g. `subprocess.run(["git", "push",
      "--force"])`), so shlex-derived "command position" is not a
      meaningful concept there, and the strict shortcut above would
      incorrectly allow-outright a payload whose glued, non-command-shaped
      tokenization (`['subprocess.run([git,', 'push,', '--force])']`) never
      resolves the head to exactly ``git`` -- exactly the indirection
      payload this recursive scan exists to catch. Never returns
      `_NOT_A_GIT_INVOCATION`; returns ``parse_ok=False`` (legacy fallback)
      whenever no token matches, identical to this function's pre-fix
      contract.

    In BOTH modes: ``parse_ok`` is ``False`` when ``shlex`` cannot tokenize
    the segment (unbalanced quoting) OR ``_real_git_subcommand`` reports an
    unrecognized-global-option ambiguity; the caller MUST fall back to the
    legacy free-text classifier in every such case (fail CLOSED -- an
    unparseable OR ambiguous segment never becomes newly allowed).
    ``remaining_after_subcommand`` is ``[]`` whenever ``parse_ok`` is
    ``False``. When the resolved head DOES normalize to ``git``,
    ``subcommand_or_None`` is a real string or ``None`` (bare ``git``/
    global-flags-only invocation, routed through `_evaluate_git_segment_
    anchored`'s default-deny ladder unchanged) in both modes.

    This is the FULL (3-tuple) form used internally by
    `_evaluate_git_segment`; `_git_subcommand_for_segment` below is the
    original 2-tuple public form kept unchanged for existing callers/tests
    that don't need `remaining_after_subcommand`.
    """
    if _exceeds_tokenizable_ceiling(seg):
        return None, False, []
    try:
        tokens = shlex.split(seg, posix=True)
    except ValueError:
        return None, False, []

    if not strict:
        for idx, tok in enumerate(tokens):
            base = _normalize_executable_basename(tok)
            if base == "git":
                subcmd, ambiguous, remaining = _real_git_subcommand(tokens[idx + 1 :])
                if ambiguous:
                    return None, False, []
                return subcmd, True, remaining
        return None, False, []

    working = _strip_leading_subshell_and_env(tokens)
    if not working:
        return _NOT_A_GIT_INVOCATION, True, []
    base = _normalize_executable_basename(working[0])
    if base != "git":
        # INLINE-INTERPRETER CARVE-OUT (2026-07-28, part of the
        # "COMMAND-POSITION GIT-TOKEN FIX"): a command-position head that IS
        # a `-c`-flagged interpreter (`python`/`python3`/`bash`/`sh`/`zsh`)
        # is NOT eligible for the confident allow-outright shortcut, even
        # though its OWN argv0 is not `git`. Confirmed live: `python -c
        # 'subprocess.run(["git", "push", "--force"])'` shlex-tokenizes its
        # inline payload into a glued, non-command-shaped token list that
        # neither this function's strict path NOR the dedicated
        # indirection-unwrap machinery (`_evaluate_wrapper_indirection`'s
        # `_WRAPPER_PROBE_RE`, gapped on a `/`-preceded interpreter name;
        # `_evaluate_tokenized`'s nested recursion, which never reuses the
        # git-specific classifier) currently resolves to a real `git`
        # command-position token -- the ONLY thing that still catches this
        # live exploit is the LEGACY free-text fallback matching `push`/
        # `--force` inside the quoted payload text. Shortcutting to allow
        # here would silently reopen that hole. Fails this segment over to
        # legacy (`parse_ok=False`) instead of allowing outright -- the
        # SAME conservative "ambiguous means legacy, never a guess" posture
        # `_real_git_subcommand` already uses for an unrecognized global
        # flag, applied to a distinct but analogous ambiguity.
        interp_base = _normalize_interpreter_basename(base)
        if interp_base in _C_FLAG_INTERPRETERS and any(
            _BUNDLED_C_FLAG_RE.match(tok) for tok in working[1:]
        ):
            return _INTERPRETER_C_PAYLOAD_AMBIGUOUS, False, []
        return _NOT_A_GIT_INVOCATION, True, []
    subcmd, ambiguous, remaining = _real_git_subcommand(working[1:])
    if ambiguous:
        return None, False, []
    return subcmd, True, remaining


def _git_subcommand_for_segment(seg: str) -> "tuple[Optional[str], bool]":
    subcmd, parse_ok, _remaining = _git_subcommand_and_remaining_for_segment(seg)
    return subcmd, parse_ok


#: Read-only git verbs safe to allow outright -- ANCHORED path only (the
#: legacy `_SAFE_VERB_RE` fallback deliberately keeps its original list, see
#: module comment above). `merge-base` and `grep` are the two verbs behind
#: the confirmed false positives; `ls-remote`, `blame`, `shortlog`,
#: `cat-file`, `for-each-ref`, `name-rev`, `check-ignore` are added
#: alongside them -- each reads repo state and cannot mutate it.
#:
#: `symbolic-ref` is deliberately NOT in this set: `git symbolic-ref HEAD
#: refs/heads/evil` repoints HEAD, and `git symbolic-ref --delete <ref>`
#: deletes a symbolic ref -- both mutate refs (confirmed empirically
#: 2026-07-25; git itself happens to refuse `--delete HEAD` specifically,
#: but the verb mutates in general, e.g. `refs/remotes/origin/HEAD`). It
#: was added here unflagged in a prior pass and is being removed, not
#: special-cased on `--delete`/argument-count -- that would reintroduce the
#: free-text-flag-sniffing disease this anchored classifier exists to cure.
#: The read-only use case (current branch name) is already covered by the
#: safe-listed `rev-parse`: `git rev-parse --abbrev-ref HEAD`.
#:
#: `worktree`/`remote` are deliberately NOT in this set either (2026-07-25
#: fix): both were blanket-safe-listed here as BARE VERBS with no
#: inspection of their SECOND-level subcommand, so `git worktree remove`,
#: `git worktree prune`, `git remote remove origin`, `git remote set-url`,
#: etc. all passed uninspected. They are now classified on the second-level
#: token below (`_WORKTREE_MUTATING_SUBCOMMANDS`/`_REMOTE_MUTATING_SUBCOMMANDS`)
#: instead of being blanket-allowed here.
_SAFE_GIT_SUBCOMMANDS = frozenset(
    {
        "add",
        "commit",
        "status",
        "log",
        "diff",
        "show",
        "fetch",
        "cherry-pick",
        "cherry",
        "rev-parse",
        "rev-list",
        "ls-files",
        "describe",
        "merge-base",
        "grep",
        "ls-remote",
        "blame",
        "shortlog",
        "cat-file",
        "for-each-ref",
        "name-rev",
        "check-ignore",
        "ls-tree",
        "diff-index",
        "diff-files",
        "diff-tree",
        "show-ref",
        "count-objects",
        # `merge-tree --write-tree` adds unreferenced objects and moves no ref, index or worktree file.
        "merge-tree",
    }
)

#: `git merge-file` overwrites its first file argument unless `-p`/`--stdout`
#: sends the merge result to stdout. Scanned before any `--` end-of-options.
_MERGE_FILE_STDOUT_FLAGS = frozenset({"-p", "--stdout"})
_MERGE_FILE_DENY_KIND = "git merge-file (overwrites first file)"
_GIT_MERGE_DENY_KIND = "git merge (not --ff-only)"
_MERGE_STAGE_TEMPLATE = (
    "coordinator-invoke branch.merge_into_workstream --repo <repo-root> "
    """'{"branch":"<ref>","reason":"<why>","stage":true}'"""
)

#: `git worktree` SECOND-level subcommand classification (2026-07-25 fix).
#: `list` is the only read-only second-level subcommand; a bare `git
#: worktree` (no second-level token) also lists and is read-only. Every
#: other second-level subcommand mutates the working-tree/worktree-registry
#: state and is denied; an UNRECOGNIZED second-level token is denied too
#: (default-deny, consistent with the top-level rule) -- see
#: `_evaluate_git_segment_anchored`.
_WORKTREE_MUTATING_SUBCOMMANDS = frozenset(
    {"add", "remove", "prune", "move", "repair", "unlock", "lock"}
)

#: `git remote` SECOND-level subcommand classification (2026-07-25 fix).
#: `-v`/`show`/`get-url` are read-only; a bare `git remote` (no second-level
#: token) also lists and is read-only. Every enumerated mutating form is
#: denied; an UNRECOGNIZED second-level token is denied too (default-deny)
#: -- see `_evaluate_git_segment_anchored`.
_REMOTE_READONLY_SUBCOMMANDS = frozenset({"-v", "show", "get-url"})
_REMOTE_MUTATING_SUBCOMMANDS = frozenset(
    {
        "add",
        "remove",
        "rm",
        "rename",
        "set-url",
        "set-head",
        "set-branches",
        "prune",
        "update",
    }
)

#: Config-only remote edits: recoverable, so a repo under scratch admits them.
_REMOTE_SCRATCH_ADMITTED = frozenset({"add", "remove", "rm", "set-url"})


def _remote_target_in_scratch(seg: str) -> bool:
    """The repo a `git [-C <path>] remote ...` segment acts on (`-C` operand, else the payload cwd)
    resolves under scratch by the `rm` route's rule (`_operand_is_in_repo_scratch`). A second `-C`,
    `--git-dir`/`--work-tree` or an unparseable segment is not judged."""
    if _REPOINT_OTHER_RE.search(seg) or _exceeds_tokenizable_ceiling(seg):
        return False
    if _exceeds_tokenizable_ceiling(seg):
        return False
    try:
        toks = shlex.split(seg, posix=False)
    except ValueError:
        return False
    idx = next((i for i, t in enumerate(toks) if t == "remote"), len(toks))
    pre = toks[:idx]
    if pre.count("-C") > 1:
        return False
    if "-C" in pre:
        at = pre.index("-C") + 1
        if at >= len(pre):
            return False
        operand = pre[at].strip("\"'")
    else:
        operand = _RM_CWD.get() or ""
    return bool(operand) and _operand_is_in_repo_scratch(operand.replace("\\", "/"))


#: MERGE CONTEXT. While a `check()` call runs, this holds `(cwd, main_root, in_separate_repo)` for
#: the payload's cwd (None when the command re-points git with `cd`/`-C`/`--git-dir`/`--work-tree`,
#: or names neither verb). A non-ff `git merge` is admitted only in a repo other than the session's
#: own; a repo under `<main_root>/scratch/` never counts, and a clone of a local repo is denied.
_SCRATCH_CTX: "contextvars.ContextVar[Optional[tuple]]" = contextvars.ContextVar(
    "_subagent_scratch_clone_ctx", default=None
)
_SCRATCH_VERB_RE = re.compile(r"\b(?:clone|merge|init|checkout-index)\b")
#: `-C` re-points only as a git option: `tar -x -C scratch/x` in the same chain must not void the
#: scratch context, or a `git archive | tar -C` export followed by `git init` into scratch is denied.
_REPOINTS_GIT_RE = re.compile(
    r"(?:^|[\s;&|(])cd\s|\bgit\s+(?:[^\s;&|]+\s+)*?-C\s|--git-dir|--work-tree"
)
#: A single leading `cd <absolute dir> &&`, the one re-point whose landing directory is knowable.
_LEADING_CD_RE = re.compile(r"""\s*cd\s+["']?([^\s"';&|]+)["']?\s*&&\s*""")
#: `git clone` options that take a separate argument; `--template`/`--separate-git-dir`/
#: `-u`/`--upload-pack`/`--config` can install hooks or run a program and are refused.
_CLONE_OPTS_WITH_ARG = frozenset({"-b", "--branch", "-o", "--origin", "--depth", "-j", "--jobs", "--filter", "--reference"})
_CLONE_REFUSED_OPTS = ("--template", "--separate-git-dir", "-u", "--upload-pack", "-c", "--config")


def _repo_root_of(start: Path) -> Optional[Path]:
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


_REPOINT_TARGET_RE = re.compile(
    r"""(?:^|[\s;&|(])(?:cd|git\s+(?:[^\s;&|]+\s+)*?-C)\s+("[^"]*"|'[^']*'|[^\s;&|)]+)"""
)
_REPOINT_OTHER_RE = re.compile(r"--git-dir|--work-tree")


def _same_repo_repoint(cmd: str, here: Path, root: Path) -> Optional[Path]:
    """The one directory every `cd`/`-C` in `cmd` lands on, when it lies inside the repo `root`;
    None when any target is dynamic, escapes the repo, or the targets differ."""
    if _REPOINT_OTHER_RE.search(cmd):
        return None
    landed = set()
    for m in _REPOINT_TARGET_RE.finditer(cmd):
        target = m.group(1).strip("\"'").replace("\\", "/")
        if not target or target.startswith("-") or any(c in target for c in "$`~*?"):
            return None
        path = Path(_msys_to_drive(target, os.name == "nt"))
        try:
            landed.add((path if path.is_absolute() else here / path).resolve())
        except OSError:
            return None
    if len(landed) != 1:
        return None
    (dest,) = landed
    if dest != root and root not in dest.parents:
        return None
    return dest if _repo_root_of(dest) == root else None


_MERGE_VERB_RE = re.compile(r"\bgit\b.*\bmerge\b")
_GIT_C_RE = re.compile(r"\bgit\s+(?:[^\s;&|]+\s+)*?-C\s")


def _isolated_clone_repoint(cmd: str, cwd: str) -> Optional[tuple]:
    """`(landing, session_root, True)` when every `git ... merge` in `cmd` is pointed by `-C` at one
    directory whose enclosing repo (first `.git` dir or file walking up, no spawn) is not the
    session's own repo: that merge moves only a separate clone's refs. None for any other shape."""
    if _REPOINT_OTHER_RE.search(cmd) or re.search(r"(?:^|[\s;&|(])cd\s", cmd):
        return None
    for seg in _RAW_SEGMENT_SPLIT_RE.split(cmd):
        if _MERGE_VERB_RE.search(seg) and not _GIT_C_RE.search(seg):
            return None
    here = Path(cwd).resolve()
    session_root = _repo_root_of(here)
    landed = set()
    for m in _REPOINT_TARGET_RE.finditer(cmd):
        target = m.group(1).strip("\"'").replace("\\", "/")
        if not target or target.startswith("-") or any(c in target for c in "$`~*?"):
            return None
        path = Path(_msys_to_drive(target, os.name == "nt"))
        try:
            landed.add((path if path.is_absolute() else here / path).resolve())
        except OSError:
            return None
    if len(landed) != 1:
        return None
    (dest,) = landed
    separate = _separate_repo_root(dest, here)
    if separate is None:
        return None
    return (dest, separate, True)


def _separate_repo_root(dest: Path, here: Path) -> Optional[Path]:
    """The session's repo root (else the landing repo's), when `dest` sits in a repo other than the
    one enclosing `here` and not one of its ancestors; None for the session's own repo or an ancestor
    (the shared tree). No spawn."""
    session_root = _repo_root_of(here)
    root = _repo_root_of(dest)
    if root is None or root == session_root or (session_root is not None and root in session_root.parents):
        return None
    if any(a.name == "scratch" and (a.parent / ".git").exists() for a in root.parents):
        return None
    return session_root or root


#: A local merge into any other branch is a recoverable write; only the trunk and release lines gate.
#: The `release/` prefix is the repo's long-lived-branch convention (`auto_push._RECOGNIZED_LONG_LIVED`).
_GATED_MERGE_BRANCHES = frozenset({"main", "master"})
_GATED_MERGE_PREFIX = "release/"


def _merge_target_gated() -> bool:
    """True unless the merge lands on a readable, non-trunk, non-release branch. Fails closed: a
    re-pointed or unresolvable cwd, a detached HEAD or an unreadable `.git/HEAD` stays gated. No spawn."""
    ctx = _SCRATCH_CTX.get()
    if ctx is None:
        return True
    ref = _checked_out_branch_ref(str(ctx[0]))
    if ref is None:
        return True
    branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    return branch in _GATED_MERGE_BRANCHES or branch.startswith(_GATED_MERGE_PREFIX)


def _scratch_ctx_for(cmd: str, cwd: Optional[str]) -> Optional[tuple]:
    """`(cwd, main_root, in_scratch_clone)`, read off the filesystem (no spawn)."""
    if not cwd or not _SCRATCH_VERB_RE.search(cmd):
        return None
    if _REPOINTS_GIT_RE.search(cmd):
        lead = _LEADING_CD_RE.match(cmd)
        rest = cmd[lead.end():] if lead else ""
        target = _msys_to_drive(lead.group(1), os.name == "nt") if lead else ""
        if not lead or _REPOINTS_GIT_RE.search(rest) or not os.path.isabs(target):
            return _isolated_clone_repoint(cmd, cwd) if "merge" in cmd else None
        dest = Path(target).resolve()
        separate = _separate_repo_root(dest, Path(cwd).resolve())
        if separate is not None:
            return (dest, separate, True)
        cwd = target
    here = Path(cwd).resolve()
    root = _repo_root_of(here)
    if root is None:
        return None
    if _REPOINTS_GIT_RE.search(cmd):
        here = _same_repo_repoint(cmd, here, root)
        if here is None:
            return None
    return (here, root, False)


def _dest_in_scratch(dest_name: str) -> bool:
    ctx = _SCRATCH_CTX.get()
    if ctx is None:
        return False
    here, main_root, _in_clone = ctx
    dest_name = dest_name.replace("\\", "/")
    dest = Path(dest_name) if Path(dest_name).is_absolute() else here / dest_name
    scratch = (main_root / "scratch").resolve()
    try:
        return scratch in dest.resolve().parents
    except OSError:
        return False


#: The payload's unmodified command text for the running `check()`: segments reach the verdict
#: functions with unquoted backslashes already dropped by shlex.
_RAW_CMD: "contextvars.ContextVar[str]" = contextvars.ContextVar("_subagent_raw_cmd", default="")
#: Git verbs the anchored classifier allowed without recognizing them; `check` turns a non-empty
#: list into an advisory, never a deny.
_UNRECOGNIZED_VERBS: "contextvars.ContextVar[Optional[List[str]]]" = contextvars.ContextVar(
    "_subagent_unrecognized_verbs", default=None
)
_RAW_SEGMENT_SPLIT_RE = re.compile(r"[;&|\n]+")
#: The payload cwd for the running `check()`; `rm` operands under `<repo>/scratch/` resolve against it.
_RM_CWD: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("_subagent_rm_cwd", default=None)


def _with_backslashes_restored(remaining: List[str]) -> List[str]:
    """POSIX shlex drops an unquoted backslash, so `scratch\\x` arrives as `scratchx`. Re-read the
    raw command's segment whose trailing tokens match `remaining` up to backslashes, and take
    that spelling; a token with no such match keeps its shlex form."""
    for raw_seg in _RAW_SEGMENT_SPLIT_RE.split(_RAW_CMD.get()):
        if "\\" not in raw_seg:
            continue
        # An over-ceiling segment hangs the tokenizer; keep the shlex form.
        if _exceeds_tokenizable_ceiling(raw_seg):
            continue
        try:
            raw = shlex.split(raw_seg, posix=False)
        except ValueError:
            continue
        if len(raw) < len(remaining) or "clone" not in raw[: len(raw) - len(remaining)]:
            continue
        out: List[str] = []
        for tok, rtok in zip(remaining, raw[len(raw) - len(remaining):]):
            if len(rtok) >= 2 and rtok[0] == rtok[-1] and rtok[0] in "\"'":
                rtok = rtok[1:-1]
            if rtok.replace("\\", "") != tok.replace("\\", ""):
                break
            out.append(rtok)
        else:
            return out
    return remaining


_REDIRECT_TOKEN_RE = re.compile(r"^(?:\d*|&)>>?(.*)$")
_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/(.*))?$")


def _strip_redirections(tokens: List[str]) -> List[str]:
    """Drop shell redirections (`2>&1`, `>/dev/null`, `> file`) from clone operands: they are not
    positionals and would otherwise inflate the operand count."""
    out: List[str] = []
    skip = False
    for tok in tokens:
        if skip:
            skip = False
            continue
        m = _REDIRECT_TOKEN_RE.match(tok)
        if m:
            skip = not m.group(1)
            continue
        out.append(tok)
    return out


def _msys_to_drive(dest_name: str, windows: bool) -> str:
    """On Windows an msys `/<letter>/...` spelling is a drive path; `os.path.isabs` does not see
    it as absolute there and joining it onto the cwd would probe the wrong directory."""
    m = _MSYS_DRIVE_RE.match(dest_name) if windows else None
    return f"{m.group(1).upper()}:/{m.group(2) or ''}" if m else dest_name


def _clone_operands(remaining: List[str]) -> Optional[Tuple[str, bool]]:
    """`(dest_name, refused_opt)` for a clone argv; None when it does not name exactly one url
    and at most one destination."""
    positionals: List[str] = []
    skip = False
    for tok in _strip_redirections(_with_backslashes_restored(remaining)):
        if skip:
            skip = False
            continue
        if tok.startswith(_CLONE_REFUSED_OPTS):
            return ("", True)
        if tok in _CLONE_OPTS_WITH_ARG:
            skip = True
            continue
        if tok.startswith("-"):
            continue
        positionals.append(tok)
    if len(positionals) == 1:
        return (positionals[0].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git"), False)
    if len(positionals) == 2:
        return (_msys_to_drive(positionals[1].replace("\\", "/"), os.name == "nt"), False)
    return None


_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_SOURCE_RE = re.compile(r"^(?:[^/\\\s@]+@)?[^/\\\s:@]{2,}:")
_GIT_CLONE_LOCAL_DENY_KIND = "git clone (of a local repository)"


def _clone_source_is_local(remaining: List[str]) -> bool:
    """True when a clone argv copies a repository on this machine: `--local`/`--shared`, a `file://`
    url, or a source that is a filesystem path. A network url or scp-style source is False."""
    toks = _strip_redirections(_with_backslashes_restored(remaining))
    positionals: List[str] = []
    skip = False
    for tok in toks:
        if skip:
            skip = False
            continue
        if tok in ("--local", "--shared", "-l", "-s"):
            return True
        if tok in _CLONE_OPTS_WITH_ARG:
            skip = True
            continue
        if not tok.startswith("-"):
            positionals.append(tok)
    if not positionals:
        return False
    source = positionals[0]
    if source.lower().startswith("file://"):
        return True
    if _URL_SCHEME_RE.match(source):
        return False
    if _DRIVE_ABS_RE.match(source):
        return True
    return not _SCP_SOURCE_RE.match(source)


def _checkout_index_into_scratch(remaining: List[str]) -> bool:
    """`git checkout-index ... --prefix=<dir>/` where `<dir>/` lies strictly under `<repo>/scratch/`:
    the export writes only scratch files. Without a prefix it rewrites the working tree."""
    prefix = None
    for i, tok in enumerate(remaining):
        if tok.startswith("--prefix="):
            prefix = tok[len("--prefix="):]
        elif tok == "--prefix" and i + 1 < len(remaining):
            prefix = remaining[i + 1]
    if not prefix or any(c in prefix for c in "$`~"):
        return False
    return _dest_in_scratch(prefix)


#: SESSION-SCRATCHPAD FIXTURE REPOS. `(cwd, session_id, repointed)` for the running `check()`;
#: `repointed` is True when the command `cd`s or sets `--git-dir`/`--work-tree`, which makes the
#: cwd say nothing about where a bare `git init` lands. Only this session's own scratchpad
#: (`<temp>/claude/<project>/<session_id>/scratchpad/`) counts, never another session's.
_SP_CTX: "contextvars.ContextVar[Optional[tuple]]" = contextvars.ContextVar(
    "_subagent_scratchpad_ctx", default=None
)
#: Per-`check()` memo of `_scratchpad_target` answers by raw argument: a long segment chain asks the
#: same question per segment and each answer costs several `realpath` syscalls.
_SP_MEMO: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "_subagent_scratchpad_memo", default=None
)
_SP_REPOINT_RE = re.compile(r"(?:^|[\s;&|(])cd\s|--git-dir|--work-tree")
_SP_CONFIG_KEYS = frozenset(
    {"user.name", "user.email", "commit.gpgsign", "init.defaultbranch", "core.autocrlf"}
)


def _scratchpad_dir_of(path: str, session_id: str) -> Optional[str]:
    """The scratchpad directory holding `path` when `path` lies strictly under this session's own."""
    if not session_id:
        return None
    from coordinator_core.bash_guards._write_bump_applicability import _all_temp_roots

    try:
        # `_all_temp_roots` case-folds its roots, so fold this side too: macOS TMPDIR carries `/T/`.
        real_path = os.path.normcase(os.path.realpath(path))
        real = real_path.casefold()
        for root in _all_temp_roots():
            base = os.path.normcase(os.path.realpath(str(root))).casefold()
            if not real.startswith(base + os.sep):
                continue
            parts = real[len(base) + 1 :].split(os.sep)
            if (
                len(parts) >= 5
                and (parts[0] == "claude" or parts[0].startswith("claude-"))
                and parts[3] == "scratchpad"
                and parts[2] == os.path.normcase(session_id).casefold()
            ):
                return real_path[: len(base) + 1 + len(os.sep.join(parts[:4]))]
    except (OSError, ValueError):
        return None
    return None


def _scratchpad_target(raw: str) -> Optional[tuple]:
    """`(resolved_path, scratchpad_dir)` for `raw` (cwd-relative or absolute) under this session's scratchpad."""
    ctx = _SP_CTX.get()
    if ctx is None:
        return None
    memo = _SP_MEMO.get()
    if memo is not None and raw in memo:
        return memo[raw]
    cwd, session_id, _repointed = ctx
    p = raw.replace("\\", "/")
    full = p if os.path.isabs(p) else os.path.join(cwd, p)
    sp = _scratchpad_dir_of(full, session_id)
    target = (os.path.realpath(full), sp) if sp else None
    if memo is not None:
        memo[raw] = target
    return target


def _dash_c_value(seg: str) -> Optional[str]:
    if _exceeds_tokenizable_ceiling(seg):
        return None
    try:
        toks = shlex.split(seg.replace("\\", "/"))
    except ValueError:
        return None
    for i, tok in enumerate(toks[:-1]):
        if tok == "-C":
            return toks[i + 1]
        if tok in ("add", "commit", "config"):
            break
    return None


#: True while `check()` runs for any agent but coordinator:executor (whose commits go through the
#: row's terminal commit): such an agent may `git -C <repo> add|commit` an explicit pathspec
#: (append-only, recoverable).
_SCOPED_COMMIT_OK: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "_subagent_scoped_commit_ok", default=False
)
_COMMIT_ALL_FLAGS = frozenset({"-a", "--all", "-A"})


def _has_explicit_pathspec(remaining: List[str]) -> bool:
    """True when a commit's argv names paths after `--` and sweeps nothing (`-a`/`--all`)."""
    toks = list(remaining or ())
    if "--" not in toks or not toks[toks.index("--") + 1 :]:
        return False
    head = toks[: toks.index("--")]
    return not any(t in _COMMIT_ALL_FLAGS or (t[:1] == "-" and t[1:2] != "-" and "a" in t[1:] and t[2:3] != "") for t in head if not t.startswith("-m") and not t.startswith("-F"))


_ADD_SWEEP_FLAGS = frozenset(
    {"-A", "--all", "-u", "--update", "--no-ignore-removal", "-p", "--patch", "-i", "--interactive", "-e", "--edit"}
)
_ADD_SWEEP_OPERANDS = frozenset({".", "./", "..", "*", ":/", ":"})


def _add_is_scoped(remaining: List[str]) -> bool:
    """True when `git add` names at least one explicit path and sweeps nothing (no `-A`/`-u`/`.`/magic)."""
    toks = list(remaining or ())
    flags = toks[: toks.index("--")] if "--" in toks else [t for t in toks if t.startswith("-")]
    if any(t in _ADD_SWEEP_FLAGS for t in flags):
        return False
    operands = toks[toks.index("--") + 1 :] if "--" in toks else [t for t in toks if not t.startswith("-")]
    return bool(operands) and not any(t in _ADD_SWEEP_OPERANDS or t.startswith(":(") or t.endswith(("/", "\\")) for t in operands)


def _scratchpad_repo_verdict(seg: str, subcmd: str, remaining: List[str]) -> Optional[str]:
    """Verdict for `git [-C <p>] add|commit|config` aimed at a repo outside the session scratchpad
    (denied when `<p>` is inside the cwd's own repo), else `_NO_VERDICT`."""
    ctx = _SP_CTX.get()
    dash_c = _dash_c_value(seg)
    if ctx is None or (dash_c is None and ctx[2]):
        return _NO_VERDICT
    cwd = ctx[0]
    raw = dash_c if dash_c is not None else "."
    path = raw if os.path.isabs(raw) else os.path.join(cwd, raw)
    target = _scratchpad_target(raw)
    if target is not None:
        if not os.path.exists(os.path.join(target[0], ".git")):
            return _NO_VERDICT
        if subcmd == "config":
            if "--get" in remaining:
                return _NO_VERDICT
            args = [t for t in remaining if not t.startswith("-")]
            if len(args) == 2 and args[0].lower() in _SP_CONFIG_KEYS:
                return None
            return "git config (scratchpad fixture repo: only user.name/user.email/commit.gpgsign/init.defaultBranch/core.autocrlf)"
        return None
    if dash_c is not None:
        tgt_root = _repo_root_of(Path(os.path.realpath(path)))
        if tgt_root is not None and "scratch" not in tgt_root.parts:
            if _SCOPED_COMMIT_OK.get():
                if subcmd == "commit" and "--amend" not in remaining and _has_explicit_pathspec(remaining):
                    return _NO_VERDICT
                if subcmd == "add" and _add_is_scoped(remaining):
                    return _NO_VERDICT
            return f"git -C {subcmd} (only into a repo under the session scratchpad)"
    return _NO_VERDICT


def _commit_route_line(deny_kind: str) -> str:
    """The commit-route sentence for an add/commit deny kind, else ''."""
    from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE

    if deny_kind.startswith(("git -C add", "git -C commit")):
        return f"\n\nCommit via: `{COMMIT_ROUTE}`."
    return ""


_NO_VERDICT = "\0no-verdict"

_HEAD_MOVE_DENY_KIND = "git checkout/switch (moves HEAD in the shared tree)"
_CHECKOUT_PATH_ONLY_FLAGS = frozenset({"--ours", "--theirs", "-p", "--patch", "-2", "-3"})
_SWITCH_MOVE_FLAGS = frozenset({"-c", "-C", "--create", "--force-create", "-d", "--detach", "--orphan"})


def _head_move_exempt(seg: str) -> bool:
    """True when the target repo is a fixture repo under this session's own scratchpad."""
    ctx = _SP_CTX.get()
    if ctx is None:
        return False
    dash_c = _dash_c_value(seg)
    if dash_c is None and ctx[2]:
        return False
    target = _scratchpad_target(dash_c if dash_c is not None else ".")
    return target is not None and os.path.exists(os.path.join(target[0], ".git"))


def _operand_on_disk(seg: str, operand: str) -> bool:
    """True when `operand` names an existing path under the caller's cwd (or its `git -C` dir)."""
    cwd = _RM_CWD.get()
    if not cwd or any(c in operand for c in "$`*?"):
        return False
    dash_c = _dash_c_value(seg)
    base = cwd if dash_c is None else (dash_c if os.path.isabs(dash_c) else os.path.join(cwd, dash_c))
    try:
        return os.path.lexists(os.path.join(base, operand))
    except (OSError, ValueError):
        return False


def _head_move_verdict(seg: str, subcmd: str, remaining: List[str]) -> Optional[str]:
    """Deny kind for a `git checkout`/`git switch` that moves HEAD (a commit, branch, `-`, `--detach`,
    `-b`, `--orphan`, any switch target) outside a scratchpad fixture repo, else None. A lone
    checkout operand that names a path on disk, or two or more operands, is a path checkout and
    keeps its earlier verdict."""
    flags = [t for t in remaining if t.startswith("-") and t != "-"]
    operands = [t for t in remaining if not t.startswith("-") or t == "-"]
    if subcmd == "switch":
        moves = bool(operands) or any(
            f in _SWITCH_MOVE_FLAGS or f.startswith(("--create=", "--force-create=", "--orphan="))
            or (f[1:2] != "-" and set(f[1:]) & set("cCd"))
            for f in flags
        )
    else:
        if any(f in _CHECKOUT_PATH_ONLY_FLAGS or f.startswith("--pathspec-from-file") for f in flags):
            return None
        moves = any(
            f in ("--detach", "--orphan") or f.startswith("--orphan=")
            or (f[1:2] != "-" and set(f[1:]) & set("bBd"))
            for f in flags
        ) or (len(operands) == 1 and not _operand_on_disk(seg, operands[0]))
    if not moves or _head_move_exempt(seg):
        return None
    return _HEAD_MOVE_DENY_KIND

# Master switch for the declared-delete marker channel (git rm / tracked rm admission and the
# executor-brief marker line). Dormant by default.
from coordinator_core.bash_guards._declared_delete_license import DECLARED_DELETE_CHANNEL_LIVE as _DECLARED_DELETE_CHANNEL_LIVE

#: DECLARED-DELETE ADMISSION. While a Bash-dialect `check()` runs on a command carrying the
#: dispatch marker, holds `{"cmd", "cwd", "session_id", "license"}`; `license` memoises the
#: manifest + receipt read per marker value. None otherwise, so a command without the marker
#: never reads either file.
_DECL_CTX: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "_subagent_declared_delete_ctx", default=None
)
_GIT_RM_DENY_PREFIX = "git rm "
_GIT_RM_SAFE_LONG_OPTS = frozenset({"--quiet", "--dry-run", "--cached"})
_GIT_GLOBAL_REPOINT_PREFIXES = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix")


def _row_license(ctx: dict, marker: Any, root: Path) -> Any:
    from coordinator_core.bash_guards import _declared_delete_license as lic

    memo = ctx["license"]
    if marker not in memo:
        memo[marker] = lic.resolve_license(root, marker, ctx["session_id"])
    return memo[marker]


def _git_rm_verdict(seg: str, remaining: Optional[List[str]]) -> Optional[str]:
    """None for a `git rm` of files the dispatched row declares; else the deny kind.

    Denies, in order: a git repoint before `rm`; -r/-f; an option outside -q/-n/--cached;
    no operand or an operand that is not a plain repo file; no marker on this segment or an
    ambiguous one; a refused license; an operand outside the row's writes.
    """
    from coordinator_core.bash_guards import _declared_delete_license as lic

    remaining = list(remaining or ())
    if _exceeds_tokenizable_ceiling(seg):
        return _GIT_RM_DENY_PREFIX + "(unparseable segment)"
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return _GIT_RM_DENY_PREFIX + "(unparseable segment)"
    idx = len(tokens) - len(remaining) - 1
    if idx < 0 or tokens[idx] != "rm":
        return _GIT_RM_DENY_PREFIX + "(unparseable segment)"
    if any(t.startswith(_GIT_GLOBAL_REPOINT_PREFIXES) for t in tokens[:idx] if t.startswith("-")):
        return _GIT_RM_DENY_PREFIX + "after a git repoint (-C/--git-dir/--work-tree)"

    options: List[str] = []
    operands: List[str] = []
    seen_dashdash = False
    for tok in remaining:
        if seen_dashdash:
            operands.append(tok)
        elif tok == "--":
            seen_dashdash = True
        elif tok.startswith("-") and tok != "-":
            options.append(tok)
        else:
            operands.append(tok)
    for opt in options:
        short = not opt.startswith("--")
        if opt == "--force" or (short and ("r" in opt[1:] or "f" in opt[1:])):
            return "git rm -r/-f (recursive or force)"
    for opt in options:
        if opt.startswith("--"):
            ok = opt in _GIT_RM_SAFE_LONG_OPTS
        else:
            ok = set(opt[1:]) <= {"q", "n"}
        if not ok:
            return _GIT_RM_DENY_PREFIX + "option outside -q/-n/--cached"

    ctx = _DECL_CTX.get()
    cwd = ctx["cwd"] if ctx else None
    root = _repo_root_of(Path(cwd)) if cwd else None
    if ctx is None:
        return _GIT_RM_DENY_PREFIX + "without a dispatch marker on this segment"
    if not operands or root is None:
        return _GIT_RM_DENY_PREFIX + "needs a plain repo-file operand"
    if _cd_precedes_delete(ctx["cmd"]):
        return _UNRESOLVED_DENY_KIND
    rels: List[str] = []
    for op in operands:
        rel = lic.normalize_operand(op, cwd, root)
        if rel is None or (root / rel).is_dir():
            return _GIT_RM_DENY_PREFIX + "needs a plain repo-file operand"
        rels.append(rel)
    return _git_rm_verdict_marker(seg, ctx, root, rels)


def _git_rm_verdict_marker(seg: str, ctx: dict, root: Path, rels: List[str]) -> Optional[str]:
    """None when `seg`'s own marker matches the command's single marker and its row declares `rels`."""
    from coordinator_core.bash_guards import _declared_delete_license as lic

    marker = lic.parse_marker(seg)
    whole = lic.parse_marker(ctx["cmd"])
    if whole is lic.AMBIGUOUS or marker is lic.AMBIGUOUS:
        return _GIT_RM_DENY_PREFIX + "with two different dispatch markers"
    if marker is None or marker != whole:
        return _GIT_RM_DENY_PREFIX + "without a dispatch marker on this segment"
    granted = _row_license(ctx, marker, root)
    if isinstance(granted, str):
        return _GIT_RM_DENY_PREFIX + f"marker refused: {granted}"
    if not all(lic.declared(rel, granted.paths, root) for rel in rels):
        return _GIT_RM_DENY_PREFIX + "operand not declared by the row"
    return None


_RM_TRACKED_DENY_KIND = "rm of a tracked path the dispatch row does not declare"
_UNRESOLVED_DENY_KIND = "delete operand the guard cannot resolve ($-expansion or after cd)"
_CD_HEADS = frozenset({"cd", "pushd", "popd"})


def _cd_precedes_delete(flat: str) -> bool:
    """True when a `cd`/`pushd`/`popd` segment comes before an `rm` or `git ... rm` segment."""
    tokens = _tokenize_full_command(flat)
    if not tokens:
        return False
    seen_cd = False
    for seg in _segments_from_tokens(tokens):
        seg_tokens = seg[0] if isinstance(seg, tuple) else seg
        words = list(seg_tokens)
        while words and _ASSIGN_TOKEN_RE.match(words[0]):
            words.pop(0)
        if not words:
            continue
        head = _normalize_executable_basename(words[0])
        if head in _CD_HEADS:
            seen_cd = True
        elif seen_cd and (head == "rm" or (head == "git" and words[1:2] == ["rm"])):
            return True
    return False


def _any_cd_segment(flat: str) -> bool:
    tokens = _tokenize_full_command(flat)
    for seg in _segments_from_tokens(tokens or []):
        words = list(seg[0] if isinstance(seg, tuple) else seg)
        while words and _ASSIGN_TOKEN_RE.match(words[0]):
            words.pop(0)
        if words and _normalize_executable_basename(words[0]) in _CD_HEADS:
            return True
    return False


def _own_pathspec_revert(seg: str, subcmd: str, remaining: Optional[List[str]]) -> bool:
    """True for `<marker> git checkout -- <file>...` / `git restore [--] <file>...` on files the marked
    row declares and where no peer run holds an unlanded hunk.

    The operands are plain repo files: no option, ref, glob, directory, repoint or `cd`. A file whose
    HEAD blob cannot be read, or whose reverted bytes would drop a peer's hunk
    (`live_write_guard.check_live_write`), is refused. Zero spawns.
    """
    from coordinator_core.bash_guards import _declared_delete_license as lic
    from coordinator_core.ops.dispatch_emit import live_write_guard

    ctx = _DECL_CTX.get()
    remaining = list(remaining or ())
    if ctx is None or not ctx.get("cwd"):
        return False
    if subcmd == "checkout":
        if not remaining or remaining[0] != "--":
            return False
        operands = remaining[1:]
    else:
        operands = remaining[1:] if remaining[:1] == ["--"] else remaining
    if not operands or any(o.startswith("-") for o in operands):
        return False
    if _exceeds_tokenizable_ceiling(seg):
        return False
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return False
    idx = len(tokens) - len(remaining) - 1
    if idx < 0 or tokens[idx] != subcmd:
        return False
    if any(t.startswith(_GIT_GLOBAL_REPOINT_PREFIXES) for t in tokens[:idx] if t.startswith("-")):
        return False
    cwd = ctx["cwd"]
    root = _repo_root_of(Path(cwd))
    if root is None or _any_cd_segment(ctx["cmd"]):
        return False
    rels: List[str] = []
    for op in operands:
        rel = lic.normalize_operand(op, cwd, root)
        if rel is None or (root / rel).is_dir():
            return False
        rels.append(rel)
    if _git_rm_verdict_marker(seg, ctx, root, rels) is not None:
        return False
    marker = lic.parse_marker(seg)
    for rel in rels:
        head = live_write_guard._head_lines(root, rel)
        if head is None:
            return False
        if live_write_guard.check_live_write(root, marker.run_id, rel, b"".join(head)):
            return False
    return True


def _rm_tracked_verdict(rm_segments: List[tuple], cwd: Optional[str]) -> Optional[str]:
    """None unless a direct `rm` segment names a tracked repo file its own marker does not declare.

    Each segment is judged alone: only a marker in assignment-prefix position of that segment
    licenses it, and the command must carry exactly one distinct marker value. Untracked and
    out-of-repo operands pass. A glob expands against `cwd` with no spawn and is never licensed:
    a tracked match denies. An unreadable index treats every in-repo operand as tracked. Inside a
    repo a `$` operand, or an rm after `cd`/`pushd`/`popd`, is refused.
    """
    import glob as _glob

    from coordinator_core.bash_guards import _declared_delete_license as lic

    if not rm_segments or not cwd:
        return None
    root = _repo_root_of(Path(cwd))
    if root is None:
        return None
    ctx = _DECL_CTX.get()
    # A delete after cd cannot be resolved against the payload cwd, so it is denied.
    # Trap: a bare rm of a tracked file loses uncommitted changes git cannot restore, so this
    # denies; the reopen awaits a PM ruling, and declining it makes this an advisory, never a
    # silent allow.
    if _cd_precedes_delete(_RAW_CMD.get()):
        return _UNRESOLVED_DENY_KIND
    for seg_text, operands in rm_segments:
        rels: List[str] = []
        globbed = False
        for op in operands:
            if "$" in op:
                return _UNRESOLVED_DENY_KIND
            if any(c in op for c in "*?["):
                full = op if os.path.isabs(op) else os.path.join(cwd, op)
                candidates = [m for m in _glob.glob(full) if os.path.isfile(m)]
                globbed = True
            else:
                candidates = [op]
            for cand in candidates:
                rel = lic.normalize_operand(cand, cwd, root)
                if rel is not None:
                    rels.append(rel)
        if not rels:
            continue
        tracked = lic.tracked_subset(root, rels)
        needing = rels if tracked is None else [r for r in rels if r in tracked]
        if not needing:
            continue
        if globbed or ctx is None:
            return _RM_TRACKED_DENY_KIND
        if _git_rm_verdict_marker(seg_text, ctx, root, needing) is not None:
            return _RM_TRACKED_DENY_KIND
    return None


def _evaluate_git_segment_anchored(
    seg: str, subcmd: Optional[str], remaining: Optional[List[str]] = None
) -> Optional[str]:
    """Subcommand-anchored counterpart of `_evaluate_git_segment_legacy` --
    identical deny ladder, identical messages, identical flag/argument
    regexes; the only change is that each "is this segment invoking verb X"
    gate is `subcmd == "X"` (the real argv subcommand) instead of a
    free-text `\\bX\\b` search over the whole segment.

    `remaining` -- the argv tokens following `subcmd` itself (from
    `_git_subcommand_for_segment`) -- was originally used ONLY by the
    `worktree`/`remote` second-level classification below; the 2026-07-25
    P0 fix (module docstring "SAFE-FORWARD OPTION-SURFACE HARDENING")
    additionally uses it for checkout/switch/branch/tag's new option gates
    and for merge/pull/config's exact-token checks, all scoped to
    `remaining_text` (never `seg`) so a pre-subcommand GLOBAL option cannot
    false-trip a subcommand-local check.
    """
    remaining = remaining or []
    remaining_text = " ".join(remaining)

    if subcmd in _PLUMBING_SUBCOMMANDS:
        return _plumbing_verdict(subcmd, remaining)

    if subcmd == "apply":
        # `--cached` alone stages hunks and writes no worktree file.
        if "--cached" in remaining and not any(
            t in ("--index", "--3way", "-3", "--unsafe-paths") for t in remaining
        ):
            return None
        # Report-only forms write nothing.
        if any(t in _APPLY_REPORT_FLAGS for t in remaining) and not any(
            t in _APPLY_WRITE_FLAGS or t.startswith("--directory") for t in remaining
        ):
            return None
        refusal = _apply_worktree_refusal(seg, remaining)
        if refusal is None:
            return None
        return f"git apply ({refusal})"

    if subcmd == "worktree":
        second = remaining[0] if remaining else None
        if second is None or second == "list":
            return None
        if second in _WORKTREE_MUTATING_SUBCOMMANDS:
            return f"git worktree {second}"
        return "unrecognized git worktree subcommand (default-deny)"

    if subcmd == "remote":
        second = remaining[0] if remaining else None
        if second is None or second in _REMOTE_READONLY_SUBCOMMANDS:
            return None
        if second in _REMOTE_SCRATCH_ADMITTED and _remote_target_in_scratch(seg):
            return None
        if second in _REMOTE_MUTATING_SUBCOMMANDS:
            return f"git remote {second}"
        return "unrecognized git remote subcommand (default-deny)"

    if _DECLARED_DELETE_CHANNEL_LIVE and subcmd in ("checkout", "restore") and _own_pathspec_revert(
        seg, subcmd, remaining
    ):
        return None

    if subcmd == "checkout":
        if _CHECKOUT_DASHDASH_RE.search(seg) or _CHECKOUT_PATHSPEC_RE.search(seg):
            return "git checkout <pathspec>"
        if _DASH_F_OR_FORCE_RE.search(remaining_text):
            return "git checkout -f/--force (discards uncommitted changes)"
        if _CHECKOUT_DASH_B_RE.search(remaining_text):
            return "git checkout -B (force-resets an existing branch)"

    if subcmd == "switch":
        if _DASH_F_OR_FORCE_RE.search(remaining_text) or _SWITCH_DISCARD_CHANGES_RE.search(
            remaining_text
        ):
            return "git switch -f/--force/--discard-changes (discards uncommitted changes)"
        if _SWITCH_DASH_C_RE.search(remaining_text):
            return "git switch -C (force-resets an existing branch)"

    if subcmd == "restore":
        if _RESTORE_WORKTREE_RE.search(seg) or not _RESTORE_STAGED_RE.search(seg):
            return "git restore (working tree)"

    if subcmd == "reset":
        reset_after = _RESET_STRIP_PREFIX_RE.sub(" ", seg, count=1)
        if _RESET_REF_RE.search(reset_after) and not _DASHDASH_SEP_RE.search(reset_after):
            return "git reset <prior-ref>"

    if subcmd == "stash" and _APPLY_ACTION_RE.search(seg):
        return "git stash apply"

    if subcmd == "stash":
        # 2026-07-26 fix (module docstring "UNSCOPED-STASH GAP CLOSE"): bare
        # `git stash`, the IMPLICIT-push flag-only form (`git stash -u`), and
        # explicit `git stash push` all sweep every uncommitted change on the
        # shared tree unless scoped with a `--`-delimited pathspec.
        # `pop`/`apply` already returned above; `list`/`show`/`branch`/
        # `store` are a different subcommand entirely (not this
        # rule's concern) and fall through unchanged.
        #
        # 2026-07-28: `save` was grouped with `create`/`store` above and is
        # now handled as a sweep shape instead -- `git stash save [<msg>]` is
        # the pre-2.16 deprecated spelling of `git stash push [-m <msg>]`,
        # identical working-tree effect, so excluding it left a live bypass
        # of this very rule. Found by review of the EM-path sibling fix
        # (dispatch_checks.check_destructive_git_revert), which had inherited
        # the same misclassification from here; both are corrected together
        # so the subagent-path and EM-path guards do not diverge.
        # 2026-08-22 fix (UNSCOPED-STASH GAP, REOPENED): strip a leading
        # redirection (`2>&1`, `>/dev/null`, ...) before reading the first
        # real argument -- see `_strip_leading_redirection_tokens`'s own
        # docstring. Without this, `git stash 2>&1` tokenized `remaining` to
        # `["2>&1"]`; that token is neither `None`, `"push"`/`"save"`, nor
        # `-`-prefixed, so `is_push_or_bare` went False and a bare stash-push
        # sailed through to the safe-forward allowlist below, unscoped.
        stash_remaining = _strip_leading_redirection_tokens(remaining)
        stash_head = stash_remaining[0] if stash_remaining else None
        if stash_head == "create":
            return "git stash (unscoped)"
        is_push_or_bare = (
            stash_head is None
            or stash_head in ("push", "save")
            or stash_head.startswith("-")
        )
        if is_push_or_bare and "--" not in remaining:
            return "git stash (unscoped)"

    if subcmd == "rebase":
        return "git rebase"
    if subcmd == "reset" and _HARD_FLAG_RE.search(seg):
        return "git reset --hard"
    if subcmd == "commit" and _AMEND_FLAG_RE.search(seg):
        return "git commit --amend"
    if subcmd == "push":
        if _PUSH_FORCE_RE.search(seg):
            return "git push --force"
    if subcmd == "branch":
        if _BRANCH_DASH_D_UPPER_RE.search(seg):
            return "git branch -D"
        if _DASH_D_OR_DELETE_RE.search(seg) and _DASH_F_OR_FORCE_RE.search(seg):
            return "git branch -d --force"
        if _BRANCH_FORCE_MOVE_OR_COPY_UPPER_RE.search(remaining_text):
            return "git branch -M/-C (force-move/force-copy over an existing branch)"
        if _BRANCH_MOVE_OR_COPY_RE.search(remaining_text) and _DASH_F_OR_FORCE_RE.search(
            remaining_text
        ):
            return "git branch -m/-c --force (force-move/force-copy over an existing branch)"
    if subcmd == "stash" and _DROP_CLEAR_ACTION_RE.search(seg):
        return "git stash drop/clear"
    if subcmd == "tag" and _DASH_D_OR_DELETE_RE.search(seg):
        return "git tag -d"
    if subcmd == "tag" and _DASH_F_OR_FORCE_RE.search(remaining_text):
        return "git tag -f/--force (replaces an existing tag ref)"
    if subcmd == "reflog" and _REFLOG_ACTION_RE.search(seg):
        return "git reflog delete/expire"
    if subcmd in ("filter-branch", "filter-repo"):
        return "git filter-branch/filter-repo"
    if subcmd == "clean" and _clean_destroys(remaining_text, anchored=True):
        return "git clean (any form but a dry run)"

    if _DECLARED_DELETE_CHANNEL_LIVE and subcmd == "rm":
        return _git_rm_verdict(seg, remaining)

    # --- SAFE-FORWARD ALLOWLIST -- reached only if none of the above
    # matched. Any git subcommand not enumerated here is DEFAULT-DENIED:
    # the load-bearing "novel verb denied for not being allowlisted"
    # property, now keyed on the real argv subcommand rather than a
    # free-text match.
    #
    # 2026-07-25 P0 fix: `_SAFE_GIT_SUBCOMMANDS` used to return `None`
    # (allow) unconditionally here -- confirmed live: `git show
    # --output=<path> HEAD` / `git log --output=<path>` both write an
    # arbitrary file. `find_git_diff_family_write_flag` (shared with
    # `block_reviewer_bash_outside_allowlist` via `_helpers`) now gates
    # every member on `remaining` before allowing.
    if subcmd in ("add", "commit", "config"):
        sp_verdict = _scratchpad_repo_verdict(seg, subcmd, list(remaining or ()))
        if sp_verdict != _NO_VERDICT:
            return sp_verdict
    if subcmd in _SAFE_GIT_SUBCOMMANDS:
        bad_option = find_git_diff_family_write_flag(remaining)
        if bad_option is not None:
            return (
                f"git {subcmd} option {bad_option!r} is a write/exec vector -- "
                "--output/-o writes to an arbitrary caller-chosen file "
                "(confirmed: `git show --output=<path>` and `git log "
                "--output=<path>` both create the target file) and "
                "--ext-diff enables an external diff driver"
            )
        return None
    if subcmd == "pull":
        # 2026-07-25 P0 fix: `_FF_ONLY_RE.search(seg)` searched the WHOLE
        # segment text, so `--ff-only` mentioned inside a quoted `-m`
        # message operand granted the allow for a real non-fast-forward
        # pull. Exact-token membership against `remaining` (already
        # shlex-tokenized by `_real_git_subcommand`) fixes this: a quoted
        # multi-word operand is ONE token that can never equal the literal
        # `--ff-only` flag token.
        if "--ff-only" in remaining:
            return None
        return "git pull (not --ff-only)"
    if subcmd == "merge":
        if "--ff-only" in remaining:
            return None
        ctx = _SCRATCH_CTX.get()
        if ctx is not None and ctx[2]:
            return None
        if not _merge_target_gated():
            return None
        return "git merge (not --ff-only)"
    if subcmd == "clone":
        # git itself refuses a non-empty destination, so the destination decides nothing here;
        # only options that plant hooks, relocate `.git` or run a program are refused.
        operands = _clone_operands(list(remaining or ()))
        if operands is not None and operands[1]:
            return "git clone (--template/--separate-git-dir/-u/--upload-pack/-c are refused)"
        if _clone_source_is_local(list(remaining or ())):
            return _GIT_CLONE_LOCAL_DENY_KIND
        return None
    if subcmd == "init":
        # Creates or re-initialises a repo and never rewrites history or objects: recoverable, so
        # the path never decides. Only the two options that act on a repo beyond the new one stay
        # refused: `--template` plants hooks, `--separate-git-dir` relocates an existing `.git`.
        if any(t.startswith(("--template", "--separate-git-dir")) for t in remaining or ()):
            return "git init (--template/--separate-git-dir are refused)"
        return None
    if subcmd == "push":
        return None
    if subcmd in ("checkout", "switch"):
        return _head_move_verdict(seg, subcmd, list(remaining or ()))
    if subcmd == "branch":
        return None
    if subcmd == "stash":
        return None
    if subcmd == "restore":
        return None
    if subcmd == "tag":
        return None
    if subcmd == "config":
        # 2026-07-25 P0 fix: `_CONFIG_GET_RE.search(seg)` searched the
        # WHOLE segment text, so `--get` mentioned inside a quoted config
        # VALUE operand granted the allow for a real config WRITE.
        # Confirmed live exploit: `git config alias.lg "log --get"`. Same
        # exact-token fix as pull/merge above -- `config`'s value operand
        # is POSITIONAL (preceded by no flag at all), so a
        # freetext-operand-flag-stripping approach (e.g.
        # `dispatch_checks._seg_excluding_freetext_operands`, which only
        # strips `-m`/`--message`-flagged operands) would NOT have covered
        # this shape; the exact-token check against the already-tokenized
        # `remaining` argv handles both uniformly.
        if "--get" in remaining:
            return None
        return "git config (not --get)"
    if subcmd == "merge-file":
        options = remaining[: remaining.index("--")] if "--" in remaining else remaining
        if _MERGE_FILE_STDOUT_FLAGS.intersection(options):
            return None
        return _MERGE_FILE_DENY_KIND
    if subcmd == "archive":
        # Read-only against the repo when the tarball goes to stdout (the
        # `git archive <sha> | tar -x -C <scratch>` baseline plans prescribe).
        # `-o`/`--output` writes a caller-chosen file; `--remote`/`--exec`
        # run against another repo or a caller-chosen upload-archive.
        for tok in remaining:
            if tok in ("-o", "--output") or tok.startswith(("--output=", "--remote", "--exec")) or (
                tok.startswith("-o") and not tok.startswith("--")
            ):
                return f"git archive option {tok!r} writes a file or runs a remote; pipe to stdout"
        return None
    if subcmd == "update-index":
        if _private_index_in_play(_RAW_CMD.get(), "update-index"):
            return None
        # Only the mode-bit form the POSIX-exec ratchet asks for: index mode
        # of named paths, no content staged, no other flag.
        paths = [t for t in remaining if t != "--"]
        flags = [t for t in paths if t.startswith("-")]
        if flags and all(f in ("--chmod=+x", "--chmod=-x") for f in flags) and len(flags) < len(paths):
            return None
        return "git update-index (only --chmod=+x/-x <path>... is allowed)"
    if subcmd == "checkout-index":
        if _checkout_index_into_scratch(list(remaining or ())):
            return None
        return "git checkout-index (only with --prefix=<dir>/ under <repo>/scratch/)"
    if subcmd == "mv":
        # Classified explicitly rather than falling through to the
        # default-deny below, SOLELY to earn a named forward path in
        # `_deny_message` — the verdict is unchanged (still denied).
        # 2026-07-25 DoE memo asked for a per-dispatch `git mv` carve-out
        # after an executor authorized by its brief to move one archived
        # lesson file fell back to filesystem `mv`. Declined, and this is
        # the reasoning: `git mv A B` is exactly `mv A B` plus `git add A B`,
        # and the `git add` half is precisely what the EM-only staging lock
        # exists to withhold — on a shared tree, a subagent writing the
        # index is what lets a peer's bare `git commit` absorb work nobody
        # reviewed. Nothing is lost by declining: git detects renames by
        # content similarity at commit time, so the EM's own `git add` of
        # both paths records the rename identically. The executor's `mv`
        # fallback was the INTENDED path, not a workaround — it only read
        # as a gap because this guard denied it as an "unrecognized verb"
        # without ever naming the alternative.
        return "git mv (index-mutating rename)"

    if subcmd in _IRREVERSIBLE_UNRECOGNIZED_VERBS:
        if _is_readonly_form_of_guarded_verb(subcmd, remaining):
            return None
        return "unrecognized git verb (default-deny)"
    note = _UNRECOGNIZED_VERBS.get()
    if note is not None and subcmd and subcmd not in note:
        note.append(subcmd)
    return None


#: Action-only counterparts of `_STASH_APPLY_RE`/`_STASH_DROP_CLEAR_RE`
#: for the anchored path -- subcommand identity is already confirmed via
#: argv position, so only the action word itself needs a text search.
_APPLY_ACTION_RE = re.compile(r"\bapply\b")
_DROP_CLEAR_ACTION_RE = re.compile(r"\b(?:drop|clear)\b")


# ---------------------------------------------------------------------------
# TOKENIZED AUTHORITATIVE PASS (2026-07-21 security-audit hardening,
# findings #1-#6). Structural root cause: the git/rm/chmod/chown
# verb-identification above (`_GIT_SURFACE_RE`/`_RM_SURFACE_RE`/
# `_CHMOD_CHOWN_RE`/`_evaluate_git_segment`'s raw-text entry) matches a raw
# substring over the command TEXT -- any trick that stops the destructive
# verb's literal characters from appearing CONTIGUOUS defeats it (`r''m`,
# `ch"m"od`, `r\m`). This pass tokenizes with `shlex` (which correctly
# reconstructs the intended word from all three obfuscations) and matches the
# resulting argv[0] TOKEN against the verb/surface lists instead -- this is
# now the AUTHORITATIVE identification path; the raw-text probes above are
# kept as a cheap pre-filter/defense-in-depth (OR'd in at the call site,
# `check()`) but are never the SOLE gate.
#
# This pass is purely ADDITIVE alongside every raw-regex path above and the
# existing `_evaluate_wrapper_indirection`/`_unwrap_and_classify` machinery
# (both left untouched) -- it only WIDENS what Layer 2 denies, exactly like
# the 2026-07-21 boundary-anchor widen it sits beside.
#
# 2026-07-29: `_tokenize_full_command`/`_segments_from_tokens` moved to
# `_command_tokenizer.py` (imported above, re-exported under this module's
# prior private names) -- see that module's docstring for why.
# ---------------------------------------------------------------------------


class _TokenSurfaces:

    __slots__ = (
        "is_git",
        "is_rm",
        "is_chmod_chown_r",
        "is_wrapper",
        "is_machine_local",
        "deny_kind",
        "rm_segments",
    )

    def __init__(self) -> None:
        # One (segment_text, operands) pair per direct rm segment; segment_text keeps the
        # segment's own leading assignments so a marker binds to the segment it prefixes.
        self.rm_segments: List[tuple] = []
        self.is_git = False
        self.is_rm = False
        self.is_chmod_chown_r = False
        self.is_wrapper = False
        self.is_machine_local = False
        self.deny_kind: Optional[str] = None


def _evaluate_tokenized(cmd_text: str, depth: int = 0) -> _TokenSurfaces:
    """Tokenized authoritative pass (2026-07-21 audit response, findings
    #1-#6). Identifies the git/rm/chmod/chown/wrapper/eval/source verb at
    each segment's ``argv[0]`` TOKEN position (never a raw-substring match),
    then reuses the EXISTING sub-verb regexes (``_evaluate_git_segment``,
    ``_RM_DENY_RE``, ``_RECURSIVE_FLAG_RE``) against a normalized,
    quote-stripped reconstruction of the segment's tokens -- reuse, not a
    parallel classifier.
    """
    result = _TokenSurfaces()

    if depth > _MAX_INDIRECTION_DEPTH:
        result.is_wrapper = True
        result.deny_kind = "indirection nesting too deep (fails closed)"
        return result

    tokens = _tokenize_full_command(cmd_text)
    if tokens is None:
        result.is_wrapper = True
        result.deny_kind = "unparseable command (fails closed)"
        return result

    assigns: "dict[str, list]" = {}
    rm_scope: "Dict[str, Optional[str]]" = {}
    for seg_tokens, pipe_before in _segments_from_tokens(tokens):
        if not seg_tokens:
            continue
        _scope_apply_segment(seg_tokens, "|" if pipe_before else ";", rm_scope)

        if _record_assignment_segment(seg_tokens, assigns):
            continue
        argv0 = seg_tokens[0]
        if _ARGV0_UNRESOLVED_RE.match(argv0):
            launcher = _resolve_launcher_var(argv0, assigns)
            if launcher is not None:
                seg_tokens = [launcher] + seg_tokens[1:]
                argv0 = launcher
        if assigns:
            _var_touched_by_other_command(seg_tokens, assigns)
        if _ARGV0_UNRESOLVED_RE.match(argv0) and not _is_settings_home_bin_argv0(argv0):
            # Finding #3: unexpanded $VAR/${VAR}/$(...) in argv[0] position --
            # deny outright, do NOT attempt to statically resolve the
            # referenced value. EXEMPTION: the doctrine-mandated settings-home
            # CLI form (see `_SETTINGS_HOME_BIN_EXEMPT_RE` above) is narrowly
            # excluded -- its binary name is statically known even though the
            # directory prefix is an unresolved env var.
            result.is_wrapper = True
            if result.deny_kind is None:
                result.deny_kind = (
                    "unresolved $VAR/${VAR}/$(...) in command position -- "
                    "referenced value not statically resolvable"
                )
            continue

        was_env_wrapped = argv0 == "env"
        working = _strip_env_prefix(seg_tokens)
        if not working:
            continue
        if was_env_wrapped and _ARGV0_UNRESOLVED_RE.match(working[0]) and not _is_settings_home_bin_argv0(working[0]):
            result.is_wrapper = True
            if result.deny_kind is None:
                result.deny_kind = (
                    "unresolved $VAR/${VAR}/$(...) in command position -- "
                    "referenced value not statically resolvable"
                )
            continue

        head_base = _normalize_executable_basename(working[0])
        norm_head = _normalize_interpreter_basename(head_base)
        if _ASSIGN_TOKEN_RE.match(working[0]):
            lead = 0
            while lead < len(working) and _ASSIGN_TOKEN_RE.match(working[lead]):
                lead += 1
            if lead < len(working) and _normalize_interpreter_basename(
                _normalize_executable_basename(working[lead])
            ) == "rm":
                working = working[lead:]
                norm_head = "rm"
        seg_norm_text = " ".join(shlex.quote(tok) for tok in working)

        if norm_head == "git":
            result.is_git = True
            verdict = _evaluate_git_segment(seg_norm_text)
            if verdict is not None and result.deny_kind is None:
                result.deny_kind = verdict
            continue

        if norm_head == "rm":
            result.is_rm = True
            if _RM_DENY_RE.search(seg_norm_text) and result.deny_kind is None:
                vars_token = _RM_VARS.set(dict(rm_scope))
                try:
                    regenerable = _rm_only_regenerable(seg_norm_text)
                finally:
                    _RM_VARS.reset(vars_token)
                if not regenerable:
                    result.deny_kind = "rm -r/-f (recursive or force)"
            after_dashdash = False
            operands: List[str] = []
            for tok in working[1:]:
                if after_dashdash or not tok.startswith("-"):
                    operands.append(tok)
                elif tok == "--":
                    after_dashdash = True
            result.rm_segments.append(
                (" ".join(shlex.quote(tok) for tok in seg_tokens), operands)
            )
            continue

        if norm_head in ("chmod", "chown"):
            if _RECURSIVE_FLAG_RE.search(seg_norm_text):
                result.is_chmod_chown_r = True
                if result.deny_kind is None:
                    result.deny_kind = "chmod/chown -R (recursive)"
            continue

        if norm_head == "machine-local":
            # See module comment above `_MACHINE_LOCAL_WRITE_SUBCOMMANDS`
            # (MACHINE-LOCAL REGISTRY WRITE DENY). The subcommand is
            # `working[1]` -- the CLI's own subparser has no top-level
            # option that precedes it (see `_machine_local.py main()`), so
            # this is an exact-token check, not a free-text search.
            result.is_machine_local = True
            if len(working) >= 2 and working[1] in _MACHINE_LOCAL_WRITE_SUBCOMMANDS:
                if result.deny_kind is None:
                    result.deny_kind = f"machine-local {working[1]} (registry write)"
            continue

        if norm_head == "xargs":
            if _xargs_head_is_read_only(working[1:]):
                continue
            result.is_wrapper = True
            if result.deny_kind is None:
                result.deny_kind = (
                    "xargs <cmd> (command assembled from stdin -- indirection wrapper)"
                )
            continue

        if norm_head in _SOURCE_VERBS:
            result.is_wrapper = True
            if result.deny_kind is None:
                result.deny_kind = (
                    f"{norm_head} <file> (script sourced in-process -- "
                    "indirection wrapper, script content unexamined)"
                )
            continue

        if norm_head == "eval":
            result.is_wrapper = True
            if len(working) < 2:
                ev_verdict: Optional[str] = "eval with no operand (fails closed)"
            else:
                operand_text = " ".join(working[1:])
                if operand_text.startswith("$"):
                    ev_verdict = (
                        "eval $VAR/$(...) (unresolved operand -- indirection wrapper)"
                    )
                else:
                    nested = _evaluate_tokenized(operand_text, depth + 1)
                    ev_verdict = (
                        f"eval '<inline>' -> {nested.deny_kind}"
                        if nested.deny_kind
                        else None
                    )
            if ev_verdict is not None and result.deny_kind is None:
                result.deny_kind = ev_verdict
            continue

        if norm_head in _SHELL_FILE_INTERPRETERS and pipe_before:
            result.is_wrapper = True
            if result.deny_kind is None:
                result.deny_kind = (
                    f"{norm_head} (bare interpreter fed via stdin pipe -- "
                    "indirection wrapper, piped content unexamined)"
                )
            continue

        if norm_head in _C_FLAG_INTERPRETERS:
            result.is_wrapper = True
            if norm_head in _SHELL_FILE_INTERPRETERS and _has_noexec_flag_before_script(
                working[1:]
            ):
                continue
            c_flag_positions = [
                i for i in range(1, len(working)) if _BUNDLED_C_FLAG_RE.match(working[i])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < len(working):
                    inline_payload = working[idx + 1]
                else:
                    inline_payload = " ".join(working[idx + 1:]) or seg_norm_text
                nested = _evaluate_tokenized(inline_payload, depth + 1)
                if nested.deny_kind is not None and result.deny_kind is None:
                    result.deny_kind = f"{norm_head} -c '<inline>' -> {nested.deny_kind}"
                continue
            if norm_head in _SHELL_FILE_INTERPRETERS and _has_script_operand(
                working[1:]
            ):
                if result.deny_kind is None:
                    result.deny_kind = (
                        f"{norm_head} <file> (interpreter-invoked script -- "
                        "indirection wrapper, script content unexamined)"
                    )
                continue
            continue

        if was_env_wrapped:
            result.is_wrapper = True
            nested = _evaluate_tokenized(seg_norm_text, depth + 1)
            if nested.deny_kind is not None and result.deny_kind is None:
                result.deny_kind = nested.deny_kind
            continue

    return result


_HEREDOC_OP_RE = re.compile(r"<<-?\s*\\?(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredoc_bodies(cmd: str) -> str:
    lines = cmd.split("\n")
    out: List[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        out.append(line)
        i += 1
        for delim in [m.group(2) for m in _HEREDOC_OP_RE.finditer(line)]:
            while i < n and lines[i].strip() != delim:
                i += 1
            if i < n:
                i += 1
    return "\n".join(out)


def _extract_command(payload: Dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return tool_input.get("command") or ""


def _evaluate_git_segment(seg: str, strict: bool = True) -> Optional[str]:
    """Evaluate ONE git-bearing command segment. Tries the subcommand-
    ANCHORED classifier first (`_git_subcommand_for_segment` +
    `_evaluate_git_segment_anchored` -- see the "SUBCOMMAND-ANCHORED
    CLASSIFICATION" module comment above); falls back to
    `_evaluate_git_segment_legacy`'s free-text classifier ONLY when
    `shlex` cannot tokenize the segment (fail CLOSED on parse failure --
    an unparseable segment must never become newly allowed).

    COMMAND-POSITION GIT-TOKEN FIX: in ``strict`` mode (default -- see
    `_git_subcommand_and_remaining_for_segment`'s ``strict`` parameter),
    when that function DEFINITIVELY determines this segment does not invoke
    git in command position (`_NOT_A_GIT_INVOCATION` sentinel -- e.g. "git"
    appears only inside a quoted regex alternation, as a grep pattern
    operand, or as part of a filename like `git-crypt`), this returns
    ``None`` (allow) directly WITHOUT falling over to the legacy free-text
    classifier. Routing a confirmed-non-invocation to legacy was the root
    cause of a live false positive: legacy's own default-deny fires on the
    mere free-text presence of the word "git" in the segment, regardless of
    whether git is actually the invoked command. ``strict=False`` (passed
    only from `_unwrap_and_classify`'s recursive indirection-payload scan,
    where the "segment" may be non-shell text like python source) disables
    this shortcut and preserves the original full-token-scan behavior.

    INDIRECTION-PAYLOAD CATCHALL FIX (2026-08-15, this change -- AC5/AC6 of
    docs/plans/2026-08-15-the-close-s-three-deferred-defects-becom.md C3):
    confirmed live -- a read-only `python3 -c "print(open('notes.txt')
    .read().count('git'))"` probe (the reported incident: a review-
    integrator's file-read probe, no git subprocess attempted or
    attemptable) was DENIED. Root cause: `strict=False`'s own token scan
    (in `_git_subcommand_and_remaining_for_segment`) never finds a token
    whose basename equals exactly `git` here (`shlex.split` glues the
    payload into one non-`git`-shaped token, since Python source is not
    shell syntax), so it returns `parse_ok=False` -- indistinguishable, at
    this call site, from a GENUINELY unparseable payload -- and both route
    to `_evaluate_git_segment_legacy`, whose free-text scan has NO "found
    nothing destructive-shaped" allow branch: it falls all the way to its
    own terminal "unrecognized git verb (default-deny)" line whenever the
    segment merely CONTAINS the word "git" (the `\\bgit\\b` gate in
    `_unwrap_and_classify`) without matching any of the specific
    destructive-verb patterns above it (push --force, rebase, reset --hard,
    stash apply, ...). That terminal catchall is correct default-deny
    posture for a REAL shell segment (`strict=True`'s only path here is a
    genuinely unparseable shell command, where failing closed on an
    unrecognized verb is exactly the intended "novel verb" protection) --
    it is NOT correct for arbitrary python source that merely mentions
    "git" as data, since there `\\bgit\\b` presence carries no invocation
    meaning at all.

    Fix: `strict` (already known here, no new state needed) is threaded
    into `_evaluate_git_segment_legacy` as `default_deny_on_unmatched`.
    `strict=True` keeps the terminal catchall (unchanged fail-closed
    behavior for a genuinely unparseable REAL shell segment). `strict=False`
    (the `-c`-payload recursive scan) suppresses ONLY that terminal
    catchall -- every specific destructive-verb pattern above it in
    `_evaluate_git_segment_legacy` (push --force, rebase, reset --hard,
    commit --amend, branch -D, stash apply/drop/clear, stash unscoped,
    tag -d, reflog delete/expire, filter-branch/filter-repo, clean -fd,
    worktree <mutate>, remote <mutate>, checkout <pathspec>, restore
    <worktree>) is UNCHANGED and still fires on free-text co-occurrence,
    since none of those checks depend on this catchall -- see
    `test_indirection_python_inline_c_destructive_payload_denies` (still
    green: `subprocess.run(["git", "push", "--force"])` is caught by the
    push+--force free-text pattern, not the catchall this narrows).
    """
    subcmd, parse_ok, remaining = _git_subcommand_and_remaining_for_segment(
        seg, strict=strict
    )
    if not parse_ok:
        # Suppress legacy's terminal catchall for either (a) the recursive
        # `-c`-payload scan (`strict=False`), or (b) the INLINE-INTERPRETER
        # CARVE-OUT sentinel (a `-c`-flagged interpreter head even in
        # `strict=True` mode -- `_INTERPRETER_C_PAYLOAD_AMBIGUOUS`) -- both
        # are non-shell-syntax payload text, not a real shell segment. A
        # genuinely unparseable REAL shell segment (`subcmd is None` here)
        # keeps the catchall unchanged.
        default_deny_on_unmatched = strict and subcmd is not _INTERPRETER_C_PAYLOAD_AMBIGUOUS
        return _evaluate_git_segment_legacy(
            seg, default_deny_on_unmatched=default_deny_on_unmatched
        )
    if subcmd is _NOT_A_GIT_INVOCATION:
        return None
    return _evaluate_git_segment_anchored(seg, subcmd, remaining)


def _evaluate_git_segment_legacy(
    seg: str, default_deny_on_unmatched: bool = True
) -> Optional[str]:
    """Evaluate ONE git-bearing command segment (reference hook 290-447).

    Returns the ``_DENY_KIND`` label if this segment denies, else ``None``
    (segment allowed -- caller continues to the next segment). Each check
    below is an INDEPENDENT ``if`` (not elif) mirroring the bash structure:
    a matched keyword that does not itself satisfy the deny sub-condition
    falls through to the next independent check, exactly as the bash
    predecessor's sequential (non-exclusive) `if` blocks do.

    Kept byte-for-byte as the ORIGINAL free-text classifier -- this is the
    "today's behavior" fallback the module comment above requires when a
    segment cannot be shlex-tokenized. Do not add the new read-only verbs
    (`merge-base`, `grep`, ...) here; that widening is anchored-path-only.

    ``default_deny_on_unmatched`` (2026-08-15, see `_evaluate_git_segment`'s
    "INDIRECTION-PAYLOAD CATCHALL FIX" docstring entry for the full
    rationale): governs ONLY the terminal fallback line at the very end of
    this function. ``True`` (default -- the `strict=True`/genuinely-
    unparseable-real-shell-segment caller) preserves the original
    "unrecognized git verb (default-deny)" catchall unchanged. ``False``
    (the `strict=False`/`-c`-payload indirection-scan caller) returns
    ``None`` (allow) instead of that catchall -- every specific
    destructive-verb check ABOVE the catchall is unaffected either way.
    """
    # --- WORKING-TREE-CLOBBER DENY SET (checked before the general
    # verb-allowlist walk) ---------------------------------------------
    if _CHECKOUT_KEYWORD_RE.search(seg):
        if _CHECKOUT_DASHDASH_RE.search(seg) or _CHECKOUT_PATHSPEC_RE.search(seg):
            return "git checkout <pathspec>"

    if _RESTORE_KEYWORD_RE.search(seg):
        if _RESTORE_WORKTREE_RE.search(seg) or not _RESTORE_STAGED_RE.search(seg):
            return "git restore (working tree)"

    if _RESET_KEYWORD_RE.search(seg):
        reset_after = _RESET_STRIP_PREFIX_RE.sub(" ", seg, count=1)
        if _RESET_REF_RE.search(reset_after) and not _DASHDASH_SEP_RE.search(reset_after):
            return "git reset <prior-ref>"

    if _STASH_APPLY_RE.search(seg):
        return "git stash apply"

    # 2026-07-26 fix (module docstring "UNSCOPED-STASH GAP CLOSE"): bare
    # `git stash`, the IMPLICIT-push flag-only form (`git stash -u`), and
    # explicit `git stash push` all sweep every uncommitted change on the
    # shared tree unless scoped with a `--`-delimited pathspec. `pop`/
    # `apply` already returned above; `drop`/`clear` return later (own
    # check, unaffected); `list`/`show`/`branch`/`store`
    # (`_STASH_OTHER_ACTION_WORD_RE`) are a different subcommand entirely
    # and fall through unchanged. `create` denies unconditionally.
    if _STASH_CREATE_RE.search(seg):
        return "git stash (unscoped)"
    if (
        _STASH_WORD_RE.search(seg)
        and not _STASH_OTHER_ACTION_WORD_RE.search(seg)
        and not _STASH_DROP_CLEAR_RE.search(seg)
        and not _DASHDASH_SEP_RE.search(seg)
    ):
        return "git stash (unscoped)"

    if _REBASE_RE.search(seg):
        return "git rebase"
    if _HARD_FLAG_RE.search(seg) and _RESET_WORD_RE.search(seg):
        return "git reset --hard"
    if _COMMIT_WORD_RE.search(seg) and _AMEND_FLAG_RE.search(seg):
        return "git commit --amend"
    if _PUSH_WORD_RE.search(seg):
        if _PUSH_FORCE_RE.search(_seg_forcing_form_scan_text(seg)):
            return "git push --force"
    if _BRANCH_WORD_RE.search(seg):
        if _BRANCH_DASH_D_UPPER_RE.search(seg):
            return "git branch -D"
        if _DASH_D_OR_DELETE_RE.search(seg) and _DASH_F_OR_FORCE_RE.search(seg):
            return "git branch -d --force"
    if _STASH_DROP_CLEAR_RE.search(seg):
        return "git stash drop/clear"
    if _TAG_WORD_RE.search(seg) and _DASH_D_OR_DELETE_RE.search(seg):
        return "git tag -d"
    if _REFLOG_WORD_RE.search(seg) and _REFLOG_ACTION_RE.search(seg):
        return "git reflog delete/expire"
    if _FILTER_BRANCH_REPO_RE.search(seg):
        return "git filter-branch/filter-repo"
    if _CLEAN_WORD_RE.search(seg) and _clean_destroys(seg, anchored=False):
        return "git clean (any form but a dry run)"
    if _WORKTREE_MUTATE_RE.search(seg):
        return "git worktree <mutate>"
    if _REMOTE_MUTATE_RE.search(seg):
        return "git remote <mutate>"

    # P2(b) fix (2026-07-25): fail CLOSED on an unrecognized worktree/remote
    # second-level form instead of falling through to `_SAFE_VERB_RE`'s
    # generic bare-verb match (worktree/remote are no longer in that set --
    # see its comment above). These ALWAYS return -- allow or deny -- so a
    # worktree/remote segment can never reach the generic allowlist below
    # uninspected.
    worktree_match = _WORKTREE_WORD_RE.search(seg)
    if worktree_match is not None:
        next_word = _NEXT_WORD_AFTER_RE.match(seg, worktree_match.end())
        if next_word is None or next_word.group(1) in _LEGACY_WORKTREE_READONLY:
            return None
        return "unrecognized git worktree subcommand (default-deny)"

    remote_match = _REMOTE_WORD_RE.search(seg)
    if remote_match is not None:
        next_word = _NEXT_WORD_AFTER_RE.match(seg, remote_match.end())
        if next_word is None or next_word.group(1) in _LEGACY_REMOTE_READONLY:
            return None
        return "unrecognized git remote subcommand (default-deny)"

    # --- SAFE-FORWARD ALLOWLIST -- reached only if none of the above
    # matched. Any git verb not enumerated here is DEFAULT-DENIED: the
    # load-bearing "novel verb denied for not being allowlisted" property.
    if _SAFE_VERB_RE.search(seg):
        return None
    if _PULL_WORD_RE.search(seg):
        if _FF_ONLY_RE.search(seg):
            return None
        return "git pull (not --ff-only)"
    if _MERGE_WORD_RE.search(seg):
        if _FF_ONLY_RE.search(seg) or not _merge_target_gated():
            return None
        return "git merge (not --ff-only)"
    if _PUSH_WORD_RE.search(seg):
        return None
    if _SWITCH_WORD_RE.search(seg):
        return None
    if _BRANCH_WORD_RE.search(seg):
        return None
    if _STASH_WORD_RE.search(seg):
        return None
    if _RESTORE_KEYWORD_RE.search(seg):
        return None
    if _TAG_WORD_RE.search(seg):
        return None
    if _CONFIG_WORD_RE.search(seg):
        if _CONFIG_GET_RE.search(seg):
            return None
        return "git config (not --get)"

    words = seg.split()
    for verb in sorted(_PLUMBING_SUBCOMMANDS):
        if verb in words:
            return _plumbing_verdict(verb, words[words.index(verb) + 1:])
    private = _private_index_in_play(_RAW_CMD.get() or seg, "apply" if "apply" in words else "update-index")
    if private and ("update-index" in words or ("apply" in words and "--cached" in words)):
        return None

    if default_deny_on_unmatched and _IRREVERSIBLE_UNRECOGNIZED_RE.search(seg):
        return "unrecognized git verb (default-deny)"
    return None


def _evaluate_git_surface(cmd_norm: str, strict: bool = True) -> Optional[str]:
    """Split ``cmd_norm`` into command segments, per-segment evaluation,
    first-match-wins (reference hook 279-449). ``strict`` is threaded to
    `_evaluate_git_segment` unchanged -- see that function and
    `_git_subcommand_and_remaining_for_segment` for the strict/non-strict
    contract; `_unwrap_and_classify` is the sole ``strict=False`` caller.

    QUOTE-AWARE SPLIT FIX (2026-07-28, part of the "COMMAND-POSITION
    GIT-TOKEN FIX" module docstring entry): confirmed live -- a subagent's
    `grep -E "(status|git|push)" somefile.md` (a regex ALTERNATION inside a
    double-quoted grep pattern, containing literal `|` characters that are
    shell-quoted data, not command separators) was denied. Root cause: this
    function used to split on a naive `re.split(r"[;&|\\n]+", cmd_norm)` --
    raw TEXT split, blind to quoting -- so the `|` characters INSIDE the
    quoted pattern were treated as real pipe separators, shattering the
    single command into bogus segments, one of which was the bare word
    `git` on its own. That fake segment then hit the anchored classifier's
    default-deny for an "invocation" that never happened.

    Reuses the SAME quote-aware tokenizer the TOKENIZED AUTHORITATIVE PASS
    already relies on (`_tokenize_full_command`/`_segments_from_tokens`,
    also used by `_evaluate_wrapper_indirection`) instead of a parallel
    naive split: a quoted `;`/`&`/`|` stays attached to its word, an
    unquoted one still yields a genuine segment boundary. Each token segment
    is reconstructed via `shlex.quote` per token (lossless round-trip, same
    technique already used in `_evaluate_tokenized`/`_evaluate_wrapper_
    indirection`) before being handed to `_GIT_WORD_RE`/`_evaluate_git_
    segment`, which re-tokenizes it identically.

    Falls back to the original raw-text split ONLY when the whole command
    is unparseable by `_tokenize_full_command` (unterminated quote/trailing
    backslash) -- the same fail-CLOSED posture as every other unparseable-
    command path in this module (never silently allow on a parse failure).
    """
    tokens = _tokenize_full_command(cmd_norm)
    if tokens is None:
        segments = re.split(r"[;&|\n]+", cmd_norm)
        for seg in segments:
            if not seg.strip():
                continue
            if not _GIT_WORD_RE.search(seg):
                continue
            verdict = _evaluate_git_segment(seg, strict=strict)
            if verdict is not None:
                return verdict
        return None

    for seg_tokens, _pipe_before in _segments_from_tokens(tokens):
        if not seg_tokens:
            continue
        seg = " ".join(shlex.quote(tok) for tok in seg_tokens)
        if not _GIT_WORD_RE.search(seg):
            continue
        verdict = _evaluate_git_segment(seg, strict=strict)
        if verdict is not None:
            return verdict
    return None


def _git_mv_corrected_command(cmd: str) -> Optional[str]:
    """(2026-07-29, duty-of-care promotion) Reconstruct the concrete, safe
    ``mv`` invocation for a denied ``git mv`` command, using the caller's
    OWN real source/dest paths -- rather than making the caller re-derive
    the generic ``mv A B`` template shown in ``_build_reason`` by hand.

    Reuses ``_git_subcommand_and_remaining_for_segment`` (the same
    shlex-based tokenizer the git-verb classifier itself is built on, not a
    hand-rolled parser) to pull the already-tokenized argv AFTER the ``mv``
    subcommand, drops any ``-``-prefixed flags (git mv's own flags --
    ``-f``/``-k``/``-n``/``-v`` -- have no bearing on a plain filesystem
    ``mv``, which always overwrites/never-warns by default; a flag-bearing
    invocation is rare enough that showing the flag-free positional form is
    still the right default), and re-quotes each remaining path operand via
    ``shlex.quote`` so a space or shell-special character in a real path
    round-trips safely.

    ``--`` END-OF-OPTIONS is honored (2026-07-30, M13/M19 review fix): a
    bare ``--`` token -- git's (and every POSIX getopt-style tool's) own
    end-of-options marker -- stops the flag filter; every token AFTER it is
    kept as a real operand regardless of a leading ``-``, mirroring how
    ``git mv -- -weird-file.txt dest`` actually behaves. Before the
    scan reaches ``--`` (or if the segment has none), a ``-``-prefixed
    token is still treated as a flag, the same posture as before this fix
    -- the defect this closes was dropping a REAL hyphen-led path operand
    that never had a ``--`` to disambiguate it, not tightening the ordinary
    flag-filtering case.

    Returns ``None`` -- never a guessed-at command -- when the segment
    doesn't parse cleanly as a git invocation, isn't actually ``mv``, or
    has fewer than two path operands (a malformed/incomplete ``git mv`` the
    real git CLI would itself reject); the caller falls back to the
    generic template in that case rather than asserting a fabricated fix.
    """
    subcmd, parse_ok, remaining = _git_subcommand_and_remaining_for_segment(cmd)
    if not parse_ok or subcmd != "mv" or not remaining:
        return None
    operands: List[str] = []
    past_end_of_options = False
    for tok in remaining:
        if not past_end_of_options and tok == "--":
            past_end_of_options = True
            continue
        if not past_end_of_options and tok.startswith("-") and tok != "-":
            continue
        operands.append(tok)
    if len(operands) < 2:
        return None
    return "mv " + " ".join(shlex.quote(tok) for tok in operands)


def _is_opaque_indirection(wrapper_verdict: str) -> bool:
    return " -> " not in wrapper_verdict


_GUARD_NAME = "block-subagent-destructive-action"


def build_record(
    guard_name: str,
    verdict_kind: str,
    summary: str,
    report_what: str,
    authorize_what: str,
    *,
    ready: Optional[str] = None,
    adapt: Optional[tuple] = None,
    escalate: bool = True,
):
    """Build this family's AlternativeRecord: never an Override, always an
    EscalationRoute (the subagent's only way out), plus an optional pasteable
    ``ready`` command and an optional ``adapt`` (template, what_to_adapt) offer.
    Shared by the stash siblings. Imports lazily: guard modules stay off the
    hot-path import budget. Sibling constructor for the Override/em_text
    families: ``_rewrite_support._alt_record``."""
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        EscalationRoute,
        ReadyCommand,
    )

    members: list = []
    if ready:
        members.append(ReadyCommand(text=ready))
    if adapt:
        members.append(AdaptableOffer(template=adapt[0], what_to_adapt=adapt[1]))
    if escalate:
        members.append(EscalationRoute(report_what=report_what, authorize_what=authorize_what))
    return AlternativeRecord(
        verdict_kind=verdict_kind,
        summary=summary,
        members=tuple(members),
        guard_name=guard_name,
    )


def _indirection_advisory_summary(wrapper_shape: str) -> str:
    """Axis-A advisory for an OPAQUE indirection wrapper (see
    `_is_opaque_indirection`) -- the guard cannot see the payload, so it
    flags the shape and does not block."""
    return f"ADVISORY: indirection wrapper, payload opaque, not blocked -- shape: {wrapper_shape}."


def _rm_operand_under_repo_scratch(cmd: str) -> bool:
    """True when an rm operand has a ``scratch`` segment directly under a repo root
    (relative ``scratch/...`` or an absolute path whose parent holds ``.git``)."""
    if _exceeds_tokenizable_ceiling(cmd):
        return False
    try:
        # Separators are normalised BEFORE the POSIX split: POSIX mode drops a Windows
        # operand's backslashes (the `.git` probe then misses), while posix=False ends a
        # token at a closing quote, splitting a partly quoted `"/my repo"/scratch/x`.
        tokens = shlex.split(cmd.replace("\\", "/"))
    except ValueError:
        return False
    for tok in tokens:
        if tok.startswith("-"):
            continue
        parts = tok.replace("\\", "/").split("/")
        for i, seg in enumerate(parts[:-1]):
            if seg != "scratch":
                continue
            if i == 0:
                return True
            if os.path.exists("/".join(parts[:i]) + "/.git"):
                return True
    return False


_SCRATCH_DELETE_ROUTE_LINE = (
    "  - A chunk's declared delete under scratch/ goes through\n"
    "    `coordinator-invoke scratch.delete`.\n"
)

_TRASH_ROUTE_LINE = (
    "  - A delete of an untracked path anywhere in the repo goes through\n"
    "    `coordinator-invoke run.paths_trash` (params paths; a chunk's declared delete adds run_id, chunk_id).\n"
)

#: Regenerable build/cache directories, as trailing path components: a recursive rm of one loses
#: nothing a rebuild does not restore.
_REGENERABLE_DIRS: Tuple[Tuple[str, ...], ...] = (
    (".next",),
    (".atlas-builds",),
    (".ddct", "pglite-pre-*"),
    ("raw_sources", "image-hashes-cache"),
    ("__pycache__",),
    (".pytest_cache",),
)
_RM_SEGMENT_SPLIT = frozenset({";", "&&", "||", "|", "&", "\n"})


def _operand_is_regenerable(operand: str) -> bool:
    if any(c in operand for c in "*?[]$`~") or operand.startswith("-"):
        return False
    parts = [p for p in operand.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return False
    for pattern in _REGENERABLE_DIRS:
        width = len(pattern)
        for i in range(len(parts) - width + 1):
            if all(fnmatch.fnmatchcase(parts[i + j], pattern[j]) for j in range(width)):
                return True
    return False


_CHECKOUT_INDEX_PREFIX_RE = re.compile(r"\bcheckout-index\b[^;&|\n]*?--prefix(?:=|\s+)(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")


def _operand_is_landing_export(operand: str) -> bool:
    """`operand` is a scratch/ path that is, or contains, the `--prefix` target of a
    `git checkout-index` in the same command: cleanup of the export that command made."""
    if any(c in operand for c in "*?[]$`~") or operand.startswith("-"):
        return False
    ctx = _SCRATCH_CTX.get()
    if ctx is None or not _dest_in_scratch(operand):
        return False
    here = ctx[0]

    def _resolve(p: str) -> Path:
        p = p.replace("\\", "/")
        return (Path(p) if os.path.isabs(p) else here / p).resolve()

    target = _resolve(operand)
    for m in _CHECKOUT_INDEX_PREFIX_RE.finditer(_RAW_CMD.get()):
        prefix = m.group(1).strip("\"'")
        if _dest_in_scratch(prefix) and (target == _resolve(prefix) or target in _resolve(prefix).parents):
            return True
    return False


_PRIVATE_TEMP_INDEX_RE = re.compile(r"idx-[A-Za-z0-9][A-Za-z0-9._-]*")


def _operand_is_private_temp_index(operand: str) -> bool:
    """`operand` names a single `.git/idx-<id>` private temp index file (the hand-land route's
    GIT_INDEX_FILE scratch). `.git/index` and every other `.git` path are not matched."""
    if any(c in operand for c in "*?[]$`~") or operand.startswith("-"):
        return False
    parts = [p for p in operand.replace("\\", "/").split("/") if p not in ("", ".")]
    if len(parts) < 2 or ".." in parts or parts[-2] != ".git":
        return False
    return _PRIVATE_TEMP_INDEX_RE.fullmatch(parts[-1]) is not None


def _msys_drive_operand(operand: str, windows: Optional[bool] = None) -> str:
    """`/f/scratch/x` read as the Windows drive path `F:/scratch/x` when `windows`; any other
    operand, or any host that is not Windows, comes back unchanged."""
    if windows is None:
        windows = os.name == "nt"
    m = _MSYS_DRIVE_RE.match(operand) if windows else None
    if m is None:
        return operand
    return f"{m.group(1).upper()}:/{m.group(2) or ''}"


#: `NAME -> value` for the shell variables a same-command assignment gave a static value, in
#: command order: a literal path, or `<dir>/mktemp-var` for a `$(mktemp ...)` substitution. `None`
#: marks a name whose value is unknowable. Seeded by `_evaluate_tokenized` for any rm segment carrying the deny regex.
_RM_VARS: "contextvars.ContextVar[Optional[Dict[str, Optional[str]]]]" = contextvars.ContextVar(
    "_subagent_rm_vars", default=None
)
_VAR_OPERAND_RE = re.compile(r"^\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})(/.*)?$", re.S)
_ASSIGN_SEGMENT_RE = re.compile(r"^\(*([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_MKTEMP_SUBST_RE = re.compile(r"^(?:\$\(|`)\s*mktemp((?:\s.*)?)\s*(?:\)|`)$", re.S)
_VAR_REWRITING_WORDS = frozenset(
    {"read", "export", "declare", "typeset", "local", "readonly", "printf", "mapfile",
     "readarray", "unset", "eval", "source", ".", "getopts", "for", "select", "env"}
)
_UNRESOLVABLE_PATH_CHARS = "$`~*?[]"


def _substitute_scope_vars(operand: str, scope: "Dict[str, Optional[str]]") -> str:
    """`operand` with a leading `$NAME` / `${NAME}` replaced by the value `scope` holds for it;
    an unknown or unknowable name, or any other operand, comes back unchanged."""
    m = _VAR_OPERAND_RE.match(operand)
    if not m:
        return operand
    value = scope.get(m.group(1) or m.group(2))
    return operand if not value else value + (m.group(3) or "")


def _mktemp_var_value(args_text: str, scope: "Dict[str, Optional[str]]") -> Optional[str]:
    """The placeholder path `<dir>/mktemp-var` a `mktemp [-d] [-p DIR|--tmpdir[=DIR]] [TEMPLATE]`
    substitution stands for, `<dir>` being the OS temp dir when none is named; `None` for any
    other option, a cwd-relative template, or a directory that is not a static path."""
    import tempfile

    if _exceeds_tokenizable_ceiling(args_text):
        return None
    try:
        args = shlex.split(args_text)
    except ValueError:
        return None
    directory: Optional[str] = None
    tmpdir_flag = False
    template: Optional[str] = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-d", "-q", "--directory"):
            pass
        elif a == "-p" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            directory = args[i + 1]
            i += 1
        elif a == "--tmpdir":
            tmpdir_flag = True
        elif a.startswith("--tmpdir="):
            directory = a[len("--tmpdir="):]
        elif a.startswith("-") or template is not None:
            return None
        else:
            template = a
        i += 1
    if directory is not None:
        directory = _substitute_scope_vars(directory, scope)
        if not directory or any(c in directory for c in _UNRESOLVABLE_PATH_CHARS):
            return None
    base = directory
    if template is not None:
        if any(c in template for c in _UNRESOLVABLE_PATH_CHARS):
            return None
        if "/" in template:
            if directory is not None or tmpdir_flag or not os.path.isabs(template):
                return None
            base = os.path.dirname(template)
        elif directory is None and not tmpdir_flag:
            return None
    if base is None:
        base = tempfile.gettempdir()
    return os.path.join(base, "mktemp-var")


def _scope_apply_segment(seg: List[str], sep: str, scope: "Dict[str, Optional[str]]") -> None:
    """Record into `scope`, in command order, what one command segment does to a shell variable:
    `NAME=<literal>` and `NAME=$(mktemp ...)` give it a static value; an assignment behind `||`, `|`
    or `&`, in a subshell, or through a command that rewrites variables (`read`, `export`, `eval`
    ...), leaves it unknowable. Any other segment changes nothing."""
    if not seg:
        return
    text = " ".join(seg)
    risky = sep in ("||", "|", "&") or seg[0].startswith("(")
    m = _ASSIGN_SEGMENT_RE.match(text)
    sub = _MKTEMP_SUBST_RE.match(m.group(2)) if m else None
    if m and sub:
        scope[m.group(1)] = None if risky else _mktemp_var_value(sub.group(1), scope)
        return
    if all(_ASSIGN_TOKEN_RE.match(t) for t in seg):
        for tok in seg:
            am = _ASSIGN_TOKEN_RE.match(tok)
            value = am.group(2)
            ok = bool(value) and not any(c in value for c in _UNRESOLVABLE_PATH_CHARS)
            scope[am.group(1)] = value if ok and not risky else None
        return
    if (
        any(t in _VAR_REWRITING_WORDS for t in seg)
        or any(_ASSIGN_TOKEN_RE.match(t) for t in seg)
        or any(re.match(r"^\(*[A-Za-z_][A-Za-z0-9_]*\+=", t) for t in seg)
    ):
        for name in list(scope):
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text):
                scope[name] = None


def _operand_is_in_repo_scratch(operand: str) -> bool:
    """`operand`, resolved through `..`, symlinks and junctions against the payload cwd, lies
    strictly below a `<repo>/scratch` directory. A glob is accepted in the last component only,
    judged by the directory it expands in. A `cd`, `$`, backtick or `~` leaves it unresolvable
    (a `$VAR` operand is substituted first by `_rm_operands_all`, from a same-command assignment).
    With no payload cwd only an absolute operand is judged, against the machine scratch root."""
    cwd = _RM_CWD.get()
    if operand.startswith("-") or any(c in operand for c in "$`~"):
        return False
    operand = _msys_drive_operand(operand)
    if not cwd and not os.path.isabs(operand):
        return False
    if any(c in operand for c in "*?[]"):
        head, tail = os.path.split(operand.replace("\\", "/").rstrip("/"))
        if any(c in head for c in "*?[]") or not tail or tail in (".", ".."):
            return False
        operand = (head + "/" if head else "") + "x"
    if _cd_precedes_delete(_RAW_CMD.get()):
        return False
    try:
        from coordinator_core.bash_guards.destructive_rm_support import (
            _resolves_under_machine_scratch_root,
            _resolves_under_repo_scratch,
        )
    except ImportError:
        return False
    full = operand if os.path.isabs(operand) else os.path.join(cwd, operand)
    resolved = os.path.realpath(full)
    if not cwd:
        return _resolves_under_machine_scratch_root(resolved)
    return _resolves_under_repo_scratch(resolved) or _resolves_under_machine_scratch_root(resolved)


def _rm_only_regenerable(cmd: str) -> bool:
    """True when every `rm` in `cmd` is a plain segment whose operands are all regenerable
    build/cache dirs, private temp indexes, targets resolving under `<repo>/scratch/`, or the
    scratch export of a same-command `git checkout-index --prefix`, and no other segment hides an
    `rm` (xargs, a `-c` payload)."""
    return (
        _rm_operands_all(cmd, _operand_is_regenerable)
        or _rm_operands_all(cmd, _operand_is_landing_export)
        or _rm_operands_all(cmd, _operand_is_private_temp_index)
        or _rm_operands_all(cmd, _operand_is_in_repo_scratch, resolve_vars=True)
    )


def _rm_operands_all(cmd: str, operand_ok, resolve_vars: bool = False) -> bool:
    if _exceeds_tokenizable_ceiling(cmd):
        return False
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False
    segments: List[List[str]] = [[]]
    seps: List[str] = [";"]
    for tok in tokens:
        if tok in _RM_SEGMENT_SPLIT or set(tok) <= set(";&|"):
            segments.append([])
            seps.append(tok)
        else:
            segments[-1].append(tok)
    seen_rm = False
    scope: "Dict[str, Optional[str]]" = dict(_RM_VARS.get() or {}) if resolve_vars else {}
    for seg, sep in zip(segments, seps):
        if not seg:
            continue
        if seg[0] != "rm":
            if any(re.search(r"(^|[\s/])rm(\s|$)", t) for t in seg):
                return False
            if resolve_vars:
                _scope_apply_segment(seg, sep, scope)
            continue
        seen_rm = True
        operands = [t for t in seg[1:] if t != "--" and not t.startswith("-")]
        if resolve_vars:
            operands = [_substitute_scope_vars(o, scope) for o in operands]
        if not operands or not all(operand_ok(o) for o in operands):
            return False
    return seen_rm


_VAR_COMMAND_POSITION_KIND = "unresolved $VAR/${VAR}/$(...) in command position"


def _inline_launcher_template() -> str:
    try:
        leaf = settings_home_basename()
    except ValueError:
        leaf = SETTINGS_DIR_NAME
    return '"${COORDINATOR_SETTINGS_HOME:-$HOME/' + leaf + '}/bin/<cli>" <args>'


#: A variable used as a directory in command position (`"$B/coordinator-invoke"`): the hoisted
#: launcher shape, whose whole fix is the inline expansion. A bare `"$X"` names no directory and
#: keeps its route to the EM.
_HOISTED_LAUNCHER_RE = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?/[A-Za-z0-9_.-]+")


def _is_hoisted_launcher(kind: str, cmd: str) -> bool:
    """True for an unresolved-$VAR deny whose variable is a launcher directory."""
    return _VAR_COMMAND_POSITION_KIND in kind and bool(_HOISTED_LAUNCHER_RE.search(cmd or ""))


def _build_reason(
    deny_kind: str, agent_id: str, effective_type: str, cmd_safe: str, cmd: str = ""
) -> str:
    if deny_kind == "ambiguous-identity":
        return (
            "BLOCKED: ambiguous agent identity (canonical-id collision) — failing closed.\n\n"
            f"  Canonical id: {agent_id}\n"
            "  Recorded type: AMBIGUOUS (collision sentinel in dispatched-agents.txt)\n"
            f"  Command:       {cmd_safe}\n\n"
            "Two dispatches sharing the same canonical id arrived with DIFFERENT\n"
            "subagent_types. This guard denies destructive-surface Bash unconditionally\n"
            "for any AMBIGUOUS-resolved identity — surface this to the EM."
        )
    if deny_kind.startswith("indirection: "):
        wrapped = deny_kind[len("indirection: "):]
        return (
            "BLOCKED: this wrapper's payload is opaque to this guard's text\n"
            "classifier, not indirection at large — `bash <script>` / `sh -c '...'`\n"
            "/ `xargs` / `env ... <cmd>` are refused because the guard cannot see\n"
            "what they will run.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Wrapper:  {wrapped}\n"
            f"  Command:  {cmd_safe}\n\n"
            "This guard classifies destructive git/rm/chmod-chown-R operations by\n"
            "literal command text (docs/plans/2026-07-13-subagent-destructive-action-\n"
            "em-lock.md). Wrapping a command through an interpreter/xargs/env\n"
            "indirection hides that text from the guard even when the wrapped\n"
            "command is entirely benign — this is a deliberate over-block, not a\n"
            "false positive to work around.\n\n"
            "Safe forward paths — for the WORK, never for the blocked operation:\n"
            "  - Multi-statement payload (the reason you reached for `-c`/a script)?\n"
            "    Write it to a file under your session scratchpad and invoke it as\n"
            "    `python3 <path>` — a bare python3-file invocation is NOT an\n"
            "    indirection wrapper to this guard (content unexamined, by design,\n"
            "    same as any other file you write and then read yourself).\n"
            "    `bash <path>` / `sh <path>` / `zsh <path>` do NOT work — those are\n"
            "    refused outright, with no equivalent carve-out.\n"
            "    This route exists for benign multi-statement work (batched probes,\n"
            "    a computation too long for one line). Putting the destructive\n"
            "    operation you were just blocked from into that file is the\n"
            "    fight-the-hook evasion named at the bottom of this message, not a\n"
            "    use of this carve-out — the guard cannot see it, which is exactly\n"
            "    why the honesty of not doing it is on you.\n"
            "  - Running a SHELL script instead? Read it and run the command directly\n"
            "    in Bash calls, one at a time — not via `bash <script>` / `sh -c`\n"
            "    indirection.\n"
            "  - Building a command from stdin? Compute the argument list yourself\n"
            "    and run the target command directly instead of piping into xargs.\n"
            "  - Needed the wrapper for a destructive op? Name the op in your report\n"
            "    and run its engine route.\n\n"
            "There is NO subagent-honored override for this guard — evading it via a\n"
            "further layer of indirection is doctrine-forbidden fight-the-hook\n"
            "behavior, not a workaround (coordinator/CLAUDE.md § Self-Improvement Loop)."
        )
    if deny_kind == "git mv (index-mutating rename)":
        corrected = _git_mv_corrected_command(cmd)
        if corrected is not None:
            safe_path_step = (
                f"  - Run it now, with your own paths already substituted in:\n"
                f"      {corrected}\n"
                "    Then name both paths in your report back to the EM."
            )
        else:
            safe_path_step = (
                "  - Move the file with plain `mv A B`, then name both paths in your\n"
                "    report back to the EM."
            )
        return (
            "BLOCKED: `git mv` stages the rename, and staging is EM-only.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "`git mv A B` is `mv A B` plus `git add A B`. Only the second half is\n"
            "withheld from you: on a shared tree, a subagent writing the index is\n"
            "what lets a peer's next bare `git commit` absorb work nobody reviewed.\n\n"
            "Safe forward path — this is the INTENDED route, not a workaround:\n"
            f"{safe_path_step}\n"
            "    Git detects renames by content similarity at commit time, so the\n"
            "    EM's own `git add A B` records the rename identically to `git mv`.\n"
            "    You lose nothing by using `mv`.\n\n"
            "A per-dispatch carve-out for `git mv` was considered and declined\n"
            "2026-07-28 for this reason — a brief cannot grant it, because there is\n"
            "nothing to grant."
        )
    if deny_kind == _REF_ONLY_MERGE_DENY_KIND:
        return (
            "BLOCKED: update-ref moved the checked-out branch to a merge commit without syncing "
            "the shared index and worktree; the other parent's files read as staged deletions "
            "and the next landing reverts them.\n\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Commit the merge through the engine:\n"
            f"    {_REF_ONLY_MERGE_ROUTE}\n"
            "Or run `git read-tree -m -u <old> <merge>` earlier in the same command."
        )
    if deny_kind == _HEAD_MOVE_DENY_KIND:
        return (
            "BLOCKED: this command moves HEAD for every session sharing the tree.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Instead: read a commit with `git show <rev>:<path>` or `git diff <rev>`."
        )
    if deny_kind == _GIT_MERGE_DENY_KIND:
        return (
            "BLOCKED: a subagent may not start a merge in the shared checkout.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Have the engine stage it, then resolve conflicts in the worktree:\n"
            f"    {_MERGE_STAGE_TEMPLATE}"
        )
    if deny_kind == _GIT_CLONE_LOCAL_DENY_KIND:
        return (
            "BLOCKED: a subagent may not clone a local repository (a scratch clone).\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Work in the current directory on the current branch: run the tests there,\n"
            "read one file's baseline with `git show <ref>:<path>`, and preview a merge\n"
            "with `git merge-tree --write-tree`. A merge into the shared tree goes\n"
            "through the engine stage op:\n"
            f"    {_MERGE_STAGE_TEMPLATE}"
        )
    if deny_kind == _MERGE_FILE_DENY_KIND:
        return (
            "BLOCKED: `git merge-file` overwrites its first file argument.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Use `git merge-file -p ...` (or `--stdout`) to write the result to stdout."
        )
    if deny_kind == "git stash apply":
        return (
            "BLOCKED: `git stash apply` — this is a STACK-POSITION\n"
            "operation (it always acts on `stash@{0}` unless you name a different\n"
            "index), so on a shared tree with concurrent sessions it can restore a\n"
            "SIBLING session's stash instead of your own, and a conflicted pop can\n"
            "clobber uncommitted work that landed after you pushed. There is no\n"
            "scoped/pathspec form of apply that would make this safe to allow.\n"
            "`git stash pop` is allowed: it restores a stash and removes it.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "You almost certainly don't need apply at all — the common reason\n"
            "to reach for it is proving a test failure is pre-existing (see executor\n"
            "doctrine § Pre-Existing-Failure Verification), and that recipe no longer\n"
            "uses stash:\n"
            "  - Save your edit:      `cp <path> <path>.your-wip.bak` (plain cp)\n"
            "  - Get the old content: `git show <ref>:<path> > <path>` (`show` is\n"
            "    already on the safe-forward allowlist — no stash needed at all)\n"
            "  - Run the test, then restore: `cp <path>.your-wip.bak <path>`\n"
            "  - Clean up: `rm <path>.your-wip.bak` (bare rm, no -r/-f, unaffected\n"
            "    by this guard)\n"
            "This never touches the stash stack, so there is nothing to pop and\n"
            "nothing that can collide with a sibling session's work.\n\n"
            "Already have a stash entry you need restored (e.g. from before this\n"
            "guard existed)? Read it out instead of popping it: `git show\n"
            "stash@{N}:<path> > <path>` for each path the stash holds (`show`\n"
            "again, not `pop`) — then surface the now-orphaned stash entry to the\n"
            "EM for disposal (drop/clear are also EM-only, for the same reason).\n\n"
            "There is NO subagent-honored override for this guard — the lock keys on\n"
            "resolved caller-context, never on an env var, by design."
        )
    if deny_kind == "git stash drop/clear":
        return (
            "BLOCKED: `git stash drop`/`git stash clear` — permanently discards a\n"
            "stash entry, and on a shared tree you cannot tell whether the entry at\n"
            "that stack position is one you own or a sibling session's un-recovered\n"
            "work; dropping the wrong one is unrecoverable via normal git commands.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Safe forward paths:\n"
            "  - Recovered a stash's content already (via `git show stash@{N}:<path>`)\n"
            "    and just want the now-useless entry gone? Leave it and name the entry in\n"
            "    your report: a stash entry costs nothing, and a sibling session may\n"
            "    still need the one at that position.\n"
            "  - Never needed the stash in the first place? Use the no-stash\n"
            "    pre-existing-failure recipe instead (see the `stash apply`\n"
            "    deny message, or executor doctrine § Pre-Existing-Failure\n"
            "    Verification) so no entry is created to clean up later.\n\n"
            "There is NO subagent-honored override for this guard — the lock keys on\n"
            "resolved caller-context, never on an env var, by design."
        )
    if deny_kind == "git stash (unscoped)":
        return (
            "BLOCKED: unscoped `git stash`/`git stash push` — this sweeps EVERY\n"
            "uncommitted change on the shared tree, including sibling sessions'\n"
            "in-flight work, into a stash owned by this subagent alone.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Safe forward paths:\n"
            "  - Need a clean baseline before editing YOUR OWN files? Scope it:\n"
            "    `git stash push -- <your own touched paths>` (a `--`-delimited\n"
            "    pathspec is required, and must name only files you authored).\n"
            "  - Just need a file's pre-edit content? Skip stash entirely:\n"
            "    `git show HEAD:<path>` into your scratchpad instead.\n"
            "  - Need a full-tree stash? Copy the files you need into your scratchpad\n"
            "    instead; a stash on a shared tree captures sibling sessions' work.\n\n"
            "This is the caller-context lock realizing docs/plans/2026-07-13-subagent-\n"
            "destructive-action-em-lock.md: a subagent cannot reason about the shared\n"
            "branch's blast radius. Confirmed live (2026-07-26): an executor stashed\n"
            "unscoped mid-work, hit a quota limit, and died holding the stash — every\n"
            "other live session's uncommitted work was reverted on disk until the\n"
            "stash was found and popped. It survived only because that stash\n"
            "happened to be narrow.\n\n"
            "There is NO subagent-honored override for this guard — the lock keys on\n"
            "resolved caller-context, never on an env var, by design."
        )
    if deny_kind.startswith("machine-local "):
        return (
            "BLOCKED: machine-local write subcommands are EM-locked (DR-125) -- "
            "they mutate a registry other tooling trusts for path resolution.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Use instead:\n"
            "    machine-local get/has/keys/path/dir\n\n"
            "Need to write a key? Name the key and value in your report; the\n"
            "registry is shared by every session on the box. This is a note at the\n"
            "shell surface, not a capability boundary: an interpreter reaches the\n"
            "registry too, unseen by this guard."
        )
    if deny_kind.startswith(("kill ", "pkill ", "killall ")) or "stop-process" in deny_kind.lower() or (
        deny_kind.startswith("PowerShell ") and "process termination" in deny_kind
    ):
        return (
            "BLOCKED: this process is not provably launched by this agent.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "Use instead: `kill <pid>` / `Stop-Process -Id <pid>` of a PID you launched\n"
            "(numeric; pkill and killall are never allowed). A runaway you cannot prove\n"
            "(e.g. orphaned after a crash): name its PID in your report; the EM runs the kill."
        )
    if deny_kind.startswith(_GIT_RM_DENY_PREFIX):
        return (
            f"BLOCKED: {deny_kind}.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Command:  {cmd_safe}\n\n"
            "Instead: `COORDINATOR_DISPATCH_ROW=<run_id>/<row_id> git rm -q -- <path>`, "
            "where the row declares <path>. Anything else: the EM."
        )
    if deny_kind == _RM_TRACKED_DENY_KIND:
        return (
            f"BLOCKED: {deny_kind}.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Command:  {cmd_safe}\n\n"
            "Instead: `COORDINATOR_DISPATCH_ROW=<run_id>/<row_id> rm -- <path>`, "
            "where the row declares <path>. Untracked files need no marker. Anything else: the EM."
        )
    if deny_kind == _UNRESOLVED_DENY_KIND:
        return (
            f"BLOCKED: {deny_kind}.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Command:  {cmd_safe}\n\n"
            "Instead: run from the payload cwd with a literal repo-relative path."
        )
    if deny_kind == "rm -r/-f (recursive or force)":
        return (
            "BLOCKED: subagents may not run destructive rm operations — EM-locked.\n\n"
            f"  Subagent: {agent_id} ({effective_type})\n"
            f"  Denied:   {deny_kind}\n"
            f"  Command:  {cmd_safe}\n\n"
            "This is the caller-context lock realizing docs/plans/2026-07-13-subagent-\n"
            "destructive-action-em-lock.md: a subagent cannot reason about the shared\n"
            "branch's blast radius.\n\n"
            "`rm -r`/`rm -f` (recursive or force) is denied for subagents unless every\n"
            "target resolves under <repo>/scratch, paths.scratch_root or the OS temp\n"
            "dir (a same-command `T=$(mktemp -d)` variable included). This one did not.\n\n"
            + (_SCRATCH_DELETE_ROUTE_LINE if _rm_operand_under_repo_scratch(cmd) else "")
            + "Safe forward paths:\n"
            "  - Cleaning up your OWN scratchpad? You almost certainly do not need\n"
            "    this command. Unflagged `rm <file>` and `rmdir <dir>` are permitted\n"
            "    and are enough for throwaway files you created. Do NOT escalate\n"
            "    scratch tidiness to the EM: the scratchpad is outside every repo,\n"
            "    nothing reads it after you exit, and an interrupt to buy neatness\n"
            "    there costs the one context this lock exists to protect. Leaving it\n"
            "    is a fine outcome.\n"
            "  - Need history rewrite, a shared-tree revert, or anything else\n"
            "    destructive to a REPO? Surface it to the EM — the main-loop is never\n"
            "    blocked by this guard.\n\n"
            "There is NO subagent-honored override for this guard — the lock keys on\n"
            "resolved caller-context, never on an env var, by design -- but note this\n"
            "is a speed bump at the shell surface, not a capability boundary: a\n"
            "subagent that can run Python can still remove files directly, unseen by\n"
            "this guard. Fix forward, or surface a genuine need to the EM."
        )
    if _VAR_COMMAND_POSITION_KIND in deny_kind:
        return (
            f"BLOCKED: {deny_kind}.\n\n"
            f"  Command:  {cmd_safe}\n\n"
            "Instead: inline the launcher at the call site, "
            f"`{_inline_launcher_template()}`, "
            "no variable holding the path."
        )
    return (
        "BLOCKED: git/rm/chmod -R at the shell surface, not a capability\n"
        "boundary (an interpreter reaches git).\n"
        f"  Denied:   {deny_kind}\n"
        f"  Command:  {cmd_safe}\n\n"
        "Route: the engine op for this change."
        + _commit_route_line(deny_kind)
    )


def _build_record(
    deny_kind: str, agent_id: str, effective_type: str, cmd_safe: str, cmd: str = ""
) -> Any:
    """The deny record for ``deny_kind``: the prose from `_build_reason`, the
    escalation route every subagent deny carries, and for `git mv` the
    rung-B `mv` replacement (a ready command when the operands parse, else an
    adaptable template)."""
    summary = _build_reason(deny_kind, agent_id, effective_type, cmd_safe, cmd)
    if deny_kind == "rm -r/-f (recursive or force)":
        summary += "\n\nInstead of the rm:\n" + _TRASH_ROUTE_LINE.rstrip("\n")
    ready = adapt = None
    if deny_kind == "git mv (index-mutating rename)":
        ready = _git_mv_corrected_command(cmd)
        if ready is None:
            adapt = ("mv <A> <B>", "<A> and <B> to your own source and destination")
    elif deny_kind == _GIT_MERGE_DENY_KIND:
        adapt = (_MERGE_STAGE_TEMPLATE, "<repo-root>, <ref> and <why> to your own repo, branch and reason")
    var_launcher = _is_hoisted_launcher(deny_kind, cmd)
    if var_launcher:
        adapt = (_inline_launcher_template(), "<cli> and <args> to your own launcher and arguments")
    return build_record(
        _GUARD_NAME,
        "deny",
        summary,
        "this command",
        "it",
        ready=ready,
        adapt=adapt,
        escalate=not var_launcher,
    )


# ---------------------------------------------------------------------------
# FAIL-OPEN OBSERVABILITY (2026-07-29 addition, pure addition -- see module
# docstring FAIL-POSTURE section for the three fail-open branches this
# instruments). Root cause: `check()` returning `None` (allow) writes
# nothing anywhere, so a Layer-1-flagged destructive command that then
# fails open at the identity gate leaves zero trace -- confirmed exploitable
# via ordinary, non-adversarial multi-repo dispatch (a subagent's Bash call
# lands in a repo other than the one it was dispatched from, so the
# per-repo back-pointer the SECONDARY leg reads was never written there).
# See coordinator-content-repo state/audits/2026-07-29-destructive-git-guard-inconsistency.md.
#
# This section is OBSERVABILITY ONLY -- it never changes an allow/deny
# verdict. It only ever runs on a command Layer 1 has ALREADY flagged as
# touching a dangerous surface (git/rm/chmod-chown-R/wrapper-indirection),
# preserving the module's cost-gating design intent: an ordinary subagent
# Bash call (ls/grep/python/cat) never reaches this code, and it costs
# nothing extra beyond the log write itself -- no additional
# `resolve_git_root` subprocess spawn is introduced on the EM main-loop
# path (the main-thread allow is not a fail-open and logs nothing).
# ---------------------------------------------------------------------------
_FAIL_OPEN_LOG_RELPATH = ("state", "destructive-guard-fail-open.log")
_NOT_ATTEMPTED = "<not-attempted>"

_FAIL_OPEN_LOG_MAX_BYTES = 5 * 1024 * 1024
_FAIL_OPEN_LOG_MAX_GENERATIONS = 3

_SYNTHETIC_CORPUS_SESSION_PREFIX = "guard-message-corpus-"


def _fail_open_log_path() -> Path:
    """Return the settings-home-rooted fail-open log path.

    Deliberately settings-home-rooted (machine-scoped), NOT
    `<repo_root>/state/...` like the sibling `detached_spawn`
    housekeeping-failures log: a fail-open event here is about THIS
    GUARD's own identity resolution, not about any one target repo --
    `git_root` is frequently `None` on the very branches this logs (the
    no-agent_id-key branch never even attempts to resolve one), and
    subagent traffic routinely spans many repos in one session. A single
    fixed location, independent of which repo the flagged command
    happened to target, is the only shape that can't itself go missing
    because the "wrong" repo lacked a `state/` directory. Kept as a
    SEPARATE log from `detached_spawn`'s `housekeeping-failures.log`
    (not folded into it) -- that log's grammar/verbs (`SPAWN FAILED`/
    `CHILD FAILED`) and its read-then-clear-on-orientation-regen
    lifecycle are specific to detached-CLI spawn bookkeeping; this is a
    security-guard record that should accumulate durably and not be
    silently truncated by an unrelated orientation-cache regen cycle.
    """
    return settings_home() / Path(*_FAIL_OPEN_LOG_RELPATH)


def _rotate_fail_open_log_if_oversized(log_path: Path) -> None:
    try:
        if log_path.stat().st_size < _FAIL_OPEN_LOG_MAX_BYTES:
            return
    except OSError:
        return
    for gen in range(_FAIL_OPEN_LOG_MAX_GENERATIONS, 0, -1):
        if gen == _FAIL_OPEN_LOG_MAX_GENERATIONS:
            oldest = log_path.with_name(f"{log_path.name}.{gen}")
            try:
                oldest.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        src = log_path.with_name(f"{log_path.name}.{gen}")
        dst = log_path.with_name(f"{log_path.name}.{gen + 1}")
        try:
            if src.exists():
                os.replace(src, dst)
        except OSError:
            pass
    try:
        os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    except OSError:
        pass


def _is_synthetic_corpus_session(session_id: str) -> bool:
    """True for a `session_id` minted by this package's own
    `guard_message_corpus` test corpus (see `_SYNTHETIC_CORPUS_SESSION_PREFIX`).
    """
    return session_id.startswith(_SYNTHETIC_CORPUS_SESSION_PREFIX)


def _log_fail_open(
    branch: str,
    payload: Dict[str, Any],
    cmd: str,
    *,
    raw_agent_id: str = "",
    agent_id: str = "",
    git_root: Optional[str] = _NOT_ATTEMPTED,  # type: ignore[assignment]
    agent_type_present: bool = False,
    agent_type: str = "",
    subagent_type_present: bool = False,
    subagent_type: str = "",
) -> None:
    """Best-effort append a fail-open identity-resolution record to the
    settings-home fail-open log (see `_fail_open_log_path`).

    Records the full identity-resolution tuple the audit asked for: raw
    `agent_id` as received (vs. canonicalized), `session_id`, payload
    `cwd`, resolved `git_root` (or the `_NOT_ATTEMPTED` sentinel when this
    branch never tried to resolve one), the PRIMARY (`agent_type`) and
    SECONDARY (`subagent_type`) identity legs -- each distinguishing
    "absent from the payload"/"never computed" from "computed and empty"
    via its own `*_present` flag -- which branch fired, and a
    safely-truncated command.

    A `session_id` matching `_is_synthetic_corpus_session` is dropped before
    any rotation check or write -- this package's own test corpus must never
    pollute the production log it is measured against.

    NEVER raises (PreToolUse-hook contract, matching every sibling
    best-effort writer in this codebase, e.g.
    `coordinator_core.ops.ceremony.detached_spawn._log_spawn_failure`): a
    broken observability path must never become the thing that blocks a
    tool call. Any failure -- settings-home resolution, directory
    creation, rotation (`_rotate_fail_open_log_if_oversized`), the write
    itself -- is swallowed silently.
    """
    try:
        session_id = payload.get("session_id") or ""
        if _is_synthetic_corpus_session(session_id):
            return
        log_path = _fail_open_log_path()
        _rotate_fail_open_log_if_oversized(log_path)
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cwd = payload.get("cwd")
        fields = {
            "branch": branch,
            "raw_agent_id": raw_agent_id if raw_agent_id else "<absent>",
            "agent_id": agent_id if agent_id else "<unresolved>",
            "session_id": session_id if session_id else "<absent>",
            "cwd": cwd if cwd else "<absent>",
            "git_root": git_root if git_root is not None else "<none>",
            "agent_type": agent_type if agent_type_present else "<absent>",
            "subagent_type": subagent_type if subagent_type_present else "<not-computed>",
            "cmd": _sanitize_command(cmd),
        }
        parts = " ".join(f"{k}={v!r}" for k, v in fields.items())
        line = f"[{timestamp}] FAIL-OPEN {parts}\n"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        from coordinator_core.session.claimed_write import append_claimed_line  # noqa: PLC0415 -- deferred: guard hot path

        append_claimed_line(log_path, line.encode("utf-8"))
    except Exception:  # noqa: BLE001 -- observability must never raise into check()
        pass


def _payload_names_a_subagent(payload: Dict[str, Any]) -> bool:
    """True when a payload with no `agent_id` key still carries a non-empty
    `agent_type` or `subagent_type`: such a payload is a subagent and must be
    classified, never treated as the main thread."""
    return bool(payload.get("agent_type") or payload.get("subagent_type"))


def _sanitize_command(cmd: str) -> str:
    cmd_safe = re.sub(r"[\t\r\n\f\v]", " ", cmd)
    cmd_safe = "".join(ch for ch in cmd_safe if ord(ch) >= 0x20)
    if len(cmd_safe) > 200:
        cmd_safe = cmd_safe[:200] + "..."
    if not cmd_safe:
        cmd_safe = "(empty/unparseable)"
    return cmd_safe


# ---------------------------------------------------------------------------
# POWERSHELL-DIALECT DESTRUCTIVE-VERB CLASSIFIER (2026-08-07, this change --
# C4d of docs/plans/2026-08-07-guards-reach-a-verdict-on-powershell-or-stay-
# silent.md; see docs/reference/guard-dialect-coverage.md row 16, "the
# expensive one"). A SEPARATE classifier from the Bash Layer 1/2 machinery
# above -- not a widening of it -- because the ~25 raw-text regexes above are
# anchored on literal Bash-shaped punctuation/quoting and, per the spike
# verdict record (docs/research/spike-verdicts/2026-08-07-powershell-guard-
# detection-and-tokenizer-mechanism.md, "shlex(posix=True) on PowerShell is
# actively wrong"), feeding PowerShell text through this module's `shlex`-
# based tokenizer (`_evaluate_tokenized`/`_tokenize_full_command`) mangles
# Windows paths and can raise outright. This classifier instead tokenizes via
# `_dialect.resolve_segments_for_dialect` (tree-sitter-pwsh), which already
# records SILENT on any parse failure/grammar gap (see `_dialect.py`'s own
# `_powershell_tokens` docstring) -- this module adds no second SILENT path
# for that case, it only adds verb/flag recognition on top of a tokenizer
# that already declines to rule when it cannot.
#
# `rm` IS included in `_PS_REMOVE_VERBS` below, despite C3 finding 1
# (guard-dialect-coverage.md "Scope and method") naming it as an
# already-covered alias collision: that finding's "already covered" claim
# rests on the Bash-leg raw-text `_RM_SURFACE_RE`/`_RM_DENY_RE` pair running
# unconditionally -- true when `tool_name == "Bash"`, but this classifier is
# reached ONLY for `Dialect.POWERSHELL` (a SEPARATE branch off `check()`,
# never falling through to the Bash-leg regexes at all -- see module comment
# above `check()`), so a real `tool_name == "PowerShell"` dispatch carrying
# `rm -Recurse -Force <path>` would otherwise see NEITHER classifier. Adding
# `rm` here is therefore genuinely new coverage for the PowerShell leg, not
# a duplicate of the Bash leg's (unreached, for this dialect) coverage --
# confirmed live via `test_powershell_rm_alias_denies_via_existing_dialect_
# neutral_probe`'s own name update / test comment. `mv`/`cp` are NOT added:
# neither Move-Item nor Copy-Item is in this guard's v1 destructive-surface
# scope (git/rm/chmod-chown-R only, per the module docstring's own Anti-scope
# note), so their PowerShell aliases carry no more coverage obligation here
# than the bare `mv`/`cp` binaries do on the Bash leg. This classifier covers
# the verbs the spike measured returning bare `None`: `Remove-Item`/`ri`/
# `rd`/`del`/`rm` (recursive-or-force delete), `icacls` (permission
# modification, always dangerous), and `Stop-Process` (process termination,
# always dangerous) -- see the dispatching brief's "Required work" list.
#
# FLAG-SHAPE: PowerShell has no clustered short flags (`rm -rf` cannot
# execute there at all -- confirmed live, "A parameter cannot be found that
# matches parameter name 'rf'") and parameter names PREFIX-MATCH, so a
# literal `-rf`/`-Recurse`/`-Force` matcher has zero recall. `_ps_has_flag`
# below matches a PREFIX SET (`-r*`, `-fo*`) case-insensitively, plus the
# legacy cmd.exe-alias slash flags (`/s`, `/f`) `rd`/`del` accept when
# PowerShell resolves them via its own cmd-compatibility shims.
_PS_REMOVE_VERBS = frozenset({"remove-item", "ri", "rd", "del", "erase", "rm"})
_PS_ICACLS_VERBS = frozenset({"icacls"})
_PS_STOP_PROCESS_VERBS = frozenset({"stop-process"})


def _ps_has_flag_prefix(tokens: List[str], dash_prefixes: tuple, slash_exact: frozenset) -> bool:
    for tok in tokens:
        low = tok.lower()
        if low.startswith("-") and any(low.startswith(p) for p in dash_prefixes):
            return True
        if low in slash_exact:
            return True
    return False


def _ps_has_positional_target(tokens: List[str]) -> bool:
    """True if ``tokens`` (the argv slice after a destructive verb) contains
    at least one token that is not itself a flag (`-`/`/`-prefixed) -- i.e. a
    genuine path/target operand appears in the token stream at all.

    Used to distinguish an ordinary direct invocation (`Remove-Item -Force
    <path>`, target present) from the OBJECT-PIPELINE BLIND SPOT (see
    `_evaluate_powershell_destructive`'s own docstring): `Get-ChildItem
    <path> | Remove-Item -Force` carries NO target token in this segment at
    all -- the target lives entirely in PowerShell's object pipeline, which
    no tokenizer can see.
    """
    return any(not (tok.startswith("-") or tok.startswith("/")) for tok in tokens)


def _ps_normalize_verb_token(tok: str) -> str:
    """Normalize a single PowerShell head-position token to the plain verb
    spelling it resolves to at runtime, so `_PS_REMOVE_VERBS`/
    `_PS_ICACLS_VERBS`/`_PS_STOP_PROCESS_VERBS` membership checks aren't
    defeated by quoting (`'Remove-Item'`) or a no-op backtick escape of an
    ordinary character (`` Rem`ove-Item `` -- PowerShell's own escape rule
    only affects the following character, so a backtick before a plain
    letter is simply removed, never a real transformation). Order matters:
    quotes are stripped first (matching `_dialect._strip_ps_quotes`'s own
    "verbatim quoted span" contract), THEN backticks are removed from the
    unquoted result.
    """
    return _strip_ps_quotes(tok).replace("`", "")


def _ps_resolve_head_verb(tokens: List[str]) -> tuple:
    if not tokens:
        return "", []

    if tokens[0] == "(":
        try:
            close = tokens.index(")")
        except ValueError:
            return "", []
        inner = tokens[1:close]
        rest = tokens[close + 1 :]
        if not inner:
            return "", rest
        if inner[0].lower() == "get-command" and len(inner) >= 2:
            verb_tok = inner[1]
        else:
            verb_tok = inner[0]
        return _ps_normalize_verb_token(verb_tok).lower(), rest

    verb_tok = tokens[0]
    return _ps_normalize_verb_token(verb_tok).lower(), tokens[1:]


def _evaluate_legacy_powershell_verbs(text):
    """Parse-failure fallback for the non-git PowerShell verb classifier
    (AC3 / Conventions (a)) -- the twin of `_evaluate_legacy_powershell_git`.

    Found by the slice-B partitioned review and confirmed by execution:
    `Remove-Item -Recurse -Force ./state` DENIES, and the same command with
    `&> out.txt` appended -- a shape `_dialect.py`'s own docstring records as
    confirmed ``has_error=True`` -- tokenized to ``None`` and therefore
    ALLOWED. Widening ``MATCHERS`` to ``COMMAND_TOOL_NAMES`` is what made that
    path reachable for real PowerShell-tool traffic, so the fallback has to
    exist for the widen to be safe.

    Strips here-string bodies and quoted spans via C2's
    `strip_powershell_prose_noise` before scanning, so hazard-documenting
    prose naming ``Remove-Item -Recurse -Force`` does not read as an issued
    command, and reuses this module's own verb/flag predicates rather than
    inventing a second classifier.
    """
    stripped = strip_powershell_prose_noise(text)
    for raw_segment in _PS_LEGACY_SEPARATOR_RE.split(stripped):
        seg = raw_segment.strip()
        if not seg:
            continue
        tokens = [_ps_normalize_verb_token(tok) for tok in seg.split()]
        if not tokens:
            continue
        head, rest = _ps_resolve_head_verb(tokens)
        if not head:
            continue
        if head in _PS_REMOVE_VERBS:
            if _ps_has_flag_prefix(rest, ("-r", "-fo"), frozenset({"/s", "/f"})):
                return "PowerShell remove-item (recursive or force delete)"
        elif head in _PS_ICACLS_VERBS:
            return "PowerShell icacls (permission modification)"
        elif head in _PS_STOP_PROCESS_VERBS:
            if _ps_stop_process_targets_owned_pids(rest):
                continue
            return "PowerShell stop-process (process termination)"
    return None


def _evaluate_powershell_destructive(cmd_norm: str) -> Optional[str]:
    """Return a deny_kind label for the first PowerShell-dialect destructive
    verb found in ``cmd_norm``, or ``None`` if none is found (either
    genuinely clean, or the tokenizer itself declined to rule -- SILENT
    already recorded by `_dialect.resolve_segments_for_dialect` in that
    case, nothing further to do here).

    OBJECT-PIPELINE BLIND SPOT (negative spec, required by the dispatching
    brief): `Get-ChildItem <path> | Remove-Item -Force` (or any `... |
    Remove-Item`/`Stop-Process`/... segment whose target arrives entirely via
    a preceding pipeline stage) carries no path/target token in THIS
    segment's own token stream -- there is nothing here to match, by
    construction, not by a gap in this classifier's flag/verb tables. This is
    NOT fixable by tokenization, verb recognition, or flag-shape matching
    (docs/reference/guard-dialect-coverage.md, "Object-pipeline defeats").
    Rather than return a bare clean (indistinguishable from "inspected and
    cleared") for that shape, this function records SILENT via
    `_verdict.record_silent` and continues scanning -- the command's overall
    verdict may still be a genuine allow (if no other segment denies), but
    the pipeline-fed segment itself is recorded as "declined to rule", never
    "cleared". A test pins this behavior via `_verdict.collecting()`.
    """
    segments = resolve_segments_for_dialect(
        cmd_norm, Dialect.POWERSHELL, guard_name="block_subagent_destructive_action"
    )
    if segments is None:
        return _evaluate_legacy_powershell_verbs(cmd_norm)

    for tokens, pipe_before in segments:
        if not tokens:
            continue
        head, rest = _ps_resolve_head_verb(tokens)
        if not head:
            continue

        if head in _PS_REMOVE_VERBS:
            if not _ps_has_flag_prefix(rest, ("-r", "-fo"), frozenset({"/s", "/f"})):
                continue
            if pipe_before and not _ps_has_positional_target(rest):
                record_silent(
                    "block_subagent_destructive_action",
                    "PowerShell object-pipeline target for %r -- no path token "
                    "in this segment's stream, declined to rule (see "
                    "_evaluate_powershell_destructive docstring, OBJECT-"
                    "PIPELINE BLIND SPOT)" % head,
                )
                continue
            return f"PowerShell {head} (recursive or force delete)"

        if head in _PS_ICACLS_VERBS:
            return f"PowerShell {head} (permission modification)"

        if head in _PS_STOP_PROCESS_VERBS:
            if pipe_before or not _ps_stop_process_targets_owned_pids(rest):
                return f"PowerShell {head} (process termination)"

    return None


# ---------------------------------------------------------------------------
# POWERSHELL GIT-DESTRUCTIVE PARITY PORT (2026-08-19, C3 of docs/plans/
# 2026-08-19-the-held-guard-cohort-becomes-dialect-safe.md). Prior to this
# change, `_evaluate_powershell_destructive` above covered only
# `_PS_REMOVE_VERBS`/`_PS_ICACLS_VERBS`/`_PS_STOP_PROCESS_VERBS` -- the Bash
# leg's git deny ladder (`_evaluate_git_segment_anchored`, hard reset, force
# push, checkout/switch discarding worktree state, branch -D, clean -fdx,
# unscoped stash, filter-branch/filter-repo, worktree/remote/reflog mutation,
# pull/merge not --ff-only, config not --get, etc. -- the full enumerated
# ladder at lines ~1735-1948) sits on a `shlex`-tokenized path PowerShell
# text never reaches (`check()` routes `Dialect.POWERSHELL` to
# `_check_powershell`, never through the Bash-leg `_evaluate_git_surface`
# call at the bottom of `check()`), so a real `tool_name == "PowerShell"`
# dispatch carrying `git push --force` / `git reset --hard` / `git clean
# -fdx` / ... saw NEITHER classifier and allowed silently.
#
# THIS IS A PORT, NOT A REIMPLEMENTATION: `git` is an external executable on
# both dialects -- PowerShell passes its own argv through to `git.exe`
# UNINTERPRETED (no cmdlet-style parameter-name prefix-matching applies to
# an external command's own flags, unlike `_PS_REMOVE_VERBS`'s cmdlet-prefix
# concern above), so git's subcommand/flag GRAMMAR is byte-identical
# regardless of which shell invoked it. The existing anchored deny ladder
# (`_evaluate_git_segment_anchored`) and its subcommand resolver
# (`_real_git_subcommand`, itself already dialect-agnostic -- it operates on
# a `List[str]`, never on shell-shaped text) are therefore REUSED VERBATIM
# here, not duplicated: this function's only job is to get from
# tree-sitter-pwsh's token stream to the same `(seg_text, subcmd,
# remaining)` shape the Bash leg already builds via `shlex`, then hand off
# to the identical classifier -- true byte-for-byte parity, not a
# lookalike second implementation that could drift.
#
# MATCHERS IS NOT WIDENED HERE (AC12, deliberately deferred to a later
# chunk in the same plan): this function is reachable ONLY via
# `_check_powershell`, itself reachable only when `dialect_from_tool_name`
# already resolved `Dialect.POWERSHELL` -- i.e. only when `MATCHERS`
# already admits the calling tool name for SOME other reason. This chunk
# makes the guard correct once reached; it does not change reachability.
# ---------------------------------------------------------------------------


_PS_LEGACY_SEPARATOR_RE = re.compile(r"[;\n]|&&|\|\||\|")

#: trap: `strip_powershell_prose_noise` deletes every quoted span, so a quoted `-C` operand vanishes
#: and `-C` swallows the subcommand as its value; this substitutes a placeholder first.
_PS_GIT_QUOTED_REPO_ARG_RE = re.compile(r"""(?<![\w-])(-C)(\s+)(?:"[^"\r\n]*"|'[^'\r\n]*')""")


def _evaluate_legacy_powershell_git(text) -> Optional[str]:
    stripped = strip_powershell_prose_noise(
        _PS_GIT_QUOTED_REPO_ARG_RE.sub(r"\1\2_repo_", text)
    )
    for raw_segment in _PS_LEGACY_SEPARATOR_RE.split(stripped):
        seg = raw_segment.strip()
        if not seg:
            continue
        tokens = [_ps_normalize_verb_token(tok) for tok in seg.split()]
        if not tokens:
            continue
        if _normalize_executable_basename(tokens[0]) != "git":
            continue
        subcmd, ambiguous, remaining = _real_git_subcommand(tokens[1:])
        if ambiguous:
            return (
                "git (unrecognized global option -- ambiguous resolution, "
                "denied per _real_git_subcommand's never-guess contract)"
            )
        verdict = _evaluate_git_segment_anchored(" ".join(tokens), subcmd, remaining)
        if verdict is not None:
            return verdict
    return None


def _evaluate_powershell_git_destructive(cmd_norm: str) -> Optional[str]:
    """Return a deny_kind label for the first destructive git invocation
    found in ``cmd_norm``, tokenized via the PowerShell dialect resolver,
    or ``None`` if none is found (clean, or the tokenizer declined to rule
    -- SILENT already recorded by `resolve_segments_for_dialect` in that
    case).

    Per-segment: each token is quote/backtick-stripped
    (`_ps_normalize_verb_token`, the SAME normalization
    `_evaluate_powershell_destructive` already applies to its own head
    token -- PowerShell's tokenizer emits a quoted leaf's source span
    VERBATIM, unlike `shlex`) before the segment's head token is checked
    against `git`/`git.exe`/... via `_normalize_executable_basename` (the
    same basename normalizer the Bash leg uses, already case/suffix
    tolerant). A non-git segment is skipped, not denied -- this function
    only classifies segments that actually invoke git, exactly like the
    Bash leg's own `_GIT_SURFACE_RE` gate.

    A resolved git invocation is handed to `_real_git_subcommand` (already
    dialect-agnostic -- see module comment above) to resolve the real
    subcommand past git's own global options, then to
    `_evaluate_git_segment_anchored` -- the IDENTICAL function the Bash leg
    calls -- against a space-joined reconstruction of the cleaned tokens
    (used only for that function's own flag-regex text searches, e.g.
    `_HARD_FLAG_RE`/`_PUSH_FORCE_RE`; exact-token checks like
    `"--ff-only" in remaining` are unaffected by reconstruction since they
    compare against the already-tokenized ``remaining`` list, not the
    joined text).

    An AMBIGUOUS unrecognized-global-option resolution (`_real_git_
    subcommand`'s own load-bearing "never guess, never allow" contract)
    denies outright here rather than falling back to a legacy free-text
    classifier: the Bash leg's `_evaluate_git_segment_legacy` fallback is a
    Bash-shaped free-text scanner with no PowerShell-dialect counterpart in
    this chunk's scope, and the Bash leg's own posture for this case is
    "ambiguity never resolves to allow" -- denying preserves that posture
    without inventing a second legacy classifier this chunk was not asked
    to build.
    """
    segments = resolve_segments_for_dialect(
        cmd_norm, Dialect.POWERSHELL, guard_name="block_subagent_destructive_action"
    )
    if segments is None:
        return _evaluate_legacy_powershell_git(cmd_norm)

    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        clean = [_ps_normalize_verb_token(tok) for tok in tokens]
        if _normalize_executable_basename(clean[0]) != "git":
            continue
        subcmd, ambiguous, remaining = _real_git_subcommand(clean[1:])
        if ambiguous:
            return (
                "git (unrecognized global option -- ambiguous resolution, "
                "denied per _real_git_subcommand's never-guess contract)"
            )
        seg_text = " ".join(clean)
        verdict = _evaluate_git_segment_anchored(seg_text, subcmd, remaining)
        if verdict is not None:
            return verdict

    return None


def _record_agent_launch(payload: Dict[str, Any], cmd: str) -> None:
    """Ledger the command of every subagent payload (raw `agent_id`) before any
    surface gate can exit; never raises."""
    raw_agent_id = payload.get("agent_id")
    if not raw_agent_id or _READ_AS_BASH.get():
        return
    try:
        from coordinator_core.bash_guards.agent_process_ownership import record_agent_command

        record_agent_command(payload.get("session_id") or "", raw_agent_id, cmd)
    except Exception:
        return


def _check_powershell(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """PowerShell-dialect leg of `check()` -- identity resolution mirrors the
    Bash leg's DUAL OR-resolver (module docstring "IDENTITY AXIS") exactly,
    reusing the same helpers. SURFACE classification is split across two
    functions: `_evaluate_powershell_git_destructive` (git deny ladder,
    ported at parity from the Bash leg's `_evaluate_git_segment_anchored`
    -- see that function's own module comment) and
    `_evaluate_powershell_destructive` (the non-git
    Remove-Item/icacls/Stop-Process verb classifier). Kept as a fully
    separate function (not interleaved into the Bash body) so the Bash
    leg's own AC4 behavior-preservation requirement carries zero risk from
    this addition.
    """
    cmd = _extract_command(payload)
    if not cmd:
        return None
    cmd_norm = cmd.replace("\r", "")

    _record_agent_launch(payload, cmd)
    ctx_token = _AGENT_CTX.set((payload.get("agent_id") or "", payload.get("session_id") or ""))
    try:
        deny_kind = _evaluate_powershell_git_destructive(cmd_norm)
        if deny_kind is None:
            deny_kind = _evaluate_powershell_destructive(cmd_norm)
    finally:
        _AGENT_CTX.reset(ctx_token)
    if deny_kind is None:
        return None

    # The main thread is out of scope: an allow, not a fail-open, so it writes nothing. TRAP: a
    # record here fires on every EM git command; per-call appends to the multi-MB settings-home log
    # serialised guard workers on Defender's rescan of it (2-4s, 2026-11-19 canary).
    if "agent_id" not in payload and not _payload_names_a_subagent(payload):
        return None

    git_root = resolve_git_root(payload.get("cwd"))
    raw_agent_id = payload.get("agent_id") or ""
    session_id = payload.get("session_id") or ""
    agent_id = _resolve_subagent_identity(raw_agent_id, session_id) if raw_agent_id else ""
    agent_type = payload.get("agent_type") or ""
    subagent_type = ""
    subagent_type_computed = False
    if agent_id and git_root:
        subagent_type = _read_backpointer_subagent_type(git_root, agent_id)
        subagent_type_computed = True

    effective_type = agent_type or subagent_type or ""
    if subagent_type == "AMBIGUOUS":
        effective_type = "AMBIGUOUS"

    kind_unresolved = not effective_type
    if kind_unresolved:
        branch = (
            "kind-unresolved-unparseable-agent-id"
            if not agent_id
            else "kind-unresolved-empty-effective-type"
        )
        _log_fail_open(
            branch,
            payload,
            cmd,
            raw_agent_id=raw_agent_id,
            agent_id=agent_id,
            git_root=git_root,
            agent_type_present="agent_type" in payload,
            agent_type=agent_type,
            subagent_type_present=subagent_type_computed,
            subagent_type=subagent_type,
        )

    if effective_type == "AMBIGUOUS":
        deny_kind = "ambiguous-identity"

    cmd_safe = _sanitize_command(cmd)
    final_verdict = _build_record(
        deny_kind, agent_id or raw_agent_id, effective_type, cmd_safe, cmd
    )
    if kind_unresolved:
        emit_kind_resolution_failure_signal(
            "block_subagent_destructive_action", agent_id, git_root, final_verdict
        )
    return final_verdict


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cmd = _extract_command(payload) or ""
    flat = cmd.replace("\r", "")
    token = _SCRATCH_CTX.set(_scratch_ctx_for(flat, payload.get("cwd")))
    cwd = payload.get("cwd")
    sp_token = _SP_CTX.set(
        (str(Path(cwd).resolve()), payload.get("session_id") or "", bool(_SP_REPOINT_RE.search(flat)))
        if cwd and re.search(r"\bgit\b", flat)
        else None
    )
    memo_token = _SP_MEMO.set({})
    commit_agent_token = _SCOPED_COMMIT_OK.set(
        (payload.get("agent_type") or payload.get("subagent_type") or "") != "coordinator:executor"
    )
    raw_token = _RAW_CMD.set(flat)
    rm_cwd_token = _RM_CWD.set(cwd if isinstance(cwd, str) and cwd else None)
    unrec_token = _UNRECOGNIZED_VERBS.set([])
    decl_token = _DECL_CTX.set(
        {"cmd": flat, "cwd": cwd, "session_id": payload.get("session_id") or "", "license": {}}
        if _DECLARED_DELETE_CHANNEL_LIVE
        and cwd
        and "COORDINATOR_DISPATCH_ROW=" in flat
        and dialect_from_tool_name(payload.get("tool_name") or "") is Dialect.BASH
        else None
    )
    try:
        return _check_unscoped(payload)
    finally:
        _DECL_CTX.reset(decl_token)
        _UNRECOGNIZED_VERBS.reset(unrec_token)
        _RM_CWD.reset(rm_cwd_token)
        _RAW_CMD.reset(raw_token)
        _SCOPED_COMMIT_OK.reset(commit_agent_token)
        _SP_MEMO.reset(memo_token)
        _SP_CTX.reset(sp_token)
        _SCRATCH_CTX.reset(token)


#: `$x = ...` and `$x=@(...)` at a statement start, which Bash reads as a variable in command position.
_PS_ASSIGN_HEAD_RE = re.compile(r"(^|[;\n&|{(])(\s*)\$([A-Za-z_]\w*)\s*=\s*@?(?=[^=\s])")
_READ_AS_BASH: "contextvars.ContextVar[bool]" = contextvars.ContextVar("_READ_AS_BASH", default=False)


def _check_read_as_bash(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Bash leg's deny for text already read as PowerShell, when the host did not say which shell runs it
    (`shell_unnamed`). A PowerShell assignment counts as a Bash one, and a variable in command position, which is
    ordinary PowerShell, denies nothing here. Advisories are dropped."""
    command = _PS_ASSIGN_HEAD_RE.sub(r"\1\2\3=", _extract_command(payload) or "")
    token = _READ_AS_BASH.set(True)
    try:
        record = _check_unscoped({**payload, "tool_name": "Bash", "tool_input": {"command": command}})
    finally:
        _READ_AS_BASH.reset(token)
    return record if getattr(record, "verdict_kind", None) == "deny" else None


def _check_unscoped(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tool_name = payload.get("tool_name") or ""
    dialect = dialect_from_tool_name(tool_name)
    if dialect is None:
        return None
    if dialect is Dialect.POWERSHELL:
        record = _check_powershell(payload)
        return record if record is not None or not payload.get("shell_unnamed") else _check_read_as_bash(payload)

    cmd = _extract_command(payload)
    if not cmd:
        return None

    cmd_norm = cmd.replace("\r", "")

    _record_agent_launch(payload, cmd)

    cmd_norm = _strip_heredoc_bodies(cmd_norm)

    # 2026-07-28 fix (SPACED-WINDOWS-PATH ARGV0 HOLE, see the module comment
    # above `_WINDOWS_ARGV0_HEAD_PATH_RE`): quote-and-normalize an UNQUOTED
    # Windows argv0-head path that contains an embedded-space component
    # (`C:\Program Files\Git\bin\git.exe`) BEFORE the no-space-only pass
    # below, so the whole path lands as one `shlex` token instead of
    # splitting on the space.
    cmd_norm = _normalize_windows_argv0_head_path_with_spaces(cmd_norm)

    cmd_norm = _normalize_windows_wrapper_argv0(cmd_norm)

    if _ref_only_merge_verdict(cmd_norm, payload.get("cwd")) is not None:
        return _build_record(_REF_ONLY_MERGE_DENY_KIND, "", "", _sanitize_command(cmd), cmd)

    is_git_surface = bool(_GIT_SURFACE_RE.search(cmd_norm))
    is_rm_surface = bool(_RM_SURFACE_RE.search(cmd_norm))
    is_chmod_chown_r_surface = False
    if _chmod_chown_is_recursive(cmd_norm):
        is_chmod_chown_r_surface = True
    # 2026-07-21 addition (see module docstring "INDIRECTION-WRAPPER
    # HARDENING"): a fourth Layer-1 probe, cheap and boundary-anchored like
    # the three above, so identity resolution also gates on wrapper shapes
    # that hide a destructive verb from the literal-token probes.
    is_wrapper_surface = bool(_WRAPPER_PROBE_RE.search(cmd_norm))

    # v2 SURFACE PROBES (module comment "DESTRUCTIVE-ACTION GUARD v2"): raw-
    # text Layer-1 gates, same cheap boundary-anchored style as the v1
    # probes above -- classification is Layer-2, in the deny-evaluation
    # block below.
    is_docker_surface = bool(_DOCKER_SURFACE_RE.search(cmd_norm))
    is_kill_surface = bool(_KILL_SURFACE_RE.search(cmd_norm))
    is_dbclient_surface = bool(_DBCLIENT_SURFACE_RE.search(cmd_norm))

    tok_surfaces = _evaluate_tokenized(cmd_norm)
    is_git_surface = is_git_surface or tok_surfaces.is_git
    is_rm_surface = is_rm_surface or tok_surfaces.is_rm
    is_chmod_chown_r_surface = is_chmod_chown_r_surface or tok_surfaces.is_chmod_chown_r
    is_wrapper_surface = is_wrapper_surface or tok_surfaces.is_wrapper
    # MACHINE-LOCAL REGISTRY WRITE DENY (see module comment above
    # `_MACHINE_LOCAL_WRITE_SUBCOMMANDS`) -- tokenized-only surface, no raw-
    # text pre-probe: `_evaluate_tokenized` already runs unconditionally
    # above, so a separate cheap regex would gate nothing further here.
    is_machine_local_surface = tok_surfaces.is_machine_local

    if not (
        is_git_surface
        or is_rm_surface
        or is_chmod_chown_r_surface
        or is_wrapper_surface
        or is_machine_local_surface
        or is_docker_surface
        or is_kill_surface
        or is_dbclient_surface
    ):
        return None

    # The main thread is out of scope: an allow, not a fail-open, so it writes nothing. TRAP: a
    # record here fires on every EM git command; per-call appends to the multi-MB settings-home log
    # serialised guard workers on Defender's rescan of it (2-4s, 2026-11-19 canary).
    if "agent_id" not in payload and not _payload_names_a_subagent(payload):
        return None

    # ------------------------------------------------------------------
    # IDENTITY AXIS -- DUAL OR-resolver via the shared engine helper.
    # ------------------------------------------------------------------
    git_root = resolve_git_root(payload.get("cwd"))
    raw_agent_id = payload.get("agent_id") or ""
    session_id = payload.get("session_id") or ""
    agent_id = _resolve_subagent_identity(raw_agent_id, session_id) if raw_agent_id else ""
    agent_type = payload.get("agent_type") or ""
    subagent_type = ""
    subagent_type_computed = False
    if agent_id and git_root:
        subagent_type = _read_backpointer_subagent_type(git_root, agent_id)
        subagent_type_computed = True

    # Empty AGENT_ID (raw_agent_id present but unparseable to either accepted
    # id shape) no longer fail-open-allows (fixed 2026-07-30): raw_agent_id
    # presence already established this IS a subagent above -- an id that
    # fails to canonicalize is a second lookup-miss on the SAME "what kind"
    # question, not a fresh answer to "is this a subagent". It no longer
    # short-circuits to allow here; the PRIMARY (`agent_type`) leg may still
    # resolve a kind below even when canonicalization failed, so whether
    # this is actually a kind-resolution failure is decided once, after
    # `effective_type` is computed, not here.
    effective_type = agent_type or subagent_type or ""
    # AMBIGUOUS on the SECONDARY leg overrides a populated PRIMARY leg
    # unconditionally (guards against a stale/spoofed PRIMARY masking a
    # real collision).
    if subagent_type == "AMBIGUOUS":
        effective_type = "AMBIGUOUS"

    # No resolved type via EITHER resolver -- same fix: this is still a known
    # subagent (raw_agent_id present), just one whose KIND we could not
    # determine (empty git_root, or a missing/unreadable/malformed
    # backpointer chain). Falls through into LAYER 2's default-deny rather
    # than returning allow; Layer 2's classification does not depend on
    # `effective_type` except for the AMBIGUOUS override above, which cannot
    # fire here since `subagent_type` was never computed without a resolved
    # `agent_id` + `git_root`.
    kind_unresolved = not effective_type
    if kind_unresolved:
        branch = (
            "kind-unresolved-unparseable-agent-id"
            if not agent_id
            else "kind-unresolved-empty-effective-type"
        )
        _log_fail_open(
            branch,
            payload,
            cmd,
            raw_agent_id=raw_agent_id,
            agent_id=agent_id,
            git_root=git_root,
            agent_type_present="agent_type" in payload,
            agent_type=agent_type,
            subagent_type_present=subagent_type_computed,
            subagent_type=subagent_type,
        )
        # The signal itself is emitted below, at EITHER of this function's
        # two reachable exits (Layer 2 can still allow OR deny on an
        # unresolved kind -- its classification does not gate on
        # effective_type except the AMBIGUOUS override above), with the
        # exact verdict this call is about to return.

    deny = False
    deny_kind = ""

    if effective_type == "AMBIGUOUS":
        deny = True
        deny_kind = "ambiguous-identity"
    else:
        if is_git_surface:
            verdict = _evaluate_git_surface(cmd_norm)
            if verdict is not None:
                deny = True
                deny_kind = verdict

        if not deny and tok_surfaces.is_git and tok_surfaces.deny_kind:
            deny = True
            deny_kind = tok_surfaces.deny_kind

        if not deny and is_rm_surface:
            if _rm_deny_in_command_position(cmd_norm) and not _rm_only_regenerable(cmd_norm):
                deny = True
                deny_kind = "rm -r/-f (recursive or force)"

        if not deny and tok_surfaces.is_rm and tok_surfaces.deny_kind:
            deny = True
            deny_kind = tok_surfaces.deny_kind

        if not deny and _DECLARED_DELETE_CHANNEL_LIVE and tok_surfaces.rm_segments:
            rm_verdict = _rm_tracked_verdict(tok_surfaces.rm_segments, payload.get("cwd"))
            if rm_verdict is not None:
                deny = True
                deny_kind = rm_verdict

        if not deny and is_chmod_chown_r_surface:
            deny = True
            deny_kind = "chmod/chown -R (recursive)"

        if not deny and is_wrapper_surface:
            wrapper_verdict = _evaluate_wrapper_indirection(cmd_norm)
            if wrapper_verdict is not None:
                deny = True
                deny_kind = f"indirection: {wrapper_verdict}"

        if not deny and tok_surfaces.is_wrapper and tok_surfaces.deny_kind:
            deny = True
            deny_kind = f"indirection: {tok_surfaces.deny_kind}"

        if not deny and tok_surfaces.is_machine_local and tok_surfaces.deny_kind:
            deny = True
            deny_kind = tok_surfaces.deny_kind

        if not deny and is_docker_surface:
            verdict = _evaluate_docker_surface(cmd_norm)
            if verdict is not None:
                deny = True
                deny_kind = verdict

        if not deny and is_kill_surface:
            verdict = _evaluate_kill_surface(cmd_norm, raw_agent_id, session_id)
            if verdict is not None:
                deny = True
                deny_kind = verdict

        if not deny and is_dbclient_surface:
            verdict = _evaluate_dbclient_surface(cmd_norm)
            if verdict is not None:
                deny = True
                deny_kind = verdict

    if not deny:
        if kind_unresolved:
            emit_kind_resolution_failure_signal(
                "block_subagent_destructive_action", agent_id, git_root, None
            )
        unrecognized = _UNRECOGNIZED_VERBS.get()
        if unrecognized:
            return build_record(
                _GUARD_NAME,
                "advisory",
                "unrecognized git verb(s) allowed: " + ", ".join(unrecognized),
                "it to the EM if the verb loses uncommitted work",
                "the git command",
            )
        return None

    if _READ_AS_BASH.get() and _VAR_COMMAND_POSITION_KIND in deny_kind:
        return None

    cmd_safe = _sanitize_command(cmd)

    # RESHAPE (2026-08-06, docs/plans/2026-08-06-apply-guard-class-census.md
    # C18d): the destructive core (a git/rm/chmod-chown-R/machine-local
    # match this guard actually SAW, directly or resolved via a `-c`/`eval`
    # recursion -- see `_is_opaque_indirection`) stays a hard deny,
    # unchanged. An OPAQUE indirection-wrapper shape -- the guard never saw
    # the payload at all -- no longer denies outright; it advises instead.
    # `GuardEntry` registration (band CONFINEMENT_DENY, fail_closed=True) is
    # UNCHANGED -- this branch returns an allow+additionalContext envelope
    # from the same registered `check()`, the same shape
    # `block_dev_repo_sentinel_removal`'s prior single-function design used
    # (see `dispatch.py`'s own comment on that guard, cited verbatim in this
    # module's dispatching brief) before that guard was split into two
    # registrations -- here it stays one, per the brief's explicit
    # instruction not to touch this guard's `dispatch.py` entry.
    if deny_kind.startswith("indirection: "):
        wrapper_shape = deny_kind[len("indirection: "):]
        if _is_opaque_indirection(wrapper_shape):
            var_launcher = _is_hoisted_launcher(wrapper_shape, cmd)
            advisory_verdict = build_record(
                _GUARD_NAME,
                "advisory",
                _indirection_advisory_summary(wrapper_shape),
                "it to the EM if genuinely destructive",
                "the wrapped command",
                adapt=(
                    (_inline_launcher_template(), "<cli> and <args> to your own launcher and arguments")
                    if var_launcher
                    else None
                ),
                escalate=not var_launcher,
            )
            if kind_unresolved:
                emit_kind_resolution_failure_signal(
                    "block_subagent_destructive_action",
                    agent_id,
                    git_root,
                    advisory_verdict,
                )
            return advisory_verdict

    final_verdict = _build_record(
        deny_kind, agent_id or raw_agent_id, effective_type, cmd_safe, cmd
    )
    if kind_unresolved:
        emit_kind_resolution_failure_signal(
            "block_subagent_destructive_action", agent_id, git_root, final_verdict
        )
    return final_verdict
