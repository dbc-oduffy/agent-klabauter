"""
Tests pinning the set of production commit-issuing mechanisms the commit
ledger (C1/C5) must cover (C11).

Spec backlink: state/dispatch-briefs/2026-08-19-the-baton-carries-its-commits/C11.md
Spec backlink: state/lessons/2026-08-18-a-ruling-applied-at-one-door-leaves-the-siblings-unswept-7c3e1f9a4d22.yaml

AC13/AC14: every production commit path either writes a ledger entry, or
appears in an explicit exempt list with a stated reason -- enumerated by
MECHANISM (a literal git ``commit``/``commit-tree`` argv shape), never by
the one door C5 opened first. A fourth (or fifth) commit path introduced
anywhere under ``coordinator_core/`` must fail this test until it is either
wired to the ledger (``coordinator_core.contract.apply_base.
record_ledger_entry``) or added to ``_EXEMPT_PRODUCERS`` with a reason --
the exact failure mode this plan's lesson names (a ruling applied at one
door left three siblings unswept for thirteen days).

Detection shape: a repo-wide scan for the literal git-argv-list opening
``["commit"`` / ``["commit-tree"`` (matched against the CODE portion of
each line only, i.e. everything before a ``#`` -- a comment referencing the
shape, such as ``bash_guards/block_subagent_commit.py``'s own inventory
comment, is not itself a producer). Test files (``tests/`` dirs and any
``test_*.py`` basename) are excluded -- this scan is for PRODUCTION commit
mechanisms only.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CORE = _REPO_ROOT / "coordinator_core"

#: A literal git argv list opening with a commit-creating subcommand --
#: ``"commit"`` (git commit[-m]/--pathspec-from-file) or ``"commit-tree"``
#: (the private-index plumbing entrypoint `git_native.py` shares between
#: `commit_scoped` and `commit_authored_content`). Matches the argv-literal
#: convention every producer in this repo already writes ("never a bare
#: `git commit`, never shell=True" -- see each producer's own docstring),
#: so a NEW raw-commit call site is caught by this same shape. The lookbehind
#: excludes a dict subscript like `report["commit"]`, which is not an argv list.
_COMMIT_ARGV_RE = re.compile(r'(?<![\w\])])\[\s*["\']commit(-tree)?["\']')

#: Producers wired to the ledger (C5/C11) -- each file below is expected to
#: call (or, for `git_native.py`, contain the deferred import of)
#: `apply_base.record_ledger_entry` as the LAST step after its own commit
#: lands. `git_native.py` also carries `commit_scoped`'s own commit-tree
#: plumbing, reached exclusively via `ceremony.scoped_git_commit` -- itself
#: ledger-wired at C5, so it is covered without a second, direct write
#: inside `git_native.py` for that call path.
_WIRED_PRODUCERS = {
    "backlog_grind_assemble/apply.py",
    "contract/apply_base.py",
    "ops/ceremony/git_native.py",
}

#: Producers this scan finds that are NOT ledger-wired, with a stated
#: reason each -- AC13's explicit-exempt-list half.
#: Producers that import `commit_ledger` directly (NOT via
#: `apply_base.record_ledger_entry`) -- kept as a separate set from
#: `_WIRED_PRODUCERS` rather than folded in, because `_WIRED_PRODUCERS` is
#: also the set `test_every_wired_producer_references_record_ledger_entry`
#: checks for a `record_ledger_entry` reference, and these producers don't
#: have one. Measured live on 2026-08-19: `scoped_git_commit.py` was the
#: file where a module-level `commit_ledger` import was actually introduced
#: and actually de-registered `ceremony.scoped_git_commit`, `session.
#: boot_sweep` and `session.sweep_consumed_handoffs` at once --
#: `test_producers_never_import_commit_ledger_at_module_level` scanned the
#: UNION of this set and `_WIRED_PRODUCERS` so that incident's own module
#: stayed covered.
#:
#: `scoped_git_commit.py` itself is gone -- killed outright (K-045,
#: `state/kill-ledger.md`, landed `c07062c99`, PM ruling: kill means kill
#: forever, no resurrection). Recover the pre-kill text with `git show
#: c07062c99^:coordinator_core/ops/ceremony/scoped_git_commit.py` if the
#: 2026-08-19 incident shape ever needs re-reading. Row retired, not
#: dropped silently; do not re-add the filename here. Do not merge this set
#: back into `_WIRED_PRODUCERS`.
_DIRECT_COMMIT_LEDGER_IMPORTERS: set[str] = set()

_EXEMPT_PRODUCERS = {
    "benchmarks/catalog_entry_landing_replay.py": (
        "benchmark fixture builder (`_init_repo` seed commit) -- seeds the "
        "disposable temp repos the catalog-entry landing replay lands into; "
        "not a production commit path."
    ),
    "benchmarks/op_fixtures.py": (
        "benchmark fixture builder -- seeds a synthetic, disposable temp "
        "repo (no real baton/handoff owns it) purely to give benchmark "
        "harnesses a realistic git history to measure against; not a "
        "production commit path."
    ),
    "benchmarks/handoff_supersede_baseline.py": (
        "benchmark fixture builder (`build_fixture`) -- seeds a disposable "
        "temp repo so the handoff-supersede baseline has a git history to "
        "measure; same shape as `benchmarks/op_fixtures.py`, not a "
        "production commit path."
    ),
    "benchmarks/land_gate_reach_profile.py": (
        "benchmark fixture builder -- commits into a throwaway clone so the "
        "land-gate reach profile has a history to measure; not a production "
        "commit path."
    ),
    "benchmarks/land_run_run_count_scaling.py": (
        "benchmark fixture builder -- commits a foreign change into a "
        "throwaway fixture repo for the later-commits landing case; not a "
        "production commit path."
    ),
    "group_em/gem_home.py": (
        "`_record_migration` commits the CLAUDE.md to AGENTS.md rename in the "
        "G-EM home repo; no baton or handoff owns that commit (same shape as "
        "`group_em/gem_home_sync.py`), so there is no ledger entry to record."
    ),
    "ops/dispatch_emit/land_run.py": (
        "`_post_land_commit` builds a dangling `commit-tree` commit in a "
        "throwaway index for the land gate's post-land tree; no ref moves, so "
        "there is no landed commit to record."
    ),
    "session/fleet_memo_claim.py": (
        "`_build_commit` makes the parentless `commit-tree` commit a memo "
        "claim ref points at; not a worktree commit and owned by no baton or "
        "handoff."
    ),
    "benchmarks/land_run_leg_budget_profile.py": (
        "benchmark fixture builder -- commits a synthetic record dir into a "
        "disposable fixture repo for the `dispatch.land_run` leg profile; not "
        "a production commit path."
    ),
    "benchmarks/terminal_sizing_drain_budget.py": (
        "benchmark fixture builder -- seeds a throwaway corpus repo for the "
        "terminal-sizing drain budget; not a production commit path."
    ),
    "benchmarks/run_landing_spike.py": (
        "benchmark fixture builder (`build_fixture` seed commit) -- seeds a "
        "disposable temp repo so the run-landing spike has a history to land "
        "into; not a production commit path."
    ),
    "benchmarks/land_blobs_bar_profile.py": (
        "benchmark fixture builder (`add_live_sibling_runs`) -- commits sibling "
        "runs into a managed temp fixture repo for the declared-blob landing "
        "bar profile; not a production commit path."
    ),
    "benchmarks/landing_render_spike.py": (
        "benchmark fixture builder (`build_fixture` seed commit) -- seeds a "
        "tmp repo the landing render spike lands into; not a production "
        "commit path."
    ),
    "gem_inbox_apply.py": (
        "`apply_manifest` lands one scoped `git commit -- <pathspec>` of a "
        "fleet-inbox-blitz apply manifest in the G-EM home repo; no baton or "
        "handoff owns that commit (same shape as `group_em/gem_home_sync.py`), "
        "so there is no ledger entry to record."
    ),
    "group_em/gem_home_sync.py": (
        "commit-pull-push of the G-EM home repo at handoff and quick-wrap; "
        "no baton or handoff owns that commit, so there is no ledger entry to "
        "record."
    ),
    "git/commit.py": (
        "the `commit-tree -S` signing seam (`_sign_commit_tree`) inside "
        "`commit_paths`, the single commit path that replaced the killed "
        "`scoped_git_commit`. Not wired here: the ledger write belongs to "
        "the op handler, and `ops/ceremony/commit_v2.py` (the "
        "`ceremony.commit` handler) calls `apply_base.record_ledger_entry` "
        "after `commit_paths` lands -- same split as `git_native.py`. "
        "Direct `commit_paths` callers outside that handler "
        "(e.g. `ops/review_freeze_diff.py`) are not ledger-covered by this "
        "scan, which is argv-literal only."
    ),
    "ops/ceremony/commit_exec_bit.py": (
        "pre-existing raw-commit producer, NOT one of the three sweep "
        "targets this chunk's brief named (backlog_grind_assemble/apply.py, "
        "contract/apply_base.py, git_native.commit_authored_content) -- "
        "already inventoried as a recognized committing op by "
        "bash_guards/block_subagent_commit.py's own registered-ops comment. "
        "Left unwired here rather than silently widened past this chunk's "
        "brief scope; flagged for a follow-up sweep, not fixed in C11."
    ),
    "ops/workday_complete_step2_5_dirty_tree.py": (
        "pre-existing raw-commit producer (`_act_commit` / the .gitignore "
        "auto-commit arm), NOT one of the three sweep targets this chunk's "
        "brief named. Found by this chunk's own mechanism sweep but out of "
        "scope to wire here -- left unwired and flagged for a follow-up "
        "sweep rather than silently widened past this chunk's brief scope."
    ),
    # ops/session/boot_backstop.py carried a deferral row here until
    # 2026-08-27. It is gone, not deferred: the module was gravestoned (K-059)
    # and its `_commit_relocations` producer went with it. A deferral row for a
    # deleted file is the stale-roster hazard this ledger exists to catch, so it
    # is removed rather than left to read as outstanding work.
    "architecture_survey/commit.py": (
        "`commit_atlas` commits the survey atlas/ledger paths under its own "
        "run; no baton or handoff owns the commit, so there is no ledger "
        "entry to record. Pathspec-scoped."
    ),
    "ops/reconcile_merge_conclude.py": (
        "`_commit_merge` concludes an open reconcile merge (`git commit "
        "--no-edit`); the merge commit belongs to no baton or handoff and "
        "carries no claim-bearing session id."
    ),
    "percolate/publish_lease.py": (
        "`acquire` builds the publish-lease commit with `commit-tree` on a "
        "scratch ref; not a worktree commit and owned by no baton or handoff."
    ),
    "sidecar_reap.py": (
        "reaps run-report sidecars with a `--pathspec-from-file` commit of "
        "the reaped sidecar paths; housekeeping owned by no baton or handoff."
    ),
    "percolate/round.py": (
        "NEW producer (`step_commit`), found 2026-08-25 -- commits into "
        "`context.dest_repo_root`, a SIBLING repo mirror, not this repo's "
        "own tree; whether a ledger meant to track this repo's commits "
        "should also record a commit landed in a different repo's history "
        "is an open design question, not a mechanical wiring gap. The file "
        "is also under active concurrent edit by another dispatched session "
        "on this branch. Left unwired and flagged for a follow-up sweep."
    ),
}

#: `_EXEMPT_PRODUCERS` rows whose file may not be in the tree; each counts as
#: stale only while the file exists and the scan finds no argv in it.
_EXEMPT_IF_PRESENT = {"benchmarks/land_run_run_count_scaling.py"}

#: Named exemptions INSIDE a `_WIRED_PRODUCERS` file. The argv scan above is
#: per-file, so listing `git_native.py` as wired hides every `commit-tree`
#: function in it; this pins them per function instead.
#: key = (file relative to `coordinator_core/`, function name).
_EXEMPT_COMMIT_TREE_FUNCTIONS = {
    ("ops/ceremony/git_native.py", "commit_tree_merge"): (
        "sole caller `ops/ceremony/push.py::_rebase_onto_fetched_ref` (push "
        "ladder divergence recovery). The merge authors no content -- its tree "
        "is a clean merge-tree of two already-ledgered lines -- so there is no "
        "baton-owned work to attribute, and a row would add a committer/"
        "handoff resolve plus a ledger write to the push hot path against the "
        "brightline spawn budget. APM ruling 2026-10-06: no ledger wiring."
    ),
}

#: `git_native.py` functions that issue `commit-tree` and ARE ledger-covered
#: (`record_ledger_entry` at the op handler / after the CAS lands).
_LEDGERED_COMMIT_TREE_FUNCTIONS = {
    ("ops/ceremony/git_native.py", "_commit_scoped_private_index"),
    ("ops/ceremony/git_native.py", "commit_authored_content"),
}


def _functions_issuing_commit_tree(rel: str) -> set[tuple[str, str]]:
    """Top-level functions in `rel` whose body holds the string literal
    `"commit-tree"` (an argv element)."""
    import ast

    tree = ast.parse((_CORE / rel).read_text(encoding="utf-8"))
    found = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and sub.value == "commit-tree":
                found.add((rel, node.name))
                break
    return found


def _iter_source_files():
    for path in _CORE.rglob("*.py"):
        rel = path.relative_to(_CORE).as_posix()
        if "/tests/" in f"/{rel}" or rel.startswith("tests/"):
            continue
        if "__pycache__" in rel:
            continue
        if Path(rel).name.startswith("test_"):
            continue
        yield path, rel


def _scan_commit_argv_producers() -> dict:
    found: dict[str, list[int]] = {}
    for path, rel in _iter_source_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = []
        for i, line in enumerate(text.splitlines()):
            code_part = line.split("#", 1)[0]
            if _COMMIT_ARGV_RE.search(code_part):
                lines.append(i + 1)
        if lines:
            found[rel] = lines
    return found


def _stale_producers(known: set[str], found: set[str], root: Path) -> list[str]:
    """Pinned producers the scan no longer finds, minus an absent `_EXEMPT_IF_PRESENT` file."""
    return sorted(
        rel for rel in known - found
        if rel not in _EXEMPT_IF_PRESENT or (root / rel).exists()
    )


def test_commit_argv_producers_are_the_pinned_set() -> None:
    """Every file containing a literal commit-creating git argv element is
    either wired to the ledger or explicitly exempted -- a new file
    introducing one (an unenumerated commit path) fails this test until it
    is wired (`apply_base.record_ledger_entry`) or added to
    `_EXEMPT_PRODUCERS` with a stated reason (AC13/AC14)."""
    found = _scan_commit_argv_producers()
    known = _WIRED_PRODUCERS | set(_EXEMPT_PRODUCERS)

    unknown = sorted(set(found) - known)
    assert not unknown, (
        f"New commit-argv producer(s) found, not in the pinned set: {unknown} "
        "-- wire the ledger (coordinator_core.contract.apply_base."
        "record_ledger_entry) or add an explicit entry to _EXEMPT_PRODUCERS "
        "with a stated reason."
    )

    stale = _stale_producers(known, set(found), _CORE)
    assert not stale, (
        f"Pinned producer(s) no longer found by the scan: {stale} -- the "
        "enumeration is stale (the mechanism moved/was removed); update "
        "_WIRED_PRODUCERS/_EXEMPT_PRODUCERS to match the current set."
    )


def test_an_if_present_exemption_is_stale_only_when_its_file_lost_the_argv(tmp_path) -> None:
    rel = next(iter(_EXEMPT_IF_PRESENT))
    other = "sidecar_reap.py"

    assert _stale_producers({rel, other}, set(), tmp_path) == [other]

    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("x = 1\n", encoding="utf-8")
    assert _stale_producers({rel}, set(), tmp_path) == [rel]


def test_land_run_commit_tree_stays_the_dangling_post_land_commit() -> None:
    """The `land_run.py` exemption covers one dangling commit; another commit
    argv in the landing module voids the reason."""
    rel = "ops/dispatch_emit/land_run.py"
    assert _functions_issuing_commit_tree(rel) == {(rel, "_post_land_commit")}
    assert len(_scan_commit_argv_producers()[rel]) == 1


def test_every_wired_producer_references_record_ledger_entry() -> None:
    """Each `_WIRED_PRODUCERS` file actually references
    `record_ledger_entry` (a call, or -- for `git_native.py` -- the
    deferred import plus call) -- catching a wiring regression (the call
    site quietly removed) independently of the argv-shape scan above."""
    for rel in sorted(_WIRED_PRODUCERS):
        text = (_CORE / rel).read_text(encoding="utf-8")
        assert "record_ledger_entry" in text, (
            f"{rel}: expected a record_ledger_entry call/import (C11 ledger "
            "wiring) -- not found."
        )


def test_producers_never_import_commit_ledger_at_module_level() -> None:
    """`commit_ledger.store`/`classify` import back into `coordinator_core.ops`
    (`resolve_swept_baton`, `review_brightline_gate`), so a MODULE-LEVEL
    `commit_ledger` import in a producer closes a cycle: anything importing
    `commit_ledger.store` before `coordinator_core.ops` leaves the store
    partially initialized and the producer's op fails to register. Measured
    live on 2026-08-19 -- that ordering de-registered `ceremony.
    scoped_git_commit`, `session.boot_sweep` and `session.
    sweep_consumed_handoffs` at once. The import must stay function-local in
    every producer; this pins that, and an AST check costs no subprocess.

    Scans `_WIRED_PRODUCERS | _DIRECT_COMMIT_LEDGER_IMPORTERS` -- the union,
    not `_WIRED_PRODUCERS` alone, so a direct importer like
    `scoped_git_commit.py` (the file the 2026-08-19 incident actually
    happened in) stays covered even though it doesn't call
    `record_ledger_entry`.
    """
    import ast

    for rel in sorted(_WIRED_PRODUCERS | _DIRECT_COMMIT_LEDGER_IMPORTERS):
        tree = ast.parse((_CORE / rel).read_text(encoding="utf-8"))
        offenders = [
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and (node.module or "").startswith("coordinator_core.commit_ledger")
        ]
        assert not offenders, (
            f"{rel}: module-level commit_ledger import(s) {offenders} -- these "
            "must be function-local; a module-level import re-creates the "
            "partially-initialized-module cycle that de-registers this "
            "producer's op."
        )


def test_apply_base_never_imports_coordinator_core_ops_at_module_level() -> None:
    """`contract/apply_base.py` must not import anything under
    `coordinator_core.ops` at module level.

    A second, distinct edge from the `commit_ledger` one above, and the guard
    above would not have caught it: `coordinator_core.ops`'s package import is
    EAGER, and `ops/session/boot_sweep.py` name-imports back out of
    `apply_base` (`from ...apply_base import resolve_explicit_session_id`). A
    name-import cannot tolerate a partially-initialized module, so any process
    that imports `apply_base` before `coordinator_core.ops` loses
    `session.boot_sweep` and `session.sweep_consumed_handoffs` from the
    registry.

    Measured on this tree 2026-08-19: `import coordinator_core.contract.
    apply_base` then `import coordinator_core.ops` registered 257 ops instead
    of 259, at exit 0, with the failure visible only as a log line -- nothing
    treats under-registration as a process-level failure. C11 introduced this
    edge (pre-C11 `apply_base.py` had no `coordinator_core.ops` import at all)
    and it is fixed by keeping the import inside `_ledger_kind_and_weight`.
    """
    import ast

    rel = "contract/apply_base.py"
    tree = ast.parse((_CORE / rel).read_text(encoding="utf-8"))
    offenders = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("coordinator_core.ops")
    ]
    offenders += [
        alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name.startswith("coordinator_core.ops")
    ]
    assert not offenders, (
        f"{rel}: module-level coordinator_core.ops import(s) {offenders} -- "
        "these must be function-local. coordinator_core.ops imports eagerly "
        "and boot_sweep name-imports back out of this module, so a "
        "module-level import here de-registers session.boot_sweep and "
        "session.sweep_consumed_handoffs for any process importing this "
        "module first."
    )


def test_git_native_commit_tree_functions_are_ledgered_or_named_exempt() -> None:
    """`git_native.py` is whole-file listed in `_WIRED_PRODUCERS`, so the
    per-file argv scan cannot see a `commit-tree` function inside it that
    writes no ledger row. Pin them per function: every one is either in
    `_LEDGERED_COMMIT_TREE_FUNCTIONS` or carries a named reason in
    `_EXEMPT_COMMIT_TREE_FUNCTIONS`, and the only exempt one is
    `commit_tree_merge`."""
    rel = "ops/ceremony/git_native.py"
    found = _functions_issuing_commit_tree(rel)
    known = _LEDGERED_COMMIT_TREE_FUNCTIONS | set(_EXEMPT_COMMIT_TREE_FUNCTIONS)

    unknown = sorted(found - known)
    assert not unknown, (
        f"New commit-tree function(s) in {rel}: {unknown} -- wire the ledger "
        "(apply_base.record_ledger_entry) and add to "
        "_LEDGERED_COMMIT_TREE_FUNCTIONS, or add a named reason to "
        "_EXEMPT_COMMIT_TREE_FUNCTIONS."
    )
    stale = sorted(known - found)
    assert not stale, (
        f"Pinned commit-tree function(s) no longer found: {stale} -- update "
        "the pinned sets."
    )
    assert set(_EXEMPT_COMMIT_TREE_FUNCTIONS) == {(rel, "commit_tree_merge")}


def test_commit_tree_merge_has_only_the_exempt_push_ladder_caller() -> None:
    """The `commit_tree_merge` exemption rests on its sole caller being the
    push ladder's divergence recovery; a second caller voids the reason."""
    import ast

    callers = set()
    for path, rel in _iter_source_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "commit_tree_merge" not in text:
            continue
        for fn in ast.walk(ast.parse(text)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in ast.walk(fn):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "commit_tree_merge"
                ):
                    callers.add((rel, fn.name))
    assert callers == {("ops/ceremony/push.py", "_rebase_onto_fetched_ref")}, (
        f"commit_tree_merge callers changed: {sorted(callers)} -- the "
        "no-ledger exemption was granted for the push ladder's "
        "_rebase_onto_fetched_ref only; re-rule before adding a caller."
    )
