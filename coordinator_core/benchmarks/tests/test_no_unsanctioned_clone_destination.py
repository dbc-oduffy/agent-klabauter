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

NO BURN-DOWN LEG, DELIBERATELY. The measured population is 8 files; at that
size a flat allowlist is reviewable in one sitting and a `designed_red`
burn-down list is a list nobody works. This is NOT the shape of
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
from pathlib import Path
from typing import Iterator, NamedTuple

import pytest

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
# Measured 2026-08-27: 19 explicit-destination calls across these 8 files.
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
    ("coordinator_core/percolate/test_transform_parity.py", "mkdtemp"): (
        "fixture scratch under the registry `paths.scratch_root` key, else the default temp dir; "
        "not an engine clone"
    ),
    ("coordinator_core/tui_status/status_read_scale.py", "mkdtemp"): (
        "scenario scratch under the registry scratch-root key; not an engine clone"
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


def test_no_unsanctioned_explicit_write_destination() -> None:
    """Every explicit write destination in the engine is a sanctioned site.

    Measured at authoring (2026-08-27): 19 calls, 8 files, all sanctioned --
    this gate is green on a clean tree with zero false positives, because the
    predicate is exact rather than a proxy.
    """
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
    live = {(s.relpath, s.sink) for s in _iter_sites()}
    dead = sorted(set(_SANCTIONED_SITES) - live)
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
