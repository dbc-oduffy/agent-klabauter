"""Tripwire: every `git commit` argv-construction site in `coordinator_core/`
must be accounted for by `release_committed_claims` or a stated ineligibility
reason.

RAG-bait / spec backlink: docs/plans/2026-08-11-claim-release-and-the-gate-
that-cannot-clear.md, chunk C3 ("A1's forward-going half"). C3a wires
`release_committed_claims` into each eligible commit route TODAY. That fixes
today's route set and nothing else -- the tenth route someone adds next
month is unguarded unless something MECHANICALLY notices a new commit site
appears. This module is that something: it is the artifact, not a wrapper,
that the plan calls for ("a tripwire test that enumerates `commit` argv
construction across `coordinator_core` and fails when a new commit site
appears outside a sanctioned, reasoned allowlist").

Negative spec: this test does NOT verify that an eligible site actually
CALLS `release_committed_claims` -- proving the call happened is C3a's own
test's job, at the site. This test only proves the site is *known* and
*classified*. A classification of `"release"` here is a claim staked by the
allowlist author, not something this module independently checks against
runtime behavior -- that is a deliberate scope cut (see AST-vs-behavior
tradeoff note below).

AST-vs-grep tradeoff: chosen AST over grep. Grep on the string `"commit"`
would false-positive on the word appearing in log messages, docstrings, and
unrelated git subcommands (`git commit-tree` is not a plain commit; a grep
for `commit` inside a docstring reading "already committed" is noise this
module would otherwise have to hand-filter with regex heuristics forever).
AST-shaped detection walks actual `ast.Call` nodes, requires the literal
string `"commit"` to appear as one of that call's own argument constants
(not merely somewhere nearby in the file), and needs zero `git`/subprocess
invocation to do it -- this module parses source text only, per the "must
not spawn git" hard constraint. The cost is that a commit argv built via
values only known at runtime (e.g. `subcommand_var = "commit"; _git([subcommand_var, ...])`)
would slip past a naive AST walk the same way it would slip past grep; no
site currently pinned in this file's allowlist does that, and a reviewer
should treat a runtime-only-assembled subcommand as a code-smell independent
of this test.

A third axis the string-constant approach did not originally anticipate: a
NATIVE committer that builds no argv at all. `coordinator_core/git/commit.py
::commit_paths` and `ops/ceremony/git_native.py::_commit_via_head_spine`
land a commit by writing git objects and swapping a ref in process -- no
subprocess, no string anywhere reading `"commit"`. That is not "a string
built at runtime" (the blind spot above); it is no string, ever. The sixth
mechanism (`cas_ref_landing`, see `_CAS_REF_CALL_NAMES` below) closes this
by keying on the ref-move CALLEE instead of a string constant -- the one
mechanism in `_MECHANISM_ROWS` whose required-constant slot is `None`.

Runtime tradeoff (EM-ratified, 2026-08-11 chunk C3b follow-up): the brief
asked for "well under a second". After `os.walk` directory pruning and a
byte-level substring pre-filter (see `_iter_tracked_calls`), the full
coordinator_core/ walk (~930 non-test .py files) still measured 0.9-2.4s
across repeated runs on this box, which runs 50-70 concurrent LLM sessions
as a matter of course -- ambient load, not this walk's algorithmic cost,
dominates that range. Three of the four sites this enumerator found beyond
the brief's own pinned seed list (`backlog_grind_assemble/apply.py`,
`ops/workday_complete_step2_5_dirty_tree.py`'s two sites) live in
directories a narrower, faster walk would have excluded -- exactly the
"new route in an unexpected place" coverage this module exists for. Full-
tree coverage was chosen over a sub-second runtime; this module asserts a
load-invariant file-count sanity bound instead of a wall-clock one (see
`test_enumerator_walks_a_sane_file_count_with_no_subprocess`), since a
timing assertion is a flake generator at this concurrency and count holds
still where wall-clock does not.

Correction to the plan's own problem statement: the brief (and the plan
text it was drawn from) name `ops/fleet/memo_send.py::_commit_ledger_once`
as the settled-ineligible receiver-repo commit site. That function does not
exist at HEAD -- the actual site is `_commit_delivered_memo` (see
ALLOWLIST below). Same site, same settled reason; only the name was wrong.
Recorded here so a future pass does not "fix" this allowlist key back to
the plan's stale name.

The SIXTH mechanism (2026-08-30, chunk C2, `cas_ref_landing`) is every
other row's `(callee-names, required-constant, mechanism)` shape with the
required-constant slot empty (`None`) rather than one of a different kind:
`coordinator_core/git/git_objects.py::cas_ref` is the ref-move primitive
every native (zero-spawn) committer lands through
(`coordinator_core/git/commit.py::commit_paths`,
`ops/ceremony/git_native.py::_commit_via_head_spine`), and its callee name
alone is match enough -- no string constant to require. See
`_MECHANISM_ROWS` below.
"""

from __future__ import annotations

import ast
import functools
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

CORE_ROOT = Path(__file__).resolve().parents[3]

_EXCLUDED_DIR_SEGMENTS = {"tests", "__pycache__"}

_ASYNCIO_EXEC_NAMES = {"create_subprocess_exec"}
_RUN_GIT_HELPER_NAMES = {"_run_git"}
_GIT_NATIVE_UNDERSCORE_GIT = {"_git"}
_COMMIT_SCOPED_NAMES = {"commit_scoped"}

_CAS_REF_CALL_NAMES = {"cas_ref"}

_HEAD_SPINE_CALL_NAMES = {"_commit_via_head_spine"}

_NATIVE_COMMITTER_API_NAMES = {
    "commit_paths",
    "commit_authored_new_file",
    "commit_authored_content",
}

# The SEVENTH mechanism (`fast_import_landing`): a committer that lands a
# commit through `git fast-import` rather than `git commit`. Unlike every
# other row it keys on no callee name -- fixtures reach git through `_git`,
# `run_git`, `_git_checked`, `subprocess.run` and more -- only on the exact
# `"fast-import"` argv constant anywhere in the call's argument tree. Because
# that makes every call in a file a candidate, the scan runs only on files whose
# bytes contain the constant (see `_iter_tracked_calls`). A module-level call
# never counts: `bash_guards/block_external_workspace_vcs_write.py` names the
# subcommand in a frozenset of verbs it denies, which lands nothing.
_FAST_IMPORT_CONSTANT = "fast-import"
_FAST_IMPORT_MECHANISM = "fast_import_landing"

_ALL_TRACKED_CALLEE_NAMES = (
    _ASYNCIO_EXEC_NAMES
    | _RUN_GIT_HELPER_NAMES
    | _GIT_NATIVE_UNDERSCORE_GIT
    | _COMMIT_SCOPED_NAMES
    | _CAS_REF_CALL_NAMES
    | _HEAD_SPINE_CALL_NAMES
    | _NATIVE_COMMITTER_API_NAMES
)

# One row per mechanism: (callee-names, required-string-constant-or-None,
# mechanism-name). A call matches the first row whose names it falls in and
# whose required constant (if any) is reachable from its own argument tree
# -- order matters for the commit/commit-tree pair sharing a name-group: a
# call carrying both must keep the earlier, more specific tag.
#
# `commit_tree_plumbing` is the FIFTH mechanism (2026-08-26): DR-211's
# rewrite moved fleet archival off `git commit` onto `git write-tree` +
# `git commit-tree` + `git update-ref`. Those sites still call
# `create_subprocess_exec`, so only the `"commit-tree"` constant separates
# them from the asyncio row above. Whether that plumbing shape needs release
# coverage is still open -- see the DELIBERATELY RETAINED note in the
# allowlist below; this row only lets the enumerator SEE the sites.
_MECHANISM_ROWS = (
    (_ASYNCIO_EXEC_NAMES, "commit", "asyncio_create_subprocess_exec"),
    (_RUN_GIT_HELPER_NAMES, "commit", "_run_git_helper"),
    (_GIT_NATIVE_UNDERSCORE_GIT, "commit", "git_native._git"),
    (
        _ASYNCIO_EXEC_NAMES | _RUN_GIT_HELPER_NAMES | _GIT_NATIVE_UNDERSCORE_GIT,
        "commit-tree",
        "commit_tree_plumbing",
    ),
    (_COMMIT_SCOPED_NAMES, None, "commit_scoped"),
    (_CAS_REF_CALL_NAMES, None, "cas_ref_landing"),
    (_HEAD_SPINE_CALL_NAMES, None, "head_spine_commit"),
    (_NATIVE_COMMITTER_API_NAMES, None, "native_committer_api"),
)


def _callee_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _string_constants(node: ast.AST):
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def _iter_py_files():
    for dirpath, dirnames, filenames in os.walk(CORE_ROOT):
        dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_DIR_SEGMENTS]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            if filename.startswith("test_") or filename == "conftest.py":
                continue
            yield Path(dirpath) / filename


class _EnclosingFunctionTracker(ast.NodeVisitor):

    def __init__(self, scan_fast_import: bool = False):
        self.scan_fast_import = scan_fast_import
        self.stack: list[str] = ["<module>"]
        self.found: list[tuple[str, str, ast.Call]] = []

    def _visit_func(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):  # noqa: N802 - ast visitor naming
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node):  # noqa: N802
        self._visit_func(node)

    def visit_Call(self, node: ast.Call):  # noqa: N802
        name = _callee_name(node)
        if name in _ALL_TRACKED_CALLEE_NAMES:
            constants: set | None = None
            for names, required_constant, mechanism in _MECHANISM_ROWS:
                if name not in names:
                    continue
                if required_constant is None:
                    self.found.append((self.stack[-1], mechanism, node))
                    break
                if constants is None:
                    constants = set(_string_constants(node))
                if required_constant in constants:
                    self.found.append((self.stack[-1], mechanism, node))
                    break
        if (
            self.scan_fast_import
            and self.stack[-1] != "<module>"
            and _FAST_IMPORT_CONSTANT in set(_string_constants(node))
        ):
            self.found.append((self.stack[-1], _FAST_IMPORT_MECHANISM, node))
        self.generic_visit(node)


def _iter_tracked_calls():
    for path in _iter_py_files():
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        has_fast_import = _FAST_IMPORT_CONSTANT.encode("ascii") in raw
        if not has_fast_import and not any(
            name.encode("ascii") in raw for name in _ALL_TRACKED_CALLEE_NAMES
        ):
            continue
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            raise AssertionError(
                f"{path}: failed to parse -- {exc}. This tripwire cannot "
                f"certify a file it cannot read."
            ) from exc
        tracker = _EnclosingFunctionTracker(scan_fast_import=has_fast_import)
        tracker.visit(tree)
        if not tracker.found:
            continue
        rel = path.relative_to(CORE_ROOT).as_posix()
        for func_name, mechanism, _call in tracker.found:
            yield rel, func_name, mechanism


@functools.cache
def _tracked_calls_once() -> tuple[tuple[str, str, str], ...]:
    # The tree is static for a test process; one walk serves every test that
    # only reads the result. The no-subprocess test walks uncached on purpose.
    return tuple(_iter_tracked_calls())


def _enumerate_commit_sites(calls=None):
    """Return {"module::function": mechanism} for every commit-argv site
    under coordinator_core/, excluding test modules (see _EXCLUDED_DIR_SEGMENTS).
    """
    sites: dict[str, str] = {}
    for rel, func_name, mechanism in (_iter_tracked_calls() if calls is None else calls):
        key = f"{rel}::{func_name}"
        sites.setdefault(key, mechanism)
    return sites


ALLOWLIST: dict[str, dict[str, object]] = {
    "ops/ceremony/commit_exec_bit.py::_handler": {
        "reason": "ineligible: commits with no pathspec at all, so a release "
        "keyed off \"what this commit covered\" has no bounded answer",
        "confirmed": True,
    },
    # DELIBERATELY RETAINED WHILE STALE (2026-08-25; re-measured 2026-09-06).
    # `test_no_stale_allowlist_entry` fails on FOUR rows now, not the two this
    # note first named -- `git_native.py::_commit_scoped_private_index`,
    # `fleet/_common.py::archive_and_commit`, `fleet/_common.py::
    # rm_and_commit` and `fleet/memo_send.py::_memo_send`. Every one names a
    # function that is alive and still lands a commit; each stopped matching
    # only because its landing moved onto a primitive this enumerator does not
    # match at enclosing-function granularity (a deeper `cas_ref`, a
    # `create_subprocess_exec` carrying no literal `"commit"`). Removing them
    # to get green would launder a coverage regression into a pass. Both functions are alive and still commit --
    # they stopped being `git commit` argv sites when the DR-211 plumbing rewrite
    # moved them to `git commit-tree` + `git update-ref`, a fifth mechanism this
    # enumerator does not track. So two live commit paths now sit outside the
    # tripwire entirely. The fix is a fifth tracked mechanism plus a release-
    # coverage decision for the plumbing shape, which is the plumbing rewrite's
    # premise to answer, not this allowlist's. Delete these rows only alongside
    # that decision.
    # Surfaced 2026-08-26 by the fifth tracked mechanism, not newly written:
    # both are `commit-tree`/`update-ref` landings that the exact-`"commit"`
    # constant match never saw, so they sat outside the tripwire exactly as
    # the two `_common.py` rows below did. Listed with the SAME disposition as
    # those, and for the same reason: the site is now accounted for, while
    # whether a plumbing landing needs release coverage stays the DR-211
    # rewrite's question to answer. `confirmed: False` is that open state.
    "ops/ceremony/git_native.py::_commit_scoped_private_index": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/git_native.py::commit_authored_content": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/git_native.py::commit_authored_new_file": {
        "reason": "release",
        "confirmed": False,
    },
    # VERIFIED INELIGIBLE, not asserted: `release_committed_claims(sid, paths)`
    # cannot be called without a session id, and neither function below has
    # one anywhere in its body (checked by AST, not by eye).
    "benchmarks/probe_commit_pipeline.py::one": {
        "reason": "ineligible: a benchmark fixture commit in a throwaway "
        "repo -- no session holds a claim over these paths, and the "
        "function threads no session id to release one with",
        "confirmed": True,
    },
    "benchmarks/commit_leg_profile.py::_commit": {
        "reason": "ineligible: a benchmark fixture commit in a throwaway "
        "clone -- no session holds a claim over these paths, and the "
        "function threads no session id to release one with",
        "confirmed": True,
    },
    "benchmarks/reverify_scope_selection.py::_commit": {
        "reason": "ineligible: a benchmark fixture commit in a throwaway "
        "repo -- no session holds a claim over these paths, and the "
        "function threads no session id to release one with",
        "confirmed": True,
    },
    "benchmarks/ask_gate_run_bound_process_budget.py::_seed_history": {
        "reason": "ineligible: a benchmark fixture commit in a throwaway "
        "repo -- no session holds a claim over these paths, and the "
        "function threads no session id to release one with",
        "confirmed": True,
    },
    "ops/ceremony/git_native.py::build_new_file_commit": {
        "reason": "ineligible: object-only commit builder that writes no ref "
        "and threads no session id; the caller that anchors the commit owns "
        "any claim release",
        "confirmed": True,
    },
    "warm/push_cadence.py::_land_tracking_ref": {
        "reason": "ineligible: advances a remote-tracking ref after a push "
        "and threads no session id to release a claim with",
        "confirmed": True,
    },
    "ops/handoff_human_gate_clear.py::human_gate_clear_sync": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run.py::_land_merge_artifacts": {
        "reason": "ineligible: already routed through the native commit_paths "
        "writer; lands only the run artifacts the merge commit left out, "
        "none of which the session claims",
        "confirmed": True,
    },
    "ops/handoff_archive_transition.py::_commit_retained_supersede_flip": {
        "reason": "ineligible: threads no session id -- it commits a "
        "supersede flip on a predecessor it did not itself claim",
        "confirmed": True,
    },
    "execute_plan_assemble/close_out_and_stamp.py::close_out_and_stamp": {
        "reason": "release",
        "confirmed": True,
    },
    "quick_wrap_assemble/__init__.py::_ship_landed_dispatch_sizings": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/memo_transition.py::_commit_terminal_write": {
        "reason": "release",
        "confirmed": True,
    },
    "archive_stamp.py::cs_resolve_memos": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/session/safe_commit_offer.py::_commit_group": {
        "reason": "release",
        "confirmed": True,
    },
    "architecture_survey/commit.py::commit_atlas": {
        "reason": "ineligible: commits the survey atlas under its own run; carries no claim-bearing session id",
        "confirmed": True,
    },
    "ceremony_common/run/driver.py::_commit_filed_rows": {
        "reason": "ineligible: commits run-filed rows for the ceremony run itself; no caller-supplied claim id",
        "confirmed": True,
    },
    "ops/reconcile_merge_conclude.py::_commit_merge": {
        "reason": "ineligible: concludes a merge in progress; no caller-supplied claim id",
        "confirmed": True,
    },
    "percolate/publish_lease.py::acquire": {
        "reason": "ineligible: lease commit on a scratch ref, not a claim-bearing worktree commit",
        "confirmed": True,
    },
    "session/claims.py::_first_commit_plan_if_untracked": {
        "reason": "ineligible: claims bookkeeping commit; it is the claim store, not a claim holder",
        "confirmed": True,
    },
    "benchmarks/ask_gate_run_bound_process_budget.py::_seed_history": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/ask_gate_run_bound_process_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/consolidate_brief_cost.py::_build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_dirty_scan_bytes.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/landing_worktree_sync_cost.py::_build": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/landing_worktree_sync_cost.py::measure_once": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/post_run_finish_bench.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/publish_under_live_engine.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/review_prep_peer_scale.py::_fast_import": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/run_landing_spike.py::land_core": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/run_landing_spike.py::land_scratch": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/sizing_assemble_process_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/validate_commit_machine_a_replay.py::inflate_index": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "ops/ceremony/git_native.py::build_new_file_commit": {
        "reason": "ineligible: object-only -- builds a commit object without moving a ref or touching the worktree; nothing lands, so no claim is due",
        "confirmed": True,
    },
    "ops/dispatch_emit/checkpoint_stamp.py::_land_stamp": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/fleet/_common.py::archive_and_commit_sync": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/handoff_human_gate_clear.py::human_gate_clear_sync": {
        "reason": "ineligible: the op rewrites the handoff in-process, never through a touch-recorded tool, so no session claim exists on it",
        "confirmed": True,
    },
    "ops/post_run_finish.py::_handler": {
        "reason": "release",
        "confirmed": True,
    },
    "warm/push_cadence.py::_land_tracking_ref": {
        "reason": "ineligible: CAS-moves a remote-tracking ref after a push; no commit is built and no worktree path lands",
        "confirmed": True,
    },
    "benchmarks/close_background_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/run_baton_cascade_full_path.py::build_corpus": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    # `fast_import_landing` (the SEVENTH mechanism): benchmark fixtures that seed
    # a throwaway repo's history through `git fast-import`. `build_real_shape`
    # moved its fixture commit to `_commit_dirs_fast_import` (cc8a14fbfe), so
    # the live site is the helper, not the caller.
    "benchmarks/terminal_commit_full_path.py::_commit_dirs_fast_import": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/doc_staleness_full_path.py::_build": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/maintenance_tier_budget.py::add_small_packs_and_loose": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/maintenance_tier_budget.py::_churn": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/lost_definition_leg_profile.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/probe_since_base_overlap.py::_fast_import": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/workweek_complete_brief_full_path.py::_build": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/close_review_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/close_without_script_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/engine_op_overhead_attribution.py::ensure_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/grind_terminal_commit_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/halted_record_commit_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/quick_wrap_brief_full_path.py::_build": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/terminal_commit_full_path.py::build_ask_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/terminal_commit_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/terminal_commit_full_path.py::build_mise_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/commit_v2_terminal_shape_full_path.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/halted_record_commit_full_path.py::build_incident_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/halted_record_commit_full_path.py::build_refire_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/run_baton_cascade_full_path.py::build_corpus": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/workstream_complete_brief_full_path.py::_build": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run.py::_attempt": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/ceremony/close_background.py::_land_close_commit": {
        "reason": "ineligible: lands only the paths the close legs wrote, none of which the session claims; the landing's own claims are released once by close_background._release_landed_claims",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run_fanout.py::_land_and_fan_out": {
        "reason": "ineligible: lands the fanout run's record files only; the session holds no claim on them",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run_halt.py::_land": {
        "reason": "ineligible: lands the halted run's record files only; the session holds no claim on them",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run_grind.py::_land": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/commit_v2.py::_attempt": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/push_outstanding.py::_record_tracking_ref": {
        "reason": "ineligible: advances a remote-tracking ref after a landed push; creates no commit and carries no claim",
        "confirmed": True,
    },
    "ops/dispatch_emit/halted_run_close_commit.py::commit_close_records": {
        "reason": "ineligible: lands the halted run's record files only; the session holds no claim on them",
        "confirmed": True,
    },
    "ops/dispatch_emit/plan_checkpoints_close.py::_handler": {
        "reason": "ineligible: lands an empty close commit carrying run-closed trailers anchored on the plan file; the session holds no claim on it",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_credited.py::_commit": {
        "reason": "ineligible: lands the run's credited paths under the run's own holds; the landing carries no caller-supplied claim id",
        "confirmed": True,
    },
    "ops/dispatch_emit/minted_records.py::settle": {
        "reason": "ineligible: lands the run's own minted-record manifest; the session holds no claim on those paths",
        "confirmed": True,
    },
    "ops/fleet/terminal_sizing_drain.py::land_moves": {
        "reason": "ineligible: lands sizing renames built from HEAD's own blobs; no claim-bearing session id",
        "confirmed": True,
    },
    "symbol_knowledge/agent_batches.py::_commit_sidecar": {
        "reason": "ineligible: commits the symbol-knowledge sidecar for a background job; carries no claim-bearing session id",
        "confirmed": True,
    },
    "benchmarks/baseline_export_cache_profile.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/commit_paths_pin_loop_budget.py::_call_once": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/commit_paths_pin_loop_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/hunk_split_large_file_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_credited_profile.py::leg_h_commit": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_leg_budget_profile.py::add_live_sibling_runs": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/review_prep_dirty_worktree.py::seed": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/submit_engine_ask_process_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "workstream_complete/directives_commit_tail.py::run_close_commit": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/fleet/_common.py::archive_and_commit_sync": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/fleet/_common.py::rm_and_commit": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/distill_apply_disposal.py::_land_disposal_commit": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/detached_render_commit.py::commit_own_artifact": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/git_native.py::commit_with_message_file": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/git_native.py::commit_with_message_file_pathspec_scoped": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/deliverable_cascade.py::_commit_mutated_paths": {
        "reason": "release",
        "confirmed": False,
    },
    # Engine-op landings added 2026-10-04/05: the cascade terminal mirrors
    # `_commit_mutated_paths` above; the two plan-frontmatter ops land through
    # `commit_authored_content`. Accounted for, release coverage still open.
    "ops/cascade_terminal_op.py::_commit": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/plan_gated_criteria_met.py::_handler": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/plan_narrow_criterion.py::_handler": {
        "reason": "release",
        "confirmed": False,
    },
    # REMOVED 2026-09-06, both rows naming a site that no longer exists in
    # any form -- distinct from the DELIBERATELY-RETAINED-WHILE-STALE rows
    # above, which name LIVE functions that merely stopped matching this
    # enumerator's mechanisms. Deleting one of those would launder a coverage
    # regression; deleting these two cannot, because there is no code left to
    # cover:
    #   - `ops/ceremony/commit_pipeline.py::commit` -- the whole module was
    #     killed (C4, docs/plans/2026-08-29-the-push-subsystem-leaves-and-
    #     then-the-pipeline-can-go.md); the file is not on disk.
    #   - `ops/session/boot_backstop.py::_commit_relocations` -- the module
    #     was gravestoned (K-059) and the producer went with it; the sibling
    #     roster in `commit_ledger/tests/test_producer_coverage.py` removed
    #     its own row for the same reason on 2026-08-27, and this one was
    #     missed in that pass.
    # Found by the enumerator 2026-09-06, not in the brief's seed list: the
    # completion-entry commit-ledger fold (AC5, state/handoffs/2026-08-29-
    # rebuild-completion-reconcile-commits-under-the-bar.md) lands its
    # one-file `commits:` rewrite through `commit_scoped` into the CALLING
    # session's own worktree -- structurally the sibling of
    # `_commit_and_push_origin_stub_close` two rows above, which lives in
    # this same module and carries "release". Listed with that disposition
    # rather than a new one. `confirmed: False`: unlike its sibling, this
    # leg threads no session id (see the function's own signature --
    # `worktree_root`, `entry_path`, `committed_sha`, `push_mode`), so
    # `release_committed_claims` is not wired here and the row states the
    # gap instead of implying coverage.
    "ops/ceremony/post_commit_tail.py::_run_completion_entry_fold": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/ceremony/post_commit_tail.py::_commit_and_push_origin_stub_close": {
        "reason": "release",
        "confirmed": True,
    },
    "backlog_grind_assemble/apply.py::_commit_one": {
        "reason": "release",
        "confirmed": False,
    },
    "benchmarks/op_fixtures.py::materialize_fixture_repo": {
        "reason": "ineligible: builds a disposable benchmark-harness fixture "
        "repo, not a live coordinator worktree -- no session claims exist "
        "to release",
        "confirmed": True,
    },
    "ops/workday_complete_step2_5_dirty_tree.py::_act_commit": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/workday_complete_step2_5_dirty_tree.py::_act_gitignore": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/workday_complete_step2_5_dirty_tree.py::adopt_ambiguous": {
        "reason": "release",
        "confirmed": False,
    },
    # Found by the enumerator, not in the brief's seed list. `_memo_send`'s
    # own commit_scoped call here is the SENDER-side receipt commit into the
    # calling session's own worktree (sent/ + ledger row) -- distinct from
    # `_commit_delivered_memo`'s RECEIVER-repo commit discussed in this
    # module's header docstring correction note. A same-tree commit against
    # this session's own claims, so "release" pending confirmation like the
    # other unconfirmed commit_scoped sites above.
    "ops/fleet/memo_send.py::_memo_send": {
        "reason": "release",
        "confirmed": False,
    },
    # Found by the enumerator, not in the brief's seed list. `percolate`'s
    # smack-round commit lands into `context.dest_repo_root` -- a mirrored
    # DESTINATION repo the percolate tool writes into, not the calling
    # session's own worktree, so no session claims exist there to release
    # (same shape as `benchmarks/op_fixtures.py::materialize_fixture_repo`
    # above).
    "percolate/round.py::step_commit": {
        "reason": "ineligible: commits into percolate's mirrored destination "
        "repo (context.dest_repo_root), not the calling session's own "
        "worktree -- no session claims exist there to release",
        "confirmed": True,
    },
    "git/commit.py::commit_paths": {
        "reason": "release",
        "confirmed": False,
    },
    # Newly visible via the SIXTH mechanism. The DR-211 plumbing rewrite's
    # own in-process spine committer -- the function `cas_ref` is actually
    # called FROM, shared by `ops/fleet/_common.py::archive_and_commit` /
    # `::rm_and_commit` (already listed above, both "release"/unconfirmed,
    # both flagged DELIBERATELY RETAINED WHILE STALE for the same DR-211
    # plumbing-shape release-coverage question) and by
    # `ops/ceremony/git_native.py::_commit_scoped_private_index` /
    # `::commit_authored_content` (also already listed above). Same open
    # question, same disposition, now visible at the primitive itself rather
    # than only at its `"commit-tree"`-string-bearing callers.
    "ops/ceremony/git_native.py::_commit_via_head_spine": {
        "reason": "release",
        "confirmed": False,
    },
    "ops/archive_auto_memory_rows.py::main": {
        "reason": "release",
        "confirmed": False,
    },
    # VERIFIED INELIGIBLE by reading the body: writes a content-addressed
    # blob and swaps a `refs/coordinator/inbox/<filename>/<commit-sha>`
    # anchor ref via `cas_ref` (the sixth mechanism) -- not a commit at all,
    # no worktree pathspec, no branch ref, and so no session claim over any
    # path for `release_committed_claims` to act on.
    "ops/fleet/_memo_anchor.py::write_anchor": {
        "reason": "ineligible: a `cas_ref` anchor-ref write (blob + ref CAS "
        "under refs/coordinator/inbox/), not a commit -- no worktree paths "
        "or session claim exist here to release",
        "confirmed": True,
    },
    "benchmarks/land_blobs_bar_profile.py::_write_landing": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_blobs_bar_profile.py::add_live_sibling_runs": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "ops/ceremony/hand_land.py::hand_land": {
        "reason": "ineligible: lands the caller's named paths through the native "
        "`commit_paths` writer (the sanctioned committer); threads no session id "
        "to release a claim with",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_blobs.py::_publish": {
        "reason": "ineligible: lands a reviewed run's declared blobs under the "
        "run's own recorded holds through `run_landing`'s in-process writer and one "
        "`cas_ref`; threads no session id to release a claim with",
        "confirmed": True,
    },
    # VERIFIED INELIGIBLE by reading the body: commits into
    # VERIFIED INELIGIBLE by reading the body: commits into
    "ops/fleet/memo_migrate_group_em_inbox.py::_deliver": {
        "reason": "ineligible: commits a migrated memo into the RECEIVER's "
        "repo (same shape as memo_send's `to:`/`cc:` legs), never the "
        "migrating session's worktree -- no session claims exist there "
        "to release",
        "confirmed": True,
    },
    # VERIFIED INELIGIBLE by reading the body: commits into
    "ops/fleet/memo_migrate_group_em_inbox.py::_remove_home_copy": {
        "reason": "ineligible: commits only the removal of one migrated "
        "memo from the Group EM home's inbox; threads no session id and "
        "carries no claim this session holds",
        "confirmed": True,
    },
    "ops/review_freeze_diff.py::freeze_diffs_batch": {
        "reason": "release",
        "confirmed": False,
    },
    # VERIFIED INELIGIBLE by reading the body: commits into
    "ops/tracker/push_suggestion.py::_commit_envelope": {
        "reason": "ineligible: commits into the receiver repo (peer "
        "delivery, same shape as memo_send's `to:`/`cc:` legs), never the "
        "sending session's own worktree -- no session claims exist there "
        "to release",
        "confirmed": True,
    },
    "ops/fleet/_receiver_landing.py::apply_receiver_landing": {
        "reason": "ineligible: mints/switches a branch ref via `cas_ref` and "
        "the HEAD symref -- no commit is authored, no pathspec, no session id",
        "confirmed": True,
    },
    "ops/dispatch_emit/checkpoint_stamp.py::_land_stamp": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/research_close.py::_close_archived": {
        "reason": "ineligible: threads no session id (params carry none), so "
        "there is no id to release claims under",
        "confirmed": True,
    },
    "warm/push_cadence.py::_push_foreign": {
        "reason": "ineligible: pushes a branch and advances a remote-tracking "
        "ref -- no commit, no worktree paths, no session id",
        "confirmed": True,
    },
    "hooks/session_start_cloud_focus.py::write_anchor_commit": {
        "reason": "ineligible: lands an empty anchor commit reusing HEAD's "
        "own tree at session start -- zero pathspec, and the session id is "
        "only a message trailer, so no path claim exists to release",
        "confirmed": True,
    },
    "ops/dispatch_emit/combined_landing.py::_commit_index": {
        "reason": "ineligible: commits the already-staged index tree with no "
        "pathspec; the caller (dispatch.land_combined_index) credits the runs "
        "after the commit, and no session id reaches this helper",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_run.py::_land_merge_artifacts": {
        "reason": "ineligible: follow-on commit of run artifacts after the "
        "merge commit already landed; the land_run caller owns the claim "
        "release for the whole landing, and this helper threads no session id",
        "confirmed": True,
    },
    "benchmarks/distill_disposal_large_corpus.py::build_corpus": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_slow_disk_profile.py::build_land_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/submit_hook_resume_emit.py::_seed_plan_and_sizing": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/submit_hook_resume_emit.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/submit_hook_resume_emit.py::seed_resume_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/updatedocs_gates_cold_full_path.py::ensure_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "git/kept_pin.py::pin_kept": {
        "reason": "ineligible: writes a pin commit of blob references "
        "under a kept-blobs ref via `cas_ref`; touches no worktree "
        "path and threads no session id, so no claim exists to release",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_remainder.py::land": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/dispatch_emit/land_remainder.py::_land_snapshot": {
        "reason": "release",
        "confirmed": True,
    },
    "ops/dispatch_emit/run_close_parts.py::part_closes": {
        "reason": "ineligible: pure outcome computation; its commit_paths "
        "parameter is a read-only commit-to-files lookup, no commit is made",
        "confirmed": True,
    },
    "benchmarks/ask_gate_run_bound_process_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/consolidate_brief_cost.py::_build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_dirty_scan_bytes.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/publish_under_live_engine.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/review_prep_peer_scale.py::_fast_import": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/sizing_assemble_process_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/validate_commit_machine_a_replay.py::inflate_index": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/distill_bookkeeping_bench.py::build_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/update_docs_ops_budget.py::ensure_ops_fixture": {
        "reason": "ineligible: benchmark fixture seeding a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "ops/dispatch_emit/run_landing.py::_commit": {
        "reason": "ineligible: run_landing has no production caller yet (the dormant rebuild of dispatch.land_run); land_run._attempt releases for the live path, and the wire-in must add the release here before run_landing goes live",
        "confirmed": False,
    },
    "ops/dispatch_emit/run_landing.py::_fallback_commit": {
        "reason": "ineligible: run_landing has no production caller yet (the dormant rebuild of dispatch.land_run); land_run._attempt releases for the live path, and the wire-in must add the release here before run_landing goes live",
        "confirmed": False,
    },
    "ops/dispatch_emit/run_landing.py::_land_siblings": {
        "reason": "ineligible: run_landing has no production caller yet (the dormant rebuild of dispatch.land_run); land_run._attempt releases for the live path, and the wire-in must add the release here before run_landing goes live",
        "confirmed": False,
    },
    "ops/fleet/_receiver_materialize.py::materialize_memo": {
        "reason": "ineligible: commits a delivered memo into the receiver repo, never the sending session's own worktree -- no session claims exist there to release",
        "confirmed": True,
    },
    "benchmarks/backfill_run_records_batch.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/catalog_entry_landing_replay.py::_init_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/comment_lint_budget.py::_commit": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/commit_v2_dirty_tree_scaling.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/drain_fire_land_replay.py::_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/emit_worker_e2e.py::_build_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/ended_run_hunk_owner_replay.py::_seed_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/fleet_memo_claim_replay.py::_build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/halted_record_commit_full_path.py::build_pair_split_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/halted_record_commit_full_path.py::peer_moves_head": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/joint_land_reply_budget.py::build_cycle": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_gate_stall_probe.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_integrity_leg_profile.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_halt_path_profile.py::_own_dirt": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/land_run_halt_path_profile.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/landing_pack_count_bound.py::_build_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/landing_pack_count_bound.py::measure": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/landing_test_gate_reuse.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/measured_rev_dirty_tree_budget.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/percolate_publish_git_native_cost.py::build_fixture": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/percolate_publish_git_native_cost.py::change_source": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/percolate_publish_git_native_cost.py::land_staging": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/publish_cross_process_reuse_probe.py::build_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/staged_not_landed_halt_replay.py::_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "benchmarks/submit_bug_blitz_door_outcomes.py::_build_repo": {
        "reason": "ineligible: benchmark fixture commit in a throwaway repo; no claims exist",
        "confirmed": True,
    },
    "ops/baton_bulk_set.py::_run_locked": {
        "reason": "ineligible: the op takes no session id, so there is none to release claims with",
        "confirmed": True,
    },
    "ops/fleet/_memo_anchor.py::write_pin": {
        "reason": "ineligible: CAS-creates a pin ref at an already-landed commit; no commit is built and no worktree path lands",
        "confirmed": True,
    },
    "ops/fleet/_upstream_delivery.py::_land": {
        "reason": "ineligible: authors one new memo file in the receiver repo; no session holds a claim on it",
        "confirmed": True,
    },
    "ops/fleet/_upstream_delivery.py::_land_on_head_branch": {
        "reason": "ineligible: authors one new memo file in the receiver repo; no session holds a claim on it",
        "confirmed": True,
    },
    "ops/research_promote_out.py::promote_landed": {
        "reason": "release",
        "confirmed": True,
    },
}


def test_enumerator_walks_a_sane_file_count_with_no_subprocess():
    file_count = sum(1 for _ in _iter_py_files())
    assert 100 < file_count < 5000, (
        f"walked {file_count} non-test .py files under coordinator_core/ -- "
        "expected roughly a few hundred to low thousands; investigate "
        "whether the walk started recursing into something it should prune "
        "(.git/, a venv, __pycache__) rather than raising this bound."
    )

    import subprocess
    import unittest.mock as mock

    with mock.patch("subprocess.run", side_effect=AssertionError(
        "enumerator must not spawn git -- it reads source, not history"
    )), mock.patch("subprocess.Popen", side_effect=AssertionError(
        "enumerator must not spawn git -- it reads source, not history"
    )):
        _enumerate_commit_sites()


def test_enumerator_catches_all_four_mechanisms():
    sites = _enumerate_commit_sites(_tracked_calls_once())
    by_mechanism: dict[str, list[str]] = {}
    for rel, func_name, mechanism in _tracked_calls_once():
        by_mechanism.setdefault(mechanism, []).append(f"{rel}::{func_name}")

    # `asyncio_create_subprocess_exec` is deliberately NOT in this set as of
    # 2026-08-26: DR-211's plumbing rewrite moved every asyncio site off plain
    # `git commit` onto `commit-tree`/`update-ref`, so that bucket is
    # legitimately empty and asserting it non-empty pins a shape the tree no
    # longer has. `commit_tree_plumbing` is where those sites went, and is
    # asserted in its place -- the count stays four and the enumerator now
    # covers strictly more than it did, not less.
    # `cas_ref_landing` (chunk C2, 2026-08-30) is the SIXTH mechanism and the
    # first that is OUTCOME-keyed rather than string-keyed -- see the module
    # docstring's tradeoff note. Added to this non-empty set for the same
    # false-green reason as every other bucket here: a change that silently
    # stopped the walk from tracking `cas_ref` calls would otherwise pass
    # green while losing coverage of every native (zero-spawn) committer.
    expected_mechanisms = {
        "commit_tree_plumbing",
        "_run_git_helper",
        "git_native._git",
        "cas_ref_landing",
        "fast_import_landing",
    }
    missing = expected_mechanisms - set(by_mechanism)
    assert not missing, (
        f"enumerator found zero sites for mechanism(s) {missing!r} -- this "
        "is a false-green: the walk is no longer catching all four "
        "unrelated commit-argv shapes the plan requires it to catch."
    )
    for mechanism in expected_mechanisms:
        assert by_mechanism[mechanism], f"mechanism {mechanism!r} had no sites"

    assert sites, "enumerator found no commit sites at all -- walk is broken"


def test_no_unlisted_commit_site():
    """AC: every enumerated commit-argv site must be in ALLOWLIST. An
    unlisted site fails loudly with the exact remediation: add the release
    call (site is now `release_committed_claims`-covered, so mark it
    "release"), or add an allowlist entry with a stated ineligibility
    reason.
    """
    sites = _enumerate_commit_sites(_tracked_calls_once())
    unlisted = sorted(set(sites) - set(ALLOWLIST))
    assert not unlisted, (
        "New git-commit argv construction site(s) found outside the "
        "allowlist in coordinator_core/ops/ceremony/tests/"
        "test_commit_route_release_tripwire.py:\n  "
        + "\n  ".join(unlisted)
        + "\n\nFor each: either wire a `release_committed_claims` call at "
        "the site and add it to ALLOWLIST with reason \"release\", or add "
        "it to ALLOWLIST with an explicit `\"ineligible: <why>\"` reason. "
        "A commit site is never silently unaccounted for."
    )


#: Allowlist keys whose module ships only in the engine source tree. An entry is
#: exempt from the stale check only while its module is absent; where the module
#: exists, the entry is held to the enumerated sites like any other.
_SOURCE_TREE_ONLY_SITES = frozenset(
    {"percolate/round.py::step_commit", "percolate/publish_lease.py::acquire"}
)


def test_no_stale_allowlist_entry():
    sites = _enumerate_commit_sites(_tracked_calls_once())
    absent_modules = {
        key
        for key in _SOURCE_TREE_ONLY_SITES
        if not (CORE_ROOT / key.split("::", 1)[0]).is_file()
    }
    stale = sorted(set(ALLOWLIST) - set(sites) - absent_modules)
    assert not stale, (
        "Stale allowlist entries name commit sites that no longer exist "
        "(renamed, removed, or merged away) -- remove them or fix the key:\n  "
        + "\n  ".join(stale)
    )


def test_every_allowlist_entry_has_a_reason():
    for key, entry in ALLOWLIST.items():
        reason = entry.get("reason")
        assert isinstance(reason, str) and reason, f"{key} has no reason"
        assert reason == "release" or reason.startswith("ineligible:"), (
            f"{key} reason {reason!r} is neither \"release\" nor an "
            "\"ineligible: <why>\" string"
        )


@pytest.mark.parametrize(
    "key",
    sorted(k for k, v in ALLOWLIST.items() if not v.get("confirmed", False)),
)
def test_unconfirmed_entries_are_visibly_tracked(key):
    assert key in ALLOWLIST
