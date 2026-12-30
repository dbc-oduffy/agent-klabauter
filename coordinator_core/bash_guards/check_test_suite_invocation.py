"""coordinator_core.bash_guards.check_test_suite_invocation -- PreToolUse(Bash)
hard-deny guard for **test-breadth invocation authority** (DoE's DR-088, layers
2, 3, 5 and 6 of the six-layer test-breadth ladder).

Ordered deny legs over one shared classifier -- test-run verdict, identity, THEN authority,
THEN resource; a caller with no standing to run a suite at all is told so
before it is ever told to wait for the machine. The resource rung has two
halves, because the ladder's two tiers have two different bounds: ONE
suite-shaped run at a time machine-wide (leg 3), and K scoped runs at a time
machine-wide (leg 0.5):

  0. VERDICT leg (PM ruling, run warp-2026-11-22-97b2e0-1-subagent-test-run-
     block, ledger R1 and R7; fail-CLOSED on identity and scope, fail-OPEN on
     an unreadable reading, DR-402) -- every command whose segment runs pytest
     calls ``_test_run_admission.test_run_verdict``, the one verdict the
     heavy-admission guard shares. A SUBAGENT other than ``coordinator:test-
     runner`` (or the executor's file-scoped row gate) is refused every pytest
     shape, a single node id included; those two are admitted for named test
     files or node ids, with no directory, bare run, or ``-n`` workers, and a
     target outside the session's touch record is an advisory. Every
     caller, the EM included, is refused while the box is below its RAM floor
     or held by another session. The verdict runs first for a subagent's
     non-suite-shaped command (a suite-shaped one is refused by the identity
     leg below with its own diagnosis) and for the EM before the grant leg,
     where only the ceiling applies. A deny returns through ``_deny``.

  0.1. PRECISION leg (layer 3, R9, fail-OPEN without a cwd) -- reached only by
     an admitted test-runner or a non-pytest runner: a NON-suite-shaped (Tier
     T) command issued by a SUBAGENT is denied when it names a DIRECTORY
     positional. For a caller with no agent_id (the top-level EM) a pytest
     directory strictly under a testpaths root is Tier T while the tracked
     test files (``test_*.py`` / ``*_test.py``) under all such directories in
     the invocation sum to at most ``_DIR_TEST_FILE_THRESHOLD`` (50); above
     that, or when the count cannot be computed, it is suite-shaped and needs
     a live Tier-U grant and with-suite-mutex. The count is one in-process
     read of ``.git/index`` (zero git spawns, ``_tracked_test_file_count``). A
     testpaths root, ``.`` or an ancestor is broad before any count; an EM
     directory outside the roots, an EM glob, and every JS/node-runner
     directory stay suite-shaped. Runs only when the command is NOT
     suite-shaped, so it never restates a deny the identity leg below owns.
     DoE refused a breadth/test-count term (R8, 2026-07-28) -- a rule the
     classifier cannot evaluate without collecting is not a rule.

  0.5. TIER-T CONCURRENCY leg (the resource half of Tier T, fail-OPEN on
     infra) -- a scoped command from a SUBAGENT that leg 0 has admitted (the
     test-runner on touched files) is ALLOWED with an ``updatedInput``
     rewrite routing it through ``with-tier-t-slot``, the wrapper that takes
     one slot of the machine-wide K-slot semaphore in
     ``coordinator_core.testing.tier_t_slots`` and BLOCKS until one is free. K
     is per-machine, derived fresh from the same ``derive_worker_cap()``
     formula that bounds xdist workers. A CHAINED command degrades to an
     advisory rather than a rewrite (BX-12's single-segment rule -- never
     substitute a chain this guard did not parse).

     This leg itself never denies: it is a resource control, and who may run
     is leg 0's answer. A guard cannot say "wait" -- but it can hand back a
     command that waits. Between leg 0's authority bound, this leg's
     concurrency bound and the mutex leg (3) for suite-shaped commands, a
     scoped run has both bounds.

     The incident, stated correctly because the obvious reading is wrong: on
     2026-09-20 a ``/bug-blitz`` over an 876-record backlog took the box to a
     15-minute load average of 17.83. It was NOT concurrent suites -- the mutex
     worked, killing the one suite-shaped run at its 2700s ceiling with 33
     processes live. The damage came from the TRIAGE leg, which had not yet
     reached its executors, issuing hundreds of scoped runs. Every one was
     individually cheap (0.18s, ~72MB measured) and every one was correctly
     allowed. The cost was the PRODUCT, and no artifact in the chain could see
     a product: the ceremony's evidence bar ("``already-fixed`` needs the
     failing case run against HEAD") is right, this guard's carve-out is right,
     and composed over 876 records they multiply into a spawn count neither can
     observe.

     The EM's file- and node-id-scoped runs are not rewritten, matching this
     leg's subagent-only scope: a single session cannot fan out, so they are
     already serial. The EM's directory runs are judged by leg 0.1's threshold above.

  1. IDENTITY leg (layer 3, fail-CLOSED) -- a *suite-shaped* test command
     issued by a SUBAGENT is denied. Tier T (a path/node-id-scoped invocation)
     stays ungated by this leg for the EM; for a subagent leg 0 already
     answered it, so only the test-runner on touched files reaches here as
     Tier T. Tier F/U (the repo's configured fast/full command, or any
     unscoped runner invocation) is reserved for the top-level EM. The incident this
     exists for: a fan-out wave in which every dispatched agent runs the
     whole suite concurrently -- 10+ minutes each, N of them, degrading the
     machine. Runs FIRST: a subagent is denied on identity alone, regardless
     of grant or mutex state.

  2. GRANT leg (layer 5, fail-CLOSED on authorization / fail-OPEN on infra) --
     a Tier-U OR Tier-F command (unscoped, the repo's configured
     ``full_test_cmd``, OR the repo's configured ``fast_test_cmd``, matched by
     segment-set containment -- see ``_matches_configured_cmd``) issued by the
     top-level EM is denied unless that EM's session holds a live Tier-U
     authorization grant (``coordinator_core.session.grant.
     check_tier_u_grant`` -- the same grant record covers both tiers; there is
     no separate Tier-F grant). PM-ruled 2026-08-04 (``the tree changes
     often... I want EMs to need to ask me for permission to run test suites,
     because they hammer the machine``): Tier F is no longer exempt from this
     leg -- the ask IS the escape hatch, and no Tier-F equivalent of the R6
     declaration exit (below) is to be added. Runs only on the
     non-subagent path (the identity leg above already denies every subagent
     Tier-U/F command outright) and only once the command has already been
     established as suite-shaped, since tiering re-resolves the repo's
     configured commands. A live grant is either the implicit one a DoE
     ceremony writes at ceremony open, or an explicit PM grant written via
     ``tier-u-grant-cli grant pm``. ``/workday-complete``,
     ``/workweek-complete`` and ``/merging-to-main`` each write the implicit
     one. This is an AUTHORITY control -- who may ask -- distinct from the
     mutex below, which is a RESOURCE control -- how many may run at once;
     see ``grant.py``'s module docstring for the same distinction from the
     writer/reader side.

     No-implicit-grant ceremonies (Review: coordinator:code-reviewer --
     restoring content the `_GRANT_DETAIL_POINTER` cut silently dropped
     rather than relocated): ``/bug-blitz``, ``/bug-sweep``,
     ``/mise-en-place``, and ``/finishing-a-development-branch`` do NOT
     carry an implicit Tier-U grant; an ungranted Tier U run there gets the
     advisory, never a PM-routed remedy.

     Ownership split, and why this file cannot close a grant-writer gap on
     its own if one reopens: the WRITER lives in coordinator-content-repo's tree --
     ``coordinator/commands/<ceremony>.md`` OR
     ``coordinator/skills/<ceremony>/SKILL.md``, and both shapes are in live
     use, which is precisely what an earlier verification missed by grepping
     only the skills tree -- while the claim that a writer exists lives
     here. The two sides can silently diverge again (this list was wrong in
     both directions on 2026-08-07, within one day), so do not restate which
     ceremonies write the implicit grant here without re-verifying against
     DoE's tree first.

     Negative spec -- the override is NOT a substitute for the explicit
     grant. A session that meets this deny with no live grant may find
     ``COORDINATOR_OVERRIDE_TEST_SUITE_INVOCATION=1`` the cheapest way out;
     it is not the honest path -- ``tier-u-grant-cli grant pm`` is -- and the
     override disables the identity and mutex legs along with this one. An
     authority control whose honest path looks harder than its bypass trains
     users onto the bypass; the answer is always the explicit grant, never
     the env var.

     A grant is session-scoped and liveness-gated: one PM ask covers THIS
     session for its lifetime, but a grant left behind by a dead session
     never authorizes a different (even resumed) session. Both facts above
     are exactly what an agent gets wrong by default, which is why they are
     written down here rather than only in `_deny_reason_grant`'s deny text.

  2.5. WRAPPER leg (fail-CLOSED) -- once a Tier-U OR Tier-F command has
     cleared the grant leg above, it is denied unless it is actually routed
     through ``with-suite-mutex`` (``coordinator/bin/with-suite-mutex`` --
     see ``_command_wrapped_in_suite_mutex``), the wrapper that takes the
     mutex leg's lock for real. Closes the gap where a granted EM ran the
     bare command and held nothing, so two granted sessions still overlapped
     -- the mutex leg below only refuses a SECOND concurrent run; nothing
     previously required the FIRST one to actually take the lock. The deny
     names the wrapped form of the caller's own command. Runs strictly after
     the grant leg (an ungranted command is never told to wrap what it is
     not authorized to run) and strictly before the mutex leg (a wrapped
     command still waits its turn if another run already holds the lock).
     A cloud-box basis (``suite_authority.cloud_box_basis``) discharges the
     grant leg only; the wrapper and mutex legs still bind a cloud EM. A
     Exception: a command whose every suite-shaped segment is a
     ``with-suite-mutex`` carrying ``--reuse-fresh`` as a flag skips the
     grant, wrapper and mutex legs entirely (``_command_is_reuse_fresh_wrapped``);
     the wrapper's own miss path enforces the tier-U gate and refuses while held.
     A subagent invoking ``validate-fast-and-packageability`` or
     ``workday-complete-step1-validate`` is denied on identity.

  3. MUTEX leg (layer 6, fail-OPEN) -- a suite-shaped command is denied while
     ANOTHER suite run holds the command's own resource -- its worktree, or the
     legacy machine-wide lock (``coordinator_core.testing.suite_admission.holder_for``,
     falling back to ``suite_mutex.holder()``) -- including for the
     top-level EM. One suite run at a time per worktree. This is not
     politeness: concurrent runs against a shared tree produce *fake*
     assertion failures (mid-edit reads against constants HEAD already defines
     correctly) and can abort a pytest process outright when one session holds
     a native-store write lock. Runs LAST, after the grant leg: a session with
     no grant is told to get one, not told to wait for a mutex it was never
     entitled to take.

**Caller identity is keyed on ``payload["agent_id"]`` PRESENCE, never on a
resolved ``subagent_type``.** This is load-bearing and must not be
"improved" into a type-keyed check. Workflow-phase agents carry ``agent_id``
but have NO ``dispatched-agents.txt`` back-pointer, so
``_read_backpointer_subagent_type()`` returns empty for every one of them
(646 Workflow agent ids traced, zero present in any ``dispatched-agents.txt``;
516 of them do have ``.coordinator-local/coordinator-sessions/.agents/<id>/touched.txt``,
which is written only from a non-empty top-level ``agent_id``). A type-keyed
guard would silently exempt every Workflow agent -- precisely the fan-out
shape causing the incident. It would look correct, pass review, and do
nothing.

Negative spec -- what this guard deliberately does NOT do:
  - It does NOT raw-substring-match ``agent_id`` against the stdin JSON. A
    nested ``tool_response.agent_id`` would false-positive on main-loop calls;
    only the TOP-LEVEL dict key is read.
  - It does NOT admit a subagent's FILE- or NODE-ID-scoped pytest on the
    strength of its scope. ``pytest path/test_x.py`` and ``pytest
    path/test_x.py::test_case`` are refused to every subagent except
    ``coordinator:test-runner`` (and the executor's file-scoped row gate),
    which is admitted for named test files or node ids, serial; a target
    outside the session's touch record is an advisory, never a deny (PM
    ruling, run warp-2026-11-22-97b2e0-1-subagent-test-run-block, ledger R1
    and R7; ``_test_run_admission._scope_verdict``). The EM's scoped runs stay
    allowed, subject to the ceiling. Admitted runs still route through
    ``with-tier-t-slot`` (leg 0.5): deleting it reopens the 2026-09-20
    incident. The exemption reads ``agent_type`` and fails closed: an absent
    type is not the test-runner, so a Workflow agent is refused.
    ``-k``/``--lf`` alongside a positional that names a ``testpaths`` root
    (``pytest tests/ -k expr`` where ``testpaths = ["tests"]``) is NOT Tier
    T -- see the 2026-08-14 classifier correction below.
  - It does NOT intersect a directory argument against the caller's touched
    set. The cheaper rule -- "the named directory must contain >=1 file this
    agent touched" -- passes ``pytest tests/workstate_store/`` for an agent
    that touched one file in it, so it does not close leg 0's case at all:
    containing a touched file is not the same claim as being scoped to
    touched files. The touched set is read ONLY to phrase the deny's
    better-alternative line.
  - It does NOT fall back to the session-level ``touched.txt`` when the
    agent-keyed one is absent or unresolvable. That set belongs to the EM and
    to other agents; borrowing it to phrase "the tests you touched" would
    launder exactly the relevance leg 0 asserts.
  - It does NOT treat a path argument that IS (or is an ancestor of) a
    configured ``testpaths`` root as a scope. ``pytest coordinator_core/`` is
    the entire ~9k-test suite in this repo and equals the configured
    ``fast_test_cmd``/``full_test_cmd`` -- a scoped-*looking* command that is
    the whole suite is the named failure mode this classifier is designed
    against.
  - It does NOT own the Tier-U authorization grant's schema or registry
    manifest entry (DR-088 layer 5) -- DoE owns
    ``coordinator/schemas/tier-u-grant.schema.json`` and its manifest row.
    This module OWNS the guard leg that reads it (the grant leg above) and
    the writer/reader it calls into (``coordinator_core.session.grant``),
    because the liveness primitive that leg needs
    (``coordinator_core.session.liveness``) lives in this repo, not DoE's.

This module also exposes a payload-shape-free public classification API
(``classify_command`` / ``classify_text`` / ``SuiteMatch``) for DR-088 layer
2 -- DoE's ``PreToolUse(Agent|Workflow)`` dispatch-brief-prose guard, which
lives in their tree and calls back into this one classifier rather than
forking a second copy that would silently drift. The private core above
(``_classify_tokens``, ``_read_testpaths``, ``_configured_test_cmds``, etc.)
is the SAME implementation both ``check()`` and the public API run through --
there is exactly one classifier in this module.

Negative spec for the public API -- what it deliberately does NOT do:
  - It does NOT accept a ``PreToolUse`` payload dict, ``tool_name``, or
    ``agent_id``. Caller identity and the hard-deny/allow decision are
    ``check()``'s job; the public API only classifies.
  - It does NOT consult the suite mutex (``testing.suite_mutex``) or emit a
    hook deny envelope. It returns data, never a permission decision.
  - It does NOT self-apply the ``position`` label as an allow/deny policy.
    ``position`` is advisory metadata describing where a match sits
    (fenced code, inline code, negated/quoted, imperative instruction, or
    undeterminable) -- agent-klabauter classifies, the CALLING guard decides what a
    given position means for its own allow/deny policy. A brief that quotes
    the whole deny-list under a "delete this from the agent" instruction
    must still classify every match; the caller, not this module, decides
    that a negated/fenced match should be treated differently from an
    imperative one.
  - It does NOT short-circuit on the first match the way ``check()`` does --
    ``classify_command``/``classify_text`` return every match found.
  - It does NOT classify a bare-line runner-name mention as a command
    unless the line carries a command-intent signal (an execution verb, or
    the runner sitting at the line's own head) -- see
    ``_bare_line_is_command_shaped``. A dispatch brief that mentions
    "pytest" narratively ("... is in pytest `testpaths` and", "a pytest
    oracle", "a re-runnable pytest node id") is prose about a tool, not an
    instruction to run one, and is never emitted as a match.
  - It does NOT read, import, or branch on a repo's
    ``fast_tier_unscoped_reason`` declaration (DR-088 R7, standing
    prohibition, ratified 2026-07-25 --
    cross-repo/inbox/2026-07-25-coordinator-content-repo-em-dr088-marker-scope-ruling.md).
    This classifier answers "what shape is this command";
    whether a repo has declared its fast tier legitimately unscoped is an
    AUTHORITY question -- "is this caller authorized to run that shape
    here" -- answered only by ``coordinator_core.session.tier_u_gate.
    enforce_tier_u_gate``, never here. A classifier that returned Tier F
    because a repo declared an exemption would reinstate the exact
    provenance-classification laundering the R7 fast-leg fix (see the
    ``cfg_tier == "fast_test_cmd"`` branch below) was written to remove, in
    a new costume.

This module also exposes ``classify_text_precision`` / ``classify_command_
precision`` / ``PrecisionMatch`` -- DR-088 R9's public counterpart to the
suite-shape API above. ``classify_text``/``classify_command`` report only
SUITE-shaped commands; a dispatch brief that says "run pytest over
tests/acquisition/" is *scoped* by that classifier's own definition, so it
reports nothing there, even though it is precisely the shape R9's precision
leg (leg 0, above) refuses once the dispatched agent actually tries to run
it. The precision API closes that gap for DoE's layer-2 hook, which needs to
warn the dispatching EM at authoring time rather than let the agent
discover the refusal later.

Negative spec for the precision API -- what it deliberately does NOT do:
  - It does NOT widen R9's pytest-family scope. A match is reported only
    for a ``pytest``/``py.test`` or ``python[3] -m pytest`` invocation --
    the same restriction ``_pytest_directory_args`` already enforces (see
    the ``_PYTEST_HEADS`` comment above), and for the same reason: "this
    token is a directory on disk" is a pytest-specific claim, not one this
    module makes for ``cargo test <filter>``, ``go test <package>``, or any
    other runner.
  - It does NOT restate a ``classify_text``/``classify_command`` match. A
    command that is already suite-shaped is that pair's business; the
    precision API only ever reports a command those two report NOTHING for.
  - It does NOT fail closed without a ``cwd``. Directory-vs-filter-string
    detection needs a disk existence check exactly as
    ``_pytest_directory_args`` does, so an absent ``cwd`` returns ``[]``,
    mirroring that function's and R9's own fail-open discipline -- never a
    manufactured match on shape alone.
  - It does NOT self-apply ``position`` as a filter. Same discipline as
    ``SuiteMatch.position``: this module classifies, the calling hook
    decides what a fenced/negated/descriptive mention means for its own
    policy.
  - It does NOT return a permission decision, a hook envelope, or a mutex
    consult -- data only, same as ``classify_command``/``classify_text``.

This module also exposes ``classify_runner_footprint`` -- a third shape-only
public API, for the caller that needs to tell the two very different
commands ``classify_command`` reports NOTHING for apart: one that invokes no
test runner at all (or invokes one with a positively-parsed scope) versus an
opaque wrapper that could be running the whole suite. Its sole consumer is
``coordinator_core.session.tier_u_gate``'s unclassifiable branch, whose
fail-closed default would otherwise have to refuse both groups alike. Same
negative-spec discipline as the two APIs above -- data, not a decision, and
no knowledge of any repo declaration; see the function's own docstring.

Classifier correction, 2026-07-30 -- package-script arg forwarding:
``_classify_package_manager`` handed args forwarded past a package-script's
``--`` separator to ``_classify_js_runner`` as if the package manager
guaranteed delivery of them to the underlying runner. It does not --
Example-cockpit-repo-em measured pnpm v11 running the WHOLE suite (642-643
files / 8,346-8,359 tests) for BOTH a 9-file-scoped and a 1-file-scoped
``pnpm run test --`` invocation, because pnpm drops the forwarded args for
this script shape rather than passing them to ``vitest``. A dispatched
subagent ran the full suite four times through the guard, unblocked. Fixed
by classifying every package-script shape (``npm test``/``t``/``run
test``/``run-script test``, and the ``pnpm``/``yarn`` equivalents) as
unscoped regardless of trailing args; ``bun test`` keeps routing through
``_classify_js_runner`` because it invokes bun's own built-in runner with
no forwarding layer to lose args across. This is NOT a new DR-088 ruling
(no "R10") -- DR-088's Tier-T definition is unchanged, only agent-klabauter's scope
DERIVATION for this one shape changed. Same class as R9 (a run that NAMES
narrow scope but COVERS wide scope), in its arg-forwarding variant. Spec
backlink: cross-repo/inbox/2026-07-30-example-cockpit-repo-em-tier-u-guard-
bypassed-by-pnpm-arg-forwarding.md

Classifier correction, 2026-08-03 -- tox/nox spelling gap (both legs):
neither ``tox`` nor ``nox`` was in ``_RUNNER_PREFILTER_RE`` at all, so a bare
``tox`` or ``nox`` invocation -- which by design walks EVERY configured
environment/session and therefore the whole test surface -- skipped this
guard entirely: no classification, no subagent identity deny (leg 1), no
Tier-U grant check (leg 2). See ``_classify_tox_nox`` for the full rationale
and why no scoped branch is offered for ``-e``/``-s``/``--`` posargs.
Reconstructed from a relayed finding (relay:
cross-repo/inbox/2026-08-03-coordinator-content-repo-em-klabauter-rows-move-to-you-pm-
ruled.md's sibling chain; original ``2026-08-01-example-retrieval-repo-em-test-suite-
approval-gate-bypass.md`` not present in this tree) -- the relay named which
rung each finding hit (Layer 3 identity leg; the Tier-F/U grant-check leg)
without stating the shapes, which this fix supplies.

Classifier correction, 2026-08-03 -- R9 unexpanded-glob routearound:
``_pytest_directory_args`` decided "this positional names a directory" via a
literal ``os.path.isdir`` check, so an unexpanded glob positional (``pytest
coordinator_core/*/tests``) was never a directory ON DISK and slipped past
leg 0 even though the shell expands it to the exact breadth R9 exists to
refuse. Reported by example-retrieval-repo, relayed via
cross-repo/inbox/2026-08-03-coordinator-content-repo-em-two-rulings-plan-orphan-population-
and-dr088-antiscope.md (Finding 2; the relay's "spelling-keyed" framing is
imprecise -- the gap is isdir-keyed, not spelling-keyed). Fixed by expanding
any positional containing glob metacharacters with ``glob.iglob(...,
recursive=True)`` and refusing it if any expansion is a directory; see
``_pytest_directory_args``'s own docstring for the files-only and
zero-match posture calls this fix pins.

Classifier correction, 2026-08-14 -- selection-flag laundering of a
testpaths-root positional: ``_classify_pytest`` read ``_walk_pytest_args``'s
flag-derived ``scoped`` bit (True for ``-k`` and for
``_PYTEST_SCOPING_FLAGS``) and short-circuited on it BEFORE checking whether
any positional was a real scope, so ``pytest tests/ -k "<expr>"`` in a repo
with ``testpaths = ["tests"]`` classified as Tier T -- allowed for
everyone, no identity leg, no Tier-U/F grant leg, no with-suite-mutex
wrapper leg, no mutex leg -- even though pytest still COLLECTS the entire
configured suite to deselect it; ``-k`` filters SELECTION, never
COLLECTION. Confirmed live via example-retrieval-repo-em, which saturated a contested
machine running this shape with nothing firing. Fixed by making a
NON-EMPTY positional list govern outright: suite-shaped unless at least one
positional is a real scope, regardless of the flag-derived bit. An EMPTY
positional list (bare ``pytest -k expr``, bare ``pytest --lf``) is
unaffected -- see ``_classify_pytest``'s own docstring for the full rule and
for why this does not collide with DR-088 R8 (evaluated statically against
configured ``testpaths``, zero collection required). Same class as the
2026-07-30 pnpm and 2026-08-03 R9 corrections above (a run that NAMES narrow
scope but COVERS wide scope), in its selection-flag variant -- NOT a new
DR-088 ruling ("R10"); DR-088's Tier-T definition is unchanged, only
Agent-klabauter's scope DERIVATION for this shape changed. Spec backlink:
cross-repo/inbox/2026-08-14-example-retrieval-repo-em-em-level-expensive-command-guard-
question.md

Spec backlink: cross-repo/inbox/2026-07-23-claude-central-em-test-suite-invocation-guards.md
Spec backlink (public API): cross-repo/inbox/2026-07-23-claude-central-em-dr088-grant-spec-and-layer2-seam.md § Ask 1
Spec backlink (grant leg): cross-repo/inbox/2026-07-23-claude-central-em-dr088-ceremonies-write-grants-wire-the-deny.md
Spec backlink (R5-R7 amendment): cross-repo/inbox/2026-07-25-coordinator-content-repo-em-dr088-marker-scope-ruling.md
Spec backlink (R9 precision public API): cross-repo/inbox/2026-07-28-example-market-data-repo-em-dispatched-agent-scoped-test-breadth.md (coordinator-content-repo repo)
Governing decision: DoE docs/decisions/DR-088-test-breadth-ladder-tiered-invocation-authority.md
Anti-evasion language adapted from DoE coordinator/agents/coverage-auditor.md:227.
"""

from __future__ import annotations

import configparser
import contextlib
import contextvars
import dataclasses
import glob
import io
import itertools
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Tuple

from coordinator_core.bash_guards._helpers import operator_override_note, resolve_git_root
from coordinator_core.bash_guards._test_run_admission import REMEDY_FORMS, printed_remedy  # noqa: F401  invariant: re-export; test_the_guard_re_exports_the_table pins it
from coordinator_core.bash_guards._rewrite_support import (
    _advisory_record,
    _allow_rewrite_record,
)
from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling as _exceeds_tokenizable_ceiling,
    tokenize_full_command as _tokenize_full_command,
    segments_from_tokens_simple as _segments_from_tokens_simple,
)
from coordinator_core.bash_guards._literal_bindings import (
    bind_literal_iterations,
    bind_literal_operands,
)
from coordinator_core.bash_guards._dialect import (
    Dialect as _Dialect,
    dialect_from_tool_name as _dialect_from_tool_name,
    resolve_segments_for_dialect as _resolve_segments_for_dialect,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.bash_guards.block_subagent_destructive_action import (
    _strip_heredoc_bodies as _strip_heredoc_bodies_raw,
)
from coordinator_core import request_cwd


def _strip_heredoc_bodies(cmd: str) -> str:
    """Heredoc-body strip that leaves a ``<<<`` here-string (no body) alone."""
    if "<<<" not in cmd:
        return _strip_heredoc_bodies_raw(cmd)
    return _strip_heredoc_bodies_raw(cmd.replace("<<<", "\x00")).replace("\x00", "<<<")

CLASS = "hard-deny"
#: Widened (DR-088 ladder layers 3/5/6 PowerShell-bypass fix) from the
#: former ``["Bash"]`` literal to the package's shared command-tool-name
#: universe: this guard's three legs (identity, grant, mutex) were keyed on
#: the literal string ``"Bash"`` at three independent sites, so a suite
#: command issued through the harness's ``PowerShell`` tool sailed through
#: unclassified on a PowerShell-primary fleet. A direct reference to
#: ``COMMAND_TOOL_NAMES`` (C2 declaration-form conversion) -- never a copy
#: or re-wrap -- rather than a second hardcoded ``["Bash", "PowerShell"]``
#: (or ``list(...)``/``tuple(...)``) copy that could drift from it, or that
#: would break identity (``is``) with the shared constant.
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 45

_OVERRIDE_ENV_VAR = "COORDINATOR_OVERRIDE_TEST_SUITE_INVOCATION"

#: Cheap prefilter -- if none of these tokens appear anywhere in the command
#: AND the dynamic per-repo leg (``_dynamic_prefilter_hit``, below) also
#: misses, no runner this classifier knows about can be present, so the whole
#: guard (including the config-file reads and the resolver load) is skipped.
#:
#: Formerly a KNOWN LIMITATION here (removed 2026-08-10): a repo whose
#: configured test command invokes NONE of these static runner names (a
#: bespoke ``bin/run-the-suite``) matched nothing, so every leg of this guard
#: -- identity, grant, mutex -- was skipped for that whole repo, for EM and
#: dispatched subagent alike, until someone hand-added the missing token
#: (``run_tier_tests`` was one such hand-patch, now removed -- see
#: ``_dynamic_prefilter_hit``). That limitation is CLOSED, not merely
#: narrowed: ``check()`` now falls through to the dynamic leg -- which reads
#: the repo's OWN configured ``fast_test_cmd``/``full_test_cmd`` head tokens
#: (from ``coordinator.local.md`` and the ``COORDINATOR_{FAST,FULL}_TEST_CMD``
#: env vars, the same two sources ``resolve_validation_cmd`` resolves from) --
#: whenever this static regex misses, so a repo's bespoke runner is gated
#: automatically the day it is configured, with no per-repo token hand-patch
#: required. The verdict on a widened-through command still comes from
#: ``_matches_configured_cmd`` against that repo's own resolved tier strings,
#: never from a new hardcoded runner branch -- the dynamic leg only decides
#: whether to keep evaluating, exactly as this static regex already did.
#:
#: ``invoke-pester`` is matched case-insensitively (via the inline ``(?i:...)``
#: group, scoped to that one alternative only) because PowerShell cmdlet
#: names are case-insensitive by language design and are conventionally
#: written mixed-case (``Invoke-Pester``) unlike every other runner in this
#: set, which are lowercase-only shell command names by Unix convention.
_RUNNER_PREFILTER_RE = re.compile(
    r"\b(pytest|py\.test|unittest|nose2|npm|pnpm|yarn|bun|npx|jest|vitest|"
    r"mocha|jasmine|ava|cargo|nextest|go|make|tox|nox|node|"
    r"(?i:invoke-pester))\b"
)


_CHEAP_ROOT_WALK_MAX_DEPTH = 64

#: An EM's directory positionals under a testpaths root stay Tier T while their
#: summed tracked test files number at most this; above it the run is suite-shaped.
_DIR_TEST_FILE_THRESHOLD = 50

#: Command-prefix words that wrap the real runner without changing what it is.
#: Widened (2026-07-29, cross-guard fix -- code-reviewer Finding 3): `setsid`,
#: `strace`, `doas`, `busybox` were unrecognized, same gap the sibling
#: destructive-action/worktree/sentinel/commit guards fixed for their own
#: copies of this enumerated allowlist. Defined here (rather than near its
#: other use sites further below) because ``_DYNAMIC_PREFILTER_TOKEN_STOPWORDS``
#: composes it and must itself be defined before ``_tokens_from_cmd_value``'s
#: first use, below -- a prior forward reference here let a partial/reloaded
#: import of this module reach that use site before the name existed
#: (``NameError: _DYNAMIC_PREFILTER_TOKEN_STOPWORDS``); moving definition
#: order fixes the class of bug outright rather than relying on a
#: same-process, no-partial-import assumption holding forever.
_WRAPPER_WORDS = frozenset({
    "sudo", "command", "time", "exec", "nice", "nohup", "env", "ionice",
    "stdbuf", "npx", "bunx", "pnpx", "setsid", "strace", "doas", "busybox",
})

#: BX-13 (2026-07-29, confirmed live via the real dispatcher): a
#: `sh -c '<payload>'` (or `bash -c`/`zsh -c`/etc.) invocation was never
#: unwrapped -- the quoted `-c` argument tokenizes as ONE shlex word, so
#: `_base(tokens[i])` resolved to the shell interpreter itself, never the
#: real test-runner token inside it, and a subagent's `sh -c "pytest"`
#: sailed through unclassified while the wrapped command still ran the
#: whole suite for real. Same wrapper class this module's sibling guards
#: (`block_subagent_commit.py`'s `_C_FLAG_SHELL_INTERPRETERS`,
#: `dispatch_checks.py`'s `_SHELL_C_WRAPPER_INTERPRETERS`) already unwrap.
_SHELL_C_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

#: Interpreter/wrapper basenames that must never surface as a dynamic
#: prefilter token on their own -- ``python3 bin/run-fast-tests.py``'s
#: distinguishing token is ``run-fast-tests.py``, not ``python3``: crediting
#: the bare interpreter name would widen the dynamic leg open for almost
#: every Python invocation in a repo that happens to configure a Python-run
#: test script, which defeats the point of a PREFILTER (it is still SAFE --
#: over-widening only means "do more classification work", never a wrong
#: deny -- but it is not cheap). Reuses ``_WRAPPER_WORDS``/
#: ``_SHELL_C_INTERPRETERS`` (already-enumerated shell/wrapper names) plus
#: the python spellings, which neither set carries.
_DYNAMIC_PREFILTER_TOKEN_STOPWORDS = (
    _WRAPPER_WORDS | _SHELL_C_INTERPRETERS | frozenset({"python", "python3", "python2", "py"})
)


def _cheap_repo_root(cwd: Optional[str]) -> Optional[str]:
    """Find the nearest ancestor of ``cwd`` containing a ``.git`` entry, via
    ``os.path.exists`` only -- NEVER a ``git rev-parse`` subprocess spawn.

    This is deliberately a DIFFERENT (cheaper, less authoritative) resolver
    than ``resolve_git_root`` (which shells out to git and is what the rest
    of this guard uses once a command is already known to be worth
    classifying). The dynamic prefilter leg below runs on EVERY Bash/
    PowerShell call whose command misses the static regex -- i.e. on most
    calls this guard ever sees -- so it must not add a subprocess spawn to
    that population; see the module docstring's "hot path stays cheap"
    constraint. A stat-bounded walk-up is the cheap substitute: it is
    slightly less correct in exotic layouts (a ``.git`` FILE for a worktree
    still satisfies ``os.path.exists``, which is fine; a repo root reached
    via a symlinked ancestor might resolve to a different absolute path than
    ``git rev-parse`` would report, which is also fine here because this
    leg's ONLY job is to find ``coordinator.local.md`` -- a wrong-by-symlink
    root just means the dynamic leg misses and this call falls back to the
    static-regex-only behavior it already had, never a false deny).

    Returns ``None`` when ``cwd`` is falsy, unresolvable, or no ``.git`` is
    found within ``_CHEAP_ROOT_WALK_MAX_DEPTH`` levels.
    """
    if not cwd:
        return None
    try:
        current = os.path.abspath(cwd)
    except (OSError, ValueError):
        return None
    for _ in range(_CHEAP_ROOT_WALK_MAX_DEPTH):
        try:
            if os.path.exists(os.path.join(current, ".git")):
                return current
        except OSError:
            return None
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return None


_LOCAL_MD_CMD_LINE_RE = re.compile(
    r'^(?:fast_test_cmd|full_test_cmd)\s*:\s*(.+?)\s*$', re.MULTILINE
)


def _tokens_from_cmd_value(raw: str) -> List[str]:
    """Extract candidate PREFILTER tokens (lowercased basenames) from one
    configured command VALUE string (``coordinator.local.md``'s flat
    frontmatter value, or an env var's raw value) -- e.g. ``'"python3 bin/
    run-fast-tests.py"'`` -> ``["run-fast-tests.py"]``. Interpreter/wrapper
    basenames are dropped (``_DYNAMIC_PREFILTER_TOKEN_STOPWORDS``); a flag
    token (leading ``-``) is dropped too, since a bare flag is never what
    distinguishes one repo's bespoke runner from another's. Never raises --
    an unparseable ``raw`` degrades to a whitespace split, matching this
    module's other shlex-with-fallback call sites (``_tokens``).

    Past ``exceeds_tokenizable_ceiling`` the same whitespace fallback runs,
    matching ``_tokens``. That claim of parity was previously prose only:
    this site called ``shlex.split`` unguarded while ``_tokens`` bounded it,
    which the ``no_unguarded_direct_shlex_site`` lint flagged. It is reachable
    with unbounded input -- ``_env_head_tokens`` passes ``COORDINATOR_{FAST,
    FULL}_TEST_CMD`` straight here with no length bound (the
    ``coordinator.local.md`` leg is already capped by its own 8 KB read) --
    so the ceiling is the DoS bound it is everywhere else in this module, not
    a formality. Same never-raises contract either way."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if _exceeds_tokenizable_ceiling(value):
        parts = value.split()
    else:
        try:
            parts = shlex.split(value, posix=True)
        except ValueError:
            parts = value.split()
    out: List[str] = []
    for part in parts:
        if not part or part.startswith("-"):
            continue
        base = _base(part).lower()
        if base and base not in _DYNAMIC_PREFILTER_TOKEN_STOPWORDS:
            out.append(base)
    return out


def _local_md_head_tokens(repo_root: str) -> frozenset:
    """Dynamic prefilter tokens sourced from ``<repo_root>/coordinator.local.
    md``'s ``fast_test_cmd``/``full_test_cmd`` frontmatter values.

    Deliberately does NOT invoke ``_configured_test_cmds`` (the real
    resolver -- a ``coordinator_core.resolve_validation_cmd`` import and
    call) or a TOML/YAML parser. This leg's only
    job is to decide whether the STATIC regex missing a runner name should
    reopen the gate; it needs candidate tokens, not a correctly-resolved
    command, and reads at most ~8 KB of one file with one regex pass to get
    them -- already the "stat plus a small read" cost floor a persistent
    per-repo cache file (mtime/size-keyed, as sketched in the dispatching
    brief) would also have to pay just to VALIDATE its cache is still fresh,
    before it could even return a cached value. Caching the OUTPUT of a
    computation that costs exactly what checking the cache's validity costs
    saves nothing and adds its own invalidation surface (a second file to
    keep in sync, a corrupt-cache read path, a cross-process write race on a
    machine running 50-70+ concurrent sessions against the same repo) for no
    measurable benefit -- rejected in favor of this direct read.

    Returns ``frozenset()`` (never raises) when the file is absent, unreadable,
    or carries neither key -- degrading this leg to "no dynamic match" only,
    never widening a deny into an unexpected allow.
    """
    path = os.path.join(repo_root, "coordinator.local.md")
    try:
        if not os.path.isfile(path):
            return frozenset()
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(8192)
    except OSError:
        return frozenset()

    frontmatter = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            frontmatter = text[:end]

    tokens: List[str] = []
    for match in _LOCAL_MD_CMD_LINE_RE.finditer(frontmatter):
        tokens.extend(_tokens_from_cmd_value(match.group(1)))
    return frozenset(tokens)


def _env_head_tokens() -> frozenset:
    """Dynamic prefilter tokens sourced directly from the
    ``COORDINATOR_FAST_TEST_CMD``/``COORDINATOR_FULL_TEST_CMD`` env vars --
    ``resolve_validation_cmd``'s Step 1 for both tiers. Reading these costs
    nothing (no file I/O, no repo-root resolution), so unlike the
    ``coordinator.local.md`` leg this always runs, independent of ``cwd``."""
    tokens: List[str] = []
    for var in ("COORDINATOR_FAST_TEST_CMD", "COORDINATOR_FULL_TEST_CMD"):
        raw = os.environ.get(var)
        if raw:
            tokens.extend(_tokens_from_cmd_value(raw))
    return frozenset(tokens)


def _dynamic_prefilter_hit(cmd: str, cwd: Optional[str]) -> bool:
    """The dynamic counterpart to ``_RUNNER_PREFILTER_RE.search`` -- does
    ``cmd`` contain a token drawn from THIS repo's own configured
    ``fast_test_cmd``/``full_test_cmd`` (env var or ``coordinator.local.md``)?

    Called ONLY when the static regex already missed (see ``check()``), so
    this pays its own cost (a bounded stat-walk plus, at most, one small file
    read) exclusively on the population the static regex does not already
    resolve for free -- never doubling cost on a command the static path
    already recognized as suite-shaped.

    A hit here means only "keep evaluating" -- same contract as the static
    regex. The actual verdict is still ``_matches_configured_cmd`` (or the
    generic per-runner classifiers) against the repo's REAL resolved tier
    strings; this function never denies or allows on its own.
    """
    tokens = _env_head_tokens()
    repo_root = _cheap_repo_root(cwd)
    if repo_root:
        tokens = tokens | _local_md_head_tokens(repo_root)
    if not tokens:
        return False
    lowered = cmd.lower()
    return any(tok in lowered for tok in tokens)

#: BX-14 fix (2026-07-29, confirmed live via the real dispatcher): `nice`,
#: `ionice`, and `stdbuf` all took their OWN argument(s) (`-n 10`, `-c2`,
#: `-oL`) which were never consumed here -- only `timeout`'s duration
#: operand had special handling (see `_strip_command_prefix` below). A
#: subagent ran `ionice -c2 pytest` / `stdbuf -oL pytest` and the runner was
#: never recognized at all, so Tier T enforcement silently never applied.
#: Same flag-set `dispatch_checks.py`'s `_BYPASS_WRAPPER_ARG_FLAGS` uses for
#: the identical gap in `check_no_verify` (no-cross-module-coupling
#: convention -- own copy here).
_WRAPPER_ARG_FLAGS = {
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}

_NICE_BARE_NUMERIC_RE = re.compile(r"^-\d+$")

_RUN_SUBCOMMAND_WRAPPERS = frozenset({"poetry", "uv", "pdm", "hatch", "rye", "pipenv"})

#: ``<pm> <sub> <bin> ...`` runs ``<bin>`` itself, exactly as ``npx <bin>``
#: does (``npx`` is in ``_WRAPPER_WORDS``). Left un-peeled, the later ``test``
#: argument of ``pnpm exec playwright test <spec>`` satisfied the configured
#: ``pnpm test`` segment by argument containment and was denied as that suite.
_PM_EXEC_SUBCOMMANDS = {
    "pnpm": frozenset({"exec", "dlx"}),
    "yarn": frozenset({"exec", "dlx"}),
    "npm": frozenset({"exec"}),
}

#: pytest flags that consume a SEPARATE following token as their value. Needed
#: so a flag's value is never mistaken for a positional scope argument -- the
#: exact evasion the ``-m 'not cadence and not pending_fix'`` shape of this
#: repo's own configured command would otherwise open.
_PYTEST_VALUE_FLAGS = frozenset({
    "-k", "-m", "-p", "-o", "-c", "-n", "-W", "-r",
    "--rootdir", "--junitxml", "--junit-xml", "--deselect", "--ignore",
    "--ignore-glob", "--maxfail", "--tb", "--log-level", "--log-cli-level",
    "--override-ini", "--import-mode", "--basetemp", "--capture", "--dist",
    "--numprocesses", "--cov", "--cov-report", "--cov-config", "--result-log",
    "--confcutdir", "--assert", "--doctest-glob", "--pdbcls", "--color",
    "--config-file", "--durations", "--durations-min", "--junit-prefix",
    "--log-file", "--log-file-level", "--log-format", "--log-date-format",
    "--log-cli-format", "--log-cli-date-format", "--show-capture",
    "--code-highlight", "--timeout", "--reruns", "--maxprocesses",
    "--max-worker-restart", "--pythonwarnings", "--doctest-report",
    "--cache-dir", "--lfnf", "--verbosity", "--junit-suite-name", "--log-auto-indent", "--log-disable",
    "--pythonpath", "--ds", "--tx", "--html", "--alluredir", "--reportlog", "--randomly-seed",
    "--cov-fail-under", "--cov-context", "--timeout-method", "--session-timeout", "--splits", "--group",
    "--hypothesis-seed", "--hypothesis-profile", "--asyncio-mode",
})

_PYTEST_SCOPING_FLAGS = frozenset({
    "--lf", "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise",
    "--stepwise-skip",
})

_JS_SCOPING_FLAGS = frozenset({
    "-t", "--testNamePattern", "--testPathPattern", "--testPathPatterns",
    "-g", "--grep", "--spec", "--fgrep", "-f", "--shard",
})

_MAKE_SUITE_TARGETS = frozenset({"test", "tests", "check", "test-all", "testall"})


def _segments(cmd: str) -> List[str]:
    """Split a (possibly compound) command into independently-classifiable
    segments on ``;``/``&``/``|`` runs, mirroring ``dispatch_checks.
    _split_segments`` -- a suite invocation buried in a compound command
    (``cd x && pytest``, ``pytest | tee log``) must still be reached.

    QUOTE-BLIND by construction (a plain regex split over the raw string) --
    used ONLY as ``_segment_argvs``'s fallback for the rare command that
    fails to tokenize at all. Do not call this directly from a new
    classification leg; see ``_segment_argvs``."""
    flat = cmd.replace("\r", "").replace("\\\n", " ")
    return re.split(r"[;&|]+", flat)


def _tokens(segment: str) -> List[str]:
    if _exceeds_tokenizable_ceiling(segment):
        return segment.split()
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


_UNQUOTED_DRIVE_PATH_RE = re.compile(r"(?<![\w'\"\\])[A-Za-z]:\\[^\s'\";&|<>()]*")


def _protect_windows_drive_paths(cmd: str) -> str:
    """Double the backslashes of an unquoted ``C:\\...`` token so the POSIX
    tokenizer keeps the path (``sys.executable`` pasted bare) instead of
    eating each backslash and hiding the runner head."""
    return _UNQUOTED_DRIVE_PATH_RE.sub(lambda m: m.group(0).replace("\\", "\\\\"), cmd)


def _segment_argvs(cmd: str, dialect: Optional[_Dialect] = None) -> List[List[str]]:
    """Split ``cmd`` into command-separator-bounded segments and return each
    segment's argv, QUOTE-AWARE -- a ``;``/``&``/``|`` character sitting
    inside a quoted string (a commit message, an echoed doc line, a ``-m``
    marker expression) is part of that string, not a segment boundary.

    Routes through the canonical shared tokenizer
    (``_command_tokenizer.tokenize_full_command`` + ``segments_from_tokens_
    simple`` -- the same primitives ``block_subagent_commit.py``,
    ``dispatch_checks.py``, and three other guards already share) rather
    than a second hand-rolled quote-scanner, per this package's
    single-classifier-implementation discipline.

    Why this replaced the former ``_segments``/``_tokens`` pairing: that
    pairing split the RAW string on a quote-blind regex first and only
    THEN shlex-tokenized each fragment, so a quoted argument merely
    containing one of ``;&|`` (``git commit -m "fix: guard prose; pytest
    coordinator_core/tests still catches real invocations"``) was cut in
    half mid-string. The second half re-tokenized (via the ``ValueError``
    whitespace-split fallback, since the fragment's quote was now
    unbalanced) into a bare argv starting with ``pytest`` -- a commit
    message QUOTING a test command was misclassified as RUNNING one. This
    was reproduced directly against ``check()`` before this fix: the
    invocation above denied for a dispatched agent with ``Directory arg:
    coordinator_core/tests`` even though no test runner was ever invoked.

    Falls back to the legacy quote-blind ``_segments``/``_tokens`` pairing
    ONLY when the whole command fails to tokenize (``tokenize_full_command``
    returns ``None`` -- a genuinely unbalanced quote or trailing backslash
    spanning the raw command), so a malformed command still gets classified
    rather than silently reporting zero segments.

    Heredoc-body stripping (2026-07-30, added alongside the shared
    tokenizer's unquoted-newline-to-``;`` pre-pass): a heredoc BODY is stdin
    DATA, never shell command text -- once bare newlines became segment
    boundaries too, a heredoc body's prose (e.g. a findings write-up whose
    text happens to start a line with ``pytest ...``) would otherwise
    fragment into its OWN segment with ``pytest`` sitting in command
    position, misclassifying prose as a live suite invocation. ``cmd`` is
    run through ``_strip_heredoc_bodies`` (the same helper
    ``block_worktree_creation.check()`` already relies on) before
    tokenizing, so a heredoc's body never reaches this classifier at all.

    ``dialect`` (Start-Process argv-reconstruction fix, 2026-08-07): when
    ``_Dialect.POWERSHELL``, segmentation is routed through
    ``_dialect.resolve_segments_for_dialect`` INSTEAD OF the bash-only
    ``tokenize_full_command`` leg below -- see that seam's own docstring
    for why: a bare ``shlex`` pass over PowerShell text fuses a quoted,
    comma-separated ``-ArgumentList`` array (``'-m','pytest'``) into ONE
    opaque token (``-m,pytest``), so `Start-Process python -ArgumentList
    '-m','pytest'` never exposed `pytest` as its own argv token to this
    classifier at all -- confirmed live: this shape ALLOWED for a resolved
    subagent while the byte-identical un-wrapped `python -m pytest` denied.
    Falls back to the SAME bash-shlex leg below when dialect resolution
    itself returns ``None`` (a genuine PowerShell parse failure -- already
    recorded SILENT by ``_dialect``'s own tokenizer), so a malformed
    PowerShell command still gets a best-effort classification rather than
    reporting zero segments. ``None``/``_Dialect.BASH`` (every pre-existing
    caller) takes the ORIGINAL bash-only path below, BYTE-IDENTICAL to
    before this parameter existed (AC4 -- zero behavior change on the bash
    leg).
    """
    segments, joiners, bash_leg = _unbound_segment_argvs(cmd, dialect)
    return bind_literal_operands(segments, joiners) if bash_leg else segments


def _segment_argv_variants(
    cmd: str, dialect: Optional[_Dialect] = None
) -> List[List[List[str]]]:
    """``_segment_argvs`` for callers that judge a run's SCOPE: one entry per
    segment, each a non-empty list of argv variants. A ``for``-bound name
    yields one variant per list word, because bash runs the body once per
    word and every pass must be judged alone (all-words binding lets one
    scoped word launder a testpaths root beside it). The PowerShell dialect
    leg is unbound: one variant per segment."""
    segments, joiners, bash_leg = _unbound_segment_argvs(cmd, dialect)
    if bash_leg:
        return bind_literal_iterations(segments, joiners)
    return [[seg] for seg in segments]


def _unbound_segment_argvs(
    cmd: str, dialect: Optional[_Dialect]
) -> Tuple[List[List[str]], List[str], bool]:
    """Segment argvs before literal binding, the separator text preceding each
    (``""`` for a sequential join), and whether they came from a bash leg (the
    only legs the binding applies to). A chained ``sh -c`` payload is expanded
    into its own segments."""
    segments, joiners, bash_leg = _raw_unbound_segment_argvs(cmd, dialect)
    segments, joiners = _expand_segments(segments, joiners)
    return segments, joiners, bash_leg


#: A PowerShell variable scope prefix; a scoped name is the same variable as the bare one.
_PS_SCOPE = r"(?:env|script|global|local):"
_PS_ASSIGN_NAME_RE = re.compile(
    r"^\$(?:%s)?([A-Za-z_][A-Za-z0-9_]*)$" % _PS_SCOPE, re.IGNORECASE)
_PS_SCOPED_REF_RE = re.compile(
    r"\$(?:\{%s([A-Za-z_][A-Za-z0-9_]*)\}|%s([A-Za-z_][A-Za-z0-9_]*))" % (_PS_SCOPE, _PS_SCOPE),
    re.IGNORECASE)


def _ps_unscope_refs(token: str) -> str:
    """``$env:NAME`` / ``${script:NAME}`` -> ``$NAME`` / ``${NAME}`` so the binder sees one name."""
    def _sub(m: "re.Match[str]") -> str:
        return "${%s}" % m.group(1) if m.group(1) else "$%s" % m.group(2)

    return _PS_SCOPED_REF_RE.sub(_sub, token) if "$" in token else token


def _ps_assignments_as_bash(segments: List[List[str]]) -> Tuple[List[List[str]], bool]:
    """Rewrite PowerShell ``$NAME = "value"`` segments as ``NAME=value`` so the literal binder
    resolves them like a bash assignment; scoped names (``$env:``, ``$script:``, ``$global:``,
    ``$local:``, any case) bind and resolve as the bare name. Only a plain ``=`` with one value
    token converts; an array (``,``), a subexpression or ``+=`` keeps its original tokens and
    leaves the name unbound. Second element: whether any segment converted."""
    out: List[List[str]] = []
    converted = False
    for seg in segments:
        m = _PS_ASSIGN_NAME_RE.match(seg[0]) if len(seg) == 3 and seg[1] == "=" else None
        if m is not None:
            value = seg[2]
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if "," not in value and "\n" not in value:
                out.append(["%s=%s" % (m.group(1), value)])
                converted = True
                continue
        out.append([_ps_unscope_refs(tok) for tok in seg])
    return out, converted


def _raw_unbound_segment_argvs(
    cmd: str, dialect: Optional[_Dialect]
) -> Tuple[List[List[str]], List[str], bool]:
    cmd = _protect_windows_drive_paths(_strip_heredoc_bodies(cmd))
    if dialect is _Dialect.POWERSHELL:
        segments = _resolve_segments_for_dialect(cmd, dialect, guard_name="check_test_suite_invocation")
        if segments is not None:
            kept = [_strip_redirections(seg) for seg, _pipe_before in segments if seg]
            kept, converted = _ps_assignments_as_bash(kept)
            return kept, [""] * len(kept), converted
    tokens = _tokenize_full_command(cmd)
    if tokens is not None:
        out_t: List[List[str]] = []
        joiners_t: List[str] = []
        current: List[str] = []
        pending = ""
        for tok in tokens:
            if re.match(r"^[;&|]+$", tok):
                if current:
                    out_t.append(_strip_redirections(current))
                    joiners_t.append(pending)
                    pending = ""
                    current = []
                pending += tok
                continue
            current.append(tok)
        if current:
            out_t.append(_strip_redirections(current))
            joiners_t.append(pending)
        pairs = [(a, j) for a, j in zip(out_t, joiners_t) if a]
        return [a for a, _j in pairs], [j for _a, j in pairs], True
    out: List[List[str]] = []
    joiners: List[str] = []
    parts = re.split(r"([;&|]+)", cmd.replace("\r", "").replace("\\\n", " "))
    pending = ""
    for k, part in enumerate(parts):
        if k % 2:
            pending += part
            continue
        if not part.strip():
            continue
        out.append(_strip_redirections(_tokens(part)))
        joiners.append(pending)
        pending = ""
    return out, joiners, True


def _judge_variants(
    variants: Sequence[Sequence[str]], testpaths: Sequence[str], cwd: Optional[str]
) -> Tuple[List[str], Optional[str]]:
    """Strip each variant's prefix and classify it. Returns the first
    suite-shaped variant's ``(argv, detected)``, else the first non-empty
    variant with ``detected=None``, else ``([], None)``."""
    first: List[str] = []
    for variant in variants:
        argv = _strip_command_prefix(variant)
        if not argv:
            continue
        detected = _classify_tokens(argv, testpaths, cwd)
        if detected is not None:
            return argv, detected
        if not first:
            first = argv
    return first, None


#: A shell redirection token as the shared tokenizer hands it back:
#: ``>``/``>>``/``<``/``<<`` with an optional leading fd number or ``&``
#: (bash's combine-redirect), an optional ``&`` before the target (fd
#: duplication, ``2>&1``), and an optionally ATTACHED target (``2>/dev/null``,
#: ``>>out.log``). Anchored at the token head so a positional or flag operand
#: that merely CONTAINS the character (``-k "a>b"``, a filename with an angle
#: bracket) is never mistaken for one.
_REDIRECTION_RE = re.compile(r"^(?:\d+|&)?(?:>>?|<<?)&?(?P<target>.*)$")


def _strip_redirections(argv: Sequence[str]) -> List[str]:
    """Drop shell redirection operators, and the operands they consume, from
    one segment's argv.

    A redirection is shell plumbing, never an argument the runner sees, but
    every classifier below reads argv positionally -- so an unstripped
    ``2>&1`` was walked as a pytest POSITIONAL, and the positional's breadth
    governs (``_classify_pytest``). ``pytest -k expr`` classified Tier T and
    ``pytest -k expr 2>&1`` classified suite-shaped, from the same run with
    the same scope. That is a false deny on the narrowest form this guard's
    own deny text offers as the alternative, and it fires on the most common
    way an agent captures output. The same token cut the other way one
    classifier over: ``python -m unittest 2>&1`` read ``2>&1`` as a dotted
    test target (``_classify_unittest``) and ALLOWED an unscoped suite run.

    Sited here, at the one seam every classification leg draws its argv
    from, rather than in each runner's own grammar -- a per-runner fix would
    have to be written once per grammar and would drift on the next one
    added.
    """
    out: List[str] = []
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        match = _REDIRECTION_RE.match(tok) if not tok.startswith("-") else None
        if match is None:
            out.append(tok)
            i += 1
            continue
        i += 1
        if not match.group("target"):
            i += 1
    return out


def _base(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(".exe"):
        name = name[: -len(".exe")]
    return name


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: ``baseline-export --sha S [--link P]... -- <runner argv>`` runs the runner
#: itself; the argv after the first ``--`` is classified as a bare command.
#: Without a ``--`` nothing is peeled.
_BASELINE_EXPORT_BASENAMES = frozenset({
    "baseline-export", "baseline-export.py", "baseline-export.cmd", "baseline-export.ps1",
})

#: BX-13's `sh -c` unwrap set (`_SHELL_C_INTERPRETERS`) is defined near
#: `_WRAPPER_WORDS` above, not here -- see that constant's own comment.

_BUNDLED_C_FLAG_RE = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")

_SHELL_RESERVED_PREFIX_WORDS = frozenset({
    "do", "then", "else", "elif", "if", "while", "until", "!",
})


def _strip_command_prefix(tokens: Sequence[str]) -> List[str]:
    """Drop leading ``VAR=value`` assignments and wrapper commands so the
    returned list starts at the real runner. ``timeout``'s duration operand
    and the ``run`` subcommand of the python-launcher wrappers are consumed
    with their wrapper. A `sh -c '<payload>'`-shaped wrapper is unwrapped by
    re-tokenizing its quoted argument and recursing (see
    ``_SHELL_C_INTERPRETERS``'s BX-13 fix comment). The result is ONE argv:
    a chained payload is expanded into its segments upstream by
    ``_expand_shell_c_segments``."""
    rest, payload = _peel_prefix(tokens)
    if payload is None:
        return rest
    if _exceeds_tokenizable_ceiling(payload):
        inner = payload.strip("'\"").split()
    else:
        try:
            inner = shlex.split(payload, posix=True)
        except ValueError:
            return rest
    return _strip_command_prefix(inner)


#: Nesting depth past which a ``sh -c`` payload is no longer expanded into
#: segments; only the single-argv unwrap still applies, so a CHAINED payload
#: nested past the cap is judged as one argv (its later segments go unseen).
_SHELL_C_EXPANSION_DEPTH = 4


def _expand_shell_c_segments(
    argv: Sequence[str], depth: int = 0
) -> Optional[List[Tuple[List[str], str]]]:
    """Segments of a chained ``sh -c '<a>; <b>'`` payload as ``(argv, joiner)``
    pairs, each judged like an outer segment (the first carries ``""``, the
    caller substitutes the outer joiner). ``None`` when ``argv`` is not a
    shell ``-c`` wrapper, the payload is a single segment (the
    ``_strip_command_prefix`` unwrap already covers it), or the depth cap is
    reached."""
    held = _expand_shell_c_held(argv, depth, False)
    return None if held is None else [(seg, joiner) for seg, joiner, _h in held]


def _starts_with_suite_mutex(argv: Sequence[str]) -> bool:
    """Is ``argv``'s command word (past ``VAR=value`` assignments) ``with-suite-mutex``?"""
    idx = 0
    while idx < len(argv) and _ENV_ASSIGN_RE.match(argv[idx]):
        idx += 1
    return idx < len(argv) and _base(argv[idx]).lower() in _WITH_SUITE_MUTEX_BASENAMES


def _expand_shell_c_held(
    argv: Sequence[str], depth: int, held: bool
) -> Optional[List[Tuple[List[str], str, bool]]]:
    """``_expand_shell_c_segments`` with a third field per segment: whether it
    runs inside a ``with-suite-mutex`` that wraps the shell (``held`` seeds it
    for ``argv`` itself; a payload segment inherits it, and a payload segment
    that is itself a ``with-suite-mutex`` call holds its own payload)."""
    if depth >= _SHELL_C_EXPANSION_DEPTH:
        return None
    _rest, payload = _peel_prefix(argv)
    if payload is None:
        return None
    held = held or _starts_with_suite_mutex(argv)
    inner_segments, inner_joiners, _bash = _raw_unbound_segment_argvs(payload, None)
    flat: List[Tuple[List[str], str, bool]] = []
    for seg, joiner in zip(inner_segments, inner_joiners):
        nested = _expand_shell_c_held(seg, depth + 1, held)
        if nested is None:
            flat.append((seg, joiner, held))
        else:
            flat.append((nested[0][0], joiner, nested[0][2]))
            flat.extend(nested[1:])
    return flat if len(flat) > 1 else None


def _expand_segments_held(
    segments: List[List[str]], joiners: List[str]
) -> Tuple[List[List[str]], List[str], List[bool]]:
    """Replace each chained ``sh -c`` segment by its payload's segments; the
    third list marks the segments that came out of a ``with-suite-mutex``-held
    shell body."""
    out_s: List[List[str]] = []
    out_j: List[str] = []
    out_h: List[bool] = []
    for seg, joiner in zip(segments, joiners):
        expanded = _expand_shell_c_held(seg, 0, False)
        if expanded is None:
            out_s.append(seg)
            out_j.append(joiner)
            out_h.append(False)
            continue
        for k, (inner, inner_joiner, inner_held) in enumerate(expanded):
            out_s.append(inner)
            out_j.append(joiner if k == 0 else inner_joiner)
            out_h.append(inner_held)
    return out_s, out_j, out_h


def _expand_segments(
    segments: List[List[str]], joiners: List[str]
) -> Tuple[List[List[str]], List[str]]:
    """Replace each chained ``sh -c`` segment by its payload's segments."""
    out_s, out_j, _held = _expand_segments_held(segments, joiners)
    return out_s, out_j


def _is_windowless_launcher(token: str) -> bool:
    """``box-launch-windowless`` by base name, any extension."""
    return _base(token).split(".", 1)[0] == "box-launch-windowless"


def _is_interpreter_token(token: str) -> bool:
    return re.match(r"^python[0-9.]*$", _base(token)) is not None


def _peel_prefix(tokens: Sequence[str]) -> Tuple[List[str], Optional[str]]:
    """``(remaining_tokens, shell_c_payload)``: the tokens after the prefix
    peel, and the raw payload string when the peel stopped at a shell ``-c``
    wrapper (``None`` otherwise)."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # BRACE-GROUPING FIX (2026-07-29, cross-guard fix -- confirmed live
        # against THIS module via the same real-dispatcher attack matrix
        # that found the identical gap in the sibling destructive-action/
        # commit/sentinel/worktree guards, code-reviewer Finding 1): `{
        # pytest; }` was never peeled here, so the resolved runner token was
        # `{` itself and Tier T/U enforcement never applied. Bash requires a
        # space after `{` (a reserved word, not an operator), so
        # `shlex.split` always yields it as its own token.
        if tok == "{":
            i += 1
            continue
        # PAREN-GROUPING FIX (2026-07-29, EM-run confinement-corpus pass,
        # confirmed live): `( pytest; )` has the exact same shape as the
        # brace fix directly above -- `(` falls out as its own token from
        # the shared tokenizer for the same reason `{` does, and was never
        # peeled here either.
        if tok == "(":
            i += 1
            continue
        # Reserved words: a loop or conditional body segment reads
        # `do pytest ...`, so without this peel its head was `do` and no
        # runner was seen -- every body, broad ones included, was invisible.
        if tok in _SHELL_RESERVED_PREFIX_WORDS:
            i += 1
            continue
        launcher_at = i
        if _is_interpreter_token(tok) and i + 1 < n:
            launcher_at = i + 1
        if _is_windowless_launcher(tokens[launcher_at]):
            if "--" in tokens[launcher_at + 1:]:
                i = tokens.index("--", launcher_at + 1) + 1
            else:
                i = launcher_at + 1
                while i < n and tokens[i] in ("--log", "--cwd"):
                    i += 2
                i = min(i, n)
            continue
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = _base(tok)
        if base == "timeout":
            i += 1
            if i < n and re.match(r"^\d+(\.\d+)?[smhd]?$", tokens[i]):
                i += 1
            continue
        if base in _WRAPPER_WORDS:
            i += 1
            taking = _WRAPPER_ARG_FLAGS.get(base)
            if taking:
                while i < n:
                    t = tokens[i]
                    if t in taking:
                        i += 1
                        if i < n:
                            i += 1
                        continue
                    if len(t) > 2 and t[0] == "-" and t[1] != "-" and ("-" + t[1]) in taking:
                        i += 1
                        continue
                    if t.startswith("--") and "=" in t:
                        i += 1
                        continue
                    if base == "nice" and _NICE_BARE_NUMERIC_RE.match(t):
                        i += 1
                        continue
                    break
            continue
        if base in _WITH_SUITE_MUTEX_BASENAMES:
            i += 1
            if "--" in tokens[i:]:
                i = tokens.index("--", i) + 1
            continue
        if base in _BASELINE_EXPORT_BASENAMES:
            if "--" not in tokens[i + 1:]:
                break
            i = tokens.index("--", i + 1) + 1
            continue
        if base in _PM_EXEC_SUBCOMMANDS:
            if i + 2 < n and tokens[i + 1] in _PM_EXEC_SUBCOMMANDS[base]:
                i += 2
                if tokens[i] == "--" and i + 1 < n:
                    i += 1
                continue
            break
        if base in _RUN_SUBCOMMAND_WRAPPERS:
            i += 1
            if i < n and tokens[i] == "run":
                i += 1
            continue
        if base in _SHELL_C_INTERPRETERS:
            c_flag_positions = [
                j for j in range(i + 1, n) if _BUNDLED_C_FLAG_RE.match(tokens[j])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < n:
                    return list(tokens[i:]), tokens[idx + 1]
        break
    return list(tokens[i:]), None


def _norm_path(raw: str) -> str:
    p = raw.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    return p


def _read_testpaths(repo_root: Optional[str]) -> List[str]:
    if not repo_root:
        return []
    found: List[str] = []

    pyproject = os.path.join(repo_root, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            import tomllib

            with open(pyproject, "rb") as fh:
                data = tomllib.load(fh)
            raw = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths")
            if isinstance(raw, str):
                found.extend(raw.split())
            elif isinstance(raw, list):
                found.extend(str(x) for x in raw)
        except Exception:
            pass

    for ini_name in ("pytest.ini", "tox.ini", "setup.cfg"):
        ini_path = os.path.join(repo_root, ini_name)
        if not os.path.isfile(ini_path):
            continue
        try:
            parser = configparser.ConfigParser()
            parser.read(ini_path, encoding="utf-8")
            for section in ("pytest", "tool:pytest"):
                if parser.has_option(section, "testpaths"):
                    found.extend(parser.get(section, "testpaths").split())
        except Exception:
            pass

    return [_norm_path(p) for p in found if _norm_path(p)]


def _names_directory(raw_path: str, norm: str, cwd: Optional[str]) -> bool:
    """A path part that is a directory (trailing slash, or a directory on
    disk) selects everything under it, never a file."""
    if raw_path.rstrip().endswith("/"):
        return True
    if not cwd or _has_glob_magic(norm):
        return False
    try:
        return os.path.isdir(os.path.join(cwd, norm))
    except OSError:
        return False


def _glob_is_single_file(norm: str, cwd: Optional[str]) -> bool:
    """A glob is a scope only when it expands to exactly one non-directory.
    No cwd, zero matches or many matches read as broad."""
    if not cwd:
        return False
    try:
        matches = list(itertools.islice(
            glob.iglob(os.path.join(cwd, norm), recursive=True), 2))
        return len(matches) == 1 and not os.path.isdir(matches[0])
    except OSError:
        return False


#: True while ``check`` judges a caller with no agent_id (the EM). Outside the
#: testpaths roots, and for every non-pytest runner, such a caller's directory
#: positional is suite-shaped; a pytest directory strictly under a root is
#: instead judged by ``_DIR_TEST_FILE_THRESHOLD`` in ``_classify_pytest``.
_STRICT_DIRS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "suite_guard_strict_dirs", default=False)


def _is_test_file_name(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _tracked_test_file_count(dirs: Sequence[str], repo_root: Optional[str]) -> Optional[int]:
    """Tracked ``test_*.py`` / ``*_test.py`` files under any of ``dirs`` (repo-root
    relative, ``/``-separated), from one in-process read of ``.git/index`` -- no
    git spawn. None when the count is unknowable (no root, unreadable or split
    index, an empty tracked set, an escaping or empty dir): callers treat it as broad."""
    if not repo_root or not dirs:
        return None
    prefixes: List[str] = []
    for d in dirs:
        d = _norm_path(d)
        if not d or d == "." or d == ".." or d.startswith("../"):
            return None
        prefixes.append(d + "/")
    try:
        from coordinator_core.git.git_state import read_index_paths
        tracked = read_index_paths(repo_root)
    except (ImportError, OSError, ValueError, RuntimeError):
        return None
    if not tracked:
        return None
    pre = tuple(prefixes)
    return sum(1 for p in tracked
               if p.startswith(pre) and _is_test_file_name(p.rsplit("/", 1)[-1]))


def _is_real_scope(arg: str, testpaths: Sequence[str], cwd: Optional[str],
                   count_dirs: bool = False) -> bool:
    """Does this positional argument narrow the run to something smaller than
    the suite?

    True for a node id (``path::test_name``) or a path that is a strict
    DESCENDANT of the configured testpaths roots. False for ``.``, for a
    testpaths root itself, and for any ancestor of one -- those select the
    whole suite while wearing a scope's clothing.
    """
    token = arg.replace("\\", "/")
    norm = _norm_path(token.split("::", 1)[0])
    if not norm or norm in (".", ".."):
        return False

    for tp in testpaths:
        if norm == tp:
            return False
        if tp == norm or tp.startswith(norm + "/"):
            return False

    # Under a testpaths root a directory is leg 0's (R9) business for a dispatched
    # caller and a count (``count_dirs``, pytest only) for the EM; any other EM
    # judgement, and every EM glob, is made as if outside the roots.
    outside_roots = not any(norm.startswith(tp + "/") for tp in testpaths) or (
        _STRICT_DIRS.get() and (not count_dirs or _has_glob_magic(norm)))
    if outside_roots and _names_directory(token.split("::", 1)[0], norm, cwd):
        return False
    if "::" in token:
        return True
    if outside_roots and _has_glob_magic(norm):
        return _glob_is_single_file(norm, cwd)
    if "/" in norm or norm.endswith(".py"):
        return True
    if cwd:
        try:
            return os.path.exists(os.path.join(cwd, norm))
        except OSError:
            return False
    return False


def _walk_pytest_args(args: Sequence[str]) -> Tuple[bool, List[str]]:
    scoped = False
    positionals: List[str] = []
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == "--":
            i += 1
            continue
        if arg.startswith("-") and arg != "-":
            name = arg.split("=", 1)[0]
            if name == "-k":
                scoped = True
                i += 2 if "=" not in arg else 1
                continue
            if name in _PYTEST_SCOPING_FLAGS:
                scoped = True
                i += 1
                continue
            if "=" in arg:
                i += 1
                continue
            if name in _PYTEST_VALUE_FLAGS:
                i += 2
                continue
            if not arg.startswith("--") and len(arg) > 2 and ("-" + arg[1]) in _PYTEST_VALUE_FLAGS:
                if arg[1] == "k":
                    scoped = True
                i += 1
                continue
            i += 1
            continue
        positionals.append(arg)
        i += 1
    return scoped, positionals


_SELECTION_FLAGS = frozenset({"-k", "-m", "--lf", "--last-failed", "--ff", "--failed-first", "--deselect"})


def _selection_flag_note(segments_argv: Sequence[Sequence[str]]) -> str:
    """A closing line for a deny whose command narrows only by a selection flag.

    The 2026-08-14 correction keeps ``pytest tests/ -k expr`` suite-shaped, because
    selection flags filter what runs, not what is collected. A caller who reads the deny
    as a misclassification needs the reason and the scoped form, once.
    """
    for argv in segments_argv:
        # Only pytest's own args count: `python -m pytest` carries the interpreter's `-m`.
        start = next((i + 1 for i, a in enumerate(argv)
                      if a.replace("\\", "/").rsplit("/", 1)[-1].lower()
                      in ("pytest", "pytest.exe", "py.test")), None)
        if start is None:
            continue
        if any(a in _SELECTION_FLAGS or a.startswith(("-k=", "-m=")) for a in argv[start:]):
            return (
                "\n-k/-m/--lf filter selection, not collection: the whole suite is still "
                "collected. Name the test files or file::node ids to run scoped."
            )
    return ""


#: True while ``_check_core`` judges a command whose only unresolved pytest path sources are
#: plain variable references nothing in the command assigns (see ``_opaque_vars_admissible``).
_OPAQUE_VARS_ADMITTED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "suite_guard_opaque_vars_admitted", default=False)

_OPAQUE_SHAPE_RE = re.compile(r"\$\(|`|\bxargs\b|(?:^|[;&|(){}\s])(?:for|while|until)\s")
_VAR_REF_RE = re.compile(r"\$\{?(?:%s)?([A-Za-z_][A-Za-z0-9_]*)" % _PS_SCOPE, re.IGNORECASE)
_VAR_ASSIGN_RE = re.compile(r"(?<![\w$-])([A-Za-z_][A-Za-z0-9_]*)\+?=")
_PS_VAR_ASSIGN_RE = re.compile(
    r"\$(?:%s)?([A-Za-z_][A-Za-z0-9_]*)\s*\+?=(?!=)" % _PS_SCOPE, re.IGNORECASE)


def _opaque_vars_admissible(cmd: str) -> bool:
    """True when every unresolved ``$VAR`` in ``cmd`` is a plain reference nothing in the command
    assigns. A loop, a substitution, ``xargs``, or a variable the command assigns yet the binder
    could not resolve (reassigned, conditional, prefix-assigned) is ambiguous and keeps its verdict."""
    if _OPAQUE_SHAPE_RE.search(cmd):
        return False
    assigned = set(_VAR_ASSIGN_RE.findall(cmd)) | set(_PS_VAR_ASSIGN_RE.findall(cmd))
    return not any(name in assigned for name in _VAR_REF_RE.findall(cmd))


def _has_unbounded_workers(args: Sequence[str]) -> bool:
    """True when pytest-xdist is asked for an unbounded worker count (``-n auto``/``logical``)."""
    for i, a in enumerate(args):
        if a in ("-n", "--numprocesses") and i + 1 < len(args):
            value = args[i + 1]
        elif a.startswith("--numprocesses="):
            value = a.split("=", 1)[1]
        elif a.startswith("-n") and len(a) > 2 and not a.startswith("--"):
            value = a[2:].lstrip("=")
        else:
            continue
        if value in ("auto", "logical"):
            return True
    return False


def _is_opaque_path(arg: str) -> bool:
    """A positional carrying an unresolved ``$`` variable or backtick substitution; only a plain
    variable reference counts while ``_OPAQUE_VARS_ADMITTED`` holds."""
    return _OPAQUE_VARS_ADMITTED.get() and "$" in arg and "$(" not in arg and "`" not in arg


def _classify_pytest(args: Sequence[str], testpaths: Sequence[str],
                     cwd: Optional[str], label: str) -> Optional[str]:
    """Is this pytest invocation suite-shaped?

    ``_walk_pytest_args`` returns a flag-derived ``scoped`` bit (True for
    ``-k`` and for ``_PYTEST_SCOPING_FLAGS`` like ``--lf``) alongside the
    positionals it walked past. That flag-derived bit is a SELECTION signal,
    never a COLLECTION one: ``-k EXPR`` tells pytest which of the collected
    tests to RUN, not which files to COLLECT. When a positional names a
    ``testpaths`` root (or an ancestor of one), pytest still collects the
    entire configured suite to filter it -- ``pytest tests/ -k "foo"`` in a
    repo with ``testpaths = ["tests"]`` collects and walks all ~21k tests
    just to deselect nearly all of them. Crediting the whole invocation as
    scoped purely because a selection flag was ALSO present lets that flag
    launder a whole-suite positional past this classifier.

    So: a NON-EMPTY positional list where NONE of the positionals is a real
    scope (``_is_real_scope`` against configured testpaths) is suite-shaped
    regardless of the flag-derived bit -- the positional's breadth governs.
    An EMPTY positional list (bare ``pytest -k expr``, bare ``pytest --lf``)
    is unaffected: there is no positional to launder, so the flag-derived bit
    alone still decides, exactly as before this fix. And if any positional
    IS a real scope, the run is Tier T as it always was.

    This is evaluated statically from each positional against the repo's
    configured ``testpaths`` (``_is_real_scope``/``_read_testpaths``) -- zero
    collection required -- so it does not collide with DR-088 R8 (DoE
    refused a breadth/test-count term precisely because "a rule the
    classifier cannot evaluate without collecting is not a rule"; this rule
    needs no count, only the positional string and the configured roots).

    Same class as the 2026-07-30 pnpm arg-forwarding and 2026-08-03 R9
    unexpanded-glob corrections above (a run that NAMES narrow scope but
    COVERS wide scope) -- NOT a new DR-088 ruling ("R10"). DR-088's Tier-T
    definition is unchanged; only agent-klabauter's scope DERIVATION for this one
    shape (a name-pattern/selection flag alongside a testpaths-root
    positional) changed. See the dated docstring entry below for the
    incident and spec backlink.
    """
    if _pytest_prints_info_only(args):
        return None
    expanded = _expand_pytest_argsfiles(args, cwd)
    if expanded is None:
        return label
    scoped, positionals = _walk_pytest_args(expanded)
    if "--pyargs" in expanded:
        # Positionals are importable package names, not paths: a package is a
        # directory tree, so only an explicit module::node id narrows.
        return None if any("::" in a for a in positionals) else label
    if any(_is_opaque_path(a) for a in positionals):
        if _has_unbounded_workers(expanded):
            return label
        # A path the guard cannot resolve is not proof of a broad run: judge the literal
        # positionals only; an all-opaque run is advised in ``_check_core``, never denied here.
        positionals = [a for a in positionals if not _is_opaque_path(a)]
        if not positionals:
            return None
    if positionals:
        if _STRICT_DIRS.get() and _em_dirs_over_threshold(positionals, testpaths, cwd):
            return label
        bounded = _bounded_outside_dir(positionals, testpaths, cwd)
        if any(a is not bounded and _is_unscoped_directory(a, testpaths, cwd) for a in positionals):
            return label
        if bounded is not None:
            return None
        return None if any(_is_real_scope(a, testpaths, cwd, True) for a in positionals) else label
    return None if scoped else label


def _is_unscoped_directory(arg: str, testpaths: Sequence[str], cwd: Optional[str]) -> bool:
    """A directory positional that is not itself a real scope. It makes the run
    suite-shaped whatever file or node-id operands sit beside it: a scoped
    sibling must never launder a directory."""
    raw = arg.replace("\\", "/")
    if "::" in raw:
        return False
    norm = _norm_path(raw)
    if not norm or _has_glob_magic(norm) or not _names_directory(raw, norm, cwd):
        return False
    return not _is_real_scope(arg, testpaths, cwd, True)


def _bounded_outside_dir(positionals: Sequence[str], testpaths: Sequence[str],
                         cwd: Optional[str]) -> Optional[str]:
    """The one plain directory positional outside every testpaths root that holds at most
    ``_DIR_TEST_FILE_THRESHOLD`` tracked test files, when it is the only directory named; else
    None. A root, an ancestor of one, ``.``, a glob, an escaping path, an uncountable directory
    and any second directory positional all return None."""
    if not cwd:
        return None
    dirs: List[str] = []
    for a in positionals:
        raw = a.replace("\\", "/")
        norm = _norm_path(raw.split("::", 1)[0])
        if "::" in raw or not norm or _has_glob_magic(norm):
            continue
        if _names_directory(raw, norm, cwd):
            dirs.append(a)
    if len(dirs) != 1:
        return None
    root = _cheap_repo_root(cwd)
    if not root:
        return None
    try:
        rel = os.path.relpath(os.path.join(cwd, _norm_path(dirs[0])), root).replace("\\", "/")
    except ValueError:
        return None
    if rel in (".", "..") or rel.startswith("../"):
        return None
    for tp in testpaths:
        tp = _norm_path(tp)
        if rel == tp or rel.startswith(tp + "/") or tp.startswith(rel + "/"):
            return None
    if not os.path.isdir(os.path.join(root, rel)):
        return None
    count = _tracked_test_file_count([rel], root)
    return dirs[0] if count and count <= _DIR_TEST_FILE_THRESHOLD else None


def _single_dir_is_bounded(dir_args: Sequence[str], cwd: Optional[str],
                           repo_root: Optional[str]) -> bool:
    """Is exactly one non-glob directory named, holding at most ``_DIR_TEST_FILE_THRESHOLD``
    tracked test files? An uncountable directory is not bounded."""
    if len(dir_args) != 1 or _has_glob_magic(dir_args[0]):
        return False
    root = repo_root or _cheap_repo_root(cwd)
    if not (root and cwd):
        return False
    try:
        rel = os.path.relpath(os.path.join(cwd, dir_args[0]), root).replace("\\", "/")
    except ValueError:
        return False
    count = _tracked_test_file_count([rel], root)
    return count is not None and count <= _DIR_TEST_FILE_THRESHOLD


def _em_dirs_over_threshold(positionals: Sequence[str], testpaths: Sequence[str],
                            cwd: Optional[str]) -> bool:
    """For the EM: do the plain directory positionals strictly under a testpaths
    root hold more than ``_DIR_TEST_FILE_THRESHOLD`` tracked test files in sum?
    An uncomputable count is over. False when no such directory is named."""
    dirs: List[str] = []
    for a in positionals:
        token = a.replace("\\", "/")
        raw = token.split("::", 1)[0]
        norm = _norm_path(raw)
        if "::" in token or not norm or _has_glob_magic(norm):
            continue
        if not any(norm.startswith(tp + "/") for tp in testpaths):
            continue
        if _names_directory(raw, norm, cwd):
            dirs.append(norm)
    if not dirs:
        return False
    root = _cheap_repo_root(cwd)
    if root and cwd:
        try:
            dirs = [os.path.relpath(os.path.join(cwd, d), root).replace("\\", "/")
                    for d in dirs]
        except ValueError:
            return True
    count = _tracked_test_file_count(dirs, root)
    return count is None or count > _DIR_TEST_FILE_THRESHOLD


_ARGSFILE_MAX_BYTES = 1 << 20
_ARGSFILE_MAX_DEPTH = 3


def _expand_pytest_argsfiles(args: Sequence[str], cwd: Optional[str],
                             depth: int = 0) -> Optional[List[str]]:
    """Replace each pytest ``@argsfile`` argument with the file's entries (one
    argument per line, as pytest reads it). Returns None when any argsfile is
    unreadable, oversized, or nested too deep: its path list is opaque, and an
    opaque list is never a real scope."""
    out: List[str] = []
    for arg in args:
        if not (arg.startswith("@") and len(arg) > 1):
            out.append(arg)
            continue
        if depth >= _ARGSFILE_MAX_DEPTH:
            return None
        raw = arg[1:]
        path = raw if os.path.isabs(raw) or not cwd else os.path.join(cwd, raw)
        try:
            if os.path.getsize(path) > _ARGSFILE_MAX_BYTES:
                return None
            with open(path, encoding="utf-8") as fh:
                lines = [ln.strip() for ln in fh.read().splitlines()]
        except (OSError, UnicodeDecodeError):
            return None
        inner = _expand_pytest_argsfiles([ln for ln in lines if ln], cwd, depth + 1)
        if inner is None:
            return None
        out.extend(inner)
    return out


_PYTEST_INFO_ONLY_FLAGS = frozenset({"--version", "-V", "--help", "-h", "--markers"})


def _pytest_prints_info_only(args: Sequence[str]) -> bool:
    """True when pytest ``args`` carry a flag that prints and exits before collection. One pytest
    segment's arguments, never a whole command. The value of another option (``-k --version``) and
    anything after ``--`` is not a flag; a command substitution can run a suite of its own."""
    if any(mark in arg for arg in args for mark in ("$(", "`", "<(")):
        return False
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--":
            return False
        elif arg.split("=", 1)[0] in _PYTEST_INFO_ONLY_FLAGS:
            return True
        else:
            skip = arg in _PYTEST_VALUE_FLAGS
    return False


def _unittest_start_dir(args: Sequence[str]) -> Optional[str]:
    """The ``-s``/``--start-directory`` value of a ``discover`` invocation, else None."""
    for i, a in enumerate(args):
        if a in ("-s", "--start-directory"):
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("--start-directory="):
            return a.split("=", 1)[1] or None
        if a.startswith("-s") and len(a) > 2 and not a.startswith("--"):
            return a[2:]
    return None


def _inside_provisioned_target(start_dir: str, cwd: Optional[str]) -> bool:
    """True when ``start_dir`` (resolved against ``cwd``) lies inside a repo carrying a
    ``repo.provision_local`` marker. File stats only: no spawn."""
    root = _cheap_repo_root(cwd)
    if not root or not cwd:
        return False
    from coordinator_core.ops.sibling_repo_provision_contract import (
        provisioned_target_of, read_marker,
    )

    path = os.path.normpath(os.path.join(os.path.abspath(cwd), start_dir))
    if provisioned_target_of(path, root) is not None:
        return True
    try:
        inside_root = os.path.commonpath([path, root]) == root
    except ValueError:
        return False
    return inside_root and read_marker(root) is not None


def _classify_unittest(args: Sequence[str], cwd: Optional[str] = None) -> Optional[str]:
    positional = [a for a in args if not a.startswith("-")]
    if not positional or positional[0] == "discover":
        if positional and positional[0] == "discover":
            start_dir = _unittest_start_dir(args)
            if start_dir and _inside_provisioned_target(start_dir, cwd):
                return None
        return "python -m unittest"
    return None


def _classify_python_module(tokens: Sequence[str], testpaths: Sequence[str],
                            cwd: Optional[str]) -> Optional[str]:
    try:
        idx = list(tokens).index("-m")
    except ValueError:
        return None
    if idx + 1 >= len(tokens):
        return None
    module = tokens[idx + 1]
    rest = tokens[idx + 2:]
    if module in ("pytest", "py.test"):
        return _classify_pytest(rest, testpaths, cwd, "python -m pytest")
    if module in ("unittest", "nose2"):
        return _classify_unittest(rest, cwd if module == "unittest" else None)
    return None


_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$|(?:^|/)__tests__/.*\.[cm]?[jt]sx?$", re.IGNORECASE)
#: Runners whose positional selects every test file with that text in its path.
_JS_SUBSTRING_RUNNERS = frozenset({"vitest", "jest"})
_JS_FOLDER_WALK_MAX_ENTRIES = 5000


def _js_test_files_on_disk(folder: str, root: str) -> Optional[FrozenSet[str]]:
    """Root-relative JS test files under `folder`, tracked or not; None past `_JS_FOLDER_WALK_MAX_ENTRIES`."""
    found: List[str] = []
    seen = 0
    for here, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
        seen += len(dirs) + len(files)
        if seen > _JS_FOLDER_WALK_MAX_ENTRIES:
            return None
        rel = os.path.relpath(here, root).replace("\\", "/")
        found.extend(p for p in (f"{rel}/{f}" for f in files) if _JS_TEST_FILE_RE.search(p))
    return frozenset(found)


def _js_folders_bounded(args: Sequence[str], cwd: Optional[str], label: str) -> Optional[bool]:
    """Do the named targets, at least one a folder, select 1 to `_DIR_TEST_FILE_THRESHOLD` JS test files in sum?

    None when no folder is named. A target counts every tracked path that contains it, since `src/a` also
    selects `src/ab`, plus the untracked test files in a named folder. False when it cannot be counted, for the
    repo root, a glob, a bare word that is no path, and any runner outside `_JS_SUBSTRING_RUNNERS`."""
    from coordinator_core.bash_guards._heavy_command_class import _vitest_filters

    targets = [t.replace("\\", "/") for t in _vitest_filters(_strip_redirections(args)) if t not in ("--", "related")]
    norms = [_norm_path(t) for t in targets]
    folders = [_names_directory(t, n, cwd) for t, n in zip(targets, norms)]
    if not any(folders):
        return None
    root = _cheap_repo_root(cwd)
    if label not in _JS_SUBSTRING_RUNNERS or not root or not cwd:
        return False
    selected: set = set()
    needles: List[str] = []
    for norm, is_folder in zip(norms, folders):
        path = os.path.join(cwd, norm)
        try:
            rel = os.path.relpath(path, root).replace("\\", "/")
        except ValueError:
            return False
        if _has_glob_magic(norm) or rel in (".", "..") or rel.startswith("../") or not os.path.exists(path):
            return False
        if is_folder:
            on_disk = _js_test_files_on_disk(path, root)
            if on_disk is None:
                return False
            selected |= on_disk
        needles.append(rel.lower())
        if not os.path.isabs(norm) and ".." not in norm.split("/"):
            needles.append(norm.lower())
    try:
        from coordinator_core.git.git_state import read_index_paths
        tracked = read_index_paths(root)
    except (ImportError, OSError, ValueError, RuntimeError):
        return False
    if not tracked:
        return False
    selected.update(p for p in tracked if _JS_TEST_FILE_RE.search(p) and any(n in p.lower() for n in needles))
    return 0 < len(selected) <= _DIR_TEST_FILE_THRESHOLD


def _classify_js_runner(args: Sequence[str], testpaths: Sequence[str],
                        cwd: Optional[str], label: str) -> Optional[str]:
    for arg in args:
        name = arg.split("=", 1)[0]
        if name in _JS_SCOPING_FLAGS:
            return None
    bounded = _js_folders_bounded(args, cwd, label)
    if bounded is not None:
        return None if bounded else label
    positional = [a for a in args if not a.startswith("-") and a != "--"]
    positional = [a for a in positional if a not in ("run", "watch", "related")]
    for arg in positional:
        if _is_real_scope(arg, testpaths, cwd):
            return None
    return label


_JS_EXEC_WORDS = frozenset({"exec", "dlx", "x"})
_JS_FOLDER_FLAGS = {"pnpm": frozenset({"-C", "--dir"}), "yarn": frozenset({"--cwd"}), "bun": frozenset({"--cwd"})}
_JS_PACKAGE_FLAGS = {"pnpm": frozenset({"--filter", "-F", "--filter-prod"}), "npm": frozenset({"-w", "--workspace"})}
_JS_MANY_FLAGS = frozenset({"-r", "--recursive", "--workspaces", "-ws"})
#: Launcher flags with a separate value. invariant: npm's and npx's `--prefix` picks the installed program and
#: leaves the folder it starts in alone, unlike pnpm's `-C`.
_JS_LAUNCH_VALUE_FLAGS = frozenset({"--prefix", "-p", "--package", "-c", "--call", "--config", "--reporter", "--loglevel"})
_JS_PACKAGE_JSON_MAX = 300


class _JsLaunch(NamedTuple):
    argv: List[str]
    folder: Optional[str]


def _js_package_folder(name: str, cwd: Optional[str]) -> Optional[str]:
    """The one folder a package selector means: `./path`, `{path}` or the name in a tracked package.json, with or
    without its scope. None for a pattern, a selector with dependencies, or no single match."""
    root = _cheap_repo_root(cwd)
    if not cwd or not root:
        return None
    path = name[1:-1] if name.startswith("{") and name.endswith("}") else name if name.startswith((".", "/")) else ""
    if path:
        found = os.path.normpath(os.path.join(cwd, path))
        return found if os.path.isdir(found) and "..." not in name and not _has_glob_magic(path) else None
    if not re.fullmatch(r"(?:@[\w.-]+/)?[\w-]+(?:\.[\w-]+)*", name):
        return None
    try:
        from coordinator_core.git.git_state import read_index_paths
        manifests = [p for p in read_index_paths(root) if p == "package.json" or p.endswith("/package.json")]
    except (ImportError, OSError, ValueError, RuntimeError):
        return None
    if len(manifests) > _JS_PACKAGE_JSON_MAX:
        return None
    exact: List[str] = []
    unscoped: List[str] = []
    for rel in manifests:
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                own = json.load(fh).get("name")
        except (OSError, ValueError, AttributeError):
            continue
        if own == name:
            exact.append(rel)
        elif isinstance(own, str) and own.startswith("@") and own.partition("/")[2] == name:
            unscoped.append(rel)
    hits = exact or unscoped
    return os.path.join(root, os.path.dirname(hits[0])) if len(hits) == 1 else None


def _js_launch(tokens: Sequence[str], cwd: Optional[str]) -> Optional[_JsLaunch]:
    """The JS test runner behind a launcher's own flags (`pnpm --filter web exec vitest run`, `npx --no-install jest`)
    and the folder it starts in, None when that is unknown. None for any other argv.

    `npx` itself is peeled upstream, so its flags lead `tokens`."""
    base = _base(tokens[0]) if tokens else ""
    leftover = base.startswith("-")
    if base not in _PM_BASES and not leftover:
        return None
    rest = list(tokens if leftover else tokens[1:])
    folder, known, executing = cwd, True, leftover
    while rest:
        tok = rest.pop(0)
        if tok.startswith("-"):
            flag, eq, value = tok.partition("=")
            to_folder = flag in _JS_FOLDER_FLAGS.get(base, ())
            to_package = flag in _JS_PACKAGE_FLAGS.get("npm" if leftover else base, ())
            if not eq and rest and (to_folder or to_package or flag in _JS_LAUNCH_VALUE_FLAGS):
                value = rest.pop(0)
            if to_folder:
                folder = os.path.normpath(os.path.join(folder, value)) if folder and value else None
            elif to_package:
                known = known and folder == cwd
                folder = _js_package_folder(value, folder)
            elif flag in _JS_MANY_FLAGS:
                known = False
            elif base == "pnpm" and flag in ("-w", "--workspace-root"):
                folder = _cheap_repo_root(cwd)
            continue
        if _base(tok) in _JS_TEST_RUNNER_BASES and (executing or base != "npm"):
            return _JsLaunch([_base(tok), *rest], folder if known and folder and os.path.isdir(folder) else None)
        if base == "yarn" and not executing and tok == "workspace" and rest:
            folder = _js_package_folder(rest.pop(0), cwd)
        elif not executing and tok in _JS_EXEC_WORDS:
            executing = True
        else:
            return None
    return None


def _classify_js_launch(launch: _JsLaunch, testpaths: Sequence[str]) -> Optional[str]:
    """`_classify_js_runner` in the folder the runner starts in. With that folder unknown only named test files are scoped."""
    label, args = launch.argv[0], launch.argv[1:]
    if launch.folder is not None:
        return _classify_js_runner(args, testpaths, launch.folder, label)
    from coordinator_core.bash_guards._heavy_command_class import _vitest_filters

    targets = [t for t in _vitest_filters(_strip_redirections(args)) if t != "--"]
    named = bool(targets) and all(_JS_TEST_FILE_RE.search(t.replace("\\", "/")) and not _has_glob_magic(t) for t in targets)
    return None if named else label


def _package_manager_test_shape(args: Sequence[str]) -> bool:
    if not args:
        return False
    head = args[0]
    if head in ("test", "t"):
        return True
    if head in ("run", "run-script") and len(args) > 1 and args[1] == "test":
        return True
    return False


def _classify_package_manager(base: str, args: Sequence[str],
                              testpaths: Sequence[str], cwd: Optional[str]) -> Optional[str]:
    """``npm test`` / ``npm run test`` / ``yarn test`` / ``pnpm test`` /
    ``bun test`` -- and their ``run test`` / ``run-script test`` / ``t``
    spellings.

    A **package-script** invocation (``npm test``, ``npm t``, ``npm run
    test``, ``npm run-script test``, and the same four shapes for ``pnpm``
    and ``yarn``) is unscoped REGARDLESS OF TRAILING ARGS. argv scope does
    not predict execution scope once a package-manager arg-forwarding layer
    sits between the caller and the actual runner: the package manager is
    under no obligation to forward args past ``--`` to the script it runs.
    Measured by example-cockpit-repo-em on pnpm v11 with ``"test": "vitest
    run"`` (``cross-repo/inbox/2026-07-30-example-cockpit-repo-em-tier-u-guard-
    bypassed-by-pnpm-arg-forwarding.md``):

      pnpm run test -- <9 explicit .test.ts paths>              -> 642 files / 8,346 tests
      pnpm run test -- src/lib/data/leak-suite.test.ts (1 file) -> 643 files / 8,359 tests

    Both invocations ran the WHOLE suite -- pnpm v11 drops everything past
    ``--`` for this script shape rather than forwarding it to ``vitest``.
    Handing the trailing args to ``_classify_js_runner`` (the prior
    behaviour) found a real path scope in each case and returned ``None``,
    so a nine-path invocation and a one-path invocation both tiered as
    Tier T and both ran unscoped. This is the same class as DR-088's R9 --
    a run that NAMES a narrow scope but COVERS a wide one -- in its
    arg-forwarding variant; DR-088's Tier-T definition is unchanged, only
    agent-klabauter's scope DERIVATION for this shape changed. Not a new DR-088
    ruling; do not read this as "R10".

    Negative spec: resolving ``package.json``'s ``scripts.<name>`` and
    tiering on the RESOLVED runner invocation does NOT fix this -- it would
    tier ``vitest run <paths>`` as scoped, which is precisely the wrong
    verdict, because the paths never reach ``vitest`` in the first place.

    Carve-out -- ``bun test`` stays scope-aware: it invokes bun's OWN
    built-in test runner, not ``package.json``'s ``test`` script, so its
    args go straight to the runner with no forwarding layer to lose them
    across. Only bare ``bun test``/``bun t`` keeps routing through
    ``_classify_js_runner``; ``bun run test``/``bun run-script test`` (the
    script form) takes the unconditional-unscoped path like the other three
    package managers.
    """
    if not _package_manager_test_shape(args):
        return None
    head = args[0]
    label = "%s test" % base
    if head in ("test", "t"):
        if base == "bun":
            return _classify_js_runner(args[1:], testpaths, cwd, label)
        return label
    return label


_PM_BASES = ("npm", "pnpm", "yarn", "bun")


def _is_package_script_label(detected: str) -> bool:
    parts = detected.split()
    return len(parts) == 2 and parts[0] in _PM_BASES and parts[1] == "test"


_PACKAGE_SCRIPT_OFFER = (
    "\n\nA package-script invocation is unscoped here no matter what "
    "follows `--`: the package manager is not obliged to forward "
    "those args to the runner, and pnpm v11 does not — `pnpm run "
    "test -- one_file.test.ts` runs the WHOLE suite. Call the "
    "runner directly, which IS scope-bearing:\n"
    "  pnpm exec vitest run src/thing.test.ts\n"
    "  npx jest src/thing.test.js"
)

#: F15 (GH #71): the identity-leg deny's primary suggestion block used to be
#: a hardcoded `python3 -m pytest ...` triple regardless of ecosystem, so a
#: vitest/jest repo was told to run a tool that does not exist there. Reuses
#: `_is_package_script_label` (already package.json-aware -- `npm test`,
#: `pnpm test`, etc.) plus this new direct-binary check, so `npx jest ...`/
#: bare `vitest run ...` (no package-manager script wrapper at all) is
#: caught too.
_JS_TEST_RUNNER_BASES = frozenset({"jest", "vitest", "mocha", "jasmine", "ava"})


def _is_js_runner_label(detected: str) -> bool:
    """True when `detected` names a JS test runner directly (bare, or via
    `npx`) -- as opposed to `_is_package_script_label`'s package-manager
    SCRIPT shape (`npm test`) or an ordinary Python runner label."""
    parts = detected.split()
    if not parts:
        return False
    if parts[0] == "npx" and len(parts) > 1:
        return parts[1] in _JS_TEST_RUNNER_BASES
    return parts[0] in _JS_TEST_RUNNER_BASES


#: Scoped-alternative TRIPLES for the two ecosystems this module already
#: detects (`_classify_pytest`/`_classify_js_runner`/package-script). A repo
#: with neither signature (unrecognised runner) keeps the Python triple as
#: the fallback -- this module's suite-shape detection is pytest-anchored
#: throughout (`testpaths`, `_classify_pytest`), so "no JS signal" reads as
#: "assume the Python leg", not "guess a third ecosystem".
_JS_SCOPED_ALTERNATIVES = (
    "  npx vitest run src/thing.test.ts\n"
    "  npx jest src/thing.test.js::test_case\n"
    "  npx vitest run -t \"test name\"\n"
)

def _remedy(leg: str, **fields: str) -> str:
    return printed_remedy(leg, **fields)


def _py_scoped_alternatives() -> str:
    return "".join(
        "  %s\n" % _remedy(leg)
        for leg in ("scoped-alternative-file", "scoped-alternative-node", "scoped-alternative-keyword")
    )


def _subagent_test_runner_offer(caller: str = "") -> str:
    return "  %s\n" % printed_remedy("subagent-suite", caller=caller)


def _scoped_alternatives_block(detected: str) -> str:
    """Ecosystem-aware primary suggestion triple for a `detected` label --
    the fix for F15 (GH #71: "suggests pytest in a TypeScript/vitest repo")."""
    if _is_package_script_label(detected) or _is_js_runner_label(detected):
        return _JS_SCOPED_ALTERNATIVES
    return _py_scoped_alternatives()

#: Item 5.1 (cross-repo/archive/2026-09-11-coordinator-content-repo-em-suite-guard-and-
#: emit-preamble-frictions.md): a BARE bash `$VAR`/`${VAR}` or PowerShell
#: `$env:VAR` token, anchored to the WHOLE token -- a variable reference
#: embedded inside a larger literal (`tests/$SUITE/`) is a different,
#: unaddressed shape this narrow fix does not claim to name.
_VARIABLE_PATH_OPERAND_RE = re.compile(
    r"^\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|(?:env|script|global|local):[A-Za-z_][A-Za-z0-9_]*"
    r"|[A-Za-z_][A-Za-z0-9_]*)$",
    re.IGNORECASE,
)


def _has_variable_path_operand(argv: Sequence[str]) -> bool:
    """Does this argv carry a bare shell-variable reference as one of its
    own tokens (``python -m pytest $FILES``, ``python -m pytest
    "$env:FILES"``)?

    An UNRESOLVED reference is still no scope: ``_is_real_scope`` treats the
    token as neither a node id nor a path that exists on disk, so the command
    classifies Tier U. A reference the same command binds to literal words is
    replaced by those words upstream (``bind_literal_operands``) and never
    reaches this predicate, so the note names only what the guard could not
    see through. This predicate exists ONLY so ``_remediation_text`` can name
    WHY: without it, the remediation read as "scope this to what was actually
    touched", which is exactly what a caller passing `$FILES` believed it had
    done. See the memo above for the two live repro shapes this matches.
    """
    return any(_VARIABLE_PATH_OPERAND_RE.match(tok) for tok in argv)


_VARIABLE_PATH_OPERAND_NOTE = (
    "\n\nA path list held in a variable reads as no path list at all -- "
    "this guard cannot see inside it. Name the paths literally."
)


def _cargo_test_shape(args: Sequence[str]) -> Optional[Sequence[str]]:
    if not args:
        return None
    if args[0] == "test":
        return args[1:]
    if args[0] == "nextest" and len(args) > 1 and args[1] == "run":
        return args[2:]
    return None


def _classify_cargo(args: Sequence[str]) -> Optional[str]:
    rest = _cargo_test_shape(args)
    if rest is None:
        return None
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            break
        if arg.startswith("-"):
            name = arg.split("=", 1)[0]
            if name in ("--test", "--bench", "--example", "-p", "--package", "-E", "--filter-expr"):
                return None
            if "=" not in arg and name in ("--features", "--manifest-path", "--target", "--profile", "-j", "--jobs"):
                i += 2
                continue
            i += 1
            continue
        return None
    return "cargo test"


def _go_test_shape(args: Sequence[str]) -> Optional[Sequence[str]]:
    if not args or args[0] != "test":
        return None
    return args[1:]


def _classify_go(args: Sequence[str]) -> Optional[str]:
    rest = _go_test_shape(args)
    if rest is None:
        return None
    i = 0
    recursive = False
    while i < len(rest):
        arg = rest[i]
        if arg.startswith("-"):
            name = arg.split("=", 1)[0]
            if name in ("-run", "-bench", "-testify.m"):
                return None
            if "=" not in arg and name in ("-timeout", "-count", "-parallel", "-tags", "-covermode", "-coverprofile", "-p"):
                i += 2
                continue
            i += 1
            continue
        if "..." in arg or arg == "all":
            recursive = True
        i += 1
    return "go test ./..." if recursive else None


def _make_first_target(args: Sequence[str]) -> Optional[str]:
    for arg in args:
        if arg.startswith("-"):
            continue
        if "=" in arg:
            continue
        return arg
    return None


def _classify_make(args: Sequence[str]) -> Optional[str]:
    """``make test`` / ``make -j4 test`` / ``make CC=gcc check``.

    The suite target must be the FIRST non-flag, non-assignment positional
    -- ``make`` is the only prefilter runner that is also an ordinary
    English verb ("make the exemplar useless"), so scanning every arg for a
    ``_MAKE_SUITE_TARGETS`` member (rather than stopping at the first
    positional) let arbitrary later prose ("... which branch the test
    covers.") satisfy the match. A make invocation's first positional IS
    its target by construction; anything else on the line is not make's
    concern and must not be scanned.
    """
    target = _make_first_target(args)
    if target is None:
        return None
    if target in _MAKE_SUITE_TARGETS:
        return "make %s" % target
    return None


_TOX_NOX_BASES = frozenset({"tox", "nox"})


def _classify_tox_nox(base: str, args: Sequence[str]) -> str:
    """``tox`` / ``nox`` -- always unscoped, regardless of arguments.

    DR-088 test-suite-invocation-guard spelling-keyed-leg bypass, found
    2026-08-03 while reconstructing the relayed finding
    ``2026-08-01-example-retrieval-repo-em-test-suite-approval-gate-bypass.md`` (not
    present in this tree; relayed via
    ``cross-repo/inbox/2026-08-03-coordinator-content-repo-em-klabauter-rows-move-to-you-
    pm-ruled.md``'s sibling memo chain). Neither runner was in
    ``_RUNNER_PREFILTER_RE`` at all, so a bare ``tox`` or ``nox`` invocation
    -- each of which, by design, walks EVERY configured environment/session
    and therefore the whole test surface -- skipped this guard entirely: no
    classification, no subagent identity deny, no Tier-U grant check. Both
    the Layer-3 identity leg and the Tier-F/U grant leg are bypassed by the
    same gap, since ``check()`` never reaches either leg for a command
    ``_RUNNER_PREFILTER_RE`` does not match.

    Unlike the package-manager family (``_classify_package_manager``), no
    scoped branch is offered here even for ``-e``/``-s`` (environment/
    session selection) or a ``--`` ``posargs`` tail. Two independent
    reasons, either decisive:

    - An environment/session name is not a file, directory, or node-id --
      DR-088's Tier T definition is what the caller "authored or touched",
      and neither ``tox -e py311`` nor ``nox -s tests`` names any such
      thing. Selecting an environment narrows WHICH interpreter/deps run
      the suite, not WHAT PORTION of the suite runs.
    - ``posargs``/``session.posargs`` forwarding to the underlying runner is
      an opt-in each ``tox.ini``/``noxfile.py`` may or may not wire up --
      the same unverified-forwarding-reliability risk
      ``_classify_package_manager``'s 2026-07-30 pnpm fix closed for
      package-manager scripts. Trusting a ``--`` tail here would reopen that
      exact class for a runner this repo cannot introspect the config of at
      the guard layer.

    A repo needing a genuinely scoped tox/nox run should invoke the
    underlying test runner directly (``pytest tests/test_x.py``), which
    stays scope-aware through the ordinary pytest leg."""
    return base


#: ``Invoke-Pester`` parameters that narrow the run below the whole
#: configured test surface -- a name/tag filter (Tier T by the same logic
#: ``_JS_SCOPING_FLAGS`` uses: it narrows by NAME, not by path) or an
#: explicit ``-Path``/``-Script`` target. Matched case-insensitively
#: (PowerShell parameter binding is case-insensitive), same as the runner
#: name itself in ``_RUNNER_PREFILTER_RE``.
_PESTER_SCOPING_FLAGS = frozenset({
    "-testname", "-fullnamefilter", "-tag", "-tagfilter",
})
_PESTER_PATH_FLAGS = frozenset({"-path", "-script"})


def _pester_path_values(args: Sequence[str]) -> List[str]:
    values: List[str] = []
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if ":" in arg:
            name, _, val = arg.partition(":")
            if name.lower() in _PESTER_PATH_FLAGS and val:
                values.extend(v for v in val.split(",") if v)
            i += 1
            continue
        if arg.lower() in _PESTER_PATH_FLAGS:
            if i + 1 < n:
                values.extend(v for v in args[i + 1].split(",") if v)
                i += 2
                continue
        i += 1
    return values


_NODE_TEST_FILE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")


def _is_node_scope(arg: str, testpaths: Sequence[str],
                   cwd: Optional[str]) -> bool:
    if _is_real_scope(arg, testpaths, cwd):
        return True
    token = arg.replace("\\", "/")
    norm = _norm_path(token.split("::", 1)[0])
    if not norm or norm in (".", ".."):
        return False
    for tp in testpaths:
        if norm == tp or tp == norm or tp.startswith(norm + "/"):
            return False
    return norm.lower().endswith(_NODE_TEST_FILE_SUFFIXES)


def _classify_node_test(args: Sequence[str], testpaths: Sequence[str],
                        cwd: Optional[str]) -> Optional[str]:
    """``node --test`` -- Node's own built-in test runner.

    Same bypass class as ``_classify_tox_nox``'s: ``node`` was not in
    ``_RUNNER_PREFILTER_RE`` at all, so NO ``node --test`` shape reached
    this guard -- not the classification leg, not the Layer-3 subagent
    identity deny, not the Tier-F/U grant check. ``check()`` never reaches
    any of them for a command the prefilter does not match. Reported as
    ``cross-repo/archive/2026-08-11-coordinator-content-repo-em-tier-u-node-runner-
    unclassified.md``, confirmed live by dominant-shard3 group 4.

    THE RULE IS THE ONE EVERY OTHER RUNNER ALREADY GETS, not a new one:
    a positional operand naming a file or directory IS scope (DR-088's
    Tier T is "the files, directories, or node ids the caller authored or
    touched"), and its absence is an unscoped runner invocation, which is
    Tier U by DR-088's disjunct and by DoE's own R1 ruling that tier is a
    property of the invocation's SHAPE. So a bare ``node --test`` -- which
    discovers and runs every test file under the cwd -- is Tier U, and
    ``node --test tests/`` or ``node --test x.test.js`` is scoped, exactly
    as ``pytest`` bare vs ``pytest tests/`` already classify.

    ONLY ``--test`` COUNTS. Plain ``node script.js`` is running a program,
    not invoking a test runner, and classifying it would make this guard
    fire on every node invocation in the fleet. ``--test`` is the flag that
    makes node a runner, so it is the flag that makes this leg apply.

    NEGATIVE SPEC -- this deliberately does NOT deny ``node --test
    <path>/run.js``, the specific invocation the reporting memo asked
    about, and that is a RULING rather than an oversight. That operand
    names a file, so it is scoped by the same test that permits ``pytest
    tests/test_one.py``. The unboundedness the memo was reaching for lives
    INSIDE ``run.js``, which fans out to a whole plugin ecosystem -- a fact
    no text classifier can see, and one that no filename heuristic can
    infer without also denying a genuinely single-file ``node --test
    foo.test.js``. The reporting repo's two ceremony surfaces claim this
    guard denies that invocation; they overclaim, and the correction is
    theirs. The split: the classifier
    was wrong about the shapes it could not see, the prose is wrong about
    the one it can."""
    if "--test" not in args:
        return None
    positionals = [tok for tok in args if not tok.startswith("-")]
    if positionals:
        return (
            None
            if any(_is_node_scope(a, testpaths, cwd) for a in positionals)
            else "node --test"
        )
    return "node --test"


def _classify_pester(args: Sequence[str], cwd: Optional[str]) -> Optional[str]:
    """``Invoke-Pester`` with no target runs every ``*.tests.ps1`` Pester
    discovers under the current directory -- the PowerShell-native
    equivalent of a bare ``pytest``. A name/tag filter (``-TestName``,
    ``-FullNameFilter``, ``-Tag``, ``-TagFilter``) narrows the run and is
    Tier T unconditionally, same as ``_classify_js_runner``'s own scoping
    flags: presence of the flag is what matters, Pester resolves the name
    match itself.

    ``-Path``/``-Script`` is different: unlike a name filter, a bare
    PRESENCE check cannot tell a genuinely scoped file target apart from a
    directory target that reaches the same breadth as no ``-Path`` at all --
    Pester has no ``testpaths``-equivalent this classifier can read the way
    ``_is_real_scope`` reads pytest's, so there is no ancestor test available
    to credit a directory as a bounded partial scope the way pytest's own
    directory positionals are credited. Reuses the SAME directory-on-disk
    primitive DR-088 R9's pytest leg (``_pytest_directory_args``) already
    established (``_norm_path`` + ``os.path.isdir``) rather than forking a
    second directory-detection rule: a ``-Path``/``-Script`` value naming a
    directory on disk is treated as NOT a real scope and this returns
    ``"Invoke-Pester"`` (suite-shaped) exactly as the no-target case does,
    which is what lets ``check()``'s ordinary identity/grant legs deny it for
    both a subagent (identity leg) and an ungranted top-level EM (Tier U via
    ``_classify_command_core``) without a Pester-specific R9 precision leg --
    see the module-docstring R9 note on why this leg is deliberately scoped
    to the pytest family and not widened here. A value naming a FILE, or a
    value this can't resolve (no ``cwd``, or nothing on disk at that path),
    fails open and is credited as scope, mirroring
    ``_pytest_directory_args``'s own no-``cwd`` fail-open discipline and
    ``_is_real_scope``'s no-disk-check-needed treatment of file positionals."""
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        name = arg.split(":", 1)[0].lower()
        if name in _PESTER_SCOPING_FLAGS:
            return None
        i += 1

    path_values = _pester_path_values(args)
    if not path_values:
        return "Invoke-Pester"
    if not cwd:
        return None

    for raw in path_values:
        norm = _norm_path(raw.replace("\\", "/"))
        if not norm:
            continue
        try:
            if os.path.isdir(os.path.join(cwd, norm)):
                return "Invoke-Pester"
        except OSError:
            continue
    return None


def _classify_tokens(tokens: Sequence[str], testpaths: Sequence[str],
                     cwd: Optional[str]) -> Optional[str]:
    if not tokens:
        return None
    base = _base(tokens[0])
    args = tokens[1:]

    launch = _js_launch(tokens, cwd)
    if launch is not None:
        return _classify_js_launch(launch, testpaths)
    if base in ("pytest", "py.test"):
        return _classify_pytest(args, testpaths, cwd, "pytest")
    if base in ("python", "python2", "python3", "py") or re.match(r"^python3?\.\d+$", base):
        return _classify_python_module(tokens, testpaths, cwd)
    if base in ("npm", "pnpm", "yarn", "bun"):
        return _classify_package_manager(base, args, testpaths, cwd)
    if base in ("jest", "vitest", "mocha", "jasmine", "ava"):
        return _classify_js_runner(args, testpaths, cwd, base)
    if base == "cargo":
        return _classify_cargo(args)
    if base == "go":
        return _classify_go(args)
    if base in ("make", "gmake"):
        return _classify_make(args)
    if base in _TOX_NOX_BASES:
        return _classify_tox_nox(base, args)
    if base == "node":
        return _classify_node_test(args, testpaths, cwd)
    if base.lower() == "invoke-pester":
        return _classify_pester(args, cwd)
    return None


_WS_RUN_RE = re.compile(r"\s+")


def _norm_arg(tok: str) -> str:
    """Collapse whitespace runs in ``tok`` for containment-match comparison
    only -- see ``_WS_RUN_RE``'s docstring. Applied uniformly to both the
    configured command's own tokens (``_normalized_segments``) and the
    invocation's tokens (``_matches_configured_cmd``, ``_classify_command_
    core``) so both sides of every containment comparison go through the
    identical normalization -- comparing an un-normalized side against a
    normalized one would silently reintroduce the exact whitespace-
    sensitivity this exists to remove."""
    return _WS_RUN_RE.sub(" ", tok).strip()


def _normalized_segments(cmd: str) -> List[Tuple[str, ...]]:
    out: List[Tuple[str, ...]] = []
    for argv in _segment_argvs(cmd):
        tokens = _strip_command_prefix(argv)
        if not tokens:
            continue
        out.append((_norm_head(tokens[0]),) + tuple(_norm_arg(t) for t in tokens[1:]))
    return out


#: Interpreter basenames that name the SAME interpreter for containment
#: purposes. ``_base`` alone is not enough here: the resolver normalizes a
#: bare ``python`` token to the interpreter it actually found on PATH
#: (``resolve_python_interp``), so a repo that DECLARES ``python -m pytest
#: …`` resolves to ``python3 -m pytest …`` -- while the operator types the
#: declared form. Comparing those basenames as distinct strings makes the
#: configured-command leg miss the repo's own declared suite command, which
#: is the one command it exists to catch.
_PYTHON_HEAD_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$", re.IGNORECASE)


def _norm_head(token: str) -> str:
    name = _base(token)
    if _PYTHON_HEAD_RE.match(name):
        return "python"
    return name


def _segment_contains(cfg_seg: Sequence[str], inv_seg: Sequence[str]) -> bool:
    """Does one invocation segment carry everything a configured segment
    names -- same interpreter/runner head, and every configured argument
    present among the invocation's own arguments?

    Argument-level CONTAINMENT, not tuple equality. An operator types the
    declared command plus incidentals -- ``-q``, ``-x``, ``--tb=short``,
    ``2>&1`` -- and under equality every one of those spellings slipped the
    leg entirely, leaving the repo's own full-suite command ungated because
    it was quiet about it. Extra tokens widen or decorate a run; they never
    narrow it below the configured breadth -- EXCEPT when ``cfg_seg`` itself
    carries no arguments at all (see below), so a superset of a genuinely
    argument-bearing configured segment is still that tier's breadth and is
    classified as that tier.

    A genuinely narrower invocation is unaffected: ``pytest
    coordinator/tests/test_foo.py`` does not carry the configured
    ``coordinator/tests`` token at all, so it does not match and stays
    Tier T.

    A zero-argument configured segment (a bare
    ``fast_test_cmd: pytest`` declaration) constrains nothing, so
    ``set().issubset(x)`` was vacuously True for EVERY invocation of that
    runner, including a genuinely narrower one (``pytest
    coordinator/tests/test_foo.py::test_bar``). That is a real narrowing,
    not a widening -- the containment claim above breaks precisely when
    there is nothing left to widen. Returning ``False`` here loses no
    coverage: an unscoped invocation of the same runner is already
    classified Tier U by the generic shape classifier (``_classify_tokens``)
    regardless of this leg.
    """
    if not cfg_seg or not inv_seg:
        return False
    if cfg_seg[0] != inv_seg[0]:
        return False
    if not cfg_seg[1:]:
        return False
    if not set(cfg_seg[1:]).issubset(set(_args_before_script(cfg_seg, inv_seg))):
        return False
    return not _names_only_test_files(cfg_seg, inv_seg)


def _runner_positionals(cfg_seg: Sequence[str]) -> List[str]:
    """Test-target positionals the configured segment itself carries, excluding
    a ``python`` head's runner script (``-m <module>`` is a value-flag pair and
    never reaches the positional list)."""
    _, pos = _walk_pytest_args(cfg_seg[1:])
    if cfg_seg[0] == "python" and "-m" not in cfg_seg[1:] and pos:
        return [p for p in pos[1:] if not _is_script_flag_value(cfg_seg, p)]
    return pos


def _is_script_flag_value(cfg_seg: Sequence[str], token: str) -> bool:
    """trap: a runner script's own `--flag value` (`--tier fast`) is no test target; only a bare word
    right after an unknown long flag is read so, never a path, file, node id or existing directory
    (`--verbose tests` keeps `tests`). Every occurrence of `token` must follow such a flag."""
    if os.path.isdir(token):
        return False
    idxs = [i for i, t in enumerate(cfg_seg) if t == token]
    if not idxs or re.fullmatch(r"[A-Za-z0-9_-]+", token) is None:
        return False
    return all(
        i > 0 and cfg_seg[i - 1].startswith("--") and "=" not in cfg_seg[i - 1] for i in idxs
    )


def _names_only_test_files(cfg_seg: Sequence[str], inv_seg: Sequence[str]) -> bool:
    """True when the invocation appends only test files / node ids to a
    configured ``python``/``pytest`` command whose own segment names no test
    target -- a run narrower than the tier. A configured directory
    (``pytest tests/``) still runs in full, so it never narrows."""
    if cfg_seg[0] not in ("python", "pytest") or _runner_positionals(cfg_seg):
        return False
    cfg_tokens = set(cfg_seg[1:]) | {os.path.basename(t) for t in cfg_seg[1:]}
    _, pos = _walk_pytest_args(inv_seg[1:])
    extras = [p for p in pos if p not in cfg_tokens and os.path.basename(p) not in cfg_tokens]
    return bool(extras) and all(p.endswith(".py") or "::" in p for p in extras)


#: Verbs a package manager hands a script to; everything after one belongs to
#: the script, not to the package manager.
_SCRIPT_RUNNER_VERBS = frozenset({
    "tsx", "ts-node", "node", "deno", "esno", "jiti", "babel-node",
})

_SCRIPT_FILE_SUFFIXES = (".ts", ".mts", ".cts", ".tsx", ".js", ".mjs", ".cjs", ".jsx", ".py", ".sh")


def _args_before_script(cfg_seg: Sequence[str], inv_seg: Sequence[str]) -> Sequence[str]:
    """``inv_seg``'s arguments up to a script-runner boundary, for package-manager
    heads only.

    ``pnpm tsx scripts/x.ts --all test`` carries the configured ``pnpm test``
    token ``test`` as an argument to the script, so unordered containment read
    a probe CLI as the suite. The boundary is the first positional that is a
    script-runner verb or a script file path; a boundary the configured
    command itself names is no boundary (a declared ``pnpm tsx run.ts``
    suite still matches). A flag's value is not distinguished from a positional,
    so ``pnpm -F node test`` truncates at ``node`` and reads as not-the-suite.
    """
    if inv_seg[0] not in _PM_BASES:
        return inv_seg[1:]
    cfg_args = set(cfg_seg[1:])
    for idx, tok in enumerate(inv_seg[1:], start=1):
        if tok.startswith("-") or tok in cfg_args:
            continue
        if tok in _SCRIPT_RUNNER_VERBS or (
            idx == 1 and tok.lower().endswith(_SCRIPT_FILE_SUFFIXES)
        ):
            return inv_seg[1:idx]
    return inv_seg[1:]


def _cfg_segments_satisfied(cfg_segments: Sequence[Tuple[str, ...]],
                            invocation_segments: Sequence[Tuple[str, ...]],
                            *, exact: bool = False) -> bool:
    """Does EVERY one of a configured tier's own segments (``cfg_segments``,
    one command's ``_normalized_segments``) appear somewhere in
    ``invocation_segments``?

    Factored out of ``_matches_configured_cmd`` and
    ``_classify_command_core``, which independently built the identical
    ``all(any(_segment_contains ...))`` shape; the module's own stated
    principle is that ``check()`` and the public ``classify_command`` API
    run through the SAME implementation, and this containment step is now
    the single place both call sites use, matching how ``_segment_contains``
    itself was already extracted.

    ``exact`` selects tuple equality (``_matches_declared_fast_test_cmd``'s
    R6 authority-widening exit, which must keep exact-equality semantics)
    over the default containment (every classification leg).

    The
    ``exact`` branch used to be one-directional (every CFG segment present
    somewhere in the invocation), never checking the reverse: an invocation
    carrying an EXTRA segment beyond the declared command's own segments
    (a chained ``<declared bare fast_test_cmd> && <a different, scoped
    segment>``) still satisfied this test, because nothing here rejected
    the extra segment riding along. ``_matches_declared_fast_test_cmd`` is
    the ONLY caller of ``exact=True`` (the default-containment callers are
    untouched by this addition), and it is an AUTHORITY-widening exit: the
    declaration speaks for the literal declared string and nothing else, so
    the invocation's segment SET must equal the declared command's segment
    set, not merely contain it. A legitimately CHAINED declared
    ``fast_test_cmd`` (both of ITS OWN segments declared together) still
    passes, because every invocation segment is one of ``cfg_segments``;
    only a segment absent from the declaration fails the new check.

    This SET-EQUALITY framing is deliberate, not merely one-directional-plus-
    a-length-check: the original one-directional containment here was added
    2026-07-25 to fix a structural lockout for a sibling repo whose OWN
    declared ``fast_test_cmd`` is itself chained (``pnpm run typecheck &&
    pnpm run test``) -- see
    ``cross-repo/archive/2026-07-25-example-cockpit-repo-em-tier-f-escape-hatch-
    unreachable-for-chained-fast-test-cmd.md`` (status actioned, realized_by
    8d94ebb9). A single-segment restriction on the R6 exit would rebreak
    that repo (its declared command can never satisfy a "one segment only"
    rule). Set equality satisfies BOTH constraints at once: the declared
    set is still fully present (cockpit's fix survives) AND no segment
    outside that set is tolerated (this diff's bypass closes).

    An empty ``cfg_segments`` must never satisfy -- the empty set is
    vacuously "present" in everything, which would turn an
    unresolvable/blank configured command into a match for ANY invocation.
    """
    if not cfg_segments:
        return False
    satisfied = all(
        any(
            seg == inv if exact else _segment_contains(seg, inv)
            for inv in invocation_segments
        )
        for seg in cfg_segments
    )
    if not satisfied:
        return False
    if exact and not all(inv in cfg_segments for inv in invocation_segments):
        return False
    return True


class ConfiguredCmd(NamedTuple):
    """One resolved test-tier entry -- the SOLE shape ``_configured_test_cmds``
    constructs and every downstream shape-guard (``_matches_configured_cmd``,
    ``_classify_command_core``'s ``well_formed`` filter) checks against. Both
    guards must be kept in lockstep with this shape: widening/narrowing this
    tuple without updating both guards degrades the configured-cmd leg to
    "no match" for every repo, silently, because both guards fail OPEN by
    design (see their own docstrings) rather than raising on a shape they
    don't recognize.

    ``returncode`` is the resolver's own exit code
    (``coordinator_core.resolve_validation_cmd``'s ``exit_code``) -- ``0`` means
    ``cmd`` was an EXPLICIT ``fast_test_cmd``/``full_test_cmd`` declaration;
    ``3`` means ``full_test_cmd`` was never configured and the resolver fell
    back to the fast tier's own resolved string. Both origins collapse to
    the same tie-break outcome (Tier U wins) once resolved -- see the
    tie-break comment at the call site in ``_classify_command_core`` and
    DR-088 (docs/decisions/DR-088-test-breadth-ladder-tiered-invocation-
    authority.md) -- but keeping the origin on the tuple lets callers
    (``check()``'s grant-deny leg) tell an explicit tie from a fallback tie
    apart when composing remediation text, instead of that distinction being
    unrecoverable after the resolver call returns."""

    tier: str
    cmd: str
    returncode: int


def _configured_test_cmds(repo_root: Optional[str]) -> List[ConfiguredCmd]:
    """The repo's configured ``fast_test_cmd``/``full_test_cmd``, resolved by
    the canonical resolver rather than a second hand-rolled frontmatter reader.

    Resolves through ``coordinator_core.resolve_validation_cmd`` only, each
    tier independently (``ResolvedCommand(cmd, exit_code)``, exit 0 or 3).
    Returns ``[]`` on a falsy ``repo_root`` or any failure -- this leg is
    belt-and-braces over the generic classifier, never the sole basis of a
    deny.

    It protects the coordinator-content-repo whole-suite case: ``python -m pytest
    coordinator/tests`` is that repo's declared fast AND full tier, and
    without the configured-command containment leg it classifies on shape
    alone as Tier T -- ungated for subagents, no Tier-U grant for the EM.
    """
    if not repo_root:
        return []
    try:
        from coordinator_core import resolve_validation_cmd as _rvc
    except Exception:
        return []

    out: List[ConfiguredCmd] = []
    for tier, fn_name in (("fast_test_cmd", "cs_resolve_fast_test_cmd"),
                          ("full_test_cmd", "cs_resolve_full_test_cmd")):
        fn = getattr(_rvc, fn_name, None)
        if fn is None:
            continue
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                result = fn(repo_root)
        except Exception:
            continue
        rc = getattr(result, "exit_code", 1)
        cmd = (getattr(result, "cmd", None) or "").strip()
        if rc in (0, 3) and cmd:
            out.append(ConfiguredCmd(tier, cmd, rc))
    return out


def _matches_configured_cmd(segments_argv: Sequence[Sequence[str]],
                            configured: Sequence[ConfiguredCmd],
                            *, exact: bool = False) -> Optional[str]:
    if not configured:
        return None
    normalized = [
        (_norm_head(argv[0]),) + tuple(_norm_arg(a) for a in argv[1:])
        for argv in segments_argv if argv
    ]
    for pair in configured:
        if not isinstance(pair, (tuple, list)) or len(pair) != 3:
            continue
        tier, cmd, _returncode = pair
        cfg_segments = _normalized_segments(cmd)
        if _cfg_segments_satisfied(cfg_segments, normalized, exact=exact):
            return "the repo's configured %s" % tier
    return None


_CTRL_WS_RE = re.compile(r"[\t\r\n\f\v]")
_C0_RE = re.compile(r"[\x00-\x1f]")


def _sanitize(cmd: str) -> str:
    return _C0_RE.sub("", _CTRL_WS_RE.sub(" ", cmd))[:400]


_ANTI_EVASION = (
    "Do not retry the same operation reshaped so the command text parses "
    "differently — a suite run wearing a different costume is still the suite "
    "run this guard exists to stop."
)


def _deny(
    reason: str,
    offer: str,
    adapt: str,
    authorize: str,
    *,
    em_override: bool = False,
) -> Any:
    """Deny record for one leg. ``reason`` is the EM text verbatim (``em_text``);
    ``offer``/``adapt`` are the typed alternative and ``authorize`` names what
    the subagent's escalation must get approved. Only an EM-reachable leg
    (``em_override``) carries the Override member."""
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        EscalationRoute,
        Override,
    )

    members: Tuple[Any, ...] = (
        AdaptableOffer(template=offer, what_to_adapt=adapt),
        EscalationRoute(report_what="the test run you need", authorize_what=authorize),
    )
    if em_override:
        members += (Override(env_var=_OVERRIDE_ENV_VAR),)
    return AlternativeRecord(
        verdict_kind="deny",
        guard_name="check-test-suite-invocation",
        summary=reason,
        members=members,
        em_text=reason,
    )


def _scoped_run_offer(detected: str = "") -> str:
    if detected in _JS_SUBSTRING_RUNNERS:
        return "npx %s <test files or folders you touched>" % _js_run_word(detected)
    return _remedy("scoped-run-offer")


def _js_run_word(detected: str) -> str:
    return "vitest run" if detected == "vitest" else detected


_JS_PACKAGE_OFFER = "  in another package: pnpm -C <its folder> exec vitest run <the same targets>\n"


def _js_folder_offer(detected: str) -> str:
    return _JS_PACKAGE_OFFER + ("  npx %s <test files, or folders with at most %d test files together>\n"
            % (_js_run_word(detected), _DIR_TEST_FILE_THRESHOLD))


def _deny_reason_subagent(
    detected: str,
    cmd_safe: str,
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> str:
    """Identity-leg deny text.

    Cut (2026-08-03, guard message-size discipline C8): compressed from
    ~950 to ~200 measured prose bytes. The indented block below carries the
    scoped alternatives, the override note, AND the detected/command
    diagnostic in one un-broken (no blank-line) run following the
    ``instead`` cue -- ``_message_size``'s cue-window exemption (same
    mechanism ``_alternative_liveness`` already ships) treats every
    indented line in that run as an offered alternative, not prose, so
    none of it is paid out of the 220-byte prose cap. Only the two free-
    standing sentences (why, and the anti-evasion note) are real prose.
    Switches the override pointer from a hand-written ``NAME=1`` to
    ``operator_override_note`` in the same edit (dud-offer fix -- the raw
    form never told a reader it is unreachable mid-session); safe here
    since the pointer sits inside the same exempt run, so this is not a
    net regression against ``test_deny_text_reachable_override.py``'s
    ``_KNOWN_UNFIXED_SITES`` note, it is exactly the fix that note invites
    a future dispatch to make.
    """
    package_script_note = (
        _PACKAGE_SCRIPT_OFFER if _is_package_script_label(detected) else ""
    )
    _override_line = ""
    return (
        "Full-suite subagent runs are denied (concurrency). Use instead:\n"
        + (_js_folder_offer(detected) + _subagent_test_runner_offer() if detected in _JS_SUBSTRING_RUNNERS
           else _subagent_test_runner_offer(str((payload or {}).get("agent_type") or "")))
        + _override_line
        + "  Detected: %s\n"
        "  Command:  %s\n\n"
        "Reshaping the command text does not bypass this.%s"
    ) % (detected, cmd_safe, package_script_note)


_WITH_SUITE_MUTEX_BASENAMES = frozenset({
    "with-suite-mutex", "with-suite-mutex.cmd", "with-suite-mutex.ps1",
})


def _command_wrapped_in_suite_mutex(
    cmd: str,
    dialect: Optional[_Dialect],
    testpaths: Sequence[str],
    cwd: Optional[str],
    configured: Sequence["ConfiguredCmd"],
) -> bool:
    """Does the SUITE-SHAPED segment of ``cmd`` -- the one that actually
    invokes the runner -- route through ``with-suite-mutex``?

    The former implementation asked "does ANY
    segment of this chained command start with ``with-suite-mutex``", which
    a decoy leg satisfies for free: ``with-suite-mutex -- true &&
    python -m pytest`` wrapped a no-op ``true`` while the real ``pytest``
    invocation two segments over ran completely bare and held no mutex --
    the exact hazard the WRAPPER leg exists to close, reopened by a
    predicate that could be satisfied by a segment that was never the suite
    invocation at all. Fixed by tying the wrapper check to the SAME
    per-segment suite-shape classification ``check()`` already runs
    (``_classify_tokens`` per segment, falling back to
    ``_matches_configured_cmd`` containment for a chained configured
    command whose tiers only match as a whole set) rather than a bare
    ``with-suite-mutex`` token-presence scan: every segment identified as
    suite-shaped must itself be wrapped, not merely coexist in a command
    that has a wrapped segment somewhere.

    A legitimately chained command (``cd x && with-suite-mutex --
    pytest ...``) still passes: ``cd x`` never classifies as suite-shaped
    so it is not required to be wrapped, and the ``pytest`` segment is both
    suite-shaped and wrapped.

    Fails CLOSED on ambiguity, never open: a chained configured command that
    only matches as a whole segment-SET (no individual segment classifies
    alone) requires every one of its segments to be wrapped.
    """
    stripped_segments: List[List[str]] = []
    wrapped_flags: List[bool] = []
    suite_shaped_flags: List[bool] = []
    raw_segments, raw_joiners, bash_leg = _raw_unbound_segment_argvs(cmd, dialect)
    segments, joiners, held_flags = _expand_segments_held(raw_segments, raw_joiners)
    all_variants = (
        bind_literal_iterations(segments, joiners) if bash_leg else [[seg] for seg in segments]
    )
    for variants, held in zip(all_variants, held_flags):
        stripped, seg_detected = _judge_variants(variants, testpaths, cwd)
        if not stripped:
            continue
        wrapped = held or _starts_with_suite_mutex(variants[0])
        stripped_segments.append(stripped)
        wrapped_flags.append(wrapped)
        suite_shaped_flags.append(seg_detected is not None)

    suite_flags = [
        shaped or _matches_configured_cmd([seg], configured) is not None
        for seg, shaped in zip(stripped_segments, suite_shaped_flags)
    ]

    if any(suite_flags):
        return all(w for w, s in zip(wrapped_flags, suite_flags) if s)

    if stripped_segments and _matches_configured_cmd(stripped_segments, configured) is not None:
        return all(wrapped_flags)

    return False


def _first_unwrapped_suite_segment(
    cmd: str,
    dialect: Optional[_Dialect],
    testpaths: Sequence[str],
    cwd: Optional[str],
) -> Optional[str]:
    """The first suite-shaped segment of ``cmd`` that no ``with-suite-mutex`` holds, shell-quoted; None when there is none."""
    raw_segments, raw_joiners, bash_leg = _raw_unbound_segment_argvs(cmd, dialect)
    segments, joiners, held_flags = _expand_segments_held(raw_segments, raw_joiners)
    all_variants = (
        bind_literal_iterations(segments, joiners) if bash_leg else [[seg] for seg in segments]
    )
    for variants, held in zip(all_variants, held_flags):
        stripped, seg_detected = _judge_variants(variants, testpaths, cwd)
        if stripped and seg_detected is not None and not (held or _starts_with_suite_mutex(variants[0])):
            return " ".join(shlex.quote(tok) for tok in stripped)
    return None


_MUTEX_VALUE_FLAGS = frozenset({"--owner-label", "--collection", "--max-runtime", "--wait-timeout"})


def _mutex_flags_include(flag_tokens: Sequence[str], wanted: str) -> bool:
    """Walk the wrapper's own flags as ``with-suite-mutex``'s ``_parse_args`` does.

    A space-separated ``--owner-label``/``--collection``/``--max-runtime``/
    ``--wait-timeout`` consumes the next token as its value, so a ``wanted``
    flag in value position is not the flag.
    """
    i = 0
    n = len(flag_tokens)
    while i < n:
        tok = flag_tokens[i]
        if tok == wanted:
            return True
        i += 2 if tok in _MUTEX_VALUE_FLAGS else 1
    return False


def _mutex_flags_include_reuse_fresh(flag_tokens: Sequence[str]) -> bool:
    return _mutex_flags_include(flag_tokens, "--reuse-fresh")


def _mutex_flags_include_wait(flag_tokens: Sequence[str]) -> bool:
    return _mutex_flags_include(flag_tokens, "--wait")


def _command_is_reuse_fresh_wrapped(
    cmd: str,
    dialect: Optional[_Dialect],
    testpaths: Sequence[str],
    cwd: Optional[str],
    configured: Sequence["ConfiguredCmd"],
) -> bool:
    """True only when every suite-shaped segment is a ``with-suite-mutex``
    invocation carrying ``--reuse-fresh`` or ``--wait`` as a flag (before its
    first ``--``); ``--wait`` is the remedy the mutex refusal recommends.

    Such a segment is deferred past the grant and mutex legs: the wrapper's
    miss path enforces the tier-U gate and refuses while the mutex is held.
    Fails CLOSED on a chained decoy, a flag after ``--``, or a flag consumed
    as another flag's value.
    """
    stripped_segments: List[List[str]] = []
    reuse_flags: List[bool] = []
    suite_shaped_flags: List[bool] = []
    for variants in _segment_argv_variants(cmd, dialect):
        stripped, seg_detected = _judge_variants(variants, testpaths, cwd)
        if not stripped:
            continue
        raw_argv = variants[0]
        idx = 0
        n = len(raw_argv)
        while idx < n and _ENV_ASSIGN_RE.match(raw_argv[idx]):
            idx += 1
        reuse = False
        if idx < n and _base(raw_argv[idx]).lower() in _WITH_SUITE_MUTEX_BASENAMES:
            rest = list(raw_argv[idx + 1:])
            flags = rest[: rest.index("--")] if "--" in rest else rest
            reuse = _mutex_flags_include_reuse_fresh(flags) or _mutex_flags_include_wait(flags)
        stripped_segments.append(stripped)
        reuse_flags.append(reuse)
        suite_shaped_flags.append(seg_detected is not None)

    suite_flags = [
        shaped or _matches_configured_cmd([seg], configured) is not None
        for seg, shaped in zip(stripped_segments, suite_shaped_flags)
    ]
    if any(suite_flags):
        return all(r for r, s in zip(reuse_flags, suite_flags) if s)
    if stripped_segments and _matches_configured_cmd(stripped_segments, configured) is not None:
        return all(reuse_flags)
    return False


def _deny_reason_wrapper_required(
    detected: str, cmd_safe: str, cloud_box: bool = False, bare_segment: Optional[str] = None
) -> str:
    """WRAPPER-leg deny text -- a granted Tier-U/F command that does not
    route through ``with-suite-mutex`` and so would hold no mutex while it
    runs. Names the wrapped form of the caller's OWN command so the fix is a
    copy-paste, matching the register/length of the sibling deny texts in
    this module. A command already led by ``with-suite-mutex`` (a decoy leg
    holding it while the suite segment runs bare) is never prefixed a second
    time; the remedy wraps `bare_segment`, the suite segment no mutex holds."""
    if _starts_with_suite_mutex(_tokens(cmd_safe.strip())):
        wrapped = bare_segment or "<the suite segment of your command>"
    else:
        wrapped = cmd_safe
    return (
        "Route this through the suite mutex so no other run overlaps "
        "yours:\n"
        "  %s\n\n"
        "%s must actually HOLD the machine-wide "
        "test mutex while it runs; a bare invocation holds nothing.\n\n"
        "  Detected: %s\n"
        "  Command:  %s"
    ) % (
        _remedy("wrapper-required", command=wrapped),
        "A suite command" if cloud_box else "A granted Tier-U/F command",
        detected,
        cmd_safe,
    )


_WITH_TIER_T_SLOT_BASENAMES = frozenset({
    "with-tier-t-slot", "with-tier-t-slot.cmd", "with-tier-t-slot.ps1",
})


def _command_wrapped_in_tier_t_slot(
    cmd: str,
    dialect: Optional[_Dialect],
) -> bool:
    """Does every RUNNER-INVOKING segment of ``cmd`` route through
    ``with-tier-t-slot``?

    Per-segment by construction, for the same reason
    ``_command_wrapped_in_suite_mutex`` is: a decoy leg
    (``with-tier-t-slot -- true && python -m pytest x.py``) would otherwise
    satisfy a bare token-presence scan while the real run took no slot. The
    predicate that matters is "the segment that spawns the runner is the
    segment that is wrapped", never "the wrapper appears somewhere".

    Keyed on ``_runner_recognized`` rather than on suite-shape: this leg's
    subject is precisely the command that is NOT suite-shaped (a scoped
    Tier-T run), so the suite classifiers all return nothing for it and only
    the runner-recognition predicate can see it at all.

    Returns True when no segment invokes a runner — a command with nothing to
    bound is trivially compliant, and this leg must never deny something it
    is not the control for.
    """
    runner_segments = 0
    wrapped_runner_segments = 0
    for raw_argv in _segment_argvs(cmd, dialect):
        idx = 0
        n = len(raw_argv)
        while idx < n and _ENV_ASSIGN_RE.match(raw_argv[idx]):
            idx += 1
        wrapped = idx < n and _base(raw_argv[idx]).lower() in _WITH_TIER_T_SLOT_BASENAMES
        stripped = _strip_command_prefix(raw_argv)
        if not stripped or not _runner_recognized(stripped):
            continue
        runner_segments += 1
        if wrapped:
            wrapped_runner_segments += 1
    return runner_segments == wrapped_runner_segments


def _tier_t_slot_verdict(
    cmd: str,
    dialect: Optional[_Dialect],
    segments_argv: Sequence[Sequence[str]],
    advisory: str = "",
) -> Any:
    """The slot rewrite for a scoped run; ``advisory`` (the opaque-path advice) rides on its note."""
    if not any(_runner_recognized(list(argv)) for argv in segments_argv):
        return None
    from coordinator_core.guard_messages.alternative_record import ReadyCommand

    cmd_safe = _sanitize(cmd)
    taken, cap = _tier_t_occupancy()
    wrapped = "with-tier-t-slot -- %s" % cmd.strip()

    note = (
        "Routed through the Tier-T slot semaphore (%d/%d slots taken). Your "
        "command is unchanged and still runs; it now takes one of %d slots on "
        "this box and waits if none is free.\n\n"
        "Nothing is being refused and there is nothing to ask for. A single "
        "scoped run is cheap -- it is hundreds at once that took this box down "
        "on 2026-09-20, without any one of them being wrong."
    ) % (taken, cap, cap)
    if advisory:
        note += "\n\n" + advisory

    if len(segments_argv) == 1:
        return _allow_rewrite_record(
            "check-test-suite-invocation", wrapped, note, em_text=note
        )

    msg = (
        "Run this through the Tier-T slot semaphore so the box can bound how "
        "many scoped runs execute at once:\n"
        "  with-tier-t-slot -- <the test segment of your command>\n\n"
        "Not applied automatically here: your command chains several segments, "
        "and rewriting it whole would mean reconstructing a chain this guard "
        "did not parse. Allowed as-is.\n\n"
        "  Slots:   %d/%d taken\n"
        "  Command: %s" % (taken, cap, cmd_safe)
    )
    if advisory:
        msg += "\n\n" + advisory
    return _advisory_record(
        "check-test-suite-invocation",
        msg,
        (ReadyCommand(text="with-tier-t-slot -- <the test segment of your command>"),),
        em_text=msg,
    )


def _tier_t_occupancy() -> Tuple[int, int]:
    """``(taken, K)`` for the advisory text, without ``occupancy()``'s CPU-load sample.

    ``slot_cap`` reads total RAM and logical CPUs only, so K comes from the memory reader alone;
    the held count scans the same slot lock paths ``occupancy()`` scans.
    """
    try:
        from coordinator_core.benchmarks.concurrency_probe import compute_measured_cap
        from coordinator_core.telemetry import host_sampler
        from coordinator_core.testing import suite_mutex, tier_t_slots

        total_mb = host_sampler.avail_mb()[1]
        cap = compute_measured_cap(total_mb / 1024.0, 0.5, os.cpu_count() or 1) if total_mb else 1
        probe = getattr(tier_t_slots, "_holder_of", None) or (lambda p: suite_mutex.holder(path=p))
        taken = 0
        slots_dir = tier_t_slots.slots_dir()
        if slots_dir.is_dir():
            for index in range(max(cap, getattr(tier_t_slots, "_MEASURED_SLOT_CEILING", 64))):
                path = slots_dir / ("slot-%d.lock" % index)
                if path.is_dir() and probe(path) is not None:
                    taken += 1
        return taken, cap
    except Exception:
        return 0, 0


def _deny_reason_mutex(detected: str, cmd_safe: str, holder: Dict[str, Any]) -> str:
    return (
        "Wait for the in-flight suite run, or scope this to what you touched "
        "in the meantime:\n"
        + _scoped_alternatives_block(detected) + "\n"
        "A suite run already holds this worktree's test lock (or the legacy "
        "machine-wide lock) — one at a time per worktree. Concurrent runs in "
        "one tree do not merely cost wall-clock; they produce untrustworthy "
        "output (mid-edit reads, and write-lock contention that aborts the "
        "pytest process outright). Runs in other worktrees are not held back.\n\n"
        "  Held by: pid %s | owner %s | started %s\n"
        "  Holding command: %s\n\n"
        "Block until it releases (this passes the guards; a pid poll does not), "
        "then re-run:\n"
        "  %s\n\n"
        "  Detected: %s\n"
        "  Command:  %s\n\n"
        "%s\n\n"
        "Override (rare-use — read the guard source before invoking):\n"
        "  %s=1" % (
            holder.get("pid", "?"), holder.get("owner", "?"),
            holder.get("started_at", "?"), holder.get("cmd", "?"),
            _remedy("mutex-wait"), detected, cmd_safe, _ANTI_EVASION, _OVERRIDE_ENV_VAR,
        )
    )


_GRANT_DETAIL_POINTER = "this guard's own GRANT-leg doctrine (no wiki page yet)"


def _resolved_sid_for_diagnosis() -> Optional[str]:
    try:
        from coordinator_core.session import core as _session_core

        return _session_core.resolve_session_id(None)
    except Exception:
        return None


def _ungranted_record_failing_gate(
    record: Dict[str, Any], resolved_sid: Optional[str], cwd: Optional[str]
) -> str:
    try:
        from coordinator_core.session import grant as _grant

        granted_by = record.get("granted_by")
        if granted_by not in _grant._VALID_GRANTED_BY:
            return (
                "granted_by is %r, which is not a granter this engine "
                "recognises" % (granted_by,)
            )
        ceremony = record.get("ceremony")
        if granted_by == "ceremony" and not ceremony:
            return "granted_by is 'ceremony' but the record names no ceremony"
        if granted_by == "pm" and ceremony:
            return "granted_by is 'pm' but the record also names a ceremony"
        stored = record.get("session_id")
        if stored != resolved_sid:
            return (
                "the grant was written for a different session than this "
                "guard process resolved -- writer/reader disagreement, an "
                "engine defect"
            )
        from coordinator_core.session import liveness as _liveness

        if not _liveness.session_live(resolved_sid or "", cwd):
            return (
                "the sids match, but the session that minted this grant no "
                "longer reads live -- mint a new grant"
            )
        return (
            "no gate this guard mirrors rejected it, so the authorization "
            "path has a gate this text does not know about -- report this line"
        )
    except Exception:
        return "undetermined (the diagnostic itself failed; the deny stands)"


def _group_em_grant_line() -> str:
    """Remedy line naming the group-em-grant route this box can actually use.

    The bare same-box form only when a live Group EM holds this box; otherwise the
    ``<box_id>:<session>`` form a Group EM on another box runs. Any read error reads cross-box.
    """
    box_id = "local"
    live = False
    try:
        from coordinator_core.group_em import box_registry, nomination

        box_id = box_registry.local_box_id()
        holder = nomination.box_holder()
        live = bool(holder and holder.get("live"))
    except Exception:
        live = False
    if live:  # same-box route
        return (
            "\nOr the live Group EM runs: "
            "tier-u-grant-cli group-em-grant <session> \"<reason>\""
        )
    return (
        "\nOr a Group EM runs, on its own box: "
        "tier-u-grant-cli group-em-grant %s:<session> \"<reason>\"" % box_id
    )


def _deny_reason_grant(
    detected: str,
    cmd_safe: str,
    *,
    is_tie: bool = False,
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
    ungranted_record: Optional[Dict[str, Any]] = None,
    ungranted_cwd: Optional[str] = None,
) -> str:
    """Deny text for the grant leg. ``is_tie`` marks a repo whose configured
    ``fast_test_cmd`` and ``full_test_cmd`` resolved to the identical command
    string -- for such a repo the ``fast_test_cmd`` remediation route was
    ALREADY unreachable by construction even before the 2026-08-04 flip (the
    same string also satisfies ``full_test_cmd``, which the tie-break in
    ``_classify_command_core`` always prefers). See module docstring negative
    spec and DR-088
    (docs/decisions/DR-088-test-breadth-ladder-tiered-invocation-authority.md)
    for why the tie itself still classifies Tier U rather than downgrading to
    Tier F.

    Cut (2026-07-30, PM ruling): this text used to inline the ceremony-by-
    ceremony grant enumeration, the no-implicit-grant command list, the
    session-scope/liveness paragraph, and the authority-vs-resource-control
    aside -- all doctrine an agent reads but cannot act on at decision time.
    That content now lives behind `_GRANT_DETAIL_POINTER`; what stays inline
    is exactly what a caller needs to either avoid Tier U or clear it.

    Cut again (2026-07-30, word-budget ruling): the tie case used to share
    the non-tie lede ("run the fast suite (ungated), or get a grant") and
    then RETRACT the fast-suite half in a follow-on sentence once ``is_tie``
    was known -- the tie caller was offered a door and then told it was
    walled up, paying for both the offer and the retraction. The tie branch
    below is a SEPARATE lede that never offers the unreachable route in the
    first place, so there is nothing to retract: the "no Tier-F escape" fact
    is the lede's own shape, not a correction bolted on after it.

    Fixed (2026-07-30, dud-offer memo): both branches used to end with a
    hand-written ``"Override (rare-use ...):\\n  %s=1"`` clause naming
    ``_OVERRIDE_ENV_VAR`` with no indication it is PRE-LAUNCH-ONLY -- an
    agent reading the deny mid-session could and would try to set it from
    inside the session, where it structurally cannot reach this guard's
    ``os.environ`` (the PreToolUse hook is a fresh subprocess per event; see
    ``tests/test_override_unreachability_boundary.py``). Both branches now
    route through ``operator_override_note``, the one builder that carries
    that constraint.

    The tie branch briefly dropped its own ``Grant detail: %s`` line to
    absorb the helper's extra words and hold a <=45-word ceiling. That was
    reverted the same day: the ceiling was a target for cutting PROSE, and
    the pointer is not prose -- it is the only route a tie caller has to the
    grant doctrine this function deliberately stopped inlining. Removing it
    does not move that content behind a pointer, it deletes it for tie
    repos. NEGATIVE SPEC -- do not re-drop this line (or the non-tie
    branch's own ``Full grant detail (...): %s`` line, its equivalent) to
    reclaim word/byte budget.

    Fixed AGAIN (2026-08-04, PM ruling tier-f-is-grant-gated C3, the SECOND
    dud-offer this function has shipped): the non-tie branch used to name
    ``<the repo's configured fast_test_cmd> -- Tier F, ungated by this leg``
    (local ``fast_route``) as an alternative to a grant. After C1/C2 of that
    plan, the grant leg fires on a Tier-F match too, so that line went false
    for EVERY repo the moment the flip landed -- not only the Tier-F path
    this function's tie branch already special-cased, but the highest-
    traffic refusal in the fleet (the plain Tier-U, non-tie deny). Both
    branches now lead with the grant ask and never name the fast suite as an
    escape route; there is no live Tier-F (or Tier-U) route left to offer,
    per the PM's 2026-08-04 ruling that the grant ask itself is the escape
    hatch (no companion declaration-based exit was built -- see this
    module's ``check()``). Both branches also now name WHO supplies the
    grant command's quoted argument: the PM's own verbatim utterance is the
    input the caller quotes, not a phrase the calling agent invents on its
    own authority.

    Whether ``is_tie`` still earns its keyword-only parameter, decided
    explicitly rather than left implicit: YES, but only for the lede's
    opening clause. Once the dead fast-suite offer is gone from both
    branches, the two ledes converge on the same substance ("ask for a
    grant, or run only what you touched") -- ``is_tie`` no longer changes
    WHAT is offered, only whether the caller is additionally told that no
    Tier-F route ever existed for this repo (true and worth stating once,
    not restated in the non-tie case where the fast route was never claimed
    to be reachable in the first place). Collapsing the two branches
    entirely would lose that one true, tie-specific fact; keeping the
    parameter for a one-clause difference is worth the second small
    function body.

    Trimmed and then re-budgeted (2026-08-04, C3): the tie branch's lede
    rendered 66 words, 14 over the then-52-word ceiling
    (``tests/test_deny_text_reachable_override.py``). Both halves of that
    overshoot were resolved the way this docstring's ordered rule requires,
    prose first and the number last.

    PROSE went first: the parenthetical naming who supplies the quoted
    argument is gone, because the ``tier-u-grant-cli grant pm "<verbatim PM
    utterance>"`` example line already shows it structurally and "get the
    PM's ... grant" already names the source -- the fact survives without
    being said twice.

    The number went second, and only after a wrong turn worth recording:
    the remaining overshoot was first bought by deleting the node-id and
    ``-k`` example lines, leaving one worked example rather than three.
    That fit 51/52 without touching the ceiling, and it was the WRONG
    trade -- the third time this function has been asked to pay a budget in
    offers. A tie caller refused mid-session needs the node-id and ``-k``
    forms precisely because the whole point of the refusal is "run
    something narrower than what you just tried," and one file-path example
    does not teach narrower-than-a-file. They are offers the reader can
    take, so the ordered rule below puts them above the number. Both were
    restored and the ceiling was raised deliberately, 52 -> 58: 56 rendered
    words with two of headroom.

    "Tier-U", "authorization grant", and "No Tier-F escape" stay as LITERAL
    substrings (several ``TestGrantLeg`` cases assert them independent of
    surrounding phrasing) even though the sentence around them was rebuilt.
    """
    _override_note = operator_override_note(_OVERRIDE_ENV_VAR, payload=payload, git_root=git_root)
    if ungranted_record is not None:
        _stored_sid = ungranted_record.get("session_id")
        _granted_by = ungranted_record.get("granted_by")
        _diag_sid = _resolved_sid_for_diagnosis()
        return (
            (
                "A Tier-U grant record exists here but did not authorize this "
                "run -- asking for another will not change that.\n"
                "  grant session_id: %s\n"
                "  granted_by:       %s\n"
                "  this process sid: %s\n\n"
                "  why:              %s\n\n"
                "  Detected: %s\n"
                "  Command:  %s\n\n"
                "Full grant detail: %s"
                % (
                    _stored_sid or "<absent>",
                    _granted_by or "<absent>",
                    _diag_sid or "<unresolvable>",
                    _ungranted_record_failing_gate(
                        ungranted_record, _diag_sid, ungranted_cwd
                    ),
                    detected,
                    cmd_safe,
                    _GRANT_DETAIL_POINTER,
                )
            )
            + ("\n\n%s" % _override_note if _override_note else "")
        )
    if is_tie:
        return (
            (
                "No Tier-F escape -- Tier-U suite run without an authorization grant; "
                "prefer to run what you touched:\n"
                + _scoped_alternatives_block(detected) + "\n"
                "  Detected: %s\n"
                "  Command:  %s\n\n"
                "Grant detail: %s"
                % (detected, cmd_safe, _GRANT_DETAIL_POINTER)
            )
            + _group_em_grant_line()
            + ("\n\n%s" % _override_note if _override_note else "")
        )
    return (
        (
            "Tier-U suite run without an authorization grant; prefer to run only what "
            "you touched:\n"
            + _scoped_alternatives_block(detected) + "\n"
            "  Detected: %s\n"
            "  Command:  %s\n\n"
            "Full grant detail (ceremonies, session scope, authority vs. "
            "resource control): %s"
            % (detected, cmd_safe, _GRANT_DETAIL_POINTER)
        )
        + _group_em_grant_line()
        + ("\n\n%s" % _override_note if _override_note else "")
    )


_PYTEST_HEADS = ("pytest", "py.test")

_GLOB_MAGIC_CHARS = frozenset("*?[")


def _has_glob_magic(path: str) -> bool:
    return any(c in _GLOB_MAGIC_CHARS for c in path)


_PROSE_SLASH_PAIRS = frozenset({
    "and/or", "either/or", "yes/no", "true/false", "on/off", "he/she",
    "pass/fail", "read/write", "input/output", "before/after",
})


def _looks_like_directory_path(norm: str) -> bool:
    """Disk-free directory shape: a separator, no file extension, no glob magic.

    ``norm`` is ``_norm_path`` output. A bare word has no separator and is
    never directory-shaped, which keeps prose tokens out; ``_PROSE_SLASH_PAIRS``
    keeps out the slash-joined prose alternations (``and/or``).
    """
    if norm.lower() in _PROSE_SLASH_PAIRS:
        return False
    if "/" not in norm or _has_glob_magic(norm) or norm.startswith(("http:", "https:")):
        return False
    last = norm.rsplit("/", 1)[-1]
    return bool(last) and "." not in last.lstrip(".") and re.fullmatch(r"[\w.\-/:~]+", norm) is not None


def _pytest_directory_args(segments_argv: Sequence[Sequence[str]],
                           cwd: Optional[str],
                           syntactic: bool = False) -> List[str]:
    """Positional pytest arguments that name a DIRECTORY on disk.

    ``syntactic=True`` (dispatch-brief text only) additionally accepts a
    directory-shaped positional (``_looks_like_directory_path``) when no
    ``cwd`` is given or the path does not exist on disk; the Bash-command
    caller never sets it.

    DR-088 R9 (DoE ruling, 2026-07-28): for a caller carrying a top-level
    ``agent_id``, Tier T is file-and-node-id precision, not directory
    precision. § Decision always defined Tier T as files/directories/node-ids
    *"the caller authored or touched"*; the mechanism enforced path-scoped and
    silently dropped the relevance half. A directory argument is the shape
    that dropped clause was carrying: ``pytest tests/workstate_store/`` from
    an executor that touched three files in it is a run over 87 files the
    caller never touched.

    Node ids (``path::test_name``) are NEVER returned regardless of the
    touched set -- they are bounded to one test by construction, and this is
    what keeps an executor's pre-existing-failure verification legal
    (re-running the one failing test it did not author). Files are likewise
    self-bounding and never returned.

    Deliberately NOT a touched-set intersection: the containment rule ("the
    named directory must contain >=1 file this agent touched") passes
    ``pytest tests/workstate_store/`` for an agent that touched one file in
    it, which does not close the case -- containing a touched file is not the
    same claim as being scoped to touched files. The touched set is read only
    to phrase the alternative in the deny text.

    Glob-expansion closing (2026-08-03, example-retrieval-repo Finding 2, relayed via
    ``cross-repo/inbox/2026-08-03-coordinator-content-repo-em-two-rulings-plan-orphan-
    population-and-dr088-antiscope.md``): this leg was ``os.path.isdir``-keyed
    on the LITERAL positional, so an unexpanded glob (``pytest
    coordinator_core/*/tests``, ``pytest tests/*/``) was never a directory on
    disk and slipped past leg 0 entirely, even though the shell expands it to
    exactly the breadth R9 exists to refuse before pytest ever sees it. A
    positional containing glob metacharacters (``_has_glob_magic`` -- ``*``,
    ``?``, ``[``) is now additionally expanded with ``glob.iglob(...,
    recursive=True)`` relative to ``cwd``; the positional is refused if ANY
    expansion is a directory.

    Two postures decided deliberately here, both pinned by tests:

    - A glob that expands to files ONLY (no directory among the matches) is
      NOT refused. Files are self-bounding by this function's own contract
      (a literal file argument is never returned above), and a glob that
      only ever reaches files makes the identical claim a literal file list
      would -- narrowing the runner-facing grammar of the argument does not
      change what it is scoped to. Widening the file carve-out to its glob
      form is the consistent reading, not a new exception.
    Hot-path cost, measured 2026-08-03 on agent-klabauter at ~4.2k files rather than
    reasoned about: the ``any()`` short-circuits on the first directory match,
    so the realistic patterns cost ~0ms (``coordinator_core/*/tests`` and
    ``**/tests`` both hit immediately). The worst case is a ``**`` pattern
    matching NOTHING -- nothing to short-circuit on, so the generator is drained
    and the whole tree is walked: ~62ms here. That is affordable for a
    ``PreToolUse`` guard on this repo and the walk is bounded by agent-klabauter's own
    size (the guard is inert outside it). A future reader porting this leg to a
    substantially larger tree should re-measure before assuming it still holds
    -- this note exists so that check is possible without re-deriving the cost
    model from scratch.

    - A glob that expands to NOTHING is not refused either -- fail-OPEN,
      mirroring this function's own no-``cwd`` precedent above: a pattern
      that matches zero directories cannot be denied as "the directory
      breadth R9 refuses" because there is no breadth to point at. The
      identity leg still denies any suite-shaped command regardless.

    Node ids and files are still checked with the literal-path fast path
    FIRST (a glob-shaped file argument, e.g. ``test_*.py`` that happens to
    resolve to one file, is not an ``isdir`` match and is not additionally
    globbed unless it also contains a directory-only expansion), so the two
    checks stay strictly additive rather than replacing one another.
    """
    if not cwd and not syntactic:
        return []
    found: List[str] = []
    for argv in segments_argv:
        if not argv:
            continue
        if _base(argv[0]) in _PYTEST_HEADS:
            args: Sequence[str] = argv[1:]
        else:
            module_args = _pytest_module_args(argv)
            if module_args is None:
                continue
            args = module_args
        _scoped, positionals = _walk_pytest_args(args)
        for arg in positionals:
            if "::" in arg:
                continue
            norm = _norm_path(arg.replace("\\", "/"))
            if not norm:
                continue
            if not cwd:
                if _looks_like_directory_path(norm):
                    found.append(arg)
                continue
            try:
                full = os.path.join(cwd, norm)
                if os.path.isdir(full):
                    found.append(arg)
                    continue
                if syntactic and not os.path.exists(full) and _looks_like_directory_path(norm):
                    found.append(arg)
                    continue
            except OSError:
                continue
            if _has_glob_magic(norm):
                try:
                    if any(
                        os.path.isdir(match)
                        for match in glob.iglob(os.path.join(cwd, norm), recursive=True)
                    ):
                        found.append(arg)
                except OSError:
                    continue
    return found


def _pytest_module_args(argv: Sequence[str]) -> Optional[Sequence[str]]:
    base = _base(argv[0])
    if not (base in ("python", "python2", "python3", "py")
            or re.match(r"^python3?\.\d+$", base)):
        return None
    try:
        idx = list(argv).index("-m")
    except ValueError:
        return None
    if idx + 1 >= len(argv):
        return None
    if argv[idx + 1] not in ("pytest", "py.test"):
        return None
    return argv[idx + 2:]


#: pytest's collection-only flag and its short alias (``pytest --help``:
#: ``--collect-only, --co``). Unlike ``_PYTEST_SCOPING_FLAGS`` (a SELECTION
#: signal that a wide positional can still launder into a full-body run, per
#: the 2026-08-14 correction above), collect-only runs no test body at ANY
#: breadth -- there is no full-body-execution shape for it to disguise -- so
#: its presence is read directly off the raw argv rather than threaded
#: through ``_walk_pytest_args``'s positional-breadth override.
_PYTEST_COLLECT_ONLY_FLAGS = frozenset({"--collect-only", "--co"})


_OPAQUE_PATH_CHARS = ("$", "`")

#: Advisory for a pytest path source the guard cannot resolve; the run is judged by its other
#: shape (bare, ``-n auto``, a directory) and is not refused for the opacity alone.
_OPAQUE_PATH_ADVISORY = (
    "A pytest whose test paths come from %s cannot be counted by this guard, so it is allowed "
    "unjudged on its paths. Rewrite it with the test files or node ids named literally, e.g. "
    "`python -m pytest <tests/path/test_x.py::test_name> -q`.\n"
    "  Command:  %s"
)
_OPAQUE_PATH_REWRITE = "python -m pytest <tests/path/test_x.py::test_name> -q"


#: Short flags that always take a separate value; GNU ``-e/-i/-l`` take only an attached optional
#: value, so listing them would swallow the launched command (``xargs -i pytest``).
_XARGS_VALUE_FLAGS = frozenset(
    "-a -E -I -L -n -P -s -d -J -R -S "
    "--arg-file --delimiter --max-args --max-procs --max-chars --max-lines".split()
)


def _xargs_launched_argv(argv: Sequence[str]) -> Sequence[str]:
    """The command ``xargs`` launches: argv past xargs's own options (so ``xargs grep pytest`` is
    a grep, not a pytest launch)."""
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in _XARGS_VALUE_FLAGS else 1
    return argv[i:]


def _opaque_pytest_path_source(segments_argv: Sequence[Sequence[str]]) -> Optional[str]:
    """The first pytest path source this guard cannot count, else None.

    Opaque: a positional carrying ``$``/backtick (command substitution or a variable that
    ``bind_literal_operands`` left unbound), or an ``xargs`` segment that launches pytest.
    A literal path beside the opaque one does not make the run countable.
    """
    for argv in segments_argv:
        if not argv:
            continue
        if _base(argv[0]) == "xargs":
            launched = _xargs_launched_argv(argv)
            if launched and (
                _base(launched[0]) in _PYTEST_HEADS or _pytest_module_args(launched) is not None
            ):
                return "xargs"
            continue
        if _base(argv[0]) in _PYTEST_HEADS:
            args: Sequence[str] = argv[1:]
        else:
            module_args = _pytest_module_args(argv)
            if module_args is None:
                continue
            args = module_args
        for pos in _walk_pytest_args(args)[1]:
            if any(ch in pos for ch in _OPAQUE_PATH_CHARS):
                return pos
    return None


def _is_pytest_collect_only_segment(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    if _base(argv[0]) in _PYTEST_HEADS:
        args: Sequence[str] = argv[1:]
    else:
        module_args = _pytest_module_args(argv)
        if module_args is None:
            return False
        args = module_args
    return any(a.split("=", 1)[0] in _PYTEST_COLLECT_ONLY_FLAGS for a in args)


def _is_node_id(arg: str) -> bool:
    file_part, sep, node = arg.partition("::")
    return bool(sep and node and file_part.endswith(".py"))


def _is_node_id_baseline_rerun(cmd: str, dialect: Optional[_Dialect]) -> bool:
    """A command whose every runner segment is ``baseline-export ... -- pytest <file::node ids>``
    (at least one id, no other positional). Review's failing_at_base measurement; in-process, no spawn."""
    seen = False
    for raw_argv in _segment_argvs(cmd, dialect):
        argv = _strip_command_prefix(raw_argv)
        if not argv or not _runner_recognized(argv):
            continue
        idx = 0
        while idx < len(raw_argv) and _ENV_ASSIGN_RE.match(raw_argv[idx]):
            idx += 1
        if idx >= len(raw_argv) or _base(raw_argv[idx]) not in _BASELINE_EXPORT_BASENAMES:
            return False
        args = argv[1:] if _base(argv[0]) in _PYTEST_HEADS else _pytest_module_args(argv)
        if args is None:
            return False
        _scoped, positionals = _walk_pytest_args(args)
        if not positionals or not all(_is_node_id(p) for p in positionals):
            return False
        seen = True
    return seen


def _agent_touched_test_files(raw_agent_id: str, session_id: str,
                              repo_root: Optional[str]) -> List[str]:
    """This agent's own touched test files, for the R9 deny text's
    better-alternative line. Best-effort on identity/path resolution
    failures (``[]``); the touched-set read itself never raises (C3's
    ``project_live_claims`` contract) and never collapses a degraded
    stream to a hard failure -- see below.

    Reads the agent-keyed sink, ``<hub>/.agents/<canonical_agent_id>/touch-record.jsonl``
    (``<hub>`` = ``session_hub_path.hub_for_common(<git_common_dir>)``), through C3's single
    read seam, ``coordinator_core.session.touch_record.project_live_claims``
    -- never a second, ad hoc parse of that file. The raw agent id is
    canonicalized through the CANONICAL resolver,
    ``coordinator_core.write_guards._subagent_identity._resolve_subagent_identity``
    (imported by ten other guards) -- rather than
    ``track_touched_files``'s own now-retired copy (C7 deletes that module;
    C9 folded its one extra branch, the already-canonical
    ``<name>@session-<short>`` rebuild, into this canonical resolver first so
    this repoint carries zero behavior change).

    This call site is advisory only (it phrases the R9 deny's
    better-alternative line; the deny itself already fired on the directory
    argument alone) so C3's typed failure signal is honored, not
    re-adjudicated, by taking ``TouchProjection.claims`` exactly as the seam
    returns it -- whatever it could decode, including a partial result
    behind a ``degraded=True`` read -- rather than this function inventing
    its own collapse-to-``[]``-on-any-error behavior the way the retired
    direct-file-read implementation did (one bad line used to blank out an
    otherwise-healthy file; the seam isolates the fault per-line/per-file
    instead, so more real signal survives here than before, never less).

    Deliberately NOT falling back to the session-level sink: that set
    belongs to the EM and to other agents, and borrowing it to phrase "the
    tests you touched" would launder exactly the relevance R9 asserts.
    """
    if not raw_agent_id or not repo_root:
        return []
    try:
        from coordinator_core.write_guards._subagent_identity import _resolve_subagent_identity
        from coordinator_core.lifecycle import git_common_dir
        from coordinator_core.session import touch_record

        canonical = _resolve_subagent_identity(raw_agent_id, session_id or "")
        if not canonical:
            return []
        base = git_common_dir(repo_root)
        if base is None:
            return []
        sink = touch_record.sink_path(
            hub_for_common(Path(base)) / ".agents" / canonical
        )
        projection = touch_record.project_live_claims(sink, cwd=repo_root)
    except Exception:
        return []
    out: List[str] = []
    for path in projection.claims:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
            out.append(path)
    return out


def _deny_reason_subagent_directory(
    dir_args: Sequence[str],
    cmd_safe: str,
    touched_tests: Sequence[str],
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> str:
    if touched_tests:
        shown = list(touched_tests)[:5]
        more = len(touched_tests) - len(shown)
        alternative = (
            "Run the test files YOU touched:\n"
            + "".join("  %s\n" % _remedy("subagent-directory-file", file=p) for p in shown)
            + ("  ... and %d more in your touched set\n" % more if more > 0 else "")
        )
    else:
        alternative = (
            "You have touched no test files yet. Name the specific file or "
            "node id you mean:\n"
            "  %s\n"
            "  %s\n"
        ) % (
            _remedy("subagent-directory-file"),
            _remedy("subagent-directory-node", test="test_the_case_you_changed"),
        )
    _override_note = ""
    return (
        alternative
        + "\nA node id is always permitted, touched or not -- re-running the "
        "one test you are investigating is exactly what this leg leaves "
        "open.\n\n"
        "Directory arguments are refused for dispatched agents (DR-088 R9, "
        "2026-07-28). Tier T is defined as the files, directories, or node "
        "ids the caller AUTHORED OR TOUCHED; for a dispatched agent that "
        "resolves to file-and-node-id precision. A directory names the "
        "files you touched plus every file you did not. The top-level EM is "
        "unaffected -- this narrows the subagent rung only.\n\n"
        "If you narrow to the file/node-id command above, report the "
        "substitution in your report back to your dispatcher: the breadth "
        "your brief actually asked for, the file/node-id command you ran "
        "instead, and that this override was not invoked.\n\n"
        "  Directory arg%s: %s\n"
        "  Command:  %s\n\n"
        "%s" % (
            "s" if len(dir_args) > 1 else "",
            ", ".join(dir_args),
            cmd_safe,
            _ANTI_EVASION,
        )
        + ("\n\n%s" % _override_note if _override_note else "")
    )


def _mutex_holder(cwd: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The live holder of the command's own suite resource (its worktree), or of the legacy lock.

    A holder on another worktree is not returned. Never raises: when the resource-keyed read
    fails the legacy machine-wide holder is read instead, and a failure there reads as free.
    """
    try:
        from coordinator_core.testing import suite_mutex
    except Exception:
        return None
    try:
        from coordinator_core.testing import suite_admission

        root = _cheap_repo_root(cwd)
        if root is not None:
            key = suite_admission.resource_key_at_root(root)
        else:
            key = suite_admission.resource_key(Path(cwd or request_cwd.current()))
        holder = suite_admission.holder_for(key)
    except Exception:
        try:
            holder = suite_mutex.holder()
        except Exception:
            return None
    return holder if isinstance(holder, dict) else None


def _matched_tiers(cmd: str, cwd: Optional[str], testpaths: Sequence[str],
                   configured: Sequence[ConfiguredCmd]) -> frozenset:
    return frozenset(
        match.tier
        for match in _classify_command_core(cmd, cwd, testpaths, configured)
    )


def _command_pytest_positionals(segments_argv: Sequence[Sequence[str]]) -> List[str]:
    """Test-target positionals of every pytest segment in ``segments_argv`` (wrapper heads skipped); [] when none."""
    from coordinator_core.bash_guards._heavy_command_class import _pytest_args

    found: List[str] = []
    for argv in segments_argv:
        for start in range(len(argv)):
            args = _pytest_args(argv[start:])
            if args is not None:
                found.extend(_walk_pytest_args(args)[1])
                break
    return found


def _group_em_leg(
    cwd: Optional[str], granted: bool, record: Optional[Dict[str, Any]]
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """The second basis: the live box Group EM's grant naming this session.

    Fail-CLOSED -- an unreadable authority basis never authorizes. A miss returns the
    caller's ``(granted, record)`` so the deny's diagnosis of that grant is unchanged.
    """
    try:
        from coordinator_core.session.suite_authority import group_em_authority

        em = group_em_authority(cwd, repo_root=resolve_git_root(cwd) or cwd)
    except Exception:
        return granted, record
    if em.authorized:
        return True, em.record
    return granted, record


def _scope_narrowed_grant(
    cwd: Optional[str],
    positionals: Sequence[str],
    granted: bool,
    record: Optional[Dict[str, Any]],
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Narrow a live ``(granted, record)`` by a present ``grant_scope`` sidecar (DR-396, narrow-only).

    No sidecar, or no Tier-U grant behind ``granted`` (a group-em basis), is unchanged. An invocation
    outside the scope reads UNGRANTED with the Tier-U record, then meets the group-em leg.
    """
    if not granted:
        return granted, record
    try:
        from coordinator_core.session import grant_scope
    except ImportError:
        return granted, record
    scoped_ok, scoped_record, reason = grant_scope.check_tier_u_grant_scoped(positionals, cwd)
    if scoped_ok or reason == grant_scope.REASON_NO_GRANT:
        return granted, record
    return _group_em_leg(cwd, False, scoped_record)


def _tier_u_grant(cwd: Optional[str]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Does the CALLING session hold a live Tier-U authorization grant?

    Fail-OPEN on infra, narrowly: ONLY an ``ImportError`` (the module
    genuinely doesn't exist -- a partially-landed sibling workstream, same
    shape as ``_mutex_holder``'s missing-module case) degrades to
    ``(True, None)`` (allow). This does NOT mirror ``_mutex_holder``'s
    blanket ``except Exception`` -- that comparison was wrong: a bug in the
    mutex module fails open to a RESOURCE decision (worst case, two suites
    collide, already documented elsewhere as tolerable), but a bug in
    ``check_tier_u_grant`` fails open to an AUTHORITY decision, and
    ``check_tier_u_grant``'s own module docstring states "This function
    never raises" -- so any exception OTHER than ``ImportError`` reaching
    here is a defect in the authority control itself, not infra noise, and
    must surface rather than be silently converted into "the top-level EM
    may run the full suite." This is distinct from (and does not collapse
    into) ``check_tier_u_grant``'s OWN fail-CLOSED discipline on the
    authorization question itself -- an absent/malformed/dead-session grant
    reads UNGRANTED, not "allow" -- see that function's module docstring for
    the same fail-closed-on-authorization/fail-open-on-infra distinction from
    the writer/reader side.
    """
    try:
        from coordinator_core.session import grant
    except ImportError:
        return True, None

    granted, record = grant.check_tier_u_grant(cwd)
    if granted:
        return granted, record
    return _group_em_leg(cwd, granted, record)


def _fast_tier_unscoped_declaration(repo_root: Optional[str]) -> str:
    """This repo's R6 declaration prose, or ``""`` when it declares none.

    Delegates wholesale to
    ``coordinator_core.session.fast_tier_declaration.fast_tier_unscoped_
    declaration`` -- the authority layer's single owner of the R6 key, its
    spelling, and the "what counts as declared" rule. This module holds no
    copy of any of the three: the declaration is an AUTHORITY fact, and
    everything under this file's classification surface answers only "what
    shape is this command" (see the module docstring's negative spec, and
    ``tier_u_gate``'s). What stays HERE is the match test the declaration is
    paired with (``_matches_declared_fast_test_cmd`` below) -- a shape
    question this guard already owns the machinery for, and deliberately a
    different test from the CLI seam's exact-string one, because a
    ``PreToolUse`` hard-deny guard must tolerate quoting/whitespace variance
    in the INVOKED command.

    Imported lazily, matching ``_tier_u_grant``'s and ``_mutex_holder``'s own
    lazy-import discipline for this hot-path guard, and fail-CLOSED to ``""``
    (no declaration) on any import/read failure -- this reader backs an
    AUTHORITY-WIDENING exit (R6), so a failure here must fall through to the
    ordinary Tier-U grant requirement, never silently authorize.
    """
    try:
        from coordinator_core.session.fast_tier_declaration import (
            fast_tier_unscoped_declaration,
        )
    except Exception:
        return ""
    try:
        return fast_tier_unscoped_declaration(repo_root)
    except Exception:
        return ""


def _matches_declared_fast_test_cmd(segments_argv: Sequence[Sequence[str]],
                                    configured: Sequence[ConfiguredCmd]) -> bool:
    """Does the invocation's segment set CONTAIN the repo's configured
    ``fast_test_cmd`` -- token-normalized (``_matches_configured_cmd``,
    quoting-style- and internal-whitespace-insensitive), restricted to the
    ``fast_test_cmd`` tier ONLY (never ``full_test_cmd``)?

    This is the R6 declaration exit's own match test, independent of R1's
    shape-based Tier-U classification: R6 exists PRECISELY for the case
    where a repo's ``fast_test_cmd`` is legitimately unscoped by shape (a
    marker-based fast/full split, this repo's own case), so this deliberately
    does NOT consult ``generic``/``_classify_tokens`` the way
    ``_classify_command_core``'s ``cfg_tier == "fast_test_cmd"`` branch does
    -- that branch answers "what tier does this shape get by default"; this
    answers "is this literally the declared string," which is all R6's
    authority exit needs.

    A
    CHAINED invocation (``;``/``&&``/``|``) whose first segment is the bare
    declared ``fast_test_cmd`` and whose second segment is a DIFFERENT,
    scoped segment (e.g. this repo's own configured ``fast_test_cmd`` with a
    test path appended, Tier F) used to discharge the WHOLE chain: R6's
    declaration only ever checked that every DECLARED segment appears
    somewhere in the invocation, never that the invocation carries nothing
    ELSE. That let an extra Tier-F (or, pre-dating this diff, Tier-U
    full-suite) segment ride along for free on the declaration, with zero
    grant on disk -- exactly the by-omission escape hatch the PM's
    2026-08-04 ruling forbade, one level down in this pre-existing
    containment gap rather than in the branch guard added for that ruling.
    Closed at the shared root, ``_cfg_segments_satisfied``'s ``exact``
    branch (see its own docstring): the declaration's segment set must now
    equal the invocation's segment set, not merely be contained by it, so
    a legitimately chained declared command (both its OWN segments
    declared together) still passes, but a chain smuggling in a segment
    the declaration never named -- Tier F or, pre-dating this diff, a
    Tier-U full-suite segment -- no longer does.
    """
    fast_only = [c for c in configured if c.tier == "fast_test_cmd"]
    # ``exact=True``, deliberately NOT the containment default the
    # classification legs use. Those legs answer "is this invocation at
    # least the configured breadth" -- a superset still runs the whole
    # suite, so it is classified as that tier. This is an AUTHORITY exit,
    # and it discharges the Tier-U gate for exactly the declared string:
    # ``<fast_test_cmd> --extra-unscoped-thing`` is a command the repo never
    # declared, so the declaration cannot speak for it and it stays denied.
    return _matches_configured_cmd(segments_argv, fast_only, exact=True) is not None


def _caller_is_subagent(payload: Dict[str, Any]) -> bool:
    """Fail-CLOSED caller identity: any subagent-shaped signal counts.

    ``agent_id`` presence stays the primary key (see the module docstring), but
    a call whose payload lacks it while carrying ``agent_type`` or a
    ``transcript_path`` under a ``subagents`` directory is a dispatched caller
    too -- reading only ``agent_id`` let a first call through as the EM. A
    non-string truthy ``agent_id`` is unparseable, never "absent".
    """
    raw = payload.get("agent_id")
    if isinstance(raw, str):
        if raw.strip():
            return True
    elif raw:
        return True
    agent_type = payload.get("agent_type")
    if isinstance(agent_type, str):
        if agent_type.strip():
            return True
    elif agent_type:
        return True
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str):
        parts = transcript.replace("\\", "/").split("/")
        if "subagents" in parts[:-1]:
            return True
    return False


def _is_cloud_box(payload: Dict[str, Any]) -> bool:
    """Cloud-box basis (marker AND cloud machine rung); discharges authority only."""
    from coordinator_core.session.suite_authority import cloud_box_basis

    env = payload.get("env")
    return cloud_box_basis(env if isinstance(env, dict) else None) is not None


_SUITE_CLI_NAMES = frozenset({
    "validate-fast-and-packageability", "workday-complete-step1-validate",
})
_SUITE_CLI_PREFILTER_RE = re.compile(
    r"validate-fast-and-packageability|workday-complete-step1-validate"
)
_SUITE_CLI_SUFFIXES = (".py", ".cmd", ".ps1")
_GROUP_EM_ISSUE_PREFILTER_RE = re.compile(r"tier-u-grant-cli.*group-em-grant")


def _invokes_group_em_grant(cmd: str, dialect: Optional[_Dialect]) -> bool:
    """Does a segment run ``tier-u-grant-cli group-em-grant`` (directly, or as an
    interpreter's script)?"""
    for raw_argv in _segment_argvs(cmd, dialect):
        argv = _strip_command_prefix(raw_argv)
        if not argv:
            continue
        toks = argv
        if _base(argv[0]).lower().startswith(("python", "py", "pwsh", "powershell")):
            toks = [t for t in argv[1:] if not t.startswith("-")]
        if not toks:
            continue
        name = _base(toks[0])
        for suffix in _SUITE_CLI_SUFFIXES:
            if name.lower().endswith(suffix):
                name = name[: -len(suffix)]
                break
        if name == "tier-u-grant-cli" and len(toks) > 1 and toks[1] == "group-em-grant":
            return True
    return False


def _is_suite_cli_token(token: str) -> bool:
    name = _base(token)
    for suffix in _SUITE_CLI_SUFFIXES:
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name in _SUITE_CLI_NAMES


def _invokes_suite_cli(cmd: str, dialect: Optional[_Dialect]) -> Optional[str]:
    """Name of a suite-running CLI this command invokes as a segment head
    (directly, or as the script of a python/py/pwsh interpreter), else None."""
    for raw_argv in _segment_argvs(cmd, dialect):
        argv = _strip_command_prefix(raw_argv)
        if not argv:
            continue
        head = _base(argv[0]).lower()
        if _is_suite_cli_token(argv[0]):
            return _base(argv[0])
        if head.startswith(("python", "py", "pwsh", "powershell")):
            for tok in argv[1:]:
                if tok.startswith("-"):
                    continue
                if _is_suite_cli_token(tok):
                    return _base(tok)
                break
    return None



def _pytest_argvs(segments_argv: Sequence[Sequence[str]]) -> List[List[str]]:
    """The segments that run pytest as their command (`pytest ...`, `python -m pytest ...`)."""
    from coordinator_core.bash_guards._heavy_command_class import _pytest_args

    return [list(argv) for argv in segments_argv if _pytest_args(argv) is not None]


_EXECUTOR_TYPE = "coordinator:executor"


def _runs_name_only_test_files(pytest_argvs: Sequence[Sequence[str]]) -> bool:
    """True when every pytest invocation names at least one target and each target is a ``.py`` file
    or node id. A workflow-phase executor carries no ``agent_type``; this is the shape of its own
    row-gate run, which the scope leg then bounds like the executor's."""
    from coordinator_core.bash_guards._heavy_command_class import _pytest_targets
    from coordinator_core.bash_guards._test_run_admission import _pytest_arg_list, _unquote

    for argv in pytest_argvs:
        targets = [_unquote(t) for t in _pytest_targets(_pytest_arg_list(argv))]
        if not targets or not all(t.split("::", 1)[0].lower().endswith(".py") for t in targets):
            return False
    return True


def _test_run_refusal(
    payload: Dict[str, Any],
    pytest_argvs: Sequence[Sequence[str]],
    cwd: Optional[str],
    is_subagent: bool,
    cmd: str = "",
) -> Optional[Any]:
    """The deny record when the shared test-run verdict refuses this pytest run, else None."""
    from coordinator_core.bash_guards._test_run_admission import test_run_verdict

    if (
        is_subagent
        and not payload.get("agent_type")
        and not re.search(r"\bstart-process\b", cmd, re.IGNORECASE)
        and _runs_name_only_test_files(pytest_argvs)
    ):
        payload = {**payload, "agent_type": _EXECUTOR_TYPE}
    verdict = test_run_verdict(payload, pytest_argvs, cwd or request_cwd.current(), is_subagent=is_subagent)
    if verdict.allowed:
        return None
    return _deny(
        "%s -- %s" % (verdict.fact, verdict.remedy),
        _scoped_run_offer(), "the test path", "a test run",
        em_override=not is_subagent,
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    token = _STRICT_DIRS.set(not _caller_is_subagent(payload))
    try:
        return _check_core(payload)
    finally:
        _STRICT_DIRS.reset(token)


def _check_core(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    # Read the override off the PER-CALL payload, not this process's environ.
    # Ambient was correct only while every guard evaluation was a fresh child of
    # the caller's own shell. It is not: `warm/hook_http.py :: evaluate_cold`
    # runs this chain inside DoE's resident forwarder, and the warm rung runs it
    # inside the resident server -- both environs belong to whoever spawned them.
    # Ambient there fails in both directions at once: a caller's legitimate
    # pre-launch override is invisible, and whatever the resident process started
    # under disarms this guard for every session on the box. `_override`'s own
    # docstring (C14c, `32d5224ed`) is the canonical statement of that hazard; it
    # falls back to `os.environ` when the payload carries no `env`, so every
    # direct/test call site is unchanged. Imported lazily: the dispatcher has
    # already loaded that module in-process by the time any guard runs, so this
    # costs a dict lookup, and a module-scope import would pull it in for the
    # standalone-import callers that do not need it.
    from coordinator_core.bash_guards.dispatch_checks import _override

    raw_agent_id = payload.get("agent_id")
    is_subagent = _caller_is_subagent(payload)

    # No override reaches a subagent: only the EM's operator may disarm.
    if not is_subagent and _override(_OVERRIDE_ENV_VAR, payload=payload):
        return None

    # Widened alongside ``MATCHERS`` (see that constant's comment): a
    # PowerShell-tool payload is classified exactly as a Bash-tool one is --
    # both dialects carry their command text in the same ``tool_input.
    # command`` key (confirmed against the sibling multi-tool guards
    # ``block_approval_sentinel_creation.check`` and
    # ``block_reviewer_bash_outside_allowlist.check``), so no separate
    # extraction path is needed here.
    if payload.get("tool_name") not in MATCHERS:
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cmd = tool_input.get("command")
    if not isinstance(cmd, str) or not cmd:
        return None

    cwd = payload.get("cwd")
    cwd = cwd if isinstance(cwd, str) and cwd else None

    if is_subagent and _SUITE_CLI_PREFILTER_RE.search(cmd):
        cli = _invokes_suite_cli(cmd, _dialect_from_tool_name(payload.get("tool_name")))
        if cli:
            return _deny(
                _deny_reason_subagent(
                    "suite-running CLI " + cli, _sanitize(cmd), payload=payload,
                    git_root=resolve_git_root(cwd) or cwd,
                ),
                _scoped_run_offer(), "the test path", "a suite run by the EM",
            )

    if (
        is_subagent
        and _GROUP_EM_ISSUE_PREFILTER_RE.search(cmd)
        and _invokes_group_em_grant(cmd, _dialect_from_tool_name(payload.get("tool_name")))
    ):
        return _deny(
            "A subagent cannot issue a Group EM test-run grant -- the live Group EM "
            "issues this grant itself.\n  Command:  %s" % _sanitize(cmd),
            _scoped_run_offer(), "the test path", "a Group EM test-run grant",
        )

    if not _RUNNER_PREFILTER_RE.search(cmd):
        # Dynamic leg (2026-08-10): a repo whose configured test command
        # invokes a runner this static regex has never heard of (a bespoke
        # `bin/run-the-suite`) is caught here instead of falling through
        # unclassified for every leg of this guard -- see
        # `_dynamic_prefilter_hit`'s own docstring and the module docstring's
        # `_RUNNER_PREFILTER_RE` comment for the incident and cost argument.
        if not _dynamic_prefilter_hit(cmd, cwd):
            return None

    repo_root = resolve_git_root(cwd) or cwd
    testpaths = _read_testpaths(repo_root)

    detected: Optional[str] = None
    configured: Optional[List[ConfiguredCmd]] = None
    segments_argv: List[List[str]] = []
    dialect = _dialect_from_tool_name(payload.get("tool_name"))
    admit_token = _OPAQUE_VARS_ADMITTED.set(_opaque_vars_admissible(cmd))
    try:
        for variants in _segment_argv_variants(cmd, dialect):
            argv, seg_detected = _judge_variants(variants, testpaths, cwd)
            if not argv:
                continue
            segments_argv.append(argv)
            if detected is None:
                detected = seg_detected
    finally:
        _OPAQUE_VARS_ADMITTED.reset(admit_token)

    if detected is None:
        configured = _configured_test_cmds(repo_root)
        detected = _matches_configured_cmd(segments_argv, configured)

    opaque_source: Optional[str] = None
    if detected is None:
        opaque_source = _opaque_pytest_path_source(segments_argv)
        if opaque_source is not None and not (
            _opaque_vars_admissible(cmd) and "$" in opaque_source
        ):
            return _deny(
                "A pytest whose test paths come from %s cannot be counted or admitted -- "
                "this guard cannot see inside it. Name the test files or node ids "
                "literally.\n  Command:  %s" % (opaque_source, _sanitize(cmd)),
                _scoped_run_offer(), "the test path", "an uncountable test run",
            )

    pytest_argvs = _pytest_argvs(segments_argv)
    if pytest_argvs and (not is_subagent or detected is None):
        refusal = _test_run_refusal(payload, pytest_argvs, cwd, is_subagent, cmd)
        if refusal is not None:
            return refusal

    # R9 (DR-088 amendment, 2026-07-28) -- sited above the ``detected is
    # None`` return below, because a Tier-T command is by definition not
    # suite-shaped and so never reaches the identity leg at all; that
    # ordering is correct for what the identity leg does and simply does not
    # reach this case. It runs only when the command is NOT suite-shaped, so
    # this leg is strictly ADDITIVE: it can only deny commands that were
    # previously allowed, never restate a deny another leg already owns with
    # a better diagnosis (a suite-shaped subagent command is an identity
    # problem, not a precision one, and should say so). See
    # ``_pytest_directory_args``.
    if is_subagent and detected is None:
        if _is_node_id_baseline_rerun(cmd, dialect):
            return None
        dir_args =_pytest_directory_args(segments_argv, cwd)
        if dir_args and not _single_dir_is_bounded(dir_args, cwd, repo_root):
            return _deny(
                _deny_reason_subagent_directory(
                    dir_args,
                    _sanitize(cmd),
                    _agent_touched_test_files(
                        raw_agent_id if isinstance(raw_agent_id, str) else "",
                        payload.get("session_id") if isinstance(payload.get("session_id"), str) else "",
                        repo_root,
                    ),
                    payload=payload,
                    git_root=repo_root,
                ),
                _scoped_run_offer(), "the test file", "a directory-wide test run",
            )

        # TIER-T CONCURRENCY leg (fail-OPEN on infra): a scoped run that leg 0
        # admitted (the test-runner on touched files) is rewritten through
        # `with-tier-t-slot`, which waits for one of the machine-wide K slots.
        # It never denies; the EM is unaffected (one session cannot fan out).
        if _command_wrapped_in_tier_t_slot(cmd, dialect) is False:
            opaque_note = (
                _OPAQUE_PATH_ADVISORY % (opaque_source, _sanitize(cmd))
                if opaque_source is not None else ""
            )
            verdict = _tier_t_slot_verdict(cmd, dialect, segments_argv, opaque_note)
            if verdict is not None:
                return verdict

    if detected is None:
        if opaque_source is not None:
            from coordinator_core.guard_messages.alternative_record import ReadyCommand

            msg = _OPAQUE_PATH_ADVISORY % (opaque_source, _sanitize(cmd))
            return _advisory_record(
                "check-test-suite-invocation",
                msg,
                (ReadyCommand(text=_OPAQUE_PATH_REWRITE),),
                em_text=msg,
            )
        return None

    cmd_safe = _sanitize(cmd)
    selection_note = _selection_flag_note(segments_argv or ())
    variable_note = (
        _VARIABLE_PATH_OPERAND_NOTE
        if any(_has_variable_path_operand(argv) for argv in segments_argv or ())
        else ""
    )
    note = selection_note + variable_note

    if is_subagent:
        return _deny(
            _deny_reason_subagent(detected, cmd_safe, payload=payload, git_root=repo_root) + note,
            _scoped_run_offer(detected), "the test path", "a suite run by the EM",
        )

    if configured is None:
        configured = _configured_test_cmds(repo_root)
    cmd_for_tiering = (
        " ; ".join(" ".join(seg) for seg in segments_argv)
        if dialect is _Dialect.POWERSHELL and segments_argv
        else cmd
    )
    if _command_is_reuse_fresh_wrapped(cmd, dialect, testpaths, cwd, configured):
        return None

    matched_tiers = _matched_tiers(cmd_for_tiering, cwd, testpaths, configured)
    collect_only = any(_is_pytest_collect_only_segment(argv) for argv in segments_argv)
    grant_advisory: Optional[str] = None
    if matched_tiers & {"U", "F"} and not collect_only:
        # cloud-box discharges the authority leg only; the wrapper and
        # mutex-holder legs below still bind a cloud EM.
        cloud_box = _is_cloud_box(payload)
        # R6 (DR-088 amendment, 2026-07-25): a repo may DECLARE its fast
        # tier legitimately unscoped (``coordinator_core.session.
        # fast_tier_declaration`` owns that declaration and its key). This
        # discharges the AUTHORITY check for exactly the literal (token-
        # normalized) resolved ``fast_test_cmd`` -- never ``full_test_cmd``,
        # never any other Tier-U command -- and only reaches here at all
        # because the identity leg above already denied every subagent
        # outright, so this exit is EM-only by construction, matching R6's
        # "does not widen the subagent rung" requirement without a separate
        # identity check. This is ``check()``'s authority leg, not the
        # classifier: nothing under ``_classify_command_core`` reaches the
        # declaration at all -- see this module's own docstring negative spec
        # and ``tier_u_gate.py``'s for why.
        #
        # PM-ruled 2026-08-04: this leg now also fires on a Tier-F match (the
        # grant ask is Tier F's only escape hatch; no declaration-based exit
        # is to be added for it). The R6 exit above must stay reachable on
        # the Tier-U leg ONLY -- gated explicitly on ``"U" in matched_tiers``
        # below rather than left to fall through by omission, or a repo
        # carrying a stale R6 declaration (the unscoped-fast-tier exemption
        # above) would get its Tier-F command discharged by that declaration
        # for free, which is exactly the Tier-F escape hatch the PM forbade.
        declared_unscoped_fast_tier = (
            "U" in matched_tiers
            and _fast_tier_unscoped_declaration(repo_root)
            and _matches_declared_fast_test_cmd(segments_argv, configured)
        )
        granted = declared_unscoped_fast_tier or cloud_box
        grant_record: Optional[Dict[str, Any]] = None
        if not granted:
            granted, grant_record = _scope_narrowed_grant(
                cwd, _command_pytest_positionals(segments_argv), *_tier_u_grant(cwd)
            )
        if granted:
            # A granted broad run chose its filter deliberately; the note is for the ungranted.
            note = variable_note
        if not granted:
            by_tier = {entry.tier: entry.cmd for entry in configured}
            is_tie = (
                "fast_test_cmd" in by_tier
                and "full_test_cmd" in by_tier
                and by_tier["fast_test_cmd"] == by_tier["full_test_cmd"]
            )
            grant_advisory = (
                _deny_reason_grant(detected, cmd_safe, is_tie=is_tie, payload=payload, git_root=repo_root, ungranted_record=grant_record, ungranted_cwd=cwd) + note
            )

        if not _command_wrapped_in_suite_mutex(cmd, dialect, testpaths, cwd, configured):
            return _deny(
                _deny_reason_wrapper_required(
                    detected, cmd_safe, cloud_box=cloud_box,
                    bare_segment=_first_unwrapped_suite_segment(cmd, dialect, testpaths, cwd),
                ) + note
                + ("\n\n%s" % grant_advisory if grant_advisory else ""),
                _remedy("wrapper-required"), "the wrapped command", "a wrapped suite run",
                em_override=True,
            )

    holder = _mutex_holder(cwd)
    if holder:
        return _deny(
            _deny_reason_mutex(detected, cmd_safe, holder) + note,
            _remedy("wrapper-required"), "the wrapped command", "waiting for the mutex holder",
            em_override=True,
        )

    if grant_advisory is not None:
        from coordinator_core.guard_messages.alternative_record import ReadyCommand

        return _advisory_record(
            "check-test-suite-invocation",
            grant_advisory,
            (ReadyCommand(text=_scoped_run_offer()),),
            em_text=grant_advisory,
        )
    return None


@dataclasses.dataclass(frozen=True)
class SuiteMatch:

    #: ``"F"`` (the invocation's SHAPE is scoped -- a test file, directory,
    #: or node-id argument -- AND it verbatim-matches the repo's configured
    #: ``fast_test_cmd`` OR ``full_test_cmd``) or ``"U"`` (any other
    #: suite-shaped match, INCLUDING an unscoped runner invocation that
    #: happens to verbatim-match one of those cfg keys -- the cfg key never
    #: launders an unscoped shape into Tier F, for EITHER key -- and the
    #: undeterminable case. Tier is a property of the invocation's shape,
    #: not of the config key it was read from (R1,
    #: cross-repo/inbox/2026-07-25-coordinator-content-repo-em-validate-tier-u-shape-
    #: ruling.md). Tier F is the narrow opt-in, Tier U the default.
    tier: str
    detected: str
    matched_text: str
    span: Tuple[int, int]
    #: Where the match sits in the input: ``"fenced_code"``, ``"inline_code"``,
    #: ``"negated"``, ``"reported"``, ``"descriptive"``, ``"imperative"``, or
    #: ``"unknown"``. ``"negated"`` is an instruction NOT to run something
    #: ("do not run pytest"). ``"reported"`` is a DIFFERENT linguistic shape:
    #: prose reporting someone's (in)ability to run something, or a
    #: past-tense reporting frame ("they stated they could not run pytest",
    #: "she said they failed to run pytest") -- not an instruction either
    #: way, just a narrative claim about a run that did or didn't happen.
    #: ``"descriptive"`` is a THIRD shape, distinct from both: a bare-line
    #: mention that contains an execution-intent cue word (``run``,
    #: ``running``, ``verify``, ...) but where that cue is NOT the head of
    #: its clause -- a subject noun phrase or an auxiliary/modal/copula
    #: governs it instead ("Neither consumer may run the test tier", "other
    #: sessions are running pytest against this shared worktree"). A real
    #: English imperative has the cue AS the clause head (no subject, no
    #: auxiliary precedes it: "run pytest", "Please run pytest", "re-run
    #: pytest") -- see ``_cue_is_clause_head``. Always ``"imperative"`` for
    #: ``classify_command`` (a real command line, not prose, has no
    #: code-fence, negation, reported-speech, or clause-structure context to
    #: report). A non-``"imperative"`` position is automatically
    #: non-denying at the sole downstream consumer (coordinator-content-repo's
    #: ``coordinator/hooks/scripts/block-dispatch-suite-invocation.py``,
    #: which denies a dispatch iff ANY match has ``position ==
    #: "imperative"``) -- so adding ``"reported"``/``"descriptive"`` as
    #: additional non-imperative values is safe by construction: each can
    #: only ever suppress a false "imperative", never invent one.
    position: str
    remediation: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "detected": self.detected,
            "matched_text": self.matched_text,
            "span": list(self.span),
            "position": self.position,
            "remediation": self.remediation,
        }


def _remediation_text(
    tier: str, detected: str, variable_path_operand: bool = False
) -> str:
    if tier == "F":
        return (
            "This reproduces the repo's configured fast_test_cmd verbatim. "
            "Reserve full/fast-suite runs for the top-level EM at the "
            "validation/ceremony cadence gate (coordinator:validate, "
            "/workday-complete, /workweek-complete) rather than an ad hoc "
            "dispatch or a subagent.\n\n"
            "Detected: %s" % detected
        )
    package_script_note = (
        _PACKAGE_SCRIPT_OFFER if _is_package_script_label(detected) else ""
    )
    variable_note = _VARIABLE_PATH_OPERAND_NOTE if variable_path_operand else ""
    return (
        "Scope this to what was actually touched instead of the whole "
        "suite:\n"
        + _subagent_test_runner_offer() + "\n"
        "Unscoped/full-suite runs require a Tier-U grant and are reserved "
        "for the top-level EM -- never a dispatched subagent or a bare "
        "dispatch-brief instruction."
        "%s%s\n\n"
        "Detected: %s" % (package_script_note, variable_note, detected)
    )


_CFG_TIER_DETECTED_LABEL: Dict[str, str] = {
    "fast_test_cmd": "the repo's configured fast_test_cmd",
    "full_test_cmd": "the repo's configured full_test_cmd",
}


_INERT_COMMAND_HEADS = frozenset({
    ":", "true", "false", "exit", "return", "echo", "printf", "pwd", "cd",
    "sleep", "test", "[",
})


def _argv_is_inert(tokens: Sequence[str]) -> bool:
    """Is this already-prefix-stripped argv PROVABLY incapable of running a
    test suite -- as opposed to merely unrecognized by ``_runner_recognized``?

    The distinction ``_runner_recognized``'s ``False`` cannot make on its own.
    That helper answers "did a per-runner classifier reach a real verdict",
    and its ``False`` covers two structurally different commands: an opaque
    wrapper whose breadth is unknowable from its shape (``bash
    scripts/run-tests.sh``, ``pnpm run tier:fast``, ``python dev.py test``),
    and a command that cannot spawn anything at all (``true``, ``exit 3``).
    Callers that fail closed on ``_runner_recognized`` being ``False`` --
    ``_tier_for_cfg_match``'s ``full_test_cmd`` leg and
    ``classify_runner_footprint`` -- must treat the second class differently,
    or a repo whose fast tier is a no-op is told it needs a Tier-U grant to
    run ``true``.
    """
    return bool(tokens) and _base(tokens[0]) in _INERT_COMMAND_HEADS


def _runner_recognized(tokens: Sequence[str]) -> bool:
    """Does a per-runner classifier in ``_classify_tokens``'s dispatch table
    actually recognize this argv's runner (and, for the python family, its
    ``-m`` module) well enough to have made a REAL scoped/unscoped
    determination -- as opposed to falling through with no opinion at all?

    Every classifier ``_classify_tokens`` dispatches to computes a genuine
    verdict once reached; the only way an argv exits with an ambiguous
    ``None`` is never reaching one of those dispatches in the first place --
    an unrecognized base, or (for the python family) no ``-m`` at all, or a
    ``-m`` module that is none of ``pytest``/``py.test``/``unittest``/
    ``nose2``. A project's own custom test wrapper (``python dev.py test``)
    is exactly this: ``_classify_python_module`` bails out on the missing
    ``-m`` before it ever asks whether ``test`` is a scope, so its ``None``
    means "I don't know", not "confirmed scoped". Used solely to gate the
    ``full_test_cmd`` shape exception in ``_tier_for_cfg_match`` against
    laundering that ambiguity into Tier F -- ``fast_test_cmd`` deliberately
    keeps trusting the operator's own declared command regardless of runner
    recognition, unchanged by this helper.

    Classifier correction, 2026-07-30 -- ``None`` was never single-meaning
    for the non-python families either: each of ``_classify_cargo``/
    ``_classify_go``/``_classify_package_manager`` returns ``None`` for two
    structurally different reasons -- (a) genuinely scoped (a filter/target
    positional was found), and (b) the argv is not a recognized test-
    invocation shape for that runner AT ALL (``cargo watch -x test``, ``go
    vet``, ``npm run build``). Granting ``True`` on the base binary name
    alone -- the prior behaviour -- could not tell those apart: a repo
    declaring ``full_test_cmd: "cargo test"`` classified ``cargo watch -x
    test`` as Tier F, because that argv merely CONTAINS the token ``test``
    (as ``-x``'s own argument) and so satisfies the cfg-match containment
    leg, while ``_classify_cargo`` returns ``None`` for it not because it is
    scoped but because ``watch`` is not a recognized head at all. That is
    exactly the fail-open R9 closed for the python family, reopened here.
    Each family below now asks its OWN shape-recognition question
    (``_cargo_test_shape``/``_go_test_shape``/``_make_first_target``/
    ``_package_manager_test_shape``) -- the identical predicate its own
    classifier uses to decide whether it has an opinion at all -- rather
    than trusting the base name. ``jest``/``vitest``/``mocha``/``jasmine``/
    ``ava`` are unchanged: ``_classify_js_runner`` has no "unrecognized
    shape" branch, so its ``None`` already always means "confirmed scoped"
    (see that function's own docstring).
    """
    if not tokens:
        return False
    base = _base(tokens[0])
    args = tokens[1:]
    if base in ("pytest", "py.test"):
        return True
    if base in ("python", "python2", "python3", "py") or re.match(r"^python3?\.\d+$", base):
        try:
            idx = list(tokens).index("-m")
        except ValueError:
            return False
        if idx + 1 >= len(tokens):
            return False
        return tokens[idx + 1] in ("pytest", "py.test", "unittest", "nose2")
    if _js_launch(tokens, None) is not None:
        return True
    if base in ("npm", "pnpm", "yarn", "bun"):
        return _package_manager_test_shape(args)
    if base in ("jest", "vitest", "mocha", "jasmine", "ava"):
        return True
    if base == "cargo":
        return _cargo_test_shape(args) is not None
    if base == "go":
        return _go_test_shape(args) is not None
    if base in ("make", "gmake"):
        target = _make_first_target(args)
        return target is not None and target in _MAKE_SUITE_TARGETS
    if base in _TOX_NOX_BASES:
        return True
    return False


def _tier_for_cfg_match(cfg_tier: str, generic: Optional[str],
                        argv: Sequence[str]) -> Tuple[str, str]:
    """R1 (cross-repo/inbox/2026-07-25-coordinator-content-repo-em-validate-tier-u-shape-
    ruling.md): tier is a property of the invocation's SHAPE, not of the
    config key (``fast_test_cmd`` or ``full_test_cmd``) it was read from.
    The single decision point for both legs of ``_classify_command_core``'s
    cfg-match branch -- do NOT re-derive this per leg; a prior version of
    this module fixed the rule for ``fast_test_cmd`` alone and left
    ``full_test_cmd`` on the old key-determines-tier behaviour, which is
    exactly the drift this helper exists to make structurally impossible.

    ``full_test_cmd`` carries one further guard the ``fast_test_cmd`` leg
    does not need: Tier F there requires a runner classifier to have
    POSITIVELY confirmed the shape is scoped (``_runner_recognized``), not
    merely the ABSENCE of an unscoped complaint. ``fast_test_cmd`` is the
    operator's own low-friction opt-in and stays trusted verbatim even
    against a runner the classifier cannot parse at all; ``full_test_cmd``
    denotes the entire declared suite by construction, so an unrecognized
    runner's ambiguous ``None`` must default to Tier U, not be laundered
    into Tier F."""
    if cfg_tier == "full_test_cmd":
        if generic is None and _runner_recognized(argv):
            return "F", _CFG_TIER_DETECTED_LABEL["full_test_cmd"]
        # ...with one exception that is not a laundering at all: an argv
        # PROVABLY incapable of spawning a test run (``_argv_is_inert``:
        # ``true``, ``exit 3``). ``_runner_recognized`` is ``False`` for those
        # for the same reason it is ``False`` for an opaque wrapper, but the
        # ambiguity the Tier-U default protects against does not exist here --
        # there is no unknown breadth behind ``exit 3``. Measured 2026-08-02:
        # a repo whose fast tier resolved to ``exit 3`` (with no separate
        # ``full_test_cmd``, so the resolver's rc=3 fallback made the fast
        # string the full string too) had that command classified "the repo's
        # configured full_test_cmd", Tier U -- so ``enforce_tier_u_gate``
        # demanded a Tier-U grant before it would run a one-token no-op.
        if generic is None and _argv_is_inert(argv):
            return "F", _CFG_TIER_DETECTED_LABEL["full_test_cmd"]
        return "U", generic or _CFG_TIER_DETECTED_LABEL["full_test_cmd"]
    if generic is not None:
        return "U", generic
    return "F", _CFG_TIER_DETECTED_LABEL[cfg_tier]


_HEREDOC_INTRO_SCAN_RE = re.compile(r"(?<!<)<<(?!<)-?('[^']*'|\"[^\"]*\"|[A-Za-z0-9_.+-]+)")


def _heredoc_body_newlines(cmd: str) -> frozenset:
    """Offsets of the newlines that glue a heredoc's body to its introducing
    segment: the intro line's own newline and every body line's, never the
    terminator line's. An unterminated heredoc glues everything after it."""
    if "<<" not in cmd:
        return frozenset()
    glued = set()
    offset = 0
    word: Optional[str] = None
    strip_tabs = False
    for line in cmd.split("\n"):
        end = offset + len(line)
        if word is None:
            m = _HEREDOC_INTRO_SCAN_RE.search(line)
            if m:
                strip_tabs = m.group(0).startswith("<<-")
                word = m.group(1).strip("'\"")
                glued.add(end)
        else:
            if (line.lstrip("\t") if strip_tabs else line) == word:
                word = None
            else:
                glued.add(end)
        offset = end + 1
    return frozenset(glued)


def _segments_with_spans(cmd: str) -> List[Tuple[str, int, int]]:
    """Split ``cmd`` at unquoted ``;``, ``&``, ``|`` and newline."""
    segments: List[Tuple[str, int, int]] = []
    n = len(cmd)
    seg_start = 0
    i = 0
    in_single = False
    in_double = False
    glued_newlines = _heredoc_body_newlines(cmd)
    while i < n:
        c = cmd[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c in ";&|" or (c == "\n" and i not in glued_newlines):
            if i > seg_start:
                segments.append((cmd[seg_start:i], seg_start, i))
            j = i + 1
            while j < n and cmd[j] in ";&|":
                j += 1
            seg_start = j
            i = j
            continue
        i += 1
    if n > seg_start:
        segments.append((cmd[seg_start:n], seg_start, n))
    return segments


def _classify_command_core(
    command: str,
    cwd: Optional[str],
    testpaths: Sequence[str],
    configured: Sequence[ConfiguredCmd],
) -> List[SuiteMatch]:
    out: List[SuiteMatch] = []
    if not command:
        return out

    seg_infos: List[Tuple[str, int, int, List[str], Tuple[str, ...]]] = []
    invocation_segments: List[Tuple[str, ...]] = []
    spans: List[Tuple[str, int, int, List[str]]] = []
    for seg_text, start, end in _segments_with_spans(command):
        stripped = seg_text.strip()
        if not stripped:
            continue
        lead = len(seg_text) - len(seg_text.lstrip())
        trail = len(seg_text) - len(seg_text.rstrip())
        spans.append((stripped, start + lead, end - trail, _tokens(stripped)))

    def _gap_joiner(gap: str) -> str:
        seps = "".join(ch for ch in gap if ch in ";&|")
        return seps or (";" if "\n" in gap else "")

    joiners = [
        _gap_joiner(command[spans[k - 1][2]:spans[k][1]]) if k else
        "".join(ch for ch in command[:spans[0][1]] if ch in ";&|")
        for k in range(len(spans))
    ]
    # Same joiner substitution as _expand_segments, over span tuples.
    expanded_spans: List[Tuple[str, int, int, List[str]]] = []
    expanded_joiners: List[str] = []
    for (stripped, seg_start, seg_end, tokens), joiner in zip(spans, joiners):
        parts = _expand_shell_c_segments(tokens)
        if parts is None:
            expanded_spans.append((stripped, seg_start, seg_end, tokens))
            expanded_joiners.append(joiner)
            continue
        for k, (inner, inner_joiner) in enumerate(parts):
            expanded_spans.append((stripped, seg_start, seg_end, inner))
            expanded_joiners.append(joiner if k == 0 else inner_joiner)
    spans, joiners = expanded_spans, expanded_joiners
    variants_per_span = bind_literal_iterations([tokens for _s, _a, _b, tokens in spans], joiners)
    for (stripped, seg_start, seg_end, tokens), variants in zip(spans, variants_per_span):
        unbound_argv = _strip_command_prefix(tokens)
        if not unbound_argv:
            continue
        argv, _seg_detected = _judge_variants(variants, testpaths, cwd)
        if not argv:
            argv = unbound_argv

        target = (_norm_head(unbound_argv[0]),) + tuple(_norm_arg(a) for a in unbound_argv[1:])
        seg_infos.append((stripped, seg_start, seg_end, argv, target))
        invocation_segments.append(target)

    well_formed = [
        pair for pair in configured
        if isinstance(pair, (tuple, list)) and len(pair) == 3
    ]

    # Check ``full_test_cmd`` BEFORE ``fast_test_cmd`` so a tie (both tiers
    # resolved to the identical string) prefers the STRICTER tier. This is
    # the NORMAL shape for any repo with no distinct ``full_test_cmd``
    # configured: ``resolve_full_test_cmd`` falls back to the fast tier's
    # own resolved string (exit code 3) when nothing is configured, so
    # ``configured`` routinely carries two entries with the same command
    # string. Deciding by insertion order there would force the
    # whole-suite invocation to Tier F (ungated) -- exactly the coverage
    # this leg exists to provide.
    #
    # This same tie-break also fires when the repo EXPLICITLY declares
    # ``full_test_cmd`` identical to ``fast_test_cmd`` (resolver rc=0 for
    # both, not the rc=3 fallback above) -- and resolves to Tier U for that
    # case too, deliberately, not by accident of a discarded returncode.
    # DR-088 (docs/decisions/DR-088-test-breadth-ladder-tiered-invocation-
    # authority.md:38-40) defines Tier U disjunctively: the repo's
    # ``full_test_cmd`` OR any unscoped runner invocation. An explicit tie
    # is still an unscoped runner invocation -- declaring the same string
    # under both keys does not make it a *scoped* one -- so classifying it
    # as Tier F would ungate DR-088's second disjunct. ``ConfiguredCmd``
    # carries the resolver's ``returncode`` precisely so a caller (see
    # ``check()``'s grant-deny leg) CAN tell the two tie origins apart when
    # composing remediation text, even though both origins resolve to the
    # identical Tier-U verdict here.
    satisfied: Dict[str, List[Tuple[str, ...]]] = {}
    for tier_name, cmd_str, _returncode in sorted(
        well_formed, key=lambda pair: pair[0] != "full_test_cmd"
    ):
        cfg_segments = _normalized_segments(cmd_str)
        if _cfg_segments_satisfied(cfg_segments, invocation_segments):
            satisfied.setdefault(tier_name, cfg_segments)

    # A repo may scope its fast tier by APPENDING a scope to its full tier
    # (``python dev.py test`` full, ``python dev.py test tests`` fast). The
    # configured-cmd match is token CONTAINMENT (``_segment_contains`` ->
    # ``issubset``), so such a fast invocation also "contains" the full
    # command, and the full-first tie-break above would then classify the
    # fast tier's own command as Tier U -- leaving the repo with no reachable
    # Tier F at all, so every ``/validate`` and workday-complete Step-1 gate
    # refuses rather than runs. That is a silent dead gate: it reports having
    # declined, never having failed.
    #
    # Prefer the fast tier ONLY when its configured tokens are a STRICT
    # superset of the full tier's -- fast genuinely narrows full by at least
    # one extra scope token. That is a distinct shape from the equal-string
    # tie the block above reasons about (whether an identical *scoped* string
    # under both keys is Tier U is a settled policy call, asserted by
    # ``test_classify_command_identical_scoped_string_under_both_keys_
    # still_classifies_tier_u``); this narrowing check leaves that verdict,
    # and the rc=3 fallback tie, entirely untouched.
    tier_order = ("full_test_cmd", "fast_test_cmd")
    _fast_cfg = satisfied.get("fast_test_cmd")
    _full_cfg = satisfied.get("full_test_cmd")
    if _fast_cfg and _full_cfg:
        _fast_tokens = {tok for seg in _fast_cfg for tok in seg[1:]}
        _full_tokens = {tok for seg in _full_cfg for tok in seg[1:]}
        if _full_tokens < _fast_tokens:
            tier_order = ("fast_test_cmd", "full_test_cmd")

    for stripped, seg_start, seg_end, argv, target in seg_infos:
        cfg_tier: Optional[str] = None
        for tier_name in tier_order:
            cfg_segments = satisfied.get(tier_name)
            if cfg_segments and any(
                _segment_contains(seg, target) for seg in cfg_segments
            ):
                cfg_tier = tier_name
                break

        generic = _classify_tokens(argv, testpaths, cwd)

        if cfg_tier is not None:
            tier, detected = _tier_for_cfg_match(cfg_tier, generic, argv)
        elif generic is not None:
            tier, detected = "U", generic
        else:
            continue

        out.append(SuiteMatch(
            tier=tier,
            detected=detected,
            matched_text=_sanitize(stripped),
            span=(seg_start, seg_end),
            position="imperative",
            remediation=_remediation_text(
                tier, detected, variable_path_operand=_has_variable_path_operand(argv)
            ),
        ))
    return out


def classify_command(command: str, *, cwd: Optional[str] = None) -> List[SuiteMatch]:
    if not isinstance(command, str) or not command:
        return []
    repo_root = resolve_git_root(cwd) or cwd
    testpaths = _read_testpaths(repo_root)
    configured = _configured_test_cmds(repo_root)
    return _classify_command_core(command, cwd, testpaths, configured)


RUNNER_FOOTPRINT_NONE = "none"
RUNNER_FOOTPRINT_SCOPED = "scoped"
RUNNER_FOOTPRINT_UNPROVEN = "unproven"

def classify_runner_footprint(command: str, *, cwd: Optional[str] = None) -> str:
    """Does ``command`` carry a test-runner footprint, and if so is that
    footprint positively SCOPED?

    A shape-only question -- the third public classification API alongside
    ``classify_command`` (is any segment suite-shaped?) and
    ``classify_command_precision`` (is a Tier-T segment directory-imprecise?).
    It answers the question those two leave open: a command they BOTH report
    nothing for is either genuinely harmless (``true``, ``exit 3``, a scoped
    ``pytest path/test_x.py``) or an opaque wrapper that could be running the
    whole suite (``pnpm run tier:fast``, ``bash scripts/run-tests.sh --tier
    fast``, ``python dev.py test``). Conflating those two is the fail-OPEN
    hole ``coordinator_core.session.tier_u_gate`` exists to close, and
    distinguishing them is what lets that gate stop refusing the first group
    while still refusing the second.

    Returns one of:
      - ``RUNNER_FOOTPRINT_NONE`` -- every segment is ``_argv_is_inert``,
        i.e. provably cannot spawn a test run under any argv. ``true``,
        ``exit 3``, ``echo ok``.
      - ``RUNNER_FOOTPRINT_SCOPED`` -- at least one segment is a runner
        invocation a per-runner classifier POSITIVELY parsed
        (``_runner_recognized``) and found scoped (``_classify_tokens``
        returned no unscoped complaint), and no segment is ``unproven``.
        ``pytest path/test_x.py``, ``pytest -k expr``.
      - ``RUNNER_FOOTPRINT_UNPROVEN`` -- some segment either is a recognized
        runner invocation this module calls UNSCOPED, or is neither a
        recognized runner nor an inert head (every opaque wrapper:
        ``pnpm run tier:fast``, ``bash scripts/run-tests.sh --tier fast``,
        ``bash run-suite.sh``, ``python dev.py test``). The verdict is
        first-wins-pessimistic: one unproven segment makes the whole command
        unproven, regardless of how many scoped segments accompany it.

    Negative spec:
      - It does NOT read, import, or branch on ANY repo-level breadth
        declaration -- neither of the two keys named in this module's own
        docstring negative-spec (R7 and its twin). This function answers
        "what footprint does this command have"; what a repo DECLARED about
        its own wrapper is an AUTHORITY question answered only by the
        caller.
      - It does NOT return a permission decision. ``RUNNER_FOOTPRINT_NONE``
        is not "allow" -- it is "no test-runner footprint found"; the caller
        decides what that means for its own policy.
      - It does NOT re-implement scope detection. Both questions are asked
        with the same two private helpers ``check()`` and
        ``_classify_command_core`` already run through
        (``_runner_recognized``, ``_classify_tokens``), so a fix to either
        reaches this API for free.
    """
    if not isinstance(command, str) or not command.strip():
        return RUNNER_FOOTPRINT_NONE
    repo_root = resolve_git_root(cwd) or cwd
    testpaths = _read_testpaths(repo_root)

    verdict = RUNNER_FOOTPRINT_NONE
    for variants in _segment_argv_variants(command):
        argv, seg_detected = _judge_variants(variants, testpaths, cwd)
        if not argv:
            continue
        if _runner_recognized(argv):
            if seg_detected is not None:
                return RUNNER_FOOTPRINT_UNPROVEN
            verdict = RUNNER_FOOTPRINT_SCOPED
            continue
        if not _argv_is_inert(argv):
            return RUNNER_FOOTPRINT_UNPROVEN
    return verdict


_NEGATION_RE = re.compile(
    r"(?:\bdo not run\b|\bdon't run\b|\bnever run\b|\bmust not\b|\bshould not\b|"
    r"\binstead of\b|\brather than\b|\bdeny[-\s]?list\b|\bremove\b|\bdelete\b|"
    r"\bstrip\b|\bforbidden\b|\bbanned\b|"
    r"(?:\bnot|\bnever|\bdon't|\bdo\s+not)\s+(?:the\s+)?"
    r"(?=(?:pytest|py\.test|unittest|nose2|npm|pnpm|yarn|bun|npx|jest|vitest|"
    r"mocha|jasmine|cargo|nextest|tox|nox)\b))",
    re.IGNORECASE,
)

#: Modal-capability negation ("could not run", "was unable to run", "failed
#: to run") and past-tense reporting frames ("they stated", "reported that")
#: that mark a match as REPORTED SPEECH -- prose narrating someone's (in)
#: ability to run something, or quoting/summarizing a claim about a run,
#: never an instruction to run anything. Distinct from ``_NEGATION_RE``: a
#: negation is an instruction NOT to do something ("do not run pytest"); a
#: report is a narrative claim about a DIFFERENT actor's past action or
#: inability ("they stated they could not run pytest"). 2026-07-28 repro:
#: "They stated plainly they could not run pytest to confirm." classified
#: ``position="imperative"`` (denying) despite being pure reported speech
#: with no instruction anywhere in it -- ``_NEGATION_RE`` only recognizes
#: ``do not run``/``don't run``/``never run``, not modal-capability
#: negation shapes like ``could not run``.
#:
#: Checked in ``classify_text``'s ``_emit`` ONLY when ``_NEGATION_RE`` did
#: NOT already match (existing-negation-wins precedence) -- a "never run"
#: match already correctly reports "negated" today and must keep doing so,
#: not flip to the new "reported" value.
_REPORTED_SPEECH_RE = re.compile(
    r"(?:\b(?:could\s+not|couldn't|can\s+not|cannot|can't|"
    r"was\s+(?:not\s+)?(?:un)?able\s+to|were\s+(?:not\s+)?(?:un)?able\s+to|"
    r"failed\s+to|did\s+not|didn't|has\s+not|have\s+not|never)\s+"
    r"(?:run|ran|running|execute|invoke)\b"
    r"|\bthey\s+(?:stated|said|reported)\b|\breported\s+that\b|"
    r"\bnoted\s+that\b|\bsaid\s+they\b)",
    re.IGNORECASE,
)

_NEGATION_LOOKBACK = 300

#: Execution-intent verbs/phrases that license treating a BARE (non-fenced,
#: non-inline-code) mention of a runner token as an actual command rather
#: than a narrative/nominal mention of the runner's name. Closed set, same
#: spirit as ``_NEGATION_RE``'s marker list (closed-set-ness only -- the
#: matching MECHANISM differs, see the clause-scoping note below) -- this
#: does NOT enumerate every possible non-command sentence shape (that is
#: unbounded, and enumerating it is the denylist-of-English-words trap this
#: fix deliberately avoids); it enumerates a broad, closed vocabulary of
#: verbs/phrases that actually issue a command in English ("run pytest",
#: "verify with pytest", "please pytest the tree", "kick off pytest").
# The original 10-verb
# closed set missed ordinary command-issuing English ("please", "just do",
# "kick off", "start ... and monitor"). Broadened substantially. A closed
# set gating a detection gate is a recall risk (unlike ``_NEGATION_RE``'s
# closed set, which only demotes an already-caught match's label) -- this
# does not make the set exhaustive, it narrows the gap. No blanket
# "default to command when neither cue nor prose-negative matches" fallback
# was added: that would also flip the Defect-A clause ("A start ceremony
# that invokes pytest is a several-minute stall...", a genuinely
# descriptive/prose sentence) to a false positive, regressing the peer's
# fix at cross-repo/inbox/2026-07-25-coordinator-content-repo-em-dispatch-suite-
# classifier-two-live-defects.md. The middle path taken: broaden the cue
# vocabulary (this set) and add explicit prose-negative patterns (see
# ``_PROSE_NEGATIVE_RE`` below), leaving the existing lead-strip fallback
# (nothing-but-cosmetic-markers precedes the runner) as the only unmatched
# default -- narrower than the reviewer's suggested fix, but the reviewer's
# suggested fix conflicts with a hard must-preserve regression.
#
# "start"/"starting" are deliberately EXCLUDED from this clause-wide set
# (unlike every other cue here) and instead checked by ``_START_CUE_TAIL_RE``
# below: the Defect-A repro's own clause literally contains the word
# "start" as a plain noun-phrase head ("A start ceremony that invokes
# pytest ..."), so a clause-wide "start" cue reopens that exact regression.
# "start" is real signal only when it is the word immediately governing the
# runner (adjacent, at the clause tail) -- "start pytest" -- not merely
# co-occurring anywhere in the clause.
#
# ``do`` carries a negative lookahead (``do(?!\s+not\b)``) rather than a
# plain bare-word match: "do" alone is not just an imperative cue ("please
# do pytest"), it is also the ordinary English negator lead-in "do not
# ...", and a bare-word "do" cue fired on "do not weaken the guard to make
# tests pass" (2026-07-26 repro) -- a prose instruction NOT to run
# anything, whose "not" governs a different verb ("weaken") than the one
# ``_NEGATION_RE``'s ``\bdo not run\b`` marker checks for, so that marker
# never fires either. The lookahead vetoes "do" specifically when directly
# followed by "not" (the negator shape), leaving every other "do ..." use
# (including "do not run", where "run" is its own independent cue) as real
# signal.
#: ``verify``/``verifying`` carry a negative lookbehind for a ``re-`` prefix
#: (2026-07-26 repro: "Do NOT re-verify claims your prior pass already
#: confirmed clean (... the pytest result ...). Those are settled."). ``\b``
#: matches at the boundary between a hyphen and a following letter exactly
#: as it does at whitespace, so the bare word ``verify`` inside the compound
#: ``re-verify`` satisfied this cue with no lookbehind guard -- "re-verify
#: claims" means "double-check something already confirmed", not "invoke
#: pytest", and the runner token it licensed here sat deep inside an
#: unrelated parenthetical list, nowhere near being the object of that verb.
#: The lookbehind is scoped to ``verify``/``verifying`` only, not the whole
#: cue set: unlike "re-verify", "re-run pytest" (and "re-execute", "re-
#: invoke", ...) genuinely does mean "invoke the runner again" and must stay
#: real signal -- broadening the exclusion to every cue word would silently
#: reopen recall on that legitimate shape.
_IMPERATIVE_CUE_RE = re.compile(
    r"\b(?:run|running|execute|executing|invoke|invoking|launch|launching|"
    r"(?<!re-)verify|(?<!re-)verifying|call|calling|please|just|"
    r"do(?!\s+not\b)|begin|"
    r"beginning|trigger|triggering|perform|performing|kick\s+off|"
    r"fire\s+off|go\s+ahead\s+and)\b",
    re.IGNORECASE,
)

#: "start"/"starting" as a cue is licensed ONLY when it is the word
#: immediately preceding the runner token (the tail of the clause) -- see
#: the exclusion note on ``_IMPERATIVE_CUE_RE`` above.
_START_CUE_TAIL_RE = re.compile(r"\bstart(?:ing)?\s*$", re.IGNORECASE)

#: Prose-shape NEGATIVE patterns -- a runner token appearing as the OBJECT
#: of an ordinary preposition or copula, never as the head of a command.
#: Checked ahead of the lead-strip fallback so a broadened cue set (above)
#: can never override a clause that structurally reads as prose even when
#: it happens to contain a cue-adjacent word elsewhere.
# Explicit prose-shape
# negative patterns per the suggested fix, covering the repro corpus's
# copula/preposition shapes ("is in pytest testpaths", "as a pytest
# oracle", "backed by a re-runnable pytest node id").
_PROSE_NEGATIVE_RE = re.compile(
    r"(?:\bis\s+in\b|\bas\s+an?\b|\bbacked\s+by\b|\bre-runnable\b|"
    r"\babout\b|\bmentions?\b)",
    re.IGNORECASE,
)

_BARE_LINE_LEAD_RE = re.compile(r"^[\s\-*\$\d\.\)]+")

#: An interpreter launch that makes the runner its module, the whole cosmetic-
#: stripped lead: ``python -m pytest <dir>`` on a bare line IS the command head,
#: exactly like a bare ``pytest <dir>``. Without it the bare-line pass dropped
#: every ``python -m`` brief line, so the dispatch deny never saw it.
_INTERPRETER_MODULE_LEAD_RE = re.compile(
    r"^(?:python(?:3(?:\.\d+)?)?(?:\.exe)?|py(?:\s+-3(?:\.\d+)?)?|uv\s+run(?:\s+python3?)?)"
    r"(?:\s+-[A-Za-z]\S*)*?\s+-m\s*$",
    re.IGNORECASE,
)

#: A single lettered ordered-list marker (``a.``, ``B)``) at the very start
#: of the prefix, stripped ahead of ``_BARE_LINE_LEAD_RE`` -- that regex's
#: permissive character class cannot safely include bare letters (doing so
#: would strip the leading letters off ordinary prose words too, e.g.
#: "Run "), so a lettered marker gets its own narrowly-anchored pattern
#: instead: exactly one letter immediately followed by ``.``/``)``.
# Numeric list markers
# (``1.``, ``2)``) were already covered by ``_BARE_LINE_LEAD_RE``; lettered
# markers (``a.``, ``b)``) were not, so a lettered-list command line like
# ``b. pytest`` evaded detection while the numeric equivalent was caught.
_LIST_MARKER_LEAD_RE = re.compile(r"^[A-Za-z][.\)]\s*")

#: Clause boundary for scoping the imperative-cue search (see
#: ``_bare_line_is_command_shaped``) to the CURRENT clause rather than the
#: whole prefix -- a sentence/clause break a cue must not reach across.
#: Restricted to SENTENCE-ending punctuation only (``.``/``;``).
# ``:``/``,`` were
# previously clause boundaries too, so a colon-headed label instruction
# ("Run: pytest", "Verify: pytest" -- an extremely common dispatch-brief/
# README idiom) discarded the cue word into the segment BEFORE the split,
# evading detection even though the cue is a literal member of
# ``_IMPERATIVE_CUE_RE``. A colon/comma used as a label separator is not a
# sentence boundary; only ``.``/``;`` genuinely end a clause for this
# purpose. Verified this does not regress the Defect-A repro below (its
# clause break is a ``.``, unaffected by dropping ``:``/``,``).
# A LINE BREAK was added as a clause boundary, then REVERTED the same day
# (2026-07-28) -- do not re-add it here. This regex is SHARED with the
# reported-speech check (``_REPORTED_SPEECH_RE.search(clause)`` in
# ``classify_text``), which is deliberately designed to reach BACKWARDS
# across a line break -- a modal-negation cue on the preceding line
# ("They said they could not\nrun pytest to confirm.") is otherwise
# invisible to it, and treating a soft-wrapped sentence as two separate
# clauses turned that exact repro into a false "imperative" (the class this
# whole module exists to eliminate), because the negation marker sat on the
# far side of a boundary only ``_cue_is_clause_head`` actually needed. A
# boundary that suits one consumer of this shared regex is not automatically
# safe for the others -- same lesson as the ``:``/``,`` note above, this
# time on line breaks rather than punctuation. The governance check that
# DOES need line-scoping (``_cue_is_clause_head``'s "nothing of substance
# precedes the cue" test -- see ``test_position_imperative_bare_line_
# negation_too_far_above``, 400 chars of unrelated padding on a prior line)
# now does its own newline truncation locally, on the pre-cue text only,
# instead of this module-wide regex doing it for every caller.
_CLAUSE_BOUNDARY_RE = re.compile(r"[.;]")


def _bare_line_is_command_shaped(prefix: str) -> bool:
    """Does the text preceding a runner token on its own bare (non-fenced,
    non-inline-code) line justify treating that token as an actual command
    invocation, rather than a narrative mention of the runner's name?

    Checked in order, first match wins:

    1. False if a prose-shape NEGATIVE pattern (``_PROSE_NEGATIVE_RE``) --
       a preposition/copula that takes the runner as its object -- appears
       in the CURRENT CLAUSE. "... is in pytest `testpaths` and", "as a
       pytest oracle", "backed by a re-runnable pytest node id" -- prose
       that MENTIONS the runner without ever instructing anything be run.
    2. True if an execution-intent verb/phrase (``_IMPERATIVE_CUE_RE``)
       appears in the CURRENT CLAUSE of ``prefix`` -- the text since the
       last ``.``/``;`` -- "Run pytest ...", "then run python3 -m pytest
       ...", "verify with pytest ...", "Run: pytest", "please pytest the
       whole tree", "kick off pytest".
    3. True if nothing but a shell prompt / list marker (numeric OR
       lettered) / whitespace precedes the runner, i.e. the runner IS the
       line's command head once cosmetic lead-in is stripped (a bare
       ``$ pytest -v``, ``b. pytest``, or standalone ``pytest`` line with
       no fence).
    4. False otherwise -- substantial prose precedes the runner with
       neither a recognized cue nor a recognized negative pattern. This is
       a narrower default than "command unless proven prose": broadening
       it further is exactly what re-opens the Defect-A regression (see
       ``_IMPERATIVE_CUE_RE``'s docstring note).

    This is the fix for the 2026-07-25 false-positive class (repro:
    /private/tmp/claude-501/.../guard-false-positive-repro.md): the
    bare-line pass previously classified ANY line containing a runner
    token as a command regardless of what preceded it, so ordinary prose
    describing pytest configuration was indistinguishable from an
    instruction to run pytest. The documented ``_NEGATION_RE`` carve-out
    could never fix this -- these fragments are not negated commands, they
    are not commands at all, and negation only flips the ``position`` of
    an already-detected match, it does not gate detection itself.

    The cue search is CLAUSE-scoped, not whole-prefix -- a second,
    independent false-positive class (2026-07-25, cross-repo/inbox/
    2026-07-25-coordinator-content-repo-em-dispatch-suite-classifier-two-live-defects.md
    Defect A): "Neither consumer may run the test tier or block the
    ceremony. A start ceremony that invokes pytest is a several-minute
    stall ..." has a ``run`` in its FIRST sentence (itself part of a
    prohibition) that, under a whole-prefix search, licensed the bare
    ``pytest`` mention in the wholly separate SECOND sentence. A cue must
    govern the runner token it precedes, not merely co-occur somewhere
    earlier on the same (possibly multi-sentence) line.
    """
    clause = _CLAUSE_BOUNDARY_RE.split(prefix)[-1]
    if _PROSE_NEGATIVE_RE.search(clause):
        return False
    if _IMPERATIVE_CUE_RE.search(clause) or _START_CUE_TAIL_RE.search(clause):
        return True
    lead_source = _LIST_MARKER_LEAD_RE.sub("", prefix, count=1)
    lead = _BARE_LINE_LEAD_RE.sub("", lead_source)
    return not lead.strip() or bool(_INTERPRETER_MODULE_LEAD_RE.match(lead))


#: A HYPHENATED ``re-`` repetition prefix directly touching an imperative
#: cue -- "re-run pytest", "re-execute the suite" -- is part of the cue's
#: OWN head word, not an auxiliary/modal governing it. Stripped from the
#: TAIL of the pre-cue text in ``_cue_is_clause_head`` before the
#: auxiliary/modal/copula check runs, so it is never mistaken for one. The
#: hyphen is REQUIRED (unlike a looser bare-``re`` match): a bare ``re``
#: with no hyphen is not a repetition prefix at all, it is the tail two
#: letters of an ordinary word -- "sessions ARE running" -- and a
#: hyphen-optional version of this pattern strips that "re" right out of
#: "are", silently deleting the very copula the check exists to detect
#: (2026-07-28 regression caught while validating this fix). Mirrors
#: ``_IMPERATIVE_CUE_RE``'s own ``(?<!re-)`` carve-out for ``verify`` in
#: spirit -- that carve-out excludes ``re-verify`` from being a cue at all;
#: this one instead keeps ``re-run`` a cue AND still recognizes it as
#: clause-initial.
_RE_PREFIX_TAIL_RE = re.compile(r"re-\s*$", re.IGNORECASE)

#: Fronted-adverbial boundary. An English imperative may carry a
#: comma-separated adverbial phrase in front of its verb without ceasing to
#: be an imperative ("Before you report back, run pytest across your
#: changes."), and that phrase routinely contains its own subject ("you").
#: The governance check below therefore measures from the LAST comma in the
#: clause rather than from the clause start, so a fronted adverbial is never
#: mistaken for the cue's own subject. A comma is deliberately NOT a
#: ``_CLAUSE_BOUNDARY_RE`` member (that would reopen the "Run: pytest"
#: label-idiom recall hole); it is a boundary for THIS check only.
_FRONTED_ADVERBIAL_BOUNDARY_RE = re.compile(r",")

#: Lead-in that may sit in front of a genuine imperative's verb without
#: making the clause declarative: a coordinating conjunction, a discourse
#: adverb, or any single ``-ly`` manner adverb ("Then run pytest", "Finally,
#: re-run pytest", "Carefully run pytest"). Stripped repeatedly from the
#: START of the pre-cue text before the leftover is tested for substance.
#: Note ``please``/``just`` are absent deliberately -- they are themselves
#: members of ``_IMPERATIVE_CUE_RE``, so the cue search finds THEM first and
#: the pre-cue text is empty before this ever runs.
_IMPERATIVE_LEAD_ADVERB_RE = re.compile(
    r"^(?:(?:and|or|but|so|then|now|next|first|finally|also|again|"
    r"afterwards|subsequently|optionally|ideally|instead)\b|\w+ly\b)\s*",
    re.IGNORECASE,
)

#: Governance test: does anything of SUBSTANCE sit between the start of the
#: cue's own clause-or-fronted-adverbial segment and the cue itself? A
#: genuine English imperative has no overt subject -- the verb IS the clause
#: head -- so any surviving leftover (a subject NP, an auxiliary, a modal, a
#: copula, a governing preposition) means the clause is DECLARATIVE prose
#: about running something rather than an instruction to run it.
#:
#: This replaced a narrower adjacency-only check (2026-07-28) that tested
#: only for an auxiliary/modal/copula sitting IMMEDIATELY before the cue.
#: Adjacency caught the three reported repros but not the class: an
#: intervening adverb ("sessions were repeatedly running pytest", "CI is
#: currently running pytest") or a bare finite verb with no auxiliary at all
#: ("Peer sessions run pytest on a shared worktree") walked straight through
#: it -- the last being the reported incident sentence merely rephrased out
#: of the progressive. A lexicon of auxiliaries is a smaller bag of words
#: than a lexicon of cue verbs, but it is still a bag of words; presence of
#: a subject is the structural property that actually discriminates.
_SUBSTANTIVE_LEFTOVER_RE = re.compile(r"\w")


def _cue_is_clause_head(clause: str) -> bool:
    """Does an imperative cue found in ``clause`` (per ``_IMPERATIVE_CUE_RE``
    / ``_START_CUE_TAIL_RE``) sit at the HEAD of its own clause -- i.e. is
    the cue verb the first thing of substance in the clause, the way a real
    English imperative's verb always is?

    This is the STRUCTURAL predicate that ``_bare_line_is_command_shaped``'s
    lexical cue search cannot express on its own: a bag-of-words cue match
    has no notion of what governs the runner token, only that the word
    appears somewhere in the clause. An English imperative has no overt
    subject -- "run pytest", "Please run pytest", "re-run pytest", "Then run
    pytest", "Before you report back, run pytest" (the fronted adverbial's
    own "you" is measured off by ``_FRONTED_ADVERBIAL_BOUNDARY_RE``). Every
    false-positive repro in the 2026-07 corpus instead has a subject sitting
    in front of the cue, with or without an auxiliary:

    - "Neither consumer **may run** the test tier" (subject + modal)
    - "they **could not run** pytest to confirm" (subject + modal + negator)
    - "other sessions **are running** pytest" (subject + copula)
    - "CI **is currently running** pytest" (subject + copula + adverb)
    - "Peer sessions **run** pytest on a shared worktree" (subject, no aux)
    - "an attitude toward **running** pytest daily" (governing preposition)

    Negative spec -- what this deliberately does NOT do. It does not decide
    whether a match is emitted at all: ``_bare_line_is_command_shaped``
    still owns that gate, and per DR-088 layer 2's negative spec (module
    docstring) a match is never suppressed once found. It decides only
    whether the caller (``classify_text``) may report the strongest
    ``"imperative"`` position for an already-included match, or must fall
    back to ``"descriptive"`` (see ``SuiteMatch``'s ``position`` docstring).
    Widening the label set is in charter; narrowing the match
    set is not, and this function must never grow into doing so.

    Returns ``True`` when no cue is found at all: the caller only reaches
    for this after already establishing a command-shaped bare line
    elsewhere (a cue-bearing clause, or a bare command line with nothing
    but cosmetic lead-in, which by construction has no subject in front of
    it).

    Recall bias is deliberate and asymmetric. A clause whose grammar this
    cannot resolve loses only the ``"imperative"`` label, and layer 2 is
    defence-in-depth over layer 3's identity leg, which fail-CLOSES on any
    suite-shaped argv carrying a top-level ``agent_id`` and never consults
    this path. A false positive is the costlier error: each one applies live
    pressure toward the repo-root sentinel that disables the guard for every
    dispatch.

    Known-open gap (P2, review 2026-07-28, not fixed here): a cue word that
    is itself a gerund-subject head is not distinguished from the same word
    used as an imperative verb -- "Only running pytest is required to
    confirm this." strips the sole preceding word "Only" as a lead adverb
    (``_IMPERATIVE_LEAD_ADVERB_RE``'s ``\\w+ly`` alternative), leaving no
    leftover, so this returns ``True`` for a declarative gerund-subject
    sentence. The more obvious-looking counterexample -- an ordinary
    ``-ly``-ending NOUN as a bare subject ("Assembly runs the tests",
    "Italy runs pytest") -- is NOT actually realizable: English
    subject-verb agreement forces the ``-s`` verb form after a singular
    subject like that, which ``_IMPERATIVE_CUE_RE`` does not match (no
    ``\\brun\\b`` hit on "runs"), and the plural form that would take the
    bare verb ends in ``-ies``, not ``-ly`` ("families", not "familys").
    The live shape of this gap is specifically cue-as-gerund-subject, as
    above -- left open rather than fixed, consistent with this function's
    own stated recall bias (a false positive is the costlier error).

    Known-open gap (P3, review 2026-07-28, not fixed here): a fronted
    adverbial WITHOUT a comma is not measured off by
    ``_FRONTED_ADVERBIAL_BOUNDARY_RE`` at all (that boundary is comma-only
    by construction), so "After merging your change run pytest to confirm."
    leaves the whole "After merging your change " phrase as leftover and
    this returns ``False`` -- a real imperative demoted to
    ``"descriptive"``, not promoted to a false ``"imperative"``. This
    module's own hedge ("Before you report back, run pytest" still denies)
    is therefore COMMA-DEPENDENT, not comma-independent as a looser reading
    of that example might suggest. Deliberately left unfixed: stripping a
    leading subordinator-headed phrase to close this gap would also strip
    it from a genuinely declarative clause ("After the peer sessions run
    pytest nightly, the dashboard updates") and promote THAT to a false
    ``"imperative"`` -- trading a cheap false negative (caught by layer 3's
    identity leg, which fail-CLOSES on real argv and never consults this
    path) for the expensive false positive this whole module exists to
    eliminate. See ``test_position_fronted_adverbial_without_comma_stays_
    descriptive_deliberate_gap`` for the pinned behavior and the do-not-fix
    rationale restated at the call site.
    """
    m = _IMPERATIVE_CUE_RE.search(clause) or _START_CUE_TAIL_RE.search(clause)
    if not m:
        return True
    # Line-scope the pre-cue text FIRST, before the fronted-adverbial comma
    # split: ``clause`` (per ``_CLAUSE_BOUNDARY_RE``, punctuation-only) can
    # legitimately span multiple lines -- that reach is what the reported-
    # speech check needs (see ``_CLAUSE_BOUNDARY_RE``'s docstring) -- but a
    # cue's OWN governance must not look further back than its own line, or
    # an unrelated preceding line's prose (or, worse, hundreds of characters
    # of padding) reads as a subject sitting in front of this line's cue.
    # See ``test_position_imperative_bare_line_negation_too_far_above``.
    before = clause[:m.start()].rsplit("\n", 1)[-1]
    before = _FRONTED_ADVERBIAL_BOUNDARY_RE.split(before)[-1]
    before = _RE_PREFIX_TAIL_RE.sub("", before)
    before = _LIST_MARKER_LEAD_RE.sub("", before.lstrip(), count=1)
    before = _BARE_LINE_LEAD_RE.sub("", before)
    previous = None
    while previous != before:
        previous = before
        before = _IMPERATIVE_LEAD_ADVERB_RE.sub("", before)
    return not _SUBSTANTIVE_LEFTOVER_RE.search(before)


_SENTENCE_PUNCTUATION_CHARS = ".,;:!?"


def _strip_sentence_punctuation(candidate: str) -> str:
    """Blank out token-final sentence punctuation in a PROSE candidate so an
    ordinary written instruction still tokenizes as the command it is.

    Prose ends sentences with punctuation and argv does not. "run pytest."
    handed to the tokenizer verbatim yields ``argv[0] == "pytest."``, which
    matches no known runner, so the whole match was dropped -- the guard saw
    nothing at all. That made layer 2 fire on the sloppily-punctuated half of
    its input and miss the well-punctuated half ("run pytest.", "run npm
    test.", "run python3 -m pytest."), which is the most natural way to write
    the very instruction it exists to catch.

    Replaces rather than deletes, preserving string length: every span this
    classifier reports is an offset into the ORIGINAL text, and a
    length-changing normalization would silently slide every subsequent
    ``matched_text``/``span`` off its real position.

    Prose-path only. ``classify_command`` (layer 3, real argv from a live
    Bash call) must never be normalized this way -- a trailing ``.`` there is
    a real argument the shell actually passed, not a typographic artifact.

    Quote-aware: punctuation inside a single- or double-quoted span is left
    untouched, even when it is itself followed by whitespace ("run pytest -m
    'not slow: fast'." has a colon-then-space *inside* the quoted ``-m``
    expression). A quote-blind pass would blank that colon along with the
    genuine sentence-final period, corrupting the quoted expression's content
    before it reaches the tokenizer -- caught 2026-07-28 via repro
    ``"run pytest -m 'not slow: fast'."`` denying with ``matched_text ==
    "pytest -m 'not slow  fast'"``. Quote tracking here is a simple toggle
    (no backslash-escape handling), matching ``_tokens``'s own ``shlex``
    call's usual input shape for this guard rather than a full shell-quoting
    grammar.
    """
    chars = list(candidate)
    in_squote = False
    in_dquote = False
    n = len(chars)
    for i, ch in enumerate(chars):
        if ch == "'" and not in_dquote:
            in_squote = not in_squote
            continue
        if ch == '"' and not in_squote:
            in_dquote = not in_dquote
            continue
        if in_squote or in_dquote:
            continue
        if ch in _SENTENCE_PUNCTUATION_CHARS:
            nxt = chars[i + 1] if i + 1 < n else None
            if nxt is None or nxt.isspace():
                chars[i] = " "
    return "".join(chars)


def _mask(text: str, spans: Sequence[Tuple[int, int]]) -> str:
    """Blank out ``spans`` in ``text`` (newlines preserved) so a later regex
    pass over the result cannot re-match content already claimed by an
    earlier pass (fenced code, then inline code), while every offset into
    the ORIGINAL string stays valid."""
    chars = list(text)
    for s, e in spans:
        for i in range(s, min(e, len(chars))):
            if chars[i] != "\n":
                chars[i] = " "
    return "".join(chars)


def _fence_spans(
    text: str,
) -> Tuple[List[Tuple[int, int, int, int]], Optional[Tuple[int, int, int, int]]]:
    positions = [m.start() for m in re.finditer(r"```", text)]
    fences: List[Tuple[int, int, int, int]] = []
    i = 0
    while i + 1 < len(positions):
        open_pos, close_pos = positions[i], positions[i + 1]
        nl = text.find("\n", open_pos + 3)
        content_start = nl + 1 if nl != -1 and nl < close_pos else open_pos + 3
        fences.append((content_start, close_pos, open_pos, close_pos + 3))
        i += 2
    unterminated = None
    if i < len(positions):
        open_pos = positions[i]
        nl = text.find("\n", open_pos + 3)
        content_start = nl + 1 if nl != -1 else open_pos + 3
        unterminated = (content_start, len(text), open_pos, len(text))
    return fences, unterminated


_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


def _iter_prose_candidates(text: str) -> List[Tuple[int, str, str, int, int]]:
    out: List[Tuple[int, str, str, int, int]] = []

    def _add_block(sub_start: int, content: str, base_position: str,
                   window_start: int, window_end: int) -> None:
        offset = 0
        for line in content.splitlines(keepends=True):
            line_body = line.rstrip("\n")
            if line_body.strip():
                out.append((sub_start + offset, line_body, base_position,
                           max(0, window_start), min(len(text), window_end)))
            offset += len(line)

    fences, unterminated = _fence_spans(text)
    fenced_full_spans = [(f[2], f[3]) for f in fences]
    if unterminated:
        fenced_full_spans.append((unterminated[2], unterminated[3]))

    for content_start, content_end, open_start, close_end in fences:
        _add_block(content_start, text[content_start:content_end], "fenced_code",
                  open_start - _NEGATION_LOOKBACK, close_end + 50)

    if unterminated:
        content_start, content_end, open_start, _tail = unterminated
        _add_block(content_start, text[content_start:content_end], "unknown",
                  open_start - _NEGATION_LOOKBACK, content_end)

    masked_for_inline = _mask(text, fenced_full_spans)
    inline_spans: List[Tuple[int, int, int, int]] = []
    for m in _INLINE_CODE_RE.finditer(masked_for_inline):
        inline_spans.append((m.start(1), m.end(1), m.start(), m.end()))

    for content_start, content_end, full_start, full_end in inline_spans:
        line_start = text.rfind("\n", 0, full_start) + 1
        line_end_idx = text.find("\n", full_end)
        line_end = line_end_idx if line_end_idx != -1 else len(text)
        # Same reach as the fenced/bare-line passes: a negation marker on the
        # PRECEDING line ("Do not run this:\n`pytest`") is otherwise
        # invisible to a window confined to the backtick-span's own line.
        _add_block(content_start, text[content_start:content_end], "inline_code",
                  line_start - _NEGATION_LOOKBACK, line_end)

    masked_for_bare = _mask(masked_for_inline, [(s[2], s[3]) for s in inline_spans])
    for line_match in re.finditer(r"[^\n]+", masked_for_bare):
        line = line_match.group(0)
        if not line.strip():
            continue
        prefilter_match = _RUNNER_PREFILTER_RE.search(line)
        if not prefilter_match:
            continue
        if not _bare_line_is_command_shaped(line[:prefilter_match.start()]):
            continue
        candidate_start = line_match.start() + prefilter_match.start()
        real_candidate = _strip_sentence_punctuation(
            text[candidate_start:line_match.end()])
        out.append((candidate_start, real_candidate, "imperative",
                   max(0, line_match.start() - _NEGATION_LOOKBACK), line_match.end()))

    return out


def _resolve_position(text: str, abs_start: int, base_position: str,
                      window_start: int, window_end: int) -> str:
    w_start = max(0, window_start)
    w_end = min(len(text), window_end)
    window = text[w_start:w_end]
    if _NEGATION_RE.search(window):
        return "negated"
    # Reported-speech is checked in the BACKWARD-ONLY, CLAUSE-scoped slice of
    # the same already-computed ``window`` -- never a second, independently
    # windowed regex pass. This is deliberately NARROWER than
    # ``_NEGATION_RE``'s reach (which scans the whole window, forward and
    # back, across clause boundaries): a reported-speech cue several
    # sentences before a genuinely separate, later imperative command on the
    # same physical line must NOT suppress that later command. Repro this
    # guards: "They could not run pytest. Run `pytest -q` yourself and
    # report the result." -- the first clause's "could not run" is reported
    # speech (and is itself correctly classified "reported" when ``pytest``
    # there is picked up as its own bare-line match), but must not bleed
    # forward and demote the SECOND, genuinely imperative `pytest -q`
    # command out of "imperative".
    backward = window[:max(0, abs_start - w_start)]
    clause = _CLAUSE_BOUNDARY_RE.split(backward)[-1]
    if _REPORTED_SPEECH_RE.search(clause):
        return "reported"
    if base_position == "imperative" and not _cue_is_clause_head(clause):
        # The bare-line pass's own gate (``_bare_line_is_command_shaped``)
        # already decided this mention is command-shaped enough to include
        # -- per DR-088 layer 2's negative spec (module docstring) a found
        # match is never dropped. This is the STRUCTURAL check on TOP of
        # that inclusion decision: the cue word is present in the clause,
        # but does not GOVERN the runner token as the clause's own head verb
        # (a subject or auxiliary/modal/copula sits in that position
        # instead), so the strongest "imperative" label is withheld in
        # favor of "descriptive" -- see ``_cue_is_clause_head``.
        return "descriptive"
    return base_position


def classify_text(text: str, *, cwd: Optional[str] = None) -> List[SuiteMatch]:
    if not isinstance(text, str) or not text:
        return []

    repo_root = resolve_git_root(cwd) or cwd
    testpaths = _read_testpaths(repo_root)
    configured = _configured_test_cmds(repo_root)

    matches: List[SuiteMatch] = []
    for abs_start, line_body, base_position, window_start, window_end in _iter_prose_candidates(text):
        for m in _classify_command_core(line_body, cwd, testpaths, configured):
            match_start = abs_start + m.span[0]
            match_end = abs_start + m.span[1]
            position = _resolve_position(text, match_start, base_position, window_start, window_end)
            matches.append(dataclasses.replace(m, span=(match_start, match_end), position=position))
    return matches


@dataclasses.dataclass(frozen=True)
class PrecisionMatch:

    detected: str
    matched_text: str
    span: Tuple[int, int]
    position: str
    directory_args: List[str]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "detected": self.detected,
            "matched_text": self.matched_text,
            "span": list(self.span),
            "position": self.position,
            "directory_args": list(self.directory_args),
        }


def _classify_command_precision_core(
    command: str,
    cwd: Optional[str],
    testpaths: Sequence[str],
    configured: Sequence[ConfiguredCmd],
    *,
    syntactic: bool = False,
) -> List[PrecisionMatch]:
    out: List[PrecisionMatch] = []
    if not command or (not cwd and not syntactic):
        return out

    # Text mode: a span carrying a directory positional is the precision
    # target even though the identity leg also flags it as suite-shaped.
    suite_spans = [] if syntactic else [
        m.span for m in _classify_command_core(command, cwd, testpaths, configured)
    ]

    def _is_suite_shaped(seg_start: int, seg_end: int) -> bool:
        return any(s < seg_end and seg_start < e for s, e in suite_spans)

    for seg_text, start, end in _segments_with_spans(command):
        stripped = seg_text.strip()
        if not stripped:
            continue
        lead = len(seg_text) - len(seg_text.lstrip())
        trail = len(seg_text) - len(seg_text.rstrip())
        seg_start, seg_end = start + lead, end - trail
        if _is_suite_shaped(seg_start, seg_end):
            continue

        tokens = _tokens(stripped)
        argv = _strip_command_prefix(tokens)
        if not argv:
            continue

        if _base(argv[0]) in _PYTEST_HEADS:
            label = "pytest"
        elif _pytest_module_args(argv) is not None:
            label = "python -m pytest"
        else:
            continue

        dir_args = _pytest_directory_args([argv], cwd, syntactic)
        if not dir_args:
            continue

        out.append(PrecisionMatch(
            detected=label,
            matched_text=_sanitize(stripped),
            span=(seg_start, seg_end),
            position="imperative",
            directory_args=list(dir_args),
        ))
    return out


def classify_command_precision(command: str, *, cwd: Optional[str] = None) -> List[PrecisionMatch]:
    if not isinstance(command, str) or not command or not cwd:
        return []
    repo_root = resolve_git_root(cwd) or cwd
    testpaths = _read_testpaths(repo_root)
    configured = _configured_test_cmds(repo_root)
    return _classify_command_precision_core(command, cwd, testpaths, configured)


def classify_text_precision(text: str, *, cwd: Optional[str] = None) -> List[PrecisionMatch]:
    if not isinstance(text, str) or not text:
        return []

    repo_root = (resolve_git_root(cwd) or cwd) if cwd else None
    testpaths = _read_testpaths(repo_root)
    configured = _configured_test_cmds(repo_root) if repo_root else []

    matches: List[PrecisionMatch] = []
    for abs_start, line_body, base_position, window_start, window_end in _iter_prose_candidates(text):
        for pm in _classify_command_precision_core(
            line_body, cwd, testpaths, configured, syntactic=True
        ):
            match_start = abs_start + pm.span[0]
            match_end = abs_start + pm.span[1]
            position = _resolve_position(text, match_start, base_position, window_start, window_end)
            matches.append(dataclasses.replace(pm, span=(match_start, match_end), position=position))
    return matches
