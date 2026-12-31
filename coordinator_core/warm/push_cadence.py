"""coordinator_core.warm.push_cadence -- the bounded push cadence that
replaces the per-commit detached push.

Spec backlink: docs/plans/2026-08-30-who-pushes-and-when.md § C4

WHAT THIS REPLACES. `git_native`'s commit path used to spawn a fresh
`python.exe` per commit (`hooks/auto_push.py::_detach_and_run`) to push the
commit it just made. That per-commit detach is what C6/C7 delete; this
module is the named, bounded guarantee that makes deleting it safe -- every
commit still reaches the remote, just on a 600s cadence instead of
immediately.

HOST: the warm engine's existing idle watchdog thread
(`warm.server._ServerContext._idle_watchdog_loop`), already polling every
`warm.server._IDLE_WATCHDOG_POLL_SECS` (5.0s) independent of the accept
loop. `on_idle_tick` is a counter on that EXISTING tick -- not a second
thread, not a job queue. `PUSH_CADENCE_INTERVAL_SECS` (600) is strictly
under `warm.idle.DEFAULT_IDLE_MINUTES` (15 * 60 = 900s) so the cadence
always gets at least one shot before the server would otherwise demote.

THE PUSH RUNS DETACHED (DR-329, docs/decisions/DR-329-push-runs-on-a-
cadence-not-on-every-commit.md). The sweep runs inline on the watchdog
thread but only reads and launches: `_sweep_one` reads the repo's job file
(`push_background.read_push_job`) and starts at most one detached
`push_background` child per sweep, which serves each repo on its own thread and whose attempts run for at least
`CADENCE_PUSH_ATTEMPT_BUDGET_SECS` with retry and backoff. A job record maps
to a result: pushed and failed are consumed once, queued (a timeout, last
stderr logged as `sweep-queued`) relaunches next sweep, and a live job is
`in_flight`. A failed job whose local-only commits all duplicate upstream ones
is `behind`. Only a definitive reject ("failed") feeds the PUSH FAILING
streak; queued and in_flight never do. A record bound to another HEAD sha is
stale and read as absent. The per-repo sweep lock guards the read-and-launch
step only.

THE REPO SET is derived from what THIS server has actually served -- never
a disk scan, never a hardcoded path. `warm.server._ServerContext` records
each request's envelope-carried repo root (`ipc.resolve_request_repo`) as
it is served; `on_idle_tick`'s `served_repos` callable is that recorded
set. A server that has served zero requests for repo R never sweeps R --
safe only because a server's own final sweep (the exit-path leg wired via
`set_final_sweep_hook`/`warm.lifecycle._run_tail`) fires on every exit,
including superseded-generation retirement, so the predecessor's
unpushed-at-handoff state is swept before the predecessor actually exits.

THE FOREIGN-DELIVERY SET is the second repo set: `(root, branch)` pairs
registered by `note_foreign_delivery` (a `memo.send` delivery landed on a
receiver's day branch). `sweep_repos` pushes each named branch after the served
set, within the same deadline, through `_push_foreign` -- never HEAD's branch,
never `main` (`branch_gate`). A pair stays until its remote-tracking ref equals
the local sha. Named residual: a `memo.send` served cold registers in a process
with no idle tick, so its push waits for a later send from a warm server -- the
same accepted-exposure class as the linked-worktree note below.

SWEEP COST BUDGET. Every ahead repo per tick, concurrently. All admitted
pushes start together, so the sweep's occupancy is the LARGEST admitted
ceiling, never the sum, and spawn count and process time equal the serial
design pushing the same repos. Each repo's own push is bounded by
`push_with_retry`'s ladder deadline, which is that repo's resolved ceiling
(`push_ceiling.resolve_push_ceiling`, default `CADENCE_PUSH_RETRY_BUDGET_SECS`,
at most `PUSH_CEILING_MAX_SECS`). At most one repo whose ceiling exceeds the
default is admitted per idle tick (the exit sweep declines it); the rest wait
for the next tick, where longest-since-pushed ordering puts them first. A repo
with nothing outstanding costs ~0 and is never admitted. Because a default
ceiling is at most `SWEEP_TOTAL_CEILING_SECS`, that constant remains the
enforced worst-case bound on the sweep's own occupancy -- one wedged repo
cannot make the sweep itself the next unbounded-shutdown-hang class this
plan exists to retire. `EXIT_SWEEP_CEILING_SECS` is tighter than the
idle-tick ceiling: an
unbounded exit-path sweep directly lengthens warm-restart latency
(`lifecycle.begin_shutdown`'s docstring -- a same-token successor cannot
bind until the whole shutdown sequence completes), where the idle-tick
sweep merely delays the NEXT tick by the same amount, against a
900s-default idle deadline it cannot itself extend (`should_demote` is
evaluated before this module ever runs, never after).

THE SWEEP'S UNIT is the served WORKTREE ROOT, not the git COMMON dir --
`push_outstanding` resolves HEAD off the worktree, matching every other
cadence-surface caller. A commit made in a linked worktree this server has
never itself served sits outside the bound with no signal; this is an
accepted exposure (named here, not closed by this module), the same shape
as the pre-existing "uncommitted work" and "~10 minutes of committed work"
accepts this plan already carries.

CONCURRENT SWEEPS ACROSS RESIDENT GENERATIONS. `warm.idle`'s own docstring
records three resident generations off one publish inside one observed
hour; every one of them derives repo R into its own served set and sweeps
it on its own 600s tick, so two sweeps can race `push_outstanding` on one
shared branch. `_acquire_sweep_lock`/`_release_sweep_lock` serialize via a
per-repo lockfile in the git COMMON dir (shared across every worktree and
every resident generation of this engine) with PID-liveness-checked
stale-holder takeover, mirroring the idiom `coordinator_core.session.
day_branch_cut_lock` already uses for an unrelated tree-wide mutex -- NOT
the auto_push pending-record holder claim, which this plan removes the
only writer of (`_write_pending_record` is reachable only from
`_hold_window`, itself reachable only from `auto_push.main()`) and must
not be resurrected as an arbitration mechanism. A second concurrent
sweeper DECLINES (returns without pushing) rather than racing.

FEEDS THE FAILURE DETECTOR. `push_with_retry`/`push_outstanding` never call
`auto_push.log_failure` -- that file's only two writers sit on the path
C6/C7 delete, and the Stop-time push-failure detector
(`runtime-tripwire-em-check.py::_check_push_failures`, coordinator-content-repo) reads
`.git/push-failures.log` written only by `log_failure`. A declined/failed
sweep push records a row through `log_failure` directly so the detector
does not go quiet on exactly the failures the cadence now owns.

DOES NOT DRAIN. This module used to call `drain_pending_push(repo_root)`
ahead of `push_outstanding` on every swept repo, "for free" call site
reasoning that no longer holds: `drain_pending_push`'s only production
writer, `_write_pending_record`, is reachable only from `_hold_window`,
which C8 gravestoned -- so the record it would drain is never written on
any surviving path (review: overengineering-reviewer, Finding 3,
2026-08-30). `push_outstanding`'s own outstanding-work decision does not
depend on the drain either way (it compares HEAD to the upstream ref
directly), so removing the call changes nothing this module's own bound
relies on. The pending-record subsystem itself -- `_write_pending_record`,
`drain_pending_push`, and the `workday.drain_pending_push` op -- was
gravestoned in this same follow-on pass (docs/plans/2026-08-30-who-pushes-
and-when.md C2/C8); only the read primitives (`_read_pending_record`,
`_pending_record_path`, `_record_is_stale`) survive, restored for
`orientation/regenerate_cache.py::emit_auto_push_health`.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

from coordinator_core.git.commit import PUSH_DUE_MARKER
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_state import head_branch, head_sha
from coordinator_core.git.git_objects import cas_ref
from coordinator_core.git.git_objects import read_ref_loose_or_packed as _ref_sha
from coordinator_core.git.run import run_git
from coordinator_core.hooks.auto_push import branch_gate, log_failure
from coordinator_core.ops.ceremony.git_native import push_refspec
from coordinator_core.ops.ceremony.push import (
    CADENCE_PUSH_RETRY_BUDGET_SECS,
    PUSH_JOB_LAUNCH_GRACE_SECS,
    config_text_blocks_push,
)
from coordinator_core.ops.ceremony.push_ceiling import (
    PUSH_CEILING_MAX_SECS,
    resolve_push_ceiling,
)
from coordinator_core.ops.fleet._memo_resolver import RegistryReadError, read_registry_repos
from coordinator_core.ops.push_outstanding import (
    owned_push_remote,
    push_outstanding,
    resolve_push_remote,
)
from coordinator_core.push_hold import read_compile_hold, read_hold
from coordinator_core.session.day_branch_cut_lock import record_is_stale
from coordinator_core.warm import engine_converge, telemetry
from coordinator_core.warm.push_background import (
    JOB_FILE,
    LAUNCH_FAILED,
    STATE_FAILED,
    STATE_LAUNCHING,
    STATE_PUSHED,
    STATE_RUNNING,
    job_pid_alive,
    launch_push_job,
    one_process,
    read_push_job,
)
from coordinator_core.warm.push_sweep_order import (
    is_ahead,
    no_upstream_and_no_new_commits,
    since_pushed_key,
)

try:
    from coordinator_core.machine_profile import machine_profile
except ImportError:  # pragma: no cover
    def machine_profile() -> str:
        return "author"

__all__ = [
    "PUSH_CADENCE_INTERVAL_SECS",
    "SWEEP_TOTAL_CEILING_SECS",
    "EXIT_SWEEP_CEILING_SECS",
    "ServedReposFn",
    "on_idle_tick",
    "sweep_repos",
    "registry_sweep_repos",
    "note_foreign_delivery",
    "foreign_deliveries",
    "note_commit",
    "take_due_repos",
    "is_retrying_branch",
    "DUE_SWEEP_MIN_GAP_SECS",
    "reset_cadence_for_test",
]

#: Strictly under `warm.idle.DEFAULT_IDLE_MINUTES * 60` (900s) -- see module
#: docstring's HOST section for why that ordering matters.
PUSH_CADENCE_INTERVAL_SECS = 600.0

#: The idle-tick sweep's own ceiling (DR-401, 2026-09-01, re-derived a
#: SECOND time same-day after an EM ruling reversed the first re-derivation
#: below -- see DR-401's amended "Ripple" section for the full history).
#: `CADENCE_PUSH_RETRY_BUDGET_SECS` (16.0) is the floor a single push needs
#: to clear reliably; this adds 2.0s on top, covering the sweep's own
#: per-repo overhead beyond the push itself -- one extra git spawn for
#: `head_branch` inside `_feed_failure_detector` (DR-344's `git --version`
#: benchmark puts a bare spawn at ~25ms, so 2.0s is generous headroom) plus
#: the sweep lock's file I/O. Every ahead repo is pushed in the same tick,
#: concurrently, so this number bounds the sweep's occupancy (the largest
#: admitted ceiling, never the sum) and stays at 18.0 -- raising it to
#: N x 16.0 would multiply the watchdog's occupancy, the 34.0s shape DR-401
#: refused. A repo with nothing outstanding costs ~0 and is never admitted.
SWEEP_TOTAL_CEILING_SECS = 18.0

#: The exit-path sweep's ceiling is tighter than the idle-tick one -- an
#: unbounded exit sweep directly lengthens warm-restart latency (module
#: docstring's SWEEP COST BUDGET section: a same-token successor cannot
#: bind until the whole shutdown sequence completes). Re-derived (DR-401,
#: 2026-09-01, second re-derivation) for the same occupancy bound:
#: `CADENCE_PUSH_RETRY_BUDGET_SECS` (16.0) plus 1.0s -- half the overhead
#: margin `SWEEP_TOTAL_CEILING_SECS` carries, kept tighter on purpose
#: (exit-path latency is the more sensitive of the two per this module's
#: own SWEEP COST BUDGET reasoning) while still leaving enough room to
#: admit the one repo the exit sweep exists to serve (the predecessor's
#: unpushed-at-handoff state, module docstring's THE REPO SET section) --
#: a ceiling at or below 16.0 would refuse it outright, the same floor
#: violation this whole record exists to fix. Strictly under
#: `SWEEP_TOTAL_CEILING_SECS` (18.0).
EXIT_SWEEP_CEILING_SECS = 17.0

#: A zero-arg callable returning the repos (worktree roots) this server has
#: actually served, in the order first served. `on_idle_tick`'s caller
#: (`warm.server._ServerContext`) binds this to a live read of its own
#: recorded set, never a snapshot taken at boot.
ServedReposFn = Callable[[], Iterable[Union[str, Path]]]

_cadence_lock = threading.Lock()
_last_sweep_monotonic: Optional[float] = None
#: `(root, branch)` pairs `note_foreign_delivery` registered, insertion-ordered,
#: each mapped to its consecutive rejected-push count. Guarded by `_cadence_lock`.
_foreign_deliveries: "dict[tuple[Path, str], int]" = {}

#: Consecutive rejected pushes after which a pair is dropped. A rejection that
#: will not self-heal (non-fast-forward, auth) must not cost a push every tick
#: forever; every rejection is still logged for the push-failure detector.
FOREIGN_PUSH_MAX_REJECTS = 3

#: Repos `note_commit` flagged since their last sweep visit; the visit lifts
#: their failure backoff and clears the mark. Marks only -- the push still
#: happens on the cadence (DR-329). Guarded by `_cadence_lock`.
_due_repos: "set[Path]" = set()

#: A due repo is not swept by the due arm again within this gap of its last sweep.
DUE_SWEEP_MIN_GAP_SECS = 15.0

#: Sweep clock reading of each repo's last sweep. Guarded by `_cadence_lock`.
_due_swept_at: "dict[Path, float]" = {}

#: HEAD sha each repo showed at the last `mark_moved_heads` scan, and that scan's clock reading
#: (a one-element list so the reset and scan share one guarded cell). Guarded by `_cadence_lock`.
_seen_heads: "dict[Path, Optional[str]]" = {}
_heads_scanned_at: "list[Optional[float]]" = [None]

#: Per-repo push-failure backoff: `[consecutive_failed_sweeps, sweeps_left_to_skip]`.
#: Without it a repo that fails every tick is re-pushed every tick and logs a
#: `push-failures.log` row each time. Guarded by `_cadence_lock`.
_backoff: "dict[Path, list[int]]" = {}

#: A repo that failed N consecutive sweeps is skipped for `2**(N-1)` sweeps
#: (1, 2, 4, 8), capped here -- 8 ticks is ~80 minutes at the 600s cadence.
BACKOFF_MAX_SKIP_SWEEPS = 8

#: Last retire visit per repo (sweep clock). One remote round trip per repo per interval,
#: not per 600s tick. Guarded by `_cadence_lock`.
_publish_retired_at: "dict[Path, float]" = {}
PUBLISH_RETIRE_INTERVAL_SECS = 6 * 3600.0
#: Whole-call budget for one repo's retire (ls-remote, ancestry, one delete push), and the
#: least remaining sweep time worth starting it with.
PUBLISH_RETIRE_BUDGET_SECS = 10.0
PUBLISH_RETIRE_MIN_BUDGET_SECS = 3.0

_SWEEP_LOCK_NAME = "coordinator-push-cadence-sweep.json"
#: Headroom over the longest per-repo ladder deadline any repo can resolve to
#: (`PUSH_CEILING_MAX_SECS`) -- a live long push is never mistaken for stale.
_SWEEP_LOCK_HOLD_SECS = PUSH_CEILING_MAX_SECS + 10.0


def reset_cadence_for_test() -> None:
    """Test-only: clear the module-level cadence clock. Never called by
    production code -- a real server ticks continuously for its whole life
    and never wants to "forget" the last sweep time.
    """
    global _last_sweep_monotonic
    with _cadence_lock:
        _last_sweep_monotonic = None
        _foreign_deliveries.clear()
        _due_repos.clear()
        _due_swept_at.clear()
        _seen_heads.clear()
        _heads_scanned_at[0] = None
        _backoff.clear()
        _publish_retired_at.clear()


def _sweep_due(*, clock: Callable[[], float], interval_secs: float) -> bool:
    """True once every `interval_secs` -- the counter-on-an-existing-tick this
    module's docstring names. The first tick after boot or a test reset only
    seeds the clock and returns False, so an idle engine spawns nothing until
    one full interval has passed. Trade: work a predecessor's exit sweep
    could not reach waits up to one interval; it is publish-class work
    outside the process bar, and a generation shorter than one interval
    relies on its exit sweep alone.
    """
    global _last_sweep_monotonic
    now = clock()
    with _cadence_lock:
        last = _last_sweep_monotonic
        if last is None:
            _last_sweep_monotonic = now
            return False
        if now - last < interval_secs:
            return False
        _last_sweep_monotonic = now
        return True


# ---------------------------------------------------------------------------
# Per-repo sweep lock -- serializes concurrent sweeps across resident
# generations sharing one git common dir. See module docstring's
# CONCURRENT SWEEPS section.
# ---------------------------------------------------------------------------


def _sweep_lock_path(repo_root: Union[str, Path]) -> Path:
    return resolve_git_common_dir(repo_root) / _SWEEP_LOCK_NAME


def _try_create_sweep_lock(path: Path, payload: dict) -> bool:
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except OSError:
        return False
    try:
        os.write(fd, json.dumps(payload).encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _read_sweep_lock(path: Path) -> Optional[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _acquire_sweep_lock(
    repo_root: Union[str, Path], *, now: Optional[float] = None, pid: Optional[int] = None
) -> bool:
    """True iff this process now owns the sweep lock for `repo_root` -- a
    second concurrent sweeper (any resident generation) sees an unexpired
    record here and declines (returns False) rather than racing
    `push_outstanding` on the same branch.
    """
    now = time.time() if now is None else now
    pid = os.getpid() if pid is None else pid
    path = _sweep_lock_path(repo_root)
    payload = {"holder_pid": pid, "hold_until": now + _SWEEP_LOCK_HOLD_SECS}

    if _try_create_sweep_lock(path, payload):
        return True

    record = _read_sweep_lock(path)
    if record is None or record_is_stale(record, now):
        try:
            path.unlink()
        except OSError:
            pass
        return _try_create_sweep_lock(path, payload)
    return False


def _release_sweep_lock(repo_root: Union[str, Path], *, pid: Optional[int] = None) -> None:
    """Best-effort release -- never raises, and never releases a foreign
    holder's record (a stale-but-foreign record is left for the next
    acquirer's own takeover check, not unlinked here).

    Reading the record and then
    unlinking BY PATH is check-then-act: if this holder's own hold window
    has already run past `_SWEEP_LOCK_HOLD_SECS` + the stale grace
    `day_branch_cut_lock.record_is_stale` applies
    (this process overran its own generous budget) a peer can have already
    declared this record stale, `unlink()`ed it, and recreated it as its
    own live lock between the read below and this function's `unlink()` --
    which would then delete the PEER's live lock by path, not by identity.
    `os.stat`+`st_ino`/`st_dev` on the path immediately before unlinking
    closes that window down to the syscall gap between the two calls
    (irreducible without a platform-level atomic compare-and-delete):
    a peer's takeover always creates a NEW inode, so a mismatch here means
    "someone else already owns this path" and is treated exactly like a
    foreign holder_pid -- leave it alone.
    """
    pid = os.getpid() if pid is None else pid
    path = _sweep_lock_path(repo_root)
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        data = os.read(fd, 65536)
    finally:
        os.close(fd)
    try:
        record = json.loads(data.decode("utf-8"))
    except ValueError:
        return
    if not isinstance(record, dict) or record.get("holder_pid") != pid:
        return
    try:
        cur_st = os.stat(path)
    except OSError:
        return
    if cur_st.st_ino != st.st_ino or cur_st.st_dev != st.st_dev:
        return
    try:
        path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Failure-detector feed -- see module docstring's FEEDS THE FAILURE DETECTOR.
# ---------------------------------------------------------------------------


def _feed_failure_detector(repo_root: Union[str, Path], outcome, *, err_class: Optional[str] = None) -> None:
    branch = head_branch(Path(repo_root)) or "<unknown>"
    # `is_unconfirmed` and `err_class` are the SAME decision, so they are
    # taken together here rather than re-derived downstream from the
    # `err_class` string. The log row used to headline `PUSH FAILED` on both
    # legs while carrying `sweep-unconfirmed` in its class field -- the row
    # contradicted itself, and the readers key on the headline.
    if outcome.failed:
        first_err = "; ".join(outcome.failed)
        err_class = "sweep-failed"
        is_unconfirmed = False
    else:
        first_err = "; ".join(outcome.unconfirmed)
        err_class = err_class or "sweep-unconfirmed"
        is_unconfirmed = True
    # `outcome.attempts`, never a literal: this feed passed `1` for three
    # months, and `log_failure` writes that number into `.git/push-failures.log`
    # as `after <N>` -- which every reader takes as the ladder depth actually
    # run. Example-retrieval-repo-em read `cadence-sweep/... after 1` beside
    # `direct push/... after 3` and inferred an asymmetric one-attempt ladder on
    # this leg (memo 2026-08-30). There is no such asymmetry: this leg reaches
    # `push_with_retry` through `push_outstanding` with the same
    # `_PUSH_MAX_RETRIES` every other caller gets. `None` renders `after ?`.
    try:
        log_failure(
            str(repo_root),
            branch,
            "cadence-sweep",
            err_class,
            outcome.attempts,
            first_err,
            "",
            unconfirmed=is_unconfirmed,
        )
    except Exception:  # noqa: BLE001 -- feeding the detector must never raise
        pass


_REF_LOCK_PATH_RE = re.compile(r"Unable to create '([^']+\.lock)'")


def _reap_named_ref_lock(root: Path, failures: Iterable[str]) -> bool:
    """True when a failure names a local `<path>.lock` and the reaper removed it.

    Only the lock path git named is offered to `reap_ref_lock`, which owns the
    age and stability judgement; a fresh lock stays and no retry follows.
    """
    from coordinator_core.ops.reap_stale_locks import reap_ref_lock

    for text in failures:
        m = _REF_LOCK_PATH_RE.search(text or "")
        if m and reap_ref_lock(root, m.group(1)):
            return True
    return False


COMPILE_HOLD_LOG = "push-hold.log"
COMPILE_HOLD_LOG_MAX_BYTES = 65536


def _declined_by_compile_hold(root: Path) -> bool:
    """True when the G-EM compile hold is set on `root`: the sweep pushes nothing and
    appends one line to `<common-dir>/push-hold.log`. Zero spawns; never raises. Not a
    push failure, so it never feeds the failure detector."""
    try:
        note = read_compile_hold(root)
    except Exception:  # noqa: BLE001 -- an unreadable hold must not stop the sweep
        return False
    if note is None:
        return False
    _log_hold_decline(root, f"compile-hold: {root.name} push declined ({note})")
    return True


def _log_hold_decline(root: Path, text: str) -> None:
    try:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}\n"
        log_path = resolve_git_common_dir(root) / COMPILE_HOLD_LOG
        if not log_path.exists() or log_path.stat().st_size < COMPILE_HOLD_LOG_MAX_BYTES:
            with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except OSError:
        pass


def _declined_by_branch_hold(root: Path, branch: Optional[str]) -> bool:
    """True when a repo or `branch` push hold governs: the sweep pushes nothing for it (the
    allow-sha is a manual-push release only) and logs `push-hold: ...` to the same log as the compile hold (`COMPILE_HOLD_LOG`).
    Zero spawns; never raises."""
    if not branch:
        return False
    try:
        note = read_hold(root, branch)
    except Exception:  # noqa: BLE001 -- an unreadable hold must not stop the sweep
        return False
    if note is None:
        return False
    _log_hold_decline(root, f"push-hold: {root.name} {branch} push declined ({note})")
    return True


def _held_clone_reason(root: Path) -> Optional[str]:
    """Why `root` may not publish, or None when it may.

    HELD means any of: the repo config is unreadable (held-state unknown, so held -- fail closed);
    any `remote.<r>.pushurl` is on host `blocked.invalid`; the directory is a `scratch/reconcile-*`
    clone. One config read, no spawn; never raises. Trap: only the common-dir `config` is scanned --
    a pushurl set via config.worktree or an include is not seen, so the reconcile-* name check stays.
    """
    try:
        config_text = (resolve_git_common_dir(root) / "config").read_text(
            encoding="utf-8", errors="replace"
        )
    except Exception:  # noqa: BLE001 -- unknown held-state is held
        return "held-state-unreadable"
    if config_text_blocks_push(config_text):
        return "blocked-pushurl"
    if root.name.startswith("reconcile-") and root.parent.name == "scratch":
        return "reconcile-clone"
    return None


def _declined_as_held_clone(root: Path) -> bool:
    reason = _held_clone_reason(root)
    if reason is None:
        return False
    _log_hold_decline(root, f"held-clone: {root.name} push declined ({reason})")
    return True


# No `drain_pending_push` call in this module; see its docstring's DOES NOT
# DRAIN section for why.
def _sweep_one(repo_root: Union[str, Path], scope_gate: bool = False) -> str:
    """Returns "pushed", "skipped", "failed", "behind", "queued" or "in_flight" for the sweep
    telemetry row (the last three are non-failures the telemetry folds into skipped).

    `scope_gate` (the due arm only) skips anything but an owned work/* branch
    on an owned remote; the 600s full sweep keeps its wider scope.

    Reads and launches for exactly one repo (`_read_and_launch`), declining
    outright if another sweeper already holds this repo's lock. The push
    itself runs in the detached job.
    """
    root = Path(repo_root)
    if machine_profile() != "author":
        return "skipped"
    if _declined_as_held_clone(root):
        return "skipped"
    if _declined_by_compile_hold(root):
        return "skipped"
    branch = head_branch(root)
    if scope_gate:
        if branch is None or not branch_gate(branch, str(root))[0]:
            return "skipped"
        if owned_push_remote(root, branch)[0] is None:
            return "skipped"
    if _declined_by_branch_hold(root, branch):
        return "skipped"
    sha = head_sha(root) if branch is not None else None
    if branch is not None and sha is not None and no_upstream_and_no_new_commits(root, branch, sha):
        return "skipped"
    if not _acquire_sweep_lock(root):
        return "skipped"
    try:
        try:
            return _read_and_launch(root, sha)
        except Exception:  # noqa: BLE001 -- a sweep push must never raise
            return "failed"
    finally:
        _release_sweep_lock(root)


class _JobOutcome:
    """A job record's last attempt shaped like a push outcome, for `_feed_failure_detector`."""

    def __init__(self, job: dict, *, failed: bool) -> None:
        text = str(job.get("last_stderr") or "") or "push job reported no stderr"
        self.failed = [text] if failed else []
        self.unconfirmed = [] if failed else [text]
        self.acted: list = []
        self.attempts = job.get("attempt")


def _consume_job(root: Path, job: dict) -> None:
    """Delete the job file only while it still holds the record that was read; never raises."""
    try:
        current = read_push_job(root)
        if current is not None and current.get("updated_at") == job.get("updated_at"):
            (resolve_git_common_dir(root) / JOB_FILE).unlink()
    except OSError:
        pass


def _only_duplicates_upstream(root: Path, sha: Optional[str]) -> bool:
    """True when every commit in `sha` missing from the push remote's tracking ref has a
    patch-equivalent there and none is a merge. False on any doubt; never raises."""
    try:
        branch = head_branch(root)
        remote = resolve_push_remote(root, branch) if branch else None
        if remote is None or sha is None:
            return False
        upstream = f"refs/remotes/{remote}/{branch}"
        cherry = run_git(["-C", str(root), "cherry", upstream, sha])
        if cherry.returncode != 0 or any(line.startswith("+") for line in cherry.stdout.splitlines()):
            return False
        # `git cherry` omits merge commits, and a local-only merge is unpushed.
        merges = run_git(["-C", str(root), "rev-list", "--merges", "--max-count=1", f"{upstream}..{sha}"])
        return merges.returncode == 0 and not merges.stdout.strip()
    except Exception:  # noqa: BLE001 -- on doubt, the push stays failed
        return False


def _read_and_launch(root: Path, sha: Optional[str]) -> str:
    """Map the repo's push-job record to a sweep result, launching the detached job when none is live.

    A record whose sha differs from `sha` is stale and read as absent. pushed/failed records are
    consumed once; a failed record whose local-only commits all duplicate upstream ones is
    `behind`, not `failed`, and logs nothing. queued (and running with a dead pid) logs its last
    stderr as `sweep-queued`, relaunches, and never counts toward the failure streak."""
    job = read_push_job(root)
    if job is not None and job.get("sha") != sha:
        job = None
    state = job.get("state") if job else None
    if job is not None and state == STATE_PUSHED:
        _consume_job(root, job)
        return "pushed"
    if job is not None and state == STATE_FAILED:
        _consume_job(root, job)
        if _only_duplicates_upstream(root, sha):
            return "behind"
        _feed_failure_detector(root, _JobOutcome(job, failed=True))
        return "failed"
    if job is not None and state == STATE_RUNNING and job_pid_alive(job):
        return "in_flight"
    if job is not None and state == STATE_LAUNCHING:
        launched = job.get("launched_at") or 0
        if time.time() - float(launched) < PUSH_JOB_LAUNCH_GRACE_SECS:
            return "in_flight"
    if job is not None:
        # queued, running with a dead pid, or a launching record past its grace: all retry next.
        _feed_failure_detector(root, _JobOutcome(job, failed=False), err_class="sweep-queued")
        launched_state = launch_push_job(root)
        return "failed" if launched_state == LAUNCH_FAILED else "queued"
    launched_state = launch_push_job(root)
    return "failed" if launched_state == LAUNCH_FAILED else "in_flight"


def note_commit(repo_root: Union[str, Path]) -> None:
    """Flag `repo_root` as holding a fresh commit: a failure backoff on it is
    lifted for the next sweep visit. Mark only -- never pushes, never reorders
    (DR-329). Idempotent; cleared when the sweep visits the repo.
    """
    with _cadence_lock:
        _due_repos.add(Path(repo_root))
        entry = _backoff.get(Path(repo_root))
        if entry is not None:
            entry[1] = 0


def is_retrying_branch(repo_root: Union[str, Path], branch: str) -> bool:
    """True while the cadence holds `repo_root` due or in failure backoff. Cadence state is per
    repo, so `branch` must be the checked-out one."""
    with _cadence_lock:
        return Path(repo_root) in _due_repos or Path(repo_root) in _backoff


def mark_moved_heads(
    repos: Iterable[Union[str, Path]], *, clock: Callable[[], float] = time.monotonic
) -> "list[Path]":
    """Mark due every repo whose HEAD sha differs from the last scan's, and return them.

    The cold-process commit route (`git.commit`) marks only when this module is already loaded in
    the committing process, so a hand commit made there is otherwise swept only on the 600s tick.
    Reads HEAD from files (zero spawns), scans at most once per `DUE_SWEEP_MIN_GAP_SECS`, and
    seeds a repo's first sighting without marking it. Never raises."""
    now = clock()
    with _cadence_lock:
        last = _heads_scanned_at[0]
        if last is not None and now - last < DUE_SWEEP_MIN_GAP_SECS:
            return []
        _heads_scanned_at[0] = now
    moved: "list[Path]" = []
    for raw in repos:
        root = Path(raw)
        try:
            sha = head_sha(root)
        except Exception:  # noqa: BLE001 -- an unreadable repo is skipped, never fatal to the tick
            continue
        with _cadence_lock:
            seen = root in _seen_heads
            previous = _seen_heads.get(root)
            _seen_heads[root] = sha
        if seen and sha is not None and sha != previous:
            note_commit(root)
            moved.append(root)
    return moved


def _read_due_marker(root: Path) -> Optional[str]:
    """Content of `<common-dir>/push-due` (the sha a cold commit left), or None. No spawn, never raises."""
    try:
        marker = resolve_git_common_dir(root) / PUSH_DUE_MARKER
        if not marker.exists():
            return None
        return marker.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None


def _clear_due_marker(root: Path, seen: Optional[str]) -> None:
    """Unlink the marker only if it still holds `seen`: a commit landing mid-sweep keeps its mark."""
    if seen is None or _read_due_marker(root) != seen:
        return
    try:
        (resolve_git_common_dir(root) / PUSH_DUE_MARKER).unlink()
    except OSError:
        pass


def mark_due_markers(repos: Iterable[Union[str, Path]]) -> "list[Path]":
    """Mark due every repo carrying a cold-commit `push-due` marker, and return them.

    One file read per repo, zero spawns. The marker is cleared by `sweep_repos` once the repo is
    visited, never here. Never raises."""
    marked: "list[Path]" = []
    for raw in repos:
        root = Path(raw)
        try:
            if _read_due_marker(root) is not None:
                note_commit(root)
                marked.append(root)
        except Exception:  # noqa: BLE001 -- an unreadable repo is skipped, never fatal to the tick
            continue
    return marked


def take_due_repos(clock: Callable[[], float] = time.monotonic) -> "list[Path]":
    """Due repos whose last sweep is `DUE_SWEEP_MIN_GAP_SECS` or more ago (or
    never). Read-only: the sweep records and clears them."""
    now = clock()
    with _cadence_lock:
        return sorted(
            root
            for root in _due_repos
            if root not in _due_swept_at or now - _due_swept_at[root] >= DUE_SWEEP_MIN_GAP_SECS
        )


def _backed_off_now(root: Path) -> bool:
    """True (consuming one skip) while `root` is inside its failure backoff."""
    with _cadence_lock:
        entry = _backoff.get(root)
        if entry is None or entry[1] <= 0:
            return False
        entry[1] -= 1
        return True


#: Consecutive failed sweeps at which the live G-EM and the owning sessions are told. Equality,
#: not `>=`: one alert per streak; a non-failed result pops the entry and re-arms it.
PERSISTENT_FAILURE_STREAK = 3

_ALERT_ERROR_MAX_CHARS = 200


def _last_logged_error(root: Path, branch: str) -> Optional[str]:
    """Newest `push-failures.log` error for exactly `branch`, capped for a message; None when absent.

    The parser is `push.state`'s, so the readback and the alert never disagree."""
    from coordinator_core.ops.push_state import _read_last_error

    try:
        error = _read_last_error(resolve_git_common_dir(root), branch)
    except OSError:
        return None
    return error[:_ALERT_ERROR_MAX_CHARS] if error else None


def _last_logged_verb(root: Path, branch: str) -> str:
    """"unconfirmed" when the newest `push-failures.log` row for exactly `branch` is headlined
    `PUSH UNCONFIRMED`, else "failed"."""
    from coordinator_core.ops.push_state import last_log_row

    try:
        row = last_log_row(resolve_git_common_dir(root), branch)
    except OSError:
        return "failed"
    return "unconfirmed" if row and "PUSH UNCONFIRMED" in row else "failed"


def _tracking_ref_equals_head(root: Path, branch: str) -> bool:
    """True when the owned remote's tracking ref already equals HEAD: the push landed, so a
    failed or unconfirmed sweep is no persistent failure. Zero spawns; False on any doubt."""
    try:
        from coordinator_core.git.git_objects import read_ref_loose_or_packed
        from coordinator_core.git.git_state import head_sha
        from coordinator_core.ops.push_outstanding import owned_push_remote

        remote, _ = owned_push_remote(root, branch)
        head = head_sha(root)
        if remote is None or head is None:
            return False
        upstream = read_ref_loose_or_packed(resolve_git_common_dir(root), f"refs/remotes/{remote}/{branch}")
        return upstream is not None and upstream == head
    except Exception:  # noqa: BLE001 -- on doubt, alert
        return False


def owning_sessions(root: Path, branch: str) -> "list[str]":
    """Names of live sessions whose `meta.json` `branch` equals `branch`. Never raises."""
    names: "list[str]" = []
    try:
        from coordinator_core.session import core as session_core

        hub = session_core.sessions_dir(str(root))
        if not hub or not os.path.isdir(hub):
            return names
        for entry in sorted(os.listdir(hub)):
            if entry.startswith("."):
                continue
            try:
                with open(os.path.join(hub, entry, "meta.json"), "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
                name = meta.get("name")
                if meta.get("branch") != branch or not isinstance(name, str) or not name:
                    continue
                pid = int(meta.get("stable_pid") or 0)
                epoch = str(meta.get("stable_pid_start_epoch") or "")
                if pid <= 0 or not session_core.stable_pid_alive(pid, str(meta.get("stable_pid_lstart") or ""), epoch):
                    continue
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if name not in names:
                names.append(name)
    except Exception:  # noqa: BLE001 -- alerting is best-effort
        return []
    return names


def _send_to_session(root: Path, name: str, text: str) -> None:
    """Message one named session through `halt_split_tree`'s detached unimatrix-send path, with
    its `_ALERT_SENDER` seam and its pytest / throwaway-root skip."""
    from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

    if hst._ALERT_SENDER is not None:
        hst._ALERT_SENDER(name, text)
        return
    if os.environ.get("PYTEST_CURRENT_TEST") or hst._is_throwaway_root(root):
        return
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

    engine_root = Path(__file__).resolve().parents[2]
    script = engine_root / "coordinator" / "bin" / "unimatrix-send.py"
    spawn_detached(str(engine_root), str(script), ["--to", name, text])


def _alert_persistent_failure(root: Path, streak: int) -> None:
    """Tell the live G-EM and each owning session that `root`'s push has failed `streak`
    consecutive sweeps. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halt_split_tree as hst

        branch = head_branch(root) or "<unknown>"
        if _tracking_ref_equals_head(root, branch):
            return
        error = _last_logged_error(root, branch) or "<none logged>"
        verb = _last_logged_verb(root, branch)
        text = (
            f"PUSH FAILING: {root.name} {branch} {streak} sweeps; last error [{verb}] {error}; "
            "readback: coordinator-invoke push.state"
        )
        hst.send_live_gem(root, text)
        for name in owning_sessions(root, branch):
            try:
                _send_to_session(root, name, text)
            except Exception:  # noqa: BLE001 -- one dead session must not block the next
                continue
    except Exception:  # noqa: BLE001 -- alerting is best-effort; the log is the truth
        return


def _note_sweep_result(root: Path, result: Optional[str]) -> None:
    alert_streak = 0
    with _cadence_lock:
        if result in ("queued", "in_flight"):
            _due_repos.add(root)
        elif result == "failed":
            entry = _backoff.setdefault(root, [0, 0])
            entry[0] += 1
            entry[1] = min(2 ** (entry[0] - 1), BACKOFF_MAX_SKIP_SWEEPS)
            if entry[0] == PERSISTENT_FAILURE_STREAK:
                alert_streak = entry[0]
        else:
            _backoff.pop(root, None)
    if alert_streak:
        _alert_persistent_failure(root, alert_streak)


def note_foreign_delivery(repo_root: Union[str, Path], branch: str) -> None:
    """Register `(repo_root, branch)` for the named-branch push arm. Idempotent;
    a pair leaves the registry only once its remote-tracking ref equals the
    local sha (or the pair is unpushable).
    """
    with _cadence_lock:
        _foreign_deliveries[(Path(repo_root), branch)] = 0


def foreign_deliveries() -> list:
    with _cadence_lock:
        return list(_foreign_deliveries)


def _forget_foreign(pair: tuple) -> None:
    with _cadence_lock:
        _foreign_deliveries.pop(pair, None)


def _note_foreign_reject(pair: tuple) -> None:
    with _cadence_lock:
        if pair not in _foreign_deliveries:
            return
        _foreign_deliveries[pair] += 1
        if _foreign_deliveries[pair] >= FOREIGN_PUSH_MAX_REJECTS:
            _foreign_deliveries.pop(pair, None)


#: stderr fragments (lowercased) of a remote that answered and refused. A
#: timeout or transport failure carries none of them and retries next sweep.
_DEFINITIVE_REJECT_MARKERS = (
    "[rejected]",
    "[remote rejected]",
    "non-fast-forward",
    "protected branch",
    "permission denied",
    "authentication failed",
    "access denied",
    "denied to",
    "pre-receive hook declined",
)


def _is_definitive_reject(stderr: str) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in _DEFINITIVE_REJECT_MARKERS)


def _push_foreign(pair: tuple, *, ceiling_secs: float) -> None:
    """Push one registered named branch; never raises, never touches HEAD's branch."""
    root, branch = pair
    allowed, _reason = branch_gate(branch, str(root))
    if not allowed:
        _forget_foreign(pair)
        return
    common_dir = resolve_git_common_dir(root)
    local = _ref_sha(common_dir, f"refs/heads/{branch}")
    if local is None:
        _forget_foreign(pair)
        return
    remote = resolve_push_remote(root, branch)
    if remote is None:
        _forget_foreign(pair)
        return
    tracking = f"refs/remotes/{remote}/{branch}"
    seen = _ref_sha(common_dir, tracking)
    if seen == local:
        _forget_foreign(pair)
        return
    if _declined_by_branch_hold(root, branch) or _declined_as_held_clone(root):
        return
    if not _acquire_sweep_lock(root):
        return
    try:
        result = push_refspec(
            root, remote, f"refs/heads/{branch}", f"refs/heads/{branch}",
            timeout=ceiling_secs,
        )
        if not result.ok:
            try:
                log_failure(
                    str(root), branch, "cadence-sweep", "sweep-failed", 1,
                    (result.stderr or "").strip()[:500], "", unconfirmed=False,
                )
            except Exception:  # noqa: BLE001 -- feeding the detector must never raise
                pass
            if _is_definitive_reject(result.stderr):
                _note_foreign_reject(pair)
            return
        _forget_foreign(pair)
        if _ref_sha(common_dir, tracking) != local:
            cas_ref(common_dir, tracking, _ref_sha(common_dir, tracking), local)
    except Exception:  # noqa: BLE001 -- a sweep push must never raise
        return
    finally:
        _release_sweep_lock(root)


def _sweep_foreign(*, deadline: float, clock: Callable[[], float]) -> None:
    if machine_profile() != "author":
        return
    for pair in foreign_deliveries():
        try:
            ceiling = resolve_push_ceiling(pair[0], default_secs=CADENCE_PUSH_RETRY_BUDGET_SECS)
            if clock() + ceiling > deadline:
                return
            _push_foreign(pair, ceiling_secs=ceiling)
        except Exception:  # noqa: BLE001 -- sweep_repos promises never to raise
            continue


def _fetch_one_branch(root: Path, remote: str, branch: str, *, ceiling_secs: float) -> bool:
    """Fetch only `branch` into its remote-tracking ref; never raises."""
    from coordinator_core.ops.ceremony import git_native

    result = git_native._git(
        ["fetch", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"],
        cwd=root, timeout=ceiling_secs,
    )
    return bool(result.ok)


def _land_tracking_ref(common_dir: Path, remote: str, branch: str, sha: str) -> None:
    tracking = f"refs/remotes/{remote}/{branch}"
    seen = _ref_sha(common_dir, tracking)
    if seen != sha:
        cas_ref(common_dir, tracking, seen, sha)


def _retire_delivery_refs(
    common_dir: Path,
    pins: Iterable[Optional[str]],
    *,
    anchor: Optional[tuple[str, str]] = None,
) -> None:
    """Retire delivery pins (and one superseded `(filename, sha)` anchor); never raises."""
    from coordinator_core.ops.fleet import _memo_anchor

    for sha in pins:
        if not sha:
            continue
        try:
            _memo_anchor.retire_pin(common_dir, sha)
        except Exception:  # noqa: BLE001 -- a retirement must never fail the sweep
            pass
    if anchor is not None:
        try:
            _memo_anchor.retire_anchor(common_dir, *anchor)
        except Exception:  # noqa: BLE001
            pass


def _push_pending_record(sender: Path, record: dict, *, ceiling_secs: float) -> None:
    """Push one push-pending record as `<sha>:refs/heads/<branch>`; never raises.

    The receiver root is resolved off a retired settings home first, so no push
    ever targets a retired root. A row whose root was retired and whose commit
    is pinned at the current home is retired with a receipt and never pushed.
    Otherwise the record is removed by a landed push, or by
    `classify_pending` seeing the path in the remote branch tree. A local branch
    tip that holds the path only marks the row `local_pinned_remote_unconfirmed`:
    the branch's own cadence push carries the memo, and pushing the delivery sha
    as well would fork the remote from the local branch on the same path. Trap:
    while that branch is held, the memo waits with the branch and is not pushed
    separately. Every other outcome leaves the record, with `attempts` + 1.
    """
    from coordinator_core.ops.fleet import (
        _memo_push_pending,
        _receiver_landing,
        _upstream_delivery,
    )

    branch = record["branch"]
    remote = record["remote"]
    try:
        verdict = _memo_push_pending.classify_pending(record)
        root = Path(verdict["receiver_root"])
        if _memo_push_pending.retire_with_receipt(sender, record, verdict) is not None:
            return
        if verdict["state"] == _memo_push_pending.STATE_LOCAL_PINNED and verdict.get(
            "retired_receiver_root"
        ):
            return
    except Exception:  # noqa: BLE001 -- a sweep push must never raise
        return
    if verdict["state"] == _memo_push_pending.STATE_DELIVERED_REMOTE:
        _memo_push_pending.remove_pending(sender, record["commit_sha"])
        try:
            _retire_delivery_refs(resolve_git_common_dir(root), [record["commit_sha"]])
        except Exception:  # noqa: BLE001 -- the row is already removed
            pass
        return
    record = _memo_push_pending.set_state(
        record, verdict["state"], verdict["reason"], verdict["receiver_root"]
    )
    if record is None:
        return
    allowed, _reason = branch_gate(branch, str(root))
    if not allowed:
        _memo_push_pending.bump_attempt(record, f"branch {branch!r} is not pushable")
        return
    if _declined_by_branch_hold(root, branch) or _declined_as_held_clone(root):
        return
    if not _acquire_sweep_lock(root):
        return
    try:
        common_dir = resolve_git_common_dir(root)
        sha = record["commit_sha"]
        local = _ref_sha(common_dir, f"refs/heads/{branch}")
        if local and not _receiver_landing._is_ancestor(common_dir, sha, local):
            if _upstream_delivery.path_in_tree(root, local, str(record["path"])) is True:
                _memo_push_pending.set_state(
                    record,
                    _memo_push_pending.STATE_LOCAL_PINNED,
                    "path on local branch tip; awaiting its cadence push",
                    root,
                )
                return
            parent = record.get("parent_sha")
            if (
                parent
                and not _receiver_landing._is_ancestor(common_dir, local, parent)
                and not _receiver_landing._is_ancestor(common_dir, parent, local)
            ):
                _memo_push_pending.bump_attempt(
                    record, "parent diverged from the local branch; not pushed"
                )
                return
        result = push_refspec(
            root, remote, sha, f"refs/heads/{branch}", timeout=ceiling_secs
        )
        if result.ok:
            _memo_push_pending.remove_pending(sender, sha)
            _land_tracking_ref(common_dir, remote, branch, sha)
            _retire_delivery_refs(common_dir, [sha])
            return
        error = (result.stderr or "").strip()[:500]
        try:
            log_failure(
                str(root), branch, "cadence-sweep", "sweep-failed", 1, error, "",
                unconfirmed=False,
            )
        except Exception:  # noqa: BLE001 -- feeding the detector must never raise
            pass
        if not _is_definitive_reject(result.stderr) or not _fetch_one_branch(
            root, remote, branch, ceiling_secs=ceiling_secs
        ):
            _memo_push_pending.bump_attempt(record, error)
            return
        tip = _ref_sha(common_dir, f"refs/remotes/{remote}/{branch}")
        if not tip or tip == record["parent_sha"]:
            _memo_push_pending.bump_attempt(record, error)
            return
        rebuilt = _upstream_delivery.rebuild_and_retarget(record, tip, sender_root=sender)
        if rebuilt.status == _upstream_delivery.STATUS_COLLISION:
            _memo_push_pending.remove_pending(sender, sha)
            _retire_delivery_refs(common_dir, [sha])
            return
        if not rebuilt.ok:
            _memo_push_pending.bump_attempt(record, rebuilt.error or error)
            return
        retry = push_refspec(
            root, remote, rebuilt.commit_sha, f"refs/heads/{branch}",
            timeout=ceiling_secs,
        )
        if retry.ok:
            _memo_push_pending.remove_pending(sender, rebuilt.commit_sha)
            _land_tracking_ref(common_dir, remote, branch, rebuilt.commit_sha)
            filename = str(record["path"]).replace("\\", "/").rsplit("/", 1)[-1]
            _retire_delivery_refs(
                common_dir, [rebuilt.commit_sha, sha], anchor=(filename, sha)
            )
            return
        _memo_push_pending.bump_attempt(
            {**rebuilt.record, _memo_push_pending.RECORD_PATH_KEY: str(rebuilt.record_path)},
            (retry.stderr or "").strip()[:500],
        )
    except Exception as exc:  # noqa: BLE001 -- a sweep push must never raise
        try:
            _memo_push_pending.bump_attempt(record, repr(exc)[:500])
        except Exception:  # noqa: BLE001
            pass
    finally:
        _release_sweep_lock(root)


def _sweep_memo_push_pending(
    served: Iterable[Union[str, Path]], *, deadline: float, clock: Callable[[], float]
) -> None:
    """Push every push-pending record in each served sender's outbox."""
    if machine_profile() != "author":
        return
    from coordinator_core.ops.fleet import _memo_push_pending

    for sender in dict.fromkeys(Path(repo) for repo in served):
        try:
            records = _memo_push_pending.list_pending(sender)
        except Exception:  # noqa: BLE001 -- sweep_repos promises never to raise
            continue
        for record in records:
            if not _memo_push_pending.is_due(record, time.time()):
                try:
                    if _memo_push_pending.claim_held_notice(record, time.time()):
                        log_failure(
                            str(sender), head_branch(sender) or "<unknown>", "cadence-sweep",
                            "memo-push-held", int(record.get("attempts", 0)),
                            str(record.get("last_error", ""))[:500], "", unconfirmed=False,
                        )
                except Exception:  # noqa: BLE001 -- a held notice must never raise
                    pass
                continue
            try:
                ceiling = resolve_push_ceiling(
                    _memo_push_pending.resolve_receiver_root(record["receiver_root"]),
                    default_secs=CADENCE_PUSH_RETRY_BUDGET_SECS,
                )
                if clock() + ceiling > deadline:
                    return
                _push_pending_record(sender, record, ceiling_secs=ceiling)
            except Exception:  # noqa: BLE001 -- sweep_repos promises never to raise
                continue


def _retire_publish_branches_one(root: Path, remote: str, *, budget_secs: float) -> None:
    from coordinator_core.warm import publish_branch_retire

    outcome = publish_branch_retire.retire_merged_publish_branches(
        root, remote, budget_secs=budget_secs
    )
    if outcome.error is None:
        return
    try:
        log_failure(
            str(root), head_branch(root) or "<unknown>", "cadence-sweep",
            "publish-retire-failed", 1, outcome.error, "", unconfirmed=False,
        )
    except Exception:  # noqa: BLE001 -- feeding the detector must never raise
        pass


def _sweep_publish_retire(
    roots: Iterable[Path], *, deadline: float, clock: Callable[[], float]
) -> None:
    """Retire merged remote `publish/<sha>` branches, each repo at most once per
    `PUBLISH_RETIRE_INTERVAL_SECS`, never past the sweep `deadline`. Never raises."""
    if machine_profile() != "author":
        return
    with _cadence_lock:
        order = sorted(roots, key=lambda r: _publish_retired_at.get(r, float("-inf")))
    for root in order:
        try:
            now = clock()
            with _cadence_lock:
                last = _publish_retired_at.get(root)
            if last is not None and now - last < PUBLISH_RETIRE_INTERVAL_SECS:
                continue
            budget = min(PUBLISH_RETIRE_BUDGET_SECS, deadline - now)
            if budget < PUBLISH_RETIRE_MIN_BUDGET_SECS:
                return
            remote = resolve_push_remote(root, head_branch(root) or "")
            if remote is None:
                continue
            if not _acquire_sweep_lock(root):
                continue
            try:
                _retire_publish_branches_one(root, remote, budget_secs=budget)
            finally:
                _release_sweep_lock(root)
            with _cadence_lock:
                _publish_retired_at[root] = now
        except Exception:  # noqa: BLE001 -- sweep_repos promises never to raise
            continue


def sweep_repos(
    repos: Iterable[Union[str, Path]],
    *,
    total_ceiling_secs: float = SWEEP_TOTAL_CEILING_SECS,
    per_repo_budget_secs: Optional[float] = None,
    allow_extended_first: bool = False,
    clock: Callable[[], float] = time.monotonic,
    due_only: bool = False,
) -> None:
    """Push every ahead repo in `repos` inside one call, concurrently, then
    the named-branch arm. Never raises: every per-repo step is caught inside
    `_sweep_one`, and a worker exception counts as "failed".

    `due_only` (the 15s due arm) runs only the per-repo push legs, scope-gated
    to owned work/* branches on owned remotes; the foreign, memo and
    publish-retire legs keep their 600s cadence.

    CLASSIFY (zero spawns). Backed-off repos and repos with nothing
    outstanding (`push_sweep_order.is_ahead` False) are skipped without
    spending anything. The ahead repos are ordered by
    `push_sweep_order.since_pushed_key`, longest-since-pushed first, so a repo
    that was not admitted keeps its old key and leads the next tick.

    ADMIT. Each ahead repo's ceiling is resolved once (`resolve_push_ceiling`;
    `per_repo_budget_secs`, when given, is a test seam replacing the
    resolver). Every default-ceiling repo is admitted: all pushes start
    together, so the sweep's occupancy is the largest admitted ceiling, never
    the sum, and `total_ceiling_secs` needs no per-repo reservation. At most
    one repo whose ceiling exceeds `CADENCE_PUSH_RETRY_BUDGET_SECS` is
    admitted, only with `allow_extended_first=True` (`on_idle_tick` passes
    it; the exit sweep does not). Any other extended repo is `not_reached`.

    RUN. The admitted pushes run on a `ThreadPoolExecutor` created and joined
    inside this call, one worker per admitted repo -- the width is the ahead
    count, never a constant. A push is never clamped below its own ceiling:
    a push killed mid-flight is `unconfirmed`. Results are recorded on the
    calling thread after the join.

    ARM B (P052-C5): the silence watchdog `git_native.push_streamed` adds is
    layered under the per-repo ladder deadline; every ceiling is capped at
    `PUSH_CEILING_MAX_SECS`, so no push runs unbounded.
    """
    start = clock()
    deadline = start + total_ceiling_secs
    ordered = list(dict.fromkeys(Path(repo) for repo in repos))
    marker_seen = {root: _read_due_marker(root) for root in ordered}
    pushed: list = []
    skipped: list = []
    failed: list = []
    backed_off: list = []
    ahead: list = []
    for root in ordered:
        if _backed_off_now(root):
            skipped.append(root)
            backed_off.append(root)
        elif is_ahead(root):
            ahead.append(root)
        else:
            skipped.append(root)
    ahead.sort(key=since_pushed_key)
    admitted: list = []
    not_reached: list = []
    extended_taken = False
    for root in ahead:
        ceiling = (
            per_repo_budget_secs
            if per_repo_budget_secs is not None
            else resolve_push_ceiling(root, default_secs=CADENCE_PUSH_RETRY_BUDGET_SECS)
        )
        if ceiling > CADENCE_PUSH_RETRY_BUDGET_SECS:
            if not allow_extended_first or extended_taken:
                not_reached.append(root)
                continue
            extended_taken = True
        admitted.append(root)
    results: dict = {}
    if admitted:
        with one_process() as not_started, concurrent.futures.ThreadPoolExecutor(
            max_workers=len(admitted), thread_name_prefix="push-sweep"
        ) as pool:
            extra = (True,) if due_only else ()
            futures = {
                root: pool.submit(contextvars.copy_context().run, _sweep_one, root, *extra) for root in admitted
            }
        for root, future in futures.items():
            try:
                results[root] = future.result()
            except Exception:  # noqa: BLE001 -- a sweep push must never raise
                results[root] = "failed"
        results.update(dict.fromkeys(not_started, "failed"))
    for root in admitted:
        result = results[root]
        with _cadence_lock:
            _due_repos.discard(root)
            _due_swept_at[root] = clock()
        _clear_due_marker(root, marker_seen.get(root))
        _note_sweep_result(root, result)
        {"pushed": pushed, "failed": failed}.get(result, skipped).append(root)
    if due_only:
        # Repos the arm looked at but did not admit (nothing ahead, backed off)
        # are not re-taken inside the gap; not_reached ones keep leading.
        with _cadence_lock:
            for root in ordered:
                if root not in admitted and root not in not_reached:
                    _due_repos.discard(root)
                    _due_swept_at[root] = clock()
                    _clear_due_marker(root, marker_seen.get(root))
    else:
        _sweep_foreign(deadline=deadline, clock=clock)
        _sweep_memo_push_pending(ordered, deadline=deadline, clock=clock)
        _sweep_publish_retire(ordered, deadline=deadline, clock=clock)
    with _cadence_lock:
        streaks = {root: _backoff[root][0] for root in backed_off if root in _backoff}
    telemetry.record_sweep(
        pushed,
        skipped,
        failed,
        not_reached=not_reached,
        backoff=streaks,
        ahead=ahead,
        elapsed_secs=clock() - start,
    )


_REALPATH_TTL_SECS = 120.0
_REALPATH_MEMO_MAX = 512
_realpath_memo: "dict[str, tuple[float, Path]]" = {}


def _resolved(path: Path) -> Path:
    """`path.resolve()`, memoised per path string for `_REALPATH_TTL_SECS` (a realpath is a filesystem walk)."""
    key = str(path)
    now = time.monotonic()
    hit = _realpath_memo.get(key)
    if hit is not None and now - hit[0] < _REALPATH_TTL_SECS:
        return hit[1]
    resolved = path.resolve()
    if len(_realpath_memo) >= _REALPATH_MEMO_MAX:
        for stale in [k for k, (t, _p) in _realpath_memo.items() if now - t >= _REALPATH_TTL_SECS]:
            _realpath_memo.pop(stale, None)
        if len(_realpath_memo) >= _REALPATH_MEMO_MAX:
            _realpath_memo.clear()
    _realpath_memo[key] = (now, resolved)
    return resolved


def registry_sweep_repos(served: Iterable[Union[str, Path]]) -> list:
    """Served repos first, then the machine registry's repos: existing
    directories only, deduplicated by resolved path. An unreadable registry
    leaves the served set alone."""
    seen: "dict[Path, Path]" = {}
    try:
        registry = list(read_registry_repos().values())
    except RegistryReadError:
        registry = []
    for raw in (*served, *registry):
        path = Path(raw)
        try:
            if path.is_dir():
                seen.setdefault(_resolved(path), path)
        except OSError:
            continue
    return list(seen.values())


def on_idle_tick(
    *,
    served_repos: ServedReposFn,
    clock: Callable[[], float] = time.monotonic,
    interval_secs: float = PUSH_CADENCE_INTERVAL_SECS,
    total_ceiling_secs: float = SWEEP_TOTAL_CEILING_SECS,
    sweep_fn: Callable[..., None] = sweep_repos,
    swept_repos: Optional[Iterable[Union[str, Path]]] = None,
) -> bool:
    """Call on every idle-watchdog tick (`warm.server._ServerContext.
    _idle_tick`). `swept_repos` is the caller's one `registry_sweep_repos(...)` result for this
    tick; without it the registry is swept here. Runs a sweep, synchronously, on THIS thread, iff at least
    `interval_secs` have elapsed since the last sweep (or since the first
    tick this process ever saw) -- never before, never on a second thread.

    Returns True iff a sweep ran this tick, so a caller/test can observe
    cadence timing without depending on `sweep_fn`'s own side effects.
    """
    try:
        engine_converge.schedule_convergence()
    except Exception:  # noqa: BLE001 -- convergence scheduling must never break the tick
        pass
    try:
        mark_moved_heads(served_repos(), clock=clock)
    except Exception:  # noqa: BLE001 -- the head scan must never break the tick
        pass
    try:
        mark_due_markers(list(swept_repos) if swept_repos is not None else registry_sweep_repos(served_repos()))
    except Exception:  # noqa: BLE001 -- the marker scan must never break the tick
        pass
    if not _sweep_due(clock=clock, interval_secs=interval_secs):
        due = take_due_repos(clock)
        if due:
            sweep_fn(due, total_ceiling_secs=total_ceiling_secs, clock=clock, due_only=True)
        return False
    sweep_fn(
        served_repos(),
        total_ceiling_secs=total_ceiling_secs,
        allow_extended_first=True,
        clock=clock,
    )
    return True
