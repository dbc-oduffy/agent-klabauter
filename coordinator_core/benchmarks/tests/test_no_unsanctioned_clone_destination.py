"""Standing gate: no explicit write destination outside the sanctioned helper.

THE DEFECT THIS EXISTS FOR (2026-08-27). Two benchmark fixtures minted their
isolated engine clones with `tempfile.mkdtemp(dir=str(source_root.parent))` --
for a repo checked out at a volume top level, the bare drive root. Outside
every git repo, so `bash_guards.bump_outside_repo_write` could not see it (that
guard reads Bash tool command strings; this was engine Python). They leaked
too: 68 directories, ~14GB, 37 orphaned warm supervisors over two days, found
by a human reading a drive listing.

WHY THIS PREDICATE AND NOT THE OBVIOUS ONE. The obvious gate is "flag a
destination that escapes every git root" -- and it cannot be written. Whether
`source_root.parent` escapes is a fact about where this box has the tree
checked out, not a property of the source text; an AST can only implement some
proxy for it, and the false-positive rate of an unspecified proxy is not a
number worth measuring. So this gate does not try. Its predicate is exact and
syntactic: an explicit destination argument passed to a directory-creating
sink, from a site not on `_SANCTIONED_SITES`. Whether any given destination is
rootless is answered at RUNTIME, where it is answerable, by
`isolated_clone.mkdtemp_for_clone`'s own assertion.

The two halves are not redundant, and neither subsumes the other:
  - the runtime assertion is blind to callers that never reach it (measured:
    re-introducing the literal defect raises nothing);
  - this gate is blind to whether a destination is actually rootless.
Together they cover the incident. Spike verdict:
`docs/research/spike-verdicts/2026-08-27-the-choke-point-cannot-see-its-own-bypass.md`.

THE REPO-COPY LEG. A second predicate covers trees that are copies of a repo:
every `copytree` call, and every git command whose first git word is `clone`, or
`worktree` then `add` (written as a list or tuple literal, or as the arguments of
a call that names git). It reads tracked source under `coordinator_core`,
`coordinator/bin`, `coordinator/lib` and `scripts`. Whether a `copytree` copies a
repo cannot be read from syntax, so every one is a site; `_SANCTIONED_COPY_SITES`
says why each production one is allowed. A test module is accepted as a whole
when a function in it takes `tmp_path` or `tmp_path_factory`, or it uses a
sanctioned helper: the limit is per module, so one site in such a module that
ignores both passes unseen. Not seen either: a shell string (`"git clone x"`),
an argv built by concatenation or `append`, a verb held in a variable, and an
aliased `copytree`.

NO BURN-DOWN LEG, DELIBERATELY. A flat allowlist is reviewable in one sitting
and a `designed_red` burn-down list is a list nobody works. This is NOT the shape of
`tests/test_no_unbatched_per_item_git_spawn.py` (7966 lines, thirteen-plus
discriminators, 154 sites) -- that artifact is a reference for its
measure-don't-assert discipline only, and copying its machinery here would be
a two-orders-of-magnitude mismatch. Line count is a measured axis
(`CLAUDE.md` § brightline).

ADDING A SITE. If new code legitimately needs an explicit destination, add it
to `_SANCTIONED_SITES` with the one-line reason, in the same commit. That
review -- a human saying why this destination is correct -- IS the mechanism.
Do not widen the sink list or loosen the predicate to make a site pass.

WHAT THIS PREDICATE DOES NOT SEE. `_sink_name` matches by bare function/
attribute name, so `from tempfile import mkdtemp as md; md(dir=...)` reads as
a call to `md`, not `mkdtemp`, and slips past. Accepted for the same reason
the companion self-teardown gate discloses its own AST limits: this is a
speed bump against the ordinary, non-adversarial way the next site gets
written, not a security boundary against someone deliberately evading it.
"""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path
from typing import Iterator, NamedTuple

import pytest

from coordinator_core.git.run import run_git

pytestmark = pytest.mark.complete

_ENGINE_PKG = Path(__file__).resolve().parents[2]

# THROWAWAY-MINTING sinks only, and this narrowness is load-bearing.
#
# `os.makedirs` is deliberately NOT here, and the reason is the whole design.
# Measured while building this gate: adding it produced 100+ hits across the
# engine, all benign. `makedirs(path)` means "make this path exist" -- the
# destination was already chosen and named by the caller. `mkdtemp(dir=X)`
# means "INVENT a name under X" -- X is a scratch-location decision, made
# here, and that decision is the one the 2026-08-27 incident got wrong.
# Widening past this line reintroduces the false-positive rate that made the
# original sweep proposal unworkable; a gate that misfires gets disabled, and
# a disabled gate prevents nothing.
_SINKS = frozenset({"mkdtemp", "TemporaryDirectory"})

# Both sinks spell their destination `dir=`, and both REQUIRE the keyword form
# -- `mkdtemp`'s positional order is (suffix, prefix, dir), so a positional
# destination is not expressible without also passing the first two. There is
# no positional arm to miss.
_DEST_KW = "dir"


class _Site(NamedTuple):
    relpath: str
    lineno: int
    sink: str
    dest: str


# (relpath, sink) -> why this site is allowed to name its own destination.
_SANCTIONED_SITES: dict[tuple[str, str], str] = {
    ("coordinator_core/bash_guards/tests/guard_message_corpus.py", "TemporaryDirectory"): (
        "guard-message corpus fixtures; destination is `_neutral_scratch_parent()`, "
        "a deliberately repo-neutral parent the corpus needs to exercise guard text"
    ),
    ("coordinator_core/bash_guards/tests/test_platform_conditioned_deny_reachability.py", "TemporaryDirectory"): (
        "reuses the guard-message corpus's `_neutral_scratch_parent()` -- the same "
        "deliberately repo-neutral parent, for the same corpus fire rows"
    ),
    ("coordinator_core/benchmarks/tests/test_warm_door_process_time_gate.py", "mkdtemp"): (
        "macOS `_short_runtime_base` -- destination is chosen for the AF_UNIX "
        "sun_path byte budget, not for repo placement"
    ),
    ("coordinator_core/warm/tests/test_door_read_deadline_posix.py", "mkdtemp"): (
        "same sun_path budget constraint as the warm-door gate above"
    ),
    ("coordinator_core/bash_guards/tests/guard_message_exemptions.py", "mkdtemp"): (
        "reuses the guard-message corpus's `_neutral_scratch_parent()` -- the same "
        "deliberately repo-neutral parent"
    ),
    ("coordinator_core/warm/door/tests/test_replay_safe_post_delivery_goes_cold.py", "mkdtemp"): (
        "`runtime_base` picks `/tmp` before the managed temp root for the AF_UNIX sun_path "
        "byte budget, not repo placement"
    ),
    ("coordinator_core/resource_lifecycle/tests/test_lease.py", "mkdtemp"): (
        "POSIX `/tmp` base keeps the lease socket path under the AF_UNIX sun_path byte budget; "
        "chosen for socket length, not repo placement"
    ),
    ("coordinator_core/host_hooks/tests/test_shim_end_to_end.py", "mkdtemp"): (
        "POSIX `/tmp` base keeps the warm-socket path under the AF_UNIX sun_path byte budget; "
        "chosen for socket length, not repo placement"
    ),
    ("coordinator_core/warm/door/tests/test_warm_zero_door_runs_cold.py", "TemporaryDirectory"): (
        "built-door output dir under `managed_tempdir()`, the managed temp root; not an engine clone"
    ),
    ("coordinator_core/benchmarks/tests/test_isolated_clone_destination.py", "mkdtemp"): (
        "exercises `mkdtemp_for_clone` itself, with destinations under `managed_tempdir()`"
    ),
    ("coordinator_core/tests/git_seed.py", "mkdtemp"): (
        "seed-repo scratch under `managed_tempdir()`; not an engine clone"
    ),
    ("coordinator_core/warm/door/tests/test_windows_door_cold_leg_route.py", "TemporaryDirectory"): (
        "fixture scratch under `managed_tempdir()`; not an engine clone"
    ),
    ("coordinator_core/tests/_fixtures.py", "mkdtemp"): (
        "service fixtures pin a short base to stay inside path-length limits"
    ),
    ("coordinator_core/warm/tests/test_client_fallback.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_client_posix_transport.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_credential_directory_is_hardened.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_server_starts_http_listener.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_settings_home_mismatch_refusal.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_warm_telemetry.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_door_refuses_foreign_engine_root.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_door_sidecar_root_is_compared.py", "mkdtemp"): (
        "same sun_path byte budget as the warm-door gate above; not an engine clone"
    ),
    **{
        (relpath, "mkdtemp"): "same sun_path byte budget as the warm-door gate above; not an engine clone"
        for relpath in (
            "coordinator_core/benchmarks/tests/test_guard_held_pool_degraded_verdict.py",
            "coordinator_core/codex_status/tests/test_session_server.py",
            "coordinator_core/warm/door/tests/test_cold_leg_kill_telemetry.py",
            "coordinator_core/warm/door/tests/test_dead_engine_restart_spawn.py",
            "coordinator_core/warm/door/tests/test_door_restart_marker_wait.py",
            "coordinator_core/warm/door/tests/test_door_token_derivation.py",
            "coordinator_core/warm/door/tests/test_native_guard_powershell_deny.py",
            "coordinator_core/warm/door/tests/test_native_guard_rows_parity.py",
            "coordinator_core/warm/door/tests/test_no_endpoint_restart_spawn.py",
            "coordinator_core/warm/tests/test_client_cold_direct_while_reborn_unhealthy.py",
            "coordinator_core/warm/tests/test_client_machine_local_stall.py",
            "coordinator_core/warm/tests/test_client_single_delay_no_fail_open_burst.py",
            "coordinator_core/warm/tests/test_client_unanswering_restart.py",
            "coordinator_core/warm/tests/test_cold_hook_crowd_starts_one_server.py",
            "coordinator_core/warm/door/tests/test_foreign_hook_through_door.py",
            "coordinator_core/warm/tests/test_forkserver_health.py",
            "coordinator_core/warm/tests/test_sweeps_keep_live_pymp_dir.py",
        )
    },
    ("coordinator_core/codex_status/session_server.py", "mkdtemp"): (
        "private app-server unix socket directory under the OS temp root, for the AF_UNIX "
        "sun_path byte budget; not an engine clone"
    ),
    ("coordinator_core/benchmarks/tests/test_warm_write_stall_probe.py", "mkdtemp"): (
        "slow-filesystem fixture scratch under pytest `tmp_path`; not an engine clone"
    ),
    ("coordinator_core/codex_runner/workflow.py", "mkdtemp"): (
        "per-worker native home minted under the already-resolved provider evidence root; not an engine clone"
    ),
    ("coordinator_core/ops/percolate_identity_check.py", "mkdtemp"): (
        "identity-scan view must sit beside the destination so hardlinks stay on one filesystem; "
        "not an engine clone"
    ),
    ("coordinator_core/ops/tests/test_baton_bulk_set.py", "mkdtemp"): (
        "fixture scratch under the OS `TEMP` root, falling back to the default temp dir; not an engine clone"
    ),
    ("coordinator_core/ops/tests/test_deliverable_cascade_kinds.py", "mkdtemp"): (
        "repo-template scratch beside the fixture repo under pytest `tmp_path`; not an engine clone"
    ),
    ("coordinator_core/percolate/bench_shadow_discard.py", "mkdtemp"): (
        "bench scratch under `coordinator_temp_root`, the managed temp root; not an engine clone"
    ),
    ("coordinator_core/benchmarks/submit_bug_blitz_door_outcomes.py", "mkdtemp"): (
        "runtime base takes the shortest of `/tmp` and the temp dir for the AF_UNIX sun_path byte budget; "
        "not an engine clone"
    ),
    ("coordinator_core/benchmarks/warm_handover_converge_bench.py", "mkdtemp"): (
        "warm runtime base under `/tmp` for the AF_UNIX sun_path byte budget; the clone itself comes "
        "from `mkdtemp_for_clone`"
    ),
    ("coordinator_core/git/tests/test_commit_sshsig_agent.py", "mkdtemp"): (
        "`/tmp` socket directory for the AF_UNIX sun_path byte budget; not an engine clone"
    ),
    ("coordinator_core/ops/tests/test_warm_request_status_resident.py", "mkdtemp"): (
        "`/tmp` socket directory for the AF_UNIX sun_path byte budget; not an engine clone"
    ),
    ("coordinator_core/warm/door/tests/test_door_statusline_relay.py", "mkdtemp"): (
        "`/tmp` runtime base for the AF_UNIX sun_path byte budget; not an engine clone"
    ),
    ("coordinator_core/warm/tests/test_measured_rev_survives_engine_restart.py", "TemporaryDirectory"): (
        "`/tmp` runtime base for the AF_UNIX sun_path byte budget; not an engine clone"
    ),
    ("coordinator_core/install/host_install_grok.py", "mkdtemp"): (
        "build directory beside the managed plugin copy so the swap is a same-volume rename; an install "
        "product, not throwaway"
    ),
    ("coordinator_core/percolate/tests/test_test_transform_parity.py", "mkdtemp"): (
        "fixture scratch under pytest `tmp_path`; not an engine clone"
    ),
    ("coordinator_core/ops/dispatch_emit/research_resume.py", "mkdtemp"): (
        "partial copy beside the research folder it keeps, so the finishing rename stays on one volume; "
        "not an engine clone"
    ),
    ("coordinator_core/testing/git_template.py", "mkdtemp"): (
        "test-support: staging beside the template store, so the publishing rename stays on one volume"
    ),
    ("coordinator_core/warm/door/build_posix.py", "mkdtemp"): (
        "build directory beside the door binary, so the swap is a same-volume rename; an install product"
    ),
    ("coordinator_core/warm/tests/storage_root_forms.py", "mkdtemp"): (
        "`/dev/shm`: the storage tests need a folder with no `tmp`, `temp` or `scratch` in its path; removed after use"
    ),
    ("coordinator_core/write_guards/_memory_evict.py", "mkdtemp"): (
        "holds one memory file beside its place, so taking it away and putting it back are same-volume renames"
    ),
}


_COPY_SCAN_ROOTS = ("coordinator_core", "coordinator/bin", "coordinator/lib", "scripts")
_COPY_PREFILTER = re.compile(r"""copytree|["'](?:clone|worktree)["']""")
_HELPERS = frozenset({
    "mkdtemp_for_clone",
    "fresh_git_clone",
    "record_fixture_repo",
    "verified_reuse_checkout",
    "throwaway_dir",
    "ensure_throwaway_dir",
})
_GIT_CLONE = "git-clone"
_GIT_WORKTREE = "git-worktree-add"
_COPYTREE = "copytree"

# (relpath, kind) -> what this production site makes, and why it does not go through the helper
# (or how it does).
_SANCTIONED_COPY_SITES: dict[tuple[str, str], str] = {
    ("coordinator/bin/idle-tick-git-census.py", _GIT_CLONE): (
        "clones its own fixture origin inside a `mkdtemp_for_clone` directory"
    ),
    ("coordinator/bin/klabauter-reconcile.py", _GIT_CLONE): (
        "reconcile clones the remote into its own prefixed directory, which its orphan sweep reclaims"
    ),
    ("coordinator/bin/publish.py", _GIT_CLONE): (
        "owned publish rounds: mirror clones live in the round directory the publish lifecycle reclaims"
    ),
    ("coordinator/bin/refresh-plugin-live-install.py", _COPYTREE): (
        "snapshot and restore of the live plugin install; a rollback copy of an install, not of a repo"
    ),
    ("coordinator/bin/unimatrix-doctrine-seed.py", _COPYTREE): "installs one skill directory, when linking fails",
    ("coordinator/lib/percolate/allowlist.py", _COPYTREE): (
        "stages the allowlisted publish payload; the publish pipeline owns and removes it"
    ),
    ("coordinator/lib/percolate/staged_root.py", _COPYTREE): (
        "copies one linked directory inside a publish staged root when a symlink cannot be made"
    ),
    ("coordinator_core/benchmarks/amp_corpus_setup.py", _COPYTREE): (
        "copies gate-scope sources into a corpus under its `mkdtemp_for_clone` work directory"
    ),
    ("coordinator_core/benchmarks/bash_dispatch_probe.py", _GIT_CLONE): (
        "locked reusable sandbox clone placed by `ensure_throwaway_dir`"
    ),
    ("coordinator_core/benchmarks/bash_guard_commit_path_spawns.py", _GIT_CLONE): (
        "sparse shared clone inside a `mkdtemp_for_clone` directory"
    ),
    ("coordinator_core/benchmarks/ended_run_hunk_owner_replay.py", _COPYTREE): (
        "copies the engine-root shim into its `mkdtemp_for_clone` clone"
    ),
    ("coordinator_core/benchmarks/fleet_memo_claim_replay.py", _GIT_CLONE): (
        "clones its own bare remote inside a `mkdtemp_for_clone` directory"
    ),
    ("coordinator_core/benchmarks/halted_stage_kept_paths_budget.py", _GIT_CLONE): (
        "sparse shared clone inside a `mkdtemp_for_clone` directory"
    ),
    ("coordinator_core/benchmarks/isolated_clone.py", _GIT_CLONE): "the sanctioned helper itself",
    ("coordinator_core/benchmarks/percolate_publish_git_native_cost.py", _GIT_CLONE): (
        "clones its fixture mirror under the `mkdtemp_for_clone` work directory"
    ),
    ("coordinator_core/ops/dispatch_emit/tests/test_upstream_behind_self_merge.py", _GIT_CLONE): (
        "clones a fixture origin under pytest `tmp_path`, taken through the imported `world` fixture"
    ),
    ("coordinator_core/tests/git_seed.py", _COPYTREE): (
        "test-support: copies a one-commit seed repo to the caller's destination"
    ),
    ("coordinator_core/tests/test_pickup_assemble_git_readmodel_parity.py", _GIT_WORKTREE): (
        "linked-worktree fixture of a fixture repo inside a `TemporaryDirectory` it removes"
    ),
    ("coordinator_core/benchmarks/land_gate_reach_profile.py", _COPYTREE): (
        "copies `coordinator_core` into its fixture under the `mkdtemp_for_clone` work directory"
    ),
    ("coordinator_core/benchmarks/land_run_leg_budget_profile.py", _COPYTREE): (
        "owned by ask-20261223T200449-d72319; copies run records into its `record_fixture_repo` fixture"
    ),
    ("coordinator_core/benchmarks/op_fixtures.py", _COPYTREE): (
        "copies the checked-in fixture content to the destination its caller provisions"
    ),
    ("coordinator_core/benchmarks/op_fixtures.py", _GIT_CLONE): (
        "bare origin of that fixture repo, inside the caller's destination"
    ),
    ("coordinator_core/benchmarks/percolate_publish_git_native_cost.py", _COPYTREE): (
        "copies a staged row into its fixture mirror under the `mkdtemp_for_clone` work directory"
    ),
    ("coordinator_core/benchmarks/percolate_round_ab.py", _GIT_CLONE): (
        "disposable mirror clones in a `mkdtemp_for_clone` directory, or under the `--scratch-root` "
        "the person running it names"
    ),
    ("coordinator_core/benchmarks/publish_under_live_engine.py", _COPYTREE): (
        "copies the engine tree into its fixture under the `mkdtemp_for_clone` work directory"
    ),
    ("coordinator_core/benchmarks/swap_submit_caller.py", _COPYTREE): (
        "links hook libraries into its `mkdtemp_for_clone` fixture root"
    ),
    ("coordinator_core/benchmarks/warm_pair_boot_process_time.py", _COPYTREE): (
        "builds an engine root under its `mkdtemp_for_clone` directory"
    ),
    ("coordinator_core/codex_runner/codex_spawn_env.py", _COPYTREE): (
        "copies generated skills into a Codex home, not a repo"
    ),
    ("coordinator_core/codex_runner/review.py", _COPYTREE): "stages one review artifact, not a repo",
    ("coordinator_core/install/clone_sibling_repo.py", _GIT_CLONE): (
        "user-requested clone of a sibling repo; it is kept, not throwaway"
    ),
    ("coordinator_core/install/host_install_grok.py", _COPYTREE): (
        "managed plugin copy and its rollback snapshot; an install, not throwaway"
    ),
    ("coordinator_core/install/uninstall_legs.py", _COPYTREE): (
        "lays down the flat plugin directory during uninstall; an install, not throwaway"
    ),
    ("coordinator_core/ops/dev_sync.py", _COPYTREE): "syncs a plugin source into its cache directory",
    ("coordinator_core/ops/external_workspace_rehydrate.py", _GIT_CLONE): (
        "rehydrates a registered external workspace at its own path; it is kept, not throwaway"
    ),
    ("coordinator_core/ops/new_project_scaffold.py", _COPYTREE): (
        "writes the rendered scaffold into the new project; it is kept, not throwaway"
    ),
    ("coordinator_core/ops/render_template_tree.py", _COPYTREE): (
        "copies a template tree to the caller's destination, not a repo"
    ),
    ("coordinator_core/ops/research_archive_workdir.py", _COPYTREE): (
        "moves a research workdir into its archive across volumes, not a repo"
    ),
    ("coordinator_core/percolate/engine.py", _COPYTREE): (
        "seeds a marketplace cache into a hermetic gate home, not a repo"
    ),
    ("coordinator_core/percolate/inject.py", _COPYTREE): (
        "overlays and backs up named publish destination entries, not a whole repo"
    ),
    ("coordinator_core/percolate/round.py", _COPYTREE): (
        "copies a publish row's source into the round's staging directory, which the round owns"
    ),
    ("coordinator_core/percolate/shadow_store.py", _COPYTREE): (
        "stages an extracted entry under the store root for a same-volume rename, not a repo"
    ),
    ("coordinator_core/prior_art_recall/benchmark.py", _COPYTREE): (
        "copies checked-in corpus files into the caller's work directory, not a repo"
    ),
    ("coordinator_core/publish/dry_refire_gate.py", _COPYTREE): (
        "copies one run's records into its `ensure_throwaway_dir` tree"
    ),
    ("coordinator_core/testing/git_template.py", _COPYTREE): (
        "test-support: copies an empty repo template to the caller's destination"
    ),
    ("scripts/c6b39c_union_verify/isolated_retest.py", _COPYTREE): (
        "hardlink copy into its `mkdtemp_for_clone` directory"
    ),
    ("scripts/cloud_setup.py", _GIT_CLONE): (
        "cloud bootstrap clones the repos it installs; they are kept, not throwaway"
    ),
    ("scripts/measure_submit_path_cpu.py", _COPYTREE): (
        "copies ruling files into its fixture under the `mkdtemp_for_clone` work directory"
    ),
    ("coordinator/bin/check-dispatch-event-parity.py", _COPYTREE): (
        "copies its own one-commit fixture repo into the temp directory of a case, which the case removes"
    ),
    ("coordinator_core/ops/dispatch_emit/research_resume.py", _COPYTREE): (
        "keeps the evidence of a halted research run beside its folder, not a repo"
    ),
    ("coordinator_core/testing/git_setup.py", _COPYTREE): (
        "test-support: answers a fixture's `git init` with a copy of the empty repo template"
    ),
    ("scripts/flip/fresh/empty_box.py", _COPYTREE): (
        "copies the engine and the plugin without `.git` onto a tmpfs that ends with the trial's mount namespace"
    ),
    ("scripts/flip/hosts/launches_live.py", _COPYTREE): "copies the plugin's folders into the trial folder, not a repo",
    ("scripts/flip/hosts/sizing_live.py", _COPYTREE): "copies the plugin's workflow stubs into the trial folder, not a repo",
    ("scripts/flip/real/box.py", _COPYTREE): (
        "installs the plugin into the home folder of the box that the person running it names"
    ),
    ("scripts/measure_submit_hook_limit.py", _COPYTREE): (
        "copies run records and plans into its throwaway fixture engine"
    ),
}


def _sink_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return getattr(func, "id", None)


def _destination_expr(call: ast.Call) -> str | None:
    """The source text of this call's explicit destination, or None if it
    names no destination (and so chooses nothing this gate cares about)."""
    for kw in call.keywords:
        if kw.arg == _DEST_KW:
            return ast.unparse(kw.value)
    return None


def _iter_sites() -> Iterator[_Site]:
    for path in sorted(_ENGINE_PKG.rglob("*.py")):
        relpath = path.relative_to(_ENGINE_PKG.parent).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
            # A site is a call to a `_SINKS` name carrying the `dir=` keyword.
            if not any(sink in text for sink in _SINKS):
                continue
            tree = ast.parse(text)
        except (SyntaxError, UnicodeDecodeError):
            # A file this gate cannot parse is not silently clean -- but it is
            # also not this gate's business to fail on; the suite has its own
            # import-time coverage for unparseable modules.
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            sink = _sink_name(node)
            if sink not in _SINKS:
                continue
            dest = _destination_expr(node)
            if dest is None:
                continue
            yield _Site(relpath, node.lineno, sink, dest)


def _word(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_git_executable(node: ast.expr) -> bool:
    if _word(node) == "git":
        return True
    if _word(node) is not None:
        return False
    if isinstance(node, ast.Starred):
        node = node.value
    return isinstance(node, (ast.Name, ast.Attribute)) and "git" in ast.unparse(node).lower()


def _git_kind(words: list[ast.expr]) -> str | None:
    """The kind of the git command these argv words spell, skipping leading options."""
    i = 0
    while i < len(words):
        word = _word(words[i])
        if word in ("-c", "-C"):
            i += 2
        elif word is not None and word.startswith("-"):
            i += 1
        else:
            break
    rest = [_word(w) for w in words[i:]]
    # Verbs with no operand are words, not a command.
    if rest[:1] == ["clone"] and len(rest) > 1:
        return _GIT_CLONE
    if rest[:2] == ["worktree", "add"] and len(rest) > 2:
        return _GIT_WORKTREE
    return None


def _literal_kind(elts: list[ast.expr]) -> str | None:
    if elts and _is_git_executable(elts[0]):
        return _git_kind(elts[1:])
    # A tuple or list of bare constants with no option or path is a table of verbs.
    words = [_word(e) for e in elts]
    if all(w is not None and w.isalpha() for w in words):
        return None
    return _git_kind(elts)


def _copy_kind(node: ast.AST) -> str | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        return _literal_kind(node.elts)
    if not isinstance(node, ast.Call):
        return None
    name = _sink_name(node)
    if name == _COPYTREE:
        return _COPYTREE
    args = list(node.args)
    if args and _word(args[0]) == "git":
        return _git_kind(args[1:])
    if not name or "git" not in name.lower():
        return None
    # A git helper takes the repo or cwd first; those are not argv words.
    while args and _word(args[0]) is None:
        args = args[1:]
    return _git_kind(args)


def _is_test_module(relpath: str) -> bool:
    name = relpath.rsplit("/", 1)[-1]
    return "/tests/" in relpath or name.startswith("test_") or name == "conftest.py"


def _test_module_is_accepted(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            if any(p.arg in ("tmp_path", "tmp_path_factory") for p in params):
                return True
        elif isinstance(node, ast.Name) and node.id in _HELPERS:
            return True
        elif isinstance(node, ast.Attribute) and node.attr in _HELPERS:
            return True
    return False


def _copy_sites(relpath: str, text: str) -> Iterator[_Site]:
    """Repo-copy sites in one source file that no module-level rule accepts."""
    if not _COPY_PREFILTER.search(text):
        return
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    if _is_test_module(relpath) and _test_module_is_accepted(tree):
        return
    for node in ast.walk(tree):
        kind = _copy_kind(node)
        if kind is not None:
            yield _Site(relpath, node.lineno, kind, ast.unparse(node)[:100])


@functools.lru_cache(maxsize=1)
def _iter_copy_sites() -> tuple[_Site, ...]:
    repo = _ENGINE_PKG.parent
    listed = run_git(["ls-files", "-z", "--", *_COPY_SCAN_ROOTS], cwd=str(repo))
    assert listed.ok, f"git ls-files failed: {listed.stderr}"
    sites: list[_Site] = []
    for relpath in filter(None, listed.stdout.split("\0")):
        suffix = Path(relpath).suffix
        if suffix not in ("", ".py"):
            continue
        try:
            text = (repo / relpath).read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        if suffix == "" and not (text.startswith("#!") and "python" in text.partition("\n")[0]):
            continue
        sites.extend(_copy_sites(relpath, text))
    return tuple(sites)


def _unlisted(sites) -> list[_Site]:
    return [s for s in sites if (s.relpath, s.sink) not in _SANCTIONED_COPY_SITES]


def test_no_unsanctioned_repo_copy_site() -> None:
    violations = _unlisted(_iter_copy_sites())
    assert not violations, (
        "git clone / git worktree add / copytree site(s) outside the sanctioned helper:\n"
        + "\n".join(f"  {s.relpath}:{s.lineno}  {s.sink}  {s.dest}" for s in violations)
        + "\n\nPut the tree in the throwaway folder with `benchmarks.isolated_clone` "
        "(`fresh_git_clone`, `mkdtemp_for_clone`, `record_fixture_repo`). If it copies "
        "something that is not a throwaway repo, add it to `_SANCTIONED_COPY_SITES` with "
        "that reason, in this same commit."
    )


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('subprocess.run(["git", "clone", url, dest])', _GIT_CLONE),
        ('run_git(["-c", "core.longpaths=true", "clone", "-q", src, dest])', _GIT_CLONE),
        ('_git("clone", "-q", src, dest)', _GIT_CLONE),
        ('subprocess.run(["git", "-C", str(root), "worktree", "add", str(wt)])', _GIT_WORKTREE),
        ('subprocess.run([git, "-C", str(root), "worktree", "add", str(wt)])', _GIT_WORKTREE),
        ('_git(repo, "worktree", "add", "-q", str(wt))', _GIT_WORKTREE),
        ('cmd = ["git", "clone", url, dest]\nsubprocess.run(cmd)', _GIT_CLONE),
        ('cmd = ("clone", "--progress", url)\nrun_git(cmd)', _GIT_CLONE),
        ("shutil.copytree(repo, dest)", _COPYTREE),
    ],
)
def test_a_new_repo_copy_site_in_an_unlisted_file_is_refused(source: str, kind: str) -> None:
    found = _unlisted(_copy_sites("coordinator_core/new_module.py", source))
    assert [s.sink for s in found] == [kind]


@pytest.mark.parametrize(
    "source",
    [
        'VERBS = {"clone", "worktree", "add"}',
        'VERBS = ("clone", "fetch", "push")',
        'report.get("clone")',
        'ap.add_argument("clone")',
        'subprocess.run(["git", "worktree", "list"])',
        'subprocess.run(["git", "log", "--grep", "clone"])',
    ],
)
def test_a_bare_git_word_is_not_a_site(source: str) -> None:
    assert list(_copy_sites("coordinator_core/new_module.py", source)) == []


@pytest.mark.parametrize(
    ("source", "refused"),
    [
        ("def test_x(tmp_path):\n    shutil.copytree(a, tmp_path)", False),
        ("def fixture(tmp_path_factory):\n    shutil.copytree(a, b)", False),
        ("with fresh_git_clone(r, prefix='p', label='l') as c:\n    shutil.copytree(a, c)", False),
        ("def test_x():\n    shutil.copytree(a, b)", True),
        ("# tmp_path\nshutil.copytree(a, b)", True),
    ],
)
def test_a_test_module_needs_tmp_path_or_a_helper(source: str, refused: bool) -> None:
    assert bool(list(_copy_sites("coordinator_core/tests/test_new.py", source))) is refused


def test_a_production_module_is_not_excused_by_tmp_path() -> None:
    source = "def build(tmp_path):\n    shutil.copytree(a, tmp_path)"
    assert list(_copy_sites("coordinator_core/new_module.py", source))


def test_no_unsanctioned_explicit_write_destination() -> None:
    """Every explicit write destination in the engine is a sanctioned site."""
    violations = [
        site
        for site in _iter_sites()
        if (site.relpath, site.sink) not in _SANCTIONED_SITES
    ]
    assert not violations, (
        "explicit write destination(s) outside the sanctioned helper:\n"
        + "\n".join(
            f"  {s.relpath}:{s.lineno}  {s.sink}(dest={s.dest})" for s in violations
        )
        + "\n\nUse `benchmarks.isolated_clone.mkdtemp_for_clone` if this is an "
        "engine clone -- it resolves the destination and refuses one that sits "
        "under no git root. If this site genuinely must name its own "
        "destination, add it to `_SANCTIONED_SITES` with the reason, in this "
        "same commit."
    )


def test_sanctioned_allowlist_has_no_dead_entries() -> None:
    """An allowlist entry whose site no longer exists is a licence nobody is
    using -- and the next file at that path inherits it silently. The 2026-08-27
    incident is what a silently-inherited licence looks like."""
    live = {(s.relpath, s.sink) for s in (*_iter_sites(), *_iter_copy_sites())}
    dead = sorted((set(_SANCTIONED_SITES) | set(_SANCTIONED_COPY_SITES)) - live)
    assert not dead, (
        "sanctioned-site entries matching nothing on disk (remove them):\n"
        + "\n".join(f"  {relpath}  {sink}" for relpath, sink in dead)
    )


def test_the_2026_08_27_defect_would_be_caught() -> None:
    """The prime exit criterion, asserted rather than described.

    Re-introducing the literal defect must turn this gate red. Exercised
    against the real predicate on synthetic source, so it keeps holding if the
    fixtures that carried the original defect are later renamed or deleted.
    """
    defect = ast.parse(
        'tmp_parent = Path(tempfile.mkdtemp(prefix="commit-op-wallclock-",'
        ' dir=str(source_root.parent)))'
    )
    found = [
        node
        for node in ast.walk(defect)
        if isinstance(node, ast.Call)
        and _sink_name(node) in _SINKS
        and _destination_expr(node) is not None
    ]
    assert found, "the predicate no longer matches the defect it exists to catch"
    assert (
        "coordinator_core/benchmarks/tests/test_commit_op_wallclock_budget.py",
        "mkdtemp",
    ) not in _SANCTIONED_SITES, (
        "the fixture that carried the 2026-08-27 defect must not be sanctioned "
        "-- it goes through `mkdtemp_for_clone` now"
    )


# Benchmarks whose fixture is a repo or an extracted tree.
_THROWAWAY_FIXTURE_BENCHMARKS = (
    "ask_gate_warm_process_time.py",
    "cold_operation_ask_gate_split.py",
    "headless_fire_ask_gate_route.py",
    "test_leg_claim_index_budget.py",
    "terminal_commit_ab.py",
)


@pytest.mark.parametrize("name", _THROWAWAY_FIXTURE_BENCHMARKS)
def test_a_fixture_tree_benchmark_mints_in_the_throwaway_folder(name: str) -> None:
    tree = ast.parse((_ENGINE_PKG / "benchmarks" / name).read_text(encoding="utf-8"))
    calls = {_sink_name(node) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert "mkdtemp_for_clone" in calls
    assert "make_managed_temp_dir" not in calls
