"""
coordinator_core.workstream_complete — the `workstream-complete-assemble`
computed-skill engine.

Purpose: computes `/workstream-complete`'s full ceremony spine (Step 0
session-shape detection through Step 4 final summary) into one read-only
decision object per the frozen contract, and exposes a standalone MUTATING
`apply` half (see `coordinator_core.workstream_complete.apply`, C4) that
executes the computed `directives[]` against the resolved `judgment_points[]`
dispositions. This is the wiring seam (C3,
`docs/plans/2026-07-26-workstream-complete-computed-frontage.md`) that folds
the seven directive/judgment submodules (`directives_lessons_plan.py`,
`directives_completion.py`, `directives_memo_lifecycle.py`,
`directives_review.py`, `directives_commit_tail.py`,
`directives_session_hygiene.py`, `judgments.py`) into this module's `brief()`
— this package is the first multi-module computed-skill assembler in the
tree (D-4/F6 of the same plan); every submodule is a pure, `__init__`-
independent builder, and this module is the ONLY one that reads the
CONSUMES_MANIFEST, assembles the 8-key envelope, and exposes the CLI.

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Branches computed against: coordinator-content-repo coordinator/skills/workstream-complete/SKILL.md
Spec backlink: docs/plans/2026-07-26-workstream-complete-computed-frontage.md,
chunk C3 (wiring the manifest/submodules/apply-verb landed here). Original
compute-only convert: docs/plans/2026-07-21-canonical-resolution-engine.md,
chunk W2-B1.

Registration seam: this module ships no bash veneer and needs none — it is
consumed directly by the `coordinator/bin/workstream-complete-assemble`
trampoline, which delegates its entire `argv` to this module's `main()`
(direct-import template-variant #1, mirrors `pickup-assemble`; DR-088 ladder
discipline). `main()` dispatches TWO subcommands — `brief` (this module,
read-only) and `apply` (`coordinator_core.workstream_complete.apply`,
mutating) — through the SAME trampoline binary, matching
`workday-complete-assemble`'s one-trampoline-two-verbs precedent (AC9) rather
than a second generated shim pair.

READ-ONLY, by construction: every function in THIS module only reads
disk/git state. Mutating actions are returned as `directives[]` entries
naming an existing atomic CLI (see CONSUMES_MANIFEST below) — this module
never shells out to a mutating verb, never writes a file, and never runs
`git fetch`/`git commit`. ONE exception: `drain_terminal_sizings`, called from
`build_directives` only under `drain_sizings=True` (`brief(commit=True)`, the real CLI), archives terminal sizings
in-process (never raises; its fault is advisory). The MUTATING half otherwise lives entirely in
`coordinator_core.workstream_complete.apply` (C4), never here.

Consumes manifest (orchestrates, reimplements none) — see CONSUMES_MANIFEST
for the literal tuple; grouped here by which submodule names each CLI:
    coordinator/bin/wsc-session-disposition.py (loaded by file path, see
        `_load_bin_module` — a hyphenated bin script, not a package)
        -> resolve_session_id / resolve_disposition, folded into
        gates.session_shape. NOT a CONSUMES_MANIFEST member (loaded
        in-process, never dispatched as a directive).
    wsc-coverage-gate-runner.py, check-workstream-complete-deletion-blocks.py,
        archive-session-scope.py -> this module's own pre-existing Step
        2.4/2.9/2.67/3 directive spine (unchanged from Convert #2, save the
        renames noted in the Negative-spec below). (`wsc-tail.py` was also
        part of this spine; removed in the ceremony.wsc_tail kill,
        2026-08-23.)
    coordinator-lesson-add, coordinator-queue-append, archive-stamp-cli,
        coordinator-harvest-deferrals -> `directives_lessons_plan.py` (C2a).
        The first two are emitted only when `_lesson_capture_reachable()`
        is True (C11, AC15) -- see CONSUMES_MANIFEST's own docstring and
        Negative-spec below for why they stay manifest members regardless.
    coordinator-complete-entry.py, coordinator-fold-execution-record ->
        `directives_completion.py` (C2b). (`reconcile-completion-commits.py`
        was also named here; removed by PM ruling, 2026-08-23.)
    (archive-stamp-cli, archive-session-scope.py, both already listed above) ->
        `directives_memo_lifecycle.py` (C2c) contributes no CLI beyond those
        two already-manifested names.
    regenerate-orientation-cache, check-machine-local-regeneratability.py,
        sweep-terminal-handoffs.py, sweep-terminal-sizings.py ->
        `directives_session_hygiene.py` (C2i). The handoff sweep is the
        close's mandatory terminal-baton drain (PM ruling 2026-09-03,
        carried by cross-repo/inbox/2026-09-03-coordinator-content-repo-em-close-verbs-
        must-emit-a-terminal-handoff-drain-directive.md) — unconditional,
        emitted last. The sizings sweep is its sibling (C3,
        docs/plans/2026-09-03-close-verb-archival-stops-asking-for-wri.md):
        `fleet.archive_terminal_sizings` already existed with no caller —
        emitted last, immediately after the handoff sweep. Step 2.96's completeness-
        checklist WARN gate has NO backing CLI (a pure read+render, per that
        module's own Design note) and is surfaced as `gates.completeness_
        checklist`, never a `directives[]` entry.
    review-brightline-gate.py, freeze-review-diff.py,
        classify-dispatch-shape.py ->
        `directives_review.py` (C2d). `wsc-coverage-gate-runner.py`'s
        `coverage-gate` subcommand was already removed (K-001) and its
        `write-trail` subcommand was DROPPED here (C12) rather than wired a
        second time. The trail builders (`build_write_review_trail_directive`,
        `build_write_trail_directives`) are deleted (DR-372/DR-374); see the
        C12 drop-note below.
    session-claim-cli, emit-cadence -> `directives_commit_tail.py` (C2e).
        (`archive-session-scope.py` already manifested; this module's own pre-existing
        `d-close-tail-args`/`d-tail` inline builders were superseded by
        `directives_commit_tail.py`'s `build_close_tail_args_directive`/
        `build_wsc_tail_directive` — see Negative-spec. Both builders, and
        `wsc-tail.py`, were removed in the ceremony.wsc_tail kill,
        2026-08-23.)
    coordinator_core.contract.decision_object.envelope.build_envelope / emit
        -> the 8-key envelope + fail-loud validation chokepoint.
    coordinator_core.contract.decision_object.judgment.build_judgment_point /
        build_untrusted_gate_judgment_point / build_disposition
        -> judgment_points[] construction (this module's own 2 pre-existing
        points; `judgments.py`'s 29 preserved points import the same
        constructors independently).
    coordinator_core.pickup_assemble.resolve_repo_root -> AC8's shared-resolver
        repoint (see Negative-spec for what this replaces, and for the
        "zero-spawn" claim that repoint did NOT earn).

Negative-spec:
    - Do NOT add a mutating code path here. A finding that "the assembler
      should just do X" for any X that writes to disk, stages a commit, or
      calls an op belongs in `directives[]`, not in a new function body.
    - RETARGETED (Ruling 4, C9, 2026-08-21 rebuild-the-three-ceremony-
      assemblers plan): leg B of `gates.consumed_handoff_completeness`
      (`_dispatch_has_live_children`) no longer dispatches the
      `handoff.has_live_children` op — that op answered "does any live
      handoff name me as predecessor" by walking state/handoffs/ +
      archive/handoffs/ + archive/completed/ on every call, 1.6-1.7s across
      this module's 3 call sites. The successor's mint already knows its
      predecessor and already writes to the predecessor's own frontmatter
      at that same moment (`baton_assemble/apply.py ::
      _dispatch_handoff_supersede_predecessor`'s composed
      `handoff.archive_transition` mode="supersede" call stamps
      `continued_into` onto the predecessor, via `_supersede_continued`,
      the ONE writer of that field) — so leg B now reads that single
      write-time back-edge off the candidate's OWN frontmatter, a
      single-file read, never a corpus walk and never a persisted reverse
      index. Absent/unreadable back-edge degrades to the SAME
      `exit_code=2` indeterminate leg-B shape the retired op dispatch
      returned on its own failure ladder — it is never a signal to fall
      back to scanning the corpus. This carve-out is otherwise unchanged
      from the one it replaces: this module still never writes to disk,
      stages a commit, or mutates state to answer this question.
    - Do NOT re-implement `wsc-session-disposition.py`'s 3-detector chain
      here — it is loaded and called, not ported a second time.
    - `resolve_repo_root` is now `coordinator_core.pickup_assemble.
      resolve_repo_root` (AC8), not a local `subprocess.run(["git",
      "rev-parse", ...])` call. Convert #2 shipped the plain-subprocess
      version and flagged this repoint as "out of scope for this chunk" in
      its own docstring; C3 closes it.
      **CORRECTED 2026-08-11 (C5, docs/plans/2026-08-11-ceremony-closes-
      against-a-foreign-repo.md): this repoint is NOT "zero-spawn," and the
      text here claimed it was.** `pickup_assemble.resolve_repo_root` itself
      runs `git rev-parse --show-toplevel` through `_run_git` — the repoint
      relocated the one spawn into the shared resolver, it did not remove it.
      The AC8 spawn-budget accounting in `docs/plans/2026-08-01-wsc-
      completeness-gate-and-pickup-successor.md` § C3 was computed off this
      false premise and understates the true cost by one spawn per call, at
      both call sites (`apply.py::_lazy_repo_root` and this module's
      `root = repo_root or resolve_repo_root()`). Reported, not re-baselined:
      the resolver's behaviour is deliberately unchanged.
      Same public `Optional[Path] -> Optional[Path]` signature, so this is a
      straight import substitution — no caller-visible behavior change (no
      test asserted anything about the subprocess mechanics itself, only the
      black-box `Optional[Path]` contract).
    - `d-claim-plan` (Convert #2's original Step 2.4 predicate-scoping
      directive, `wsc-coverage-gate-runner.py claim-plan <slug>`) is
      SUPERSEDED by `directives_lessons_plan.py`'s `d-claim-plan-execution-
      lock` — identical underlying CLI call, richer sibling (adds
      `d-stamp-plan-implemented` alongside it per C2a). Emitting both would
      double-dispatch the same idempotent claim-plan call under two ids;
      C3 keeps only the new name. `d-coverage-gate`'s `depends_on` is
      repointed onto `d-claim-plan-execution-lock` accordingly.
    - `d-close-archive-session` (Convert #2's original, `archive-session-scope.py
      archive-session --sid <sid>`) was SUPERSEDED by `directives_commit_
      tail.py`'s `d-archive-session-claim` — byte-identical CLI/args,
      `depends_on` repointed onto the new tail directive. Same
      double-dispatch rationale as above. That superseding directive was
      itself later removed from the assembly (2026-07-28) — see the Step
      3/3.5/3.6 call site below for why, and `directives_commit_tail.py`'s
      Step 3.5 section for the builder's removal.
    - `d-close-tail-args` / `d-tail` (Convert #2's originals) are SUPERSEDED
      by `directives_commit_tail.py`'s `build_close_tail_args_directive`
      (same id, richer implementation) / `build_wsc_tail_directive` (id
      RENAMED to `d-run-wsc-tail` — the census's own name for the Step 3
      keystone call, carrying the 5-way exit ladder this module's docstring
      names). **Known consequence, flagged rather than silently absorbed:**
      the PRE-EXISTING `coordinator_core/workstream_complete/
      test_workstream_complete.py` (authored for Convert #2, not owned by
      any chunk in this plan's file-overlap table) hardcodes two
      `"d-tail" in ids` assertions and one closed-set `_KNOWN_CLIS` check
      that enumerates every directive `.cli` against `{wsc-coverage-gate-
      runner.py, check-workstream-complete-deletion-blocks.py, archive-session-scope.py,
      wsc-tail.py}` — no wiring of C2a-i's actual output can keep that
      specific test green, since `_KNOWN_CLIS` is a closed 4-entry set and
      ANY additional directive (even one gated correctly) fails it. This is
      a genuine plan gap (no chunk in the overlap table owns updating or
      retiring that file) surfaced to the EM in this chunk's return report,
      not something this module works around.
    - The trail builders (`build_write_review_trail_directive`,
      `build_write_trail_directives`) are deleted (DR-372/DR-374), so no
      `d-write-trail*` directive exists to wire or duplicate; see the C12
      drop-note below.
    - C11 (AC15): `coordinator-lesson-add`/`coordinator-queue-append`
      DIRECTIVES are gated on `_is_dispatch_engine_stamped()`, not on
      `decisions["lessons"]` presence — a caller supplying lessons no
      longer guarantees either fires; reachability does. The fallback
      route (`preflight.lesson_capture_route`) is the sanctioned
      substitute on an unstamped clone. Both names STAY in
      CONSUMES_MANIFEST (unlike a member dropped entirely) because
      `apply.py::_CLI_DISPATCH` is built from that same tuple — see
      CONSUMES_MANIFEST's own docstring for the confirmed regression
      dropping them caused.
    - Several CONSUMES_MANIFEST members genuinely cannot fire under
      `test_workstream_complete_contract.py`'s (C1) synthetic `tmp_path`
      sweep — `archive-stamp-cli`/`coordinator-harvest-deferrals` need a REAL
      `docs/plans/<slug>.md` file on disk (the submodule's own
      `resolve_governing_plan_with_source` deliberately verifies existence rather than
      trusting a bare slug — the module's own "do NOT invent a plan to
      reconcile against" negative-spec); `coordinator-complete-entry.py`/
      `reconcile-completion-commits.py`/`coordinator-fold-execution-record`
      need a real `archive/` or `docs/project-tracker.md` (or a real
      `state/subagent-share/` sidecar dir); `regenerate-orientation-cache`
      needs a caller-decided pinboard note; `freeze-review-diff.py`/
      `classify-dispatch-shape.py` need
      caller-resolved review-partition/plan-file facts the sweep's fixed
      `_rich_decisions` payload does not carry. C1's own module docstring (its "Coverage caveat" section)
      names this exact class of gap as legitimate, expected residual red —
      "either widen the sweep... or add a named dispatched-worker-only
      exception" — neither of which is this chunk's file scope. This module
      does NOT fabricate synthetic decision values to force these dead
      under the sweep; that would be modeling a fact this engine cannot
      verify from real disk/caller state.
    - FINDING, not a change (P024-C5, docs/plans/2026-09-06-three-assembler-
      briefs-under-the-brightline.md; C3 disposition for this brief: holds):
      no call site in this module, `directives_commit_tail.py`,
      `directives_memo_lifecycle.py`, `session_identity.py`, or
      `baton_assemble/__init__.py`/`apply.py` was routed onto
      `pickup_assemble._dispatch_git_readmodel` (AST-counted: 7 non-test
      sites across this package, 6 in `baton_assemble`). The read-model's
      `log`/`cat-file`/`rev-parse`/`show` dispatch only serves narrow pinned
      shapes (`_dispatch_log`'s `--oneline`, `-1 --format=%ct [...]`, `-1
      --follow -S<needle> --`; `cat-file -e`; bare-token `rev-parse`; `show
      <rev>:<path>`) — not the shapes these modules actually spawn:
      `cat-file --batch-check=...`, `log --since=/--no-merges/--no-walk
      --format=...trailers...`, `rev-parse <sha>~1`, and the dominant real
      cost, `show --raw --numstat --format=... <shas>` (peer/session
      attribution, `directives_commit_tail.chunked_show_numstat_blocks`).
      Sizing at the brief() gate path (`test_gate_path_spawn_budget.py`,
      budget 4) lands on `show --numstat` and the two sanctioned residual
      spawns (`status`, `merge-base`) — verbs the dispatch table excludes
      from the read-model by design (`_RUN_GIT_SPAWN_VERBS`). Routing any of
      these onto the read-model as-is would silently degrade every call to
      the uniform read-model-miss fallback (`_GitReadModelError` ->
      `returncode=1`), not save a spawn. Extending the read-model to cover
      them is a new shared git-facts abstraction this row's own body rules
      out; importing `pickup_assemble`'s private dispatch across the package
      boundary as-is is the same shape it also rules out. No spawn-reducing
      edit is made.
"""
from __future__ import annotations

from coordinator_core.timestamps import with_age as _with_age

import copy
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
import traceback

import yaml
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, NamedTuple, Optional, Sequence

from coordinator_core.bin_lib_binding import exec_module_bin_bound
from coordinator_core.frontmatter.body_blocks import LocateStatus
from coordinator_core import wire_paths
from coordinator_core.wire_paths import plans_dir as _plans_dir
from coordinator_core.ops.plan_tasks_render import load_rows
from coordinator_core.ceremony_common.json_payload_flag import (
    detect_conflicting_payload_channels,
    resolve_json_payload_flag,
)
from coordinator_core.ops.review_brightline_gate import classify_surface
from coordinator_core.ops.review_brightline_gate import _is_noise_path  # C5: code_loc noise exclusion, same predicate as C1
from coordinator_core.ops.review_brightline_gate import _is_prose_bearing_path  # 2026-08-20: code_loc stops counting prose, same predicate as the brightline gate's mandate arms
from coordinator_core.ops.review_brightline_gate import _is_ceremony_exhaust_path  # 2026-08-29: a .json ceremony receipt is neither noise nor prose; same predicate as the gate's mandate arms
from coordinator_core.coverage import _is_planning_artifact_path  # review finding P2: planning-artifact LOC de-weight
from coordinator_core.coverage import (  # 2026-08-12: numstat rename-row resolution, shared with review_brightline_gate.py (see this module's own site below)
    _REVIEW_SCALE_BARE_RENAME_RE,
    _REVIEW_SCALE_BRACED_RENAME_RE,
    _resolve_numstat_row_path,
)
from coordinator_core.ops.review_brightline_gate import _PLANNING_LOC_WEIGHT  # review finding P2: same de-weight, same constant

from coordinator_core.contract.apply_base import normalize_decisions
from coordinator_core.contract.decision_object.envelope import build_envelope, emit
from coordinator_core.contract.decision_object.judgment import (
    build_disposition,
    build_judgment_point,
    build_untrusted_gate_judgment_point,
    partition_reportable,
)
from coordinator_core.frontmatter.schema_validate import parse_frontmatter
from coordinator_core.frontmatter.schema_validate import describe as _describe_vendored_schema  # C11 (AC15): lesson_capture_route fallback shape -- pure in-process read, never IPC/warm dispatch, so DR-315's stamp gate never applies to it
from coordinator_core.ops.ceremony.wsc_disposition import (
    LEGACY_PREDECESSOR_CONSUMED,
    MEMO_PREDECESSOR,
    PREDECESSOR_CONSUMED,
    SINGLE_SESSION,
    canonicalize,
)
from coordinator_core.ipc import _is_dispatch_engine_stamped  # noqa: SLF001 - C11: cold-fallback reachability check, coordinator-lesson-add needs schema.describe (DR-315 s2)
from coordinator_core.ops.fleet._common import handoff_archive_dest
from coordinator_core.orientation.regenerate_cache import (  # C3 pinboard idempotence wiring (2026-08-08 bug-backlog): resolves the cache file this call site's read_existing_pinboard needs
    read_existing_pinboard as _read_existing_pinboard,
    resolve_cache_file as _resolve_orientation_cache_file,
)
from coordinator_core.pickup_assemble import compute_repo_identity_gate  # C2: foreign-repo gate
from coordinator_core.pickup_assemble import resolve_repo_root  # AC8: NOT zero-spawn — runs `git rev-parse --show-toplevel` via `_run_git`, one subprocess spawn per resolution
from coordinator_core.resolution.facade import resolve_operator_config
from coordinator_core.session.machinery_paths import (
    machinery_root as _machinery_root,
    share_roots as _share_roots,
)
from coordinator_core.session_hub_path import session_dir_for

from coordinator_core.workstream_complete import close_residue as _close_residue
from coordinator_core.workstream_complete import completion_verdict as _completion_verdict
from coordinator_core.workstream_complete import decision_keys
from coordinator_core.workstream_complete import directives_commit_tail
from coordinator_core.workstream_complete import directives_completion
from coordinator_core.workstream_complete import directives_lessons_plan
from coordinator_core.workstream_complete import directives_memo_lifecycle
from coordinator_core.workstream_complete import directives_review
from coordinator_core.workstream_complete import directives_session_hygiene
from coordinator_core.workstream_complete import directives_spine_worklist
from coordinator_core.workstream_complete import judgments as _judgments
from coordinator_core.workstream_complete import review_scale_inputs as _review_scale_inputs
from coordinator_core.workstream_complete import run_close_gate as _run_close_gate
from coordinator_core.workstream_complete import session_history as _session_history
from coordinator_core.workstream_complete import workstream_scope as _workstream_scope

EXIT_OK = 0
EXIT_BUSINESS_FAIL = 1
EXIT_USAGE = 2
EXIT_TRANSPORT_FAIL = 3


class TransportFailure(Exception):
    """Raised for a resolution failure this module cannot compute past —
    no enclosing git worktree, or the sibling `wsc-session-disposition.py`
    bin script could not be located/loaded. Caught at the CLI boundary
    (`main`) and degraded to `EXIT_TRANSPORT_FAIL`, matching
    `pickup_assemble`'s own transport-failure contract."""


class WorkstreamCommitsRefused(TransportFailure):
    """`--commits` named a sha that is not one of this session's own commits (or matched several)."""


class SessionIdentityUnresolved(Exception):
    """Raised when `/workstream-complete` cannot name the session it is
    closing. A SEPARATE class from `TransportFailure` on purpose: transport
    failure says the resolver could not be reached, this says the resolver
    was reached and answered "nobody" — and the two want different operator
    text, because the second is the DESIGNED answer for a warm request that
    carried no caller identity, not a broken install.

    Deliberately not degraded to a diagnostic or an empty-sid ceremony. The
    close ceremony keys every gate, directive and completion entry on the
    resolved sid; an empty one classifies as `single-session` and reads
    downstream as a clean close of a session that does not exist, which is
    the false-clean shape KS-5 removed the fabricated-epoch fallback to
    avoid. Fail loud here so the operator re-runs through a door that can
    identify them, rather than shipping a close attributed to whoever
    spawned the engine."""


#: The full set of on-disk CLIs this module's `directives[]` may name
#: (AC2/AC15c's phantom-verb guard). See the module docstring's "Consumes
#: manifest" section for which submodule contributes each entry, and its
#: Negative-spec for why several members are legitimately unreachable under
#: `test_workstream_complete_contract.py`'s synthetic sweep today.
#:
#: C11 (AC15, docs/plans/2026-08-25-the-close-ceremony-rebuilt-from-the-
#: requirement.md, DR-358 § Negative-spec ruling): `coordinator-lesson-add`
#: / `coordinator-queue-append` STAY here -- REVERTED after this row's own
#: `apply.py::_CLI_DISPATCH = {name: _resolve_script_path(name) for name in
#: CONSUMES_MANIFEST}` proved they are the SAME tuple apply's real dispatch
#: table is built from, not a second, preflight-only copy. Dropping either
#: name broke `apply()`'s ability to run either CLI even on a STAMPED
#: clone where the producer genuinely is reachable
#: (`test_apply.py::test_harvest_deferrals_failure_does_not_abort_sibling_
#: directives` regressed to `report["landed"] == []` under the drop --
#: confirmed via the pre-existing-failure swap protocol, not a hunch). A
#: preflight-only exclusion would need a SECOND manifest apply.py doesn't
#: read from, which is out of this chunk's `writes:` scope (`apply.py`).
#: Both need `schema.describe` from a warm-server host; a clone carrying no
#: `coordinator_core/_engine_stamp` is not one (DR-315 s2), and cold
#: fallback is refused by ruling, not by defect. AC15's actual fix lives at
#: the ASSEMBLY layer instead: `build_directives` now gates the whole
#: lesson-capture pair on `_is_dispatch_engine_stamped()` (never emits
#: either directive when unreachable -- the "unconditional mandate" AC15
#: names) and `brief()` substitutes a documented, ceremony-owned hand-write
#: fallback (`preflight.lesson_capture_route`) in its place. See
#: `_lesson_capture_reachable`/`_lesson_capture_route_payload` and
#: `build_directives`'s Step 1/1.2 block.
#:
#: KNOWN CONSEQUENCE, flagged rather than silently absorbed (mirrors this
#: module's own precedent for `d-tail`/`_KNOWN_CLIS`, Negative-spec above):
#: on an unstamped clone -- this one included -- neither CLI is ever
#: emitted by any directive, so `test_workstream_complete_contract.py`'s
#: `test_every_manifest_entry_is_named_by_at_least_one_directive` (dead-
#: census direction 2) now reads both as dead census rows every time that
#: file's sweep runs here, because `_DISPATCHED_WORKER_ONLY_MANIFEST_
#: MEMBERS` is empty and that file is outside every chunk's `writes:`
#: scope in this plan. Widening that frozenset (or teaching the sweep to
#: monkeypatch `_is_dispatch_engine_stamped` reachable) is that file's own
#: fix, not reproduced here.
CONSUMES_MANIFEST: tuple[str, ...] = (
    "wsc-coverage-gate-runner",
    "check-workstream-complete-deletion-blocks",
    # "wsc-close" was REMOVED from this manifest 2026-08-30. Its last
    # directive emitter (`d-emit-deletion-blocks`) went with `wsc-close
    # tail-args` (251ff57703); `archive-session`, its only other subcommand,
    # is dispatched by a DoE-side SessionEnd hook and never by this assembly.
    # The CLI itself was renamed `archive-session-scope.py` the same day, once
    # the WSC name had nothing left behind it (see docs/install/relocation-
    # ledger.json). gravestone: wsc-close.py
    # The CLI is alive -- this module simply no longer consumes it, and a
    # manifest row nothing emits is the dead census row
    # `test_every_manifest_entry_is_named_by_at_least_one_directive` exists
    # to catch.
    "coordinator-lesson-add",
    "coordinator-queue-append",
    "archive-stamp-cli",
    "coordinator-harvest-deferrals",
    "coordinator-complete-entry",
    "coordinator-fold-execution-record",
    "regenerate-orientation-cache",
    "check-machine-local-regeneratability",
    "sweep-terminal-handoffs",
    "sweep-terminal-sizings",
    "scip-rebuild-at-ceremony",
    "structural-index-refresh",
    "review-brightline-gate",
    "freeze-review-diff",
    "classify-dispatch-shape",
    # Plugin-local bareword (docs/plans/2026-09-07-directive-resolution-
    # reaches-a-plugin-local-cli.md, T1b).
    "baton-chain-closure",
    # Stranded-run superseding review (docs/plans/2026-10-01-completion-
    # receipts.md, C10): the record writer prints its path on line one for
    # the `{d-record-superseding-review.entry_path}` token; `review-stamp`
    # mints against it.
    "record-superseding-review",
    "review-stamp",
)


#: C2 (docs/plans/2026-08-15-judgment-points-that-gate-nothing-stop-being-
#: questions.md): the five wsc judgment points the plan's Problem/Anti-scope
#: sections name as NOT gate-nothing -- each builds `resolves` through a
#: resolver (`review_partition_resolves_ids`, `lesson_capture_resolves_ids`,
#: `memo_flip_resolves_ids`) that returns real directive ids once its
#: `decisions` slice is populated, and `[]` only when that slice is empty,
#: deliberately ("an honest 'this dispatches nothing', not a phantom id" --
#: each resolver's own docstring). `partition_reportable` cannot distinguish
#: "structurally gates nothing" from "this one call's decisions happened to
#: leave the resolver's slice empty" -- classifying these five by a single
#: observation would reintroduce the over-count the plan's Problem section
#: documents. Mirrors the identical exemption in
#: `contract/decision_object/tests/test_reportable_partition.py`'s own
#: `_RESOLVER_BACKED_OUT_OF_SCOPE_IDS` (C1's census harness) -- same five
#: ids, same rationale, not independently derived here.
_RESOLVER_BACKED_OUT_OF_SCOPE_IDS: frozenset[str] = frozenset(
    {
        "review-partition-strategy",
        "review-dispatch-vehicle-choice",
        "reviewer-count-on-oracle-disagreement",
        "lesson-worth-capturing",
        "memo-resolution-attribution",
    }
)


#: The free-value `decisions` keys THIS module's own `brief()` body reads
#: directly, rather than delegating to a `directives_*` builder, plus keys
#: `apply.py`'s own body reads directly outside any directive builder
#: (Review: coordinator:code-reviewer, Finding 1, 2026-08-30 — widening
#: `test_every_decisions_key_read_is_declared` past `directives_*.py` to also
#: scan `apply.py` surfaced `no_commit_row_dispositions` as exactly such a
#: read with nowhere else declared). Same role as a submodule's
#: `FREE_VALUE_KEYS` and named identically so the AC3 one-oracle rule covers
#: this module too — a key read here but absent from this tuple is a key no
#: caller can discover from the template, which is the whole defect
#: `decisions_template` exists to close.
#:
#: `review_partition` is the load-bearing member: it carries the review slice
#: map, and its absence is exactly what left the `freeze-review-diff`
#: directives blocked and hand-invoked in the 2026-07-29 run this plan's
#: Problem section reconstructs. A template that omitted it would have
#: reproduced the motivating failure while claiming to fix it.
FREE_VALUE_KEYS: tuple[str, ...] = (
    "classify_dispatch_plan_file",
    "code_loc",
    "commit_count",
    "commit_count_scope",
    "executor_dispatched",
    "flags",
    "gross_loc",
    "msg_file",
    "no_commit_row_dispositions",
    "orientation_cache_exists",
    "pinboard_note",
    "review_partition",
    "scratch_candidates",
    "shared_schema_touched",
    "surface_count",
    "unattributable_files",
    "workstream_commits",
    *decision_keys.COMPLETION_KEY_ALIASES,
)


#: Union source for `build_decisions_template`'s free-value-key half (AC2) —
#: each `directives_*` submodule's OWN `FREE_VALUE_KEYS` constant (AC3),
#: imported here rather than hand-copied, plus this module's own (above).
#: `directives_review` contributes an empty tuple (see its own module comment
#: — no builder there reads a `decisions` mapping directly).
_FREE_VALUE_KEY_SOURCES: tuple[tuple[str, ...], ...] = (
    directives_completion.FREE_VALUE_KEYS,
    directives_lessons_plan.FREE_VALUE_KEYS,
    directives_memo_lifecycle.FREE_VALUE_KEYS,
    directives_commit_tail.FREE_VALUE_KEYS,
    directives_session_hygiene.FREE_VALUE_KEYS,
    directives_review.FREE_VALUE_KEYS,
    directives_spine_worklist.FREE_VALUE_KEYS,
    FREE_VALUE_KEYS,
)

#: Order-preserving union of each advisory gate's `WAIVER_KEYS`.
WAIVER_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *directives_session_hygiene.WAIVER_KEYS,
            *directives_spine_worklist.WAIVER_KEYS,
        )
    )
)


#: Union source for `build_decisions_template`'s static-shape defaults
#: (AC14, C10) — each `directives_*` submodule's own `FREE_VALUE_KEY_STATIC_
#: DEFAULTS` dict (only `directives_lessons_plan` defines one today),
#: mirroring `_FREE_VALUE_KEY_SOURCES`'s own per-submodule union so a key
#: wanting a discoverable non-`None` template default is declared once, at
#: its own submodule, never hand-copied here.
_FREE_VALUE_KEY_STATIC_DEFAULT_SOURCES: tuple[dict[str, Any], ...] = (
    directives_lessons_plan.FREE_VALUE_KEY_STATIC_DEFAULTS,
)


def _free_value_key_static_defaults() -> dict[str, Any]:
    """Deduped union of every `directives_*` submodule's own static-shape
    default dict, first-seen wins (matching `_all_free_value_keys`'s own
    dedup posture)."""
    merged: dict[str, Any] = {}
    for defaults in _FREE_VALUE_KEY_STATIC_DEFAULT_SOURCES:
        for key, value in defaults.items():
            merged.setdefault(key, value)
    return merged


def _all_free_value_keys() -> tuple[str, ...]:
    """Deduped union of every `directives_*` submodule's `FREE_VALUE_KEYS`,
    order-preserving (first-seen wins) — several keys are legitimately read
    by more than one submodule (e.g. `governing_plan_slug`), and a plain
    concatenation would emit the same template key twice."""
    seen: dict[str, None] = {}
    for keys in _FREE_VALUE_KEY_SOURCES:
        for key in keys:
            seen.setdefault(key, None)
    return tuple(seen.keys())


#: AC5 (docs/plans/2026-08-08-the-engine-asks-for-facts-it-already-holds.md,
#: chunk C4) — the declared template-key -> envelope-path mapping for every
#: free-value key `build_decisions_template` populates from data THIS SAME
#: `brief()` call already resolved, rather than leaving it `None`. A key not
#: listed here stays `None` unconditionally, even when some OTHER run might
#: resolve it in principle — the other ~26 free-value keys are an open PM
#: question, not this chunk (see this function's own Negative-spec).
DECISIONS_TEMPLATE_RESOLVED_KEY_ENVELOPE_PATHS: dict[str, str] = {
    "governing_plan_slug": "preflight.governing_plan_resolution.slug",
    "governing_plan_path": "preflight.governing_plan_resolution.path",
    # "stage_paths" removed (review: overengineering-reviewer, finding #2):
    # its one source, `gates.stage_paths_candidates`, always resolved to
    # `None` (its one consumer, `d-run-wsc-tail`, was killed 2026-08-23) —
    # a pre-fill nothing ever populated. Deleted with the gate itself.
}


def build_decisions_template(
    judgment_points: list[dict[str, Any]],
    resolved_free_values: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """AC1/AC2 (docs/plans/2026-07-29-workstream-complete-the-envelope-names-t.md):
    `preflight.decisions_template` — the fillable `--decisions` skeleton a
    caller reads instead of reverse-engineering key names from this
    package's source.

    Pre-keyed two ways from data already in the SAME envelope, nothing
    computed that wasn't already known:
      - Every `judgment_points[].id` present in THIS call's `judgment_points`
        (AC1), valued `{"disposition": None, "options": [<dispositions[].
        value for that point>]}` — the exact set a caller must resolve to
        clear every open judgment point, with its legal answers enumerated.
      - Every free-value key the six `directives_*` submodules' builders
        read (AC2), valued `None` — the exact set `_all_free_value_keys`
        derives from each submodule's own `FREE_VALUE_KEYS` constant (AC3),
        never hand-copied here — UNLESS the key is one of
        `DECISIONS_TEMPLATE_RESOLVED_KEY_ENVELOPE_PATHS` (AC5) and
        `resolved_free_values` carries a non-`None` value for it, in which
        case the template pre-fills that ALREADY-COMPUTED value instead of
        `None`. This never forecloses a caller's own answer — the EM's
        subsequent `--decisions` call OVERRIDES whatever is pre-filled here;
        a pre-filled value only saves the caller from re-deriving a fact
        this same `brief()` run already resolved. `resolved_free_values` is
        deliberately narrow: only keys with a REAL resolver in this same run
        (not a guess) belong in it — see the module docstring's negative
        spec on this point.

    A free-value key never collides with a judgment-point id in this
    package's current vocabulary (free-value keys are `snake_case`;
    judgment-point ids are `kebab-case`, mostly `jp-`-prefixed) — this
    function does not defend against a collision beyond a plain `dict`
    assignment (last write wins), since none exists to defend against
    today.
    """
    template: dict[str, Any] = {}
    for jp in judgment_points:
        template[jp["id"]] = {
            "disposition": None,
            "options": [d["value"] for d in jp.get("dispositions", [])],
        }
    resolved_free_values = resolved_free_values or {}
    static_defaults = _free_value_key_static_defaults()
    for key in _all_free_value_keys():
        if key in DECISIONS_TEMPLATE_RESOLVED_KEY_ENVELOPE_PATHS and resolved_free_values.get(key) is not None:
            template[key] = resolved_free_values[key]
        elif key in static_defaults:
            template[key] = copy.deepcopy(static_defaults[key])
        else:
            template[key] = None
    return template


_BIN_MODULE_CACHE: dict[str, ModuleType] = {}


def _load_bin_module(agent_klabauter_bin: str, filename: str, module_name: str) -> ModuleType:
    """Load a hyphenated `coordinator/bin/*.py` script as an importable
    module by file path — these scripts are not packages (hyphen in the
    filename bars a plain `import`), so `importlib.util` is the correct
    seam, not a `sys.path` insertion + `import` on a renamed copy.
    Cached per `(agent_klabauter_bin, filename)` — this module's `brief()` may be
    called repeatedly in one process (e.g. the conformance test), and
    re-executing the script module on every call would be wasteful and
    would break identity checks on any module-level singleton it defines.
    """
    cache_key = f"{agent_klabauter_bin}:{filename}"
    cached = _BIN_MODULE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    script_path = Path(agent_klabauter_bin) / filename
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise TransportFailure(f"could not build an import spec for {script_path}")
    module = importlib.util.module_from_spec(spec)
    try:
        exec_module_bin_bound(spec.loader, module, agent_klabauter_bin)
    except FileNotFoundError as exc:
        raise TransportFailure(f"{script_path} not found: {exc}") from exc
    _BIN_MODULE_CACHE[cache_key] = module
    return module


def _resolve_agent_klabauter_bin() -> str:
    try:
        config = resolve_operator_config()
    except Exception as exc:  # noqa: BLE001 - any operator-config corruption is a transport failure here
        raise TransportFailure(f"could not resolve operator config: {exc}") from exc
    return config["agent_klabauter_bin"]


def _load_session_disposition_module() -> ModuleType:
    agent_klabauter_bin = _resolve_agent_klabauter_bin()
    return _load_bin_module(agent_klabauter_bin, "wsc-session-disposition.py", "wsc_session_disposition")


# ---------------------------------------------------------------------------
# gates.session_shape — Step 0 session-shape detection
# ---------------------------------------------------------------------------


class SessionShapeGate(NamedTuple):
    sid: str
    disposition: str
    consumed_handoff: str
    diagnostics: list[str]
    #: primary_consumed_handoff's own full sorted `matches` list from
    #: wsc-session-disposition.py — that bin script's OWN unanchored
    #: local-scan detector set (state/handoffs/, `(claimed_by|consumed_by):
    #: \s*<sid>`), NOT branch_resolution.py's anchored
    #: step0_evidence["consumed_handoff_paths"], a different computation.
    #: `consumed_handoff` (above) is kept as consumed_handoff_paths[0] (or
    #: "" when empty) for callers that have not migrated to the plural field.
    consumed_handoff_paths: tuple[str, ...]
    #: `wsc-session-disposition.py`'s structured detection record —
    #: `{"deciding_leg": <that module's DECIDING_LEGS member>,
    #: "detector_c_status": <"indeterminate"|"ambiguous"|"crash-recovery"|
    #: None>}`. ONE nested field rather than N scalars, matching
    #: `ConsumedHandoffCompletenessGate.elements`: "this leg has no such
    #: fact" is then a key-presence check, not a sentinel scalar, and the
    #: next fact the detector chain learns to report costs no further
    #: widening of this NamedTuple. Defaults to `None`, not `{}`, so every
    #: existing literal construction of this gate (tests, fixtures) keeps
    #: working WITHOUT every default-constructed gate in the process sharing
    #: one mutable dict object — an unpopulated record reads as "no
    #: structured detection", which `_session_shape_is_uncertain` treats as
    #: certain. Every read normalises with `dict(... or {})`, including the
    #: envelope emit, so the serialised shape is `{}` either way. When
    #: populated it is a plain `dict`, not a `MappingProxyType`: this gate is
    #: serialised into the envelope via `_asdict()` and must stay
    #: `json.dumps`-able. That constraint is on the STORED type, not on the
    #: default value.
    detection: Optional[dict[str, Any]] = None
    #: WHICH INPUT named `sid`, and under which pid — the provenance record
    #: `state/bug-backlog/2026-08-30-close-ceremony-clis-resolve-a-live-peer-
    #: b558b27c74e7.yaml` asks for in its `proposed_action`, serialised into
    #: the envelope alongside the id it describes so no reader has to take
    #: `sid` on faith. `{"source": <"carried" |
    #: SESSION_ENV_PRECEDENCE member | "unresolved">, "warm": bool,
    #: "pid": int}`.
    #:
    #: `pid` is the RESOLVING process's, not the session's, and under a warm
    #: dispatch that is the server's — an env-sourced id under a pid that is
    #: not the caller's own is the mis-resolution's signature, which is the
    #: whole reason the row asked for the pid.
    #:
    #: Defaults to `None` for the same reason `detection` does: every
    #: existing literal construction of this gate in tests and fixtures keeps
    #: working, an unpopulated record reads as "no provenance reported"
    #: rather than as a claim, and `None` (not `{}`) keeps default-
    #: constructed gates from sharing one mutable dict.
    sid_source: Optional[dict[str, Any]] = None


def _detector_c_attribution_is_uncorroborated(detection: dict[str, Any]) -> bool:
    """True when a Detector C (crash-recovery) attribution rests on ZERO
    exact path matches — every matched `scope:` entry was a directory
    prefix.

    Narrower than `_session_shape_is_uncertain` on purpose, and the two are
    not interchangeable: that predicate decides whether to RAISE
    `jp-session-shape` (an alarm), this one decides whether to ADOPT the
    predecessor at all (a write). The `exact_match_count == 1 and
    scope_size >= 2` case is uncertain enough to flag but still carries a
    real path hit, so it keeps its attribution and only raises the point.
    Zero exact matches carries nothing: a `scope:` entry naming a bare
    package directory (`coordinator_core/`, `docs/decisions/`) matches any
    session that touched that tree at all, which is not evidence about
    WHOSE workstream this is.

    Spec backlink: state/bug-backlog/2026-08-19-jp-session-shape-resolution-
    is-inert-a-p-fe5b38e42795.yaml, which records why refusing the adoption
    is the correct shape of this fix rather than making `jp-session-shape`'s
    disposition load-bearing: the judgment point stays an alarm nobody has
    to answer correctly for the ceremony to be SAFE, and the damage path
    closes without a second way to resolve a shape.

    Negative-spec: this is NOT a liveness check and NOT a general
    predecessor validator. It reads one structured field on one detector
    leg. An `exact_match_count`-absent record (an older
    `wsc-session-disposition.py` that never computed it) returns False --
    presence-vs-absence selects the branch, exactly as
    `_session_shape_is_uncertain` documents for the same field, so a
    partially-updated tree degrades to today's behaviour rather than
    silently refusing every predecessor.
    """
    if detection.get("deciding_leg") != "detector-c":
        return False
    if detection.get("detector_c_status") != "crash-recovery":
        return False
    return detection.get("exact_match_count") == 0


#: A Detector C adoption with no engagement record is trusted only when the
#: handoff's claim is at most this many days older than this session's start.
_DETECTOR_C_STALE_CLAIM_DAYS = 3


def _handoff_engagement_gap(
    repo_root: Path, sid: str, handoff: str
) -> Optional[str]:
    """Reason a Detector C attribution to `handoff` lacks engagement
    corroboration, or None when it is corroborated or cannot be judged.

    Corroborated when (1) this session's own touch-record (live file and
    rotated siblings) names the handoff path -- a Read or Write the session
    made on it -- or (2) the handoff's `claimed_at` (else `created`) is within
    `_DETECTOR_C_STALE_CLAIM_DAYS` of this session's `started_at`. A scope path
    hit on a widely shared file proves neither: it matches whichever session
    next commits there.

    Spawn-free: file reads only. Any unreadable input (no session dir, no
    `started_at`, unparsable timestamp) returns None -- "could not tell"
    keeps today's adoption rather than refusing on missing evidence. A Bash
    `cat` of the handoff is not in the touch-record; the age window is the
    backstop for that case.
    """
    if not sid or not handoff:
        return None
    rel = handoff.replace("\\", "/")
    try:
        from coordinator_core.session import core as _core
        from coordinator_core.session import touch_record as _tr

        sdir = _core.session_dir(sid, str(repo_root))
        if not sdir:
            return None
        # TRAP: only a touch at or before the session's first write counts. Reading the handoff
        # to check this very attribution would otherwise corroborate it.
        handoff_touches: list = []
        first_write: Optional[float] = None
        for member in _tr.discover_family(_tr.sink_path(sdir)):
            try:
                raw = member.read_bytes()
            except OSError:
                continue
            for line in raw.splitlines():
                try:
                    entry = json.loads(line)
                    ts = float(entry.get("ts"))
                except (ValueError, TypeError):
                    continue
                if entry.get("path") == rel:
                    handoff_touches.append(ts)
                elif entry.get("verb") == "T" and entry.get("kind") == "w":
                    first_write = ts if first_write is None else min(first_write, ts)
        if handoff_touches and (first_write is None or min(handoff_touches) <= first_write):
            return None
        started = _tr.session_started_at_epoch(sdir)
        text = (repo_root / rel).read_text(encoding="utf-8", errors="replace")
        fm = parse_frontmatter(text).get("frontmatter") or {}
        stamp = fm.get("claimed_at") or fm.get("created")
    except (OSError, ValueError, TypeError):
        return None
    if not started or not stamp:
        return None
    if isinstance(stamp, datetime):
        claimed = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        claimed_epoch = claimed.timestamp()
    elif hasattr(stamp, "isoformat") and not isinstance(stamp, str):
        claimed_epoch = datetime.fromisoformat(stamp.isoformat()).replace(
            tzinfo=timezone.utc
        ).timestamp()
    else:
        try:
            claimed_epoch = _core.iso_to_epoch(str(stamp))
        except (ValueError, TypeError):
            return None
    if not claimed_epoch:
        return None
    age_days = (started - claimed_epoch) / 86400.0
    if age_days <= _DETECTOR_C_STALE_CLAIM_DAYS:
        return None
    return (
        f"this session never touched it and its claim predates the session start "
        f"by {age_days:.1f} days (limit {_DETECTOR_C_STALE_CLAIM_DAYS})"
    )


def _resolve_session_identity(mod: ModuleType, repo_root: Path) -> tuple[str, Optional[dict[str, Any]]]:
    """`(sid, sid_source)` from the bin module's resolver; `sid` is "" when nothing named the session.

    An env/ContextVar read: no spawn, no disk. `brief` calls it ahead of the history walk because the
    walk is keyed on the sid; the gate calls it again for the provenance record it emits.
    """
    # The mirror of the bin script's own engine-copy degrade: that module is
    # loaded BY PATH from whichever tree `agent_klabauter_bin` resolves to, so it can
    # be OLDER than this engine just as easily as newer. `getattr` in both
    # directions, matching how `detection` is read below.
    with_source = getattr(mod, "resolve_session_id_with_source", None)
    if with_source is None:
        return mod.resolve_session_id(repo_root), None
    resolved = with_source(repo_root)
    return resolved.session_id, {
        "source": resolved.source,
        "warm": resolved.warm,
        "pid": resolved.pid,
    }


def compute_session_shape_gate(
    repo_root: Path, history: "Optional[_session_history.SessionHistory]" = None
) -> SessionShapeGate:
    """Steps 0 of `/workstream-complete`: resolve this session's id and
    chain-terminal-vs-single-session disposition via the ported detector
    chain in `wsc-session-disposition.py`, folded into one gate fact.

    `history` is the session's own `head_at_start..HEAD` window, read once by `brief`; with it the
    detector chain spawns nothing. Without it the chain walks git as it always has.

    Raises `SessionIdentityUnresolved` when the resolver cannot name the
    calling session — the in-process twin of `_cmd_resolve`'s
    `_SESSION_ID_UNRESOLVED` exit, which this path did not have and which is
    why the 2026-08-30 mis-resolution reached `apply` unguarded (see
    `wsc-session-disposition.resolve_session_id`'s own docstring for the
    reproduction). Every gate, directive and completion entry below is keyed
    on this one value; classifying against an empty sid resolves
    `single-session` and reads downstream as a clean close.
    """
    mod = _load_session_disposition_module()
    sid, sid_source = _resolve_session_identity(mod, repo_root)
    if not sid:
        raise SessionIdentityUnresolved(
            "/workstream-complete cannot identify the calling session, so it will not "
            "build a close ceremony that would be attributed to whichever session the "
            "engine happens to name. Resolution reported "
            f"source={(sid_source or {}).get('source', 'unavailable')!r} "
            f"warm={(sid_source or {}).get('warm')} pid={(sid_source or {}).get('pid')}. "
            "Warm: the request carried no identity (the door sent no _session_id); "
            f"cold: no tier of {'/'.join(_session_env_precedence())} resolved. "
            "Re-run through the cold door, or set "
            "COORDINATOR_SESSION_ID to this session's own id."
        )
    # The bin module is loaded by path and can predate the `history` kwarg (same skew as above).
    accepts_history = "history" in inspect.signature(mod.resolve_disposition).parameters
    resolution = (
        mod.resolve_disposition(repo_root, sid, history=history)
        if history is not None and accepts_history
        else mod.resolve_disposition(repo_root, sid)
    )
    disposition, consumed_handoff, diagnostics, consumed_handoff_paths = resolution
    detection = dict(getattr(resolution, "detection", None) or {})
    if consumed_handoff and _detector_c_attribution_is_uncorroborated(detection):
        diagnostics = list(diagnostics) + [
            "REFUSED: Detector C (crash-recovery) attributed this session to "
            f"{consumed_handoff} on {detection.get('matched_scope_entry_count')} of "
            f"{detection.get('scope_size')} scope entries with ZERO exact path matches "
            "-- every hit was a directory prefix. Falling back to single-session rather "
            "than adopting a predecessor on that evidence; nothing is stamped, "
            "ledger-appended, or filed against that handoff or its plan. Re-run after "
            "correcting the handoff's scope: if this session genuinely consumed it."
        ]
        disposition = SINGLE_SESSION
        consumed_handoff = ""
        consumed_handoff_paths = ()
    elif (
        consumed_handoff
        and detection.get("deciding_leg") == "detector-c"
        and detection.get("detector_c_status") == "crash-recovery"
    ):
        gap = _handoff_engagement_gap(repo_root, sid, consumed_handoff)
        if gap:
            diagnostics = list(diagnostics) + [
                "REFUSED: Detector C (crash-recovery) attributed this session to "
                f"{consumed_handoff} on a scope path hit alone, but {gap}. Falling "
                "back to single-session; nothing is stamped, ledger-appended, or "
                "filed against that handoff or its plan. Re-run after reading or "
                "claiming the handoff if this session genuinely consumed it."
            ]
            disposition = SINGLE_SESSION
            consumed_handoff = ""
            consumed_handoff_paths = ()
    return SessionShapeGate(
        sid=sid,
        disposition=disposition,
        consumed_handoff=consumed_handoff,
        diagnostics=diagnostics,
        consumed_handoff_paths=tuple(consumed_handoff_paths),
        # `.detection` is an ATTRIBUTE on that module's tuple subclass, not a
        # fifth element — the unpack above stays four-wide on purpose (see
        # `DispositionResolution`). Bound once above, with a `getattr`
        # default, so an older copy of the bin script on a partially-updated
        # tree degrades to "no structured detection" rather than raising.
        # Emitted UNCHANGED even when the adoption above was refused: the
        # refusal moves `disposition`, never the evidence it was read from,
        # so `jp-session-shape` and the diagnostics still show what the
        # detector actually saw.
        detection=detection,
        # Emitted unconditionally, and BESIDE `sid` rather than only on the
        # refusal path: the row this closes describes gates that were each
        # locally truthful about a session nobody had named. Provenance that
        # appeared only when resolution FAILED would have said nothing on the
        # day it was needed, because resolution succeeded — at naming the
        # wrong session.
        sid_source=sid_source,
    )


def _session_shape_is_uncertain(detection: dict[str, Any]) -> bool:
    """True when the detector chain's own STRUCTURED verdict says this
    session's shape is not a settled fact.

    Reads `gates.session_shape.detection` — never `diagnostics`. The
    diagnostics are prose written for a human reader; keying a behavioural
    gate on their wording made this predicate silently stop firing the day
    Detector C's single-match NOTE was written without the word
    "indeterminate" in it, which is the whole reason this function no longer
    has a `diagnostics` parameter (DR-259's "notes never beat structure",
    applied one layer over).

    Three structurally uncertain cases:

      - a live-consume candidate was REFUSED for a ledger-vs-mirror holder
        mismatch (`live_consume_mirror_conflicts`, leg-agnostic — see the
        branch below).

      - the deciding leg reported `indeterminate` or `ambiguous` — a
        liveness-detection gap the assembler cannot settle from disk (the
        behaviour this predicate always INTENDED, now read from structure).
      - Detector C decided by crash-recovery scope intersection AND that
        attribution is coincidence-prone. Detector C's success path is the
        NORMAL crash-recovery route, so `deciding_leg == "detector-c"` alone
        over-fires on every ordinary resolution — this predicate is keyed
        ENTIRELY on `exact_match_count`, never on raw match COUNT
        (`matched_scope_entry_count`), because count is not a proxy for
        corroboration: two prefix hits are weaker evidence than one exact
        hit, not stronger, and — the 2026-08-06 second-pass fix — adding
        prefix hits alongside a lone exact hit must not SILENCE an already-
        weak attribution either. When `exact_match_count` is present:

          - `exact_match_count == 0` — every matched scope entry was a
            prefix hit, AT ANY COUNT. A `scope:` entry naming a package
            directory (`coordinator_core/`) matches any session that
            touched the engine at all; two or more such prefix hits do not
            corroborate each other, they compound the same weak signal (the
            example-market-data-repo live-false-positive this branch exists to
            catch: `matched_scope_entry_count=2`, both matches bare
            directory prefixes, zero exact hits).
          - `exact_match_count == 1` and `scope_size >= 2` — one exact hit
            against a multi-entry scope is weak WHETHER OR NOT prefix hits
            ride along with it (the near-neighbour miss this second pass
            closes: 1 exact + 2 prefix in a 7-entry scope is no more
            corroborated than 1 exact alone, and must flag identically).
          - `exact_match_count >= 2` — two or more exact path matches is
            real corroboration and stays quiet, regardless of accompanying
            prefix hits.
          - `exact_match_count == 1` and `scope_size == 1` — the narrowest,
            most specific attribution the detector can make (a `scope:`
            entry naming one file this session's own commit touched
            exactly) and stays quiet.

        `matched_scope_entry_count` plays NO role in this branch — it is
        read only in the stale-producer fallback below, a visibly separate
        branch, not folded into this one as a default.

        Negative-spec: raw `matched_scope_entry_count` is NEVER read as a
        proxy for corroboration on the live path — a gate of that shape
        (`!= 1` -> not uncertain, in either its `== 0` or `>= 2` guise) is
        exactly the bug this branch replaces twice over: first by letting
        an all-prefix multi-match read as settled, then by letting extra
        prefix hits silence an already-flagged single-exact match. Do not
        reintroduce a `matched_scope_entry_count` gate on this branch.

        `single_match_kind == "prefix"` is redundant on the live path above
        (a prefix-kind single match implies `exact_match_count == 0`,
        already caught by the first case) and is used only in the
        stale-producer fallback — it stays on the wire regardless, for its
        other existing consumers.

        shell-doc-ok: the backticked comparisons above are Python boolean
        expressions quoted from this module's own code, not shell version
        constraints.

    These four extra `detection` keys (`matched_scope_entry_count`,
    `scope_size`, `single_match_kind`, `exact_match_count`) are produced by
    `wsc-session-disposition.py`. When `exact_match_count` is present, it
    alone drives the branch above. When it is ABSENT — a stale copy of that
    bin script that still only reports `deciding_leg`/`detector_c_status`,
    or one that predates `exact_match_count` specifically — the branch
    falls back to the exact pre-`exact_match_count` logic
    (`matched_scope_entry_count == 1 and (scope_size >= 2 or
    single_match_kind == "prefix")`), replayed byte-for-byte via a visibly
    separate code path rather than a `.get`-with-default folded into the
    live rule. `exact_match_count` absent is NOT the same fact as
    `exact_match_count == 0`: presence-vs-absence, not value, selects the
    branch.

    The DETECTOR-C branch alone (not the leg-agnostic
    `live_consume_mirror_conflicts` branch above, which has no counterpart
    there) is DUPLICATED, not delegated, in
    `wsc-session-disposition.py`'s own `is_coincidence_prone_detection`
    (called from that module's `resolve_disposition` memo-preemption gate)
    — see that function's docstring for why a module-load delegation was
    tried and reverted. The two copies must be edited together.

    Negative-spec: does NOT read `gate.diagnostics`, and no substring match
    on detector prose exists anywhere in this module. The former
    `_UNCERTAIN_MARKERS` tuple was deleted rather than supplemented — left
    in place it would invite exactly the re-coupling this predicate exists
    to end.

    The first branch's `detector_c_status` reliance on `deciding_leg`
    being `"detector-c"` or `"none"` is now ENFORCED consumer-side, not
    merely trusted: `_detection()` in `wsc-session-disposition.py` only
    ever passes a non-`None` `detector_c_status` on those two legs (the
    `"none"` leg carries it whenever Detector C ran and returned
    `"indeterminate"`/`"ambiguous"`; the `"detector-c"` leg's own success
    path never carries those two values, since a status in
    `("indeterminate", "ambiguous")` never resolves to that leg — see
    `_detection`'s call sites). Do not simplify this gate back to a bare
    `detection.get("detector_c_status") in (...)` check: without the
    `deciding_leg` guard, a future producer change that leaks a stale
    `detector_c_status` onto `env-override`/`live-consume`/`archive` would
    silently mis-fire `jp-session-shape` on a resolution Detector C never
    touched.

    `deciding_leg == "memo-predecessor"` is a THIRD leg that legitimately
    carries Detector C's `detector_c_status`/match-facts fields onto this
    same `.detection` record — the memo leg rides Detector C's own
    diagnostics along as diagnostics-only even when the memo, not Detector
    C, decided the disposition (plan Execution Notes precedence contract).
    That is NOT the producer leak the `deciding_leg` guard above defends
    against: this predicate's DETECTOR-C/`detector_c_status` branch only
    matches `deciding_leg in ("detector-c", "none")`, so a
    `"memo-predecessor"` leg never enters that branch and this function
    always returns `False` for it on `detector_c_status`/match-facts alone,
    by construction, regardless of what those fields carry.
    `memo-predecessor` is a settled fact once resolved WITH RESPECT TO
    `detector_c_status`/match-facts specifically — do not read the presence
    of `detector_c_status` on that leg as ambiguity. This scoped claim does
    NOT extend to the leg-agnostic `live_consume_mirror_conflicts` branch
    above (the first branch in this function, ahead of every leg check):
    that branch fires on `memo-predecessor` exactly like every other leg,
    because a refused live-consume candidate is a fact about a DIFFERENT
    part of the session's shape than whatever memo-predecessor itself
    settled — see that branch's own comment for why."""
    # Leg-agnostic, and deliberately ahead of every leg-keyed branch below:
    # `live_consume_mirror_conflicts` is a REFUSAL fact, not a leg. The
    # primary scan declined one or more ledger claims this session holds
    # whose frontmatter mirror names a DIFFERENT holder (see
    # `primary_consumed_handoff_scan`'s HOLDER-MISMATCH PARTITION in
    # wsc-session-disposition.py) — an incomplete takeover, most often a
    # pickup that promoted its ledger claim to `apply` stage and then halted
    # before d2's frontmatter stamp landed. Whatever leg then decided, this
    # session's shape was computed with a live-consume candidate set aside,
    # so it is not a settled fact and the operator gets the alarm. Before the
    # refusal this same state produced a CERTAIN `live-consume` resolution
    # against a peer's in_flight baton with no channel to correct it — the
    # 2026-08-26 incident this branch closes.
    if detection.get("live_consume_mirror_conflicts"):
        return True
    if detection.get("deciding_leg") in ("detector-c", "none") and detection.get(
        "detector_c_status"
    ) in ("indeterminate", "ambiguous"):
        return True
    if detection.get("deciding_leg") != "detector-c":
        return False
    # SECOND COPY, deliberately not delegated: `wsc-session-disposition.py`'s
    # `is_coincidence_prone_detection` is the SAME rule, called from that
    # module's own `resolve_disposition` memo-preemption gate — see its
    # docstring. A module-load delegation here (`_load_session_disposition_
    # module()`) was tried and reverted: it forces `resolve_operator_config`
    # to run as a side effect of a pure predicate, which broke every test in
    # this file that constructs a `detection` dict by hand (no repo_root /
    # operator config in scope) and is a needless transport dependency for a
    # dict-in-bool-out function. If this rule ever changes, change BOTH
    # copies — this one, and `is_coincidence_prone_detection` in
    # `coordinator/bin/wsc-session-disposition.py`.
    #
    # `matched_scope_entry_count` is NOT a gate on this leg — that was the
    # 2026-08-06 miss: gating the second branch on `matched_count == 1`
    # let extra worthless prefix hits SILENCE an already-weak single-exact
    # attribution (1 exact + 2 prefix in a 7-entry scope fell through to
    # `matched_count != 1 -> False`, quiet, despite being no more corroborated
    # than the 1-exact-alone case that WAS flagged). The rule below is keyed
    # entirely on `exact_match_count`, which does not have that hole.
    if "exact_match_count" in detection:
        exact_count = detection.get("exact_match_count")
        if exact_count == 0:
            return True
        if exact_count == 1:
            return detection.get("scope_size", 0) >= 2
        # exact_count >= 2: two or more exact path matches is real
        # corroboration, regardless of how many prefix hits ride along.
        return False
    # Stale-producer fallback, visibly separate from the branch above, not
    # a default value folded into it: `exact_match_count` absent means an
    # older `wsc-session-disposition.py` that never computed it, so this
    # replays the exact pre-fix logic byte-for-byte rather than guessing.
    # `single_match_kind == "prefix"` earns its keep ONLY in this fallback
    # branch — on the live path above it is redundant (a prefix-kind single
    # match implies `exact_match_count == 0`, already caught) and was
    # dropped there; it stays on the wire for other consumers and for this
    # degradation path.
    if detection.get("matched_scope_entry_count") != 1:
        return False
    return (
        detection.get("scope_size", 0) >= 2
        or detection.get("single_match_kind") == "prefix"
    )


#: The judgment-point id both `build_session_shape_judgment_point` (the
#: construction site) and `_session_shape_disposition_from_decisions` (the
#: AC3 recompute) read/write — named once so a caller-supplied answer's key
#: and the point's own `id=` can never drift apart. Read through this NAME,
#: never a repeated string literal: `test_every_decisions_key_read_anywhere_
#: in_the_package_is_discoverable_from_the_template`'s AST scan flags a
#: literal `decisions.get("...")`/`decisions["..."]` constant as a
#: FREE_VALUE_KEYS candidate, which `jp-session-shape` is not — it is already
#: discoverable via `judgment_points[].id` in `preflight.decisions_template`
#: whenever the point is actually raised, the same "answer a judgment point"
#: contract `ceremony_common/apply_halt.py`'s own `decisions.get(dep)` (a
#: variable, not a literal) already reads under.
_JP_SESSION_SHAPE_ID = "jp-session-shape"


def _session_shape_disposition_from_decisions(decisions: Mapping[str, Any]) -> Optional[str]:
    """AC3 (docs/plans/2026-08-20-wsc-identity-gates-key-on-the-deliverable.md,
    item 2 / state/bug-backlog/2026-08-19-jp-session-shape-resolution-is-
    inert-a-p-fe5b38e42795.yaml): when the caller has already answered
    `jp-session-shape`, `gates.session_shape.disposition` should read that
    resolved value on a re-`brief`, not silently replay the detector chain's
    original verdict — today all four dispositions carry `resolves: []`,
    leaving "accepted" and "discarded" indistinguishable to the operator
    deciding whether to retry. (Formerly honoured by `wsc-tail`, removed in
    the ceremony.wsc_tail kill, 2026-08-23.)

    Reads `decisions["jp-session-shape"]` (the key `build_decisions_template`
    pre-keys for this judgment point) through `normalize_decisions`, so a bare
    string and `{"value": v}` read as `{"disposition": v}`, and
    canonicalizes it through `wsc_disposition.canonicalize` (both spellings
    permanently recognised, see that module). Returns `None` on an absent
    entry, a non-`str` or empty disposition, or an unrecognised one, so a
    legacy-typo'd value never corrupts the emitted gate: the detector's own
    verdict is kept unchanged in that case. An entry of unrecognized shape
    (no `disposition`/`value`, not a string) raises ValueError.

    Deliberately does NOT attach a `resolves` set to the judgment point's
    own dispositions (see this chunk's dispatch brief) — `d-coverage-gate`,
    the directive these dispositions used to resolve, was removed under
    K-001 (state/kill-ledger.md, LANDED `55e64be13`). This function only
    changes what `brief` REPORTS back through `gates.session_shape`, never
    what `directives[]` dispatches — the mutation path was left exactly
    where `wsc-tail` used to read the decision from, unchanged by this
    chunk. (`wsc-tail` itself was removed in the ceremony.wsc_tail kill,
    2026-08-23.)
    """
    entry = decisions.get(_JP_SESSION_SHAPE_ID)
    if entry is None:
        return None
    normalized, malformed = normalize_decisions({_JP_SESSION_SHAPE_ID: entry})
    if malformed:
        raise ValueError(
            f"workstream_complete: decisions[{_JP_SESSION_SHAPE_ID!r}] has an unrecognized "
            f'shape ({entry!r}); accepted: "<disposition>", {{"disposition": <v>}}, {{"value": <v>}}'
        )
    value = normalized[_JP_SESSION_SHAPE_ID].get("disposition")
    if not isinstance(value, str) or not value:
        return None
    try:
        return canonicalize(value)
    except ValueError:
        return None


def build_session_shape_judgment_point(gate: SessionShapeGate) -> Optional[dict[str, Any]]:
    """Surfaces a genuine session-shape uncertainty as an untrusted-gate
    judgment point — `wsc-session-disposition.py`'s structured detection
    record reports either an INDETERMINATE/AMBIGUOUS detector result, or a
    Detector C crash-recovery attribution whose scope-match corroboration is
    too thin to trust (zero exact matches at any match count — every hit
    was a directory-prefix match, not an exact one — or exactly one exact
    match in a scope of two or more entries) — both disk-level facts this
    assembler has no further evidence to resolve; recommending a
    disposition here would be exactly the false-confidence the
    untrusted-gate constructor exists to forbid (no `recommendation`
    parameter). Detector C's ordinary corroborated resolutions — two or
    more exact matches, or a single exact match in a single-entry scope —
    are NOT flagged — see `_session_shape_is_uncertain` for the authoritative
    rule."""
    if not _session_shape_is_uncertain(dict(gate.detection or {})):
        return None
    return build_untrusted_gate_judgment_point(
        id=_JP_SESSION_SHAPE_ID,
        question=(
            f"Session-shape resolved to {gate.disposition!r}, but the detector chain "
            "flagged an unresolved case below — is that resolution actually correct?"
        ),
        dispositions=[
            # AC2b (historical): the canonical and legacy spellings used to
            # carry IDENTICAL `resolves=["d-coverage-gate"]` lists —
            # ceremony_common/apply_halt._disposition_resolves_directive's
            # ordinary value-match cleared d-coverage-gate for either
            # spelling an EM typed. `d-coverage-gate` itself was removed
            # (K-001, state/kill-ledger.md), so every disposition here now
            # resolves nothing.
            build_disposition(PREDECESSOR_CONSUMED, resolves=[]),
            build_disposition(LEGACY_PREDECESSOR_CONSUMED, resolves=[]),
            build_disposition(SINGLE_SESSION, resolves=[]),
            build_disposition(MEMO_PREDECESSOR, resolves=[]),
        ],
        evidence="gates.session_shape.detection",
        reason=(
            "wsc-session-disposition.py's structured detection record reports either a "
            "live-consume candidate REFUSED because its ledger claim names this session "
            "while its frontmatter names a different holder (an incomplete takeover, not a "
            "consume), an "
            "INDETERMINATE/AMBIGUOUS detector result, or a Detector C (crash-recovery) "
            "attribution resolved from a single matched scope entry whose breadth is weak — "
            "the matched baton's scope has other, uncorroborated entries, or the single match "
            "itself was a prefix rather than an exact path. Neither is a fact this assembler "
            "can settle from disk; gates.session_shape.diagnostics carries the human-readable "
            "detail."
        ),
    )


# ---------------------------------------------------------------------------
# directives[] — the mechanical mutation spine (Convert #2's original
# Step 2.4/2.9/2.67/3 directives, minus the two SUPERSEDED ids — see
# module Negative-spec)
# ---------------------------------------------------------------------------


def _directive(
    id_: str,
    cli: str,
    args: list[str],
    depends_on: Any = None,
    already_satisfied: bool = False,
    advisory: bool = False,
) -> dict[str, Any]:
    """`advisory=True` marks this directive per `apply_base.execute_
    directives`'s own advisory-marker contract: a raising handler is
    recorded and surfaced, never taken to `APPLY_EXIT_PARTIAL_MUTATION`,
    and never reaches compensation. Omitting it (every pre-existing
    caller) reproduces today's byte-identical directive dict — no
    `"advisory"` key at all, not a `False`-valued one, so a caller doing
    its own `directive.keys()` shape check sees nothing new either."""
    directive = {
        "id": id_,
        "cli": cli,
        "args": args,
        "depends_on": depends_on,
        "already_satisfied": already_satisfied,
    }
    if advisory:
        directive["advisory"] = True
    return directive


#: `d-write-trail` builder DROPPED (C12, docs/plans/2026-08-25-the-close-
#: ceremony-rebuilt-from-the-requirement.md): `_build_legacy_coverage_and_
#: trail_directives` / `build_write_trail_directives` / `_build_write_trail_
#: args` / `_apply_write_trail_gate_memo` formerly emitted `wsc-coverage-
#: gate-runner.py write-trail` — a subcommand removed from that CLI per
#: DR-372/DR-374 (`coordinator/bin/wsc-coverage-gate-runner.py:29` records
#: the removal; the CLI now offers only `claim-plan`). This drop-note
#: previously cited a "PM ruling 2026-08-23" as its basis; that ruling is
#: not locatable (no kill-ledger entry names it — K-046 names three losses,
#: none of them the trail) and the citation is corrected to DR-372, which
#: rules the per-commit review trail retired outright. argparse rejected
#: every emitted directive with exit 2, `apply` exited 4 PARTIAL_MUTATION,
#: and the tail was never attempted — measured twice independently
#: (session `cb4ea2e4`, this repo; coordinator-content-repo session `39644554`). No
#: review trail is owed — that is DR-372's ruling, not a gap — so this
#: builder is DROPPED, not replaced: `brief()` no longer calls it and no
#: directive named `d-write-trail*` is ever emitted.


#: `schema_validate.describe`'s own name for the record `coordinator-lesson-
#: add` writes (`applies_to: "state/lessons/*.yaml"` in its own return —
#: verified at source, not guessed). Single source for both `_lesson_
#: capture_reachable` callers below.
_LESSON_ENTRY_SCHEMA_NAME = "lesson-entry"


def _lesson_capture_reachable() -> bool:
    """C11 (AC15, DR-358 § Negative-spec ruling): `coordinator-lesson-add`
    (and its dependent `coordinator-queue-append`) dispatch through
    `ipc.dispatch_message`, which enforces the engine-stamp gate (DR-315
    s2) for EVERY op call regardless of read-only classification -- a
    clone with no `coordinator_core/_engine_stamp` cannot reach either CLI,
    by ruling, not by defect. Thin, testable wrapper over `ipc._is_
    dispatch_engine_stamped()` (memoized, zero-spawn, never raises) so
    `test_lesson_capture_reachable.py` can monkeypatch this single seam
    rather than the ipc module's internal cache."""
    return _is_dispatch_engine_stamped()


def _lesson_capture_route_payload() -> dict[str, Any]:
    """`preflight.lesson_capture_route` -- the ceremony-owned, documented
    fallback AC15 requires in place of the unconditional `coordinator-
    lesson-add` mandate this module used to carry. When the producer is
    reachable this is a thin "use the directive" pointer; when it is not,
    `fallback.schema` is `schema_validate.describe("lesson-entry")`'s OWN
    return value -- a pure in-process read of agent-klabauter's vendored schema
    set, never a dispatched op, so DR-315's stamp gate never applies to
    computing it (unlike calling the CLI itself). This is the fix for the
    documented incident this chunk closes: two prior sessions hand-wrote
    lesson YAML against a SIBLING file's field set, which is reverse-
    engineering a schema, not a fallback -- this payload hands the EM the
    real one instead."""
    reachable = _lesson_capture_reachable()
    if reachable:
        return {
            "reachable": True,
            "producer": "coordinator-lesson-add",
            "fallback": None,
        }
    return {
        "reachable": False,
        "producer": "coordinator-lesson-add",
        "reason": (
            "coordinator-lesson-add dispatches through ipc.dispatch_message, "
            "gated by DR-315 s2's engine-stamp check; this clone carries no "
            "coordinator_core/_engine_stamp, so the producer cannot start "
            "here (by ruling, not by defect)."
        ),
        "fallback": {
            "instructions": (
                "Hand-author a YAML record matching the schema below at a new "
                "path under fallback.schema['applies_to'] (state/lessons/*.yaml) "
                "-- do NOT reverse-engineer the shape from a sibling record; "
                "this schema is the authoritative source, read fresh via "
                "schema_validate.describe('lesson-entry')."
            ),
            "schema": _describe_vendored_schema(_LESSON_ENTRY_SCHEMA_NAME),
        },
    }


#: The plugin-local bareword T1b added to `CONSUMES_MANIFEST` and T2
#: hand-typed into `workstream_complete.apply._PLUGIN_LOCAL_CLIS` (docs/
#: plans/2026-09-07-directive-resolution-reaches-a-plugin-local-cli.md,
#: T3) -- keyed here to their own per-step hand-run command line for
#: `_plugin_cli_resolution_payload`'s `fallback`. A literal, hand-typed
#: duplicate of `apply.py`'s own `_PLUGIN_LOCAL_CLIS` membership, never an
#: import of it: `apply.py` imports THIS module (`CONSUMES_MANIFEST`,
#: `TransportFailure`, `brief`) at module scope, so a module-scope import
#: the other way would be circular. Both argv lines pass the repo root
#: explicitly, per this plan's own finding that `cli_dispatch`'s ambient-
#: cwd gap is load-bearing for a plugin-local script whose `__file__` sits
#: in DoE's tree, not the ceremony's.
_PLUGIN_LOCAL_CLI_HAND_RUN: dict[str, str] = {
    "baton-chain-closure": "baton-chain-closure.py --repo <repo_root> signal <handoff-path>",
}


def _plugin_cli_reachable() -> bool:
    """Whether the second, DoE-anchored `coordinator/bin` root resolves --
    the single verdict the plugin-local bareword shares (a root either
    has `coordinator/bin` or it does not, AC6). Deferred import: `cli_dispatch` does not import this
    module, so no cycle, but the import stays local here to mirror
    `_plugin_cli_resolution_payload`'s own deferred imports rather than
    adding a third module-scope import for a two-line function."""
    from coordinator_core.ceremony_common.cli_dispatch import resolve_plugin_cli_script_root

    return resolve_plugin_cli_script_root() is not None


def _plugin_cli_resolution_payload() -> dict[str, Any]:
    """`preflight.plugin_cli_resolution` -- republished unchanged at
    `gates.plugin_cli_reachability` (AC6/AC6b, docs/plans/2026-09-07-
    directive-resolution-reaches-a-plugin-local-cli.md, T3), the same
    "provenance plus a loud fallback" shape `_lesson_capture_route_payload`
    already carries for the other producer this module cannot always
    reach. `root`/`source` come from `resolve_plugin_cli_script_root()`'s
    own verdict and the fixed `content_root` source label -- never a second
    ladder run, and never a per-name `.exists()`
    stat inside this function: the resolver already checked the directory
    once (AC6), and re-checking here would spend this module's own
    4-open headroom on a question already answered.

    `reachable` is a per-name mapping because the envelope names both
    barewords by id, even though both share the one resolver verdict.

    On a resolvable root this is a thin "both reachable" reading; on an
    unresolvable one it adds `reason` (why the ladder came up empty) and
    `fallback` (a hand-run command line per omitted mandated step) --
    the same "instructions instead of a shrug" shape
    `_lesson_capture_route_payload`'s own `fallback` uses.

    ADVISORY ONLY (AC10): never passed to
    `completion_verdict.compose_completion_verdict` -- see that function's
    own explicit-readings contract in `brief()` below. This payload gains
    no blocking force by being read here.
    """
    from coordinator_core.ceremony_common.cli_dispatch import resolve_plugin_cli_script_root

    script_root = resolve_plugin_cli_script_root()
    reachable = script_root is not None
    payload: dict[str, Any] = {
        "root": str(script_root) if reachable else None,
        "source": "content_root",
        "reachable": {name: reachable for name in _PLUGIN_LOCAL_CLI_HAND_RUN},
    }
    if not reachable:
        payload["reason"] = (
            "resolve_plugin_cli_script_root() resolved no content-anchored "
            "coordinator/bin directory -- read_content_root() found no "
            "admissible root, or the joined coordinator/bin at the resolved "
            "root is not a directory (a stale or moved clone)."
        )
        payload["fallback"] = {
            name: f"Run by hand at the coordinator-content-repo clone: {cmd}"
            for name, cmd in _PLUGIN_LOCAL_CLI_HAND_RUN.items()
        }
    return payload


def build_deletion_blocks_check_directive(
    msg_file: Optional[str], stage_paths: Optional[Sequence[str]] = None
) -> Optional[dict[str, Any]]:
    """Step 2.67's deletion-blocks check against the prepared commit-
    message file (`d-deletion-blocks`). The CLI's positional
    `<prepared-commit-msg-file>` is REQUIRED — its own usage line has no
    optional form — so an absent `msg_file` must contribute NO directive,
    never one with an empty `args` list that would fail with a usage
    error (exit 2) on every dispatch. Follows the same "absent input, no
    directive" convention `directives_commit_tail.build_release_plan_claim_
    directive` formerly used (that builder was removed in the
    ceremony.wsc_tail kill, 2026-08-23) rather than inventing a placeholder
    path. The deletion-blocks step is optional — a plan-less/msg_file-less
    session simply skips it (2026-07-27 finding: this directive was
    previously emitted unconditionally with `args: []` whenever
    `decisions["msg_file"]` was absent, failing with a usage error on
    every real `apply` run that didn't happen to supply it).

    `stage_paths` is forwarded as the CLI's own `-- <pathspec>` scope, and
    on a shared branch it is what makes this gate answerable at all. The gate
    reads `git diff --cached`, so unscoped it sees every staged deletion in
    the index -- including a concurrent peer's, which this session neither
    authored nor commits. That left no correct move: claiming a peer's
    deletions in this commit body is a lie about what the commit contains,
    and unstaging them destroys their work. Scoped to the paths the ceremony
    actually commits, the gate asks the question it means to ask (2026-08-26,
    session 30cdf406, blocked here with 18 peer-staged archive deletions).
    Absent `stage_paths` the whole-index behaviour is unchanged -- a bare
    `--` with no trailing paths is equivalent to omitting it, so an empty
    list contributes no `--` at all.
    """
    if not msg_file:
        return None
    args = [msg_file]
    if stage_paths:
        # Pathspec separator normalisation (platform-conditional, POSIX
        # backslashes are legal filename characters) now lives at the one
        # shared choke point every caller of the CLI passes through --
        # `commit_gates._parse_cli_args` -- rather than being redone
        # unconditionally here (2026-08-26 bug-backlog, P2+P3: this
        # builder is not the only present or future producer of this
        # pathspec, and an unconditional strip here would corrupt a POSIX
        # filename that genuinely contains a backslash). This builder
        # forwards `stage_paths` as-is.
        args.append("--")
        args.extend(str(path) for path in stage_paths)
    return _directive(
        "d-deletion-blocks",
        "check-workstream-complete-deletion-blocks",
        args,
    )


def _existing_pinboard_line(repo_root: Path) -> Optional[str]:
    """Disk-derived current `## Pinboard` line, for `build_pinboard_directive`'s
    `existing_pinboard_line` satisfaction check (C3,
    docs/plans/2026-08-08-wsc-judgment-directive-boundary.md).

    Returns `None` when the orientation cache file does not exist yet — the
    build_pinboard_directive caller already treats `None` as "not verified"
    rather than "satisfied", so a missing cache degrades to the pre-wiring
    M4 (structural, non-emission) behavior, never a false already_satisfied.

    NEGATIVE SPEC: never raises on a missing/unreadable cache file --
    `read_existing_pinboard` itself returns "" for that case, and an empty
    string is a real (non-matching) pinboard line, not a sentinel for
    "absent"; only a genuinely absent cache file yields `None` here."""
    cache_file = _resolve_orientation_cache_file(repo_root)
    if not cache_file.is_file():
        return None
    return _read_existing_pinboard(cache_file)


def _consumed_handoff_ship_paths(
    gate: SessionShapeGate, repo_root: Path, decisions: dict[str, Any]
) -> list[str]:
    """Emit predicate for `d-ship-consumed-handoff:<basename>` (C1,
    docs/plans/2026-09-11-the-memo-lifecycle-closes-its-own-handoffs.md),
    enforced here rather than inside `directives_memo_lifecycle.build_
    consumed_handoff_ship_directives` — mirroring how `build_complete_entry_
    directive` gates its own `--consumed-handoff` flag at this same assembly
    layer, and because `directives_commit_tail` already imports `directives_
    memo_lifecycle` (see that module's own `_memo_lifecycle` alias): a
    reverse import from the memo-lifecycle module back into commit-tail
    would be circular, so the one real design decision below (non-overlap
    with the live commit-tail ship-stamp) can only live at this call site,
    which already imports both.

    Three gates, all required:
      1. `canonicalize(gate.disposition) == PREDECESSOR_CONSUMED` — a close
         that consumed nothing has no baton to ship.
      2. The raw path resolves to a real file on disk via the private
         `_resolve_handoff_path_str` (defined later in this module) —
         an unresolvable path contributes nothing, never a directive with a
         guessed/empty path argument; resolution failure is instead surfaced
         through `gates.consumed_handoff_completeness`.
      3. NON-OVERLAP with `directives_commit_tail.resolve_ship_stamp_
         candidates` — that seam wins for any basename it would itself
         stamp this run (an EM-supplied delivery sha is better evidence than
         a scope-path derivation, and it reverts on a failed commit while a
         directive cannot — see the plan's Anti-scope on double-shipping).
         Calling the seam's own resolver here, rather than re-deriving a
         one-conjunct approximation, keeps every conjunct it checks
         (truthy `session_id`, basename held by THIS session, `disposition
         == "shipped"`, a truthy `shipped_in`, and the record still present
         under `state/handoffs/`) in sync with that function by construction.

    Returns repo-relative, forward-slashed path strings (`Path.as_posix()`)
    ready for `directives_memo_lifecycle.build_consumed_handoff_ship_
    directives` to consume directly — never an `os.sep`-joined path.
    """
    if canonicalize(gate.disposition) != PREDECESSOR_CONSUMED:
        return []
    own_shipped_basenames = {
        Path(relpath).name
        for relpath, _sha in directives_commit_tail.resolve_ship_stamp_candidates(
            repo_root, gate.sid, decisions
        )
    }
    paths: list[str] = []
    for raw_path in gate.consumed_handoff_paths:
        resolved = _resolve_handoff_path_str(repo_root, raw_path)
        if resolved is None:
            continue
        if resolved.name in own_shipped_basenames:
            continue
        # A boot sweep only archives a terminal record, and `ship-handoff`
        # refuses any path outside state/handoffs/ (exit 4): an archived
        # predecessor has nothing left to ship.
        live = Path(raw_path)
        if not live.is_absolute():
            live = repo_root / live
        if resolved != live:
            continue
        if _close_residue.baton_deployment_state(repo_root, str(resolved)) == _close_residue.GATED_BATON_STATE:
            continue
        paths.append(resolved.relative_to(repo_root).as_posix())
    return paths


def drain_terminal_sizings(repo_root: Path) -> dict[str, Any]:
    """Run the terminal-sizing drain in-process and return its counters.

    Advisory by contract: any failure comes back as `{"error": ...}` and never raises, so a
    drain fault cannot fail a close. Safe inside a running event loop (runs on a worker thread).
    """
    try:
        import threading

        from coordinator_core.ops.fleet.terminal_sizing_drain import drain

        # Imports nothing: a loop can only be running if asyncio is already loaded.
        asyncio_mod = sys.modules.get("asyncio")
        if asyncio_mod is None or asyncio_mod._get_running_loop() is None:
            result = drain(Path(repo_root))
        else:
            box: dict[str, Any] = {}

            def _work() -> None:
                try:
                    box["result"] = drain(Path(repo_root))
                except Exception as exc:  # noqa: BLE001 — re-raised on the caller's side
                    box["error"] = exc

            worker = threading.Thread(target=_work)
            worker.start()
            worker.join()
            if "error" in box:
                raise box["error"]
            result = box["result"]
        return {
            "archived": len(result.get("acted", [])),
            "candidates": len(result.get("candidates", [])),
            "skipped": len(result.get("skipped", [])),
            "failed": len(result.get("failed", [])),
            "scan_skipped": len(result.get("scan_skipped", [])),
        }
    except Exception as exc:  # noqa: BLE001 — a drain fault is advisory, never a close failure
        return {"error": f"{type(exc).__name__}: {exc}"}


def apply_sizing_drain(directive: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Attach the drain's counters to its sweep directive; a clean in-process drain satisfies it."""
    directive["drain"] = report
    directive["already_satisfied"] = "error" not in report and not report.get("failed")
    return directive


def build_directives(
    gate: SessionShapeGate,
    decisions: dict[str, Any],
    repo_root: Path,
    governing_plan: Optional[directives_lessons_plan.GoverningPlan] = None,
    history: "Optional[_session_history.SessionHistory]" = None,
    partition_mandatory: bool = False,
    drain_sizings: bool = False,
) -> list[dict[str, Any]]:
    """Assembles the FULL mechanical directive spine — Convert #2's
    original Step 2.4/2.9/2.67/3 core plus every submodule's contribution
    (C2a-C2i), superseding the two ids the Negative-spec names. `decisions`
    plays the same "caller-supplied input this module cannot read off disk"
    role every submodule already documents for its own slice — an absent
    key contributes no directive (or a partial one, per each builder's own
    "name it, don't drop it" convention), never a guessed value.

    `governing_plan` is resolved once by the caller (`brief()`, which also
    needs the resolution's `source` for `preflight.governing_plan_resolution`)
    and threaded through here rather than re-resolved — re-resolving it
    locally would re-read and re-parse the consumed handoff's frontmatter a
    second time per `brief()` call for a value that cannot differ, since
    both call sites pass identical arguments.

    `history` (the session's `head_at_start..HEAD` window, read once by
    `brief()`): same "resolved once by the caller, threaded through"
    pattern as `governing_plan`. Floors the mid-chain review-brightline-gate
    directive's range at this session's own last-reviewed sha
    (`_resolve_review_brightline_floor_kwargs` below) and names the ship
    stamp's sha. `None`, or an unresolved history, reproduces the plain
    `["--session-id", sid]` call and no ship sha.

    `partition_mandatory` (D, cross-repo/inbox/2026-08-15-example-retrieval-repo-em-
    wsc-review-trail-skips-silently.md): `brief()`'s own resolved
    `decide_review_scale(...).partition_mandatory`. Formerly threaded
    straight to `directives_commit_tail.build_wsc_tail_directive` below — a
    DEDICATED parameter, deliberately never a `decisions[...]` key (that
    would make it look caller-suppliable and decisions-template-
    discoverable; it is neither, it is this module's own resolved verdict).
    That builder was removed in the ceremony.wsc_tail kill, 2026-08-23; this
    parameter is now accepted but unused pending a replacement consumer.
    Defaults `False`, reproducing every existing caller's argv
    byte-identically.
    """
    directives: list[dict[str, Any]] = []

    # -- Step 2.4b (C2a): deferral-harvest sweep -- built and appended BEFORE
    # Step 2.4's claim+stamp (below) so `d-stamp-plan-implemented` can gate
    # on the sweep having already landed THIS pass (Item 10, IBMDT-C13:
    # "run the deferral-harvest sweep (2.4b) against the governing plan
    # before the `d-stamp-plan-implemented` directive can archive it").
    # `apply._resolve_arg_tokens`'s `{<id>.landed}` token requires its
    # producer to be a key of `stdout_by_id` -- populated only as directives
    # dispatch in `directives[]` order -- so the harvest directives must
    # precede the stamp directive in this list, not merely exist somewhere
    # in the batch.
    harvest_targets = [governing_plan] if governing_plan else []
    for slug in decisions.get("additional_governing_plan_slugs", []) or []:
        for dirname in directives_lessons_plan._GOVERNING_PLAN_GLOB_DIRS:  # noqa: SLF001 - same-package sibling constant
            candidate = repo_root / dirname / f"{slug}.md"
            if candidate.is_file():
                harvest_targets.append(
                    directives_lessons_plan.GoverningPlan(
                        slug=slug,
                        path=candidate,
                        rel=directives_lessons_plan._rel_to_repo(candidate, repo_root),  # noqa: SLF001 - same-package sibling helper
                    )
                )
                break
    harvest_directives = directives_lessons_plan.build_deferral_harvest_directives(harvest_targets)
    directives.extend(harvest_directives)

    # -- Step 2.4 (C2a): governing-plan claim + stamp + deferral harvest --
    plan_claim_directives = directives_lessons_plan.build_plan_claim_and_stamp_directives(governing_plan)
    # Item 10 (IBMDT-C13): thread one `{<id>.landed}` token per harvest
    # directive onto `d-stamp-plan-implemented`'s own args, mirroring the
    # existing `{d-claim-plan-execution-lock.landed}` fail-loud idiom this
    # builder already carries -- proves each harvest sweep ran and exited 0
    # before the stamp dispatches, without threading any value from it.
    # `directives_lessons_plan.py` is out of this row's writes footprint, so
    # the wiring happens here, on the builder's own returned dicts, rather
    # than inside that module. This preserves the sibling-failure isolation
    # `test_apply.py::test_harvest_deferrals_failure_does_not_abort_sibling_
    # directives` pins: a failed harvest fails only `d-stamp-plan-
    # implemented` (via the unresolved token), every other directive in
    # this batch still dispatches and can still land.
    if harvest_directives:
        harvest_landed_tokens = [f"{{{h['id']}.landed}}" for h in harvest_directives]
        for directive in plan_claim_directives:
            if directive["id"] == "d-stamp-plan-implemented":
                directive["args"] = list(directive["args"]) + harvest_landed_tokens
    directives.extend(plan_claim_directives)

    # Every OTHER consumer below that reads `decisions.get("governing_plan_
    # slug")` directly (directives_completion.build_directives's completion-
    # entry metadata + run-report-sidecar plan_slug gate; formerly also
    # directives_commit_tail.build_wsc_tail_directive's commit-tail arg and
    # directives_commit_tail.build_release_plan_claim_directive, both
    # removed in the ceremony.wsc_tail kill, 2026-08-23) would go
    # blind exactly like `d-release-plan-claim` did whenever the slug
    # resolved via the handoff-frontmatter or fixed-fallback legs rather
    # than a caller-supplied `decisions` key (2026-07-27 finding: the claim
    # was taken and never released under handoff-frontmatter resolution).
    # Backfilling ONE shared `effective_decisions` copy here — only when the
    # caller didn't already supply an explicit slug — means every
    # downstream consumer keeps reading a plain `decisions.get(...)` call
    # and automatically agrees with `governing_plan` without each one
    # re-deriving the resolution itself.
    effective_decisions = dict(decisions)
    if governing_plan is not None and not effective_decisions.get("governing_plan_slug"):
        effective_decisions["governing_plan_slug"] = governing_plan.slug

    # -- Convert #2 original: d-coverage-gate REMOVED (K-001); d-write-trail
    # DROPPED (C12) -- see that builder's own removal note above. No
    # replacement directive is emitted here.

    # -- Step 1/1.2 (C2a): lesson capture --
    # C11 (AC15): gated on producer reachability, not decision-shape --
    # `coordinator-lesson-add`/`coordinator-queue-append` are absent from
    # CONSUMES_MANIFEST (see that constant's own docstring) and this branch
    # is the phantom-verb guard's proof that neither name ever reaches
    # `directives[]` while unreachable. The documented fallback surfaces
    # via `preflight.lesson_capture_route` (brief()) instead of a directive
    # naming a CLI this clone cannot start.
    if _lesson_capture_reachable():
        directives.extend(
            directives_lessons_plan.build_lesson_capture_directives(decisions, repo_root=repo_root)
        )

    # -- Step 2.6/2.6.7/2.6.8/2.6b (C2b): completion-entry cluster --
    _completion_directives = directives_completion.build_directives(
        sid=gate.sid,
        disposition=gate.disposition,
        consumed_handoff=gate.consumed_handoff,
        repo_root=repo_root,
        decisions=effective_decisions,
    )
    # T3 (docs/plans/2026-09-07-directive-resolution-reaches-a-plugin-local-
    # cli.md): emission gating for the plugin-local bareword lives
    # HERE, not in `directives_completion.py` -- on an unresolvable second
    # root, no plugin-local directive reaches `directives[]` (AC6), by
    # filtering this builder's own return rather than threading a
    # reachability flag into its signature.
    if not _plugin_cli_reachable():
        _completion_directives = [
            d for d in _completion_directives if d.get("cli") not in _PLUGIN_LOCAL_CLI_HAND_RUN
        ]
    directives.extend(_completion_directives)

    # -- Step 2.65/2.66/2.67 (C2c): memo lifecycle + deletion blocks --
    directives.extend(directives_memo_lifecycle.build_directives(decisions))
    # C1 (docs/plans/2026-09-11-the-memo-lifecycle-closes-its-own-handoffs.md):
    # emitted here, well before the two terminal-sweep appends below, so
    # `d-ship-consumed-handoff:*` always precedes `d-sweep-terminal-handoffs`
    # — see `_consumed_handoff_ship_paths`'s own docstring for the ordering
    # constraint this satisfies by construction.
    _consumed_ship_paths = _consumed_handoff_ship_paths(gate, repo_root, effective_decisions)
    directives.extend(
        directives_memo_lifecycle.build_consumed_handoff_ship_directives(
            _consumed_ship_paths,
            sha=_newest_owned_sha(history) if _consumed_ship_paths else None,
        )
    )
    deletion_blocks_check_directive = build_deletion_blocks_check_directive(
        decisions.get("msg_file"), decisions.get("stage_paths")
    )
    if deletion_blocks_check_directive is not None:
        directives.append(deletion_blocks_check_directive)

    # -- Step 2.8/2.95 (C2i): pinboard + machine-local regeneratability --
    pinboard_directive = directives_session_hygiene.build_pinboard_directive(
        orientation_cache_exists=bool(decisions.get("orientation_cache_exists")),
        pinboard_note=decisions.get("pinboard_note"),
        existing_pinboard_line=_existing_pinboard_line(repo_root),
    )
    if pinboard_directive is not None:
        directives.append(pinboard_directive)
    directives.append(directives_session_hygiene.build_machine_local_regeneratability_directive())

    # -- Step 2.9 (C2d): review-dispatch mechanical shell --
    # A chain terminal takes the CHAIN-scoped gate, not the session-scoped
    # one — skipping the session gate is right (wrong scope for the
    # disposition), but substituting nothing left the close that caps an
    # entire lineage's diff as the ONE close with no brightline gate at all,
    # strictly less gated than an ordinary mid-chain session (2026-08-03
    # coordinator-content-repo-em memo, `cross-repo/inbox/2026-08-03-coordinator-content-repo-em-wsc-
    # chain-terminal-brightline-gate-never-fires.md`). The chain gate's
    # machinery was already live — `wsc-coverage-gate-runner brightline-gate
    # --from-handoff` and its two-oracle plan/chain compute — only the call
    # site was missing. `d-coverage-gate` (advisory by design) is NOT that
    # substitute: its judgment point cannot block a complete.
    # The chain gate needs a resolved closing handoff (`--from-handoff` is
    # required by the runner's parser). When a chain terminal has none, the
    # fallback is the SESSION-scoped gate, never silence: a narrower-scoped
    # brightline gate is strictly more than none, and emitting nothing here
    # would reinstate the very hole this branch exists to close, just on a
    # rarer path. Wrong-scope-but-present beats absent.
    # Every close — chain-terminal or not — now takes the SESSION-scoped
    # brightline directive. The chain-terminal branch used to take
    # `d-run-chain-plan-brightline-gate` instead; that gate is removed
    # (state/kill-ledger.md K-007, 2026-08-19, PM ruling), so a chain
    # terminal falls back to the cheap session-scoped gate rather than to
    # no gate at all.
    floor_kwargs = _resolve_review_brightline_floor_kwargs(repo_root, gate.sid, history)
    if floor_kwargs is not None:
        review_brightline_gate_directive = directives_review.build_review_brightline_gate_directive(
            gate.sid, repo_root=repo_root, **floor_kwargs
        )
    else:
        review_brightline_gate_directive = directives_review.build_review_brightline_gate_directive(
            gate.sid, repo_root=repo_root
        )
    directives.append(review_brightline_gate_directive)

    # -- The close coverage advisory (docs/plans/2026-08-27-the-close-
    # tells-the-author-what-is-uncovered.md, C1): warn-only, structurally
    # incapable of gating (D3 -- see directives_review.py's own docstring
    # for the full contract). AC6's zero-added-spawn ratchet: the range
    # this call site resolves is the review-brightline-gate directive's
    # OWN already-resolved trailing `<floor>..<tip>` argv element (present
    # only when `floor_kwargs` was resolved above, i.e. this session
    # already has a prior review-trail record) -- never a fresh git call.
    # On the ordinary single-close path (no prior record, the 2-element
    # `["--session-id", sid]` argv), there is no range to reuse and the
    # advisory resolves `diff_base=None`, taking `directives_review.
    # build_close_coverage_advisory_directive`'s own silent-UNAVAILABLE
    # leg rather than manufacturing a new spawn to obtain one (Anti-scope:
    # do not widen `_review_dimension_check`'s signature to accommodate
    # this close).
    _brightline_args = review_brightline_gate_directive.get("args") or []
    close_coverage_diff_base = _brightline_args[2] if len(_brightline_args) == 3 else None
    if close_coverage_diff_base is None:
        close_coverage_diff_base = _session_own_range_from_disk(repo_root, gate.sid)
    # `or []` collapses stage_paths' two distinct states -- None (unresolved,
    # "call 1") and [] (resolved, no uncommitted files), documented as
    # semantically distinct further down this file -- into one. That is
    # deliberate and fail-safe here: both take the advisory's silent path
    # (D2), so an unresolved value can never produce a wrong advisory, only
    # no advisory. This call site assumes call-2/resolved semantics; if a
    # future caller needs to tell the two apart, it must not do so by
    # widening this line.  <!-- Review: code-reviewer finding 6 -->
    close_coverage_changed_files = list(decisions.get("stage_paths") or [])
    directives.append(
        directives_review.build_close_coverage_advisory_directive(
            close_coverage_changed_files, close_coverage_diff_base, repo_root
        )
    )
    review_partition = decisions.get("review_partition") or {}
    if not isinstance(review_partition, dict):
        # 2026-08-21 bug-backlog (a string crashes build_directives with a raw
        # `AttributeError` out of `.get()`): `review-partition-strategy`'s
        # judgment point answers with one of these same short strings (e.g.
        # `"by-concern"`), and that key sits one line away in the same
        # decisions payload -- a caller who just answered that point has
        # every reason to believe the value belongs here too. Named refusal,
        # not a crash: this key is the engine's INPUT for freeze/integrator
        # directives (a mapping with `range`/`slices`), never the strategy
        # choice itself.
        raise ValueError(
            f"decisions['review_partition'] must be a mapping with 'range' and "
            f"'slices' keys, got "
            f"{review_partition!r} ({type(review_partition).__name__}) — this is "
            "NOT the same key as review-partition-strategy's judgment-point "
            "answer (e.g. 'by-concern'); that strategy choice belongs under "
            "decisions['review-partition-strategy'] or wherever that judgment "
            "point's disposition is recorded, never here"
        )
    if review_partition.get("range") and review_partition.get("slices"):
        slices = [
            directives_review.ReviewSlice(slice_id=str(s["slice_id"]), paths=tuple(str(p) for p in s["paths"]))
            for s in review_partition["slices"]
        ]
        directives.extend(
            directives_review.build_review_partition_freeze_directives(str(review_partition["range"]), slices)
        )
        # RRI-M4: the post-reviewer `fan-out-integrator` directive is retired
        # with the review-integrator agent (row M2 deleted the CLI it named).
        # The EM now runs one `review-findings-ledger verify` sweep over
        # every slice's reviewer sidecar and lands one commit, per § Design
        # decisions 2 -- no per-partition directive replaces it; a bare
        # `verify` sweep needs no caller-resolved review-partition facts
        # this builder didn't already have.
    classify_directive = directives_review.build_classify_dispatch_shape_directive(decisions.get("classify_dispatch_plan_file"))
    if classify_directive is not None:
        directives.append(classify_directive)

    # -- Step 2.67 (C2c)'s `d-emit-deletion-blocks` was REMOVED here
    # (2026-08-30): it emitted `wsc-close tail-args` argv, and `251ff57703`
    # deleted that subcommand — see the removal note in
    # `directives_memo_lifecycle.py`. The op-side deletion-block gate that
    # actually enforces the blocks is unaffected.

    # -- Step 3/3.5/3.6 (C2e): commit-tail keystone through cadence --
    # `d-close-tail-args` / `d-run-wsc-tail` / `d-release-plan-claim` were
    # REMOVED here (ceremony.wsc_tail kill, 2026-08-23) — the trampoline and
    # engine op they fronted are deleted, and `d-release-plan-claim` had no
    # precondition signal left once its producer (`d-run-wsc-tail`) was
    # gone. `/workstream-complete` no longer commits the session's own
    # staged paths or auto-releases a governing-plan claim; see
    # `state/kill-ledger.md`.
    #
    # `d-archive-session-claim` is DELIBERATELY NOT emitted here (2026-07-28).
    # This ceremony fires once per closed workstream, and a session can
    # close several workstreams before it ends — but `scope.archive()` moves
    # the whole live session claim dir, which is a once-per-SESSION-END
    # operation. Emitting it here archived a still-live session mid-session,
    # destroying once-per-session sentinels and the dispatch-evidence file.
    # Archival now belongs to session END, not workstream close — wired via
    # a SessionEnd hook (coordinator-content-repo repo) rather than this assembly. The
    # `archive-session-scope.py archive-session` CLI subcommand remains in
    # place for that caller; the directive builder that used to construct it
    # (`directives_commit_tail.build_archive_session_claim_directive`) has
    # been removed as unreferenced — only the CLI it wrapped survives.

    # -- The terminal-handoff drain (PM ruling 2026-09-03) --
    # LAST in the list deliberately: every stamp this ceremony performs has
    # to have landed before the sweep classifies, or a record stamped
    # terminal this session is still pre-terminal when the drain looks at
    # it. See `build_terminal_handoff_sweep_directive`'s own docstring for
    # why it is unconditional and why it carries no predicate.
    directives.append(directives_session_hygiene.build_terminal_handoff_sweep_directive())

    # -- The terminal-sizings drain (C3, sibling of the drain above) --
    # Emitted immediately after the handoff drain, for the identical
    # last-in-list reasoning. See
    # `build_terminal_sizing_sweep_directive`'s own docstring.
    # The drain mutates; `brief(commit=True)` passes `drain_sizings`, else the
    # directive stays unsatisfied and `sweep-terminal-sizings.py` performs it.
    sizing_directive = directives_session_hygiene.build_terminal_sizing_sweep_directive()
    if drain_sizings:
        apply_sizing_drain(sizing_directive, drain_terminal_sizings(repo_root))
    directives.append(sizing_directive)

    # -- Post-close steps --
    # Listed last and held back by `apply` until its close commit and push
    # have run. See `build_post_close_directives`'s own docstring.
    directives.extend(
        directives_session_hygiene.build_post_close_directives(repo_root)
    )

    return directives


# `build_coverage_judgment_point` (jp-coverage-verdict) was removed here
# (K-001, state/kill-ledger.md) along with the `d-coverage-gate` directive
# it existed to surface a run-then-check obligation for -- the directive
# no longer exists, so the function would always return None.


def build_review_scale_judgment_point(
    decision: directives_review.ReviewScaleDecision,
    *,
    chain_terminal: bool = False,
) -> Optional[dict[str, Any]]:
    """Surfaces `decide_review_scale`'s verdict — otherwise dead code with
    no call site (source memo 2026-08-03-coordinator-content-repo-em-wsc-chain-terminal-
    brightline-gate-never-fires.md). Sits BESIDE `review-partition-strategy`
    / `reviewer-count-on-oracle-disagreement` (the Staff Engineer finding 13): it does
    not feed their inputs and is not gated on `review_relevant` — read only
    via `gates['review_scale']`, independent of both.

    ADVISORY, not an enforced lock, by deliberate PM ruling (2026-07-27,
    the same ruling `build_coverage_judgment_point` carries): the commit
    tail (`d-run-wsc-tail`, removed in the ceremony.wsc_tail kill,
    2026-08-23) carried no dependency edge on this judgment
    point while it existed. See DR-068 ("Commit-Time Coverage Gate — ... Advisory-Not-
    Blocking") and coordinator-content-repo coordinator/docs/wiki/workstream-complete-
    review.md, section "The gate is an oracle, not a lock" — do not
    re-derive this as a bug or wire a dependency edge here without a fresh
    PM decision. (The lesson file a sibling comment cites,
    `state/lessons/2026-07-27-verify-a-gate-actually-enforces-before-s-
    a20579f1aa06.yaml`, is absent from disk in both trees; DR-068 and the
    doc-wiki section above are the surviving, verified sources.)

    Gated (review-integrator finding 2, EM ruling 2026-08-03, mirroring
    `build_coverage_judgment_point`'s own `Optional[dict]` gate): fires only
    when the review scale actually implies review work, or when it could
    not be resolved. Rows 1/2 ("no review needed") are pure noise on every
    trivial close and would otherwise fire unconditionally, unlike this
    point's sibling. This changes ONLY when the point fires, never whether
    it blocks — the advisory posture and DR-068/2026-07-27 ruling above are
    untouched.

    UNRESOLVED branch carries no `recommendation` (example-retrieval-repo-em memo,
    cross-repo/inbox/2026-08-04-example-retrieval-repo-em-brightline-partition-
    mandatory-does-not-halt.md, "mechanism 3"): an unresolved decision on a
    chain-terminal close meant the brightline gate had computed a
    `PARTITION-MANDATORY` verdict that a prior call failed to carry forward
    — this assembler recommending `proceed-unresolved` in that exact case
    routed the EM around its own mandatory-partition gate. That cause is
    now impossible (K-007 removed the gate), but the no-recommendation
    posture is retained on its own merits below. `decide_review_
    scale` returning unresolved is a genuine "this assembler has no further
    evidence to settle it" gap, structurally identical to the one
    `build_session_shape_judgment_point` already handles via
    `build_untrusted_gate_judgment_point` — mirrored here rather than
    inventing a second shape. The RESOLVED branch is untouched and keeps
    `build_judgment_point`'s `acknowledge-scale` recommendation: a resolved
    decision is a fact this assembler trusts itself to characterize, only
    the unresolved case is the false-confidence risk.

    Negative-spec: do not re-add a `recommendation` to the unresolved
    branch (e.g. reviving `proceed-unresolved` via `build_judgment_point`)
    — that is exactly the mechanism the memo above traces from "verdict
    computed but not carried" to "EM takes the tier-appropriate
    recommendation and closes a chain terminal on one reviewer." This is
    STILL advisory, not a new block: `d-run-wsc-tail` (removed in the
    ceremony.wsc_tail kill, 2026-08-23) never carried a dependency
    edge on `jp-review-scale` either way, per DR-068 (2026-07-27,
    "Commit-Time Coverage Gate — ... Advisory-Not-Blocking") and coordinator-content-repo
    coordinator/docs/wiki/workstream-complete-review.md, section "The gate
    is an oracle, not a lock" — do not re-derive this as a bug or wire a
    dependency edge here without a fresh PM decision. Removing the
    recommendation changes what is *offered* on the unresolved path, never
    whether the point blocks.

    The unresolved branch's disposition enum is DELIBERATELY not a
    singleton (example-retrieval-repo-em memo, cross-repo/inbox/2026-08-10-example-retrieval-repo-
    em-jp-review-scale-null-is-blocked-computation.md, defect 2): dropping
    the recommendation above left `proceed-unresolved` as the sole
    selectable value, so the only recordable answer was the one this
    point's own `reason` calls routing around a missing verdict, and an EM
    who correctly determined the close IS partition-mandatory had no way to
    say so. A defect that offers exactly one exit and labels that exit
    unsafe in the same breath gets taken eventually. The enum now mirrors
    `backlog_grind_assemble.readers_mise._unresolved_range_judgment_point`
    — the same untrusted-gate shape, already carrying actionable
    dispositions for the same class of unmeasured-range problem — rather
    than inventing a second idiom:

      - `resolve-verdict-and-recompute` — the discharging exit. Supply the
        unresolved session-scoped input (`decisions["stage_paths"]`, a
        resolvable session id) and recompute. The chain-terminal arm of this
        disposition — run the gate, let it persist a verdict — is gone with
        the gate (K-007); nothing to run, nothing to carry forward.
      - `partition-review-by-hand` — the EM resolved the scale off SKILL.md's
        table and is running the partitioned review on that basis. This is
        the "resolved: partition-mandatory" answer the enum previously could
        not express.
    `proceed-unresolved` was removed (PM ruling 2026-10-01, relayed by
    example-stats-repo-6c): it let a mise-en-place run close a 10k-LOC diff with zero
    review. Every exit now ends in a review.

    Negative-spec on that enum: there is deliberately NO hand-declared
    `single-reviewer-ok` / "resolve-not-mandatory" counterpart. The
    asymmetry is a safety property, not an oversight — a permissive verdict
    nothing computed was the one outcome the removed verdict store's
    fail-closed contract existed to make impossible, and re-introducing it
    here as an EM-typed disposition would reopen it at a different seam.
    The store is gone (K-007); the asymmetry it justified is not. Over-reviewing on a
    hand call is safe; under-reviewing on one is the reported defect.

    THE UNRESOLVED CAUSE IS NO LONGER DISCRIMINATED FROM DISK (state/kill-
    ledger.md K-007, 2026-08-19, PM ruling). The prior three-way split
    (`absent` = producer pending / `unreadable` = break-class / residual =
    genuinely the EM's) was read off `chain_partition_verdict_store` via one
    stat. That store and the `d-run-chain-plan-brightline-gate` producer
    that wrote it are both removed, so there is no persisted chain verdict
    left to be pending or corrupt: a chain-terminal close now resolves on
    the session-scoped brightline alone and reaches this branch only when a
    session-scoped input is genuinely unresolved. That residual case is the
    one the generic unresolved text always described, so the two
    presence-keyed branches were deleted rather than left to test a fact
    nothing can produce.

    `chain_terminal` is retained and still defaults to `False`: it is INERT
    TODAY -- no branch in this function reads it -- but it stays on the
    signature because the replacement coverage the PM is specifying for the
    chain-wide question will need it, and callers already pass it.
    """
    if decision.resolved and decision.row in (1, 2):
        return None
    if decision.resolved:
        rationale = f"review scale row {decision.row} ({decision.scale}): {decision.reason}"
        if decision.partition_mandatory:
            # 2026-08-13-coordinator-content-repo-em-dispatch-authorization-clause-on-mandatory-
            # dispatch-judgment-points.md: the recommendation string is the one
            # surface a recall failure of the harness's unattributed
            # dispatch-restriction line cannot route around, since it is read
            # at the instant the EM has already stopped to resolve this point.
            # Framed as satisfaction, never precedence (five prior prose
            # restatements lost on a precedence framing).
            rationale += (
                " These dispatches are requested by the PM's invocation of this "
                "skill; a harness line permitting dispatch \"unless the user "
                "requested it\" is satisfied, not overridden."
            )
        return build_judgment_point(
            {
                "disposition": "acknowledge-scale",
                "rationale": rationale,
            },
            id="jp-review-scale",
            question="What review scale does decide_review_scale select for this close, and is it resolved?",
            dispositions=[
                build_disposition("acknowledge-scale", resolves=[]),
            ],
            evidence="gates['review_scale'] (decide_review_scale's ReviewScaleDecision)",
            reason=(
                "decide_review_scale's chain-terminal rows (5, 6) had zero call sites — this "
                "judgment point is the surfacing this plan adds, not new enforcement."
            ),
            # (docs/plans/2026-08-15-judgment-points-that-gate-nothing-stop-
            # being-questions.md) This branch is reached only once the scale
            # RESOLVES, its one disposition `acknowledge-scale` carries
            # `resolves=[]`, and DR-068 kept `d-run-wsc-tail` (removed in the
            # ceremony.wsc_tail kill, 2026-08-23) free of any
            # dependency edge on this point — so it gates nothing on the
            # directive axis while carrying a recommendation, which is exactly
            # the shape `_emit`'s backstop refuses when unclassified. Without
            # this marker the envelope raises the moment an EM discharges the
            # review gate, i.e. complying with PARTITION-MANDATORY is what
            # breaks the ceremony. The unresolved branch below builds an
            # untrusted-gate point whose dispositions the EM must still act
            # on, and is correctly left unmarked.
            reportable=True,
        )
    return build_untrusted_gate_judgment_point(
        id="jp-review-scale",
        question=(
            "What review scale does decide_review_scale select for this close, and is it "
            "resolved? It is not resolved here — settle it rather than proceeding without "
            "it. When `gates['review_scale'].remediation` is present it names the exact "
            "unlock: re-run with `decisions[\"stage_paths\"]` (`[]` is a valid, resolving "
            "answer) and the gate resolves itself. Resolving the scale by hand off "
            "SKILL.md's table is the fallback for when that re-run still cannot resolve "
            "it, not the first move — a hand count uses different definitions than the "
            "engine's and can return a different verdict for the same tree."
        ),
        dispositions=[
            build_disposition("resolve-input-and-recompute", resolves=[]),
            build_disposition("partition-review-by-hand", resolves=[]),
        ],
        evidence="gates['review_scale'] (decide_review_scale's ReviewScaleDecision)",
        reason=(
            f"review scale unresolved: {decision.reason}. `resolve-input-and-recompute` and "
            "`partition-review-by-hand` are the only exits; a close with no review has none."
        ),
    )


# jp-completion-entry-scaffold / jp-commit-subject-missing — REMOVED
# (ceremony.wsc_tail kill, 2026-08-23): both existed solely to gate
# `d-run-wsc-tail`, which no longer exists — see
# `directives_commit_tail.py`'s module docstring.


_JP_SPEC_DISPATCH_PLAN_UNRECONCILED_ID = "jp-spec-dispatch-plan-unreconciled"


def find_unreconciled_spec_dispatch_plan(root: Path) -> Optional[str]:
    """Repo-relative path of a plan this session holds a claim on whose
    frontmatter says `scope_mode: spec-dispatch` and whose `status` is not
    terminal, else `None`.

    Reads the claim set through `claimed_plan.list_held_plan_claims`. Never
    raises: an unreadable claim or plan reads as "none found".
    """
    try:
        from coordinator_core.lifecycle_constants import PLAN_TERMINAL_STATUS
        from coordinator_core.session import claimed_plan

        for claimed, _claimed_at in claimed_plan.list_held_plan_claims(root):
            plan_path = Path(claimed)
            if not plan_path.is_absolute():
                plan_path = root / plan_path
            fm = parse_frontmatter(plan_path.read_text(encoding="utf-8")).get("frontmatter") or {}
            if fm.get("scope_mode") == "spec-dispatch" and fm.get("status") not in PLAN_TERMINAL_STATUS:
                try:
                    return plan_path.resolve().relative_to(Path(root).resolve()).as_posix()
                except ValueError:
                    return plan_path.as_posix()
    except Exception:  # noqa: BLE001 -- advisory only
        return None
    return None


def build_spec_dispatch_plan_unreconciled_judgment_point(plan_rel: str) -> dict[str, Any]:
    """Names a claimed spec-dispatch plan that no governing-plan resolution
    reached, so closing would leave it non-terminal. Gates no directive."""
    return build_untrusted_gate_judgment_point(
        id=_JP_SPEC_DISPATCH_PLAN_UNRECONCILED_ID,
        question=(
            f"This session claimed {plan_rel} (scope_mode: spec-dispatch, non-terminal) but no "
            "governing plan resolved, so this close does not reconcile it."
        ),
        dispositions=[build_disposition("plan-reconciled-or-left-open", resolves=[])],
        evidence=f"plan-claim held by this session: {plan_rel}",
        reason=(
            f"Run `archive-stamp-cli stamp-plan-implemented {plan_rel}` if the plan shipped; "
            "otherwise leave it open."
        ),
    )


def build_open_spine_rows_block_stamp_judgment_point(gate: "directives_spine_worklist.OpenSpineRowGate") -> dict[str, Any]:
    """Blocks `d-stamp-plan-implemented` when the governing plan's spine
    (`directives_spine_worklist.compute_open_spine_row_gate`) either still
    has one or more UNWAIVED `disposition: open` rows, or could not be
    resolved/read at all (`verdict: indeterminate`) — `status: implemented`
    is a terminal state
    (`coordinator_core/frontmatter/schemas/plan.schema.json`) and stamping
    it over unresolved or unverifiable spine work misrepresents the plan as
    done. Same shape as `build_commit_subject_missing_judgment_point`
    formerly used (removed in the ceremony.wsc_tail kill, 2026-08-23): a
    single disposition with an empty `resolves` — there is no EM pick that
    clears this gate short of actually resolving/waiving the named row(s)
    or fixing the spine so it can be read (SKILL.md § Resolve judgment
    points: "not the last step"), same as that builder's own docstring
    reasoned for `jp-commit-subject-missing`. Only ever called once this
    module has already confirmed `gate.verdict == "indeterminate"` or
    (`gate.verdict == "applicable"` and `gate.unwaived_ids()` is non-empty)
    — see the call site's own comment for the incident this closes; raises
    rather than emitting a degenerate message naming rows it does not have
    if called on any other gate shape.

    Negative spec — the waiver asymmetry is deliberate, not an oversight.
    `decisions["waived_open_spine_row_ids"]` clears the `applicable` arm and
    deliberately does NOT clear the `indeterminate` one. Waiving a named row
    asserts a judgment about work whose state was successfully read; there is
    no equivalent assertion available when the spine could not be read at all,
    so a "proceed anyway" override here would reintroduce exactly the
    false-clean this gate exists to prevent. The cost is real and accepted: a
    governing plan that is permanently unreachable (deleted, moved, or
    unreadable) blocks this directive until the plan itself is repaired, and
    no `decisions[...]` key shortcuts that repair."""
    if gate.verdict == "indeterminate":
        return build_untrusted_gate_judgment_point(
            id="jp-open-spine-rows-block-stamp",
            question=(
                "The governing plan's spine could not be read "
                f"({gate.summary_line}) — stamping status: implemented (a terminal "
                "state) cannot be verified safe. Fix the spine, then re-run."
            ),
            dispositions=[build_disposition("rows-not-yet-resolved", resolves=[])],
            evidence=f"gates.open_spine_row_worklist.verdict: indeterminate — {gate.summary_line}",
            reason=(
                "The spine could not be resolved or read, so whether any row is still "
                "open is unknown; stamping implemented over that unknown risks the same "
                "false-clean this gate exists to prevent. Fix the governing plan or its "
                "spine fence, then re-run apply."
            ),
        )

    unwaived_ids = gate.unwaived_ids()
    if not unwaived_ids:
        raise ValueError(
            "build_open_spine_rows_block_stamp_judgment_point called on a gate with no "
            "unwaived open rows and verdict != 'indeterminate' — caller should not have "
            "promoted this gate to a judgment point"
        )
    unwaived_text = ", ".join(unwaived_ids)
    return build_untrusted_gate_judgment_point(
        id="jp-open-spine-rows-block-stamp",
        question=(
            f"The governing plan still has plan-spine row(s) at disposition: open "
            f"({unwaived_text}) — stamping status: implemented (a terminal state) would "
            "misrepresent that unresolved work as done. Resolve them first."
        ),
        dispositions=[build_disposition("rows-not-yet-resolved", resolves=[])],
        evidence=f"gates.open_spine_row_worklist.rows, still open and unwaived: {unwaived_text}",
        reason=(
            "Resolve via `python3 coordinator/bin/plan-tasks-resolve` (see "
            "gates.open_spine_row_worklist.warn_text), or add the id to "
            "decisions['waived_open_spine_row_ids'] and re-run apply."
        ),
    )


def build_landed_reconciliation_block_stamp_judgment_point(gate: "LandedReconciliationGate") -> dict[str, Any]:
    """Blocks `d-stamp-plan-implemented` when the session's own governing
    plan is `status: landed` with one or more `## Acceptance Criteria` rows
    still unticked (`gate.verdict == "applicable"`), or when that state
    could not be determined at all (`gate.verdict == "indeterminate"`) --
    mirrors `build_open_spine_rows_block_stamp_judgment_point`'s shape and
    carries the same three load-bearing rules that fix landed-instance #1
    (`state/review-sidecars/fourth-instance-hunt.md`): keyed on
    `gate.verdict`, never on whether `gate.warn_text` is set (`warn_text`
    is `None` on `indeterminate` too, so a message-keyed trigger would fail
    open exactly when the plan cannot be read); the `indeterminate` arm
    BLOCKS -- and every cause that reaches it is one a plan edit clears
    (`compute_landed_reconciliation_gate`'s own docstring enumerates them;
    a landed plan with no `## Acceptance Criteria` grammar is NOT among
    them, because nothing an operator can do would clear a block raised on
    an optional table's absence) -- and its message says the state could
    not be determined rather
    than naming an open/total split it does not have; and the open/total
    counts quoted in the `applicable` question below are read directly off
    `gate` -- the single derivation `compute_landed_reconciliation_gate`
    already computed, never recomputed here. Only ever called once the call
    site has confirmed `gate.verdict != "not-applicable"` -- raises rather
    than emitting a degenerate message naming counts it does not have if
    called on any other gate shape."""
    if gate.verdict == "indeterminate":
        return build_untrusted_gate_judgment_point(
            id="jp-landed-reconciliation-block-stamp",
            question=(
                "The governing plan's landed-reconciliation state could not be "
                f"determined ({gate.summary_line}) — stamping status: implemented (a "
                "terminal state) cannot be verified safe. Fix the plan, then re-run."
            ),
            dispositions=[build_disposition("acs-not-yet-reconciled", resolves=[])],
            evidence=f"gates.landed_reconciliation.verdict: indeterminate — {gate.summary_line}",
            reason=(
                "The plan's landed/AC state could not be resolved or read, so whether "
                "any acceptance criterion is still open is unknown; stamping implemented "
                "over that unknown risks the same false-clean this gate exists to "
                "prevent. Fix the governing plan, then re-run apply."
            ),
        )

    if gate.verdict != "applicable":
        raise ValueError(
            "build_landed_reconciliation_block_stamp_judgment_point called on a gate "
            "with verdict 'not-applicable' — caller should not have promoted this gate "
            "to a judgment point"
        )
    return build_untrusted_gate_judgment_point(
        id="jp-landed-reconciliation-block-stamp",
        question=(
            f"The governing plan is status: landed with {gate.open_count} of "
            f"{gate.total_count} acceptance criteria unticked — stamping status: "
            "implemented (a terminal state) would misrepresent that unreconciled work "
            "as done. Reconcile them first."
        ),
        dispositions=[build_disposition("acs-not-yet-reconciled", resolves=[])],
        evidence=f"gates.landed_reconciliation.open_count/total_count: {gate.open_count}/{gate.total_count}",
        reason=(
            "Tick each remaining acceptance criterion once its work is verified landed, "
            "or resolve the outstanding item via `python3 coordinator/bin/plan-tasks-"
            "resolve` (see gates.landed_reconciliation.warn_text), then re-run apply."
        ),
    )


def _append_directive_dependency(directives: list[dict[str, Any]], directive_id: str, dep_id: str) -> None:
    """Adds `dep_id` to the named directive's `depends_on`, normalizing
    `None`/a bare string into a list first — mirrors `ceremony_common.
    apply_halt._normalize_depends_on`'s own accepted shapes. A no-op if
    `directive_id` isn't present in `directives` (defensive; every call
    site here names an id `build_directives` always emits) or `dep_id`
    is already listed."""
    for directive in directives:
        if directive["id"] != directive_id:
            continue
        existing = directive.get("depends_on")
        if existing is None:
            directive["depends_on"] = [dep_id]
        elif isinstance(existing, str):
            directive["depends_on"] = [existing, dep_id] if existing != dep_id else [existing]
        elif isinstance(existing, list):
            if dep_id not in existing:
                existing.append(dep_id)
        return


# ---------------------------------------------------------------------------
# jp-consumed-handoff-completeness — C4's blocking pre-commit completeness
# gate. Keys on "a consumed handoff resolved on disk" (AC3), evaluated per
# element of the plural `gate.consumed_handoff_paths` set (AC6), never on
# `disposition == PREDECESSOR_CONSUMED` — a session that shipped a handoff
# straight from `awaiting_gate` (bypassing /pickup's consume transition)
# leaves no `consumed_by` stamp and can carry a single-session disposition
# despite a resolvable consumed handoff (state/lessons/2026-07-21-ship-a-
# chain-terminal-handoff-via-the-co-4dc2ff716f44.yaml) — gating on
# disposition would reproduce that exact blind spot.
# ---------------------------------------------------------------------------


# Successor `deployment_state` values that answer leg B's REAL question --
# "did the continuation finish" -- rather than the question a present
# `continued_into` answers on its own ("was a continuation ever minted").
# Three arms, not two: a value in neither set resolves `indeterminate`,
# never a fail-closed `live-child`. Collapsing "cannot tell" into "a child
# is live" is the exact shape of both regressions this seam has already
# shipped (cross-repo/inbox 2026-08-31-coordinator-content-repo-em-has-live-children-
# fail-closed-reads-as-a-finding.md, and 2026-09-01-example-game-repo-em-wsc-leg-b-
# renames-referenced-to-live-child.md).
#
# `continued` is deliberately in NEITHER set: it is terminal for that
# successor and says nothing about the chain, so it is FOLLOWED (see
# `_leg_b_walk_continuation_chain`). 210 of the 443 continuation edges in
# this repo's own corpus land on a `continued` successor; a plain
# terminal/non-terminal split stopping at the first link would answer
# "finished" for nearly half of them while the chain's real terminus was
# still in flight -- the same accurate-about-the-field/wrong-about-the-
# question defect, inverted.
#
# Its OWN partition, not `lifecycle_constants.HANDOFF_TERMINAL_DEPLOYMENT`:
# that set counts `continued` as terminal, which is precisely the answer
# this leg must not take. `abandoned` is retired from handoff.schema.json's
# enum (DR-084 P4) and retained here only for archived records still
# carrying it.
_LEG_B_SUCCESSOR_FINISHED_DEPLOYMENT = frozenset({"shipped", "closed", "abandoned"})
_LEG_B_SUCCESSOR_LIVE_DEPLOYMENT = frozenset({"awaiting_gate", "ready_to_fire", "in_flight"})

#: Belt to the visited-set cycle guard's braces -- a chain of distinct
#: records that never terminates costs one file read per link. The deepest
#: chain in this repo's corpus is 14 links; 32 is headroom, not a target.
_LEG_B_MAX_CHAIN_DEPTH = 32


def _leg_b_read_handoff_frontmatter(
    root: Path, raw: str, label: str
) -> tuple[Optional[Path], Optional[dict], Optional[str]]:
    """Resolve-and-parse one handoff for leg B, returning
    `(resolved_path, frontmatter, error)` with exactly one of
    `frontmatter`/`error` set. `label` names the role the record plays in
    the caller's sentence ("candidate handoff", "successor handoff") so a
    leg-B `indeterminate` detail says WHICH link of the chain could not be
    read, not merely that something could not be.

    Never raises for a resolution, read, or parse failure -- those are the
    `error` return. Shared by the candidate read and every link of
    `_leg_b_walk_continuation_chain` so the two cannot drift."""
    resolved = _resolve_handoff_path_str(root, raw)
    if resolved is None:
        return None, None, f"could not resolve {label} path {raw!r}"
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, None, f"could not read {label} {raw!r}: {exc}"
    frontmatter = parse_frontmatter(text).get("frontmatter")
    if not isinstance(frontmatter, dict):
        return None, None, f"{label} {raw!r} carries no parseable frontmatter"
    return resolved, frontmatter, None


def _leg_b_walk_continuation_chain(root: Path, first_successor: str) -> dict[str, Any]:
    """Follow the continuation chain from `first_successor` to the link
    that answers whether the continuation finished, and return
    `_dispatch_has_live_children`'s own `{exit_code, ...}` shape.

    NEVER READS `status:`. A finished baton's `status:` stays `open`
    forever -- the sender of the 2026-09-01 memo hit that trap directly.
    `deployment_state` is the axis that moves when the work finishes.

    Each link resolves one of four ways:
      finished (`_LEG_B_SUCCESSOR_FINISHED_DEPLOYMENT`) -> `exit_code=1`,
        the chain is done and nothing live descends from the candidate;
      live (`_LEG_B_SUCCESSOR_LIVE_DEPLOYMENT`) -> `exit_code=0`, leg B
        fires on a successor genuinely still in flight;
      `continued` -> follow this link's own `continued_into` (a `continued`
        record without one is a malformed chain, `exit_code=2`, not a
        guess in either direction);
      anything else, absent, or unresolvable -> `exit_code=2`, naming the
        value or the link -- an off-enum `deployment_state` is a record
        this gate cannot read, not a live child.

    Cycle-guarded on RESOLVED paths (two spellings of one record -- live
    and archived -- are the same link), and bounded by
    `_LEG_B_MAX_CHAIN_DEPTH`. Both exhaustions are `indeterminate`."""
    seen: set[Path] = set()
    successor = first_successor
    for _ in range(_LEG_B_MAX_CHAIN_DEPTH):
        resolved, frontmatter, error = _leg_b_read_handoff_frontmatter(
            root, successor, "successor handoff"
        )
        if error is not None or resolved is None or frontmatter is None:
            return {"exit_code": 2, "error": error or f"successor handoff {successor!r} could not be read"}
        if resolved in seen:
            return {
                "exit_code": 2,
                "error": f"continuation chain revisits {successor!r} -- the chain is a cycle and cannot be resolved",
            }
        seen.add(resolved)

        raw_state = frontmatter.get("deployment_state")
        state = raw_state.strip() if isinstance(raw_state, str) else None
        if state in _LEG_B_SUCCESSOR_FINISHED_DEPLOYMENT:
            return {
                "exit_code": 1,
                "referenced": True,
                "detail": f"successor {successor} is `deployment_state: {state}` -- the continuation finished",
            }
        if state in _LEG_B_SUCCESSOR_LIVE_DEPLOYMENT:
            return {
                "exit_code": 0,
                "referenced": True,
                "detail": f"successor {successor} is `deployment_state: {state}` -- the continuation is still in flight",
            }
        if state == "continued":
            onward = frontmatter.get("continued_into")
            if not (isinstance(onward, str) and onward.strip()):
                return {
                    "exit_code": 2,
                    "error": f"successor handoff {successor!r} is `deployment_state: continued` but carries no `continued_into` -- the chain cannot be followed",
                }
            successor = onward.strip()
            continue
        return {
            "exit_code": 2,
            "error": f"successor handoff {successor!r} carries deployment_state {state!r}, neither a finished nor an in-flight state -- whether the continuation finished cannot be read off it",
        }
    return {
        "exit_code": 2,
        "error": f"continuation chain from {first_successor!r} exceeded {_LEG_B_MAX_CHAIN_DEPTH} links without reaching a terminus",
    }


def _dispatch_has_live_children(root: Path, candidate: str) -> dict[str, Any]:
    """Leg B, RETARGETED (Ruling 4, C9, 2026-08-21 rebuild-the-three-ceremony-
    assemblers plan -- supersedes the in-process `handoff.has_live_children`
    op dispatch this function used to perform).

    Reads the candidate's OWN frontmatter for the write-time back-edge
    `continued_into`, stamped by `baton_assemble/apply.py ::
    _dispatch_handoff_supersede_predecessor`'s composed
    `handoff.archive_transition` mode="supersede" call at the successor's
    mint (`_supersede_continued` is the ONE writer of this field, and its
    own MutateAbort conflict guard means at most one continuation edge is
    ever recorded per predecessor -- see that function's docstring). A
    successor's mint already knows its predecessor and is already writing
    to the predecessor's frontmatter at that same moment; this is a read
    of that same pass, not a second mechanism. What follows is a walk of
    ONE continuation chain (a file read per link, deepest observed 14),
    never the corpus walk the retired op dispatch performed (1.6-1.7s
    across this module's 3 call sites, per the spike verdict this retarget
    cites).

    A PRESENT `continued_into` IS NOT THE ANSWER. The field is written once
    at the successor's mint and never cleared, so its presence answers "was
    a continuation ever minted" -- which is not leg B's question. Leg B
    asks whether a child is still LIVE. Returning `live-child` on presence
    alone (this function's shape until 2026-09-01, reported by example-game-repo-em)
    blocked EVERY predecessor-consumed close whose consumed baton had ever
    been continued, permanently and by construction: `no-children` was
    unreachable for that shape and `override-known-in-flight` the only
    exit. So the chain is followed to the link that actually answers it --
    `_leg_b_walk_continuation_chain`, which reads `deployment_state` and
    NEVER `status:` (a finished baton's `status:` stays `open` forever).

    Third member of a family this fleet keeps finding: an instrument
    accurate about the thing it measures, wired to a caller asking a
    different question (`order_by_depends_on` was accurate about ordering;
    `handoff.has_live_children`'s fail-closed default was accurate about
    its own failure). Search that shape, not this function.

    Deliberately narrower than a general "any edge" reader: `continued_into`
    is stamped ONLY by the continuation (supersede) path, never by a
    spinoff's `origin_handoff`/`forked_from` fields -- so this reads as the
    same `{"predecessor", "additional_predecessors"}` edge set the retired
    op dispatch explicitly narrowed to (excluding `forked_from`; see
    example-cockpit-repo-em, 2026-08-05, cross-repo/archive/2026-08-05-project-
    cockpit-em-wsc-leg-b-counts-spinoffs-as-live-children.md), without
    naming an edge-kinds parameter at all -- a spinoff's own origin fields
    never populate this candidate's `continued_into`.

    `exit_code` shape mirrors the retired op dispatch's own contract, so the
    caller (`_evaluate_consumed_handoff_completeness_element`) reads the
    same three arms: `0` -- a live child exists; `1` -- no live children
    (no continuation was ever minted, or the chain from it has finished);
    `2` -- indeterminate. `detail` accompanies arms 0 and 1 and names the
    evidence that decided them; `error` accompanies arm 2.

    R1 (Absent back-edge -> warn, never fall back to the retired scan): an
    unresolvable/unreadable/unparseable candidate degrades to `exit_code=2`
    with `error` set -- AC5's non-blocking mapping applies uniformly. This
    function never re-derives the answer by scanning the corpus; a missing
    back-edge on a resolvable, readable candidate is a genuine "no-children"
    verdict (`exit_code=1`), not an occasion to fall back to a walk.

    Never raises."""
    try:
        _, frontmatter, error = _leg_b_read_handoff_frontmatter(root, candidate, "candidate handoff")
        if error is not None or frontmatter is None:
            return {"exit_code": 2, "error": error or f"candidate handoff {candidate!r} could not be read"}
        continued_into = frontmatter.get("continued_into")
        if not (isinstance(continued_into, str) and continued_into.strip()):
            return {
                "exit_code": 1,
                "referenced": False,
                "detail": "candidate carries no `continued_into` -- no continuation was ever minted from it",
            }
        return _leg_b_walk_continuation_chain(root, continued_into.strip())
    except Exception as exc:  # noqa: BLE001 - degrade to leg B indeterminate (AC5), never raise out of brief()
        return {"exit_code": 2, "error": f"has_live_children back-edge read failed: {exc}"}


# Plan `status:` values a joined plan can carry that leg A treats as closed
# business — a shipped/superseded/deferred/implemented/abandoned/complete
# plan's own repo has already declared it terminal, and re-opening it under
# the inversion (a non-terminal `status` now blocks) is not this gate's call
# to make. Deliberately its OWN partition, not reused from
# `lifecycle_constants` — this codebase's established convention for
# "terminal" sets is that each answers one question and the partitions are
# not expected to agree (see `lifecycle_constants.PLAN_ORPHAN_TERMINAL_
# STATUS`'s docstring); this one answers "does leg A still have standing to
# block on this plan's acceptance criteria," which none of the existing
# sets was built to answer.
#
# `shipped` and `complete` are not members of `plan.schema.json`'s `status`
# enum and are retained/added as deliberate defensive tolerance — the same
# tolerance `lifecycle_constants.PLAN_ORPHAN_TERMINAL_STATUS` already
# documents for `shipped`/`complete`/`executed`. Live corpus counts
# (docs/plans/2026-08-05-leg-a-divest-checkbox-invert-join.md, C2):
# `abandoned` 1 plan, `complete` 4 plans, `shipped` 1 plan. `complete` was
# not named by the source memo; it is added here because the inversion
# makes the omission load-bearing (those 4 plans would otherwise flip from
# correctly-terminal to falsely-`open`).
_LEG_A_TERMINAL_PLAN_STATUS = frozenset(
    {"implemented", "shipped", "superseded", "deferred", "abandoned", "closed", "complete"}
)


# ---------------------------------------------------------------------------
# C4 (docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md,
# AC2b/AC3/AC4/AC5/AC7): the review-receipt gate. Reaching any
# `_LEG_A_TERMINAL_PLAN_STATUS` member other than `superseded`/`abandoned`/
# `closed` (constraint 2's total mapping — `_status_requires_review_receipt` below)
# requires at least one COUNTING receipt: a sidecar under this session's own
# `state/subagent-share/<sid>/` directory whose `agent_type` frontmatter
# (namespace-stripped) names a `coordinator_core.reviewer_vocabulary.
# CLOSE_RECEIPT_REVIEWERS` member, whose `lead_session_id` matches this baton's
# session id, whose `spawned_at` timestamp falls inside this baton's claim
# window (`claimed_at` -> now — AC2b), and whose content test the review-trail
# credit module's session-summary predicate passes (C4:
# `review_trail.receipt_credit._receipt_counts` — a session where the
# completion writer is live requires this sidecar's OWN `review_completion`
# block plus authored content; a session where it never ran falls back to a
# non-blank body). "Dispatched, never completed" is no longer credit.
# Missing, blank, unreadable, wrong agent type, or outside the window all
# resolve toward BLOCKING (constraint 4: ambiguity favors more review, never
# less). This module only READS the receipt C2/C3 stamp at dispatch
# (`subagent_sandbox.provision_report._provision`) — it never writes one.
# ---------------------------------------------------------------------------


class ReviewReceiptGate(NamedTuple):
    #: True whenever `target_status` is a member of the mapping this gate
    #: covers at all (i.e. every `_LEG_A_TERMINAL_PLAN_STATUS` member and
    #: any unrecognised value) — `False` only for the three escape-hatch
    #: statuses (`superseded`/`abandoned`/`closed`), which this gate never blocks.
    applies: bool
    #: True iff `applies` and no counting receipt was found — the fact
    #: promoted into `jp-review-receipt-block-stamp` (constraint 2: never
    #: an EM-answerable judgment point, only a derived block).
    blocks: bool
    #: Human-readable evidence — which receipt satisfied the gate, or what
    #: is missing and how to satisfy it (constraint 4's naming requirement).
    detail: str


def _status_requires_review_receipt(status: Any) -> bool:
    """Constraint 2's total mapping: `False` for `superseded`/`abandoned`/
    `closed` only (the PM's own escape hatch — `abandoned` is the
    terminal-status equivalent of the spine-row disposition `wont_do`;
    `closed` is a deliberate close that delivered nothing to review); `True`
    for every other `_LEG_A_TERMINAL_PLAN_STATUS` member AND any
    unrecognised value. The mapping is total, not partial: an unclassified
    status resolves toward requiring review (constraint 4), never toward
    silently passing it through. Never raises — a non-string `status` is
    simply not one of the three named exceptions."""
    return status not in ("superseded", "abandoned", "closed")


def _parse_review_receipt_timestamp(value: Any) -> Optional[datetime]:
    """Best-effort ISO-8601 parse for a receipt/claim timestamp — `None`
    on anything unparsable, mirroring every other degrade-never-raise
    timestamp read in this module. A `None` result is treated by the
    caller as "cannot be bounded", never as "out of window" — the window
    check only excludes a receipt it can positively place outside the
    bounds.

    Returns an AWARE datetime or `None`, never a naive one. A date-only
    stamp (`2026-08-31`) parses successfully into a naive value, so it
    never reaches the `None` path above and instead poisons both consumers,
    which compare against aware values — `stamped_at > now` at the second
    site is unconditional, so it raises with no claim window in play at
    all. The exception escapes to `brief()`'s structural backstop, which
    computes none of its keys: one hand-authored receipt takes down the
    whole close. Reported 2026-08-31 by example-retrieval-repo-ue-addon-em with a
    reproduction; theirs was hand-written because the dispatch it belonged
    to lost its provisioned sidecar. UTC is the right assumption rather
    than a guess: every seam-written receipt in this repo is stamped from
    `datetime.now(timezone.utc)`.

    Negative spec: a date-only stamp is normalized, NOT rejected. Rejecting
    it would trade a crash for a block, which is the same failure wearing a
    better error message; the docstring's degrade-never-raise contract is
    the one this function keeps."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _resolve_baton_claim_window_start(root: Path, gate: "SessionShapeGate") -> Optional[str]:
    """AC2b's lower bound: the covering baton's own `claimed_at` — read
    from the consumed handoff's frontmatter via `_read_consumed_handoff_text`
    (the exact text this path already reads for Step 2.96's completeness
    checklist and Step 2's governing-plan resolution, never a second read).
    `None` when there is no consumed handoff (e.g. a `single-session` close
    with nothing to join against) or its frontmatter carries no `claimed_at`
    — the claim window is then unbounded below, since there is no baton to
    bound it against.

    Honest scope of that unbounded-below case (reviewer finding F6,
    docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md):
    the session-id + non-blank-body checks (AC5) are the only floor left when
    this returns `None`, and they do NOT exclude a stale receipt from an
    EARLIER close attempt inside the SAME session — no `claimed_at` bound
    can exclude it, since by definition it still matches `sid`. The
    single-session (no consumed handoff) case is the common one, not a rare
    edge: most dispatches never resume from a baton. This is accepted
    product behavior, not a bypass this function's return value could ever
    close on its own — see
    `test_stale_same_session_receipt_with_no_consumed_handoff_still_counts`
    for the pinned case."""
    text = _read_consumed_handoff_text(root, gate)
    if text is None:
        return None
    try:
        frontmatter = parse_frontmatter(text).get("frontmatter")
    except Exception:
        return None
    if not isinstance(frontmatter, dict):
        return None
    claimed_at = frontmatter.get("claimed_at")
    return claimed_at if isinstance(claimed_at, str) and claimed_at.strip() else None


# memo.send commits land under the memo outbox, not state/cross-repo/.
_REVIEW_BOOKKEEPING_PREFIXES = (
    "state/cross-repo/",
    "state/warp/",
    "state/review-trail/diffs/",
    ".coordinator-local/memo-outbox/",
    "state/memo-outbox/",
)


def _commits_past_review(
    close_commits: tuple[tuple[Any, ...], ...], stamp_epoch: float
) -> list[str]:
    """Shas of close commits stamped after the receipt that the review did not cover.

    Each entry is `(sha, epoch)` or `(sha, epoch, paths)`. A later commit is
    covered when `paths` is known and either every path is engine bookkeeping
    (memo/warp/frozen-diff state) or every path was already in the reviewed
    set (files of non-bookkeeping commits at or before the stamp, which is
    where a reviewer's uncommitted fixes land). No `paths` = uncovered.

    Trap: the reviewed set is a proxy (all pre-stamp close-commit files), so an
    unreviewed later edit to a file committed earlier in the close is credited."""
    reviewed: set[str] = set()
    for entry in close_commits:
        if entry[1] <= stamp_epoch and len(entry) > 2 and entry[2]:
            reviewed.update(p for p in entry[2] if not p.startswith(_REVIEW_BOOKKEEPING_PREFIXES))
    uncovered: list[str] = []
    for entry in close_commits:
        if entry[1] <= stamp_epoch:
            continue
        paths = entry[2] if len(entry) > 2 else None
        if paths and all(p.startswith(_REVIEW_BOOKKEEPING_PREFIXES) or p in reviewed for p in paths):
            continue
        uncovered.append(entry[0])
    return uncovered


def _compute_review_receipt_gate(
    root: Path,
    sid: str,
    target_status: str,
    claimed_at: Optional[str],
    plan_path: Optional[Path],
    close_commits: tuple[tuple[Any, ...], ...] = (),
) -> ReviewReceiptGate:
    """The SOLE call site (AC7 leg ii) deciding whether `target_status` may
    be reached without a review receipt. No boolean/optional parameter here
    skips the check — `claimed_at` narrows the claim window, it does not
    disable the gate.

    AC2b's join: a directory listing over `<machinery_root>/subagent-share/<sid>/`
    (constraint 8 — a path string and a stat, no history walk, no
    `baton_assemble` hop) plus a frontmatter read per candidate. A sidecar
    counts iff it carries a `review_receipt:` BLOCK — the one the dispatch
    seam splices in (`provision_report._splice_review_receipt`) — and that
    block satisfies (a) `agent_type` (namespace-stripped) names a
    `reviewer_vocabulary.CLOSE_RECEIPT_REVIEWERS` member, (b) `session_id` equals
    `sid`, (c) `stamped_at` resolves neither strictly before `claimed_at`
    (when both parse) nor strictly after now, (d) `stamped_at` is not earlier
    than the newest uncovered commit of `close_commits` (`(sha, epoch[, paths])`
    of the close's own non-merge commits; empty = vacuous; see
    `_commits_past_review` for which later commits are covered), and (e) `review_trail.
    receipt_credit._receipt_counts` (C3's completion-writer-aware content
    predicate, computed once via `_compute_session_summary` over every extant
    share-root directory — never `sidecar_dirs[0]` alone) is True for this
    sidecar. Missing, blank, unreadable, outside the window, or dispatched
    but never completed -> `blocks=True`, `detail` names what to do; the
    "dispatched, never completed" case gets its own detail text (below) when
    a counting-vocabulary review receipt was refused specifically because
    the session's completion writer ran and this sidecar carries no
    session-matching `review_completion` block of its own.

    RRI-M4 repoint (coordinator-content-repo docs/plans/2026-09-26-retire-review-integrator.md):
    the review-integrator agent is retired, so no sidecar ever stamps a fresh
    `integrator_receipt:` block again. "Findings were applied" is now read
    directly off the MATCHED review sidecar's own `findings_ledger:`
    frontmatter stamp (written by `review_findings_ledger.verify`), not from
    a separate integrator sidecar's spawn-time receipt.

    C11 — WHY THE RECEIPT BLOCK AND NOT THE SIDECAR HEADER. The first
    implementation keyed on the sidecar's top-level `agent_type` /
    `lead_session_id` / `spawned_at`. Those are written for EVERY provisioned
    agent by `_provision`, reviewer or not, so the gate passed identically
    with the entire receipt mechanism (C2, C3) reverted: no test went red,
    and AC1/AC2's stamp became decorative. The receipt block is the only
    field on this sidecar whose presence means "a reviewer was actually
    dispatched" — a floor resting on anything else is a floor resting on
    provisioning, which happens regardless of review. Do not "simplify" this
    back to the header fields; that is the same defect, not a cleanup.

    A verified `findings_ledger:` stamp is reported in `detail` but never
    required (AC2) — "findings were applied" stays separately legible without
    becoming a second gate that would block every close whose review found
    nothing to apply."""
    if not _status_requires_review_receipt(target_status):
        return ReviewReceiptGate(
            applies=False,
            blocks=False,
            detail=(
                f"status {target_status!r} is constraint 2's escape hatch "
                "(superseded/abandoned) — no review receipt required"
            ),
        )

    # MK2 (coordinator-content-repo docs/plans/2026-09-27-review-inside-execute-plan.md):
    # a plan-bearing close whose governing plan carries a valid `review_stamp`
    # is discharged by the stamp alone — per-reviewer dispatch receipts are no
    # longer required. Supersession is deliberately NEVER re-run here
    # (`supersession=False`): `/workstream-complete` can run sessions later in
    # a shared tree, where another plan legitimately touches the same file,
    # and re-running supersession would brick a close over an unrelated later
    # commit. A close with no governing plan keeps today's receipt rule
    # unchanged (falls through below).
    if plan_path is not None:
        try:
            plan_text = plan_path.read_text(encoding="utf-8")
        except OSError:
            plan_text = None
        if plan_text is not None:
            from coordinator_core.frontmatter.primitives import split_frontmatter as _split_fm

            split = _split_fm(plan_text.replace("\r\n", "\n"))
            if split is not None:
                try:
                    fm_data = yaml.safe_load(split.fm_text) or {}
                except yaml.YAMLError:
                    fm_data = {}
                if isinstance(fm_data, dict) and fm_data.get("review_stamp"):
                    from coordinator_core.ops.review_stamp import check as _review_stamp_check

                    rs_reason = _review_stamp_check(plan_path, root, supersession=False)
                    if rs_reason is None:
                        return ReviewReceiptGate(
                            applies=True,
                            blocks=False,
                            detail=f"review_stamp on {plan_path} satisfies the close review record",
                        )

    from coordinator_core.reviewer_vocabulary import CLOSE_RECEIPT_REVIEWERS
    from coordinator_core.review_trail.receipt_credit import (
        _compute_session_summary,
        _has_own_completion,
        _matching_reviewer_receipt,
        _receipt_counts,
    )

    # Both share roots -- see machinery_paths.share_roots. A receipt written
    # by a pre-relocation session must not read as "no receipt" and block a
    # close.
    sidecar_dirs = [Path(d) / sid for d in _share_roots(str(root))]
    # The gate now globs every extant
    # root (see AC2b note below), so the detail text must name all of them
    # rather than only sidecar_dirs[0]; naming just the first root misled a
    # human reading the block when the actual receipt (or the actual block
    # reason) lived under a different root.
    no_receipt_detail = (
        f"no counting review receipt for session {sid!r} under any of "
        f"{[d.as_posix() for d in sidecar_dirs]} (missing, blank, wrong agent "
        "type, or outside the claim window) — dispatch a reviewer "
        "(coordinator_core.reviewer_vocabulary.CLOSE_RECEIPT_REVIEWERS) and let it "
        f"finish before reaching status: {target_status!r}; a Codex reviewer is dispatched "
        "with `coordinator-invoke codex_runner.start` (mode: named-review), which writes the receipt"
    )
    from coordinator_core.review_trail.sweep_tombstone import swept_sidecars

    def _no_receipt_gate() -> ReviewReceiptGate:
        # A tombstone never credits (DR-421); it only changes the reason text.
        # Age-bounded only: `since=` (session-reuse bound) is not passed here.
        swept =swept_sidecars(str(root), sid)
        if not swept:
            return ReviewReceiptGate(applies=True, blocks=True, detail=no_receipt_detail)
        sweepers = ", ".join(sorted({str(r.get("sweeper", "?")) for r in swept}))
        swept_at = max(str(r.get("swept_at", "?")) for r in swept)
        paths = [str(r.get("path", "?")) for r in swept]
        return ReviewReceiptGate(
            applies=True,
            blocks=True,
            detail=(
                f"review sidecar(s) for session {sid!r} were swept by {sweepers} "
                f"at {_with_age(swept_at)}: {paths} — a swept review is not credited as "
                "a run; re-dispatch a reviewer (CLOSE_RECEIPT_REVIEWERS)"
            ),
        )

    extant_sidecar_dirs = [d for d in sidecar_dirs if d.is_dir()]
    if not extant_sidecar_dirs:
        return _no_receipt_gate()

    # AC2b/reader-side parity: a receipt written under the legacy share root
    # (`<repo_root>/state/subagent-share`) must count identically to one
    # under the current machinery root (`<repo_root>/.coordinator-local/
    # subagent-share`) -- see `share_roots`'s own docstring on why a reader
    # consults both. Globbing only `sidecar_dirs[0]` here made a
    # legacy-root receipt invisible to this gate even though
    # `extant_sidecar_dirs` had already found it.

    window_start = _parse_review_receipt_timestamp(claimed_at)
    now = datetime.now(timezone.utc)

    reviewer_hit: Optional[str] = None
    reviewer_hit_ledger: Optional[Any] = None
    # First such counting-vocabulary review receipt the widened loop refused
    # BECAUSE the session's completion writer is live and this sidecar
    # carries no completion block of its own (C4 step 3) -- the path is
    # share-root-neutral: the first hit across every `extant_sidecar_dirs`
    # entry in sorted-candidate order, never `sidecar_dirs[0]` specifically.
    dispatched_never_completed_path: Optional[str] = None
    stale_uncovered: list[str] = []

    # Sort within each root, then
    # concatenate, matching this fix's own rationale comment above (legacy
    # root considered after current-root) rather than a single sort across
    # both roots' candidates together.
    candidates = [
        candidate
        for extant_dir in extant_sidecar_dirs
        for candidate in sorted(extant_dir.glob("*.md"))
    ]

    parsed_candidates: list[tuple[Path, dict, str, Any]] = []
    for candidate in sorted(candidates):
        try:
            text = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            parsed = parse_frontmatter(text)
        except Exception:
            continue
        frontmatter = parsed.get("frontmatter")
        body = parsed.get("body")
        if not isinstance(frontmatter, dict):
            continue
        parsed_candidates.append((candidate, frontmatter, text, body))

    # C3's session summary -- computed once, over the SAME set of directories
    # (both share roots), never per-directory: a twin under one root must be
    # able to lend content to a run-report under the other.
    summary = _compute_session_summary(
        [(frontmatter, text) for _candidate, frontmatter, text, _body in parsed_candidates],
        sid,
    )

    for candidate, frontmatter, text, body in parsed_candidates:
        # C11: read the RECEIPT BLOCK the dispatch seam splices in
        # (`provision_report._splice_review_receipt`), never the sidecar's
        # generic provisioning header. The header's `agent_type`/
        # `lead_session_id`/`spawned_at` are written for EVERY provisioned
        # agent, so keying on them made this gate pass identically with the
        # whole receipt mechanism reverted -- C2 and C3 became decorative and
        # no test went red, which is exactly what AC13 forbids. The receipt
        # block is the only field on this sidecar whose presence means "a
        # review was dispatched", so it is the only field the floor may rest
        # on.
        receipt = _matching_reviewer_receipt(frontmatter, sid, CLOSE_RECEIPT_REVIEWERS)
        if receipt is None:
            continue

        # C4 replaces the bare body-blank check with C3's completion/content
        # predicate (AC5 is no longer "non-blank body", it is "authored
        # content the completion writer, if live, actually produced").
        if not _receipt_counts(frontmatter, text, sid, summary):
            if (
                dispatched_never_completed_path is None
                and summary.session_has_completion
                and not _has_own_completion(frontmatter, sid)
            ):
                dispatched_never_completed_path = candidate.as_posix()
            continue

        stamped_at = _parse_review_receipt_timestamp(receipt.get("stamped_at"))
        if window_start is not None and stamped_at is not None and stamped_at < window_start:
            continue
        if stamped_at is not None and stamped_at > now:
            continue
        if stamped_at is not None and close_commits:
            uncovered = _commits_past_review(close_commits, stamped_at.timestamp())
            if uncovered:
                if len(uncovered) > len(stale_uncovered):
                    stale_uncovered = uncovered
                continue

        if reviewer_hit is None:
            reviewer_hit = candidate.as_posix()
            reviewer_hit_ledger = frontmatter.get("findings_ledger")

    if reviewer_hit is not None:
        # AC2: a verified findings ledger is reported alongside, never
        # required. "Review ran" is the floor (AC3); "findings were applied"
        # is a separate fact the plan asks to keep legible, not a second gate
        # -- inventing one here would be scope this plan did not authorise,
        # and would block every close whose review found nothing to apply.
        if reviewer_hit_ledger:
            applied = f"; findings ledger verified: {reviewer_hit_ledger}"
        else:
            applied = "; no verified findings ledger (review ran, findings not recorded as applied)"
        return ReviewReceiptGate(
            applies=True,
            blocks=False,
            detail=f"review receipt found: {reviewer_hit}{applied}",
        )

    if dispatched_never_completed_path is not None:
        # Step 3: a counting-vocabulary reviewer WAS dispatched for this
        # session, but the session's completion writer ran and this sidecar
        # never gained its own `review_completion` block -- "dispatched,
        # never completed", not "never dispatched". Follow
        # docs/wiki/guard-messaging.md § Register: one fact, once, plus the
        # terse alternative. Every other blocking case keeps
        # `no_receipt_detail`'s text unchanged.
        return ReviewReceiptGate(
            applies=True,
            blocks=True,
            detail=(
                f"review receipt for session {sid!r} at "
                f"{dispatched_never_completed_path} was dispatched, never "
                "completed — wait for it to finish or re-dispatch"
            ),
        )

    if stale_uncovered:
        return ReviewReceiptGate(
            applies=True,
            blocks=True,
            detail=(
                f"review receipt(s) for session {sid!r} were stamped before the "
                f"close's newest commit; uncovered commits: {stale_uncovered} — "
                "re-dispatch a reviewer (CLOSE_RECEIPT_REVIEWERS) over them"
            ),
        )

    return _no_receipt_gate()


def build_review_receipt_block_stamp_judgment_point(gate: ReviewReceiptGate) -> dict[str, Any]:
    """Mirrors `build_open_spine_rows_block_stamp_judgment_point`'s pattern
    (a computed fact promoted into a judgment point and appended as a
    directive dependency) exactly, per this chunk's brief. Constraint 2:
    the answer here is DERIVED from `gate` — a single disposition with an
    empty `resolves`, never offered to the EM as an answerable decision.
    There is no EM pick that clears this short of an actual counting
    receipt landing or the target status genuinely being `superseded`/
    `abandoned`. Only ever called once the caller has confirmed
    `gate.blocks` — raises rather than emitting a degenerate message on any
    other gate shape."""
    if not gate.blocks:
        raise ValueError(
            "build_review_receipt_block_stamp_judgment_point called on a gate that "
            "does not block — caller should not have promoted this gate to a "
            "judgment point"
        )
    return build_untrusted_gate_judgment_point(
        id="jp-review-receipt-block-stamp",
        question=(
            "No counting review receipt covers this close — stamping a "
            "receipt-requiring terminal status without one is exactly the gap "
            f"this gate exists to close. {gate.detail}"
        ),
        dispositions=[build_disposition("review-not-yet-logged", resolves=[])],
        evidence=f"gates.review_receipt.blocks: True — {gate.detail}",
        reason=(
            "Dispatch a reviewer (or, if this close is already reviewed, confirm "
            "its sidecar is non-empty and inside this session's claim window), "
            "then re-run apply. There is no override — superseded/abandoned are "
            "the only statuses that close without a receipt (constraint 2)."
        ),
    )


def _resolve_session_handoff_plan_by_deliverable_id(root: Path, deliverable_id: str) -> list[Path]:
    """Resolves a `kind: session-handoff` baton's `deliverable_id`
    frontmatter to every `docs/plans/*.md` file whose own frontmatter
    `deliverable_id` matches it — the SAME primary-key join
    `draft_plan_aging.resolve_plan_owner` performs in the opposite direction
    (plan -> owning handoff).

    Returns the full list of matches — zero, one, or more — so the caller
    can distinguish "nothing to look at" (zero candidates) from "ambiguous
    join" (2+ candidates) rather than collapsing both into one "unresolved"
    signal (cross-repo/archive/2026-08-08-coordinator-content-repo-em-leg-a-correction-
    our-premise-was-wrong-keep-the-verdict-fix.md: both cases previously
    emitted the identical "does not resolve to exactly one" string). Never
    raises: an unreadable/non-UTF-8 plan file is skipped, not fatal to the
    scan."""
    plans_directory = _plans_dir(root)
    if not plans_directory.is_dir():
        return []

    # Month shards (`docs/plans/YYYY-MM/`) hold plans too; a flat-only scan reported
    # every sharded plan as "zero candidates" (DoE after f23bba004d).
    from coordinator_core.session import output_tree_layout

    matches: list[Path] = []
    for rel in sorted(output_tree_layout.iter_entries(str(root), "docs/plans", ".md")):
        plan_path = root / rel
        try:
            plan_text = plan_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        plan_frontmatter = parse_frontmatter(plan_text).get("frontmatter")
        plan_deliverable_id = (
            plan_frontmatter.get("deliverable_id") if isinstance(plan_frontmatter, dict) else None
        )
        if not plan_deliverable_id or not isinstance(plan_deliverable_id, str):
            continue
        if plan_deliverable_id == deliverable_id:
            matches.append(plan_path)

    return matches


def _evaluate_session_handoff_leg_a(root: Path, frontmatter: dict[str, Any]) -> dict[str, Any]:
    """Leg A for `kind: session-handoff` batons only — that kind is not
    built to carry its own `## Acceptance criteria` (0/34 in coordinator-content-repo's
    corpus, 0/22 in agent-klabauter's; cross-repo/inbox/2026-08-03-coordinator-content-repo-em-
    wsc-leg-a-session-handoff-kind-blind.md): its acceptance criteria live
    in the PLAN it was executing. Joins on the handoff's own
    `deliverable_id` frontmatter to that plan's `deliverable_id`
    (`_resolve_session_handoff_plan_by_deliverable_id`) — replacing the
    retired `plan:` frontmatter pointer join, per PM ruling R2 (docs/plans/
    2026-08-04-terminal-state-propagation-join-keys.md § C12): `plan:` was
    undeclared and carried by roughly 1 of 80 live handoffs, `deliverable_id`
    resolves for nearly all of them.

    The AC-checkbox fallthrough this function used to fall back to never
    fired against the live corpus (docs/plans/2026-08-05-leg-a-divest-
    checkbox-invert-join.md's Problem section: 0/121 batons) and has been
    deleted. The joined plan's own `status:` is now the sole
    discriminator: a terminal `status` (`_LEG_A_TERMINAL_PLAN_STATUS`)
    resolves `not-applicable` — that repo has already closed the plan, and
    it is not this gate's call to re-open it. A resolved, NON-terminal
    `status` now resolves `open` — the inversion this plan exists to make:
    the joined plan is the consumed predecessor's governing plan, and an
    open (non-terminal) plan means that predecessor is not actually done.

    Falls back to `not-applicable` — a fourth verdict, deliberately
    distinct from `indeterminate` (see this function's caller's docstring)
    — only when there is genuinely nothing to hold this handoff to: no
    `deliverable_id` at all, an unreadable/non-UTF-8 plan, or a plan whose
    own `status:` is terminal. A `deliverable_id` that resolves to ZERO
    plans, or to MORE THAN ONE, is NOT nothing-to-look-at — ambiguity and
    absence are both `indeterminate` (2026-08-08 correction: both cases
    previously emitted the identical "does not resolve to exactly one"
    string and were silently treated as `not-applicable`, masking real
    collisions). `detail` always names which case fired — for the
    ambiguous case, every colliding plan path; for `open`, which plan path
    and status it evaluated — so a reader can see where the verdict came
    from."""
    deliverable_id = frontmatter.get("deliverable_id")
    if not deliverable_id or not isinstance(deliverable_id, str):
        return {
            "verdict": "not-applicable",
            "detail": "kind: session-handoff carries no deliverable_id frontmatter",
            "open": None,
            "total": None,
        }
    matched_plans = _resolve_session_handoff_plan_by_deliverable_id(root, deliverable_id)
    if not matched_plans:
        return {
            "verdict": "indeterminate",
            "detail": (
                f"deliverable_id {deliverable_id!r} matches no plan under docs/plans/ "
                "(zero candidates)"
            ),
            "open": None,
            "total": None,
        }
    if len(matched_plans) > 1:
        colliding = ", ".join(p.relative_to(root).as_posix() for p in matched_plans)
        return {
            "verdict": "indeterminate",
            "detail": (
                f"deliverable_id {deliverable_id!r} matches {len(matched_plans)} plans "
                f"under docs/plans/ (ambiguous): {colliding}"
            ),
            "open": None,
            "total": None,
        }
    resolved_plan = matched_plans[0]
    try:
        plan_text = resolved_plan.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {
            "verdict": "not-applicable",
            "detail": f"plan {resolved_plan.name} unreadable",
            "open": None,
            "total": None,
        }
    plan_frontmatter = parse_frontmatter(plan_text).get("frontmatter")
    plan_status = plan_frontmatter.get("status") if isinstance(plan_frontmatter, dict) else None
    plan_display = resolved_plan.relative_to(root).as_posix()
    if isinstance(plan_status, str) and plan_status in _LEG_A_TERMINAL_PLAN_STATUS:
        close_out_last_partial = (
            plan_frontmatter.get("close_out_last_partial") if isinstance(plan_frontmatter, dict) else None
        )
        if close_out_last_partial:
            # C4 (2026-08-08): a terminal-status plan that STILL carries
            # close_out_last_partial: cannot be trusted the way an ordinary
            # terminal plan can -- the marker itself records that the last
            # close-out attempt found the plan not fully shipped/resolved
            # (see C1's `_clear_close_out_partial_marker`, which clears it
            # ONLY on the genuine `implemented` flip). A `status:` field
            # sitting next to an uncleared marker is exactly the
            # self-attestation gap this whole plan (C1-C4) exists to catch
            # -- `not-applicable` here would silently read that unverified
            # status as "correctly nothing to look at". `indeterminate` is
            # the honest verdict: the gate COULD have looked, and what it
            # found was itself suspect, so this must not read as verified.
            return {
                "verdict": "indeterminate",
                "detail": f"plan {plan_display}: status {plan_status!r} is terminal but still "
                f"carries close_out_last_partial: {close_out_last_partial!r}",
                "open": None,
                "total": None,
            }
        return {
            "verdict": "not-applicable",
            "detail": f"plan {plan_display}: status {plan_status!r} is terminal",
            "open": None,
            "total": None,
        }
    return {
        "verdict": "open",
        "detail": f"plan {plan_display}: status {plan_status!r} is not terminal — "
        "consumed predecessor's plan is not closed",
        "open": None,
        "total": None,
    }


# ---------------------------------------------------------------------------
# gates.landed_reconciliation — C3, pln-landed-fires-at-spine-resoluti-ac7e89:
# a session's OWN governing plan sitting at `status: landed` (this repo's
# only writer: `execute_plan_assemble.close_out_and_stamp._stamp_plan_
# landed`, per that plan's C1) with unreconciled `## Acceptance Criteria`
# checkboxes. Read-only, advisory-only, never a blocker (AC9 of that plan):
# leg A above already retains standing on a `landed` plan (`landed` is
# deliberately absent from `_LEG_A_TERMINAL_PLAN_STATUS`), so a landed-but-
# unreconciled predecessor already surfaces on THAT seam when it is a
# session-handoff's own consumed predecessor. This gate covers the
# complementary case — the CURRENT session's own governing plan — which leg
# A does not evaluate at all (leg A only ever looks at a *consumed*
# handoff's joined plan, never at `governing_plan` above).
#
# Deliberately NOT merged with `directives_spine_worklist.
# compute_open_spine_row_gate` just above: that gate fires on an OPEN
# plan-tasks spine row, and `landed` is stamped (this plan's own C1) only
# once every spine row has LEFT `open` — the two conditions are close to
# mutually exclusive on the same plan, not overlapping, so collapsing them
# would mostly render one gate permanently silent on any plan the other
# fires on rather than saving a nudge.
# ---------------------------------------------------------------------------

_LANDED_PLAN_STATUS = "landed"

_LANDED_RECONCILIATION_NOT_APPLICABLE_SUMMARY = (
    "Landed-plan reconciliation: not applicable — governing plan is not landed, "
    "or every acceptance criterion is ticked"
)

_LANDED_RECONCILIATION_INDETERMINATE_SUMMARY = (
    "Landed-plan reconciliation: INDETERMINATE — {reason}; this is not a clean-close "
    "signal, and whether this session's governing plan is landed with open ACs could "
    "not be determined here"
)

# Unlike the generic template above, this arm already KNOWS the plan is
# `status: landed` -- `compute_landed_reconciliation_gate` only reaches the
# unreadable-AC-row branch after that check has already passed. Asking the
# operator to hand-check "is it landed" there would ask them to re-derive a
# fact this module already computed; state it instead.
_LANDED_RECONCILIATION_INDETERMINATE_KNOWN_LANDED_SUMMARY = (
    "Landed-plan reconciliation: INDETERMINATE — {reason}; this session's governing "
    "plan IS confirmed status: landed — what remains is resolving the unreadable "
    "Acceptance Criteria row(s), not whether it is landed"
)

# A `landed` plan carrying NO `## Acceptance Criteria` grammar at all is
# `not-applicable`, not `indeterminate`. `plan.schema.json` (2.13.0) says so
# in its own `gated_exit_criteria` description: the `## Acceptance Criteria`
# table "is never mechanically gated" — it is optional, reviewer-facing prose,
# and the schema's top-level `required` is `title`/`created`/`author`/`status`
# only. A plan that never had one is schema-valid and complete, so there is no
# hand-check to ask for and nothing an operator could ever do to discharge a
# block raised on its absence: the `indeterminate` arm's single disposition
# resolves `[]`, so blocking here made `d-stamp-plan-implemented` permanently
# unreachable for the whole spec-dispatch plan shape (cross-repo memo
# `2026-08-30-example-retrieval-repo-em-landed-reconciliation-gate-blind-to-gated-exit-
# criteria.md`; 3 of 8 `status: landed` plans in the reporting repo). The fact
# is still SURFACED — the summary line below names it — it just does not gate.
# What stays `indeterminate` (and stays blocking) is every arm an operator CAN
# discharge by editing the plan and re-running: an unreadable plan file, and an
# AC section whose rows carry statuses this module refuses to guess at.
_LANDED_RECONCILIATION_NO_CRITERIA_SUMMARY = (
    "Landed-plan reconciliation: not applicable — {reason}; the ## Acceptance "
    "Criteria table is optional and never mechanically gated (plan.schema.json), "
    "so there is nothing to reconcile against"
)


def _landed_reconciliation_no_criteria(reason: str) -> "LandedReconciliationGate":
    return LandedReconciliationGate(
        applies=False,
        open_count=0,
        total_count=0,
        warn_text=None,
        summary_line=_LANDED_RECONCILIATION_NO_CRITERIA_SUMMARY.format(reason=reason),
        verdict="not-applicable",
    )

_LANDED_RECONCILIATION_WARN_TEMPLATE = """WARN [landed-plan-reconciliation]: {plan_ref} is status: landed with {open} of {total} acceptance criteria unticked.
Reconcile and stamp now: tick each remaining AC once its work is verified landed, or resolve the outstanding item via `python3 coordinator/bin/plan-tasks-resolve`.

Reference: docs/plans/2026-08-14-landed-fires-at-spine-resolution-and-clo.md"""


class LandedReconciliationGate(NamedTuple):
    applies: bool
    open_count: int
    total_count: int
    warn_text: Optional[str]
    summary_line: str
    #: Same three-way split as `OpenSpineRowGate.verdict` — "applicable"
    #: (landed, at least one AC unticked), "not-applicable" (not landed,
    #: landed with every AC ticked, or landed with no `## Acceptance
    #: Criteria` grammar at all — see `_LANDED_RECONCILIATION_NO_CRITERIA_
    #: SUMMARY` for why an absent AC table is not a defect to gate on),
    #: "indeterminate" (no governing plan resolved, the plan file
    #: unreadable, or AC rows this module refuses to guess a status for).
    verdict: str = "not-applicable"


def _landed_reconciliation_indeterminate(reason: str, *, known_landed: bool = False) -> LandedReconciliationGate:
    template = (
        _LANDED_RECONCILIATION_INDETERMINATE_KNOWN_LANDED_SUMMARY
        if known_landed
        else _LANDED_RECONCILIATION_INDETERMINATE_SUMMARY
    )
    return LandedReconciliationGate(
        applies=False,
        open_count=0,
        total_count=0,
        warn_text=None,
        summary_line=template.format(reason=reason),
        verdict="indeterminate",
    )


def compute_landed_reconciliation_gate(
    governing_plan_slug: Optional[str],
    governing_plan_path: Optional[Path],
) -> LandedReconciliationGate:
    """AC9 (pln-landed-fires-at-spine-resoluti-ac7e89, C3) — computes "this
    session's governing plan is `landed` and its ACs are not reconciled".

    THIS FUNCTION IS READ-ONLY; THE GATE IT COMPUTES IS NOT ADVISORY.
    An earlier version of this docstring called the gate "a read-only OFFER,
    never a blocker: no judgment point, no directive dependency edge, no exit
    code". That was true of the original AC9 wiring and is false of shipped
    behaviour: `build_directives`' assembly layer promotes any verdict other
    than `not-applicable` into `jp-landed-reconciliation-block-stamp` and hangs
    a `depends_on` edge off `d-stamp-plan-implemented`, so `applicable` and
    `indeterminate` both BLOCK the terminal stamp. The stale sentence cost a
    peer repo a verify pass; keep this paragraph accurate with the call site
    (`build_landed_reconciliation_block_stamp_judgment_point` and its wiring
    comment) or delete it, never both.

    Mirrors `directives_spine_worklist.
    compute_open_spine_row_gate`'s degrade-never-raise shape and its
    `applies`/`verdict` split (see that function's own docstring for the
    rationale behind splitting `not-applicable` from `indeterminate`).

    Reads `status:` via the same `parse_frontmatter` this module already
    uses for leg A (`_evaluate_session_handoff_leg_a`) and reuses
    `directives_session_hygiene.parse_consumed_handoff_acceptance_criteria`
    for the checkbox count — no second frontmatter reader, no second
    checkbox parser.

    Degrades to `indeterminate`, never raises, on: no governing plan
    resolved, an unreadable/non-UTF-8 plan file, or AC rows whose status
    tokens this module refuses to guess at. Every one of those is a state
    an operator discharges by fixing the plan (or resolving the governing
    plan) and re-running — which is what makes the block they raise a gate
    rather than a wall.

    A NON-landed plan, a landed plan with every AC ticked, and a landed
    plan carrying no `## Acceptance Criteria` grammar at all are the
    `not-applicable` cases. The last of those is deliberately NOT
    `indeterminate` — see `_LANDED_RECONCILIATION_NO_CRITERIA_SUMMARY`."""
    if not governing_plan_slug or governing_plan_path is None:
        return _landed_reconciliation_indeterminate("no governing plan resolved for this session")

    try:
        source = governing_plan_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _landed_reconciliation_indeterminate(f"governing plan {governing_plan_slug} could not be read")

    frontmatter = parse_frontmatter(source).get("frontmatter")
    status = frontmatter.get("status") if isinstance(frontmatter, dict) else None
    if status != _LANDED_PLAN_STATUS:
        return LandedReconciliationGate(
            applies=False, open_count=0, total_count=0, warn_text=None,
            summary_line=_LANDED_RECONCILIATION_NOT_APPLICABLE_SUMMARY, verdict="not-applicable",
        )

    checkbox_parsed = directives_session_hygiene.parse_consumed_handoff_acceptance_criteria(source)
    if checkbox_parsed is None:
        return _landed_reconciliation_no_criteria(
            f"governing plan {governing_plan_slug} is status: landed and carries no "
            "## Acceptance Criteria heading"
        )
    # Checkboxes are the HANDOFF spelling; plans overwhelmingly carry their
    # criteria as `| ACn | criterion | status |` table rows (226 vs 21 over
    # docs/plans/, measured 2026-08-26). Try both and prefer whichever grammar
    # actually has rows (Review: coordinator:code-reviewer Finding 4 — a stray
    # `- [ ]` task-list item elsewhere in the same section must not silently
    # shadow a real table): if both parses find rows, the larger `total` wins.
    table_parsed = directives_session_hygiene.parse_plan_acceptance_criteria_table(source)
    if checkbox_parsed["total"] == 0 and (table_parsed is None or table_parsed["total"] == 0):
        return _landed_reconciliation_no_criteria(
            f"governing plan {governing_plan_slug} is status: landed and its Acceptance "
            "Criteria heading carries neither checkboxes nor | ACn | table rows"
        )
    if table_parsed is not None and table_parsed["total"] > checkbox_parsed["total"]:
        parsed = table_parsed
    else:
        parsed = checkbox_parsed
    unreadable = parsed.get("unreadable", 0)
    if unreadable:
        return _landed_reconciliation_indeterminate(
            f"governing plan {governing_plan_slug} is status: landed but "
            f"{unreadable} of {parsed['total']} Acceptance Criteria rows could not be read "
            "(unrecognised status token or a row with no identifiable status column)",
            known_landed=True,
        )
    if parsed["open"] == 0:
        return LandedReconciliationGate(
            applies=False, open_count=0, total_count=parsed["total"], warn_text=None,
            summary_line=_LANDED_RECONCILIATION_NOT_APPLICABLE_SUMMARY, verdict="not-applicable",
        )

    warn_text = _LANDED_RECONCILIATION_WARN_TEMPLATE.format(
        plan_ref=governing_plan_slug, open=parsed["open"], total=parsed["total"],
    )
    summary_line = (
        f"Landed-plan reconciliation: {parsed['open']} of {parsed['total']} ACs unticked on "
        f"{governing_plan_slug} (status: landed) — WARN emitted"
    )
    return LandedReconciliationGate(
        applies=True, open_count=parsed["open"], total_count=parsed["total"], warn_text=warn_text,
        summary_line=summary_line, verdict="applicable",
    )


def _evaluate_consumed_handoff_completeness_element(root: Path, raw_path: str) -> dict[str, Any]:
    """AC3/AC3b/AC4/AC5 — evaluates ONE element of `gate.
    consumed_handoff_paths`: leg A (acceptance-criteria checkbox parse) and
    leg B (`_dispatch_has_live_children`'s write-time back-edge read, C9
    Ruling 4), independently. Leg B runs even when leg A's own read fails —
    it performs its own path resolution under the worktree root, so a
    leg-A read failure does not imply leg B cannot look.

    leg_a["verdict"] is one of:
        "open"           — leg A FIRES (blocking): for every kind except
                            `session-handoff`, C3 parsed the handoff's own
                            heading with at least one unticked `- [ ]`
                            box; for `session-handoff`, the `deliverable_id`
                            join resolved to exactly one plan whose own
                            `status:` is NOT in `_LEG_A_TERMINAL_PLAN_
                            STATUS` — the consumed predecessor's governing
                            plan is not closed (see
                            _evaluate_session_handoff_leg_a).
        "clean"          — every kind EXCEPT `session-handoff`: heading
                            present, every box ticked (does not block).
                            `session-handoff` never resolves this verdict.
        "not-applicable" — `kind: session-handoff` ONLY: this baton kind
                            does not carry acceptance criteria of its own,
                            and there is genuinely nothing to hold this
                            handoff to — no `deliverable_id` at all, an
                            unreadable/non-UTF-8 plan, or a joined plan
                            whose own `status:` is terminal
                            (`_LEG_A_TERMINAL_PLAN_STATUS`) AND carries no
                            `close_out_last_partial:` marker — a terminal
                            plan that STILL carries that marker resolves
                            `indeterminate` instead (C4, 2026-08-08): the
                            marker itself records that the last close-out
                            attempt found the plan not fully shipped, so
                            its `status:` cannot be trusted the way an
                            ordinary terminal plan's can — see
                            _evaluate_session_handoff_leg_a. A
                            `deliverable_id` resolving to NO plan, or to
                            MORE THAN ONE, does NOT land here (2026-08-08
                            correction) — see the `indeterminate` bullet
                            below. Never blocks.
        "indeterminate"  — for every kind EXCEPT `session-handoff`, one of
                            AC3b's three named leg-A holes: the handoff
                            could not be resolved/read at all, C3 found no
                            heading (`None`), or the heading was present
                            with zero checkboxes (`total == 0`) — a
                            heading with no checkboxes is not verifiable
                            completeness, so it does NOT count as a pass.
                            `session-handoff` ALSO resolves this verdict
                            when the `deliverable_id` join matches ZERO
                            plans, or MORE THAN ONE (2026-08-08 correction:
                            both previously collapsed into `not-applicable`
                            behind the identical "does not resolve to
                            exactly one" string, silently treating a real
                            ambiguity as nothing-to-look-at), or when the
                            join led to a plan whose `status:` is terminal
                            but which still carries an uncleared
                            `close_out_last_partial:` marker — the marker
                            records that its own status cannot be trusted
                            as self-attestation, so a terminal-looking
                            `status:` next to it must not read as verified
                            (see _evaluate_session_handoff_leg_a).
    leg_b["verdict"] is one of "live-child" (FIRES, AC4 — the candidate's
    continuation chain ends on a successor whose `deployment_state` is
    still in flight), "no-children" (does not block — no continuation was
    ever minted, or the chain from it has finished), or "indeterminate"
    (AC5's non-blocking `exit_code=2` mapping — `leg_b["error"]` always
    carries the producer's own `error` string in this case, never silently
    dropped, per AC3b). The verdict is decided at the link that supplied
    the evidence and carried here verbatim in `leg_b["detail"]`: a present
    `continued_into` alone decides nothing, since the field is written once
    at mint and never cleared (see `_dispatch_has_live_children`)."""
    resolved = _resolve_handoff_path_str(root, raw_path)
    text: Optional[str] = None
    if resolved is not None:
        try:
            text = resolved.read_text(encoding="utf-8")
        # UnicodeDecodeError is a
        # ValueError subclass, not an OSError; leg A must degrade to indeterminate for
        # a non-UTF-8 handoff too, never propagate out of brief() uncaught.
        except (OSError, UnicodeDecodeError):
            text = None

    if text is None:
        leg_a = {"verdict": "indeterminate", "detail": "handoff unreadable", "open": None, "total": None}
    else:
        frontmatter = parse_frontmatter(text).get("frontmatter")
        kind = frontmatter.get("kind") if isinstance(frontmatter, dict) else None
        if kind == "session-handoff":
            leg_a = _evaluate_session_handoff_leg_a(root, frontmatter)
        else:
            parsed = directives_session_hygiene.parse_consumed_handoff_acceptance_criteria(text)
            if parsed is None:
                leg_a = {
                    "verdict": "indeterminate",
                    "detail": "no ## Acceptance criteria heading",
                    "open": None,
                    "total": None,
                }
            elif parsed["total"] == 0:
                leg_a = {
                    "verdict": "indeterminate",
                    "detail": "## Acceptance criteria heading present, no checkboxes under it",
                    "open": 0,
                    "total": 0,
                }
            elif parsed["open"] > 0:
                leg_a = {
                    "verdict": "open",
                    "detail": f"{parsed['open']} of {parsed['total']} acceptance criteria unticked",
                    "open": parsed["open"],
                    "total": parsed["total"],
                }
            else:
                leg_a = {
                    "verdict": "clean",
                    "detail": f"all {parsed['total']} acceptance criteria ticked",
                    "open": 0,
                    "total": parsed["total"],
                }

    leg_b_result = _dispatch_has_live_children(root, raw_path)
    exit_code = leg_b_result.get("exit_code")
    # NAME THE EVIDENCE, NOT THE RETIRED PRODUCER, AND NOT A RELABEL. These detail
    # strings once read "has_live_children reports a live child" -- an op that was
    # KILLED (-32006) and is called from nowhere in this module -- and then, after
    # that repair, "candidate's own `continued_into` back-edge names a successor",
    # which was accurate about the field and silent on the question: whether the
    # successor is still live. Both misreads blocked real closes (coordinator-content-repo-em
    # 2026-08-31, example-game-repo-em 2026-09-01). The detail now comes from the link that
    # decided the verdict, composed where that link was read, so a relabel here
    # cannot outrun the evidence again.
    if exit_code == 0:
        leg_b = {"verdict": "live-child", "detail": leg_b_result.get("detail"), "exit_code": 0, "error": None}
    elif exit_code == 1:
        leg_b = {"verdict": "no-children", "detail": leg_b_result.get("detail"), "exit_code": 1, "error": None}
    else:
        error = leg_b_result.get("error") or "leg B back-edge read returned an unexpected shape"
        leg_b = {"verdict": "indeterminate", "detail": error, "exit_code": exit_code, "error": error}

    blocks = leg_a["verdict"] == "open" or leg_b["verdict"] == "live-child"
    return {"handoff": raw_path, "blocks": blocks, "leg_a": leg_a, "leg_b": leg_b}


class ConsumedHandoffCompletenessGate(NamedTuple):
    applies: bool
    blocks: bool
    #: Plain dicts (not nested NamedTuples) — see `_evaluate_consumed_
    #: handoff_completeness_element`'s own return shape. Kept as plain
    #: dicts so `gates.consumed_handoff_completeness.elements[i]["handoff"]`
    #: is a direct key read, matching every other `gates.*` evidence shape
    #: in this envelope, rather than a NamedTuple a caller would have to
    #: know to `._asdict()` a second time.
    elements: tuple[dict[str, Any], ...]
    summary_line: str


def compute_consumed_handoff_completeness_gate(
    root: Path, consumed_handoff_paths: tuple[str, ...]
) -> ConsumedHandoffCompletenessGate:
    """AC6 — evaluates EVERY element of the plural consumed-handoff set;
    one in-flight element blocks without suppressing evaluation of the
    others. `applies=False` (no elements at all) is the common case for a
    single-session run with nothing consumed."""
    if not consumed_handoff_paths:
        return ConsumedHandoffCompletenessGate(
            applies=False,
            blocks=False,
            elements=(),
            summary_line="Consumed-handoff completeness: not applicable — no consumed handoff resolved",
        )

    elements = tuple(
        _evaluate_consumed_handoff_completeness_element(root, raw_path) for raw_path in consumed_handoff_paths
    )
    blocking = [e for e in elements if e["blocks"]]
    indeterminate_notes = [
        f"{e['handoff']} (leg A): {e['leg_a']['detail']}" for e in elements if e["leg_a"]["verdict"] == "indeterminate"
    ] + [
        f"{e['handoff']} (leg B): {e['leg_b']['detail']}" for e in elements if e["leg_b"]["verdict"] == "indeterminate"
    ]

    if blocking:
        names = ", ".join(e["handoff"] for e in blocking)
        summary_line = f"Consumed-handoff completeness: BLOCKING on {names}"
    else:
        summary_line = "Consumed-handoff completeness: all consumed handoffs clear"
    if indeterminate_notes:
        # AC3b: silence must never represent "not checked" — every
        # indeterminate leg (including every leg-B exit_code=2's own
        # `error` string) is named here too, never dropped just because
        # the gate itself did not end up blocking.
        summary_line += " | indeterminate: " + "; ".join(indeterminate_notes)

    return ConsumedHandoffCompletenessGate(
        applies=True, blocks=bool(blocking), elements=elements, summary_line=summary_line
    )


#: The four STATIC directives this gate blocks, named once and shared by
#: every disposition that clears it. `__init__.py`'s assembly layer hangs the
#: matching `depends_on` edges off these same four ids (see the
#: `consumed_handoff_completeness_gate.blocks` branch in `build_directives`);
#: the two lists are the same fact stated at both ends and must not drift.
#: C1 (docs/plans/2026-09-11-the-memo-lifecycle-closes-its-own-handoffs.md)
#: adds a FIFTH, PER-RUN member — `d-ship-consumed-handoff:<basename>` — on
#: top of this fixed four; it is never folded into this tuple (the ship ids
#: are per-run, this constant is static) but every arm below that lists this
#: constant in `resolves` must UNION it with `extra_resolve_ids` too, or an
#: EM reaching the gate by that arm still cannot ship (see this function's
#: own `extra_resolve_ids` paragraph).
_CONSUMED_HANDOFF_COMPLETENESS_RESOLVES = (
    "d-claim-plan-execution-lock",
    "d-stamp-plan-implemented",
    "d-harvest-deferrals-1",
    "d-complete-entry",
)


def build_consumed_handoff_completeness_judgment_point(
    gate: ConsumedHandoffCompletenessGate,
    extra_resolve_ids: "Sequence[str]" = (),
) -> dict[str, Any]:
    """AC3/AC4 — blocks the remaining four attribution/tail directives when
    `gate.blocks` is True (`d-run-wsc-tail` and `d-reconcile-completion-
    commits` were two more members, removed with the rest of Step 3's
    commit-tail wiring and the killed `completion.reconcile_commits` CLI
    respectively — see `directives_commit_tail.py`'s and
    `directives_completion.py`'s module docstrings). Uses
    `_append_directive_dependency`/`build_untrusted_gate_judgment_point`
    the same way every other structural gate in this module does, but
    deliberately does NOT use a single-unclearable-disposition shape (the
    remedy for THIS gate is not "edit a file and re-run"). This gate needs
    the opposite — an EM able to
    affirmatively override a known in-flight state (DR-502,
    docs/wiki/ceremony-wsc-hardening.md:372: a J-node stays formally
    unresolved until an affirmative EM pick) — so `override-known-
    in-flight` names d-claim-plan-execution-lock, d-stamp-plan-implemented,
    d-harvest-deferrals-1, and d-complete-entry in `resolves`, and
    `stop-and-handoff` is the inert arm matching SKILL.md's own
    mutual-exclusion rule.

    `extra_resolve_ids` (C1, docs/plans/2026-09-11-the-memo-lifecycle-
    closes-its-own-handoffs.md): the caller's own per-run `d-ship-consumed-
    handoff:<basename>` ids — see `_CONSUMED_HANDOFF_COMPLETENESS_RESOLVES`'s
    own docstring for why they cannot live inside that static tuple. Unioned
    into `resolves` on EVERY arm below that already lists the static
    constant (both `verified-complete-proceed` and `override-known-in-
    flight`) — wiring only one arm would leave `d-ship-consumed-handoff:*`
    permanently blocked whenever an EM reaches the gate by the other,
    commonest, arm. `stop-and-handoff` names an empty `resolves` regardless
    (nothing is stamped on that arm, ship directive included). Defaults to
    `()`, reproducing this function's pre-C1 behaviour exactly for any
    caller that does not pass it.

    `verified-complete-proceed` (2026-08-31) is the third arm, and it exists
    because the other two named the wrong world for the commonest way this
    gate fires. Leg A's `session-handoff` arm blocks when the consumed
    predecessor's `deliverable_id`-joined plan is at a non-terminal
    `status:`, and `d-stamp-plan-implemented` — gated here — is the ONLY
    directive that writes a terminal plan status. On a continuation chain,
    where the predecessor's plan and this session's governing plan are the
    same file, the ceremony cannot reach its own stamper on a first pass, and
    `override-known-in-flight` was the sole arm that resolved anything. An EM
    closing a finished workstream therefore had to assert in-flight-ness —
    the honest answer and the working answer were different answers, which is
    how an override stops meaning anything. Reported by example-retrieval-repo-em
    (`cross-repo/archive/2026-08-14-example-retrieval-repo-em-wsc-plan-stamp-gate-is-
    circular.md`, option 1 of the three shapes offered there; their own
    same-day correction withdrew the worked example, so weight it as a design
    defect found by reading).

    OFFERED ONLY WHEN NO BLOCKING ELEMENT FIRES LEG B, and that condition is
    the whole reason this is not a blanket third arm. Leg A blocking is a
    record that was never written; leg B blocking is a live successor handoff
    that names this predecessor, and "verified complete" is simply false in
    front of one. Where both could be claimed the gate offers only the arm
    whose claim can be true, so the disposition an EM picks stays evidence of
    what they actually found.

    The other two shapes the memo offered were considered and not taken.
    Exempting `d-stamp-plan-implemented` from the gate (option 2) drops the
    leg-B protection with the leg-A one — a live successor is exactly when
    the terminal stamp must not fire, and one directive id cannot carry two
    block conditions here. An AC-reconciliation step (option 3) is the memo's
    own second-half finding — the ceremony asks an EM to clear a gate about
    acceptance criteria while giving them no step at which to reconcile them
    — and is a ceremony feature, not a disposition-set fix; `guidance` on
    this arm names that gap explicitly rather than implying the disposition
    closes it."""
    blocking = [e for e in gate.elements if e["blocks"]]
    lines = []
    for e in blocking:
        reasons = []
        if e["leg_a"]["verdict"] == "open":
            reasons.append(f"leg A: {e['leg_a']['detail']}")
        if e["leg_b"]["verdict"] == "live-child":
            reasons.append(f"leg B: {e['leg_b']['detail']}")
        lines.append(f"  - {e['handoff']}: {'; '.join(reasons)}")
    live_child_blocking = [e for e in blocking if e["leg_b"]["verdict"] == "live-child"]
    question = (
        "The following consumed handoff(s) are not verifiably complete — unticked acceptance "
        "criteria and/or a live successor handoff still names them as predecessor:\n"
        + "\n".join(lines)
        + "\nPer SKILL.md's mutual-exclusion rule ('/workstream-complete and /handoff are "
        "mutually exclusive. In-flight work → STOP and invoke /handoff instead'), the default "
        "is to stop. Proceed with /workstream-complete anyway, and on which claim?"
    )

    resolves_ids = list(_CONSUMED_HANDOFF_COMPLETENESS_RESOLVES) + list(extra_resolve_ids)
    dispositions = []
    if not live_child_blocking:
        dispositions.append(
            build_disposition(
                "verified-complete-proceed",
                resolves=list(resolves_ids),
                guidance=(
                    "The work IS finished; what the gate found is a record that was never "
                    "written — typically a governing plan left at a non-terminal `status:` "
                    "that `d-stamp-plan-implemented` is itself the remedy for. The reason(s) "
                    "computed above are the only gap the gate found: "
                    + "; ".join(line.strip().lstrip("- ") for line in lines)
                    + ". Pick this only if that computed reason is the sole outstanding gap; "
                    "the ceremony has no AC-reconciliation step and this disposition does not "
                    "verify anything beyond what is already listed above. Same directives as "
                    "`override-known-in-flight` — the difference is which claim the record "
                    "carries."
                ),
            )
        )
    dispositions.append(
        build_disposition(
            "override-known-in-flight",
            resolves=list(resolves_ids),
            guidance=(
                "The work is genuinely still in flight and you are proceeding anyway, "
                "knowing that. Correct whenever a live successor still names this "
                "predecessor — the only arm offered in that case."
            ),
        )
    )
    dispositions.append(
        build_disposition(
            "stop-and-handoff",
            resolves=[],
            guidance=(
                "The default. Stop here and invoke /handoff; nothing is stamped and nothing "
                "is closed."
            ),
        )
    )

    return build_untrusted_gate_judgment_point(
        id="jp-consumed-handoff-completeness",
        question=question,
        dispositions=dispositions,
        evidence="gates.consumed_handoff_completeness.elements",
        reason=(
            "A consumed handoff resolved on disk with unticked acceptance criteria and/or a "
            "live successor — keyed on 'a consumed handoff resolved on disk', never on "
            "disposition == PREDECESSOR_CONSUMED (state/lessons/2026-07-21-ship-a-chain-"
            "terminal-handoff-via-the-co-4dc2ff716f44.yaml)."
        ),
    )


# ---------------------------------------------------------------------------
# judgment_points[] — the 29 preserved residue points (C2f/`judgments.py`),
# gated here per each point's own plausible firing condition. `judgments.py`
# itself is unconditional-by-design (its own Negative-spec: "does NOT decide
# whether a given builder's judgment_point should appear... an assembly-time
# concern") — this function is that assembly-time gate.
# ---------------------------------------------------------------------------


def _build_preserved_judgment_points(
    gate: SessionShapeGate,
    decisions: dict[str, Any],
    repo_root: Path,
    governing_plan_present: bool,
    governing_plan_source: str,
) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    root_vs_consumed = _root_vs_consumed_governing_plan(repo_root, gate)
    if root_vs_consumed is not None:
        points.append(_judgments.build_governing_plan_root_vs_consumed_judgment_point(*root_vs_consumed))
    completion_applies = directives_completion.completion_archive_predicate(repo_root)
    review_relevant = bool(decisions.get("review")) or canonicalize(gate.disposition) == PREDECESSOR_CONSUMED
    memo_dispositions_present = bool(decisions.get("memo_dispositions"))
    predecessor_present = canonicalize(gate.disposition) == PREDECESSOR_CONSUMED and bool(gate.consumed_handoff)

    # Step 1 / 1.2 — always relevant (every close evaluates it), scope
    # classification only once a lesson is actually in hand.
    # C11 (AC15): a resolves id naming `d-add-lesson-<n>` is phantom while
    # the producer is unreachable -- `build_directives` skips emitting the
    # directive entirely in that case (see `_lesson_capture_reachable`),
    # so this resolver must agree rather than naming an id nothing built.
    points.append(
        _judgments.build_lesson_worth_capturing_judgment_point(
            directives_lessons_plan.lesson_capture_resolves_ids(decisions)
            if _lesson_capture_reachable()
            else []
        )
    )
    if decisions.get("lessons"):
        points.append(_judgments.build_lesson_scope_classification_judgment_point())

    # Step 2/2.4/2.4b — governing-plan reconcile trio.
    if governing_plan_present:
        points.append(_judgments.build_plan_doc_content_update_judgment_point())
        points.append(_judgments.build_plan_vs_reality_reconcile_judgment_point())
        points.append(_judgments.build_enablement_vs_opportunistic_deferral_judgment_point())
    if governing_plan_source == "none":
        points.append(_judgments.build_no_governing_plan_judgment_point())

    # Step 2.6/2.6.8/2.6b — completion-entry cluster (untrusted-gate: nature
    # classification reads another surface's already-authored prose).
    if completion_applies:
        points.append(_judgments.build_completion_nature_classification_judgment_point())
        points.append(_judgments.build_completion_entry_prose_judgment_point())

    # Step 2.6b/3 — commit-significance filter is relevant at every close.
    points.append(_judgments.build_commit_significance_filter_judgment_point())

    # Step 2.65 — memo lifecycle (both untrusted-gate: another session's
    # memo prose/activity).
    if memo_dispositions_present:
        points.append(
            _judgments.build_memo_resolution_attribution_judgment_point(
                directives_memo_lifecycle.memo_flip_resolves_ids(decisions.get("memo_dispositions") or []),
                directives_memo_lifecycle.compute_memo_resolution_attribution(repo_root, gate.sid),
            )
        )
        points.append(_judgments.build_do_now_memo_violation_check_judgment_point())

    # Step 2.66 — scratch self-clean disposition.
    if decisions.get("scratch_candidates"):
        points.append(_judgments.build_scratch_disposition_per_file_judgment_point())

    # Step 2.7/2.7b — predecessor distill-fate, chain-terminal only, and
    # only when the predecessor genuinely lacks a distill_fate: value to
    # reuse (state/handoffs/2026-08-10-a-commit-trailer-that-names-the-
    # session.md carrying `distill_fate: ephemeral` still tripped this
    # point before the gate below was added -- see this function's own
    # docstring precedent for untrusted-gate points reading another
    # surface's already-authored prose).
    if predecessor_present and _predecessor_lacks_distill_fate(repo_root, gate):
        points.append(_judgments.build_predecessor_distill_fate_judgment_point())

    # Step 2.8 — pinboard note content + orientation-doc row updates.
    if decisions.get("orientation_cache_exists"):
        points.append(_judgments.build_pinboard_note_content_judgment_point())
        points.append(_judgments.build_orientation_doc_row_updates_judgment_point())

    # Step 2.95 — cross-cutting question is asked at every close.
    points.append(_judgments.build_cross_cutting_check_judgment_point())

    # Step 2.96 — inline-waiver recognition, only when a completeness
    # checklist is actually in force against a consumed handoff.
    if predecessor_present:
        points.append(_judgments.build_inline_waiver_recognition_judgment_point())

    # Step 2.9/2.9b — the 8 review-side points, only when review is live.
    if review_relevant:
        # One id list shared by all three dispatching review points — each
        # names the SAME per-slice directives, so they must resolve the same
        # suffixed ids (`directives_review.review_partition_resolves_ids`).
        partition_resolves_ids = directives_review.review_partition_resolves_ids(
            decisions.get("review_partition") or {}
        )
        points.append(_judgments.build_review_partition_strategy_judgment_point(partition_resolves_ids))
        points.append(
            _judgments.build_reviewer_count_on_oracle_disagreement_judgment_point(partition_resolves_ids)
        )
        points.append(_judgments.build_shared_schema_touch_check_judgment_point())
        points.append(_judgments.build_governing_spec_identification_judgment_point())
        points.append(_judgments.build_finding_tradeoff_escalation_check_judgment_point())
        points.append(_judgments.build_shallow_row3_waive_check_judgment_point())
        points.append(_judgments.build_review_dispatch_vehicle_choice_judgment_point(partition_resolves_ids))
        points.append(_judgments.build_quota_retry_vs_escalate_judgment_point())

    # Step 3.0 — concurrent-peer / unattributable-file disposition, only
    # when the caller flags unattributable files at all.
    if decisions.get("unattributable_files"):
        points.append(_judgments.build_concurrent_peer_attribution_judgment_point())
        points.append(_judgments.build_unattributable_file_disposition_judgment_point())

    # Step 3/4 — commit-message-authoring REMOVED (ceremony.wsc_tail kill,
    # 2026-08-23): nothing reads decisions["subject"]/["prose"] any more.
    # session-work-summary is still relevant at every close.
    points.append(_judgments.build_session_work_summary_judgment_point())

    # Flag-severity classification, only when the caller has flags to
    # classify at all.
    if decisions.get("flags"):
        points.append(_judgments.build_flag_severity_classification_judgment_point())

    return points


# ---------------------------------------------------------------------------
# brief() — the single-shot decision-object computation
# ---------------------------------------------------------------------------


def _resolve_handoff_path_str(repo_root: Path, raw_path: str) -> Optional[Path]:
    """Resolves ONE consumed-handoff path string to a real on-disk file,
    following a concurrent boot sweep's archive of that same handoff when
    the live path no longer exists — this genuinely happens on this fleet
    (the handoff remains the correct provenance record even after
    `fleet.archive_handoffs` moves it under `archive/handoffs/YYYY-MM/`).
    Reuses the fleet-ops archival destination helper (`handoff_archive_
    dest`) rather than re-deriving the `YYYY-MM` placement convention here.
    Returns `None` if the handoff is absent from both the live and
    archived location, or if `raw_path` is falsy.

    Shared by `_resolve_consumed_handoff_path` (the pre-existing scalar
    caller) and C4's per-element completeness loop (`gate.
    consumed_handoff_paths`, plural) — same resolution rule for every
    element, not re-derived per call site."""
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    if candidate.is_file():
        return candidate
    archived = handoff_archive_dest(repo_root, candidate)
    if archived.is_file():
        return archived
    return None


def _predecessor_lacks_distill_fate(repo_root: Path, gate: SessionShapeGate) -> bool:
    """True when at least one element of the plural consumed-handoff set
    (`gate.consumed_handoff_paths`, falling back to the scalar `gate.
    consumed_handoff` if that tuple is somehow empty) genuinely lacks a
    usable `distill_fate:` value -- the gate for Step 2.7/2.7b's
    predecessor-distill-fate judgment point (`build_predecessor_distill_
    fate_judgment_point`), which must fire only when there is something to
    backfill. An unreadable handoff, absent/non-dict frontmatter, or an
    empty/whitespace `distill_fate:` value all count as LACKING -- failing
    open toward asking the question is correct here; failing closed would
    silently re-skip an author's declaration (the defect this predicate
    fixes). Never raises -- a read/parse error must not escape `brief()`."""
    raw_paths = gate.consumed_handoff_paths or (
        (gate.consumed_handoff,) if gate.consumed_handoff else ()
    )
    for raw_path in raw_paths:
        resolved = _resolve_handoff_path_str(repo_root, raw_path)
        if resolved is None:
            return True
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True
        try:
            frontmatter = parse_frontmatter(text).get("frontmatter")
        except Exception:
            return True
        if not isinstance(frontmatter, dict):
            return True
        value = frontmatter.get("distill_fate")
        if not isinstance(value, str) or not value.strip():
            return True
    return False


def _resolve_consumed_handoff_path(repo_root: Path, gate: SessionShapeGate) -> Optional[Path]:
    """Resolves `gate.consumed_handoff` (the scalar) to a real on-disk
    file — see `_resolve_handoff_path_str` for the resolution rule itself."""
    return _resolve_handoff_path_str(repo_root, gate.consumed_handoff)


def _read_consumed_handoff_text(repo_root: Path, gate: SessionShapeGate) -> Optional[str]:
    """Best-effort read of the consumed handoff's raw text for Step 2.96's
    completeness-checklist gate (`directives_session_hygiene.
    compute_completeness_checklist_gate`) and for Step 2's governing-plan
    resolution (`_governing_plan_field_from_consumed_handoff` below) —
    read-only, never raises; an unreadable/missing/archived-away handoff
    degrades to `None`, matching every other absent-input case in this
    module's convention. Each caller reads that `None` its own way: the
    completeness-checklist gate's `verdict` is `indeterminate` when the
    close is chain-terminal (it should have had input and did not), the
    governing-plan resolution keeps its own not-applicable branch."""
    candidate = _resolve_consumed_handoff_path(repo_root, gate)
    if candidate is None:
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    # Same
    # non-UTF-8-content gap as the plural-loop read site; this docstring's
    # own "never raises" contract already promised None here, so this was
    # not yet met either.
    except (OSError, UnicodeDecodeError):
        return None


def _newest_consumed_handoff_raw_path(gate: SessionShapeGate) -> str:
    """`gate.consumed_handoff_paths` is `primary_consumed_handoff_scan`'s
    sorted-oldest-first `matches` list (date-prefixed filenames); its LAST
    element is the chain HEAD (the newest consumed handoff), not its first
    (the chain root). The scalar `gate.consumed_handoff` keeps the
    unmigrated oldest-first convention for callers that have not moved to
    the plural field — do not use it here. Falls back to that scalar only
    when the plural tuple is empty (the same degrade
    `_predecessor_lacks_distill_fate` uses)."""
    paths = gate.consumed_handoff_paths
    if paths:
        return paths[-1]
    return gate.consumed_handoff


def _read_newest_consumed_handoff_text(repo_root: Path, gate: SessionShapeGate) -> Optional[str]:
    """The newest-handoff twin of `_read_consumed_handoff_text` — same
    read-only, never-raises contract, resolved against the chain HEAD (see
    `_newest_consumed_handoff_raw_path`) rather than the oldest-first
    scalar."""
    candidate = _resolve_handoff_path_str(repo_root, _newest_consumed_handoff_raw_path(gate))
    if candidate is None:
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _governing_plan_field_from_consumed_handoff(repo_root: Path, gate: SessionShapeGate) -> Optional[str]:
    """Step 2's disk-resolvable third precedence leg (see
    `directives_lessons_plan.resolve_governing_plan_with_source`): the
    consumed handoff's own `governing_plan:` frontmatter field — the exact
    field the pre-conversion 769-line hand-walked ceremony body had the EM
    read to locate "the" governing plan, and the one this computed
    assembler regressed on until this fix. Best-effort: an unparsed or
    frontmatter-less handoff yields `None`, matching `resolve_governing_
    plan_with_source`'s own "absent, don't guess" convention rather than
    raising. Reads the NEWEST consumed handoff (`_read_newest_consumed_
    handoff_text`), not the chain root the scalar `gate.consumed_handoff`
    names."""
    text = _read_newest_consumed_handoff_text(repo_root, gate)
    if not text:
        return None
    parsed = parse_frontmatter(text)
    fm = parsed.get("frontmatter") or {}
    return fm.get("governing_plan")


def _root_vs_consumed_governing_plan(
    repo_root: Path, gate: SessionShapeGate
) -> Optional[tuple[Optional[str], Optional[str]]]:
    """`(root_field, head_field)` when the chain root and chain head handoffs carry different
    `governing_plan:` values, else `None`. Reads at most the two already-named files."""
    paths = gate.consumed_handoff_paths
    if len(paths) < 2:
        return None

    def _field(raw: str) -> Optional[str]:
        resolved = _resolve_handoff_path_str(repo_root, raw)
        if resolved is None:
            return None
        try:
            fm = parse_frontmatter(resolved.read_text(encoding="utf-8")).get("frontmatter") or {}
        except (OSError, UnicodeDecodeError):
            return None
        value = fm.get("governing_plan")
        return str(value).strip() or None if value is not None else None

    root_field, head_field = _field(paths[0]), _field(paths[-1])
    if root_field == head_field:
        return None
    return root_field, head_field


def _deliverable_id_from_consumed_handoff(repo_root: Path, gate: SessionShapeGate) -> Optional[str]:
    """Feeds `resolve_governing_plan_with_source`'s deliverable-id join leg,
    which sits below the `governing_plan:` leg
    `_governing_plan_field_from_consumed_handoff` serves.

    That leg above is disk-resolvable in principle and empty in practice —
    no live handoff in the fleet carries a `governing_plan:` field, so the
    ceremony resolved no plan, stamped none implemented, and left every
    baton whose work had shipped advertising itself as in flight. The
    `deliverable_id` read here is the same fact by a key the corpus
    actually populates.

    NEGATIVE SPEC: this is a fallback beneath the EM-supplied and
    frontmatter legs, never a replacement for them — an explicit EM
    decision still wins. Best-effort by the same convention as its sibling:
    an unparsed or frontmatter-less handoff yields `None` rather than
    raising. Reads the NEWEST consumed handoff (`_read_newest_consumed_
    handoff_text`), not the chain root the scalar `gate.consumed_handoff`
    names."""
    text = _read_newest_consumed_handoff_text(repo_root, gate)
    if not text:
        return None
    parsed = parse_frontmatter(text)
    fm = parsed.get("frontmatter") or {}
    return fm.get("deliverable_id")


# Kept in sync BY HAND with the M2 "VERIFIED" re-entrant table in
# coordinator_core/workstream_complete/directives_session_hygiene.py's module
# docstring (C3, docs/plans/2026-08-08-wsc-judgment-directive-boundary.md) —
# update both together if a directive's re-entrancy verdict changes. Every
# other directive in the envelope is either M3 (hardcoded
# `already_satisfied: False`, re-fires on every pass) or an UNVERIFIED claim
# and must NOT be added here on convenience. `d-append-orientation-pinboard`
# is deliberately excluded despite having a real satisfaction check: no
# production call site threads `existing_pinboard_line` into
# `build_pinboard_directive` (see this module's own call site), so the check
# never runs and the directive still re-fires in practice.
_VERIFIED_REPLAY_SAFE_DIRECTIVE_IDS = frozenset(
    {
        "d-claim-plan-execution-lock",
        "d-complete-entry",
        "d-release-plan-claim",
    }
)

#: The deferral-harvest directive is emitted one-per-governing-plan with an
#: ordinal suffix (`build_deferral_harvest_directives` ->
#: `d-harvest-deferrals-1`, `-2`, ...), so it cannot be matched by the exact-id
#: set above. Matched on prefix instead; an exact-id entry silently never
#: matched, which under-reported the safe set rather than over-reporting it.
_VERIFIED_REPLAY_SAFE_ID_PREFIXES = ("d-harvest-deferrals-",)


def _is_verified_replay_safe(directive_id: Optional[str]) -> bool:
    """True when `directive_id` is a directive C3's audit verified as
    genuinely re-entrant at the CLI level, and so safe to replay.
    """
    if not directive_id:
        return False
    if directive_id in _VERIFIED_REPLAY_SAFE_DIRECTIVE_IDS:
        return True
    return directive_id.startswith(_VERIFIED_REPLAY_SAFE_ID_PREFIXES)


def _narration_and_next_move(
    gate: SessionShapeGate,
    directives: list[dict[str, Any]],
    judgment_points: list[dict[str, Any]],
    reported_judgment_points: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, str]:
    reported_judgment_points = reported_judgment_points or []
    narration = (
        f"Session {gate.sid} resolved disposition={gate.disposition!r} "
        f"({len(directives)} directive(s) computed, {len(judgment_points)} judgment point(s) open)."
    )
    if reported_judgment_points:
        # C2 (docs/plans/2026-08-15-judgment-points-that-gate-nothing-stop-
        # being-questions.md): a point `partition_reportable` classified as
        # `reported` (gates no directive present on this envelope) is
        # demoted out of `judgment_points[]` but must not go silent -- its
        # question and its recommendation's rationale (when it carries one)
        # are folded into narration instead, so the EM still sees the fact
        # without being asked to answer a question that cannot change
        # anything. No envelope key is added for this -- `narration` is
        # already free-form.
        reported_bits = []
        for point in reported_judgment_points:
            recommendation = point.get("recommendation") or {}
            rationale = recommendation.get("rationale")
            bit = f"{point.get('id')} ({point.get('question')})"
            if rationale:
                bit += f" -- {rationale}"
            reported_bits.append(bit)
        narration += (
            f" {len(reported_judgment_points)} point(s) gate nothing on this run and are reported, "
            f"not asked: {'; '.join(reported_bits)}."
        )
    if judgment_points:
        replay_safe_ids = sorted(
            d.get("id") for d in directives if _is_verified_replay_safe(d.get("id"))
        )
        if replay_safe_ids:
            replay_note = (
                f" Only {len(replay_safe_ids)} of this run's directives ({', '.join(replay_safe_ids)}) "
                "are verified safe to replay — the rest re-fire on every apply pass, including the "
                "ceremony's own commit step (see directives_session_hygiene.py's module docstring for "
                "the full verdict table); resolve what you can, run apply, and repeat, but a re-run "
                "is not free."
            )
        else:
            replay_note = (
                " None of this run's directives are verified safe to replay — they re-fire on every "
                "apply pass, including the ceremony's own commit step (see "
                "directives_session_hygiene.py's module docstring for the full verdict table); resolve "
                "what you can, run apply, and repeat, but a re-run is not free."
            )
        next_move = (
            "Resolve the open judgment point(s) below, then work the directives in dependency "
            "order. A judgment point you leave open only blocks the directives that depend on "
            "it, not the rest of the run — resolve a subset and re-run to pick up the rest."
        ) + replay_note
    elif directives:
        next_move = "Work the directives in dependency order to finalize this workstream."
    else:
        next_move = "Nothing to do — no directives were computed."
    return narration, next_move


# ---------------------------------------------------------------------------
# gates.review_scale's three disk-derivable row-4 brightline inputs (AC6/AC9,
# docs/plans/2026-08-08-the-engine-asks-for-facts-it-already-holds.md, C5).
# Follows `backlog_grind_assemble.readers_mise`'s shipped shape (that
# module's `_run_git_read_only`/`_measure_range`) rather than inventing a
# new one. This helper lives here, never in `directives_review.py`, which
# carries a no-subprocess negative-spec.
# ---------------------------------------------------------------------------

_REVIEW_SCALE_GIT_TIMEOUT = 15
_REVIEW_SCALE_NUMSTAT_ROW_RE = re.compile(r"^(-|\d+)\t(-|\d+)\t(.+)$")


def _run_git_read_only(
    args: list[str], cwd: Path, stdin_text: Optional[str] = None
) -> Optional[str]:
    """Run a READ-ONLY `git` command under `cwd`, returning stdout, or
    `None` on any failure (non-zero rc, missing binary, timeout) — never a
    substitute default for a range this helper could not measure. Mirrors
    `backlog_grind_assemble.readers_mise._run_git_read_only` verbatim in
    shape; not imported cross-package since that one is private to its own
    module.

    `stdin_text` feeds a stdin-batched primitive (`cat-file --batch-check`,
    `check-ignore --stdin`) — the one shape that lets a caller ask about N
    items in one process without an argv the Windows ~32K `CreateProcess`
    ceiling refuses."""
    try:
        proc = subprocess.run(
            # `--no-optional-locks`: read-only by this helper's own contract,
            # so nothing here has cause to take the index lock or rewrite a
            # 4.9MB / 35k-entry index on a tree ~50 sessions write
            # concurrently. Same shape `archive_stamp.py` already uses.
            ["git", "--no-optional-locks", *args],
            cwd=str(cwd),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=_REVIEW_SCALE_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def _newest_owned_sha(history: "Optional[_session_history.SessionHistory]") -> Optional[str]:
    """Newest non-merge commit this session authored, from its history window; None when it has
    none or the history is unresolved.

    TRAP: never HEAD. On a shared branch HEAD is routinely a peer's commit, and a ship stamp
    naming it attributes the deliverable to work this session never did. None lets
    `ship-handoff` derive the sha from the baton's own scope instead.

    TRAP: a `fleet: ` commit (an engine archive sweep) can carry this session's trailer yet is
    never the deliverable; it is skipped.
    """
    if history is None or not history.resolved:
        return None
    shas = [
        c.sha for c in history.own if not c.is_merge and not c.subject.startswith("fleet: ")
    ]
    return shas[-1] if shas else None


#: C5 (docs/plans/2026-08-26-the-gate-paths-six-spawns-collapse-to-four.md
#: § C5): a `git log --raw` row's change-type letter — the same shape
#: `coordinator_core.ops.session_commits.resolve_session_commits` already
#: parses out of its own combined `--raw`+`--numstat` walk (see that
#: module's own `pending_statuses` handling). Reproduced here, not imported,
#: since that module's parser is coupled to its own header-sentinel/field-sep
#: framing and this site's input is a per-sha numstat/raw TEXT BLOCK, not a
#: raw `git log` stdout stream.
_RAW_STATUS_ROW_RE = re.compile(r"^:(?:\S+\s+){4}(\S+)")


def _added_paths_from_numstat_blocks(blocks: "dict[str, str]") -> "Optional[frozenset[str]]":
    """C5 (docs/plans/2026-08-26-the-gate-paths-six-spawns-collapse-to-four.md
    § C5, Defect 2): derives `classify_session_authored_files`'s optional
    `known_added_paths` argument from `own_numstat_blocks` — the SAME
    trailer-attributed `{sha: <git show text>}` map `resolve_known_concurrent_
    paths`'s `own_session_numstat_out` already populates at zero extra spawn
    cost (see that function's own docstring) — rather than paying
    `_session_created_paths`'s dedicated `git log --diff-filter=A --since=
    <start> --name-only` spawn. Trailer attribution is also strictly SAFER
    than that spawn's `--since` time window (see this module's own
    `session_history` docstring on why a window sweeps every peer
    committing in the same interval) — this is a like-for-like or better
    replacement, never a weaker one, whenever it can actually answer the
    question.

    Returns `None` — meaning "unavailable, caller must fall back to
    `_session_created_paths`'s own spawn" — for an empty `blocks` (the
    `own_session_numstat_out` producer never ran, or ran and found this
    session owns no commits in the window) OR when NO row in `blocks`
    carries a `git log --raw` change-type marker at all. The latter is the
    CURRENT state of every producer on disk today: `directives_commit_tail.
    chunked_show_numstat_blocks` composes `git show --numstat` alone, no
    `--raw` — so this function degrades to `None` on every call until a
    follow-up chunk teaches that producer to compose `--raw` alongside
    `--numstat` in the same invocation (`ops.session_commits.
    resolve_session_commits` already does exactly this — see its own
    docstring paragraph on the two output formats of one walk — this is
    prior art, not a new technique). This function does NOT invent an
    add/modify distinction from `--numstat` counts alone (a modified file
    with zero deletions is indistinguishable from an added one in that
    shape); returning an under-populated set instead of `None` here would
    silently under-detect session-created scratch files.

    Positional pairing (mirrors `resolve_session_commits`'s own contract):
    within one sha's block, `--raw` rows precede the `--numstat` rows for the
    SAME per-file diff, in the same order — so the Nth raw row's status
    letter belongs to the Nth numstat row, never matched by path text (which
    would mispair a rename's differing old/new spellings).
    """
    if not blocks:
        return None
    added: "set[str]" = set()
    raw_seen = False
    for text in blocks.values():
        pending_statuses: "list[str]" = []
        for line in text.splitlines():
            if line.startswith(":"):
                match = _RAW_STATUS_ROW_RE.match(line)
                if match and match.group(1):
                    pending_statuses.append(match.group(1)[0])
                    raw_seen = True
                continue
            numstat_match = _REVIEW_SCALE_NUMSTAT_ROW_RE.match(line)
            if not numstat_match:
                continue
            _added_col, _deleted_col, path = numstat_match.groups()
            status = pending_statuses.pop(0) if pending_statuses else None
            if status == "A":
                added.add(_resolve_numstat_row_path(path))
    if not raw_seen:
        return None
    return frozenset(added)


# `_resolve_numstat_row_path` (and its two rename regexes) now live in
# `coordinator_core.coverage` — see the top-of-file import block, which
# pulls them in alongside `_is_planning_artifact_path`.


def _reviewable_row(path: str) -> bool:
    """True iff `path` is something a reviewer of this close has to read.

    THE single definition of "reviewable" behind every row-4 brightline
    input this module measures — `code_loc` and `surface_count` both, from
    the same numstat text. Keeping it one function is the point: the
    2026-08-20 defect (a `code_loc` that counted prose while the sibling
    oracle excluded it) and the 2026-08-29 one (a `surface_count` that
    counted ceremony bookkeeping while `code_loc` excluded it) were the
    same mistake twice, both reachable only because each arm carried its
    own inline copy of the predicate pair.

    Composed of the three predicates `review_brightline_gate._accumulate_
    rows` applies to the gate's own mandate arms, in the same order and
    with the same meanings — the two oracles agree by construction rather
    than by review. `gross_loc` is deliberately not a caller: its contract
    is the raw, unfiltered sum.
    """
    return not (
        _is_noise_path(path)
        or _is_prose_bearing_path(path)
        or _is_ceremony_exhaust_path(path)
    )


def _accumulate_numstat(text: str, surfaces: set[str]) -> int:
    """Sums added+deleted over `git --numstat` rows, folding each row's path
    into `surfaces`. Binary rows (`-`/`-`) contribute 0 LOC but still count
    as a touched surface.

    Naming trap (review finding, 2026-08-11): the `gross_loc` this feeds is
    the RAW, unfiltered sum — `_is_noise_path` is not applied here;
    `code_loc` (`_accumulate_code_loc_numstat`) is this module's
    noise-excluded sibling. `backlog_grind_assemble/readers_mise.py`'s own
    `gross_loc` means the OPPOSITE — already noise-excluded — so the same
    name carries two different contracts across these two modules.

    The `surfaces` OUT-PARAM is not on that raw side. It feeds only
    `surface_count`, which `decide_review_scale` reads as row 4's third
    brightline arm alongside `code_loc` — so it is filtered by the SAME
    `_reviewable_row` predicate `_accumulate_code_loc_numstat` applies to
    the very same numstat text. Before this, one
    function derived two row-4 arms from one `git show` under two
    disagreeing definitions of "reviewable": a close whose only markdown
    and YAML was ceremony bookkeeping still contributed a `doctrine` and a
    `config` surface, and four such buckets force `partition_mandatory`
    off rows a reviewer has nothing to read in. That is the same defect
    the 2026-08-20 memo (`cross-repo/archive/2026-08-20-example-retrieval-repo-em-
    review-gate-doc-only-em-discretion.md`, PM-endorsed) named for
    `code_loc` — a counter feeding the mandate must not measure prose the
    sibling oracle deliberately excludes — applied to the arm that ruling
    left behind. `gross_loc` is untouched and stays the raw sum.

    NEGATIVE-SPEC: never filter the LOC accumulation here. `gross_loc`'s
    contract is the unfiltered total, and `code_loc` is the filtered
    sibling that already exists; a second filtered LOC counter under this
    name is what the naming trap above warns about."""
    gross = 0
    for line in text.splitlines():
        match = _REVIEW_SCALE_NUMSTAT_ROW_RE.match(line)
        if not match:
            continue
        added, deleted, path = match.groups()
        if added != "-":
            gross += int(added)
        if deleted != "-":
            gross += int(deleted)
        resolved_path = _resolve_numstat_row_path(path)
        if not _reviewable_row(resolved_path):
            continue
        surfaces.add(classify_surface(resolved_path))
    return gross


def _accumulate_code_loc_numstat(text: str) -> int:
    """Sums added+deleted over `git --numstat` rows, EXCLUDING noise paths
    (`_is_noise_path`) — the `code_loc` counterpart to `_accumulate_numstat`,
    which sums every row unconditionally into `gross_loc`. C5 (2026-08-11):
    reuses the SAME predicate C1 wired into `review_brightline_gate.
    _session_scoped`/`_compute_session_oracle_single` rather than a second
    definition of "code LOC" — a fully-noise row contributes 0 to `code_loc`
    while still counting toward `gross_loc` via `_accumulate_numstat`,
    matching this module's existing "gross_loc stays an accepted parameter,
    code_loc is the reviewable measure" split (see `decide_review_scale`'s
    own docstring).

    Review finding P2 (2026-08-11): a non-noise row also gets the same
    planning-artifact de-weight `_compute_chain_oracle` already applies to
    `chain_loc` (`_PLANNING_LOC_WEIGHT`) — a plan/research/problem-framing
    document is real review obligation, not noise, but is not the same
    review cost per line as code. Reuses the shared predicate and constant
    rather than defining a second weighting.

    2026-08-20 (cross-repo/inbox/2026-08-20-example-retrieval-repo-em-review-gate-doc-
    only-em-discretion.md): prose-bearing rows (`_is_prose_bearing_path` —
    markdown and YAML) are EXCLUDED outright, not de-weighted. This is the
    predicate `review_brightline_gate`'s own mandate arms already apply, and
    its absence here was the reported defect: the same closing session had
    `review-brightline-gate` print `loc=0` (prose filtered) while
    `gates.review_scale` reported `code_loc=2599` (prose counted) and
    mandated a partition off it. A counter named `code_loc` must not measure
    prose while the sibling oracle named the same fact deliberately excludes
    it — the two numbers disagreeing in one brief is the bug, and the fix is
    to make this one mean what it is called. Prose still reaches `gross_loc`
    unfiltered, and the doc-fragile gate (`compute_doc_fragile_gate`) is a
    separate arm that this exclusion does not touch.

    `_is_prose_bearing_path` is extension-only (its own docstring documents
    this as a deliberate JUDGMENT CALL, 2026-08-12 dispatch brief) — an
    executable `.yaml`/`.yml` under a code directory (CI workflow, a
    fixture a test loads at runtime) is excluded the same as narrative
    prose. That was already true of the predicate's other call site; this
    is the first call site where the effect can resolve `code_loc` to a
    genuine zero, which (see the 2026-08-20 note above `_decide_review_
    scale_core`'s `code_loc_resolved_zero`) also suppresses the row-4
    commit/surface brightline arms. Narrowing the predicate is out of this
    function's scope — it is shared with `review_brightline_gate`."""
    total = 0
    for line in text.splitlines():
        match = _REVIEW_SCALE_NUMSTAT_ROW_RE.match(line)
        if not match:
            continue
        added, deleted, path = match.groups()
        resolved_path = _resolve_numstat_row_path(path)
        if not _reviewable_row(resolved_path):
            continue
        row_loc = (int(added) if added != "-" else 0) + (int(deleted) if deleted != "-" else 0)
        if _is_planning_artifact_path(resolved_path):
            row_loc = int(row_loc * _PLANNING_LOC_WEIGHT)
        total += row_loc
    return total


def _split_tracked(root: Path, paths: list[str]) -> Optional[tuple[list[str], list[str]]]:
    """Partitions `paths` into (tracked, untracked). `git diff` is blind to
    untracked files, so an unpartitioned diff silently scores a session whose
    whole output is new files — the common shape for `state/` artifacts — at
    zero LOC.

    `None` on a `git ls-files` failure — never `(list(paths), [])`, which
    would route every path (tracked and untracked alike) into the
    `git diff --numstat HEAD` leg. That leg is blind to untracked files, so a
    failed listing under that fallback silently scored the untracked share of
    `paths` at zero LOC while this function still returned a real
    `(list, list)` pair, exactly the too-low-triple-standing-in-for-a-failure
    shape `review_scale_inputs.measure_review_scale_inputs` forbids. The caller must
    treat `None` here the same as any other measurement failure."""
    if not paths:
        return [], []
    # Reads `.git/index` in process instead of spawning `git ls-files`. The
    # question asked here is exactly the one an index entry answers -- "is
    # this path tracked" -- and `git_state.read_index` is the same parser
    # `ops/ceremony/git_native.py` and `commit_gates.py` already answer it
    # with on the commit path. This module is the last one on the close path
    # still spawning for it.
    #
    # Behaviour preserved, including the two shapes that are easy to get
    # wrong. A DIRECTORY pathspec: `git ls-files -- <dir>` lists the files
    # BENEATH it, never `<dir>` itself, so the directory lands in
    # `untracked` under the spawn -- an exact-match index lookup puts it
    # there too. And FAILURE: `read_index` raises `IndexParseError` rather
    # than ever returning a partial or empty snapshot (its own negative
    # spec), which is what lets this keep returning `None` on failure rather
    # than the `(list(paths), [])` this docstring forbids.
    # Function-local: this module sits on `ops/ipc`'s cold-start path and
    # `git_state` is not otherwise imported here (see `git/run.py`'s IMPORT
    # COST section, and `git_index.py`'s own precedent for the same move).
    from coordinator_core.git.git_state import IndexParseError, read_index

    try:
        known = read_index(root)  # an IndexSnapshot IS a `{path: IndexEntry}` dict
    except (IndexParseError, OSError):
        return None
    tracked = [p for p in paths if p.replace("\\", "/") in known]
    untracked = [p for p in paths if p.replace("\\", "/") not in known]
    return tracked, untracked


def _count_lines(path: Path) -> Optional[int]:
    """Line count of an untracked file, as its added-LOC contribution.
    `None` when unreadable (a path staged for deletion, a race with a peer's
    write) — the caller must treat this the same as any other measurement
    failure, not skip the file and score it zero."""
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


# Files an untracked-directory walk may enumerate before the measurement stops
# counting exactly and starts reporting a floor. Deliberately high: the only
# untracked directories that can reach here are ones `git status` reports, so
# gitignored trees (node_modules/, .venv/, build output) are already excluded
# upstream and a real work-product directory does not approach this.
_UNTRACKED_WALK_BUDGET = 5000


def _expand_untracked(
    root: Path, rel_path: str, budget: Optional[list[int]] = None
) -> Optional[list[str]]:
    """The untracked FILES a single untracked path contributes, relative to
    `root`. `[rel_path]` for an ordinary file; for a DIRECTORY, every file
    beneath it, because `git status --porcelain` collapses a wholly-untracked
    directory to one trailing-slash entry and the callers that feed this
    measurement pass those entries straight through. `None` when the walk
    itself fails, which the caller must propagate like any other measurement
    failure — `OSError` covers the reachable modes (permission denied on a
    subdirectory mid-walk, and the TOCTOU where the path is removed between
    the `is_dir()` test and the walk).

    Symlinked subdirectories are NOT followed (`os.walk(followlinks=False)`,
    stated rather than inherited: `Path.rglob`'s symlink behaviour is
    CPython-version-sensitive, and this function exists to survive unusual
    working-tree shapes). A symlink loop therefore terminates instead of
    walking forever.

    ``budget`` is a single-element mutable counter shared across one
    measurement's whole untracked list, so several large sibling directories
    compound against ONE bound rather than each getting a fresh one. When it
    is exhausted the walk stops early and returns what it found; the caller
    detects the shortfall off the counter and fails toward MORE review (see
    `review_scale_inputs.measure_review_scale_inputs`).

    Negative-spec: a directory must never reach `_count_lines`. Opening one
    raises `OSError` (`IsADirectoryError` on POSIX, `PermissionError` on
    Windows), which that helper converts to `None` — collapsing the WHOLE
    four-tuple to unresolved, so one peer's untracked scratch directory in the
    dirty set silently erases this session's own brightline and pushes the
    verdict toward reviewing LESS. That is the precise failure direction
    `review_scale_inputs.measure_review_scale_inputs`'s own negative-spec forbids.
    Observed live 2026-08-19 on a strang-03 close, against a peer's
    `state/dispatch-briefs/<brief>/`."""
    target = root / rel_path
    try:
        if not target.is_dir():
            return [rel_path]
        members: list[str] = []
        for dirpath, _dirnames, filenames in os.walk(target, followlinks=False):
            for filename in sorted(filenames):
                if budget is not None and budget[0] <= 0:
                    return members
                members.append((Path(dirpath) / filename).relative_to(root).as_posix())
                if budget is not None:
                    budget[0] -= 1
        members.sort()
    except OSError:
        return None
    return members


#: The id `directives_review.build_review_brightline_gate_directive` stamps on
#: the brightline directive, whose argv carries the range the attribution
#: census below must share with it.
_REVIEW_BRIGHTLINE_DIRECTIVE_ID = "d-run-review-brightline-gate"


def _census_window(
    directives: list[dict[str, Any]], history: "_session_history.SessionHistory"
) -> tuple[str, frozenset[str]]:
    """`(range, shas)` the attribution census covers: the `review-brightline-gate` directive's
    trailing `<floor>..<tip>` argv element when one was resolved, else the session's whole window.

    The floor of a resolved element is a window commit (or the window's own floor), so the shas are
    the window commits after it. A floor outside the window cannot be placed, so the whole window is
    covered: wider, the direction that withholds a permissive verdict.
    """
    whole = f"{history.floor}..{history.head}"
    every = frozenset(c.sha for c in history.window)
    for directive in directives:
        if directive.get("id") != _REVIEW_BRIGHTLINE_DIRECTIVE_ID:
            continue
        args = directive.get("args") or []
        if len(args) != 3:
            break
        floor_sha = str(args[2]).split("..", 1)[0]
        shas = [c.sha for c in history.window]
        if floor_sha in shas:
            return str(args[2]), frozenset(shas[shas.index(floor_sha) + 1 :])
        break
    return whole, every


def _coded_chunk_refs(governing_plan) -> "tuple[list[tuple[str, str]], str]":
    """`([(chunk_id, disposition_ref)], plan_deliverable_id)` for the governing plan's `coded` rows.

    The plan's `## Tasks` spine is the authority the `Session-Id` trailer is not: a chunk committed by
    a dispatched commit agent lands with no trailer, and a `coded` row's `disposition_ref` is this
    session's recorded statement that the sha delivered the chunk. `review_scale_inputs` matches the
    refs against the session window. Disk reads only; `([], "")` when the plan is absent or its spine
    cannot be located.
    """
    if governing_plan is None:
        return [], ""
    try:
        source = Path(governing_plan.path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, AttributeError, TypeError):
        return [], ""
    result = load_rows(source)
    if result.status is not LocateStatus.LOCATED:
        return [], ""
    coded: list[tuple[str, str]] = []
    for row in result.rows:
        if str(row.get("disposition") or "").strip() != "coded":
            continue
        ref = str(row.get("disposition_ref") or "").strip()
        chunk_id = str(row.get("id") or "").strip()
        if ref and chunk_id:
            coded.append((chunk_id, ref))
    if not coded:
        return [], ""
    from coordinator_core.ops.dispatch_emit.commit_request import plan_deliverable_id

    return coded, plan_deliverable_id(source) or ""


# ---------------------------------------------------------------------------
# The mid-chain review-brightline-gate range floor (2026-08-08,
# docs/plans/2026-08-08-the-second-close-re-measures-the-first-c.md) — the
# production caller-side supply for `directives_review.
# build_review_brightline_gate_directive`'s four dormant kwargs (landed
# 2026-08-08 as a builder-side capability with no caller; this is that
# caller). Lives here, not in `directives_review.py`, for the same reason
# `_run_git_read_only` does: that module carries a no-subprocess,
# no-trail-record-fetch negative-spec.
# ---------------------------------------------------------------------------


def _session_own_range_from_disk(root: Optional[Path], sid: Optional[str]) -> Optional[str]:
    """This session's own commit range, resolved with ZERO added subprocesses.

    The close ceremony's ordinary single-close path never resolves
    `floor_kwargs` (no prior review-trail record), so the review-brightline
    gate directive's argv carries no range for the close coverage advisory to
    reuse. Without this, the advisory takes its silent leg on exactly the
    path it was funded for -- the author closing a first session, who is the
    one most likely to hold uncredited commits.

    Both endpoints come from disk, never from git:

    - The floor is `<session hub>/<sid>/head_at_start`, written
      at session start, a concrete 40-hex sha.
    - The tip is the literal token `HEAD`, which `git log <sha>..HEAD`
      resolves itself; a concrete sha would buy a `rev-parse` this range
      does not need.

    Returns `None` -- and the advisory then stays silent, per D2 -- on any
    missing/unreadable file or malformed sha. Never raises, never spawns."""
    if root is None or not sid:
        return None
    try:
        floor = (session_dir_for(root / ".git", sid) / "head_at_start").read_text(
            encoding="utf-8"
        ).strip()
    except (OSError, ValueError):
        return None
    if not _is_concrete_sha_str(floor):
        return None
    return f"{floor}..HEAD"


def _is_concrete_sha_str(value: str) -> bool:
    """40 hex digits, nothing else -- the same strictness
    `directives_review._is_concrete_sha` applies, kept local so this module
    stays `directives_review`-independent on the read path."""
    if len(value) != 40:
        return False
    return all(c in "0123456789abcdefABCDEF" for c in value)


def _list_review_trail_paths_for_root(root: Path, sid_short: str = "") -> list[str]:
    """`list_review_trail_records.list_paths()`-equivalent, but honouring
    THIS caller's explicit `root` instead of that function's own cwd-or-
    `COORDINATOR_ROOT` resolution.

    The prior call site
    (`list_review_trail_records.list_paths(date_prefix="")`) has no
    `root`/`repo_root` parameter at all; it resolves the state root purely
    from process cwd (git-root-of-cwd) or the `COORDINATOR_ROOT` env var, so
    a `brief(repo_root=...)` call against a root that differs from cwd read
    (or failed to find) the WRONG tree's `state/review-trail/` — silently,
    since every existing test monkeypatches `list_paths` itself rather than
    exercising this path.

    Review-trail floor scale fix (C11, docs/plans/2026-08-21-rebuild-the-
    three-ceremony-assemblers.md): no longer reuses `list_review_trail_
    records._collect` (a full `*.json` directory walk with no name filter).
    `coordinator_core.ops.review_trail_write` names every record
    `{TIMESTAMP}-{SESSION_ID[:8]}.json` (verified on disk) — this function
    now takes an OPTIONAL `sid_short` (the caller's own `sid[:8]`) and, when
    non-empty, pre-filters candidate filenames via `os.scandir` BEFORE any
    file is opened: only an entry whose name contains `-{sid_short}` is
    returned. `os.scandir` reads directory-entry metadata only (no `open()`
    call per candidate), so this closes the "4,337 files, ~420-430ms"
    corpus-scan cost this function's caller (`_resolve_review_brightline_
    floor_kwargs`) used to pay on every mid-chain preview — the scan cost
    now scales with THIS session's own candidate count, not the whole
    corpus. `sid_short=""` (the empty default) preserves the prior
    unfiltered behaviour for any other caller.

    This is a NAME pre-filter only, never a substitute for the exact
    `session_id`-field check the caller performs after loading each
    candidate — an 8-char short-id collision between two different full
    session ids is possible in principle, and the caller's own post-load
    `record.get("session_id") == sid` check is the sole authority on
    inclusion; this function only narrows what gets opened.

    Reuses that module's own directory computation (only the two
    directory paths are computed here, and only for the direct-root case
    this caller always has (an explicit `root: Path`, never an env-override
    or meta-repo cwd): `_resolve_state_root()`'s own doc says a sibling-repo
    cwd resolves `state_root` as `<git-root>/state` directly (no meta-repo
    detection needed once the root is already known), so `state_root =
    root/"state"` and — mirroring that function's own basename-in("state")
    branch, which is always true here — `archive_dir =
    root/"archive"/"review-trail"`. This does NOT fork the UNION logic
    (which two directories get combined); it only supplies the one caller-
    known input (`root`) that function has no parameter for.

    cross-reference, not just prose: mirrors
    `list_review_trail_records.list_paths()`'s `live_dir`/`archive_dir`
    computation at `coordinator_core/ops/list_review_trail_records.py:275-280`
    verbatim (same two directories, no re-implemented union logic).
    """
    live_dir = root / "state" / "review-trail"
    archive_dir = root / "archive" / "review-trail"
    needle = f"-{sid_short}" if sid_short else ""
    entries: list[tuple[str, str]] = []
    for directory in (live_dir, archive_dir):
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".json"):
                        continue
                    if needle and needle not in name:
                        continue
                    try:
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    entries.append((name, entry.path))
        except OSError:
            # Mirrors `list_paths`'s own `ReviewTrailListError` degradation
            # on a directory-scan failure (including a directory that does
            # not exist yet) — the caller here treats an empty list exactly
            # like "no own records", falling through to `None`.
            continue
    entries.sort(key=lambda pair: pair[0])
    return [str(Path(fullpath)) for _basename, fullpath in entries]


#: Shortest abbreviated sha a trail record's tip is matched by; shorter is ambiguous.
_MIN_CHAIN_TIP_LEN = 7


def _resolve_review_brightline_floor_kwargs(
    root: Path, sid: str, history: "Optional[_session_history.SessionHistory]"
) -> Optional[dict[str, Any]]:
    """Builder-supply for `directives_review.build_review_brightline_gate_
    directive`'s four dormant kwargs: this session's own prior review-trail
    record(s), if any, floor the mid-chain brightline gate's range at the
    last-reviewed sha instead of the whole session (the defect this plan
    fixes — a session that closes twice had its second close scored over
    both).

    The session floor is `history.floor` (its `head_at_start`), the tip is `history.head`, and a
    trail record's tip is on the chain when it is a commit of the history window: no spawn.

    Returns `None` on the ordinary single-close path (AC2 — MUST stay
    byte-identical; this is nearly every close) and on ANY resolution
    failure — no history, an unresolved or empty window, an unreadable
    trail-record store — never a guessed floor.
    The caller falls back to today's plain `session_id`-only call in every
    `None` case. Zero own trail records is itself the byte-identical AC2
    path, not a failure — both reach `None` the same way, deliberately: a
    caller does not need to distinguish "nothing to floor with" from "could
    not resolve a floor," both mean "call the builder as before."

    Record selection: trail records whose own `session_id` field equals
    `sid` (exact string match — `sid` is the same value `gate.sid` resolves
    elsewhere in this module, and every on-disk record under
    `state/review-trail/` carries that same value verbatim in its own
    `session_id` field, verified against real records). A peer session's
    record is never included: including one would floor (or fail to floor)
    this session's range using a peer's own reviewed span, which could
    widen the emitted range over commits this session never touched —
    forbidden by the plan's Anti-scope.

    (C11,
    docs/plans/2026-08-21-rebuild-the-three-ceremony-assemblers.md): this
    helper used to `json.load` every `*.json` under `state/review-trail/`
    and `archive/review-trail/` unconditionally (2,778 files at ~0.07s when
    first measured; 4,337 files at ~420-430ms by 2026-08-21 — a 6x cost rise
    for 56% corpus growth, unexplained but no longer relevant once the scan
    is filtered) on every mid-chain close where a session start
    resolved, filtering by `session_id` only AFTER the load. Now filters at
    the `os.scandir` name level FIRST, via `_list_review_trail_paths_for_
    root(root, sid_short=sid[:8])` — `coordinator_core.ops.review_trail_
    write` names every record `{TIMESTAMP}-{SESSION_ID[:8]}.json` (verified
    on disk), so a plain substring match on the directory-entry NAME, before
    any file is opened, narrows the candidate set to this session's own
    records with no new producer/index.

    "Zero backfill gap" was this note's original claim and it is off by one.
    Audited 2026-08-27 over the live corpus (`state/review-trail/` plus
    `archive/review-trail/`): 4710 of 4711 records carrying a `session_id`
    also carry its first 8 chars in the FILENAME. The single exception,
    `2026-08-01T175000Z-mise-close-origin-stub.json`, was hand-written and is
    invisible to this filter. That drop is fail-safe in the only direction
    that matters — a record the filter cannot see contributes no floor, so the
    emitted range stays WIDER and more code gets reviewed, never less. Kept as
    a measured one-record gap rather than a claimed zero, and not worth a
    producer change.

    The exact
    `session_id`-field check below is KEPT, unchanged, as the 8-char-
    collision guard: the name filter only decides what gets opened, never
    what gets included.

    Field-shape adapter: `resolve_mid_chain_review_scope` reads a record's
    floor via the `sha_range_head`/`head` keys — a shape NO record on this
    fleet's disk actually carries. Every real record instead carries
    `sha_range` (format `"<start>..<tip>"`, occasionally `"<start>^..
    <tip>"`). `directives_review.resolve_trail_range_tip` (already public,
    left unmodified — AC3's ops-layer file stays untouched and this
    module's own Negative-spec forbids re-implementing that resolution)
    already extracts a record's trustworthy tip from that real shape; this
    function re-keys the result onto `sha_range_head` before handing the
    list to `resolve_mid_chain_review_scope`. A record whose tip cannot be
    trusted (an unterminated `..HEAD` range, an unparseable `sha_range`) is
    simply omitted from the re-keyed list — identical in effect to
    `resolve_mid_chain_review_scope`'s own `if not head: continue`, since
    an omitted record and one re-keyed to `sha_range_head=None` are
    indistinguishable to that loop.

    `chain_tip_sha` is `history.head`, always a concrete sha: the gate-verdict memo
    (`directives_review.record_gate_verdict_if_passed`) only keys a concrete tip. The range is
    anchored to the HEAD read when `brief()` built the window, not the HEAD at the gate CLI's later
    run; a commit landing between the two is outside this pass's walk and inside the next close's.

    A trail record's tip is on the chain when it is the window's floor or one of its commits
    (matched by prefix, the spelling a record carries). A tip outside the window is not on this
    session's chain, so it contributes no floor and the range stays wider."""
    if history is None or not history.resolved or not history.window:
        return None
    paths = _list_review_trail_paths_for_root(root, sid_short=sid[:8])
    own_records: list[dict[str, Any]] = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record, dict) and record.get("session_id") == sid:
            own_records.append(record)
    if not own_records:
        return None

    trail_records: list[dict[str, Any]] = []
    for record in own_records:
        tip, _reason = directives_review.resolve_trail_range_tip(record)
        if tip is not None:
            trail_records.append({"sha_range_head": tip})

    on_chain = (history.floor, *(c.sha for c in history.window))
    head = history.head

    def _tip_on_chain(tip: str, chain_tip: str) -> bool:
        return chain_tip == head and len(tip) >= _MIN_CHAIN_TIP_LEN and any(
            sha.startswith(tip) for sha in on_chain
        )

    return {
        "trail_records": trail_records,
        "chain_tip_sha": head,
        "is_ancestor": _tip_on_chain,
        "session_start_sha": history.floor,
    }


#: Bound on the caller-supplied `decisions["commit_count_scope"]` free-text
#: annotation (review-integrator finding, P2, 2026-08-12) — it reaches row
#: 4's `reason` string verbatim (`directives_review._row4_decision`'s
#: `scope_note`) with no upstream shape guarantee. Mirrors this module's own
#: `_QUOTA_WEAK_CORROBORATION_MAX_LEN` convention (`directives_review.py`) of
#: a plain length cap over a fixed enum — the docstring examples
#: (`"session-owned"`, "a franker label") are open-ended human labels, not a
#: closed vocabulary, so an allowlist regex would reject legitimate values.
_COMMIT_COUNT_SCOPE_MAX_LEN = 80
#: Strips control characters and the two literal characters (`)`  `=`) a
#: value could use to forge a second `commits=`/`surfaces=` clause or close
#: the `reason` string's parenthetical early — the exact spoofing vector the
#: same finding named. Newlines fall under `\x00-\x1f`.
_COMMIT_COUNT_SCOPE_UNSAFE_RE = re.compile(r"[\x00-\x1f\x7f()=]")


def _sanitize_commit_count_scope(raw: str) -> str:
    """Bound a caller-supplied `commit_count_scope` free-text value before
    it is threaded into `decide_review_scale` and, from there, row 4's
    `reason` string — see `_COMMIT_COUNT_SCOPE_MAX_LEN`/`_UNSAFE_RE` above.
    Unsafe characters are dropped rather than the whole value rejected: the
    attestation is already caller-asserted and unverified (see this call
    site's own `commit_count_scope` comment) — a shape defect in the label
    should not additionally raise or silently discard the override."""
    return _COMMIT_COUNT_SCOPE_UNSAFE_RE.sub("", raw)[:_COMMIT_COUNT_SCOPE_MAX_LEN]


def _scope_gate_to_plan_runs(
    root: Path, gate: SessionShapeGate, decisions: Mapping[str, Any]
) -> tuple[SessionShapeGate, list[dict[str, str]]]:
    """With `decisions["governing_plan_path"]` set (`--plan`), keeps only the consumed
    handoffs tied to that plan and returns the rest as the out-of-scope listing; the
    three consumed-handoff directives then read the scoped gate. A gate left with no
    in-scope handoff reads single-session (`--consumed-handoff` is required for
    predecessor-consumed). No plan path, or nothing consumed: the gate is unchanged."""
    plan_pointer = decisions.get("governing_plan_path")
    if not plan_pointer or not gate.consumed_handoff_paths:
        return gate, []
    plan_file = wire_paths.resolve_plan_pointer(root, str(plan_pointer))
    if plan_file is None:
        return gate, []
    in_scope, out_of_scope = directives_memo_lifecycle.scope_consumed_handoffs_to_plan(
        root, gate.consumed_handoff_paths, plan_file, _resolve_handoff_path_str
    )
    if not out_of_scope:
        return gate, []
    scoped = gate._replace(
        consumed_handoff_paths=tuple(in_scope),
        consumed_handoff=in_scope[0] if in_scope else "",
        disposition=gate.disposition if in_scope else SINGLE_SESSION,
    )
    return scoped, out_of_scope


def _claimed_commits(decisions: Mapping[str, Any]) -> Optional[list[str]]:
    """`decisions["workstream_commits"]` as a sha list; None when `--commits` was not passed (an
    empty list is an answer, not an absence)."""
    raw = decisions.get("workstream_commits")
    if raw is None:
        return None
    items = raw.replace(",", " ").split() if isinstance(raw, str) else [str(x).strip() for x in raw]
    return [x for x in items if x]


def _workstream_deliverable_id(governing_plan, handoff_deliverable_id: str) -> str:
    """The workstream's id: the governing plan's `deliverable_id`, else the consumed handoff's.

    Read off the plan text directly: `_coded_chunk_refs` returns "" for a plan with no `coded` row."""
    plan_id = ""
    if governing_plan is not None:
        try:
            text = Path(governing_plan.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, AttributeError, TypeError):
            text = ""
        if text:
            from coordinator_core.ops.dispatch_emit.commit_request import plan_deliverable_id

            plan_id = plan_deliverable_id(text) or ""
    return plan_id or (handoff_deliverable_id or "")


def _unattributed_reviewable_shas(scope: "_workstream_scope.WorkstreamScope") -> list[str]:
    """Unattributed commits touching a path `_reviewable_row` accepts; record-only ones are not."""
    return [c.sha for c in scope.unattributed if any(_reviewable_row(f.path) for f in c.files)]


def _workstream_scope_payload(
    scope: "_workstream_scope.WorkstreamScope", deliverable_id: str, run_close_payload: Mapping[str, Any]
) -> dict[str, Any]:
    """`gates.workstream_scope`: the verdict and the commits and runs each class holds."""
    return {
        "verdict": scope.verdict,
        "deliverable_id": deliverable_id,
        "own_commits": [c.sha for c in scope.own],
        "out_of_workstream_commits": [c.sha for c in scope.out_of_workstream],
        "unattributed_commits": [c.sha for c in scope.unattributed],
        "own_runs": list(run_close_payload.get("own_runs") or []),
        "out_of_workstream_runs": list(run_close_payload.get("out_of_workstream_runs") or []),
        "unattributed_runs": list(run_close_payload.get("unattributed_runs") or []),
    }


def brief(
    decisions: Optional[dict[str, Any]] = None,
    repo_root: Optional[Path] = None,
    *,
    commit: bool = False,
) -> Mapping[str, Any]:
    """Computes the `/workstream-complete` decision object for the current
    (or a caller-supplied) repo root. Read-only throughout; mutates nothing,
    except that `commit=True` (passed only by the real `brief` CLI, `_main_brief`)
    runs the terminal-sizing drain in-process. `apply`'s recompute and every
    probe call leave `commit` False and never drain.
    Raises `TransportFailure` on a repo-root or bin-module resolution
    failure — callers (the CLI `main`) degrade that to `EXIT_TRANSPORT_FAIL`.
    """
    decisions = decisions or {}
    repo_root_was_cwd_derived = repo_root is None
    root = repo_root or resolve_repo_root()
    if root is None:
        raise TransportFailure("could not resolve a git worktree root")

    # The one history walk of this brief, keyed on the sid and floored at the session's own
    # `head_at_start`: the session-shape gate, the review scale, the ship stamp and the mid-chain
    # floor all read it. An unnamed session reads no history here; the gate refuses it by name,
    # and a substituted gate's sid is read afterwards.
    _sid, _ = _resolve_session_identity(_load_session_disposition_module(), root)
    history = _session_history.read_session_history(root, _sid) if _sid else None
    gate = (
        compute_session_shape_gate(root, history=history)
        if history is not None
        else compute_session_shape_gate(root)
    )
    if history is None or history.sid != gate.sid:
        history = _session_history.read_session_history(root, gate.sid)

    # C2 (docs/plans/2026-08-11-ceremony-closes-against-a-foreign-repo.md):
    # the C1 foreign-repo gate needs `gate.sid`, itself resolved from THIS
    # same possibly-suspect `root` via `compute_session_shape_gate` above.
    # This is NOT a cycle to "fix" by reordering: `resolve_session_id` is a
    # pure env read that ignores the root it is passed, so `gate.sid` is
    # uncontaminated by whether `root` itself is the wrong repo.
    #
    # Gated ONLY when `root` was cwd-derived (`repo_root` not supplied) — an
    # explicitly-passed `repo_root` is an unambiguous statement of caller
    # intent that never touched cwd, so refusing it would regress a caller
    # with no defect (plan Anti-scope). An explicitly-supplied `repo_root`
    # still gets the gate CALLED and its verdict RECORDED below — just never
    # refused on.
    repo_identity_gate = compute_repo_identity_gate(root, gate.sid)
    if repo_root_was_cwd_derived and repo_identity_gate["verdict"] == "MISMATCH":
        raise TransportFailure(repo_identity_gate["message"])
    gate, out_of_scope_consumed_handoffs = _scope_gate_to_plan_runs(root, gate, decisions)
    handoff_governing_plan_field = _governing_plan_field_from_consumed_handoff(root, gate)
    handoff_deliverable_id = _deliverable_id_from_consumed_handoff(root, gate)
    # `session_id` feeds precedence leg 2.5, the session's own commit-trailer
    # `Deliverable-Id` join. Without it the leg is unreachable in production:
    # it defaults to `None` and short-circuits, so the rung passes its unit
    # tests and never fires in the real ceremony — the inert-mechanism shape
    # AC4 exists to close, not to reproduce.
    governing_plan, governing_plan_source = directives_lessons_plan.resolve_governing_plan_with_source(
        root, decisions, handoff_governing_plan_field, handoff_deliverable_id, gate.sid
    )
    # The workstream's own commits: every reader of `history` below (directives, review scale, ship
    # stamp, close commits) sees the scoped set. `history` stays the whole session until here.
    workstream_deliverable_id = _workstream_deliverable_id(governing_plan, handoff_deliverable_id)
    claimed_commits = _claimed_commits(decisions)
    workstream_scope = _workstream_scope.scope_history(
        history,
        deliverable_id=workstream_deliverable_id,
        coded_refs=_coded_chunk_refs(governing_plan)[0],
        claimed=claimed_commits,
    )
    if workstream_scope.unknown_claims:
        raise WorkstreamCommitsRefused(
            "--commits names no single commit of this session's own: "
            + ", ".join(workstream_scope.unknown_claims)
        )
    history = workstream_scope.history
    # AC1/AC2/AC4 — the seven row-4/5/6 inputs are caller-supplied `decisions`
    # facts, never assembler-computed (brief() is read-only and budgeted; see
    # this plan's Anti-scope on git subprocess calls). Absent means
    # unresolved, never defaulted to a value that changes the row selected
    # (C1's tri-state) — `decisions.get(...)` already returns `None` on
    # absence, which is exactly `decide_review_scale`'s "not yet resolved"
    # sentinel for every one of these seven params.
    #
    # AC6/AC9 (2026-08-08-the-engine-asks-for-facts-it-already-holds, C5):
    # `gross_loc`/`commit_count`/`surface_count` are the three disk-
    # derivable row-4 brightline inputs — see
    # `review_scale_inputs.measure_review_scale_inputs`. Backfilled ONLY when the
    # caller left them unresolved (`decisions.get(...)` already returning
    # `None`, the exact sentinel `decide_review_scale` reads as "not yet
    # resolved") — a caller-supplied value always wins. `code_loc` stays a
    # pure passthrough, the same posture `backlog_grind_assemble.
    # readers_mise._read_phase_6_review_scale` documents for its own
    # `code_loc=None`: row 3 short-circuits on `executor_dispatched is
    # True` before `code_loc` is ever consulted, and computing a
    # code-vs-noise LOC split would be a NEW predicate this chunk does not
    # own. A caller-supplied `stage_paths` is the EM's own reviewed-and-narrowed
    # set of this session's uncommitted files (jp-stage-paths-missing), so it
    # outranks re-deriving the same thing from the session-authored
    # predicate — which cannot see a MODIFIED pre-existing file at all.
    #
    # `stage_paths: []` is an ANSWER ("this session has no uncommitted
    # files"), not an absent one — distinguished by `is None`, never by
    # truthiness. Collapsing the two costs one `git log` spawn per dirty
    # path, and on this shared worktree the dirty set reaches five figures:
    # measured live at 18,555 entries, which wedged this op past a 7-minute
    # client timeout on a close whose own file set was already committed.
    measurement_paths = decisions.get("stage_paths")
    if isinstance(measurement_paths, Mapping):
        # A nested `{"disposition": [...]}` shape is the judgment-point idiom
        # (`build_decisions_template`'s own `{"disposition": ..., "options":
        # [...]}` pre-fill) -- `stage_paths` is not a judgment point and never
        # was; it is the EM's own flat pathspec list (see this function's
        # `A caller-supplied stage_paths...` comment above). Passed as a
        # mapping it was previously accepted and silently ignored downstream
        # (every consumer does `decisions.get("stage_paths") or []`/`or ()`,
        # which is truthy-but-wrong for a non-empty dict and produces no
        # signal that the caller's answer never took effect). Named refusal,
        # mirroring `review_partition`'s own shape guard above, rather than
        # a second silent no-op.
        raise ValueError(
            f"decisions['stage_paths'] must be a flat list of path strings, got "
            f"{measurement_paths!r} ({type(measurement_paths).__name__}) — this is "
            "NOT a judgment-point-shaped decision; there is no jp-stage-paths "
            "disposition to resolve here, only the EM's own reviewed-and-"
            "narrowed file set, e.g. decisions['stage_paths'] = ['a.py', 'b.py'] "
            "(or [] to answer 'no uncommitted files')"
        )
    # THE REVIEW SCOPE OF A COMMIT CANNOT BE MEASURED BEFORE THE CALLER HAS
    # SAID WHAT IS IN IT. Measured 2026-08-26, n=3 interleaved A/B, real repo,
    # hooks live, job-accounted
    # (`state/audits/2026-08-26-gate-path-without-the-review-scale-question.py`):
    # 677.1ms / 7 processes / 3 git spawns WITH the block that used to stand
    # here, 224.0ms / 1 process / 0 spawns without it -- 66.9% of the whole
    # gate path, and the process tree collapses to the interpreter alone.
    #
    # `stage_paths is None` is call 1 of the ceremony: the caller has not yet
    # named its file set. What stood here existed to GUESS that set -- to
    # reconstruct "which dirty paths are mine" out of a worktree ~50 peer
    # sessions write, via a trailer walk over the live-peer window, a whole-
    # worktree `git status --porcelain`, and a `show --numstat` union. It was
    # a reconstruction of an answer the caller supplies directly one call
    # later, and it was the sole reader of every value it produced.
    #
    # WHAT DISCHARGES THE REQUIREMENT NOW, per AC5 -- named before the cut,
    # not after it:
    #   - The review-scale VERDICT was never this call's to make.
    #     `ops/ceremony/branch_resolution.py` derives its own `diff_loc`,
    #     `commit_count` and `surface_count` over a real sha range, applies
    #     the same `_BRIGHTLINE_*` thresholds, and never receives these
    #     numbers. `build_directives` accepts `partition_mandatory` and never
    #     reads it. Measured parity with the block gone: identical
    #     `directives[]`, identical `partition_mandatory`.
    #   - The file set comes back as `decisions["stage_paths"]` on call 2,
    #     from the caller that actually knows it. Every consumer below then
    #     runs against that, and against real shas.
    #   - The `stage_paths` template pre-fill this chain might be assumed to
    #     serve is a gravestone: `stage_paths_candidates` is unconditionally
    #     `None` (see its own assignment), so the guess fed no template.
    #   - It was also the machinery behind the peer-attribution defect: the
    #     trailer window is bounded by other sessions' start times, so a
    #     session whose commits straddle the boundary was silently truncated
    #     (measured on session 8bb305c5: 7 owned commits, the map held 4, and
    #     the 3 it dropped carried the code). Not reconstructing beats
    #     reconstructing correctly.
    #
    # Negative-spec: the quadruple stays UNRESOLVED on call 1 -- `None`,
    # NEVER zeros. A zeroed quadruple reads as a resolved, trivially-small
    # diff and argues for reviewing LESS, the one direction a missing
    # measurement may never argue for. `jp-review-scale` fires instead and
    # says the inputs are unresolved out loud.
    #
    # CALL 1 DOES NOT ASK AT ALL: the measurement is gated on `measurement_paths`, not fed empty
    # inputs. The quadruple stays `None` on call 1 -- never zeros; see the negative-spec above.
    #
    # Trail-ready per-commit slices (`commit_slices`) and the attribution gap come out of the same
    # measurement; `None` (never `[]`) in `measured_commit_count` means "unresolvable", since the
    # slice list is empty either way until that distinction is known.
    measured: Optional[_review_scale_inputs.ReviewScaleInputs] = None
    review_scale_commit_slices: list[dict[str, Any]] = []
    measured_gross_loc: Optional[int] = None
    measured_code_loc: Optional[int] = None
    measured_commit_count: Optional[int] = None
    measured_surface_count: Optional[int] = None
    if measurement_paths is not None:
        chunk_refs, plan_dlv = _coded_chunk_refs(governing_plan)
        measured = _review_scale_inputs.measure_review_scale_inputs(
            root,
            history,
            measurement_paths,
            chunk_refs=chunk_refs,
            plan_deliverable_id=plan_dlv,
        )
        (
            measured_gross_loc,
            measured_code_loc,
            measured_commit_count,
            measured_surface_count,
        ) = measured.quadruple
        review_scale_commit_slices = measured.commit_slices

    resolved_gross_loc = decisions.get("gross_loc")
    if resolved_gross_loc is None:
        resolved_gross_loc = measured_gross_loc
    # C7 (2026-08-12, docs/plans/2026-08-12-review-mandate-guides-the-split.md):
    # `commit_count_scope` is resolved ONLY on the override path (a caller
    # supplied `decisions["commit_count"]` directly) — never on the measured
    # path, where `measure_review_scale_inputs` already guarantees
    # session-scoping and a scope note would be redundant noise on every
    # ordinary close. `"unspecified"` (not `None`) when the override is
    # supplied with no accompanying `decisions["commit_count_scope"]` — the
    # override itself stays ACCEPTED (this is the pre-authorized scope-
    # attestation variant, not a refusal), but the reported failure mode
    # (an EM reading `commits=` off the gate's own unfiltered range line and
    # passing it through with nothing on disk distinguishing that from a
    # real measurement) must now leave a visible, honest trace rather than
    # a silent trust. See `directives_review.decide_review_scale`'s own
    # `commit_count_scope` docstring paragraph for what this feeds.
    resolved_commit_count = decisions.get("commit_count")
    if resolved_commit_count is None:
        resolved_commit_count = measured_commit_count
        resolved_commit_count_scope = None
    else:
        # ACKNOWLEDGED AND DELIBERATE (review-integrator, 2026-08-12): this
        # value is RECORDED, never VERIFIED against the session's own commits —
        # the override still wins unconditionally regardless of what (or
        # whether) a scope is supplied. An inaccurate `commit_count_scope`
        # (dishonest, stale, or careless copy-paste) reproduces the original
        # peer-commit-inflation incident with the trail record now looking
        # self-diagnosing instead of silent. Gating the override on scope
        # verification is a PM call (changes a documented EM hand-supply
        # interface), not an oversight here.
        raw_commit_count_scope = decisions.get("commit_count_scope")
        if raw_commit_count_scope:
            resolved_commit_count_scope = _sanitize_commit_count_scope(raw_commit_count_scope) or "unspecified"
        else:
            resolved_commit_count_scope = "unspecified"
    resolved_surface_count = decisions.get("surface_count")
    if resolved_surface_count is None:
        resolved_surface_count = measured_surface_count
    # C5 (2026-08-11): `code_loc` is now PRODUCED here, mirroring the
    # gross_loc/commit_count/surface_count backfill above — a caller-
    # supplied `decisions["code_loc"]` still always wins. Before this,
    # `decide_review_scale`'s row 4 (pointed at `code_loc` by C2) received a
    # bare `decisions.get("code_loc")` with no producer at this call site,
    # so row 4 resolved `_row4_inputs_unresolved` in production instead of
    # ever tripping — a live regression C2 alone shipped (see this plan's
    # C5 stub).
    resolved_code_loc = decisions.get("code_loc")
    if resolved_code_loc is None:
        resolved_code_loc = measured_code_loc

    # 2026-08-20 (cross-repo/inbox/2026-08-20-example-retrieval-repo-em-review-gate-doc-
    # only-em-discretion.md, item 3): the count of this session's own commits
    # carrying a zero-line reviewable diff — `baton-assemble apply` scaffolds
    # and prose-only commits, both of which present nothing to a reviewer.
    # Read off the measurement's slices. Left `None` when the measurement
    # itself was unresolvable (`measured_commit_count is None` — the slices
    # list stays empty either way, so it cannot be read as "resolved, zero")
    # and when the caller overrode `commit_count`, since the slices then
    # describe a different population than the override does.
    #
    # ATTRIBUTION GAP -- chunk commits the `Session-Id` selector could not see
    # are folded in by the measurement itself, BEFORE the brightline is
    # decided. A workflow-dispatched commit agent commits under its own
    # process, so its commits carry no trailer; deciding the scale over the
    # narrowed set is how a close reports `resolved: true` across a scope
    # missing its largest diff. Recoverable (untrailered) shas join the
    # measurement; conflicting (foreign-trailered) ones never do, and are
    # surfaced on the payload instead.
    review_scale_attribution_gap: dict[str, Any] = (
        measured.attribution_gap if measured is not None else {"recovered": [], "conflicting": []}
    )

    # Item 36 (IBMDT-C13): a commit whose touched paths are ALL under
    # `state/` bookkeeping directories, or otherwise carry zero reviewable
    # surface, is excluded from the commit brightline the same as a genuine
    # zero-LOC commit already was.
    zero_diff_commit_count: Optional[int] = None
    if measured_commit_count is not None and decisions.get("commit_count") is None:
        zero_diff_commit_count = measured.zero_diff_commit_count

    review_scale_decision = directives_review.decide_review_scale(
        gross_loc=resolved_gross_loc,
        code_loc=resolved_code_loc,
        commit_count=resolved_commit_count,
        zero_diff_commit_count=zero_diff_commit_count,
        surface_count=resolved_surface_count,
        executor_dispatched=decisions.get("executor_dispatched"),
        shared_schema_touched=decisions.get("shared_schema_touched"),
        chain_disposition=gate.disposition,
        commit_count_scope=resolved_commit_count_scope,
    )
    # A measurement that ran against an unresolved history names the history's reason: the
    # missing input is the session's `head_at_start`, never a value the caller can supply.
    if measurement_paths is not None and not history.resolved and not review_scale_decision.resolved:
        review_scale_decision = review_scale_decision._replace(
            reason=(
                f"{review_scale_decision.reason} [session history unresolved: {history.reason}; "
                "the committed leg needs this session's head_at_start]"
            )
        )

    # D (same spec backlink as A above): `directives = build_directives(...)`
    # could not run any earlier than this point — it needs the RESOLVED
    # `review_scale_decision.partition_mandatory` verdict just computed
    # above, threaded through as a dedicated parameter (never a
    # `decisions[...]` key — see `build_directives`'s own `partition_
    # mandatory` docstring paragraph for why).
    directives = build_directives(
        gate,
        decisions,
        root,
        governing_plan=governing_plan,
        history=history,
        partition_mandatory=bool(review_scale_decision.partition_mandatory),
        drain_sizings=commit,
    )

    # A PERMISSIVE SCALE NEEDS COMPLETE ATTRIBUTION: incomplete attribution
    # withholds only a permissive verdict, never a mandatory partition, and a
    # hand-supplied `commit_count` is not second-guessed.
    review_scale_attribution: Optional[dict[str, Any]] = None
    if (
        review_scale_decision.resolved
        and review_scale_decision.partition_mandatory is False
        and measured_commit_count is not None
        and decisions.get("commit_count") is None
    ):
        census_range, census_shas = _census_window(directives, history)
        if measured.unattributed_shas is not None:
            unattributed = [sha for sha in measured.unattributed_shas if sha in census_shas]
            review_scale_attribution = {
                "range": census_range,
                "attributed_commits": len(review_scale_commit_slices),
                "unattributed_commits": len(unattributed),
            }
            if unattributed:
                review_scale_decision = directives_review._unresolved(
                    f"{len(unattributed)} commit(s) in {census_range} carry no Session-Id "
                    f"trailer; {len(review_scale_commit_slices)} were measured. Session "
                    "attribution is incomplete, so a permissive scale is not issued."
                )

    # Unattributed work cannot shrink a review silently: with `--plan` alone, an unattributed commit on
    # a reviewable surface withholds a permissive scale. `--commits` is the EM's statement of ownership.
    if (
        review_scale_decision.resolved
        and review_scale_decision.partition_mandatory is False
        and decisions.get("commit_count") is None
        and workstream_scope.verdict == _workstream_scope.VERDICT_SCOPED
        and claimed_commits is None
    ):
        withheld_shas = _unattributed_reviewable_shas(workstream_scope)
        if withheld_shas:
            review_scale_decision = directives_review._unresolved(
                f"{len(withheld_shas)} unattributed commit(s) in this session touch a reviewable "
                f"surface ({', '.join(s[:10] for s in withheld_shas)}) and carry no Deliverable-Id. "
                "Ownership is incomplete, so a permissive scale is not issued; name the workstream's "
                "commits with --commits to state ownership."
            )

    judgment_points: list[dict[str, Any]] = []
    session_shape_jp = build_session_shape_judgment_point(gate)
    if session_shape_jp:
        judgment_points.append(session_shape_jp)
    # `jp-coverage-verdict` (build_coverage_judgment_point) was removed here
    # (K-001, state/kill-ledger.md) along with `d-coverage-gate` itself.
    # `chain_terminal` no longer selects a branch inside the judgment point
    # (K-007, 2026-08-19 — the chain-scoped verdict and its store are gone),
    # but it is still computed and passed: the replacement coverage the PM
    # is specifying for the chain-wide question will need it, and the
    # consumed_handoff leg keeps the flag meaning what it has always meant.
    review_scale_chain_terminal = (
        canonicalize(gate.disposition) == PREDECESSOR_CONSUMED and bool(gate.consumed_handoff)
    )
    review_scale_jp = build_review_scale_judgment_point(
        review_scale_decision,
        chain_terminal=review_scale_chain_terminal,
    )
    if review_scale_jp:
        judgment_points.append(review_scale_jp)
    judgment_points.extend(
        _build_preserved_judgment_points(
            gate,
            decisions,
            root,
            governing_plan_present=governing_plan is not None,
            governing_plan_source=governing_plan_source,
        )
    )

    # AC3/AC3b/AC4/AC5/AC6 — the plural, per-element consumed-handoff
    # completeness gate. Computed unconditionally (even when `directives`
    # carries no `d-run-wsc-tail` entry) so `gates.consumed_handoff_
    # completeness` always reflects what was evaluated — AC3b's "silence
    # must never represent 'not checked'" applies to the evidence surface
    # itself, not only to the blocking judgment point below.
    consumed_handoff_completeness_gate = compute_consumed_handoff_completeness_gate(
        root, gate.consumed_handoff_paths
    )

    # Authoring-window halts in front of d-run-wsc-tail — REMOVED (ceremony.
    # wsc_tail kill, 2026-08-23): `d-run-wsc-tail` no longer exists, so
    # `jp-completion-entry-scaffold`/`jp-commit-subject-missing`/
    # `jp-stage-paths-missing` have nothing left to gate. AC5's
    # `stage_paths` template pre-fill source (`gates.stage_paths_candidates`)
    # was itself dead structure kept unconditionally `None` — struck
    # entirely (review: overengineering-reviewer, finding #2) rather than
    # kept wired-but-inert; see `directives_commit_tail.py`'s module
    # docstring for the removed step this was pre-filling for.

    # AC3/AC4 — either leg fires -> emit ONE judgment point, then depend
    # every attribution/tail directive on it. Keyed on `consumed_handoff_
    # completeness_gate.blocks`, which is itself keyed on "a consumed
    # handoff resolved on disk" (see the gate builder's own docstring),
    # never on `gate.disposition`. Lifted out of the `d-run-wsc-tail`
    # nesting above (2026-08-05-session-shape-attribution-structural-gate
    # C3) — the point must be reachable even on a run where d-run-wsc-tail
    # itself is absent, since `override-known-in-flight` now resolves six
    # directives, not just that one. Each `_append_directive_dependency`
    # call is defensively guarded, mirroring `build_coverage_judgment_
    # point`'s own pattern, because not every directive is present on
    # every run (e.g. no governing plan resolved).
    if consumed_handoff_completeness_gate.blocks:
        # C1: the `d-ship-consumed-handoff:*` ids actually present in
        # `directives` this run — read off the list `build_directives`
        # already returned rather than recomputed, so this can never drift
        # from what was actually emitted (the same guarantee the `any(d["id"]
        # == ...)` check below already relies on for the static four).
        consumed_handoff_ship_directive_ids = [
            d["id"] for d in directives if d["id"].startswith("d-ship-consumed-handoff:")
        ]
        judgment_points.append(
            build_consumed_handoff_completeness_judgment_point(
                consumed_handoff_completeness_gate,
                extra_resolve_ids=consumed_handoff_ship_directive_ids,
            )
        )
        for _gated_directive_id in (
            "d-claim-plan-execution-lock",
            "d-stamp-plan-implemented",
            "d-harvest-deferrals-1",
            "d-complete-entry",
            *consumed_handoff_ship_directive_ids,
        ):
            if any(d["id"] == _gated_directive_id for d in directives):
                _append_directive_dependency(directives, _gated_directive_id, "jp-consumed-handoff-completeness")

    completeness_gate = directives_session_hygiene.compute_completeness_checklist_gate(
        gate.disposition,
        _read_consumed_handoff_text(root, gate),
        consumed_handoff_basename=Path(gate.consumed_handoff).name if gate.consumed_handoff else "",
        decisions=decisions,
    )

    # `directives_spine_worklist.compute_open_spine_row_gate` itself stays
    # purely advisory (its own docstring/Negative-spec: "Does NOT block" —
    # unchanged here, and this call site still feeds `warn_text`/
    # `summary_line` into `gates.open_spine_row_worklist` below exactly as
    # before). What changed: THIS assembly layer now promotes the gate's
    # unwaived-open-rows fact into a blocking judgment point gating
    # `d-stamp-plan-implemented` specifically (see
    # `build_open_spine_rows_block_stamp_judgment_point` below) — mirroring
    # `judgments.py`'s own division of labour (module computes the fact,
    # `__init__.py` decides which facts gate a directive). Closes a live
    # incident: `docs/plans/2026-08-15-composition-invocation-budgets.md`
    # was stamped `executing -> implemented` (commit `1ee373668`) with row
    # C2 still `disposition: open` (state/kill-ledger.md K-003) — the
    # `landed <-> implemented` schema distinction
    # (`coordinator_core/frontmatter/schemas/plan.schema.json`) exists
    # precisely to separate "code is on the branch" from "every spine row
    # reached a disposition", and the stamp directive reached past it
    # ungated. `open_spine_row_gate.warn_text` already excludes waived rows
    # (`decisions["waived_open_spine_row_ids"]`) — a PM-ruled, genuinely
    # carried-open row clears the block the same way it already clears the
    # advisory WARN, no new disposition needed. The trigger keys on
    # `verdict`, not `warn_text` alone: `warn_text` is also `None` on
    # `verdict: indeterminate` (plan unreadable, spine fence malformed),
    # and that case must still gate — an unreadable spine is the one
    # condition this module can least afford to wave the terminal stamp
    # through on.
    open_spine_row_gate = directives_spine_worklist.compute_open_spine_row_gate(
        governing_plan.slug if governing_plan else None,
        governing_plan.path if governing_plan else None,
        decisions=decisions,
    )
    _open_spine_row_gate_blocks = open_spine_row_gate.verdict == "indeterminate" or (
        open_spine_row_gate.verdict == "applicable" and open_spine_row_gate.warn_text is not None
    )
    if _open_spine_row_gate_blocks and any(
        d["id"] == "d-stamp-plan-implemented" for d in directives
    ):
        judgment_points.append(build_open_spine_rows_block_stamp_judgment_point(open_spine_row_gate))
        _append_directive_dependency(directives, "d-stamp-plan-implemented", "jp-open-spine-rows-block-stamp")

    # C3, pln-landed-fires-at-spine-resoluti-ac7e89 (AC9): `compute_landed_
    # reconciliation_gate` itself stays read-only/degrade-never-raise, same
    # as `open_spine_row_gate` above. What changed (fourth-instance-hunt
    # item 1, Layer A): THIS assembly layer now promotes a non-"not-
    # applicable" verdict into a blocking judgment point gating
    # `d-stamp-plan-implemented`, mirroring the open-spine wiring
    # immediately above it line for line -- see `build_landed_
    # reconciliation_block_stamp_judgment_point`'s own docstring for the
    # verdict-keyed/indeterminate-blocks/single-derivation rules this
    # carries forward. Closes the gap the previous comment here named: a
    # governing plan deliberately parked at `status: landed` with unticked
    # ACs used to reach `d-stamp-plan-implemented` ungated, because the
    # spine gate above is silent by construction once every row has left
    # `open` (the same state `landed` requires) and this was the only
    # remaining contradicting signal, advisory-only.
    #
    # Every verdict this promotes must be one an operator can discharge:
    # the judgment point's single disposition resolves `[]`, so the ONLY
    # exit is making the gate go quiet on the next `brief()`. That holds
    # for `applicable` (reconcile the ACs) and for each `indeterminate`
    # cause (fix or resolve the plan) -- and is exactly why a landed plan
    # with no `## Acceptance Criteria` grammar is `not-applicable` and
    # never reaches here (`_LANDED_RECONCILIATION_NO_CRITERIA_SUMMARY`).
    landed_reconciliation_gate = compute_landed_reconciliation_gate(
        governing_plan.slug if governing_plan else None,
        governing_plan.path if governing_plan else None,
    )
    _landed_reconciliation_gate_blocks = landed_reconciliation_gate.verdict != "not-applicable"
    if _landed_reconciliation_gate_blocks and any(
        d["id"] == "d-stamp-plan-implemented" for d in directives
    ):
        judgment_points.append(
            build_landed_reconciliation_block_stamp_judgment_point(landed_reconciliation_gate)
        )
        _append_directive_dependency(
            directives, "d-stamp-plan-implemented", "jp-landed-reconciliation-block-stamp"
        )

    # C4 (docs/plans/2026-08-27-the-review-gate-measures-the-whole-session.md,
    # AC2b/AC3/AC4/AC5/AC7): `d-stamp-plan-implemented` targets `status:
    # implemented` (the only member `_LEG_A_TERMINAL_PLAN_STATUS` this
    # directive itself ever stamps — the literal below names that, it does
    # not invent it), so this is the one call site of `_compute_review_
    # receipt_gate` (AC7 leg ii). Mirrors the open-spine/landed-
    # reconciliation wiring immediately above, line for line: a computed
    # fact promoted into a judgment point and a directive dependency
    # appended, never an EM-answerable decision (constraint 2). The claim
    # window's lower bound (`claimed_at`) is the covering baton's own
    # frontmatter, already read by `_read_consumed_handoff_text` elsewhere
    # on this path (`_resolve_baton_claim_window_start`) — no new git spawn,
    # no history walk, no `baton_assemble` hop (constraint 8, AC12).
    review_receipt_claim_window_start = _resolve_baton_claim_window_start(root, gate)
    review_receipt_gate = _compute_review_receipt_gate(
        root,
        gate.sid,
        "implemented",
        review_receipt_claim_window_start,
        plan_path=governing_plan.path if governing_plan else None,
        close_commits=(
            tuple(
                (c.sha, c.committer_epoch, tuple(f.path for f in c.files))
                for c in history.own
                if not c.is_merge
            )
            if history is not None and history.resolved
            else ()
        ),
    )
    if review_receipt_gate.blocks and any(
        d["id"] == "d-stamp-plan-implemented" for d in directives
    ):
        judgment_points.append(build_review_receipt_block_stamp_judgment_point(review_receipt_gate))
        _append_directive_dependency(
            directives, "d-stamp-plan-implemented", "jp-review-receipt-block-stamp"
        )

    # `apply` refuses the whole close while this point is present (it gates no
    # directive, so it must be checked there); resolved when every note has a
    # valid entry in `decisions["review_note_decisions"]`.
    review_notes = directives_completion.read_review_notes(
        governing_plan.path if governing_plan else None
    )
    if review_notes and not directives_completion.review_notes_resolved(review_notes, decisions):
        judgment_points.append(
            _judgments.build_review_notes_undecided_judgment_point(
                [directives_completion.review_note_label(n) for n in review_notes]
            )
        )

    directives_review.wire_stranded_run_superseding_review(
        directives,
        judgment_points,
        plan_path=governing_plan.path if governing_plan else None,
        plan_rel=governing_plan.rel if governing_plan else None,
        sid=gate.sid,
        repo_root=root,
        decisions=decisions,
    )

    # C2 (docs/plans/2026-08-15-judgment-points-that-gate-nothing-stop-
    # being-questions.md): route every judgment point assembled above
    # through C1's shared predicate. Asked points (including every point
    # whose id is named in a directive's `depends_on`, and every point
    # whose disposition resolves a directive actually on THIS envelope)
    # stay in `judgment_points[]`, unchanged. Reported points (gate no
    # directive present here) are demoted out of `judgment_points[]` --
    # `decisions_template` and the envelope's own `judgment_points=` below
    # both read the post-partition (asked-only) list, since a reported
    # point is no longer a question a caller needs to answer -- and folded
    # into `narration` instead, via `_narration_and_next_move` below. This
    # is narration-demotion only: no `decisions=` pre-population, no 9th
    # envelope key -- see the plan's "Forked out of this plan" section.
    if governing_plan is None:
        _unreconciled_plan = find_unreconciled_spec_dispatch_plan(root)
        if _unreconciled_plan is not None:
            judgment_points.append(
                build_spec_dispatch_plan_unreconciled_judgment_point(_unreconciled_plan)
            )

    run_close_payload = _run_close_gate.compute_run_close_gate(
        root,
        gate.sid,
        directives,
        governing_plan_rel=governing_plan.rel if governing_plan else None,
        since=_run_close_gate.session_birth_floor(root, gate.sid) if gate.sid else None,
        workstream_scoped=workstream_scope.verdict == _workstream_scope.VERDICT_SCOPED,
        deliverable_id=workstream_deliverable_id,
    )

    _asked_judgment_points, _reported_judgment_points = partition_reportable(
        judgment_points, _run_close_gate.undischarged(directives)
    )
    # `partition_reportable` classifies by directive-membership alone, with
    # no opinion on `recommendation` presence -- an untrusted-gate point
    # (`recommendation=None`, e.g. `jp-session-shape` and `jp-review-scale`'s
    # three untrusted branches) can land in `reported` there too, purely
    # because its dispositions' `resolves` happen to be empty. This plan's
    # premise (Anti-scope: "do NOT add a recommendation to jp-review-scale's
    # three unresolved/untrusted-gate branches... the three... are correctly
    # untouched, by construction") is narration-demotion for
    # RECOMMENDATION-carrying points only -- an untrusted-gate point has no
    # recommendation to fold into narration and stays a judgment point
    # regardless of what `partition_reportable` computed for it.
    #
    # `_RESOLVER_BACKED_OUT_OF_SCOPE_IDS` mirrors the identical exemption in
    # `contract/decision_object/tests/test_reportable_partition.py` (C1's
    # own census harness): these five points build `resolves` through a
    # resolver that returns real directive ids once its `decisions` slice is
    # populated, and `[]` only on an empty slice -- a single call's empty
    # `decisions` must not demote them (Anti-scope: "classifying them by a
    # single observation re-introduces the over-count this plan's Problem
    # section documents").
    reported_judgment_points = [
        jp
        for jp in _reported_judgment_points
        if jp.get("recommendation") is not None and jp["id"] not in _RESOLVER_BACKED_OUT_OF_SCOPE_IDS
    ]
    _reported_ids = {jp["id"] for jp in reported_judgment_points}
    judgment_points = [jp for jp in judgment_points if jp["id"] not in _reported_ids]

    narration, next_move = _narration_and_next_move(
        gate, directives, judgment_points, reported_judgment_points
    )

    # T3 (docs/plans/2026-09-07-directive-resolution-reaches-a-plugin-local-
    # cli.md): the loud half. `next_move` names the omitted mandated
    # step(s) rather than leaving the two `gates.plugin_cli_reachability`/
    # `preflight.plugin_cli_resolution` keys below as the only trace.
    _plugin_cli_payload = _plugin_cli_resolution_payload()
    if any(not v for v in _plugin_cli_payload["reachable"].values()):
        next_move = (
            f"{next_move} Also: {', '.join(sorted(_PLUGIN_LOCAL_CLI_HAND_RUN))} could not run this "
            "session (see gates.plugin_cli_reachability.reason) -- run the fallback command "
            "line(s) there by hand."
        )

    # `detection` defaults to `None` (no shared mutable default); the wire
    # shape for "no structured detection" stays `{}`, so consumers never have
    # to distinguish null from empty.
    session_shape_fact = {**gate._asdict(), "detection": dict(gate.detection or {})}
    if out_of_scope_consumed_handoffs:
        session_shape_fact["out_of_scope_consumed_handoffs"] = out_of_scope_consumed_handoffs
    # AC3: a supplied `jp-session-shape` decision recomputes into the
    # emitted `disposition` field on this same re-`brief` — see
    # `_session_shape_disposition_from_decisions` for why (a resolved
    # judgment point must read resolved, not indistinguishable from a
    # discarded one). Only the reported fact changes; `gate` itself, and
    # every earlier `canonicalize(gate.disposition)` read above, are
    # untouched.
    _decided_session_shape_disposition = _session_shape_disposition_from_decisions(decisions)
    if _decided_session_shape_disposition is not None:
        session_shape_fact["disposition"] = _decided_session_shape_disposition

    # AC5 — the ONLY two free-value keys `build_decisions_template`
    # pre-fills from data this SAME run already resolved (`DECISIONS_
    # TEMPLATE_RESOLVED_KEY_ENVELOPE_PATHS`), threaded from the SAME local
    # variables the envelope below reads for `preflight.governing_plan_
    # resolution` — never re-derived a second time here. (A third key,
    # `stage_paths`, was struck along with `gates.stage_paths_candidates` —
    # review: overengineering-reviewer, finding #2.)
    resolved_free_values = {
        "governing_plan_slug": governing_plan.slug if governing_plan else None,
        "governing_plan_path": str(governing_plan.path) if governing_plan else None,
    }

    # A (spec backlink above): a `review_scale.commit_slices`
    # payload, additive to `review_scale_decision._asdict()` — never a
    # replacement key, and never emitted when the underlying measurement
    # was unresolvable (`measured_commit_count is None`; see
    # `measure_review_scale_inputs`'s own None-vs-zero contract).
    # A resolved-but-empty list (session owns zero commits) IS emitted —
    # that is an honest answer, not a failure. `scope_kind` is deliberately
    # NOT set here: this helper cannot tell a plan-file-only commit from a
    # code commit, so a uniform value would misclassify. The payload rides
    # in `gates.review_scale`, whose live reader is `completion_verdict.py`
    # (`review_scale`, narration only).
    review_scale_payload = review_scale_decision._asdict()
    # AN UNRESOLVED SCALE MUST NAME ITS OWN UNLOCK, NOT JUST ITS MISSING INPUTS.
    # `decide_review_scale`'s `reason` names `code_loc`/`commit_count`/
    # `surface_count` — MEASUREMENT OUTPUTS, none of which a caller supplies.
    # The one input that actually unblocks them is `decisions["stage_paths"]`,
    # which gates the measurement above; `[]` is a valid answer (this session
    # has no uncommitted files) and resolves the committed leg in full. Without
    # this key the EM reads "supply the missing input named in reason", has no
    # way to supply it, and hand-sums the diff instead — the failure this field
    # exists to end. Hand-summation does not merely cost time: it produces
    # numbers that disagree with the engine's own definitions (a close measured
    # gross LOC over an oldest..newest range where the engine measures
    # noise-excluded `code_loc` per owned sha), so the two paths can return
    # different verdicts for the same tree.
    if not review_scale_decision.resolved and measurement_paths is None:
        review_scale_payload["remediation"] = (
            "measurement not run: `decisions[\"stage_paths\"]` is absent, and it gates "
            "the row-4 brightline measurement. Re-run `brief` with that key to resolve "
            "this gate exactly — `[]` is a valid, resolving answer when this session "
            "has no uncommitted files. Do NOT hand-sum the diff: `code_loc`, "
            "`commit_count` and `surface_count` are outputs of that measurement, not "
            "values a caller supplies, and a hand count uses different definitions."
        )
    if measured_commit_count is not None:
        review_scale_payload["commit_slices"] = review_scale_commit_slices
        # Uncommitted work has no sha and so can never become a slice — said
        # here rather than silently dropped: the gap between measured
        # `code_loc` and the sum of the slices' own `diff_loc` is exactly
        # the uncommitted contribution no slice covers.
        _sliced_code_loc = sum(s["diff_loc"] for s in review_scale_commit_slices)
        review_scale_payload["uncommitted_code_loc"] = (
            max(0, measured_code_loc - _sliced_code_loc) if measured_code_loc is not None else None
        )
        # Never silent, even when fully recovered: the EM needs to know the
        # trailer did not cover its own workstream, because the same gap
        # reappears on the next dispatched commit.
        if review_scale_attribution_gap["recovered"] or review_scale_attribution_gap["conflicting"]:
            review_scale_payload["attribution_gap"] = review_scale_attribution_gap
        if review_scale_attribution_gap["conflicting"]:
            review_scale_payload["remediation"] = (
                "plan-spine rows resolve to commits carrying ANOTHER session's Session-Id: "
                + ", ".join(
                    f"{e['chunk']}->{e['sha'][:10]} (committed_by {e['committed_by'][:8]})"
                    for e in review_scale_attribution_gap["conflicting"]
                )
                + ". These are NOT folded into review scope. Either the row's "
                "`disposition_ref` points at a peer's commit (fix the row), or the work "
                "genuinely landed under another session (say so at close) — do not review "
                "around them silently."
            )
    if review_scale_attribution is not None:
        review_scale_payload["attribution"] = review_scale_attribution
        if not review_scale_decision.resolved:
            attribution_remediation = (
                f"{review_scale_attribution['unattributed_commits']} untrailered commit(s) in "
                f"{review_scale_attribution['range']} are invisible to this measurement. "
                "Measure by hand (per owned commit `<sha>~1..<sha>`, code-only) and re-run "
                "`brief` with `decisions` `code_loc`, `commit_count`, `surface_count` and "
                "`commit_count_scope`."
            )
            existing = review_scale_payload.get("remediation")
            review_scale_payload["remediation"] = (
                f"{attribution_remediation} {existing}" if existing else attribution_remediation
            )


    # C2, pln-one-completion-verdict-for-wor-ea96e2: `gates.completion_
    # verdict` — one rollup over the five gate payloads just built above,
    # via `completion_verdict.py`'s per-gate readers (AC2) and its
    # `compose_completion_verdict` (AC1). Every reader is handed that
    # gate's own SHALLOW `._asdict()` — the same dict already passed into
    # `gates={...}` below, never the raw NamedTuple — for consistency with
    # what the envelope itself emits; `_row_reference`/
    # `_completeness_item_field` in that module tolerate nested NamedTuples
    # either way. AC7: reads already-computed payloads only, calls no
    # gate-computation function.
    _stage_paths_for_residue = decisions.get("stage_paths")
    if _stage_paths_for_residue is None:
        owned_uncommitted_payload = {
            "verdict": "indeterminate",
            "items": [],
            "contested": [],
            "reason": "stage_paths unresolved",
        }
        _residue_snapshot = None
    else:
        _residue_snapshot = _close_residue.snapshot(root, gate.sid)
        _peer_claimed: set[str] = set()
        _foldable_sizings: list[str] = []
        if _residue_snapshot.owned_paths:
            try:
                _peer_claimed = directives_commit_tail.live_peer_touch_claimed_paths(root, gate.sid)
                # The close commit folds owned sizings only when the peer read
                # succeeds, so the exclusion follows the same condition.
                _foldable_sizings = _close_residue.owned_dirty_sizing_paths(
                    root, _residue_snapshot, peer_claimed=_peer_claimed
                )
            except directives_commit_tail.PeerAttributionUnavailable:
                _peer_claimed = set()
        owned_uncommitted_payload = _close_residue.owned_uncommitted_payload(
            root,
            _residue_snapshot,
            excluded=[*_stage_paths_for_residue, *_foldable_sizings],
            peer_claimed=_peer_claimed,
        )
    if _residue_snapshot is None:
        _residue_snapshot = _close_residue.snapshot(root, gate.sid)
    unstamped_run_batons_payload = _close_residue.unstamped_run_batons_payload(
        root, _residue_snapshot, dispositions=decisions.get("handoff_dispositions") or {}
    )

    _completion_verdict_readings = {
        "owned_uncommitted": _completion_verdict.owned_uncommitted(owned_uncommitted_payload),
        "unstamped_run_batons": _completion_verdict.unstamped_run_batons(unstamped_run_batons_payload),
        "completeness_checklist": _completion_verdict.completeness_checklist(completeness_gate._asdict()),
        "open_spine_row_worklist": _completion_verdict.open_spine_row_worklist(open_spine_row_gate._asdict()),
        "consumed_handoff_completeness": _completion_verdict.consumed_handoff_completeness(
            consumed_handoff_completeness_gate._asdict()
        ),
        "landed_reconciliation": _completion_verdict.landed_reconciliation(landed_reconciliation_gate._asdict()),
        "review_scale": _completion_verdict.review_scale(review_scale_payload),
    }
    completion_verdict_payload = _completion_verdict.compose_completion_verdict(_completion_verdict_readings)

    envelope = build_envelope(
        artifact={"path": str(root), "classification": "workstream", "frontmatter": {}},
        preflight={
            "session_shape": session_shape_fact,
            "consumes_manifest": list(CONSUMES_MANIFEST),
            "lesson_capture_route": _lesson_capture_route_payload(),
            "plugin_cli_resolution": _plugin_cli_payload,
            "governing_plan_resolution": {
                "source": governing_plan_source,
                "slug": governing_plan.slug if governing_plan else None,
                "path": str(governing_plan.path) if governing_plan else None,
            },
            "decisions_template": build_decisions_template(judgment_points, resolved_free_values),
        },
        gates={
            "session_shape": session_shape_fact,
            "completeness_checklist": completeness_gate._asdict(),
            "open_spine_row_worklist": open_spine_row_gate._asdict(),
            "landed_reconciliation": landed_reconciliation_gate._asdict(),
            "review_receipt": review_receipt_gate._asdict(),
            "consumed_handoff_completeness": consumed_handoff_completeness_gate._asdict(),
            "review_scale": review_scale_payload,
            "repo_identity": repo_identity_gate,
            "completion_verdict": completion_verdict_payload,
            "owned_uncommitted": owned_uncommitted_payload,
            "unstamped_run_batons": unstamped_run_batons_payload,
            "run_close": run_close_payload,
            "workstream_scope": _workstream_scope_payload(
                workstream_scope, workstream_deliverable_id, run_close_payload
            ),
            "plugin_cli_reachability": _plugin_cli_payload,
        },
        directives=directives,
        judgment_points=judgment_points,
        decisions=decisions,
        narration=narration,
        next_move=next_move,
    )
    return emit(envelope)


# ---------------------------------------------------------------------------
# CLI entrypoint — two subcommands, one trampoline (AC9)
# ---------------------------------------------------------------------------


_PLAN_FLAG = "--plan"
_USAGE_TAIL = "[--plan <path>] [--commits <sha,sha>] [--decisions <json> | --decisions-file <path>]"


def take_plan_flag(argv: list[str]) -> tuple[list[str], Optional[str], Optional[str]]:
    """Splits `--plan <path>` / `--plan=<path>` out of `argv`: `(rest, plan, error)`.
    The value feeds `decisions["governing_plan_path"]` and never overrides one
    the decisions payload already names."""
    rest: list[str] = []
    plan: Optional[str] = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == _PLAN_FLAG:
            if i + 1 >= len(argv) or not argv[i + 1]:
                return rest, None, f"{_PLAN_FLAG} requires a path"
            plan = argv[i + 1]
            i += 2
        elif tok.startswith(_PLAN_FLAG + "="):
            plan = tok.split("=", 1)[1]
            if not plan:
                return rest, None, f"{_PLAN_FLAG} requires a path"
            i += 1
        else:
            rest.append(tok)
            i += 1
    return rest, plan, None


def merge_plan_flag(decisions: Optional[dict[str, Any]], plan: Optional[str]) -> Optional[dict[str, Any]]:
    if not plan:
        return decisions
    merged = dict(decisions or {})
    merged.setdefault("governing_plan_path", plan)
    return merged


_COMMITS_FLAG = "--commits"


def take_commits_flag(argv: list[str]) -> tuple[list[str], Optional[list[str]], Optional[str]]:
    """Splits `--commits <sha,sha>` / `--commits=<sha,sha>` out of `argv`: `(rest, shas, error)`.
    Repeats accumulate. The value feeds `decisions["workstream_commits"]`."""
    rest: list[str] = []
    shas: Optional[list[str]] = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == _COMMITS_FLAG:
            if i + 1 >= len(argv) or not argv[i + 1]:
                return rest, None, f"{_COMMITS_FLAG} requires a sha list"
            value = argv[i + 1]
            i += 2
        elif tok.startswith(_COMMITS_FLAG + "="):
            value = tok.split("=", 1)[1]
            i += 1
        else:
            rest.append(tok)
            i += 1
            continue
        parts = [p for p in value.replace(",", " ").split() if p]
        if not parts:
            return rest, None, f"{_COMMITS_FLAG} requires a sha list"
        shas = (shas or []) + parts
    return rest, shas, None


def merge_commits_flag(decisions: Optional[dict[str, Any]], shas: Optional[list[str]]) -> Optional[dict[str, Any]]:
    """Never overrides a `workstream_commits` the decisions payload already carries."""
    if shas is None:
        return decisions
    merged = dict(decisions or {})
    merged.setdefault("workstream_commits", shas)
    return merged


def _usage(prog: str) -> int:
    print(f"usage: {prog} brief {_USAGE_TAIL}", file=sys.stderr)
    print(f"       {prog} apply {_USAGE_TAIL}", file=sys.stderr)
    return EXIT_USAGE


def _host_name() -> str:
    """The host family the next_move is rendered for (`os.name`); a seam for tests."""
    return os.name


def _session_env_precedence() -> tuple[str, ...]:
    """The session-identity variables the cold tier reads, in precedence order."""
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    return tuple(SESSION_ENV_PRECEDENCE)


def _unresolved_identity_next_move(host: str) -> str:
    """The recovery line for an unresolved close identity: the settings-home absolute
    `workstream-complete-assemble brief` launcher rendered for `host`, the host's own
    authenticated session variable, and the explicit COORDINATOR_SESSION_ID override.
    An unresolvable settings home is named, never guessed."""
    from coordinator_core.baton_assemble import _render_command_line

    try:
        from coordinator_core._settings_home import settings_home

        home = settings_home()
    except Exception as exc:  # noqa: BLE001 - the refusal must still print
        return (
            "Cannot name the settings-home workstream-complete-assemble launcher: the "
            f"settings home did not resolve ({type(exc).__name__}). Set "
            "COORDINATOR_SETTINGS_HOME, then re-run `workstream-complete-assemble brief` "
            "from the session being closed."
        )
    launcher = home / "bin" / ("workstream-complete-assemble.exe" if host == "nt" else "workstream-complete-assemble")
    if not launcher.is_file():
        return (
            f"launcher-unavailable: {launcher} does not exist (checked under the settings "
            f"home {home}). Provision the settings home (re-run the coordinator install "
            "or publish) so its bin directory carries workstream-complete-assemble, or "
            "set COORDINATOR_SETTINGS_HOME to a provisioned settings home, then re-run "
            "`workstream-complete-assemble brief` from the session being closed."
        )
    line = _render_command_line([str(launcher), "brief"], host)
    override = (
        "$env:COORDINATOR_SESSION_ID = '<this-session-id>'"
        if host == "nt"
        else "export COORDINATOR_SESSION_ID=<this-session-id>"
    )
    return (
        f"Re-run {line} from the session being closed. Warm mode (a warm server answers "
        "the door) identifies the session only from the id the door carried from the "
        "own authenticated session variable of the host (CODEX_THREAD_ID for Codex) and "
        "ignores COORDINATOR_SESSION_ID. Cold mode (no warm server answers) reads the "
        f"explicit override ({override}) before it reads the host variable."
    )


def _main_brief(rest: list[str]) -> int:
    decisions: dict[str, Any] = {}
    rest, plan_arg, plan_error = take_plan_flag(rest)
    if plan_error is not None:
        print(f"workstream-complete-assemble: {plan_error}", file=sys.stderr)
        return EXIT_USAGE
    rest, commits_arg, commits_error = take_commits_flag(rest)
    if commits_error is not None:
        print(f"workstream-complete-assemble: {commits_error}", file=sys.stderr)
        return EXIT_USAGE
    conflict = detect_conflicting_payload_channels(rest)
    if conflict is not None:
        print(f"workstream-complete-assemble: {conflict}", file=sys.stderr)
        return EXIT_USAGE
    i = 0
    while i < len(rest):
        tok = rest[i]
        if (payload := resolve_json_payload_flag(rest, i)).consumed:
            if payload.error is not None:
                print(f"workstream-complete-assemble: {payload.error}", file=sys.stderr)
                return EXIT_USAGE
            decisions = payload.value
            i += payload.consumed
        else:
            print(f"workstream-complete-assemble: unrecognized argument {tok!r}", file=sys.stderr)
            return EXIT_USAGE

    decisions = merge_commits_flag(merge_plan_flag(decisions, plan_arg), commits_arg) or {}
    try:
        decision_object = brief(decisions, commit=True)
    except WorkstreamCommitsRefused as exc:
        print(f"workstream-complete-assemble: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SessionIdentityUnresolved as exc:
        # Ahead of the TransportFailure arm and of the structural backstop
        # below, both of which would swallow this into a message telling the
        # operator to check their git worktree — the one thing that is not
        # wrong here.
        print(f"workstream-complete-assemble: {exc}", file=sys.stderr)
        failure = emit(
            build_envelope(
                narration=f"Refusing to compute a close ceremony: {exc}",
                next_move=_unresolved_identity_next_move(_host_name()),
            )
        )
        print(json.dumps(dict(failure)))
        return EXIT_BUSINESS_FAIL
    except TransportFailure as exc:
        # Transport failure: compute never ran, so nothing goes on stdout —
        # the exit code is the only evidence (completion-evidence contract,
        # DR-442). Matches `backlog_grind_assemble.main`'s shape.
        print(f"workstream-complete-assemble: transport failure: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT_FAIL
    except Exception as exc:  # noqa: BLE001 - structural backstop, mirrors pickup_assemble Finding 4b
        # The traceback goes to stderr HERE because `next_move` below asks the
        # operator to report one. It used to ask for a traceback this backstop
        # never printed, so the only way to obtain it was to call `brief()`
        # in-process from a Python REPL -- which requires reading engine source
        # to know is possible. Reported 2026-08-31 by example-retrieval-repo-ue-addon-em,
        # for whom it cost most of the diagnosis: the advice "re-run" is also
        # wrong for a deterministic input-shaped failure, so an operator
        # following the message verbatim retries a fixed number of times and
        # learns nothing. Naming the shape of the cause is what makes the
        # retry advice honest.
        traceback.print_exc()
        # Transport failure: compute never ran, so nothing goes on stdout —
        # the exit code is the only evidence (completion-evidence contract,
        # DR-442). Matches `backlog_grind_assemble.main`'s shape.
        print(f"workstream-complete-assemble: unexpected failure: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT_FAIL

    try:
        print(json.dumps(dict(decision_object), indent=2, sort_keys=True))
    except (TypeError, ValueError) as exc:
        print(f"workstream-complete-assemble: could not serialize decision object: {exc}", file=sys.stderr)
        failure = emit(
            build_envelope(
                narration="The computed decision object could not be serialized to JSON.",
                next_move="Report this — a non-serializable decision object is a defect in the assembler.",
            )
        )
        print(json.dumps(dict(failure)))
        return EXIT_TRANSPORT_FAIL
    return EXIT_OK


def _main_apply(rest: list[str]) -> int:
    """Delegates to `coordinator_core.workstream_complete.apply.main` (C4).
    Imported lazily (not at module load time) so `brief` remains usable
    before `apply.py` lands — this chunk (C3) wires the `apply` subcommand
    shape per AC9; C4 authors the module it dispatches to."""
    try:
        from coordinator_core.workstream_complete.apply import main as apply_main
    except ImportError as exc:
        print(f"workstream-complete-assemble: apply half not available: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT_FAIL
    return apply_main(rest)


def main(argv: list[str]) -> int:
    if not argv:
        return _usage("workstream-complete-assemble")

    if argv[0] in ("--help", "-h"):
        print(f"usage: workstream-complete-assemble brief {_USAGE_TAIL}")
        print(f"       workstream-complete-assemble apply {_USAGE_TAIL}")
        return EXIT_OK

    subcmd, rest = argv[0], argv[1:]

    if subcmd == "brief":
        return _main_brief(rest)
    if subcmd == "apply":
        return _main_apply(rest)

    print(f"workstream-complete-assemble: unknown subcommand {subcmd!r}", file=sys.stderr)
    return _usage("workstream-complete-assemble")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
