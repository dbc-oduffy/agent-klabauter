"""
coordinator_core.session.claims — Python engine port of the CLAIMS module of
the coordinator session hub (Port of: coordinator-session.sh, DoE e34f2484,
2026-07-22).

The claim primitives were deliberately NOT extracted to a ``lib/session/``
sub-module by T0-decompose — they live in the MAIN bash file — so this is the
faithful port of that in-file cluster: the atomic mkdir-based claim/takeover/
release/clear machinery for concurrent ``/pickup`` and plan-execution race
detection, plus the touched.txt self-attribution helpers.

This is a PURE IN-PROCESS LIBRARY, not an IPC op — it self-registers nothing,
touches none of the shared op-registry files, and is imported directly by
sibling modules and (in a LATER chunk) by the native op wrappers. The bash
callers (pickup / execute-plan / workstream-complete SKILL.md, handoff) are a
SEPARATE repoint chunk, NOT rewired here.

TWO DISTINCT DISCIPLINES the claim layer routes through (both in liveness.py):
    - claim TAKEOVER / clear / reap ask the LIVENESS question — is the HOLDER
      still alive? — via ``liveness.claim_holder_live`` (the claim dir's OWN
      metadata, NEVER the caller's pid/sid). One rule, shared with the reaper
      and the memo sweep (single-liveness-key invariant, D5/pcore-03).
    - release / plan re-entrancy ask the IDENTITY question — am I the recorded
      holder? — via ``liveness.claim_held_by_me`` with a PRE-RESOLVED my_sid
      (the two-call TOCTOU re-read keys both reads off ONE identity).

Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292 § T4a-g1
Spec backlinks (original claim contracts):
    archive/specs/2026-06/2026-06-17-foreign-cwd-pickup-hardening.md § C1;
    archive/specs/2026-06/2026-06-17-concurrent-pickup-guard-sid-regression.md § C1;
    archive/specs/2026-06/2026-06-21-memo-pickup-claim-lock-and-routed-plan-reconcile.md § C1;
    docs/plans/2026-06-26-cs-claim-plan-execution-lock.md § C1;
    docs/plans/2026-06-30-claim-clear-liveness-gate.md § C2;
    docs/plans/2026-07-02-ceremony-as-pipeline-v1-session-state-co.md § C3
Recipe: scratch/subagent-sandbox/bash-to-python-engine-migration/
recipe-t4a-coordinator-session-hub.md § claims.py

Negative-spec:
    - The claim dir is BASENAME-ONLY, NEVER sid-namespaced. All sessions
      sharing a ``<root>`` contend for ONE lock per artifact; that shared-path
      mkdir IS the same-machine concurrent-pickup guard (DR-110). It was
      sid-namespaced until 2026-06-17, which silently defeated the guard once
      Claude Code moved to per-session CLAUDE_CODE_SESSION_ID. Do NOT
      re-namespace.
    - On EEXIST, evaluate liveness against the HOLDER's OWN metadata via
      ``liveness.claim_holder_live`` — NEVER against my pid/sid. Do NOT
      hand-roll a ``held_sid == sid`` string compare — that reintroduces the
      per-session bug and skips the session_id-vs-legacy-pid discrimination +
      internal TOCTOU re-read of ``liveness.claim_held_by_me``.
    - The re-entrant self-claim branch applies to every class: a claim whose
      recorded session is this session's own is held, never taken over as
      stale (the brief-phase PID is transient).
    - Do NOT re-port ``cs_reap_stale_claims`` (already native ->
      ``ops/session/reap.py``) nor the RETIRED review-claim helpers.
    - Do NOT call ``cs_claim_artifact`` (this ``claim_artifact``) from a hook
      subprocess — the recorded pid is the CALLER's ``os.getpid()``, which
      MUST be a long-lived process (skill/interactive shell); a hook subshell
      exits within seconds and its claim reads immediately dead to the reaper.
    - The ``brief``-stage lease (``claim_stage``/``brief_lease_expired``) is
      the ONLY path on which a LIVE holder's claim is takeable. Do NOT extend
      that override to ``apply``-stage claims: an apply-stage claim is backed
      by a landed frontmatter stamp and real mutation, and its only takeover
      route stays the holder-is-dead one.

C2 ADDITION (docs/plans/2026-08-16-trace-a-claim-back-to-its-session.md,
chunk C2): ``claim_artifact`` fires ``claim_neighbours.find_neighbours`` on
every SUCCESSFUL plan/handoff claim and prints an advisory stderr line
naming any live peer session pointed at the same files — the discovery
moment the plan exists for. ADVISORY ONLY, and this is the acceptance
criterion, not a style note (AC4): no gate, no pause, no prompt, nothing
here can turn a successful claim into a failed one. ``_report_claim_
neighbours`` swallows every exception itself, so a raising neighbour check
degrades to no report, never to a propagated error — see that function's
own docstring. Read this module's own excision history one file over
(``coordinator_core/ops/ceremony/scoped_git_commit.py``'s module docstring,
"Sink-side ownership enforcement"): a mechanism that hard-denied on this
same advisory claim signal was removed twice (2026-08-08 cost, 2026-08-13
hard-denial). This is reporting, never gating, by construction — no branch
here reads ``_report_claim_neighbours``'s outcome to decide anything.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, List, Optional, Tuple, Union

from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.module_load_lock import held_during_load
from coordinator_core.session import claim_index
from coordinator_core.session import claim_neighbours
from coordinator_core.session import core
from coordinator_core.session import liveness
from coordinator_core.session.output_tree_layout import flat_rel, is_month_dir, locate
from coordinator_core.session import path_dialect
from coordinator_core.session import scope
from coordinator_core.session import shape
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import HUB_NAME, hub_for_common
from coordinator_core import request_cwd


# ---------------------------------------------------------------------------
# Shared DR-084 lifecycle accessor loader (coordinator/bin/lib/handoff_lifecycle.py)
#
# Single exported loader for the frontmatter-level claimed_by/consumed_by
# dual-read accessor — distinct from this module's own mkdir-lock claim
# primitives above (artifact-first: given a path, who holds the mkdir lock).
# This is the session-first counterpart's shared dependency: given a session
# id, which handoff's claimed_by/consumed_by field names it — consumed by
# ``coordinator_core.ops.handoff_author_fork`` and
# ``coordinator_core.ops.session.resolve_chain_terminal_disposition``, both
# of which previously carried independent copies of this importlib-load
# boilerplate. The accessor file lives outside the ``coordinator_core``
# package (under the sibling ``coordinator/bin/lib/`` tree), so it cannot be
# a plain ``import`` — it must be loaded by file path via ``importlib``.
# ---------------------------------------------------------------------------

# Generator-provenance declaration (coordinator_core/ops/generator_census). Every write in this
# module (claim-dir pid/session_id/claimed_at/stage files, touched.txt appends,
# stamped markers) targets `.coordinator-local/coordinator-sessions/<sid>/...` --
# session-hub state, never a tracked repo artifact.
GENERATES = []

_HANDOFF_LIFECYCLE_ACCESSOR_PATH = (
    Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "lib" / "handoff_lifecycle.py"
)

_handoff_lifecycle_cache: Optional[ModuleType] = None


def handoff_lifecycle() -> ModuleType:
    """Load (once) the shared DR-084 lifecycle accessor module and cache it.

    Fail-loud when the accessor file is absent: a tree without it is a broken
    install, and falling back to a local dual-read would be exactly the
    second raw read site the single-accessor guard exists to forbid.

    The check-cache/register/exec sequence runs under `module_load_lock.
    held_during_load(module_name)` so a second concurrent caller (warm
    engine, shared threads) blocks on the first's `exec_module` rather than
    racing it over the same `sys.modules[module_name]` slot — see that
    module's docstring for the half-executed-module hazard this closes.
    """
    global _handoff_lifecycle_cache
    if _handoff_lifecycle_cache is not None:
        return _handoff_lifecycle_cache
    if not _HANDOFF_LIFECYCLE_ACCESSOR_PATH.is_file():
        raise RuntimeError(
            "coordinator_core.session.claims.handoff_lifecycle: shared DR-084 "
            f"accessor missing at {_HANDOFF_LIFECYCLE_ACCESSOR_PATH} — cannot "
            "resolve claim holders without the single shared lifecycle read "
            "site (never inline a dual-read here)"
        )
    module_name = "_agent_klabauter_handoff_lifecycle_accessor"
    with held_during_load(module_name):
        if _handoff_lifecycle_cache is not None:
            return _handoff_lifecycle_cache
        spec = importlib.util.spec_from_file_location(
            module_name, _HANDOFF_LIFECYCLE_ACCESSOR_PATH
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(
                "coordinator_core.session.claims.handoff_lifecycle: importlib "
                f"could not build a spec for {_HANDOFF_LIFECYCLE_ACCESSOR_PATH}"
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
        _handoff_lifecycle_cache = module
        return module


# ---------------------------------------------------------------------------
# touched.txt append primitive
# ---------------------------------------------------------------------------


#: Same sub-second, bounded acquire timeout ``scope.touch()`` uses for its own
#: ``touched.txt`` append lock (C2/C6, docs/plans/2026-08-14-cli-authored-
#: writes-get-claimed.md) — deliberately shared, not independently re-tuned,
#: since both writers target the same class of file under the same
#: silent-failure contract (see ``atomic_dedup_append``'s docstring).
_ATOMIC_DEDUP_APPEND_LOCK_TIMEOUT_SECS = scope._ATOMIC_APPEND_LOCK_TIMEOUT_SECS


def _atomic_dedup_append_lock_anchor(touched: str) -> Optional[Path]:
    """Derive the ``held_lock`` ``anchor_root`` for a ``touched.txt`` path,
    from the path's own on-disk position — this function has no ``cwd``/
    ``root`` parameter of its own (unlike ``scope.touch()``), so it cannot
    take the anchor as an argument the way that sibling writer does.

    ``touched`` is always ``.coordinator-local/coordinator-sessions/<sid>/
    touched.txt`` (``core.session_dir`` / ``core.sessions_dir``), so its
    THIRD parent is the git common dir itself: ``parents[0]`` = the ``<sid>``
    directory, ``parents[1]`` = ``coordinator-sessions``, ``parents[2]`` =
    the git common dir (named ``.git`` for every non-bare, non-worktree-
    private layout this hub uses). The sidecar directory is
    ``_lock_dir_path(anchor_root)`` (``<checkout>/.coordinator-local/locks``
    for a ``.git`` common dir) — passing that
    common dir's PARENT (the repo/worktree root) as ``anchor_root`` re-
    derives the identical common dir, landing this writer in the SAME lock
    sidecar ``scope.touch()`` uses when it is called with ``root or cwd``
    equal to this same repo root, and the same sidecar
    ``hooks/track_touched_files.py::_append_locked`` reaches via
    ``locked_rmw(repo_root=...)`` (``_lock_dir_path`` and ``_lock_dir`` both
    resolve through ``git_common_dir`` for the same anchor) — all THREE
    ``touched.txt`` writers now key off one namespace for the same target
    path.

    Returns ``None`` when ``touched`` does not have the expected shape
    (fewer than three parents, or the third parent is not literally named
    ``.git`` — a test fixture writing to an ad-hoc temp path, for instance)
    so the caller can fall back to the unlocked append rather than passing a
    nonsense anchor into ``held_lock``.

    ASYMMETRY WITH ``scope.touch()`` (Review: coordinatorcode-reviewer-
    feb6d8e8 Finding 1): the "all THREE writers key off one namespace" claim
    above holds only when the git common dir's basename is literally
    ``.git`` — this helper does pure string arithmetic and never spawns
    ``git`` (the governing plan's Anti-scope forbids adding a second git
    spawn here; ``held_lock`` already spawns one internally via
    ``git_common_dir``). ``scope.touch()`` instead resolves its anchor via
    an actual ``git rev-parse --git-common-dir`` call, which is correct for
    a bare repo or a relocated ``GIT_COMMON_DIR`` — shapes where the common
    dir exists but is not named ``.git``. In exactly that (narrow, not
    encountered in this hub's actual layouts) case, this helper returns
    ``None`` and ``atomic_dedup_append`` silently degrades to the pre-C6
    UNLOCKED append while ``scope.touch()`` in the same process/repo would
    still correctly lock. Not fixed here — see the finding's rationale.
    """
    p = Path(os.path.abspath(touched))
    parents = p.parents
    if len(parents) < 4:
        return None
    if parents[1].name != HUB_NAME or parents[2].name != ".coordinator-local":
        return None
    return parents[3]


def _common_dir_of_hub(hub: Path) -> Path:
    """Inverse of ``hub_for_common``: the git common dir a session hub belongs to."""
    if hub.parent.name == ".coordinator-local":
        return hub.parent.parent / ".git"
    return hub.parent


def canonical_claim_entry(entry: str) -> Optional[str]:
    """Fold ``entry`` into the ONE ``touched.txt`` path dialect, or return
    ``None`` when it is STILL absolute afterwards — the writer-side twin of
    the reader's ``claim_index._normalize_key``, sharing the SAME
    subprocess-free canonicalizer (``path_dialect.canonicalize_relative_path``)
    so writer and reader cannot drift.

    This is deliberately the TAIL of ``scope.normalize_touch_path`` — strip a
    Windows extended-length prefix, canonicalize separators + ``normpath``,
    then re-test absoluteness — reusing that module's own
    ``_strip_extended_length_prefix`` / ``_is_absolute`` rather than growing a
    second absoluteness dialect here. ``\\\\server\\share`` is caught because
    canonicalization turns it into ``//server/share``, which the shared
    ``_ABSOLUTE_RE`` matches; the raw backslash form does not.

    Negative spec — why this is NOT a call to ``scope.normalize_touch_path``:
    that function RELATIVIZES an absolute path, and pays a ``git ls-files``
    spawn to do it whenever its five-clause zero-spawn guard declines (which
    an out-of-worktree path always does — ``relpath`` across drive letters
    raises before the guard can pass). This function is on the per-claim write
    path, which is budgeted at ZERO spawns, so it refuses an absolute entry
    instead of buying a normalization with a process. A caller holding an
    absolute path and wanting it relativized must call :func:`self_claim`,
    which owns that spawn deliberately.

    Negative spec — a relative entry that escapes the worktree (``../x``) is
    returned unchanged, not rejected: ``normalize_touch_path``'s relative arm
    accepts it too, and diverging here would be exactly the second dialect
    this function exists to prevent. Containment is a separate verdict and
    belongs to whoever needs it, not to the canonicalizer.

    Empty input returns ``None`` — ``posixpath.normpath("")`` is ``"."``, and
    claiming the repo root is never what an empty argument meant.
    """
    if not entry:
        return None
    canonical = path_dialect.canonicalize_relative_path(
        scope._strip_extended_length_prefix(entry)
    )
    if scope._is_absolute(canonical):
        return None
    return canonical


def atomic_dedup_append(touched: str, entry: str) -> bool:
    """Port of ``cs_atomic_dedup_append <touched-file> <new-entry>`` (786-801),
    made EVENT-AWARE (EM ratification 2026-08-03, plan
    ``2026-08-03-scope-guard-peer-claim-release.md`` § EM ratification item 2,
    chunk C1g) — the SECOND ``touched.txt`` writer (reached from
    ``self_claim`` and, via ``js_bridge_cli``, from
    ``coordinator/lib/coordinator_session.py::claim_path``) now joins
    ``scope.touch()``'s event-log dialect instead of appending a bare,
    unstamped line.

    REACHABILITY, RE-DERIVED 2026-08-26 — BOTH callers named above are gone,
    and this function appears to have NO live caller at all. ``self_claim``
    was migrated onto ``touch_record.append_event`` by C6 (``d3eef7976``) and
    no longer comes here. The ``claim_path`` route is a chain of dead links:
    this function's only in-tree caller is
    ``js_bridge_cli._cmd_claim_path``; that command's only caller is
    ``coordinator_session.py::claim_path``; and ``claim_path`` has no caller
    outside its own tests. Its intended consumer was the Node shim
    ``coordinator/lib/coordinator_session.js``, deleted 2026-07-27 along with
    ``coordinator/bin/refresh-queries.js`` — see ``js_bridge_cli``'s own
    docstring, which states plainly that its JS-shim description is
    "historical provenance for the port, not a live pointer".

    This matters beyond bookkeeping: AC9 of
    ``docs/plans/2026-08-25-the-legacy-touch-record-is-retired-by-repointing-
    its-writers.md`` RETAINED the legacy union read in ``scope.py`` on the
    stated grounds that THIS function is a reachable old-dialect writer. That
    justification does not hold. The union is still needed, for reasons that
    are real, measured, and unrelated — see
    ``scope.py :: _read_touch_record_as_legacy_lines``.

    NOT deleted here, deliberately: this is a CLI entrypoint surface, and
    "no caller found in four trees" is strong evidence but not proof against
    an out-of-tree consumer. Deleting it is a decision with its own blast
    radius, not a tidy-up to ride along with a docstring correction. Anyone
    taking that on: the requirement to name first is "does anything still need
    a CLI claim-path seam at all", not "can this function be removed".

    Append-only write (the fix for the T21 lost-update race: the prior
    mktemp+sort+mv pattern let N concurrent writers each read-then-overwrite,
    so the last mv won and earlier distinct-path merges were silently
    dropped). Still pure append — NO mktemp, NO mv: that RMW-rewrite ban
    stays absolute (T21's hazard is real and this function exists to kill
    it). A LOCKED append is a different shape from RMW-rewrite and is
    explicitly PERMITTED here (C6, docs/plans/2026-08-14-cli-authored-
    writes-get-claimed.md — see below): it still never reads the file back
    in order to rewrite it, so it cannot reintroduce the last-mv-wins race.

    C6 MEASUREMENT (docs/plans/2026-08-14-cli-authored-writes-get-claimed.md
    § C6): this writer shares C2's loss defect, and worse — N concurrent
    processes each appending a unique path via this function, unlocked, lost
    roughly a quarter to a half of the declared entries across repeated
    120-write runs on this box (Windows, spawn-based multiprocessing;
    C2 measured ~4.2% for the sibling ``scope.touch()`` writer under a
    thread-based harness — the two harnesses are not directly comparable,
    but both are unambiguously nonzero loss, not the zero the prior prose
    asserted). NO corruption was observed at any rate; the interleaved
    ``open(..., "a")`` writes never appeared truncated, byte-mixed, or
    torn — writes were CLEANLY LOST (an entire declared line simply absent
    from the final file), not corrupted. "Windows NTFS (Git Bash) serializes
    concurrent appends without corruption" is therefore true as written and
    was, before this measurement, read as license for a no-lock design it
    does not actually support: serialization-without-corruption at the byte
    level does not imply no writes are dropped, and this and C2's
    measurement both refute that implication directly. Because the defect is
    shared, the fix is shared: this function now wraps its dedup-scan+append
    region in ``held_lock`` (see below), the same primitive, same anchor
    resolution, same bounded timeout, same fail-open contract as C2's fix to
    ``scope.touch()`` — not a bespoke lock design for this second writer.

    ``entry`` is a bare PATH, never a whole event line, and it is folded
    through :func:`canonical_claim_entry` before anything else — the same
    dialect the reader (``claim_index._normalize_key``) compares against.
    An entry that is STILL ABSOLUTE after that fold is REFUSED: no line is
    written, an advisory stderr line names the path, and the return stays
    ``True`` (this function's silent-failure contract is unchanged).

    That refusal closes a REACHABLE hole. Until 2026-08-21 this primitive
    normalized nothing, and its second caller
    (``js_bridge_cli._cmd_claim_path``, reached by a Node/JS caller shelling
    out to ``claim-path``) forwarded its argument verbatim -- so an absolute
    path handed to that caller became an absolute claim key here. Such an
    entry can never dedup-match, never satisfy an ownership lookup, and never
    appear in a commit set: it is a claim that protects nothing while reading
    as a claim.

    It is a FORWARD GUARD, not a repair, and the distinction is load-bearing
    because the baton that commissioned this fix asserted otherwise. Census
    2026-08-21, across every ledger in this repo: exactly TWO verb-line
    entries are non-relative, both in ARCHIVED ledgers, both the same
    ``\\tmp\\probe_crlf.py`` test probe. This function writes
    ``scope.format_touch_event("T", entry)``, so everything it has ever
    written is verb-prefixed -- it has never poisoned a live ledger.

    What DOES sit in the ledgers is a different shape from a different,
    UNIDENTIFIED writer: 199 verb-LESS lines across 10 live ledgers (plus 351
    archived), in four dialects -- ``../``-prefixed, bare-relative, and
    absolute with single and doubled backslashes. Those are invisible to the
    current reader, which skips any line not matching ``<T|R> <ts> <path>``
    (``claim_index._last_verb_per_path``), so they are inert rather than
    harmful. Nothing here closes them, and the writer that produced them is
    still unfound. Do not read this docstring as having retired that.

    Negative spec — why REFUSE and not RELATIVIZE. Relativizing an absolute
    path means ``scope.normalize_touch_path``, which pays a ``git ls-files``
    spawn on exactly the inputs at issue (see
    :func:`canonical_claim_entry`), and this write path is budgeted at zero
    spawns. Negative spec — why refuse and not RECORD-AND-WARN: recording it
    is what produced the 33 entries; the reader has no correct relative form
    to recover, so the entry is dead data either way and a visible refusal
    beats an invisible dud. The refusal is loud on stderr precisely because
    a silently dropped claim is a path nobody is protecting. A caller that
    genuinely holds an absolute path and wants it claimed calls
    :func:`self_claim`, which resolves and relativizes it (and skips on the
    same still-absolute condition, fail-open — this is that contract, one
    layer down, not a new one).

    Two steps:
      1. Fast-exit if ``entry`` is already CLAIMED — i.e. the LAST event recorded for
         that path (via ``scope.parse_touch_event``, the single shared
         parser — no second dialect) is already ``T``. This subsumes the old
         whole-line ``grep -qxF`` dedup: a legacy bare-line record for
         ``entry`` parses to ``('T', None, entry)`` (§ ``parse_touch_event``
         fail-safe), so a path whose only record is a bare line is already
         CLAIMED and a ``self_claim`` for it correctly no-ops here too — no
         redundant append, no second dialect for the legacy corpus. Reading
         the file to decide whether to append is fine; rewriting it is not
         (this pass never writes back).
      2. Single-line append of ``scope.format_touch_event("T", entry)``. A
         single ``write()`` call of this size is atomic on a POSIX
         ``O_APPEND`` file — the governing bound is the kernel's own
         write-size limit (``SSIZE_MAX`` on Linux/POSIX), NOT ``PIPE_BUF``
         (a pipe/FIFO constant with no defined role in regular-file
         ``O_APPEND`` atomicity — the previous citation named the wrong
         authority for a directionally-correct claim). True CROSS-PROCESS
         atomicity of that single write additionally requires Linux >= 3.14.
         Windows NTFS (Git Bash) serializes concurrent appends WITHOUT
         CORRUPTION — but, per the C6 measurement above, WITH LOSS: this is
         a claim about byte-level tearing, not about every writer's line
         surviving, and must not be read as the latter.

    Silent-failure contract: ALWAYS returns True (bash ``return 0`` on every
    path), so an advisory hook never blocks tool calls. A missing/unreadable
    file simply falls through to the append; an append that itself fails
    (OSError) is swallowed and still reports success. The lock below shares
    this contract exactly: a failed/timed-out/unavailable acquire degrades
    to the unlocked append rather than raising or blocking the caller.

    ``touched`` and ``entry`` are REQUIRED (bash ``${1:?}`` / ``${2:?}``) —
    an empty value raises ValueError.

    Locking (C6, docs/plans/2026-08-14-cli-authored-writes-get-claimed.md):
    the dedup-scan+append region below is wrapped in
    :func:`coordinator_core.locked_write.held_lock` whenever an anchor can
    be derived from ``touched`` (see ``_atomic_dedup_append_lock_anchor``),
    with the same bounded sub-second timeout ``scope.touch()`` uses
    (``_ATOMIC_DEDUP_APPEND_LOCK_TIMEOUT_SECS``). Fails open — no derivable
    anchor, ``LockTimeout``, ``RuntimeError`` (no lock backend), ``ValueError``
    (``held_lock``'s own precondition), or ``OSError`` (e.g. from
    ``held_lock``'s own release path, ``_plat_unlock``/``os.close``) all
    degrade to the pre-C6 unlocked scan+append rather than raising or
    blocking the silent-failure-contract caller — EXCEPT that a scan+append
    that already ran inside the ``with`` block is never re-run a second
    time: see ``appended_locked`` in the implementation below (Review:
    coordinatorcode-reviewer-feb6d8e8 Finding 4).
    """
    if not touched:
        raise ValueError("touched-file required")
    if not entry:
        raise ValueError("new-entry required")

    canonical = canonical_claim_entry(entry)
    if canonical is None:
        print(
            f"coordinator-session: claim entry {entry!r} is absolute — not "
            f"recorded; pass a repo-relative path or use self_claim()",
            file=sys.stderr,
        )
        return True
    entry = canonical

    def _dedup_scan_and_append() -> None:
        # Fast-exit: is the LAST event recorded for this path already 'T'?
        # Non-atomic read is fine — a false negative just falls through to
        # the append, where a duplicate T event may land (harmless: still
        # CLAIMED, and cleaned at next consumption-time dedup). Both the
        # read and the append MUST be inside the same lock scope when
        # locked — reading last-event state and appending as two unguarded
        # steps races the dedup DECISION even with an atomic append.
        #
        # Mirrors
        # scope.touch()'s reversed-scan-and-break: only entry's own last
        # event is ever needed, so scan backward and stop at the first
        # match rather than building a Dict[str, str] over every distinct
        # path in the file.
        already_claimed = False
        try:
            with open(touched, encoding="utf-8") as fh:
                lines = fh.readlines()
            for line in reversed(lines):
                stripped = line.rstrip("\n")
                if not stripped:
                    continue
                verb, _ts, path = scope.parse_touch_event(stripped)
                if path == entry:
                    already_claimed = verb == "T"
                    break
        except OSError:
            pass  # file missing / unreadable -> fall through to append
        if already_claimed:
            return

        try:
            with open(touched, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(scope.format_touch_event("T", entry) + "\n")
        except OSError:
            return  # silent-failure contract — never block the caller

    # The closure above
    # has no return value: this outer function's own contract is
    # unconditional ``return True`` on every path (bash ``return 0`` on
    # every path, see docstring's "Silent-failure contract"), regardless of
    # whether the scan+append actually appended, no-opped on dedup, or
    # swallowed an OSError. A future reader must not "restore" a bool
    # propagation that was never part of this function's contract.
    anchor = _atomic_dedup_append_lock_anchor(touched)
    appended_locked = False
    if anchor is not None:
        try:
            with held_lock(
                Path(os.path.abspath(touched)),
                anchor_root=anchor,
                timeout=_ATOMIC_DEDUP_APPEND_LOCK_TIMEOUT_SECS,
            ):
                # This
                # flag is set INSIDE the `with` block, immediately after the
                # scan+append returns, not after the `with` statement exits.
                # An exception raised by held_lock's own RELEASE path
                # (_plat_unlock/os.close, surfaced from the `with` statement
                # AFTER the append already succeeded) is caught by the
                # `except` below, but by then appended_locked is already
                # True, so the fallback branch does not re-run the
                # scan+append a second time against an already-appended
                # file.
                _dedup_scan_and_append()
                appended_locked = True
        except (LockTimeout, OSError, RuntimeError, ValueError):
            pass
    if not appended_locked:
        _dedup_scan_and_append()
    return True


# ---------------------------------------------------------------------------
# THE claim primitive + class wrappers
# ---------------------------------------------------------------------------


#: The two stages a claim dir can be in. ``apply`` is the historical (and
#: only) shape: a claim backed by a landed frontmatter stamp, takeable only
#: when its holder reads dead. ``brief`` is the pre-work reservation
#: ``pickup_assemble.brief`` takes so the read-verify-draft window between
#: `brief` and `apply` is no longer unguarded — it carries a wall-clock
#: lease (below) precisely because nothing durable backs it yet.
CLAIM_STAGE_BRIEF = "brief"
CLAIM_STAGE_APPLY = "apply"

#: How long a `brief`-stage claim survives, measured from the LAST brief of
#: that artifact by its holder (``touch_brief_claim`` refreshes it), before
#: any session may take it regardless of holder liveness. Env override:
#: COORDINATOR_BRIEF_CLAIM_LEASE_MINUTES.
#:
#: WHY A LEASE AT ALL. The dead-holder takeover path cannot bound this case:
#: ``liveness.session_live``'s Layer 1 is PPID-authoritative and does NOT
#: consult recency once ``stable_pid`` plus a birth witness are present, so a
#: session that briefs an artifact and walks away — without exiting — holds
#: the lock for its entire lifetime.
#:
#: WHY FOUR HOURS, AND NOT THE 30 THAT ``CLAIM_STALE_AFTER_MINUTES`` USES.
#: The two constants answer different questions and must not be aliased. The
#: cost of this one being too SHORT is severe and is the exact bug the
#: brief-stage claim exists to fix: a lease that elapses while its holder is
#: still verifying hands the artifact to a second session, and both then do
#: the work and both ship the external side effect. The cost of it being too
#: LONG is mild — a reservation nobody is advancing blocks a pickup, which
#: ``drop`` clears in one command, and which the DEAD-holder path reclaims
#: immediately anyway, lease or no lease. The lease is therefore load-bearing
#: only for a LIVE holder, where erring long is close to free.
#:
#: Sized against this box's load norm (docs/wiki/machine-load-norm.md: 50-70
#: concurrent LLMs, two dozen EMs as the floor): the brief-to-apply window
#: legitimately contains reading the artifact, verifying its claims against
#: HEAD, a dispatched subagent or two, and a test run — each of which is a
#: slow op here, not a hung one. Measured dispatches on this surface run past
#: 30 minutes routinely, so a 30-minute lease would expire mid-verification
#: as the NORMAL case. Four hours clears that with margin while still
#: bounding an abandoned reservation inside a working day.
def _dead_holder_record_dir(held_sid: str, cwd: Optional[str] = None) -> Optional[str]:
    """The directory holding ``held_sid``'s touch record, looked up in the LIVE
    session tree first and then in ``.archive/``.

    The archive leg is the point. A session that dies with uncommitted work is
    archived to ``<sessions>/.archive/<sid>-<date>/`` with its record complete
    and correctly written -- and every claim/liveness surface queries only the
    live tree, so that session reads as AUTHORLESS rather than as DEAD. The
    record is fine; the query was wrong. See the fourth variant in
    ``state/bug-backlog/2026-08-26-a-pickup-inherits-a-baton-but-not-its-pl-
    1e91b4881518.yaml``, where a peer read "no directory" as "no trace at all"
    and held its own overlapping chunk waiting for an owner that had died hours
    earlier.

    Returns ``None`` (never raises) when ``held_sid`` is empty or no record
    directory resolves in either location -- lookup-fail, not an error.
    """
    if not held_sid:
        return None
    live = core.session_dir(held_sid, cwd)
    if live and os.path.isdir(live):
        return live
    # Archive leg delegated to `core.archived_session_dir` -- the same
    # anchored `^<sid>-YYYY-MM-DD$` basename match this function used to
    # duplicate inline. See that function's docstring for why it lives in
    # `core.py` rather than here.
    return core.archived_session_dir(held_sid, cwd)


def _warn_dead_holder_residue(
    class_: str, basename: str, held_sid: str, cwd: Optional[str] = None
) -> None:
    """Print, on stderr, the paths a dead claim-holder left DIRTY in the tree,
    immediately before its claim is taken over. Advisory only -- this never
    blocks or alters the takeover, which is correct: the holder IS dead and the
    claim IS stale.

    What it closes is the conflation underneath that correctness. "The holder is
    dead" and "the work is free" are different facts, and every takeover path
    reported them as one verdict -- so a taker was told a plan was free while a
    successor session was mid-execution on it, and fired a second authorized
    workflow over the same twelve chunks. Detection was never missing; it was
    pointed at a corpse and said nothing about what the corpse was holding.

    Fail-OPEN at every step (an unresolvable record dir, an unreadable
    record): the takeover proceeds silently, exactly as before. This is a
    message, and a message that raises would be worse than no message. The
    git step is no longer silent (P014-C3): a degraded read prints a
    degraded-evidence line instead of silently reading as clean; the
    record-dir and record-read steps still fail open.

    ONE git spawn, on the takeover path only -- which is rare by construction
    (it requires a dead holder) and already the slow path. Nothing here runs on
    a claim that is granted or refused normally.
    """
    try:
        record_dir = _dead_holder_record_dir(held_sid, cwd)
        if not record_dir:
            return
        sink = os.path.join(record_dir, "touch-record.jsonl")
        claimed, _ok = _read_holder_claims(sink)
        if not claimed:
            return
        # One check, not a redundant pair: the parent-basename test is a strict
        # subset of this one for every path `_dead_holder_record_dir` can build,
        # and a defensive-looking `or` that can never fire independently reads as
        # covering a case that does not exist (reviewer P-nit).
        archived = (os.sep + ".archive" + os.sep) in record_dir
        archived_suffix = (
            f" — holder record found in .archive/, not the live tree" if archived else ""
        )

        from coordinator_core.session.session_facts import _dirty_paths as _producer_dirty_paths

        worktree_root = Path(cwd) if cwd else Path(request_cwd.current())
        result = _producer_dirty_paths(worktree_root, keep_rename_source=True)
        if result["degraded"]:
            claimed_sorted = sorted(claimed)
            shown = ", ".join(repr(p) for p in claimed_sorted[:5])
            more = f" (+{len(claimed_sorted) - 5} more)" if len(claimed_sorted) > 5 else ""
            evidence = result["evidence"].splitlines()[0]
            print(
                f"cs_claim_{class_}: {basename}'s dead holder (session "
                f"{held_sid or '?'}) claimed {len(claimed_sorted)} path(s): "
                f"{shown}{more}. git status failed ({evidence}), so whether "
                f"they are uncommitted is unknown. Read those paths before "
                f"writing them" + archived_suffix + ".",
                file=sys.stderr,
            )
            return
        dirty = result["value"]["paths"]
        residue = sorted(claimed & dirty)
        if not residue:
            return
        shown = ", ".join(repr(p) for p in residue[:5])
        more = f" (+{len(residue) - 5} more)" if len(residue) > 5 else ""
        print(
            f"cs_claim_{class_}: {basename}'s dead holder (session "
            f"{held_sid or '?'}) left {len(residue)} uncommitted path(s) in the "
            f"tree: {shown}{more}. The claim is stale and is being taken over; "
            f"the WORK is not necessarily free. Read those paths before writing "
            f"them, and check for a successor session that picked this up"
            + archived_suffix
            + ".",
            file=sys.stderr,
        )
    except Exception:
        return


def _read_holder_claims(sink_path: str) -> Tuple[set, bool]:
    """``(paths this sink still claims, read_ok)`` -- the raw last-verb-wins
    fold, with NO liveness filter.

    Deliberately not ``touch_record.project_live_claims``: that keeps only
    claims whose session is still live, and this caller's holder is dead by
    construction, so the shared seam would return an empty set every time. The
    dead holder's claims are exactly what is wanted here.
    """
    claims, degraded, _reasons = touch_record._read_stream_claims(sink_path)
    return (
        {p for p, event in claims.items() if event.verb == touch_record.VERB_TOUCH},
        not degraded,
    )


BRIEF_CLAIM_LEASE_MINUTES = int(
    os.environ.get("COORDINATOR_BRIEF_CLAIM_LEASE_MINUTES", "240")
)


def _write_claim_meta(
    claim_dir: Path,
    sid: str,
    stage: str = CLAIM_STAGE_APPLY,
    takeover: Optional[dict] = None,
) -> None:
    """Write the ``pid`` / ``session_id`` / ``claimed_at`` / ``stage`` metadata
    files into a freshly-mkdir'd claim dir. ``pid`` is ``os.getpid()`` — the
    CALLER's pid, which MUST be long-lived (see module negative-spec).

    ``takeover`` (C3, DR-205 (c)): when ``None`` (the default), writes exactly
    the four files above, byte-for-byte, so the byte-parity ``shape.py``'s
    lock writer cites is untouched. When set (a dict with
    ``taken_from_session_id``, ``takeover_evidence``, ``justification``),
    also writes three more one-field-per-file entries in the claim dir's
    existing plain-text layout, each readable through ``_read_claim_field``.
    The taking session and its claim time are already covered by
    ``session_id``/``claimed_at`` above and are not duplicated here.
    """
    (claim_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8", newline="\n")
    (claim_dir / "session_id").write_text(f"{sid}\n", encoding="utf-8", newline="\n")
    (claim_dir / "claimed_at").write_text(f"{core.now_iso()}\n", encoding="utf-8", newline="\n")
    (claim_dir / "stage").write_text(f"{stage}\n", encoding="utf-8", newline="\n")
    if takeover is not None:
        (claim_dir / "taken_from_session_id").write_text(
            f"{takeover.get('taken_from_session_id', '')}\n", encoding="utf-8", newline="\n"
        )
        (claim_dir / "takeover_evidence").write_text(
            f"{takeover.get('takeover_evidence', '')}\n", encoding="utf-8", newline="\n"
        )
        (claim_dir / "justification").write_text(
            f"{takeover.get('justification', '')}\n", encoding="utf-8", newline="\n"
        )


def claim_stage(claim_dir: Union[str, Path]) -> str:
    """The stage of an existing claim dir — ``brief`` or ``apply``.

    A dir with NO ``stage`` file reads ``apply``: every claim written before
    the two-stage split, and every claim written by a caller that never asked
    for a brief-stage reservation, keeps exactly its historical semantics. An
    unrecognized value reads ``apply`` for the same reason — an unreadable
    stage must never be the thing that makes a live holder's claim takeable.
    """
    raw = _read_claim_field(Path(claim_dir), "stage")
    return CLAIM_STAGE_BRIEF if raw == CLAIM_STAGE_BRIEF else CLAIM_STAGE_APPLY


def claim_age_minutes(claim_dir: Union[str, Path]) -> Optional[int]:
    """Minutes since the claim dir's ``claimed_at``, or ``None`` when that file
    is missing or unparseable. An unreadable timestamp is an evidence gap —
    never fabricated as fresh or as expired."""
    raw = _read_claim_field(Path(claim_dir), "claimed_at")
    if not raw:
        return None
    claimed_epoch = core.iso_to_epoch(raw)
    if claimed_epoch <= 0:
        return None
    elapsed = core.now_epoch() - claimed_epoch
    return (elapsed if elapsed > 0 else 0) // 60


def stamp_plan_claim_fired(claim_dir: Union[str, Path]) -> bool:
    """Record "this plan fired just now" as ``last_fired_at`` in its plan claim
    dir. A separate file, because ``claimed_at`` is write-once ordering
    evidence; ``claimed_plan.plan_claim_is_active`` reads it. False when the
    stamp could not be written; never raises."""
    try:
        (Path(claim_dir) / "last_fired_at").write_text(
            f"{core.now_iso()}\n", encoding="utf-8", newline="\n"
        )
    except OSError:
        return False
    return True


def brief_lease_expired(claim_dir: Union[str, Path]) -> bool:
    """True iff ``claim_dir`` holds a ``brief``-stage claim whose lease has
    elapsed — the one condition under which a LIVE holder's claim is takeable.

    False for every ``apply``-stage claim (those follow the dead-holder rule
    alone), and False when ``claimed_at`` is unreadable: an evidence gap is
    not evidence of expiry, so the conservative answer is "still held".
    """
    if claim_stage(claim_dir) != CLAIM_STAGE_BRIEF:
        return False
    age = claim_age_minutes(claim_dir)
    if age is None:
        return False
    return age > BRIEF_CLAIM_LEASE_MINUTES


def _claim_base(class_: str, baton_repo_root: str, cwd: Optional[str]) -> Optional[str]:
    """Resolve the ``<...>/coordinator-sessions`` base for a claim.

    Baton-repo mode (arg present) fails LOUD on an unresolvable root rather
    than silently writing the lock into the wrong (cwd) repo — returns None
    after emitting the diagnostic. Legacy (absent) mode resolves the cwd repo's
    sessions dir; None when not in a git repo.
    """
    if baton_repo_root:
        if not (Path(baton_repo_root) / ".git").is_dir():
            print(
                f"cs_claim_{class_}: baton repo root <{baton_repo_root}> is not a git repo",
                file=sys.stderr,
            )
            return None
        return str(hub_for_common(Path(baton_repo_root) / ".git"))
    base = core.sessions_dir(cwd)
    if not base:
        return None
    return base


def claim_dir_for(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> Optional[Path]:
    """Resolve the on-disk claim directory (``<base>/<class>-claims/
    <basename>``) a classed claim of this shape lives at — the SAME
    base+claim_dir arithmetic ``clear_claim_if_dead`` performs before it
    applies its own liveness gate, exposed as a public seam so a caller that
    only needs to know WHERE a claim would live (never whether one is
    live, or how to interpret its absence) does not have to re-derive the
    join by hand.

    Fail-open: returns ``None`` on ANY resolution failure (bad/absent baton
    root, unresolvable sessions dir, or any other exception), never raises.
    A caller that must distinguish WHY resolution failed — a bad baton root
    (loud refusal) from an absent sessions dir (idempotent no-op) — runs its
    own check before calling this, as ``clear_claim_if_dead`` does; this
    function collapses both into the same ``None`` because it makes no
    claim about what either failure should mean to its caller.
    """
    try:
        if baton_repo_root:
            if not (Path(baton_repo_root) / ".git").is_dir():
                return None
            base = str(hub_for_common(Path(baton_repo_root) / ".git"))
        else:
            base = core.sessions_dir(cwd)
        if not base:
            return None
        return Path(base) / f"{class_}-claims" / basename
    except Exception:  # noqa: BLE001 - fail-open resolution helper, see docstring
        return None


#: Repo-relative artifact-path templates for the two claim classes
#: ``claim_neighbours`` knows how to resolve a file set for (its own
#: ``_CLAIM_CLASS_TO_PATH_FMT``, re-derived here rather than imported — that
#: dict is private to that module, and this is the same "private copy below
#: a public seam" layering call ``claim_neighbours._SCOPE_ENTRY_RE``'s own
#: comment names for its relationship to ``pickup_assemble.holder_evidence``).
#: ``memo`` is deliberately absent — ``claim_neighbours`` never resolves a
#: memo's file set (see its module docstring), so a memo claim fires no
#: neighbour report at all, by construction, not by an extra branch here.
_CLAIM_REPORT_PATH_FMT = {
    "plan": lambda basename: f"docs/plans/{basename}.md",
    "handoff": lambda basename: f"state/handoffs/{basename}",
}


def _format_claim_neighbour_report(
    class_: str, basename: str, result: claim_neighbours.ClaimNeighboursResult
) -> Optional[str]:
    """Render ``result`` into the one stderr line ``_report_claim_
    neighbours`` prints, or ``None`` when nothing is worth telling the
    claiming session.

    Status-first (mirrors ``claim_neighbours``'s own contract): an
    ``UNRESOLVABLE`` file set and a ``RESOLVED`` result with an empty
    ``neighbours`` list are BOTH silent here — neither is the positive
    "someone else is on your files" fact this report exists to surface, and
    printing on either would be exactly the narration the message register
    (``docs/wiki/guard-messaging.md`` § Register) rules out: noise on every
    claim, not a fact worth stating. A caller that wants the UNRESOLVABLE-
    vs-empty distinction itself reads ``ClaimNeighboursResult.status``
    directly (``claim_neighbours.find_neighbours``, e.g. via the CLI in
    C4) — this function never collapses that distinction, it just never
    routes it to stderr at claim time.

    One line per neighbour, register-conforming: WHAT HAPPENED (a live
    peer session, its artifact, the overlapping paths) stated once, no
    repetition, no reassurance, no apology, no override key.
    """
    if result.status != claim_neighbours.RESOLVED or not result.neighbours:
        return None
    lines = []
    for neighbour in result.neighbours:
        artifact = neighbour.artifact_path or "no claimed artifact on record"
        paths = ", ".join(neighbour.overlapping_paths) or "(no path detail)"
        lines.append(
            f"cs_claim_{class_}: {basename} overlaps session "
            f"{neighbour.session_id}'s {artifact} on {paths} — reconcile if "
            "you're both editing"
        )
    return "\n".join(lines)


def _report_claim_neighbours(class_: str, basename: str, cwd: Optional[str]) -> None:
    """Advisory-only (AC4): fire ``claim_neighbours.find_neighbours`` for the
    artifact ``claim_artifact`` just successfully claimed, and print the
    result to stderr. NEVER raises and NEVER returns a value a caller could
    branch on — this is a side effect, not a decision, so there is nothing
    here for a future edit to accidentally gate on.

    Every failure mode degrades to no report: an unsupported claim class
    (``_CLAIM_REPORT_PATH_FMT`` has no entry — memo, or a future class this
    module hasn't been taught), a ``find_neighbours`` call that itself
    raises (it shouldn't, per its own never-raises contract, but this
    function does not trust that contract with the caller's successful
    claim), or a formatting/print failure. The broad ``except Exception``
    here is deliberate, not a lint violation to narrow later — an advisory
    report must never fail the claim it accompanies.
    """
    try:
        path_fmt = _CLAIM_REPORT_PATH_FMT.get(class_)
        if path_fmt is None:
            return
        artifact_path = path_fmt(basename)
        root = core.git_root(cwd)
        if root:
            artifact_path = locate(root, artifact_path)
        result = claim_neighbours.find_neighbours(artifact_path, cwd=cwd)
        message = _format_claim_neighbour_report(class_, basename, result)
        if message:
            print(message, file=sys.stderr)
    except Exception:  # noqa: BLE001 -- advisory-only, must never fail the claim
        return


def _report_warm_uncarried_resolve(site: str) -> None:
    """P026-C4 (docs/plans/2026-09-07-a-claim-is-written-twice-and-nothing-
    compares-them.md), AC10's report-only half. ``core.resolve_session_id``
    degrades to the ambient env ladder under a warm-served request that
    carried nothing, which inside a resident server names whoever SPAWNED
    the process rather than the session being served
    (``core.carried_session_id``'s own docstring) -- a plausible, silently
    wrong holder. This reports that condition at the call site; it never
    refuses and never changes ``sid``. Non-gating by construction: nothing
    here is checked by a caller. C5 converts the five acquire-side sites in
    ``session/claims.py`` to refuse via ``core.attributable_session_id``;
    the three release/reap sites here and the four comparison sites in
    ``pickup_assemble/__init__.py`` (AC16) keep ``resolve_session_id``
    permanently -- see AC10's release/reap rule.
    """
    if core.in_warm_served_request() and not core.carried_session_id():
        print(
            f"claims.{site}: warm-served request carried no session identity "
            f"-- resolve_session_id fell back to the ambient env ladder "
            f"(report-only, not refused)",
            file=sys.stderr,
        )


def _recency_liveness_basis(held_sid: str, cwd: Optional[str]) -> str:
    """The ``recency-window*`` basis when ``held_sid`` is live ONLY by session
    recency (no process-identity witness), else ``""``. Never raises."""
    try:
        verdict = liveness.session_verdict(held_sid, cwd=cwd)
    except Exception as exc:
        print(f"claims: _recency_liveness_basis probe failed for {held_sid}: {exc!r}", file=sys.stderr)
        return ""
    if verdict is not None and verdict[0] and str(verdict[1]).startswith("recency-window"):
        return str(verdict[1])
    return ""


def _granted_handover(
    class_: str,
    basename: str,
    baton_repo_root: str,
    cwd: Optional[str],
    held_sid: str,
) -> bool:
    """True iff ``pickup_brief.compute_claim_grant`` grants this live holder's
    claim as a lineage handover (verdict ``granted``, holder live, not self).
    Handoff/memo classes only; fails closed (False) on any error so a real
    concurrent holder still warns."""
    if class_ not in ("handoff", "memo"):
        return False
    try:
        from coordinator_core import pickup_brief
        from coordinator_core.git import repo_root as _repo_root_mod

        top = _repo_root_mod.show_toplevel(baton_repo_root or cwd)
        if not top:
            return False
        root = Path(top)
        artifact = pickup_brief.resolve_artifact(basename, root)
        grant = pickup_brief.compute_claim_grant(
            root, class_, basename, artifact["path"], cwd=str(root),
            fm=artifact.get("frontmatter") or {},
        )
    except Exception as exc:
        print(
            f"claims: _granted_handover failed closed for {class_}/{basename}: {exc!r}",
            file=sys.stderr,
        )
        return False
    return bool(
        grant.get("verdict") == "granted"
        and grant.get("holder") == held_sid
        and grant.get("holder_live") is True
        and not grant.get("held_by_self")
    )


def _fleet_memo_claim() -> ModuleType:
    """The fleet claim module, imported on first use (it pulls the box and host registries)."""
    from coordinator_core.session import fleet_memo_claim

    return fleet_memo_claim


def _fleet_repo_root(baton_repo_root: str, cwd: Optional[str]) -> str:
    """The git root a memo's fleet claim ref is read from: the baton repo, else the cwd repo; "" when neither resolves."""
    if baton_repo_root:
        return baton_repo_root
    from coordinator_core.ops.ceremony.git_native import _git

    res = _git(["rev-parse", "--show-toplevel"], cwd=cwd or request_cwd.current(), timeout=15.0)
    return res.stdout.strip() if res.ok else ""


def _fleet_release(held: bool, basename: str, repo_root: str, sid: str) -> None:
    """Drop a fleet claim this call took when the box-local claim then refused."""
    if held and repo_root:
        _fleet_memo_claim().release(basename, repo_root, sid)


def claim_artifact(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
    stage: str = CLAIM_STAGE_APPLY,
) -> bool:
    """Port of ``cs_claim_artifact <class> <basename> [baton_repo_root]`` (864-962).

    THE atomic mkdir-based claim primitive for concurrent ``/pickup`` race
    detection, shared by the handoff/memo/plan classes (thin wrappers below).
    ``class_`` selects the claims subdir (``<class>-claims``) and the log
    prefix. Returns True on a successful (or re-entrant) claim, False on a
    live-holder collision, an unresolvable session id, a bad baton root, or a
    failed stale-takeover mkdir.

    Claim directory: ``<base>/<class>-claims/<basename>/`` — BASENAME-ONLY,
    NOT sid-namespaced (the shared-path mkdir IS the same-machine concurrent-
    pickup guard, DR-110 — do NOT re-namespace; see module negative-spec).

    ``baton_repo_root`` (optional): the git repo that OWNS the baton being
    picked up. When supplied, the claim lives under that repo's ``.git`` so two
    concurrent ``/pickup`` sessions of the SAME baton contest the same mkdir
    regardless of cwd (foreign-cwd pickup of a ``~/.claude`` baton). A
    SUPPLIED-but-non-git root FAILS LOUD (detect-then-fail-loud, never a silent
    cwd fallback). Only the lock LOCATION follows the baton — session-id
    resolution stays anchored to the running (cwd) session (the sentinel is
    written into the cwd session's ``.git`` by session-init, never the baton).

    On success: atomic ``os.mkdir`` then write pid/session_id/claimed_at inside
    the claim dir. Every success path (fresh claim, plan-class re-entrant
    self-claim, stale takeover) then fires ``_report_claim_neighbours``
    (C2, module docstring) — advisory-only, never affects this return value.

    On EEXIST — liveness is evaluated against the HOLDER (the claim dir's OWN
    metadata via ``liveness.claim_holder_live``), NEVER the caller:
      - Re-entrant branch FIRST, for every class: if the recorded holder
        session is this session's own (``liveness.claim_held_by_me`` or any
        ``core.session_env_candidates()`` value), return True immediately
        (re-entrant success, row class additionally touches its lease). The
        holder's recorded PID may be a dead transient spawn (pickup brief
        phase), so liveness must not be consulted for one's own claim.
      - Live holder -> failure (concurrent /pickup detected), UNLESS the
        existing claim is an EXPIRED ``brief``-stage lease (``brief_lease_
        expired``) — a reservation whose holder never came back to apply it.
        That one case falls through to the takeover branch below.
      - Dead / >30-min-idle holder -> ``rm -rf`` + re-mkdir takeover (the
        atomic rm+mkdir is itself the race guard: a peer that re-claims between
        them makes our mkdir fail).
      - Legacy pid-only claim dir (no session_id file) -> ``liveness.
        claim_holder_live`` falls back to the ephemeral-pid test.

    Four takeability inputs feed this ladder, only three of them ACTED ON
    inside it: liveness (``liveness.claim_holder_live``); ``brief_lease_
    expired``; staleness past ``pickup_assemble.CLAIM_STALE_AFTER_MINUTES``
    (folded into the dead/idle-holder takeover branch above). The fourth,
    relinquishment, is evidence a holder is done even though it may still be
    live — this ladder never acts on it; a live-holder refusal instead names
    ``take_over_claim`` (module docstring, DR-205) as the separate, fail-loud
    route a caller with relinquishment evidence takes.

    ``stage`` selects what is being taken. ``apply`` (the default, and what
    every pre-existing caller gets) is the durable claim backed by a landed
    frontmatter stamp. ``brief`` is ``pickup_assemble.brief``'s pre-work
    reservation, which self-expires after ``BRIEF_CLAIM_LEASE_MINUTES`` — see
    that constant's docstring for why liveness alone cannot bound it.
    Promotion ``brief`` -> ``apply`` is ``promote_claim_stage``, never a
    second ``claim_artifact`` call (handoff/memo reject a same-session
    re-claim by design).

    ``class_`` / ``basename`` are REQUIRED (bash ``${1:?}`` / ``${2:?}``) —
    empty raises ValueError.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    # `artifact` is releasable and clearable but NOT claimable, and it is
    # refused here by name rather than left to fail downstream.
    #
    # `release_artifact` and `clear_claim_if_dead` both early-route this class
    # to the path-touch plane (see `ARTIFACT_CLASS_PATH`). There is no claim
    # side to route to, deliberately: a touch-claim is RECORDED BY TOUCHING
    # the path (`claim_index.commit_set`), never declared ahead of one, so
    # there is no primitive here to widen onto and adding one would let a
    # session assert a touch it has not made.
    #
    # What happened without this branch: an artifact-class basename IS a
    # repo-relative path, so `claims_dir / basename` carried directory
    # components whose parents do not exist under `artifact-claims/`, and the
    # atomic mkdir raised FileNotFoundError. The generic OSError handler below
    # then printed its standard advice -- "if it looks like a path, pass the
    # basename alone" -- which is correct for handoff/memo/plan and exactly
    # WRONG here, where a path is the documented input. A caller following it
    # would strip the path down to a basename and claim a DIFFERENT key, in
    # the wrong plane, and be told it succeeded.
    if class_ == ARTIFACT_CLASS_PATH:
        print(
            f"cs_claim_{class_}: the '{ARTIFACT_CLASS_PATH}' class is not "
            f"claimable -- it is the path-touch plane, where a claim is "
            f"recorded by touching the path, not declared in advance. "
            f"Nothing was claimed. This class is valid on release-artifact "
            f"and clear-claim-if-dead, which is how a path claim "
            f"who-claims-path reports gets released. To claim a RECORD, pass "
            f"handoff, memo, plan, or row (a queue row path).",
            file=sys.stderr,
        )
        return False

    if class_ == ROW_CLAIM_CLASS:
        basename = row_claim_key(basename)
        stage = CLAIM_STAGE_BRIEF

    # Canonical 4-tier resolution; sid is a property of the running (cwd)
    # session — only the lock LOCATION follows the baton. Empty -> FAIL LOUD.
    # AC10 verdict: acquire-side (writes a durable claim record) -- kept for
    # now and reported (P026-C4, report-only); P026-C5 hardens this call to
    # `core.attributable_session_id`, which refuses instead of reporting.
    sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("claim_artifact")
    if not sid:
        print(
            f"cs_claim_{class_}: session id unresolvable under concurrency — "
            f"run: export CLAUDE_SESSION_ID=<harness-id>",
            file=sys.stderr,
        )
        return False

    base = _claim_base(class_, baton_repo_root, cwd)
    if base is None:
        return False

    claims_dir = Path(base) / f"{class_}-claims"
    claim_dir = claims_dir / basename

    fleet_held = False
    fleet_root = ""
    if class_ == "memo":
        fleet_root = _fleet_repo_root(baton_repo_root, cwd)
        if fleet_root:
            verdict = _fleet_memo_claim().acquire(basename, fleet_root, sid)
            if not verdict.admitted:
                print(_fleet_memo_claim().refusal_text(verdict, basename), file=sys.stderr)
                return False
            if verdict.fleet_check != "performed":
                print(
                    f"cs_claim_memo: fleet claim check {verdict.fleet_check}; "
                    f"admitted on the box-local claim only",
                    file=sys.stderr,
                )
            fleet_held = verdict.created

    try:
        return _claim_local_section(
            class_, basename, baton_repo_root, cwd, sid, stage, claim_dir, claims_dir,
            fleet_held, fleet_root,
        )
    except BaseException:
        _fleet_release(fleet_held, basename, fleet_root, sid)
        raise


def _claim_local_section(
    class_: str,
    basename: str,
    baton_repo_root: str,
    cwd: Optional[str],
    sid: str,
    stage: str,
    claim_dir: Path,
    claims_dir: Path,
    fleet_held: bool,
    fleet_root: str,
) -> bool:
    """Box-local half of ``claim_artifact``; every refusal return releases a held fleet claim."""
    try:
        # Judged, not overlooked: ``<class>-claims/`` is a claim namespace
        # under the hub, not a session dir — the session-id-named thing here
        # is the ``session_id`` FILE inside the claim dir, and the caller's
        # own session directory is constructed by whoever serves that session
        # (core.ensure_session), never by the claim primitive.
        claims_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # mkdir -p ... 2>/dev/null || true

    # Attempt atomic mkdir. ANY failure (EEXIST or otherwise) falls through to
    # the EEXIST-inspection path, exactly as the bash `if mkdir ...; then` /
    # fall-through structure does.
    created = False
    try:
        os.mkdir(claim_dir)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        # NOT EEXIST -- the claim dir could not be created for a reason that
        # says nothing about who holds the claim. Falling through to the
        # EEXIST-inspection path here (the shape this ported from bash, where
        # the distinction did not exist) reads an absent dir's metadata as
        # empty, concludes "session ?, PID ? not live", and announces a stale
        # takeover of a claim it never looked at. Worse than the wrong message:
        # if the missing parent that caused this happens to exist on a later
        # call, the takeover's re-mkdir SUCCEEDS at the wrong key and returns a
        # phantom claim while the real one sits untouched elsewhere -- a
        # mutual-exclusion hole in the one primitive whose whole job is mutual
        # exclusion (DR-110). Fail loud, name the errno, and claim nothing.
        # Commonest trigger: a caller passing a repo-relative PATH where the
        # signature takes a BASENAME, so `claim_dir` carries directory
        # components whose parents do not exist under `<class>-claims/`.
        print(
            f"cs_claim_{class_}: cannot create claim dir for {basename!r} — "
            f"{exc.__class__.__name__}: {exc.strerror or exc}. This is not a "
            f"contended claim; nothing was claimed and no holder was inspected. "
            f"If {basename!r} looks like a path, pass the basename alone.",
            file=sys.stderr,
        )
        _fleet_release(fleet_held, basename, fleet_root, sid)
        return False
    if created:
        _write_claim_meta(claim_dir, sid, stage)
        _report_claim_neighbours(class_, basename, cwd)
        return True

    # ---- EEXIST — inspect the existing claim (holder's OWN metadata) ----
    held_pid = _read_claim_field(claim_dir, "pid")
    held_sid = _read_claim_field(claim_dir, "session_id")

    # invariant: re-entrant self-claim (EVERY CLASS) runs BEFORE the liveness
    # branch; the recorded PID of one's own claim may be a dead transient.
    #
    # ``sid`` is the TOP-precedence identity this call resolved (``core.
    # resolve_session_id`` — COORDINATOR_SESSION_ID > CLAUDE_SESSION_ID >
    # CLAUDE_CODE_SESSION_ID). A cloud session's harness does not always
    # populate the SAME subset of those three vars on every subprocess spawn
    # (a hook-triggered claim vs a skill-triggered claim vs a bash-tool
    # claim can each see a different slice of the same session's own env) —
    # so the claim WRITTEN earlier may be keyed on a LOWER-precedence var's
    # value while THIS call's ``sid`` resolves to a DIFFERENT, HIGHER-
    # precedence var that happens to also be set now. Both values are this
    # session's own — comparing only the single top-precedence one is
    # exactly the "which env var is read at claim time vs check time"
    # disagreement class ``SESSION_ENV_PRECEDENCE``'s own docstring names
    # (core.py) for a sibling guard, reproduced here. Accept a match against
    # ANY currently-set tier, not just ``sid``, before falling through to
    # the live-holder refusal — this never widens WHO can self-claim (every
    # candidate is still read out of THIS process's own environment, never a
    # peer's), it only stops the ladder's own precedence order from
    # rejecting this session's own earlier claim.
    held_by_self = bool(
        liveness.claim_held_by_me(str(claim_dir), sid, cwd)
        or (held_sid and held_sid in core.session_env_candidates())
    )
    if held_by_self and class_ == ROW_CLAIM_CLASS:
        touch_brief_claim(class_, basename, baton_repo_root, cwd)
        return True
    if held_by_self:
        _report_claim_neighbours(class_, basename, cwd)
        return True

    lease_expired = brief_lease_expired(claim_dir)

    if liveness.claim_holder_live(str(claim_dir), cwd) and not lease_expired:
        if held_sid and _granted_handover(class_, basename, baton_repo_root, cwd, held_sid):
            _fleet_release(fleet_held, basename, fleet_root, sid)
            return False
        live_pid = ""
        recency_basis = ""
        if held_sid:
            holder_sdir = core.session_dir(held_sid, cwd)
            if holder_sdir:
                live_pid = core.read_meta_field(holder_sdir, "stable_pid")
            if not live_pid:
                recency_basis = _recency_liveness_basis(held_sid, cwd)
        if live_pid:
            pid_clause = f"live PID {live_pid} (session registry stable_pid)"
        elif not held_sid:
            # Legacy pid-only claim dir (no session_id file): the True verdict
            # we're inside this branch FOR came from claim_holder_live's own
            # fallback -- core.pid_alive(held_pid), the SAME pid printed here.
            # Liveness of held_pid IS confirmed (that's why we're here); what's
            # UNCONFIRMED is only the registry stable_pid cross-check, which
            # doesn't apply to a session_id-less dir. "not confirmed live"
            # would flatly contradict the branch we're in -- distinct wording
            # for the two distinct unknowns (19ac2abf fixed this message once
            # already; conflating them again is the same defect class).
            pid_clause = f"live PID {held_pid or '?'} (confirmed via legacy pid-liveness check, no session registry entry)"
        elif recency_basis:
            pid_clause = (
                f"live by session recency ({recency_basis}); recorded-at-claim-time "
                f"PID {held_pid or '?'} is not the liveness signal"
            )
        else:
            pid_clause = f"recorded-at-claim-time PID {held_pid or '?'} (not confirmed live)"
        takeover_clause = (
            f", or, if that session has handed this off, session-claim-cli "
            f"take-over-claim plan {basename} --justification <why>"
            if class_ == "plan"
            else f"; the holder frees it with release-artifact row <row path>"
            if class_ == ROW_CLAIM_CLASS
            else ""
        )
        print(
            f"cs_claim_{class_}: {basename} held by session {held_sid or '?'} "
            f"— {pid_clause} — concurrent /pickup detected; reconcile with that "
            f"session, or run clear-claim-if-dead once it exits"
            f"{takeover_clause}",
            file=sys.stderr,
        )
        _fleet_release(fleet_held, basename, fleet_root, sid)
        return False

    # Holder is dead / >30-min idle, or holds an expired brief-stage lease —
    # either way the claim is stale; take over.
    _warn_dead_holder_residue(class_, basename, held_sid, cwd)
    if lease_expired:
        print(
            f"cs_claim_{class_}: expired brief-stage claim on {basename} (session "
            f"{held_sid or '?'} reserved it {claim_age_minutes(claim_dir)}m ago and "
            f"never applied, lease is {BRIEF_CLAIM_LEASE_MINUTES}m) — taking over",
            file=sys.stderr,
        )
    else:
        print(
            f"cs_claim_{class_}: stale claim on {basename} (session {held_sid or '?'}, "
            f"PID {held_pid or '?'} not live) — taking over",
            file=sys.stderr,
        )
    shutil.rmtree(claim_dir, ignore_errors=True)
    try:
        os.mkdir(claim_dir)
    except OSError:
        print(
            f"cs_claim_{class_}: failed to create claim dir for {basename} "
            f"after stale takeover",
            file=sys.stderr,
        )
        _fleet_release(fleet_held, basename, fleet_root, sid)
        return False
    _write_claim_meta(claim_dir, sid, stage)
    _report_claim_neighbours(class_, basename, cwd)
    return True


def touch_brief_claim(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """Refresh the lease on a ``brief``-stage claim THIS session holds, by
    rewriting ``claimed_at`` to now. Returns True when the lease was
    refreshed, False on every other path.

    This is what makes the lease measure "time since the holder last looked at
    this artifact" rather than "time since the holder first briefed it". A
    re-brief is evidence of active work, so a session still circling an
    artifact never loses it to the lease no matter how long the whole
    brief-to-apply window runs.

    Scoped to ``brief`` stage and to a self-held claim: an ``apply``-stage
    claim has no lease to refresh, and refreshing a peer's ``claimed_at``
    would extend a reservation this session has no business extending.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    # AC10 verdict: acquire-side (refreshes a lease on a durable claim record)
    # -- kept for now and reported (P026-C4, report-only); P026-C5 hardens
    # this call to `core.attributable_session_id`.
    sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("touch_brief_claim")
    if not sid:
        return False
    base = _claim_base(class_, baton_repo_root, cwd)
    if base is None:
        return False

    claim_dir = Path(base) / f"{class_}-claims" / basename
    if not claim_dir.is_dir():
        return False
    if not liveness.claim_held_by_me(str(claim_dir), sid, cwd):
        return False
    if claim_stage(claim_dir) != CLAIM_STAGE_BRIEF:
        return False
    try:
        (claim_dir / "claimed_at").write_text(f"{core.now_iso()}\n", encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def promote_claim_stage(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """Promote a claim THIS session holds from ``brief`` stage to ``apply``
    stage — the moment the pre-work reservation becomes a durable claim.

    Returns True when the stage file now reads ``apply`` for a claim this
    session holds, False on every other path (no claim dir, held by someone
    else, unresolvable session id or base, write failure). A no-op success for
    a claim already at ``apply`` stage, so ``apply`` may call it
    unconditionally.

    Deliberately NOT a second ``claim_artifact`` call: handoff and memo REJECT
    a same-session re-claim by design (module negative-spec), so the only
    correct way to change the stage of a claim already held is to rewrite the
    one file. ``claimed_at`` is left alone — it records when this session took
    the lock, which is still true, and the dead-holder settling window that
    reads it is safe to have measure from the earlier instant.

    Never touches a claim held by a DIFFERENT session, live or dead: promoting
    someone else's reservation would hand them a lease-free claim they never
    asked for.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    # AC10 verdict: acquire-side (promotes a claim to the durable apply
    # stage) -- kept for now and reported (P026-C4, report-only); P026-C5
    # hardens this call to `core.attributable_session_id`.
    sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("promote_claim_stage")
    if not sid:
        return False
    base = _claim_base(class_, baton_repo_root, cwd)
    if base is None:
        return False

    claim_dir = Path(base) / f"{class_}-claims" / basename
    if not claim_dir.is_dir():
        return False
    if not liveness.claim_held_by_me(str(claim_dir), sid, cwd):
        return False
    if claim_stage(claim_dir) == CLAIM_STAGE_APPLY:
        return True
    try:
        (claim_dir / "stage").write_text(f"{CLAIM_STAGE_APPLY}\n", encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def demote_claim_stage_to_brief(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """The inverse of ``promote_claim_stage``: hand an ``apply``-stage claim
    THIS session holds back to ``brief`` stage, and with it back to the
    ``brief_lease_expired`` lease it was promoted out of.

    WHY THIS EXISTS (state/bug-backlog/2026-08-26-a-halted-pickup-leaves-a-
    live-ledger-claim-on-a-peers-baton.yaml). ``pickup_assemble.apply``
    promotes UNCONDITIONALLY, before any directive runs — correctly, since a
    mid-mutation session must not have its claim taken out from under it. But
    a run that then halts at a judgment point, or whose stamp directive is
    refused, has mutated NOTHING while holding a lease-free claim for the
    rest of the session's life. On a handoff another session is carrying,
    that claim is what ``/workstream-complete``'s live-consume leg later
    reads as "this session consumed that baton" — it capped a peer's
    workstream and cost the capping session its own completion entry
    (2026-08-26, session 2f937280 vs. baton holder 24d63e82).

    A halted run is BY DEFINITION not mid-mutation, so the lease the
    promotion exists to suspend is exactly the right thing to give it back:
    demote, never release. The reservation itself survives — the EM answers
    the judgment point and re-runs ``apply``, which re-promotes — so this
    costs an abandoned pickup its indefinite hold and costs a live one
    nothing.

    Returns True when the stage file now reads ``brief`` for a claim this
    session holds, False on every other path (no claim dir, held by someone
    else, unresolvable session id or base, write failure). A no-op success
    for a claim already at ``brief`` stage, so a caller may call it
    unconditionally.

    Never touches a claim held by a DIFFERENT session, live or dead — same
    guard, and the same reason, as ``promote_claim_stage``: demoting
    somebody else's claim would strip a lease-free hold from a session that
    may be mid-mutation behind it.

    Negative-spec: does NOT clear the ``stamped`` marker, and callers must
    not demote a claim that carries one — a landed frontmatter stamp is a
    mutation, and handing its claim back to the lease is the harm this
    function exists to avoid, inverted. ``claim_stamped`` is the caller's
    gate; this function does not re-check it, so that the "did the stamp
    land" question keeps exactly one home.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    # AC10 verdict: acquire-side (demotes a claim, still a durable claim
    # record mutation) -- kept for now and reported (P026-C4, report-only);
    # P026-C5 hardens this call to `core.attributable_session_id`.
    sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("demote_claim_stage_to_brief")
    if not sid:
        return False
    base = _claim_base(class_, baton_repo_root, cwd)
    if base is None:
        return False

    claim_dir = Path(base) / f"{class_}-claims" / basename
    if not claim_dir.is_dir():
        return False
    if not liveness.claim_held_by_me(str(claim_dir), sid, cwd):
        return False
    if claim_stage(claim_dir) == CLAIM_STAGE_BRIEF:
        return True
    try:
        (claim_dir / "stage").write_text(f"{CLAIM_STAGE_BRIEF}\n", encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def mark_claim_stamped(claim_dir: Union[str, Path]) -> bool:
    """Record that the frontmatter stamp backing this claim actually LANDED —
    a durable ``stamped`` marker file, written ONLY after the caller confirms
    a genuinely successful mutation (e.g. ``archive_stamp.cs_claim_handoff``
    returning ok on its OWN post-write ``_validate_fm`` pass), never before.

    WHY THIS EXISTS (cross-repo/inbox/2026-08-13-coordinator-content-repo-em-pickup-
    already-satisfied-masks-a-refused-write.md): ``claim_stage`` reads
    ``apply`` the moment ``promote_claim_stage`` runs, which ``pickup_
    assemble.apply.apply`` does UNCONDITIONALLY, BEFORE the directives that
    might actually perform the frontmatter stamp execute. A directive whose
    stamp attempt then fails (e.g. a schema-violating frontmatter write
    refused loud by ``handoff_transition._claim``) leaves the claim dir at
    ``apply`` stage with NO stamp ever landed — so ``stage == apply`` is
    reachable state on both a landed AND a refused write and cannot answer
    "did the stamp land" by itself. This marker is the fact that can: it is
    written from the ONE call site that has already confirmed success, not
    inferred from a stage transition that fires unconditionally pre-attempt.

    Best-effort, mirroring ``promote_claim_stage``'s own bool-return
    contract: a write failure here must never fail a caller that has already
    done the real, successful work — returns False rather than raising, and
    the caller (``apply.py``'s ``_dispatch_archive_stamp_cli``) treats this as
    advisory, not directive-failing.

    Returns True when the marker is present (freshly written, or already
    there — idempotent), False on any OSError or on a missing claim dir.
    """
    claim_dir = Path(claim_dir)
    if not claim_dir.is_dir():
        return False
    try:
        (claim_dir / "stamped").write_text(f"{core.now_iso()}\n", encoding="utf-8", newline="\n")
    except OSError:
        return False
    return True


def claim_stamped(claim_dir: Union[str, Path]) -> bool:
    """True iff ``claim_dir`` carries the ``stamped`` marker ``mark_claim_
    stamped`` writes — i.e. a frontmatter stamp for this claim has been
    CONFIRMED to land, as distinct from ``claim_stage(claim_dir) ==
    CLAIM_STAGE_APPLY``, which is true from the moment the claim is promoted
    and says nothing about whether the stamp attempt that followed actually
    succeeded (see ``mark_claim_stamped``'s docstring for the incident this
    distinction closes).

    False for a missing claim dir, a missing marker file (including every
    claim dir written before this marker existed — back-compat is safe by
    construction here: ``d2`` simply re-emits as unsatisfied on such a claim,
    and ``handoff_transition._claim`` is idempotent at the full target state,
    so a redundant re-stamp is a no-op success, not a duplicate mutation),
    or an unreadable marker file.
    """
    return (Path(claim_dir) / "stamped").is_file()


class ClaimRelocationError(OSError):
    """Raised by ``relocate_artifact_claim`` when the physical directory move
    itself fails (permission denial, cross-volume ``EXDEV``, transient FS
    error) — distinct from a ``False`` return, which is reserved for a
    genuine destination-collision refusal (someone else already holds
    ``new_basename``) or an unresolvable claim base. A caller catching only
    the bool could not previously tell "someone else holds it" (retry is
    wrong; resolve the collision first) apart from "the move broke" (retry
    might just work) — this exception restores that distinction.

    The two failure modes were both a bare `False`
    return; separated so callers can discriminate collision from OS error.
    """


def relocate_artifact_claim(
    class_: str,
    old_basename: str,
    new_basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """THE sanctioned entrypoint for renaming a claimed artifact (handoff /
    memo / plan) on disk while it may be claimed — relocates the claim dir
    alongside the basename change, so the shared-path mkdir lock (module
    negative-spec, "BASENAME-ONLY, NEVER sid-namespaced") keeps tracking the
    SAME logical claim across a rename instead of orphaning under the
    vanished old name.

    THE DEFECT THIS CLOSES (state/bug-backlog/2026-08-10-two-sessions-held-
    one-baton-the-claim-di-1d9d62d1d8af.yaml): claim identity is basename-
    only and nothing relocated a claim dir when a handoff was renamed via a
    bare ``git mv`` — a peer then claimed the NEW basename cleanly (no claim
    dir sat there) while the original holder's claim sat live, invisible,
    under the OLD basename. Two sessions worked the same baton concurrently,
    and the fleet archival sweep's Check 4
    (``coordinator_core.ops.fleet.archive_handoffs._is_terminal``) also
    derives its liveness check from the artifact's CURRENT basename via
    ``coordinator_core.claim_state.handoff_claim_dir`` — so a claim orphaned
    by rename is invisible to it too, and archival proceeds unopposed against
    a live holder.

    Modeled on the two existing rename-plus-claim precedents named in the
    backlog's proposed_action — ``percolate/rewrite_basename.py``'s
    ``_do_rename`` (claim-aware rename, never silently drops a claim) and
    ``session/scope.py``'s ``relocate_touched_path`` (only act when
    something is actually claimed) — but structurally simpler than both:
    those two operate on a TOUCH-CLAIM append-only event log, where
    "relocating" means appending a new event. A claim dir here is a physical
    ``mkdir`` lock — one directory, holding pid/session_id/claimed_at/stage
    files — so relocating it is a physical directory move (``os.replace``,
    atomic on both POSIX and Windows NTFS when source and destination share
    a filesystem, which they always do here: both live under the SAME
    ``<base>/<class>-claims/`` parent), never an appended record.

    THIS FUNCTION DOES NOT RENAME THE ARTIFACT FILE ITSELF — callers (a
    ``git mv``, or any future rename tool built on top of this) perform the
    file move themselves and call this alongside it. Claim-dir identity and
    file identity are two independent filesystem objects with no cross-object
    atomicity available between them regardless of ordering, so callers may
    invoke this before or after the file rename; there is no unsafe ordering
    to warn about, only "call it, or the claim orphans."

    Returns:
      - True, no-op, when NO claim dir exists at ``old_basename`` — the
        common case (most renamed artifacts are unclaimed at rename time);
        nothing to relocate.
      - True on a successful relocation.
      - False when a DIFFERENT claim dir already exists at ``new_basename``
        — refuses to silently clobber or merge two claims; a destination
        collision is a genuine two-holder conflict the caller must resolve
        (e.g. via ``clear_claim_if_dead``) before renaming, not something
        this function may paper over.
      - False on an unresolvable claim base (bad baton root, not a git repo).
      - True (no-op) when ``old_basename == new_basename`` — nothing to do.

    Raises:
      - ``ClaimRelocationError`` (an ``OSError`` subclass) when the physical
        ``os.replace`` of the claim directory itself fails — permission
        denial, cross-volume ``EXDEV``, a transient FS error. Kept distinct
        from the ``False`` collision return: a collision needs the caller to
        resolve a two-holder conflict before renaming, while this needs
        either a retry or a surfaced failure — conflating the two under one
        falsy return left a caller unable to tell them apart.

    NEGATIVE-SPEC — the already-orphaned case (see backlog item's "already-
    orphaned case" discussion). This function does NOT scan for, detect, or
    adopt a PRE-EXISTING orphan left by a rename that happened before this
    entrypoint existed (e.g. the real incident's own orphaned
    ``handoff-claims/2026-08-10-untitled.md`` claim dir, still on disk at the
    time this was written). It only relocates a claim at the moment of ITS
    OWN invocation, for the rename ITS OWN caller is performing. Adopting a
    stale orphan would require matching an old basename to a current one by
    something other than an exact rename operation just performed (predecessor
    chain inspection, timing heuristics, or an operator's own judgment) — a
    materially different, riskier operation belonging to a separate
    reconciliation sweep, not this narrow rename-time relocator. Do NOT widen
    this function to do that matching.

    ``class_`` / ``old_basename`` / ``new_basename`` REQUIRED — empty raises
    ValueError, mirroring every other claim-dir primitive in this module.

    Spec backlink: state/bug-backlog/2026-08-10-two-sessions-held-one-baton-
    the-claim-di-1d9d62d1d8af.yaml proposed_action.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not old_basename:
        raise ValueError("old_basename required")
    if not new_basename:
        raise ValueError("new_basename required")

    if old_basename == new_basename:
        return True  # nothing to relocate

    base = _claim_base(class_, baton_repo_root, cwd)
    if base is None:
        return False

    claims_dir = Path(base) / f"{class_}-claims"
    old_claim_dir = claims_dir / old_basename
    new_claim_dir = claims_dir / new_basename

    if not old_claim_dir.is_dir():
        return True  # nothing claimed at the old name — nothing to relocate

    # TOCTOU window, accepted and named rather than
    # closed. Between this `exists()` check and the `os.replace` below, a
    # peer's `claim_artifact` could create a claim dir at `new_basename`; on
    # POSIX, `os.rename`/`os.replace` onto an existing EMPTY directory
    # succeeds silently, so the peer's brand-new claim would be silently
    # clobbered rather than refused. On Windows NTFS (this repo's first-class
    # platform) `os.replace` raises `FileExistsError`/`PermissionError` when
    # the destination directory already exists — `MoveFileExW` will not
    # replace an existing directory — so the peer's claim wins there: the
    # `except OSError` branch below fires and this call now raises
    # `ClaimRelocationError` instead of silently winning the race. The
    # platforms diverge in outcome (Windows: safe, raises; POSIX: unsafe,
    # silent clobber) rather than diverging in whether the window exists —
    # closing it fully would need an atomic "create-if-absent, else fail"
    # primitive this claim dir's plain-`mkdir` shape does not have. Narrow
    # window in practice: claim-dir creation is itself rare and
    # basename-targeted.
    if new_claim_dir.exists():
        print(
            f"cs_relocate_claim: refusing to relocate {old_basename!r} -> "
            f"{new_basename!r} — a claim already exists at the destination; "
            "resolve the collision (e.g. clear_claim_if_dead) before renaming",
            file=sys.stderr,
        )
        return False

    try:
        # Judged, not overlooked: the claim namespace, not a session dir (see
        # ``claim_artifact``'s own note on this same mkdir).
        claims_dir.mkdir(parents=True, exist_ok=True)
        os.replace(old_claim_dir, new_claim_dir)
    except OSError as exc:
        print(
            f"cs_relocate_claim: failed to relocate claim {old_basename!r} -> "
            f"{new_basename!r}: {exc}",
            file=sys.stderr,
        )
        raise ClaimRelocationError(
            f"failed to relocate claim {old_basename!r} -> {new_basename!r}: {exc}"
        ) from exc
    return True


def relocate_handoff_claim(
    old_basename: str,
    new_basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """Thin class-bound wrapper over ``relocate_artifact_claim("handoff",
    ...)`` — the parity addition matching ``claim_handoff``/``claim_memo``'s
    existing class-bound-wrapper convention. The one intended caller shape
    for the incident this closes: whatever performs a handoff rename (a
    ``git mv``, or a future dedicated rename tool) alongside the file move."""
    return relocate_artifact_claim("handoff", old_basename, new_basename, baton_repo_root, cwd=cwd)


def follow_handoff_claim(
    sid: str,
    old_basename: str,
    new_basename: str,
    cwd: Optional[str] = None,
) -> bool:
    """Move ``sid``'s handoff claim from ``old_basename`` onto
    ``new_basename`` -- the baton it just minted as the old one's successor --
    so ``list_claims_by_session(sid)`` names the live baton, not its
    superseded predecessor. Never touches a claim ``sid`` does not hold.

    True iff afterwards ``sid`` holds ``new_basename`` and no longer holds
    ``old_basename``. False (no mutation) when ``sid`` holds no claim on
    ``old_basename`` and none on ``new_basename`` either, when ``new_basename``
    is claimed by another session, or when the claim base is unresolvable.
    When ``sid`` already holds ``new_basename`` the stale ``old_basename``
    claim is dropped (and an absent ``old_basename`` is already converged).
    """
    if not (sid and old_basename and new_basename) or old_basename == new_basename:
        return False
    base = _claim_base("handoff", "", cwd)
    if base is None:
        return False
    claims_dir = Path(base) / "handoff-claims"
    old_dir = claims_dir / old_basename
    new_dir = claims_dir / new_basename
    if not old_dir.is_dir():
        # A replay after the move landed: converged, not a refusal.
        return new_dir.is_dir() and _read_claim_field(new_dir, "session_id") == sid
    if _read_claim_field(old_dir, "session_id") != sid:
        return False
    if new_dir.is_dir():
        if _read_claim_field(new_dir, "session_id") != sid:
            return False
        shutil.rmtree(old_dir, ignore_errors=True)
        return not old_dir.exists()
    return relocate_artifact_claim("handoff", old_basename, new_basename, "", cwd=cwd)


def _read_claim_field(claim_dir: Path, field: str) -> str:
    """Read a single-line claim metadata file (``pid`` / ``session_id``),
    stripped, or ``""`` if absent/unreadable (mirrors ``cat ... || echo ""``)."""
    try:
        return (claim_dir / field).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def claim_handoff(
    basename: str, baton_repo_root: str = "", cwd: Optional[str] = None
) -> bool:
    """Port of ``cs_claim_handoff <basename> [baton_repo_root]`` (970). Thin
    class-bound wrapper — a byte-for-byte 2-arg passthrough to
    ``claim_artifact("handoff", ...)`` preserving the existing call-site
    contract."""
    return claim_artifact("handoff", basename, baton_repo_root, cwd=cwd)


def claim_memo(
    basename: str, baton_repo_root: str = "", cwd: Optional[str] = None
) -> bool:
    """Port of ``cs_claim_memo <basename> [baton_repo_root]`` (971). Thin
    class-bound wrapper over ``claim_artifact("memo", ...)`` — the parity
    addition for memo-pickup (pickup SKILL.md Memo Branch M2.5)."""
    return claim_artifact("memo", basename, baton_repo_root, cwd=cwd)


def _read_scope_mode(plan_file: Path) -> str:
    """Read the ``scope_mode:`` frontmatter value from a plan file (first match),
    stripped of surrounding whitespace and ALL quote chars (mirrors the bash
    ``grep '^scope_mode:' | head -1 | sed ... | tr -d '"' | tr -d "'"``).
    Returns ``""`` on absence/read failure."""
    try:
        text = plan_file.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("scope_mode:"):
            val = line[len("scope_mode:"):].strip()
            return val.replace('"', "").replace("'", "")
    return ""


def _concurrent_executing_plan_overlaps(
    slug: str, root: str, cwd: Optional[str]
) -> List[Tuple[str, str, List[str]]]:
    """``(other_slug, holder_sid, overlapping_scope_entries)`` for every OTHER
    plan that is ``status: executing``, held by a LIVE session other than the
    caller, and whose ``scope:`` overlaps this plan's.

    Plan claims are per-slug, so two plans over one op each hold an
    uncontested claim, and the path-touch plane is silent until an executor
    has edited something. This is the one place both plans are visible before
    that. ``scope:`` overlap is the discriminator because a sizing's problem
    key (deliverable_id, slug) differs between two sizings of one op while
    the files the plans touch do not. One pass over ``plan-claims/`` (the
    live-claim corpus), one frontmatter read per live executing peer; never a
    ``docs/plans/`` walk. Degrades to ``[]`` on any read failure — advisory.
    """
    mine = claim_neighbours._read_frontmatter_dict(Path(root) / locate(root, f"docs/plans/{slug}.md"))
    scope_value = mine.get("scope") if mine else None
    if not isinstance(scope_value, list):
        return []
    my_scope = claim_neighbours._local_paths_from_scope(scope_value)
    if not my_scope:
        return []
    base = core.sessions_dir(cwd)
    if not base:
        return []
    my_sid = core.resolve_session_id(cwd)
    found: List[Tuple[str, str, List[str]]] = []
    try:
        entries = sorted(os.scandir(Path(base) / "plan-claims"), key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        if entry.name == slug or not entry.is_dir():
            continue
        holder = _read_claim_field(Path(entry.path), "session_id")
        if not holder or holder == my_sid:
            continue
        try:
            if not liveness.session_live(holder, cwd):
                continue
        except Exception:  # noqa: BLE001 -- advisory: an unreadable holder is skipped
            continue
        peer = claim_neighbours._read_frontmatter_dict(
            Path(root) / locate(root, f"docs/plans/{entry.name}.md")
        )
        if not peer or peer.get("status") != "executing":
            continue
        peer_scope_value = peer.get("scope")
        if not isinstance(peer_scope_value, list):
            continue
        peer_scope = claim_neighbours._local_paths_from_scope(peer_scope_value)
        shared = sorted(
            {
                a
                for a in my_scope
                for b in peer_scope
                if a == b or a.startswith(b + "/") or b.startswith(a + "/")
            }
        )
        if shared:
            found.append((entry.name, holder, shared))
    return found


def _report_concurrent_executing_plans(slug: str, root: str, cwd: Optional[str]) -> None:
    """Advisory stderr line per live executing plan sharing scope with
    ``slug``. Never raises, never gates: overlapping scope is a proxy for
    "same op", and legitimately parallel plans share files."""
    try:
        for other, holder, shared in _concurrent_executing_plan_overlaps(slug, root, cwd):
            print(
                f"cs_claim_plan: {slug} shares scope with executing plan {other} "
                f"(session {holder}) on {', '.join(shared)} — one op planned twice "
                "runs both; reconcile or supersede one before dispatching waves",
                file=sys.stderr,
            )
    except Exception:  # noqa: BLE001 -- advisory-only, must never fail the claim
        return


def _first_commit_plan_if_untracked(root: Path, rel: str, slug: str) -> bool:
    """First-commit the plan at ``rel`` when HEAD resolves and lacks it, so the
    stamp-executing rung sees a tracked plan and commits its own flip. A tracked
    plan, or a repo with no HEAD, is a no-op returning True; False only on a
    failed first commit (the caller releases the claim)."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.ceremony import git_native
    from coordinator_core.temp_layout import managed_tempdir

    if not git_native.rev_parse_head(root).ok or git_native._head_entry_for(root, rel) is not None:
        return True
    try:
        text = (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cs_claim_plan: {slug}: cannot read plan for first commit: {exc} — claim refused", file=sys.stderr)
        return False
    split = split_frontmatter(text.replace("\r\n", "\n"))
    deliverable_id = read_fm_field_unquoted(split.fm_text, "deliverable_id") if split is not None else None
    message = f"{slug}: first-commit plan ahead of stamp-executing\n"
    if deliverable_id:
        message += f"\nDeliverable-Id: {deliverable_id}\n"
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8", dir=managed_tempdir(root)
    ) as fh:
        fh.write(message)
        msg_path = fh.name
    try:
        result = git_native.commit_authored_new_file(
            rel, text, msg_path, root, deliverable_id=deliverable_id, record_ledger=True
        )
    finally:
        try:
            Path(msg_path).unlink()
        except OSError:
            pass
    if not result.ok:
        print(
            f"cs_claim_plan: first commit of {rel} failed: {result.stderr.strip()} — claim refused",
            file=sys.stderr,
        )
        return False
    return True


def _is_stale_deferred(plan_path: str, pst) -> bool:
    """True iff the plan at `plan_path` is `deferred` with a recoverable stale
    reason (`pst.stale_reopen_target`). One file read; unreadable -> False."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    try:
        text = Path(plan_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    split = split_frontmatter(text.replace("\r\n", "\n"))
    if split is None:
        return False
    if (read_fm_field_unquoted(split.fm_text, "status") or "").strip() != "deferred":
        return False
    return pst.stale_reopen_target(read_fm_field_unquoted(split.fm_text, "status_reason")) is not None


def _resolve_plan_rel(root: str, slug: str) -> Tuple[Optional[str], str]:
    """Locate ``slug``'s plan under ``root``: ``docs/plans/<slug>.md`` first,
    else the single ``docs/plans/YYYY-MM/<slug>.md``.

    Returns ``(repo-relative posix path or None, where-looked text)``. Zero or
    several dated matches resolve to ``None`` (an ambiguous slug is refused,
    never guessed).
    """
    flat = f"docs/plans/{slug}.md"
    if (Path(root) / flat).is_file():
        return flat, flat
    pattern = f"docs/plans/[0-9][0-9][0-9][0-9]-[0-9][0-9]/{slug}.md"
    hits = sorted(
        p for p in Path(root).glob(pattern)
        if p.is_file()
    )
    looked = f"{flat} or {pattern}"
    if len(hits) == 1:
        return hits[0].relative_to(root).as_posix(), looked
    return None, looked


def claim_plan(
    slug: str,
    cwd: Optional[str] = None,
    *,
    for_execution: bool = False,
    plan_path: Optional[str] = None,
) -> bool:
    """Port of ``cs_claim_plan <basename>`` (980-1011).

    ONE-arg wrapper (the ``baton_repo_root`` arg is DELIBERATELY DROPPED —
    plan execution is always in-repo, and passing it through would silently
    absorb a stray extra arg and write the lock into the wrong repo). The
    cwd-default base guarantees an identical claim base across the execute-plan
    and workstream-complete seams.

    On a successful claim, best-effort records ``plan.path`` +
    ``plan.scope_mode`` (the write-time fact from plan frontmatter) into
    ``session-shape.json`` via ``shape.session_shape_set`` (C3 instrumentation).
    NON-FATAL: a shape-write failure must NOT break the plan claim — the True
    return is already committed by the claim success. ``light|full`` sizing is
    a deferred read-time ceremony derivation, NOT stored here (plan F4 fix).

    ``for_execution`` (C4, docs/plans/2026-08-20-the-rungs-get-writers.md):
    when True, a successful claim additionally fires the plan's
    ``draft``/``reviewed``/``approved``/``landed`` -> ``executing`` status
    flip (``plan_status_transition.main(["stamp-executing", ...])``) — see
    that module's ``_stamp_executing``/``_stamp_rung`` docstrings for the
    transition's own contract (AC2-AC6). Set ONLY by ``session-claim-cli
    claim-plan --for-execution``, which ``/execute-plan`` Step 0 alone
    passes (a DoE ``SKILL.md`` line-edit, tracked cross-repo, not a agent-klabauter
    change) — the plan's OTHER production ``claim_plan`` caller
    (``wsc-coverage-gate-runner.py cmd_claim_plan`` at workstream-complete)
    stays at the default and never flips status. Anchored on the claim
    SUCCEEDING (never on the best-effort ``append-plan-session``/shape-write
    below) because a flip that "must not be best-effort" needs a load-
    bearing anchor, not an advisory one.

    The flip is resolved OUTSIDE the ``sid``-gated shape-instrumentation
    block below — deliberately, not an oversight: gating it on ``sid``
    would silently skip the flip whenever the session id fails to resolve,
    reintroducing exactly the best-effort posture ``for_execution`` exists
    to avoid. It reuses the SAME ``rel``/``root``/``.is_file()`` resolution
    the shape block below computes for its own purposes, computed
    independently here.

    FATAL for a ``for_execution`` claim: a failed stamp-executing (missing
    plan file, non-zero ``plan_status_transition`` exit) makes this function
    return False, and the underlying ``claim_artifact`` mkdir that already
    succeeded is RELEASED before returning (``release_artifact("plan",
    slug)`` — identity-checked, so it can only ever undo the claim this
    call just took). Negative spec: a refusal MUST NOT leave a claim
    behind. It used to: the refusal text said "claim refused, not left
    half-applied" while the claim dir stayed on disk and sat in
    ``list-claims-by-session`` until an operator went looking
    (cross-repo/inbox/2026-08-20-example-retrieval-repo-em-ledger-derived-path-claim-
    narrowed.md). The claim-taking mkdir is the first step of a two-step
    op, so an aborted op unwinds it rather than reporting a refusal it
    did not perform — decided AFTER, and made possible only by, the
    ``for_execution`` discriminator narrowing the caller set to
    ``/execute-plan`` Step 0 alone (AC12): plan authorship and workstream-
    close-out are confirmed OUT of this caller set, so a fatal flip here can
    no longer block either of those. The asymmetry the chunk brief names cuts
    the other way for this ONE caller — a silently-swallowed stamp failure
    at Step 0 would leave the plan reading ``draft``/``approved`` while
    execution proceeds, reintroducing the exact status lie this workstream
    removes, and Step 0 is already a typed, retry-safe step (unlike the
    session-shape write, which has no analogous retry story) — so failing
    the claim here, loud, is the correct-by-construction choice, not the
    established shape-write precedent.

    Returns the claim's success verdict (False if the underlying
    ``claim_artifact`` failed — the shape write and the ``for_execution``
    flip are both skipped entirely then).

    ``slug`` MUST be a bare basename (e.g. ``2026-07-26-some-plan``), NEVER a
    path. A path-shaped arg (containing ``/`` or ``\\``, or ending in
    ``.md``) is REJECTED here, loud and non-zero, before it ever reaches
    ``claim_artifact``'s ``os.mkdir`` — do NOT let it fall through to mkdir.
    That fall-through is a real hazard, not a theoretical one: ``os.mkdir``
    only requires its OWN leaf component be absent, so a path-shaped basename
    whose intermediate directories HAPPEN to already exist (left behind by an
    earlier failed path-shaped call, a concurrent session, or any other
    coincidence) succeeds SILENTLY — no stderr, ``True`` returned — while
    creating a claim nested under a bogus ``<...>/plan-claims/docs/plans/
    <file>.md`` subtree that protects nothing the real basename-keyed slug
    depends on. Two sessions can then both believe they hold the real plan's
    claim. Rejecting the shape here forecloses the whole class rather than
    hardening ``claim_artifact``'s mkdir fallback, which cannot distinguish
    "intermediate dirs coincidentally pre-exist" from "genuine EEXIST on the
    leaf" after the fact.

    Deliberately REJECT, not normalize-to-basename: this is the module's one
    plan-claiming entry point (also the ``session-claim-cli claim-plan``
    subcommand's target), and a caller passing a full path is itself a bug at
    the call site (see the ``/handoff`` d5-directive emitter fix, same
    workstream) — silently accepting and stripping it would launder that bug
    forward indefinitely instead of surfacing it where it can be fixed once.

    Spec backlink: pln-ceremony-as-pipeline-v1-session-state-co-596280 § C3
    """
    if "/" in slug or "\\" in slug or slug.endswith(".md"):
        print(
            f"cs_claim_plan: expected a bare plan slug (basename, no path "
            f"separator, no .md suffix) — got {slug!r}; pass the plan's "
            f"slug (e.g. 2026-07-26-some-plan), not its path",
            file=sys.stderr,
        )
        return False

    if not slug or slug.startswith("-"):
        print(
            f"cs_claim_plan: expected a bare plan slug (basename, no path "
            f"separator, no .md suffix) — got {slug!r}; pass the plan's "
            f"slug (e.g. 2026-07-26-some-plan), not its path",
            file=sys.stderr,
        )
        return False

    # `plan_path` only LOCATES the file for the for_execution flip (a plan kept
    # outside docs/plans, e.g. a throwaway e2e plan under state/audits); the
    # claim key stays the bare slug, so the path's stem must equal it or two
    # spellings would claim one plan under different keys.
    rel_path = Path(plan_path.replace("\\", "/")) if plan_path is not None else None
    if rel_path is not None:
        if rel_path.is_absolute() or ".." in rel_path.parts or rel_path.suffix != ".md" or rel_path.stem != slug:
            print(
                f"cs_claim_plan: plan_path must be a repo-relative .md path whose "
                f"stem equals the slug {slug!r} — got {plan_path!r}",
                file=sys.stderr,
            )
            return False

    if not claim_artifact("plan", slug, cwd=cwd):
        return False

    # C4 — for_execution status flip. OUTSIDE the sid guard below by design
    # (see docstring): a flip gated on sid resolution would silently no-op
    # exactly when session id fails to resolve, reintroducing the
    # best-effort posture for_execution exists to remove.
    if for_execution:
        root = core.git_root(cwd)
        if rel_path is not None:
            rel, looked = rel_path.as_posix(), rel_path.as_posix()
            if not root or not (Path(root) / rel).is_file():
                rel = None
        elif root:
            rel, looked = _resolve_plan_rel(root, slug)
        else:
            rel, looked = None, f"docs/plans/{slug}.md"
        if not root or rel is None:
            print(
                f"cs_claim_plan: for_execution stamp-executing requires a "
                f"resolvable plan file for {slug!r} (looked for {looked} under "
                f"{root or '<unresolved git root>'}) — claim refused",
                file=sys.stderr,
            )
            release_artifact("plan", slug, cwd=cwd)
            return False
        plan_path = str(Path(root) / rel)
        from coordinator_core.frontmatter.primitives import (
            APPROVED_BODY_CHANGED,
            APPROVED_BODY_UNVERIFIABLE,
            check_approved_body,
        )

        try:
            approved_state, approved_msg = check_approved_body(
                Path(plan_path).read_text(encoding="utf-8", errors="replace")
            )
        except OSError:
            approved_state, approved_msg = "n/a", ""
        if approved_state == APPROVED_BODY_CHANGED:
            print(f"cs_claim_plan: {slug}: {approved_msg} — claim refused", file=sys.stderr)
            release_artifact("plan", slug, cwd=cwd)
            return False
        if approved_state == APPROVED_BODY_UNVERIFIABLE:
            print(f"cs_claim_plan: {slug}: {approved_msg}", file=sys.stderr)
        if not _first_commit_plan_if_untracked(Path(root), rel, slug):
            release_artifact("plan", slug, cwd=cwd)
            return False
        from coordinator_core.ops import plan_status_transition

        if _is_stale_deferred(plan_path, plan_status_transition):
            rc = plan_status_transition.main(["stamp-unstaled", "--plan", plan_path])
            if rc != 0:
                print(
                    f"cs_claim_plan: stamp-unstaled failed for {slug} (exit "
                    f"{rc}) — claim refused, not left half-applied",
                    file=sys.stderr,
                )
                release_artifact("plan", slug, cwd=cwd)
                return False
        rc = plan_status_transition.main(["stamp-executing", "--plan", plan_path])
        if rc != 0:
            print(
                f"cs_claim_plan: stamp-executing failed for {slug} (exit "
                f"{rc}) — claim refused, not left half-applied",
                file=sys.stderr,
            )
            release_artifact("plan", slug, cwd=cwd)
            return False

        # The plan->executing-baton back-edge (`claimed_by_handoff`). This is
        # the ONLY production call site: `_stamp_plan_owner_back_edge`'s other
        # caller is `_compensate_d5_release_claim`, a partial-mutation
        # compensator that fires on a failure path, so before this line the
        # field landed on zero plans in a corpus of 346 despite the mechanism
        # and its tests being green. `for_execution` is the right — and only —
        # trigger: the field answers "which baton is advancing this plan right
        # now", which plan authorship and workstream close-out (the other two
        # `claim_plan` callers, both at the default) cannot answer.
        #
        # Best-effort by the stamp's own contract, deliberately unlike the
        # stamp-executing flip above: the back-edge is an optimization for a
        # single-file read, never a load-bearing gate, and must not fail a
        # claim over a missing or malformed plan file.
        #
        # ABSENCE MEANS "NO LIVE EDGE RECORDED" AND NOTHING ELSE. A reader
        # must not infer "not being executed" from a missing
        # `claimed_by_handoff`: after this line, absence covers a plan
        # claimed before it landed (the whole 346-plan corpus), a plan
        # claimed by a caller at the `for_execution` default, and a holder
        # whose own baton carries no `governing_plan`. Three states, one
        # absence -- the same collapse `status: executing` on a plan whose
        # holder session has ended already produces from the other side.
        # Reach for the plan's status and its holder's liveness, never for
        # this field's absence alone.
        from coordinator_core.baton_assemble.apply import _stamp_plan_owner_back_edge

        _stamp_plan_owner_back_edge(Path(root))

        _report_concurrent_executing_plans(slug, root, cwd)

    # C3 — best-effort session-shape instrumentation (non-fatal).
    # AC10 verdict: acquire-side (the read feeds `claim_plan`'s own claim
    # record) -- kept for now and reported (P026-C4, report-only); P026-C5
    # hardens this call to `core.attributable_session_id`.
    sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("claim_plan")
    if sid:
        rel = f"docs/plans/{slug}.md"
        scope = ""
        root = core.git_root(cwd)
        if root:
            if rel_path is not None and (Path(root) / rel_path).is_file():
                rel = rel_path.as_posix()
            else:
                rel = _resolve_plan_rel(root, slug)[0] or rel
            if (Path(root) / rel).is_file():
                scope = _read_scope_mode(Path(root) / rel)
        # A dict fragment lets session_shape_set / json.dump handle escaping —
        # no hand-rolled JSON string-escaping needed (bash escaped inline).
        fragment = {"plan": {"path": rel, "scope_mode": scope if scope else None}}
        try:
            shape.session_shape_set(sid, fragment, cwd)
        except Exception as exc:
            # non-fatal — plan claim already succeeded; surface the failure
            # for debugging without blocking the caller.
            print(
                f"cs_claim_plan: session-shape write failed for {slug} "
                f"(non-fatal): {exc}",
                file=sys.stderr,
            )
    return True


# ---------------------------------------------------------------------------
# Release + clear
# ---------------------------------------------------------------------------

#: The generic class selecting the PATH-TOUCH claim plane
#: (``coordinator_core.session.claim_index`` / each claimant's ``touched.txt``
#: ``T``/``R`` event log) instead of the mkdir-based ARTIFACT-CLAIM RECORD
#: STORE (``<class>-claims/<basename>/`` dirs) the ``handoff``/``memo``/
#: ``plan`` classes below manage. This is the plane ``who-claims-path``
#: answers over. ``ceremony.scoped_git_commit``'s commit gate
#: (``_check_claim_conflicts``) once failed closed on this same plane, but
#: that gate and module are deleted (``40ff424f5``, 2026-08-13, PM ruling:
#: path-touch claims are advisory, not hard-denying); its advisory successor
#: ``_warn_recent_edits`` was itself deleted (``e96b7601``, 2026-08-19).
#: Nothing on the commit path consumes this plane today -- widened onto here
#: per cross-repo/inbox/2026-08-11-coordinator-content-repo-em-dead-claim-on-a-non-plan-
#: artifact-has-no-clear-path.md: a dead session's claim on an arbitrary
#: repo-relative path (e.g. a doctrine/code file the three classed forms
#: were never meant to cover) had a query surface (``who-claims-path``) and
#: a consuming gate (``scoped_git_commit``, since deleted) but no release
#: path. ``basename`` under this class is a repo-relative PATH, not a
#: claim-store basename.
ARTIFACT_CLASS_PATH = "artifact"

#: The three mkdir-based claim-record classes. Each stores under a
#: ``<class>-claims`` directory -- that directory NAME is the attractor a
#: caller reaches for instead of the class token (``plan-claims`` for
#: ``plan``), so ``_class_token_hint`` defuses it in the fail-loud text.
_CLASSED_CLAIM_CLASSES = ("handoff", "memo", "plan", "artifact", "row")

#: Queue-row claim class (claims subdir ``row-claims``). Always written at
#: ``brief`` stage and never promoted: no frontmatter stamp backs it, so the
#: brief lease is its TTL.
ROW_CLAIM_CLASS = "row"

_ROW_SUFFIXES = (".yaml", ".yml")


def row_claim_key(row: str) -> str:
    """Claim key ``<queue-dir>--<stem>`` for a queue row path (``/`` and ``\\``
    both split, whatever the host). ValueError on a path with no parent dir
    or a non-yaml name. Every row claim, release, clear and lookup derives
    its key here."""
    parts = [p for p in row.replace("\\", "/").split("/") if p]
    if len(parts) < 2 or not parts[-1].endswith(_ROW_SUFFIXES) or parts[-2] in (".", ".."):
        raise ValueError(
            f"row claim key: {row!r} is not <queue-dir>/<row>.yaml"
        )
    name = parts[-1]
    return f"{parts[-2]}--{name[: name.rindex('.')]}"


def row_claim_blocker(
    sessions_dir: "Path | str",
    row_key: str,
    my_sid: Optional[str],
    cwd: Optional[str] = None,
) -> Optional[str]:
    """Holder session id when another session holds ``row_key`` live and
    unexpired, else ``None``. No claim dir costs one stat. A holder reading
    live inherits ``liveness.claim_holder_live``'s answer; the brief lease
    bounds a live holder that walked away."""
    claim_dir = Path(sessions_dir) / f"{ROW_CLAIM_CLASS}-claims" / row_key
    if not claim_dir.is_dir():
        return None
    held_sid = _read_claim_field(claim_dir, "session_id")
    if held_sid:
        if held_sid == my_sid:
            return None
        if my_sid and my_sid in core.session_env_candidates() and held_sid in core.session_env_candidates():
            return None
    if not liveness.claim_holder_live(str(claim_dir), cwd) or brief_lease_expired(claim_dir):
        return None
    return held_sid or _read_holder(claim_dir)


def _class_token_hint(class_: str) -> str:
    """Trailing hint naming the class token when *class_* is its ``<class>-claims``
    directory name, else empty.

    Negative spec: no hint on an unrelated typo -- guessing a nearest match
    would assert an intent the caller never expressed.
    """
    stem = class_[: -len("-claims")] if class_.endswith("-claims") else ""
    if stem in _CLASSED_CLAIM_CLASSES:
        return f" -- '{class_}' is the on-disk directory; the class token is '{stem}'"
    return ""


def _is_touch_record_sink(sink_path: str) -> bool:
    """True when *sink_path* is an agent-plane ``touch-record.jsonl`` (or one
    of its rotated family members) rather than a legacy ``touched.txt``.

    Keyed on the filename the writer owns (``touch_record`` appends only to
    sinks it named), never on content sniffing: an empty jsonl sink and an
    empty ``touched.txt`` are byte-identical, and guessing wrong picks the
    wrong appender.
    """
    name = Path(sink_path).name
    return name == "touch-record.jsonl" or (
        name.startswith("touch-record.") and name.endswith(".jsonl")
    )


def _release_from_touch_record(
    sink_path: str, claimant_sid: str, path: str, normalized_target: str
) -> None:
    """Append an ``R`` event for *path* to a ``touch-record.jsonl`` sink, but
    only when that sink's last-verb-wins projection still holds *path* as
    ``T`` -- the jsonl-plane counterpart of the ``touched.txt`` T-check in
    :func:`_release_path_claim_everywhere`, with the same fail-safe-RETAIN
    posture (any read or write error skips this sink rather than raising, so
    a surviving ``T`` reappears on the next lookup instead of being lost).

    Reads through ``touch_record._read_stream_claims`` (the family-aware seam,
    so a rotated member is not missed) and writes through
    ``touch_record.append_event`` (the only sanctioned appender for this
    plane). Never hand-formats a jsonl line.

    THE T-CHECK IS UNION-AWARE, THE ATTRIBUTION IS NOT. ``_read_stream_claims``
    sees the jsonl family only, so while the compat union lives a claim that
    exists ONLY in a sibling ``touched.txt`` is invisible to it and the release
    silently no-ops -- the same defect class this function was written to fix,
    one plane over. The T-decision therefore reads
    ``scope._read_touch_record_as_legacy_lines``, the union seam every other
    reader of this record already goes through, so a legacy-only claim is
    still released while that arm exists. The jsonl stream is still consulted,
    but only to recover the ``agent`` attribution for the ``R`` event: a
    legacy-dialect line carries no agent id, and fabricating one would be
    worse than recording none.
    """
    try:
        lines, degraded = scope._read_touch_record_as_legacy_lines(sink_path)
    except Exception:
        return
    if degraded:
        return  # fail-safe RETAIN -- an unreadable plane never force-releases
    last_verb: Optional[str] = None
    last_raw: Optional[str] = None
    for line in lines:
        verb, _ts, raw_path = scope.parse_touch_event(line)
        if claim_index._normalize_key(raw_path) == normalized_target:
            last_verb = verb
            last_raw = raw_path
    if last_verb != "T" or last_raw is None:
        return
    agent_id = None
    try:
        claims_by_path, _degraded, _reasons = touch_record._read_stream_claims(sink_path)
    except Exception:
        claims_by_path = {}
    for recorded_path, recorded in claims_by_path.items():
        if claim_index._normalize_key(recorded_path) == normalized_target:
            agent_id = getattr(recorded, "agent", None)
            break
    try:
        touch_record.append_event(
            sink_path,
            session_id=claimant_sid,
            agent_id=agent_id,
            verb="R",
            path=last_raw,
        )
    except Exception:
        return


def _release_path_claim_everywhere(
    path: str, sids: set, base: str, cwd: Optional[str] = None
) -> None:
    """Physically release *path*'s touch-claim (``T`` event) from every
    claimant in *sids*'s own ``touched.txt`` AND every agent ``touched.txt``
    back-pointed to one of them.

    The write-side counterpart to ``coordinator_core.session.claim_index``'s
    read-only reverse index -- that module's own docstring ("NO ``record()``
    -- rebuild-only by design") is why the write lives HERE, in claims.py
    (the module that already owns release/clear semantics), rather than
    there. Shared by ``_release_path_claim_artifact`` (self-release,
    identity-checked -- the ``release_artifact`` counterpart) and
    ``_clear_path_claim_if_dead`` (dead-holder release, liveness-checked --
    the ``clear_claim_if_dead`` counterpart): the two callers differ only in
    HOW *sids* was decided, never in how the write is performed.

    For each ``(touched_path, claimant_sid)`` pair ``claim_index.
    _enumerate_claim_sinks`` reaches whose claimant is in *sids*: re-scans
    that ONE file's own events for *path* (via ``scope.parse_touch_event``,
    normalized the same way ``claim_index._normalize_key`` normalizes, so a
    backslashed caller path matches a forward-slashed on-disk entry) and
    appends an ``R`` event ONLY if that file's LAST recorded event for
    *path* is currently ``T`` -- mirrors ``scope._release_from_touched_
    file``'s own T-check, just keyed on one caller-supplied path instead of
    a git-clean set. Append-only, one ``write()`` call per file (PIPE_BUF
    discipline, see ``atomic_dedup_append``'s docstring).

    Fail-safe RETAIN per file: an unreadable/unwritable ``touched.txt`` just
    skips that file's release rather than raising -- a partial release
    (some claimant files updated, others not) is always safe here because
    every remaining ``T`` still shows up on the next ``who-claims-path`` /
    commit-gate lookup rather than being silently lost.
    """
    if not sids:
        return
    normalized_target = claim_index._normalize_key(path)
    pairs, _complete = claim_index._enumerate_claim_sinks(base)
    for touched_path, claimant_sid, _agent_id in pairs:
        if claimant_sid not in sids:
            continue
        # The enumerator reaches BOTH planes: the legacy `touched.txt` line
        # format and the agent plane's `touch-record.jsonl`. Reading a jsonl
        # sink with `parse_touch_event` (a `touched.txt` line parser) yields
        # no events, so the T-check below never fires and the release becomes
        # a silent no-op that still reports success -- which is what made a
        # dead agent-plane claim unclearable through any sanctioned route
        # while `clear_claim_if_dead` returned True. Both planes are read
        # through their own seam and written through their own appender.
        if _is_touch_record_sink(touched_path):
            _release_from_touch_record(
                touched_path, claimant_sid, path, normalized_target
            )
            continue
        try:
            lines = Path(touched_path).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        last_raw: Optional[str] = None
        last_verb: Optional[str] = None
        for line in lines:
            verb, _ts, raw_path = scope.parse_touch_event(line)
            if claim_index._normalize_key(raw_path) == normalized_target:
                last_verb = verb
                last_raw = raw_path
        if last_verb != "T" or last_raw is None:
            continue
        try:
            with open(touched_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(scope.format_touch_event("R", last_raw) + "\n")
        except OSError:
            continue


def _resolve_path_claim_base(
    baton_repo_root: str, cwd: Optional[str]
) -> Tuple[Optional[str], bool]:
    """Resolve the ``<...>/coordinator-sessions`` base for a PATH-TOUCH claim
    op -- the ``artifact``-class sibling of ``_claim_base`` (that helper's
    ``<class>-claims`` subdir has no meaning on this plane, so this is a
    separate, narrower resolver rather than a widened ``_claim_base``).

    Returns ``(base, ok)``. ``ok`` is False only for a SUPPLIED-but-bad baton
    root (fail loud, mirroring ``_claim_base``); an absent (non-baton) base
    resolves to ``(None, True)`` -- "no sessions dir -> no claim can exist"
    is the caller's idempotent-success case, not a failure.
    """
    if baton_repo_root:
        if not (Path(baton_repo_root) / ".git").is_dir():
            return None, False
        return str(hub_for_common(Path(baton_repo_root) / ".git")), True
    base = core.sessions_dir(cwd)
    return base, True


def _release_path_claim_artifact(
    path: str, baton_repo_root: str = "", cwd: Optional[str] = None
) -> bool:
    """``class_ == "artifact"`` entrypoint for ``release_artifact`` --
    self-release of THIS session's own touch-claim on *path* (the PATH-TOUCH
    plane), mirroring ``release_artifact``'s existing identity-checked
    contract for the three classed forms: releases only what THIS session
    (or its own dispatched-agent fan-out) holds, never a peer's claim,
    liveness never enters into it. Neither this nor
    ``scope.release_own_path_claims`` is gated on the path being git-clean
    (that term was deleted by PM ruling 2026-08-26); the difference is
    scope, not condition -- one named path here, a caller-supplied set
    there.

    THIS IS THE OPERATOR ROUTE OUT OF A STALE HOLD, in flight or landed,
    and it is reachable as ``session-claim-cli release-artifact artifact
    <repo-relative-path>``. It has been reachable the whole time and was
    twice read as absent: once from the verb list (see ``_SUBCOMMANDS``'s
    own note in that CLI) and once from ``coordinator-safe-commit``'s
    refusal text, which used to send a holder at
    ``release_committed_claims`` and then warn that the name meant what it
    said. A session sitting on a stale READ claim declined to call a
    committed-path API against a peer's uncommitted file, correctly, and
    the peer stayed blocked
    (``state/bug-queue/2026-09-20-the-touch-record-cannot-distinguish-a-
    read-touch-from-a-write-touch.yaml``).

    Always returns True (mirrors ``release_artifact``'s own "no-op paths are
    successes, not errors" contract): a bad baton root, unresolvable
    session id, or absent sessions dir is an idempotent no-op, same as the
    classed forms.

    VERIFIED, NOT DESIGNED (P088-C4, docs/plans/2026-09-11-session-identity-
    residue-memo-send-sent.md): a 2026-09-11 inbox report claimed a
    dispatched agent's touch-claim row is unreachable here because it is
    filed under the agent's own directory uuid rather than under this
    session's sid, so the ``{my_sid}``-scoped fan-out below would miss it.
    REFUTED against HEAD --
    ``coordinator_core.session.claim_index._enumerate_claim_sinks`` already
    resolves an agent-plane sink's ``claimant_sid`` through the agent dir's
    ``em-session-id.txt`` back-pointer (``_agent_owner_sid``), never through
    the agent's own directory name, so a claim row filed under an agent's
    uuid is already keyed on the EM's sid by the time it reaches
    ``_release_path_claim_everywhere``'s ``sids`` filter -- see
    ``coordinator_core/session/tests/
    test_release_path_claim_reaches_agent_rows.py`` for the pin. No widening
    of the ``sids`` set was needed or made.

    A SEPARATE, NOT-HERE concern: this function's own ``my_sid`` SEED
    (``core.resolve_session_id(cwd)``) is the blended tiers-0-3 resolver a
    warm-served request with no carried identity resolves to the server's
    spawner, not the caller -- were that the case, no widening of the
    fan-out above would help, because the seed itself would name a
    stranger. That is the identity-seam docs/plans/2026-08-30-the-c-door-
    sends-the-callers-session-identity.md owns; this row does not
    reproduce or fix it, only names it so it is not re-discovered as new.
    """
    base, ok = _resolve_path_claim_base(baton_repo_root, cwd)
    if not ok or not base:
        return True

    # AC10 verdict: release-side -- KEEPS `resolve_session_id` permanently
    # (never hardened to refuse). Hardening a release path would make a
    # mis-attributed claim unreleasable: the session that cannot prove
    # identity also cannot let go, a worse steady state than the bug this
    # plan fixes. Reported only (P026-C4).
    my_sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("_release_path_claim_artifact")
    if not my_sid:
        return True

    _release_path_claim_everywhere(path, {my_sid}, base, cwd)
    return True


def _release_path_claims_bulk(
    paths: Optional[List[str]],
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """Bulk counterpart to ``_release_path_claim_artifact``: releases THIS
    session's own touch-claims on *paths* (``None``: every claim it holds) in
    ONE pass over its claim sinks via ``scope.release_own_path_claims``, so
    the sink scan count is independent of ``len(paths)``.

    Same identity contract as the single-path form: only the resolved
    session's own sink and agent sinks back-pointed to it are touched, never
    a peer's; no git-clean gate. ``cwd`` must be the worktree root (the
    scope seam's requirement); a *baton_repo_root* stands in for it. An empty
    list is a no-op, distinct from ``None``. A bad baton
    root or unresolvable session id is an idempotent no-op (reported via the status).

    Returns ``(status, released)``: *released* is the sorted list of paths the
    one release pass released (empty unless status is ``"released"``);
    *status* is ``"released"`` (resolved and ran; an empty list is a true
    zero), ``"bad-base"`` (a supplied baton root that is not a git root),
    ``"no-sessions"`` (no sessions dir, so no claim can exist) or
    ``"unresolved-session"`` (no session id could be resolved).
    """
    base, ok = _resolve_path_claim_base(baton_repo_root, cwd)
    if not ok:
        return "bad-base", []
    if not base:
        return "no-sessions", []
    my_sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("_release_path_claims_bulk")
    if not my_sid:
        return "unresolved-session", []
    released = scope.release_own_path_claims_bulk(
        my_sid,
        None if paths is None else list(paths),
        cwd=baton_repo_root or cwd,
    )
    return "released", list(released or [])


def _clear_path_claim_if_dead(
    path: str, baton_repo_root: str = "", cwd: Optional[str] = None
) -> bool:
    """``class_ == "artifact"`` entrypoint for ``clear_claim_if_dead`` -- the
    CLEAR-ONLY, liveness-gated counterpart to ``_release_path_claim_
    artifact`` for the PATH-TOUCH claim plane. This is the release path
    cross-repo/inbox/2026-08-11-coordinator-content-repo-em-dead-claim-on-a-non-plan-
    artifact-has-no-clear-path.md asks for: a claim ``who-claims-path``
    reports and ``ceremony.scoped_git_commit`` fails closed on, whose
    claimant is confirmed dead, had no sanctioned release path before this.

    Fail-closed exactly like the classed forms: any live PEER claimant on
    *path* refuses the WHOLE clear (never a partial release) -- a path with
    two claimants, one dead and one live-peer, stays claimed by the live peer
    for the same reason ``scoped_git_commit`` already refuses it, so partially
    clearing it would accomplish nothing.

    THAT PARAGRAPH IS THE DECISION, AND IT WAS REVISITED ON 2026-08-31 AND
    KEPT (`state/bug-backlog/2026-08-31-clear-claim-if-dead-refuses-per-path-
    what-it-decided-per-row.yaml`). Recorded because the shape reads like an
    oversight to anyone who reaches the code before this docstring: the
    dead/live split IS computed here and IS discarded, which looks like a bug
    and is not. What a partial release would buy is narrow -- the path would
    be free the moment the live peer releases, rather than needing a second
    reap pass then -- and it is bought at the cost of removing the early
    return that the TOCTOU bracket below currently relies on (a sid reading
    dead in pass 1 and live in pass 2 would fall inside ``dead_sids`` and be
    cleared, unless that set also subtracts the union of both liveness reads).
    Not worth it on that trade; revisit with the row, not from the code.

    ALSO NOT THIS FUNCTION'S PROBLEM, stated because two sessions reached for
    it that way on 2026-08-31: a BATON's claim is ``handoff`` class, which
    ``clear_claim_if_dead`` routes to the mkdir-based classed-claim store
    above, never here. Those claims hold exactly one session_id each (measured:
    124 claim dirs, 124 ``session_id`` files) so no multi-claimant refusal can
    apply to them, and a dead-holder baton clears one at a time today. An
    abandoned baton is blocked by the absence of a BULK route
    (``session.reap_claims_for_repos``, deleted under DR-344's kill bar, no
    cull route), which is
    `state/bug-backlog/2026-08-31-no-working-path-releases-an-abandoned-claim.
    yaml`, not this arm.

    THE CALLING SESSION IS NOT A PEER, and excluding it is the whole point of
    this entrypoint rather than a relaxation of it. The reasoning above holds
    only while the live claimant is someone else: ``scoped_git_commit`` never
    refuses a path on the caller's OWN claim, so a path co-claimed by the
    caller and a dead peer is refused SOLELY because of the dead peer -- the
    exact state this function exists to resolve. Counting the caller as a
    live claimant made that state permanently unclearable through any
    sanctioned route, which is why ``_live_ones`` and the reaped-sid set below
    both exclude ``my_sid``. The caller's own claim is never touched; only
    confirmed-dead sids are released.

    An UNANSWERABLE claim-index verdict also refuses (never treated as "no
    claimant"). A DOUBLE
    ``claim_index.lookup`` + liveness re-read brackets the write (matches
    ``clear_claim_if_dead``'s own TOCTOU discipline for the mkdir plane): if
    a peer takes a fresh live claim on *path* between reads, the second read
    sees it and the whole clear aborts.

    Returns True on a successful clear OR an idempotent no-op (no claimant,
    no DEAD claimant to clear, absent sessions dir, bad baton root already
    ruled out by the caller). Returns False on an UNANSWERABLE index, a live
    peer claimant, or a peer that became live on the TOCTOU re-read.
    """
    base, ok = _resolve_path_claim_base(baton_repo_root, cwd)
    if not ok:
        print(
            f"cs_clear_claim_if_dead: baton repo root <{baton_repo_root}> "
            f"is not a git repo",
            file=sys.stderr,
        )
        return False
    if not base:
        return True  # no sessions dir -> no claim can exist -> idempotent

    def _lookup():
        return claim_index.lookup([path], sessions_dir=base, cwd=cwd)

    def _claimants(result) -> List[str]:
        return result.get(path, [])

    # AC10 verdict: release/reap-side (this is the reaper's own identity
    # check) -- KEEPS `resolve_session_id` permanently, same reason as
    # `_release_path_claim_artifact`. Reported only (P026-C4).
    my_sid = core.resolve_session_id(cwd)
    _report_warm_uncarried_resolve("_clear_path_claim_if_dead")

    def _live_ones(sids: List[str]) -> List[str]:
        return [
            sid
            for sid in sids
            if sid != my_sid and liveness.session_live(sid, cwd)
        ]

    result = _lookup()
    claimants = _claimants(result)
    if claim_index.UNANSWERABLE in claimants:
        print(
            f"cs_clear_claim_if_dead: claim ownership for {path!r} could not "
            f"be verified (claim index unanswerable) -- refusing to clear",
            file=sys.stderr,
        )
        return False
    if not result.complete:
        # A positive claimant list from an INCOMPLETE walk is not
        # trustworthy: the walk may have read a dead holder's touched.txt
        # and aborted before reaching a live peer's, yielding claimants=[dead
        # sid] with the live peer's claim unread. Only the empty-list branch
        # signals incompleteness via UNANSWERABLE (see claim_index.lookup's
        # docstring) -- the non-empty branch returns claimants verbatim
        # regardless of completeness, so this consumer must check
        # `.complete` itself rather than rely on UNANSWERABLE membership.
        print(
            f"cs_clear_claim_if_dead: claim index rebuild for {path!r} was "
            "incomplete -- refusing to clear",
            file=sys.stderr,
        )
        return False
    if not claimants:
        return True  # nothing claims this path -- idempotent no-op

    live = _live_ones(claimants)
    if live:
        # The whole-path refusal above `live` is DELIBERATE (see this
        # function's own docstring). What was wrong was this message, and
        # only this message: naming the live claimants and stopping reads as
        # "go negotiate with them", which on a shared surface the caller
        # cannot do -- they usually have no channel to that peer, and there
        # is nothing to negotiate, because releasing the dead row would not
        # make the path committable anyway. Reported by coordinator-content-repo-em
        # (cross-repo/inbox/2026-08-31-coordinator-content-repo-em-clear-claim-if-dead-is-
        # path-scoped-not-row-scoped.md), who named this as the third
        # instance that day, across three surfaces, of a remedy assuming a
        # caller state that is false.
        #
        # `docs/wiki/guard-messaging.md` § Register: one fact, once, plus a
        # terse alternative. The fact is that the row is KEPT and why; the
        # alternative is the condition under which it clears, plus the one
        # command that reports on it. The claimant sids are deliberately NOT
        # listed here -- they were the whole source of the false reading, and
        # `who-claims-path` prints them with liveness beside each, which is
        # strictly more than this line could carry.
        print(
            f"cs_clear_claim_if_dead: keeping path claim {path!r} -- "
            f"{len(live)} live claimant(s) still hold it, and a dead row "
            "beside a live one is kept by design: releasing it would not "
            "free the path. Clears once the last live claimant releases. "
            f"Who holds it: session-claim-cli who-claims-path {path}",
            file=sys.stderr,
        )
        return False

    # TOCTOU re-read — bracket the write, mirroring the mkdir-plane's own
    # double claim_holder_live read around its rm.
    result2 = _lookup()
    claimants2 = _claimants(result2)
    if claim_index.UNANSWERABLE in claimants2:
        print(
            f"cs_clear_claim_if_dead: aborting clear of path claim {path!r} "
            f"-- claim index became unanswerable on re-read",
            file=sys.stderr,
        )
        return False
    if not result2.complete:
        print(
            f"cs_clear_claim_if_dead: aborting clear of path claim {path!r} "
            "-- claim index rebuild became incomplete on re-read",
            file=sys.stderr,
        )
        return False
    live2 = _live_ones(claimants2)
    if live2:
        # Distinct from the refusal above, and the distinction is the whole
        # value of this line: that one is a STANDING state (a live peer holds
        # the path, and will until it releases), this one is a RACE (a
        # claimant went live inside the bracket). A race is worth retrying;
        # the standing state is not, and telling them apart is what stops a
        # caller retrying forever against the first or giving up on the
        # second. Same register: the fact, then the terse alternative.
        print(
            f"cs_clear_claim_if_dead: aborted clear of path claim {path!r} "
            f"-- {len(live2)} claimant(s) went live inside the check. "
            "Nothing was released. Safe to retry.",
            file=sys.stderr,
        )
        return False

    dead_sids = (set(claimants) | set(claimants2)) - {my_sid}
    if not dead_sids:
        return True  # only the caller claims this path -- nothing dead to clear
    _release_path_claim_everywhere(path, dead_sids, base, cwd)
    return True


def release_artifact(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
    my_sid: Optional[str] = None,
) -> bool:
    """Port of ``cs_release_artifact <class> <basename> [baton_repo_root]`` (1030-1062).

    Explicit, holder-identity-checked release of a claim. Unlike handoffs
    (dead-PID reaping only), memo-pickup reaches meaningful NON-TERMINAL
    dispositions (Decline, Surface-to-PM) while still alive — those must
    release the claim so a legitimate re-pickup is not blocked until the PID
    dies.

    SAFETY: releases only if THIS session is the recorded holder
    (``liveness.claim_held_by_me`` — keyed on session_id == my id, NEVER $$).
    Not the holder, or the claim already absent, or a bad/absent baton root ->
    NO-OP success. A bare rm without this check would race an inline dead-PID
    takeover and could delete a live peer's claim.

    ``my_sid``, once resolved (from the ``my_sid`` parameter when the caller
    passes one, else ``core.resolve_session_id(cwd)``), is passed to BOTH
    ``claim_held_by_me`` reads (called TWICE — intentional TOCTOU re-read):
    the second read then varies only on the claim-dir CONTENT (the actual
    race), not on a re-resolution of my own id. If an inline takeover
    (rm + mkdir + new session_id) slipped in after the first check, the
    recheck no longer matches our id and we skip — never delete a live
    peer's claim.

    A caller that has already resolved and holder-gate-validated an explicit
    identity (e.g. one scoped via ``apply_base.session_identity``, which
    ``core.resolve_session_id``'s ambient-env fallback cannot see — a
    separate, private ``ContextVar`` set) passes it as ``my_sid`` so this
    function trusts that identity rather than re-deriving a possibly-absent
    or possibly-different one from the ambient environment. Omitted (the
    default), behaviour is unchanged: resolve from ``cwd`` alone.

    ORDERING CONTRACT (enforced by the CALLER, not here): the caller MUST
    revert the artifact's frontmatter (status in_progress -> open, clear stamps)
    BEFORE calling this. A crash between the two steps then leaves a recoverable
    "open but claim-held" state; the reverse (claim freed, status still
    in_progress) would re-admit two sessions.

    ``class_ == "artifact"`` (``ARTIFACT_CLASS_PATH``) is a FOURTH, additive
    form: ``basename`` is then a repo-relative PATH into the PATH-TOUCH claim
    plane (``coordinator_core.session.claim_index`` / ``touched.txt``), not a
    basename in the mkdir-based artifact-claim record store the three classed
    forms above manage — routes to ``_release_path_claim_artifact`` before any
    of the ``<class>-claims`` lookup below runs. See ``ARTIFACT_CLASS_PATH``'s
    own docstring for why this plane needed widening onto here.

    Returns True on every no-op path (bash ``return 0`` — not-the-holder,
    absent claim, bad baton root are successes, not errors). The ONE False is
    an invalid ``class_``: mirroring ``clear_claim_if_dead``, an unrecognised
    token would otherwise build ``<typo>-claims/<basename>``, find nothing,
    and report a silent no-op as a successful release.

    ``class_`` / ``basename`` REQUIRED — empty raises ValueError.

    Spec backlink: docs/plans/2026-06-21-memo-pickup-claim-lock-and-routed-plan-reconcile.md § C1
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    if class_ == ARTIFACT_CLASS_PATH:
        return _release_path_claim_artifact(basename, baton_repo_root, cwd)
    return release_artifact_outcome(
        class_, basename, baton_repo_root, cwd, my_sid
    ) != RELEASE_INVALID_CLASS


RELEASE_RELEASED = "released"
RELEASE_ALREADY_ABSENT = "already-absent"
RELEASE_HELD_BY_ANOTHER = "held-by-another-session-not-released"
RELEASE_INVALID_CLASS = "invalid-class"


def release_artifact_outcome(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
    my_sid: Optional[str] = None,
) -> str:
    """Classed-claim release (handoff|memo|plan|row) that names what happened.

    Returns ``RELEASE_RELEASED`` when this call removed the claim,
    ``RELEASE_ALREADY_ABSENT`` for a bad baton root, no sessions dir or no
    claim dir, ``RELEASE_HELD_BY_ANOTHER`` when either holder read fails, and
    ``RELEASE_INVALID_CLASS`` (stderr line printed) for an unrecognised class.
    ``release_artifact`` delegates here; the path class stays on its own branch.
    """
    if not class_:
        raise ValueError("artifact class required")
    if not basename:
        raise ValueError("basename required")

    if class_ not in _CLASSED_CLAIM_CLASSES:
        print(
            f"cs_release_artifact: invalid class '{class_}' "
            f"(must be handoff, memo, plan, row, or {ARTIFACT_CLASS_PATH})"
            f"{_class_token_hint(class_)}",
            file=sys.stderr,
        )
        return RELEASE_INVALID_CLASS

    if class_ == ROW_CLAIM_CLASS:
        basename = row_claim_key(basename)

    if baton_repo_root:
        if not (Path(baton_repo_root) / ".git").is_dir():
            return RELEASE_ALREADY_ABSENT
        base = str(hub_for_common(Path(baton_repo_root) / ".git"))
    else:
        base = core.sessions_dir(cwd)
        if not base:
            return RELEASE_ALREADY_ABSENT

    claim_dir = Path(base) / f"{class_}-claims" / basename
    if not claim_dir.is_dir():
        return RELEASE_ALREADY_ABSENT

    # Resolve my id ONCE; pass it to both TOCTOU reads (F1).
    # AC10 verdict: release-side -- KEEPS `resolve_session_id` permanently,
    # same reason as `_release_path_claim_artifact`. Reported only (P026-C4),
    # and only on the fallback branch actually taken here (an explicitly
    # passed `my_sid` never reaches `resolve_session_id`).
    if my_sid is None:
        my_sid = core.resolve_session_id(cwd)
        _report_warm_uncarried_resolve("release_artifact")
    if not liveness.claim_held_by_me(str(claim_dir), my_sid, cwd):
        return RELEASE_HELD_BY_ANOTHER
    # TOCTOU re-read before rm (the second call IS the two-read discipline).
    if not liveness.claim_held_by_me(str(claim_dir), my_sid, cwd):
        return RELEASE_HELD_BY_ANOTHER  # takeover slipped in; never delete a live peer's claim

    shutil.rmtree(claim_dir, ignore_errors=True)
    if class_ == "plan":
        _clear_shape_plan_pointer(basename, my_sid, cwd)
    return RELEASE_RELEASED


def release_or_relinquish_artifact(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
    my_sid: Optional[str] = None,
) -> bool:
    """d5's release verb (DR-205, docs/plans/2026-09-26-claim-relinquishment-
    is-not-liveness-cla.md § C2): ``release_artifact`` plus a narrow
    relinquishment-marker write, for the one case D1 (that plan's own
    design-decisions section) names.

    1. Call ``release_artifact`` unchanged, with the same arguments. Its
       return value is this function's return value.
    2. If the claim dir still exists, ``class_ == "plan"``, and the claim
       dir's OWN recorded ``session_id`` is in ``{my_sid} | core.
       session_env_candidates()``, atomically write ``<claim_dir>/
       relinquished.json`` (tmp file + ``os.replace``): ``{"session_id":
       <recorded sid>, "at": <UTC now, core.now_iso()>}``. This is the
       env-precedence mismatch D1 names -- ``release_artifact`` left the
       claim in place because the recorded holder did not match the
       identity ``liveness.claim_held_by_me`` checked, but it matches one of
       this process's OTHER identity tiers, so it is still "us" by a wider
       reading of our own identity than the resolved holder-check sid.
    3. Refuse the write (write nothing, still return the step-1 result, one
       stderr line) when ``core.in_warm_served_request() and not core.
       carried_session_id()`` -- the same predicate ``_report_warm_
       uncarried_resolve`` reads, reused rather than re-derived (D1): a
       warm-served request that carried no identity must not assert whose
       claim this is, the same fail-closed rule ``claim_held_by_me`` follows.

    No post-write re-read or unlink step: a takeover racing the write leaves
    a marker naming the OLD sid in the new holder's claim dir, and
    ``liveness.claim_holder_relinquished``'s stale-sid ignore rule (its own
    docstring) makes that marker inert by construction (D1) -- there is
    nothing here for a cleanup step to do.

    Any failure resolving or writing the marker is swallowed and never
    changes the return value: the marker is a narrow, additive signal (the
    derived fallback in ``liveness.py`` carries most of the incident's
    weight), and a failed write must never turn a successful release into a
    reported failure.

    ``class_`` / ``basename`` REQUIRED -- ``release_artifact`` raises
    ``ValueError`` first, before this function's own logic runs.
    """
    released = release_artifact(class_, basename, baton_repo_root, cwd, my_sid)

    if class_ != "plan":
        return released

    claim_dir = claim_dir_for(class_, basename, baton_repo_root, cwd)
    if claim_dir is None or not claim_dir.is_dir():
        return released

    try:
        recorded_sid = (claim_dir / "session_id").read_text(encoding="utf-8").strip()
    except OSError:
        return released
    if not recorded_sid:
        return released

    try:
        candidates = set(core.session_env_candidates())
    except Exception:  # noqa: BLE001 - identity resolution is best-effort here
        candidates = set()
    if my_sid:
        candidates.add(my_sid)
    if recorded_sid not in candidates:
        return released

    if core.in_warm_served_request() and not core.carried_session_id():
        print(
            "claims.release_or_relinquish_artifact: warm-served request "
            "carried no session identity -- refusing to write a "
            "relinquishment marker",
            file=sys.stderr,
        )
        return released

    try:
        marker_path = claim_dir / "relinquished.json"
        tmp_path = claim_dir / f".relinquished.json.tmp.{os.getpid()}"
        payload = {"session_id": recorded_sid, "at": core.now_iso()}
        tmp_path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        os.replace(tmp_path, marker_path)
    except OSError:
        return released

    return released


def _clear_shape_plan_pointer(
    slug: str,
    sid: Optional[str],
    cwd: Optional[str] = None,
) -> None:
    """Drop ``session-shape.json``'s ``plan`` block when it still names ``slug``.

    The mirror-side half of ``claim_plan``'s C3 instrumentation: that function
    writes ``plan.path`` into the shape file at claim time, and until this
    existed nothing unwrote it. A released plan therefore stayed resolvable
    through ``claimed_plan.resolve_claimed_plan_path``'s tier (a), which reads
    the shape pointer BEFORE the durable ``plan-claims/`` store and returns on
    a hit — so ``/handoff`` after a shipped plan resolved the shipped plan and
    surfaced a ``DivergentDeliverableIdError`` against the handoff chain's own
    ``deliverable_id`` (coordinator-content-repo-em memo, 2026-08-10; the two ids differing
    is the EXPECTED steady state for a chain spanning several plans, so the
    stale pointer made a routine seam fail loud).

    Writes ``{"plan": {}}``, never ``{"plan": None}``: ``ceremony.
    session_instructions``'s ``setdefault("plan", {})`` returns the existing
    None on an explicit null and then subscripts it, so a null clear trades
    this bug for a TypeError on the scope-override path.

    Best-effort and silent by design — the mirror of ``claim_plan``'s
    non-fatal shape write. The claim removal has already succeeded and is the
    durable fact; a shape-write failure must not turn a successful release
    into a reported failure. ``resolve_claimed_plan_path``'s tier-(a)
    validation against the claim store is the read-side backstop that also
    covers a shape file left by a session that died mid-plan.
    """
    if not sid:
        return
    try:
        raw = shape.session_shape_read(sid, cwd)
        parsed = json.loads(raw) if raw.strip() else None
    except (ValueError, OSError):
        return
    if not isinstance(parsed, dict):
        return
    plan_block = parsed.get("plan")
    if not isinstance(plan_block, dict):
        return
    pointed = str(plan_block.get("path") or "")
    if not (pointed.startswith("docs/plans/") and pointed.endswith(f"/{slug}.md")):
        return
    try:
        shape.session_shape_set(sid, {"plan": {}}, cwd)
    except Exception as exc:
        print(
            f"cs_release_artifact: session-shape plan-pointer clear failed for "
            f"{slug} (non-fatal): {exc}",
            file=sys.stderr,
        )


def clear_claim_if_dead(
    class_: str,
    basename: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """Port of ``cs_clear_claim_if_dead <class> <basename> [baton_repo_root]`` (1097-1157).

    Single-named-claim sibling of ``cs_reap_stale_claims`` — CLEAR-ONLY (does
    NOT re-claim). The manual EM-driven claim-clear / takeover path: forces the
    caller through a liveness gate before any ``rm -rf``. The claim is removed
    only when the holder is DEAD; a live holder returns False with a stderr
    message naming the holder. Clear and re-claim are SEPARATE operations — do
    NOT bundle them.

    Returns:
      - True on a successful clear OR an idempotent no-op (absent claim /
        absent sessions dir).
      - False on an invalid class, a bad/absent baton root, or a refusal
        because the holder is (or became) live.

    Class validation: restrict to ``{handoff, memo, plan, row, artifact}`` (invalid
    -> False + stderr). Empty ``class_`` / ``basename`` raise ValueError first
    (bash ``${1:?}`` / ``${2:?}``).

    ``class_ == "artifact"`` (``ARTIFACT_CLASS_PATH``) routes to
    ``_clear_path_claim_if_dead`` BEFORE class validation runs — a FOURTH,
    additive form widening this function onto the PATH-TOUCH claim plane
    (``coordinator_core.session.claim_index`` / ``touched.txt``) that
    ``who-claims-path`` answers over and ``ceremony.scoped_git_commit``
    fails closed on, distinct from the three classed forms' mkdir-based
    artifact-claim record store. ``basename`` under this class is a
    repo-relative PATH, not a claim-store basename. See
    ``ARTIFACT_CLASS_PATH``'s own docstring for the incident this closes.

    Base resolution: a SUPPLIED-but-bad baton root FAILS LOUD (False + stderr,
    mirroring ``claim_artifact`` — this function is EM-callable and must
    surface errors, NOT the reaper's silent skip), checked here rather than
    inside ``claim_dir_for`` so the loud refusal keeps its own message. An
    ABSENT sessions dir (no baton) is an idempotent success (no claim can
    exist) — indistinguishable, once past that check, from an absent claim
    dir, since ``claim_dir_for`` (the shared base+claim_dir arithmetic
    ``session-claim-cli``'s not-found precheck also calls) returns ``None``
    for either.

    LIVENESS: delegates ENTIRELY to ``liveness.claim_holder_live`` — the
    canonical predicate. NEVER ``ps -p`` / ``kill -0`` on a stored pid
    directly (RAW-PID-LIVENESS floor). DOUBLE ``claim_holder_live`` (read 1 +
    TOCTOU read 2) brackets the rm: if a concurrent takeover lands between
    reads (rm + mkdir + new live session_id), read 2 sees the NEW live holder
    and aborts.

    LEGACY pid-only residual: a claim dir with no ``session_id`` file routes
    ``claim_holder_live`` to the ephemeral-pid test ("structurally always dead
    in-harness"), so a legacy pid-only claim whose session is LIVE is
    classified DEAD and cleared. A DISTINCT stderr note is emitted when
    clearing such a dir so the caller is not falsely reassured.

    Spec backlink: docs/plans/2026-06-30-claim-clear-liveness-gate.md § C2
    """
    if not class_:
        raise ValueError("class required")
    if not basename:
        raise ValueError("basename required")

    if class_ == ARTIFACT_CLASS_PATH:
        return _clear_path_claim_if_dead(basename, baton_repo_root, cwd)

    if class_ not in _CLASSED_CLAIM_CLASSES:
        print(
            f"cs_clear_claim_if_dead: invalid class '{class_}' "
            f"(must be handoff, memo, plan, row, or {ARTIFACT_CLASS_PATH})"
            f"{_class_token_hint(class_)}",
            file=sys.stderr,
        )
        return False

    if class_ == ROW_CLAIM_CLASS:
        basename = row_claim_key(basename)

    if baton_repo_root and not (Path(baton_repo_root) / ".git").is_dir():
        print(
            f"cs_clear_claim_if_dead: baton repo root <{baton_repo_root}> "
            f"is not a git repo",
            file=sys.stderr,
        )
        return False

    claim_dir = claim_dir_for(class_, basename, baton_repo_root, cwd)
    if claim_dir is None or not claim_dir.is_dir():
        return True  # missing sessions dir / absent claim dir -> idempotent

    # Liveness gate — read 1: refuse if the holder is still live.
    if liveness.claim_holder_live(str(claim_dir), cwd):
        holder = _read_holder(claim_dir)
        takeover_clause = (
            f", or, if that session has handed this off, session-claim-cli "
            f"take-over-claim plan {basename} --justification <why>"
            if class_ == "plan"
            else ""
        )
        print(
            f"cs_clear_claim_if_dead: refusing to clear claim '{basename}' — "
            f"holder is live (session: {holder}){takeover_clause}",
            file=sys.stderr,
        )
        return False

    # TOCTOU re-read — read 2.
    if liveness.claim_holder_live(str(claim_dir), cwd):
        holder = _read_holder(claim_dir)
        print(
            f"cs_clear_claim_if_dead: aborting clear of '{basename}' — "
            f"holder became live after TOCTOU re-read (session: {holder})",
            file=sys.stderr,
        )
        return False

    # Distinct note for a legacy pid-only claim dir (no session_id file).
    if not (claim_dir / "session_id").is_file():
        print(
            "note: cleared a legacy pid-only claim (no session_id) — "
            "liveness could not be session-verified",
            file=sys.stderr,
        )

    # Reap/ship bug fix 1 (docs/plans/2026-07-24-g4-execute-pipeline-two-repo-
    # rebuild.md § M3a): a handoff claim-lock clear must ALSO reconcile the
    # handoff's own frontmatter (status:claimed → open), or list_stale_claim_
    # handoffs keeps reporting it stale forever (it recomputes off claimed_by,
    # never off the lock-dir). unconsume-FIRST-then-rmtree — see
    # reconcile_dead_handoff_claim_frontmatter's docstring for the crash-
    # disposition rationale this ordering buys.
    if class_ == "handoff":
        # claim_dir == <sessions_dir>/<class>-claims/<basename> (BASENAME-ONLY
        # for the classed forms this function handles — see claim_dir_for),
        # so climbing two parents recovers the same sessions_dir claim_dir_for
        # itself resolved, without a second core.sessions_dir spawn.
        reconcile_dead_handoff_claim_frontmatter(basename, claim_dir.parent.parent)

    shutil.rmtree(claim_dir, ignore_errors=True)
    return True


def _evidence_still_holds(
    claim_dir: Path, evidence: "liveness.RelinquishmentEvidence", holder_sid: str
) -> bool:
    """C3's Read-2 re-verification (D3): re-checks ONLY the evidence object
    Read 1 returned, never a corpus rescan and never a second git spawn.

    Marker evidence: ``relinquished.json`` is still present and still names
    ``holder_sid``. Derived evidence: the handoff file it pointed at still
    exists, on disk, with the same ``authoring_session`` and
    ``governing_plan`` -- no ``git cat-file`` re-spawn (the file being on disk
    at all, uncommitted or not, is not re-checked here; a takeover racing a
    commit revert is an accepted, vanishingly narrow window, not one this
    bracket is asked to close a second time).
    """
    if evidence.kind == "marker":
        try:
            raw = (claim_dir / "relinquished.json").read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        return data.get("session_id") == holder_sid
    if evidence.kind == "derived":
        if not evidence.handoff:
            return False
        try:
            from coordinator_core.ops.fleet._common import main_worktree_root
            from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field

            common_dir = _common_dir_of_hub(claim_dir.parent.parent)
            worktree = main_worktree_root(common_dir)
            if not worktree:
                return False
            handoff_path = Path(worktree) / evidence.handoff
            if not handoff_path.is_file():
                return False
            authoring_session = read_frontmatter_field(str(handoff_path), "authoring_session")
            if authoring_session != holder_sid:
                return False
            governing_plan = read_frontmatter_field(str(handoff_path), "governing_plan")
            plan_path = f"docs/plans/{claim_dir.name}.md"
            return flat_rel(governing_plan) == plan_path
        except Exception:  # noqa: BLE001 - fails closed, see module negative-spec
            return False
    return False


def _takeover_evidence_path(evidence: Any) -> str:
    """Path label for the takeover evidence: the derived handoff, else the relinquish marker."""
    return evidence.handoff if evidence.kind == "derived" else "relinquished.json"


def take_over_claim(
    basename: str,
    justification: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """DR-205 (c)'s fail-loud takeover verb (docs/plans/2026-09-26-claim-
    relinquishment-is-not-liveness-cla.md § C3). Hard-scoped to the ``plan``
    class only, with no class parameter (D2) -- the CLI keeps the literal
    ``plan`` positional for shape consistency with its sibling subcommands,
    but this function never branches on a class.

    Refuses, with a named reason (False + stderr), when:
      - ``justification`` is empty (or whitespace-only);
      - the calling session id cannot be resolved
        (``core.resolve_session_id``);
      - the claim is absent (nothing to take over -- claim it normally);
      - the caller already holds the claim (a no-op; True, not a refusal).

    Read 1: ``liveness.claim_holder_relinquished``. No evidence -> refuse.
    The refusal message branches on ``liveness.claim_holder_live`` for its
    WORDING ONLY -- liveness is never itself grounds for a grant (DR-205's
    pid-only inversion: a not-live verdict is never evidence).

    Read 2, immediately before the mutation (the TOCTOU bracket): the claim
    dir's recorded ``session_id`` is unchanged AND the SAME evidence object
    Read 1 found still verifies (``_evidence_still_holds``, D3) -- no corpus
    rescan, no second git spawn. Either half false -> abort, claim nothing.

    Mutation: ``rmtree`` then ``os.mkdir``. A ``FileExistsError`` on the
    ``mkdir`` means a racer won the dir first -- fail loud, claim nothing.
    ``_write_claim_meta`` then records the taking session and its
    justification into the new claim dir (DR-205 (c)), and
    ``_report_claim_neighbours`` fires the same post-claim hook
    ``claim_artifact`` fires on a grant.
    """
    if not basename:
        raise ValueError("basename required")
    if not justification or not justification.strip():
        print(
            "claims.take_over_claim: --justification is required and must be "
            "non-empty -- a takeover with no stated reason is not fail-loud, "
            "it is silent",
            file=sys.stderr,
        )
        return False

    sid = core.resolve_session_id(cwd)
    if not sid:
        print(
            "claims.take_over_claim: session id unresolvable under "
            "concurrency — run: export CLAUDE_SESSION_ID=<harness-id>",
            file=sys.stderr,
        )
        return False

    claim_dir = claim_dir_for("plan", basename, baton_repo_root, cwd)
    if claim_dir is None or not claim_dir.is_dir():
        print(
            f"claims.take_over_claim: no claim on plan {basename!r} — "
            "nothing to take over; claim it normally with claim-plan",
            file=sys.stderr,
        )
        return False

    if liveness.claim_held_by_me(str(claim_dir), sid, cwd):
        print(
            f"claims.take_over_claim: plan {basename!r} is already held by "
            "this session — no-op",
            file=sys.stderr,
        )
        return True

    held_sid = _read_claim_field(claim_dir, "session_id")

    # ---- Read 1: relinquishment evidence ----
    evidence = liveness.claim_holder_relinquished(str(claim_dir), cwd)
    if evidence is None:
        if liveness.claim_holder_live(str(claim_dir), cwd):
            print(
                f"claims.take_over_claim: plan {basename!r} held by live "
                f"session {held_sid or '?'} with no relinquishment evidence "
                "— reconcile with that session",
                file=sys.stderr,
            )
        elif held_sid:
            print(
                f"claims.take_over_claim: plan {basename!r} held by session "
                f"{held_sid} which is not live — run clear-claim-if-dead",
                file=sys.stderr,
            )
        else:
            print(
                f"claims.take_over_claim: plan {basename!r} is a pid-only "
                "claim — not-live is not relinquishment evidence (DR-205 "
                "pid-only inversion); run clear-claim-if-dead",
                file=sys.stderr,
            )
        return False

    # ---- Read 2: the TOCTOU bracket, immediately before mutation ----
    if not claim_dir.is_dir():
        print(
            f"claims.take_over_claim: aborting — claim on plan {basename!r} "
            "vanished before the takeover could complete",
            file=sys.stderr,
        )
        return False
    held_sid_now = _read_claim_field(claim_dir, "session_id")
    if held_sid_now != held_sid:
        print(
            f"claims.take_over_claim: aborting — the holder of plan "
            f"{basename!r} changed between reads",
            file=sys.stderr,
        )
        return False
    if not _evidence_still_holds(claim_dir, evidence, held_sid):
        print(
            f"claims.take_over_claim: aborting — the relinquishment evidence "
            f"for plan {basename!r} no longer verifies",
            file=sys.stderr,
        )
        return False

    # ---- Mutation ----
    evidence_path = _takeover_evidence_path(evidence)
    return _apply_takeover(
        "take_over_claim",
        "plan",
        basename,
        claim_dir,
        sid,
        {
            "taken_from_session_id": held_sid,
            "takeover_evidence": f"{evidence.kind} {evidence_path}",
            "justification": justification,
        },
        cwd,
    )


def _apply_takeover(
    fn_name: str,
    class_: str,
    basename: str,
    claim_dir: Path,
    sid: str,
    takeover_meta: dict,
    cwd: Optional[str],
) -> bool:
    """Shared mutation tail of the takeover verbs: ``rmtree`` then ``os.mkdir``
    (a ``FileExistsError`` means a racer won the dir -- fail loud, claim
    nothing), then record the taker and ``takeover_meta`` and fire the
    post-claim neighbour report. Callers have already passed their grant gate
    and Read 2."""
    shutil.rmtree(claim_dir, ignore_errors=True)
    try:
        os.mkdir(claim_dir)
    except FileExistsError:
        print(
            f"claims.{fn_name}: a racer claimed {class_} {basename!r} "
            "first — fail loud, nothing was taken over",
            file=sys.stderr,
        )
        return False
    _write_claim_meta(claim_dir, sid, CLAIM_STAGE_APPLY, takeover=takeover_meta)
    _report_claim_neighbours(class_, basename, cwd)
    return True


#: ``liveness.session_live_with_basis`` bases that are a POSITIVE dead verdict
#: (a witness proved the holder gone), as opposed to a bare not-live read on
#: recency, ``unknown`` or a missing record.
_POSITIVE_DEAD_BASES = frozenset({"host-gone", "harness-registry-superseded", "terminal-receipt"})


def _handoff_takeover_ground(
    claim_dir: Path, held_sid: str, cwd: Optional[str]
) -> Optional[Tuple[str, "Optional[liveness.RelinquishmentEvidence]"]]:
    """The grant ground for a handoff takeover, or ``None`` (refuse).

    ``("relinquished", evidence)`` when the holder left relinquishment
    evidence; ``("dead:<basis>", None)`` when the holder's recorded session id
    reads not-live on a positive dead basis. A pid-only claim (no
    ``session_id``) and every bare not-live verdict return ``None``."""
    evidence = liveness.claim_holder_relinquished(str(claim_dir), cwd)
    if evidence is not None:
        return ("relinquished", evidence)
    if not held_sid:
        return None
    live, basis = liveness.session_live_with_basis(held_sid, cwd)
    if not live and basis in _POSITIVE_DEAD_BASES:
        return (f"dead:{basis}", None)
    return None


def take_over_handoff_claim(
    basename: str,
    justification: str,
    baton_repo_root: str = "",
    cwd: Optional[str] = None,
) -> bool:
    """PM-authorised takeover of a ``handoff`` claim -- the sibling of
    ``take_over_claim`` (which stays plan-only, DR-205 D2).

    Grants only over a holder with relinquishment evidence, or whose recorded
    ``session_id`` reads not-live on a positive dead basis (``host-gone``,
    ``harness-registry-superseded``, ``terminal-receipt``). Never grants over a live holder, a bare
    not-live verdict (recency, ``unknown``, missing record) or a pid-only
    claim (DR-205's pid-only inversion); ``justification`` is the PM
    authorisation record, required, and is not a liveness override.

    Refuses with a named reason (False + stderr) on an empty justification, an
    unresolvable caller id, an absent claim. The caller already holding the
    claim is a no-op True. Read 2 (immediately before the mutation) re-checks
    the recorded ``session_id`` is unchanged and the same grant ground still
    holds.
    """
    if not basename:
        raise ValueError("basename required")
    if not justification or not justification.strip():
        print(
            "claims.take_over_handoff_claim: --justification is required and "
            "must be non-empty -- a takeover with no stated reason is not "
            "fail-loud, it is silent",
            file=sys.stderr,
        )
        return False

    sid = core.resolve_session_id(cwd)
    if not sid:
        print(
            "claims.take_over_handoff_claim: session id unresolvable under "
            "concurrency — run: export CLAUDE_SESSION_ID=<harness-id>",
            file=sys.stderr,
        )
        return False

    claim_dir = claim_dir_for("handoff", basename, baton_repo_root, cwd)
    if claim_dir is None or not claim_dir.is_dir():
        print(
            f"claims.take_over_handoff_claim: no claim on handoff {basename!r} "
            "— nothing to take over; claim it normally with claim-artifact",
            file=sys.stderr,
        )
        return False

    if liveness.claim_held_by_me(str(claim_dir), sid, cwd):
        print(
            f"claims.take_over_handoff_claim: handoff {basename!r} is already "
            "held by this session — no-op",
            file=sys.stderr,
        )
        return True

    held_sid = _read_claim_field(claim_dir, "session_id")

    # ---- Read 1: grant ground ----
    ground = _handoff_takeover_ground(claim_dir, held_sid, cwd)
    if ground is None:
        if not held_sid:
            print(
                f"claims.take_over_handoff_claim: handoff {basename!r} is a "
                "pid-only claim — not-live is not evidence (DR-205 pid-only "
                "inversion); run clear-claim-if-dead",
                file=sys.stderr,
            )
        elif liveness.claim_holder_live(str(claim_dir), cwd):
            print(
                f"claims.take_over_handoff_claim: handoff {basename!r} held by "
                f"live session {held_sid} with no relinquishment evidence — "
                "reconcile with that session",
                file=sys.stderr,
            )
        else:
            print(
                f"claims.take_over_handoff_claim: handoff {basename!r} held by "
                f"session {held_sid} which is not live on a recency or unknown "
                "basis only — no positive dead verdict; run clear-claim-if-dead",
                file=sys.stderr,
            )
        return False
    ground_label, evidence = ground

    # ---- Read 2: the TOCTOU bracket, immediately before mutation ----
    if not claim_dir.is_dir():
        print(
            f"claims.take_over_handoff_claim: aborting — claim on handoff "
            f"{basename!r} vanished before the takeover could complete",
            file=sys.stderr,
        )
        return False
    if _read_claim_field(claim_dir, "session_id") != held_sid:
        print(
            f"claims.take_over_handoff_claim: aborting — the holder of "
            f"handoff {basename!r} changed between reads",
            file=sys.stderr,
        )
        return False
    if evidence is not None:
        still_holds = _evidence_still_holds(claim_dir, evidence, held_sid)
    else:
        again = _handoff_takeover_ground(claim_dir, held_sid, cwd)
        still_holds = again is not None and again[0] == ground_label
    if not still_holds:
        print(
            f"claims.take_over_handoff_claim: aborting — the grant ground "
            f"for handoff {basename!r} no longer verifies",
            file=sys.stderr,
        )
        return False

    return _apply_takeover(
        "take_over_handoff_claim",
        "handoff",
        basename,
        claim_dir,
        sid,
        {
            "taken_from_session_id": held_sid,
            "takeover_evidence": (
                f"{evidence.kind} "
                f"{_takeover_evidence_path(evidence)}"
                if evidence is not None
                else ground_label
            ),
            "justification": justification,
        },
        cwd,
    )


def _handoff_has_named_successor(handoff_path: Path, worktree: Path) -> Optional[bool]:
    """Return True/False for "some other baton names this one as a predecessor",
    or ``None`` when the corpus could not be enumerated completely.

    Succession edges only: ``predecessor`` + ``additional_predecessors``, which is
    exactly the set ``baton_assemble``'s d6 fires a supersede for (one per
    predecessor, primary and fan-in alike). ``forked_from`` is deliberately
    excluded — d6 does not fire for a fork, so a fork's existence says nothing
    about whether its parent was continued.

    Scans live AND archived handoffs: the successor of a resolved baton is
    routinely already under ``archive/handoffs/``, which is the whole shape this
    predicate exists to detect. Reuses ``handoff_children._collect_handoff_paths``
    + ``dag.referenced_by`` — the same enumeration and the same single-hop
    reverse-edge primitive ``ops/baton_drift_sweep.py`` classifies STRANDED with,
    so the reaper and the diagnostic cannot drift apart on what "has a successor"
    means.

    ``None`` on ANY incompleteness (scan error or unexpected failure) so callers
    can fail closed: an unreadable subtree must never read as "no successor".
    """
    from coordinator_core.dag import referenced_by
    from coordinator_core.ops.handoff_children import _collect_handoff_paths

    try:
        paths, scan_errors = _collect_handoff_paths(worktree)
    except Exception:
        return None
    if scan_errors:
        return None
    try:
        result = referenced_by(
            str(handoff_path),
            paths,
            edge_kinds={"predecessor", "additional_predecessors"},
            handoff_dir=str(worktree / "state" / "handoffs"),
            exclude=[str(handoff_path)],
        )
    except Exception:
        return None
    return bool(result.get("referenced"))


def reconcile_dead_handoff_claim_frontmatter(basename: str, sessions_dir: Path) -> None:
    """Best-effort: flip a dead-claimed handoff's frontmatter back to open.

    Reuses the EXISTING ``unconsume`` verb (``coordinator_core.ops.handoff_
    transition._unclaim``) rather than hand-rolling a second frontmatter
    mutator. Used by ``clear_claim_if_dead`` (this module, manual EM-driven
    clear); the automated reaper ``_reap_orphaned_claims`` that shared it was
    deleted under DR-344's kill bar. Both cleared the same
    ``<sessions_dir>/handoff-claims/<basename>`` lock and both carried the
    identical frontmatter-drift bug.

    ORDERING ("atomic" would be an overclaim; rmtree and a
    frontmatter mutation are two distinct filesystem ops, never atomic across
    a crash): callers MUST invoke this BEFORE ``shutil.rmtree``-ing the claim
    dir, never after. Crash disposition: (a) crash after this call succeeds
    but before the caller's rmtree — frontmatter is open, lock dir still
    present; the (now-open) handoff re-enters the shelf and the stale lock
    dir is picked up by the next reap pass (self-healing). (b) crash before
    this call runs — no state change, re-run from scratch. Both degrade to
    "lock still present, re-reaped" — never today's silent drift (lock
    cleared, frontmatter still claimed). rmtree-first-then-unconsume is
    explicitly ruled out: a crash after rmtree reproduces exactly the bug
    this function exists to close.

    NO deployment_state PRECONDITION HERE (IBMFR-R04). This used to
    pre-check ``deployment_state`` and SKIP the reconcile entirely for
    anything outside ``{in_flight, ready_to_fire}`` — ``awaiting_gate``
    included — permanently stranding a dead session's ``claimed_by`` on
    that shape (state/cross-repo/archive/2026-09-12-example-market-data-repo-em-
    unclaim-refuses-awaiting-gate-and-created-paths-have-no-claimant.md,
    Gap 1: the lock cleared but no sanctioned verb could ever correct the
    frontmatter). Clearing a DEAD claimant is a different, strictly safer
    act than a LIVE session's own unclaim: the holder is gone, so nothing
    is transitioning the baton's lifecycle on its behalf, and the only
    remaining question is whether the frontmatter should keep naming a
    corpse.

    Two routes now, chosen by ``deployment_state``, matching ``_unclaim``'s
    OWN three-way split (handoff_transition.py's C1-Q1 ruling, which this
    function does not, and must not, relax — a terminal record reached its
    end state through a different, deliberate verb, and reopening it here
    would discard that verb's own evidence exactly as it would for a live
    caller):

      - ``in_flight`` / ``ready_to_fire`` — unchanged: calls ``_unclaim``,
        which flips ``status``/``deployment_state`` back to
        open/ready_to_fire as before.
      - a TERMINAL state (``lifecycle_constants.HANDOFF_TERMINAL_DEPLOYMENT``
        — shipped/continued/closed) — skipped, exactly as ``_unclaim``
        itself would refuse: a terminal record's claim evidence is not
        this function's to erase.
      - anything else (``awaiting_gate`` is the observed case) —
        ``_clear_dead_claimant_only`` (below): strips the claimant fields
        (claimed_at/claimed_by/consumed_at/consumed_by/claimed_by_name),
        stamps ``reaped_from_session``/``release_evidence``, and leaves
        ``status``/``deployment_state`` untouched — the market-
        intelligence-em memo's own suggested shape ("a distinct reconcile
        that writes reaped_from_session without touching deployment_state
        ... exactly what the [in_flight] ones did, minus the state
        change"). This is NOT a call into ``_unclaim`` (whose own
        precondition — handoff_transition.py, deliberately, per its
        C1-Q1 docstring — still refuses any state outside {in_flight,
        ready_to_fire} and is out of this chunk's writes scope) — it is a
        second, narrower frontmatter mutation living entirely in this
        module.

    Skips silently when the handoff file no longer exists (nothing to
    reconcile) — never raises.

    SUCCEEDED-BATON CARVE-OUT (2026-07-30, break-class fix). A handoff that
    some other baton already names as its predecessor is NOT returned to the
    pool, whatever the holder's liveness: the unclaim is SKIPPED and only the
    caller's lock clear proceeds. Two distinct harms made this break-class,
    both observed on disk (three agent-klabauter batons: the DR-084 vocabulary-migration,
    agent-klabauter-driven-ceremony-redesign, and registration-quad chains, reaped at
    ``796ebf5b`` / ``8a90946c`` / ``2892e394``):

      - RESURRECTION. ``_unclaim`` restores ``status: open`` +
        ``deployment_state: ready_to_fire`` on a baton that carries
        ``pickup_ready: true``, so resolved work re-advertises itself to
        ``/pickup``. The dead holder is dead precisely BECAUSE it finished and
        handed off; its successor is the live continuation.
      - EVIDENCE DESTRUCTION, and this one is not self-healing. DR-242's
        ``claimed_or_shipped_at_path`` gate requires independent
        PREDECESSOR-side proof that the parent was once claimed or reached a
        terminal state. Unclaiming erases exactly that proof, so every
        succession writer downstream — ``baton_assemble``'s d6,
        ``handoff.archive_transition`` mode="supersede" — refuses the baton
        FOREVER AFTER. The baton is left permanently open, permanently
        pickup-ready, and permanently unclosable by any automated path; it
        surfaces only as a ``baton-drift-sweep`` STRANDED row.

    The carve-out declines to REOPEN; it concludes nothing about succession and
    stamps nothing, so DR-242 is not in tension with it (DR-242 governs writing
    ``continued``, which no code path here does). The fail-safe directions differ
    in kind: not-unclaiming leaves a stale ``claimed`` a human can resolve with
    an explicit ``drop`` or a supersede, whereas unclaiming is effectively
    irreversible. Indeterminate corpus enumeration therefore also SKIPS —
    ``_handoff_has_named_successor`` returning ``None`` is treated as "may have
    a successor", never as "has none".

    ``sessions_dir``: the session hub dir (``session_hub_path.hub_for_common``; the same
    value ``clear_claim_if_dead`` resolves);
    the handoff worktree is derived from its parent (``common_dir``) via
    ``main_worktree_root`` — the single reviewed home for that derivation
    (see that helper's own negative-spec; do not inline a bare ``.parent``).
    """
    # Local imports: avoids a claims.py <-> handoff_transition.py import-time
    # cycle (handoff_transition registers an IPC op at import time; claims.py
    # is a pure in-process library imported far earlier in the boot chain).
    from coordinator_core.lifecycle_constants import HANDOFF_TERMINAL_DEPLOYMENT
    from coordinator_core.ops.fleet._common import main_worktree_root
    from coordinator_core.ops.handoff_transition import _unclaim
    from coordinator_core.ops.read_frontmatter_field import read_frontmatter_field

    common_dir = _common_dir_of_hub(sessions_dir)
    worktree = main_worktree_root(common_dir)
    handoff_path = worktree / locate(str(worktree), f"state/handoffs/{basename}")

    if not handoff_path.is_file():
        return  # claim referenced a handoff that's already gone — nothing to reconcile

    has_successor = _handoff_has_named_successor(handoff_path, worktree)
    if has_successor is not False:
        print(
            f"note: skipping frontmatter reconcile for dead handoff claim "
            f"'{basename}' — "
            + (
                "another baton names it as a predecessor"
                if has_successor
                else "the handoff corpus could not be enumerated completely"
            )
            + "; leaving it claimed rather than re-advertising it to /pickup "
            f"(see reconcile_dead_handoff_claim_frontmatter's succeeded-baton "
            f"carve-out); lock still cleared",
            file=sys.stderr,
        )
        return

    # reaped_from (C2): this dead-claim reconcile IS the reap path (the
    # legitimate drop/park path never calls this function), so it always
    # opts in. Resolved from the claim dir's own session_id/pid metadata via
    # _read_holder — the same value cs_clear_claim_if_dead already surfaces
    # in its own diagnostic message — as _unclaim's caller-supplied fallback;
    # _unclaim itself prefers the handoff frontmatter's claimed_by/consumed_by
    # over this when present.
    # _read_holder's fallback rungs return
    # the non-empty sentinel "unknown", or a raw pid string, when the claim
    # dir has no session_id file; neither is a real session id, and passing
    # either through as reaped_from would let _unclaim's resolution chain
    # accept it as if it were one. Reject both shapes here rather than
    # widening _read_holder's own contract (cs_clear_claim_if_dead depends on
    # its current sentinel behaviour for its diagnostic) — pass "" (still
    # opts in to _unclaim's reaped_from resolution, since only `None` fully
    # disables it, but "" never wins the non-empty-string check itself).
    claim_dir = sessions_dir / "handoff-claims" / basename
    holder = _read_holder(claim_dir)
    reaped_from_sid = "" if holder == "unknown" or holder.isdigit() else holder

    deployment = read_frontmatter_field(str(handoff_path), "deployment_state")
    deployment_norm = (deployment or "").strip().lower()

    if deployment_norm in HANDOFF_TERMINAL_DEPLOYMENT:
        print(
            f"note: skipping frontmatter reconcile for dead handoff claim "
            f"'{basename}' — deployment_state '{deployment}' is terminal; "
            f"a terminal record's claim evidence is not this reconcile's to "
            f"erase; lock still cleared",
            file=sys.stderr,
        )
        return

    if deployment in ("in_flight", "ready_to_fire"):
        result = _unclaim(
            str(handoff_path), "", worktree, common_dir, reaped_from=reaped_from_sid
        )
    else:
        # Non-terminal, but outside _unclaim's own accepted set (the
        # observed case: awaiting_gate). Clear the DEAD claimant only —
        # never route this through _unclaim, whose own precondition
        # (handoff_transition.py, deliberate C1-Q1 ruling) would refuse it
        # anyway; see this function's docstring.
        result = _clear_dead_claimant_only(
            str(handoff_path), worktree, common_dir, reaped_from=reaped_from_sid
        )
    if result.get("exit_code") != 0:
        print(
            f"note: frontmatter reconcile for dead handoff claim '{basename}' "
            f"failed — {result.get('error', 'unknown error')}; lock still cleared",
            file=sys.stderr,
        )


def _clear_dead_claimant_only(
    handoff_path: str,
    worktree: Path,
    repo_root: Path,
    reaped_from: str = "",
) -> dict:
    """Strip a DEAD session's claimant fields from *handoff_path* without
    touching ``status``/``deployment_state`` — the narrower sibling of
    ``_unclaim`` for a ``deployment_state`` outside its accepted
    ``{in_flight, ready_to_fire}`` set (and not terminal — callers filter
    that first). See ``reconcile_dead_handoff_claim_frontmatter``'s
    docstring for why this exists as a SEPARATE mutation rather than a call
    into ``_unclaim``.

    Mirrors ``_unclaim``'s own claimant-clearing sub-steps byte-for-byte
    (strip claimed_at/claimed_by/consumed_at/consumed_by/claimed_by_name;
    stamp reaped_from_session — resolved from frontmatter claimed_by, then
    consumed_by, then the caller-supplied ``reaped_from``, each candidate
    required to be session-id-shaped; stamp release_evidence) — deliberately
    NOT re-derived, since drifting from that shape would let the two claim-
    release paths disagree on what "released" writes. Does not strip
    ``gate_dependency``/``gate_evidence`` and does not run
    ``_apply_derived_readiness``: those are ``_unclaim``'s own transition-
    target normalizers, and this function makes no transition.

    Returns the same ``{"exit_code", "message"}`` / ``{"exit_code",
    "error"}`` envelope shape ``_unclaim`` returns, via the same
    ``locked_rmw`` + ``LockTimeout``/``MutateAbort`` handling, so this
    function's caller needs no second result-shape branch.
    """
    from coordinator_core.frontmatter.primitives import (
        insert_fm_field,
        read_fm_field_unquoted,
        rebuild,
        remove_fm_field,
        replace_fm_field,
        split_frontmatter,
    )
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.ops.handoff_transition import _is_session_id_shaped

    _state: dict = {"applied": False, "message": ""}

    def mutate(old_text: str) -> str:
        split = split_frontmatter(old_text)
        if split is None:
            raise MutateAbort(
                f"reconcile: no parseable YAML frontmatter in {handoff_path}"
            )
        fm = split.fm_text

        claimed_by_val = read_fm_field_unquoted(fm, "claimed_by")
        consumed_by_val = read_fm_field_unquoted(fm, "consumed_by")
        resolved_sid = None
        for candidate in (claimed_by_val, consumed_by_val, reaped_from):
            candidate_stripped = candidate.strip() if isinstance(candidate, str) else None
            if _is_session_id_shaped(candidate_stripped):
                resolved_sid = candidate_stripped
                break
        if resolved_sid:
            if read_fm_field_unquoted(fm, "reaped_from_session") is not None:
                fm = replace_fm_field(fm, "reaped_from_session", resolved_sid)
            else:
                fm = insert_fm_field(
                    fm, "reaped_from_session", resolved_sid, "deployment_state"
                )

        fm = remove_fm_field(fm, "claimed_at")
        fm = remove_fm_field(fm, "claimed_by")
        fm = remove_fm_field(fm, "consumed_at")
        fm = remove_fm_field(fm, "consumed_by")
        fm = remove_fm_field(fm, "claimed_by_name")

        release_ts = core.now_iso()
        if read_fm_field_unquoted(fm, "release_evidence") is not None:
            fm = replace_fm_field(fm, "release_evidence", release_ts)
        else:
            fm = insert_fm_field(fm, "release_evidence", release_ts, "deployment_state")

        _state["applied"] = True
        _state["message"] = f"{handoff_path}: dead claimant cleared (deployment_state untouched)"
        return rebuild(split, fm)

    try:
        locked_rmw(Path(handoff_path), mutate, repo_root=repo_root)
    except FileNotFoundError:
        return {"exit_code": 1, "error": f"reconcile: handoff not found: {handoff_path}"}
    except LockTimeout as exc:
        return {
            "exit_code": 1,
            "error": f"reconcile: timed out waiting for file lock on {handoff_path}: {exc}",
        }
    except MutateAbort as exc:
        return {
            "exit_code": 1,
            "error": exc.args[0] if exc.args else "reconcile: mutation aborted",
        }

    return {"exit_code": 0, "message": _state["message"]}


# Anchored on the FULL sentence ``reconcile_dead_handoff_claim_frontmatter``'s
# reaper caller emits (see that function's docstring) — em-dash included, and
# requiring a full 36-char UUID-shaped capture, never a bare ``\S+``. A
# park_note whose shape has drifted (including the differently-shaped,
# truncated-8-char-sid archived/quoted note class documented below) does NOT
# match and routes to the fail-closed skip in ``backfill_reaped_from_session``.
_CRASH_ORPHAN_PARK_NOTE_RE = re.compile(
    r"^claim released by crash-orphan reaper — holder "
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) "
    r"died without resolving"
)


def _collect_live_handoff_paths(worktree: Path) -> "Tuple[List[str], List[str]]":
    """Return (paths, scan_errors) for ``state/handoffs/*.md`` ONLY.

    Deliberately the LIVE HALF of ``handoff_children._collect_handoff_paths``,
    re-implemented here rather than reused, because that function's whole
    purpose is to also enumerate ``archive/handoffs/`` — this call site's one
    requirement is to never see that subtree at all (see
    ``backfill_reaped_from_session``'s negative-spec). Mirrors the live-half
    scan discipline exactly (``iterdir()``, not ``glob()``, so a permission
    error surfaces as a scan_errors entry rather than a silently-empty
    iterator — see that function's own NOTE for why ``glob()`` is unsafe
    here).
    """
    paths: List[str] = []
    scan_errors: List[str] = []

    state_dir = worktree / "state" / "handoffs"
    if state_dir.is_dir():
        try:
            entries = list(state_dir.iterdir())
            for sub in [e for e in entries if is_month_dir(e.name) and e.is_dir()]:
                entries.extend(sub.iterdir())
        except OSError as exc:
            scan_errors.append(f"{state_dir}: {exc}")
        else:
            for p in entries:
                if p.suffix == ".md" and p.is_file():
                    paths.append(str(p.resolve()))

    return paths, scan_errors


def backfill_reaped_from_session(worktree: Path) -> dict:
    """One-shot backfill: parse the dead sid out of ``park_note`` for batons
    reaped BEFORE ``reaped_from_session`` (C2, this same plan) existed, and
    write it as a real frontmatter field.

    Spec backlink: pln-reaper-preserves-closure-evide-34a6fc § C5

    RE-DERIVES the target set at run time by scanning the LIVE corpus ONLY
    (``state/handoffs/``, via ``_collect_live_handoff_paths``) — deliberately
    does NOT hard-code the six paths named in the plan's Problem section, so a
    repo that has since reaped a seventh live baton the same way is served by
    the same entrypoint.

    Negative-spec: does NOT scan ``archive/handoffs/``. The plan's
    Out-of-scope section asserts no conclusion about the vendored
    ``handoff-archived.schema.json`` twin beyond noting the open question
    exists ("carries the same open question once these batons archive"); a
    write of ``reaped_from_session`` onto an already-archived, terminal
    record would assert exactly the conclusion that section declines to
    reach. Separately, ``reaped_orphan`` (the metric this field feeds) counts
    only NON-terminal batons, so an archived write buys this backfill nothing
    even setting the schema question aside. Do NOT widen this to
    ``handoff_children._collect_handoff_paths`` (its live+archived pair) —
    that reuse is intentional elsewhere in this module (see
    ``_handoff_has_named_successor``) but wrong here.

    A CLASS THIS CAN NEVER RECOVER: ``claims.py``'s own producer
    (``reconcile_dead_handoff_claim_frontmatter``) called ``_unclaim`` with an
    EMPTY note before C2 landed, so a tip reaped through that path before C2
    carries NO ``park_note`` at all — there is no sid to parse out of nothing.
    Such a baton is permanently unrecoverable by this function; only C2 going
    forward prevents new instances. It is counted among ``skipped`` here (no
    park_note to even attempt), never among ``errors``.

    Does NOT route through ``_unclaim``: every target baton is already at
    ``status: open`` + ``deployment_state: ready_to_fire`` — ``_unclaim``'s
    byte-identical idempotent no-op state — so calling it here would silently
    write nothing. This function writes the ONE new field directly, via
    ``locked_rmw`` (the same cross-process discipline every other frontmatter
    mutation in this engine uses — peer sessions are live in this tree).

    IDEMPOTENT: a baton already carrying ``reaped_from_session`` is skipped
    (counted in ``skipped``), and a second full run is byte-identical.

    RE-RUN ON A GROWN CORPUS: a later run writes only the newly eligible
    batons and leaves every earlier-touched file byte-identical; pinned by
    ``tests/test_backfill_reaped_from_session_rerun.py``.

    FAIL-CLOSED PER BATON: an unparseable/absent/wrong-shape ``park_note``
    (including the archived, quoted, truncated-8-char-sid note class that an
    unanchored ``crash-orphan.*holder (\\S+)`` would mis-parse, e.g. "claim-
    release REVERTED 2026-07-30 — the crash-orphan reaper returned this baton
    to the pool at 796ebf5b, but holder 517027e6 had already minted its
    successor...") is skipped and named on stderr; the run keeps going for the
    rest of the corpus.

    Returns ``{"written": [...], "skipped": [...], "errors": [...]}`` — each
    a list of repo-relative path strings (``written``/``skipped``) or
    ``(path, message)`` tuples (``errors``, reserved for a locked_rmw failure
    — a parse/shape skip is NOT an error, it is an expected, named, fail-
    closed outcome and goes in ``skipped``). Paths are POSIX-normalized
    (``as_posix()``) regardless of platform, matching this engine's
    convention elsewhere (``_write_bump_message``'s ``clear_line``,
    ``scoped_git_commit``'s pathspec normalization) for any value that may
    later be logged, diffed, or compared across machines.
    """
    from coordinator_core.frontmatter.primitives import (
        insert_fm_field,
        read_fm_field,
        read_fm_field_unquoted,
        rebuild,
        split_frontmatter,
    )
    from coordinator_core.locked_write import MutateAbort, locked_rmw

    written: List[str] = []
    skipped: List[str] = []
    errors: List[Tuple[str, str]] = []

    paths, scan_errors = _collect_live_handoff_paths(worktree)
    for scan_error in scan_errors:
        errors.append(("<scan>", scan_error))

    for path_str in sorted(paths):
        path = Path(path_str)
        try:
            rel = path.relative_to(worktree).as_posix()
        except ValueError:
            rel = path_str

        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append((rel, f"unreadable: {exc}"))
            continue

        split = split_frontmatter(text)
        if split is None:
            skipped.append(rel)
            continue
        fm = split.fm_text

        if read_fm_field(fm, "reaped_from_session") is not None:
            skipped.append(rel)  # already backfilled — idempotent no-op
            continue

        park_note = read_fm_field_unquoted(fm, "park_note")
        if not isinstance(park_note, str) or not park_note.strip():
            skipped.append(rel)  # no park_note at all — unrecoverable class
            continue

        match = _CRASH_ORPHAN_PARK_NOTE_RE.match(park_note.strip())
        if match is None:
            print(
                f"backfill_reaped_from_session: park_note shape not "
                f"recognized for {rel} — skipping: {park_note!r}",
                file=sys.stderr,
            )
            skipped.append(rel)
            continue

        sid = match.group(1)

        def mutate(old_text: str, _sid: str = sid) -> str:
            inner = split_frontmatter(old_text)
            if inner is None:
                raise MutateAbort(
                    f"backfill_reaped_from_session: frontmatter vanished "
                    f"under lock for {path}"
                )
            inner_fm = inner.fm_text
            if read_fm_field(inner_fm, "reaped_from_session") is not None:
                return old_text  # raced with a peer backfill — no-op
            inner_fm = insert_fm_field(
                inner_fm, "reaped_from_session", _sid, "deployment_state"
            )
            return rebuild(inner, inner_fm)

        try:
            locked_rmw(path, mutate, repo_root=worktree)
        except MutateAbort as exc:
            errors.append((rel, str(exc)))
            continue
        except OSError as exc:
            errors.append((rel, f"write failed: {exc}"))
            continue

        written.append(rel)

    return {"written": written, "skipped": skipped, "errors": errors}


def list_claims_by_session(sid: str, cwd: Optional[str] = None) -> List[Tuple[str, str]]:
    """Thin wrapper over ``list_claims_by_session_checked`` that discards its
    ``errors`` return arm. Kept byte-identical to its pre-existing contract
    (return type, signature, behaviour) for live callers and tests that
    assert ``== []`` on the no-git-repo path. Callers that need to
    distinguish "genuinely owns nothing" from "the claim store could not be
    resolved" (e.g. an unresolvable ``cwd``) must call the checked variant
    directly and inspect its ``errors`` list."""
    matches, _errors = list_claims_by_session_checked(sid, cwd)
    return matches


def list_claims_by_session_checked(
    sid: str,
    cwd: Optional[str] = None,
    *,
    classes: "Optional[Tuple[str, ...]]" = None,
) -> "Tuple[List[Tuple[str, str]], List[str]]":
    """Return ``([(class_, basename), ...], errors)`` for every claim dir under this
    repo's ``<sessions_dir>`` whose recorded ``session_id`` == ``sid``, across
    all four claim classes (``_CLAIM_SUBDIRS``: handoff, memo, plan, row) or only
    the claim subdirs named by ``classes`` (e.g. ``("handoff-claims",)``; only
    those class dirs are scanned). Reads the CLAIM-RECORD STORE
    directly (the ``session_id`` file inside each ``<class>-claims/<basename>/``
    dir) — NEVER the ``claimed_by``/``consumed_by`` frontmatter mirror. An
    unreadable or absent ``session_id`` file is "not a match", not an error —
    this is an ownership-index FILTER, not the tolerant diagnostic label
    ``_read_holder`` provides (that function's pid/``"unknown"`` fallback
    exists for a human-facing message, not for an identity predicate; a claim
    with no readable ``session_id`` cannot be attributed to any queried sid).

    Claim-record LIFECYCLE (which stages release a ``handoff-claims`` entry,
    named because C19's ownership index — and this function's own
    correctness for the AC20 double-count scenario — depends on it):

        - ship (``coordinator_core/ops/ceremony/tail_ops.py:900
          cs_release_artifact(common_dir, "plan", governing_plan_slug)``, called
          from ``wsc_tail.py``'s Step 6 — the native-port successor of the OLD
          ``wsc_commit.py``'s now-deleted ``_native_cs_release_artifact``,
          2026-07-29 kill-list op removal): SURVIVES. Hardcoded to
          ``artifact_class="plan"`` — releases the plan claim only; no
          handoff-class release call exists anywhere in this ship path.
          This wiring is verified by reading the call site, not by
          a test that executes it — invoking it requires the enclosing
          ``_commit_orchestration_sequence`` (PipelineContext + commit-outcome
          plumbing), assessed as disproportionate scaffolding for a unit test
          (Review: code-reviewer slice 2, 2026-07-27, Finding 1).
        - ship (``handoff_transition._ship``, the ``ship`` verb the
          archive-side ops compose): SURVIVES.
          Neither function imports or calls ``release_artifact``/``claims.``
          anywhere. The ``_ship`` mutator itself IS exercised directly by
          ``coordinator_core/session/tests/test_claims.py::
          test_list_claims_by_session_survives_real_ship_call_site``, which
          calls it for real and asserts the handoff claim survives; the
          surrounding archive orchestration is not itself exercised by that
          test.
        - release (explicit ``drop``, ``coordinator_core/pickup_assemble/
          apply.py:~1029 release_artifact(class_, basename, cwd=str(root))``
          inside ``drop()`` at ``:967``, for ``class_ in ("handoff", "memo")``):
          RELEASED. This is the put-down/decline path, never a side effect
          of shipping.
        - reap (``_reap_orphaned_claims``): DELETED under DR-344's kill bar, so
          no automated path releases a claim whose session exited; only
          ``clear_claim_if_dead`` (manual) and ``drop`` release one.

    Consequence: a handoff claim survives both ship and archive, so an
    archived-mid-ceremony owned baton is still attributable to its session at
    gate-read time — neither closing path silently drops it from this index.
    """
    # Local import: avoids the same claims.py <-> ops.session.reap import-time
    # cycle documented on reconcile_dead_handoff_claim_frontmatter above —
    # ops.fleet._common's package (coordinator_core.ops) eager-imports every
    # op module at import time, including reap.py, which imports back from
    # this module.
    from coordinator_core.ops.fleet._common import _CLAIM_SUBDIRS

    matches: List[Tuple[str, str]] = []
    base = core.sessions_dir(cwd)
    if not base:
        return matches, [
            f"list_claims_by_session_checked: could not resolve sessions_dir "
            f"for cwd={cwd!r}"
        ]
    base_path = Path(base)
    if classes is not None and not set(classes) <= set(_CLAIM_SUBDIRS):
        raise ValueError(f"unknown claim classes {sorted(set(classes) - set(_CLAIM_SUBDIRS))!r}")
    for class_ in (_CLAIM_SUBDIRS if classes is None else classes):
        for claim_name, held_sid in claim_holders(base_path / class_):
            if held_sid == sid:
                matches.append((class_, claim_name))
    return matches, []


def plan_claim_dir(common_dir: Path, plan_path: Path) -> Path:
    """Derive the plan-execution claim-lock dir for a given plan path.

    <common_dir>/coordinator-sessions/plan-claims/<stem> — the SAME key
    the deleted session.reap._reap_orphaned_claims swept and ``claim_plan`` /
    ``claim_artifact("plan", slug, ...)`` writes. Keyed on ``plan_path.stem``
    (filename MINUS ``.md``), NOT the full filename — the one divergence from
    ``handoff_claim_dir``. Single source of truth: ``ops.fleet._common``
    re-exports this name; do NOT hand-roll this path convention at a second
    call site.
    """
    from coordinator_core.claim_state import _sessions_dir

    return _sessions_dir(common_dir) / "plan-claims" / plan_path.stem


#: session_id file path -> ((size, mtime_ns), recorded session id).
_CLAIM_HOLDER_CACHE: dict = {}
_CLAIM_HOLDER_CACHE_MAX = 8192


def claim_holders(class_dir: "Path | str") -> List[Tuple[str, str]]:
    """``(claim dir name, recorded session id)`` for every claim under *class_dir*, name-sorted.
    A claim with an absent or unreadable ``session_id`` is omitted. Each file costs one stat;
    it is re-read only when its (size, mtime_ns) has moved."""
    try:
        names = sorted(entry.name for entry in os.scandir(class_dir))
    except OSError:
        return []
    holders: List[Tuple[str, str]] = []
    for name in names:
        sid_path = os.path.join(class_dir, name, "session_id")
        try:
            st = os.stat(sid_path)
        except OSError:
            continue
        signature = (st.st_size, st.st_mtime_ns)
        cached = _CLAIM_HOLDER_CACHE.get(sid_path)
        if cached is not None and cached[0] == signature:
            holders.append((name, cached[1]))
            continue
        try:
            with open(sid_path, "r", encoding="utf-8") as fh:
                held_sid = fh.read().strip()
        except OSError:
            continue
        if len(_CLAIM_HOLDER_CACHE) >= _CLAIM_HOLDER_CACHE_MAX:
            _CLAIM_HOLDER_CACHE.clear()
        _CLAIM_HOLDER_CACHE[sid_path] = (signature, held_sid)
        holders.append((name, held_sid))
    return holders


def _read_holder(claim_dir: Path) -> str:
    """Holder label for a diagnostic message: the ``session_id`` file content
    (even if empty), else the ``pid`` file content, else ``"unknown"`` —
    mirrors the bash ``cat session_id || cat pid || echo unknown`` (where a
    present-but-empty session_id file short-circuits to ``""``, matching cat's
    exit-0 on an empty file)."""
    sid_f = claim_dir / "session_id"
    if sid_f.is_file():
        try:
            return sid_f.read_text(encoding="utf-8").strip()
        except OSError:
            pass  # unreadable session_id file — fall through to the pid rung
    pid_f = claim_dir / "pid"
    if pid_f.is_file():
        try:
            return pid_f.read_text(encoding="utf-8").strip()
        except OSError:
            pass  # unreadable pid file — fall through to "unknown"
    return "unknown"


# ---------------------------------------------------------------------------
# Sub-agent touch attribution + self-claim
# ---------------------------------------------------------------------------


def my_agent_touched(
    session_id: str, mode: str = "broadened", cwd: Optional[str] = None
) -> List[str]:
    """Port of ``_cs_my_agent_touched <session_id> [mode]`` (1181-1224).

    Return (as a list, one entry per path — the bash prints one per line) every
    repo-relative path touched by a sub-agent whose
    ``.agents/<aid>/em-session-id.txt`` back-pointer is in the candidate set
    for ``session_id``.

    ``mode`` (default ``"broadened"``):
      - ``broadened`` — candidate set = ``{session_id}`` UNION all live session
        ids (``liveness.live_session_ids``). Recovers the EM's own fan-out
        output on old Claude Code where an executor SessionStart can pollute
        the ``.current-session-id`` sentinel. Safe for the default (do_scoped)
        path because ``compute_scope`` re-subtracts other_sessions downstream,
        so any over-reach is self-correcting.
      - ``exact`` — candidate set = ``{session_id}`` only. Use on the blanket
        path where broadening would scoop a sibling EM's own sub-agent
        back-pointer into "own", causing the blanket to absorb the sibling's
        in-flight files.

    FAIL-OPEN: never raises (except the required-arg guard) — attribution is
    advisory and never blocks the caller. Empty back-pointer / a degraded
    seam read (missing/unreadable ``touched.txt`` OR ``touch-record.jsonl``
    family) are all soft-skipped. Returns ``[]`` when not in a git repo or
    the ``.agents`` dir is absent, AND (degraded, still ``[]``, but with a
    logged stderr warning) when ``.agents`` exists but cannot be listed
    (e.g. permission-denied) — the sub-agent enumeration uses
    ``os.scandir()``, not ``Path.glob("*/")``, precisely so an unreadable
    dir raises ``OSError`` instead of silently reading as "genuinely zero
    sub-agent dirs" (the spec here is an AUTHORIZED BLANKET CAPTURE; a
    silently-missed dir is a completeness bug).

    ``session_id`` is REQUIRED — empty raises ValueError.

    RETURNS PATHS, NEVER RAW JOURNAL LINES. Each back-pointed agent dir's
    claim record is read through the shared union seam
    (``scope._read_touch_record_as_legacy_lines``, C1/C0 —
    docs/plans/2026-08-25-the-legacy-touch-record-is-retired-by-repointing-
    its-writers.md), which folds a sibling ``touched.txt`` (old dialect,
    a ``T``/``R`` event journal via ``scope.format_touch_event``) together
    with any ``touch-record.jsonl`` family (new dialect) into ONE ordered
    line set before it goes through ``scope.project_self_scope`` — the same
    projection ``compute_scope`` Step 1 and the record release step
    use — before it leaves this function. Projection is PER AGENT DIR
    because ``release_committed_claims`` appends each agent's ``R`` events
    into that agent's own file; a path whose last event there is ``R`` is
    released and is excluded. Legacy bare-path lines still parse as ``T``
    and survive. An agent dir holding ONLY the new-dialect record (no
    ``touched.txt`` on disk at all) is now seen too, where the pre-C1 direct
    ``touched.txt`` read silently skipped it.

    Negative-spec: do NOT revert to appending raw lines. Every caller treats
    these as paths — ``safe_commit_offer._resolve_agent_touched_candidates``
    feeds them to ``_normalize_agent_touched_entry`` (whose contract is a
    path, and which returns a ``'T <ISO> …'`` line unchanged rather than
    rejecting it) and ``bash_guards.dispatch_checks`` unions them straight
    into ``my_scope``. Raw lines match no file, so the entire sub-agent
    fan-out leg contributes zero usable paths and files a session's own
    dispatched agents wrote get refused as ``unclaimed`` — the defect
    example-market-data-repo-em reported 2026-08-04
    (``cross-repo/inbox/2026-08-04-example-market-data-repo-em-agent-touched-journal-format-unmigrated.md``).

    Spec backlink: docs/plans/2026-06-22-authorized-blanket-orphan-capture-not-sibling-sweep.md § C1a Step 1.
    """
    if not session_id:
        raise ValueError("session_id required")

    base = core.sessions_dir(cwd)
    if not base:
        return []
    agents_dir = Path(base) / ".agents"
    if not agents_dir.is_dir():
        return []

    candidates = {session_id}
    if mode == "broadened":
        candidates |= set(liveness.live_session_ids(cwd))

    out: List[str] = []
    # bash pathname expansion (`base/.agents/*/`) is alphabetically sorted.
    #
    # NOTE: uses os.scandir(), NOT Path.glob("*/") -- Path.glob()'s selector
    # silently swallows PermissionError while walking (empirically re-
    # verified: a chmod-000 dir yields an empty iterator from glob(), no
    # exception), which would make an unreadable .agents/ indistinguishable
    # from "genuinely zero sub-agent dirs" -- the spec here is an
    # AUTHORIZED BLANKET CAPTURE, so a silently-missed dir is a completeness
    # bug, not a benign empty result. os.scandir() raises OSError as
    # expected; the failure is logged (module stays FAIL-OPEN -- attribution
    # is advisory and must never block the caller) rather than raised.
    try:
        agent_entries = sorted(os.scandir(agents_dir), key=lambda e: e.name)
    except OSError as exc:
        print(
            f"coordinator-session: cannot scan {agents_dir} — {exc}; "
            "agent-touch attribution may be INCOMPLETE (not the same as "
            "\"no sub-agent dirs\") — advisory only, not blocking the caller",
            file=sys.stderr,
        )
        return out

    # Same syscall-shape collapse as `session/scope.py ::
    # release_committed_claims`' own agent walk, for the same reason and with
    # the same measurement behind it: `entry.is_dir()` answers from the dirent
    # `scandir` already returned, and the open's `OSError` is the same soft-skip
    # the `is_file()` probe bought. This loop is O(agent dirs on disk) and that
    # population is neither bounded nor small.
    for entry in agent_entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        agent_dir = Path(entry.path)
        try:
            with open(
                os.path.join(entry.path, "em-session-id.txt"), "r", encoding="utf-8"
            ) as fh:
                em_sid = fh.readline().strip()
        except OSError:
            em_sid = ""
        if not em_sid:
            continue  # malformed back-pointer; soft-skip
        if em_sid not in candidates:
            continue
        # C1: read through the shared union seam
        # (`scope._read_touch_record_as_legacy_lines`) rather than parsing
        # this agent dir's `touched.txt` directly — the seam folds in any
        # sibling `touch-record.jsonl` family too, so an agent dir holding
        # ONLY the new-dialect record (no `touched.txt` at all) is still
        # seen, not silently skipped as it would be by an `is_file()` gate
        # on the legacy filename alone.
        sink_path = agent_dir / scope._TOUCH_RECORD_FILENAME
        lines, degraded = scope._read_touch_record_as_legacy_lines(sink_path)
        if degraded:
            continue  # soft-skip per the FAIL-OPEN contract above
        for fpath in sorted(scope.project_self_scope(lines)):
            if fpath:
                out.append(fpath)
    return out


def self_claim(path: str, cwd: Optional[str] = None) -> bool:
    """Port of ``cs_self_claim <path>`` (726-758).

    Record ``path`` in the current session's ``touch-record.jsonl`` (C6,
    docs/plans/2026-08-25-the-legacy-touch-record-is-retired-by-repointing-
    its-writers.md — the writer flip, part one) — best-effort attribution
    for tools that edit files outside the Edit/Write hook path (the named
    example: ``coordinator_core.text.refresh_queries.process_file``).

    Both branches below (fast-path env-sid, and the no-env-var single-live-
    session fallback) are SESSION-KEYED: neither ever writes an agent dir.
    The agent-keyed append belongs to C7 alone (do not add one here). Both
    append through ``touch_record.append_event`` — the SAME single append
    mechanism ``scope.touch()`` was flipped to in C4 (see that function's
    own docstring) — never a hand-rolled second writer. The prior writer,
    ``atomic_dedup_append`` (still the writer for the CLI-authored
    ``claim-path`` seam, out of this chunk's scope), is NOT called by this
    function any more.

    Do NOT delete the union-read (``scope._read_touch_record_as_legacy_
    lines`` and friends) on the strength of this flip: ``track_touched_
    files :: _handler`` (the PreToolUse hook path) still emits the OLD
    ``touched.txt`` dialect until C7 lands, and the union stays live until
    C8 retires it for good.

    Normalization: ``path`` is run through
    ``coordinator_core.session.scope.normalize_touch_path`` before either
    append attempt below — the SAME normalize-or-skip-if-still-absolute
    contract ``scope.touch()`` (the PreToolUse hot path) already enforces.
    Do NOT re-inline a second normalization dialect here; a caller (e.g.
    ``coordinator_core.text.refresh_queries.process_file``) routinely
    invokes this with an ALWAYS-absolute path, so skipping this step is
    exactly how an absolute entry lands in ``touched.txt`` (DoE
    security-audit 2026-07-31: 240 such entries corroborated on disk). A
    path that is still absolute after normalization is SKIPPED (fail-open,
    advisory-only — this function's return-True-always contract already
    covers a skip; no touched.txt write happens for it).

    Resolution prefers the platform-injected session id directly —
    ``CLAUDE_SESSION_ID`` override, then ``CLAUDE_CODE_SESSION_ID`` (Claude
    Code >= ~2.1.150). That is O(1) and unambiguous. NOTE: this fast path reads
    ONLY those two env vars — it does NOT consult ``COORDINATOR_SESSION_ID`` or
    the cwd sentinel (that is deliberate; it is NOT the full 4-tier
    ``resolve_session_id`` chain). Only when NEITHER env var is set does it fall
    back to ``liveness.live_session_ids`` (O(n) over every session dir) and
    claim ONLY when EXACTLY ONE session is live (otherwise attribution is
    ambiguous — skip).

    ALWAYS returns True (bash ``return 0`` — fail-open: attribution is advisory
    and never blocks the caller). Appends via ``atomic_dedup_append``.

    ``path`` is REQUIRED — empty raises ValueError.
    """
    if not path:
        raise ValueError("path required")

    normalized = scope.normalize_touch_path(path, cwd)
    if normalized is None:
        # STILL absolute after normalization — skip (fail-open, advisory
        # only). Mirrors scope.touch()'s own guard; see this function's
        # docstring for why this cannot be inlined as a second dialect.
        print(
            f"coordinator-session: self-claim path {path!r} is still "
            f"absolute after normalization — skipping (would corrupt the "
            f"relative-path scope set)",
            file=sys.stderr,
        )
        return True
    entry = normalized

    # Fast path: platform tells us our own session id directly (these two env
    # vars ONLY — deliberately not the full resolve_session_id chain).
    sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get(
        "CLAUDE_CODE_SESSION_ID"
    ) or ""
    if sid:
        sdir = core.session_dir(sid, cwd)
        if not sdir:
            return True
        if not Path(sdir).is_dir():
            return True  # session dir gone — nothing to claim against
        try:
            touch_record.append_event(
                os.path.join(sdir, scope._TOUCH_RECORD_FILENAME),
                session_id=sid,
                agent_id=None,
                verb=touch_record.VERB_TOUCH,
                path=entry,
                kind=touch_record.KIND_WRITE,
            )
        except (OSError, ValueError) as exc:
            # fail-open — self-claim attribution is advisory and must never
            # block the caller; surface the failure for debugging.
            print(
                f"coordinator-session: self-claim append failed for {entry} "
                f"(sid {sid}) — advisory only: {exc}",
                file=sys.stderr,
            )
        return True

    # Fallback (no session env var): enumerate live sessions; claim only when
    # EXACTLY ONE is live (otherwise attribution is ambiguous — skip).
    sids = liveness.live_session_ids(cwd)
    count = len(sids)
    if count == 0:
        print(
            f"coordinator-session: no active session found — "
            f"skipping self-claim for {entry}",
            file=sys.stderr,
        )
        return True
    if count > 1:
        print(
            f"coordinator-session: {count} live sessions (ambiguous) — "
            f"skipping self-claim for {entry}",
            file=sys.stderr,
        )
        return True
    sid = next(iter(sids))
    sdir = core.session_dir(sid, cwd)
    if not sdir:
        return True
    try:
        touch_record.append_event(
            os.path.join(sdir, scope._TOUCH_RECORD_FILENAME),
            session_id=sid,
            agent_id=None,
            verb=touch_record.VERB_TOUCH,
            path=entry,
            kind=touch_record.KIND_WRITE,
        )
    except (OSError, ValueError) as exc:
        # fail-open — self-claim attribution is advisory and must never
        # block the caller; surface the failure for debugging.
        print(
            f"coordinator-session: self-claim append failed for {entry} "
            f"(sid {sid}) — advisory only: {exc}",
            file=sys.stderr,
        )
    return True
