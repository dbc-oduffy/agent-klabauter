"""
coordinator_core.ops.session.reap — session.reap op (Class B cadence-gated reaper).

Purpose: Reap stale/orphaned session substrate from .coordinator-local/coordinator-sessions/.
Three sub-reaps run behind the shared 12h .last-reap cadence gate:
  (i)  Stale sessions (last_activity > 24h inactive) → .archive/<sid>-<YYYY-MM-DD>/
  (ii) Stale agent dirs (newest-member mtime > 24h, AND no unreadable-legacy /
       dirty-touched-path refusal — see "Sub-reap (ii) dirty-touched-path
       refusal" below) → .archive/_agents-<aid>-<YYYYMMDD>/
  (iv) Stale agent-archive prune: .archive/_agents-* entries older than
       _AGENT_ARCHIVE_RETENTION_SECONDS (14d mtime) → rm -rf. Behind the same
       12h gate as (i)/(ii); prunes what (ii) archives but never deletes.

Sub-reap (ii) dirty-touched-path refusal (C6,
state/bug-backlog/2026-08-27-session-reap-sub-reap-ii-archives-an-age-f0743291e7c9.yaml):
before archiving, sub-reap (ii) now refuses a dir carrying ONLY the retired
`touched.txt` record (claims unreadable by the current `touch-record.jsonl`
seam — same R3a rail `reap_orphaned_agent_dirs._has_unreadable_legacy_record`
applies) and a dir whose readable touched paths are still dirty in the
caller's working tree (same R3 rail `reap_orphaned_agent_dirs._dirty_paths` /
`_touched_path_is_dirty` apply) — both reused directly from that module via a
deferred import (see `_reap_stale_agents`) rather than re-derived, so the two
reapers cannot drift on what "still dirty" means. This closes the gap named
by `reap_orphaned_agent_dirs`'s own R3a scope note: a legacy-only dir holding
genuinely dirty uncommitted work was refused by that stricter reaper and
still reachable by this looser one. Liveness (R1/R2) is deliberately NOT
ported here — unlike `reap_orphaned_agent_dirs`, this sub-reap also reaps
agent dirs with no `em-session-id.txt` owner at all (by design, see
sub-reap (ii)'s own history), and an unconditional "unknown ownership fails
closed" rail would newly make those permanently unreapable, which is a wider
behavioural change than this row's named risk (dirty uncommitted work)
requires.

Sub-reap (iii) (orphaned claim dirs) was deleted under DR-344's kill bar, with
its predicate and its per-repo op. No op culls claim dirs; session.reap carries
only its own sub-reaps (i)/(ii)/(iv)-(vi).

Kept runs: every move, rmdir and delete above, and the test-residue purge, first
asks the repo's keep list (``ops.kept_runs``); an unreadable reader keeps all.
The result carries ``kept_runs_unmatched`` when non-empty.

Class-B safety contract (NOT DR-211 git-archival — untracked .git/ substrate):
  - Per-record idempotency: if archive dest already exists, skip (no error).
  - Liveness: ONLY via resolve_live_session_ids — NEVER raw pid.
  - Fail-closed-to-keep: on any liveness-check error or meta-read failure,
    DEFER (keep the record) — untracked-substrate removal is NOT git-reversible;
    mirrors the bash oracle's "bias to life" posture.
  - .last-reap cadence gate: 12h minimum, implemented via file-mtime persistence.
    NOT flock — .last-reap is a long-lived persistence marker, not a short-held
    write-critical-section (session-state-contract.md § Negative-Spec).

Cadence: only sub-reaps (i)/(ii)/(iv)/(v) sit behind the 12h gate here.
  session.boot_sweep does NOT invoke session.reap
  directly (it would mix Class-B untracked rm-rf into boot_sweep's DR-211
  tracked-archival safety identity) — session.reap is invoked by coordinator-content-repo's
  SessionStart trampoline coordinator/hooks/scripts/sweep-boot.py :: _reap_sessions
  (boot cadence, registered 6c17f8275 on 2026-08-25). That leg pre-gates on an 11h
  .last-reap mtime, deliberately SHORTER than _CADENCE_SECONDS below, so this
  op stays the authority: a drifted constant there can only over-spawn, never
  suppress. The prior caller, session-init, was deleted 2026-07-15 and this op
  ran on nothing at all for six weeks before that leg landed
  (state/bug-backlog/2026-08-15-session-archive-dir-grows-without-a-prune-0b5c80ee.yaml);
  the caller living in a sibling repo is why that outage was silent here.

Self-registration: importing this module calls
register_op("session.reap", _handler) as a side-effect, and
register_op("session.audit_unreapable", _handler_audit_unreapable), the read-only
observability half of the uuid-shape gate: session.reap reports the gate-rejected
population as a DEBUG count by D1 contract, and that op reports its NAMES,
mutating nothing.
Add this module to coordinator_core/ops/__init__.py (C5) to trigger registration.

Spec backlinks:
  - Plan: docs/plans/2026-07-06-strang-11-b8-session-init-op-absorption.md § C4
  - Port of: coordinator-session.sh (DoE e34f2484, 2026-07-22)
    cs_reap_stale, cs_reap_agents, cs_reap_stale_claims
  - session-state-contract.md § Negative-Spec: mkdir/flock decision (long-lived vs. ms-scope)

Negative-spec:
  - Does NOT use _common.archive_and_commit — substrate is untracked .coordinator-local/coordinator-sessions/
    and no git commit is performed.
  - Does NOT commit to git — mutation is directory mv/rm only; DR-211 git bounds do NOT apply.
  - Does NOT use raw pid (kill -0 / ps -p / psutil.pid_exists) for liveness checks.
    The cs_reap_stale shell uses _cs_pid_alive as a belt-and-braces guard over 24h
    inactivity; that check is NOT ported because in-harness meta.json pid is always a
    dead hook $$ (plan anti-scope), and resolve_live_session_ids is the canonical key.
  - Does NOT use flock for .last-reap cadence gate — file-mtime persistence is correct
    for a long-lived 12h marker; flock is for short-held (ms) write-critical-section on
    POSIX (session-state-contract.md § Negative-Spec, PM-ratified 2026-07-06).
  - Does NOT treat params.repo_root as the path source — D3 check only.
  - Does NOT expose a dry_run/candidate_ids two-phase contract — this is not a fleet op;
    it has no cockpit-facing reviewer loop.
  - Does NOT cull claim dirs: sub-reap (iii) was deleted under DR-344's kill bar.
"""

from __future__ import annotations
import sys

import asyncio
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.liveness import resolve_live_session_ids
from coordinator_core.ops.deletion_journal import DeletionJournal
from coordinator_core.ops.fleet._common import (
    _sessions_dir,
    build_setup_error_result,
    check_repo_root,
)
from coordinator_core.session.liveness import (
    _NON_SESSION_DIR_NAMES,
    session_abandoned,
)

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Threshold constants (mirrors shell cs_reap_stale / cs_reap_agents)
# ---------------------------------------------------------------------------

_SESSION_STALE_SECONDS: int = 24 * 3600   # 24h inactivity → stale session
_AGENT_STALE_SECONDS: int = 24 * 3600     # 24h mtime → stale agent dir
_CADENCE_SECONDS: int = 12 * 3600         # 12h minimum between reap runs
_AGENT_ARCHIVE_RETENTION_SECONDS: int = 14 * 24 * 3600  # 14d mtime → prune .archive/_agents-*
# Session archives hold dispatched-agents.txt/meta.json that attribution and
# LoE rollups read, so they keep a longer window than agent ledgers. EM
# default, reversible: widen here if a reader needs deeper history.
_SESSION_ARCHIVE_RETENTION_SECONDS: int = 30 * 24 * 3600
_SESSION_ARCHIVE_NAME_RE = re.compile(r"^[^_.].*-\d{4}-\d{2}-\d{2}$")

# _sessions_dir: imported above from ops.fleet._common, re-exported via this
# module's namespace for existing test imports (coordinator_core.ops.session.reap._sessions_dir).

# Positive uuid-shape gate for sub-reap (i)'s candidate loop (C2,
# docs/plans/2026-08-26-the-reaper-identifies-sessions-positively.md). Same
# literal as coordinator_core/session/tests/test_liveness.py ::
# test_every_non_uuid_real_child_is_denylisted_or_a_file (lowercase-only, no
# version/variant-nibble strictness). Defined locally rather than imported
# from session.liveness — that module has no uuid regex of its own (only
# comments naming the test) — deliberately: the two literals are expected to
# stay identical in SHAPE while the two surfaces' failure directions differ
# (D3). Lowercase-only by the same established shape, so an uppercase-hex id
# is also permanently unreapable here — a keep-direction (safe) consequence.
_SESSION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _last_reap_path(sessions_dir: Path) -> Path:
    """Return the .last-reap cadence marker path: <sessions_dir>/.last-reap."""
    return sessions_dir / ".last-reap"


# ---------------------------------------------------------------------------
# Cadence gate — file-mtime persistence (NOT flock)
# ---------------------------------------------------------------------------

def _cadence_elapsed(sessions_dir: Path) -> bool:
    """Return True if >= 12h have elapsed since the last reap, or if marker is absent.

    Uses mtime of <sessions_dir>/.last-reap for persistence — NOT flock.
    Flock is for short-held (ms) write-critical-section locks; this 12h gate is a
    long-lived session-scoped persistence marker where mtime is the correct primitive
    (session-state-contract.md § Negative-Spec, PM-ratified 2026-07-06).

    Returns True (proceed with reap) on any OSError reading the marker.
    """
    marker = _last_reap_path(sessions_dir)
    if not marker.exists():
        return True  # never reaped — proceed
    try:
        mtime = marker.stat().st_mtime
        elapsed = datetime.now(tz=timezone.utc).timestamp() - mtime
        return elapsed >= _CADENCE_SECONDS
    except OSError:
        return True  # can't read marker — assume elapsed; proceed with reap


def _touch_last_reap(sessions_dir: Path) -> None:
    """Update .last-reap mtime to now (or create if absent)."""
    marker = _last_reap_path(sessions_dir)
    try:
        marker.touch()
    except OSError as exc:
        _LOG.warning("session.reap: could not update .last-reap marker at %s: %s", marker, exc)


# ---------------------------------------------------------------------------
# Timestamp / metadata helpers
# ---------------------------------------------------------------------------

def _now_utc_epoch() -> float:
    """Return current UTC time as a Unix timestamp float."""
    return datetime.now(tz=timezone.utc).timestamp()


def _today_str() -> str:
    """Return today as YYYY-MM-DD (UTC)."""
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


def _today_compact() -> str:
    """Return today as YYYYMMDD (UTC) — used in .archive/_agents-<aid>-<YYYYMMDD>/."""
    return datetime.now(tz=timezone.utc).strftime("%Y%m%d")


def _read_meta_json(session_dir: Path) -> Optional[dict]:
    """Read meta.json from a session directory; return None on any error.

    Returns None (not raises) on missing file, invalid JSON, or any OSError so
    callers can apply fail-closed-to-keep semantics on None.
    """
    meta_path = session_dir / "meta.json"
    try:
        text = meta_path.read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, json.JSONDecodeError, ValueError):
        print(f"skip: _read_meta_json: text = meta_path.read_text(encoding=\"utf-8\") failed: {sys.exc_info()[1]}", file=sys.stderr)
        return None


def _staleness_basis_mtime(session_dir: Path) -> float:
    """Newest mtime among a session dir's own files, or 0.0 if it cannot be read.

    The staleness basis for a session dir carrying NO ``meta.json`` — the same
    primitive sub-reap (ii) already uses for agent dirs
    (``_reap_stale_agents``: ``max(entry.stat().st_mtime for entry in files)``),
    reused deliberately rather than re-derived, so both sub-reaps answer "when
    did anything here last happen" the same way.

    NOT ``session/liveness.py :: newest_record_mtime``, and deliberately not
    routed through it — the two answer different questions and diverge on
    purpose. This one asks "is it safe to ARCHIVE this directory", so counting
    every file is the conservative direction: more files means newer means
    less likely to be reaped, and ``0.0`` fails closed to KEEP. That one asks
    "did this session do WORK recently", where counting a write-once file
    manufactures a phantom-live peer, so it excludes ``em-session-id.txt`` and
    returns ``None`` — a different sentinel with a different contract.

    Named for its own question rather than sharing that function's name (it
    was ``_newest_record_mtime`` until 2026-08-26) because the collision was
    the hazard: a grep returned two implementations with opposite exclusion
    policies and opposite sentinels, and either plausible "de-duplication"
    silently breaks one caller — pointing this at ``liveness``'s helper swaps
    the sentinel and starts excluding a file this basis wants counted, while
    dropping ``liveness``'s exclusion list re-introduces the permanently-recent
    agent dir its AC6 exists to kill.

    0.0 is the same "unknown timestamp" sentinel ``_parse_last_activity``
    returns, and callers must treat it as fail-closed-to-keep. An EMPTY dir
    also reads 0.0 — ``max()`` over no entries is not a staleness answer, and a
    dir with nothing in it has no evidence of age either way.
    """
    try:
        files = [e for e in session_dir.iterdir() if e.is_file()]
        if not files:
            return 0.0
        return max(e.stat().st_mtime for e in files)
    except OSError as exc:
        print(
            f"skip: _staleness_basis_mtime: iterdir/stat failed: {exc}",
            file=sys.stderr,
        )
        return 0.0


def _parse_last_activity(meta: dict) -> float:
    """Return last_activity as UTC epoch float, or 0.0 on any parse failure.

    0.0 is the sentinel for "unknown timestamp" — callers must treat 0.0 as
    fail-closed-to-keep (mirrors shell cs_reap_stale: epoch=0 → skip reap).

    Normalises trailing 'Z' → '+00:00' for fromisoformat() compatibility on
    Python < 3.11, where datetime.fromisoformat does not accept 'Z'.
    """
    raw = (meta.get("last_activity") or "").strip()
    if not raw:
        return 0.0
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        return dt.timestamp()
    except (ValueError, TypeError):
        print(f"skip: _parse_last_activity: if raw.endswith(\"Z\"): failed: {sys.exc_info()[1]}", file=sys.stderr)
        return 0.0


class _KeepEverything:
    def holds(self, path) -> bool:
        return True

    def report(self) -> list:
        return []


def _open_kept(repo_root, deleter: str = "session.reap"):
    """One keep-list pass for `deleter`; its `holds(path)` is asked before each move or delete."""
    try:
        from coordinator_core.ops import kept_runs

        return kept_runs.open_pass(repo_root, deleter)
    except Exception as exc:  # noqa: BLE001 -- invariant: an unreadable keep list keeps everything
        print(f"skip: {deleter}: keep list reader failed, keeping everything: {exc}", file=sys.stderr)
        return _KeepEverything()


# ---------------------------------------------------------------------------
# Sub-reaper (i): stale sessions
# ---------------------------------------------------------------------------

def _log_gate_rejected(count: int) -> None:
    """Emit the uuid-shape-gate rejection tally, count-only and spawn-free.

    Shared by BOTH loops in `_reap_stale_sessions` — the ordinary candidate
    loop and the fail-closed liveness-error loop. The two applied the same
    gate but only one counted it, so under a liveness failure the
    gate-rejected population vanished from the op's output with zero signal;
    a shared emitter is what keeps that asymmetry from re-opening.

    Stays a count, never a list, per D1 (docs/plans/2026-08-26-the-reaper-
    identifies-sessions-positively.md): `session.reap`'s reporting contract is
    count-only and spawn-free. The NAMES are the separate, read-only
    `session.audit_unreapable` op's job — an operator diagnosing hub growth
    reads that, not a widened reap envelope.
    """
    if count:
        _LOG.debug(
            "session.reap: uuid-shape gate rejected %d non-session candidate(s) "
            "(count only, not a list — this is the permanently-unreapable "
            "population; names via the session.audit_unreapable op)",
            count,
        )


def _reap_stale_sessions(
    sessions_dir: Path,
    live_sids: frozenset,
    liveness_error: Optional[str],
    cwd: Optional[str] = None,
    kept=None,
) -> Tuple[List[str], List[dict], List[dict]]:
    """Sync: move stale session dirs (last_activity > 24h) to .archive/.

    Returns (reaped_sessions, deferred, failed).

    liveness_error: when non-None, resolve_live_session_ids failed before this call —
    all sessions are deferred (fail-closed-to-keep), no reaping occurs.

    Stale criterion: last_activity > 24h AND (sid NOT in live_sids OR the
    live-witness session is independently abandoned per
    ``session.liveness.session_abandoned`` — C5, docs/plans/2026-08-19-
    abandonment-is-its-own-verdict.md). A live-witness session that is NOT
    abandoned still short-circuits here exactly as before this change: the
    liveness skip is untouched for the ordinary live case, and only an
    abandoned live-witness session is let past it so the existing 24h check
    (below) can do its job — ``session_abandoned`` is itself fail-closed
    toward NOT-abandoned on thin/absent evidence (see its own docstring), so
    this can only ever narrow the liveness skip, never widen reaping beyond
    what the 24h check already gates.
    Unknown timestamp (epoch=0) → defer (fail-closed-to-keep).
    Live, non-abandoned session (in live_sids) → keep.
    Archive dest already exists → skip (per-record idempotency).
    """
    reaped: List[str] = []
    deferred: List[dict] = []
    failed: List[dict] = []

    if not sessions_dir.is_dir():
        return reaped, deferred, failed

    if liveness_error is not None:
        # Fail-closed: liveness resolution failed — defer ALL sessions.
        # Gated on the same uuid-shape positive test as the main loop below
        # (C2) so this defers[] list stops naming non-session stores it can
        # never reap anyway — it defers everything, so it cannot cull a
        # store, but it must not report one as a deferred session either.
        gate_rejected_count = 0
        for sdir in sorted(sessions_dir.iterdir()):
            if not sdir.is_dir():
                continue
            if sdir.name.startswith("."):
                # Traversal skip, ordered BEFORE the gate exactly as in the
                # main loop: `.archive`/`.agents`/`.last-reap` are not session
                # candidates at all, so they are not gate rejections either.
                # Absent this skip the two loops report different populations
                # under the same name, which is worse than reporting none.
                continue
            if not _SESSION_UUID_RE.match(sdir.name):
                gate_rejected_count += 1
                continue
            deferred.append({
                "id": sdir.name,
                "reason": f"resolve_live_session_ids failed — deferred (fail-closed): {liveness_error}",
            })
        _log_gate_rejected(gate_rejected_count)
        return reaped, deferred, failed

    now_epoch = _now_utc_epoch()
    archive_root = sessions_dir / ".archive"

    gate_rejected_count = 0
    for sdir in sorted(sessions_dir.iterdir()):
        if not sdir.is_dir():
            continue
        sid = sdir.name
        if sid.startswith("."):
            continue  # skip .archive, .agents, .last-reap sentinel — traversal, not a session question

        # Positive uuid-shape gate (C2): the FIRST discriminator after the
        # dot-prefix skip. A candidate that is not uuid-shaped is not a
        # session directory, full stop — this replaces the exclusion-list
        # test that used to run here as the primary discriminant.
        if not _SESSION_UUID_RE.match(sid):
            gate_rejected_count += 1
            continue

        # Everything below is subordinate belt-and-braces (D3): unreachable
        # for any name the gate above already rejected, and that
        # unreachability is the proof they are no longer load-bearing. Left
        # in place rather than deleted so a future uuid-shaped collision
        # (unlikely, not impossible) still gets the old protection.
        if sid.startswith("_"):
            # `_`-prefix already means "not a session" in this hub: sub-reap
            # (ii) writes its archive entries as `.archive/_agents-<aid>-<date>`
            # by the same convention. Honoured here so a co-located store that
            # follows it is covered WITHOUT needing a name added to the
            # denylist first — a denylist is a rule discharged by someone
            # remembering to extend it, and the store that gets forgotten is
            # the one nobody is looking at.
            #
            # Concretely: `_branch-overrides/overrides.log` (coordinator-content-repo-em,
            # 2026-08-26) is an append-only audit trail of
            # COORDINATOR_OVERRIDE_BRANCH uses, 51 days cold, in a sibling
            # tree that runs this engine. NO code in this repo writes it —
            # the only in-tree reference is an archived cross-repo memo — so
            # it could not have been anticipated by name from here. Same
            # class as `reconcile-history`, which IS denylisted; reaping it is
            # non-destructive on its own, but a store that moves to .archive
            # and is then silently re-created empty on next write is a quiet
            # audit-trail truncation.
            continue
        if sid in _NON_SESSION_DIR_NAMES:
            # NOT sessions: `decisions/` (thousands of records), the three
            # claim stores, `logs/`, `reconcile-history/` (the file DR-300 is
            # about), `workflow-fires/`, `hook-observations/`, `no-session/`,
            # `agent-sessions-locks/`. They are co-located in the hub and this
            # loop would otherwise treat each as a candidate session.
            #
            # This skip became LOAD-BEARING with the absent-meta fallback added
            # directly below. Before it, these dirs were protected by accident:
            # none carries a meta.json, so every one of them hit the
            # unconditional fail-closed defer and was kept for the wrong
            # reason. Routing absent-meta to a newest-file-mtime staleness
            # check removed that accidental protection — a quiet repo would
            # then have seen `decisions/` or `reconcile-history/` go 24h cold
            # and be ARCHIVED as a stale session. The empty claim stores would
            # still have read 0.0 and kept, which is precisely what would have
            # made the loss look partial and random rather than systematic.
            #
            # NOT shared with `session.liveness` (C2, reversing the prior
            # comment here): the two surfaces now identify sessions
            # differently ON PURPOSE. This loop's failure direction is KEEP —
            # a false negative (a real session the uuid gate rejects) just
            # retains a directory a day longer, no harm done. `live_session_
            # ids`' failure direction is claim-visibility, where a false
            # negative is claim theft — a much sharper cost. The 2026-08-08
            # rejection of a shared allowlist/denylist stands for liveness
            # and is not overturned here
            # (state/lessons/2026-08-12-an-allowlist-inverted-answers-a-
            # differen-39eb90586b5e.yaml: sharing a constant is wrong
            # precisely when its callers don't fail the same way). This
            # comment records that deliberate divergence rather than a
            # shared check.
            continue

        # Liveness check: if the session registry says this sid is live, keep it
        # — UNLESS that live witness is itself abandoned (C5): abandonment is a
        # second, independent release condition, mirroring compute_scope's (C4)
        # `live_ids is not None and other_id not in live_ids` + `session_abandoned`
        # widening. This does not remove the skip for the ordinary live case.
        if sid in live_sids and not session_abandoned(sid, cwd):
            continue  # live, not abandoned — keep

        # Read meta.json to get last_activity.
        #
        # ABSENT and CORRUPT are different questions, and `_read_meta_json`
        # collapses them (missing-file and JSONDecodeError share one `return
        # None` leg). Deferring on both made this sub-reap unable to reap a
        # record-less dir AT ANY AGE: the defer fires before the staleness
        # computation, so the 24h threshold below is never reached. That turned
        # the reaper — the documented backstop for a session that died without
        # a SessionEnd, and so never archived — into the reason such a dir is
        # stranded permanently rather than merely un-archived. Measured across
        # two trees (coordinator-content-repo-em, 2026-08-26): of the >30d unreaped dirs, 37
        # of 37 in coordinator-content-repo and 9 of 9 here carry no meta.json, and NONE
        # carries one. Absent meta.json is not a partial signal for the stuck
        # population, it is the whole discriminant.
        #
        # Corrupt STAYS deferred — a meta.json that exists but will not parse is
        # genuinely ambiguous, and fail-closed-to-keep is the right answer to
        # ambiguity. A dir with no meta.json at all whose newest file has not
        # been touched in 24h is not ambiguous, and sub-reap (ii) already models
        # the answer: `_reap_stale_agents` keys staleness on newest-contained-
        # file mtime with no meta involved at all.
        meta = _read_meta_json(sdir)
        if meta is None:
            if (sdir / "meta.json").exists():
                # Present but unreadable — the ambiguous case; defer.
                deferred.append({
                    "id": sid,
                    "reason": "meta.json unreadable — deferred (fail-closed-to-keep)",
                })
                continue
            # Absent — fall back to the newest-contained-file mtime. Note the
            # liveness skip above cannot have saved a dir on this path: a
            # session with no meta.json is outside `live_session_ids`' scan
            # scope by construction (that absence is the very defect landed at
            # 6bf7fc291), so this mtime is the ONLY thing standing between a
            # record-less dir and the archive. It is held to the same 24h
            # threshold as every other session, not a looser one.
            last_activity_epoch = _staleness_basis_mtime(sdir)
        else:
            last_activity_epoch = _parse_last_activity(meta)
        if last_activity_epoch == 0.0:
            # Unknown timestamp — defer (fail-closed-to-keep).
            # Mirrors shell cs_reap_stale: "epoch=0 → skip reap".
            deferred.append({
                "id": sid,
                "reason": (
                    "last_activity absent/unparseable, and no readable record "
                    "mtime to fall back to — deferred (fail-closed-to-keep)"
                ),
            })
            continue

        inactive_for = now_epoch - last_activity_epoch
        # Clock-skew clamp (mirrors shell cs_reap_stale NTP/VM-resume guard).
        if inactive_for < 0:
            inactive_for = 0.0

        if inactive_for <= _SESSION_STALE_SECONDS:
            continue  # active within threshold — keep

        # Removed dead re-check. live_sids is a frozenset
        # captured once via resolve_live_session_ids; it cannot be updated by a
        # concurrent session-init. The 24h _SESSION_STALE_SECONDS threshold is the
        # actual freshness guard: a brand-new session has a recent last_activity and
        # is kept by the inactivity check above, not by a liveness re-read here.

        # Build archive destination: <sessions_dir>/.archive/<sid>-<YYYY-MM-DD>
        archive_dest = archive_root / f"{sid}-{_today_str()}"

        # Per-record idempotency: if dest already exists, skip (mirrors cs_archive).
        if archive_dest.exists():
            _LOG.debug(
                "session.reap: stale session %s already archived at %s — skip (idempotent)",
                sid, archive_dest,
            )
            continue

        if kept is not None and kept.holds(sdir):
            continue

        # Move (mirrors cs_archive shell mv).
        try:
            archive_root.mkdir(parents=True, exist_ok=True)
            sdir.rename(archive_dest)
            _LOG.info("session.reap: reaped stale session %s → %s", sid, archive_dest)
            reaped.append(sid)
        except OSError as exc:
            if archive_dest.exists():
                # Concurrent reaper already moved it — idempotent (mirrors shell mv/ENOENT note).
                _LOG.debug(
                    "session.reap: concurrent reap of session %s (dest now exists) — skip",
                    sid,
                )
            else:
                failed.append({"id": sid, "reason": f"mv failed: {exc}"})

    _log_gate_rejected(gate_rejected_count)

    return reaped, deferred, failed


# ---------------------------------------------------------------------------
# Sub-reaper (ii): stale agent dirs
# ---------------------------------------------------------------------------

def _reap_stale_agents(
    sessions_dir: Path,
    repo_root: Optional[Path] = None,
    journal: Optional[DeletionJournal] = None,
    kept=None,
) -> Tuple[List[str], List[dict], List[dict]]:
    """Sync: move stale agent dirs (newest contained file mtime > 24h) to .archive/.

    Returns (reaped_agents, deferred, failed).

    Stale criterion: newest mtime among the dir's files > 24h — deliberately
    NOT keyed on one record filename. Keying it on `touched.txt` left every
    agent dir that never got one (a dispatched agent that touched no file)
    unreapable forever; see the body for the measured population and for the
    prospective `touch-record.jsonl` rename this shape is also proof against.
    No files at all → rmdir the empty agent dir (mirrors shell cs_reap_agents).
    Unreadable mtime → defer (fail-closed-to-keep).
    Archive dest already exists → skip (per-record idempotency).

    repo_root (C6, see module docstring "Sub-reap (ii) dirty-touched-path
    refusal"): when given, a dir past the age gate is additionally refused
    (deferred, fail-closed-to-keep) when it carries ONLY the retired
    `touched.txt` record (R3a — claims unreadable by the current seam), or
    when a readable touched path is still dirty in `repo_root`'s working
    tree (R3). Both rails are reused from `reap_orphaned_agent_dirs` via a
    deferred import (see the loop body) — not re-derived. When `repo_root`
    is None (a caller that supplies no repo, e.g. a direct unit-test call),
    this refusal is skipped entirely rather than fail-closed on every
    candidate: there is no working tree to check dirt against, and treating
    "nothing to check against" as "assume dirty" would revert this sub-reap
    to permanently unreapable for every caller that cannot supply a repo
    root, which is a different failure than the one this row named.
    """
    reaped: List[str] = []
    deferred: List[dict] = []
    failed: List[dict] = []

    agents_base = sessions_dir / ".agents"
    if not agents_base.is_dir():
        return reaped, deferred, failed

    # Deferred import: `reap_orphaned_agent_dirs` imports `_today_compact`
    # from THIS module at its own top level, so importing it back at this
    # module's top level would be a real load-time cycle. Deferring to
    # first-use here is safe — by the time this function runs, this module
    # has always finished its own top-level initialization, regardless of
    # which of the two modules a caller imports first.
    from coordinator_core.ops import reap_orphaned_agent_dirs as _orphan_reap

    dirty_paths: Optional[set] = None  # computed at most once, lazily, below

    now_epoch = _now_utc_epoch()
    archive_root = sessions_dir / ".archive"

    for adir in sorted(agents_base.iterdir()):
        if not adir.is_dir():
            continue
        aid = adir.name
        if aid.startswith("."):
            continue

        # Staleness is keyed on the NEWEST file in the agent dir, not on one
        # record filename.
        #
        # THE OBSERVED DEFECT: an agent dir that holds `em-session-id.txt` but
        # never got a `touched.txt` -- a dispatched agent that touched no file
        # -- was IMMORTAL. Absent that one name this loop fell to the rmdir
        # arm below, which raises OSError on a dir that is not empty (the
        # back-pointer is still in it) and was swallowed best-effort, so the
        # dir was neither archived nor removed, on every pass, forever.
        # Measured on this box: 175 such dirs already past the staleness
        # window, 114 more not yet due, against 219 that carry `touched.txt`
        # and reaped normally. The residue accumulates on
        # `scope.compute_scope`'s Step 3b scan, which pays a read plus several
        # stats per dir on the commit hot path.
        #
        # SECOND, PROSPECTIVE REASON, and it is why this is keyed on mtime
        # rather than on a widened filename list: the touched-files record
        # redesign renames this record to `touch-record.jsonl` (plus rotated
        # siblings). A name-keyed predicate would silently acquire the same
        # total functional stop at that cutover. A max-over-all-files probe
        # cannot: an unrecognised filename can only hold the mtime newer and
        # DEFER a reap, which is this function's existing fail-closed-to-keep
        # direction, never cause an early one.
        try:
            files = [entry for entry in adir.iterdir() if entry.is_file()]
        except OSError as exc:
            print(f"skip: _reap_stale_agents: iterdir failed: {exc}", file=sys.stderr)
            deferred.append({
                "id": aid,
                "reason": f"agent dir listing failed — deferred (fail-closed-to-keep): {exc}",
            })
            continue

        if not files:
            # Genuinely empty agent dir — rmdir best-effort (mirrors shell
            # cs_reap_agents). Reached only when the dir holds no file at all,
            # so this no longer competes with the record-bearing case above.
            if kept is not None and kept.holds(adir):
                continue
            try:
                adir.rmdir()
                _LOG.debug("session.reap: removed empty agent dir %s", aid)
            except OSError:
                pass  # concurrent writer or non-empty subdir — best-effort
            continue

        try:
            mtime = max(entry.stat().st_mtime for entry in files)
        except OSError as exc:
            print(f"skip: _reap_stale_agents: mtime = max(entry.stat().st_mtime) failed: {exc}", file=sys.stderr)
            deferred.append({
                "id": aid,
                "reason": f"agent record stat failed — deferred (fail-closed-to-keep): {exc}",
            })
            continue

        elapsed = now_epoch - mtime
        if elapsed < 0:
            elapsed = 0.0  # clock-skew clamp

        if elapsed <= _AGENT_STALE_SECONDS:
            continue  # agent still active

        # C6 dirty-touched-path refusal (module docstring "Sub-reap (ii)
        # dirty-touched-path refusal"). R3a first: a legacy-only touch
        # record reads as empty, not as "touched nothing" — refuse rather
        # than let R4-shaped age alone carry a pre-migration dir to archive.
        if _orphan_reap._has_unreadable_legacy_record(adir):
            deferred.append({
                "id": aid,
                "reason": (
                    "legacy-only touched.txt with no touch-record.jsonl -- "
                    "claims unreadable by the current seam, fail-closed "
                    "(ported from reap_orphaned_agent_dirs R3a)"
                ),
            })
            continue

        if repo_root is not None:
            touched_paths = _orphan_reap._read_touched_paths(adir)
            if touched_paths:
                if dirty_paths is None:
                    dirty_paths = _orphan_reap._dirty_paths(repo_root)
                dirty_reason = _orphan_reap._touched_path_is_dirty(touched_paths, dirty_paths)
                if dirty_reason:
                    deferred.append({"id": aid, "reason": dirty_reason})
                    continue

        # Build archive destination: <sessions_dir>/.archive/_agents-<aid>-<YYYYMMDD>
        archive_dest = archive_root / f"_agents-{aid}-{_today_compact()}"

        if archive_dest.exists():
            _LOG.debug(
                "session.reap: stale agent %s already archived at %s — skip (idempotent)",
                aid, archive_dest,
            )
            continue

        if kept is not None and kept.holds(adir):
            continue

        # Move (mirrors shell: mv "$adir" "$target" || rm -rf "$adir").
        try:
            archive_root.mkdir(parents=True, exist_ok=True)
            adir.rename(archive_dest)
            _LOG.info("session.reap: reaped stale agent %s → %s", aid, archive_dest)
            reaped.append(aid)
        except OSError as exc:
            if archive_dest.exists():
                # Concurrent reaper moved it — idempotent.
                _LOG.debug(
                    "session.reap: concurrent reap of agent %s (dest now exists) — skip", aid
                )
            else:
                # Move failed and dest absent — fallback rm (mirrors shell || rm -rf "$adir").
                try:
                    if journal is not None:
                        journal.before([(adir, None)])
                    shutil.rmtree(str(adir))
                    if journal is not None:
                        journal.after(adir)
                    _LOG.info("session.reap: reaped stale agent %s (fallback rm) after mv err: %s", aid, exc)
                    reaped.append(aid)
                except OSError as rm_exc:
                    if journal is not None:
                        journal.after(adir, error=rm_exc)
                    failed.append({"id": aid, "reason": f"mv failed ({exc}); rm fallback failed: {rm_exc}"})

    return reaped, deferred, failed


# ---------------------------------------------------------------------------
# Sub-reaper (iv): stale agent-archive prune
# ---------------------------------------------------------------------------

def _prune_stale_session_archive(
    sessions_dir: Path, journal: Optional[DeletionJournal] = None, kept=None
) -> Tuple[List[str], List[dict]]:
    """Sub-reap (v): delete `.archive/<sid>-<YYYY-MM-DD>/` session archives
    older than `_SESSION_ARCHIVE_RETENTION_SECONDS`. `_agents-*` entries and
    any name not matching the session-archive shape are never touched."""
    return _prune_archive_entries(
        sessions_dir,
        lambda name: bool(_SESSION_ARCHIVE_NAME_RE.match(name)),
        _SESSION_ARCHIVE_RETENTION_SECONDS,
        journal,
        kept,
    )


def _prune_stale_agent_archive(
    sessions_dir: Path, journal: Optional[DeletionJournal] = None, kept=None
) -> Tuple[List[str], List[dict]]:
    """Sync: delete .archive/_agents-* entries older than the retention window.

    Sub-reap (ii) moves stale agent dirs into .archive/_agents-<aid>-<YYYYMMDD>/
    but never prunes them — this is the retention prune that closes that leak.

    Confined to archive_root's "_agents-*" glob — any other archive entry shape
    (bare <sid>-<YYYY-MM-DD> session archives, unexpected names) is never
    touched, matching sub-reap (i)'s separate archive-naming convention.
    Retention criterion: entry mtime > _AGENT_ARCHIVE_RETENTION_SECONDS (14d).
    Fail-open per-entry: an OSError (stat or rmtree) is logged and the entry
    is skipped — mirrors sub-reaps (i)/(ii)'s per-record failed[] handling;
    never raises into the reap driver.

    Returns (pruned, failed).
    """
    return _prune_archive_entries(
        sessions_dir, lambda name: name.startswith("_agents-"), _AGENT_ARCHIVE_RETENTION_SECONDS, journal, kept
    )


def _prune_archive_entries(
    sessions_dir: Path, select, retention_seconds: int, journal: Optional[DeletionJournal] = None,
    kept=None,
) -> Tuple[List[str], List[dict]]:
    pruned: List[str] = []
    failed: List[dict] = []

    archive_root = sessions_dir / ".archive"
    if not archive_root.is_dir():
        return pruned, failed

    now_epoch = _now_utc_epoch()

    for entry in sorted(archive_root.iterdir()):
        name = entry.name
        if not select(name):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError as exc:
            _LOG.warning(
                "session.reap: prune: stat failed for archive entry %s — skip: %s", name, exc
            )
            failed.append({"id": name, "reason": f"stat failed: {exc}"})
            continue

        age = now_epoch - mtime
        if age < 0:
            age = 0.0  # clock-skew clamp (mirrors sub-reaps (i)/(ii))

        if age <= retention_seconds:
            continue  # within retention window — keep

        if kept is not None and kept.holds(entry):
            continue

        try:
            if journal is not None:
                journal.before([(entry, None)])
            shutil.rmtree(str(entry))
            if journal is not None:
                journal.after(entry)
            _LOG.info(
                "session.reap: pruned stale agent-archive entry %s (age=%.0fs)", name, age
            )
            pruned.append(name)
        except OSError as exc:
            if journal is not None:
                journal.after(entry, error=exc)
            _LOG.warning(
                "session.reap: prune: rm failed for archive entry %s — skip: %s", name, exc
            )
            failed.append({"id": name, "reason": f"rm failed: {exc}"})

    return pruned, failed


# ---------------------------------------------------------------------------
# Result envelope builders
# ---------------------------------------------------------------------------

_TEST_RESIDUE_NAME_RE = re.compile(r"^(?:s1|probe-.+|sess-.+)$")
_LIVE_BOOKKEEPING_DIRS = frozenset(
    {"decisions", "handoff-claims", "logs", "plan-claims", "workday-start-runs"}
)


def _purge_test_residue(
    sessions_dir: Path, live_sids: frozenset, journal: Optional[DeletionJournal] = None, kept=None
) -> Tuple[List[str], List[dict]]:
    """Sync: rm -rf hub children whose NAME is a known test-residue shape
    (`s1`, `probe-*`, `sess-*`) and that no live session id names.

    Name-matched only, never a glob over non-UUID dirs: the bookkeeping dirs and
    any other unrecognised child are kept. Each removal is logged by name."""
    purged: List[str] = []
    failed: List[dict] = []
    for sdir in sorted(sessions_dir.iterdir()):
        name = sdir.name
        if (
            name in _LIVE_BOOKKEEPING_DIRS
            or name.startswith(".")
            or not _TEST_RESIDUE_NAME_RE.match(name)
            or name in live_sids
            or not sdir.is_dir()
        ):
            continue
        if kept is not None and kept.holds(sdir):
            continue
        try:
            if journal is not None:
                journal.before([(sdir, None)])
            shutil.rmtree(sdir)
        except OSError as exc:
            if journal is not None:
                journal.after(sdir, error=exc)
            failed.append({"id": name, "reason": f"test-residue purge failed: {exc}"})
            continue
        if journal is not None:
            journal.after(sdir)
        _LOG.info("session.reap: purged test residue dir %s", name)
        purged.append(name)
    return purged, failed


def _build_result(
    *,
    cadence_gated: bool,
    reaped_sessions: List[str],
    reaped_agents: List[str],
    reaped_claims: List[str],
    pruned_agent_archive: List[str],
    deferred: List[dict],
    failed: List[dict],
    purged_test_residue: Optional[List[str]] = None,
) -> dict:
    """Build the session.reap result envelope.

    exit_code:
      0 — success (failed[] empty).
      2 — partial; failed[] non-empty; per-item truth enumerated.
      (exit_code:1 reserved for setup errors — use _build_error_result.)
    """
    return {
        "exit_code": 2 if failed else 0,
        "cadence_gated": cadence_gated,
        "reaped_sessions": reaped_sessions,
        "reaped_agents": reaped_agents,
        "reaped_claims": reaped_claims,
        "pruned_agent_archive": pruned_agent_archive,
        "purged_test_residue": purged_test_residue or [],
        "deferred": deferred,
        "failed": failed,
    }


def _build_error_result(reason: str) -> dict:
    """Build a setup-error result (exit_code:1) — pre-handler failure."""
    _LOG.error("session.reap setup error: %s", reason)
    return {
        "exit_code": 1,
        "cadence_gated": False,
        "reaped_sessions": [],
        "reaped_agents": [],
        "reaped_claims": [],
        "pruned_agent_archive": [],
        "deferred": [],
        "failed": [],
    }


# ---------------------------------------------------------------------------
# Op handler
# ---------------------------------------------------------------------------

@register_op("session.reap")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """session.reap — cadence-gated reaper for .coordinator-local/coordinator-sessions/ substrate.

    Three sub-reaps run behind a single 12h .last-reap cadence gate:
      (i)  Stale sessions (last_activity > 24h) → .archive/<sid>-YYYY-MM-DD/
      (ii) Stale agent dirs (newest-member mtime > 24h, minus a dirty-touched-
           path refusal — C6, see module docstring) → .archive/_agents-<aid>-YYYYMMDD/
      (iv) Stale agent-archive prune: .archive/_agents-* older than 14d mtime → rm -rf

    Sub-reap (iii) (orphaned claim dirs) was deleted under DR-344's kill bar;
    no op culls claim dirs.

    Class-B op: no git commit; substrate is untracked .coordinator-local/coordinator-sessions/.
    Fail-closed-to-keep: any liveness-check error or ambiguity defers the record.

    params:
      force (bool, optional): skip the 12h cadence gate and reap unconditionally.
                               Default: false.
      repo_root (str, optional): D3 consistency check only — NOT the path source.

    repo_root handler arg: the git common dir supplied by the engine
    (_OP_KEY_SCOPE = "common_dir").  Sessions dir is the hub resolved from
    common_dir (session_hub_path.hub_for_common) — no worktree derivation needed.

    Wire output (session.reap-specific — NOT the frozen fleet envelope):
      exit_code     int   0=ok, 1=setup-error, 2=partial (failed[] non-empty)
      cadence_gated bool  true iff the 12h gate fired and all sub-reaps were skipped
      reaped_sessions  [str]   session IDs successfully moved to .archive/
      reaped_agents    [str]   agent IDs successfully moved to .archive/
      reaped_claims    [str]   ALWAYS [] — sub-reap (iii) was deleted; field is
                               kept for wire-shape stability only.
      pruned_agent_archive [str]  .archive/_agents-* entry names successfully rm'd
      deferred         [dict]  records kept due to liveness ambiguity / fail-closed
      failed           [dict]  records that could not be moved/rm'd (mv/rm error)
      kept_runs_unmatched [str] present only when non-empty: keep-list entries matching
                               no run, and malformed-list lines
      log_unwritable   [str]   present only when non-empty: deleted paths whose
                               deletion-log row could not be written
    """
    if repo_root is None:
        _LOG.error("session.reap: repo_root handler arg is None")
        return _build_error_result("repo_root handler arg is None")

    common_dir = Path(repo_root) if not isinstance(repo_root, Path) else repo_root

    # D3 repo_root consistency check (same pattern as fleet ops; check only, not path source).
    mismatch = check_repo_root(params.get("repo_root"), common_dir)
    if mismatch:
        return _build_error_result(mismatch)

    # sessions_dir derives directly from common_dir — no worktree derivation needed.
    # Substrate lives inside .coordinator-local/coordinator-sessions/ (untracked), not the
    # worktree.  main_worktree_root() is NOT called here: it is a pure path calculation
    # (returns common_dir.parent) that does not validate or raise on any input.
    # Removed discarded main_worktree_root() call whose
    # "validates" comment was incorrect; sessions_dir derives from common_dir directly.
    sessions_dir = _sessions_dir(common_dir)

    if not sessions_dir.is_dir():
        _LOG.debug("session.reap: sessions dir absent at %s — no-op", sessions_dir)
        return _build_result(
            cadence_gated=False,
            reaped_sessions=[],
            reaped_agents=[],
            reaped_claims=[],
            pruned_agent_archive=[],
            deferred=[],
            failed=[],
        )

    # Cadence gate: (i)/(ii)/(iv) skip if < 12h since last reap (unless force=true).
    # Sub-reap (iii) is NOT run by this handler at all (C3) — nothing runs on the
    # gated fast path below; .last-reap is correspondingly left untouched, since
    # there is no sub-reap left here to gate.
    force = bool(params.get("force", False))
    if not force and not _cadence_elapsed(sessions_dir):
        _LOG.debug(
            "session.reap: cadence gate active (< %dh since last reap) — "
            "skipping sub-reaps (i)/(ii)/(iv)/(v); no-op",
            _CADENCE_SECONDS // 3600,
        )
        return _build_result(
            cadence_gated=True,
            reaped_sessions=[],
            reaped_agents=[],
            reaped_claims=[],
            pruned_agent_archive=[],
            deferred=[],
            failed=[],
        )

    # --- Sub-reap (i): stale sessions ---
    # resolve_live_session_ids is a sync subprocess bridge — wrap in asyncio.to_thread
    # (mirrors archive_handoffs.py DR-211 D4 async mandate for the same call).
    liveness_error: Optional[str] = None
    try:
        live_sids: frozenset = await asyncio.to_thread(resolve_live_session_ids)
    except Exception as exc:
        # Liveness resolution failed entirely — all sessions must be deferred (fail-closed).
        liveness_error = str(exc)
        live_sids = frozenset()
        _LOG.error(
            "session.reap: resolve_live_session_ids failed — sub-reap (i) will defer all: %s",
            exc,
        )

    # cwd for session_abandoned's own sessions_dir(cwd) re-derivation: the main
    # worktree root, via the canonical common_dir->worktree helper (never a bare
    # .parent — main_worktree_root's own negative-spec).
    worktree_cwd = str(main_worktree_root(common_dir))

    # trap: without the hub as a root, the journal re-reads the git index for every deleted entry.
    journal = DeletionJournal(
        worktree_cwd,
        "session.reap",
        roots=(Path(os.path.relpath(sessions_dir, worktree_cwd)).as_posix(),),
    )

    kept = await asyncio.to_thread(_open_kept, worktree_cwd)

    reaped_sessions, deferred_sessions, failed_sessions = await asyncio.to_thread(
        _reap_stale_sessions, sessions_dir, live_sids, liveness_error, worktree_cwd, kept
    )

    # --- Sub-reap (ii): stale agent dirs ---
    # No liveness call — agent staleness is time-only (newest-member mtime),
    # by design (see module docstring). worktree_cwd IS passed (C6): it is
    # the dirty-touched-path refusal's working tree, not a liveness cwd.
    reaped_agents, deferred_agents, failed_agents = await asyncio.to_thread(
        _reap_stale_agents, sessions_dir, Path(worktree_cwd), journal, kept
    )

    # --- Sub-reap (iv): stale agent-archive prune ---
    # Behind the same 12h cadence gate as (i)/(ii) — it prunes the .archive/
    # output of sub-reap (ii).
    pruned_agent_archive, failed_prune = await asyncio.to_thread(
        _prune_stale_agent_archive, sessions_dir, journal, kept
    )
    # --- Sub-reap (v): stale session-archive prune (same cadence gate) ---
    pruned_session_archive, failed_session_prune = await asyncio.to_thread(
        _prune_stale_session_archive, sessions_dir, journal, kept
    )
    pruned_agent_archive = pruned_agent_archive + pruned_session_archive
    failed_prune = failed_prune + failed_session_prune

    # --- Sub-reap (vi): named test-residue purge (skipped when liveness is unknown) ---
    purged_residue: List[str] = []
    failed_residue: List[dict] = []
    if liveness_error is None:
        purged_residue, failed_residue = await asyncio.to_thread(
            _purge_test_residue, sessions_dir, live_sids, journal, kept
        )

    # Update .last-reap cadence marker to now (regardless of partial failures).
    # Only reached on a full run (force OR cadence-elapsed) — the gated fast
    # no-op path above returns before this point and never touches the marker.
    _touch_last_reap(sessions_dir)

    log_unwritable = (await asyncio.to_thread(journal.finish))["log_unwritable"]

    result = _build_result(
        cadence_gated=False,
        reaped_sessions=reaped_sessions,
        reaped_agents=reaped_agents,
        reaped_claims=[],
        pruned_agent_archive=pruned_agent_archive,
        deferred=deferred_sessions + deferred_agents,
        failed=failed_sessions + failed_agents + failed_prune + failed_residue,
        purged_test_residue=purged_residue,
    )
    unmatched = await asyncio.to_thread(kept.report)
    if unmatched:
        result["kept_runs_unmatched"] = unmatched
    if log_unwritable:
        result["log_unwritable"] = log_unwritable
    return result


# ---------------------------------------------------------------------------
# Op handler: session.audit_unreapable (read-only observability for the
# permanently-unreapable population D1 accepted)
# ---------------------------------------------------------------------------

@register_op("session.audit_unreapable")
async def _handler_audit_unreapable(
    params: dict, repo_root: Optional[Path] = None
) -> dict:
    """session.audit_unreapable — read-only: NAME the hub children session.reap
    can never reap.

    Why this op exists rather than a wider `session.reap` envelope: D1
    (docs/plans/2026-08-26-the-reaper-identifies-sessions-positively.md)
    accepted, as a priced cost, that the positive uuid-shape gate makes every
    non-uuid-shaped hub child permanently unreapable, and fixed that op's
    reporting contract at a count, not a list — "cheap, spawn-free". That
    leaves an operator diagnosing hub growth with a number and no name. This
    op is the missing half: the same gate, run read-only, reporting the names.
    Splitting it keeps the reap op's contract intact — a reporting need is
    discharged by a read-only op, never by teaching a destructive op to say
    more on a path a ceremony runs unattended.

    Mutates NOTHING: no move, no rm, no `.last-reap` touch, no cadence gate
    (a cadence gate is for work that costs something; this is a directory
    listing plus one `stat` per entry). `_collect_unreapable` itself — the
    part this op's contract is about — is unconditionally spawn-free. The
    handler wrapping it is spawn-free too: `check_repo_root` reaches
    `git_common_dir` whenever a caller supplies `params["repo_root"]`, the
    same D3 consistency check `session.reap`'s own `_handler` runs — worth it
    because the check is what catches a caller-supplied root that disagrees
    with the engine-resolved one. That reach is NOT a subprocess.
    `coordinator_core.lifecycle.git_common_dir` resolves by a pure-Python
    upward walk (its own docstring: "WALK ONLY, no subprocess spawn at all
    ... Callers on a hot path may treat this as zero-spawn, always" — the
    seam's spawn fallback was retired). Corrected 2026-08-27: this paragraph
    previously called it "a subprocess", and that stale claim was reached for
    as evidence when adjudicating whether `session.audit_unreapable` could be
    enrolled as spawn-free in the composition spawn-budget gate. It can; the
    docstring was the only thing saying otherwise.

    Population reported = exactly what `_reap_stale_sessions`'s gate rejects:
    directory children of the hub that are NOT dot-prefixed (those are
    traversal skips — `.archive`, `.agents`, `.last-reap` — never session
    candidates in the first place) and do NOT match `_SESSION_UUID_RE`. Any
    divergence between this predicate and the reap loop's is the bug this op
    is meant to expose, so it is deliberately the same two tests in the same
    order, not a re-derivation.

    params:
      repo_root (str, optional): D3 consistency check only — NOT the path source.

    repo_root handler arg: git common dir supplied by the engine
    (`_OP_KEY_SCOPE` = "common_dir"), same substrate derivation as session.reap.

    Wire output (session.audit_unreapable-specific — NOT the frozen fleet envelope):
      exit_code    int   0=ok, 1=setup-error
      sessions_dir str   the hub that was audited
      count        int   len(unreapable) — the same tally session.reap logs at DEBUG
      unreapable   [dict] {"name": str, "age_days": float}
                          one per gate-rejected child, sorted by name.
    """
    if repo_root is None:
        _LOG.error("session.audit_unreapable: repo_root handler arg is None")
        return {
            "exit_code": 1,
            "sessions_dir": "",
            "count": 0,
            "unreapable": [],
            "error": "repo_root handler arg is None",
        }

    common_dir = Path(repo_root) if not isinstance(repo_root, Path) else repo_root

    mismatch = check_repo_root(params.get("repo_root"), common_dir)
    if mismatch:
        _LOG.error("session.audit_unreapable setup error: %s", mismatch)
        return {
            "exit_code": 1,
            "sessions_dir": "",
            "count": 0,
            "unreapable": [],
            "error": mismatch,
        }

    sessions_dir = _sessions_dir(common_dir)

    unreapable = await asyncio.to_thread(_collect_unreapable, sessions_dir)
    return {
        "exit_code": 0,
        "sessions_dir": str(sessions_dir),
        "count": len(unreapable),
        "unreapable": unreapable,
    }


def _collect_unreapable(sessions_dir: Path) -> List[dict]:
    """Sync: name every hub child the uuid-shape gate permanently rejects.

    Same two tests, same order, as `_reap_stale_sessions`'s candidate loop —
    dot-prefix traversal skip first, then `_SESSION_UUID_RE`. An absent hub is
    not an error: it reports an empty population, matching the reaper's own
    `sessions_dir.is_dir()` early return.
    """
    if not sessions_dir.is_dir():
        return []

    now_epoch = _now_utc_epoch()
    rows: List[dict] = []
    for sdir in sorted(sessions_dir.iterdir()):
        if not sdir.is_dir():
            continue
        if sdir.name.startswith("."):
            continue
        if _SESSION_UUID_RE.match(sdir.name):
            continue
        try:
            age_days = round(max(0.0, (now_epoch - sdir.stat().st_mtime)) / 86400.0, 2)
        except OSError as exc:
            print(
                f"skip: _collect_unreapable: sdir.stat() failed for {sdir.name}: {exc}",
                file=sys.stderr,
            )
            age_days = -1.0
        rows.append({
            "name": sdir.name,
            "age_days": age_days,
        })
    return rows
