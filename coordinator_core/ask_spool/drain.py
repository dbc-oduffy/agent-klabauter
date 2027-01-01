"""Drain the engine-ask submit spool: claim each entry, mint its run once, record a notice.

Contract (docs/reference/ask-spool.md): `run(repo_root) -> {minted, skipped, failed, notified, coalesced, withdrawn}`.
An entry reaches `.minted` only with a run id: found already (`skipped`, no new mint) or minted
through `submit_engine_ask.evaluate` on the stored payload, and only when `RUN_DIR_ROOT/<run_id>`
exists. A failed mint, or a run id with no run dir, leaves the entry pending with a bumped
`attempts`; an entry is never deleted.

Traps:
- The original emit may have minted before the spool existed (post-delivery spool) or may still
  be finishing after a -32004. Such a run carries no spool_id, so it is matched by the
  submission record's session_id + tool_use_id, else by a lone un-submitted ask token of the
  session near the spool time. -32004 is indeterminate, never not-started.
- After the ask entries, `run` drains the queued remote-engine failover retries
  (`remote_engine.background.drain_pending`, a bounded batch); they are not part of the counts.
- The notice is written before `.minted`: a crash between them re-notices, never loses one.
- Last, `run` sweeps `.minted` entries (`_sweep_minted_without_dispatch`): a run still at stage `minted`
  `MINTED_DISPATCH_DEADLINE_SECONDS` after its mint, with no activity on it or any chained child, is halted
  `minted_without_dispatch` and its submitting session noticed. Halts are not part of the counts.
  Then `_sweep_stalled_launcher_children` halts a launcher child (no `.minted` entry) at `minted`/`executing` with no run dir.
- Then `_sweep_minted_never_launched` names, notices (owner and live G-EM) and refires an ask record dir quiet over
  `NEVER_LAUNCHED_SECONDS` with no run, warp run or live token, and closes `minted` dirs past the lookback; its counts
  `never_launched`/`refired`/`closed` join `run`'s dict only when one is non-zero.
- An entry whose payload carries a `continuation` object is a bug-blitz continuation, never an ask: it goes to
  `bug_blitz.continuation_fire.mint_and_fire` before any ask matching. Last of all, `run` fires the continuation of
  every ended parent run that never spooled (`continuation_fire.sweep`); its count `continued` joins the dict only when non-zero.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional

if TYPE_CHECKING:
    from coordinator_core.warp_live import WorkflowRetry

from coordinator_core.ask_spool import notice, record
from coordinator_core.atomic_append import append_line
from coordinator_core.ops.dispatch_emit import auto_resume_gate, handoff_start
from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held
from coordinator_core.ops.workflow_fire import native_route

STALE_CLAIM_S = 300.0
NOTICES_DIR = notice.NOTICES_DIRNAME
_SUBMISSION = "submission.json"
_RECOVERY_TERMINAL = frozenset({"abandoned", "cancelled", "closed", "complete", "landed", "retracted", "superseded", "withdrawn"})
_LOOKBACK_S = 120.0
_LOOKAHEAD_S = 600.0
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
# trap: a resume mints a `warp-<date>-<slug>-<stamp>-<tag>` successor; matching only `ask-` ids left every such
# released resume refused "named no run" on each retry.
_ASK_RUN = re.compile(r"\b(?:ask|warp-\d{4}-\d{2}-\d{2}-[a-z0-9-]+?)-\d{8}T\d{6}-[0-9a-f]{6}\b")
_FAILURE_NOTICE_EVERY = 10
_NAMED_NO_RUN = "named no run"
NAMED_NO_RUN_CAP = _FAILURE_NOTICE_EVERY
#: Also the child-activity bound of the sweep. Deliberately tighter than `warp_run_deliverable.MINTED_STALE_SECONDS`
#: (the reaper's bound, 1800): the sweep notices the submitter, the reaper only releases peer claims.
MINTED_DISPATCH_DEADLINE_SECONDS = 600
MINTED_SWEEP_LOOKBACK_SECONDS = 24 * 3600
MINTED_WITHOUT_DISPATCH = "minted_without_dispatch"
RUN_DIED_MID_STAGE = "died_mid_stage"
STAGED_WITHOUT_WORKER = "staged_without_worker"
#: trap: never add this kind to `_never_launched_candidate`; a deterministic fire-seam refusal would be refired in a loop.
FIRE_SEAM_NO_LAUNCHER = "fire_seam_no_launcher"
#: Seconds between held notices for one uncleared entry (`held_noticed_at` on its header or never-launched record).
HELD_NOTICE_PERIOD_S = 6 * 3600.0
#: An ask record dir quiet this long at stage `minted` (or halted `abandoned`/`minted_without_dispatch`) with no run, warp run or token never launched.
NEVER_LAUNCHED_SECONDS = 900
#: Run-stage reads per drain spent closing `minted` ask dirs older than `MINTED_SWEEP_LOOKBACK_SECONDS`.
NEVER_LAUNCHED_BACKLOG_BATCH = 20
#: Refires one drain makes for never-launched asks; the rest wait for the next drain.
NEVER_LAUNCHED_FIRES_PER_DRAIN = 5
MINTED_NEVER_LAUNCHED = "minted_never_launched"
_NEVER_LAUNCHED_FILE = handoff_start.RECOVERY
_NEVER_LAUNCHED_PREFIXES = ("ask-", "warp-")
#: Not `.json`: the spool lists that suffix as pending entries.
_BACKLOG_CURSOR_FILE = "never-launched-backlog.cursor"

#: The engine's refusal of a resume for a run another session drives: no retry changes it, so it is terminal at first sight.
_DRIVEN_BY_SESSION = "is driven by session"
#: The cross-repo gate's refusal (`cross_repo_ask_refusal.DENY_TEXT`): the run root is not the repo the drain mints from, and no retry registers it.
_CROSS_REPO_REFUSAL = "registered repo or a clone of one (same origin)"
_SESSION_REPO_NAMED = re.compile(r"(this session's repo )\S.*?( nor a registered repo)", re.S)
#: Engine-written refire entries (`pending_oracle.spool_refire`, `stranded_wait.SOURCE`) carry their source label as the
#: session id, so no session reads their notices.
_REFIRE_SESSIONS = frozenset({"stranded-wait", "pending-oracle"})
_HANDOFF_DELIVERED = frozenset({"delivered", "already-delivered", "handed-off", "queued"})
_LEGACY_RECOVERY_SOURCES = ("pending-oracle", "stranded-wait", "stage-wait-holder", "unlanded-ask")
#: trap: a launcher or deferred submission names a run whose `scratch/warp` dir only the launcher Workflow writes, which a
#: headless drain never runs, so each retry re-mints a fresh script and still finds no dir. The entry stays pending on the
#: backoff until the dir appears.
_NO_RUN_DIR = "has no run dir"
#: Reason naming a queued owner-loss recovery whose minted child has no run dir and cannot be recomposed; withdrawn on the drain that finds it.
MINTED_CHILD_NO_RUN_DIR = "minted child has no run dir"
#: The idle tick indexes owed fires and follow deliveries without reading `.minted` history.
FIRE_RETRY_SUFFIX = ".fireretry"
#: Seconds `held_tick` leaves a repo's pass unread when every file it read is unchanged: it bounds the state no file shows
#: (a run's owner process, a quiet window, a due retry the drain left alone).
HELD_REVALIDATE_S = 300.0
FIRE_RETRY_FIRST_S = 30.0
FIRE_RETRY_MAX_S = 300.0
PREDECESSOR_HOLD_CAP = 15
PREDECESSOR_BACKOFF_MAX_S = 3600.0
#: `recovery_obstruction` kind for a run under an active `run.hold`: a stop like "terminal" (the entry is cancelled
#: and recorded, never launched), but temporary, so a caller that closes a flag on "terminal" must not close it.
HELD_KIND = "held"
_STOP_KINDS = ("terminal", HELD_KIND)
#: `recovery_obstruction` kind for a run whose `held.json` cannot be read: a retryable wait (no launch, no retire,
#: never counted toward the predecessor-never-cleared cap), distinct from held and terminal.
HOLD_UNREADABLE_KIND = "hold-unreadable"
_SHORT_BACKOFF_KINDS = ("owner", HOLD_UNREADABLE_KIND)
PREDECESSOR_NEVER_CLEARED = "predecessor_never_cleared"
#: Terminal `recovery_retired` of a same-handle recovery whose halt stayed unverifiable through `PREDECESSOR_HOLD_CAP` attempts.
RECOVERY_HALT_UNVERIFIED_CAPPED = "recovery_halt_unverified_capped"
#: Attempts after which an obstruction naming an unreadable record or `held.json` retires the entry; about a day at the 300 s backoff.
HOLD_UNREADABLE_ATTEMPT_CAP = 288
#: `_recovery_gate` obstruction kind when a record it reads cannot be read; never a first-pass proof.
RECORD_UNREADABLE_KIND = "record unreadable"
WITNESS_VOID_KIND = "recovery witness no longer verifies"
_UNREADABLE_KINDS = (HOLD_UNREADABLE_KIND, RECORD_UNREADABLE_KIND)
#: Witness kinds not bound to the predecessor's halt marker: a changed marker does not void them.
_WITNESS_NOT_MARKER_BOUND = ("stage_wait_cleared", "run_landed", "quota_clear", "external_gate_cleared", "oracle_closed")

Evaluate = Callable[[dict], dict]


class _Refused(Exception):
    pass


class _Ambiguous(Exception):
    pass


class _RecoveryRoutingUnresolved(Exception):
    pass


def _submissions(root: Path, floor: float) -> Iterator[tuple[str, dict]]:
    """(run_id, submission record) for run dirs touched since `floor`.

    Contract: inside `wrd.one_listing_per_sweep()` the run root is listed once, so a run a peer minted after that listing is
    read from the live run tokens instead of the cached names; `_submit_uncached` drops the cache after each mint."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    base = root / RUN_DIR_ROOT
    entries = wrd.listing(base)
    if entries is None:
        return
    seen = set()
    for e in entries:
        seen.add(e.name)
        try:
            if e.mtime < floor:
                continue
            data = _parsed_submission(os.path.join(base, e.name), e.mtime_ns)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            yield e.name, data
    if wrd._SWEEP_LISTINGS.get() is None:
        return
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        peers = [rec["run_id"] for rec in run_token.live_records(root)]
    except (OSError, ValueError, TypeError):
        return
    for run_id in peers:
        if run_id in seen or not _SAFE_NAME.match(run_id):
            continue
        seen.add(run_id)
        try:
            st = os.stat(base / run_id)
            data = _parsed_submission(os.path.join(base, run_id), st.st_mtime_ns)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            yield run_id, data


def _submit_uncached(root: Path, evaluate_fn: Callable[[dict], Any], submit: dict) -> Any:
    """Run the submit op outside the cached listings, then drop the run roots' cached listings so the run it minted is seen."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    try:
        with wrd.uncached_listings():
            return evaluate_fn(submit)
    finally:
        wrd.forget_listing(root / RUN_DIR_ROOT)
        wrd.forget_listing(root / RECORD_DIR_ROOT)


#: `{run dir path: (dir st_mtime_ns, parsed submission)}`. trap: a drain pass looks up every pending entry's run by
#: scanning every run dir, and an entry with an old `spooled_at` reads them all (~1s for 18k dirs, per entry,
#: per pass). invariant: every in-place rewrite goes through `_forget_submission`. trap: NTFS updates a dir's listed
#: mtime lazily, so a dir with no submission yet is remembered only `_NO_SUBMISSION_TTL_S`, enough to span one pass.
_SUBMISSION_CACHE: dict = {}
_NO_SUBMISSION_TTL_S = 5.0


def _parsed_submission(run_dir: str, dir_mtime_ns: int) -> object:
    hit = _SUBMISSION_CACHE.get(run_dir)
    if hit is not None and hit[0] == dir_mtime_ns and (hit[1] is not None or time.monotonic() - hit[2] < _NO_SUBMISSION_TTL_S):
        return hit[1]
    try:
        with open(os.path.join(run_dir, _SUBMISSION), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        data = None
    _SUBMISSION_CACHE[run_dir] = (dir_mtime_ns, data, time.monotonic())
    return data


def _forget_submission(path: Path) -> None:
    _SUBMISSION_CACHE.pop(str(Path(path).parent), None)


def _run_token_module() -> Any:
    """The run-token module, imported on first use."""
    from coordinator_core.ops.dispatch_emit import run_token

    return run_token


def _expected_sizing(root: Path, key: Optional[str]) -> Optional[str]:
    """The normalized sizing a "sizing:<rel>" key names, or the one a "run:<id>" key's halt marker records; else None."""
    if not key:
        return None
    run_token = _run_token_module()

    kind, _, target = key.partition(":")
    if kind == "sizing":
        return run_token.normalize_sizing_rel(root, target) or None
    if kind != "run":
        return None
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        named = (halted_run.read_strict(record_dir(root, target)) or {}).get("sizing_rel")
    except (OSError, ValueError):
        return None
    return run_token.normalize_sizing_rel(root, named) if isinstance(named, str) and named else None


def _fits_key(root: Path, key: Optional[str], run_id: str, actual_sizing: object) -> bool:
    """False only when `run_id` provably is not the run the entry's `key` names: it is not the key's run and its recorded
    sizing differs from the key's expected sizing. A bare key, no expected sizing or no recorded sizing fits."""
    if not key:
        return True
    kind, _, target = key.partition(":")
    if kind == "run" and run_id == target:
        return True
    expected = _expected_sizing(root, key)
    if not expected or not isinstance(actual_sizing, str) or not actual_sizing:
        return True
    return _run_token_module().normalize_sizing_rel(root, actual_sizing) == expected


def _run_sizing(root: Path, run_id: str) -> Optional[str]:
    """The sizing a run's submission record, else its live token, names; None when neither does."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    try:
        data = json.loads((root / RUN_DIR_ROOT / run_id / _SUBMISSION).read_text(encoding="utf-8"))
        named = data.get("sizing_rel") if isinstance(data, dict) else None
        if isinstance(named, str) and named:
            return named
    except (OSError, ValueError):
        pass
    try:
        named = (run_token._read_rec(root, run_id) or {}).get("sizing_rel")
    except (OSError, ValueError, TypeError):
        return None
    return named if isinstance(named, str) and named else None


def _payload_run_matches(root: Path, payload: dict, run_id: str) -> bool:
    """True unless a released ask resolved a run that is provably not the payload's: its `resume_run_id`, else its sizing
    (the payload's `sizing`, or with only a `resume_run_id` the sizing of that run's halt marker). A bare ask matches."""
    from coordinator_core.ask_spool import record as _record

    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    args = tool_input.get("args") if isinstance(tool_input, dict) else None
    resume = args.get("resume_run_id") if isinstance(args, dict) else None
    if isinstance(resume, str) and resume.strip() == run_id:
        return True
    return _fits_key(root, _record.coalesce_key(payload), run_id, _run_sizing(root, run_id))


def _lone_token_run(
    root: Path, session: str, spooled_at: float, taken: set, key: Optional[str] = None
) -> Optional[str]:
    """The session's one ask token minted near the spool time with no submission record; _Ambiguous on several.

    With a `key`, a token recording a sizing other than the key's expected one is another entry's run, never a candidate."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.run_token import live_records

    found: list = []
    try:
        for rec in live_records(root):
            rid = rec.get("run_id")
            minted = float(rec.get("minted_at") or 0)
            if (
                rec.get("session_id") == session
                and rec.get("kind", "ask") == "ask"
                and spooled_at - _LOOKBACK_S <= minted <= spooled_at + _LOOKAHEAD_S
                and rid not in taken
                and isinstance(rid, str)
                and not (root / RUN_DIR_ROOT / rid / _SUBMISSION).exists()
                and _fits_key(root, key, rid, rec.get("sizing_rel"))
            ):
                found.append(rid)
    except (OSError, ValueError, TypeError):
        return None
    if len(found) > 1:
        raise _Ambiguous(f"{len(found)} unsubmitted ask runs of the session near the spool time: {', '.join(sorted(found))}")
    return found[0] if found else None


def _stuck_at_minted(root: Path, run_id: str) -> bool:
    """True when the run is at stage `minted` past `MINTED_DISPATCH_DEADLINE_SECONDS` with no chained child active.

    The `_sweep_minted_without_dispatch` test: such a run is about to be halted, so it never supersedes a refire."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    now = time.time()
    return wrd._stale_at(root, run_id, "minted", MINTED_DISPATCH_DEADLINE_SECONDS, now) and not _chained_child_active(
        root, run_id, now, MINTED_DISPATCH_DEADLINE_SECONDS
    )


def _run_not_live(root: Path, run_id: object) -> bool:
    """True when the run's `halted.json` marker is still in force (any status but `resumed`), whatever its token's age.

    A token a refire's own mint re-stamped after the halt holds nothing: such a run never supersedes or absorbs a refire."""
    if not isinstance(run_id, str) or not run_id:
        return False
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        marker = halted_run.read_strict(record_dir(root, run_id))
        return bool(marker) and marker.get("status") != halted_run.STATUS_RESUMED
    except (OSError, ValueError):  # an unreadable or corrupt marker: unknown, the run holds
        return False


def _unlaunched_run(root: Path, run_id: object) -> bool:
    """True when the run is stamped at stage `minted` and no fire hosts it, its records proving no runner
    (`warp_live.run_has_no_runner`): such a run never supersedes a spool. A run with no stage stamp is not read."""
    if not isinstance(run_id, str) or not run_id:
        return False
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if (read_run_stage(root, run_id) or {}).get("stage") != "minted":
        return False
    return warp_live.run_has_no_runner(root, run_id)


def _run_at_minted(root: Path, run_id: str) -> bool:
    """True when the run is still at stage `minted` with an unstarted launcher beside its submission.

    A spool binds to such a run instead of withdrawing as superseded by it; a run with no launcher still supersedes."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, read_run_stage

    if (read_run_stage(root, run_id) or {}).get("stage") != "minted":
        return False
    try:
        return any((root / RUN_DIR_ROOT / run_id).glob("*.workflow.mjs"))
    except OSError:
        return False


def _emitter_died(root: Path, run_id: str) -> bool:
    """True when the process that was to write the script of `run_id` is gone and left neither a script nor a failure.

    It is the holder of the run's emit record, or, where a kill struck before there was one, the launcher its token names."""
    from coordinator_core.group_em.session_registry import pid_alive
    from coordinator_core.ops.dispatch_emit import emit_failure, minted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, read_run_stage

    if (
        (root / RUN_DIR_ROOT / run_id).is_dir() or (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file()
        or read_run_stage(root, run_id) or emit_failure.read(root, run_id)
    ):
        return False
    path = minted_run._emit_record_path(root, run_id)
    held = minted_run._read_emit_record(path) if path is not None else None
    if held is not None:
        return not minted_run._holder_live(held)
    token = next((rec for rec in run_token.live_records(root) if rec.get("run_id") == run_id), {})
    pid, minted_at = token.get("launcher_pid"), token.get("minted_at")
    return (
        isinstance(pid, int) and isinstance(minted_at, (int, float))
        and time.time() - minted_at > minted_run.EMIT_MINT_GRACE_SECS and not pid_alive(pid)
    )


def _gave_up_dead_mint(root: Path, run_id: object) -> bool:
    """True when `run_id` was a mint whose process died before it wrote a script, or the params to emit one from later:
    nothing could ever start it, and it is abandoned here, so that its ask is free to be minted."""
    from coordinator_core.ops.dispatch_emit import minted_run

    if not isinstance(run_id, str) or not run_id or not _emitter_died(root, run_id):
        return False
    return _deferred_params_for(root, run_id) is None and minted_run.abandon_dead_emit(root, run_id)


def _emitted_after_all(root: Path, run_id: str, reemit: Callable[[Path, dict], dict], left: list, now: float) -> bool:
    """True when `run_id`, whose emitter died, has its script now, made from the params that were saved for it."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not _emitter_died(root, run_id):
        return False
    def accepted(at: Path, params: dict) -> dict:
        # trap: a deferral saves `emit_kind` for the detached emitter; `dispatch.emit` refuses params that hold it.
        return reemit(at, {key: value for key, value in params.items() if key != "emit_kind"})

    rd = record_dir(root, run_id)
    return _reemit_never_emitted(root, run_id, rd, _read_json_file(rd / _NEVER_LAUNCHED_FILE), accepted, left, now) == _REEMIT_READY


def _is_own_run(root: Path, sid: str, header: dict, run_id: object) -> bool:
    """True when `run_id` is the run this very entry already names or stamped: a spool row never yields to its own run."""
    if not isinstance(run_id, str) or not run_id:
        return False
    if run_id in (header.get("run_id"), header.get("coalesced_into")):
        return True
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    try:
        data = json.loads((root / RUN_DIR_ROOT / run_id / _SUBMISSION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("spool_id") == sid


def _live_token_run(root: Path, key: Optional[str], taken: set, resumed: Iterable[Optional[str]] = ()) -> Optional[str]:
    """The run still holding a live token for the entry's sizing or `run:` key, whatever its dir age.

    A token minted before its run's `halted` marker is not held (halts never consume it): the refire mints and resumes the run.
    A run stuck at `minted` (`_stuck_at_minted`), or the unstarted restart of one of `resumed`, is not held either."""
    if not key:
        return None
    from coordinator_core.ops.dispatch_emit import run_token

    kind, _, target = key.partition(":")
    want = run_token.normalize_sizing_rel(root, target) if kind == "sizing" else target
    try:
        for rec in run_token.live_records(root):
            rid = rec.get("run_id")
            if rid in taken or run_token._predates_halt(root, rec) or _run_not_live(root, rid):
                continue
            if rid and (_stuck_at_minted(root, rid) or (resumed and own_unstarted_restart(root, rid, resumed))):
                continue
            if kind == "run" and rid == want:
                return rid
            named = rec.get("sizing_rel")
            if kind == "sizing" and isinstance(named, str) and run_token.normalize_sizing_rel(root, named) == want:
                return rid
    except (OSError, ValueError, TypeError):
        return None
    return None


_raw_ask_text = record.raw_ask_text


def _any_ask_run(root: Path, ask: str) -> Optional[str]:
    """A live token run recording the same normalized ask hash, whatever its session or age.

    A run halted or failed after minting its token (`_predates_halt`) or stuck at `minted` (`_stuck_at_minted`) never
    supersedes: the ask refires."""
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash
    from coordinator_core.ops.dispatch_emit.run_token import _predates_halt, live_records

    want = normalized_ask_hash(ask)
    try:
        for rec in live_records(root):
            if (
                rec.get("ask_sha256") == want
                and rec.get("run_id")
                and not _predates_halt(root, rec)
                and not _run_not_live(root, rec["run_id"])
                and not _stuck_at_minted(root, rec["run_id"])
            ):
                return rec["run_id"]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _same_ask_run(root: Path, session: str, ask: Optional[str], spooled_at: float, taken: set) -> Optional[str]:
    """The session's live token run recording the same normalized ask hash near the spool time.

    The submission record carries no ask text; the run token's `ask_sha256` does."""
    if not ask or not session:
        return None
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash
    from coordinator_core.ops.dispatch_emit.run_token import _predates_halt, live_records

    want = normalized_ask_hash(ask)
    try:
        for rec in live_records(root):
            minted = float(rec.get("minted_at") or 0)
            if (
                not _predates_halt(root, rec)
                and not _run_not_live(root, rec.get("run_id"))
                and rec.get("ask_sha256") == want
                and rec.get("session_id") == session
                and rec.get("run_id") not in taken
                and spooled_at - _LOOKBACK_S <= minted <= spooled_at + _LOOKAHEAD_S
            ):
                return rec["run_id"]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _find_run(
    root: Path,
    header: dict,
    tool_use_id: Optional[str],
    taken: set,
    sizing_key: Optional[str] = None,
    ask: Optional[str] = None,
    *,
    exact_spool: bool = False,
) -> tuple[Optional[str], bool]:
    """(run_id, coalesced): the run already minted for this entry, else (None, False).

    Stamp, then the original dispatch key, then a submission naming the same sizing
    (`sizing_key` "sizing:<rel>" only; coalesced True), then a run whose live token names the
    entry's sizing or resumed run id (a refire reuses an older run dir the mtime floor skips;
    coalesced True), then, for a bare entry, a same-session run whose token records the same
    normalized `ask` (a retry under a new tool_use_id; coalesced True), then the session's lone token."""
    session = header.get("session_id") or ""
    spooled_at = float(header.get("spooled_at") or 0)
    sizing_rel = sizing_key[len("sizing:"):] if sizing_key and sizing_key.startswith("sizing:") else None
    by_sizing: Optional[str] = None
    for run_id, sub in _submissions(root, spooled_at - _LOOKBACK_S):
        if run_id in taken:
            continue
        if sub.get("spool_id") == header["spool_id"]:
            return run_id, False
        if exact_spool:
            continue
        if tool_use_id and session and sub.get("session_id") == session and sub.get("tool_use_id") == tool_use_id:
            return run_id, False
        if "recovery_event" not in header and by_sizing is None and sizing_rel and str(sub.get("sizing_rel") or "").replace("\\", "/") == sizing_rel:
            by_sizing = run_id
    if exact_spool or "recovery_event" in header:
        return None, False
    if by_sizing and not _run_not_live(root, by_sizing):
        return by_sizing, True
    live = _live_token_run(root, sizing_key, taken)
    if live:
        return live, True
    if not sizing_key:
        same = _same_ask_run(root, session, ask, spooled_at, taken)
        if same:
            return same, True
    if session:
        return _lone_token_run(root, session, spooled_at, taken, sizing_key), False
    return None, False


def _existing_run(
    root: Path, header: dict, tool_use_id: Optional[str], taken: set, sizing_key: Optional[str] = None
) -> Optional[str]:
    """The run already minted for this entry, or None. Stamp first, then the original dispatch key, then `sizing_key`'s lanes."""
    return _find_run(root, header, tool_use_id, taken, sizing_key)[0]


def _superseded_into(marker: Optional[dict], successor: Optional[str]) -> bool:
    """True when `marker` is a `superseded` close whose evidence names `successor`: the mint's own refire closed the predecessor, so that close is no stop of the mint."""
    evidence = marker.get("superseded_evidence") if isinstance(marker, dict) else None
    return bool(successor) and isinstance(marker, dict) and marker.get("status") == "superseded" and isinstance(evidence, dict) and evidence.get("successor") == successor


def _landed_evidence(root: Path, run_id: str) -> Optional[str]:
    """The evidence that `run_id`'s work already landed (a close, `landed@<head12>` from a hand landing, or its landed
    marker at HEAD), else None. Record and index reads only; never raises, and any gap answers None."""
    try:
        from coordinator_core.ops.dispatch_emit import sibling_hold

        return sibling_hold.predecessor_closed(root, run_id) or sibling_hold.landed_without_close(root, run_id)
    except Exception:  # noqa: BLE001 - a gap in the landing record is no proof of landing
        return None


def recovery_obstruction(root: Path, predecessor: str, sizing: str, *, successor: Optional[str] = None) -> Optional[tuple]:
    """Re-read the predecessor's terminal state and the sizing's current owner. A predecessor or successor whose work landed is `("terminal", "landed: <evidence>")`."""
    from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run, run_cancel, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ask_spool import held as held_mod

    marker = halted_run.read_strict(record_dir(root, predecessor)) or {}
    held = unreadable = None
    stop = unlanded_ask._fresh_stop(root, predecessor, {})
    if stop == "superseded" and _superseded_into(marker, successor):
        stop = None
    if stop == unlanded_ask.HELD:
        held, stop = predecessor, None
    elif stop == unlanded_ask.HOLD_UNREADABLE:
        unreadable, stop = predecessor, None
    if stop and stop not in ("abandoned", "retracted"):
        return "terminal", stop
    if marker.get("halted") == run_cancel.CANCELLED:
        return "terminal", run_cancel.CANCELLED
    for landed_run in dict.fromkeys(run for run in (predecessor, successor) if run):
        evidence = _landed_evidence(root, landed_run)
        if evidence:
            return "terminal", f"landed: {evidence}"
    info = unlanded_ask._sizing_info(root, sizing)
    if info and info["status"] in unlanded_ask._STOP_SIZINGS:
        return "terminal", info["status"]
    closed_run = pipeline_run.closed_research_run(root, sizing)
    if closed_run:
        return "terminal", f"research_closed: {closed_run}"
    if successor and successor != predecessor:
        stop = unlanded_ask._fresh_stop(root, successor, {})
        if stop == unlanded_ask.HELD:
            held = held or successor
        elif stop == unlanded_ask.HOLD_UNREADABLE:
            unreadable = unreadable or successor
        elif stop:
            return "terminal", stop
    key = "sizing:" + sizing
    closed = _stale_reason(root, key)
    if closed:
        return "terminal", closed
    if held:
        hold = unlanded_ask._run_hold(root, held)
        who = f" by {hold.holder_session}; releases when: {hold.release_condition}" if hold else ""
        return HELD_KIND, f"{unlanded_ask.HELD}: run {held} is held{who}"
    if unreadable:
        detail = unlanded_ask._hold_state(root, unreadable).detail
        return HOLD_UNREADABLE_KIND, f"{unlanded_ask.HOLD_UNREADABLE}: run {unreadable} held.json {detail}; retried on the next sweep"
    if predecessor != successor and (held_mod.owner_outlives_marker(root, predecessor) or halted_run.fire_live(root, predecessor)):
        return "owner", predecessor
    live = _live_token_run(root, key, {successor} if successor else set(), (predecessor, successor))
    if live:
        return "owner", live
    gates = unlanded_ask._gate_entries(root, info.get("plan")) if info else []
    if gates:
        owners = ", ".join(dict.fromkeys(gate.split(": ", 1)[0] for gate in gates))
        return "; ".join(gates), owners
    return None


def _legacy_recovery(header: dict, payload: dict) -> bool:
    """Identify the old automatic entries by their producer's encoded key."""
    key = payload.get("tool_use_id")
    return (
        "recovery_event" not in header
        and header.get("session_id") in _LEGACY_RECOVERY_SOURCES
        and isinstance(key, str)
        and key.startswith(tuple(f"{source}-" for source in _LEGACY_RECOVERY_SOURCES))
    )


def _legacy_payload(header: dict, payload: str | bytes) -> bool:
    try:
        parsed = json.loads(payload)
    except (ValueError, UnicodeError):
        return True
    return not isinstance(parsed, dict) or _legacy_recovery(header, parsed)


def _legacy_held_entry(root: str, sid: str, header: dict) -> bool:
    if "recovery_event" in header or header.get("session_id") not in _LEGACY_RECOVERY_SOURCES:
        return False
    try:
        _, payload = record.read_entry(record.entry_path(root, sid))
        return _legacy_payload(header, payload)
    except (OSError, ValueError):
        return False


def _engine_resume(header: dict, payload: Any) -> bool:
    """True for an entry the engine wrote to resume a run by itself; an ask an EM sent is never one."""
    return "recovery_event" in header or (
        isinstance(payload, dict) and str(payload.get("tool_use_id") or "").startswith(("stage-wait-", "abandon-retry-"))
    )


def _run_on_hold(root: Path, run_id: Optional[str], payload: bytes, header: dict) -> bool:
    """True when the run, one it continues, or the run this recovery resumes is on an active `run.hold`, and nothing
    was launched yet. An unreadable `held.json` launches nothing either; `_recovery_gate` bounds and reports it."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    if header.get("fire_indeterminate") or header.get("recovery_launch_claim"):
        return False
    event = header.get("recovery_event")
    runs = {run_id, _recovery_predecessor(json.loads(payload or b"{}")) if "recovery_event" in header else None}
    runs.add(event.get("research_origin") if isinstance(event, dict) else None)
    return any(unlanded_ask._run_hold(root, run) for run in runs if isinstance(run, str))


def _consumed_by_own_mint(root: Path, header: dict, predecessor: str, successor: Optional[str]) -> bool:
    """True when this entry's own mint moved `predecessor`'s marker off `halted`.

    A new run: the marker is superseded and names that run. The same run re-armed: the marker reads `resumed` and still
    has the digest the mint sealed in `recovery_resumed_sha256`. Any later write by anyone else breaks the seal."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if successor and successor != predecessor:
        return _superseded_into(halted_run.read_strict(record_dir(root, predecessor)), successor)
    sealed = header.get("recovery_resumed_sha256")
    return isinstance(sealed, str) and sealed == _resumed_marker_digest(root, predecessor)


def _rearmed_by_own_mint(root: Path, header: dict, parsed: dict, run_id: str) -> bool:
    """True when `run_id` stands re-armed by this entry's mint and nothing launched it: the seal holds, the parked
    launch carries this entry's key, and no fire is recorded or live. Any unreadable record answers False."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

    try:
        if _recovery_predecessor(parsed) != run_id or not _consumed_by_own_mint(root, header, run_id, run_id):
            return False
        pending = halt_resume_record._read_pending(record_dir(root, run_id)) or {}
        if not parsed.get("tool_use_id") or pending.get("tool_use_id") != parsed["tool_use_id"] or pending.get("refused"):
            return False
        return not (read_run_stage(root, run_id) or {}).get("fire_id") and not halted_run.fire_live(root, run_id)
    except (OSError, ValueError):
        return False


def _rehalt_unlaunched(root: Path, header: dict, parsed: dict, run_id: str) -> None:
    """Put a run this entry re-armed but never launched back to `halted`, so it reads as paused work and not as a live
    run. No-op for any other run. Never raises."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if _rearmed_by_own_mint(root, header, parsed, run_id):
        halted_run.rollback_refused_refire(record_dir(root, run_id), root, parsed["tool_use_id"])


def _is_research_rerun(payload: Any) -> bool:
    """True for a recovery entry that re-runs a research run with no sizing."""
    try:
        return payload["tool_input"]["args"].get("research_rerun") is True
    except (KeyError, TypeError, AttributeError):
        return False


def _research_rerun_gate(root: Path, header: dict, parsed: dict, successor: Optional[str]) -> Optional[tuple]:
    from coordinator_core.ask_spool import held as held_mod
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import halted_run, research_resume, run_cancel, run_hold, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    predecessor, event = _recovery_predecessor(parsed), header.get("recovery_event")
    origin = event.get("research_origin") if isinstance(event, dict) else None
    if not all(isinstance(run, str) and safe_id(run) for run in (predecessor, origin)):
        return "terminal", "malformed recovery entry"
    bar = auto_resume_gate.barred(root, predecessor, event.get("clearing_witness"))
    if bar:
        return "terminal", bar
    marker = halted_run.read_strict(record_dir(root, predecessor)) or {}
    launched = bool(successor) and _superseded_into(marker, successor)
    stop = unlanded_ask._fresh_stop(root, predecessor, {})
    if stop == "superseded" and launched:
        stop = None
    if stop and stop not in (unlanded_ask.HELD, unlanded_ask.HOLD_UNREADABLE):
        return "terminal", stop
    if marker.get("halted") == run_cancel.CANCELLED:
        return "terminal", run_cancel.CANCELLED
    for run in (predecessor, origin):
        kind = unlanded_ask._hold_state(root, run).kind
        if kind == run_hold.ACTIVE:
            return HELD_KIND, f"{unlanded_ask.HELD}: run {run} is held"
        if kind == run_hold.UNREADABLE:
            return HOLD_UNREADABLE_KIND, f"{unlanded_ask.HOLD_UNREADABLE}: run {run} held.json; retried on the next sweep"
    for run in dict.fromkeys(run for run in (predecessor, successor) if run):
        evidence = _landed_evidence(root, run)
        if evidence:
            return "terminal", f"landed: {evidence}"
    later = research_resume.later_rerun(root, origin, predecessor)
    if later and later != successor:
        return "terminal", f"a later re-run of {origin} took over: {later}"
    if predecessor != successor and (
        held_mod.owner_outlives_marker(root, predecessor) or halted_run.fire_live(root, predecessor)
    ):
        return "owner", predecessor
    key = research_resume.identity(root.resolve(), predecessor, event, launched=launched)
    if key is None or key != parsed.get("tool_use_id"):
        return WITNESS_VOID_KIND, predecessor
    return None


#: Tries of a research re-run whose emit or evidence copy fails in passing (about 20 minutes), then it is given up.
RERUN_TRIES = 8


def _mint_research_rerun(root: Path, path: str, header: dict, payload: bytes, parsed: dict) -> tuple[str, dict]:
    """`(run id, stamped header)` of the entry's re-run: an unstarted one made for it, else a new emit.

    Raises `research_resume.RerunRefused`."""
    from coordinator_core.ops.dispatch_emit import research_resume

    predecessor = _recovery_predecessor(parsed)
    since = float(header.get("spooled_at") or 0) - STAGE_PROOF_SLACK_S  # the file clock may lag `time.time`
    params = research_resume.recompute(root, predecessor)
    params.pop("labels", None)  # `labels` would narrow the re-run to the agents it names
    research_resume.keep_evidence(root, predecessor, params["scratch_dir"])
    run_id = research_resume.unstarted_rerun(root, header["recovery_event"]["research_origin"], since)
    if run_id is None:
        run_id = research_resume.emit(root, params)["run_id"]
    return run_id, _stamp_recovery_mint(path, header, payload, run_id)


def _complete_research_mint(root: Path, parsed: dict, run_id: str) -> dict:
    """Link the re-run to the halted run and carry its revisions (both repeatable); the header's script and digest."""
    from coordinator_core.ops.dispatch_emit import pipeline_run, research_resume

    script = pipeline_run.emitted_pipeline_run(root, run_id)
    if script is None:
        raise RuntimeError(f"{MINTED_CHILD_NO_RUN_DIR} ({run_id}): the re-run has no emitted script")
    predecessor = _recovery_predecessor(parsed)
    research_resume.link(root, predecessor, run_id)
    research_resume.carry_revisions(root, predecessor, run_id)
    return {
        "script_path": script.relative_to(root).as_posix(),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    }


def _recovery_gate(root: Path, header: dict, parsed: dict, *, successor: Optional[str] = None) -> Optional[tuple]:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import pending_oracle, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    if _is_research_rerun(parsed):
        return _research_rerun_gate(root, header, parsed, successor)
    try:
        args = parsed["tool_input"]["args"]
        predecessor, sizing = args[RESUME_RUN_ID_ARG], args["sizing"]
        event = header["recovery_event"]
    except (KeyError, TypeError):
        return "terminal", "malformed recovery entry"
    if not isinstance(predecessor, str) or not safe_id(predecessor) or not isinstance(sizing, str) or not isinstance(event, dict):
        return "terminal", "malformed recovery entry"
    bar = auto_resume_gate.barred(root, predecessor, event.get("clearing_witness"))
    if bar:
        return "terminal", bar
    if not (root / sizing).resolve().is_relative_to(root.resolve()):
        return "terminal", "malformed recovery entry"
    obstruction = recovery_obstruction(root, predecessor, sizing, successor=successor)
    if obstruction:
        return obstruction
    consumed = _consumed_by_own_mint(root, header, predecessor, successor)
    key = pending_oracle.recovery_identity(root.resolve(), predecessor, sizing, event, consumed=consumed)
    if key is None or key != parsed.get("tool_use_id"):
        return WITNESS_VOID_KIND, predecessor
    if event["clearing_witness"]["kind"] not in ("stage_wait_cleared", "quota_clear"):
        wait = stage_wait.read(root, predecessor)
        blockers = stage_wait.recovery_blockers(wait) if wait else []
        if blockers and not stage_wait.recovery_witness(root, predecessor, blockers):
            return "stage wait still blocked", predecessor
    return None


def _stale_reason(root: Path, key: str) -> Optional[str]:
    """Why the entry's declared target moved or landed, else None. Stats and reads only; no git spawn.

    "sizing:" keys: the sizing file is gone, its `plan:` edge names a missing file, or the plan
    spine has rows that are all closed by disposition with nothing rulable and no ledger-halt
    pointer (the all-landed cases `resumable_plan` still resumes are not stale). A sizing with no
    `plan:` edge is fresh. "run:" keys: the run dir and its record dir are both gone. Any read trouble is not stale."""
    try:
        kind, _, target = key.partition(":")
        if kind == "run":
            if not _SAFE_NAME.match(target):
                return None
            from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

            # trap: RUN_DIR_ROOT is scratch and can be cleared under a run that is still resumable.
            kept = any(os.path.isdir(root / base / target) for base in (RUN_DIR_ROOT, RECORD_DIR_ROOT))
            return None if kept else f"run {target} is gone"
        if kind != "sizing":
            return None
        rel = PurePosixPath(target)
        if rel.is_absolute() or ".." in rel.parts:
            return None
        sizing_path = root / rel
        if not sizing_path.is_file():
            from coordinator_core.ops._sizing_citation import resolve_sizing_citation

            archived = resolve_sizing_citation(root, target)
            if archived is None or not archived.is_file():
                return f"sizing {target} is gone"
            sizing_path = archived
        import yaml

        doc = yaml.safe_load(sizing_path.read_text(encoding="utf-8"))
        edge = doc.get("plan") if isinstance(doc, dict) else None
        if not isinstance(edge, str) or not edge.strip():
            return None
        from coordinator_core.ops.dispatch_emit.sizing_fire import single_dated_plan_edge

        plan_rel = edge.strip()
        plan_path = root / plan_rel
        if not plan_path.is_file():
            twin = single_dated_plan_edge(plan_rel)
            plan_path = root / twin
            if not plan_path.is_file():
                return f"plan {plan_rel} is gone"
            plan_rel = twin
        from coordinator_core.ops.dispatch_emit import ask_contract
        from coordinator_core.ops.dispatch_emit.spine_read import (
            NON_DISPATCHABLE_DISPOSITIONS,
            LocateStatus,
            load_rows_memo,
            with_canonical_disposition,
        )

        located = load_rows_memo(plan_path.read_text(encoding="utf-8"))
        if located.status is not LocateStatus.LOCATED:
            return None
        rows = [with_canonical_disposition(r) for r in located.rows]
        if not rows or any(
            not isinstance(r, dict) or r.get("disposition") not in NON_DISPATCHABLE_DISPOSITIONS for r in rows
        ):
            return None
        register = doc.get("requirement_register")
        register_rows = register.get("rows") if isinstance(register, dict) else None
        if isinstance(register_rows, list) and ask_contract.rulable_ids(register_rows):
            return None
        if ask_contract.ledger_halt_path(root, plan_rel).exists():
            return None
        return f"plan {plan_rel} has every row closed"
    except Exception:  # noqa: BLE001 - an unreadable target is the mint's to refuse, never a withdrawal
        return None


def _naming_submitting_repo(root: Path, payload: dict) -> dict:
    """`payload` with the submitting session's anchor repo as the call's absolute `repo`, when that anchor and the
    launch repo differ and the call names no `repo` of its own; else `payload` unchanged.

    A relative `sizing` always names `root`, the repo the entry was spooled in, also when the file is missing there:
    under the session's anchor the engine could mint another repo's sizing of the same name."""
    from coordinator_core.bash_guards._write_bump_applicability import launch_anchor_disagreement

    session = payload.get("session_id")
    tool_input = payload.get("tool_input")
    if not (isinstance(session, str) and session and isinstance(tool_input, dict)):
        return payload
    args = tool_input.get("args")
    args = {"ask": args} if isinstance(args, str) and args.strip() else args
    if not isinstance(args, dict) or args.get("repo"):
        return payload
    if any(isinstance(item, dict) and item.get("repo") for item in (args.get("asks") or ())):
        return payload
    sizing = args.get("sizing")
    if isinstance(sizing, str) and sizing and not Path(sizing).is_absolute():
        from coordinator_core.hooks.submit_engine_ask import _repo_root

        tried = _repo_root(None, payload)
        if tried is None or tried.resolve() != root.resolve():
            return {**payload, "tool_input": {**tool_input, "args": {**args, "repo": str(root.resolve())}}}
        return payload
    cwd = payload.get("cwd")
    env = payload.get("env") if isinstance(payload.get("env"), dict) else None
    if env and env.get("CLAUDE_PROJECT_DIR"):
        env = {**os.environ, **env}
    disagree = launch_anchor_disagreement(session, cwd if isinstance(cwd, str) and cwd else None, env)
    if not (disagree and Path(disagree[0]).is_absolute()):
        return payload
    return {**payload, "tool_input": {**tool_input, "args": {**args, "repo": str(Path(disagree[0]))}}}


def _as_submitter(header: dict, payload: dict) -> dict:
    """`payload` with `session_id` set to the entry's submitting session (`header["session_id"]`), so the run stage the
    mint writes names the submitter, never the session the drain runs in. An engine-written or legacy-source header
    (not a real session) leaves `payload` unchanged."""
    submitter = header.get("session_id")
    if not (isinstance(submitter, str) and submitter) or submitter in _REFIRE_SESSIONS or submitter in _LEGACY_RECOVERY_SOURCES:
        return payload
    if payload.get("session_id") == submitter:
        return payload
    return {**payload, "session_id": submitter}


def _as_run_owner(root: Path, header: dict, payload: dict) -> dict:
    """`payload` with `session_id` set to the driver of the run it resumes, when the entry is an engine-written refire.

    An engine-written refire (`_REFIRE_SESSIONS`) carries its source label as the caller, which `resume_gate.check_resume`
    reads as a foreign driver of the run it resumes. Any other entry, or a run with no recorded driver, is returned
    unchanged: a real session that is not the run's owner is still refused, unless the run's newest fire is
    exited with a dead pid and nothing running (`resume_gate._terminal_fire_evidence`): a live owner session
    with no live fire drives nothing, so the refire is the owner's to fire.

    An engine-written refire that records no cwd takes the spool's own repo: without one the cross-repo check reads the
    engine process's directory and refuses the repo against an unrelated one."""
    engine_written = header.get("session_id") in _REFIRE_SESSIONS
    if engine_written and not payload.get("cwd"):
        payload = {**payload, "cwd": str(root)}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, read_run_stage

        args = payload["tool_input"]["args"]
        run_id = args.get(RESUME_RUN_ID_ARG) if isinstance(args, dict) else None
        if not (isinstance(run_id, str) and run_id):
            return payload
        if not engine_written:
            from coordinator_core.ops.dispatch_emit.resume_gate import _terminal_fire_evidence

            if _terminal_fire_evidence(root, run_id) is None:
                return payload
        owner = (read_run_stage(root, run_id) or {}).get("session_id")
    except (KeyError, TypeError, AttributeError, ImportError, OSError):
        return payload
    if not (isinstance(owner, str) and owner):
        return payload
    if owner != header.get("session_id") and _session_positively_dead(root, owner):
        return payload
    return {**payload, "session_id": owner}


def _session_positively_dead(root: Path, session_id: str) -> bool:
    """True only for a positive dead witness (`liveness.session_live_with_basis`); an indeterminate or unreadable witness is False."""
    try:
        from coordinator_core.ops.dispatch_emit.blocker_check import _POSITIVE_DEAD_BASES
        from coordinator_core.session import liveness

        live, basis = liveness.session_live_with_basis(session_id, cwd=str(root))
    except Exception:  # noqa: BLE001 - an unreadable witness is no death verdict
        return False
    return live is False and basis in _POSITIVE_DEAD_BASES


_DOOR_REASON_PREFIX = "coordinator-door:"
_PARENT_LAUNCHER_PREFIX = "ask-parent-"


def _read_submission(root: Path, run_id: str) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    try:
        data = json.loads((root / RUN_DIR_ROOT / run_id / _SUBMISSION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _door_timeout_run(header: dict, data: Optional[dict], tool_use_id: Optional[str]) -> bool:
    """True for an entry the C door spooled ("engine gave no answer in time"; the session was told SPOOLED and holds no
    launcher) whose run's submission records the entry's own `tool_use_id`. Any other reason is false: a hook reply can start its minted run itself (`_minted_spool_reply`), and firing that run again would double it."""
    return (
        isinstance(data, dict) and bool(tool_use_id) and data.get("tool_use_id") == tool_use_id
        and str(header.get("reason") or "").startswith(_DOOR_REASON_PREFIX)
    )


def _unlaunched_spool_run(
    root: Path, sid: str, header: dict, run_id: object, tool_use_id: Optional[str] = None
) -> bool:
    """True when the run this entry found (not minted now) has no launcher: it carries this entry's spool stamp, the spooling session is positively dead, or the C door spooled the entry (`_door_timeout_run`), and the run sits at stage `minted`."""
    if not isinstance(run_id, str) or not _SAFE_NAME.match(run_id) or header.get("minted_here"):
        return False
    if notice.run_disposition(str(root), run_id, sid) not in (None, "minted"):
        return False
    data = _read_submission(root, run_id)
    if isinstance(data, dict) and data.get("spool_id") == sid:
        return True
    if _door_timeout_run(header, data, tool_use_id):
        return True
    spooler = header.get("session_id")
    return isinstance(spooler, str) and bool(spooler) and _session_positively_dead(root, spooler)


def _run_owner_sessions(root: Path, run_id: str) -> set:
    """Sessions the run records as its owner: its live token's, and its `run.json` verified EM route's. Never raises."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    owners: set = set()
    try:
        owners.add((run_token._read_rec(root, run_id) or {}).get("session_id"))
    except Exception:  # noqa: BLE001 - an unreadable token names no owner
        pass
    try:
        route = json.loads((record_dir(root, run_id) / "run.json").read_text(encoding="utf-8")).get("verified_em_route")
        owners.add(route.get("session_id") if isinstance(route, dict) else None)
    except Exception:  # noqa: BLE001 - an unreadable record names no owner
        pass
    return {o for o in owners if isinstance(o, str) and o}


def _orphaned_door_run(root: Path, sid: str, header: dict, run_id: object) -> bool:
    """True when the run a door-timeout entry coalesced into is its own spooler's, unlaunched, and the drain can start it.

    The C door told the spooling session SPOOLED, so it holds no launcher for a run the timed-out evaluation minted (a
    resume child carries no submission, so `_unlaunched_spool_run` cannot tie it to the entry). A run another session owns
    is left to its owner."""
    if not isinstance(run_id, str) or not _SAFE_NAME.match(run_id) or header.get("minted_here"):
        return False
    spooler = header.get("session_id")
    if not (isinstance(spooler, str) and spooler and str(header.get("reason") or "").startswith(_DOOR_REASON_PREFIX)):
        return False
    if notice.run_disposition(str(root), run_id, sid) not in (None, "minted") or not _unlaunched_run(root, run_id):
        return False
    if spooler not in _run_owner_sessions(root, run_id):
        return False
    return notice.resume_launcher(str(root), run_id) is not None or _minted_script(root, header, run_id).is_file()


def _parent_launcher(root: Path, header: dict, run_id: str) -> Optional[str]:
    """The `ask-parent-*.launcher.workflow.mjs` a door-timeout multi-ask run's submission names, when the file exists:
    that one script starts every ask of the submission. None for any other entry or a single-ask run."""
    data = _read_submission(root, run_id)
    script = data.get("script_path") if isinstance(data, dict) else None
    if not (isinstance(script, str) and script and str(header.get("reason") or "").startswith(_DOOR_REASON_PREFIX)):
        return None
    if not PurePosixPath(script.replace("\\", "/")).name.startswith(_PARENT_LAUNCHER_PREFIX):
        return None
    return script if (root / script).is_file() else None


def _naming_spool_home(root: Path, reason: str) -> str:
    """`reason` with the cross-repo refusal's "this session's repo" naming `root`, the repo the drain mints from, not the asker's cwd repo."""
    if _CROSS_REPO_REFUSAL not in reason:
        return reason
    return _SESSION_REPO_NAMED.sub(lambda m: m.group(1) + str(root) + m.group(2), reason, count=1)


_RESUME_SCRIPT = "resume-script.workflow.mjs"


def _resume_script_run(root: Path, hso: dict) -> Optional[str]:
    """The run a recovery refire's allow reply resolves to when its reason names none: the hso's predecessor, then
    successor run key, then the parent run dir of an `updatedInput.scriptPath` that is a resume script. A script-path
    candidate must be a full run id naming an existing dir directly under RUN_DIR_ROOT; else None."""
    from coordinator_core.hooks._engine_ask_gates import predecessor_run, successor_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    for keyed in (predecessor_run(hso), successor_run(hso)):
        if keyed:
            return keyed
    updated = hso.get("updatedInput")
    script = updated.get("scriptPath") if isinstance(updated, dict) else None
    if not isinstance(script, str):
        return None
    path = PurePosixPath(script.replace("\\", "/"))
    run_id = path.parent.name
    if path.name != _RESUME_SCRIPT or not _ASK_RUN.fullmatch(run_id) or not os.path.isdir(root / RUN_DIR_ROOT / run_id):
        return None
    return run_id


def _mint(
    root: Path, header: dict, payload: dict, evaluate: Optional[Evaluate], taken: set, reply_out: Optional[dict] = None,
    *, payload_bytes: bytes | None = None,
) -> str:
    """Mint through the submit hook's own emit path, into the repo the ask was submitted from; the run id, or _Refused.

    `reply_out`, when given, receives the envelope's `script_path`, `sha256` and `fire_args` (`_reply_of`)."""
    if evaluate is None:
        from coordinator_core.hooks.submit_engine_ask import evaluate as evaluate_fn
    else:
        evaluate_fn = evaluate
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        DeadlineRefused, bind_issued_deadline, bind_issued_run, parse_issued_deadline,
    )

    spec = header.get("fire")
    bound = parse_issued_deadline(spec["issued_deadline"]) if isinstance(spec, dict) and "issued_deadline" in spec else None
    if bound is not None:
        bound.remaining_ns()
    prior_run = _recovery_predecessor(payload) if "recovery_event" in header and reply_out is not None else None
    prior_halt = _recovery_halt_digest(root, prior_run) if isinstance(prior_run, str) else None
    submit = _naming_submitting_repo(root, _as_run_owner(root, header, _as_submitter(header, payload)))
    submit = {key: value for key, value in submit.items() if key != "queue_fire"}
    valid_generation = None
    if isinstance(spec, dict) and spec.get("request_generation") and payload_bytes is not None:
        import hashlib
        from coordinator_core.ops.workflow_fire import queue_grant

        if queue_grant.verify(spec, hashlib.sha256(payload_bytes).hexdigest(), str(root)):
            valid_generation = spec["request_generation"]
    if isinstance(spec, dict) and spec.get("verified_em_route") and (spec.get("start", True) or valid_generation):
        submit = {**submit, "queue_fire": {
            "em_family": spec["verified_em_route"]["provider"],
            "verified_em_route": spec["verified_em_route"],
            "request_generation": valid_generation,
        }}
    from coordinator_core.session.core import session_identity_override

    stamped_as = submit.get("session_id")
    with bind_issued_deadline(bound), session_identity_override(stamped_as if isinstance(stamped_as, str) else None):
        envelope = _submit_uncached(root, evaluate_fn, submit)
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    hso = hso if isinstance(hso, dict) else {}
    reason = str(hso.get("permissionDecisionReason") or "")
    if hso.get("permissionDecision") != "allow" or not hso.get("updatedInput"):
        raise _Refused(_naming_spool_home(root, reason) or "the submit hook answered without a run")
    named = _ASK_RUN.search(reason)
    tool_input = payload.get("tool_input")
    args = tool_input.get("args") if isinstance(tool_input, dict) else None
    resume = args.get("resume_run_id") if isinstance(args, dict) else None
    resume = resume.strip() if isinstance(resume, str) and resume.strip() else None
    key = record.coalesce_key(payload)
    from coordinator_core.hooks._engine_ask_gates import _reply_of, predecessor_run, successor_run

    keyed = successor_run(hso)
    run_id = (keyed if keyed and _ASK_RUN.fullmatch(keyed) else None) or (
        resume if resume and resume in reason else None
    ) or (named.group(0) if named else None) or _existing_run(root, header, payload.get("tool_use_id"), taken, key)
    if not run_id and "recovery_event" in header:
        run_id = _resume_script_run(root, hso)
    if not run_id:
        raise _Refused(f"the submit hook allowed the ask but named no run: {reason[:400]!r}")
    if not _payload_run_matches(root, payload, run_id):
        raise _Refused(f"released ask resolved run {run_id}, not the payload's {resume or key}")
    from coordinator_core.hooks.submit_engine_ask import _stamp_refire_successor

    _stamp_refire_successor(root, [i for i in (predecessor_run(hso), resume) if i], run_id)
    minted_reply = _reply_of(envelope)
    if bound is not None and minted_reply.get("script_path"):
        bind_issued_run(root, run_id, minted_reply["script_path"], bound)
    if reply_out is not None:
        reply_out.update({k: minted_reply[k] for k in ("script_path", "sha256", "fire_args") if minted_reply.get(k)})
        if prior_halt and prior_run == run_id:
            reply_out["recovery_halt_sha256"] = prior_halt
            resumed = _resumed_marker_digest(root, run_id)
            if resumed:
                reply_out["recovery_resumed_sha256"] = resumed
    return run_id


def _resumed_marker_digest(root: Path, run_id: str) -> Optional[str]:
    """Digest of `run_id`'s halt marker when the drain's own mint left it `resumed`, else None. Never raises."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    try:
        raw = (record_dir(root, run_id) / HALTED_FILE).read_bytes()
        doc = json.loads(raw)
    except (OSError, ValueError):
        return None
    return hashlib.sha256(raw).hexdigest() if isinstance(doc, dict) and doc.get("status") == "resumed" else None


def _rewrite(path: str, header: dict, payload: bytes) -> None:
    """Replace the entry atomically, keeping mode 0600."""
    from coordinator_core.ops.dispatch_emit import halts_index

    tmp = f"{path}.{os.getpid()}.tmp"
    body = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + payload
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, record.FILE_MODE)
    try:
        view = memoryview(body)
        while view:
            view = view[os.write(fd, view):]
    except BaseException:
        os.close(fd)
        os.unlink(tmp)
        raise
    stamp = halts_index.stamp_of(fd) if path.endswith((record.MINTED_SUFFIX, record.WITHDRAWN_SUFFIX)) else None
    os.close(fd)
    os.replace(tmp, path)
    if stamp is not None:
        # `path` is <root>/.coordinator-local/ask-spool/<entry>.
        halts_index.note_entry(Path(path).parents[2], path, stamp, header, payload)


#: `owner` named by `_live_sizing_obstruction` when the run-token store cannot be read.
TOKEN_STORE_UNREADABLE = "token-store-unreadable"


def _stamp_recovery_mint(path: str, header: dict, payload: bytes, run_id: str) -> dict:
    """Stamp the run id on the claimed recovery entry and carry it through the rest of this pass."""
    if "recovery_event" not in header or header.get("recovery_minted_run") == run_id:
        return header
    stamped = {**header, "recovery_minted_run": run_id}
    try:
        _rewrite(path, stamped, payload)
    except OSError as exc:
        logging.getLogger(__name__).warning("recovery mint stamp not written for %s (%s)", run_id, exc)
    return stamped


def _reusable_minted_run(root: Path, run_id: object, taken: set) -> Optional[str]:
    """The run a recovery entry already minted when its record is still open (not halted or landed); else None."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if not (isinstance(run_id, str) and _SAFE_NAME.match(run_id)) or run_id in taken:
        return None
    stage = read_run_stage(root, run_id)
    if not stage or stage.get("stage") in ("halted", "landed"):
        return None
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except ValueError:
        return None
    if marker and (halted_run.payload_is_terminal(marker) or marker.get("halted") == MINTED_WITHOUT_DISPATCH):
        return None
    return run_id


def _live_sizing_obstruction(root: Path, parsed: dict, allowed: set) -> Optional[tuple]:
    """An `owner` obstruction when a run outside `allowed` holds a live token for the recovery payload's sizing; else None.

    A token with no `sizing_rel` is matched by run id only and never counts as a sizing match. An unreadable token store
    fails closed: the entry waits (`owner` `TOKEN_STORE_UNREADABLE`) rather than firing a sizing that may be live."""
    try:
        sizing = parsed["tool_input"]["args"]["sizing"]
    except (KeyError, TypeError):
        return None
    if not isinstance(sizing, str) or not sizing.strip():
        return None
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        want = run_token.normalize_sizing_rel(root, sizing)
        for rec in run_token.held_records(root, strict=True):
            rid = rec.get("run_id")
            named = rec.get("sizing_rel")
            if rid in allowed or not isinstance(named, str) or not named:
                continue
            if run_token.normalize_sizing_rel(root, named) == want and not own_unstarted_restart(root, str(rid), allowed):
                return "owner", str(rid)
    except Exception:  # noqa: BLE001 - an unreadable token store may hide a live run
        return "owner", TOKEN_STORE_UNREADABLE
    return None


def _retire_recovery_leftovers(root: Path, parsed: Any, keep: Optional[str], now: float) -> None:
    """Close the sizing's minted shells except `keep` (every one when None, an entry withdrawn); never raises."""
    try:
        from coordinator_core.ask_spool import minted_shells

        minted_shells.retire(root, parsed["tool_input"]["args"]["sizing"], keep, now)
    except Exception as exc:  # noqa: BLE001 - a retire failure never blocks the drain
        logging.getLogger(__name__).debug("recovery leftover retire failed (%s)", exc)


def _stamp(root: Path, run_id: str, spool_id: str, stage_only: bool = False) -> None:
    """Add spool_id to the run's submission record so a re-drain finds it by stamp.

    `stage_only` also records `stage_only: true` there (a `start: false` mint), which `_handle_never_launched` reads."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    path = root / RUN_DIR_ROOT / run_id / _SUBMISSION
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and (data.get("spool_id") != spool_id or (stage_only and data.get("stage_only") is not True)):
            data["spool_id"] = spool_id
            if stage_only:
                data["stage_only"] = True
            path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
            _forget_submission(path)
    except (OSError, ValueError):
        pass


def _notify(root: str, header: dict, fields: dict) -> bool:
    """Append one line to notices/<session_id>.jsonl; False when the entry names no usable session."""
    session = header.get("session_id")
    if (
        not isinstance(session, str)
        or session in _REFIRE_SESSIONS
        or session in _LEGACY_RECOVERY_SOURCES
        or not _SAFE_NAME.match(session)
    ):
        return False
    directory = os.path.join(record.spool_dir(root), NOTICES_DIR)
    os.makedirs(directory, mode=record.DIR_MODE, exist_ok=True)
    line = json.dumps({"spool_id": header["spool_id"], "at": time.time(), **fields}, separators=(",", ":")) + "\n"
    append_line(
        os.path.join(directory, session + ".jsonl"), line.encode("utf-8"), wait_secs=None, mode=record.FILE_MODE,
        share_delete=False,
    )
    return True


def _reclaim_stale(root: str, stale_after_s: float, now: float) -> None:
    """Return claims whose drainer died back to pending."""
    from coordinator_core.locked_write import LockTimeout, held_lock

    try:
        names = os.listdir(record.spool_dir(root))
    except FileNotFoundError:
        return
    for name in names:
        if not name.endswith(record.CLAIMED_SUFFIX):
            continue
        sid = name[: -len(record.CLAIMED_SUFFIX)]
        try:
            path = record.entry_path(root, sid, record.CLAIMED_SUFFIX)
            if now - os.stat(path).st_mtime < stale_after_s:
                continue
            header, _ = record.read_entry(path)
            if "recovery_event" in header:
                with held_lock(Path(record.entry_path(root, sid)), timeout=0.05):
                    if os.path.isfile(path) and record._holder_dead(root, sid):
                        record.release(root, sid)
            else:
                record.release(root, sid)
        except (OSError, ValueError, LockTimeout):
            continue


def _is_unfireable(header: dict) -> bool:
    """True for an entry the engine refuses for good: a refusal naming the session driving its run, or the cross-repo gate's
    refusal (queued or not). `header` already carries this failure's `attempts` and `last_error`."""
    last_error = str(header.get("last_error") or "")
    if MINTED_CHILD_NO_RUN_DIR in last_error:
        return "recovery_event" in header
    if _NAMED_NO_RUN in last_error and int(header.get("attempts") or 0) >= NAMED_NO_RUN_CAP:
        return True
    return _DRIVEN_BY_SESSION in last_error or _CROSS_REPO_REFUSAL in last_error


def _resume_owner_session(root: str, payload: bytes) -> Optional[str]:
    """The session driving the run a refire entry resumes (its run-token record's session), else the live G-EM, else None."""
    try:
        args = json.loads(payload)["tool_input"]["args"]
        run_id = args.get("resume_run_id") if isinstance(args, dict) else None
        if isinstance(run_id, str) and run_id:
            from coordinator_core.ops.dispatch_emit import run_token

            owner = (run_token._read_rec(Path(root), run_id) or {}).get("session_id")
            if isinstance(owner, str) and _SAFE_NAME.match(owner):
                return owner
    except Exception:  # noqa: BLE001 - no resolvable owner falls to the G-EM
        pass
    gem = _gem_session()
    return gem if gem and _gem_serves(root) else None


def _gem_serves(root: str) -> bool:
    """False when the live G-EM holder names a repo that does not contain `root`: its session is another repo's, not this spool's reader. Never raises."""
    try:
        from coordinator_core.group_em import gem_home

        holder = gem_home.gem_holder()
        repo = holder.get("repo_root") if holder else None
        return not (isinstance(repo, str) and repo) or gem_home.contains(repo, root)
    except Exception:  # noqa: BLE001 - an unknown holder keeps the G-EM route
        return True


def _addressed_to_reader(root: str, header: dict, payload: bytes) -> dict:
    """`header` with `session_id` replaced by the resumed run's owner session when the entry is an engine-written refire."""
    if header.get("session_id") not in _REFIRE_SESSIONS:
        return header
    return {**header, "session_id": _resume_owner_session(root, payload)}


def _named_no_run_notice(sid: str, payload: bytes) -> dict:
    """Notice fields for a withdrawn named-no-run entry: the run it resumes (else the spool id) and the re-ask route."""
    try:
        args = json.loads(payload)["tool_input"]["args"]
    except (ValueError, KeyError, TypeError):
        args = None
    args = args if isinstance(args, dict) else {}
    run_id = args.get("resume_run_id")
    sizing = args.get("sizing")
    has_sizing = isinstance(sizing, str) and bool(sizing.strip())
    return {
        "run_id": run_id if isinstance(run_id, str) and run_id.strip() else sid,
        "remedy": "re-ask via engine-ask with {sizing: " + (sizing.strip() if has_sizing else "<path>") + "}",
    }


def _withdraw_unfireable(root: str, sid: str, header: dict, payload: bytes, counts: dict) -> bool:
    """Withdraw the claimed entry as `unfireable: <last_error>` and notify who must know; False when it is still fireable.

    The submitter is told; an engine-written refire entry (`_REFIRE_SESSIONS`) names no reading session, so its notice goes
    to the session driving the run it resumes. A withdrawal that cannot land returns False: the entry stays pending."""
    if not _is_unfireable(header):
        return False
    try:
        if not record.withdraw(root, sid, "unfireable: " + str(header.get("last_error") or ""), by="drain")["withdrawn"]:
            return False
    except (OSError, ValueError):
        return False
    counts["withdrawn"] += 1
    _revoke_grant(header)
    fields = {"status": "withdrawn", "reason": "unfireable: " + str(header.get("last_error") or ""), "attempts": header["attempts"]}
    if _NAMED_NO_RUN in str(header.get("last_error") or ""):
        fields.update(_named_no_run_notice(sid, payload))
    if _notify(root, _addressed_to_reader(root, header, payload), fields):
        counts["notified"] += 1
    return True


def _fail(
    root: str, sid: str, path: str, header: dict, payload: bytes, why: str, counts: dict, loaded: bool,
    now: Optional[float] = None,
) -> None:
    """`loaded` False (entry unreadable or still being written) keeps the entry's bytes untouched."""
    attempts = int(header.get("attempts") or 0) + 1
    clock = time.time() if now is None else now
    header = {**header, "attempts": attempts, "last_error": why[:500], "next_attempt_at": clock + _backoff(attempts)}
    if loaded:
        try:
            _rewrite(path, header, payload)
        except OSError:
            pass
        if _withdraw_unfireable(root, sid, header, payload, counts):
            return
    try:
        record.release(root, sid)
    except OSError:
        pass  # the claim stays; _reclaim_stale returns it to pending
    counts["failed"] += 1
    if attempts == 1 or attempts % _FAILURE_NOTICE_EVERY == 0:
        fields = {"status": "failed", "attempts": attempts, "error": header["last_error"]}
        if _notify(root, _addressed_to_reader(root, header, payload), fields):
            counts["notified"] += 1
        if header.get("queued") and attempts % _FAILURE_NOTICE_EVERY == 0:
            _notify_gem(root, sid, header, fields)


def _backoff(failures: int, ceiling: float = FIRE_RETRY_MAX_S) -> float:
    """Seconds before a queued entry's next attempt after `failures` consecutive failures: 30 s doubling to 300 s."""
    return min(ceiling, FIRE_RETRY_FIRST_S * 2 ** max(0, min(failures, 16) - 1))


def _held_notice(root: str, sid: str, header: dict, payload: bytes, cause: str, now: float) -> dict:
    """`header` stamped `held_noticed_at` after one held notice to the reader (cause named), sent at most once per
    `HELD_NOTICE_PERIOD_S`; returned unchanged inside the period. Never raises."""
    if now - float(header.get("held_noticed_at") or 0.0) < HELD_NOTICE_PERIOD_S:
        return header
    try:
        _notify(root, _addressed_to_reader(root, {**header, "spool_id": sid}, payload), {
            "status": "held", "cause": cause[:300], "attempts": int(header.get("fire_attempts") or header.get("attempts") or 0),
        })
    except Exception:  # noqa: BLE001 - a notice that cannot land never blocks the hold
        return header
    return {**header, "held_noticed_at": now}


def _predecessor_terminal(root: Path, predecessor: str, since: float, successor: Optional[str] = None) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import halted_run, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    # invariant: a predecessor retired in favour of `successor` is the mint's own replacement chain, never a stop.
    predecessor_marker = halted_run._read(record_dir(root, predecessor))
    if successor and (halted_run._retired_for(predecessor_marker, successor) or _superseded_into(predecessor_marker, successor)):
        return None
    stop = unlanded_ask._fresh_stop(root, predecessor, {})
    if stop is not None:
        return stop if stop not in ("landed", "complete", "unsafe-run-id", unlanded_ask.HELD, unlanded_ask.HOLD_UNREADABLE) else None
    marker = record_dir(root, predecessor) / halted_run.HALTED_FILE
    try:
        with marker.open("rb") as stream:
            if not since or os.fstat(stream.fileno()).st_mtime <= since:
                return None
            doc = json.load(stream)
    except (OSError, ValueError):
        return None
    return "halted" if isinstance(doc, dict) and (doc.get("halted") or doc.get("status") == "halted") else None


def _predecessor_disposition(header: dict, predecessor: str, holds: int) -> dict:
    return {**header, "disposition": PREDECESSOR_NEVER_CLEARED, "predecessor": predecessor, "holds": holds}


def _notify_predecessor_retired(
    root: str, sid: str, header: dict, payload: bytes, *, minted: bool, start_run: Optional[str] = None,
) -> None:
    predecessor = header["predecessor"]
    remedies = [f"workflow.cancel {predecessor} then the recovery gate (owned run)"]
    if start_run:
        remedies.insert(0, "dispatch.minted_run " + json.dumps({"run_id": start_run, "action": "start"}, separators=(",", ":")))
    if not minted:
        remedies.insert(0, f"ask_spool.withdraw {sid} (unminted entry)")
    try:
        _notify(root, _addressed_to_reader(root, {**header, "spool_id": sid}, payload), {
            "status": PREDECESSOR_NEVER_CLEARED, "predecessor": predecessor,
            "holds": header["holds"], "remedies": remedies,
        })
    except (OSError, ValueError):
        pass


def _notify_gem(root: str, sid: str, header: dict, fields: dict) -> None:
    """One notice line to the live G-EM when it is not the entry's own session; never raises."""
    try:
        gem = _gem_session()
        if gem and gem != header.get("session_id") and _gem_serves(root):
            _notify(root, {"spool_id": sid, "session_id": gem}, {**fields, "queued_session": header.get("session_id")})
    except Exception:  # noqa: BLE001 - the submitter's notice already went out
        pass


def _retry_path(root: str, sid: str) -> str:
    return record.entry_path(root, sid, FIRE_RETRY_SUFFIX)


def _owe_fire(root: str, sid: str, at: float) -> None:
    try:
        _write_json_file(Path(_retry_path(root, sid)), {"next_attempt_at": at})
    except OSError:
        pass


def _clear_owed_fire(root: str, sid: str) -> None:
    try:
        os.unlink(_retry_path(root, sid))
    except OSError:
        pass


def waits_for_quiet_window(header: dict) -> bool:
    """True when a quiet window is open and `header` is a retry (`fire_attempts` above 0) or an engine-minted
    recovery (`recovery_event`): automatic work that waits. A first fire never waits; a held retry stays owed,
    keeps its due time and is not counted as an attempt."""
    from coordinator_core import quiet_window

    if not (int(header.get("fire_attempts") or 0) > 0 or "recovery_event" in header):
        return False
    return quiet_window.held("ask-spool retry") is not None


def _owed_waits(root: str, sid: str) -> bool:
    """`waits_for_quiet_window` for the owed (minted) entry `sid`; False when its header cannot be read."""
    try:
        header, _payload = record.read_entry(record.entry_path(root, sid, record.MINTED_SUFFIX))
    except (OSError, ValueError):
        return False
    return waits_for_quiet_window(header)


def _owed_fires(root: str) -> dict:
    """`{spool_id: next_attempt_at}` for queued launches or follow notices still owed."""
    from coordinator_core.warm import idle_watch

    out: dict = {}
    idle_watch.note_path(record.spool_dir(root))
    try:
        with os.scandir(record.spool_dir(root)) as it:
            for entry in it:
                if entry.name.endswith(FIRE_RETRY_SUFFIX):
                    idle_watch.note_path(entry.path)
                    out[entry.name[: -len(FIRE_RETRY_SUFFIX)]] = float(
                        _read_json_file(Path(entry.path)).get("next_attempt_at") or 0.0
                    )
    except OSError:
        pass
    return out


def _held_waiting(root: str, sid: str, now: float) -> bool:
    """True when pending entry `sid` must stay unclaimed: its next attempt is not due, (queued) a blocker
    stands, or it is the record of a submit refused for want of an identity."""
    try:
        header, payload = record.read_entry(record.entry_path(root, sid))
    except (OSError, ValueError):
        return False
    if "identity_unresolved" in header:
        return True  # `engine_ask_submit._spool_unresolved` kept a refused ask, no hook payload: no attempt can mint it
    if not header.get("queued"):
        return float(header.get("next_attempt_at") or 0.0) > now
    if "recovery_event" not in header and header.get("session_id") in _LEGACY_RECOVERY_SOURCES:
        if _legacy_payload(header, payload):
            return False
    if float(header.get("next_attempt_at") or 0.0) > now:
        return True
    from coordinator_core.ask_spool import held

    return held.evaluate(root, {**header, "spool_id": sid}) != held.READY


def _rehold(root: str, sid: str, path: str, header: dict, payload: bytes, release: Any) -> None:
    """Rewrite the claimed entry once with the blockers a mint named, then return it to pending; no attempt, no notice."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    fields = {
        "queued": True,
        "typed_blockers": release.blockers,
        "on_blocker_dead": release.on_blocker_dead or header.get("on_blocker_dead") or stage_wait.ON_BLOCKER_DEAD[0],
        "held_at": time.time(),
    }
    _rewrite(path, {**header, **fields}, payload)
    record.release(root, sid)


def _unmint(root: str, sid: str, header: dict, payload: bytes) -> None:
    """Return a minted queued entry that never fired to pending, minting afresh next drain: drop the run's stamp and the fire state."""
    path = record.entry_path(root, sid, record.MINTED_SUFFIX)
    drop = {
        "run_id", "minted_at", "minted_here", "fired", "fire_failed", "fire_attempts", "next_attempt_at",
        "script_path", "sha256", "fire_args", "coalesced_into", "fire_indeterminate", "fire_refused_id", "start_noticed_at",
    }
    _rewrite(path, {k: v for k, v in header.items() if k not in drop}, payload)
    old = header.get("run_id")
    if isinstance(old, str) and _SAFE_NAME.match(old):
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

        stamp = Path(root) / RUN_DIR_ROOT / old / _SUBMISSION
        data = _read_json_file(stamp)
        if any([data.pop(key, None) is not None for key in ("spool_id", "tool_use_id")]):
            _write_json_file(stamp, data)
            _forget_submission(stamp)
    _clear_owed_fire(root, sid)
    os.rename(path, record.entry_path(root, sid))


def _drain_remote_failover(root: Optional[Path] = None) -> None:
    """Run the queued remote-engine failover retries (bounded batch) and, given `root`, the remote_run blocker status checks; never raises, not counted."""
    try:
        from coordinator_core.remote_engine import background

        background.drain_pending(root=root)
    except Exception:  # noqa: BLE001 - the ask entries are already settled
        pass


def _notify_continuation_held(root: str, rec: dict, result: dict) -> None:
    """Tell the parent run's session and the live G-EM that a continuation is held on `fire_failed`; its rows stay open."""
    header = {"spool_id": "continuation:" + str(rec.get("parent_stamp")), "session_id": rec.get("session_id")}
    fields = {"status": "held", "cause": str(result.get("fire_failed") or ""), "retry_at": result.get("retry_at")}
    _notify(root, header, fields)
    _notify_gem(root, header["spool_id"], header, fields)


def _fire_continuation(
    root: str, sid: str, path: str, header: dict, payload: bytes, rec: dict, counts: dict, attempted: set, now: float
) -> None:
    """Fire the bug-blitz continuation an entry carries, then retire the entry; its parent stamp joins `attempted`.

    A held continuation keeps its entry pending until the result's `retry_at`; the sweep notices it once per
    `HELD_NOTICE_PERIOD_S` with its cause, and the carried rows stay open."""
    from coordinator_core.bug_blitz import continuation_fire

    attempted.add(rec.get("parent_stamp"))
    result = continuation_fire.mint_and_fire(root, rec, now=now)
    if result["status"] == "held":
        _rewrite(path, {**header, "next_attempt_at": float(result.get("retry_at") or 0.0), "fire_failed": result.get("fire_failed")}, payload)
        record.release(root, sid)
        counts["failed"] += 1
        return
    record.mark_minted(root, sid)
    counts["minted" if result["status"] == "fired" else "skipped"] += 1


def _sweep_continuations(repo_root: str, now: float, counts: dict, attempted: set) -> None:
    """Fire the continuation of every ended parent run this drain did not just attempt; `continued` joins `counts`
    when non-zero. Never raises."""
    try:
        from coordinator_core.bug_blitz import continuation_fire

        swept = continuation_fire.sweep(
            repo_root,
            now=now,
            skip=attempted,
            on_held=lambda rec, result: _notify_continuation_held(repo_root, rec, result),
        )
    except Exception:  # noqa: BLE001 - the next drain sweeps again
        return
    if swept["fired"]:
        counts["continued"] = swept["fired"]


#: Pending listings one drain takes: the first, then a re-list for entries spooled while it ran.
_MAX_PASSES = 3


def _foreign_header(root: str, header: dict) -> bool:
    """True when the header records a repo_root that is not the same checkout as `root`; a header without one (legacy) is never foreign."""
    recorded = header.get("repo_root")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        return os.path.normcase(os.path.realpath(recorded)) != os.path.normcase(os.path.realpath(root))
    except (OSError, ValueError):
        return False


def _foreign_entry(root: str, sid: str) -> bool:
    """True when pending entry `sid` was spooled under another repo; read unclaimed, an unreadable entry is not foreign."""
    try:
        header, _ = record.read_entry(record.entry_path(root, sid))
    except (OSError, ValueError, TypeError):
        return False
    return _foreign_header(root, header)


def _pending_passes(repo_root: str, seen: set) -> Iterator[str]:
    """Pending ids not yet in `seen`, re-listed after each batch is consumed, until a listing finds none
    new or `_MAX_PASSES` listings are taken. An entry that failed and went back to pending is not re-yielded."""
    for _ in range(_MAX_PASSES):
        fresh = [sid for sid in record.list_pending(repo_root) if sid not in seen]
        if not fresh:
            return
        seen.update(fresh)
        yield from fresh


def _joins_a_live_run(root: Path, header: dict, parsed: dict, by_key: dict) -> bool:
    """True when `run` would coalesce the entry into a run that already exists: its key is held by this drain, a live
    token names its sizing or run (any spelling; the run may predate the drain), or a bare ask matches a session run."""
    key = record.coalesce_key(parsed)
    if key:
        return key in by_key or _live_token_run(root, key, set()) is not None
    session = header.get("session_id") or ""
    spooled_at = float(header.get("spooled_at") or 0)
    return _same_ask_run(root, session, _raw_ask_text(parsed), spooled_at, set()) is not None


def _late_duplicates(repo_root: str, seen: set, by_key: dict) -> Iterator[str]:
    """The drain's last act: run the remote failover tail, then list pending ids not in `seen` that join a live run
    (`_joins_a_live_run`), re-listing after each batch (at most `_MAX_PASSES` listings).
    The tail runs first so no work sits between the final listing and the drain's exit.
    Entries are read unclaimed; a concurrent claimer winning the race is handled by `record.claim` returning None in `run`."""
    root = Path(repo_root)
    _drain_remote_failover(root)
    for _ in range(_MAX_PASSES):
        found = False
        for sid in record.list_pending(repo_root):
            if sid in seen:
                continue
            try:
                header, payload = record.read_entry(record.entry_path(repo_root, sid))
                parsed = json.loads(payload)
                joins = isinstance(parsed, dict) and _joins_a_live_run(root, header, parsed, by_key)
            except (OSError, ValueError, TypeError):
                continue
            if joins:
                seen.add(sid)
                found = True
                yield sid
        if not found:
            return


def _dir_listing(base: Path) -> Optional[list]:
    """(name, mtime) of each subdirectory of `base`, None when unreadable.

    Contract: inside `wrd.one_listing_per_sweep()` the listing is read once and shared with `wrd._recent_dir_names`."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    entries = wrd.listing(base)
    return None if entries is None else [(e.name, e.mtime) for e in entries if e.is_dir]


def _chained_child_active(root: Path, run_id: str, now: float, bound: float) -> bool:
    """True when a live run chained from `run_id` (`run.json` `chain_parent` or `resumed_from`) shows activity within `bound`.

    A launcher parent stays at `minted` by design while its chained child runs, so only a silent chain is stalled.
    One listing of the record root plus reads for dirs touched within `bound`; stat and read calls only."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    listing = _dir_listing(root / RECORD_DIR_ROOT)
    if listing is None:
        return False
    recent = [name for name, mtime in listing if name != run_id and now - mtime <= bound]
    for name in recent:
        link = wrd._run_json(root, name)
        if run_id not in (link.get("chain_parent"), link.get("resumed_from")):
            continue
        if wrd._halted(root, name) or wrd._landed(root, name):
            continue
        seen = wrd._own_activity_epoch(root, name)
        if seen is not None and now - seen <= bound:
            return True
    return False


def _fire_cause(exc: BaseException) -> str:
    """Typed cause for a fire that raised before any child ran. Named, never a bare class string."""
    name = type(exc).__name__
    return {
        "ConcurrencyCapExceededError": "fire_cap_exceeded",
        "ChildSpawnFailedError": "fire_spawn_failed",
        "ScriptNotFoundError": "fire_script_absent",
        "FiredDriftError": "fire_script_drifted",
        "PluginDirResolutionError": "fire_plugin_unresolved",
        "SpawnIndeterminate": "fire_indeterminate",
        "RoutingUnresolved": "routing-unresolved",
    }.get(name, "fire_preflight_failed") + f": {name}: {str(exc)[:200]}"


def _default_fire(
    root: Path, run_id: str, *, script: Optional[Path] = None, expected: Optional[str] = None,
    spool_header: Optional[dict] = None, handoff: Optional[dict] = None,
) -> dict:
    """Fire the minted run's workflow script through the engine's own fire registry; returns the fire record."""
    import hashlib

    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.workflow_fire import fire

    script = script or root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    recovered = {}
    if handoff:
        from coordinator_core.ops.dispatch_emit import minted_run

        launch = minted_run.start_args(root, run_id, wait=False, mint=True)
        args = launch.get("fire_args") or {}
        if not launch.get("ok") or not args.get("runToken"):
            raise RuntimeError(f"No start input for the original handoff of {run_id}")
        expected = handoff["script_sha256"]
        recovered = {"args": args, "notify_to": handoff["owner"]}
    issued = spool_header is not None and (
        spool_header.get("queued") or "recovery_event" in spool_header
    )
    verified = (ledger.recover_verified_route(root, run_id, None) if issued
                else ledger.verified_route(ledger.read_run(ledger.run_dir(root, run_id)) or {}))
    if verified is not None:
        backend = ledger.route_backend(verified)
        if backend == "claude" and spool_header and "recovery_event" not in spool_header:
            route, notify_to = _spool_route(spool_header)
            if route.kind == native_route.NATIVE:
                return _native_handoff(root, spool_header, run_id, notify_to)
        from coordinator_core.ops.workflow_fire import authority, op

        principal = authority.Principal(verified["session_id"], "em", {})
        result = op._fire_authorized({
            "script_path": str(script),
            "expected": expected or hashlib.sha256(script.read_bytes()).hexdigest(),
            "run_id": run_id,
            "notify_to": verified["session_id"],
            "backend": backend,
            "executor": "headless",
            "args": recovered.get("args") or (spool_header or {}).get("fire_args"),
            **_land_authority(root, spool_header or {}, run_id),
        }, root, principal)
        if result.get("refused") == ledger.RoutingUnresolved.code:
            raise ledger.RoutingUnresolved(result["reason"])
        return result
    route = None
    if spool_header is not None and "recovery_event" not in spool_header:
        route, notify_to = _spool_route(spool_header)
        if route.kind == native_route.NATIVE:
            return _native_handoff(root, spool_header, run_id, notify_to)
    handle = fire.fire_workflow(
        str(script), cwd=str(root), run_id=run_id, expected=expected or hashlib.sha256(script.read_bytes()).hexdigest(),
        **recovered,
    )
    return _annotate_route(handle, route) if route is not None else handle


def _held_headless(header: dict) -> bool:
    spec = header.get("fire")
    return (
        bool(header.get("queued")) and "recovery_event" not in header and isinstance(spec, dict)
        and spec.get("start") is not False and (spec.get("executor") or "headless") == "headless"
    )


def _held_reservation(root: Path, header: dict, payload: bytes) -> Optional[dict]:
    """Read only the reservation named by the mint's ownership stamps."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    run_id = header.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id) or not _verified_mint(root, header, run_id, payload):
        return None
    script_path, digest = header.get("script_path"), header.get("sha256")
    if not script_path or not digest:
        return None
    script = _minted_script(root, header, run_id).resolve()
    stage_id = (read_run_stage(root, run_id) or {}).get("fire_id")
    try:
        receipt = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        receipt = {}
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict):
        return None
    ownership = receipt.get("fire")
    receipt_id = ownership.get("fire_id") if isinstance(ownership, dict) else None
    if ownership is not None and (not receipt_id or receipt.get("sha256") != digest):
        return None
    if stage_id is not None and receipt_id is not None and stage_id != receipt_id:
        return None
    fire_id = stage_id if stage_id is not None else receipt_id
    if not isinstance(fire_id, str) or not safe_id(fire_id) or fire_id == header.get("fire_refused_id"):
        return None
    try:
        found = fire._read_record(fire._record_path(fire._registry_dir(str(root)), fire_id))
    except (OSError, RuntimeError):
        return None
    if isinstance(found, dict) and (
        found.get("fire_id"), found.get("run_id"), found.get("script_path"), found.get("sha256")
    ) == (fire_id, run_id, str(script), digest):
        return found
    return None


def _deliver_held_follow(root: str, sid: str, path: str, header: dict, payload: bytes) -> None:
    _revoke_grant(header)
    if header["follow_notice"] == "pending":
        notice.append_follow_notice(root, header.get("session_id"), sid, header["run_id"], header["fired"])
        _rewrite(path, {**header, "follow_notice": "delivered"}, payload)
    _clear_owed_fire(root, sid)


def _held_fire_failure(root: str, sid: str, path: str, header: dict, payload: bytes, now: float, cause: str) -> None:
    attempts = int(header.get("fire_attempts") or 1)
    at = now + _backoff(attempts)
    header = {**header, "next_attempt_at": at, "fire_failed": cause}
    _rewrite(path, header, payload)
    _owe_fire(root, sid, at)
    blocked = header.get("fire_indeterminate")
    if blocked or attempts == 1 or attempts % _FAILURE_NOTICE_EVERY == 0:
        fields = {"status": "fire_indeterminate" if blocked else "fire_failed",
                  "run_id": header["run_id"], "attempts": attempts, "error": cause}
        _notify(root, header, fields)
        _notify_gem(root, sid, header, fields)
        if blocked:
            _rewrite(path, {**header, "fire_indeterminate_notified": True}, payload)


def _held_deadline_refusal(root: Path, header: dict, payload: bytes) -> Optional[str]:
    spec = header.get("fire")
    if not isinstance(spec, dict) or "issued_deadline" not in spec:
        return None
    from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused, IssuedDeadline

    if not _verified_mint(root, header, header["run_id"], payload):
        return "issued-deadline-invalid-grant"
    try:
        IssuedDeadline(**spec["issued_deadline"]).remaining_ns()
    except DeadlineRefused as exc:
        return exc.code
    except TypeError:
        return "issued-deadline-invalid"
    return None


def _retire_held_deadline(root: Path, sid: str, path: str, header: dict, payload: bytes, refusal: str):
    retired = {**header, "recovery_retired": refusal}
    retired.pop("fire_indeterminate", None)
    retired.pop("next_attempt_at", None)
    _rewrite(path, retired, payload)
    _clear_owed_fire(str(root), sid)
    _revoke_grant(header)
    if isinstance(header.get("run_id"), str):
        try:
            _halt_minted_without_dispatch(root, header["run_id"], header.get("session_id"), 0.0, cause=refusal, halted=refusal)
        except Exception:
            pass
    _notify(str(root), header, {"status": "withdrawn", "run_id": header.get("run_id"), "reason": refusal})


def _route_stamps(handle: Any) -> dict:
    return {k: handle[k] for k in ("native_handoff", "no_native_path") if isinstance(handle, dict) and handle.get(k)}


def _settle_held_fire(
    root: Path, sid: str, path: str, header: dict, payload: bytes, now: float, stamps: Optional[dict] = None
) -> bool:
    found = _held_reservation(root, header, payload)
    if found is None:
        return False
    if found.get("execution_started") is True:
        bound = {
            **header, **(stamps or {}), "fired": found["fire_id"], "execution_started": True,
            "follow_notice": "pending",
        }
        for key in (
            "fire_failed", "next_attempt_at", "fire_indeterminate", "fire_refused_id", "fire_indeterminate_notified",
        ):
            bound.pop(key, None)
        _rewrite(path, bound, payload)
        _deliver_held_follow(str(root), sid, path, bound, payload)
        return True
    elif found.get("state") == "exited" and found.get("execution_started") is False:
        deadline_refusal = _held_deadline_refusal(root, header, payload)
        if deadline_refusal:
            _retire_held_deadline(root, sid, path, header, payload, deadline_refusal)
            return True
        refused = {**header, "fire_refused_id": found["fire_id"]}
        refused.pop("fire_indeterminate", None)
        refused.pop("fire_indeterminate_notified", None)
        cause = found.get("error") or found.get("startup_log_tail") or "execution did not start"
        _held_fire_failure(str(root), sid, path, refused, payload, now, f"fire_preflight_failed: {cause}"[:300])
        return True
    return False


def _reconcile_held_fires(root: Path, owed: dict, now: float) -> dict:
    """Settle owed launches and notices before any sweep, without starting a workflow."""
    from coordinator_core.locked_write import held_lock

    handled: dict = {}
    for sid in owed:
        path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
        try:
            header, _ = record.read_entry(path)
            if not _held_headless(header) or not (header.get("fire_indeterminate") or header.get("follow_notice")):
                continue
            handled[sid] = header.get("run_id")
            with held_lock(Path(path), timeout=0):
                header, payload = record.read_entry(path)
                if owed[sid] <= now:
                    _owe_fire(str(root), sid, now + FIRE_RETRY_FIRST_S)
                if header.get("follow_notice"):
                    _deliver_held_follow(str(root), sid, path, header, payload)
                elif header.get("fire_indeterminate") and not _settle_held_fire(root, sid, path, header, payload, now):
                    if owed[sid] <= now and not header.get("fire_indeterminate_notified"):
                        cause = header.get("fire_failed") or (
                            "fire_indeterminate: no matching reservation confirms whether execution started"
                        )
                        _held_fire_failure(str(root), sid, path, header, payload, now, cause)
        except Exception:  # noqa: BLE001 - the owed entry remains available to the next drain
            continue
    return handled


#: Terminal `recovery_retired` of a drain-minted resume whose launcher never became startable.
RESUME_LAUNCHER_UNSTARTED = "resume_launcher_unstarted"


def _consumed_resume_unstarted(root: Path, run_id: str) -> bool:
    """True when `run_id`'s halted marker was consumed (`resumed`) by a mint and no run-stage or live fire shows it started.

    `run_disposition` reads any `halted.json` as `halted`, so a consumed marker hides the minted resume launcher from
    `_mint_ready`. Never raises; an unreadable record reads False."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

        marker = halted_run.read_strict(record_dir(root, run_id))
        if not marker or marker.get("status") != halted_run.STATUS_RESUMED:
            return False
        if (read_run_stage(root, run_id) or {}).get("stage") not in (None, "minted"):
            return False
        return not halted_run.fire_live(root, run_id)
    except Exception:  # noqa: BLE001 - unknown is not a verdict that fires a run
        return False


def _retire_unstarted_resume(root: Path, sid: str, header: dict, payload: bytes, run_id: str) -> None:
    """Retire a consumed-marker resume whose launcher never became startable, with one owner remedy; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

        path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
        _rewrite(path, {**header, "recovery_retired": RESUME_LAUNCHER_UNSTARTED}, payload)
        _clear_owed_fire(str(root), sid)
        launcher = f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs"
        fields = {
            "status": RESUME_LAUNCHER_UNSTARTED, "run_id": run_id,
            "remedies": [f"dispatch.resume_paused {run_id} (launcher {launcher})"],
        }
        _notify(str(root), _addressed_to_reader(str(root), {**header, "spool_id": sid}, payload), fields)
        _notify_gem(str(root), sid, header, fields)
    except Exception:  # noqa: BLE001 - one unreadable entry never blocks the rest
        return


def _mint_ready(root: Path, sid: str, header: dict, payload: bytes, now: float) -> bool:
    run_id = header["run_id"]
    queued = header.get("queued")
    disposition = notice.run_disposition(str(root), run_id, sid)
    resume_unstarted = disposition == "halted" and _consumed_resume_unstarted(root, run_id)
    if resume_unstarted:
        disposition = "minted"
    script = _minted_script(root, header, run_id)
    has_script = script.is_file()
    if (
        resume_unstarted and not has_script and not queued
        and now - float(header.get("minted_at") or now) > _token_ttl()
    ):
        _retire_unstarted_resume(root, sid, header, payload, run_id)
        return False
    advanced = bool(queued) and disposition not in (None, "minted", "halted", "withdrawn")
    entry = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    if advanced and _retire_started(root, sid, entry, header, payload):
        _clear_owed_fire(str(root), sid)
        return False
    if queued and (
        disposition == "halted" or not has_script
        or now - float(header.get("minted_at") or now) > _token_ttl()
    ):
        _unmint(str(root), sid, header, payload)
        return False
    if not has_script:
        return False
    if disposition not in (None, "minted"):
        if advanced:
            _hold_unproven_start(root, sid, entry, header, payload, script, now)
        elif queued:
            _clear_owed_fire(str(root), sid)
        return False
    return True


#: Seconds past `minted_at` a whole-second `run-stage.json` stamp must lie to count as a driver's: the mint's own stage write lands at about `minted_at`.
STAGE_PROOF_SLACK_S = 2.0


def _fire_started_since(root: Path, run_id: str, since: float) -> bool:
    """True when a fire record for `run_id` was reserved at or after `since` and did not exit before execution.

    The fire id is the proof, so a record with no `fire_id` or no numeric `reserved_at` is not; an unreadable registry reads False."""
    from coordinator_core.ops.dispatch_emit import halted_run

    records = halted_run._fire_records(root)
    if not isinstance(records, list):
        return False
    for rec in records:
        if not halted_run.fire_record_matches_run(rec, run_id):
            continue
        reserved, fire_id = rec.get("reserved_at"), rec.get("fire_id")
        if isinstance(reserved, bool) or not isinstance(reserved, (int, float)) or reserved < since:
            continue
        if isinstance(fire_id, str) and fire_id.strip() and not (rec.get("state") == "exited" and rec.get("execution_started") is False):
            return True
    return False


def _token_consumed_since(root: Path, run_id: str, since: float) -> bool:
    """True when the run's launcher token was consumed (a spent or retired receipt) after `since`; a receipt that cannot be dated is not proof."""
    from coordinator_core.ops.dispatch_emit import run_token

    for kind in ({"spent": True}, {"retired": True}):
        path = run_token._record_path(root, run_id, **kind)
        try:
            if path is not None and path.stat().st_mtime > since:
                return True
        except OSError:
            continue
    return False


def _started_after_mint(root: Path, run_id: object, header: dict) -> bool:
    """Did a driver start `run_id` after this entry was minted: a fire id, a consumed launcher token, a live driver or a stage change dated later than `minted_at`.

    A stage left from before the mint, or stamped by the mint itself, is not proof; neither is a proof that cannot be read or dated. Never raises."""
    minted = header.get("minted_at")
    if not isinstance(run_id, str) or isinstance(minted, bool) or not isinstance(minted, (int, float)):
        return False
    try:
        from coordinator_core.ops.dispatch_emit import halted_run

        return (
            _fire_started_since(root, run_id, float(minted))
            or _token_consumed_since(root, run_id, float(minted))
            or halted_run._stage_stamped_since(root, run_id, float(minted) + STAGE_PROOF_SLACK_S)
        )
    except Exception:  # noqa: BLE001 - unknown is not proof
        return False


def _retire_started(root: Path, sid: str, path: str, header: dict, payload: bytes) -> bool:
    """Stamp `recovery_retired` on a queued entry whose run a driver started after the entry's mint; True when stamped. Never raises."""
    try:
        run_id = header.get("run_id")
        stage = notice.run_disposition(str(root), run_id, sid) if isinstance(run_id, str) else None
        if not header.get("queued") or stage in (None, "minted", "halted", "withdrawn") or header.get("recovery_retired"):
            return False
        if not _started_after_mint(root, run_id, header):
            return False
        _rewrite(path, {**header, "recovery_retired": f"run {run_id} already at stage {stage}"}, payload)
        return True
    except Exception:  # noqa: BLE001 - a stamp failure leaves the entry as it was
        return False


def _hold_unproven_start(root: Path, sid: str, path: str, header: dict, payload: bytes, script: Path, now: float) -> None:
    """Keep a queued entry whose run shows a stage but no proof of a start after its mint, and tell its owner the `Workflow` call once.

    The entry stays owed on the retry backoff so a later drain retires it when a driver starts. Never raises."""
    try:
        run_id = header["run_id"]
        due = now + FIRE_RETRY_MAX_S
        _owe_fire(str(root), sid, due)
        if header.get("start_noticed_at"):
            return
        _rewrite(path, {**header, "start_noticed_at": now, "next_attempt_at": due}, payload)
        fields = {"status": "unstarted", "run_id": run_id, "start_unproven": True, "script_path": script.as_posix()}
        if not _notify(str(root), _addressed_to_reader(str(root), {**header, "spool_id": sid}, payload), fields):
            _notify_gem(str(root), sid, header, fields)
    except Exception:  # noqa: BLE001 - one unreadable entry never blocks the rest
        return


def _start_held_fire(root: Path, sid: str, path: str, do_fire: Callable[[Path, str], dict], now: float) -> None:
    from coordinator_core.ops.dispatch_emit.requirements_ledger import RoutingUnresolved
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.workflow_fire.fire import ConcurrencyCapExceededError

    with held_lock(Path(path), timeout=0):
        header, payload = record.read_entry(path)
        if (header.get("fired") or header.get("fire_indeterminate") or header.get("recovery_routing_hold")
                or float(header.get("next_attempt_at") or 0) > now):
            return
        deadline_refusal = _held_deadline_refusal(root, header, payload)
        if deadline_refusal:
            _retire_held_deadline(root, sid, path, header, payload, deadline_refusal)
            return
        if not _mint_ready(root, sid, header, payload, now):
            return
        header["fire_attempts"] = int(header.get("fire_attempts") or 0) + 1
        claimed = False

        def claim() -> None:
            nonlocal claimed
            _write_json_file(Path(_retry_path(str(root), sid)), {"next_attempt_at": now + FIRE_RETRY_FIRST_S})
            _rewrite(path, {**header, "fire_indeterminate": True}, payload)
            header["fire_indeterminate"] = claimed = True

        try:
            handle = _fire_entry(root, header, header["run_id"], do_fire, payload, before_launch=claim)
        except RoutingUnresolved as exc:
            _hold_unresolved_route(str(root), sid, path, header, payload, header["run_id"], exc)
            return
        except Exception as exc:  # noqa: BLE001 - after the claim, only the reservation can settle startup
            if not claimed or isinstance(exc, ConcurrencyCapExceededError):
                header.pop("fire_indeterminate", None)
                _held_fire_failure(str(root), sid, path, header, payload, now, _fire_cause(exc))
                return
            if not _settle_held_fire(root, sid, path, header, payload, now):
                _held_fire_failure(
                    str(root), sid, path, header, payload, now,
                    f"fire_indeterminate: {type(exc).__name__}: {str(exc)[:200]}",
                )
        else:
            stamps = _route_stamps(handle)
            if "native_handoff" in stamps:
                handed = {
                    **header, **stamps, "fired": handle["fire_id"], "execution_started": False,
                    "follow_notice": "pending",
                }
                for key in ("fire_failed", "next_attempt_at", "fire_indeterminate"):
                    handed.pop(key, None)
                _rewrite(path, handed, payload)
                _deliver_held_follow(str(root), sid, path, handed, payload)
                return
            _settle_held_fire(root, sid, path, header, payload, now, stamps)


def _settle_continued_chain(root: Path, sid: str, path: str, header: dict, payload: bytes, owed: dict) -> bool:
    """Settle a re-attempted fire terminal when its run already has a chained child, so a duplicate retry starts no second chain.

    Only an entry already owed a retry or attempted before is checked; True when settled (`recovery_retired`, owed fire cleared)."""
    if not (sid in owed or header.get("fire_attempts")):
        return False
    try:
        from coordinator_core.ops.dispatch_emit.minted_run import chained_child

        child = chained_child(root, header["run_id"])
        if not child:
            return False
        _rewrite(path, {**header, "recovery_retired": f"chain continued through {child}"}, payload)
    except Exception:  # noqa: BLE001 - unknown: the normal retry path decides
        return False
    _clear_owed_fire(str(root), sid)
    return True


def _retire_cross_host(root: Path, sid: str, path: str, header: dict, payload: bytes) -> bool:
    """Retire an entry whose fire would run on a host other than the one that emitted its root; True when retired.

    The fire's host is the one its recorded `fire` spec routes to; an entry with no spec, or a root with no recorded
    emitting host, is never retired; nor is a `headless` executor, which the drain launches itself on any host. The refusal is terminal for this host: no attempt is made, none is retried."""
    spec = header.get("fire")
    if not isinstance(spec, dict) or spec.get("executor") == "headless":
        return False
    try:
        from coordinator_core.ops.dispatch_emit.minted_run import cross_host_refusal

        script = _minted_script(root, header, header["run_id"])
        refusal = cross_host_refusal(
            root, header["run_id"], script.relative_to(root).as_posix(), _spec_route(spec)[0].host
        )
    except Exception:  # noqa: BLE001 - unknown: the normal fire path decides
        return False
    if not refusal:
        return False
    _rewrite(path, {**header, "recovery_retired": refusal, "fire_failed": refusal}, payload)
    _clear_owed_fire(str(root), sid)
    try:
        _notify(str(root), header, {"status": "fire_failed", "run_id": header["run_id"], "attempts": 0, "error": refusal})
    except (OSError, ValueError):
        pass
    return True


def _research_closed_ask(root: Path, run_id: str) -> Optional[str]:
    """The `research_closed: <run>` / `marker: <status>` reason when the ask `run_id` is ended by its research run, else None."""
    from coordinator_core.ops.dispatch_emit.research_parent_close import ask_closed_by_research

    return ask_closed_by_research(root, run_id)


def _owe_unlaunched(
    root: Path, sid: str, path: str, header: dict, payload: bytes, run_id: str, spec: Optional[dict], now: float,
) -> bool:
    """Re-owe the launch of a run this drain fired that no fire hosts past the launch grace; True when it did.

    A `fired` stamp is a launch claim, not proof: when `warp_live.run_has_no_runner` still holds past
    `MINTED_RUNNER_GRACE_SECONDS`, the stamp is dropped, `relaunch_owed` is set and the entry rejoins the owed-fire
    set, so the next pass fires it again (the registry dedupes by digest). Once per entry: a second unlaunched
    fire is left to `_sweep_minted_without_dispatch`, which names it. A `start: false` spec owes nothing. Never raises."""
    if not header.get("fired") or header.get("relaunch_owed") or header.get("recovery_retired"):
        return False
    if spec is not None and spec.get("start") is False:
        return False
    try:
        from coordinator_core import warp_live

        if not warp_live.run_has_no_runner(root, run_id):
            return False
        pending = {k: v for k, v in header.items() if k not in ("fired", "fire_failed", "fire_indeterminate")}
        _owe_fire(str(root), sid, now)
        _rewrite(path, {**pending, "relaunch_owed": True, "next_attempt_at": now}, payload)
    except Exception:  # noqa: BLE001 - one unreadable entry never blocks the rest
        return False
    return True


def _retire_landed(root: Path, sid: str, path: str, header: dict, payload: bytes, run_id: str) -> bool:
    """Retire an owed entry whose run's work already landed instead of firing or resuming it; True when it did.

    Landing is read for the entry's run and, for a recovery, the run it resumes. Launch evidence (`fire_indeterminate`,
    a recovery launch claim or receipt) or a live own run keeps the entry. Stamps `recovery_retired: landed: <evidence>`,
    clears the owed fire and sends one notice. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if header.get("fire_indeterminate") or header.get("recovery_launch_claim") or (record_dir(root, run_id) / "recovery-launch.jsonl").exists():
            return False
        runs = [run_id]
        if "recovery_event" in header:
            predecessor = _recovery_predecessor(json.loads(payload))
            if isinstance(predecessor, str) and _SAFE_NAME.match(predecessor):
                runs.append(predecessor)
        evidence = next((found for found in map(lambda run: _landed_evidence(root, run), dict.fromkeys(runs)) if found), None)
        if not evidence or _own_run_live(root, run_id, notice.run_disposition(str(root), run_id, sid)):
            return False
        for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
            header.pop(field, None)
        _rewrite(path, {**header, "recovery_retired": f"landed: {evidence}"}, payload)
        _clear_owed_fire(str(root), sid)
        fields = {"status": notice.LANDED_NOT_REFIRED, "run_id": run_id, "evidence": evidence}
        if not _notify(str(root), _addressed_to_reader(str(root), {**header, "spool_id": sid}, payload), fields):
            _notify_gem(str(root), sid, header, fields)
        return True
    except Exception:  # noqa: BLE001 - one unreadable entry never blocks the rest
        return False


def _fire_minted(
    repo_root: str, fire: Optional[Callable[[Path, str], dict]], now: float,
    owed: Optional[dict] = None, handled: Optional[dict] = None, only: Optional[str] = None,
) -> None:
    """Fire each run this drain minted that no launcher holds: at most once per run, bounded retries on a typed failure.

    Candidates are `.minted` entries stamped `minted_here` with no `fired`, whose
    run is still at stage `minted` and whose script exists. `fired` is the fire id (an `already_fired` handle counts: the
    registry dedupes by digest); a failure stamps `fire_failed` (typed cause) and `fire_attempts`, which the sweep quotes in
    the halt. A fire record that exited with `execution_started` false is a failure, not a fire. Never raises.

    Every entry stays owed without an attempt cap, except a minted recovery whose obstruction cannot clear: a same-handle
    recovery whose halt stays unverifiable retires at `PREDECESSOR_HOLD_CAP` attempts as `RECOVERY_HALT_UNVERIFIED_CAPPED`;
    `_unclearable_cause` retires the others once, with launch evidence or a live own run always keeping the entry.
    A queued headless launch with uncertain startup is reconciled against its reservation. A proven unstarted reservation can retry after backoff. A confirmed launch keeps its
    follow notice owed until delivery. A `fire` spec uses the submission's recorded principal."""
    from coordinator_core.ops.dispatch_emit.requirements_ledger import RoutingUnresolved

    root = Path(repo_root)
    if owed is None:
        owed = _owed_fires(repo_root)
    if handled is None:
        handled = _reconcile_held_fires(root, owed, now)
    try:
        with os.scandir(record.spool_dir(repo_root)) as it:
            recent = [
                (e.stat().st_mtime, e.name[: -len(record.MINTED_SUFFIX)]) for e in it
                if e.name.endswith(record.MINTED_SUFFIX) and now - e.stat().st_mtime <= MINTED_DISPATCH_DEADLINE_SECONDS
            ]
    except OSError:
        return
    names = [sid for _mtime, sid in sorted(recent, reverse=True)]  # newest first: memory may not cover them all
    names += [sid for sid in owed if sid not in names]
    if only is not None:
        names = [only]
    do_fire = fire or _default_fire
    for sid in names:
        if record.native_owner():
            return
        if sid in handled:
            continue
        read_header: Optional[dict] = None
        try:
            path = record.entry_path(repo_root, sid, record.MINTED_SUFFIX)
            try:
                header, payload = record.read_entry(path)
            except FileNotFoundError:
                _clear_owed_fire(repo_root, sid)
                raise
            read_header = header
            run_id = header.get("run_id")
            queued = bool(header.get("queued"))
            spec = header.get("fire") if isinstance(header.get("fire"), dict) else None
            if not (header.get("minted_here") and isinstance(run_id, str) and _SAFE_NAME.match(run_id)):
                continue
            if _held_headless(header) and (header.get("fire_indeterminate") or header.get("follow_notice")):
                continue
            stage_waiter = "recovery_event" not in header and _engine_resume(header, json.loads(payload or b"{}"))
            if ("recovery_event" in header or stage_waiter) and (
                auto_resume_gate.held(root) or _run_on_hold(root, run_id, payload, header)
            ):
                continue  # invariant: still owed; the first drain after the hold is lifted starts it
            if header.get("recovery_routing_hold"):
                _settle_owner_resumed_hold(root, sid, path)
                _clear_owed_fire(repo_root, sid)
                continue
            if _owe_unlaunched(root, sid, path, header, payload, run_id, spec, now):
                continue
            if header.get("fired") or header.get("recovery_retired") or (spec is not None and spec.get("start") is False):
                _clear_owed_fire(repo_root, sid)
                continue
            if float(header.get("next_attempt_at") or 0.0) > now:
                continue
            if waits_for_quiet_window(header):
                continue
            if _settle_continued_chain(root, sid, path, header, payload, owed):
                continue
            if _retire_cross_host(root, sid, path, header, payload):
                continue
            if _retire_landed(root, sid, path, header, payload, run_id):
                continue
            if "recovery_event" in header:
                _fire_recovery(root, sid, path, do_fire, now)
                continue
            if header.get("session_id") in _LEGACY_RECOVERY_SOURCES and _legacy_payload(header, payload):
                _rewrite(path, {**header, "recovery_retired": "legacy entry requires fresh recovery evidence"}, payload)
                _clear_owed_fire(repo_root, sid)
                continue
            if _held_headless(header):
                _start_held_fire(root, sid, path, do_fire, now)
                continue
            if run_id.startswith("ask-") and (closed := _research_closed_ask(root, run_id)):
                _rewrite(path, {**header, "recovery_retired": closed}, payload)
                _clear_owed_fire(repo_root, sid)
                continue
            bar = auto_resume_gate.barred(root, run_id) if stage_waiter and not header.get("fire_indeterminate") else None
            if bar:
                _rewrite(path, {**header, "recovery_retired": bar}, payload)
                _clear_owed_fire(repo_root, sid)
                _notify(repo_root, header, {
                    "status": "fire_failed", "run_id": run_id,
                    "error": f"{auto_resume_gate.OWNER_TEXT[bar]}. Instead: resume it yourself, or close it",
                })
                continue
            resume = notice.resume_launcher(repo_root, run_id)
            if resume is None and not _mint_ready(root, sid, header, payload, now):
                continue
            short = auto_resume_gate.admit(run_id) if stage_waiter and not header.get("fire_indeterminate") else None
            if short:
                due = now + auto_resume_gate.MEMORY_RETRY_S
                _rewrite(path, {**header, "next_attempt_at": due, "recovery_wait": {"owner": "box", "cause": short}}, payload)
                _owe_fire(repo_root, sid, due)
                continue
            attempts = int(header.get("fire_attempts") or 0) + 1
            try:
                handle = _reconciled_fire(root, header) if header.get("fire_indeterminate") else None
                if handle is None and resume is not None:
                    handle = _fire_resume_child(root, header, run_id, do_fire, payload, resume)
                elif handle is None:
                    handle = _fire_entry(root, header, run_id, do_fire, payload)
                elif resume is not None and isinstance(handle.get("fire_id"), str) and handle["fire_id"].strip():
                    from coordinator_core.ops.dispatch_emit import halt_resume_record

                    halt_resume_record.promote_pending_refire(resume[0], handle["fire_id"])
                if isinstance(handle, dict) and handle.get("state") == "exited" and handle.get("execution_started") is False:
                    raise RuntimeError(f"fire {handle.get('fire_id')} exited before execution: {handle.get('startup_log_tail') or ''}"[:300])
                fire_id = handle.get("fire_id") if isinstance(handle, dict) else None
                if (queued or resume is not None) and not (isinstance(fire_id, str) and fire_id.strip()):
                    raise RuntimeError("the fire returned no fire_id")
                header = {**header, "fired": fire_id or True, "fire_attempts": attempts}
                if isinstance(handle, dict) and isinstance(handle.get("execution_started"), bool):
                    header["execution_started"] = handle["execution_started"]
                elif isinstance(handle, dict) and handle.get("native_handoff"):
                    header["execution_started"] = False
                for stamp in ("native_handoff", "no_native_path"):
                    if isinstance(handle, dict) and handle.get(stamp):
                        header[stamp] = handle[stamp]
                for key in ("fire_failed", "next_attempt_at", "fire_indeterminate"):
                    header.pop(key, None)
            except RoutingUnresolved as exc:
                _hold_unresolved_route(repo_root, sid, path, header, payload, run_id, exc)
                if stage_waiter:
                    _release_unless_launched(root, sid, run_id)
                continue
            except Exception as exc:  # noqa: BLE001 - typed onto the entry; the next drain retries, the sweep quotes it
                header = {**header, "fire_attempts": attempts, "fire_failed": _fire_cause(exc)}
                if type(exc).__name__ == "SpawnIndeterminate":
                    header["fire_indeterminate"] = True
                header["next_attempt_at"] = now + _backoff(attempts)
                _owe_fire(repo_root, sid, header["next_attempt_at"])
                if attempts == 1 or attempts % _FAILURE_NOTICE_EVERY == 0:
                    fields = {"status": "fire_failed", "run_id": run_id, "attempts": attempts, "error": header["fire_failed"]}
                    _notify(repo_root, header, fields)
                    if queued:
                        _notify_gem(repo_root, sid, header, fields)
            _rewrite(path, header, payload)
            if stage_waiter:
                _release_unless_launched(root, sid, run_id)
            if header.get("fired"):
                _clear_owed_fire(repo_root, sid)
                _revoke_grant(header)
        except Exception as exc:  # noqa: BLE001 - one unreadable entry never blocks the rest
            _stamp_fire_failed(repo_root, sid, read_header, exc, now)
            continue


def _stamp_fire_failed(repo_root: str, sid: str, read_header: Optional[dict], exc: BaseException, now: float) -> None:
    """Stamp a typed `fire_failed` on a minted entry `_fire_minted` could not settle, and owe its retry. Never raises.

    Only an engine-fired entry (`minted_here`) with no `fired` is stamped; the entry is re-read so a header another
    writer settled since is never overwritten."""
    if not (isinstance(read_header, dict) and read_header.get("minted_here")) or read_header.get("fired"):
        return
    try:
        path = record.entry_path(repo_root, sid, record.MINTED_SUFFIX)
        header, payload = record.read_entry(path)
        if header.get("fired") or header.get("recovery_retired") or header.get("fire_indeterminate"):
            return
        attempts = int(header.get("fire_attempts") or 0) + 1
        due = now + _backoff(attempts)
        _rewrite(path, {**header, "fire_attempts": attempts, "fire_failed": _fire_cause(exc), "next_attempt_at": due}, payload)
        _owe_fire(repo_root, sid, due)
    except Exception as stamp_exc:  # noqa: BLE001 - the entry stays owed and the next drain retries
        logging.getLogger(__name__).warning("fire_failed stamp not written for %s (%s)", sid, stamp_exc)


def _fire_resume_child(
    root: Path, header: dict, run_id: str, do_fire: Callable[..., dict], payload: bytes, resume: tuple,
) -> dict:
    """Fire a spool-minted resume child's parked launcher once and bind its `refire-pending.json` to the fire.

    A fire that already hosts the child (the run past stage `minted`, or a fire registered since the launch) is
    answered with its recorded fire id and nothing is fired. Returns a handle carrying a `fire_id`; raises when a
    fire hosts the child but records none, so the caller never stamps `fired` without an id."""
    import hashlib

    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rd, script = resume
    stage = read_run_stage(root, run_id) or {}
    latest = halt_resume_record.latest_launcher(rd)
    since = latest["launched_at"] if latest else None
    hosted = stage.get("stage") not in (None, "minted") or halted_run.fire_live(root, run_id, since=since)
    if hosted:
        hosting = stage.get("fire_id")
        if not (isinstance(hosting, str) and hosting.strip()):
            raise RuntimeError(f"a fire already hosts resume child {run_id} but records no fire id")
        halt_resume_record.promote_pending_refire(rd, hosting)
        return {"fire_id": hosting, "state": "hosted"}
    handle = _fire_entry(
        root, header, run_id, do_fire, payload, script=script, expected=hashlib.sha256(script.read_bytes()).hexdigest(),
    )
    fire_id = handle.get("fire_id") if isinstance(handle, dict) else None
    if isinstance(fire_id, str) and fire_id.strip() and not handle.get("native_handoff"):
        halt_resume_record.promote_pending_refire(rd, fire_id)
    return handle


def _recovery_predecessor(payload: dict) -> Any:
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    try:
        return payload["tool_input"]["args"][RESUME_RUN_ID_ARG]
    except (KeyError, TypeError):
        return None


def _minted_child_with_own_dir(root: Path, sid: str, parsed: dict, taken: set) -> Optional[str]:
    """The recovery payload's own resumed run when it sits minted with its own run dir; else None.

    An entry whose header names the parent ask resolves to that child, never to the parent's missing dir."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    child = _recovery_predecessor(parsed)
    if not (isinstance(child, str) and _SAFE_NAME.match(child)) or child in taken:
        return None
    if not os.path.isdir(root / RUN_DIR_ROOT / child):
        return None
    return child if notice.run_disposition(str(root), child, sid) in (None, "minted") else None


def _carries_sizing(payload: dict) -> bool:
    """True when the recovery payload names a sizing a child can be recomposed from."""
    try:
        sizing = payload["tool_input"]["args"]["sizing"]
    except (KeyError, TypeError):
        return False
    return isinstance(sizing, str) and bool(sizing.strip())


def _recovery_halt_digest(root: Path, run_id: str) -> Optional[str]:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    try:
        return hashlib.sha256((record_dir(root, run_id) / HALTED_FILE).read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def _resumed_successor(root: Path, run_id: str) -> Optional[str]:
    """The live run that resumed `run_id`'s halt, or None; never raises.

    The resumed marker names no successor, so the link is read from the successor's `run.json` `resumed_from` chain
    across the marker's own sizing run dirs, newest first. A minted-only shell or a still-halted run never counts."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        marker = halted_run.read_strict(record_dir(root, run_id))
        if not marker or marker.get("status") != halted_run.STATUS_RESUMED:
            return None
        sizing_rel = halted_run.bound_sizing_rel(root, run_id)
        if not sizing_rel:
            return None
        norm = halted_run._norm(sizing_rel)
        prefix = f"warp-{PurePosixPath(norm).stem}-"
        records = Path(root) / halted_run.RECORD_DIR_ROOT
        names = [prefix + stamp for stamp in halted_run._warp_stamps(records, prefix)]
        names += [
            name for name in halted_run._indexed_runs(root, norm)
            if name.startswith("ask-") and halted_run._STAMP.fullmatch(name[4:])
        ]
        floor = halted_run._run_stamp(run_id)
        for name in sorted((n for n in names if halted_run._run_stamp(n) > floor), key=halted_run._run_stamp, reverse=True):
            if (
                halted_run.safe_id(name) and halted_run._resumes(records, name, run_id)
                and not halted_run._is_shell(records / name) and not _run_not_live(root, name)
            ):
                return name
    except Exception:  # noqa: BLE001 - an unreadable record is no successor
        return None
    return None


def _same_handle_recovery_script(root: Path, run_id: str, script: Path, parsed: dict) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    return (
        _recovery_predecessor(parsed) == run_id
        and script.parent == root / RUN_DIR_ROOT
        and re.fullmatch(rf"resume-{re.escape(run_id)}-[0-9a-f]{{6}}\.launcher\.workflow\.mjs", script.name) is not None
    )


def _halt_blob_at_submission(
    root: Path, header: dict, parsed: dict, script: Path, marker: Path, mint_time: float,
) -> Optional[bytes]:
    """Find the halt at the stamped submission HEAD for a legacy recovery mint."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object
    from coordinator_core.git.rollback_check import _blob_at_commit
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    run_id = header["run_id"]
    stamp = _read_json_file(root / RUN_DIR_ROOT / run_id / _SUBMISSION)
    if not all((
        stamp.get("run_id") == run_id,
        stamp.get("spool_id") == header["spool_id"],
        stamp.get("tool_use_id") == parsed.get("tool_use_id") and isinstance(parsed.get("tool_use_id"), str),
        stamp.get("script_path") == str(script),
    )):
        return None
    submitted_at = stamp.get("submitted_at")
    head = stamp.get("run_base_sha")
    if not isinstance(submitted_at, (int, float)) or not 0 < submitted_at <= mint_time:
        return None
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        return None
    common = resolve_git_common_dir(root)
    blob = _blob_at_commit(common, head, marker.relative_to(root).as_posix())
    found = read_object(common, blob) if isinstance(blob, str) else None
    return found[1] if found and found[0] == "blob" else None


def _same_handle_halt_refusal(root: Path, header: dict, parsed: dict, script: Path) -> Optional[str]:
    """Verify the same-run launcher belongs to the current halt, or return why it cannot fire."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    marker = record_dir(root, header["run_id"]) / HALTED_FILE
    try:
        with marker.open("rb") as marker_file:
            current = marker_file.read()
            marked_at = os.fstat(marker_file.fileno()).st_mtime
        doc = json.loads(current)
        if not isinstance(doc, dict):
            return "recovery_halt_unverified"
        if doc.get("retracted_at"):
            return "retracted"
        for disposition in (doc.get("status"), doc.get("halted")):
            if isinstance(disposition, str) and disposition in _RECOVERY_TERMINAL:
                return disposition
        if doc.get("status") == "resumed":
            witness = header.get("recovery_resumed_sha256")
            return None if isinstance(witness, str) and witness == hashlib.sha256(current).hexdigest() else "recovery_halt_unverified"
        mint_time = header.get("minted_at")
        if doc.get("status") != "halted" or not isinstance(mint_time, (int, float)) or not mint_time > 0:
            return "recovery_halt_unverified"
        if marked_at > mint_time:
            return "recovery_halt_newer_than_mint"
        digest = hashlib.sha256(current).hexdigest()
        captured = header.get("recovery_halt_sha256")
        if captured is not None:
            return None if captured == digest else "recovery_halt_changed"
        prior = _halt_blob_at_submission(root, header, parsed, script, marker, mint_time)
        if prior is None:
            return "recovery_halt_unverified"
        if json.loads(prior) != doc:
            return "recovery_halt_changed"
        header["recovery_halt_sha256"] = digest
        return None
    except (OSError, ValueError):
        return "recovery_halt_unverified"


def settle_owner_resumed_hold(root: Path, run_id: str) -> None:
    """Reconcile the resumed run's one stamped spool entry, including aged holds."""
    from coordinator_core.locked_write import LockTimeout

    if record.native_owner():
        return
    sid = (_read_submission(root, run_id) or {}).get("spool_id")
    if not isinstance(sid, str) or re.fullmatch(r"[a-f0-9]{16}", sid) is None:
        return
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    try:
        _settle_owner_resumed_hold(root, sid, path, expected_run=run_id)
    except (OSError, ValueError, LockTimeout):
        return


def _settle_owner_resumed_hold(root: Path, sid: str, path: str, *, expected_run: Optional[str] = None) -> None:
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    with held_lock(Path(path), timeout=0):
        header, payload = record.read_entry(path)
        run_id = header.get("run_id")
        if (not header.get("recovery_routing_hold") or not isinstance(run_id, str)
                or not ledger.safe_id(run_id) or (expected_run is not None and run_id != expected_run)):
            return
        stage = read_run_stage(root, run_id) or {}
        fire_id = stage.get("fire_id")
        if not isinstance(fire_id, str) or not ledger.safe_id(fire_id):
            return
        receipt = fire._read_record(fire._record_path(fire._registry_dir(str(root)), fire_id))
        if not isinstance(receipt, dict) or receipt.get("execution_started") is not True:
            return
        route = ledger.verified_route(ledger.read_run(ledger.run_dir(root, run_id)) or {})
        if route is None or (
            receipt.get("fire_id"), receipt.get("run_id"), receipt.get("repo_root"),
            receipt.get("caller_session_id"), receipt.get("backend") or receipt.get("backend_family"),
        ) != (fire_id, run_id, str(root), route["session_id"], ledger.route_backend(route)):
            return
        header.pop("recovery_routing_hold")
        header.pop("fire_failed", None)
        _rewrite(path, {**header, "fired": fire_id, "execution_started": True}, payload)
        _clear_owed_fire(str(root), sid)


def _hold_unresolved_route(
    repo: str, sid: str, path: str, header: dict, payload: bytes, run_id: str, exc: Exception,
) -> None:
    for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at", "fire_indeterminate"):
        header.pop(field, None)
    reason = _fire_cause(exc)
    _rewrite(path, {**header, "fire_failed": reason, "recovery_routing_hold": reason}, payload)
    _clear_owed_fire(repo, sid)
    _notify(repo, _addressed_to_reader(repo, header, payload), {
        "status": "fire_failed", "run_id": run_id, "error": reason,
    })


def _own_run_live(root: Path, run_id: str, disposition: Optional[str]) -> bool:
    """True when the entry's own run may still be working: a live headless fire, or (past `minted`) an owner session
    that outlives the halt marker. Any exception answers True: unknown is never a verdict that retires an entry."""
    try:
        from coordinator_core.ask_spool import held
        from coordinator_core.ops.dispatch_emit import halted_run

        if halted_run.fire_live(root, run_id):
            return True
        return disposition not in (None, "minted") and held.owner_outlives_marker(root, run_id)
    except Exception:  # noqa: BLE001 - an unreadable liveness record may hide a live run
        return True


def _witness_voided_by_marker(root: Path, header: dict, predecessor: str) -> bool:
    """True when a halt-bound witness no longer verifies because the predecessor's marker is readable and no longer `halted`, with no stage wait parked."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, stage_wait
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if header["recovery_event"]["clearing_witness"]["kind"] in _WITNESS_NOT_MARKER_BOUND:
            return False
        if stage_wait.read(root, predecessor) is not None:
            return False
        marker = halted_run.read_strict(record_dir(root, predecessor))
        return isinstance(marker, dict) and marker.get("status") != "halted"
    except Exception:  # noqa: BLE001 - an unreadable record is no proof
        return False


def _unclearable_cause(
    root: Path, header: dict, run_id: str, obstruction: Optional[tuple], gate: Optional[tuple],
    disposition: Optional[str], *, launch_evidence: bool,
) -> Optional[tuple]:
    """`(status, cause)` when `obstruction` ends the entry, else None.

    Launch evidence or a live own run always answers None. Proven on the first pass: the entry's own run is halted yet
    waiting on its own launch state, or a halt-bound witness voided by a marker no longer `halted`. Any other
    non-stop obstruction ends the entry once `max(fire_attempts, held_count)` reaches its cap."""
    if launch_evidence or not obstruction or obstruction[0] in _STOP_KINDS:
        return None
    if _own_run_live(root, run_id, disposition):
        return None
    kind, ref = obstruction
    cause = f"{kind}: {ref}"
    unreadable = kind in _UNREADABLE_KINDS
    own_marker = None
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        own_marker = halted_run.read_strict(record_dir(root, run_id))
    except (OSError, ValueError):
        unreadable = True
    if kind.startswith("launch state:") and ref == run_id and isinstance(own_marker, dict) and own_marker.get("status") == "halted":
        return notice.OWN_RUN_ENDED_BEFORE_LAUNCH, cause
    if kind == WITNESS_VOID_KIND and obstruction == gate and isinstance(ref, str) and _witness_voided_by_marker(root, header, ref):
        return notice.RECOVERY_WITNESS_VOID, cause
    attempts = max(int(header.get("fire_attempts") or 0), int(header.get("held_count") or 0))
    if attempts >= (HOLD_UNREADABLE_ATTEMPT_CAP if unreadable else PREDECESSOR_HOLD_CAP):
        return notice.OBSTRUCTION_NEVER_CLEARED, cause
    return None


def _unclearable_remedy(root: Path, parsed: dict, run_id: str) -> str:
    """`dispatch.resume_paused` when the run the recovery resumes still has a `halted` marker, else a re-ask of the payload's sizing."""
    target = _recovery_predecessor(parsed)
    target = target if isinstance(target, str) and _SAFE_NAME.match(target) else run_id
    if _is_research_rerun(parsed):
        return "coordinator-invoke research.rerun_emit '" + json.dumps({"run_id": target}) + "'"
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        marker = halted_run.read_strict(record_dir(root, target))
    except (OSError, ValueError):
        marker = None
    if isinstance(marker, dict) and marker.get("status") == "halted":
        return f"dispatch.resume_paused {target} " + json.dumps({"run_id": target}, separators=(",", ":"))
    try:
        sizing = parsed["tool_input"]["args"]["sizing"]
    except (KeyError, TypeError):
        sizing = "the ask's sizing"
    return f"re-ask {sizing} (engine_ask.submit)"


def _retire_unclearable(
    root: Path, sid: str, path: str, header: dict, payload: bytes, parsed: dict, run_id: str, found: tuple,
) -> None:
    """Retire the entry as `found = (status, cause)`: stamp `recovery_retired`, clear the owed fire, send one notice.

    The notice goes to the reader; the G-EM gets it only when the reader cannot be addressed."""
    repo = str(root)
    status, cause = found
    attempts = max(int(header.get("fire_attempts") or 0), int(header.get("held_count") or 0))
    for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
        header.pop(field, None)
    _rehalt_unlaunched(root, header, parsed, run_id)
    _rewrite(path, {**header, "recovery_retired": status}, payload)
    _clear_owed_fire(repo, sid)
    fields = {
        "status": status, "run_id": run_id, "attempts": attempts, "cause": cause,
        "remedies": [_unclearable_remedy(root, parsed, run_id)],
    }
    sent = False
    try:
        sent = _notify(repo, _addressed_to_reader(repo, {**header, "spool_id": sid}, payload), fields)
    except (OSError, ValueError):
        pass
    if not sent:
        _notify_gem(repo, sid, header, fields)


def _fire_recovery(root: Path, sid: str, path: str, do_fire: Callable[[Path, str], dict], now: float) -> None:
    """Resolve one held recovery launch, including an interrupted acknowledgement."""
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.op import FiredDriftError
    from coordinator_core.ops.dispatch_emit import halt_resume_record, requirements_ledger as ledger
    from coordinator_core.ops.dispatch_emit.requirements_ledger import RoutingUnresolved
    from coordinator_core.ops.workflow_fire.fire import (
        ChildSpawnFailedError, ConcurrencyCapExceededError, PluginDirResolutionError, ScriptNotFoundError,
    )
    from coordinator_core.ops.workflow_fire.backends import BACKENDS

    repo = str(root)
    with held_lock(Path(path), timeout=0.05):
        header, payload = record.read_entry(path)
        if (header.get("fired") or header.get("recovery_retired") or header.get("recovery_routing_hold")
                or float(header.get("next_attempt_at") or 0) > now):
            return
        run_id = header["run_id"]
        receipt_path = record_dir(root, run_id) / "recovery-launch.jsonl"
        owner = run_id
        hold_delay = FIRE_RETRY_FIRST_S
        booked = False
        try:
            receipt = _read_json_file(receipt_path)
            handle = receipt if receipt.get("recovery_event") == header["recovery_event"] else None
            if handle is None and (header.get("recovery_launch_claim") or header.get("fire_indeterminate")):
                handle = _reconciled_fire(root, header, strict=True, include_failed=True)
                if handle is None:
                    raise _Ambiguous("workflow launch unconfirmed; awaiting a matching registry receipt")
                if handle.get("state") == "exited" and handle.get("execution_started") is False:
                    handle = None
                    header.pop("recovery_launch_claim", None)
                    header.pop("fire_indeterminate", None)
            script = _minted_script(root, header, run_id)
            if handle is None:
                parsed = json.loads(payload)
                predecessor = _recovery_predecessor(parsed)
                bound = None
                if (
                    _same_handle_recovery_script(root, run_id, script, parsed)
                    and not (header.get("fire_indeterminate") or receipt_path.exists())
                ):
                    bound = _resumed_successor(root, run_id)
                if bound:
                    for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
                        header.pop(field, None)
                    header["rebound_from"] = run_id
                    header["run_id"] = bound
                    if notice.run_disposition(repo, bound, sid) not in (None, "minted"):
                        _rewrite(path, {**header, "recovery_retired": f"bound-to-successor:{bound}"}, payload)
                        _clear_owed_fire(repo, sid)
                        fields = {"status": "bound_to_successor", "run_id": bound, "rebound_from": run_id}
                        _notify(repo, _addressed_to_reader(repo, {**header, "spool_id": sid}, payload), fields)
                        _notify_gem(repo, sid, header, fields)
                        return
                    run_id = owner = bound
                    receipt_path = record_dir(root, run_id) / "recovery-launch.jsonl"
                    _rewrite(path, header, payload)

                claimed = False

                def check_gate() -> bool:
                    nonlocal owner, hold_delay
                    if automatic_recovery_held(root):
                        raise _Ambiguous("automatic recovery is on hold in this checkout")
                    try:
                        predecessor_gate = _recovery_gate(root, header, parsed, successor=run_id)
                        obstruction = predecessor_gate
                    except (OSError, ValueError):
                        predecessor_gate, obstruction = None, (RECORD_UNREADABLE_KIND, run_id)
                    disposition = notice.run_disposition(repo, run_id, sid)
                    if disposition in _RECOVERY_TERMINAL:
                        obstruction = ("terminal", disposition)
                    elif _rearmed_by_own_mint(root, header, parsed, run_id):
                        pass  # invariant: the mint's own re-arm is what this entry is here to launch
                    elif (
                        disposition == "halted"
                        and (not obstruction or obstruction[0] not in _STOP_KINDS)
                        and _same_handle_recovery_script(root, run_id, script, parsed)
                    ):
                        refusal = _same_handle_halt_refusal(root, header, parsed, script)
                        if refusal == "recovery_halt_unverified":
                            attempts = max(int(header.get("fire_attempts") or 0), int(header.get("held_count") or 0))
                            if attempts >= PREDECESSOR_HOLD_CAP and not (header.get("fire_indeterminate") or receipt_path.exists()):
                                for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
                                    header.pop(field, None)
                                _rewrite(path, {**header, "recovery_retired": RECOVERY_HALT_UNVERIFIED_CAPPED}, payload)
                                _clear_owed_fire(repo, sid)
                                fields = {
                                    "status": RECOVERY_HALT_UNVERIFIED_CAPPED, "run_id": run_id, "attempts": attempts,
                                    "remedies": [f"ask_spool.withdraw {sid}"],
                                }
                                _notify(repo, _addressed_to_reader(repo, {**header, "spool_id": sid}, payload), fields)
                                _notify_gem(repo, sid, header, fields)
                                return False
                            obstruction = (refusal, run_id)
                        elif refusal:
                            obstruction = ("terminal", refusal)
                    elif disposition not in (None, "minted") and not obstruction:
                        obstruction = (f"launch state: {disposition}", run_id)
                    protected = header.get("fire_indeterminate") or receipt_path.exists()
                    if isinstance(predecessor, str) and not protected:
                        since = float(header.get("minted_at") or header.get("spooled_at") or 0)
                        # invariant: same-handle halts use the sealed halt check above.
                        stop = _predecessor_terminal(root, predecessor, since, run_id) if predecessor != run_id else None
                        prior_holds = max(int(header.get("held_count") or 0), int(header.get("fire_attempts") or 0))
                        holds = prior_holds + (prior_holds < PREDECESSOR_HOLD_CAP)
                        terminal = obstruction and obstruction[0] in _STOP_KINDS
                        blocked = predecessor_gate and predecessor_gate[0] not in _STOP_KINDS and not terminal
                        capped = (
                            blocked and predecessor != run_id
                            and predecessor_gate[0] != HOLD_UNREADABLE_KIND and holds >= PREDECESSOR_HOLD_CAP
                        )
                        if (stop or capped) and _own_run_live(root, run_id, disposition):
                            obstruction = obstruction or ("own run live", run_id)
                        elif stop or capped:
                            for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
                                header.pop(field, None)
                            retired = _predecessor_disposition(header, predecessor, holds)
                            reason = obstruction[1] if terminal else f"predecessor never cleared: {predecessor}"
                            _rewrite(path, {**retired, "recovery_retired": reason}, payload)
                            _clear_owed_fire(repo, sid)
                            _notify_predecessor_retired(
                                repo, sid, retired, payload, minted=True,
                                start_run=run_id if disposition in (None, "minted") else None,
                            )
                            return False
                        if blocked:
                            if predecessor_gate[0] != HOLD_UNREADABLE_KIND:
                                header["held_count"] = holds
                            ceiling = FIRE_RETRY_MAX_S if obstruction[0] in _SHORT_BACKOFF_KINDS else PREDECESSOR_BACKOFF_MAX_S
                            hold_delay = _backoff(holds, ceiling)
                    if not obstruction:
                        return True
                    if obstruction[0] in _STOP_KINDS:
                        landed = str(obstruction[1]).split(":")[0] == "landed"
                        if protected and not (landed and not _own_run_live(root, run_id, disposition)):
                            raise _Ambiguous(f"existing launch evidence; {obstruction[1]}")
                        header.pop("recovery_launch_claim", None)
                        header.pop("recovery_wait", None)
                        header.pop("next_attempt_at", None)
                        _rehalt_unlaunched(root, header, parsed, run_id)
                        _rewrite(path, {**header, "recovery_retired": obstruction[1]}, payload)
                        _clear_owed_fire(repo, sid)
                        if obstruction[1] in auto_resume_gate.OWNER_TEXT and obstruction[1] != auto_resume_gate.OLD_CAUSE:
                            _notify(repo, _addressed_to_reader(repo, {**header, "spool_id": sid}, payload), {
                                "status": "fire_failed", "run_id": run_id,
                                "error": f"{auto_resume_gate.OWNER_TEXT[obstruction[1]]}. Instead: resume it yourself, or close it",
                            })
                        return False
                    owner = obstruction[1]
                    found = _unclearable_cause(
                        root, header, run_id, obstruction, predecessor_gate, disposition,
                        launch_evidence=bool(protected or (header.get("recovery_launch_claim") and not claimed)),
                    )
                    if found:
                        _retire_unclearable(root, sid, path, header, payload, parsed, run_id, found)
                        return False
                    raise _Ambiguous(f"{obstruction[0]}: {obstruction[1]}")

                if not check_gate():
                    return
                spec = header.get("fire")
                route = None
                if isinstance(spec, dict):
                    route = _verified_queued_route(root, header, run_id, payload)
                elif do_fire is _default_fire:
                    route = ledger.recover_verified_route(root, run_id, None)
                if route is None and (do_fire is _default_fire or isinstance(spec, dict)) and (
                    not isinstance(spec, dict) or spec.get("backend") not in BACKENDS
                ):
                    raise _RecoveryRoutingUnresolved(
                        "routing-unresolved: automatic recovery has no recorded backend; "
                        "the authenticated owner must resume it"
                    )
                if route is not None:
                    from coordinator_core.ops.dispatch_emit.family_availability import recovery_quota_until

                    provider = ledger.route_backend(route)
                    quota_until = recovery_quota_until(provider, now)
                    if quota_until is not None:
                        header["next_attempt_at"] = quota_until
                        if header.get("recovery_quota_hold") != provider:
                            header["recovery_quota_hold"] = provider
                            _notify(repo, _addressed_to_reader(repo, header, payload), {
                                "status": "fire_failed", "run_id": run_id, "error": f"{provider} quota held",
                            })
                        _rewrite(path, header, payload)
                        _owe_fire(repo, sid, quota_until)
                        return
                    header.pop("recovery_quota_hold", None)
                short = auto_resume_gate.admit(run_id)
                if short:
                    header["next_attempt_at"] = now + auto_resume_gate.MEMORY_RETRY_S
                    header["recovery_wait"] = {"owner": "box", "cause": short}
                    _rewrite(path, header, payload)
                    _owe_fire(repo, sid, header["next_attempt_at"])
                    return
                booked = True
                try:
                    script_digest = hashlib.sha256(script.read_bytes()).hexdigest()
                except FileNotFoundError as exc:
                    raise ScriptNotFoundError(f"recovery launcher is missing: {script.name}") from exc
                minted_digest = header.get("sha256")
                if minted_digest is not None and minted_digest != script_digest:
                    raise FiredDriftError(f"recovery launcher digest does not match the mint: {script.name}")
                header["recovery_launch_sha256"] = script_digest
                header["recovery_claimed_at"] = time.time()
                header["recovery_launch_claim"] = run_id
                claimed = True
                _rewrite(path, header, payload)

                # invariant: recheck after recording the claim, before any spawn.
                try:
                    if not check_gate():
                        return
                    sizing_hold = _live_sizing_obstruction(root, parsed, {run_id, predecessor})
                    if sizing_hold:
                        kind, owner = sizing_hold
                        found = _unclearable_cause(
                            root, header, run_id, sizing_hold, None, notice.run_disposition(repo, run_id, sid),
                            launch_evidence=bool(header.get("fire_indeterminate") or receipt_path.exists()),
                        )
                        if found:
                            _retire_unclearable(root, sid, path, header, payload, parsed, run_id, found)
                            return
                        raise _Ambiguous(f"{kind}: {owner}")
                except Exception:
                    header.pop("recovery_launch_claim", None)
                    raise
                try:
                    if do_fire is _default_fire and not isinstance(header.get("fire"), dict):
                        handle = _default_fire(root, run_id, script=script, expected=script_digest, spool_header=header)
                    else:
                        handle = _fire_entry(root, header, run_id, do_fire, payload, expected=script_digest)
                except (ChildSpawnFailedError, ConcurrencyCapExceededError, PluginDirResolutionError):
                    header.pop("recovery_launch_claim", None)
                    raise
            if handle.get("state") == "exited" and handle.get("execution_started") is False:
                header.pop("recovery_launch_claim", None)
            if handle is not receipt and (
                handle.get("state") == "pending"
                or handle.get("execution_started", handle.get("state") == "running") is not True
            ):
                raise _Ambiguous(f"workflow fire {handle.get('fire_id')} has unconfirmed execution")
            fire_id = handle.get("fire_id")
            if not fire_id:
                raise _Ambiguous("launch returned no fire ID")
            if handle is not receipt:
                _write_json_file(receipt_path, {
                    "fire_id": fire_id, "recovery_event": header["recovery_event"],
                    "script_path": handle.get("script_path") or str(script),
                    "launched_at": handle.get("started_at") or now,
                    "execution_started": handle.get("execution_started"),
                })
            fired_for = json.loads(payload)
            if _is_research_rerun(fired_for):
                from coordinator_core.ops.dispatch_emit import research_resume

                # Before `fired`: a stop between the two settles on the next pass.
                research_resume.settle(root, _recovery_predecessor(fired_for), run_id)
            header["fired"] = fire_id
            halt_resume_record.promote_pending_refire(record_dir(root, run_id), fire_id)
            if isinstance(handle.get("execution_started"), bool):
                header["execution_started"] = handle["execution_started"]
            for field in ("recovery_wait", "next_attempt_at", "fire_indeterminate"):
                header.pop(field, None)
            _rewrite(path, header, payload)
            _clear_owed_fire(repo, sid)
        except (RoutingUnresolved, _RecoveryRoutingUnresolved) as exc:
            _hold_unresolved_route(repo, sid, path, header, payload, run_id, exc)
        except (ScriptNotFoundError, FiredDriftError) as exc:
            for field in ("recovery_launch_claim", "recovery_wait", "next_attempt_at"):
                header.pop(field, None)
            reason = _fire_cause(exc)
            _rehalt_unlaunched(root, header, json.loads(payload), run_id)
            _rewrite(path, {**header, "fire_failed": reason, "recovery_retired": reason}, payload)
            _clear_owed_fire(repo, sid)
            fields = {"status": "fire_failed", "run_id": run_id, "error": reason}
            _notify(repo, _addressed_to_reader(repo, header, payload), fields)
            _notify_gem(repo, sid, header, fields)
        except Exception as exc:
            if type(exc).__name__ == "SpawnIndeterminate":
                header["fire_indeterminate"] = True
            attempts = int(header.get("fire_attempts") or 0) + 1
            header["fire_attempts"] = attempts
            header["recovery_wait"] = {"owner": owner, "cause": str(exc)[:200]}
            ceiling = FIRE_RETRY_MAX_S if attempts <= PREDECESSOR_HOLD_CAP else PREDECESSOR_BACKOFF_MAX_S
            header["next_attempt_at"] = now + max(hold_delay, _backoff(attempts, ceiling))
            header = _held_notice(repo, sid, header, payload, header["recovery_wait"]["cause"], now)
            _rewrite(path, header, payload)
            _owe_fire(repo, sid, header["next_attempt_at"])
        finally:
            if booked:
                _release_unless_launched(root, sid, run_id)


def _revoke_grant(header: dict) -> None:
    """Revoke the queue grant a header's `fire` spec carries; never raises."""
    spec = header.get("fire")
    if isinstance(spec, dict) and spec.get("token"):
        from coordinator_core.ops.workflow_fire import queue_grant

        queue_grant.revoke(spec["token"])


def _token_ttl() -> float:
    from coordinator_core.ops.dispatch_emit import run_token

    return float(run_token.TTL_SECONDS)


def _minted_script(root: Path, header: dict, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    recorded = header.get("script_path")
    return root / recorded if recorded else root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"


def _verified_mint(root: Path, header: dict, run_id: str, payload: bytes) -> bool:
    import hashlib

    from coordinator_core.ops.workflow_fire import queue_grant

    minted = {key: header.get(key) for key in ("script_path", "sha256", "fire_args")}
    return queue_grant.verify(header["fire"], hashlib.sha256(payload).hexdigest(), str(root), {**minted, "run_id": run_id})


def _verified_queued_route(root: Path, header: dict, run_id: str, payload: bytes) -> dict:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    spec = header["fire"]
    recorded = spec.get("principal")
    if not (isinstance(recorded, dict) and recorded.get("session_id")):
        raise ValueError("the held entry recorded no principal to fire as")
    if not _verified_mint(root, header, run_id, payload):
        raise ValueError("the held entry's queue grant does not verify: its principal, spec, payload or mint changed")
    verified = ledger.recover_verified_route(root, run_id, spec.get("verified_em_route"))
    if verified["session_id"] != recorded["session_id"] or spec.get("backend") not in (None, ledger.route_backend(verified)):
        raise ledger.RoutingUnresolved("The queued fire disagrees with the run's authenticated EM route.")
    if spec.get("executor") == "claude" and ledger.route_backend(verified) != "claude":
        raise ledger.RoutingUnresolved("The queued executor disagrees with the run's authenticated EM provider.")
    return verified


def _fire_entry(
    root: Path, header: dict, run_id: str, do_fire: Callable[[Path, str], dict], payload: bytes = b"",
    *, expected: Optional[str] = None, before_launch: Optional[Callable[[], None]] = None, script: Optional[Path] = None,
) -> dict:
    """Fire a minted entry: through `op._fire_authorized` as the recorded principal when it carries a `fire` spec, else `do_fire`.

    `script` overrides the header's script (a resume child's parked launcher); `do_fire` then receives it as `script=`.

    The principal is rebuilt only from a spec whose queue grant verifies against the stored payload, the repo and the bound
    mint (`queue_grant.verify`); a mismatch raises and nothing launches."""
    spec = header.get("fire")
    if not isinstance(spec, dict):
        if do_fire is _default_fire:
            return _default_fire(root, run_id, script=script, expected=expected, spool_header=header)
        route, notify_to = _spool_route(header)
        if route.kind == native_route.NATIVE:
            return _native_handoff(root, header, run_id, notify_to)
        if script is None and PurePosixPath(str(header.get("script_path") or "").replace("\\", "/")).name.startswith(_PARENT_LAUNCHER_PREFIX):
            script = _minted_script(root, header, run_id)
        if script is not None:
            return _annotate_route(do_fire(root, run_id, script=script, expected=expected), route)
        return _annotate_route(do_fire(root, run_id), route)
    import hashlib

    from coordinator_core.ops.workflow_fire import authority, op
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    verified = _verified_queued_route(root, header, run_id, payload)
    recorded = spec["principal"]
    backend = ledger.route_backend(verified)
    route, notify_to = _spec_route({**spec, "backend": backend})
    if backend != "claude" and route.kind == native_route.NATIVE:
        raise ledger.RoutingUnresolved("A native Claude handoff cannot start this authenticated EM's run.")
    if route.kind == native_route.NATIVE:
        return _native_handoff(root, header, run_id, notify_to)
    principal = authority.Principal(
        str(recorded["session_id"]), str(recorded.get("role") or "unknown"), {}, bool(recorded.get("grant_verified"))
    )
    script = script if script is not None else _minted_script(root, header, run_id)
    params: dict = {
        "script_path": str(script),
        "expected": expected or header.get("sha256") or hashlib.sha256(script.read_bytes()).hexdigest(),
        "notify_to": spec.get("notify_to"),
        "executor": spec.get("executor") or "headless",
        "backend": backend,
        "caller_session_id": spec.get("caller_session_id"),
        "run_id": run_id,
    }
    if spec.get("private_engine") is not None:
        params["private_engine"] = spec["private_engine"]
    if header.get("fire_args"):
        params["args"] = header["fire_args"]
    params.update(_land_authority(root, header, run_id))
    from coordinator_core.ops.workflow_fire.issued_deadline import bind_issued_deadline, parse_issued_deadline

    bound = parse_issued_deadline(spec["issued_deadline"]) if "issued_deadline" in spec else None
    if bound is not None:
        params["issued_deadline"] = spec["issued_deadline"]
    if before_launch is not None:
        before_launch()
    with bind_issued_deadline(bound):
        result = op._fire_authorized(params, root, principal)
    if result.get("refused") == ledger.RoutingUnresolved.code:
        raise ledger.RoutingUnresolved(result["reason"])
    return _annotate_route(result, route)


STAGED_ONLY = "staged_only"


def _land_authority(root: Path, header: dict, run_id: str) -> dict:
    """The land authority a drain fire carries: `run_token` (the run's escrowed token, when one is held), `custodian` (the
    run's owner session, only while `liveness.live_session_ids` holds it) and, for an inherited run (an engine-written
    refire, `_REFIRE_SESSIONS`) with no live owner, `land_mode` `staged_only`: that fire may stage but never land or publish.

    Never raises: an unreadable owner or liveness reads as no custodian, which fails closed for an inherited run."""
    out: dict = {}
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        token = run_token.escrowed(root, run_id)
        if token:
            out["run_token"] = token
    except Exception:  # noqa: BLE001 -- a missing token is refused later, at the land
        pass
    custodian = None
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
        from coordinator_core.session import liveness

        owner = (read_run_stage(root, run_id) or {}).get("session_id")
        if isinstance(owner, str) and owner and owner in liveness.live_session_ids(str(root)):
            custodian = owner
    except Exception:  # noqa: BLE001 -- no readable live owner is no custodian
        custodian = None
    if custodian:
        out["custodian"] = custodian
    elif header.get("session_id") in _REFIRE_SESSIONS:
        out["land_mode"] = STAGED_ONLY
    return out


def _spec_route(spec: dict) -> tuple[native_route.NativeRoute, Optional[str]]:
    """`(route, notify_to)` from the spec's recorded principal: the first of `notify_to`, `caller_session_id` and the
    principal session the roster resolves to a host. A non-Claude `backend` is the submitter's own headless choice."""
    backend = spec.get("backend")
    if isinstance(backend, str) and backend and backend != native_route.KIND_CLAUDE:
        return native_route.NativeRoute(native_route.HEADLESS, backend, f"{native_route.NO_NATIVE_PATH}: {backend}"), None
    recorded = spec.get("principal") if isinstance(spec.get("principal"), dict) else {}
    seen = native_route.resolve("")
    for name in (spec.get("notify_to"), spec.get("caller_session_id"), recorded.get("session_id")):
        if isinstance(name, str) and name.strip():
            route = native_route.resolve(name)
            if route.kind == native_route.NATIVE:
                return route, name
            if route.host is not None:
                return route, None
    return seen, None


def _spool_route(header: dict) -> tuple[native_route.NativeRoute, Optional[str]]:
    """`(route, notify_to)` for a spec-less spooled entry from the session that spooled it.

    The header's `session_id` is the raw Claude Code session UUID; the roster keys by identity name, so the UUID is
    mapped to the name whose binding id it is before `native_route.resolve`. An unmapped session is the unresolved route."""
    from coordinator_core.agent_pipe import roster

    session = header.get("session_id")
    name = ""
    if isinstance(session, str) and session.strip():
        try:
            name = next((key for key, binding in roster.list().items() if isinstance(binding, dict) and binding.get("id") == session), "")
            if not name and roster.resolve(session):
                name = session
        except Exception as exc:  # noqa: BLE001 - an unreadable roster is no positive signal
            logging.getLogger(__name__).warning(
                "ask-spool spec-less route: roster unreadable (%s: %s); the entry takes the unresolved-host route",
                type(exc).__name__, exc,
            )
            name = ""
    route = native_route.resolve(name)
    return route, (name if route.kind == native_route.NATIVE else None)


def _annotate_route(handle: Any, route: Optional[native_route.NativeRoute]) -> Any:
    reason = route.reason if route is not None else f"{native_route.NO_NATIVE_PATH}: {native_route.UNRESOLVED_HOST}"
    return {**handle, "no_native_path": reason} if isinstance(handle, dict) else handle


def _native_handoff(root: Path, header: dict, run_id: str, notify_to: Optional[str]) -> dict:
    """Hand the minted run to the Claude EM `notify_to` as one native `Workflow(...)` call; returns a fire-shaped handle.

    invariant: an undelivered notice raises so the entry stays owed; it never falls to a headless fire."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    script = header.get("script_path") or str(root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs")
    delivery = native_route.handoff_ready(root, run_id, str(script), header.get("fire_args") or {}, str(notify_to))
    if delivery.status not in _HANDOFF_DELIVERED:
        raise RuntimeError(f"native handoff to {notify_to} undelivered ({delivery.status}: {delivery.reason})")
    return {
        "fire_id": f"native-handoff:{run_id}", "state": "handed-off",
        "native_handoff": {"at": time.time(), "notify_to": notify_to},
    }


def _reconciled_fire(root: Path, header: dict, *, strict: bool = False, include_failed: bool = False) -> Optional[dict]:
    """Find a matching launch, or a refusal for the current claim when requested."""
    import hashlib

    from coordinator_core.ops.workflow_fire import fire as fire_registry

    run_id = header.get("run_id")
    script = _minted_script(root, header, run_id)
    try:
        digest = header.get("recovery_launch_sha256") or header.get("sha256") or hashlib.sha256(script.read_bytes()).hexdigest()
        refused = None
        for found in fire_registry._list_records(fire_registry._registry_dir(str(root))):
            if found.get("sha256") == digest and found.get("script_path") == str(script):
                if found.get("state") == "exited" and found.get("execution_started") is False:
                    if include_failed:
                        reserved_at = found.get("reserved_at")
                        if isinstance(reserved_at, (int, float)) and reserved_at >= header.get("recovery_claimed_at", float("inf")):
                            refused = found
                else:
                    return found
        if include_failed:
            return refused
    except (OSError, RuntimeError):
        if strict:
            raise
    return None


def halt_minted_without_dispatch(
    root: Path, run_id: str, session: object, age: float, *, cause: Optional[str] = None, halted: str = MINTED_WITHOUT_DISPATCH
) -> bool:
    """Halt `run_id` with the typed cause `halted` (default `minted_without_dispatch`) and notice `session`; False when the marker could not be written.

    A non-None `cause` is the whole halt reason; None words it for a spool entry that was never dispatched."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    if cause is not None:
        reason = cause
    else:
        script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        why = (
            "no launcher started the run's workflow"
            if script.is_file()
            else "its workflow script is absent, so nothing could start it"
        )
        reason = (
            f"never dispatched: minted {int(age)}s ago (bound {int(MINTED_DISPATCH_DEADLINE_SECONDS)}s) and still at stage "
            f"minted with no activity on the run or any chained child; {why}. "
            "Instead: re-fire the ask, or start the run's workflow script."
        )
    if halted_run.marker_is_terminal(record_dir(root, run_id)):
        return False
    try:
        halted_run.write_halt_marker(
            record_dir(root, run_id),
            halted=halted,
            sizing_rel=halted_run.bound_sizing_rel(root, run_id),
            reason=reason,
        )
    except Exception:  # noqa: BLE001 - a failed write leaves the entry for the next drain
        return False
    if isinstance(session, str) and session:
        notice.append_halt_notice(str(root), session, run_id, halted, reason)
    return True


_halt_minted_without_dispatch = halt_minted_without_dispatch


def _sweep_minted_without_dispatch(repo_root: str, now: float) -> None:
    """Halt each `.minted` entry's run still at stage `minted` past `MINTED_DISPATCH_DEADLINE_SECONDS` with nothing active.

    Candidates are entries stamped `minted_at` between the deadline and `MINTED_SWEEP_LOOKBACK_SECONDS` ago (a stat each, a read
    only inside that window); a run past `minted`, halted, withdrawn or with a live chained child is untouched, so a second
    drain finds it halted. Never raises: the entries are already settled."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    root = Path(repo_root)
    try:
        with os.scandir(record.spool_dir(repo_root)) as it:
            names = [
                e.name for e in it
                if e.name.endswith(record.MINTED_SUFFIX) and MINTED_DISPATCH_DEADLINE_SECONDS <= now - e.stat().st_mtime
                <= MINTED_SWEEP_LOOKBACK_SECONDS
            ]
    except OSError:
        return
    for name in names:
        try:
            sid = name[: -len(record.MINTED_SUFFIX)]
            header, _ = record.read_entry(record.entry_path(repo_root, sid, record.MINTED_SUFFIX))
            run_id = header.get("run_id")
            age = now - float(header.get("minted_at") or 0)
            if not (isinstance(run_id, str) and _SAFE_NAME.match(run_id)) or age < MINTED_DISPATCH_DEADLINE_SECONDS:
                continue
            owed_open = os.path.exists(_retry_path(repo_root, sid)) and (
                header.get("queued") or header.get("fire_failed") or header.get("fire_attempts")
            )
            if header.get("follow_notice") or owed_open:
                continue
            if notice.run_disposition(repo_root, run_id, sid) != "minted":
                continue
            if not wrd._stale_at(root, run_id, "minted", MINTED_DISPATCH_DEADLINE_SECONDS, now):
                continue
            if _chained_child_active(root, run_id, now, MINTED_DISPATCH_DEADLINE_SECONDS):
                continue
            failed = header.get("fire_failed")
            if failed:
                cause = (
                    f"the engine fired the run {int(header.get('fire_attempts') or 0)} time(s) and it never started: {failed}. "
                    "Instead: re-fire the ask, or start the run's workflow script."
                )
            elif header.get("minted_here"):
                cause = (
                    f"never dispatched: minted {int(age)}s ago (bound {int(MINTED_DISPATCH_DEADLINE_SECONDS)}s) and still at "
                    "stage minted; fire_never_attempted: the engine minted the run, owed its fire, and recorded no attempt "
                    "(no fire_failed). The workflow script may be absent or never startable. "
                    "Instead: re-fire the ask, or start the run's workflow script."
                )
            else:
                cause = None
            _halt_minted_without_dispatch(root, run_id, header.get("session_id"), age, cause=cause)
            _clear_owed_fire(repo_root, sid)
        except Exception:  # noqa: BLE001 - one unreadable entry never blocks the rest
            continue


def _has_run_dir(path: Path) -> bool:
    """True when `path` holds anything beyond `submission.json` (drain writes that before any start)."""
    try:
        with os.scandir(path) as it:
            return any(e.name != _SUBMISSION for e in it)
    except OSError:
        return False


def _sweep_stalled_launcher_children(repo_root: str, now: float) -> None:
    """Halt each record dir that is a stalled launcher child or a run that died mid-stage.

    Stalled child: run-stage `minted`/`executing`, no run dir, silent past `MINTED_DISPATCH_DEADLINE_SECONDS`; halted
    `minted_without_dispatch`. Died mid-stage: run-stage `minted` or `staged` carrying `plan_started_at` or a `phase` (a
    `minted`/`executing` child with a run dir included), silent past the deadline (`wrd.STAGED_STALE_SECONDS` for `staged`
    or a set `phase`), no live run token; halted `RUN_DIED_MID_STAGE`.
    Staged without worker: `staged`, no `phase`, no `plan_started_at`, no run dir (a built run awaiting land has one), no live
    run token, silent past the deadline; halted `STAGED_WITHOUT_WORKER`.
    Launcher children have no spool `.minted` entry, so `_sweep_minted_without_dispatch` never sees them. One scandir of
    the record root; a read only for dirs whose mtime lies between the deadline and `MINTED_SWEEP_LOOKBACK_SECONDS` ago.
    Halted, landed and chained-child-active runs are untouched. Never raises."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        PLAN_STARTED_FIELD,
        RECORD_DIR_ROOT,
        RUN_DIR_ROOT,
        read_run_stage,
    )

    root = Path(repo_root)
    names: list = []
    listing = _dir_listing(root / RECORD_DIR_ROOT)
    if listing is None:
        return
    for name, mtime in listing:
        if _SAFE_NAME.match(name) and MINTED_DISPATCH_DEADLINE_SECONDS <= now - mtime <= MINTED_SWEEP_LOOKBACK_SECONDS:
            names.append((name, mtime))
    for run_id, mtime in names:
        try:
            stage = read_run_stage(root, run_id)
            if not stage:
                continue
            name = stage.get("stage")
            plan_started = bool(stage.get(PLAN_STARTED_FIELD))
            phased = "phase" in stage
            in_flight = name in ("minted", "staged") and (plan_started or phased)
            stalled_child = name == "minted" and stage.get("phase") == "executing" and not plan_started
            has_run_dir = _has_run_dir(root / RUN_DIR_ROOT / run_id) if stalled_child or name == "staged" else False
            died = in_flight and not (stalled_child and not has_run_dir)
            workerless = name == "staged" and not phased and not plan_started
            if not died and not workerless and not stalled_child:
                continue
            if not died and has_run_dir:
                continue
            if wrd._halted(root, run_id) or wrd._landed(root, run_id):
                continue
            bound = wrd.STAGED_STALE_SECONDS if died and (name == "staged" or phased) else MINTED_DISPATCH_DEADLINE_SECONDS
            if not wrd._stale_at(root, run_id, name, bound, now):
                continue
            if (died or workerless) and run_token.is_live(root, run_id):
                continue
            if _chained_child_active(root, run_id, now, bound):
                continue
            seen = wrd._stamp_epoch(stage.get("last_activity_at"))
            if seen is None:
                seen = wrd._stamp_epoch(stage.get("started_at"))
            age = now - (seen if seen is not None else mtime)
            # invariant: the sweep halts only a run that went silent inside the lookback and carries no marker. A
            # record dir's mtime moves when a pull or checkout touches it, so a run idle for weeks re-entered the
            # window, and its `resumed` marker (with its blocking items) was overwritten (Example-Game-Repo, 84 records).
            if age > MINTED_SWEEP_LOOKBACK_SECONDS or (root / RECORD_DIR_ROOT / run_id / "halted.json").exists():
                continue
            if died:
                cause = (
                    f"died mid-stage: run-stage at {name} with plan started or a phase set and no terminal record; "
                    f"no activity for {int(age)}s (bound {int(bound)}s); cause unknown (no launcher record of the stop). "
                    "Instead: re-fire the ask."
                )
                _halt_minted_without_dispatch(root, run_id, stage.get("session_id"), age, cause=cause, halted=RUN_DIED_MID_STAGE)
                continue
            if workerless:
                cause = (
                    f"staged with no live worker: no activity for {int(age)}s "
                    f"(bound {int(MINTED_DISPATCH_DEADLINE_SECONDS)}s). Instead: re-fire the ask."
                )
                _halt_minted_without_dispatch(root, run_id, stage.get("session_id"), age, cause=cause, halted=STAGED_WITHOUT_WORKER)
                continue
            cause = (
                f"stalled at minted/executing with no run dir: no activity for {int(age)}s "
                f"(bound {int(MINTED_DISPATCH_DEADLINE_SECONDS)}s); the child may never have started or may have stopped. "
                "Instead: re-fire the child's ask."
            )
            _halt_minted_without_dispatch(root, run_id, stage.get("session_id"), age, cause=cause)
        except Exception:  # noqa: BLE001 - one unreadable record never blocks the rest
            continue


def _read_json_file(path: Path) -> dict:
    """The JSON object at `path`; {} when absent, unreadable or not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path: Path, data: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, (json.dumps(data, sort_keys=True) + "\n").encode("utf-8"), preserve_mode=False)


def _gem_session() -> Optional[str]:
    """The live Group EM holder's session id, else None. Never raises."""
    try:
        from coordinator_core.group_em import gem_home

        holder = gem_home.gem_holder()
        session = holder.get("session_id") if holder else None
        return session if isinstance(session, str) and session else None
    except Exception:  # noqa: BLE001 - the owner's notice still stands
        return None


def _notify_never_launched(root: Path, owner: object, run_id: str, age: float, action: str) -> None:
    """One notice to the owning session and, when it differs, one to the live G-EM; the G-EM is noticed with no owner too."""
    sessions = []
    if isinstance(owner, str) and owner:
        sessions.append(owner)
    gem = _gem_session()
    if gem and gem not in sessions:
        sessions.append(gem)
    for session in sessions:
        notice.append_never_launched_notice(str(root), session, run_id, age, action)


def _live_token_for(root: Path, run_id: str, now: float, held: list) -> bool:
    """True when a held run token names `run_id` and shows activity (`abandoned_runs._token_active`)."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    return any(
        rec.get("run_id") == run_id and abandoned_runs._token_active(root, rec, {}, now) for rec in held
    )


_DEFER_PARAMS_GLOB = "defer-params-*.json"
_DEFER_PARAMS_SCAN_CAP = 200
_REEMIT_READY = "ready"
_REEMIT_PENDING = "pending"
_REEMIT_NONE = "none"


def _deferred_params_for(root: Path, run_id: str) -> Optional[dict]:
    """The `dispatch.emit` params a premint deferral spilled for `run_id` (`preminted_run_id` names it), else None.

    Reads at most `_DEFER_PARAMS_SCAN_CAP` spill files, newest first."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    files: list = []
    try:
        for path in (root / RUN_DIR_ROOT).glob(_DEFER_PARAMS_GLOB):
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
    except OSError:
        return None
    files.sort(key=lambda item: item[0], reverse=True)
    for _, path in files[:_DEFER_PARAMS_SCAN_CAP]:
        params = _read_json_file(path)
        if params.get("preminted_run_id") == run_id:
            return params
    return None


def own_unstarted_restart(root: Path, run_id: str, resumed: "Iterable[Optional[str]]") -> bool:
    """True when `run_id` was minted by the launcher of a resume of one of `resumed` and has not been launched.

    A run that stopped before it had a resume record starts over: its launcher mints the new run before the launch, with
    a live token and no `resumed_from`. Counted as somebody else's live run it blocks the very launch it waits for."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if (read_run_stage(root, run_id) or {}).get("stage") != "minted":
        return False
    launcher = (_deferred_params_for(root, run_id) or {}).get("launcher_id")
    return isinstance(launcher, str) and any(rid and launcher.startswith(f"resume-{rid}-") for rid in resumed)


def _default_reemit(root: Path, params: dict) -> dict:
    """Re-run `dispatch.emit` on the spilled params in-process; the keyed `preminted_run_id` adopts the minted id."""
    from coordinator_core.hooks.submit_engine_ask import _default_emit

    return _default_emit(params, root)


def _reemit_never_emitted(
    root: Path, run_id: str, rd: Path, state: dict, reemit: Callable[[Path, dict], dict], fires_left: list, now: float
) -> str:
    """Re-emit a run minted whose emit never ran, from the params its deferral spilled.

    `_REEMIT_READY` once its workflow script exists, `_REEMIT_PENDING` while an emit is in flight or the per-drain
    budget is spent or a failed re-emit is inside its backoff (try again later), `_REEMIT_NONE` when nothing can
    re-emit it (no spill). Never re-runs a delivered emit: a held `emit_scope` answers pending."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, run_stage_section

    script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    attempts = int(state.get("reemit_attempts") or 0)
    params = _deferred_params_for(root, run_id)
    if params is None:
        return _REEMIT_NONE
    if handoff_start.busy(state) or float(state.get("reemit_next_at") or 0.0) > now:
        return _REEMIT_PENDING
    if fires_left[0] <= 0:
        return _REEMIT_PENDING
    fires_left[0] -= 1
    try:
        result = reemit(root, params)
        if isinstance(result, dict) and result.get("status") == "emit_pending":
            return _REEMIT_PENDING
        if not (isinstance(result, dict) and result.get("path") and result.get("ok") is not False):
            detail = result.get("error") or result.get("refusal") or result if isinstance(result, dict) else result
            raise RuntimeError(f"the re-emit returned no script: {str(detail)[:200]}")
        if not script.is_file():
            raise RuntimeError("the re-emit named a script that is not on disk")
    except Exception as exc:  # noqa: BLE001 - typed onto the record; the next drain past the backoff retries
        updated = {
            **state, "reemit_attempts": attempts + 1, "reemit_failed": f"{type(exc).__name__}: {str(exc)[:200]}",
            "reemit_next_at": now + _backoff(attempts + 1),
        }
        outcome = _REEMIT_PENDING
    else:
        updated = {**state, "reemit_attempts": attempts + 1}
        updated.pop("reemit_failed", None)
        updated.pop("reemit_next_at", None)
        outcome = _REEMIT_READY
    # An owner can take the start while the script is being written.
    with run_stage_section(rd):
        if handoff_start.recovery(rd) != state:
            return _REEMIT_PENDING
        _write_json_file(rd / _NEVER_LAUNCHED_FILE, updated)
    return outcome


def _marker_is_settled(marker: dict) -> bool:
    """True when a `halted.json` payload records an accepted EM abandon (current or in its `history`) or a terminal status.

    A halted `abandoned` marker with another reason (a multi-ask child) is not settled and keeps its refire."""
    from coordinator_core.ops.dispatch_emit import halted_run

    return halted_run.payload_is_terminal(marker)


def _close_never_launched(
    root: Path, run_id: str, reason: str, *, bound_sizing: bool, superseded_by: str = "",
    expected_stage: Optional[dict] = None, expected_state: Optional[dict] = None,
) -> bool:
    """Halt `run_id` as `minted_never_launched` (terminal run-stage `halted`); False when the marker could not be written
    or the run's marker already records an accepted abandon or a terminal state (never overwritten).

    A backlog close passes `bound_sizing` False: a marker with no sizing starts no detached resume build."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_hold
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

    rd = record_dir(root, run_id)

    def still_unclaimed() -> None:
        stage = read_run_stage(root, run_id) or {}
        state = handoff_start.recovery(rd)
        if (handoff_start.busy(state) or handoff_start.driver(stage) or run_hold.blocks_launch(root, run_id)
                or stage.get("stage") not in (None, "minted", "halted") or stage.get("warp_run") or "staged_at" in stage
                or (expected_stage is not None and stage != expected_stage)
                or (expected_state is not None and state != expected_state)
                or _marker_is_settled(_read_json_file(rd / halted_run.HALTED_FILE))):
            raise RuntimeError(f"{run_id} is no longer an unclaimed mint")
        if superseded_by:
            _write_json_file(rd / _NEVER_LAUNCHED_FILE, {**state, "superseded_by": superseded_by})

    try:
        halted_run.write_halt_marker(
            rd, halted=MINTED_NEVER_LAUNCHED,
            sizing_rel=halted_run.bound_sizing_rel(root, run_id) if bound_sizing else None,
            reason=reason, before_commit=still_unclaimed,
        )
    except Exception:  # noqa: BLE001 - the next drain retries
        return False
    return True


def _superseded_parent(root: Path, run_id: str) -> str:
    """The `run.json` `resumed_from` / `chain_parent` run whose `halted.json` status is superseded or closed; "" when none. Read-only.

    Such a child's baton work already landed or was closed, so the never-launched sweep must not refire it. A parent
    superseded into `run_id` itself does not count: this mint is the successor that close names."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    link = _read_json_file(record_dir(root, run_id) / "run.json")
    for key in ("resumed_from", "chain_parent"):
        parent = link.get(key)
        if not (isinstance(parent, str) and _SAFE_NAME.match(parent)) or parent == run_id:
            continue
        marker = _read_json_file(record_dir(root, parent) / halted_run.HALTED_FILE)
        if _superseded_into(marker, run_id):
            continue
        if marker.get("status") in (halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED):
            return parent
    return ""


def _never_launched_candidate(root: Path, run_id: str, stage: dict) -> bool:
    """True for a run-stage record at `minted`, or `halted` by `abandoned` / `minted_without_dispatch`, that has
    not passed `staged` and records no warp run."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if stage.get("warp_run") or "staged_at" in stage:
        return False
    if stage.get("stage") not in ("minted", "halted"):
        return False
    marker = _read_json_file(record_dir(root, run_id) / halted_run.HALTED_FILE)
    if _marker_is_settled(marker):
        return False
    if _research_closed_ask(root, run_id):
        return False
    if _superseded_parent(root, run_id):
        return False
    if stage.get("stage") == "minted":
        return True
    return marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") in (
        abandoned_runs.HALTED_KIND,
        MINTED_WITHOUT_DISPATCH,
    )


def _candidate_writes(root: Path, run_id: str) -> tuple:
    """The sizing's plan-spine `writes:` for a minted ask (its `run.json` `sizing_rel`); () when unreadable.

    A minted, never-launched ask has no `manifest.json`, so `run_write_set_full` is empty for it."""
    from coordinator_core.ops.dispatch_emit import sibling_footprint
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session.record_homes import home_dir

    try:
        import yaml

        rel = _read_json_file(record_dir(root, run_id) / "run.json").get("sizing_rel")
        if not isinstance(rel, str) or not rel.strip():
            return ()
        found = contained_path(root / rel.strip(), [Path(home_dir(str(root), "sizings"))])
        if found is None or not found.is_file():
            return ()
        doc = yaml.safe_load(found.read_text(encoding="utf-8"))
        return sibling_footprint.inferred_writes(root, doc) if isinstance(doc, dict) else ()
    except Exception:  # noqa: BLE001 - unknown writes: the candidate is not superseded by overlap
        return ()


def _superseders(root: Path, landed_names: Iterable[str]) -> list:
    """`(run_id, writes, ask_sha256, landed_started_at)` for each live run token and each `landed` run among `landed_names`.

    A live run is not `_predates_halt`, `_run_not_live` or `_stuck_at_minted`; `landed_started_at` is None for it. Never raises."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.dispatch_emit.run_write_set import run_write_set_full

    found: list = []
    try:
        for rec in run_token.live_records(root):
            rid = rec.get("run_id")
            if run_token._predates_halt(root, rec) or _run_not_live(root, rid) or _stuck_at_minted(root, rid):
                continue
            found.append((rid, tuple(run_write_set_full(root, rid, "")[0]), rec.get("ask_sha256"), None))
    except Exception:  # noqa: BLE001 - an unreadable token store supersedes nothing
        pass
    for name in landed_names:
        try:
            other = read_run_stage(root, name)
            if other and other.get("stage") == "landed" and isinstance(other.get("started_at"), str):
                found.append((name, tuple(run_write_set_full(root, name, "")[0]), None, other["started_at"]))
        except Exception:  # noqa: BLE001 - one unreadable record never blocks the rest
            continue
    return found


def _superseding_run(
    root: Path, run_id: str, stage: dict, held: Optional[list] = None, superseders: Optional[list] = None,
) -> Optional[str]:
    """The run that supersedes never-launched ask `run_id`, else None.

    A `run.json` `continued_by` names it outright. Otherwise a live run, or a `landed` run started after the
    candidate, whose write set overlaps the candidate's sizing-spine writes (`_candidate_writes`); a candidate with
    no writes matches by the `ask_sha256` of its own run token. An empty write set on either side never overlaps."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import _writes_overlap
    from coordinator_core.ops.dispatch_emit.requirements_ledger import CONTINUED_BY_FIELD

    successor = _read_json_file(record_dir(root, run_id) / "run.json").get(CONTINUED_BY_FIELD)
    if isinstance(successor, str) and successor and successor != run_id:
        return successor
    writes = _candidate_writes(root, run_id)
    own_hash = next((r.get("ask_sha256") for r in held or [] if r.get("run_id") == run_id and r.get("ask_sha256")), None)
    if not writes and not own_hash:
        return None
    began = stage.get("started_at")
    for rid, other_writes, other_hash, landed_at in superseders or []:
        if rid == run_id:
            continue
        if landed_at is not None and not (isinstance(began, str) and landed_at > began):
            continue
        if writes:
            if other_writes and _writes_overlap(writes, other_writes):
                return rid
        elif other_hash and other_hash == own_hash:
            return rid
    return None


def _entry_header(root: Path, sid: str) -> dict:
    """Header of the minted entry `sid`; {} when it is gone or unreadable."""
    try:
        return record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))[0]
    except (OSError, ValueError):
        return {}


def _release_unless_launched(root: Path, sid: str, run_id: str) -> None:
    """Give the run's booked memory back when its entry shows no launch: neither fired, nor possibly started."""
    header = _entry_header(root, sid)
    if not any(header.get(key) for key in ("fired", "fire_indeterminate", "recovery_launch_claim")):
        auto_resume_gate.release(run_id)


_HAS_WARP_RUN = "it has a warp run"


def _never_to_start(root: Path, run_id: str, now: float, *, retry: Optional[WorkflowRetry] = None,
                    native_handoff: bool = False) -> Optional[str]:
    """The lasting reason why a run still at `minted` is not started by the engine, else None.

    trap: a resume has pinned files in its run folder from the mint on, so a filled folder proves a start only when
    `runner_unproven` cannot show the opposite."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, read_run_stage, record_dir

    if handoff_start.busy(handoff_start.recovery(record_dir(root, run_id))):
        return "it was started already"
    if handoff_start.driver(read_run_stage(root, run_id) or {}):
        return "a driver has taken the start"

    if retry is not None:
        if not warp_live.runner_unproven(root, run_id, now=now, retry=retry):
            return "the submitted workflow may already have started"
    elif warp_live.workflow_refused(root, run_id):
        return auto_resume_gate.REFUSED_CAUSE
    elif (native_handoff or _has_run_dir(root / RUN_DIR_ROOT / run_id)) and not warp_live.runner_unproven(
        root, run_id, now=now, native_handoff=native_handoff
    ):
        return "its run folder holds files and nothing proves that it never ran"
    submission = _read_json_file(root / RUN_DIR_ROOT / run_id / _SUBMISSION)
    if submission.get("stage_only") is True:
        return "it was made without a start"
    stamped = submission.get("spool_id")
    if isinstance(stamped, str) and _SAFE_NAME.match(stamped):
        retired = _entry_header(root, stamped).get("recovery_retired")
        if retired:  # invariant: a start the recovery gate turned down is not made by the sweep instead
            return f"its start was turned down: {retired}"
    return None


def why_not_started(root: Path, run_id: str, now: float, held: Callable[[], list], *,
                    retry: Optional[WorkflowRetry] = None, native_handoff: bool = False) -> Optional[str]:
    """Why `_handle_never_launched` leaves this candidate alone now, else None; `OLD_CAUSE` when only its age bars it. Reads only."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_hold, staged_stall, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, ask_warp_run

    lasting = _never_to_start(root, run_id, now, retry=retry, native_handoff=native_handoff)
    if lasting:
        return lasting
    stamped = _read_json_file(root / RUN_DIR_ROOT / run_id / _SUBMISSION).get("spool_id")
    if isinstance(stamped, str) and os.path.exists(_retry_path(str(root), stamped)):
        return "its spool entry owes the start"
    if ask_warp_run(root, run_id):
        return _HAS_WARP_RUN
    if retry is None and not native_handoff and _live_token_for(root, run_id, now, held()) and not warp_live.runner_unproven(root, run_id, now=now):
        return "its run token is younger than an hour and nothing proves that it never ran"
    if unlanded_ask._hold_state(root, run_id).kind != run_hold.ABSENT:
        return "it is held"
    if staged_stall.fire_progress_epoch(root, run_id) is not None or any(
        r.get("execution_started") is True for _, r in staged_stall.fire_records_for_run(root, run_id)
    ):
        return "a start of it is on record"
    if retry is not None:
        # trap: a user's own repeat can predate the first idle sweep on a fresh installation.
        return auto_resume_gate.held(root)
    return auto_resume_gate.held(root) or auto_resume_gate.barred(root, run_id)


def unstarted_due_at(repo_root: str, now: float) -> Optional[float]:
    """The latest moment at which a run made here and never started came due for `_sweep_minted_never_launched`; None when none has.

    The idle tick asks this in a repo no request reaches. It decides nothing: hold, memory and age checks stay with the sweep.
    Stat and JSON reads only; the watch notes the record root and the next run to come due."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, read_run_stage
    from coordinator_core.warm import idle_watch

    if record.native_owner():
        return None
    root = Path(repo_root)
    base = root / RECORD_DIR_ROOT
    idle_watch.note_path(base)
    latest: Optional[float] = None
    for name, mtime in _dir_listing(base) or ():
        if not (name.startswith(_NEVER_LAUNCHED_PREFIXES) and _SAFE_NAME.match(name)) or now - mtime > MINTED_SWEEP_LOOKBACK_SECONDS:
            continue
        due = mtime + NEVER_LAUNCHED_SECONDS
        try:
            stage = read_run_stage(root, name)
            if not stage or not _never_launched_candidate(root, name, stage):
                continue
            grant = handoff_start.recovery(base / name)
            reminder = handoff_start.notice_at(grant, NEVER_LAUNCHED_SECONDS)
            if reminder is not None:
                due = max(due, reminder)
            elif _never_to_start(root, name, now):
                continue
            else:
                due = max(due, float(grant.get("fire_next_at") or 0.0))
        except Exception:  # noqa: BLE001 - one unreadable record never hides the rest
            continue
        if due > now:
            idle_watch.note_due(due)
        else:
            latest = due if latest is None else max(latest, due)
    return latest


def _handle_never_launched(
    root: Path, run_id: str, stage: dict, now: float, age: float, held: Callable[[], list],
    do_fire: Callable[[Path, str], dict], counts: dict, fires_left: list,
    do_reemit: Callable[[Path, dict], dict] = _default_reemit,
    superseders: Optional[Callable[[], list]] = None,
) -> None:
    """One in-window candidate: stamp a found warp run, else notice and refire (or close when it cannot be refired).

    A run held by `run.hold`, or one a fire already executed (its run-stage can still read `minted`), is left alone.
    While the Claude Code session that asked may still be there, it is told once to start the run; nothing is started."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, ask_warp_run, record_dir, stamp_run_stage_at

    rd = record_dir(root, run_id)
    from coordinator_core.ask_spool import handoff_watch

    proof = handoff_watch.check(root, run_id, stage, now)
    if proof == {}:
        return
    if handoff_start.remind(root, run_id, now, NEVER_LAUNCHED_SECONDS):
        return
    left = why_not_started(root, run_id, now, held, native_handoff=bool(proof))
    if left:
        if left == _HAS_WARP_RUN:
            stamp_run_stage_at(rd, str(stage.get("stage")), warp_run=ask_warp_run(root, run_id))
        return
    owner = stage.get("session_id")
    state = handoff_start.recovery(rd)
    superseded_by = _superseding_run(root, run_id, stage, held(), superseders() if superseders else [])
    if superseded_by:
        reason = (
            f"{MINTED_NEVER_LAUNCHED}: superseded by {superseded_by}, a live or landed run writing the same files; "
            "not refired. Instead: follow that run."
        )
        if _close_never_launched(root, run_id, reason, bound_sizing=True, superseded_by=superseded_by,
                                 expected_stage=stage, expected_state=state):
            counts["never_launched"] += 1
            counts["closed"] += 1
        return
    attempts = int(state.get("fire_attempts") or 0)
    emitted = _REEMIT_NONE
    if not (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file():
        emitted = _reemit_never_emitted(root, run_id, rd, state, do_reemit, fires_left, now)
        if emitted == _REEMIT_PENDING:
            return
        if emitted == _REEMIT_READY:
            _notify_never_launched(root, owner, run_id, age, "reemitted")
            state = _read_json_file(rd / _NEVER_LAUNCHED_FILE)
    if not (root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs").is_file():
        counts["never_launched"] += 1
        reason = (
            f"{MINTED_NEVER_LAUNCHED}: minted {int(age)}s ago (bound {NEVER_LAUNCHED_SECONDS}s) and never launched: no warp run, "
            "no live token, and its workflow script is absent so nothing can re-fire it. Instead: re-submit the ask."
        )
        if _close_never_launched(root, run_id, reason, bound_sizing=True):
            counts["closed"] += 1
            _notify_never_launched(root, owner, run_id, age, "unrefirable")
        return
    if not proof and owner and handoff_watch._may_be_there(root, str(owner)):
        from coordinator_core.ops.workflow_fire.native_route import minted_start_command

        counts["never_launched"] += 1
        if not state.get("told"):
            text = (f"Run {run_id} waits for its session, and the engine does not start it while that session lives. "
                    f"Start it with {minted_start_command(run_id)}.")
            if handoff_start.notify(root, run_id, str(owner), "kept", text):
                _write_json_file(rd / _NEVER_LAUNCHED_FILE, {**state, "told": now})
        return
    if float(state.get("fire_next_at") or 0.0) > now:
        counts["never_launched"] += 1
        return
    if fires_left[0] <= 0:
        return
    if waits_for_quiet_window(state):
        counts["never_launched"] += 1
        return
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, run_stage_section

    if auto_resume_gate.admit(run_id):
        counts["never_launched"] += 1
        return
    reserved = False
    try:
        claim = handoff_start.recovery_claim(state, stage, now)
        with run_stage_section(rd):
            current = read_run_stage(root, run_id)
            # Our successful emit refreshes the activity stamp. Keep every other comparison.
            if emitted == _REEMIT_READY and current and "last_activity_at" in current:
                stage = {**stage, "last_activity_at": current["last_activity_at"]}
            if not current or current != stage or handoff_start.driver(current):
                return
            if handoff_start.recovery(rd) != state or handoff_start.busy(state):
                return
            if handoff_watch.check(root, run_id, current, now, deliver=False) != proof:
                return
            if not _never_launched_candidate(root, run_id, current) or why_not_started(
                root, run_id, now, held, native_handoff=bool(proof)
            ):
                return
            _write_json_file(rd / _NEVER_LAUNCHED_FILE, claim)
            reserved = True
    finally:
        if not reserved:
            auto_resume_gate.release(run_id)
    fires_left[0] -= 1
    counts["never_launched"] += 1
    try:
        handle = (_default_fire(root, run_id, handoff=proof)
                  if proof and do_fire is _default_fire else do_fire(root, run_id))
        if isinstance(handle, dict) and handle.get("state") == "exited" and handle.get("execution_started") is False:
            raise RuntimeError(f"fire {handle.get('fire_id')} exited before execution: {handle.get('startup_log_tail') or ''}"[:300])
    except Exception as exc:  # noqa: BLE001 - typed onto the record; the next drain past the backoff retries
        if type(exc).__name__ != "SpawnIndeterminate":
            auto_resume_gate.release(run_id)
        else:
            state = {**claim, "starting": "unknown"}
        state = {
            **state, "fire_attempts": attempts + 1, "fire_failed": _fire_cause(exc),
            "fire_next_at": now + _backoff(attempts + 1),
        }
        if now - float(state.get("held_noticed_at") or 0.0) >= HELD_NOTICE_PERIOD_S:
            _notify_never_launched(root, owner, run_id, age, "held")
            state["held_noticed_at"] = now
        _finish_recovery(rd, claim, state)
        return

    # A failed notification or ticket cleanup cannot turn a successful spawn into a failed attempt.
    state = {**state, "fired": (handle or {}).get("fire_id") or True, "fire_attempts": attempts + 1}
    state.pop("fire_failed", None)
    state.pop("fire_next_at", None)
    _finish_recovery(rd, claim, state)
    counts["refired"] += 1
    _notify_never_launched(root, owner, run_id, age, "refired")
    if proof:
        handoff_watch.check(root, run_id, stage, now)


def _finish_recovery(rd: Path, claim: dict, result: dict) -> None:
    from contextlib import ExitStack

    from coordinator_core.ops.dispatch_emit.ask_contract import (
        DURABLE_STAGE_LOCK_TIMEOUT, RunStageLockTimeout, run_stage_section,
    )

    with ExitStack() as stack:
        try:
            stack.enter_context(run_stage_section(rd, timeout=DURABLE_STAGE_LOCK_TIMEOUT))
        except RunStageLockTimeout:
            # invariant: only this live recovery can finish its reservation. Other starts, closes,
            # reminders and re-emits all leave it alone for the lifetime of this process.
            if claim.get("starting") != "recovery" or claim.get("pid") != os.getpid():
                raise
        if handoff_start.recovery(rd) == claim:
            _write_json_file(rd / _NEVER_LAUNCHED_FILE, result)


def _close_backlog(root: Path, spool: str, old: list, now: float, held: Callable[[], list], counts: dict) -> None:
    """Close `minted` ask dirs older than `MINTED_SWEEP_LOOKBACK_SECONDS` (their sessions are dead: no notice, no refire).

    invariant: a dir carrying `_NEVER_LAUNCHED_FILE` retry state is never closed by age; it stays on the live handling path.

    At most `NEVER_LAUNCHED_BACKLOG_BATCH` names per drain, from a name-sorted cursor in `_BACKLOG_CURSOR_FILE`; the
    cursor records `done` once it passes the last name, and later drains skip the backlog entirely."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, ask_warp_run, read_run_stage, record_dir, stamp_run_stage_at

    cursor_path = Path(spool) / _BACKLOG_CURSOR_FILE
    cursor = _read_json_file(cursor_path)
    names = sorted(n for n in old if n > str(cursor.get("cursor") or ""))
    batch = names[:NEVER_LAUNCHED_BACKLOG_BATCH]
    for run_id in batch:
        try:
            stage = read_run_stage(root, run_id)
            if not stage or stage.get("stage") != "minted" or stage.get("warp_run") or "staged_at" in stage:
                continue
            if _has_run_dir(root / RUN_DIR_ROOT / run_id):
                continue
            if (record_dir(root, run_id) / _NEVER_LAUNCHED_FILE).exists():
                continue
            warp = ask_warp_run(root, run_id)
            if warp:
                stamp_run_stage_at(record_dir(root, run_id), "minted", warp_run=warp)
                continue
            if _live_token_for(root, run_id, now, held()):
                continue
            reason = (
                f"{MINTED_NEVER_LAUNCHED}: still at stage minted past {MINTED_SWEEP_LOOKBACK_SECONDS // 3600}h with no run, "
                "warp run or live token; closed as abandoned history. Instead: re-submit the ask."
            )
            if _close_never_launched(root, run_id, reason, bound_sizing=False):
                counts["closed"] += 1
        except Exception:  # noqa: BLE001 - one unreadable record never blocks the rest
            continue
    done = len(names) <= NEVER_LAUNCHED_BACKLOG_BATCH
    nxt = {"cursor": batch[-1] if batch else cursor.get("cursor", ""), "done": done}
    if nxt != {"cursor": cursor.get("cursor", ""), "done": bool(cursor.get("done"))}:
        try:
            _write_json_file(cursor_path, nxt)
        except OSError:
            pass


def _sweep_minted_never_launched(
    repo_root: str,
    now: float,
    fire: Optional[Callable[[Path, str], dict]] = None,
    reemit: Optional[Callable[[Path, dict], dict]] = None,
    *, protected_runs: Iterable[str] = (),
) -> dict:
    """Name, notify and refire each ask record dir quiet over `NEVER_LAUNCHED_SECONDS` that never launched; counts `{never_launched, refired, closed}`.

    One scandir of the record root; a run-stage read only for `ask-*` and `warp-*` dirs whose mtime lies between `NEVER_LAUNCHED_SECONDS`
    and `MINTED_SWEEP_LOOKBACK_SECONDS` ago. A candidate is at `minted`, or halted `abandoned` / `minted_without_dispatch`
    (the drain's own halts of an ask no one launched), with no run dir, no warp run (`ask_warp_run`; a found one is stamped
    into its run-stage, not refired) and no live run token. It is noticed (owning session, live G-EM) and refired through
    `fire`, at most `NEVER_LAUNCHED_FIRES_PER_DRAIN` per drain; the attempts live in `_NEVER_LAUNCHED_FILE`. An ask with no
    workflow script is closed `halted`; a failed fire or re-emit is held on the backoff and noticed once per `HELD_NOTICE_PERIOD_S`. `minted` dirs past the lookback are closed by
    `_close_backlog` (only while its cursor is not `done`; a `done` cursor leaves older `warp-*` dirs as they are). Never raises."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, read_run_stage

    root = Path(repo_root)
    counts = {"never_launched": 0, "refired": 0, "closed": 0}
    spool = record.spool_dir(repo_root)
    cursor_done = bool(_read_json_file(Path(spool) / _BACKLOG_CURSOR_FILE).get("done"))
    window: list = []
    old: list = []
    warp_names: list = []
    protected = set(protected_runs)
    listing = _dir_listing(root / RECORD_DIR_ROOT)
    if listing is None:
        return counts
    for name, mtime in listing:
        if not (name.startswith(_NEVER_LAUNCHED_PREFIXES) and _SAFE_NAME.match(name)):
            continue
        age = now - mtime
        if name.startswith("warp-") and age <= MINTED_SWEEP_LOOKBACK_SECONDS:
            warp_names.append(name)
        if name in protected or age < NEVER_LAUNCHED_SECONDS:
            continue
        if age <= MINTED_SWEEP_LOOKBACK_SECONDS or os.path.exists(os.path.join(root / RECORD_DIR_ROOT, name, _NEVER_LAUNCHED_FILE)):
            window.append((name, age))
        elif not cursor_done:
            old.append(name)
    held_cache: list = []

    def held() -> list:
        if not held_cache:
            try:
                held_cache.append(run_token.held_records(root))
            except Exception:  # noqa: BLE001 - an unreadable token store claims nothing
                held_cache.append([])
        return held_cache[0]

    super_cache: list = []

    def superseders() -> list:
        if not super_cache:
            super_cache.append(_superseders(root, warp_names))
        return super_cache[0]

    do_fire = fire or _default_fire
    fires_left = [NEVER_LAUNCHED_FIRES_PER_DRAIN]
    for run_id, age in sorted(window):
        try:
            stage = read_run_stage(root, run_id)
            if stage and stage.get("stage") == "minted" and not (stage.get("warp_run") or "staged_at" in stage):
                parent = _superseded_parent(root, run_id)
                if parent and _close_never_launched(
                    root, run_id, f"{MINTED_NEVER_LAUNCHED}: resumed from {parent}, which is superseded; not refired.", bound_sizing=False
                ):
                    counts["closed"] += 1
                    continue
            if stage and _never_launched_candidate(root, run_id, stage):
                _handle_never_launched(root, run_id, stage, now, age, held, do_fire, counts, fires_left, reemit or _default_reemit, superseders)
        except Exception:  # noqa: BLE001 - one unreadable record never blocks the rest
            continue
    if not cursor_done:
        try:
            _close_backlog(root, spool, old, now, held, counts)
        except Exception:  # noqa: BLE001 - the next drain resumes from the cursor
            pass
    return counts


_REFRESHING: set = set()
_REFRESHING_LOCK = threading.Lock()


def _refresh_commits_in_background(root: str) -> None:
    """Run `held.refresh_commits` on a daemon thread, at most one per repo at a time; never raises."""
    with _REFRESHING_LOCK:
        if root in _REFRESHING:
            return
        _REFRESHING.add(root)

    def work() -> None:
        try:
            from coordinator_core.ask_spool import held

            held.refresh_commits(root)
        except Exception:  # noqa: BLE001 - the next tick refreshes again
            pass
        finally:
            with _REFRESHING_LOCK:
                _REFRESHING.discard(root)

    threading.Thread(target=work, name="held-commit-refresh", daemon=True).start()


def held_tick(repos: Iterable[object], kick: Callable[[Path], None], now: Optional[float] = None) -> bool:
    """One idle-tick pass over each served repo's held and fire-owed entries; True while any exists (a dead-blocker hold excepted).

    Spawns nothing in-thread and writes only a PM flag for a newly dead blocker set; the `commit_landed` cache is refreshed on a background thread. `kick(repo)` is called once per repo
    holding a newly ready entry or a fire retry that is due, and drains it without a session or request. Never raises.

    Contract: a repo whose pass read only unchanged files is not read again before `HELD_REVALIDATE_S` have passed, even
    when its answer rests on state no file shows (a run's owner, an unjudged commit); a changed file runs it at the next
    tick, and so does an owed fire held by a quiet window, whose lapse nothing records."""
    from coordinator_core.ask_spool import held
    from coordinator_core.warm import idle_watch
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held

    if record.native_owner():
        return False
    moment = time.time() if now is None else now

    def one_repo(root: str) -> bool:
        from coordinator_core.ops.dispatch_emit.stranded_wait import _reading

        pinned: list = []
        with _reading() as reading:
            busy = scan_repo(root, pinned)
        if not pinned:
            idle_watch.bound_unknown(reading.paths, moment + HELD_REVALIDATE_S)
        return busy

    def scan_repo(root: str, pinned: list) -> bool:
        busy = False
        entries = [(sid, hd) for sid, hd in held.held_entries(root) if not _foreign_header(root, hd)]
        if held.watch_commits(root, entries):
            _refresh_commits_in_background(root)
        due = False
        for sid, header in entries:
            attempt_at = float(header.get("next_attempt_at") or 0.0)
            if attempt_at > moment:
                idle_watch.note_due(attempt_at)
            if _legacy_held_entry(root, sid, header):
                due = True
                continue
            held.watch_blockers(root, {**header, "spool_id": sid})
            verdict = held.evaluate(root, {**header, "spool_id": sid})
            if verdict != held.DEAD:
                busy = True
                idle_watch.note_busy()
            due = due or (verdict == held.READY and attempt_at <= moment)
        for sid, at in _owed_fires(root).items():
            busy = True
            idle_watch.note_busy()
            if at > moment:
                idle_watch.note_due(at)
                continue
            if _owed_waits(root, sid):
                idle_watch.note_unknown()  # the quiet window is no file this leg can watch
                pinned.append(sid)
            else:
                due = True
        if due:
            kick(Path(root))
            idle_watch.note_unknown()  # the drain may refuse
        return busy

    busy = False
    for repo in repos:
        root = str(repo)
        if automatic_recovery_held(root):
            continue  # every drain of a held repo is refused, so its entries are not read either
        try:
            busy = idle_watch.GATE.run(("held_tick", root), lambda root=root: one_repo(root), moment) or busy
        except Exception:  # noqa: BLE001 - no held-ask failure may escape the idle tick
            continue
    return busy


_PARKED_WARNED: dict[str, int] = {}  # repo root -> parked count last warned, so a parked root logs once per change; unlocked, a race costs one duplicate or missed warning


_NO_COUNTS = {"minted": 0, "skipped": 0, "failed": 0, "notified": 0, "coalesced": 0, "withdrawn": 0}


def run(
    repo_root: str,
    *,
    evaluate: Optional[Evaluate] = None,
    stale_after_s: float = STALE_CLAIM_S,
    now: Optional[float] = None,
    fire: Optional[Callable[[Path, str], dict]] = None,
    reemit: Optional[Callable[[Path, dict], dict]] = None,
) -> dict:
    """Drain every pending entry once, re-listing pending after each batch (at most `_MAX_PASSES` listings) and, after the
    remote failover tail, for a duplicate of a run this drain holds, so a refire spooled mid-drain or during the tail coalesces in that drain; counts `{minted, skipped, failed, notified, coalesced, withdrawn}`.

    `minted` made a new run, `skipped` found its run already minted, `failed` stays pending,
    `coalesced` joined the run another entry of the same sizing or run key holds, `withdrawn`
    was retired as stale (its sizing, plan or run is gone, or the plan's rows all closed) or as
    superseded (a bare ask whose normalized text a live run token already records, any session or age;
    or a sizing/run-keyed entry whose key a live run token holds that this drain did not mint), or as unfireable
    (`_is_unfireable`: refused for a run another session drives, or by the cross-repo gate).
    A drainer killed mid-entry leaves a claim that `stale_after_s` later returns to pending.

    Contract: the whole pass, owed-fire retries included, lists each run-dir root at most once (`wrd.one_listing_per_sweep`);
    only the submit op that mints a pending ask reads the roots afresh."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    if record.native_owner():
        return dict(_NO_COUNTS)
    with wrd.one_listing_per_sweep():
        _reconcile_once_per_drain(Path(repo_root))
        return _run(repo_root, evaluate=evaluate, stale_after_s=stale_after_s, now=now, fire=fire, reemit=reemit)


_LEGACY_ADOPTED_MARK = ".legacy-adopted"


def serve(
    repo_root: str,
    spool_id: Optional[str] = None,
    *,
    cleared: bool = False,
    evaluate: Optional[Evaluate] = None,
    now: Optional[float] = None,
    fire: Optional[Callable[[Path, str], dict]] = None,
    reemit: Optional[Callable[[Path, dict], dict]] = None,
) -> dict:
    """One piece of a drain that the native engine runs, at its order: the entry `spool_id`, pending or minted, as `run` treats
    it, its launch included; without one, what belongs to no entry (the sweeps, remote failover, continuations).

    `cleared` says that the caller judged the entry's blockers; else they are judged here, which raises the PM flag of a dead one.
    The caller frees dead claims, chooses what is due, and runs one piece at a time per spool."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    with record.for_native(), wrd.one_listing_per_sweep():
        if spool_id is None:
            _reconcile_once_per_drain(Path(repo_root))
        return _run(repo_root, evaluate=evaluate, now=now, fire=fire, reemit=reemit, only=spool_id or "", cleared=cleared)


def _held_work(repo_root: str, now: float) -> tuple[dict, dict]:
    """`(run by coalesce key, run by normalized bare-ask hash)` of the entries minted in the last `MINTED_DISPATCH_DEADLINE_SECONDS`
    whose run has not ended: what one long pass remembers, for `serve`, which sees one entry."""
    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash

    root = Path(repo_root)
    by_key: dict = {}
    by_ask: dict = {}
    try:
        with os.scandir(record.spool_dir(repo_root)) as it:
            names = sorted(
                (e.stat().st_mtime, e.path) for e in it
                if e.name.endswith(record.MINTED_SUFFIX) and now - e.stat().st_mtime <= MINTED_DISPATCH_DEADLINE_SECONDS
            )
    except OSError:
        return by_key, by_ask
    for _, path in names:
        try:
            header, payload = record.read_entry(path)
            parsed = json.loads(payload)
            spec = header.get("fire")
            run_id = header.get("run_id")
            if (
                "recovery_event" in header or isinstance(spec, dict) and spec.get("issued_deadline")
                or not isinstance(run_id, str) or _run_not_live(root, run_id)
            ):
                continue
            key = record.coalesce_key(parsed)
            if key:
                by_key.setdefault(key, run_id)
            elif _raw_ask_text(parsed):
                by_ask.setdefault(normalized_ask_hash(_raw_ask_text(parsed)), run_id)
        except Exception:  # noqa: BLE001 - an unreadable entry holds no work
            continue
    return by_key, by_ask


def _unsettled_runs(repo_root: str, owed: dict) -> list:
    """The runs `_reconcile_held_fires` would settle: no sweep may touch them."""
    runs = []
    for sid in owed:
        try:
            header, _ = record.read_entry(record.entry_path(repo_root, sid, record.MINTED_SUFFIX))
        except (OSError, ValueError):
            continue
        if _held_headless(header) and (header.get("fire_indeterminate") or header.get("follow_notice")):
            runs.append(header.get("run_id"))
    return runs


def _reconcile_once_per_drain(root: Path) -> None:
    """Rebuild the run-token pointers from one token listing, and once per checkout move legacy deferred-abandon markers.

    Contract: the legacy move reads the shared record-root listing and leaves `.legacy-adopted` in the marker dir, so it
    runs once per checkout and never on a submit. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import run_pointers, run_token

        run_pointers.reconcile(root, run_token._pointer_lister)
    except Exception:  # noqa: BLE001 - a failed reconcile leaves the pointer dirty for the next drain
        pass
    try:
        from coordinator_core.ops.dispatch_emit import minted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

        home = minted_run._deferred_dir(root)
        if home is None or (home / _LEGACY_ADOPTED_MARK).exists():
            return
        listed = _dir_listing(root / RECORD_DIR_ROOT)
        if listed is None:
            return
        minted_run.adopt_legacy_deferred(root, [name for name, _mtime in listed if _SAFE_NAME.match(name)])
        home.mkdir(parents=True, exist_ok=True)
        (home / _LEGACY_ADOPTED_MARK).write_text("1", encoding="utf-8")
    except Exception:  # noqa: BLE001 - an unrecorded adoption is retried by the next drain
        pass


def _run(
    repo_root: str,
    *,
    evaluate: Optional[Evaluate] = None,
    stale_after_s: float = STALE_CLAIM_S,
    now: Optional[float] = None,
    fire: Optional[Callable[[Path, str], dict]] = None,
    reemit: Optional[Callable[[Path, dict], dict]] = None,
    only: Optional[str] = None,
    cleared: bool = False,
) -> dict:
    """One drain pass; `run` is its public entry and opens the shared listing block around it. `serve` gives `only`: one entry, or "" for none."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    repo_root = str(repo_root)
    root = Path(repo_root)
    counts = dict(_NO_COUNTS)
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import repo_root_is_checkout

    if not repo_root_is_checkout(root):
        parked = record.list_pending(repo_root) if root.is_dir() else []
        if not parked:
            _PARKED_WARNED.pop(repo_root, None)
        if parked and _PARKED_WARNED.get(repo_root) != len(parked):
            _PARKED_WARNED[repo_root] = len(parked)
            logging.getLogger(__name__).warning(
                "ask-spool drain parked %d pending entr%s for %s: repo-root-missing", len(parked),
                "y" if len(parked) == 1 else "ies", repo_root,
            )
        return counts
    if only is None:
        _reclaim_stale(repo_root, stale_after_s, time.time() if now is None else now)
    taken: set = set()
    by_key: dict = {}
    by_ask: dict = {}  # normalized bare-ask hash -> the run this drain holds, so an identical entry joins it
    seen: set = set()
    attempted: set = set()
    recovery_reemits_left = [NEVER_LAUNCHED_FIRES_PER_DRAIN]
    clock = time.time() if now is None else now
    if only:
        by_key, by_ask = _held_work(repo_root, clock)
    if only is None:
        due: Iterable[str] = itertools.chain(_pending_passes(repo_root, seen), _late_duplicates(repo_root, seen, by_key))
    else:
        due = [only] if only else []
    for sid in due:
        if (not cleared and _held_waiting(repo_root, sid, clock)) or _foreign_entry(repo_root, sid):
            continue
        path = record.claim(repo_root, sid)
        if path is None:
            continue
        if record.apply_withdraw_request(repo_root, sid):
            counts["withdrawn"] += 1
            continue
        os.utime(path)
        header: dict = {"spool_id": sid}
        payload = b""
        loaded = False
        entry_withdrawn = False
        why: Optional[str] = None
        superseded: Optional[str] = None
        reheld: Any = None
        reply: dict = {}
        parsed = None
        try:
            header, payload = record.read_entry(path)
            loaded = True
            if header.get("queued") and not header.get("released"):
                header = {**header, "released": True}
                _rewrite(path, header, payload)
            parsed: Any = json.loads(payload)
            if not isinstance(parsed, dict):
                raise ValueError("the spooled payload is not a JSON object")
            if _engine_resume(header, parsed) and (
                automatic_recovery_held(root) or _run_on_hold(root, _recovery_predecessor(parsed), payload, header)
            ):
                record.release(repo_root, sid)
                continue
            if isinstance(parsed.get("continuation"), dict):
                _fire_continuation(repo_root, sid, path, header, payload, parsed["continuation"], counts, attempted, clock)
                continue
            from coordinator_core.ops.workflow_fire import queue_grant

            key = record.coalesce_key(parsed)
            recovered = None
            spec = header.get("fire")
            bound = spec.get("issued_deadline") if isinstance(spec, dict) else None
            scope = json.dumps(bound, sort_keys=True, separators=(",", ":")) if bound else None
            if not queue_grant.issued_spool_verified(
                repo_root, sid, payload, spec if isinstance(spec, dict) else None,
            ):
                why = "issued-deadline-invalid-grant"
            elif isinstance(spec, dict) and "verified_em_route" in spec and spec.get("start", True):
                import hashlib

                route = spec["verified_em_route"]
                principal = spec.get("principal")
                if not (
                    isinstance(route, dict) and route.get("version") == 1
                    and route.get("provider") and route.get("worker_provider", route.get("provider")) == spec.get("backend")
                    and isinstance(principal, dict) and route.get("session_id") == principal.get("session_id")
                    and queue_grant.verify(spec, hashlib.sha256(payload).hexdigest(), repo_root)
                ):
                    why = "routing-unresolved"
            if why is None and bound is not None:
                from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused, parse_issued_deadline

                try:
                    parse_issued_deadline(bound).remaining_ns()
                except DeadlineRefused as exc:
                    why = exc.code
            if why is not None:
                pass
            elif "recovery_event" in header:
                research = _is_research_rerun(parsed)
                if research:
                    from coordinator_core.ops.dispatch_emit import pipeline_run

                    stamped_run = header.get("recovery_minted_run")
                    recovered = stamped_run if pipeline_run.emitted_pipeline_run(root, stamped_run) else None
                else:
                    recovered = _reusable_minted_run(root, header.get("recovery_minted_run"), taken)
                if recovered is None and not research:
                    recovered, _ = _find_run(root, header, parsed.get("tool_use_id"), taken)
                    recovered = recovered or _minted_child_with_own_dir(root, sid, parsed, taken)
                dirless_child = recovered or header.get("run_id")
                if (
                    not research and isinstance(dirless_child, str) and _SAFE_NAME.match(dirless_child)
                    and not os.path.isdir(root / RUN_DIR_ROOT / dirless_child) and not _carries_sizing(parsed)
                ):
                    raise RuntimeError(
                        f"{MINTED_CHILD_NO_RUN_DIR} ({dirless_child}): the recovery payload carries no sizing to recompose it"
                    )
                obstruction = _recovery_gate(root, header, parsed, successor=recovered)
                predecessor = _recovery_predecessor(parsed)
                obstruction = obstruction or _live_sizing_obstruction(root, parsed, {recovered, predecessor} | taken)
                from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

                protected = header.get("fire_indeterminate") or (
                    recovered and (record_dir(root, recovered) / "recovery-launch.jsonl").exists()
                )
                if isinstance(predecessor, str) and predecessor != recovered and not protected:
                    stop = _predecessor_terminal(root, predecessor, float(header.get("spooled_at") or 0), recovered)
                    prior_holds = int(header.get("held_count") or 0)
                    holds = prior_holds + (prior_holds < PREDECESSOR_HOLD_CAP)
                    if stop or (
                        obstruction
                        and obstruction[0] not in _STOP_KINDS
                        and obstruction[0] != HOLD_UNREADABLE_KIND
                        and holds >= PREDECESSOR_HOLD_CAP
                    ):
                        retired = _predecessor_disposition(header, predecessor, holds)
                        _rewrite(path, retired, payload)
                        if not record.withdraw(
                            repo_root, sid, f"predecessor never cleared: {predecessor}", by="drain"
                        )["withdrawn"]:
                            raise RuntimeError("the never-clearing entry could not be withdrawn")
                        _retire_recovery_leftovers(root, parsed, None, clock)
                        _clear_owed_fire(repo_root, sid)
                        _notify_predecessor_retired(repo_root, sid, retired, payload, minted=False)
                        counts["withdrawn"] += 1
                        continue
                if obstruction and (obstruction[0] not in _STOP_KINDS or protected):
                    prior = int(header.get("held_count") or 0)
                    holds = min(prior + 1, PREDECESSOR_HOLD_CAP)
                    ceiling = FIRE_RETRY_MAX_S if obstruction[0] in _SHORT_BACKOFF_KINDS else PREDECESSOR_BACKOFF_MAX_S
                    _rewrite(path, _held_notice(repo_root, sid, {
                        **header, "held_count": prior if obstruction[0] == HOLD_UNREADABLE_KIND else holds, "next_attempt_at": clock + _backoff(holds, ceiling),
                        "recovery_wait": {"owner": obstruction[1], "cause": obstruction[0]},
                    }, payload, f"{obstruction[0]}: {obstruction[1]}", clock), payload)
                    record.release(repo_root, sid)
                    continue
                why = obstruction[1] if obstruction else None
            elif _legacy_recovery(header, parsed):
                why = "legacy entry requires fresh recovery evidence"
            else:
                why = _stale_reason(root, key) if key else None
            if why:
                if not record.withdraw(repo_root, sid, "stale: " + why, by="drain")["withdrawn"]:
                    raise RuntimeError("the stale entry could not be withdrawn")
                entry_withdrawn = True
                if why.startswith("issued-deadline-"):
                    _revoke_grant(header)
                    _notify(repo_root, header, {"status": "withdrawn", "reason": "stale: " + why})
            else:
                ask_hash = None
                if not key and _raw_ask_text(parsed):
                    from coordinator_core.ops.dispatch_emit.extant_work import normalized_ask_hash

                    ask_hash = normalized_ask_hash(_raw_ask_text(parsed))
                scoped_key = (scope, key) if scope is not None and key else key
                scoped_ask = (scope, ask_hash) if scope is not None and ask_hash else ask_hash
                run_id = recovered if "recovery_event" in header else (by_key.get(scoped_key) if key else by_ask.get(scoped_ask))
                coalesced = recovered is None and run_id is not None
                if run_id is None:
                    if "recovery_event" not in header:
                        run_id, coalesced = _find_run(
                            root, header, parsed.get("tool_use_id"), taken, key, None if key else _raw_ask_text(parsed),
                            exact_spool=scope is not None,
                        )
                        if only and _gave_up_dead_mint(root, run_id):
                            run_id, coalesced = None, False
                if scope is None and key and coalesced and key not in by_key:
                    superseded = _live_token_run(root, key, set())
                elif scope is None and run_id is None and not key and _raw_ask_text(parsed):
                    superseded = _any_ask_run(root, _raw_ask_text(parsed))
                if superseded and (
                    _is_own_run(root, sid, header, superseded)
                    or _run_not_live(root, superseded)
                    or _unlaunched_run(root, superseded)
                ):
                    superseded = None
                if superseded and _run_at_minted(root, superseded):
                    run_id, coalesced, superseded = superseded, True, None
                if superseded:
                    if not record.withdraw(
                        repo_root, sid, f"superseded by {superseded}", by="drain", superseded_by=superseded
                    )["withdrawn"]:
                        raise RuntimeError("the superseded entry could not be withdrawn")
                    entry_withdrawn = True
                minted_now = run_id is None
                if run_id is None and superseded is None and record.apply_withdraw_request(repo_root, sid):
                    why = "withdrawn on request"
                    entry_withdrawn = True
                if run_id is None and superseded is None and why is None and "recovery_event" in header and _is_research_rerun(parsed):
                    from coordinator_core.ops.dispatch_emit import research_resume

                    try:
                        run_id, header = _mint_research_rerun(root, path, header, payload, parsed)
                    except research_resume.RerunRefused as exc:
                        if exc.transient and int(header.get("attempts") or 0) + 1 < RERUN_TRIES:
                            raise
                        # No notice here: the sweep reads the withdraw reason and tells the owner.
                        if not record.withdraw(repo_root, sid, exc.reason, by="drain")["withdrawn"]:
                            raise RuntimeError("the refused re-run entry could not be withdrawn") from exc
                        counts["withdrawn"] += 1
                        continue
                if run_id is None and superseded is None and why is None:
                    from coordinator_core.ask_spool import held
                    from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused

                    try:
                        with held.releasing(repo_root, sid) as release:
                            try:
                                run_id = _mint(root, header, parsed, evaluate, taken, reply if header.get("queued") else None,
                                               payload_bytes=payload)
                                header = _stamp_recovery_mint(path, header, payload, run_id)
                            except _Refused as refused_exc:
                                if "issued-deadline-" in str(refused_exc):
                                    match_code = next(
                                        (tok.strip("().:,") for tok in str(refused_exc).split() if "issued-deadline-" in tok),
                                        "issued-deadline-expired",
                                    )
                                    raise DeadlineRefused(match_code.removeprefix("issued-deadline-")) from refused_exc
                                if release.blockers is None:
                                    raise
                        if release.blockers is not None:
                            _rehold(repo_root, sid, path, header, payload, release)
                            reheld = release
                    except DeadlineRefused as exc:
                        why = exc.code
                        if not record.withdraw(repo_root, sid, "stale: " + why, by="drain")["withdrawn"]:
                            raise RuntimeError("the stale entry could not be withdrawn") from exc
                        entry_withdrawn = True
                        _revoke_grant(header)
                        _notify(repo_root, header, {"status": "withdrawn", "reason": "stale: " + why})
                if why is None and superseded is None and "recovery_event" in header and _is_research_rerun(parsed):
                    # A re-run emits into the origin's scratch folder, so it may have no run dir of its own.
                    reply.update(_complete_research_mint(root, parsed, run_id))
                elif reheld is None and why is None and superseded is None and not os.path.isdir(root / RUN_DIR_ROOT / run_id):
                    if "recovery_event" in header:
                        if run_id == _reusable_minted_run(root, header.get("recovery_minted_run"), taken):
                            rd = record_dir(root, run_id)
                            state = _read_json_file(rd / _NEVER_LAUNCHED_FILE)
                            emitted = _reemit_never_emitted(
                                root, run_id, rd, state, reemit or _default_reemit, recovery_reemits_left, clock,
                            )
                            if emitted == _REEMIT_PENDING:
                                raise RuntimeError(f"recovery re-emit pending for {run_id}")
                        else:
                            run_id = _mint(root, header, parsed, evaluate, taken, reply if header.get("queued") else None,
                                           payload_bytes=payload)
                            header = _stamp_recovery_mint(path, header, payload, run_id)
                        if not os.path.isdir(root / RUN_DIR_ROOT / run_id):
                            raise RuntimeError(
                                f"{MINTED_CHILD_NO_RUN_DIR} ({run_id}): recomposing it left no run dir; a launcher or "
                                "deferred submission starts only inside a session"
                            )
                    elif only and _emitted_after_all(root, run_id, reemit or _default_reemit, recovery_reemits_left, clock):
                        header = {**header, "minted_here": True}  # its dead emitter was to launch it: the engine fires it
                    else:
                        raise RuntimeError(
                            f"run {run_id} {_NO_RUN_DIR}: a launcher or deferred submission starts only inside a session; "
                            "re-submit it from one"
                        )
        except Exception as exc:  # BaseException (a kill) leaves the claim for the stale reclaim
            withdrawn_before = counts["withdrawn"]
            try:
                _fail(repo_root, sid, path, header, payload, f"{type(exc).__name__}: {exc}", counts, loaded, clock)
            finally:
                if "recovery_event" in header and parsed is not None:
                    withdrawn = entry_withdrawn or counts["withdrawn"] > withdrawn_before
                    keep = None if withdrawn else header.get("recovery_minted_run")
                    _retire_recovery_leftovers(root, parsed, keep, clock)
            continue
        if reheld is not None:
            continue
        if why or superseded:
            if "recovery_event" in header:
                _retire_recovery_leftovers(root, parsed, None, clock)
            counts["withdrawn"] += 1
            _revoke_grant(header)
            fields = {"status": "withdrawn", "reason": why if why == "withdrawn on request" else "stale: " + why} if why else {
                "status": "withdrawn", "reason": "superseded", "run_id": superseded,
            }
            if superseded and notice.run_disposition(repo_root, superseded) == "minted":
                fields["unstarted"] = True  # the withdrawn spool was the run's only starter: the notice names the start route
            if _notify(repo_root, _addressed_to_reader(repo_root, header, payload), fields):
                counts["notified"] += 1
            continue
        if "recovery_event" in header and not coalesced:
            _retire_recovery_leftovers(root, parsed, run_id, clock)
        if key and scoped_key not in by_key:
            by_key[scoped_key] = run_id
        elif ask_hash and scoped_ask not in by_ask:
            by_ask[scoped_ask] = run_id
        stamped = {**header, "run_id": run_id, "minted_at": time.time()}
        if (
            minted_now or "recovery_event" in header
            or _unlaunched_spool_run(root, sid, header, run_id, (parsed or {}).get("tool_use_id"))
        ) and not coalesced:
            spec = header.get("fire") if isinstance(header.get("fire"), dict) else {}
            stamped.update(reply)
            if spec.get("start") is not False:
                stamped["minted_here"] = True  # no session holds a launcher: the engine fires it (`_fire_minted`)
                launcher = None if minted_now or "recovery_event" in header else _parent_launcher(root, header, run_id)
                if launcher:
                    stamped["script_path"] = launcher
                if stamped.get("queued") or _minted_script(root, stamped, run_id).is_file():
                    _owe_fire(repo_root, sid, 0.0)
        if coalesced:
            stamped["coalesced_into"] = run_id
            if _orphaned_door_run(root, sid, header, run_id):
                stamped["minted_here"] = True  # the spooler holds no launcher for its own coalesced run: the engine fires it
                if stamped.get("queued") or _minted_script(root, stamped, run_id).is_file():
                    _owe_fire(repo_root, sid, 0.0)
        else:
            taken.add(run_id)
            fire_spec = header.get("fire")
            _stamp(root, run_id, sid, stage_only=isinstance(fire_spec, dict) and fire_spec.get("start") is False)
        if stamped.get("minted_here") and isinstance(stamped.get("fire"), dict):
            from coordinator_core.ops.workflow_fire import queue_grant

            queue_grant.bind(
                str(stamped["fire"].get("token") or ""), run_id, stamped.get("script_path"), stamped.get("sha256"),
                stamped.get("fire_args"),
            )
        try:
            _rewrite(path, stamped, payload)
        except OSError:
            pass
        fields = {"status": "coalesced" if coalesced else "minted", "run_id": run_id}
        if stamped.get("minted_here") and stamped.get("queued"):
            fields["status"] = "queued"
        elif (minted_now or (coalesced and not stamped.get("minted_here") and _unlaunched_run(root, run_id))) and notice.run_disposition(repo_root, run_id, sid) in (None, "minted"):
            fields["unstarted"] = True  # minted here, so no session holds a launcher for it; a terminal run has nothing to start
        if _notify(repo_root, header, fields):
            counts["notified"] += 1
        record.mark_minted(repo_root, sid)
        counts["coalesced" if coalesced else "minted" if minted_now else "skipped"] += 1
    if record.native_owner():  # it took over during this pass
        return counts
    sweep_now = time.time() if now is None else now
    owed = _owed_fires(repo_root)
    if only:
        owed = {sid: at for sid, at in owed.items() if sid == only}
        _fire_minted(repo_root, fire, sweep_now, owed, _reconcile_held_fires(root, owed, sweep_now), only)
        return counts
    if only == "":
        _drain_remote_failover(root)
        handled = dict(enumerate(_unsettled_runs(repo_root, owed)))
    else:
        handled = _reconcile_held_fires(root, owed, sweep_now)
    from coordinator_core.ops import warp_run_deliverable as wrd

    with wrd.one_listing_per_sweep():
        _sweep_minted_without_dispatch(repo_root, sweep_now)
        _sweep_stalled_launcher_children(repo_root, sweep_now)
        swept = _sweep_minted_never_launched(repo_root, sweep_now, fire, reemit, protected_runs=handled.values())
    if swept["never_launched"] or swept["closed"]:
        counts.update(swept)
    if only is None:
        _fire_minted(repo_root, fire, sweep_now, owed, handled)
    _sweep_continuations(repo_root, sweep_now, counts, attempted)
    return counts

