"""
coordinator_core.ops.cruft_sweep — Layer 1 cruft-pruner engine (T3a-g1a port).

Purpose: agent-klabauter-native port of the four sweep phases in the DoE-owned
`coordinator/bin/cruft-sweep.sh` trampoline (DR-047 contract-vs-engine split).
This module owns the pure, fully-resolved-config sweep logic; the DoE
trampoline owns CLI parsing, machine-local/registry resolution, and the
frozen `coordinator_state_root` seam — none of that lives here.

Four phase functions, each taking fully-resolved config and returning
`(total_bytes, total_items)`, mirroring the bash `_sweep_*` functions'
global-accumulator contract byte-for-byte in behavior:

    sweep_harness(projects_root, file_history_root, days, blocklist, *,
                  apply, json_mode, quiet, log_path=None,
                  size_cap_bytes=_PROJECTS_SIZE_CAP_BYTES_DEFAULT,
                  size_cap_mtime_floor_secs=_SIZE_CAP_MTIME_FLOOR_SECS_DEFAULT) -> (bytes, items)
    sweep_scratch(repo_root, scratch_age_days, *,
                  apply, json_mode, quiet, log_path=None) -> (bytes, items)
    sweep_subagent_sandbox_files(repo_root, *,
                  apply, json_mode, quiet, log_path=None) -> (bytes, items)
    sweep_orphans(parent_roots, whitelist, *,
                  apply, json_mode, quiet, log_path=None) -> (bytes, items)

A fifth phase function, `sweep_empty_toplevel_dirs`, and a sixth,
`sweep_harness_scratchpads` (class "scratchpad" — adapts
`coordinator_core.ops.scratchpad_sweep.sweep_scratchpads`, NOT to be
confused with the `sweep_scratch`/"scratch" class above, a different
corpus), are **NET-NEW — neither has a bash-oracle counterpart and neither
is part of the cruft-sweep.sh byte-parity port** (see "Net-new phase"
section below). `sweep_empty_toplevel_dirs` shares this module's full
signature contract (`(..., *, apply, json_mode, quiet, log_path=None,
watchdog_ceiling_secs=None, emit_fn=None) -> (bytes, items)`) and reuses the
same shared helpers (`_Watchdog`, `_banner`, `emit_jsonl`, `_delete_path`,
`_resolve_repo_root`, `_get_mtime`) rather than growing private twins.
`sweep_harness_scratchpads` shares the `(apply, json_mode, quiet,
log_path=None, emit_fn=None)` slice of that contract and reuses `_banner`
and `emit_jsonl`. It DOES also accept `watchdog_ceiling_secs` (fixes
state/bug-backlog/2026-08-10-scratchpad-sweep-has-no-watchdog-ceiling.yaml),
but — unlike every sibling phase — never constructs its own `_Watchdog`:
it is a thin adapter over `scratchpad_sweep.sweep_scratchpads`, which now
owns and checks a ceiling of the same shape internally, once per session
directory (see that module's own "Watchdog ceiling" docstring note). This
adapter has no visibility into that per-directory walk to check a watchdog
against from the outside, so the ceiling parameter passes straight through
rather than being enforced here. A future reader auditing this module
against the bash oracle line-for-line should NOT go looking for the bash
either net-new phase was "ported" from — there isn't one.

Net-new phase — sweep_empty_toplevel_dirs (added 2026-07-28, incident-driven):
  Catches, by structure rather than by name, a class of cruft the four
  ported phases cannot see: a top-level child directory of the repo root
  that contains zero files anywhere in its subtree. Git is structurally
  blind to such directories (nothing to track, so `git status
  --untracked-files=all` never surfaces them and `.gitignore` never gets a
  say), and `sweep_orphans`'s name-literal + sonnet-fingerprint gate only
  catches a directory that both matches a known name AND contains a
  recognizable fingerprint file — an arbitrary empty dir (e.g. a stray
  `mkdir`'d prose word, or a fake-$HOME skeleton with ten levels of nested
  empty directories and zero files anywhere) satisfies neither. The
  predicate: a depth-1 child of the repo root, empty (zero files
  recursively, symlinks never followed and always disqualifying), whose
  subtree max-mtime is older than the `_MTIME_FLOOR_SECS` (24h) floor, not
  git-ignored, and not hard-excluded/whitelisted. Scoped to depth-1 children
  only (never scans for empty dirs at arbitrary depth) and fails closed
  (skips the whole phase, deletes nothing) whenever `repo_root` is not
  inside a git work tree or `git` itself is unavailable — this phase can
  destroy data no other mechanism protects, so an unresolvable git context
  must not silently default to "sweep anyway."
  Golden-diff / byte-parity exclusion: no exclusion was needed, because no
  cruft-sweep byte-parity harness exists in this tree — the four ported
  phases' oracle fidelity is asserted via phase-specific behavioral tests,
  not a literal golden-diff runner (`coordinator_core/percolate/tests/
  test_parity_doe.py` is the tree's only "parity" test and targets an
  unrelated seam, the DoE percolate mirror). Recorded so a future reader
  neither hunts for a harness that does not exist nor builds one that
  silently swallows this phase: if such a harness is ever added, this phase
  MUST be excluded from it — there is no bash to diff against, and a parity
  fixture would either fail on the (correct) absence of a bash counterpart
  or force a fabricated one into existence.
  Tests live alongside the other four phases' tests in
  `coordinator_core/ops/test_cruft_sweep.py`, asserted purely against this
  module's own Python behavior, never against a bash byte-parity oracle.

Net-new phase — sweep_harness_scratchpads (class "scratchpad"): a thin
  adapter over `coordinator_core.ops.scratchpad_sweep.sweep_scratchpads`,
  which owns ALL policy (TTL age gate, size-cut pass, cohort walking,
  session-liveness) for the harness temp-root scratchpad corpus
  (`<tempfile.gettempdir()>/claude/<slug>/<session>/scratchpad/`) — this
  phase reimplements none of it, only translates that module's report dict
  into the `(bytes, items)` + `emit_jsonl` contract every other phase here
  shares. `apply` maps directly to `sweep_scratchpads(reclaim=apply)`.
  No bash-oracle counterpart; same golden-diff exclusion rationale as
  `sweep_empty_toplevel_dirs` above.
  Archive-shaped surfacing (2026-08-11, additive): this phase surfaces, but
  never decides, `scratchpad_sweep`'s size-cut archive exemption — see that
  module's own "Archive-shaped exemption" docstring note and this function's
  own docstring below.

Each accepts an optional `emit_fn: Callable[[dict], None]` — defaults to
`print(json.dumps(rec))` on stdout (bash-parity), but a caller (golden-diff
test, or the DoE trampoline in --json mode) may pass a list-appending
callable to capture records without a subprocess/stdout round-trip.

Self-registration: importing this module calls register_op("cruft_sweep.run",
_run_handler) as a side-effect — see central-reg fragment
Coordinator-content-repo/scratch/subagent-sandbox/bash-to-python-engine-migration/central-reg/T3a-g1a.txt
for the OP_MODULE_MAP / OP_CLASSIFICATION additions this self-registration
still needs (central-registry deferral — this module does NOT edit those
shared files itself).

Byte-parity target: cruft-sweep.sh (DoE 6fb5fb37, 2026-07-22, bash oracle).

Design decisions pinned per EM ruling (recipe § cruft-sweep, Q5/Q6/Q8):
  - Q5: the DoE-side trampoline keeps the `.sh` extension (72 live doc refs).
    Not this module's concern, noted for context only.
  - Q6: this module does NOT resolve COORDINATOR_CONTENT_ROOT /
    resolve-coordinator-clone.sh / coordinator-trusted-root-guard.sh — those
    stay DoE-side unchanged; this module is handed fully-resolved paths.
  - Q8: `_dir_size_bytes` approximates the bash oracle's `du -sk <dir> * 1024`
    ALLOCATED-disk-usage semantic (not apparent byte size) by summing
    `st_blocks * 512` over the directory root and every file/dir yielded by
    `os.walk`, then floor-dividing by 1024 and re-multiplying by 1024 —
    reproducing the oracle's exact two-step KB rounding. `st_blocks` is a
    POSIX-only stat field; on platforms where it is absent (Windows) this
    falls back to summing `st_size` (apparent size), which will NOT byte-match
    `du -sk` — documented divergence, not a golden-diff target on Windows.

Negative-spec:
  - Does NOT resolve `machine-local`, `coordinator_state_root`, or any
    registry/env-config value — every path/threshold argument must already
    be resolved by the caller (DoE trampoline, or a test fixture).
  - Does NOT build the UUID blocklist from a `--handoffs-glob` flag string —
    `build_uuid_blocklist` takes an already-resolved handoffs directory Path.
  - Does NOT implement `--parent-root` default-derivation (`_default_parent_roots`
    in the bash oracle, which shells to `machine-local keys`) — the DoE
    trampoline resolves `parent_roots` and passes the resolved list in.
  - Does NOT read/write the machine-local `parent_whitelist` TOML array —
    the DoE trampoline resolves `whitelist` (upgraded to `tomllib.load()`
    per recipe) and passes the resolved list in.
  - Does NOT emit the grand-total / run-marker log rows — those span all
    four phases and CLASS dispatch, which is trampoline-owned orchestration,
    not a single sweep phase's concern. The per-phase log-append row IS
    engine-owned (each sweep_* function appends its own row when apply=True
    and items>0, matching the bash oracle's per-function log-append block).
  - Does NOT invoke `cc_invoke()`'s JSON-RPC subprocess-envelope seam
    internally; the registered `cruft_sweep.run` op is a convenience façade
    for JSON-RPC callers, not the primary call path (the DoE trampoline
    imports and calls the phase functions in-process — see recipe § DoE-side
    work item 5).
  - Does NOT absorb `session.reap` sub-reap (iii) (orphaned claim-dir rm -rf)
    (C3, docs/plans/2026-08-22-the-boot-backstop-asks-git-nothing.md, AC6e):
    that passenger needs a two-call TOCTOU liveness re-read
    (`cs_claim_holder_live`) immediately before each rm, and a
    fail-closed-to-keep defer on any liveness-check exception — a predicate
    this module's phases have no equivalent of (they key on git-untracked
    status, name/fingerprint match, or bare mtime age, never on a live-process
    liveness check). Folding it in here would either dilute that check for
    every other phase or bolt a claim-specific liveness branch onto a sweep
    that has none today. It stays out of this module; its former route,
    `session.reap_claims_for_repos`, was deleted under DR-344's kill bar, with
    no cull route.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Callable, Iterable, Iterator, List, Optional, Sequence, Tuple

from coordinator_core.bash_guards._unborn_scratch_repo import scratch_clone_failures
from coordinator_core.git.repo_root import git_dir, show_toplevel
from coordinator_core.git.run import LOCAL_PLUMBING_BUDGET_SECS, run_git
from coordinator_core.ipc import register_op
from coordinator_core.ops._distill_containment import unsafe_path
from coordinator_core.ops.claude_home_census import DEFAULT_MAX_AGE_HOURS as _CENSUS_DEFAULT_MAX_AGE_HOURS
from coordinator_core.ops.deletion_journal import DeletionJournal, codex_scratch_in_use
from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.machinery_paths import ledgers_dir
from coordinator_core.session.output_tree_layout import iter_dir_entries
from coordinator_core.session.record_homes import home_dir
from coordinator_core.wire_paths import rel_id
from coordinator_core.win_portability import (
    leaf_spawn_creationflags,
    no_console_creationflags,
)

# ---------------------------------------------------------------------------
# Constants — mirror bash oracle literals
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

_SCRATCH_AUTO_PRUNE_NAMES = {"tmp-cc", "nonexistent", "fake"}
_SCRATCH_CONFIRM_NEEDED_NAMES = {"tmp", "scratch", "output"}
_NEGATIVE_SPEC_COMPONENTS = {
    "archive", "tasks", "state", "docs", "node_modules", ".venv", "__pycache__",
}
_ORPHAN_NAME_MATCH_LITERALS = {
    "nonexistent", "tmp", "tmp-cc", "fake", "null", "undefined",
}
_ORPHAN_HARD_EXCLUDE_NAMES = {
    "state", "docs", "archive",
    "$RECYCLE.BIN", "System Volume Information", ".github-private",
}

# 24h hard mtime floor — RD-2 consolidated age gate and the subagent-sandbox
# file-level reap's sole gate (spec: docs/plans/2026-06-14-deep-research-workdir-out-of-killzone.md RD-2).
_MTIME_FLOOR_SECS = 86400

# ---------------------------------------------------------------------------
# BCHST-C3 — sub-tier retention: per-artifact-class age windows + the
# projects/ size cap. Spec: docs/plans/2026-09-26-bound-the-claude-home-
# sub-tier-retention.md (Design). Data, not branching: a new sub-artifact
# class that should age out is a new row here, never a code change to
# _sweep_subtier_age.
# ---------------------------------------------------------------------------

_SUBTIER_AGE_WINDOWS: dict = {
    "subagents": 3 * 86400,
    # "tool-results" is deliberately ABSENT, not mapped to None-as-a-value:
    # `.get(cls) is not None` is the gate, so an absent key and an explicit
    # None both read as "no window" identically. It stays cap-only until a
    # >24h resume-read probe (DoE-owned, unresolved) settles whether an aged
    # tool-results blob can still be needed — see plan Anti-scope.
    # Every other artifact_class ("transcript", "workflows", "other") is
    # likewise absent: cap-only, no age window.
}

# 2 GiB — the projects/ size cap's default. Resolved from
# `cruft_sweep.projects_size_cap_gib` at the driver seam
# (coordinator/bin/cruft-sweep.py::_apply_machine_local_days_override);
# this module never reads machine-local itself.
_PROJECTS_SIZE_CAP_BYTES_DEFAULT = 2 * 1024**3

# Same 24h floor as the whole-dir/jsonl passes' `_MTIME_FLOOR_SECS`, reused
# rather than duplicated: the size-cap pass's floor is stated as "default
# 24h, equal to the existing `_MTIME_FLOOR_SECS`" (Design). Resolved from
# `cruft_sweep.size_cap_mtime_floor_hours` at the same driver seam.
_SIZE_CAP_MTIME_FLOOR_SECS_DEFAULT = _MTIME_FLOOR_SECS

# ---------------------------------------------------------------------------
# Toolchain-cache tool table — Phase G ("toolchain-caches" class), net-new,
# no bash-oracle counterpart. See docs/plans/2026-08-16-toolchain-caches-
# sweep-class.md. Data, not branching (AC2): a seventh tool is a new row,
# never a code change to sweep_toolchain_caches below.
#
# Each row: `name` (report label), `executable` (bare PATH name looked up
# via `shutil.which` — NEVER invoked bare; see AC3), `prune_argv` (argv
# tail appended after the resolved full path), `dry_run_argv` (argv tail
# for a native dry-run, or None when the tool offers none — every row here
# is None today; none of the five tools expose a cache-prune dry-run flag),
# `wholesale` (bool — True iff `prune_argv` empties the tool's cache/store
# entirely rather than evicting only unreferenced entries; surfaced in the
# reported evidence string so an operator can see at a glance which tools
# evict selectively and which empty wholesale. `pip` is the only True row:
# pip's cache CLI has no selective/unreachable-only prune primitive at all
# (only `list`/`info`/`remove <pattern>`/`purge`), so `purge` — a full wipe
# — is the necessary tradeoff, not an oversight. Every other row's verb is
# a genuine selective GC: `npm cache verify` in particular was chosen over
# `npm cache clean --force` specifically because the latter is also a full
# wipe — see the npm row's own comment below).
#
# huggingface targets `hf`, NOT `huggingface-cli` (AC6): `huggingface-cli`
# is deprecated and exits 1 with "no longer works. Use `hf`" (probed live
# 2026-08-16, see plan's tool-presence table). A future author must not
# "restore" the old name.
#
# playwright is deliberately EXCLUDED from this table (AC7), not silently
# grouped in: it has no prune verb, only `playwright uninstall`, which
# removes installed browsers wholesale — not like-for-like with the other
# five tools' cache-only eviction. A "prune" class must never silently run
# a browser uninstall, so it is left out entirely rather than gated behind
# an opt-in flag this plan does not ask for.
# npm: `cache verify` (not `cache clean --force`) — `clean --force` deletes
# the entire cache directory unconditionally (npm requires `--force`
# specifically because it is a full wipe, not a selective GC). `verify` is
# npm's actual close analog to `uv cache prune`/`pnpm store prune`: it
# garbage-collects unreferenced cache data and verifies integrity while
# keeping the rest. This box runs 50-70 concurrent sessions off a shared
# npm cache; `clean --force` would cost every session a full re-download
# after the next apply=True sweep, `verify` does not (code review finding,
# 2026-08-16).
_TOOLCHAIN_CACHE_TOOLS: Tuple[dict, ...] = (
    {"name": "uv", "executable": "uv", "prune_argv": ("cache", "prune"), "dry_run_argv": None, "wholesale": False},
    {"name": "pip", "executable": "pip", "prune_argv": ("cache", "purge"), "dry_run_argv": None, "wholesale": True},
    {"name": "npm", "executable": "npm", "prune_argv": ("cache", "verify"), "dry_run_argv": None, "wholesale": False},
    {"name": "pnpm", "executable": "pnpm", "prune_argv": ("store", "prune"), "dry_run_argv": None, "wholesale": False},
    {"name": "huggingface", "executable": "hf", "prune_argv": ("cache", "prune"), "dry_run_argv": None, "wholesale": False},
)


def _resolve_toolchain_tool(row: dict) -> Optional[str]:
    """Full-path resolution ONLY (AC3) — never returns/invokes the bare
    executable name. On Windows, `npm`/`pnpm` resolve to `.CMD` shims; a
    bare-name `subprocess.run(["npm", ...])` raises `FileNotFoundError`,
    which naive handling upstream would catch and report as "tool absent" —
    a silent false negative reporting sweep success having reaped nothing.
    `shutil.which` returns the resolved full path (including the `.CMD`
    extension where applicable) or None if the tool is not on PATH."""
    return shutil.which(row["executable"])

# Watchdog wall-clock ceiling (stall arm intentionally dormant — every bash
# call site advances its counter every iteration, per the recipe's confirmed
# reading of the source). Injectable via kwarg or env override so a golden-net
# test can force a bail without a real 300s sleep.
_WATCHDOG_CEILING_SECS_DEFAULT = 300

# 60s cap per `rm -rf` spawn — matches bash `cs_timeout 60 -- rm -rf ...`.
#
# NEGATIVE SPEC (DR-349 § "Dials that raise themselves", 2026-08-21): this is a
# FLAT per-call ceiling and must stay flat. It was previously multiplied by
# `len(chunk)` at the batch call site, which the review finding below had already
# half-corrected — chunking bounded the worst case at 20 minutes per phase instead
# of unbounded, which is a fixed ceiling far above the kill bar, not a fix. A bound
# that grows with its input is not a bound; the deletion phase's real ceiling is now
# the sweep's own `_Watchdog` deadline (see `_delete_paths_batch`), and this constant
# is only the per-spawn runaway guard beneath it. Do not reintroduce a per-item
# factor.
_DELETE_TIMEOUT_SECS = 60

# Batch-delete chunk size — splits a large batch into several bounded `rm -rf`
# calls rather than one. Review finding (amp-s1 #1): a single unchunked call put
# no ceiling on box-hazard liveness for a box running 50-70 concurrent LLM
# sessions, and gave `_Watchdog` no visibility into the deletion phase at all.
# Chunking keeps every subprocess call's worst case fixed, gives later chunks a
# chance to run even if one chunk stalls, and — with the watchdog now threaded
# through — gives the phase a re-checkable deadline between chunks, all without
# changing per-item outcome attribution.
_DELETE_BATCH_CHUNK_SIZE = 20

EmitFn = Callable[[dict], None]


def _resolve_watchdog_ceiling_secs() -> float:
    """Live read of `CRUFT_SWEEP_WATCHDOG_CEILING_SECS`, clamped narrow-only.

    THE seam: the env var is read here and nowhere else, so no consumer can
    re-read it unclamped. See `_Watchdog`'s docstring for the ruling.
    """
    raw = os.environ.get("CRUFT_SWEEP_WATCHDOG_CEILING_SECS")
    if not raw:
        return float(_WATCHDOG_CEILING_SECS_DEFAULT)
    try:
        requested = float(raw)
    except (TypeError, ValueError):
        return float(_WATCHDOG_CEILING_SECS_DEFAULT)
    return min(requested, float(_WATCHDOG_CEILING_SECS_DEFAULT))


# ---------------------------------------------------------------------------
# Watchdog — ceiling-only (stall arm dormant at every call site in the oracle)
# ---------------------------------------------------------------------------


class _Watchdog:
    """Cooperative wall-clock ceiling bail. Mirrors cs_watchdog_check's
    ceiling-only operative behavior (stall-detection arm is dormant in every
    oracle call site, per recipe confirmation).

    The stamped `_start` is the phase's DEADLINE origin, not merely a
    collection-loop guard: `remaining()` is what every subprocess beneath the
    phase derives its own bound from (DR-349 § 4 — a budget is a deadline, not
    a per-spawn timeout, so stacking spawns cannot buy time).

    `CRUFT_SWEEP_WATCHDOG_CEILING_SECS` is NARROW-ONLY (DR-349 § 3, PM ruling
    2026-08-21). It may lower the ceiling; it can never raise it. The `min()`
    is applied AFTER env resolution — the shape `ipc.py ::
    _resolve_dispatch_timeout_secs` already proves — so a stale `export` in a
    sibling repo cannot reach in and grant this sweep more of the box. An
    unparsable or widening value is inert, not an error: it resolves to the
    default, silently and identically to it, because an operator who wanted
    more time is not entitled to it. The `ceiling_secs` kwarg stays unclamped
    as the in-process injection seam (a golden-net test forces a bail without
    a real 300s sleep) — it is not reachable by an operator, who has the
    environment and nothing else.
    """

    def __init__(self, ceiling_secs: Optional[float] = None):
        if ceiling_secs is None:
            ceiling_secs = _resolve_watchdog_ceiling_secs()
        self._ceiling = ceiling_secs
        self._start = time.monotonic()

    def check(self) -> bool:
        """Return True to continue, False to bail (ceiling exceeded)."""
        return (time.monotonic() - self._start) < self._ceiling

    def remaining(self) -> float:
        """Seconds left before the ceiling, floored at 0.0.

        The deadline remainder a subprocess beneath this phase bounds itself
        by. Never negative, so a caller can hand it straight to `min()`.
        """
        return max(self._ceiling - (time.monotonic() - self._start), 0.0)


# ---------------------------------------------------------------------------
# Stat helpers
# ---------------------------------------------------------------------------


def _get_mtime(path: Path) -> int:
    """Mirrors bash `_get_mtime`: mtime as epoch seconds, 0 on failure."""
    try:
        return int(path.stat().st_mtime)
    except OSError:
        print(f"_get_mtime: stat failed for {path}: {sys.exc_info()[1]}", file=sys.stderr)
        return 0


def _file_size(path: Path) -> int:
    """Mirrors bash `_file_size` (wc -c): file size in bytes, 0 on failure."""
    try:
        return path.stat().st_size
    except OSError:
        print(f"_file_size: stat failed for {path}: {sys.exc_info()[1]}", file=sys.stderr)
        return 0


def _dir_size_bytes(path: Path, budget_secs: float = 5.0) -> int:
    """Mirrors bash `_dir_size_bytes` (`du -sk <dir>` * 1024, KB rounding).

    See module docstring Q8 for the st_blocks*512 allocated-disk-usage
    rationale and the Windows (st_blocks-absent) fallback caveat.

    Drift-audit D3 (docs/research/2026-07-28-cruft-sweep-duplicate-port-drift-audit.md):
    wall-clock-bounded at `budget_secs` (default 5.0s), breaking out of the walk past
    the deadline rather than walking an arbitrarily large/NFS-backed subtree to
    completion. Ported from the sibling `coordinator/bin/cruft-sweep` trampoline's own
    `_dir_size_bytes`, which added this exact budget to fix a real production hang
    (state/bug-backlog/2026-07-19-cruft-sweep-sh-dir-size-bytes-du-sk-hang-a052d734d210.yaml)
    — this module previously had no such budget. The budget only truncates the total
    (an under-count on a huge/slow subtree, same direction as the pre-existing
    unreadable-subtree under-count below); it never changes a prune/skip decision,
    since those are driven by mtime, not size.

    Windows st_blocks-absence fix (2026-08-11): the prior implementation
    started `have_st_blocks = True` and only flipped it False the moment a
    stat lacking `st_blocks` was seen — on a platform where `st_blocks` is
    absent from every `os.stat_result` (Windows has no such field at all),
    that flip happened only after bytes had already been mis-accumulated
    into `total_512blocks` from the top-level `path.stat()` probe (0 there,
    since `hasattr` gated the add — but any per-entry bytes seen before the
    first non-st_blocks entry landed in `total_512blocks`, not
    `total_size_fallback`, and were then discarded wholesale by the final
    `if have_st_blocks` branch). On Windows this always resolved to
    `have_st_blocks=False` with `total_size_fallback` sitting at 0 for any
    walk where the FIRST entry happened to still report `hasattr(st,
    "st_blocks")` True in some odd stat-shim case, or more simply: the
    per-entry flip-and-continue design has no path back to reconcile bytes
    already on the wrong side of the split. Fixed with a single up-front
    platform probe — `hasattr(os.stat_result, "st_blocks")` — checked once
    before the walk, deciding for the whole call which accumulator every
    single entry (including the top-level `path.stat()`) feeds. This is
    simpler than a per-entry flag (no split-then-reconcile step is possible
    or needed) and matches the documented contract: platforms with
    `st_blocks` get byte-for-byte unchanged `du -sk`-style allocated-size
    behavior, platforms without it (Windows) get an accurate `st_size`-based
    apparent-size total instead of a silent 0.

    Same fix, KB-floor half: the final `kb = total // 1024; return kb *
    1024` step replicates `du -sk`'s own KB-granularity rounding, which only
    makes sense against `st_blocks`-derived allocated size (every real file
    or dir consumes at least one whole block, so a nonempty tree's allocated
    total is never sub-1024 once more than one or two entries exist). Applied
    to the `st_size` fallback's raw apparent-byte sum, that same floor
    divides away any small-but-nonempty tree (e.g. one short text file) down
    to a reported 0 — silently reproducing the exact under-report this fix
    exists to eliminate, just moved one line later. The fallback total is
    therefore returned as the raw apparent-byte sum, with no KB-floor
    rounding applied — still documented as a divergence from `du -sk`
    (Q8), just no longer a divergence that reads as "zero bytes used."
    """
    have_st_blocks = hasattr(os.stat_result, "st_blocks")

    total_512blocks = 0
    total_size_fallback = 0
    try:
        st = path.stat()
        if have_st_blocks:
            total_512blocks += st.st_blocks
        else:
            total_size_fallback += st.st_size
    except OSError:
        print(f"_dir_size_bytes: stat failed for {path}: {sys.exc_info()[1]}", file=sys.stderr)
        pass

    deadline = time.monotonic() + budget_secs
    # NOTE: bare os.walk(), no onerror= -- an unreadable nested subtree
    # silently drops out of the total (same idiom this session's fixes
    # eliminated elsewhere; see Finding 3, 2026-07-22 slice1 review). Kept
    # bare here deliberately: this is a best-effort human-readable-MB
    # estimate feeding banners/JSONL size_bytes fields, not a prune/no-prune
    # gate, so it under-counts on an unreadable subtree rather than warning.
    for root, dirs, files in os.walk(path):
        if time.monotonic() > deadline:
            break
        for name in list(dirs) + list(files):
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except OSError:
                print(f"_dir_size_bytes: lstat failed for {p}: {sys.exc_info()[1]}", file=sys.stderr)
                continue
            if have_st_blocks:
                total_512blocks += st.st_blocks
            else:
                total_size_fallback += st.st_size

    if have_st_blocks:
        total_bytes = total_512blocks * 512
        kb = total_bytes // 1024
        return kb * 1024

    # Fallback path (Windows / no st_blocks): raw apparent-size sum, NOT
    # KB-floored (see docstring's "KB-floor half" note) — documented
    # divergence from `du -sk` — not a golden-diff parity target off-POSIX.
    return total_size_fallback


# ---------------------------------------------------------------------------
# JSONL emission
# ---------------------------------------------------------------------------


def emit_jsonl(
    class_: str,
    path: str,
    name: str,
    size_bytes: int,
    mtime: int,
    disposition: str,
    evidence: str,
    *,
    emit_fn: Optional[EmitFn] = None,
) -> None:
    """Mirrors bash `_emit_jsonl`. Default emit_fn prints one JSON line to
    stdout (bash-parity); pass a list-appending callable to capture records
    in-process (golden-diff tests, or the DoE trampoline's --json mode)."""
    rec = {
        "class": class_,
        "path": path,
        "name": name,
        "size_bytes": int(size_bytes),
        "mtime": int(mtime),
        "disposition": disposition,
        "evidence": evidence,
    }
    if emit_fn is not None:
        emit_fn(rec)
    else:
        print(json.dumps(rec))


def _banner(msg: str, *, quiet: bool) -> None:
    if not quiet:
        print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# Delete primitive — subprocess rm -rf with 60s timeout, best-effort continue.
# Mirrors bash `cs_timeout 60 -- rm -rf "$target" 2>/dev/null || true`: a
# genuinely wedged (D-state/NFS) delete can be timed out and abandoned the
# same way cs_timeout abandons the bash rm; shutil.rmtree cannot be hard-killed.
# ---------------------------------------------------------------------------


_REPARSE_POINT_ATTR = 0x400


def _is_link_entry(entry: "os.DirEntry") -> bool:
    """True for a symlink or a Windows junction/reparse point, judged without following it."""
    try:
        if entry.is_symlink():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & _REPARSE_POINT_ATTR)


def _remove_link(path: str) -> bool:
    """Unlink a symlink or junction itself; the target is never entered. True when it is gone."""
    for remove in (os.unlink, os.rmdir):
        try:
            remove(path)
            return True
        except OSError:
            continue
    return False


def _unlink_links_in(root: Path) -> int:
    """Remove every symlink and junction under `root` (or `root` itself when it is one) before a
    recursive delete, so no delete can walk into a link's target. Never follows a link and never
    raises. Returns the number of links removed."""
    removed = 0
    try:
        top = os.lstat(root)
    except OSError:
        return 0
    if stat.S_ISLNK(top.st_mode) or getattr(top, "st_file_attributes", 0) & _REPARSE_POINT_ATTR:
        return 1 if _remove_link(str(root)) else 0
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            if _is_link_entry(entry):
                removed += 1 if _remove_link(entry.path) else 0
            elif entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
    return removed


_CODEX_SCRATCH_DIRS = ("codex-home", "codex-tmp")
_NOT_REMOVED = "still on disk after delete"

_UNWRITABLE: ContextVar[Optional[list]] = ContextVar("cruft_sweep_unwritable", default=None)


@contextlib.contextmanager
def collect_unwritable() -> Iterator[list]:
    """Yield the list that fills with deleted paths whose log rows could not be written."""
    sink: list = []
    token = _UNWRITABLE.set(sink)
    try:
        yield sink
    finally:
        _UNWRITABLE.reset(token)


def _journal(repo_root: Optional[Path] = None, paths: Iterable[Path] = ()) -> DeletionJournal:
    if repo_root is None or not (repo_root / ".git").exists():
        return DeletionJournal(None, "cruft_sweep")
    roots = [p.relative_to(repo_root).as_posix() for p in paths if p.is_relative_to(repo_root)]
    return DeletionJournal(repo_root, "cruft_sweep", roots=roots)


def _finish(journal: Optional[DeletionJournal]) -> None:
    if journal is None:
        return
    unwritable = journal.finish()["log_unwritable"]
    if not unwritable:
        return
    print(f"[cruft-sweep] deletion log unwritable for: {', '.join(unwritable)}", file=sys.stderr)
    sink = _UNWRITABLE.get()
    if sink is not None:
        sink.extend(unwritable)


def _after(journal: Optional[DeletionJournal], target: Path) -> None:
    if journal is not None:
        journal.after(target, error=_NOT_REMOVED if os.path.lexists(target) else None)


def _codex_held(repo_root: Path, paths: Iterable[Path]) -> set:
    """Those of ``paths`` that a live Codex worker or ``state/scratch-keep.yaml`` keeps."""
    paths = list(paths)
    return _codex_homes_held(repo_root, paths) | _manifest_held(repo_root, paths)


def _manifest_held(repo_root: Path, paths: "list[Path]") -> set:
    from coordinator_core.ops.fleet.scratch_hygiene_plan import kept_scratch_paths, manifest_covers

    rels = {str(p): p.relative_to(repo_root).as_posix() for p in paths if p.is_relative_to(repo_root)}
    if not rels:
        return set()
    kept = kept_scratch_paths(repo_root)
    if kept is None:
        return set(rels)
    return {path for path, rel in rels.items() if any(manifest_covers(k, rel) for k in kept)}


def _codex_homes_held(repo_root: Path, paths: Iterable[Path]) -> set:
    homes = [repo_root / "scratch" / name for name in _CODEX_SCRATCH_DIRS]
    hits = {str(p) for p in paths if any(p == h or p.is_relative_to(h) for h in homes)}
    return hits if hits and codex_scratch_in_use(repo_root) else set()


class _KeptScope:
    """The keep-list answers of one run: the pass opens on the first candidate asked about.
    `rows` holds the report once the scope has closed."""

    def __init__(self, repo_root: "Optional[Path]") -> None:
        self.repo_root = repo_root
        self.rows: list = []
        self._pass = None
        self._verdicts: dict = {}

    def holds(self, path: "Path | str") -> bool:
        key = os.fspath(path)
        if key not in self._verdicts:
            try:
                if self._pass is None:
                    from coordinator_core.ops import kept_runs

                    root = os.getcwd() if self.repo_root is None else self.repo_root
                    self._pass = kept_runs.open_pass(root, "cruft_sweep", box_wide=True)
                self._verdicts[key] = bool(self._pass.holds(key))
            except Exception as exc:  # noqa: BLE001 -- an unanswered keep list keeps
                print(f"[cruft-sweep] kept, the keep list could not be read for {key}: {exc!r}", file=sys.stderr)
                return True
        return self._verdicts[key]

    def close(self) -> None:
        if self._pass is None:
            return
        try:
            self.rows = self._pass.report()
        except Exception as exc:  # noqa: BLE001
            print(f"[cruft-sweep] keep-list report failed: {exc!r}", file=sys.stderr)


_KEPT: ContextVar[Optional[_KeptScope]] = ContextVar("cruft_sweep_kept", default=None)


@contextlib.contextmanager
def kept_scope(repo_root: Optional[Path] = None) -> Iterator[_KeptScope]:
    """Make the delete helpers honour the keep list; a nested scope joins the outer one."""
    active = _KEPT.get()
    if active is not None:
        yield active
        return
    scope = _KeptScope(repo_root)
    token = _KEPT.set(scope)
    try:
        yield scope
    finally:
        _KEPT.reset(token)
        scope.close()


def _kept_phase(fn):
    takes_root = next(iter(inspect.signature(fn).parameters)) == "repo_root"

    @functools.wraps(fn)
    def run(*args, **kwargs):
        root = (args[0] if args else kwargs.get("repo_root")) if takes_root else None
        with kept_scope(root):
            return fn(*args, **kwargs)

    return run


#: For a caller outside this module that deletes through `_delete_file`.
kept_whole = _kept_phase


def _held(path: "Path | str") -> bool:
    # invariant: every phase that reaches a delete runs inside `kept_scope`; outside one nothing is asked.
    scope = _KEPT.get()
    return scope is not None and scope.holds(path)


def _delete_path(
    target: Path, *, journal: Optional[DeletionJournal] = None, size: Optional[int] = None
) -> bool:
    """Best-effort `rm -rf` with a 60s timeout. Returns True iff `target` is
    confirmed gone afterward — callers MUST gate prune counting/logging on
    this return value rather than assuming success from a non-raising call.

    --- Tier 2 (behaviour change -- PM sign-off required) ---
    BEHAVIOUR CHANGE (2026-07-22, break-class fix): previously returned None
    and swallowed a nonzero returncode as well as both exceptions, so a
    failed delete (e.g. permission-denied) was still counted/logged as
    pruned. Now returncode is checked and existence is confirmed.
    --- end Tier 2 ---
    """
    if _held(target):
        return False
    if journal is not None:
        journal.before([(target, size)])
    _unlink_links_in(target)
    removed = False
    try:
        result = subprocess.run(
            ["rm", "-rf", str(target)],
            timeout=_DELETE_TIMEOUT_SECS,
            capture_output=True,
            **leaf_spawn_creationflags(),
        )
        removed = result.returncode == 0 and not target.exists()
    except (subprocess.TimeoutExpired, OSError):
        print(f"_delete_path: rm -rf failed for {target}: {sys.exc_info()[1]}", file=sys.stderr)
    _after(journal, target)
    return removed


def _delete_paths_batch(
    targets: Sequence[Path],
    *,
    watchdog: Optional["_Watchdog"] = None,
    root: Optional[Path] = None,
    journal: Optional[DeletionJournal] = None,
    sizes: Optional[dict] = None,
) -> dict:
    """Batched replacement for a per-item `_delete_path` loop: one `rm -rf`
    subprocess call removing every target, rather than one call per target.

    Preserves `_delete_path`'s own contract (see its docstring) applied to
    N targets instead of 1: success is decided by post-hoc existence, never
    by the subprocess's aggregate returncode or by whether it raised. A
    per-target failure inside the batch (permission-denied, one bad path)
    does NOT abort the remaining targets -- `rm -rf a b c` is coreutils'
    own per-item-isolating primitive, continuing past one target's failure
    to attempt the rest, and a timeout-killed process still leaves whatever
    it already removed removed. So every target's disposition is read off
    its own `exists()` check below, exactly like the single-item helper,
    never inferred from the batch call's exit status.

    Targets are processed in fixed-size chunks of `_DELETE_BATCH_CHUNK_SIZE`,
    each issued as its own `rm -rf` subprocess call bounded by the FLAT
    `_DELETE_TIMEOUT_SECS`, further clamped to whatever `watchdog` has left of
    the sweep's ceiling. A chunk that times out or errors does not stop later
    chunks from being attempted.

    NEGATIVE SPEC (DR-349, 2026-08-21): the per-chunk bound was
    `_DELETE_TIMEOUT_SECS * len(chunk)` -- a per-item multiplier defended as
    "the per-target 60s floor the single-item helper gives every delete". That
    defence is the "give it more time" reflex written into code: it granted a
    full chunk 20 minutes of a box carrying 50-70 concurrent sessions, and it
    was a fixed ceiling far above the kill bar rather than a bound. It is gone,
    and nothing here may scale with the batch's size again.

    What replaces it is the deadline the multiplier was standing in for.
    Review finding amp-s1 #1 diagnosed the real gap exactly -- deletion had "no
    ceiling visible to `_Watchdog`, which only bounds the collection phase, not
    deletion" -- and chunking only half-applied the remedy. Threading the
    phase's own watchdog through closes it: each chunk derives its bound from
    the REMAINDER of the sweep's ceiling, so the whole deletion phase now lives
    inside the same deadline the collection phase does, and stacking chunks
    cannot buy time. Past the deadline, remaining chunks are not spawned at all
    -- their targets are still reported, by the same post-hoc `exists()` check
    every other target gets, so the return shape is unchanged.

    `watchdog` is optional because one caller (`sweep_subagent_sandbox_files`)
    has no watchdog by design; that path keeps the flat per-spawn bound alone.

    With `root`, a target reached through a link or junction below `root`, or resolving outside it,
    is refused and reported not gone.

    Returns {str(target): confirmed_gone_bool} for every entry in `targets`.
    """
    results: dict = {}
    if root is not None:
        refused = {str(t): bad for t in targets if (bad := unsafe_path(root, t))}
        for bad in sorted(set(refused.values())):
            print(f"_delete_paths_batch: refused, {bad} is a link or outside {root}", file=sys.stderr)
        results.update(dict.fromkeys(refused, False))
        targets = [t for t in targets if str(t) not in refused]
    held = {str(t) for t in targets if _held(t)}
    if held:
        results.update(dict.fromkeys(held, False))
        targets = [t for t in targets if str(t) not in held]
    if not targets:
        return results
    if len(targets) == 1:
        # Single-target call: delegate to the single-item primitive rather
        # than constructing a one-element batch argv -- identical outcome,
        # identical stderr message on failure, and keeps `_delete_path`
        # itself as the seam a caller/test mocks for the N==1 case.
        if journal is not None:
            journal.before([(targets[0], (sizes or {}).get(str(targets[0])))])
        removed = _delete_path(targets[0])
        _after(journal, targets[0])
        return {**results, str(targets[0]): removed}
    for start in range(0, len(targets), _DELETE_BATCH_CHUNK_SIZE):
        chunk = targets[start:start + _DELETE_BATCH_CHUNK_SIZE]
        chunk_timeout = float(_DELETE_TIMEOUT_SECS)
        if watchdog is not None:
            chunk_timeout = min(chunk_timeout, watchdog.remaining())
        if chunk_timeout <= 0.0:
            print(
                f"_delete_paths_batch: watchdog ceiling reached, skipping rm -rf for "
                f"{len(chunk)} target(s)",
                file=sys.stderr,
            )
            results.update({str(t): not t.exists() for t in chunk})
            continue
        if journal is not None:
            journal.before([(t, (sizes or {}).get(str(t))) for t in chunk])
        for t in chunk:
            _unlink_links_in(t)
        try:
            subprocess.run(
                ["rm", "-rf"] + [str(t) for t in chunk],
                timeout=chunk_timeout,
                capture_output=True,
                **no_console_creationflags(),
            )
        except (subprocess.TimeoutExpired, OSError):
            print(f"_delete_paths_batch: rm -rf failed for {len(chunk)} target(s): {sys.exc_info()[1]}", file=sys.stderr)
        # Outcome is decided by post-hoc existence per target, never by the
        # chunk subprocess's aggregate returncode or whether it raised --
        # same contract as `_delete_path`, applied per chunk member.
        results.update({str(t): not t.exists() for t in chunk})
        for t in chunk:
            _after(journal, t)
    return results


def _delete_file(
    target: Path, *, journal: Optional[DeletionJournal] = None, size: Optional[int] = None
) -> bool:
    """Best-effort file delete. Returns True iff `target` is confirmed gone
    afterward.

    --- Tier 2 (behaviour change -- PM sign-off required) ---
    See _delete_path docstring for the same behaviour-change note.
    --- end Tier 2 ---
    """
    if _held(target):
        return False
    if journal is not None:
        journal.before([(target, size)])
    try:
        target.unlink()
    except OSError as exc:
        print(f"_delete_file: unlink failed for {target}: {exc}", file=sys.stderr)
        if journal is not None:
            journal.after(target, error=exc)
        return False
    _after(journal, target)
    return not target.exists()


# ---------------------------------------------------------------------------
# Concurrency lock — non-blocking try-once-and-yield (NOT locked_write.py's
# locked_rmw, which blocks-with-timeout-and-mutates; wrong primitive here).
# ---------------------------------------------------------------------------


def try_acquire_lock(lock_dir: Path) -> bool:
    """Atomic try-lock via mkdir. Returns True on acquisition, False on
    contention (caller should exit 0 silently, matching the bash oracle)."""
    try:
        os.mkdir(lock_dir)
        return True
    except FileExistsError:
        print(f"try_acquire_lock: {lock_dir} already exists — another run owns it", file=sys.stderr)
        return False


def release_lock(lock_dir: Path) -> None:
    try:
        os.rmdir(lock_dir)
    except OSError:
        print(f"release_lock: rmdir failed for {lock_dir}: {sys.exc_info()[1]}", file=sys.stderr)
        pass


# ---------------------------------------------------------------------------
# Log-append helper — per-phase row, apply-mode + items-gated (matches every
# bash `_sweep_*` function's own log-append block).
# ---------------------------------------------------------------------------


def _append_log_row(log_path: Optional[Path], class_label: str, total_bytes: int, total_items: int) -> None:
    if log_path is None:
        return
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"| {ts} | {class_label} | {total_bytes} bytes | {total_items} items |\n")
        declare_write(log_path)
    except OSError:
        print(f"_append_log_row: could not write log row to {log_path}: {sys.exc_info()[1]}", file=sys.stderr)
        pass


# ---------------------------------------------------------------------------
# Shared name/path predicates
# ---------------------------------------------------------------------------


def _is_auto_prune_name(name: str) -> bool:
    if name in _SCRATCH_AUTO_PRUNE_NAMES:
        return True
    return len(name) == 1 and "a" <= name <= "z"


def _is_confirm_needed_name(name: str) -> bool:
    return name in _SCRATCH_CONFIRM_NEEDED_NAMES


def _is_backup_name(name: str) -> bool:
    if name.startswith("_"):
        return True
    if ".bak" in name:
        return True
    if "-bak-" in name:
        return True
    if ".preisource-bak-" in name:
        return True
    return False


def _has_git_boundary(path: str) -> bool:
    return ".git" in PurePath(path).parts


def _has_negative_spec_component(path: str) -> bool:
    parts = set(PurePath(path).parts)
    return bool(parts & _NEGATIVE_SPEC_COMPONENTS)


def _is_pruned_child(dir_str: str, pruned_parents: List[str]) -> bool:
    """True if `dir_str` is `parent` itself or nested under an already-queued-
    for-prune `parent` (i.e. an `rm -rf` of the parent already deleted it).

    Drift-audit D4 (docs/research/2026-07-28-cruft-sweep-duplicate-port-drift-audit.md):
    checks BOTH path separators, not just "/" — `os.walk()` yields native
    (backslash) paths on Windows, so a forward-slash-only prefix check can never
    match there, letting an already-deleted child be "found" again on its own
    turn in the loop and double-counted as a fresh prune (`_delete_path`'s
    `rm -rf` on an absent target still confirms non-existence). Ported from the
    sibling `coordinator/bin/cruft-sweep` trampoline's own `_is_pruned_child`,
    which already handled this; this module's prior `any(dir_str.startswith(parent
    + "/") ...)` check did not.
    """
    for parent in pruned_parents:
        if dir_str == parent:
            return True
        if dir_str.startswith(parent + "/") or dir_str.startswith(parent + "\\"):
            return True
    return False


def _is_untracked(repo_root: Path, path: Path) -> bool:
    """Mirrors bash `_is_untracked`: True if untracked-or-not-a-git-repo."""
    import shutil as _shutil

    if _shutil.which("git") is None:
        return True
    if git_dir(str(repo_root)) is None:
        return True

    try:
        # Forward-slash: `rel` is a git PATHSPEC argument below. git only ever
        # speaks '/' paths, so a native-separator pathspec is a cross-process
        # wire value with the wrong shape on Windows.
        rel = rel_id(path, repo_root)
    except ValueError:
        rel = str(path)

    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--error-unmatch", rel],
            capture_output=True, timeout=10,
            **leaf_spawn_creationflags(),
        )
        if r.returncode == 0:
            return False  # tracked
    except (OSError, subprocess.TimeoutExpired):
        print(f"_is_untracked: git ls-files failed for {rel}: {sys.exc_info()[1]}", file=sys.stderr)
        pass

    # Not tracked (either check-ignore or plain untracked) — both treated as
    # untracked per the oracle's fall-through.
    return True


def _batch_is_untracked_dirs(repo_root: Path, dirs: Sequence[Path]) -> dict:
    """Batched replacement for a per-directory `_is_untracked` loop.

    Query shape established first: `sweep_scratch`'s per-candidate question
    is "is ANY tracked file present under this directory pathspec" — a
    worktree-index membership question, not a range/reachability one. `git
    ls-files -- <pathspec1> <pathspec2> ...` resolves each pathspec
    independently (object/pathspec batching, safe per § Anti-scope 1/2/4 —
    this is not `git rev-list A..B C..D`'s forbidden single set-expression
    shape), so every directory's tracked-or-not answer can be read off one
    combined `git ls-files` invocation instead of one `git ls-files
    --error-unmatch <dir>` spawn per directory.

    A `dirs` entry absent from the tracked-file output is read as
    "untracked" — the same reconciliation discipline as
    `emit/sections/handoffs.py::_resolve_shipped_in_dates` (prefix-match
    plus an explicit membership decision, § Anti-scope 25): here "absent"
    correctly means "no tracked file under this dir", matching the
    single-item oracle's own fall-through (a git failure, or a
    --error-unmatch miss, both read as untracked).

    Returns {str(dir): is_untracked_bool} for every entry in `dirs`.
    """
    import shutil as _shutil

    if not dirs:
        return {}
    if _shutil.which("git") is None:
        return {str(d): True for d in dirs}
    if git_dir(str(repo_root)) is None:
        return {str(d): True for d in dirs}

    rels: dict = {}
    for d in dirs:
        try:
            rels[str(d)] = rel_id(d, repo_root)
        except ValueError:
            rels[str(d)] = str(d)

    pathspecs = sorted(set(rels.values()))
    tracked_files: List[str] = []
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--"] + pathspecs,
            capture_output=True, text=True, timeout=30,
            **no_console_creationflags(),
        )
        if r.returncode == 0:
            tracked_files = r.stdout.splitlines()
        else:
            print(
                f"_batch_is_untracked_dirs: git ls-files exited {r.returncode} for {repo_root}: "
                f"{(r.stderr or '').strip()}",
                file=sys.stderr,
            )
    except (OSError, subprocess.TimeoutExpired):
        print(f"_batch_is_untracked_dirs: git ls-files failed for {repo_root}: {sys.exc_info()[1]}", file=sys.stderr)
        # tracked_files stays [] — every dir below is then reported
        # untracked, mirroring the single-item oracle's own except-clause
        # fall-through ("Not tracked ... per the oracle's fall-through").

    result: dict = {}
    for d in dirs:
        rel = rels[str(d)]
        prefix = rel.rstrip("/") + "/"
        is_tracked = any(f == rel or f.startswith(prefix) for f in tracked_files)
        result[str(d)] = not is_tracked
    return result


def _is_orphan_name_match(name: str) -> bool:
    if name in _ORPHAN_NAME_MATCH_LITERALS:
        return True
    if name.startswith("untitled"):
        return True
    return len(name) == 1 and "a" <= name <= "z"


def _has_sonnet_fingerprint(child: Path) -> bool:
    if (child / "vector" / "store" / "chroma.sqlite3").is_file():
        return True
    if (child / "project" / "Saved" / "ProjectRag" / "vector_store" / "chroma.sqlite3").is_file():
        return True
    jsonl = child / "mcp_queries.jsonl"
    if jsonl.is_file():
        try:
            count = sum(1 for _ in child.iterdir())
        except OSError:
            count = 1
        if count <= 1:
            return True
    return False


# ---------------------------------------------------------------------------
# Net-new predicates for sweep_empty_toplevel_dirs (see module docstring's
# "Net-new phase" section — no bash-oracle counterpart for any of these).
# ---------------------------------------------------------------------------


def _git_available() -> bool:
    import shutil as _shutil

    return _shutil.which("git") is not None


def _is_inside_git_work_tree(repo_root: Path) -> bool:
    """True iff `repo_root` resolves inside a git work tree. False (never
    raises) on any git failure/absence/timeout — callers MUST treat False as
    "cannot verify, skip" rather than "definitely not a repo, proceed"."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=10,
            **leaf_spawn_creationflags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def _is_git_ignored(repo_root: Path, name: str) -> bool:
    """True iff `name` (a top-level child of repo_root) matches a
    .gitignore pattern. False on any git failure — an unignorable-to-verify
    path is treated as NOT ignored (falls through to the other gates, which
    still require the 24h age floor and zero-files-recursively predicate
    before anything is ever deleted)."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", "--", name],
            capture_output=True, timeout=10,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _batch_git_ignored_names(repo_root: Path, names: Sequence[str]) -> set:
    """Batched replacement for a per-child `_is_git_ignored` loop.

    Query shape established first: `sweep_empty_toplevel_dirs`'s per-child
    question is "does this top-level name match a `.gitignore` pattern" —
    `git check-ignore` is natively stdin-fed (`--stdin`, one name per line),
    so this is a single-call primitive, not `check-ignore -q -- <name>` run
    once per child. This is object/name batching, not range batching — each
    stdin line resolves independently, so § Anti-scope 1/2/4's forbidden
    set-expression shape does not apply here.

    `git check-ignore --stdin` prints ONLY the names that ARE ignored (one
    per line) — per § Anti-scope 25, a `names` entry absent from that output
    is read as "not ignored", matching the single-item oracle's own
    fail-open-to-"not ignored" behavior on any git failure (see
    `_is_git_ignored`'s docstring: "an unignorable-to-verify path is treated
    as NOT ignored"). Non-fatal `check-ignore` failure (including the
    documented "no name matched" returncode 1) returns an empty set for the
    same reason.

    Returns the set of `names` entries git-ignore-matched.
    """
    import shutil as _shutil

    if not names:
        return set()
    if _shutil.which("git") is None:
        return set()
    try:
        # bytes I/O, NOT text=True: on Windows, text-mode input translates a
        # bare "\n" to "\r\n" on write, and `check-ignore --stdin` reads
        # stdin as literal newline-delimited pathnames -- a trailing "\r"
        # left on each line either fails to match a real ignore pattern or
        # (worse) is silently absorbed into a directory-pattern match,
        # corrupting the ignored-name set either way. Encode/decode by hand
        # to force LF regardless of platform.
        r = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "--stdin"],
            input=("\n".join(names) + "\n").encode("utf-8"),
            capture_output=True, timeout=30,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        print(f"_batch_git_ignored_names: git check-ignore --stdin failed for {repo_root}: {sys.exc_info()[1]}", file=sys.stderr)
        return set()
    # returncode 0 = at least one match, 1 = no matches (not an error), any
    # other code = treated as a failure -> fail open to "not ignored", same
    # posture as the single-item helper.
    if r.returncode not in (0, 1):
        print(
            f"_batch_git_ignored_names: git check-ignore --stdin exited {r.returncode} for {repo_root}: "
            f"{(r.stderr or b'').decode('utf-8', errors='replace').strip()}",
            file=sys.stderr,
        )
        return set()
    stdout_text = r.stdout.decode("utf-8", errors="replace")
    return {line for line in stdout_text.splitlines() if line}


def _scan_empty_subtree(root: Path) -> Tuple[bool, int]:
    """Return (is_empty, max_mtime_epoch) for `root`'s recursive subtree.

    "Empty" means zero real files anywhere beneath `root` — not
    `len(os.listdir()) == 0`, since the incident this phase exists to catch
    (a fake-$HOME skeleton) had ten levels of nested empty directories.
    Symlinks (to a file OR a directory) count as entries that disqualify
    emptiness — git can track a symlink as a real blob, so a directory
    containing one is not safely git-invisible cruft — but are never
    followed/descended-into (os.walk's default `followlinks=False`), per the
    "symlinks count as entries, not as files-to-follow" pin.

    An unreadable nested subtree is treated conservatively as NOT empty
    (skip rather than risk deleting content this scan could not fully
    inspect) — same fail-closed posture as every delete gate in this module.
    """
    max_mtime = _get_mtime(root)
    has_content = False
    unreadable = False

    def _onerror(exc: OSError) -> None:
        nonlocal unreadable
        unreadable = True

    for dirpath, dirnames, filenames in os.walk(root, onerror=_onerror, followlinks=False):
        dp = Path(dirpath)
        try:
            max_mtime = max(max_mtime, int(dp.stat().st_mtime))
        except OSError:
            # stat unavailable (removed mid-walk); leave max_mtime unchanged
            pass

        for fname in filenames:
            has_content = True
            try:
                max_mtime = max(max_mtime, int((dp / fname).lstat().st_mtime))
            except OSError:
                # lstat unavailable (removed mid-walk); leave max_mtime unchanged
                pass

        for dname in dirnames:
            dpath = dp / dname
            if dpath.is_symlink():
                has_content = True
                try:
                    max_mtime = max(max_mtime, int(dpath.lstat().st_mtime))
                except OSError:
                    # lstat unavailable (removed mid-walk); leave max_mtime unchanged
                    pass

    return (not has_content and not unreadable), max_mtime


_PREDECESSOR_RE = re.compile(
    r"^predecessor:\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.MULTILINE,
)


class BlocklistIncompleteError(RuntimeError):
    """Raised when a harness sweep is asked to `apply` against a UUID
    blocklist that `build_uuid_blocklist` could not fully scan. A partial
    blocklist is a silently-narrowed protected set: a UUID whose handoff was
    unreadable would fall out of the blocklist and `_is_blocked` would wrongly
    return False for it, letting the sweep delete session/harness state that
    a live handoff still references. That is unrecoverable, so callers MUST
    fail closed (abort --apply) rather than proceed on incomplete knowledge.
    """


def build_uuid_blocklist(handoffs_dir: Path) -> Tuple[set, bool]:
    """Mirrors bash `_build_uuid_blocklist`: scan *.md files directly under
    handoffs_dir for `predecessor: <uuid>` lines, return the set of UUIDs.

    Takes an already-resolved directory Path (NOT a glob string) — glob
    resolution / --handoffs-glob parsing is the DoE trampoline's concern.
    Empty set (not error) when handoffs_dir doesn't exist.

    Returns (blocklist, complete). `complete` is False when at least one
    *.md file under handoffs_dir could not be read — the returned blocklist
    is then a lower bound, not the true protected set. Callers that gate a
    destructive sweep on this blocklist under apply=True MUST fail closed
    when complete is False (see BlocklistIncompleteError) rather than treat
    the narrowed set as authoritative.

    BEHAVIOUR CHANGE (2026-07-22, break-class fix): previously an unreadable
    file was silently skipped with a bare `continue` and the return type was
    a plain `set` with no signal that the scan was incomplete.
    """
    blocklist: set = set()
    complete = True
    if not handoffs_dir.is_dir():
        return blocklist, complete
    # NOTE: strict listing, NOT glob("*.md") — Path.glob()'s selector silently
    # swallows PermissionError while walking (an unreadable handoffs_dir itself
    # yields an empty iterator, no exception), which would make an
    # `except OSError` around the glob() call dead code for the exact
    # permission-denied case it's meant to guard. A strict listing raises OSError
    # as expected, so an unreadable directory now trips complete=False
    # instead of silently returning (set(), True).
    try:
        entries = iter_dir_entries(handoffs_dir, ".md", strict=True)
    except OSError as exc:
        # --- Tier 2 (behaviour change -- PM sign-off required) ---
        print(
            f"[cruft-sweep] WARNING: cannot scan handoffs directory "
            f"(protected set is now a LOWER BOUND): {handoffs_dir}: {exc}",
            file=sys.stderr,
        )
        return blocklist, False
        # --- end Tier 2 ---
    for md_file in entries:
        try:
            content = md_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(
                f"[cruft-sweep] WARNING: unreadable handoff file excluded from "
                f"UUID blocklist scan (protected set is now a LOWER BOUND): {md_file}: {exc}",
                file=sys.stderr,
            )
            complete = False
            continue
        for m in _PREDECESSOR_RE.finditer(content):
            blocklist.add(m.group(1))
    return blocklist, complete


def _is_blocked(uuid: str, blocklist: Iterable[str]) -> bool:
    if not uuid:
        return False
    return uuid in blocklist


# ---------------------------------------------------------------------------
# BCHST-C3 — sub-tier artifact walk + sub-tier age pass + size-cap pass.
# Spec: docs/plans/2026-09-26-bound-the-claude-home-sub-tier-retention.md
# ---------------------------------------------------------------------------

_UuidArtifactTuple = Tuple[Path, str, str, int, int]  # path, uuid, artifact_class, size, mtime


def _walk_uuid_artifacts(
    projects_root: Path,
    blocklist: Iterable[str],
    watchdog: "_Watchdog",
) -> List[_UuidArtifactTuple]:
    """One `os.scandir` recursion over `projects_root`, yielding
    `(path, uuid, artifact_class, size, mtime)` for every UUID-gated
    artifact — the single collection pass both the sub-tier age pass and
    the size-cap pass consume, so neither re-walks the tree.

    The UUID gate is an ALLOWLIST, re-derived here rather than inherited
    from `sweep_harness`'s own uuid-dir loop: a candidate is admitted only
    if its first component under `<repo>/` matches `_UUID_RE` as a
    directory, or it is a `<uuid>.jsonl` whose stem matches. `memory/`, and
    every other non-UUID name, is never descended into and never counted —
    this allowlist is what keeps `memory/` unswept, with no second,
    redundant deny-list check (Anti-scope). A blocklisted UUID's whole
    subtree, and its `.jsonl`, are skipped AT THE GATE: neither yielded nor
    walked.

    Depth-1 files directly inside `<uuid>/` (e.g. `ccr-tip.json`) are never
    yielded — see Design § mtime invariance: unlinking one would reset
    `<uuid>/`'s own mtime and blind the whole-dir 14-day pass for another
    14 days. Only files nested one level deeper, inside a class
    subdirectory (`subagents/`, `tool-results/`, `workflows/`, or any
    other name — folded into `"other"`), are ever candidates; removing
    those touches only that subdirectory's mtime, never `<uuid>/`'s own.

    `artifact_class` is one of `"transcript"` (the top-level `<uuid>.jsonl`),
    `"subagents"` / `"tool-results"` / `"workflows"` (first path component
    inside `<uuid>/`), or `"other"`.

    Symlinks are never followed and never yielded — every `is_dir`/`is_file`
    check below passes `follow_symlinks=False`, and every stat is taken the
    same way.
    """
    blocklist = set(blocklist)
    out: List[_UuidArtifactTuple] = []

    if not projects_root.is_dir():
        return out

    try:
        repo_entries = list(os.scandir(projects_root))
    except OSError:
        return out

    for repo_entry in repo_entries:
        if not watchdog.check():
            return out
        if not repo_entry.is_dir(follow_symlinks=False):
            continue
        repo_path = Path(repo_entry.path)
        try:
            child_entries = list(os.scandir(repo_path))
        except OSError:
            continue
        for child in child_entries:
            if not watchdog.check():
                return out
            name = child.name
            if child.is_dir(follow_symlinks=False):
                if not _UUID_RE.match(name):
                    continue  # memory/, or any other non-uuid dir: never descended
                session_uuid = name
                if _is_blocked(session_uuid, blocklist):
                    continue  # whole subtree skipped at the gate
                _walk_session_dir(Path(child.path), session_uuid, watchdog, out)
            elif child.is_file(follow_symlinks=False):
                if not name.endswith(".jsonl"):
                    continue
                stem = name[: -len(".jsonl")]
                if not _UUID_RE.match(stem):
                    continue
                if _is_blocked(stem, blocklist):
                    continue
                try:
                    st = child.stat(follow_symlinks=False)
                except OSError:
                    continue
                out.append((Path(child.path), stem, "transcript", st.st_size, int(st.st_mtime)))
            # A symlink is neither `is_dir` nor `is_file` under
            # `follow_symlinks=False` when it points at a dir/file target —
            # both checks above evaluate the LINK itself, so it falls
            # through here, unyielded, un-walked.

    return out


def _walk_session_dir(
    uuid_dir: Path,
    session_uuid: str,
    watchdog: "_Watchdog",
    out: List[_UuidArtifactTuple],
) -> None:
    """Depth-1 entries of `<uuid>/`: files are never candidates (mtime
    invariance); dirs are classified by name and walked."""
    try:
        entries = list(os.scandir(uuid_dir))
    except OSError:
        return
    for entry in entries:
        if entry.is_file(follow_symlinks=False):
            continue  # depth-1 file: never a candidate
        if not entry.is_dir(follow_symlinks=False):
            continue  # depth-1 symlink: never a candidate
        artifact_class = entry.name if entry.name in ("subagents", "tool-results", "workflows") else "other"
        _walk_subtree(Path(entry.path), session_uuid, artifact_class, watchdog, out)


def _walk_subtree(
    path: Path,
    session_uuid: str,
    artifact_class: str,
    watchdog: "_Watchdog",
    out: List[_UuidArtifactTuple],
) -> None:
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for entry in entries:
        if not watchdog.check():
            return
        if entry.is_dir(follow_symlinks=False):
            _walk_subtree(Path(entry.path), session_uuid, artifact_class, watchdog, out)
        elif entry.is_file(follow_symlinks=False):
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            out.append((Path(entry.path), session_uuid, artifact_class, st.st_size, int(st.st_mtime)))


def _sweep_subtier_age(
    tuples: List[_UuidArtifactTuple],
    *,
    now: int,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    emit_fn: Optional[EmitFn],
    watchdog: "_Watchdog",
) -> Tuple[int, int]:
    """Answers: which sub-artifact class ages out, and when.

    Evicts every tuple whose `artifact_class` has a window in
    `_SUBTIER_AGE_WINDOWS` and whose age exceeds it, oldest-first
    (unbounded by a byte budget — only the watchdog can stop it early).
    `tool-results` (and every class absent from the table) is never a
    candidate here.

    In-process `_delete_file` per candidate — zero spawns, mirroring the
    existing jsonl-transcript arm of `sweep_harness`.
    """
    candidates = [
        t for t in tuples
        if _SUBTIER_AGE_WINDOWS.get(t[2]) is not None
        and (now - t[4]) > _SUBTIER_AGE_WINDOWS[t[2]]
        and not _held(t[0])
    ]
    candidates.sort(key=lambda t: (t[4], str(t[0])))  # oldest first, tie-break by path

    total_bytes = 0
    total_items = 0
    journal = _journal() if apply else None

    for path, _uuid, artifact_class, size, mtime in candidates:
        if not watchdog.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on subtier age sweep "
                f"after {total_items} candidates evicted; will finish next run",
                quiet=quiet,
            )
            break

        age_sec = now - mtime
        threshold_sec = _SUBTIER_AGE_WINDOWS[artifact_class]
        evidence = f"subtier {artifact_class} mtime {age_sec}s > threshold {threshold_sec}s"

        if apply:
            if not _delete_file(path, journal=journal, size=size):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {path}", quiet=quiet)
                if json_mode:
                    emit_jsonl("harness", str(path), path.name, size, mtime,
                               "prune-failed", evidence + "; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += size
        total_items += 1

        if json_mode:
            emit_jsonl("harness", str(path), path.name, size, mtime, "auto-prune", evidence, emit_fn=emit_fn)

    _finish(journal)
    if not json_mode and not quiet and total_items > 0:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(f"[cruft-sweep] subtier ({mode_label}): {total_items} items reclaimed", quiet=False)

    return total_bytes, total_items


_TRANSCRIPT_RETENTION_CLASSES = frozenset({"transcript", "subagents"})
_TRANSCRIPT_MAX_BYTES_DEFAULT = 250 * 1024**2
_TRANSCRIPT_MAX_AGE_SECS_DEFAULT = _CENSUS_DEFAULT_MAX_AGE_HOURS * 3600


def box_live_session_ids() -> Optional[frozenset]:
    """Box-wide live session set, or None when liveness could not be established.

    `live_session_ids(cwd)` is scoped to one repo's session hub
    dir, so this unions the current repo, every distinct cwd in the harness
    registry, and each registry session whose process is still the same
    process. Any failure returns None: the caller keeps every file.
    """
    try:
        from coordinator_core.session import core as _core
        from coordinator_core.session import harness_registry
        from coordinator_core.session.liveness import live_session_ids

        live = set(live_session_ids())
        registry = harness_registry.snapshot()
        cwds = {rec.cwd for rec in registry.values() if rec.cwd}
        for cwd in cwds:
            live |= live_session_ids(cwd)
        for sid, rec in registry.items():
            if _core.stable_pid_alive(str(rec.pid), "", str(int(rec.start_epoch))):
                live.add(sid)
        return frozenset(live)
    except Exception:
        return None


def _transcript_retention_candidates(
    tuples: List[_UuidArtifactTuple],
    *,
    live_ids: frozenset,
    max_bytes: int,
    max_age_secs: int,
    now: int,
) -> List[_UuidArtifactTuple]:
    """Transcript and subagent-transcript files over the size or age bound whose
    session is not live. A subagent file follows its parent uuid."""
    return [
        t for t in tuples
        if t[2] in _TRANSCRIPT_RETENTION_CLASSES
        and t[1] not in live_ids
        and (t[3] > max_bytes or (now - t[4]) > max_age_secs)
    ]


def _sweep_transcript_retention(
    candidates: List[_UuidArtifactTuple],
    *,
    now: int,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    emit_fn: Optional[EmitFn],
    watchdog: "_Watchdog",
    max_bytes: int,
    max_age_secs: int,
) -> Tuple[int, int]:
    """Delete the candidates from `_transcript_retention_candidates`. The
    predecessor blocklist is deliberately not consulted: only liveness exempts."""
    total_bytes = 0
    total_items = 0
    candidates = [t for t in candidates if not _held(t[0])]
    journal = _journal() if apply else None
    for path, _uuid, artifact_class, size, mtime in sorted(candidates, key=lambda t: (t[4], str(t[0]))):
        if not watchdog.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on transcript retention "
                f"after {total_items} files; will finish next run",
                quiet=quiet,
            )
            break
        age_sec = now - mtime
        evidence = (
            f"transcript retention {artifact_class} size {size} / age {age_sec}s "
            f"vs max {max_bytes} bytes / {max_age_secs}s, session not live"
        )
        if apply and not _delete_file(path, journal=journal, size=size):
            _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {path}", quiet=quiet)
            if json_mode:
                emit_jsonl("harness", str(path), path.name, size, mtime,
                           "prune-failed", evidence + "; delete did not confirm removal",
                           emit_fn=emit_fn)
            continue
        total_bytes += size
        total_items += 1
        if json_mode:
            emit_jsonl("harness", str(path), path.name, size, mtime, "auto-prune", evidence, emit_fn=emit_fn)
    _finish(journal)
    if not json_mode and not quiet and total_items > 0:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(f"[cruft-sweep] transcript retention ({mode_label}): {total_items} files reclaimed", quiet=False)
    return total_bytes, total_items


def _sweep_projects_size_cap(
    tuples: List[_UuidArtifactTuple],
    *,
    projects_root: Path,
    size_cap_bytes: int,
    size_cap_mtime_floor_secs: int,
    now: int,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    emit_fn: Optional[EmitFn],
    watchdog: "_Watchdog",
) -> Tuple[int, int]:
    """Answers: which oldest eligible files take the tree under budget.

    `tuples` must already have the whole-dir pass's and the sub-tier
    pass's own CANDIDATE sets excluded (virtually — not only what apply
    actually deleted), so dry-run and apply compute the identical eviction
    set on the identical fixture (Design § Size-cap pass; T6/T6b).
    `memory/` and blocklisted sessions are never in `tuples` at all (the
    walk's own gate), so they can never be evicted and are never counted
    in the total either.

    The mtime floor is absolute: no amount of size pressure lowers it. When
    the eligible list is exhausted with the total still over cap because
    every remaining candidate is younger than the floor, this emits one
    skip record per floor-protected candidate plus exactly one
    `size-cap-residue` record carrying the unreachable overage in
    `size_bytes` (Design § Cap semantics). A watchdog bail emits its own
    banner instead, with no residue row — the remaining overage is then
    unmeasured, not protected.
    """
    total = sum(t[3] for t in tuples)
    if total <= size_cap_bytes:
        return 0, 0

    ordered = sorted(tuples, key=lambda t: (t[4], str(t[0])))  # oldest first, tie-break by path

    total_bytes = 0
    total_items = 0
    floor_skipped: List[_UuidArtifactTuple] = []
    bailed = False
    journal = _journal() if apply else None

    for path, _uuid, _artifact_class, size, mtime in ordered:
        if total <= size_cap_bytes:
            break
        if not watchdog.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on size-cap sweep "
                f"after {total_items} candidates evicted; will finish next run",
                quiet=quiet,
            )
            bailed = True
            break

        age_sec = now - mtime
        if age_sec <= size_cap_mtime_floor_secs:
            floor_skipped.append((path, _uuid, _artifact_class, size, mtime))
            continue
        if _held(path):
            continue

        evidence = f"size-cap oldest-first mtime {age_sec}s, total {total} > cap {size_cap_bytes}"

        if apply:
            if not _delete_file(path, journal=journal, size=size):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {path}", quiet=quiet)
                if json_mode:
                    emit_jsonl("harness", str(path), path.name, size, mtime,
                               "prune-failed", evidence + "; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total -= size
        total_bytes += size
        total_items += 1

        if json_mode:
            emit_jsonl("harness", str(path), path.name, size, mtime, "auto-prune", evidence, emit_fn=emit_fn)

    _finish(journal)
    if not bailed and total > size_cap_bytes and floor_skipped:
        if json_mode:
            for path, _uuid, _artifact_class, size, mtime in floor_skipped:
                emit_jsonl("harness", str(path), path.name, size, mtime,
                           "skip", "size-cap mtime floor", emit_fn=emit_fn)
            residue_bytes = total - size_cap_bytes
            emit_jsonl("harness", str(projects_root), "size-cap-residue", residue_bytes, now,
                       "skip", "size-cap residue protected-by-floor", emit_fn=emit_fn)
        else:
            residue_bytes = total - size_cap_bytes
        if not quiet:
            _banner(f"[cruft-sweep] size-cap residue: {residue_bytes} bytes protected by mtime floor", quiet=False)
    elif not bailed and total_items > 0 and not quiet:
        _banner(f"[cruft-sweep] size-cap: {total_items} items reclaimed, tree now at/under cap", quiet=False)

    return total_bytes, total_items


# ---------------------------------------------------------------------------
# Phase A: harness retention sweep
# ---------------------------------------------------------------------------


@_kept_phase
def sweep_harness(
    projects_root: Path,
    file_history_root: Path,
    days: int,
    blocklist: Iterable[str],
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    watchdog_ceiling_secs: Optional[float] = None,
    emit_fn: Optional[EmitFn] = None,
    size_cap_bytes: int = _PROJECTS_SIZE_CAP_BYTES_DEFAULT,
    size_cap_mtime_floor_secs: int = _SIZE_CAP_MTIME_FLOOR_SECS_DEFAULT,
    transcript_live_ids: Optional[frozenset] = None,
    transcript_max_bytes: int = _TRANSCRIPT_MAX_BYTES_DEFAULT,
    transcript_max_age_secs: int = _TRANSCRIPT_MAX_AGE_SECS_DEFAULT,
) -> Tuple[int, int]:
    """Sweep projects/<repo>/<uuid>/ dirs, projects/<repo>/<uuid>.jsonl files,
    and file-history/<uuid>/ dirs older than `days`, skipping any UUID present
    in `blocklist`. Also runs the sub-tier age pass (`_SUBTIER_AGE_WINDOWS`)
    and the `projects_root` size-cap pass (`_sweep_projects_size_cap`) after
    the uuid/jsonl pass and before the file-history pass (BCHST-C3; Design §
    Sub-tier age pass / Size-cap pass). Returns (total_bytes, total_items)."""
    blocklist = set(blocklist)
    now = int(time.time())
    threshold_sec = days * 86400

    pruned_dirs = 0
    pruned_jsonl = 0
    pruned_fh_dirs = 0
    total_bytes = 0
    skipped_blocked = 0

    # One walk, taken up front against the pre-mutation tree, feeding both
    # new passes below — neither re-walks projects_root. Its own watchdog is
    # separate from `wd`/`wd2` (the existing uuid/jsonl and fh passes), and
    # from `wd_subtier_cap` (shared by the two new passes, per Design §
    # Watchdog: "The two new passes share one new _Watchdog(...), the same
    # shape as wd2").
    all_tuples = _walk_uuid_artifacts(projects_root, (), _Watchdog(watchdog_ceiling_secs))
    subtier_tuples = [t for t in all_tuples if not _is_blocked(t[1], blocklist)]

    # Transcript retention runs only when the caller supplied a live set
    # (transcript_live_ids is not None); an unresolved live set keeps everything.
    retention_bytes = 0
    retention_items = 0
    if transcript_live_ids is not None:
        retention_candidates = _transcript_retention_candidates(
            all_tuples, live_ids=transcript_live_ids,
            max_bytes=transcript_max_bytes, max_age_secs=transcript_max_age_secs, now=now,
        )
        retention_bytes, retention_items = _sweep_transcript_retention(
            retention_candidates,
            now=now, apply=apply, json_mode=json_mode, quiet=quiet, emit_fn=emit_fn,
            watchdog=_Watchdog(watchdog_ceiling_secs),
            max_bytes=transcript_max_bytes, max_age_secs=transcript_max_age_secs,
        )
        retention_paths = {t[0] for t in retention_candidates}
        subtier_tuples = [t for t in subtier_tuples if t[0] not in retention_paths]

    # jsonl transcripts that are themselves aging-pass candidates (tracked
    # here, at the point the existing jsonl loop below decides candidacy),
    # so the size-cap pass can exclude their "transcript"-class tuple from
    # its total the same way in dry-run and apply — virtually, not only
    # what apply actually deleted (Design § Size-cap pass).
    jsonl_candidate_uuids: set = set()

    wd = _Watchdog(watchdog_ceiling_secs)
    wd_uuid_bail = False
    wd_uuid_cnt = 0
    journal = _journal() if apply else None

    # uuid_dir deletion is deferred into one batched call across every
    # repo_dir (after the whole projects_root walk below), not per-item and
    # not even per-repo_dir. uuid dirs are always direct, non-nested
    # children of repo_dir (never nested in each other, even across repos),
    # so deferring the delete cannot change which candidates the watchdog
    # or the blocklist gate would otherwise have seen.
    uuid_candidates: List[Tuple[Path, str, int, int, int]] = []  # dir, name, mtime, age_sec, size_bytes
    if projects_root.is_dir():
        for repo_dir in sorted(p for p in projects_root.iterdir() if p.is_dir()):
            if wd_uuid_bail:
                continue

            for uuid_dir in sorted(p for p in repo_dir.iterdir() if p.is_dir()):
                if not wd.check():
                    _banner(
                        f"[cruft-sweep] wall-clock ceiling bail on harness uuid sweep "
                        f"after {wd_uuid_cnt} candidates examined; current repo jsonl "
                        f"and subsequent repos skipped — will finish next run",
                        quiet=quiet,
                    )
                    wd_uuid_bail = True
                    break
                wd_uuid_cnt += 1

                dir_name = uuid_dir.name
                if not _UUID_RE.match(dir_name):
                    continue

                mtime = _get_mtime(uuid_dir)
                age_sec = now - mtime
                if age_sec <= threshold_sec:
                    continue

                if _is_blocked(dir_name, blocklist):
                    skipped_blocked += 1
                    if json_mode:
                        size_bytes = _dir_size_bytes(uuid_dir)
                        emit_jsonl("harness", str(uuid_dir), dir_name, size_bytes, mtime,
                                   "skip", "predecessor uuid in active handoff", emit_fn=emit_fn)
                    continue

                if _held(uuid_dir):
                    continue

                # size_bytes captured now, before any delete.
                uuid_candidates.append((uuid_dir, dir_name, mtime, age_sec, _dir_size_bytes(uuid_dir)))

            if not wd_uuid_bail:
                for jsonl_file in sorted(repo_dir.glob("*.jsonl")):
                    file_name = jsonl_file.stem
                    if not _UUID_RE.match(file_name):
                        continue

                    mtime = _get_mtime(jsonl_file)
                    age_sec = now - mtime
                    if age_sec <= threshold_sec:
                        continue

                    if _is_blocked(file_name, blocklist):
                        skipped_blocked += 1
                        if json_mode:
                            fsize = _file_size(jsonl_file)
                            emit_jsonl("harness", str(jsonl_file), f"{file_name}.jsonl", fsize, mtime,
                                       "skip", "predecessor uuid in active handoff", emit_fn=emit_fn)
                        continue

                    if _held(jsonl_file):
                        continue

                    # Candidate regardless of apply/delete outcome, so the
                    # size-cap pass can virtually exclude this uuid's
                    # "transcript" tuple from its total the same way in
                    # dry-run and apply (Design § Size-cap pass).
                    jsonl_candidate_uuids.add(file_name)

                    fsize = _file_size(jsonl_file)

                    if apply:
                        if not _delete_file(jsonl_file, journal=journal, size=fsize):
                            _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {jsonl_file}", quiet=quiet)
                            if json_mode:
                                emit_jsonl("harness", str(jsonl_file), f"{file_name}.jsonl", fsize, mtime,
                                           "prune-failed", f"transcript mtime {age_sec}s > threshold {threshold_sec}s; delete did not confirm removal",
                                           emit_fn=emit_fn)
                            continue

                    total_bytes += fsize
                    pruned_jsonl += 1

                    if json_mode:
                        emit_jsonl("harness", str(jsonl_file), f"{file_name}.jsonl", fsize, mtime,
                                   "auto-prune", f"transcript mtime {age_sec}s > threshold {threshold_sec}s",
                                   emit_fn=emit_fn)

    uuid_delete_results = (
        _delete_paths_batch(
            [c[0] for c in uuid_candidates], watchdog=wd,
            journal=journal, sizes={str(c[0]): c[4] for c in uuid_candidates},
        ) if apply else {}
    )

    # BEHAVIOUR CHANGE (2026-07-22): only count/log as pruned once
    # the delete is confirmed — a failed rm no longer inflates the
    # reported reclaimed bytes/items.
    for uuid_dir, dir_name, mtime, age_sec, size_bytes in uuid_candidates:
        if apply:
            if not uuid_delete_results.get(str(uuid_dir), False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {uuid_dir}", quiet=quiet)
                if json_mode:
                    emit_jsonl("harness", str(uuid_dir), dir_name, size_bytes, mtime,
                               "prune-failed", f"projects dir mtime {age_sec}s > threshold {threshold_sec}s; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += size_bytes
        pruned_dirs += 1

        if json_mode:
            emit_jsonl("harness", str(uuid_dir), dir_name, size_bytes, mtime,
                       "auto-prune", f"projects dir mtime {age_sec}s > threshold {threshold_sec}s",
                       emit_fn=emit_fn)

    # ------------------------------------------------------------------
    # BCHST-C3 — sub-tier age pass + size-cap pass. Runs after the
    # existing uuid/jsonl pass and before the fh-dir pass (Design §
    # Sub-tier age pass / Size-cap pass), against the one walk taken at
    # the top of this function.
    # ------------------------------------------------------------------
    whole_dir_candidate_uuids = {name for (_d, name, _m, _a, _s) in uuid_candidates}

    wd_subtier_cap = _Watchdog(watchdog_ceiling_secs)
    # Attribution note: a trip of `wd_subtier_cap` during the sub-tier-age
    # pass silently caps how much budget the size-cap pass below gets, since
    # both passes share this one instance — a "size-cap pass never runs" bug
    # report should look at the sub-tier-age pass's own runtime first.

    subtier_bytes, subtier_items = _sweep_subtier_age(
        subtier_tuples,
        now=now, apply=apply, json_mode=json_mode, quiet=quiet,
        emit_fn=emit_fn, watchdog=wd_subtier_cap,
    )
    total_bytes += subtier_bytes

    # Exclude, virtually (candidate sets, not only what apply actually
    # deleted — Design § Size-cap pass), everything the whole-dir pass and
    # the sub-tier pass would already have reaped, so dry-run and apply
    # compute the identical size-cap eviction set (T6/T6b):
    #   - a non-transcript tuple whose uuid is a whole-dir candidate: the
    #     entire <uuid>/ subtree is going away regardless of this pass.
    #   - a transcript tuple whose uuid's <uuid>.jsonl is itself a jsonl
    #     candidate: that sibling file is going away regardless.
    #   - any tuple the sub-tier age pass's own window already claims.
    cap_eligible_tuples = [
        t for t in subtier_tuples
        if not (t[2] != "transcript" and t[1] in whole_dir_candidate_uuids)
        and not (t[2] == "transcript" and t[1] in jsonl_candidate_uuids)
        and not (
            _SUBTIER_AGE_WINDOWS.get(t[2]) is not None
            and (now - t[4]) > _SUBTIER_AGE_WINDOWS[t[2]]
        )
    ]

    cap_bytes_reclaimed, cap_items = _sweep_projects_size_cap(
        cap_eligible_tuples,
        projects_root=projects_root,
        size_cap_bytes=size_cap_bytes,
        size_cap_mtime_floor_secs=size_cap_mtime_floor_secs,
        now=now, apply=apply, json_mode=json_mode, quiet=quiet,
        emit_fn=emit_fn, watchdog=wd_subtier_cap,
    )
    total_bytes += cap_bytes_reclaimed

    # fh_dir deletion likewise deferred into one batched call below --
    # fh_dirs are direct, non-nested children of file_history_root.
    wd2 = _Watchdog(watchdog_ceiling_secs)
    wd_fh_cnt = 0
    fh_candidates: List[Tuple[Path, str, int, int, int]] = []  # dir, name, mtime, age_sec, size_bytes
    if file_history_root.is_dir():
        for fh_dir in sorted(p for p in file_history_root.iterdir() if p.is_dir()):
            if not wd2.check():
                _banner(
                    f"[cruft-sweep] wall-clock ceiling bail on harness fh-dir sweep "
                    f"after {wd_fh_cnt} candidates examined; will finish next run",
                    quiet=quiet,
                )
                break
            wd_fh_cnt += 1

            dir_name = fh_dir.name
            if not _UUID_RE.match(dir_name):
                continue

            mtime = _get_mtime(fh_dir)
            age_sec = now - mtime
            if age_sec <= threshold_sec:
                continue

            if _is_blocked(dir_name, blocklist):
                skipped_blocked += 1
                if json_mode:
                    size_bytes = _dir_size_bytes(fh_dir)
                    emit_jsonl("harness", str(fh_dir), dir_name, size_bytes, mtime,
                               "skip", "predecessor uuid in active handoff", emit_fn=emit_fn)
                continue

            if _held(fh_dir):
                continue

            fh_candidates.append((fh_dir, dir_name, mtime, age_sec, _dir_size_bytes(fh_dir)))

    fh_delete_results = (
        _delete_paths_batch(
            [c[0] for c in fh_candidates], watchdog=wd2,
            journal=journal, sizes={str(c[0]): c[4] for c in fh_candidates},
        ) if apply else {}
    )
    _finish(journal)

    for fh_dir, dir_name, mtime, age_sec, size_bytes in fh_candidates:
        if apply:
            if not fh_delete_results.get(str(fh_dir), False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {fh_dir}", quiet=quiet)
                if json_mode:
                    emit_jsonl("harness", str(fh_dir), dir_name, size_bytes, mtime,
                               "prune-failed", f"file-history dir mtime {age_sec}s > threshold {threshold_sec}s; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += size_bytes
        pruned_fh_dirs += 1

        if json_mode:
            emit_jsonl("harness", str(fh_dir), dir_name, size_bytes, mtime,
                       "auto-prune", f"file-history dir mtime {age_sec}s > threshold {threshold_sec}s",
                       emit_fn=emit_fn)

    # The pre-existing banner below is computed from the pre-existing
    # (dirs + jsonl + fh-dirs) breakdown ONLY, and stays byte-identical
    # whenever the two new passes act on nothing (Design § Emission): the
    # new passes emit their own summary banner lines instead of editing
    # this one. `total_items` (the function's return value) is the grand
    # total across all five passes.
    harness_items = pruned_dirs + pruned_jsonl + pruned_fh_dirs
    total_bytes += retention_bytes
    total_items = harness_items + subtier_items + cap_items + retention_items
    total_mb = total_bytes // 1048576

    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        skip_suffix = f", {skipped_blocked} skipped (active handoff)" if skipped_blocked else ""
        _banner(
            f"[cruft-sweep] harness ({mode_label}, >{days}d): {harness_items} items "
            f"({pruned_dirs} dirs + {pruned_jsonl} jsonl + {pruned_fh_dirs} fh-dirs), "
            f"~{total_mb} MB reclaimable{skip_suffix}",
            quiet=False,
        )

    if apply and total_items > 0:
        _append_log_row(log_path, "harness", total_bytes, total_items)

    return total_bytes, total_items


# ---------------------------------------------------------------------------
# Phase B: in-repo scratch sweep
# ---------------------------------------------------------------------------


def _resolve_repo_root(repo_root: Optional[Path]) -> Path:
    if repo_root is not None:
        return repo_root
    top = show_toplevel()
    if top:
        return Path(top)
    print(
        "WARNING: _resolve_repo_root: git rev-parse --show-toplevel failed, "
        "falling back to cwd",
        file=sys.stderr,
    )
    return Path.cwd()


def _scratch_run_git(args: List[str], cwd: Optional[str]) -> Tuple[int, str]:
    """`scratch_clone_failures` git runner: `(args, cwd) -> (rc, stdout)`, args exclude `git`.

    Timeouts and spawn failures raise; the predicate reads them as UNREADABLE.
    """
    r = run_git(args, cwd=cwd)
    if r.timed_out:
        raise subprocess.TimeoutExpired(["git", *args], LOCAL_PLUMBING_BUDGET_SECS)
    if r.returncode == 127:
        raise OSError("git did not run")
    return r.returncode, r.stdout


def _is_scratch_clone_root(path: Path, scratch_root: Path) -> bool:
    """True for a direct child of `scratch_root` holding a `.git` DIRECTORY (a linked
    worktree's `.git` file and a deeper clone do not qualify). One stat, no spawn."""
    return path.parent == scratch_root and (path / ".git").is_dir()


WARP_PROMPTS_RETENTION_DAYS = 7
#: Per-run subdirs that are ephemera once the run is terminal; everything else in a run dir is disk-truth.
WARP_EPHEMERA_SUBDIRS = ("prompts", "withheld-blobs")


def _tracked_warp_subdirs(repo_root: Path) -> Optional[set]:
    """`(run, subdir)` pairs under `state/warp` holding a tracked file, read from the index in
    process (no git spawn). Empty outside a git work tree; None when the index is unreadable."""
    from coordinator_core.git.git_state import IndexParseError, read_index_paths

    if git_dir(str(repo_root)) is None:
        return set()
    warp_rel = os.path.relpath(home_dir(str(repo_root), "warp"), str(repo_root)).replace(os.sep, "/")
    prefix = warp_rel + "/"
    try:
        tracked = read_index_paths(repo_root)
    except (IndexParseError, OSError):
        return None
    pairs: set = set()
    for entry in tracked:
        if entry.startswith(prefix):
            parts = entry[len(prefix):].split("/", 2)
            if len(parts) == 3:
                pairs.add((parts[0], parts[1]))
    return pairs


def _clearable_warp_runs(repo_root: Path, names: set, *, quiet: bool) -> Optional[set]:
    """The subset of `names` that may lose held-back folders, one bulk call; prints the number held.
    None when the check fails (callers delete nothing)."""
    try:
        from coordinator_core.ops.dispatch_emit.run_clearable import clearable_runs

        clear = {n for n, v in clearable_runs(repo_root, names).items() if v.clearable}
    except Exception as exc:  # noqa: BLE001 -- an unanswered check authorises no delete
        _banner(f"[cruft-sweep] warp sweep skipped: clearable-run check failed: {exc!r}", quiet=quiet)
        return None
    if len(clear) < len(names):
        _banner(
            f"[cruft-sweep] warp sweep: {len(names) - len(clear)} run(s) held (not ended or holding unlanded work)",
            quiet=quiet,
        )
    return clear


@_kept_phase
def sweep_warp_prompts(
    repo_root: Path,
    *,
    now: float,
    dry_run: bool,
    quiet: bool,
    watchdog_ceiling_secs: Optional[float] = None,
) -> Tuple[int, int]:
    """Delete a terminal run's `state/warp/<run>/{prompts,withheld-blobs}/` once its outcome
    file is older than WARP_PROMPTS_RETENTION_DAYS; the manifest, ledger and every other run
    file stay. A run with no outcome file is open and skipped, a run distill has not read is
    skipped (an unreadable distillation log skips all), and a subdir holding any tracked file is
    skipped (a sweep deletes only untracked or ignored paths). Only runs
    `run_clearable.clearable_runs` reports clearable are touched; a failed check deletes nothing.
    Returns (bytes, items); dry_run counts without deleting."""
    from coordinator_core.distill.warp_consumed import distill_read_runs
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE

    warp_root = Path(home_dir(str(repo_root), "warp"))
    window = WARP_PROMPTS_RETENTION_DAYS * 86400
    wd = _Watchdog(watchdog_ceiling_secs)
    if bad := unsafe_path(repo_root, warp_root):
        _banner(f"[cruft-sweep] warp sweep skipped: {bad} is a link or outside the repo", quiet=quiet)
        return 0, 0
    total_bytes = 0
    total_items = 0
    due: List[Tuple[Path, int]] = []
    try:
        with os.scandir(warp_root) as it:
            runs = sorted(e.path for e in it if e.is_dir(follow_symlinks=False) and not _is_link_entry(e))
    except OSError:
        return 0, 0
    read = distill_read_runs(repo_root)
    if read is None:
        _banner("[cruft-sweep] warp ephemera sweep skipped: distillation log unreadable", quiet=quiet)
        return 0, 0
    for run in runs:
        if os.path.basename(run) not in read:
            continue
        if not wd.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on warp prompts sweep "
                f"after {total_items} runs; will finish next run",
                quiet=quiet,
            )
            break
        try:
            outcome_mtime = os.stat(os.path.join(run, RUN_OUTCOME_FILE)).st_mtime
        except OSError:
            continue
        if now - outcome_mtime <= window:
            continue
        for sub in WARP_EPHEMERA_SUBDIRS:
            ephemera = Path(run) / sub
            if ephemera.is_dir() and not ephemera.is_symlink():
                due.append((ephemera, _dir_size_bytes(ephemera)))
    if due:
        tracked = _tracked_warp_subdirs(repo_root)
        if tracked is None:
            _banner("[cruft-sweep] warp ephemera sweep skipped: tracked-path index unreadable", quiet=quiet)
            return 0, 0
        due = [(p, s) for p, s in due if (p.parent.name, p.name) not in tracked]
    if due:
        clear = _clearable_warp_runs(repo_root, {p.parent.name for p, _ in due}, quiet=quiet)
        if clear is None:
            return 0, 0
        due = [(p, s) for p, s in due if p.parent.name in clear]
    due = [(p, s) for p, s in due if not _held(p)]
    if dry_run:
        return sum(s for _, s in due), len(due)
    if not due:
        return 0, 0
    journal = _journal(repo_root, [warp_root])
    results = _delete_paths_batch(
        [p for p, _ in due], watchdog=wd, root=repo_root, journal=journal, sizes={str(p): s for p, s in due}
    )
    _finish(journal)
    for prompts, size in due:
        if not results.get(str(prompts), False):
            _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {prompts}", quiet=quiet)
            continue
        total_bytes += size
        total_items += 1
    return total_bytes, total_items


# Homes whose text may name a run id; a run named in any of them is evidence and is kept.
def _warp_run_citation_homes(repo_root: Path) -> Tuple[Path, ...]:
    root = str(repo_root)
    return (Path(ledgers_dir(root)), repo_root / "docs", Path(home_dir(root, "handoffs")))
_WARP_RUN_CITATION_SUFFIXES = frozenset({".md", ".json", ".jsonl", ".yaml", ".yml", ".txt"})
_WARP_RUN_ID_RE = re.compile(r"(?:ask|warp)-[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*")


def _cited_warp_run_ids(repo_root: Path, candidates: frozenset, wd: "_Watchdog") -> Optional[set]:
    """Run ids from `candidates` named anywhere under the citation homes: one read
    pass, no spawn. None when the watchdog expired mid-scan (a partial scan must not
    authorise a delete). Cost grows with docs/ size; only the watchdog bounds it."""
    cited: set = set()
    for home in _warp_run_citation_homes(repo_root):
        for dirpath, _dirs, files in os.walk(home):
            if not wd.check():
                return None
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in _WARP_RUN_CITATION_SUFFIXES:
                    continue
                try:
                    with open(os.path.join(dirpath, fn), "r", encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                for token in _WARP_RUN_ID_RE.findall(text):
                    # A run id followed by "-word" in prose still names the run.
                    while True:
                        if token in candidates:
                            cited.add(token)
                            break
                        if "-" not in token:
                            break
                        token = token.rsplit("-", 1)[0]
            if len(cited) == len(candidates):
                return cited
    return cited


def _tracked_warp_run_names(repo_root: Path) -> Optional[set]:
    """Run-dir names holding any tracked file, read from the index in process (no git spawn).
    Empty outside a git work tree; None when the index is unreadable (callers delete nothing)."""
    from coordinator_core.git.git_state import IndexParseError, read_index_paths

    if git_dir(str(repo_root)) is None:
        return set()
    warp_rel = os.path.relpath(home_dir(str(repo_root), "warp"), str(repo_root)).replace(os.sep, "/")
    prefix = warp_rel + "/"
    try:
        tracked = read_index_paths(repo_root)
    except (IndexParseError, OSError):
        return None
    names: set = set()
    for entry in tracked:
        if entry.startswith(prefix):
            name, sep, _ = entry[len(prefix):].partition("/")
            if sep:
                names.add(name)
    return names


@_kept_phase
def sweep_warp_runs(
    repo_root: Path,
    *,
    now: float,
    dry_run: bool,
    quiet: bool,
    watchdog_ceiling_secs: Optional[float] = None,
) -> Tuple[int, int]:
    """Delete `state/warp/<run>/` dirs whose outcome file is older than
    WARP_PROMPTS_RETENTION_DAYS, that distill has read, that hold no tracked file, and whose
    id no ledger, doc or handoff names; `PERMANENT_RUN_FILES` stay, with the dir holding them.
    A run with no outcome file is open and skipped; an unreadable distillation log skips all.
    Only runs `run_clearable.clearable_runs` reports clearable are touched; a failed check
    deletes nothing. Returns (bytes, items), one item per run; dry_run counts without deleting."""
    from coordinator_core.distill.warp_consumed import distill_read_runs, removal_targets
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE

    warp_root = Path(home_dir(str(repo_root), "warp"))
    window = WARP_PROMPTS_RETENTION_DAYS * 86400
    wd = _Watchdog(watchdog_ceiling_secs)
    if bad := unsafe_path(repo_root, warp_root):
        _banner(f"[cruft-sweep] warp sweep skipped: {bad} is a link or outside the repo", quiet=quiet)
        return 0, 0
    try:
        with os.scandir(warp_root) as it:
            runs = sorted(e.path for e in it if e.is_dir(follow_symlinks=False) and not _is_link_entry(e))
    except OSError:
        return 0, 0
    due: dict = {}
    for run in runs:
        try:
            outcome_mtime = os.stat(os.path.join(run, RUN_OUTCOME_FILE)).st_mtime
        except OSError:
            continue
        if now - outcome_mtime > window:
            due[os.path.basename(run)] = Path(run)
    if not due:
        return 0, 0
    read = distill_read_runs(repo_root)
    if read is None:
        _banner("[cruft-sweep] warp runs sweep skipped: distillation log unreadable", quiet=quiet)
        return 0, 0
    due = {name: path for name, path in due.items() if name in read}
    if not due:
        return 0, 0
    tracked = _tracked_warp_run_names(repo_root)
    if tracked is None:
        _banner("[cruft-sweep] warp runs sweep skipped: git ls-files state/warp failed", quiet=quiet)
        return 0, 0
    cands = frozenset(n for n in due if n not in tracked)
    if not cands:
        return 0, 0
    cited = _cited_warp_run_ids(repo_root, cands, wd)
    if cited is None:
        _banner("[cruft-sweep] wall-clock ceiling bail on warp runs citation scan; will finish next run", quiet=quiet)
        return 0, 0
    doomed = set(cands - cited)
    if doomed:
        clear = _clearable_warp_runs(repo_root, doomed, quiet=quiet)
        if clear is None:
            return 0, 0
        doomed &= clear
    targets = []
    for name in sorted(doomed):
        paths = removal_targets(due[name])
        if paths and not _held(due[name]):
            size = sum(_dir_size_bytes(p) if p.is_dir() else _file_size(p) for p in paths)
            targets.append((due[name], paths, size))
    if dry_run:
        return sum(s for _, _, s in targets), len(targets)
    if not targets:
        return 0, 0
    journal = _journal(repo_root, [warp_root])
    results = _delete_paths_batch(
        [p for _, paths, _ in targets for p in paths], watchdog=wd, root=repo_root,
        journal=journal, sizes={str(paths[0]): size for _, paths, size in targets},
    )
    _finish(journal)
    total_bytes = total_items = 0
    for run_dir, paths, size in targets:
        if not all(results.get(str(p), False) for p in paths):
            _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {run_dir}", quiet=quiet)
            continue
        total_bytes += size
        total_items += 1
    return total_bytes, total_items


_EXPORT_TREE_KEEP_NAMES = frozenset({"unit4", "warp"})
_EXPORT_TREE_PID_RE = re.compile(r"(?:^|[-_.])(\d+)$")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def _export_tree_mtime(tree: Path) -> Optional[int]:
    """Newest mtime of `tree`, `tree/coordinator_core` and `tree/pyproject.toml` when the
    tree holds both markers (a full-repo export or clone); None otherwise. Three stats,
    no walk -- a directory's own mtime ignores nested edits, so the markers' mtimes join it."""
    try:
        top = os.stat(tree)
        core = os.stat(tree / "coordinator_core")
        proj = os.stat(tree / "pyproject.toml")
    except OSError:
        return None
    if not stat.S_ISDIR(core.st_mode) or not stat.S_ISREG(proj.st_mode):
        return None
    return int(max(top.st_mtime, core.st_mtime, proj.st_mtime))


def _export_tree_owner_alive(name: str) -> bool:
    """True when a pid is encoded at the end of `name` and may be alive (unknown counts as alive)."""
    from coordinator_core.testing import baseline_cache

    m = _EXPORT_TREE_PID_RE.search(name)
    return m is not None and baseline_cache._pid_alive(int(m.group(1))) is not False


def _stale_export_trees(
    scratch_root: Path, now: int, threshold_sec: int
) -> Tuple[List[Tuple[Path, int]], List[Tuple[Path, int, str]], set]:
    """Shape-keyed scan of the direct children of `scratch_root`.

    Returns (stale trees, stale baseline-cache entries, paths the scratch walk must not
    enter). A tree qualifies when it holds its own `coordinator_core/` and `pyproject.toml`,
    has no `.git` (clones keep their own recoverability proof), is past the age bound, and
    has no live owner (pid at the end of its name; for a cache entry, a live lease).
    `unit4` and `warp` are never touched; links are never followed.
    """
    from coordinator_core.testing import baseline_cache

    trees: List[Tuple[Path, int]] = []
    entries: List[Tuple[Path, int, str]] = []
    walk_skip: set = set()
    try:
        names = sorted(os.listdir(scratch_root))
    except OSError:
        return trees, entries, walk_skip
    bound = max(threshold_sec, _MTIME_FLOOR_SECS)
    is_junction = getattr(os.path, "isjunction", lambda _p: False)

    def _linked(path: Path) -> bool:
        return path.is_symlink() or is_junction(str(path))

    for name in names:
        if name in _EXPORT_TREE_KEEP_NAMES:
            continue
        child = scratch_root / name
        if _linked(child):
            continue
        if name == baseline_cache.CACHE_DIRNAME:
            for sha in sorted(baseline_cache._listdir(child)):
                entry = child / sha
                if not _SHA40_RE.fullmatch(sha) or _linked(entry):
                    continue
                walk_skip.add(str(entry))
                mtime = _export_tree_mtime(entry)
                if mtime is None:
                    continue
                mtime = max(mtime, baseline_cache._used_ns(child, sha) // 1_000_000_000)
                if now - mtime <= bound or baseline_cache._live_leases(child, sha):
                    continue
                entries.append((entry, mtime, sha))
            continue
        if (child / ".git").exists():
            continue
        mtime = _export_tree_mtime(child)
        if mtime is None or now - mtime <= bound or _export_tree_owner_alive(name):
            continue
        trees.append((child, mtime))
        walk_skip.add(str(child))
    return trees, entries, walk_skip


def _git_work_only_in(path: Path) -> str:
    """Why `path` must stay for a git repository inside it, or ''; too big to check stays."""
    from coordinator_core.ops.unique_git_work import TooBig, work_only_in

    stop = time.monotonic() + 1.0
    try:
        return work_only_in(str(path), lambda: time.monotonic() >= stop)
    except TooBig:
        return "too big to check"


@_kept_phase
def sweep_scratch(
    repo_root: Path,
    scratch_age_days: int,
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    watchdog_ceiling_secs: Optional[float] = None,
    emit_fn: Optional[EmitFn] = None,
) -> Tuple[int, int]:
    """Sweep name-anchored scratch dirs under repo_root. Returns (bytes, items)."""
    repo_root = _resolve_repo_root(repo_root)
    now = int(time.time())
    threshold_sec = scratch_age_days * 86400

    total_bytes = 0
    pruned_items = 0
    confirm_needed_count = 0

    # NOTE: uses os.walk(onerror=...), NOT a bare os.walk() -- a bare
    # os.walk() with no onerror= silently declines to descend into an
    # unreadable subtree (no exception, no signal), which is the identical
    # silent-skip idiom build_uuid_blocklist's iterdir() conversion and
    # time_transform.py's discover_files()/discover_persona_slug_leak_files()
    # both eliminated in this same session. A scratch dir sitting inside an
    # unreadable subtree here would otherwise be silently never discovered,
    # never pruned, and never reported as unscanned.
    # This walk
    # was the one unfixed sibling of the defect this commit exists to patch.
    all_dirs: List[Path] = []
    walk_errors: List[str] = []

    def _onerror(exc: OSError) -> None:
        walk_errors.append(f"{getattr(exc, 'filename', repo_root)}: {exc}")

    scratch_root = repo_root / "scratch"
    stale_trees, stale_cache_entries, walk_skip = _stale_export_trees(scratch_root, now, threshold_sec)

    for root, dirs, _files in os.walk(repo_root, onerror=_onerror):
        for d in dirs:
            all_dirs.append(Path(root) / d)
        if walk_skip:
            dirs[:] = [d for d in dirs if str(Path(root) / d) not in walk_skip]
    all_dirs.sort(key=lambda p: str(p))

    if walk_errors:
        # --- Tier 2 (behaviour change -- PM sign-off required) ---
        print(
            f"[cruft-sweep] WARNING: {len(walk_errors)} subtree(s) under {repo_root} "
            "could not be walked and were NOT scanned for scratch dirs (unreadable "
            "subtree -- pruning is incomplete this run): " + "; ".join(walk_errors),
            file=sys.stderr,
        )
        # --- end Tier 2 ---

    pruned_parents: List[str] = []
    scratch_candidates: List[Tuple[Path, str, int, int, int, int]] = []  # dir, name, mtime, age_sec, size_bytes, effective_threshold
    wd = _Watchdog(watchdog_ceiling_secs)
    wd_cnt = 0

    # One batched `git ls-files` pass over every auto-prune-named candidate,
    # instead of one `git ls-files --error-unmatch` spawn per directory once
    # the loop below reaches its tracked-by-git gate. Over-inclusive by
    # design (a dir later skipped by an earlier gate, or dropped by the
    # watchdog, still has an entry here) — that costs nothing beyond a dict
    # lookup, and keeps this a single query shape independent of loop state.
    untracked_by_dir = _batch_is_untracked_dirs(
        repo_root,
        [d for d in all_dirs if _is_auto_prune_name(d.name) or _is_scratch_clone_root(d, scratch_root)],
    )
    clone_candidates: set = set()
    export_candidates: set = set()
    cache_entry_shas: dict = {}

    for tree, tree_mtime in stale_trees:
        scratch_candidates.append((tree, tree.name, tree_mtime, now - tree_mtime, 0, max(threshold_sec, _MTIME_FLOOR_SECS)))
        pruned_parents.append(str(tree))
        export_candidates.add(str(tree))
    for entry, entry_mtime, sha in stale_cache_entries:
        scratch_candidates.append((entry, entry.name, entry_mtime, now - entry_mtime, 0, max(threshold_sec, _MTIME_FLOOR_SECS)))
        pruned_parents.append(str(entry))
        export_candidates.add(str(entry))
        cache_entry_shas[str(entry)] = sha

    for dir_path in all_dirs:
        if not wd.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on scratch sweep after "
                f"{wd_cnt} candidates examined; will finish next run",
                quiet=quiet,
            )
            break
        wd_cnt += 1

        dir_str = str(dir_path)
        if _is_pruned_child(dir_str, pruned_parents):
            continue

        dir_name = dir_path.name

        if _has_git_boundary(dir_str):
            continue

        if _is_scratch_clone_root(dir_path, scratch_root):
            # No 24h mtime floor: scratch_clone_failures is the safety proof. A directory's
            # mtime ignores nested edits, so the age gate is a coarse hint, not a use signal.
            mtime = _get_mtime(dir_path)
            if mtime == 0:
                _banner(f"[cruft-sweep] mtime-resolution-failed skip: {dir_str}", quiet=quiet)
                continue
            age_sec = now - mtime
            if age_sec <= threshold_sec:
                if json_mode:
                    emit_jsonl("scratch", dir_str, dir_name, _dir_size_bytes(dir_path), mtime,
                               "skip", f"mtime {age_sec}s <= threshold {threshold_sec}s (age-threshold)",
                               emit_fn=emit_fn)
                pruned_parents.append(dir_str)
                continue
            if not untracked_by_dir.get(dir_str, True):
                if json_mode:
                    emit_jsonl("scratch", dir_str, dir_name, _dir_size_bytes(dir_path), mtime,
                               "skip", "tracked by git", emit_fn=emit_fn)
                pruned_parents.append(dir_str)
                continue
            failures = scratch_clone_failures(dir_str, _scratch_run_git)
            if failures is not None:
                pruned_parents.append(dir_str)
                if failures:
                    if json_mode:
                        emit_jsonl("scratch", dir_str, dir_name, _dir_size_bytes(dir_path), mtime,
                                   "skip", "scratch clone holds work that exists only here: " + "; ".join(failures),
                                   emit_fn=emit_fn)
                    continue
                scratch_candidates.append(
                    (dir_path, dir_name, mtime, age_sec, _dir_size_bytes(dir_path), threshold_sec)
                )
                clone_candidates.add(dir_str)
                continue
        if _has_negative_spec_component(dir_str):
            continue

        if _is_backup_name(dir_name):
            if _is_auto_prune_name(dir_name) or _is_confirm_needed_name(dir_name):
                mtime = _get_mtime(dir_path)
                size_bytes = _dir_size_bytes(dir_path)
                if json_mode:
                    emit_jsonl("scratch", dir_str, dir_name, size_bytes, mtime,
                               "skip", "legitimate-backup name class", emit_fn=emit_fn)
            continue

        if _is_confirm_needed_name(dir_name):
            mtime = _get_mtime(dir_path)
            size_bytes = _dir_size_bytes(dir_path)
            if json_mode:
                emit_jsonl("scratch", dir_str, dir_name, size_bytes, mtime,
                           "confirm-needed", "name in confirm-list — Layer 2 owns", emit_fn=emit_fn)
            confirm_needed_count += 1
            continue

        if _is_auto_prune_name(dir_name):
            mtime = _get_mtime(dir_path)

            if mtime == 0:
                _banner(f"[cruft-sweep] mtime-resolution-failed skip: {dir_str}", quiet=quiet)
                continue

            age_sec = now - mtime
            effective_threshold = max(threshold_sec, _MTIME_FLOOR_SECS)

            if age_sec <= effective_threshold:
                if json_mode:
                    size_bytes = _dir_size_bytes(dir_path)
                    if age_sec <= _MTIME_FLOOR_SECS:
                        emit_jsonl("scratch", dir_str, dir_name, size_bytes, mtime,
                                   "skip", f"mtime {age_sec}s <= 86400s (mtime-floor)", emit_fn=emit_fn)
                    else:
                        emit_jsonl("scratch", dir_str, dir_name, size_bytes, mtime,
                                   "skip", f"mtime {age_sec}s <= threshold {threshold_sec}s (age-threshold)",
                                   emit_fn=emit_fn)
                continue

            if not untracked_by_dir.get(dir_str, True):
                if json_mode:
                    size_bytes = _dir_size_bytes(dir_path)
                    emit_jsonl("scratch", dir_str, dir_name, size_bytes, mtime,
                               "skip", "tracked by git", emit_fn=emit_fn)
                continue

            size_bytes = _dir_size_bytes(dir_path)

            # Deletion deferred into one batched call below (see
            # `_delete_paths_batch` at the sibling harness/uuid/fh sweeps in
            # this file — W6/C6, 2026-08-19 amplification burn-down) instead
            # of one `rm -rf` spawn per candidate here. `pruned_parents` is
            # still appended at IDENTIFICATION time so the nested-child skip
            # above (`_is_pruned_child`) keeps working during this single
            # scan pass. BEHAVIOUR CHANGE from the sibling sites: unlike a
            # flat UUID/fh directory set, scratch dirs can nest, so a
            # deferred delete that later fails no longer un-skips its
            # already-skipped nested children within this run — an
            # accepted, narrow edge case (the failed parent is retried next
            # run and its children are re-discovered then).
            scratch_candidates.append((dir_path, dir_name, mtime, age_sec, size_bytes, effective_threshold))
            pruned_parents.append(dir_str)

    held = _codex_held(repo_root, [c[0] for c in scratch_candidates])
    if held:
        if json_mode:
            for c in scratch_candidates:
                if str(c[0]) in held:
                    emit_jsonl("scratch", str(c[0]), c[1], c[4], c[2], "skip", "kept: live codex worker or state/scratch-keep.yaml", emit_fn=emit_fn)
        scratch_candidates = [c for c in scratch_candidates if str(c[0]) not in held]

    going = []
    for c in scratch_candidates:
        # The clone read above sees only a direct child of scratch/ and lets a damaged one borrow this
        # repository's answer; a cache entry is the engine's own sealed export.
        reason = "" if str(c[0]) in cache_entry_shas else _git_work_only_in(c[0])
        if not reason:
            going.append(c)
        elif json_mode:
            emit_jsonl("scratch", str(c[0]), c[1], c[4], c[2], "skip", f"git work that exists only here: {reason}", emit_fn=emit_fn)
    scratch_candidates = [c for c in going if not _held(c[0])]

    scratch_delete_results: dict = {}
    if apply:
        from coordinator_core.testing import baseline_cache

        sizes = {str(c[0]): c[4] for c in scratch_candidates}
        journal = _journal(repo_root, [c[0] for c in scratch_candidates])
        scratch_delete_results = _delete_paths_batch(
            [c[0] for c in scratch_candidates if str(c[0]) not in cache_entry_shas],
            watchdog=wd, journal=journal, sizes=sizes,
        )
        # Sealed cache entries need unsealing and a lease re-check; baseline_cache owns that. Read off the
        # candidates, so an entry the keep check dropped stays.
        for entry in [c[0] for c in scratch_candidates if str(c[0]) in cache_entry_shas]:
            scratch_delete_results[str(entry)] = False
            bad = unsafe_path(scratch_root, entry)
            if bad:
                print(f"sweep_scratch: refused, {bad} is a link or outside {scratch_root}", file=sys.stderr)
                continue
            if wd.remaining() <= 0.0 or _held(entry):
                continue
            journal.before([(entry, sizes[str(entry)])])
            try:
                baseline_cache._evict_one(entry.parent, cache_entry_shas[str(entry)])
            except OSError as exc:
                print(f"sweep_scratch: eviction failed for {entry}: {exc}", file=sys.stderr)
            _after(journal, entry)
            scratch_delete_results[str(entry)] = not os.path.lexists(entry)
        _finish(journal)

    for cand_path, cand_name, cand_mtime, cand_age_sec, cand_size_bytes, cand_threshold in scratch_candidates:
        cand_str = str(cand_path)
        if cand_str in clone_candidates:
            why = "leftover scratch clone (clean, every commit pushed)"
        elif cand_str in export_candidates:
            why = "stale export tree (own coordinator_core + pyproject.toml, no live owner)"
        else:
            why = "name in auto-prune list"
        if apply:
            if not scratch_delete_results.get(cand_str, False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {cand_str}", quiet=quiet)
                if json_mode:
                    emit_jsonl("scratch", cand_str, cand_name, cand_size_bytes, cand_mtime,
                               "prune-failed",
                               f"{why}; mtime {cand_age_sec}s > effective_threshold {cand_threshold}s; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += cand_size_bytes
        pruned_items += 1

        if json_mode:
            emit_jsonl("scratch", cand_str, cand_name, cand_size_bytes, cand_mtime,
                       "auto-prune",
                       f"{why}; mtime {cand_age_sec}s > effective_threshold {cand_threshold}s",
                       emit_fn=emit_fn)

    total_mb = total_bytes // 1048576
    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(
            f"[cruft-sweep] scratch ({mode_label}, >{scratch_age_days}d): {pruned_items} items "
            f"auto-pruned, {confirm_needed_count} confirm-needed, ~{total_mb} MB reclaimable",
            quiet=False,
        )
        if confirm_needed_count > 0:
            _banner(
                f"[cruft-sweep] scratch: {confirm_needed_count} confirm-needed item(s) "
                f"require Layer 2 review (run with --class scratch --json to enumerate)",
                quiet=False,
            )

    if apply and pruned_items > 0:
        _append_log_row(log_path, "scratch", total_bytes, pruned_items)

    return total_bytes, pruned_items


_TEMP_INDEX_DIRNAME = "gw"
_TEMP_INDEX_SUFFIX = ".index"


def _temp_index_mark(index: Path, mtime: float) -> Optional[dict]:
    """Owner mark of a temp git index: its `<name>.owner.json` sidecar, else a pid at the end of
    its stem (stamped with the file's mtime for the pid-reuse check). None keeps the index."""
    from coordinator_core import owner_mark

    try:
        data = json.loads(index.with_name(index.name + owner_mark.MARK_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        m = _EXPORT_TREE_PID_RE.search(index.stem)
        if m is None:
            return None
        created = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        return {"owner_kind": owner_mark.OWNER_PID, "owner_id": m.group(1), "repo": None,
                "created": created, "ttl_hours": None}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _tracked_under(repo_root: Path, rels: Sequence[str]) -> Optional[set]:
    """The members of `rels` (repo-relative, `/`-separated) that are or contain a tracked path,
    read from the index in process. Empty outside a git work tree; None when the index is unreadable."""
    from coordinator_core.git.git_state import IndexParseError, read_index_paths

    if git_dir(str(repo_root)) is None:
        return set()
    try:
        tracked = read_index_paths(repo_root)
    except (IndexParseError, OSError):
        return None
    hit: set = set()
    for entry in tracked:
        for rel in rels:
            if entry == rel or entry.startswith(rel + "/"):
                hit.add(rel)
    return hit


@_kept_phase
def sweep_run_scratch(*, apply: bool) -> Tuple[int, int]:
    """Run `run_scratch.sweep` over the scratch and build roots, keep-listed claims held;
    (0, items removed), nothing on a dry run."""
    if not apply:
        return 0, 0
    from coordinator_core import run_scratch

    journal = _journal()
    try:
        roots = sorted({str(run_scratch.scratch_root()), str(run_scratch.build_root())})
        return 0, sum(len(run_scratch.sweep(r, keep_if=_held, journal=journal)) for r in roots)
    except Exception:  # noqa: BLE001
        return 0, 0
    finally:
        _finish(journal)


@_kept_phase
def sweep_owner_dead_scratch(
    repo_root: Path,
    *,
    now: float,
    apply: bool,
    quiet: bool,
    watchdog_ceiling_secs: Optional[float] = None,
) -> Tuple[int, int]:
    """Delete owner-marked `scratch/<dir>` repo copies and `scratch/gw/*.index` temp indexes whose
    owner is provably gone and whose age floor (24h from the mark's `created`) has passed.

    Reads only the direct children of `scratch/` and of `scratch/gw/`: no repo walk. A path whose
    owner is live or unknown, a keep-set member, a path holding a tracked file, or one with no owner
    mark stays at any age. Links inside a swept dir are unlinked, never followed. Returns
    (bytes, items); `apply=False` counts without deleting."""
    from coordinator_core import owner_mark

    scratch_root = repo_root / "scratch"
    now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
    found: List[Tuple[Path, dict, Optional[Path]]] = []  # path, mark, sidecar to remove with it

    def _children(parent: Path) -> List["os.DirEntry"]:
        try:
            with os.scandir(parent) as it:
                return [e for e in it if not _is_link_entry(e)]
        except OSError:
            return []

    for entry in _children(scratch_root):
        if not entry.is_dir(follow_symlinks=False) or entry.name in _EXPORT_TREE_KEEP_NAMES:
            continue
        mark = owner_mark.read_mark(entry.path)
        if mark is not None:
            found.append((Path(entry.path), mark, None))
    for entry in _children(scratch_root / _TEMP_INDEX_DIRNAME):
        if not entry.name.endswith(_TEMP_INDEX_SUFFIX) or not entry.is_file(follow_symlinks=False):
            continue
        try:
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        mark = _temp_index_mark(Path(entry.path), mtime)
        if mark is not None:
            sidecar = Path(entry.path + owner_mark.MARK_FILE)
            found.append((Path(entry.path), mark, sidecar if sidecar.exists() else None))
    if not found:
        return 0, 0

    try:
        keep = owner_mark.keep_paths()
    except Exception as exc:  # noqa: BLE001 -- an unreadable keep-set keeps everything
        _banner(f"[cruft-sweep] owner-dead scratch sweep skipped: keep-set unreadable ({exc})", quiet=quiet)
        return 0, 0

    due: List[Tuple[Path, Optional[Path]]] = []
    for path, mark, sidecar in found:
        floor = owner_mark.past_ttl({"created": mark.get("created"), "ttl_hours": _MTIME_FLOOR_SECS / 3600}, now_dt)
        if (
            floor is True
            and owner_mark.owner_alive(mark) is False
            and owner_mark.past_ttl(mark, now_dt) is not False
            and not owner_mark.is_kept(path, keep)
        ):
            due.append((path, sidecar))
    if not due:
        return 0, 0
    rels = {p: p.relative_to(repo_root).as_posix() for p, _ in due}
    tracked = _tracked_under(repo_root, list(rels.values()))
    if tracked is None:
        _banner("[cruft-sweep] owner-dead scratch sweep skipped: tracked-path index unreadable", quiet=quiet)
        return 0, 0
    codex = _codex_held(repo_root, [p for p, _ in due])
    due = [(p, s) for p, s in due if rels[p] not in tracked and str(p) not in codex and not _held(p)]
    wd = _Watchdog(watchdog_ceiling_secs)
    sizes = {p: _dir_size_bytes(p) if p.is_dir() else _file_size(p) for p, _ in due}
    if not apply or not due:
        return sum(sizes.values()), len(due)
    journal = _journal(repo_root, [scratch_root])
    results = _delete_paths_batch(
        [p for p, _ in due] + [s for _, s in due if s is not None], watchdog=wd,
        journal=journal, sizes={str(p): s for p, s in sizes.items()},
    )
    _finish(journal)
    total_bytes = total_items = 0
    for path, _sidecar in due:
        if not results.get(str(path), False):
            _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {path}", quiet=quiet)
            continue
        total_bytes += sizes[path]
        total_items += 1
    return total_bytes, total_items


# ---------------------------------------------------------------------------
# File-level reap: scratch/subagent-sandbox/*.md
# ---------------------------------------------------------------------------


@_kept_phase
def sweep_subagent_sandbox_files(
    repo_root: Path,
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    emit_fn: Optional[EmitFn] = None,
) -> Tuple[int, int]:
    """Reap stale scratch/subagent-sandbox/*.md files (24h hard mtime floor,
    no configurable threshold). NEVER prunes the sandbox dir itself."""
    repo_root = _resolve_repo_root(repo_root)
    sandbox_dir = repo_root / "scratch" / "subagent-sandbox"

    if not sandbox_dir.is_dir():
        return 0, 0

    now = int(time.time())
    total_bytes = 0
    reaped_items = 0

    # Evaluation (mtime gate) is unchanged; only the delete itself is
    # deferred into one batched call below -- these files are flat siblings
    # in sandbox_dir (no nesting), so deferring the delete cannot change
    # which files are ever considered a candidate.
    candidates: List[Tuple[Path, str, int, int, int]] = []  # path, name, mtime, age_sec, size_bytes
    for file_path in sorted(sandbox_dir.glob("*.md")):
        if not file_path.is_file():
            continue
        file_name = file_path.name
        mtime = _get_mtime(file_path)

        if mtime == 0:
            _banner(f"[cruft-sweep] mtime-resolution-failed skip: {file_path}", quiet=quiet)
            continue

        age_sec = now - mtime
        if age_sec <= _MTIME_FLOOR_SECS:
            if json_mode:
                size_bytes = _file_size(file_path)
                emit_jsonl("scratch", str(file_path), file_name, size_bytes, mtime,
                           "skip", f"mtime {age_sec}s <= 86400s (mtime-floor)", emit_fn=emit_fn)
            continue

        # size_bytes captured now, before any delete -- a post-delete stat
        # on a confirmed-gone file would read back 0, corrupting the total.
        candidates.append((file_path, file_name, mtime, age_sec, _file_size(file_path)))

    candidates = [c for c in candidates if not _held(c[0])]
    journal = _journal(repo_root, [sandbox_dir]) if apply else None
    delete_results = _delete_paths_batch(
        [c[0] for c in candidates], journal=journal, sizes={str(c[0]): c[4] for c in candidates}
    ) if apply else {}
    _finish(journal)

    for file_path, file_name, mtime, age_sec, size_bytes in candidates:
        if apply:
            # one batched rm -rf, flat per-chunk cap (see _delete_paths_batch)
            # -- matches oracle's per-file cs_timeout rm -f floor, batched.
            # This phase declares no watchdog, so the flat per-spawn bound is
            # its only ceiling.
            if not delete_results.get(str(file_path), False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {file_path}", quiet=quiet)
                if json_mode:
                    emit_jsonl("scratch", str(file_path), file_name, size_bytes, mtime,
                               "prune-failed",
                               f"mtime {age_sec}s > 86400s (mtime-floor); subagent-sandbox file-level reap; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += size_bytes
        reaped_items += 1

        if json_mode:
            emit_jsonl("scratch", str(file_path), file_name, size_bytes, mtime,
                       "auto-prune",
                       f"mtime {age_sec}s > 86400s (mtime-floor); subagent-sandbox file-level reap",
                       emit_fn=emit_fn)

    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        total_mb = total_bytes // 1048576
        _banner(
            f"[cruft-sweep] subagent-sandbox ({mode_label}, >24h): {reaped_items} file(s) "
            f"reaped, ~{total_mb} MB reclaimable",
            quiet=False,
        )

    if apply and reaped_items > 0:
        _append_log_row(log_path, "subagent-sandbox", total_bytes, reaped_items)

    return total_bytes, reaped_items


# ---------------------------------------------------------------------------
# Phase C: parent-altitude orphan sweep
# ---------------------------------------------------------------------------


@_kept_phase
def sweep_orphans(
    parent_roots: Sequence[Path],
    whitelist: Iterable[str],
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    watchdog_ceiling_secs: Optional[float] = None,
    settings_home: Optional[Path] = None,
    emit_fn: Optional[EmitFn] = None,
) -> Tuple[int, int]:
    """Sweep top-level children of each parent root for orphaned sonnet-default
    artifacts (name + fingerprint match). `settings_home`, if given, activates
    the C3 forward-guard hard-exclude of the install-baton rendezvous folder
    (`<settings_home>/state/handoffs` and `<settings_home>/state`)."""
    whitelist_set = set(whitelist)
    total_bytes = 0
    pruned_items = 0
    skipped_name_match = 0

    rendezvous_dir = None
    settings_state_dir = None
    if settings_home is not None:
        sh = str(settings_home).rstrip("/")
        rendezvous_dir = f"{sh}/state/handoffs"
        settings_state_dir = f"{sh}/state"

    wd = _Watchdog(watchdog_ceiling_secs)
    wd_bail = False
    wd_cnt = 0

    # Evaluation (name/fingerprint gates) is unchanged; only the delete
    # itself is deferred into one batched call below. Candidates here are
    # always top-level children of a parent_root (never nested in each
    # other, even across roots), so deferring the delete cannot change
    # which children are considered.
    candidates: List[Tuple[Path, str, int, int]] = []  # child_path, name, size_bytes, mtime
    for root in parent_roots:
        if wd_bail:
            continue
        root = Path(root)
        if not root.is_dir():
            continue

        for child_path in sorted(p for p in root.iterdir() if p.is_dir()):
            if not wd.check():
                _banner(
                    f"[cruft-sweep] wall-clock ceiling bail on orphan sweep after "
                    f"{wd_cnt} candidates examined; will finish next run",
                    quiet=quiet,
                )
                wd_bail = True
                break
            wd_cnt += 1

            child_name = child_path.name

            if child_name in _ORPHAN_HARD_EXCLUDE_NAMES:
                continue

            child_norm = str(child_path).rstrip("/")
            if rendezvous_dir is not None and child_norm in (rendezvous_dir, settings_state_dir):
                continue

            if child_name in whitelist_set:
                continue

            if (
                (child_path / "CLAUDE.md").is_file()
                or (child_path / "AGENTS.md").is_file()
                or (child_path / "CLAUDE.local.md").is_file()
            ):
                continue

            if not _is_orphan_name_match(child_name):
                continue

            size_bytes = _dir_size_bytes(child_path)
            mtime = _get_mtime(child_path)

            if not _has_sonnet_fingerprint(child_path):
                skipped_name_match += 1
                if json_mode:
                    emit_jsonl("orphans", str(child_path), child_name, size_bytes, mtime,
                               "skip", "name matched but no sonnet-fingerprint contents — Layer 2 broader scan owns",
                               emit_fn=emit_fn)
                continue

            if _held(child_path):
                continue

            candidates.append((child_path, child_name, size_bytes, mtime))

    journal = _journal() if apply else None
    delete_results = (
        _delete_paths_batch(
            [c[0] for c in candidates], watchdog=wd,
            journal=journal, sizes={str(c[0]): c[2] for c in candidates},
        ) if apply else {}
    )
    _finish(journal)

    for child_path, child_name, size_bytes, mtime in candidates:
        if apply:
            if not delete_results.get(str(child_path), False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {child_path}", quiet=quiet)
                if json_mode:
                    emit_jsonl("orphans", str(child_path), child_name, size_bytes, mtime,
                               "prune-failed", "name in orphan cruft list; sonnet-fingerprint contents confirmed; delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        total_bytes += size_bytes
        pruned_items += 1

        if json_mode:
            emit_jsonl("orphans", str(child_path), child_name, size_bytes, mtime,
                       "auto-prune", "name in orphan cruft list; sonnet-fingerprint contents confirmed",
                       emit_fn=emit_fn)

    total_mb = total_bytes // 1048576
    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(
            f"[cruft-sweep] orphans ({mode_label}): {pruned_items} items auto-pruned, "
            f"{skipped_name_match} name-matched-no-fingerprint, ~{total_mb} MB reclaimable",
            quiet=False,
        )

    if apply and pruned_items > 0:
        _append_log_row(log_path, "orphans", total_bytes, pruned_items)

    return total_bytes, pruned_items


# ---------------------------------------------------------------------------
# Phase E (net-new, no bash-oracle counterpart — see module docstring):
# top-level empty-directory sweep.
# ---------------------------------------------------------------------------


@_kept_phase
def sweep_empty_toplevel_dirs(
    repo_root: Optional[Path],
    whitelist: Iterable[str] = (),
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    watchdog_ceiling_secs: Optional[float] = None,
    emit_fn: Optional[EmitFn] = None,
) -> Tuple[int, int]:
    """Sweep top-level (depth-1) children of `repo_root` that are
    directories containing zero files anywhere in their subtree, older than
    the `_MTIME_FLOOR_SECS` (24h) floor, not git-ignored, and not
    hard-excluded/whitelisted/dot-prefixed. Returns (total_bytes,
    total_items) — total_bytes is always 0 by construction (an empty
    subtree has no bytes to reclaim; the item count is the signal here).

    Fails closed: if `repo_root` is not inside a git work tree, or `git`
    itself is unavailable, this phase skips entirely (no deletions, a
    non-fatal banner) rather than proceeding without git as a safety
    backstop for the check-ignore gate.

    NET-NEW — see module docstring's "Net-new phase" section. No bash-oracle
    counterpart; excluded from any byte-parity/golden-diff harness.
    """
    repo_root = _resolve_repo_root(repo_root)
    whitelist_set = set(whitelist)
    total_bytes = 0
    pruned_items = 0

    if not _git_available():
        _banner(
            "[cruft-sweep] empty-dirs: git not available — skipping phase "
            "(fail-closed, no deletions)",
            quiet=quiet,
        )
        return 0, 0

    if not _is_inside_git_work_tree(repo_root):
        _banner(
            f"[cruft-sweep] empty-dirs: {repo_root} is not inside a git work "
            "tree — skipping phase (fail-closed, no deletions)",
            quiet=quiet,
        )
        return 0, 0

    try:
        children = sorted(
            p for p in repo_root.iterdir() if p.is_dir() and not p.is_symlink()
        )
    except OSError as exc:
        _banner(f"[cruft-sweep] empty-dirs: cannot list {repo_root}: {exc}", quiet=quiet)
        return 0, 0

    now = int(time.time())
    wd = _Watchdog(watchdog_ceiling_secs)
    wd_cnt = 0

    # One batched `git check-ignore --stdin` pass over every candidate name
    # not already excluded by the cheap in-memory gates above, instead of
    # one `check-ignore -q -- <name>` spawn per top-level child inside the
    # loop below. Over-inclusive is harmless here too — a name later
    # dropped by the watchdog still has an entry, costing only a set lookup.
    ignore_candidate_names = [
        c.name for c in children
        if not c.name.startswith(".")
        and c.name not in _ORPHAN_HARD_EXCLUDE_NAMES
        and c.name not in whitelist_set
    ]
    ignored_names = _batch_git_ignored_names(repo_root, ignore_candidate_names)

    # Evaluation (empty-subtree scan, mtime gate) is unchanged; only the
    # delete itself is deferred into one batched call below. Depth-1-only
    # scope (module docstring) means no candidate here can ever be a
    # descendant of another -- unlike sweep_scratch's nested-dir case,
    # deferring the delete cannot change which children are considered.
    candidates: List[Tuple[Path, str, int, int]] = []  # child, name, max_mtime, age_sec
    for child in children:
        if not wd.check():
            _banner(
                f"[cruft-sweep] wall-clock ceiling bail on empty-dirs sweep "
                f"after {wd_cnt} candidates examined; will finish next run",
                quiet=quiet,
            )
            break
        wd_cnt += 1

        name = child.name

        if name.startswith("."):
            continue
        if name in _ORPHAN_HARD_EXCLUDE_NAMES or name in whitelist_set:
            continue
        if name in ignored_names:
            continue

        is_empty, max_mtime = _scan_empty_subtree(child)
        if not is_empty:
            continue

        age_sec = now - max_mtime
        if age_sec <= _MTIME_FLOOR_SECS:
            if json_mode:
                emit_jsonl("empty-dirs", str(child), name, 0, max_mtime,
                           "skip", f"mtime {age_sec}s <= 86400s (mtime-floor)",
                           emit_fn=emit_fn)
            continue

        if _held(child):
            continue

        candidates.append((child, name, max_mtime, age_sec))

    journal = _journal(repo_root, [c[0] for c in candidates]) if apply else None
    delete_results = (
        _delete_paths_batch(
            [c[0] for c in candidates], watchdog=wd,
            journal=journal, sizes={str(c[0]): 0 for c in candidates},
        ) if apply else {}
    )
    _finish(journal)

    for child, name, max_mtime, age_sec in candidates:
        if apply:
            if not delete_results.get(str(child), False):
                _banner(f"[cruft-sweep] WARNING: delete failed, not counted as pruned: {child}", quiet=quiet)
                if json_mode:
                    emit_jsonl("empty-dirs", str(child), name, 0, max_mtime,
                               "prune-failed",
                               f"top-level dir, zero files recursively, mtime {age_sec}s > 86400s (mtime-floor); delete did not confirm removal",
                               emit_fn=emit_fn)
                continue

        pruned_items += 1

        if json_mode:
            # Drift-audit D10 (docs/research/2026-07-28-cruft-sweep-duplicate-port-
            # drift-audit.md): a name also in Phase B's own auto-prune vocabulary
            # (_is_auto_prune_name) is Phase B's to report — relabel rather than
            # emit an independent "auto-prune" so a JSON/dry-run consumer summing
            # auto-prune records per class does not double-count one physical
            # directory under both "scratch" and "empty-dirs". Apply-mode delete
            # behavior is UNCHANGED by this relabel (this phase still deletes the
            # directory above exactly as before) — this only affects which
            # disposition string a dry-run/--json record carries.
            if _is_auto_prune_name(name):
                emit_jsonl("empty-dirs", str(child), name, 0, max_mtime,
                           "duplicate-of-scratch",
                           f"top-level dir, zero files recursively, mtime {age_sec}s > "
                           "86400s (mtime-floor); name is also in Phase B's scratch "
                           "auto-prune-name set — see scratch class for the authoritative record",
                           emit_fn=emit_fn)
            else:
                emit_jsonl("empty-dirs", str(child), name, 0, max_mtime,
                           "auto-prune",
                           f"top-level dir, zero files recursively, mtime {age_sec}s > 86400s (mtime-floor)",
                           emit_fn=emit_fn)

    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(
            f"[cruft-sweep] empty-dirs ({mode_label}): {pruned_items} items "
            "auto-pruned (zero-file top-level dirs, >24h)",
            quiet=False,
        )

    if apply and pruned_items > 0:
        _append_log_row(log_path, "empty-dirs", total_bytes, pruned_items)

    return total_bytes, pruned_items


# ---------------------------------------------------------------------------
# Phase F (net-new): harness scratchpad-temp-root sweep. Adapter over
# `coordinator_core.ops.scratchpad_sweep.sweep_scratchpads`, which owns ALL
# policy (TTL age gate, size-cut pass, cohort walking, session-liveness) —
# this phase function does not reimplement any of it, only translates that
# module's report dict into this module's (total_bytes, total_items) +
# per-item emit_jsonl contract.
#
# NOT to be confused with `sweep_scratch` (repo-local name-anchored `tmp`/
# `scratch`/`output` dirs) or the `"scratch"` class above — this phase sweeps
# the OS harness temp root (`<tempfile.gettempdir()>/claude/<slug>/<session>/
# scratchpad/`), an entirely different corpus. Registered under the
# `"scratchpad"` class name, deliberately distinct from `"scratch"`.
# ---------------------------------------------------------------------------


def sweep_harness_scratchpads(
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    temp_root: Optional[str] = None,
    ttl_days: Optional[float] = None,
    watchdog_ceiling_secs: Optional[float] = None,
    emit_fn: Optional[EmitFn] = None,
    **scratchpad_sweep_kwargs,
) -> Tuple[int, int]:
    """Adapter phase over `scratchpad_sweep.sweep_scratchpads`. Returns
    (total_bytes, total_items) over the "reclaimable"/"reclaimed" and
    "size-cut-reclaimable"/"size-cut-reclaimed" verdicts (mutually exclusive
    per `apply`, matching every other phase's dry-run-counts-as-if-pruned
    convention).

    `apply` maps to `sweep_scratchpads(reclaim=apply)` — the single most
    important line in this adapter (see module docstring / dispatch brief):
    getting this backwards deletes another session's live scratch on a
    nominal dry-run.

    `temp_root` / `ttl_days` / any other `sweep_scratchpads` kwarg (e.g.
    `project_slugs`, `self_session_id`, `slug_to_root_map`,
    `size_cut_target_bytes`, `size_cut_floor_days`) pass straight through —
    this adapter owns none of that policy.

    `watchdog_ceiling_secs` now also passes straight through to
    `sweep_scratchpads` (fixes
    state/bug-backlog/2026-08-10-scratchpad-sweep-has-no-watchdog-ceiling.yaml):
    unlike every sibling phase in this module, this adapter does NOT construct
    its own `_Watchdog` here — `scratchpad_sweep.sweep_scratchpads` owns that
    ceiling internally (see that module's own "Watchdog ceiling" docstring
    note), since the adapter has no visibility into the delegate's
    per-directory walk to check a watchdog against. `None` (the default)
    means "use `sweep_scratchpads`'s own default ceiling", exactly like
    leaving `ttl_days`/`temp_root` unset above.

    Archive-shaped surfacing (2026-08-11, additive — see
    `scratchpad_sweep`'s own "Archive-shaped exemption" module-docstring
    note): this adapter does not decide the exemption, only surfaces it —
    an entry's `evidence` string gets an archive clause appended whenever
    `archive_count > 0`, on every disposition (auto-prune, skip, or
    prune-failed alike), so a `--json` reader sees which reclaimed/exempted
    directory actually carried the archive-shaped file without cross-
    referencing `scratchpad_sweep`'s own report. The banner line gains a
    second, size-cut-exempt-specific clause when `size_cut.archive_exempt_entries
    > 0`, so both the `/workday-start` dry-run advisory and the
    `/workday-complete` apply pass show it even with `quiet=False, json_mode=False`.
    """
    from coordinator_core.ops.scratchpad_sweep import sweep_scratchpads

    kwargs = dict(scratchpad_sweep_kwargs)
    kwargs["reclaim"] = apply
    if temp_root is not None:
        kwargs["temp_root"] = temp_root
    if ttl_days is not None:
        kwargs["ttl_days"] = ttl_days
    if watchdog_ceiling_secs is not None:
        kwargs["watchdog_ceiling_secs"] = watchdog_ceiling_secs

    report = sweep_scratchpads(**kwargs)

    total_bytes = 0
    total_items = 0

    _RECLAIM_VERDICTS = ("reclaimable", "reclaimed", "size-cut-reclaimable", "size-cut-reclaimed")

    for entry in report["entries"]:
        verdict = entry["verdict"]
        path = entry["path"]
        name = f"{entry['project_slug']}/{entry['session_id']}"
        size_bytes = entry.get("bytes") or 0
        age_days = entry.get("age_days")
        # don't fabricate epoch-1970 for
        # verdicts (e.g. "live") that never computed age_days -- fall back to
        # a real stat of the scratchpad path itself (_get_mtime's own "real
        # mtime, 0 only on genuine stat failure" convention, matching every
        # other phase in this module) rather than a blind 0.
        mtime = (
            int(time.time() - (age_days * 86400))
            if age_days is not None
            else _get_mtime(Path(path))
        )

        # Archive-shaped clause, appended to whatever evidence string a
        # branch below builds — surfaced regardless of disposition (a
        # reclaimed archive and a size-cut-exempted one both matter to a
        # reader), never decided here (see docstring's "Archive-shaped
        # surfacing" note — the exemption itself is scratchpad_sweep's call).
        archive_count = entry.get("archive_count") or 0
        archive_clause = (
            f"; {archive_count} archive-shaped file(s), {entry.get('archive_bytes') or 0} bytes"
            if archive_count > 0
            else ""
        )
        if entry.get("size_cut_exempt"):
            archive_clause += "; size-cut-exempt (archive-shaped, TTL gate still applies)"

        if verdict in _RECLAIM_VERDICTS:
            total_bytes += size_bytes
            total_items += 1
            if json_mode:
                is_size_cut = verdict.startswith("size-cut-")
                evidence = (
                    f"age {age_days:.2f}d; size-cut pruned cohort to meet target bytes"
                    if is_size_cut and age_days is not None
                    else (f"age {age_days:.2f}d > ttl {report['ttl_days']}d" if age_days is not None else "dead scratchpad")
                )
                emit_jsonl("scratchpad", path, name, size_bytes, mtime, "auto-prune", evidence + archive_clause, emit_fn=emit_fn)
        elif verdict == "error":
            if json_mode:
                emit_jsonl("scratchpad", path, name, size_bytes, mtime, "prune-failed",
                           (entry.get("error") or "scratchpad sweep entry error") + archive_clause, emit_fn=emit_fn)
        else:
            if json_mode:
                emit_jsonl("scratchpad", path, name, size_bytes, mtime, "skip",
                           f"verdict={verdict}" + archive_clause, emit_fn=emit_fn)

    total_mb = total_bytes // 1048576
    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        archive_exempt_entries = report.get("size_cut", {}).get("archive_exempt_entries") or 0
        archive_exempt_bytes = report.get("size_cut", {}).get("archive_exempt_bytes") or 0
        exempt_suffix = (
            f", {archive_exempt_entries} archive-shaped item(s) "
            f"(~{archive_exempt_bytes // 1048576} MB) size-cut-exempt"
            if archive_exempt_entries
            else ""
        )
        _banner(
            f"[cruft-sweep] scratchpad ({mode_label}, harness temp-root): "
            f"{total_items} items, ~{total_mb} MB reclaimable{exempt_suffix}",
            quiet=False,
        )

    if apply and total_items > 0:
        _append_log_row(log_path, "scratchpad", total_bytes, total_items)

    return total_bytes, total_items


# ---------------------------------------------------------------------------
# Phase G (net-new): toolchain-cache reap via each tool's own prune command.
# Registered under the "toolchain-caches" class. Unlike every prior phase,
# this one shells out to third-party CLIs rather than walking a directory —
# the tools own their own reachability graphs (content-addressed stores),
# so a file walk would be both slower and less correct than the tool's own
# eviction. See docs/plans/2026-08-16-toolchain-caches-sweep-class.md.
# ---------------------------------------------------------------------------


def sweep_toolchain_caches(
    *,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    log_path: Optional[Path] = None,
    emit_fn: Optional[EmitFn] = None,
) -> Tuple[int, int]:
    """Reap toolchain package-manager/download caches (uv, pip, npm, pnpm,
    hf) by invoking each tool's own prune command — see `_TOOLCHAIN_CACHE_
    TOOLS` for the data table (AC2) and `_resolve_toolchain_tool` for the
    full-path-only resolution rule (AC3).

    Returns (total_bytes, total_items). `total_bytes` is always 0 — none of
    these five tools report freed bytes on their prune command, and this
    phase does not walk the cache directories to measure them; per the
    plan's Out-of-scope note, a per-tool byte total would need the same
    file walk this phase exists to avoid.

    Per-row semantics:
      - Tool absent from PATH -> verdict UNAVAILABLE, phase continues (AC4).
      - `apply=False` (dry-run, the default) -> no MUTATING prune is ever
        invoked. When the row's `dry_run_argv` is non-None, that native
        dry-run argv IS invoked (AC5's "used where available" half) — it is
        never the mutating `prune_argv`, so this still issues no mutating
        call. When `dry_run_argv` is None (every row today — none of the
        five tools expose a cache-prune dry-run flag), no subprocess call is
        issued at all and the row reports "no dry-run available, size not
        measured".
      - `apply=True` -> the resolved full path is invoked with `prune_argv`.
        A raising subprocess call or a nonzero returncode is caught and
        recorded against that row only — it never aborts the remaining
        rows (AC4), matching the module's "NEVER fail the whole sweep
        because one directory errored" negative-spec.

    Every reported row's evidence string carries a `wholesale=True/False`
    tag (see `_TOOLCHAIN_CACHE_TOOLS`'s `wholesale` field) so an operator
    can see which tools evict selectively and which empty their cache/store
    wholesale.

    playwright is not a member of `_TOOLCHAIN_CACHE_TOOLS` — see that
    table's docstring comment for why (AC7).
    """
    total_bytes = 0
    total_items = 0

    for row in _TOOLCHAIN_CACHE_TOOLS:
        name = row["name"]
        wholesale_tag = f"wholesale={row['wholesale']!r}"
        resolved = _resolve_toolchain_tool(row)

        if resolved is None:
            if json_mode:
                emit_jsonl(
                    "toolchain-caches", row["executable"], name, 0, 0,
                    "unavailable",
                    f"verdict UNAVAILABLE: {row['executable']!r} not found on PATH ({wholesale_tag})",
                    emit_fn=emit_fn,
                )
            continue

        if not apply:
            dry_run_argv = row["dry_run_argv"]
            if dry_run_argv is None:
                if json_mode:
                    emit_jsonl(
                        "toolchain-caches", resolved, name, 0, 0,
                        "skip",
                        f"no dry-run available, size not measured (apply=False) ({wholesale_tag})",
                        emit_fn=emit_fn,
                    )
                continue

            dry_argv = [resolved] + list(dry_run_argv)
            try:
                dry_result = subprocess.run(
                    dry_argv, capture_output=True, timeout=_DELETE_TIMEOUT_SECS,
                    **no_console_creationflags(),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                if json_mode:
                    emit_jsonl(
                        "toolchain-caches", resolved, name, 0, 0,
                        "dry-run-failed",
                        f"{dry_argv} raised: {exc} ({wholesale_tag})",
                        emit_fn=emit_fn,
                    )
                continue

            if json_mode:
                emit_jsonl(
                    "toolchain-caches", resolved, name, 0, 0,
                    "dry-run",
                    f"{dry_argv} exited {dry_result.returncode} (dry-run, no mutation) ({wholesale_tag})",
                    emit_fn=emit_fn,
                )
            continue

        argv = [resolved] + list(row["prune_argv"])
        try:
            result = subprocess.run(
                argv, capture_output=True, timeout=_DELETE_TIMEOUT_SECS,
                **no_console_creationflags(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _banner(
                f"[cruft-sweep] WARNING: toolchain-caches prune failed for {name}: {exc}",
                quiet=quiet,
            )
            if json_mode:
                emit_jsonl(
                    "toolchain-caches", resolved, name, 0, 0,
                    "prune-failed", f"{argv} raised: {exc} ({wholesale_tag})", emit_fn=emit_fn,
                )
            continue

        if result.returncode != 0:
            _banner(
                f"[cruft-sweep] WARNING: toolchain-caches prune failed for {name}: rc={result.returncode}",
                quiet=quiet,
            )
            if json_mode:
                emit_jsonl(
                    "toolchain-caches", resolved, name, 0, 0,
                    "prune-failed", f"{argv} exited {result.returncode} ({wholesale_tag})", emit_fn=emit_fn,
                )
            continue

        total_items += 1
        if json_mode:
            emit_jsonl(
                "toolchain-caches", resolved, name, 0, 0,
                "auto-prune", f"{argv} exited 0 ({wholesale_tag})", emit_fn=emit_fn,
            )

    if not json_mode and not quiet:
        mode_label = "APPLY" if apply else "DRY-RUN"
        _banner(
            f"[cruft-sweep] toolchain-caches ({mode_label}): {total_items} tool(s) pruned",
            quiet=False,
        )

    if apply and total_items > 0:
        _append_log_row(log_path, "toolchain-caches", total_bytes, total_items)

    return total_bytes, total_items


# ---------------------------------------------------------------------------
# Registered op — convenience JSON-RPC façade over the four phase functions.
# Primary call path remains the DoE trampoline's in-process import (recipe §
# DoE-side work item 5); this registration exists for op-registry parity /
# any future JSON-RPC caller, per the T3a-g1a build brief's "NEW op" framing.
# ---------------------------------------------------------------------------


def _run_all_phases(
    class_: str,
    apply: bool,
    json_mode: bool,
    quiet: bool,
    days: int,
    scratch_age_days: int,
    projects_root: Path,
    file_history_root: Path,
    handoffs_dir: Optional[Path],
    log_path: Optional[Path],
    repo_root_override: Optional[Path],
    parent_roots: List[Path],
    whitelist: Iterable[str],
    settings_home: Optional[Path],
    emit_fn: Optional[EmitFn],
    projects_size_cap_gib: float = 2.0,
    size_cap_mtime_floor_hours: float = 24.0,
) -> dict:
    """Run every requested sweep phase (blocking) and return the totals dict.

    `projects_size_cap_gib`/`size_cap_mtime_floor_hours` are BCHST-C3's new
    tunables, resolved by the DoE driver from machine-local and passed
    through unconverted; only `sweep_harness` (the "harness" branch below)
    consumes them, converted to bytes/seconds there — this function never
    reads machine-local itself.

    Module-level (not a nested closure of `_run_handler`) precisely so
    `_run_handler` invokes it through exactly one `asyncio.to_thread` hop
    (see call site) — a nested `def` here would still be visible to the
    async-handler-discipline gate's one-level indirection scan, which walks
    an `AsyncFunctionDef`'s full AST subtree (nested function bodies
    included) regardless of a later, separate `asyncio.to_thread` wrapping.
    """
    harness_bytes = harness_items = 0
    scratch_bytes = scratch_items = 0
    sandbox_bytes = sandbox_items = 0
    orphans_bytes = orphans_items = 0

    if class_ in ("harness", "all"):
        blocklist: set = set()
        if handoffs_dir:
            blocklist, blocklist_complete = build_uuid_blocklist(handoffs_dir)
            # --- Tier 2 (behaviour change -- PM sign-off required) ---
            # BEHAVIOUR CHANGE (2026-07-22, break-class fix): fail closed
            # rather than silently sweeping with a narrowed protected set.
            if not blocklist_complete and apply:
                raise BlocklistIncompleteError(
                    f"UUID blocklist scan of {handoffs_dir} was incomplete "
                    "(unreadable handoff file(s) — see stderr warnings); "
                    "aborting harness --apply rather than deleting state "
                    "on an incomplete protected-UUID set"
                )
            # --- end Tier 2 ---
        harness_bytes, harness_items = sweep_harness(
            projects_root, file_history_root, days, blocklist,
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
            size_cap_bytes=int(projects_size_cap_gib * 1024**3),
            size_cap_mtime_floor_secs=int(size_cap_mtime_floor_hours * 3600),
        )
    if class_ in ("scratch", "all"):
        scratch_bytes, scratch_items = sweep_scratch(
            repo_root_override, scratch_age_days,
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
        )
        sandbox_bytes, sandbox_items = sweep_subagent_sandbox_files(
            repo_root_override,
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
        )
        warp_bytes, warp_items = sweep_warp_prompts(
            _resolve_repo_root(repo_root_override), now=time.time(),
            dry_run=not apply, quiet=quiet,
        )
        if apply and warp_items > 0:
            _append_log_row(log_path, "warp-prompts", warp_bytes, warp_items)
        runs_bytes, runs_items = sweep_warp_runs(
            _resolve_repo_root(repo_root_override), now=time.time(),
            dry_run=not apply, quiet=quiet,
        )
        if apply and runs_items > 0:
            _append_log_row(log_path, "warp-runs", runs_bytes, runs_items)
        owned_bytes, owned_items = sweep_owner_dead_scratch(
            _resolve_repo_root(repo_root_override), now=time.time(), apply=apply, quiet=quiet,
        )
        if apply and owned_items > 0:
            _append_log_row(log_path, "owner-dead-scratch", owned_bytes, owned_items)
        run_scratch_bytes, run_scratch_items = sweep_run_scratch(apply=apply)
        if apply and run_scratch_items > 0:
            _append_log_row(log_path, "run-scratch", run_scratch_bytes, run_scratch_items)
        sandbox_bytes += warp_bytes + runs_bytes + owned_bytes + run_scratch_bytes
        sandbox_items += warp_items + runs_items + owned_items + run_scratch_items
    if class_ in ("orphans", "all"):
        orphans_bytes, orphans_items = sweep_orphans(
            parent_roots, whitelist,
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, settings_home=settings_home, emit_fn=emit_fn,
        )
    empty_dirs_bytes = empty_dirs_items = 0
    if class_ in ("empty-dirs", "all"):
        # NET-NEW class (see module docstring) — no bash-oracle
        # counterpart, so unlike SUBAGENT_SANDBOX above there is no
        # oracle-omission precedent to faithfully reproduce: folded into
        # the grand total by this façade's own design, not the oracle's.
        empty_dirs_bytes, empty_dirs_items = sweep_empty_toplevel_dirs(
            repo_root_override, whitelist,
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
        )

    scratchpad_bytes = scratchpad_items = 0
    if class_ in ("scratchpad", "all"):
        # NET-NEW class (see Phase F docstring above) — delegates all
        # policy to scratchpad_sweep.sweep_scratchpads; folded into the
        # grand total by this façade's own design, same as empty-dirs.
        scratchpad_bytes, scratchpad_items = sweep_harness_scratchpads(
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
        )

    toolchain_caches_bytes = toolchain_caches_items = 0
    if class_ in ("toolchain-caches", "all"):
        # NET-NEW class (see Phase G docstring above) — shells out to each
        # tool's own prune command, takes none of the other classes' params
        # (same "out-of-tree corpus" shape as scratchpad above); folded into
        # the grand total by this façade's own design.
        toolchain_caches_bytes, toolchain_caches_items = sweep_toolchain_caches(
            apply=apply, json_mode=json_mode, quiet=quiet,
            log_path=log_path, emit_fn=emit_fn,
        )

    return {
        "harness": {"bytes": harness_bytes, "items": harness_items},
        "scratch": {"bytes": scratch_bytes + sandbox_bytes, "items": scratch_items + sandbox_items},
        "orphans": {"bytes": orphans_bytes, "items": orphans_items},
        "empty_dirs": {"bytes": empty_dirs_bytes, "items": empty_dirs_items},
        "scratchpad": {"bytes": scratchpad_bytes, "items": scratchpad_items},
        "toolchain_caches": {"bytes": toolchain_caches_bytes, "items": toolchain_caches_items},
        # Grand-total components, kept separate from the display-oriented
        # "scratch" bucket above. cruft-sweep.sh's grand-total banner
        # (lines 1525-1526) is HARNESS + SCRATCH + ORPHANS only — it never
        # folds SUBAGENT_SANDBOX_BYTES/ITEMS in, even though the sandbox
        # reap runs alongside every scratch/all invocation and gets its
        # own separate log row. Review: code-reviewer (ops-records-cruft-
        # hierarchy F4) — total_bytes/total_items previously derived from
        # the sandbox-folded "scratch" bucket, diverging from the oracle's
        # 1 GB reclaimable-space advisory threshold. EMPTY_DIRS is folded
        # into this facade's grand total (its own net-new design choice,
        # not an oracle mirror).
        "_grand_total_bytes": harness_bytes + scratch_bytes + orphans_bytes + empty_dirs_bytes + scratchpad_bytes + toolchain_caches_bytes,
        "_grand_total_items": harness_items + scratch_items + orphans_items + empty_dirs_items + scratchpad_items + toolchain_caches_items,
    }


@register_op("cruft_sweep.run")
async def _run_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC cruft_sweep.run handler — MUTATING when apply=True.

    Dispatches ONE class ("harness" | "scratch" | "orphans" | "empty-dirs" |
    "scratchpad" | "toolchain-caches" | "all") against fully-resolved params.
    Every path/threshold/list value must already be resolved by the caller —
    this handler does NOT touch machine-local, coordinator_state_root, or
    any registry. "empty-dirs" is a net-new phase (see module docstring) —
    reuses `repo_root_override` and `whitelist`, no dedicated params of its
    own. "scratchpad" is also net-new (see Phase F docstring) — a fully
    independent corpus (the OS harness temp root, not this repo), so it
    takes none of the other classes' params either; it delegates entirely to
    `scratchpad_sweep.sweep_scratchpads`'s own defaults. "toolchain-caches"
    is also net-new (see Phase G docstring) — shells out to each tool's own
    prune command (uv, pip, npm, pnpm, hf), takes none of the other classes'
    params, same "out-of-tree corpus" shape as "scratchpad".

    Params:
        class_ (str, default "all")
        apply (bool, default False)
        json_mode (bool, default False) — when True, emitted JSONL records are
            collected into the returned "records" list instead of printed.
        quiet (bool, default False)
        days (int, default 14) — harness retention threshold
        scratch_age_days (int, default 7)
        projects_root, file_history_root, handoffs_dir, log_path,
        repo_root_override — str paths (all optional; sensible defaults below)
        parent_roots (list[str], default [])
        whitelist (list[str], default [])
        settings_home (str, optional)
        projects_size_cap_gib (float, default 2) — harness size-cap tunable
            (BCHST-C3); resolved by the DoE driver from machine-local, never
            read from machine-local here.
        size_cap_mtime_floor_hours (float, default 24) — harness size-cap
            mtime floor tunable (BCHST-C3), same resolution contract.
    """
    class_ = params.get("class_", params.get("class", "all"))
    apply = bool(params.get("apply", False))
    json_mode = bool(params.get("json_mode", False))
    quiet = bool(params.get("quiet", False))
    days = int(params.get("days", 14))
    scratch_age_days = int(params.get("scratch_age_days", 7))
    projects_size_cap_gib = float(params.get("projects_size_cap_gib", 2))
    size_cap_mtime_floor_hours = float(params.get("size_cap_mtime_floor_hours", 24))

    home = Path.home()
    projects_root = Path(params.get("projects_root", str(home / ".claude" / "projects")))
    file_history_root = Path(params.get("file_history_root", str(home / ".claude" / "file-history")))
    handoffs_dir = Path(params["handoffs_dir"]) if params.get("handoffs_dir") else None
    log_path = Path(params["log_path"]) if params.get("log_path") else None
    repo_root_override = Path(params["repo_root_override"]) if params.get("repo_root_override") else repo_root
    parent_roots = [Path(p) for p in params.get("parent_roots", [])]
    whitelist = params.get("whitelist", [])
    settings_home = Path(params["settings_home"]) if params.get("settings_home") else None
    # Exclusive lock — mirrors cruft-sweep.sh's `mkdir "$LOCK_DIR"` + EXIT-trap
    # rmdir wrapping the ENTIRE invocation (lines 279-285 of the bash oracle).
    # This façade is a legitimate alternate call path into the same mutating
    # phase functions the DoE trampoline drives, so it must hold the same
    # single-instance-serialization guarantee, not just the trampoline.
    # try_acquire_lock/
    # release_lock were defined but never called anywhere in this module.
    lock_dir = Path(
        params.get("lock_dir", str(Path.home() / ".claude" / "state" / "cruft-sweep.lock.d"))
    )

    records: List[dict] = []
    emit_fn = (lambda rec: records.append(rec)) if json_mode else None

    if not try_acquire_lock(lock_dir):
        # Contention — another run owns the work; exit "0 silently" (bash
        # oracle semantics) rather than raising or blocking.
        empty_totals = {
            "harness": {"bytes": 0, "items": 0},
            "scratch": {"bytes": 0, "items": 0},
            "orphans": {"bytes": 0, "items": 0},
            "empty_dirs": {"bytes": 0, "items": 0},
            "scratchpad": {"bytes": 0, "items": 0},
            "toolchain_caches": {"bytes": 0, "items": 0},
        }
        empty_result = {"totals": empty_totals, "total_bytes": 0, "total_items": 0}
        if json_mode:
            empty_result["records"] = []
        return empty_result

    try:
        # AC-3 (async-handler-discipline): `_run_all_phases` is a module-level
        # (not nested) plain `def` so the whole phase dispatch — including its
        # own bare `sweep_scratch(...)` os.walk-reaching call — is reached ONLY
        # through this single `asyncio.to_thread` hop, never via a closure the
        # gate's one-level indirection scan would otherwise walk into as if it
        # were still directly in `_run_handler`'s body.
        with collect_unwritable() as unwritable, kept_scope(repo_root_override) as kept:
            totals = await asyncio.to_thread(
                _run_all_phases,
                class_, apply, json_mode, quiet, days, scratch_age_days,
                projects_root, file_history_root, handoffs_dir, log_path,
                repo_root_override, parent_roots, whitelist, settings_home,
                emit_fn, projects_size_cap_gib, size_cap_mtime_floor_hours,
            )
    finally:
        release_lock(lock_dir)

    total_bytes = totals.pop("_grand_total_bytes")
    total_items = totals.pop("_grand_total_items")

    result = {
        "totals": totals,
        "total_bytes": total_bytes,
        "total_items": total_items,
    }
    if json_mode:
        result["records"] = records
    if unwritable:
        result["log_unwritable"] = unwritable
    if kept.rows:
        result["kept_runs_unmatched"] = kept.rows
    return result
